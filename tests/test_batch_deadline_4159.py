# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#4159 -- the run deadline and a signal inside the batch result loops.

A batch can end at once and then take far longer than the run to apply. These
tests cover the between-files deadline check, the handles that keep collected
results for a later run, the interrupt summary, and the timed pre-phase work.
The clock is faked: a "slow" step advances it and nothing sleeps.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import batch, batch_state, librarian, spend
from athenaeum.batch import collect_pending_batches, process_batch_run
from athenaeum.intake import discover_raw_files
from athenaeum.librarian import FALLBACK_ACCESS, FALLBACK_TAGS, run
from athenaeum.models import TokenUsage
from tests.store_support import wiki_index
from tests.test_batch_mode import (
    FALLBACK_TYPES,
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

_CONTENTS = [f"Standalone fact about Widget{x} gadget.\n" for x in "ABCDE"]


class _Clock:
    """A ``time.monotonic`` that moves only when the test moves it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: self.now)

    def slow(self, monkeypatch: pytest.MonkeyPatch, name: str, seconds: float) -> None:
        """Make every call to ``athenaeum.batch.<name>`` take *seconds*."""
        real = getattr(batch, name)

        def step(*args: Any, **kwargs: Any) -> Any:
            self.now += seconds
            return real(*args, **kwargs)

        monkeypatch.setattr(batch, name, step)


def _cache() -> Path:
    return batch_state.resolve_cache_dir()


def _requests(client: _FakeClient, prefix: str) -> list[str]:
    return [
        r["custom_id"]
        for submitted in client.batches.submitted
        for r in submitted
        if r["custom_id"].startswith(prefix)
    ]


def _apply(
    root: Path,
    client: _FakeClient,
    usage: TokenUsage,
    content_reader: Any,
    *,
    deadline: float | None,
    write_client: _FakeClient | None = None,
) -> Any:
    return process_batch_run(
        discover_raw_files(_store_over(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        client,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=usage,
        config=None,
        max_api_calls=100,
        write_client=write_client,
        sleep=lambda s: None,
        deadline=deadline,
    )


def _collect(
    root: Path,
    client: _FakeClient,
    usage: TokenUsage,
    content_reader: Any,
    *,
    deadline: float | None = None,
    write_client: _FakeClient | None = None,
) -> Any:
    return collect_pending_batches(
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        client,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=usage,
        config=None,
        max_api_calls=100,
        write_client=write_client,
        sleep=lambda s: None,
        deadline=deadline,
    )


def _widget_pages(root: Path) -> list[Path]:
    return list((root / "wiki").glob("*widget*"))


def _porcelain(root: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _raws(root: Path) -> list[Path]:
    return sorted((root / "raw" / "sessions").glob("*.md"))


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _Clock]:
    _patch_uids(monkeypatch)
    return _seed_root(tmp_path, "k", _CONTENTS), _Clock(monkeypatch)


class TestFinalizeLoop:
    def test_trip_keeps_the_rest_for_a_later_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        root, clock = _setup(tmp_path, monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        usage = TokenUsage()
        clock.slow(monkeypatch, "remove_file", 10.0)

        result = _apply(root, client, usage, content_reader, deadline=time.monotonic() + 25)

        assert result.deadline_tripped
        assert result.files_done == 3
        assert len(result.in_flight_refs) == 2
        assert result.failed_refs == [] and result.deferred_refs == []
        assert len(_raws(root)) == 2
        (handle,) = batch_state.load(_cache()).values()
        assert handle.knob == "write"
        assert handle.phase == batch_state.COLLECTED_PHASE
        assert sorted(r.ref for r in handle.refs.values()) == sorted(result.in_flight_refs)
        assert handle.failed_attempts == 0  # athenaeum#4189: not a failure
        assert handle.next_attempt_at is None
        booked = (usage.input_tokens, usage.output_tokens)

        out = _collect(root, client, usage, content_reader)

        assert len(out.collected_refs) == 2
        assert out.failed_refs == []
        assert _raws(root) == []
        assert batch_state.load(_cache()) == {}
        assert len(_requests(client, "t2-")) == 5  # none submitted again
        assert (usage.input_tokens, usage.output_tokens) == booked  # booked once

    def test_interrupt_mid_loop_keeps_the_rest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        root, _clock = _setup(tmp_path, monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        real = batch.remove_file
        removed: list[Path] = []

        def killed(path: Path) -> None:
            if len(removed) == 3:
                raise SystemExit(124)
            removed.append(path)
            real(path)

        monkeypatch.setattr(batch, "remove_file", killed)
        with pytest.raises(SystemExit):
            _apply(root, client, TokenUsage(), content_reader, deadline=None)
        monkeypatch.setattr(batch, "remove_file", real)
        (handle,) = batch_state.load(_cache()).values()
        # The file killed during its writes is re-claimed, not replayed.
        assert len(handle.refs) == 1

        out = _collect(root, client, TokenUsage(), content_reader)

        assert len(out.collected_refs) == 1
        assert len(_raws(root)) == 1
        assert len(_widget_pages(root)) == 5  # no page created twice
        assert len(_requests(client, "t2-")) == 5

    def test_interrupt_before_a_write_keeps_that_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        root, _clock = _setup(tmp_path, monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        real = batch.tier3_entity_from_response
        calls: list[int] = []

        def killed(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == 3:
                raise SystemExit(124)
            return real(*args, **kwargs)

        monkeypatch.setattr(batch, "tier3_entity_from_response", killed)
        with pytest.raises(SystemExit):
            _apply(root, client, TokenUsage(), content_reader, deadline=None)
        monkeypatch.setattr(batch, "tier3_entity_from_response", real)
        (handle,) = batch_state.load(_cache()).values()
        assert len(handle.refs) == 3

        _collect(root, client, TokenUsage(), content_reader)

        assert _raws(root) == []
        assert len(_widget_pages(root)) == 5

    def test_a_page_edited_before_the_collect_keeps_the_edit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path,
            "m",
            [_CONTENTS[0], "Acme Corp shipped a WidgetZ gadget.\n"],
            with_acme=True,
        )
        clock = _Clock(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        clock.slow(monkeypatch, "remove_file", 100.0)
        result = _apply(
            root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 50
        )
        assert result.files_done == 1 and len(result.in_flight_refs) == 1
        acme = root / "wiki" / "acme1234-acme-corp.md"
        acme.write_text(
            acme.read_text(encoding="utf-8") + "\nEdited overnight.\n", encoding="utf-8"
        )

        _collect(root, client, TokenUsage(), content_reader)

        text = acme.read_text(encoding="utf-8")
        assert "Edited overnight." in text and "Merged note from" in text

    def test_a_page_folded_before_the_collect_is_not_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The note stays, and a later run reads it against the pages of then
        (athenaeum#4598)."""
        _patch_uids(monkeypatch)
        notes = [_CONTENTS[0], "Acme Corp shipped a WidgetZ gadget.\n"]
        root = _seed_root(tmp_path, "m", notes, with_acme=True)
        clock = _Clock(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        clock.slow(monkeypatch, "remove_file", 100.0)
        _apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 50)
        acme = root / "wiki" / "acme1234-acme-corp.md"
        folded = acme.read_text(encoding="utf-8").replace(
            "\nname:", "\nstatus: folded\nfolded_into: bbbb0000-other\nname:", 1
        )
        assert "status: folded" in folded
        acme.write_text(folded, encoding="utf-8")

        _collect(root, client, TokenUsage(), content_reader)

        assert acme.read_text(encoding="utf-8") == folded
        assert len(_raws(root)) == 1


class TestParseLoop:
    def test_every_run_makes_progress_and_classifies_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        root, clock = _setup(tmp_path, monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        writer = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)
        # Two fakes number their batches alike; real batch ids are unique.
        writer.batches.submitted.append([])
        usage = TokenUsage()
        clock.slow(monkeypatch, "parse_tier2_entities", 10.0)

        result = _apply(
            root, client, usage, content_reader,
            deadline=time.monotonic() + 15, write_client=writer,
        )

        assert result.deadline_tripped
        assert result.files_done == 0
        assert len(result.in_flight_refs) == 5
        handles = {h.knob: h for h in batch_state.load(_cache()).values()}
        assert len(handles["write"].refs) == 2  # parsed: tier-3 submitted
        assert len(handles["classify"].refs) == 3

        writer.batches._never_end = False
        for _ in range(3):
            _collect(
                root, client, usage, content_reader,
                deadline=time.monotonic() + 15, write_client=writer,
            )

        assert _raws(root) == []
        assert batch_state.load(_cache()) == {}
        assert len(_requests(client, "t2-")) == 5
        assert len(_requests(writer, "t3-")) == 5


def test_nothing_collected_means_nothing_done_and_all_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
) -> None:
    """Killed before any result arrived: the batch is held, not orphaned."""
    root, _clock = _setup(tmp_path, monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)

    def killed(_seconds: float) -> None:
        raise SystemExit(124)

    with pytest.raises(SystemExit):
        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=killed,
        )

    assert len(_raws(root)) == 5
    # athenaeum#4188: the handle is written when the API accepts the submit.
    (handle,) = batch_state.load(_cache()).values()
    assert (handle.knob, handle.phase) == ("classify", batch_state.DEFAULT_PHASE)
    assert len(batch_state.leased_refs(_cache())) == 5


