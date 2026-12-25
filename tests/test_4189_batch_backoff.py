# SPDX-License-Identifier: Apache-2.0
"""A pending batch that cannot be collected is backed off and reported (athenaeum#4189)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import batch, batch_state, librarian
from athenaeum.spend import BATCH_RETENTION_DAYS
from tests.test_4188_batch_money_gaps import (
    _expire_backoff,
    _refuse_poll,
    _slow_batches,
    _summary,
)
from tests.test_4188_batch_orphan_spend import _quick_polls
from tests.test_batch_deadline_4159 import _cache, _raws, _run, _run_setup
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)


def _stuck_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Any, Any, list[str]]:
    """One classify batch left pending; returns the retrieve calls made later."""
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    _create, real_retrieve = _slow_batches(client, monkeypatch, "t2-")
    monkeypatch.setattr(client.batches, "retrieve", _still_running(real_retrieve))
    assert _run(root) == librarian.EXIT_GRACEFUL_PARTIAL  # the in-run poll times out
    calls: list[str] = []
    return root, client, real_retrieve, calls


def _still_running(real_retrieve: Any) -> Any:
    def retrieve(batch_id: str) -> Any:
        made = real_retrieve(batch_id)
        return SimpleNamespace(id=made.id, processing_status="in_progress")

    return retrieve


def _failing_retrieve(calls: list[str]) -> Any:
    def retrieve(batch_id: str) -> Any:
        calls.append(batch_id)
        return _refuse_poll(batch_id)

    return retrieve


def _handle() -> batch_state.PendingBatch:
    (handle,) = batch_state.load(_cache()).values()
    return handle


def _questions(root: Path) -> str:
    path = root / "wiki" / "_pending_questions.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_a_timed_out_in_run_poll_is_not_a_failed_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stuck_batch(tmp_path, monkeypatch)
    assert _handle().failed_attempts == 0
    assert _handle().next_attempt_at is None


def test_consecutive_runs_retrieve_less_often_than_they_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))

    runs = 5
    for _ in range(runs):
        assert _run(root) == librarian.EXIT_GRACEFUL_PARTIAL

    assert 0 < len(calls) < runs
    handle = _handle()
    assert handle.failed_attempts == len(calls)
    assert handle.last_failure == "retrieve-error(RuntimeError)"
    assert handle.lease_active()  # a skipped attempt must not free the files
    assert len(_raws(root)) == 5


def test_repeated_failures_are_named_and_raised_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "2")

    for run_number in (1, 2, 3):
        _expire_backoff()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            _run(root)
        named = "failing_batches=" in _summary(caplog)
        assert named is (run_number >= 2)

    batch_id = _handle().batch_id
    assert f"failing_batches={batch_id}:3:retrieve-error(RuntimeError)" in _summary(caplog)
    assert _questions(root).count(f'Entity: "batch {batch_id}"') == 1


def test_the_decision_is_filed_by_a_run_given_plain_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "1")
    _expire_backoff()

    librarian.run(
        raw_store=root / "raw", wiki_store=root / "wiki", store=root, batch_mode=True
    )

    assert f'Entity: "batch {_handle().batch_id}"' in _questions(root)


def test_a_running_batch_is_no_failure_and_is_collected_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, real_retrieve, _calls = _stuck_batch(tmp_path, monkeypatch)

    for _ in range(3):
        _run(root)
    assert _handle().failed_attempts == 0
    assert _handle().next_attempt_at is None

    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    assert _run(root) == 0
    assert _raws(root) == []


def test_a_later_successful_poll_clears_the_failed_poll_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, real_retrieve, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    assert _run(root) == librarian.EXIT_GRACEFUL_PARTIAL
    assert _handle().poll_failed

    _expire_backoff()
    monkeypatch.setattr(client.batches, "retrieve", _still_running(real_retrieve))
    assert _run(root) == 0  # still running, not failing

    handle = _handle()
    assert not handle.poll_failed
    assert (handle.failed_attempts, handle.next_attempt_at) == (0, None)


def test_the_run_summary_counts_files_held_by_an_orphaned_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    held = f"sessions/{_raws(root)[0].name}"
    monkeypatch.setattr(batch, "orphaned_refs", lambda *a, **k: {held})

    with caplog.at_level(logging.INFO):
        _run(root)

    assert "orphan_held=1" in _summary(caplog)


@pytest.mark.parametrize("cadence", [timedelta(minutes=15), timedelta(days=1)])
def test_the_report_threshold_is_reached_well_inside_retention(
    tmp_path: Path, cadence: timedelta
) -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    batch_state.record_handle(
        tmp_path, batch_id="b1", knob="classify", refs={}, now=start
    )
    at = start
    attempts: list[datetime] = []
    while len(attempts) < 5:
        handle = batch_state.load(tmp_path)["b1"]
        if not handle.backing_off(at):
            attempts.append(at)
            batch_state.mark_in_flight(
                tmp_path, "b1", poll_failed=True, failure="x", now=at
            )
        at += cadence

    assert attempts[-1] - start < timedelta(days=BATCH_RETENTION_DAYS / 4)
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert gaps == sorted(gaps)


def test_a_malformed_count_in_the_store_reads_as_zero(tmp_path: Path) -> None:
    batch_state.record_handle(tmp_path, batch_id="b1", knob="classify", refs={})
    path = batch_state.store_path(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["handles"]["b1"].update(failed_attempts="many", runs_in_flight=None)
    path.write_text(json.dumps(document), encoding="utf-8")

    handle = batch_state.load(tmp_path)["b1"]
    assert (handle.failed_attempts, handle.runs_in_flight) == (0, 0)
