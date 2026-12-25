# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#4188 -- a batch interrupted at the wrong moment.

A submitted batch is paid for, so every way a run can stop must leave something
a later run collects or retires, and the cost of a collected batch must reach
the spend ledger exactly once. A "kill" is a ``BaseException`` raised at the
kill point, which skips every ``except Exception`` on the way out; one test uses
a real SIGKILL in a subprocess.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, batch_state, librarian, spend
from tests.test_batch_deadline_4159 import (
    _cache,
    _raws,
    _requests,
    _run,
    _run_setup,
    _widget_pages,
)
from tests.test_batch_mode import (
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)


class _Killed(BaseException):
    """The process stopped here."""


def _die(*args: Any, **kwargs: Any) -> Any:
    raise _Killed


def _quick_polls(monkeypatch: pytest.MonkeyPatch, *, timeout: float | None = None) -> None:
    """No real waiting between polls, through ``run()``."""
    monkeypatch.setitem(batch.process_batch_run.__kwdefaults__, "sleep", lambda s: None)
    monkeypatch.setitem(batch.collect_pending_batches.__kwdefaults__, "sleep", lambda s: None)
    if timeout is not None:
        monkeypatch.setitem(batch.execute_batch.__kwdefaults__, "timeout", timeout)


def _ledger() -> list[dict[str, Any]]:
    return spend.read_ledger(spend.resolve_ledger_path(None))


def _booked_tokens() -> int:
    """Batch input tokens in the spend ledger: the measure of "booked once"."""
    return sum(r["batch_input_tokens"] for r in _ledger())


def _batch_entries() -> Counter[str]:
    return Counter(b for r in _ledger() for b in r.get("batch_ids", []))


def _reservations(root: Path) -> tuple[Counter[str], Counter[str]]:
    records = spend.read_reservation_ledger(_store_over(root))
    return (
        Counter(r["batch_id"] for r in records if r["state"] == "reserved"),
        Counter(r["batch_id"] for r in records if r["state"] == "settled"),
    )


def _assert_settled_and_booked_once(root: Path, client: _FakeClient) -> None:
    """Every batch: one reservation, one settlement, one spend entry, full cost."""
    ids = [f"msgbatch_{i + 1}" for i in range(len(client.batches.submitted))]
    # Each fake result bills the same, so the total counts the requests booked.
    requests = sum(len(s) for s in client.batches.submitted)
    assert _booked_tokens() == requests * _per_request_tokens(client)
    reserved, settled = _reservations(root)
    assert reserved == Counter(ids)
    assert settled == Counter(ids)
    assert _batch_entries() == Counter(ids)
    assert spend.outstanding_reservations(_store_over(root)) == []


def _per_request_tokens(client: _FakeClient) -> int:
    (entry, *_rest) = list(client.batches.results("msgbatch_1"))
    return entry.result.message.usage.input_tokens


def _assert_done(root: Path, client: _FakeClient) -> None:
    assert _raws(root) == []
    assert batch_state.load(_cache()) == {}
    assert len(_widget_pages(root)) == 5
    assert len(_requests(client, "t2-")) == 5  # nothing submitted twice
    assert len(_requests(client, "t3-")) == 5


def test_a_normal_run_reserves_settles_and_books_each_batch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)

    assert _run(root) == 0

    _assert_done(root, client)
    _assert_settled_and_booked_once(root, client)
    assert len(_ledger()) == 1  # one row for the run, as before


# ---------------------------------------------------------------------------
# Window 1: the run stops while a batch is in flight
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_a_kill_during_the_poll_is_collected_without_a_second_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch)
    real_create = client.batches.create
    real_retrieve = client.batches.retrieve
    slow = "t2-" if knob == "classify" else "t3-"

    def create(*, requests: list[dict[str, Any]]) -> Any:
        made = real_create(requests=requests)
        if requests[0]["custom_id"].startswith(slow):
            made.processing_status = "in_progress"
        return made

    monkeypatch.setattr(client.batches, "create", create)
    monkeypatch.setattr(client.batches, "retrieve", _die)

    with pytest.raises(_Killed):
        _run(root)

    handles = batch_state.load(_cache())
    held = [r.ref for h in handles.values() for r in h.refs.values()]
    assert len(held) == len(set(held)) == 5  # each file is held by exactly one handle
    assert [h.phase for h in handles.values() if h.knob == knob] == ["submitted"]

    # Run 2 finds it still in flight: it waits, and submits nothing again.
    monkeypatch.setattr(client.batches, "create", real_create)
    client.batches._never_end = True
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    submitted = len(client.batches.submitted)
    assert _run(root) == 0
    assert len(client.batches.submitted) == submitted

    client.batches._never_end = False
    assert _run(root) == 0

    _assert_done(root, client)
    _assert_settled_and_booked_once(root, client)