def test_releasing_an_expired_lease_keeps_the_work_document(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    batch_state.record_handle(
        tmp_path, batch_id="b1", knob="write", refs={}, work={"version": 1, "files": {}}
    )
    later = datetime.now(timezone.utc) + timedelta(days=30)

    assert batch_state.release_expired_leases(tmp_path, now=later) == ["b1"]
    assert batch_state.load(tmp_path)["b1"].work == {"version": 1, "files": {}}


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------


def _run_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, _Clock, _FakeClient]:
    root, clock = _setup(tmp_path, monkeypatch)
    _clean_env(monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    return root, clock, client


def _run(root: Path, **kwargs: Any) -> int:
    return run(
        _store_over(root),
        batch_mode=True,
        **kwargs,
    )


def _summaries(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("librarian-run-summary")
    ]


def test_run_deadline_trip_exits_75_and_the_next_run_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, clock, client = _run_setup(tmp_path, monkeypatch)
    real_remove = batch.remove_file
    clock.slow(monkeypatch, "remove_file", 2000.0)
    stats: dict[str, Any] = {}

    with caplog.at_level(logging.INFO):
        rc = _run(root, max_runtime=1000, out_run_stats=stats)

    assert rc == librarian.EXIT_GRACEFUL_PARTIAL
    (summary,) = _summaries(caplog)
    entity = next(s for s in summary.split(" | ") if s.startswith("entity "))
    assert "reason=deadline" in entity and "files=1 " in entity
    assert stats["entity_files_claimed"] == 1
    assert len(_raws(root)) == 4

    monkeypatch.setattr(batch, "remove_file", real_remove)
    assert _run(root, max_runtime=1000) == 0
    assert _porcelain(root) == ""  # what the collect applied is committed
    assert _raws(root) == []
    assert batch_state.load(_cache()) == {}
    assert len(_requests(client, "t2-")) == 5


def test_entity_share_stop_is_not_a_deadline_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, clock, _client = _run_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(librarian, "librarian_entity_runtime_share", lambda c=None: 0.5)
    clock.slow(monkeypatch, "remove_file", 600.0)

    with caplog.at_level(logging.INFO):
        rc = _run(root, max_runtime=1000)

    assert rc == 0
    assert "reason=batch-in-flight" in _summaries(caplog)[0]
    assert len(_raws(root)) == 4


def test_trip_during_collect_claims_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, clock, client = _run_setup(tmp_path, monkeypatch)
    clock.slow(monkeypatch, "remove_file", 2000.0)
    assert _run(root, max_runtime=1000) == librarian.EXIT_GRACEFUL_PARTIAL
    (root / "raw" / "sessions" / "20240420T120000Z-ffffffff.md").write_text(
        "Standalone fact about WidgetNew gadget.\n", encoding="utf-8"
    )

    assert _run(root, max_runtime=1000) == librarian.EXIT_GRACEFUL_PARTIAL

    assert len(_requests(client, "t2-")) == 5  # the new file was not submitted
    assert len(_raws(root)) == 4  # one more kept file applied, plus the new one
    assert _porcelain(root) == ""


def test_sigterm_writes_a_summary_and_counts_the_finished_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    real = batch.remove_file
    calls: list[Path] = []

    def interrupted(path: Path) -> None:
        calls.append(path)
        if len(calls) == 3:
            os.kill(os.getpid(), signal.SIGTERM)
        real(path)

    monkeypatch.setattr(batch, "remove_file", interrupted)

    def _sentinel(signum: int, frame: object) -> None:
        raise AssertionError("run() installed no handler")

    prev = signal.signal(signal.SIGTERM, _sentinel)
    try:
        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as excinfo:
            _run(root, install_signal_handlers=True)
        assert signal.getsignal(signal.SIGTERM) is _sentinel  # restored
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert excinfo.value.code == librarian.EXIT_EXTERNAL_KILL
    (summary,) = _summaries(caplog)
    assert "interrupted secs=0.000 reason=interrupted signal=15" in summary
    assert "reason=deadline" not in summary
    assert "files=2 " in summary
    subject = subprocess.run(
        ["git", "log", "-1", "--format=%s"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout
    assert subject.startswith("librarian: partial run (interrupted after 2 file(s)")
    (handle,) = batch_state.load(_cache()).values()
    assert len(handle.refs) == 2  # the file being written is re-claimed


def test_pre_phase_work_is_timed_and_reported_apart_from_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.cli import main

    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    # The CLI path reads the default session and config folders under HOME.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    with caplog.at_level(logging.INFO):
        assert main(["run", "--path", str(root), "--batch-mode"]) == 0

    messages = [r.getMessage() for r in caplog.records]
    phases = [m.split()[1] for m in messages if m.startswith("phase ") and " done: " in m]
    assert phases[:5] == [
        "startup_checks",
        "lock_wait",
        "startup",
        "preconditions",
        "run_config",
    ]
    assert " pre_deadline_secs=" in _summaries(caplog)[0]


def test_bare_stderr_warnings_carry_a_timestamp(capsys: pytest.CaptureFixture[str]) -> None:
    from athenaeum.answers import parse_block

    parse_block("## [2024-01-01] Entity: unrecoverable-4159 (from x)\nnothing here")

    lines = [x for x in capsys.readouterr().err.splitlines() if "[warn]" in x]
    assert lines and all(x[:4].isdigit() and x[10] == "T" for x in lines)


# ---------------------------------------------------------------------------
# Booking, the run() parse trip, a drifted anchor, a signal during collect
# ---------------------------------------------------------------------------


def _spilled_then_collected(
    root: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, *, trip: bool
) -> tuple[float, float, float]:
    """Run 1 spills the classify batch; later runs collect. Returns booked spend."""
    clock = _Clock(monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)
    first = TokenUsage()
    _apply(root, client, first, content_reader, deadline=clock.now - 1)
    client.batches._never_end = False
    if trip:
        clock.slow(monkeypatch, "parse_tier2_entities", 10.0)
    later = []
    for deadline_in in (15.0 if trip else None, None, None):
        usage = TokenUsage()
        _collect(
            root,
            client,
            usage,
            content_reader,
            deadline=None if deadline_in is None else clock.now + deadline_in,
        )
        later.append(usage)
    assert _raws(root) == []
    usages = [first, *later]
    return (
        sum(u.input_tokens for u in usages),
        sum(u.output_tokens for u in usages),
        sum(u.estimated_cost_usd for u in usages),
    )


def test_a_spilled_batch_collected_across_a_trip_is_booked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
) -> None:
    booked = {}
    for name, trip in (("plain", False), ("trip", True)):
        with monkeypatch.context() as patch:
            _patch_uids(patch)
            patch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / f"{name}-cache"))
            root = _seed_root(tmp_path, name, _CONTENTS)
            booked[name] = _spilled_then_collected(root, patch, content_reader, trip=trip)
            records = spend.read_reservation_ledger(_store_over(root))
            settled = [r["batch_id"] for r in records if r["state"] == "settled"]
            reserved = [r["batch_id"] for r in records if r["state"] == "reserved"]
            assert sorted(settled) == sorted(reserved)  # each settled exactly once
            assert spend.outstanding_reservations(_store_over(root)) == []

    assert booked["trip"] == pytest.approx(booked["plain"])
    assert booked["plain"][0] > 0 and booked["plain"][2] > 0


