# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#4188 -- the money-accounting gaps around batch recovery.

Companion to ``test_4188_batch_orphan_spend.py``: exit codes and visibility, the
once-per-batch ledger write, a handle that cannot be written, and the guards
around the recovery sweep.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import batch, batch_state, librarian, spend
from athenaeum.librarian import run
from athenaeum.models import TokenUsage
from tests.test_4188_batch_orphan_spend import (
    _assert_settled_and_booked_once,
    _batch_entries,
    _booked_tokens,
    _die,
    _Killed,
    _ledger,
    _quick_polls,
    _reservations,
    _reserve,
)
from tests.test_batch_deadline_4159 import (
    _cache,
    _clean_env,
    _raws,
    _requests,
    _run,
    _run_setup,
    _setup,
    _widget_pages,
)
from tests.test_batch_mode import (
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _scripted_responder,
    _store_over,
)

_COUNTS = [{"model": "claude-sonnet-5", "input": 7, "output": 1}]


def _settlement(root: Path, batch_id: str, **kwargs: Any) -> None:
    assert spend.record_settlement(
        _store_over(root),
        batch_id=batch_id,
        knob="write",
        actual_input_tokens=7,
        actual_output_tokens=1,
        actual_usd=0.1,
        booking={"tokens": _COUNTS, "run_type": "answers"},
        cache_dir=_cache(),
        **kwargs,
    )


def _sweep(root: Path, **kwargs: Any) -> None:
    batch.reconcile_batch_spend(_store_over(root), config=None, **kwargs)


def _slow_batches(
    client: _FakeClient, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> tuple[Any, Any]:
    """Batches of *prefix* requests are still running when the submit returns."""
    real_create = client.batches.create
    real_retrieve = client.batches.retrieve

    def create(*, requests: list[dict[str, Any]]) -> Any:
        made = real_create(requests=requests)
        if requests[0]["custom_id"].startswith(prefix):
            made.processing_status = "in_progress"
        return made

    monkeypatch.setattr(client.batches, "create", create)
    return real_create, real_retrieve


def _refuse_poll(batch_id: str) -> Any:
    raise RuntimeError("poll refused")


def _expire_backoff() -> None:
    """Make every handle's next attempt due (athenaeum#4189 backs failures off)."""
    path = batch_state.store_path(_cache())
    document = json.loads(path.read_text(encoding="utf-8"))
    for handle in document["handles"].values():
        handle.pop("next_attempt_at", None)
    path.write_text(json.dumps(document), encoding="utf-8")


def _summary(caplog: pytest.LogCaptureFixture) -> str:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("librarian-run-summary")
    ][-1]


# ---------------------------------------------------------------------------
# Exit code and visibility
# ---------------------------------------------------------------------------


def test_consecutive_in_flight_runs_exit_75_and_say_how_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    _real_create, real_retrieve = _slow_batches(client, monkeypatch, "t2-")
    monkeypatch.setattr(client.batches, "retrieve", _refuse_poll)

    for run_number in (1, 2, 3):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            # athenaeum#4192: the third run is backing off, so it made no
            # poll that could fail.
            assert _run(root) == (
                librarian.EXIT_GRACEFUL_PARTIAL if run_number < 3 else 0
            )
        (handle,) = batch_state.load(_cache()).values()
        line = _summary(caplog)
        assert "reason=batch-in-flight" in line and "in_flight=5" in line
        assert f"in_flight_batches={handle.batch_id}:{run_number}@{handle.submitted_at}" in line

    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    _expire_backoff()
    assert _run(root) == 0  # counter-example: everything is done
    assert _raws(root) == []


# ---------------------------------------------------------------------------
# One spend row per batch
# ---------------------------------------------------------------------------


def test_a_sigterm_while_a_batch_is_being_booked_books_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    real = TokenUsage.add_batch_tokens
    fired: list[int] = []

    def interrupted(self: TokenUsage, *args: Any, **kwargs: Any) -> None:
        real(self, *args, **kwargs)
        booking = sys._getframe(2).f_code.co_name == "book_batch"
        if booking and sys._getframe(3).f_code.co_name == "_book_batch" and not fired:
            fired.append(1)
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(TokenUsage, "add_batch_tokens", interrupted)

    def _sentinel(signum: int, frame: object) -> None:
        raise AssertionError("run() installed no handler")

    prev = signal.signal(signal.SIGTERM, _sentinel)
    try:
        with pytest.raises(SystemExit):
            _run(root, install_signal_handlers=True)
    finally:
        signal.signal(signal.SIGTERM, prev)
    monkeypatch.setattr(TokenUsage, "add_batch_tokens", real)
    assert fired

    _run(root)
    _run(root)

    _assert_settled_and_booked_once(root, client)


