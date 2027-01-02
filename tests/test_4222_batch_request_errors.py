# SPDX-License-Identifier: Apache-2.0
"""A file whose batch request errors waits, then is set aside (athenaeum#4222)."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import (
    _cmd_index,
    batch,
    batch_state,
    batch_transport,
    librarian,
    run_bookkeeping,
    run_settings,
    stuck_ledger,
)
from athenaeum.cli import main
from athenaeum.doctor import check_batch_request_errors
from athenaeum.storage import facade_for
from tests.test_4188_batch_money_gaps import _slow_batches, _summary
from tests.test_4188_batch_orphan_spend import _quick_polls
from tests.test_4189_batch_backoff import _still_running
from tests.test_batch_deadline_4159 import _raws, _run, _run_setup
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)


def _erroring(
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    error_type: str = "invalid_request_error",
    *,
    only: str = "",
    message: str = "no",
    stage: str = "",
) -> None:
    """Error every request, or those whose prompt holds *only*."""
    real = client.batches.results

    def results(batch_id: str) -> Any:
        sent = client.batches.submitted[int(batch_id.split("_")[1]) - 1]
        bad = {
            r["custom_id"]
            for r in sent
            if only in r["params"]["messages"][0]["content"]
            and r["custom_id"].startswith(stage)
        }
        for entry in real(batch_id):
            if entry.custom_id not in bad:
                yield entry
                continue
            error = SimpleNamespace(type=error_type, message=message)
            yield SimpleNamespace(
                custom_id=entry.custom_id,
                result=SimpleNamespace(
                    type="errored", error=SimpleNamespace(type="error", error=error)
                ),
            )

    monkeypatch.setattr(client.batches, "results", results)


def _setup_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Any]:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    return root, client


def _ledger(root: Path) -> dict[str, dict[str, Any]]:
    return stuck_ledger.load_stuck_ledger(facade_for(root, {}))


def _end_waits(root: Path) -> None:
    """Move every entry's last failure a week into the past."""
    path = root / "wiki" / stuck_ledger.STUCK_MANIFEST_NAME
    document = json.loads(path.read_text(encoding="utf-8"))
    then = datetime.now(timezone.utc) - timedelta(days=7)
    for entry in document["files"].values():
        entry["last_failed"] = then.strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(document), encoding="utf-8")


def _tick(root: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    main(
        ["ingest", "--if-triggered", "--path", str(root)]
        + ["--cache-dir", str(root.parent / "tick-cache")]
    )
    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    out = json.loads(lines[-1]) if lines else {}
    assert "trigger" in out, (out, captured.err[-1500:])
    return out


def test_ten_ticks_of_errors_submit_one_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)

    for _ in range(12):
        _tick(root, capsys)

    assert len(client.batches.submitted) == 1
    assert len(_raws(root)) == 5
    # Waiting files are not takeable, so the ticks stamped.
    stamp = root.parent / "tick-cache" / librarian.REASONING_TRIGGER_STAMP_NAME
    assert stamp.exists()

    _end_waits(root)
    assert _tick(root, capsys)["trigger"] == "retry-due"

    assert len(client.batches.submitted) == 2


def test_waiting_files_are_not_backlog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  reasoning_triggers:\n    backlog_files: 5\n", encoding="utf-8"
    )
    _erroring(client, monkeypatch)
    _tick(root, capsys)  # the errored run: no stamp
    _tick(root, capsys)  # nothing left to take: stamps

    assert [_tick(root, capsys)["trigger"] for _ in range(3)] == ["none"] * 3