@pytest.mark.parametrize(
    ("share", "seconds", "expected"),
    [(None, 2000.0, librarian.EXIT_GRACEFUL_PARTIAL), (0.5, 600.0, 0)],
    ids=["run-deadline", "entity-share"],
)
def test_a_parse_loop_trip_through_run_costs_no_extra_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    share: float | None,
    seconds: float,
    expected: int,
) -> None:
    root, clock, client = _run_setup(tmp_path, monkeypatch)
    if share is not None:
        monkeypatch.setattr(librarian, "librarian_entity_runtime_share", lambda c=None: share)
    real = batch.parse_tier2_entities
    clock.slow(monkeypatch, "parse_tier2_entities", seconds)

    with caplog.at_level(logging.INFO):
        rc = _run(root, max_runtime=1000)

    assert rc == expected
    reason = "reason=deadline" if share is None else "reason=batch-in-flight"
    assert reason in _summaries(caplog)[0]
    monkeypatch.setattr(batch, "parse_tier2_entities", real)

    assert _run(root, max_runtime=1000) == 0
    assert _raws(root) == []
    # The totals of a run with no trip: one request per file in each tier.
    assert len(_requests(client, "t2-")) == 5
    assert len(_requests(client, "t3-")) == 5


_MERGE_ANCHOR = "Original body line."