@pytest.mark.parametrize("failure", ["poll-error", "poll-timeout"])
@pytest.mark.parametrize("knob", ["classify", "write"])
def test_a_failed_poll_keeps_the_handle_and_is_settled_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str, failure: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    real_create = client.batches.create
    real_retrieve = client.batches.retrieve
    slow = "t2-" if knob == "classify" else "t3-"

    def create(*, requests: list[dict[str, Any]]) -> Any:
        made = real_create(requests=requests)
        if requests[0]["custom_id"].startswith(slow):
            made.processing_status = "in_progress"
        return made

    def retrieve(batch_id: str) -> Any:
        if failure == "poll-error":
            raise RuntimeError("poll refused")
        made = real_retrieve(batch_id)
        made.processing_status = "in_progress"
        return made

    monkeypatch.setattr(client.batches, "create", create)
    monkeypatch.setattr(client.batches, "retrieve", retrieve)

    assert _run(root) == 0  # the files are in flight, not failed

    (handle,) = [h for h in batch_state.load(_cache()).values() if h.knob == knob]
    assert len(handle.refs) == 5
    assert handle.batch_id in _reservations(root)[0]
    assert handle.batch_id not in _reservations(root)[1]  # kept for collection

    monkeypatch.setattr(client.batches, "create", real_create)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    assert _run(root) == 0

    _assert_done(root, client)
    _assert_settled_and_booked_once(root, client)


def test_a_kill_between_the_submit_and_the_handle_counts_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one window local state cannot close: the batch id is not yet written.

    The files are submitted again. Nothing is reserved for the lost batch and
    nothing is counted twice.
    """
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    real = batch_state.record_handle
    monkeypatch.setattr(batch_state, "record_handle", _die)
    with pytest.raises(_Killed):
        _run(root)
    monkeypatch.setattr(batch_state, "record_handle", real)
    assert _reservations(root) == (Counter(), Counter())

    assert _run(root) == 0

    assert len(_requests(client, "t2-")) == 10  # resubmitted
    assert _batch_entries() == Counter({"msgbatch_2": 1, "msgbatch_3": 1})
    assert spend.outstanding_reservations(_store_over(root)) == []


# ---------------------------------------------------------------------------
# Window 2: the run stops after results are collected, before the spend record
# ---------------------------------------------------------------------------


def _kill_at(monkeypatch: pytest.MonkeyPatch, point: str) -> tuple[Any, str]:
    """Arm a kill at *point*; returns what to restore."""
    target: Any
    if point == "after-results-before-settlement":
        target, name = spend, "record_settlement"
    elif point == "after-settlement-before-mark":
        target, name = batch_state, "mark_collected"
    elif point == "during-the-apply":
        target, name = batch, "tier3_entity_from_response"
    elif point == "all-applied-before-the-ledger":
        target, name = spend, "record_spend_per_knob_provider"
    else:  # after-the-ledger
        target, name = librarian.RunContext, "export_run_stats"
    real = getattr(target, name)
    monkeypatch.setattr(target, name, _die)
    return (target, real), name


@pytest.mark.parametrize(
    "point",
    [
        "after-results-before-settlement",
        "after-settlement-before-mark",
        "during-the-apply",
        "all-applied-before-the-ledger",
        "after-the-ledger",
    ],
)
def test_a_kill_after_collection_books_each_batch_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    (target, real), name = _kill_at(monkeypatch, point)
    with pytest.raises(_Killed):
        _run(root)
    monkeypatch.setattr(target, name, real)

    _run(root)
    booked = _booked_tokens()
    _run(root)  # a third run books nothing more

    assert _booked_tokens() == booked
    # Files the kill caught mid-write are claimed again and submit again; every
    # batch that was submitted is still reserved, settled and booked once.
    _assert_settled_and_booked_once(root, client)
    assert _raws(root) == []


@pytest.mark.parametrize("point", ["before-mark", "during-the-apply"])
def test_a_signal_that_wrote_the_ledger_is_not_booked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """The interrupt handler writes the row itself; the handle is still there."""
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    target, name = (
        (batch_state, "mark_collected")
        if point == "before-mark"
        else (batch, "remove_file")
    )
    real = getattr(target, name)

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, interrupted)

    def _sentinel(signum: int, frame: object) -> None:
        raise AssertionError("run() installed no handler")

    prev = signal.signal(signal.SIGTERM, _sentinel)
    try:
        with pytest.raises(SystemExit):
            _run(root, install_signal_handlers=True)
    finally:
        signal.signal(signal.SIGTERM, prev)
    monkeypatch.setattr(target, name, real)
    assert _booked_tokens() > 0  # the handler did write it

    _run(root)
    _run(root)

    _assert_settled_and_booked_once(root, client)
    assert _raws(root) == []


def test_results_that_fail_partway_are_booked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    real = client.batches.results

    def partway(batch_id: str) -> Any:
        for i, entry in enumerate(real(batch_id)):
            if i == 3:
                raise RuntimeError("stream dropped")
            yield entry

    monkeypatch.setattr(client.batches, "results", partway)
    assert _run(root) == 0
    assert _booked_tokens() == 0
    monkeypatch.setattr(client.batches, "results", real)

    assert _run(root) == 0

    _assert_done(root, client)
    _assert_settled_and_booked_once(root, client)


_CHILD = """
import json, os, signal, sys
from pathlib import Path
import anthropic
import pytest
from athenaeum import librarian, spend
from tests import test_batch_mode as bm
from tests.test_batch_deadline_4159 import _run

