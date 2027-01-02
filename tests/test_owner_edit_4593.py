# SPDX-License-Identifier: Apache-2.0
"""An edit the owner saves while a run works on that page is never written over
(athenaeum#4593), live and batch. Every name here is invented."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.run_bookkeeping import STUCK_FILE_PREFIX, stuck_backoff_window_open
from athenaeum.storage import PageChanged, dir_view, local, page_bases
from athenaeum.storage.backends import files as files_backend
from athenaeum.stricter_note import log_failure
from tests import test_page_rules as rules
from tests.privacy_support import (
    COMPANY_PAGE,
    PERSON_PAGE,
    UNMAPPED,
    Model,
    compile_store,
    note,
    opened,
    seed,
    text_of,
)
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test

cache = rules.cache
both = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
OWNER = "By the owner."
MOVED = "It moved to the harbour."
LEDGER = "_stuck_files.json"


@pytest.fixture()
def root(tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")  # the next run is later
    return seed(tmp_path / "k", UNMAPPED)


class Busy(Model):
    """The scripted model; *meanwhile* happens while it works on an update of the company."""

    def __init__(self, meanwhile: Callable[[], Any] | None = None, times: int = 1) -> None:
        super().__init__({}, merge={"# Larkspur Press": MOVED, "# Ada Quill": "She moved."})
        self.meanwhile, self.times, self.merges = meanwhile, times, 0
        self.sent: list[str] = []

    def respond(self, params: dict[str, Any]) -> str:
        text = params["messages"][0]["content"]
        self.sent.append(text)
        if "## Existing page content" in text and "# Larkspur Press" in text:
            self.merges += 1
            if self.meanwhile is not None and self.times > 0:
                self.times -= 1
                self.meanwhile()
        return super().respond(params)


def _page(root: Path) -> Path:
    return root / "wiki" / COMPANY_PAGE


def _adds_a_line(root: Path) -> Callable[[], None]:
    def edit() -> None:
        path = _page(root)
        path.write_text(path.read_text(encoding="utf-8") + f"\n{OWNER}\n", encoding="utf-8")

    return edit


def _notes(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "raw").rglob("*.md"))


def _run(root: Path, model: Model, patch: pytest.MonkeyPatch, batch: bool, **more: Any) -> int:
    return compile_store(root, model, patch, batch=batch, **more)


@both
def test_the_edit_and_the_note_are_both_on_the_page_after_the_next_run(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, batch: bool
) -> None:
    caplog.set_level(logging.INFO)
    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(_adds_a_line(root)), monkeypatch, batch) == 0
    assert OWNER in text_of(root, COMPANY_PAGE)
    assert MOVED not in text_of(root, COMPANY_PAGE)
    assert len(_notes(root)) == 1
    told = [r for r in caplog.records if f"{COMPANY_PAGE} changed since" in r.getMessage()]
    assert told
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "page_changed=1" in caplog.text
    assert _run(root, Busy(), monkeypatch, batch) == 0
    assert OWNER in text_of(root, COMPANY_PAGE)
    assert text_of(root, COMPANY_PAGE).count(MOVED) == 1
    assert _notes(root) == []
    assert not (root / "wiki" / LEDGER).exists()


@both
def test_two_notes_for_one_page_and_no_edit_are_as_before(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Our own writes are never somebody else's: the same pages and the same requests as
    without the check."""
    other = seed(tmp_path / "other", UNMAPPED)
    for each in (root, other):
        note(each, 0, "Larkspur Press moved.\n")
        note(each, 1, "Larkspur Press moved again.\n")
    checked, free = Busy(), Busy()
    assert _run(root, checked, monkeypatch, batch) == 0
    with monkeypatch.context() as patch:
        patch.setattr(page_bases, "known", lambda *_args: None)
        assert _run(other, free, patch, batch) == 0
    assert text_of(root, COMPANY_PAGE).count(MOVED) == 2
    assert _notes(root) == []
    assert checked.sent == free.sent
    assert text_of(other, COMPANY_PAGE).count(MOVED) == 2


@both
def test_a_page_that_changes_at_every_run_is_told_once_and_the_note_goes_on_waiting(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, batch: bool
) -> None:
    from athenaeum.status import status

    caplog.set_level(logging.INFO)
    note(root, 0, "Larkspur Press moved.\n")
    model = Busy(_adds_a_line(root), times=99)
    for _ in range(6):
        assert _run(root, model, monkeypatch, batch) == 0
    assert model.merges == 6
    assert len(_notes(root)) == 1
    assert text_of(root, COMPANY_PAGE).count(OWNER) == 6
    told = [r for r in caplog.records if "changed in 3 runs in a row" in r.getMessage()]
    assert len(told) == 1
    assert COMPANY_PAGE in told[0].getMessage()
    assert len([r for r in caplog.records if r.getMessage().startswith(STUCK_FILE_PREFIX)]) == 1
    with opened(root) as store:
        assert status(store)["notes_held_by_an_edit"] == 1
    # Once the page is left alone, the note is merged like any other.
    assert _run(root, Busy(), monkeypatch, batch) == 0
    assert MOVED in text_of(root, COMPANY_PAGE)


