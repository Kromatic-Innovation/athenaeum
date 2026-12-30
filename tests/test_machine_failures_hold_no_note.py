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
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import compile_file, librarian, run_bookkeeping
from athenaeum.doctor import check_held_notes
from athenaeum.intake import discover_raw_files
from athenaeum.intake_waiting import held_raw_refs
from athenaeum.librarian import run
from athenaeum.reasoning_triggers import evaluate_triggers
from athenaeum.run_bookkeeping import stuck_backoff_window_open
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
MACHINE = [errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM, errno.EIO]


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


# -- the wiki folder takes no write ----------------------------------------------------


def _close_wiki(patch: pytest.MonkeyPatch, root: Path, code: int = errno.ENOSPC) -> None:
    """Every file put into the wiki folder fails, the run's own lists included."""
    wiki = str(root / "wiki")

    def closed(real: Any) -> Any:
        def wrapped(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            if str(dst).startswith(("_", wiki)):
                raise _oserror(code)
            return real(src, dst, *args, **kwargs)

        return wrapped

    patch.setattr(os, "replace", closed(os.replace))
    patch.setattr(os, "link", closed(os.link))


@pytest.mark.parametrize("code", MACHINE, ids=errno.errorcode.get)
def test_a_closed_wiki_folder_ends_the_run_before_anything_is_paid_for(
    code: int, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeCompile(monkeypatch, None)
    started: list[str] = []
    for phase in ("_run_auto_memory_phase", "_run_pending_batch_collect_phase"):
        monkeypatch.setattr(librarian, phase, lambda ctx, name=phase: started.append(name))
    with monkeypatch.context() as patch:
        _close_wiki(patch, root, code)
        with caplog.at_level(logging.INFO):
            exit_code, _stats = _run(root)
    assert (exit_code, fake.seen, started) == (1, [], [])
    assert "librarian-machine-failure" in caplog.text and os.strerror(code) in caplog.text
    assert _run(root, minutes=1)[0] == 0, "the next run compiles at once"
    assert _notes(root) == []
    assert not list((root / "wiki").glob("_write_check*"))


def test_a_disk_that_fills_during_a_pass_stops_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeCompile(monkeypatch, None)
    later: list[str] = []
    monkeypatch.setattr(librarian, "_run_auto_memory_phase", lambda ctx: later.append("am"))
    with monkeypatch.context() as patch:

        def fill(raw: Any, *args: Any, **kwargs: Any) -> Any:
            fake.seen.append(raw.ref)
            _close_wiki(patch, root)
            raise _oserror(errno.ENOSPC)

        patch.setattr(librarian, "process_one", fill)
        with caplog.at_level(logging.INFO):
            exit_code, _stats = _run(root)
    assert (exit_code, len(fake.seen), later) == (1, 1, [])
    assert "2 deferred" in caplog.text and "reason=machine-failure" in caplog.text
    assert "could not be written" in caplog.text
    assert len(_notes(root)) == 3


def test_a_list_that_cannot_be_written_is_still_an_error_when_nothing_stopped_the_pass(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeCompile(monkeypatch, None)

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise _oserror(errno.EIO)

    monkeypatch.setattr(librarian, "write_stuck_ledger", refuse)
    with pytest.raises(OSError, match="Input/output"):
        _run(root)


# -- one page, or another disk, takes no write -------------------------------------------


@pytest.mark.parametrize("code", MACHINE, ids=errno.errorcode.get)
def test_one_closed_page_waits_and_keeps_no_other_note_back(
    code: int, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(code))
    first = _notes(root)[0]
    fake.only = first.name
    exit_code, _stats = _run(root)
    assert exit_code == 1
    assert _notes(root) == [first], "the notes behind it compile in the same pass"

    fake.error = None
    _run(root, minutes=59)
    assert len(fake.seen) == 3, "it waits before the next try"
    _run(root, minutes=61)
    assert _notes(root) == [] and _ledger(root) == {}


def test_the_wait_grows_to_twenty_hours_and_counts_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = discover_raw_files(_store_over(root), {}, reader=content_reader_for(root, {}))[0]
    ledger: dict[str, dict[str, Any]] = {}
    run_bookkeeping.record_stuck_failure(
        ledger, raw, error="ValueError", action=None, threshold=3, now=T0
    )
    hours = []
    for _ in range(8):
        crossed = run_bookkeeping.record_machine_failure(
            ledger, raw, _oserror(errno.ENOSPC), threshold=3, now=T0
        )
        assert crossed is None
        ends = run_bookkeeping._stuck_backoff_ends(ledger[raw.ref], base_seconds=3600, now=T0)
        assert ends is not None
        hours.append((ends - T0).total_seconds() / 3600)
    assert hours == [1, 2, 4, 8, 16, 20, 20, 20]
    assert ledger[raw.ref]["failures"] == 1, "the earlier count stays as it was"


def test_a_note_that_wrote_some_of_its_pages_keeps_the_limit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each retry merges the note into the pages already written once more."""
    error = _oserror(errno.EACCES)
    error.athenaeum_pages_written = 1  # type: ignore[attr-defined]
    fake = _FakeCompile(monkeypatch, error)
    fake.only = _notes(root)[0].name
    for day in range(6):
        _code, stats = _run(root, minutes=day * 25 * 60)
    assert sum(fake.only in ref for ref in fake.seen) == 3
    assert len(stats["stuck_files"]) == 1
    assert "1 note(s) held" in _held_notes(root).detail


def test_a_failed_page_write_says_how_many_pages_were_written() -> None:
    result = SimpleNamespace(pages_written=0)

    @compile_file._tell_pages_written
    def apply(result: Any) -> None:
        result.pages_written += 2
        raise _oserror(errno.EACCES)

    with pytest.raises(OSError) as caught:
        apply(result)
    assert caught.value.athenaeum_pages_written == 2  # type: ignore[attr-defined]


# -- the limit stays for a note that cannot be compiled --------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ValueError("bad note"),
        _oserror(errno.ENAMETOOLONG),
        AccessDenied("wiki", "x.md", "not mounted"),
    ],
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


@pytest.mark.parametrize("code", MACHINE, ids=errno.errorcode.get)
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


def _held_notes(root: Path) -> Any:
    return check_held_notes(_store_over(root), {}, root / "wiki")


def test_doctor_reports_held_notes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _held_notes(root).status == "ok"
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "1")
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    fake.only = _notes(root)[0].name
    _run(root)
    check = _held_notes(root)
    assert check.status == "warn"
    assert check.detail.startswith("1 note(s) held") and "ValueError" in check.detail


def test_doctor_says_what_the_machine_refused(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeCompile(monkeypatch, _oserror(errno.ENOSPC))
    fake.only = _notes(root)[0].name
    _run(root)
    check = _held_notes(root)
    assert check.status == "warn"
    assert "No space left on device" in check.detail and "held" not in check.detail
    _notes(root)[0].unlink()
    assert _held_notes(root).status == "ok", "a note that is gone is not reported"


@pytest.mark.parametrize(
    ("flag", "free", "access", "said"),
    [
        (0, 1000, True, None),
        (0, 1, True, "No space left on device"),
        (os.ST_RDONLY, 1000, True, "Read-only file system"),
        (0, 1000, False, "Permission denied"),
    ],
)
def test_doctor_warns_when_the_wiki_folder_takes_no_write_now(
    flag: int,
    free: int,
    access: bool,
    said: str | None,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is no list of failed notes then: it could not be written."""
    disk = SimpleNamespace(f_flag=flag, f_bavail=free, f_frsize=4096)
    monkeypatch.setattr(os, "statvfs", lambda path: disk)
    monkeypatch.setattr(os, "access", lambda path, mode, **kwargs: access)
    check = _held_notes(root)
    assert check.status == ("ok" if said is None else "warn")
    assert said is None or said in check.detail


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
        return stuck_backoff_window_open(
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