def _anchored_responder(params: dict[str, Any]) -> str:
    """The scripted responder, with an anchored op for the patch merge."""
    user = params["messages"][0]["content"]
    if "## Existing page content" in user:
        if "Return a JSON object of anchored edit operations" not in user:
            return "# Acme Corp\n\nRewritten overnight line.\n\nMerged by full merge."
        return json.dumps(
            {"ops": [{"op": "insert_after", "anchor": _MERGE_ANCHOR, "text": " Merged."}]}
        )
    return _scripted_responder(params)


@pytest.mark.parametrize("sync_available", [True, False], ids=["full-merge", "no-sync"])
def test_an_anchor_that_no_longer_matches_takes_the_full_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, sync_available: bool
) -> None:
    _patch_uids(monkeypatch)
    root = _seed_root(
        tmp_path, "a", ["Acme Corp shipped a WidgetZ gadget.\n"], with_acme=True
    )
    client = _FakeClient(_anchored_responder, allow_sync=sync_available)
    writer = _FakeClient(_anchored_responder, allow_sync=sync_available, never_end=True)
    writer.batches.submitted.append([])
    _apply(
        root,
        client,
        TokenUsage(),
        content_reader,
        deadline=time.monotonic() - 1,
        write_client=writer,
    )
    writer.batches._never_end = False
    acme = root / "wiki" / "acme1234-acme-corp.md"
    acme.write_text(
        acme.read_text(encoding="utf-8").replace(_MERGE_ANCHOR, "Rewritten overnight line."),
        encoding="utf-8",
    )
    edited = acme.read_text(encoding="utf-8")

    out = _collect(root, client, TokenUsage(), content_reader, write_client=writer)

    if sync_available:
        (call,) = writer.sync_calls
        assert "Rewritten overnight line." in call["messages"][0]["content"]
        assert "Merged by full merge." in acme.read_text(encoding="utf-8")
        assert _raws(root) == []
    else:
        assert len(out.failed_refs) == 1
        assert acme.read_text(encoding="utf-8") == edited
        assert len(_raws(root)) == 1
        assert _widget_pages(root) == []