@both
def test_a_page_that_was_removed_meanwhile_is_not_made_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, batch: bool
) -> None:
    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(_page(root).unlink), monkeypatch, batch) == 0
    assert not _page(root).exists()
    assert len(_notes(root)) == 1
    assert f"{COMPANY_PAGE} was removed or renamed" in caplog.text


@both
def test_a_page_that_was_renamed_meanwhile_gets_the_note_at_the_next_run(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    new = _page(root).with_name("aaaa0002-larkspur.md")
    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(lambda: _page(root).rename(new)), monkeypatch, batch) == 0
    assert not _page(root).exists()
    assert len(_notes(root)) == 1
    assert _run(root, Busy(), monkeypatch, batch) == 0
    assert not _page(root).exists()
    assert MOVED in new.read_text(encoding="utf-8")
    assert _notes(root) == []


@both
def test_the_same_bytes_with_a_new_time_are_no_change(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    def saved_again() -> None:
        new = _page(root).with_name("new.tmp")
        new.write_bytes(_page(root).read_bytes())
        new.replace(_page(root))
        os.utime(_page(root), (10**9, 10**9))

    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(saved_again), monkeypatch, batch) == 0
    assert MOVED in text_of(root, COMPANY_PAGE)
    assert _notes(root) == []


@both
def test_another_note_of_the_run_is_compiled(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 0, "Larkspur Press moved.\n")
    note(root, 1, "Ada Quill moved.\n")
    assert _run(root, Busy(_adds_a_line(root)), monkeypatch, batch) == 0
    assert "She moved." in text_of(root, PERSON_PAGE)
    assert len(_notes(root)) == 1


