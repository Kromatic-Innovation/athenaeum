# SPDX-License-Identifier: Apache-2.0
"""A disk that is full, read-only or closed is not a fault of the note being compiled,
and a stored time ahead of the clock holds nothing back.

Each test runs the compile over a fake ``process_one``; no model is called.
"""

from __future__ import annotations

import errno
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import librarian
from athenaeum.doctor import check_held_notes
from athenaeum.intake import discover_raw_files
from athenaeum.intake_waiting import held_raw_refs
from athenaeum.librarian import _stuck_backoff_window_open, run
from athenaeum.reasoning_triggers import evaluate_triggers
from athenaeum.status import status
from athenaeum.storage import AccessDenied, content_reader_for
from athenaeum.stuck_ledger import (
    is_machine_failure,
    load_stuck_ledger,
    write_stuck_ledger,
)
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)
from tests.test_librarian_deadline import _seed_knowledge_root

T0 = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
DISK_WIDE = [errno.ENOSPC, errno.EDQUOT, errno.EROFS]
MAYBE_ONE_FILE = [errno.EACCES, errno.EPERM, errno.EIO]


def _oserror(code: int) -> OSError:
    return OSError(code, os.strerror(code), "page.md")


class _FakeCompile:
    """Stands in for ``process_one``: raises *error* for the notes in *only* (all when
    ``None``), and compiles the others."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> None:
        self.error = error
        self.only: str | None = None
        self.seen: list[str] = []
        monkeypatch.setattr("athenaeum.librarian.process_one", self)

    def __call__(self, raw: Any, *args: Any, **kwargs: Any) -> Any:
        from athenaeum.models import ProcessingResult

        self.seen.append(raw.ref)
        if self.error is not None and (self.only is None or self.only in raw.ref):
            raise self.error
        return ProcessingResult(raw_file=raw)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    for name in (
        "ATHENAEUM_MAX_API_CALLS",
        "ATHENAEUM_STUCK_FILE_THRESHOLD",
        "ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    return _seed_knowledge_root(tmp_path, n_files=3)


def _run(root: Path, minutes: float = 0) -> tuple[int, dict[str, Any]]:
    stats: dict[str, Any] = {}
    code = run(
        _store_over(root),
        max_api_calls=100,
        max_runtime=0,
        out_run_stats=stats,
        now=T0 + timedelta(minutes=minutes),
    )
    return code, stats


def _ledger(root: Path) -> dict[str, dict[str, Any]]:
    return load_stuck_ledger(_store_over(root))


def _notes(root: Path) -> list[Path]:
    return sorted((root / "raw").rglob("*.md"))


# -- a failure of the whole disk -----------------------------------------------------


@pytest.mark.parametrize("code", DISK_WIDE, ids=errno.errorcode.get)
def test_a_full_disk_holds_no_note_and_stops_the_pass(
    code: int, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(code))
    for attempt in range(1, 7):  # past the limit of three failures
        caplog.clear()
        with caplog.at_level(logging.INFO):
            exit_code, stats = _run(root, minutes=attempt)
        assert exit_code == 1
        assert len(fake.seen) == attempt, "the other notes are not tried in turn"
        assert stats["backoff_skipped_files"] == stats["stuck_files"] == []
        assert os.strerror(code) in caplog.text and "librarian-machine-failure" in caplog.text
        assert "reason=machine-failure" in caplog.text
    assert {(e["failures"], e["escalated"]) for e in _ledger(root).values()} == {(0, False)}
    failure = status(_store_over(root))["last_compile_failure"]
    assert failure is not None and os.strerror(code) in failure["detail"]

    fake.error = None
    exit_code, _stats = _run(root, minutes=7)
    assert exit_code == 0
    assert _notes(root) == []
    assert _ledger(root) == {}


def test_a_full_disk_at_the_last_note_is_not_a_completed_pass(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(errno.ENOSPC))
    fake.only = _notes(root)[-1].name
    with caplog.at_level(logging.INFO):
        exit_code, _stats = _run(root)
    assert (exit_code, len(fake.seen), len(_notes(root))) == (1, 3, 1)
    assert "reason=machine-failure" in caplog.text


def test_a_full_disk_leaves_an_earlier_count_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    _run(root)
    fake.error = _oserror(errno.ENOSPC)
    _run(root, minutes=61)
    assert {(e["failures"], e["last_error"]) for e in _ledger(root).values()} == {
        (1, "ValueError")
    }


def test_no_later_phase_starts_on_a_full_disk(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(librarian, "_run_auto_memory_phase", lambda ctx: started.append("am"))
    monkeypatch.setattr(librarian, "_run_wiki_scans", lambda ctx: started.append("scans"))
    fake = _FakeCompile(monkeypatch, _oserror(errno.ENOSPC))
    _run(root)
    assert started == []
    fake.error = None
    _run(root, minutes=1)
    assert started == ["am", "scans"]


def test_the_run_ends_cleanly_when_its_own_records_cannot_be_written_either(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On a really full disk the lists of held and deferred notes cannot be written."""
    fake = _FakeCompile(monkeypatch, _oserror(errno.ENOSPC))
    wiki = str(root / "wiki")

    def full(real: Any) -> Any:
        def wrapped(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            if os.path.basename(str(dst)).startswith("_") or str(dst).startswith(wiki):
                raise _oserror(errno.ENOSPC)
            return real(src, dst, *args, **kwargs)

        return wrapped

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", full(os.replace))
        patch.setattr(os, "link", full(os.link))
        with caplog.at_level(logging.INFO):
            exit_code, _stats = _run(root)
    assert exit_code == 1
    assert "could not be written" in caplog.text
    assert len(_notes(root)) == 3

    fake.error = None
    assert _run(root, minutes=1)[0] == 0
    assert _notes(root) == []


# -- a failure that may be about one file ----------------------------------------------


@pytest.mark.parametrize("code", MAYBE_ONE_FILE, ids=errno.errorcode.get)
def test_one_closed_page_waits_and_keeps_no_other_note_back(
    code: int, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(code))
    first = _notes(root)[0]
    fake.only = first.name
    exit_code, _stats = _run(root)
    assert exit_code == 1
    assert _notes(root) == [first], "the notes behind it compile in the same pass"

    _run(root, minutes=30)
    assert len(fake.seen) == 3, "it waits before the next try"
    for day in range(1, 12):  # far past the limit: never held for good
        _run(root, minutes=day * 24 * 60 + 60)
        assert len(fake.seen) == 3 + day, "it is tried again at least once a day"
    assert {(e["failures"], e["escalated"]) for e in _ledger(root).values()} == {(0, False)}

    fake.error = None
    _run(root, minutes=13 * 24 * 60)
    assert _notes(root) == []


def test_a_closed_wiki_folder_stops_the_pass(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(errno.EACCES))

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise _oserror(errno.EACCES)

    monkeypatch.setattr(librarian, "_write_stuck_ledger", refuse)
    exit_code, _stats = _run(root)
    assert (exit_code, len(fake.seen)) == (1, 1)


# -- the limit stays for a note that cannot be compiled --------------------------------


@pytest.mark.parametrize(
    "error",
    [ValueError("bad note"), _oserror(errno.ENAMETOOLONG), AccessDenied("wiki", "x.md", "not mounted")],
    ids=["value", "name-too-long", "store-refusal"],
)
def test_a_note_that_cannot_be_compiled_is_still_held(
    error: Exception, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not is_machine_failure(error)
    fake = _FakeCompile(monkeypatch, error)
    for hours in (0, 2, 6, 30, 60):
        _code, stats = _run(root, minutes=hours * 60)
    assert len(fake.seen) == 9
    assert len(stats["stuck_files"]) == 3


# -- notes an earlier version set aside --------------------------------------------------


def _old_entries(root: Path, monkeypatch: pytest.MonkeyPatch, error: str, detail: str) -> Any:
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    _run(root)
    old = _ledger(root)
    for entry in old.values():
        entry.update(last_error=error, last_error_detail=detail, failures=3, escalated=True)
    write_stuck_ledger(_store_over(root), old)
    fake.error, fake.seen = None, []
    return fake


@pytest.mark.parametrize("code", DISK_WIDE + MAYBE_ONE_FILE, ids=errno.errorcode.get)
def test_notes_an_earlier_version_held_for_the_machine_come_back(
    code: int, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _oserror(code)
    _old_entries(root, monkeypatch, type(error).__name__, str(error))
    raws = discover_raw_files(_store_over(root), {}, reader=content_reader_for(root, {}))
    assert held_raw_refs(_store_over(root), raws, stuck_threshold=3) == {}
    _run(root, minutes=5)
    assert _notes(root) == []
    assert _ledger(root) == {}


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        ("OSError", str(_oserror(errno.ENAMETOOLONG))),
        ("OSError", ""),
        ("ValueError", "the note quotes [Errno 28] No space left on device"),
        ("AccessDenied", "refused by the store"),
    ],
)
def test_other_holds_of_an_earlier_version_are_kept(
    error: str, detail: str, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _old_entries(root, monkeypatch, error, detail)
    _run(root, minutes=5)
    assert fake.seen == []


# -- doctor --------------------------------------------------------------------------------


def test_doctor_reports_held_notes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store_over(root)
    assert check_held_notes(store, {}).status == "ok"
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "1")
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    fake.only = _notes(root)[0].name
    _run(root)
    check = check_held_notes(store, {})
    assert check.status == "warn"
    assert check.detail.startswith("1 note(s) held") and "ValueError" in check.detail


def test_doctor_says_what_the_machine_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeCompile(monkeypatch, _oserror(errno.ENOSPC))
    _run(root)
    check = check_held_notes(_store_over(root), {})
    assert check.status == "warn"
    assert "No space left on device" in check.detail and "held" not in check.detail


# -- a stored time ahead of the clock --------------------------------------------------------


def _fires(since: timedelta, **settings: float) -> str:
    config = {"librarian": {"reasoning_triggers": settings}}
    return evaluate_triggers(
        backlog_files=1, backlog_bytes=1, since_last_run=since, on_demand=False, config=config
    ).reason


def test_a_last_run_in_the_future_does_not_hold_a_trigger_back() -> None:
    assert _fires(timedelta(days=-400), interval_hours=1) == "interval"
    assert _fires(timedelta(hours=-1)) == "nightly-backstop"


def test_a_small_drift_of_the_clock_is_not_a_run_in_the_future() -> None:
    assert _fires(timedelta(minutes=-2), interval_hours=1) == "none"
    assert _fires(timedelta(0), interval_hours=1) == "none"


def test_a_failure_in_the_future_makes_no_note_wait() -> None:
    def waits(ahead: timedelta, **entry: Any) -> bool:
        when = (T0 + ahead).strftime("%Y-%m-%dT%H:%M:%SZ")
        return _stuck_backoff_window_open(
            {"failures": 1, "last_failed": when, **entry}, base_seconds=3600, now=T0
        )

    assert not waits(timedelta(days=400))
    assert not waits(timedelta(hours=2), waits=1)
    assert waits(timedelta(minutes=2))
    assert waits(timedelta(minutes=-10))


@pytest.mark.parametrize(
    ("ago", "due"),
    [
        (timedelta(days=-400), True),
        (timedelta(minutes=-2), False),
        (timedelta(days=1), False),
        (timedelta(days=8), True),
    ],
)
def test_a_full_compile_in_the_future_does_not_put_the_next_one_off(
    ago: timedelta, due: bool
) -> None:
    stamp = {"at": (T0 - ago).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert librarian._full_compile_is_due(stamp, now=T0, every_days=7) is due