@pytest.mark.parametrize("ticks", [False, True], ids=["run", "poll-tick"])
def test_an_error_a_later_run_collects_is_not_resubmitted_at_once(
    ticks: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    _create, real_retrieve = _slow_batches(client, monkeypatch, "t2-")
    monkeypatch.setattr(client.batches, "retrieve", _still_running(real_retrieve))
    if ticks:
        _tick(root, capsys)  # submits; the batch is still running
        _tick(root, capsys)  # nothing left to take: stamps
    else:
        _run(root)
    monkeypatch.setattr(client.batches, "retrieve", real_retrieve)

    if ticks:
        assert _tick(root, capsys)["trigger"] == "batch-poll"
    else:
        _run(root)

    assert len(client.batches.submitted) == 1
    assert len(_ledger(root)) == 5
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "wiki"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert stuck_ledger.STUCK_MANIFEST_NAME not in status, status


def test_a_write_stage_error_is_recorded_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, stage="t3-")

    _run(root)
    submitted = len(client.batches.submitted)
    _run(root)

    assert submitted == 2 and len(client.batches.submitted) == 2
    assert len(_ledger(root)) == 5


def test_the_wait_grows_then_the_file_is_set_aside_with_the_error_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    for extra in _raws(root)[1:]:
        extra.unlink()  # a batch of one request counts toward setting aside
    _erroring(client, monkeypatch)
    threshold = run_settings.librarian_stuck_file_threshold({})

    for attempt in range(1, threshold + 1):
        _run(root)
        assert len(client.batches.submitted) == attempt
        assert {e["waits"] for e in _ledger(root).values()} == {attempt}
        with caplog.at_level(logging.INFO):
            _run(root)  # still waiting
        assert len(client.batches.submitted) == attempt
        line = _summary(caplog)
        assert ("request_error_waiting=1" in line) is (attempt < threshold)
        _end_waits(root)

    _run(root)
    assert len(client.batches.submitted) == threshold  # set aside for good
    assert {e["last_error"] for e in _ledger(root).values()} == {
        "BatchRequestError:invalid_request_error"
    }