def test_the_collecting_runs_later_row_leaves_out_a_swept_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep from another run may book a batch before its own run writes."""
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    usage = TokenUsage()
    usage.book_batch("b-shared", "write", _COUNTS)
    usage.add_tokens(100, 10, model="claude-sonnet-5", knob="resolve")
    _settlement(root, "b-shared")

    _sweep(root)
    assert spend.record_spend(usage, run_type="librarian", provider="api")

    assert _batch_entries() == Counter({"b-shared": 1})
    assert sum(r["input_tokens"] for r in _ledger()) == 107
    assert _booked_tokens() == 7


def test_two_sweeps_at_once_book_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _settlement(root, "b-race")
    barrier = threading.Barrier(2, timeout=20)
    real = batch._ledger_batch_ids

    def both_read_first() -> set[str]:
        got = real()
        barrier.wait()
        return got

    monkeypatch.setattr(batch, "_ledger_batch_ids", both_read_first)
    store = _store_over(root)
    errors: list[BaseException] = []

    def go() -> None:
        try:
            batch.reconcile_batch_spend(store, config=None)
        except BaseException as exc:  # noqa: BLE001 — reported below
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert errors == []
    assert _batch_entries() == Counter({"b-race": 1})


def test_the_ledger_lock_holds_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _settlement(root, "b-other-process")
    target = spend.resolve_ledger_path(None)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from athenaeum.storage import local\n"
            "with local.lock('spend_ledger_lock', override=sys.argv[1] + '.lock'):\n"
            "    print('held', flush=True)\n"
            "    sys.stdin.read()\n",
            str(target),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(batch.__file__).parents[1])},
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "held\n"
        sweeper = threading.Thread(target=_sweep, args=(root,))
        sweeper.start()
        sweeper.join(1.0)
        assert sweeper.is_alive()  # waiting for the other process
        assert _ledger() == []
    finally:
        holder.communicate()
    sweeper.join(30)
    assert _batch_entries() == Counter({"b-other-process": 1})


def test_a_mixed_provider_run_names_its_batches_on_their_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    usage = TokenUsage()
    usage.book_batch("b-split", "write", _COUNTS)
    usage.add_tokens(5, 5, model="claude-sonnet-5", knob="resolve")
    _settlement(root, "b-split")
    providers = {"write": "api", "resolve": "claude-cli"}

    assert spend.record_spend_per_knob_provider(
        usage,
        providers,
        {"write": "claude-sonnet-5", "resolve": "claude-sonnet-5"},
        run_type="librarian",
        default_provider="claude-cli",
    )
    _sweep(root)

    assert _batch_entries() == Counter({"b-split": 1})
    assert sum(r["input_tokens"] for r in _ledger()) == 12  # booked once


# ---------------------------------------------------------------------------
# A settlement no row names
# ---------------------------------------------------------------------------


def test_an_old_settlement_is_booked_dated_and_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    old = datetime.now(timezone.utc) - timedelta(days=batch.BATCH_RETENTION_DAYS + 40)
    _settlement(root, "b-old", now=old)

    _sweep(root)
    _sweep(root)

    (row,) = _ledger()
    assert row["batch_ids"] == ["b-old"] and row["booked_late"] is True
    assert row["run_type"] == "answers"
    assert row["ts"][:10] == old.date().isoformat()


@pytest.mark.parametrize("how", ["dry-run", "ledger-disabled"])
def test_the_sweep_books_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _settlement(root, "b-quiet")
    for path in _raws(root):
        path.unlink()

    if how == "dry-run":
        _run(root, dry_run=True)
    else:
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER_ENABLED", "false")
        _sweep(root)

    assert _ledger() == []
    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER_ENABLED", raising=False)
    _run(root)  # counter-example: a real run books it
    assert _batch_entries() == Counter({"b-quiet": 1})


def test_a_reservation_the_ledger_already_has_is_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _reserve(root, "b-booked", age_days=1)
    usage = TokenUsage()
    usage.book_batch("b-booked", "write", _COUNTS)
    assert spend.record_spend(usage, run_type="librarian", provider="api")

    _sweep(root)

    assert spend.outstanding_reservations(_store_over(root)) == []


def test_a_settled_batch_is_never_settled_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    reservation = batch._SpendReservation(
        store=_store_over(root), config=None, cache_dir=_cache()
    )
    for _ in range(2):
        reservation.settle_measured(batch_id="b-twice", knob="write", counts=_COUNTS)

    assert _reservations(root)[1] == Counter({"b-twice": 1})


@pytest.mark.parametrize(("age", "counts"), [(28.9, True), (29.1, False)])
def test_the_retention_boundary_for_a_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age: float, counts: bool
) -> None:
    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    _reserve(root, "b-edge", age_days=age)

    usd = spend.outstanding_reservation_usd(_store_over(root), cache_dir=_cache())
    listed = spend.counted_reservations(_store_over(root), cache_dir=_cache())

    assert (usd > 0, bool(listed)) == (counts, counts)


def test_athenaeum_spend_does_not_list_an_expired_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    root, _clock, _client = _run_setup(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    _reserve(root, "b-old", age_days=batch.BATCH_RETENTION_DAYS + 1)
    _reserve(root, "b-young", age_days=1)

    assert main(["spend", "--path", str(root), "--cache-dir", str(_cache()), "--json"]) == 0

    out = capsys.readouterr().out
    assert "b-young" in out and "b-old" not in out


# ---------------------------------------------------------------------------
# A handle that cannot be written
# ---------------------------------------------------------------------------


def _unwritable(monkeypatch: pytest.MonkeyPatch) -> Any:
    real = batch_state._save
    monkeypatch.setattr(batch_state, "_save", lambda cache_dir, handles: False)
    return real


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_an_unwritten_handle_cancels_the_batch_and_fails_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    prefix = "t2-" if knob == "classify" else "t3-"
    real_create, real_retrieve = _slow_batches(client, monkeypatch, prefix)
    monkeypatch.setattr(client.batches, "retrieve", _refuse_poll)
    real_record = batch_state.record_handle

    def unwritten(*args: Any, **kwargs: Any) -> Any:
        if kwargs["knob"] == knob:
            raise OSError("disk full")
        return real_record(*args, **kwargs)

    monkeypatch.setattr(batch_state, "record_handle", unwritten)

    assert _run(root) == 1

    cancelled = client.batches.cancelled
    assert len(cancelled) == 1
    assert cancelled[0] in _reservations(root)[1]
    assert spend.outstanding_reservations(_store_over(root)) == []

    monkeypatch.setattr(batch_state, "record_handle", real_record)
    monkeypatch.setattr(client.batches, "create", real_create)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    assert _run(root) == 0  # cancelled: nothing left to collect, so it resubmits
    assert _raws(root) == []


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_an_unwritten_handle_that_cannot_be_cancelled_is_found_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    prefix = "t2-" if knob == "classify" else "t3-"
    real_create, real_retrieve = _slow_batches(client, monkeypatch, prefix)
    monkeypatch.setattr(client.batches, "retrieve", _refuse_poll)

    def refused(batch_id: str) -> None:
        raise RuntimeError("cancel refused")

    monkeypatch.setattr(client.batches, "cancel", refused)
    real_record = batch_state.record_handle

    def unwritten(*args: Any, **kwargs: Any) -> Any:
        if kwargs["knob"] == knob:
            raise OSError("disk full")
        return real_record(*args, **kwargs)

    monkeypatch.setattr(batch_state, "record_handle", unwritten)
    assert _run(root) == 1
    monkeypatch.setattr(client.batches, "create", real_create)
    submitted = len(client.batches.submitted)

    # The handle store is still failing: the files stay claimed, not resubmitted.
    real_save = _unwritable(monkeypatch)
    monkeypatch.setattr(batch_state, "record_handle", real_record)
    _run(root)
    assert len(client.batches.submitted) == submitted

    monkeypatch.setattr(batch_state, "_save", real_save)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    assert _run(root) == 0

    assert _raws(root) == []
    assert len(_requests(client, "t2-")) == 5
    assert len(_requests(client, "t3-")) == 5
    _assert_settled_and_booked_once(root, client)


def test_a_classify_file_that_failed_assembly_is_not_in_the_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch)
    real_params = batch.tier2_request_params
    calls: list[int] = []

    def fails_once(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("assembly failed")
        return real_params(*args, **kwargs)

    monkeypatch.setattr(batch, "tier2_request_params", fails_once)
    _slow_batches(client, monkeypatch, "t2-")
    monkeypatch.setattr(client.batches, "retrieve", _die)
    with pytest.raises(_Killed):
        _run(root)

    (handle,) = batch_state.load(_cache()).values()
    assert len(handle.refs) == 4


# ---------------------------------------------------------------------------
# Kill points inside a collecting run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "point",
    ["before-settlement", "before-mark", "before-apply", "mid-apply", "before-ledger"],
)
@pytest.mark.parametrize("prefix", ["t2-", "t3-"])
def test_a_kill_in_the_collecting_run_books_each_batch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, prefix: str
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch)
    real_create, real_retrieve = _slow_batches(client, monkeypatch, prefix)
    monkeypatch.setattr(client.batches, "retrieve", _die)
    with pytest.raises(_Killed):
        _run(root)
    monkeypatch.setattr(client.batches, "create", real_create)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)

    target, name = {
        "before-settlement": (spend, "record_settlement"),
        "before-mark": (batch_state, "mark_collected"),
        "before-apply": (batch, "tier3_entity_from_response"),
        "mid-apply": (batch, "remove_file"),
        "before-ledger": (spend, "record_spend_per_knob_provider"),
    }[point]
    real = getattr(target, name)
    calls: list[int] = []

    def dies(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if point == "mid-apply" and len(calls) < 3:
            return real(*args, **kwargs)
        raise _Killed

    monkeypatch.setattr(target, name, dies)
    with pytest.raises(_Killed):
        _run(root)
    monkeypatch.setattr(target, name, real)

    _run(root)
    _run(root)

    assert _raws(root) == []
    assert len(_widget_pages(root)) == 5
    _assert_settled_and_booked_once(root, client)


def test_a_collected_handle_gets_a_fresh_lease(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    then = datetime.now(timezone.utc) - timedelta(days=30)
    batch_state.record_handle(cache, batch_id="b-lease", knob="write", refs={}, now=then)

    assert batch._mark_collected_handle("b-lease", cache_dir=cache, config=None)

    assert batch_state.load(cache)["b-lease"].lease_active()


def test_a_sync_run_leaves_an_orphaned_batchs_files_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock = _setup(tmp_path, monkeypatch)
    _clean_env(monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=True)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    _quick_polls(monkeypatch, timeout=60.0)
    _slow_batches(client, monkeypatch, "t2-")

    def refused(batch_id: str) -> None:
        raise RuntimeError("cancel refused")

    monkeypatch.setattr(client.batches, "cancel", refused)
    real_save = _unwritable(monkeypatch)
    assert _run(root) == 1

    run(
        raw_store=_store_over(root),
        wiki_store=_store_over(root),
        store=_store_over(root),
        batch_mode=False,
    )

    assert client.sync_calls == []
    assert len(_raws(root)) == 5
    monkeypatch.setattr(batch_state, "_save", real_save)


def test_a_write_orphan_takes_its_files_from_the_classify_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handle store fails from the write submit on, and the cancel fails too."""
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    real_create, real_retrieve = _slow_batches(client, monkeypatch, "t3-")
    monkeypatch.setattr(client.batches, "retrieve", _refuse_poll)

    def refused(batch_id: str) -> None:
        raise RuntimeError("cancel refused")

    monkeypatch.setattr(client.batches, "cancel", refused)
    real_save = batch_state._save
    slow_create = client.batches.create

    def store_fails(*, requests: list[dict[str, Any]]) -> Any:
        if requests[0]["custom_id"].startswith("t3-"):
            _unwritable(monkeypatch)
        return slow_create(requests=requests)

    monkeypatch.setattr(client.batches, "create", store_fails)
    assert _run(root) == 1
    monkeypatch.setattr(client.batches, "create", real_create)

    _run(root)  # the store is still failing and the batch still out
    assert len(_requests(client, "t3-")) == 5

    monkeypatch.setattr(batch_state, "_save", real_save)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)
    assert _run(root) == 0

    assert _raws(root) == []
    assert len(_requests(client, "t3-")) == 5
    assert batch_state.load(_cache()) == {}
    _assert_settled_and_booked_once(root, client)


def test_the_ledger_lock_respects_the_disabled_ledger_and_the_file_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "ledger.jsonl"))
    usage = TokenUsage()
    usage.book_batch("b-mode", "write", _COUNTS)
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER_ENABLED", "false")
    assert not spend.record_spend(usage, run_type="librarian", provider="api")
    assert not (tmp_path / "ledger.jsonl").exists()

    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER_ENABLED")
    before = os.umask(0o077)
    try:
        assert spend.record_spend(usage, run_type="librarian", provider="api")
    finally:
        os.umask(before)
    assert (tmp_path / "ledger.jsonl").stat().st_mode & 0o777 == 0o644


def test_a_ledger_path_that_cannot_be_resolved_never_breaks_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no path")

    monkeypatch.setattr(spend, "resolve_ledger_path", broken)
    usage = TokenUsage()
    usage.book_batch("b-x", "write", _COUNTS)
    assert not spend.record_spend(usage, run_type="librarian", provider="api")
