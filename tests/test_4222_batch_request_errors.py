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

from athenaeum import librarian, stuck_ledger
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
    if (root / ".git").exists():
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "wiki"],
            capture_output=True,
            text=True,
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
    threshold = librarian.librarian_stuck_file_threshold({})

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
        return librarian._stuck_backoff_window_open(entry, base_seconds=1, now=now)

    assert (open_after(1), open_after(2)) == (False, True)


@pytest.mark.parametrize(
    ("error_type", "message"),
    [
        ("overloaded_error", "busy"),
        ("rate_limit_error", "slow down"),
        ("api_error", "server"),
        ("authentication_error", "key"),
        ("permission_error", "no"),
        ("invalid_request_error", "Your credit balance is too low"),
    ],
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
    assert len(client.batches.submitted[-1]) < 5
    first_stage = [s for s in client.batches.submitted if len(s) == 5]
    assert len(first_stage) == 1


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
    attempts = librarian.librarian_stuck_file_threshold({}) + 2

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
