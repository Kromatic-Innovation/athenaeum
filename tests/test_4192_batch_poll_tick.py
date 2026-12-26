# SPDX-License-Identifier: Apache-2.0
"""Triggered ticks around a pending batch (athenaeum#4189, athenaeum#4192)."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch_state, librarian, wiki_dedupe, zero_yield
from athenaeum.cli import main
from athenaeum.quiesce import write_quiesce
from athenaeum.storage import facade_for
from tests.test_4188_batch_money_gaps import _expire_backoff, _summary
from tests.test_4188_batch_orphan_spend import _quick_polls
from tests.test_4189_batch_backoff import (
    _age_failures,
    _failing_retrieve,
    _stuck_batch,
)
from tests.test_batch_deadline_4159 import _cache, _raws, _run, _run_setup
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)

_STAMP = librarian.REASONING_TRIGGER_STAMP_NAME


def _tick(
    root: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    cache = root.parent / "tick-cache"
    rc = main(
        ["ingest", "--if-triggered", "--path", str(root), "--cache-dir", str(cache)]
        + list(extra)
    )
    return rc, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _count_compiles(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """``poll_only`` of every ``run()`` the ticks make."""
    seen: list[bool] = []
    real = librarian.run

    def run(*args: object, **kwargs: Any) -> int:
        seen.append(bool(kwargs.get("poll_only")))
        return real(*args, **kwargs)

    monkeypatch.setattr(librarian, "run", run)
    return seen


def test_a_failing_batch_does_not_make_every_tick_compile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    runs = _count_compiles(monkeypatch)

    for tick in range(16):
        if tick in (6, 11):
            _expire_backoff()
        _tick(root, capsys)

    # One full run leaves nothing to take, so it stamps; then only the due polls:
    # the second failure, and one after each of the two expiries.
    assert runs == [False, True, True, True], runs
    assert (root.parent / "tick-cache" / _STAMP).exists()
    assert len(_raws(root)) == 5  # still leased, none compiled twice


def test_a_slow_batch_is_collected_as_soon_as_it_ends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    tick = 0
    first_seen: dict[str, int] = {}
    real_create, real_retrieve = client.batches.create, client.batches.retrieve

    def create(*, requests: list[dict[str, Any]]) -> Any:
        made = real_create(requests=requests)
        first_seen[made.id] = tick
        made.processing_status = "in_progress"
        return made

    def retrieve(batch_id: str) -> Any:
        made = real_retrieve(batch_id)
        ended = tick - first_seen[batch_id] >= 2
        made.processing_status = "ended" if ended else "in_progress"
        return made

    monkeypatch.setattr(client.batches, "create", create)
    monkeypatch.setattr(client.batches, "retrieve", retrieve)

    for tick in range(1, 13):
        _tick(root, capsys)
        if not _raws(root) and not batch_state.load(_cache()):
            break

    assert _raws(root) == []
    # Two ticks in flight at each batch stage, and no wait for a time trigger.
    assert tick <= 1 + 2 * len(first_seen)


def test_files_of_a_batch_a_poll_tick_retires_are_claimed_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "2")
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    for _ in range(3):  # until a tick stamps: nothing left to take
        _tick(root, capsys)
    (old,) = batch_state.load(_cache())
    runs = _count_compiles(monkeypatch)
    _age_failures(3.5)
    _expire_backoff()
    submitted = len(client.batches.submitted)

    _rc, payload = _tick(root, capsys)

    assert (payload["trigger"], runs) == ("batch-poll", [True])
    assert old not in batch_state.load(_cache())
    assert len(client.batches.submitted) > submitted


def test_a_session_tick_does_not_stamp_over_other_sessions_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "knowledge"
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "wiki").mkdir()
    (root / "athenaeum.yaml").write_text("librarian: {}\n", encoding="utf-8")
    (root / "raw" / "sessions" / "20260101T000000Z-bbbbbbbb.md").write_text(
        "another session's note\n", encoding="utf-8"
    )
    monkeypatch.setattr(librarian, "run", lambda *a, **_kw: 0)

    rc, _payload = _tick(root, capsys, "--session", "aaaaaaaa")

    assert rc == 0
    assert not (root.parent / "tick-cache" / _STAMP).exists()


def _new_file(root: Path, n: int) -> None:
    (root / "raw" / "sessions" / f"20260501T0000{n:02d}Z-cccccc{n:02d}.md").write_text(
        f"A later fact about Sprocket{n}.\n", encoding="utf-8"
    )


def test_new_files_do_not_turn_poll_ticks_into_compiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client, real_retrieve, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    for _ in range(3):  # until a tick stamps
        _tick(root, capsys)
    runs = _count_compiles(monkeypatch)
    submitted = len(client.batches.submitted)

    for n in range(6):
        _new_file(root, n)
        assert _tick(root, capsys)[1]["trigger"] == "batch-poll"

    assert runs == [True] * 6
    assert len(client.batches.submitted) == submitted
    assert len(_raws(root)) == 11

    # Their own trigger: the interval passes.
    (root.parent / "tick-cache" / _STAMP).unlink()
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    for _ in range(4):
        _tick(root, capsys)
        if not _raws(root):
            break
    assert _raws(root) == []


def test_batch_mode_off_and_quiesce_stop_the_poll_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _client, _real, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    for _ in range(3):
        _tick(root, capsys)

    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "0")
    assert _tick(root, capsys)[1]["trigger"] == "none"

    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    write_quiesce(root, holder="test", reason="test", for_duration=timedelta(hours=1))
    assert _tick(root, capsys)[1]["trigger"] == "quiesced"


def test_a_poll_only_run_leaves_everything_else_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    root, _client, _real, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    for _ in range(3):
        _tick(root, capsys)
    stamp = root.parent / "tick-cache" / _STAMP
    stamped = stamp.read_text(encoding="utf-8")
    zero_yield.write_state(
        librarian._resolve_cache_dir(None), consecutive=2, deferred_refs=["x/y.md"]
    )
    state = zero_yield.load_state(librarian._resolve_cache_dir(None))
    _new_file(root, 1)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert _tick(root, capsys)[1]["trigger"] == "batch-poll"

    summary = _summary(caplog)
    for phase in ("wiki-dedup", "auto-memory", "signal-mining", "page-recompile"):
        assert f"{phase} " not in summary, summary
    assert stamp.read_text(encoding="utf-8") == stamped
    assert zero_yield.load_state(librarian._resolve_cache_dir(None)) == state
    assert len(_raws(root)) == 6  # nothing claimed: nothing was released


@pytest.mark.parametrize("pending", [True, False])
def test_a_pending_rescreen_records_the_pass_without_its_fingerprint(
    pending: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)

    def fake(*_args: Any, out_stop: dict[str, Any], **_kwargs: Any) -> list[Any]:
        out_stop["reason"] = "completed"
        if pending:
            out_stop["t1_rescreen_pending"] = True
        return []

    profiles: list[dict[str, Any]] = []
    real = librarian._run_wiki_dedup_phase

    def phase(ctx: Any) -> Any:
        out = real(ctx)
        profiles.extend(f for name, _secs, f in ctx.run_profile if name == "wiki-dedup")
        return out

    monkeypatch.setattr(wiki_dedupe, "propose_wiki_page_merges", fake)
    monkeypatch.setattr(librarian, "_run_wiki_dedup_phase", phase)

    _run(root)

    (fields,) = profiles
    assert (librarian.SCAN_INPUTS_FIELD in fields) is not pending


def test_a_waiting_jsonl_file_keeps_the_triggers_overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    for path in _raws(root):
        path.unlink()
    export = root / "raw" / "sessions" / "20260101T000000Z-export.jsonl"
    export.write_text('{"a": 1}\n', encoding="utf-8")
    monkeypatch.setattr(librarian, "run", lambda *a, **_kwargs: 0)

    result = librarian.ingest(
        raw_store=facade_for(root, {}),
        wiki_store=facade_for(root, {}),
        store=facade_for(root, {}),
    )

    assert result.takeable >= 1


def test_a_poll_only_tick_that_collects_work_does_not_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    root, client, real_retrieve, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    for _ in range(3):  # until a tick stamps
        _tick(root, capsys)
    stamp = root.parent / "tick-cache" / _STAMP
    stamped = stamp.read_text(encoding="utf-8")
    submitted = len(client.batches.submitted)
    waiting = len(_raws(root))

    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    _expire_backoff()
    runs = _count_compiles(monkeypatch)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert _tick(root, capsys)[1]["trigger"] == "batch-poll"

    assert runs == [True]
    # It did real work: the classify results were collected, the write batch for
    # them was submitted and collected too, and all five files were compiled.
    assert (waiting, submitted) == (5, 1)
    assert len(client.batches.submitted) == 2
    assert _raws(root) == []
    summary = _summary(caplog)
    for phase in ("wiki-dedup", "auto-memory", "signal-mining", "page-recompile"):
        assert f"{phase} " not in summary, summary
    assert stamp.read_text(encoding="utf-8") == stamped