def test_the_second_wait_is_longer_than_the_first() -> None:
    now = datetime.now(timezone.utc)
    ninety_minutes_ago = (now - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def open_after(waits: int) -> bool:
        entry = {"failures": 0, "waits": waits, "last_failed": ninety_minutes_ago}
        return run_bookkeeping.stuck_backoff_window_open(entry, base_seconds=1, now=now)

    assert (open_after(1), open_after(2)) == (False, True)


NOT_ABOUT_THE_FILE = [
    ("overloaded_error", "busy"),
    ("rate_limit_error", "slow down"),
    ("api_error", "server"),
    ("invalid_request_error", "Your credit balance is too low"),
]


@pytest.mark.parametrize(("error_type", "message"), NOT_ABOUT_THE_FILE)
def test_each_such_error_is_not_about_the_request(error_type: str, message: str) -> None:
    """The one question a run asks of a request error; whole runs of two are below."""
    assert not batch_state.is_about_the_request(error_type, message)
    assert batch_state.is_about_the_request("invalid_request_error", "a field is missing")


# One told by its type and one told by its message; five rounds of two runs each.
@pytest.mark.parametrize(
    ("error_type", "message"), [NOT_ABOUT_THE_FILE[0], NOT_ABOUT_THE_FILE[3]]
)
def test_an_error_that_is_not_about_the_file_never_sets_it_aside(
    error_type: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, error_type, message=message)

    for attempt in range(1, 6):
        _run(root)
        _run(root)
        assert len(client.batches.submitted) == attempt
        _end_waits(root)

    assert {(e["failures"], e["escalated"]) for e in _ledger(root).values()} == {
        (0, False)
    }


@pytest.mark.parametrize("error_type", ["authentication_error", "permission_error"])
def test_a_refused_key_makes_no_file_of_a_batch_wait(
    error_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4375: the next run asks again at once."""
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, error_type, message="no")

    for attempt in range(1, 6):
        _run(root)
        assert len(client.batches.submitted) == attempt

    entries = _ledger(root).values()
    assert entries
    assert all(e["failures"] == 0 and "waits" not in e and "faults" not in e for e in entries)


def test_changed_content_is_eligible_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    _run(root)
    edited = _raws(root)[0]
    edited.write_text("A rewritten fact about another gadget.\n", encoding="utf-8")

    _run(root)

    assert len(client.batches.submitted) == 2
    assert len(client.batches.submitted[1]) == 1


def test_only_the_errored_file_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, only="WidgetC")

    _run(root)
    _run(root)

    assert len(_raws(root)) == 1
    assert list(_ledger(root)) == [f"sessions/{_raws(root)[0].name}"]
    # One classify batch of five, then one write batch for the four that passed.
    assert [len(s) for s in client.batches.submitted] == [5, 4]


def test_a_file_that_compiles_loses_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    real = client.batches.results
    _erroring(client, monkeypatch)
    _run(root)
    monkeypatch.setattr(client.batches, "results", real)
    _end_waits(root)

    assert _run(root) == 0

    assert _raws(root) == [] and _ledger(root) == {}


def _attempts(root: Path, count: int) -> None:
    for _ in range(count):
        _run(root)
        _end_waits(root)


def _failures(root: Path) -> set[tuple[int, bool, int]]:
    return {
        (e["failures"], e["escalated"], e.get("faults", 0))
        for e in _ledger(root).values()
    }


def test_a_wrong_write_model_sets_nothing_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, stage="t3-")
    attempts = run_settings.librarian_stuck_file_threshold({}) + 2

    with caplog.at_level(logging.WARNING):
        _attempts(root, attempts)

    assert len(_raws(root)) == 5
    assert _failures(root) == {(0, False, attempts)}
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("every request of batch")
    ]
    assert len(warnings) == attempts  # one per write batch, none for classify
    assert all("invalid_request_error" in w and "model claude" in w for w in warnings)


@pytest.mark.parametrize("two_types", [False, True], ids=["some-succeed", "two-types"])
def test_a_mixed_batch_counts_toward_setting_aside(
    two_types: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, only="" if two_types else "WidgetC")
    if two_types:
        every = client.batches.results

        def results(batch_id: str) -> Any:
            for n, entry in enumerate(every(batch_id)):
                if n == 0:
                    entry.result.error.error.type = "request_too_large"
                yield entry

        monkeypatch.setattr(client.batches, "results", results)

    _run(root)

    assert _failures(root) == {(1, False, 0)}
    assert len(_ledger(root)) == (5 if two_types else 1)


def test_files_compile_on_the_run_after_the_fault_is_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    real = client.batches.results
    _erroring(client, monkeypatch, stage="t3-")
    _attempts(root, 4)
    monkeypatch.setattr(client.batches, "results", real)

    assert _run(root) == 0

    assert _raws(root) == [] and _ledger(root) == {}


def test_files_that_keep_failing_as_whole_batches_are_reported_not_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    store = facade_for(root, {})
    _attempts(root, 4)
    assert check_batch_request_errors(store, {}).status == "ok"

    with caplog.at_level(logging.INFO):
        _run(root)

    assert "request_error_needs_person=5" in _summary(caplog)
    check = check_batch_request_errors(store, {})
    assert check.status == "warn" and check.detail.startswith("5 raw file(s)")
    assert len(_raws(root)) == 5
    _end_waits(root)
    before = len(client.batches.submitted)
    _run(root)
    assert len(client.batches.submitted) == before + 1  # still retried


# -- athenaeum#4222 follow-up -----------------------------------------------------------


def test_two_bad_files_that_come_back_alone_are_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch, only="WidgetC")
    _erroring(client, monkeypatch, only="WidgetD")
    threshold = run_settings.librarian_stuck_file_threshold({})

    _attempts(root, threshold + 3)

    assert _failures(root) == {(threshold, True, 0)}
    assert len(_ledger(root)) == 2
    assert [len(s) for s in client.batches.submitted][2:] == [2] * (threshold - 1)


def _faulted(results: dict[str, str]) -> set[str]:
    """The custom ids of *results* (``cid -> error type or ""``) in a fault group."""
    batch_results = batch_transport.BatchResults({cid: None for cid in results})
    batch_results.errors.update(
        {cid: (kind, "no") for cid, kind in results.items() if kind}
    )
    return {cid for cid in results if batch_results.fault_of(cid)}


_BAD = "invalid_request_error"


@pytest.mark.parametrize(
    ("results", "faulted"),
    [
        ({"t3-0-c0": _BAD, "t3-0-c1": _BAD}, set()),
        ({"t2-0": _BAD, "t2-1": _BAD}, {"t2-0", "t2-1"}),
        (
            {"t3-0-c0": "", "t3-1-c0": "", "t3-0-m0": _BAD, "t3-1-m0": _BAD},
            {"t3-0-m0", "t3-1-m0"},
        ),
        ({"t3-0-m0": _BAD, "t3-1-m0": "", "t3-2-c0": _BAD}, set()),
        ({"t3-0-m0": _BAD, "t3-1-m0": "request_too_large"}, set()),
        (
            {"t3-0-c0": _BAD, "t3-1-m0": _BAD},
            {"t3-0-c0", "t3-1-m0"},
        ),
        (
            {"t3-0-c0": _BAD, "t3-1-c0": _BAD, "t3-2-c0": _BAD, "t3-3-m0": _BAD},
            {"t3-0-c0", "t3-1-c0", "t3-2-c0", "t3-3-m0"},
        ),
        ({"t3-0-c0": _BAD, "t3-0-m0": _BAD}, set()),
    ],
    ids=[
        "one-file",
        "two-files",
        "only-merges",
        "a-merge-works",
        "two-types",
        "a-creates-b-merges",
        "three-create-one-merges",
        "one-file-two-kinds",
    ],
)
def test_a_fault_is_judged_over_files_and_for_each_kind_of_request(
    results: dict[str, str], faulted: set[str]
) -> None:
    assert _faulted(results) == faulted


def _ending(client: Any, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    """Every request ends *outcome* (``expired`` or ``canceled``)."""
    real = client.batches.results

    def results(batch_id: str) -> Any:
        for entry in real(batch_id):
            yield SimpleNamespace(
                custom_id=entry.custom_id, result=SimpleNamespace(type=outcome)
            )

    monkeypatch.setattr(client.batches, "results", results)


@pytest.mark.parametrize("outcome", ["expired", "canceled"])
def test_a_request_that_expired_or_was_canceled_waits_too(
    outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _ending(client, monkeypatch, outcome)

    for _ in range(4):
        _tick(root, capsys)

    assert len(client.batches.submitted) == 1
    assert {(e["failures"], e["waits"]) for e in _ledger(root).values()} == {(0, 1)}
    _end_waits(root)
    assert _tick(root, capsys)["trigger"] == "retry-due"


@pytest.mark.parametrize("error_type", ["not_found_error", "overloaded_error", "api_error"])
def test_a_lone_file_that_keeps_failing_is_reported(
    error_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    for extra in _raws(root)[1:]:
        extra.unlink()
    _erroring(client, monkeypatch, error_type)
    store = facade_for(root, {})

    _attempts(root, 5)

    check = check_batch_request_errors(store, {})
    assert check.status == "warn" and check.detail.startswith("1 raw file(s)")


def test_a_wait_left_by_a_clock_moved_back_is_due() -> None:
    now = datetime.now(timezone.utc)
    ahead = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {"failures": 0, "waits": 2, "last_failed": ahead}

    assert run_bookkeeping.stuck_backoff_window_open(entry, base_seconds=1, now=now) is False


@pytest.mark.parametrize("bad", ["2", [], None, -1, True])
def test_a_count_of_the_wrong_type_does_not_stop_a_run(
    bad: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    _run(root)
    path = root / "wiki" / stuck_ledger.STUCK_MANIFEST_NAME
    document = json.loads(path.read_text(encoding="utf-8"))
    for entry in document["files"].values():
        entry["waits"] = entry["faults"] = bad
    path.write_text(json.dumps(document), encoding="utf-8")

    assert _tick(root, capsys)["trigger"]
    assert _run(root) in (0, 1)

    assert all(type(e.get("waits", 0)) is int for e in _ledger(root).values())


def _due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Path, set[str]]:
    """Five files whose wait has ended, and the last run stamped."""
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    _tick(root, capsys)
    _tick(root, capsys)
    _end_waits(root)
    return root, set(_ledger(root))


def _trigger(root: Path, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    main(
        ["ingest", "--evaluate-only", "--path", str(root)]
        + ["--cache-dir", str(root.parent / "tick-cache")]
    )
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["trigger"]


@pytest.mark.parametrize("held_by", ["a-lease", "an-orphaned-batch"])
def test_a_due_file_something_else_holds_fires_nothing(
    held_by: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, refs = _due(tmp_path, monkeypatch, capsys)
    assert _trigger(root, capsys) == "retry-due"
    if held_by == "a-lease":
        monkeypatch.setattr(batch_state, "leased_refs", lambda *_a, **_k: set(refs))
    else:
        monkeypatch.setattr(batch, "orphaned_refs", lambda *_a, **_k: set(refs))

    assert _trigger(root, capsys) == "none"


def test_a_due_file_fires_ahead_of_a_pending_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _refs = _due(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(_cmd_index, "_batch_poll_due", lambda _config: True)

    assert _trigger(root, capsys) == "retry-due"


def test_an_edited_file_starts_its_counts_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, client = _setup_batch(tmp_path, monkeypatch)
    for extra in _raws(root)[1:]:
        extra.unlink()
    _erroring(client, monkeypatch)
    _attempts(root, 2)
    assert {(e["failures"], e["waits"]) for e in _ledger(root).values()} == {(2, 2)}
    _raws(root)[0].write_text("A rewritten fact.\n", encoding="utf-8")

    _run(root)

    assert {(e["failures"], e["waits"]) for e in _ledger(root).values()} == {(1, 1)}


def test_a_backoff_base_of_zero_disables_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)

    _run(root)
    _run(root)

    assert len(client.batches.submitted) == 2


def test_the_fault_groups_are_worked_out_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = batch_transport._kind_and_file
    monkeypatch.setattr(
        batch_transport, "_kind_and_file", lambda cid: calls.append(cid) or real(cid)
    )
    results = {f"t3-{i}-c0": _BAD for i in range(200)}

    assert _faulted(results) == set(results)

    assert len(calls) <= 4 * len(results)


def test_an_outage_of_all_writes_sets_nothing_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4258: one merge among creates is the only one of its kind."""
    from tests import test_batch_deadline_4159 as deadline

    seed = deadline._seed_root

    def with_a_merge(path: Path, name: str, contents: list[str]) -> Path:
        # names a known company and no new entity: a merge and nothing else
        acme = "Acme Corp moved its office.\n"
        return seed(path, name, [*contents[:3], acme], with_acme=True)

    monkeypatch.setattr(deadline, "_seed_root", with_a_merge)
    root, client = _setup_batch(tmp_path, monkeypatch)
    real = client.batches.results
    _erroring(client, monkeypatch, stage="t3-")

    _attempts(root, 6)  # five days of waits, and more than the threshold

    kinds = [r["custom_id"].split("-")[2][0] for r in client.batches.submitted[1]]
    assert sorted(kinds) == ["c", "c", "c", "m"]
    assert {(e["failures"], e["escalated"]) for e in _ledger(root).values()} == {
        (0, False)
    }
    monkeypatch.setattr(client.batches, "results", real)
    assert _run(root) == 0
    assert _raws(root) == [] and _ledger(root) == {}


def test_a_partly_applied_batch_is_still_judged_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4258: the second read asks only for what the deadline left."""
    from tests import test_batch_deadline_4159 as deadline

    seed = deadline._seed_root
    monkeypatch.setattr(deadline, "_seed_root", lambda p, n, c: seed(p, n, c[:2]))
    root, client = _setup_batch(tmp_path, monkeypatch)
    _erroring(client, monkeypatch)
    clock = deadline._Clock(monkeypatch)
    note = batch._note_request_error

    def slow(*args: Any) -> None:
        clock.now += 2000.0
        note(*args)

    monkeypatch.setattr(batch, "_note_request_error", slow)

    _run(root, max_runtime=1000)
    assert len(_ledger(root)) == 1  # the deadline left the other file in the batch
    _run(root, max_runtime=1000)

    assert len(client.batches.submitted) == 1
    assert _failures(root) == {(0, False, 1)}
    assert len(_ledger(root)) == 2