def test_sigterm_during_the_collect_keeps_the_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, clock, client = _run_setup(tmp_path, monkeypatch)
    real = batch.remove_file
    clock.slow(monkeypatch, "remove_file", 2000.0)
    assert _run(root, max_runtime=1000) == librarian.EXIT_GRACEFUL_PARTIAL
    calls: list[Path] = []

    def interrupted(path: Path) -> None:
        calls.append(path)
        if len(calls) == 2:
            os.kill(os.getpid(), signal.SIGTERM)
        real(path)

    monkeypatch.setattr(batch, "remove_file", interrupted)

    # The summary must already be written when the snapshot starts.
    at_snapshot: list[int] = []
    real_open = librarian.open_history_store

    def watching_open(*args: Any, **kwargs: Any) -> Any:
        opened = real_open(*args, **kwargs)

        class _Watched:
            def __getattr__(self, name: str) -> Any:
                return getattr(opened, name)

            def snapshot(self, message: str) -> Any:
                if "interrupted" in message:
                    at_snapshot.append(len(_summaries(caplog)))
                return opened.snapshot(message)

        return _Watched()

    monkeypatch.setattr(librarian, "open_history_store", watching_open)

    def _sentinel(signum: int, frame: object) -> None:
        raise AssertionError("run() installed no handler")

    prev = signal.signal(signal.SIGTERM, _sentinel)
    caplog.clear()
    try:
        with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as excinfo:
            _run(root, install_signal_handlers=True)
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert excinfo.value.code == librarian.EXIT_EXTERNAL_KILL
    (summary,) = _summaries(caplog)
    assert "reason=interrupted signal=15" in summary
    assert at_snapshot == [1]
    (handle,) = batch_state.load(_cache()).values()
    assert len(handle.refs) == 2  # four were held: one done, one mid-write
    assert len(_requests(client, "t2-")) == 5


