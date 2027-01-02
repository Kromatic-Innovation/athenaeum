# SPDX-License-Identifier: Apache-2.0
"""A pending batch that cannot be collected is backed off and reported (athenaeum#4189)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from athenaeum import batch, batch_state, batch_transport, librarian
from athenaeum._retry import TransientAPIError
from athenaeum.spend import BATCH_RETENTION_DAYS
from tests.test_4188_batch_money_gaps import (
    _expire_backoff,
    _slow_batches,
    _summary,
)
from tests.test_4188_batch_orphan_spend import _quick_polls, _reservations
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


class _Status(Exception):
    """An API error carrying only its HTTP status."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def _failing_retrieve(calls: list[str], status: int = 400) -> Any:
    def retrieve(batch_id: str) -> Any:
        calls.append(batch_id)
        raise _Status(status)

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
    codes, polled = [], []
    for _ in range(runs):
        before = len(calls)
        codes.append(_run(root))
        polled.append(len(calls) > before)

    assert 0 < len(calls) < runs
    # athenaeum#4192: only a run that polled reports a failed poll.
    assert codes == [librarian.EXIT_GRACEFUL_PARTIAL if p else 0 for p in polled]
    handle = _handle()
    assert handle.failed_attempts == len(calls)
    assert handle.last_failure == "retrieve-error(_Status)"
    assert handle.lease_active()  # a skipped attempt must not free the files
    assert len(_raws(root)) == 5


def _age_failures(days: float) -> None:
    """Move the stored first failure *days* into the past."""
    path = batch_state.store_path(_cache())
    document = json.loads(path.read_text(encoding="utf-8"))
    then = datetime.now(timezone.utc) - timedelta(days=days)
    for entry in document["handles"].values():
        entry["first_failed_at"] = then.strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(document), encoding="utf-8")


def _failing_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> tuple[Path, Any, Any, list[str]]:
    """A pending batch that has failed twice, with the report threshold at 2."""
    root, client, real_retrieve, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "2")
    for number in (1, 2):
        _expire_backoff()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            _run(root)
        assert ("failing_batches=" in _summary(caplog)) is (number >= 2)
    return root, client, real_retrieve, calls


def test_a_failing_batch_is_retired_after_the_bound_and_never_collected_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client, real_retrieve, calls = _failing_batch(tmp_path, monkeypatch, caplog)
    batch_id = _handle().batch_id
    _age_failures(3.5)
    _expire_backoff()

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _run(root)

    assert f"retired_batches={batch_id}:3:retrieve-error(_Status)" in _summary(
        caplog
    )
    # Its files were claimed again by the same run, under a new batch.
    assert batch_id not in batch_state.load(_cache())
    reserved, settled = _reservations(root)
    assert reserved[batch_id] == settled[batch_id] == 1
    assert not (root / "wiki" / "_pending_questions.md").exists()

    asked: list[str] = []
    monkeypatch.setattr(
        client.batches,
        "retrieve",
        lambda made: asked.append(made) or real_retrieve(made),
    )
    for _ in range(4):
        if batch_state.load(_cache()):
            _expire_backoff()
        _run(root)
    assert batch_id not in asked
    assert _raws(root) == [] and not batch_state.load(_cache())
    pages = [
        page.read_text(encoding="utf-8")
        for page in (root / "wiki").glob("*.md")
        if not page.name.startswith("_")
    ]
    for letter in "ABCDE":  # each file compiled, and only once
        assert sum(f"Widget{letter}" in page for page in pages) == 1


def test_a_failing_batch_is_kept_before_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _client, _real, _calls = _failing_batch(tmp_path, monkeypatch, caplog)
    batch_id = _handle().batch_id
    _age_failures(2.5)
    _expire_backoff()

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _run(root)

    assert "retired_batches=" not in _summary(caplog)
    assert _handle().batch_id == batch_id


def test_a_poll_that_answers_in_between_starts_the_count_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client, real_retrieve, calls = _failing_batch(tmp_path, monkeypatch, caplog)
    batch_id = _handle().batch_id
    _age_failures(10)
    _expire_backoff()
    monkeypatch.setattr(client.batches, "retrieve", _still_running(real_retrieve))
    _run(root)
    assert (_handle().failed_attempts, _handle().first_failed_at) == (0, None)

    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    _run(root)

    assert _handle().batch_id == batch_id
    assert _handle().failed_attempts == 1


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


def _age_submission(days: float) -> None:
    path = batch_state.store_path(_cache())
    document = json.loads(path.read_text(encoding="utf-8"))
    then = datetime.now(timezone.utc) - timedelta(days=days)
    for entry in document["handles"].values():
        entry["submitted_at"] = then.strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(document), encoding="utf-8")


def _fail(root: Path, client: Any, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve([], status))
    _expire_backoff()
    _run(root)


@pytest.mark.parametrize("status", [401, 402, 403, 408, 429, 500, 503, 529])
def test_each_such_status_says_nothing_about_the_batch(status: int) -> None:
    """The one question that can retire a batch; whole rounds of four statuses are below."""
    from athenaeum.batch import _is_about_the_batch

    assert not _is_about_the_batch(_Status(status))
    assert _is_about_the_batch(_Status(404))


