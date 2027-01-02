# SPDX-License-Identifier: Apache-2.0
"""What a note in ``raw/`` already did, so that trying it again does nothing twice
(athenaeum#4562).

A note's questions are asked, its pages written one after the other, and its raw file is
removed last. When something fails or the process ends on the way, the note stays in
``raw/`` and a later run compiles all of it again. ``wiki/_note_progress.json`` has an entry
for each such note: the lines it added to each page, which pages it made, and the questions
it asked.

**An entry is only a hint where to look.** A page has the note's text when every line the
note added is on it now, and a question was asked when it is in the queue or its archive now.
Whatever else happened, such as a page put back, a sync that kept the other side or a line
somebody changed, the text is added again. At worst a text is there twice, never lost.

The file is in the store and not in the cache, because with a synced store another machine
meets the same page and the same note. It is committed, and holds hashes only, each keyed
with the SHA-256 of the note's bytes, which is not in it. So nobody without the note can read
a name or a text from it. Somebody who knows all of a note but one value can test guesses of
that value. What a note did with a page outside the wiki folder, or asked about a private
page, and all that a private note did, is kept in the cache of this machine only; another
machine may do that part again. Where pages can go to a private place, a note that another
machine began is taken for one that may have made such a page.

An entry belongs to one version of a note. It goes with the raw file, and that of a note
which was changed or taken away goes at the start of the next run.

Layering: tier 4 (records).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.answers import parse_block, split_question_blocks
from athenaeum.models import (
    EntityIndex,
    EscalationItem,
    RawFile,
    match_frontmatter,
    parse_frontmatter,
)
from athenaeum.page_labels import labels_of
from athenaeum.privacy_rules import page_rules
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    ConflictError,
    dir_view,
    location_of,
    location_of_note,
    raw_hold,
    store_config,
    types_off_the_index,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

__all__ = [
    "ALREADY_WRITTEN",
    "NOTE_PROGRESS_NAME",
    "NoteProgress",
    "forget_absent_notes",
    "merge_progress",
    "note_finished",
    "only_says_again",
    "progress_of",
]

log = logging.getLogger(__name__)

NOTE_PROGRESS_NAME = "_note_progress.json"
#: The reason in the drop ledger for :meth:`NoteProgress.has_text_about`.
ALREADY_WRITTEN = "said by name only, of the page an earlier run made from this note"
_QUESTIONS = ("_pending_questions.md", "_pending_questions_archive.md")

_FOOTNOTE = re.compile(r"\[\^[^\]\s]+\]:?")
#: Hashes are written in letters, so that no detector takes their digits for a number.
_LETTERS = str.maketrans("0123456789", "ghijklmnop")

#: ``{key of the note: {"q <question>": [blocks], "p <page>": [lines], "m <page>": []}}``, all
#: hashes; "m" is for a page the note made. ``"x": []`` says that it wrote one outside the wiki,
#: or may have; "s" stands for the entry in the store as this machine last left it. Both are in
#: the cache only.
_Entries = dict[str, dict[str, list[str]]]


def _parsed(data: bytes) -> _Entries:
    """The entries in *data*. ``ValueError`` when it is not such a file."""
    notes = json.loads(data.decode("utf-8"))
    if not isinstance(notes, dict) or not all(
        isinstance(entry, dict)
        and all(isinstance(m, list) and all(isinstance(x, str) for x in m) for m in entry.values())
        for entry in notes.values()
    ):
        raise ValueError("not a list of notes")
    return notes


def merge_progress(*sides: bytes | None) -> bytes | None:
    """The file a merge of two changed ones leaves. What is known of one page or question on
    both sides is joined, so that more has to be there before it counts as done."""
    merged: _Entries = {}
    for side in sides:
        try:
            notes = {} if side is None else _parsed(side)
        except ValueError:
            continue
        for key, entry in notes.items():
            merged[key] = _joined(merged.get(key, {}), entry)
    return _rendered(merged) if merged else None


def _joined(one: dict[str, list[str]], two: dict[str, list[str]]) -> dict[str, list[str]]:
    return {what: sorted({*one.get(what, ()), *two.get(what, ())}) for what in {*one, *two}}


def _rendered(notes: _Entries) -> bytes:
    return (json.dumps(notes, indent=1, sort_keys=True) + "\n").encode("utf-8")


class _File:
    """The record in the store, or with *own* the part in the cache of this machine."""

    def __init__(self, store: StorageFacade, location: str | None, own: bool) -> None:
        self._store, self._location, self._own = store, location, own

    def load(self) -> tuple[_Entries, str | None]:
        """Every entry, and the version of the file. An unreadable file has no entry."""
        version = None
        try:
            if self._own:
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

    def change(self, key: str, entry: dict[str, list[str]] | None) -> None:
        """Make *entry* the one of the note *key*; ``None`` takes it out."""
        for attempt in range(3):
            notes, version = self.load()
            if notes.get(key) == entry:
                return
            notes.pop(key, None)
            if entry is not None:
                notes[key] = entry
            try:
                return self._write(notes, version)
            except Exception as exc:  # noqa: BLE001 - as for the read
                if not isinstance(exc, ConflictError) or attempt == 2:
                    return self._say("written", exc)

    def _write(self, notes: _Entries, version: str | None) -> None:
        if self._own:
            area, name = raw_hold.own_list(self._store, NOTE_PROGRESS_NAME, self._location)
            area.put(name, _rendered(notes)) if notes else area.delete(name)
        elif notes:
            self._store.state.put(
                NOTE_PROGRESS_NAME, _rendered(notes), expect=version, location=self._location
            )
        elif version is not None:
            self._store.state.delete(NOTE_PROGRESS_NAME, expect=version, location=self._location)

    def _say(self, what: str, exc: Exception) -> None:
        log.warning(
            "%s cannot be %s (%s): a note that is tried again may add its text or ask its "
            "questions a second time",
            NOTE_PROGRESS_NAME,
            what,
            type(exc).__name__,
        )


def _keeps_pages_apart(config: dict[str, Any] | None) -> bool:
    """Whether a page type, a label or a route sends something to a private place."""
    try:
        labels = labels_of(config)
        return bool(page_rules(config).rules or types_off_the_index(config) or labels)
    except ValueError:  # settings that cannot be read: nobody can say that they do not
        return True


def _mark(secret: str, *parts: str) -> str:
    """The keyed hash that stands for *parts*; *secret* is the SHA-256 of the note."""
    digest = hmac.new(secret.encode("ascii"), "\0".join(parts).encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()[:32].translate(_LETTERS)


class NoteProgress:
    """What earlier runs did with one version of a note, and what this one does."""

    def __init__(self, store: StorageFacade, raw: RawFile, location: str | None = None) -> None:
        self._store, self._raw, self._location = store, raw, location
        self._key = self._mark("note", raw.ref)
        self._files = [_File(store, location, own) for own in (False, True)]
        self._did = [dict(file.load()[0].get(self._key, {})) for file in self._files]
        self._apart = _keeps_pages_apart(store_config(store))
        shared, own = self._did
        if self._apart and shared and own.get("s") != self._seen():
            own["x"] = []  # begun or gone on with by another machine: it may have made one
        #: What earlier runs did. What this one does is for the next.
        self._before = _joined(*self._did)
        self._had: Counter[str] = Counter()
        self._makes = False
        self._blocks: set[str] = set()

    def _mark(self, *parts: str) -> str:
        return _mark(self._raw.read_hash or "", *parts)

    def _put(self, marks: Iterable[str], of: Iterable[str], *, private: bool) -> None:
        """Keep *marks* as what shows that each *of* these was done."""
        if self._raw.read_hash is None:
            return  # never read from its file: there is nothing to know it by
        own = private or self._is_private()
        self._did[own] = {**self._did[own], **dict.fromkeys(of, sorted(marks))}
        if self._apart and not own:  # first, so that a stop in between tells too little
            self._did[True]["s"] = self._seen()
            self._files[True].change(self._key, self._did[True])
        self._files[own].change(self._key, self._did[own])

    def _seen(self) -> list[str]:
        """What stands for the entry in the store as this machine knows it."""
        return [self._mark("seen", json.dumps(self._did[False], sort_keys=True))]

    def _is_private(self) -> bool:
        """Whether the note itself is private, or cannot be read. One that only may be, by a
        rule for what it does not say, has its entry in the store: that holds hashes only, and
        another machine needs it."""
        guard = self._raw.note_guard
        try:
            if guard is not None and guard.restricted:
                return True
            return location_of_note(self._store, self._raw.ref, self._raw.content) is not None
        except (OSError, ValueError):
            return True

    def finished(self) -> None:
        """The raw file is gone."""
        for file, did in zip(self._files, self._did, strict=True):
            if did:
                file.change(self._key, None)

    # -- pages ---------------------------------------------------------------

    def has_text(self, path: Path) -> bool:
        """Whether every line an earlier run added to the page at *path* is on it now. A page
        is written once, with every update the note has for it (athenaeum#4573)."""
        text = _read(path) if self._before else None
        added = self._before.get(self._page(path, text)) if text is not None else None
        return bool(added) and self._marks(_lines(text)).issuperset(added or ())

    @property
    def has_written(self) -> bool:
        """Whether an earlier run wrote a page from this note: then it is not one that nothing
        was made from, whatever this run makes of it."""
        return any(what.startswith(("m ", "p ")) for what in self._before)

    @property
    def private_names(self) -> set[str]:
        """What stands for the pages outside the wiki that an earlier run wrote, or may have
        written on another machine. While it is not empty, no public question or row may quote
        the note."""
        return {"a page in a private place"} if "x" in self._before else set()

    def made(self, uid: str) -> bool:
        """Whether an earlier run made the page *uid* from this note."""
        return f"m {self._mark('page', uid)}" in self._before

    def has_text_about(self, name: str, index: EntityIndex) -> bool:
        """:meth:`has_text` for the page called *name*, when this note made it. A page that was
        there before can have one thing the note says about somebody, while another was asked."""
        found = index.lookup(name)
        return found is not None and self.made(found.uid) and self.has_text(found.path)

    def _marks(self, lines: Iterable[str]) -> set[str]:
        return {self._mark("line", line) for line in lines}

    def _page(self, path: Path, text: str | None) -> str:
        """A page by its uid, which outlives a rename, or else by its file name."""
        meta = parse_frontmatter(text or "")[0] or {}
        return f"p {self._mark('page', str(meta.get('uid') or path.name))}"

    def writing(self, path: Path, text: str) -> None:
        """The note is about to write *text* to the page at *path*."""
        before = _read(path)
        self._makes, self._had = before is None, _lines(before)
        self._note_page(path, text)

    def wrote(self, path: Path) -> None:
        """The page is written. What the store made of the text is what counts."""
        self._note_page(path, _read(path))

    def _note_page(self, path: Path, text: str | None) -> None:
        if text is None:
            return
        # A heading, a rule or a line that was there before proves little, so they count only
        # when the note added nothing else.
        more = _lines(text) - self._had
        telling = [
            line
            for line in more
            if not line.startswith("#") and any(map(str.isalnum, line)) and line not in self._had
        ]
        page = self._page(path, text)
        if self._outside(path):
            self._put((), ["x"], private=True)
        if self._makes:
            self._put((), [f"m{page[1:]}"], private=self._outside(path))
        if more:
            self._put(self._marks(telling or more), [page], private=self._outside(path))

    def _outside(self, path: Path) -> bool:
        """Whether *path* is no page of the wiki the note is compiled into."""
        try:
            found = location_of(self._store, path.parent, "wiki")
        except TypeError:  # no folder of pages of this store
            return True
        return found != (self._location or DEFAULT_ADAPTER_NAME)

    # -- questions -----------------------------------------------------------

    def _question(self, item: EscalationItem) -> str:
        said = (item.entity_name, item.conflict_type, item.description)
        return f"q {self._mark('question', *said)}"

    def _in_queue(self, refs: Iterable[str] | None = None) -> set[str]:
        """The blocks in the queue and its archive, only those from *refs* when given."""
        found = set()
        wanted = None if refs is None else [f"(from {ref})" for ref in refs]
        for name in _QUESTIONS:
            try:
                data = self._store.queue.read(name, location=self._location)
            except (OSError, ValueError):  # not there, or closed: then nothing was asked
                continue
            for block in split_question_blocks(data.decode("utf-8", "replace")):
                head = block.split("\n", 1)[0]
                if wanted is not None and not any(ref in head for ref in wanted):
                    continue
                if (question := parse_block(block, block_index=0)) is not None:
                    found.add(self._mark("block", question.id))
        return found

    def unasked(self, items: Sequence[EscalationItem]) -> list[EscalationItem]:
        """Those of *items* that no earlier run asked, or that are not in the queue now."""
        if not items:
            return []
        self._blocks = self._in_queue([self._raw.ref])
        asked = [self._before.get(self._question(item)) for item in items]
        there = self._in_queue() if any(asked) else set()
        return [
            item
            for item, blocks in zip(items, asked, strict=True)
            if not blocks or not there.issuperset(blocks)
        ]

    def asked(
        self, items: Sequence[EscalationItem], public: Sequence[EscalationItem], *, private: bool
    ) -> None:
        """*items* were asked as *public*. *private*: without their text, which is about a
        private page. Nothing is kept unless each has a block of its own: one that was joined
        to another question is asked again, and joined again."""
        blocks = self._in_queue({item.raw_ref for item in public}) - self._blocks
        if items and len(blocks) >= len(public):
            self._put(blocks, map(self._question, items), private=private)


def _lines(text: str | None) -> Counter[str]:
    """The lines of the body of *text*, and how often each is there, without footnote numbers."""
    block = match_frontmatter(text or "")
    body = (text or "")[block.end() if block else 0 :]
    lines = (_FOOTNOTE.sub("", line).strip() for line in body.splitlines())
    return Counter(line for line in lines if line)


#: A line of its own that stands over what follows, as a heading does.
_LABEL = re.compile(r"(\*\*|__).+(\*\*|__):?|.+:")
_LIST_ITEM = re.compile(r"([-*+]|\d+[.)])\s")


def _placed(text: str | None) -> tuple[Counter[tuple[str, ...]], Counter[str]]:
    """The lines of the body of *text*, each after what it stands under: its headings, a label
    over it, the first row of its table, and for a list the line before it and the items it
    is part of. Then the footnotes, without their numbers."""
    block = match_frontmatter(text or "")
    rows = (text or "")[block.end() if block else 0 :].splitlines()
    lines: Counter[tuple[str, ...]] = Counter()
    notes: Counter[str] = Counter()
    headings: list[tuple[int, str]] = []
    items: list[tuple[int, str]] = []
    label = intro = table = ""
    for row, following in zip(rows, [*rows[1:], ""], strict=True):
        line = _FOOTNOTE.sub("", row).strip()
        if not line:
            table = ""
            continue
        if re.match(r"\s*\[\^[^\]\s]+\]:", row):
            notes[line] += 1
            continue
        level = len(line) - len(line.lstrip("#"))
        if re.fullmatch(r"=+|-{2,}", following.strip()) and not line.startswith(("|", "-")):
            level = 1 if "=" in following else 2
        indent = len(row) - len(row.lstrip())
        if level:
            headings = [(n, text) for n, text in headings if n < level]
            items, label, intro = [], "", ""
        elif _LIST_ITEM.match(line):
            items = [(n, text) for n, text in items if n < indent]
        elif not indent:
            items = []
        elif items:
            items = [(n, text) for n, text in items if n < indent]
        if line.startswith("|"):
            table = table or line
        under = [text for _, text in headings] + [label, table]
        if items or _LIST_ITEM.match(line):
            under += [intro, *(text for _, text in items)]
        lines[(*under, line)] += 1
        if level:
            headings.append((level, line))
        elif _LIST_ITEM.match(line):
            items.append((indent, line))
        elif not items:
            intro = line
            label = line if _LABEL.fullmatch(line) else label
    return lines, notes


def only_says_again(path: Path, before: str, after: str) -> bool:
    """Whether *after*, a second update of the page at *path* by one note, adds the whole of
    what the first one, *before*, added, in the same place, and nothing else.

    Anything else counts: a line that was on the page before the note, the same line under
    another heading or list item, or a part of it. A line too much is better than one lost."""
    (page, page_notes), (had, had_notes) = _placed(_read(path)), _placed(before)
    has, has_notes = _placed(after)
    if had - has or had_notes - has_notes:
        return False
    return bool(has - had) and has - had == had - page and not (
        (has_notes - had_notes) - (had_notes - page_notes)
    )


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


def forget_absent_notes(
    raws: Iterable[RawFile], store: StorageFacade, location: str | None = None
) -> None:
    """Take out the entry of each note that is not among *raws*, all that are in ``raw/``, with
    the text it was made for. Notes are read for this only while there are entries."""
    files = [_File(store, location, own) for own in (False, True)]
    known = [set(file.load()[0]) for file in files]
    if not any(known):
        return
    try:
        here = {
            _mark(hashlib.sha256(raw.reader.read(raw.path)).hexdigest(), "note", raw.ref)
            for raw in raws
        }
    except OSError:
        return  # not known to be gone
    for file, keys in zip(files, known, strict=True):
        for key in keys - here:
            file.change(key, None)