def test_totals_from_the_collect_phase_are_added_to_the_new_cohort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    batch_state.record_handle(
        _cache(), batch_id="b-old", knob="classify", refs={}
    )
    counts = ("degraded", "truncated", "oversize_log_demoted", "type_rejected")
    monkeypatch.setattr(
        batch,
        "collect_pending_batches",
        lambda *a, **k: batch.BatchCollectResult(**{n: 1 for n in counts}),
    )
    monkeypatch.setattr(
        batch,
        "process_batch_run",
        lambda *a, **k: batch.BatchRunResult(**{n: 2 for n in counts}),
    )

    with caplog.at_level(logging.INFO):
        _run(root)

    (summary,) = _summaries(caplog)
    for name in counts:
        assert f" {name}=3 " in summary


def test_the_finalize_pass_reads_the_store_once_and_writes_once_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
) -> None:
    root, _clock = _setup(tmp_path, monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False)
    reads: list[int] = []
    writes: list[int] = []
    for name, seen in (("load", reads), ("_save", writes)):
        real = getattr(batch_state, name)

        def counted(*args: Any, _real: Any = real, _seen: list[int] = seen) -> Any:
            _seen.append(1)
            return _real(*args)

        monkeypatch.setattr(batch_state, name, counted)

    _apply(root, client, TokenUsage(), content_reader, deadline=None)

    # Fixed cost: per batch, one write when the API accepts it and one when its
    # results arrive (athenaeum#4188; the write batch's first write also narrows
    # the classify handle), plus the one read of the finalize pass.
    assert len(reads) == 5
    assert len(writes) == 4 + len(_CONTENTS)
