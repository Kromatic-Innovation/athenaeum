# SPDX-License-Identifier: Apache-2.0
"""Triggered ticks around a pending batch (athenaeum#4189, athenaeum#4192)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch_state, librarian
from athenaeum.cli import main
from tests.test_4188_batch_money_gaps import _expire_backoff
from tests.test_4188_batch_orphan_spend import _quick_polls
from tests.test_4189_batch_backoff import (
    _age_failures,
    _failing_retrieve,
    _stuck_batch,
)
from tests.test_batch_deadline_4159 import _cache, _raws, _run_setup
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

    def run(**kwargs: Any) -> int:
        seen.append(bool(kwargs.get("poll_only")))
        return real(**kwargs)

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

    full = runs.count(False)
    # The first runs, until one has nothing left to take; then only due polls.
    assert full <= 3, runs
    assert runs[full:] == [True, True], runs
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
    monkeypatch.setattr(librarian, "run", lambda **_kw: 0)

    rc, _payload = _tick(root, capsys, "--session", "aaaaaaaa")

    assert rc == 0
    assert not (root.parent / "tick-cache" / _STAMP).exists()