root, dump = Path(sys.argv[1]), Path(sys.argv[2])
client = bm._FakeClient(bm._scripted_responder, allow_sync=False)
real = client.batches.create

def create(*, requests):
    made = real(requests=requests)
    dump.write_text(json.dumps(client.batches.submitted))
    return made

client.batches.create = create
anthropic.Anthropic = lambda **kw: client
monkeypatch = pytest.MonkeyPatch()
bm._patch_uids(monkeypatch)
spend.record_spend_per_knob_provider = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
bm._STACKS.append((__import__("contextlib").ExitStack(), {}))
_run(root)
"""


def test_a_sigkill_before_the_spend_record_is_booked_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    dump = tmp_path / "submitted.json"
    repo = Path(__file__).resolve().parent.parent
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(repo)]),
    }

    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(root), str(dump)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert child.returncode == -signal.SIGKILL, child.stderr[-4000:]
    assert _ledger() == []
    client.batches.submitted = json.loads(dump.read_text())

    assert _run(root) == 0

    assert _raws(root) == []
    _assert_settled_and_booked_once(root, client)


@pytest.mark.parametrize("alive", [True, False], ids=["still-running", "exited"])
def test_a_settlement_is_replayed_only_once_its_process_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alive: bool
) -> None:
    """A second knowledge base may share the cache dir while its run is live."""
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    other = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                             stdin=subprocess.PIPE)
    try:
        if not alive:
            other.communicate()
        assert spend.record_settlement(
            _store_over(root),
            batch_id="b-other",
            knob="write",
            actual_input_tokens=7,
            actual_output_tokens=1,
            actual_usd=0.1,
            booking={
                "pid": other.pid,
                "tokens": [{"model": "claude-sonnet-5", "input": 7, "output": 1}],
            },
            cache_dir=_cache(),
        )

        batch.reconcile_batch_spend(_store_over(root), config=None)
        batch.reconcile_batch_spend(_store_over(root), config=None)

        assert _booked_tokens() == (0 if alive else 7)
    finally:
        other.communicate()


# ---------------------------------------------------------------------------
# A reservation with no handle
# ---------------------------------------------------------------------------


def _reserve(root: Path, batch_id: str, *, age_days: float) -> None:
    assert spend.record_reservation(
        _store_over(root),
        batch_id=batch_id,
        knob="write",
        est_input_tokens=1000,
        est_output_tokens=100,
        est_usd=1.5,
        cache_dir=_cache(),
        now=datetime.now(timezone.utc) - timedelta(days=age_days),
    )


def test_an_old_reservation_with_no_handle_stops_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _reserve(root, "b-old", age_days=batch.BATCH_RETENTION_DAYS + 1)
    _reserve(root, "b-young", age_days=1)
    _reserve(root, "b-held", age_days=batch.BATCH_RETENTION_DAYS + 1)
    batch_state.record_handle(_cache(), batch_id="b-held", knob="write", refs={})
    for path in _raws(root):
        path.unlink()

    with caplog.at_level(logging.WARNING):
        _run(root)

    left = {r["batch_id"] for r in spend.outstanding_reservations(_store_over(root))}
    assert "b-old" not in left
    assert {"b-young", "b-held"} <= left
    assert any(
        "b-old" in r.getMessage() and "retention" in r.getMessage() for r in caplog.records
    )


def test_an_expired_reservation_does_not_trip_the_preflight_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands check the per-day limit before any run has closed it."""
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "1.0")
    check = lambda: spend.per_day_limit_reached(  # noqa: E731
        provider="api", config=None, store=_store_over(root), cache_dir=_cache()
    )
    _reserve(root, "b-old", age_days=batch.BATCH_RETENTION_DAYS + 1)
    assert check() is None

    _reserve(root, "b-young", age_days=1)  # counter-example: this one counts
    assert check() is not None


def test_a_file_that_failed_assembly_is_not_in_the_write_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch)
    real_params = batch.tier3_create_params
    calls: list[int] = []

    def fails_once(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("assembly failed")
        return real_params(*args, **kwargs)

    real_create = client.batches.create
    real_retrieve = client.batches.retrieve

    def create(*, requests: list[dict[str, Any]]) -> Any:
        made = real_create(requests=requests)
        if requests[0]["custom_id"].startswith("t3-"):
            made.processing_status = "in_progress"
        return made

    monkeypatch.setattr(batch, "tier3_create_params", fails_once)
    monkeypatch.setattr(client.batches, "create", create)
    monkeypatch.setattr(client.batches, "retrieve", _die)
    with pytest.raises(_Killed):
        _run(root)

    (handle,) = [h for h in batch_state.load(_cache()).values() if h.knob == "write"]
    assert set(handle.work["files"]) == {r.ref for r in handle.refs.values()}
    assert len(handle.refs) == 4

    monkeypatch.setattr(batch, "tier3_create_params", real_params)
    monkeypatch.setattr(client.batches, "create", real_create)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    _run(root)

    assert len(_widget_pages(root)) >= 4
    assert _batch_entries()[handle.batch_id] == 1