# The two statuses that are reported as refused credentials, a limit on requests, and an outage.
@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_an_unreachable_api_never_retires_and_the_batch_is_collected_later(
    status: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root, client, real_retrieve, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "2")
    batch_id = _handle().batch_id
    for _ in range(4):
        _fail(root, client, monkeypatch, status)
    _age_submission(3.5)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        _fail(root, client, monkeypatch, status)
    assert f"failing_batches={batch_id}:5:" in _summary(caplog)
    assert (_handle().batch_id, _handle().batch_failures) == (batch_id, 0)
    refused = "refused the credentials" in caplog.text
    assert refused is (status in (401, 403))

    submits: list[Any] = []
    real_create = client.batches.create
    monkeypatch.setattr(
        client.batches,
        "create",
        lambda *a, **k: submits.append(k) or real_create(*a, **k),
    )
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    _expire_backoff()
    assert _run(root) == 0
    assert _raws(root) == []
    assert batch_id not in batch_state.load(_cache())
    # Only the next knob's batch may be submitted: the files are not reclassified.
    classify = [s for s in submits if "t2-" in str(s)]
    assert classify == []


def test_only_failures_about_the_batch_count_toward_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, _calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", "2")
    batch_id = _handle().batch_id
    for _ in range(4):
        _fail(root, client, monkeypatch, 503)
    _fail(root, client, monkeypatch, 400)
    _age_failures(3.5)
    assert (_handle().failed_attempts, _handle().batch_failures) == (5, 1)
    _fail(root, client, monkeypatch, 503)
    assert _handle().batch_id == batch_id

    _fail(root, client, monkeypatch, 400)

    assert batch_id not in batch_state.load(_cache())


def test_a_batch_the_api_does_not_know_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, _calls = _stuck_batch(tmp_path, monkeypatch)
    batch_id = _handle().batch_id

    _fail(root, client, monkeypatch, 404)

    assert batch_id not in batch_state.load(_cache())


@pytest.mark.parametrize(
    ("error", "about_batch"),
    [
        (_Status(400), True),
        (_Status(410), True),
        (ValueError("bad JSON line"), True),
        (UnicodeEncodeError("ascii", "k\u00e9y", 1, 2, "non-ASCII key"), False),
        (KeyError("result"), True),
        (anthropic.AnthropicError("no results_url"), True),
        (anthropic.APIConnectionError(request=httpx.Request("GET", "http://x")), False),
        (anthropic.APITimeoutError(request=httpx.Request("GET", "http://x")), False),
        (TransientAPIError(5, RuntimeError("overloaded")), False),
        (OSError("reset"), False),
        (RuntimeError("anything else"), False),
    ],
)
def test_which_errors_say_something_about_the_batch(
    error: Exception, about_batch: bool
) -> None:
    assert batch._is_about_the_batch(error) is about_batch
    wrapped = batch_transport.BatchExecutionError("batch results failed")
    wrapped.__cause__ = error
    assert batch._is_about_the_batch(wrapped) is about_batch


def test_one_failure_past_the_age_bound_does_not_retire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    _run(root)
    batch_id = _handle().batch_id
    _age_failures(4)
    _expire_backoff()

    _run(root)  # the second failure; the default threshold is higher

    assert _handle().batch_id == batch_id


def _record(cache: Path, now: datetime, **kwargs: Any) -> batch_state.PendingBatch:
    batch_state.mark_in_flight(cache, "b1", now=now, **kwargs)
    return batch_state.load(cache)["b1"]


def test_failure_state_survives_repeats_and_clears_on_collect(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    batch_state.record_handle(tmp_path, batch_id="b1", knob="classify", refs={})
    failed = {"poll_failed": True, "failure": "x", "about_batch": True}
    first = _record(tmp_path, start, **failed)
    assert first.next_attempt_at is None  # no wait after the first failure
    second = _record(tmp_path, start + timedelta(days=1), **failed)
    assert second.first_failed_at == first.first_failed_at
    assert second.next_attempt_at is not None

    batch_state.mark_collected(tmp_path, "b1")

    done = batch_state.load(tmp_path)["b1"]
    assert (done.failed_attempts, done.batch_failures) == (0, 0)
    assert done.first_failed_at is None and done.next_attempt_at is None
    assert done.last_failure in (None, "") and not done.poll_failed


def test_the_backoff_schedule() -> None:
    assert [batch_state.backoff_seconds(n) / 3600 for n in range(9)] == [
        0, 0, 1, 2, 4, 8, 16, 20, 20
    ]


def test_a_clock_moved_backwards_does_not_hold_a_batch_back(tmp_path: Path) -> None:
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    earlier = start - timedelta(days=30)
    batch_state.record_handle(tmp_path, batch_id="b1", knob="classify", refs={})
    failed = {"poll_failed": True, "failure": "x", "about_batch": True}
    _record(tmp_path, start, **failed)
    waiting = _record(tmp_path, start, **failed)
    assert waiting.backing_off(start)
    assert not waiting.backing_off(earlier)

    again = _record(tmp_path, earlier, **failed)

    assert again.first_failed_at.startswith("2026-05-02")


def test_a_batch_left_unpolled_for_an_orphan_is_not_a_failed_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client, _real, calls = _stuck_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(client.batches, "retrieve", _failing_retrieve(calls))
    _run(root)
    held = {f"sessions/{path.name}" for path in _raws(root)}
    monkeypatch.setattr(batch, "orphaned_refs", lambda *a, **k: held)
    _expire_backoff()

    assert _run(root) == 0
    assert _handle().poll_failed is True