@both
def test_a_run_that_is_stopped_leaves_no_scope(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    class Stopped(BaseException):
        pass

    def stop() -> None:
        assert page_bases.active()
        raise Stopped

    note(root, 0, "Larkspur Press moved.\n")
    with pytest.raises(Stopped):
        _run(root, Busy(stop), monkeypatch, batch)
    assert not page_bases.active()


def test_failures_of_another_kind_keep_their_count(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit is no fault of the note, so it does not use up its tries."""
    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(_adds_a_line(root)), monkeypatch, False) == 0
    (entry,) = json.loads((root / "wiki" / LEDGER).read_text(encoding="utf-8"))["files"].values()
    assert entry["failures"] == 0
    assert entry["page_changed"] == 1


def test_the_note_pauses_before_the_next_try(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Somebody who edits for half an hour must not use up the tries."""
    monkeypatch.delenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS")
    note(root, 0, "Larkspur Press moved.\n")
    model = Busy(_adds_a_line(root), times=99)
    for _ in range(3):
        assert _run(root, model, monkeypatch, False) == 0
    assert model.merges == 1


def test_the_log_does_not_say_which_page_a_stricter_note_is_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Guard:
        restricted, unplaced = True, False

    class Raw:
        ref, note_guard = "sessions/one.md", Guard()

    try:
        raise PageChanged(f"{COMPANY_PAGE} changed since this run read it")
    except PageChanged:
        log_failure(logging.getLogger("athenaeum.test"), Raw())  # type: ignore[arg-type]
    (line,) = [r.getMessage() for r in caplog.records if r.name == "athenaeum.test"]
    assert line.startswith("sessions/one.md waits in raw/: a page it is about changed")
    assert COMPANY_PAGE not in line


def test_the_pause_grows_and_ends_at_twenty_hours(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, "Larkspur Press moved.\n")
    model = Busy(_adds_a_line(root), times=99)
    for _ in range(8):
        assert _run(root, model, monkeypatch, False) == 0
    (entry,) = json.loads((root / "wiki" / LEDGER).read_text(encoding="utf-8"))["files"].values()
    assert entry["waits"] == 8
    assert not entry["escalated"]
    monkeypatch.delenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS")
    now = datetime.now(timezone.utc)
    early, late = now + timedelta(hours=19), now + timedelta(hours=21)
    assert stuck_backoff_window_open(entry, base_seconds=3600, now=early)
    assert not stuck_backoff_window_open(entry, base_seconds=3600, now=late)


@both
def test_other_line_ends_alone_are_no_edit(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    def converted() -> None:
        _page(root).write_bytes(_page(root).read_bytes().replace(b"\n", b"\r\n"))

    note(root, 0, "Larkspur Press moved.\n")
    assert _run(root, Busy(converted), monkeypatch, batch) == 0
    assert MOVED in text_of(root, COMPANY_PAGE)
    assert _notes(root) == []


# -- the store ---------------------------------------------------------------------------------


def _put(folder: Path, text: str) -> None:
    dir_view(folder).pages.put("tea.md", text.encode("utf-8"))


def _read(folder: Path) -> bytes | None:
    return dir_view(folder).pages.read("tea.md")


def test_an_edit_right_before_the_replace_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = tmp_path / "tea.md"
    page.write_text("one", encoding="utf-8")
    sync, done = os.fsync, []

    def edited(fd: int) -> None:
        sync(fd)
        if not done:
            done.append(page.write_text("by the owner", encoding="utf-8"))

    with page_bases.watching():
        _read(tmp_path)
        monkeypatch.setattr(files_backend.os, "fsync", edited)
        with pytest.raises(PageChanged):
            _put(tmp_path, "two")
    assert page.read_text(encoding="utf-8") == "by the owner"
    assert [path.name for path in tmp_path.glob("*.md")] == ["tea.md"]
    assert not [path for path in tmp_path.iterdir() if path.suffix == ".tmp"]


@pytest.mark.parametrize("watched", [False, True])
def test_only_a_watched_page_that_was_read_costs_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watched: bool
) -> None:
    (tmp_path / "tea.md").write_text("one", encoding="utf-8")
    (tmp_path / "cup.md").write_text("one", encoding="utf-8")
    view, reads = dir_view(tmp_path), []
    state = files_backend.FilesBackend._read_state

    def counted(self: Any, target: Any, **how: Any) -> Any:
        reads.append(target.leaf)
        return state(self, target, **how)

    def put_both() -> None:
        monkeypatch.setattr(files_backend.FilesBackend, "_read_state", counted)
        view.pages.put("tea.md", b"two")
        view.pages.put("cup.md", b"two")

    if watched:
        with page_bases.watching():
            view.pages.read("tea.md")
            put_both()
    else:
        view.pages.read("tea.md")
        put_both()
    assert reads == (["tea.md"] if watched else [])


def test_what_this_program_writes_is_followed(tmp_path: Path) -> None:
    (tmp_path / "tea.md").write_text("one", encoding="utf-8")
    view = dir_view(tmp_path)
    with page_bases.watching():
        _read(tmp_path)
        _put(tmp_path, "two")
        view.files.append("tea.md", b" three")
        _put(tmp_path, "four")
        found = view.pages.read_versioned("tea.md")
        assert found is not None
        view.pages.put("tea.md", b"five", expect=found[1])
        _put(tmp_path, "six")
        view.files.move("tea.md", "cup.md")
        _put(tmp_path, "new")
        view.pages.put("cup.md", b"seven")
        view.pages.delete("cup.md")
        view.pages.put("cup.md", b"eight")
    assert _read(tmp_path) == b"new"


def test_a_versioned_write_over_an_edit_does_not_hide_it(tmp_path: Path) -> None:
    """The edit is on the page then, but not in the text that was made before it."""
    page = tmp_path / "tea.md"
    page.write_text("one", encoding="utf-8")
    view = dir_view(tmp_path)
    with page_bases.watching():
        _read(tmp_path)
        page.write_text("one, by the owner", encoding="utf-8")
        found = view.pages.read_versioned("tea.md")
        assert found is not None
        view.pages.put("tea.md", found[0] + b", stamped", expect=found[1])
        with pytest.raises(PageChanged):
            _put(tmp_path, "two")
    assert _read(tmp_path) == b"one, by the owner, stamped"


def test_a_page_somebody_else_made_meanwhile_is_not_written_over(tmp_path: Path) -> None:
    with page_bases.watching():
        assert _read(tmp_path) is None
        (tmp_path / "tea.md").write_text("by the owner", encoding="utf-8")
        with pytest.raises(PageChanged):
            _put(tmp_path, "two")


def test_the_page_of_a_private_location_is_not_named(tmp_path: Path) -> None:
    backend = files_backend.FilesBackend(
        tmp_path, files_backend.SURFACE_LAYOUT, sensitive=True
    )
    key = files_backend.Key("pages", "joe-brown.md")
    backend.put(key, b"one")
    with page_bases.watching():
        backend.read(key)
        (tmp_path / "joe-brown.md").write_bytes(b"two")
        with pytest.raises(PageChanged) as caught:
            backend.put(key, b"three")
    assert "brown" not in str(caught.value)
    assert "a page in a private location" in str(caught.value)


def test_a_write_from_another_thread_is_ours(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    (tmp_path / "tea.md").write_text("one", encoding="utf-8")
    with page_bases.watching(), ThreadPoolExecutor(1) as pool:
        _read(tmp_path)
        pool.submit(_put, tmp_path, "two").result()
        _put(tmp_path, "three")
    assert local.probe(tmp_path / "tea.md").exists
    assert _read(tmp_path) == b"three"
