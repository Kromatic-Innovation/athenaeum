# SPDX-License-Identifier: Apache-2.0
"""What a note in ``raw/`` already did, so that trying it again does nothing twice
(athenaeum#4562).

A note's questions are asked, its pages written one after the other, and its raw file is
removed last. When something fails or the process ends on the way, the note stays in
``raw/`` and a later run compiles all of it again. ``wiki/_note_progress.json`` has an entry
for each such note: which pages have its text, and which questions were asked. The file is
gone when no note is under way.

It is in the store and not in the cache, because with a synced store another machine meets
the same page and the same note. It is committed, so it must say nothing:

* An entry is a day and a set of hashes: no name, no text, no value.
* Every hash is keyed with the SHA-256 of the note's bytes, which is not in the file.
  Somebody without the note can check no guess against it.
* The note itself may be public, and then a guess could be checked. So what a note did with
  a page outside the wiki folder, or asked about a private page, and all that a private note
  did, is kept in the cache of this machine only. Nothing in the file shows that there is
  more. Another machine may do that part again.

An entry belongs to one version of a note: a note that was changed has none, and is compiled
whole. Losing the file, or an entry, never holds a note back and never loses text. At worst
the note's text is added again; the log says so when the file cannot be read or written.

Layering: tier 4 (records).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.clock import now_iso
from athenaeum.models import EscalationItem, RawFile, match_frontmatter, parse_frontmatter
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    ConflictError,
    dir_view,
    location_of,
    note_is_private,
    raw_hold,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

__all__ = ["NOTE_PROGRESS_NAME", "NoteProgress", "merge_progress", "note_finished", "progress_of"]

log = logging.getLogger(__name__)

NOTE_PROGRESS_NAME = "_note_progress.json"

#: An entry not touched for this long is dropped: its note was changed or removed by hand.
_KEPT = timedelta(days=180)
#: A line this long stands for the text it is from. A shorter one may be in any page.
_TELLING = 20
#: How many lines of a page are remembered, the longest first.
_LINES = 8

_FOOTNOTE = re.compile(r"\[\^[^\]\s]+\]:?")
#: Hashes are written in letters, so that no detector takes their digits for a number.
_LETTERS = str.maketrans("0123456789", "ghijklmnop")

_Entries = dict[str, dict[str, Any]]


def _parsed(data: bytes) -> _Entries:
    """The entries in *data*. ``ValueError`` when it is not such a file."""
    found = json.loads(data.decode("utf-8"))
    notes = found.get("notes") if isinstance(found, dict) else None
    if not isinstance(notes, dict) or not all(
        isinstance(entry, dict)
        and isinstance(entry.get("at"), str)
        and isinstance(entry.get("did"), list)
        and all(isinstance(mark, str) for mark in entry["did"])
        for entry in notes.values()
    ):
        raise ValueError("not a list of notes")
    return notes


def _rendered(notes: _Entries) -> bytes:
    return (json.dumps({"notes": notes}, indent=1, sort_keys=True) + "\n").encode("utf-8")


def merge_progress(*sides: bytes | None) -> bytes | None:
    """The file a merge of two changed ones leaves: what either side did was done."""
    merged: _Entries = {}
    for side in sides:
        try:
            notes = {} if side is None else _parsed(side)
        except ValueError:
            continue
        for key, entry in notes.items():
            other = merged.get(key, {"at": "", "did": []})
            merged[key] = {
                "at": max(entry["at"], other["at"]),
                "did": sorted({*entry["did"], *other["did"]}),
            }
    return _rendered(merged) if merged else None


class NoteProgress:
    """What earlier runs did with one version of a note, and what this one does."""

    def __init__(self, store: StorageFacade, raw: RawFile, location: str | None = None) -> None:
        self._store, self._raw, self._location = store, raw, location
        self._secret = (raw.read_hash or "").encode("ascii")
        self._key = self._mark("note", raw.ref)
        #: The pages written by this run: a second part of the note may still join them.
        self._now: set[str] = set()
        #: What is known of the note: the marks in the store's file, and in this machine's.
        self._did = {own: self._load(own)[0].get(self._key, {}).get("did", []) for own in _BOTH}
        self._private: bool | None = None

    def _mark(self, *parts: str) -> str:
        digest = hmac.new(self._secret, "\0".join(parts).encode("utf-8"), hashlib.sha256)
        return digest.hexdigest()[:32].translate(_LETTERS)

    def _known(self, *parts: str) -> bool:
        mark = self._mark(*parts)
        return any(mark in marks for marks in self._did.values())

    # -- the two files -------------------------------------------------------

    def _load(self, own: bool) -> tuple[_Entries, str | None]:
        """Every entry of one file, and its version. An unreadable file has no entry."""
        version = None
        try:
            if own:
                area, name = raw_hold.own_list(self._store, NOTE_PROGRESS_NAME, self._location)
                return _parsed(area.read(name)), None
            meta = self._store.state.meta(NOTE_PROGRESS_NAME, location=self._location)
            if meta is None:
                return {}, None
            version = meta.version
            data = self._store.state.read(NOTE_PROGRESS_NAME, location=self._location)
            return _parsed(data), version
        except FileNotFoundError:
            return {}, None
        except Exception as exc:  # noqa: BLE001 - no fault of this file may hold a note back
            self._say("read", exc)
            return {}, version

    def _say(self, what: str, exc: Exception) -> None:
        log.warning(
            "%s cannot be %s (%s): a note that is tried again may add its text or ask its "
            "questions a second time",
            NOTE_PROGRESS_NAME,
            what,
            type(exc).__name__,
        )

    def _write(self, own: bool, notes: _Entries, version: str | None) -> None:
        data = _rendered(notes)
        if own:
            area, name = raw_hold.own_list(self._store, NOTE_PROGRESS_NAME, self._location)
            area.put(name, data) if notes else area.delete(name)
            return
        state, name = self._store.state, NOTE_PROGRESS_NAME
        if notes:
            state.put(name, data, expect=version, location=self._location)
        elif version is not None:
            state.delete(name, expect=version, location=self._location)

    def _save(self, own: bool, *, done: bool = False) -> None:
        """Put the note's entry in one file, or take it out when the note is *done*."""
        if not self._secret:
            return  # never read from its file: there is nothing to know it by
        oldest = now_iso(datetime.now(timezone.utc) - _KEPT)[:10]
        for attempt in range(3):
            notes, version = self._load(own)
            if done and self._key not in notes:
                return
            notes = {k: e for k, e in notes.items() if k != self._key and e["at"] >= oldest}
            if not done:
                notes[self._key] = {"at": now_iso()[:10], "did": sorted(set(self._did[own]))}
            try:
                self._write(own, notes, version)
            except Exception as exc:  # noqa: BLE001 - as for the read
                if isinstance(exc, ConflictError) and attempt < 2:
                    continue
                self._say("written", exc)
            return

    def _add(self, marks: Iterable[str], *, private: bool) -> None:
        own = private or self._is_private()
        new = set(marks) - set(self._did[own])
        if new:
            self._did[own] = [*self._did[own], *new]
            self._save(own)

    def _is_private(self) -> bool:
        """Whether the note itself is private, or cannot be told not to be."""
        if self._private is None:
            guard = self._raw.note_guard
            try:
                self._private = bool(guard is not None and guard.restricted) or note_is_private(
                    self._store, self._raw.ref, self._raw.content
                )
            except (OSError, ValueError):
                self._private = True
        return self._private

    def finished(self) -> None:
        """The raw file is gone."""
        for own in _BOTH:
            if self._did[own]:
                self._save(own, done=True)

    # -- pages ---------------------------------------------------------------

    def _lines(self, text: str | None) -> list[str]:
        """The telling lines of the body of *text*, the longest first."""
        block = match_frontmatter(text or "")
        body = (text or "")[block.end() if block else 0 :]
        lines = {_FOOTNOTE.sub("", line).strip() for line in body.splitlines()}
        return sorted((x for x in lines if len(x) >= _TELLING), key=lambda x: (-len(x), x))

    def has_text(self, path: Path) -> bool:
        """Whether an earlier run wrote this note's text to the page at *path*.

        When the process ended right at the write, the page itself is asked: it is as it
        was before, or has a line the note added. So a page that was put back is written.
        """
        return any(self._did.values()) and self._has_text(path.name, _read(path))

    def _has_text(self, name: str, text: str | None) -> bool:
        if text is None:
            return False
        page = _page_id(name, text)
        if page in self._now:
            return False
        after = self._known("after", page, text)
        if self._known("before", page, text) and not after:
            return False
        return (
            after
            or self._known("done", page)
            or any(self._known("line", page, line) for line in self._lines(text))
        )

    def writing(self, path: Path, text: str) -> None:
        """The note is about to write *text* to the page at *path*."""
        page, before = _page_id(path.name, text), _read(path)
        self._now.add(page)
        marks = [self._mark("after", page, text)]
        if before is not None:
            marks.append(self._mark("before", page, before))
        had = set(self._lines(before))
        added = [line for line in self._lines(text) if line not in had]
        marks += [self._mark("line", page, line) for line in added[:_LINES]]
        self._add(marks, private=self._outside(path))

    def wrote(self, path: Path, text: str) -> None:
        """The page at *path* has *text* now."""
        marks, outside = [self._mark("done", _page_id(path.name, text))], self._outside(path)
        if outside:
            name = str((parse_frontmatter(text)[0] or {}).get("name") or "")
            marks.append(self._mark("made", name.casefold()))
        self._add(marks, private=outside)

    def made(self, name: str) -> bool:
        """Whether an earlier run wrote this note's page *name* outside the wiki. Such a page
        is found by its name only, and a page found there is not written again."""
        return self._known("made", name.casefold())

    def _outside(self, path: Path) -> bool:
        """Whether *path* is no page of the wiki the note is compiled into."""
        try:
            found = location_of(self._store, path.parent, "wiki")
        except TypeError:  # no folder of pages of this store
            return True
        return found != (self._location or DEFAULT_ADAPTER_NAME)

    # -- questions -----------------------------------------------------------

    @staticmethod
    def _question(item: EscalationItem) -> tuple[str, ...]:
        return ("question", item.entity_name, item.conflict_type, item.description)

    def unasked(self, items: Iterable[EscalationItem]) -> list[EscalationItem]:
        """Those of *items* an earlier run did not ask. What is asked about a page comes
        before the page is written, so one about a page that has the text was asked too, in
        whatever words."""
        if not any(self._did.values()):
            return list(items)
        return [
            item
            for item in items
            if not self._known(*self._question(item)) and not self._on_page(item.compiled_page)
        ]

    def _on_page(self, name: str) -> bool:
        """Whether the page a question is about, by its *name* in the wiki, has the text."""
        if not name:
            return False
        try:
            data = self._store.pages.read(name, location=self._location)
        except (OSError, ValueError, KeyError):  # gone, or a path outside the wiki
            return False
        return self._has_text(name, data.decode("utf-8", "replace"))

    def asked(self, items: Iterable[EscalationItem], *, private: bool) -> None:
        """*items* are in the queue now. *private*: without their text, which is about a
        private page."""
        self._add([self._mark(*self._question(item)) for item in items], private=private)


#: The store's file, and the one in the cache of this machine.
_BOTH = (False, True)


def _page_id(name: str, text: str) -> str:
    """A page by its uid, which outlives a rename, or else by its file name."""
    meta = parse_frontmatter(text)[0]
    return str((meta or {}).get("uid") or name)


def _read(path: Path) -> str | None:
    """The page at *path*; ``None`` when there is none or it cannot be read now."""
    try:
        data = dir_view(path.parent).pages.read(path.name)
    except (OSError, ValueError):
        return None
    return None if data is None else data.decode("utf-8", "replace")


def progress_of(raw: RawFile, store: StorageFacade, location: str | None = None) -> NoteProgress:
    """The progress of *raw* into the wiki of *store* at *location*, read once for a run."""
    if raw.progress is None:
        raw.progress = NoteProgress(store, raw, location)
    return raw.progress


def note_finished(raw: RawFile) -> None:
    """Called once the raw file of *raw* is removed."""
    if raw.progress is not None:
        raw.progress.finished()
