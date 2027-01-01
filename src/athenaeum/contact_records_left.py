# SPDX-License-Identifier: Apache-2.0
"""Which contact files of a person stay after ``athenaeum retire`` (athenaeum#4570).

Retiring a page renames its contact records to ``.retired``, and a merge or a repair did the same
before. Those files stay, without a time limit, and so does what somebody else's record took
over. :func:`contacts_left` names them for the owner who ran the command. A name can be made from
an address, so nothing here may go into a log, a commit message or an answer over HTTP.

Layering: L3, beside :mod:`athenaeum.contact_record_undo`. Read-only.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple

from athenaeum import pii
from athenaeum.contact_index_cache import has_records
from athenaeum.contact_record_fold import _identifier_keys
from athenaeum.contact_record_undo import (
    _came_back_by_hand,
    _first_name,
    _into,
    _ledger,
    _read,
    _Record,
    _uid_of,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import (
    AccessDenied,
    DirView,
    HistoryError,
    is_within_path,
    repository,
    undo_copies_below,
)


@dataclass(frozen=True)
class ContactPlace:
    """One private folder with contact records. *label* is before the names of its files."""

    view: DirView
    label: str = ""
    #: For one that is not there: what says that it should be (:func:`trace_of`).
    trace: str = ""

    def name(self, path: Path) -> str:
        return self.label + path.relative_to(self.view.root).as_posix()


class ContactTie(NamedTuple):
    """What a person has to do with the private folders."""

    expected: bool  #: the contact details of such a page are kept there
    known: bool  #: the merge ledger says that a merge folded contact records of this person
    pointer: bool = False  #: the page says that a value of it is kept in the first of them


@dataclass
class ContactsLeft:
    """What stays of one person. File names only, never a value."""

    uid: str
    files: list[str] = field(default_factory=list)
    #: ``(file, uid)`` of the records of others that took values of this person over.
    with_others: list[tuple[str, str]] = field(default_factory=list)
    #: Files that cannot be read, so they may be of this person.
    unread: list[str] = field(default_factory=list)
    #: Why what stays is not known: a folder that is away, or is the wrong one.
    unknown: list[str] = field(default_factory=list)
    #: The folders for contact details that are not there, when nothing says that they were.
    never_made: list[Path] = field(default_factory=list)
    copies: int = 0  # at least; a copy that cannot be read is not counted
    copies_until: date | None = None  # in the local time zone

    def __bool__(self) -> bool:
        return bool(
            self.files or self.with_others or self.unread or self.unknown or self.copies
        )


def trace_of(root: Path, store_root: Path, *, folded: bool, cache_dir: Path | None) -> str:
    """What says that the contacts folder *root*, which is not there, should be; else ``""``.

    A folder inside the store is made with its first record, so a store that never had one is
    an ordinary store. *folded*: the merge ledger has folded contact records.
    """
    if not is_within_path(root, store_root):
        return "the settings name this place outside the store"
    if folded:
        return "the merge ledger has contact records that a merge folded"
    if cache_dir is not None and has_records(root, cache_dir):
        return "the contact index in the cache lists records of it"
    if any(True for _ in undo_copies_below(root, cache_dir=cache_dir)):
        return "the cache has undo copies of records in it"
    repo = repository(store_root)
    try:
        if repo is not None and repo.head() and repo.log(root, follow=False):
            return "the git history has files in it"
    except HistoryError:
        return "the git history cannot be read"
    return ""


def place_problems(places: Sequence[ContactPlace], tie: ContactTie) -> list[str]:
    """Why what *places* have of the person of *tie* is not known."""
    if not (tie.expected or tie.known):
        return []
    found = []
    for number, place in enumerate(places):
        first = number == 0
        trace = place.trace
        if not trace and first and tie.pointer:
            trace = "the page says that a value of it is kept there"
        found.append(_problem(place.view, known=tie.known and first, trace=trace))
    return [why for why in found if why]


def _problem(view: DirView, *, known: bool, trace: str) -> str | None:
    if not view.present():
        return f"the private folder {view.root} is not there, and {trace}" if trace else None
    if known and not pii._present(pii.default_record_retirement_log_path(view.root)):
        return (
            f"the private folder {view.root} has no list of folded records, although a merge "
            "folded some of this person, so it may be the wrong one"
        )
    return None


def _put_away(view: DirView) -> Iterator[tuple[Path, _Record | None]]:
    """Each ``.retired`` record, with ``None`` for one that cannot be read."""
    for listed in view.files.list():
        name = listed.key.name
        if name.endswith(pii.RETIRED_RECORD_SUFFIX) and not pii._in_whole_pages(name):
            yield view.root / name, _readable(view, name)


def _readable(view: DirView, name: str) -> _Record | None:
    try:
        record = _read(view, name)
    except AccessDenied:
        raise
    except OSError:
        return None
    return record if record is not None and record.meta else None


def _is_of(record: _Record, uid: str) -> bool:
    """Whether a retired *record* is of *uid*: by its field, else by how the file is called."""
    stem = Path(_first_name(record.name)).stem
    return _uid_of(record) == uid or (not record.meta.get("uid") and stem.startswith(f"{uid}-"))


def retired_files(view: DirView, uid: str) -> list[Path]:
    """The ``.retired`` records of *uid* in the contacts folder *view*."""
    if not view.present():
        return []
    return [path for path, record in _put_away(view) if record and _is_of(record, uid)]


def took_in(view: DirView, uid: str) -> bool:
    """Whether a folded record says that it went into a record of *uid*."""
    if not view.present():
        return False
    rows = _ledger(view.root).folded.values()
    return any(row["folded_into"] == uid and not _came_back_by_hand(view, row) for row in rows) or (
        any(record and _into(record) == uid != _uid_of(record) for _, record in _put_away(view))
    )


def _took_over(view: DirView, uid: str) -> set[str]:
    """The uids the records of *uid* were folded into, over any number of merges."""
    steps = {(_uid_of(record), _into(record)) for _, record in _put_away(view) if record}
    steps |= {(uid, _into(r)) for _, r in _put_away(view) if r and _is_of(r, uid)}
    for row in _ledger(view.root).folded.values():
        if not _came_back_by_hand(view, row):
            steps.add((row["uid"], str(row["folded_into"])))
    found, todo = set[str](), {uid}
    while todo:
        todo = {into for who, into in steps if who in todo and into} - found - {uid}
        found |= todo
    return found


def contacts_left(
    places: Iterable[ContactPlace],
    uid: str,
    *,
    tie: ContactTie,
    cache_dir: Path | None,
    window_days: int,
    renaming: bool = False,
    removed: Collection[Path] = (),
) -> ContactsLeft:
    """What stays of *uid* in *places*, and in the undo area.

    For a dry run: *renaming* when the live records
    of the first place would become ``.retired``, and *removed* are the files that would go.
    """
    places = list(places)
    out = ContactsLeft(uid, unknown=place_problems(places, tie))
    if tie.expected and not out.unknown:
        out.never_made = [p.view.root for p in places if not p.view.present()]
    values: set[str] = set()
    copies: list[tuple[float, bool, set[str]]] = []
    for number, place in enumerate(places):
        if place.view.present():
            moved = renaming and number == 0
            values |= _look_in(place, uid, out, renaming=moved, removed=removed)
        for path, at, data in undo_copies_below(place.view.root, cache_dir=cache_dir):
            meta, _ = parse_frontmatter(data.decode("utf-8", "replace"))
            if not any(pii._in_whole_pages(part) for part in path.parts):
                theirs = str(meta.get("uid") or "") == uid
                copies.append((at, theirs, _identifier_keys(meta)))
    for _, theirs, keys in copies:
        values |= keys if theirs else set()
    # After a removal the copies are what is left to compare with.
    for place in places:
        if place.view.present():
            out.with_others += _with_others(place, uid, values)
    # A copy of somebody else's record counts when it has an address or number of this person.
    times = [at for at, theirs, keys in copies if theirs or keys & values]
    out.copies = len(times)
    if times:
        out.copies_until = datetime.fromtimestamp(max(times) + window_days * 86400).date()
    return out


def _look_in(
    place: ContactPlace,
    uid: str,
    out: ContactsLeft,
    *,
    renaming: bool,
    removed: Collection[Path],
) -> set[str]:
    """Add to *out* what stays in *place*; the addresses and numbers of *uid* there."""
    view, index = place.view, pii.TolerantRecordIndex(place.view.root)
    values: set[str] = set()
    for path in dict.fromkeys([*index.records_of(uid), *index.unopened()]):
        if (read := _readable(view, path.relative_to(view.root).as_posix())) is None:
            out.unread.append(place.name(path))
            continue
        values |= _identifier_keys(read.meta)
        if path not in removed:
            out.files.append(place.name(pii._retired_path_for(path) if renaming else path))
    for path, record in _put_away(view):
        if record is None:
            out.unread.append(place.name(path))
        elif _is_of(record, uid):
            values |= _identifier_keys(record.meta)
            if path not in removed:
                out.files.append(place.name(path))
    return values


def _with_others(place: ContactPlace, uid: str, values: set[str]) -> Iterator[tuple[str, str]]:
    """The records in *place* of those *uid* was folded into that have some of *values*."""
    view, index = place.view, pii.TolerantRecordIndex(place.view.root)
    for other in sorted(_took_over(view, uid)):
        for path in [*index.all_by_uid(other), *retired_files(view, other)]:
            record = _readable(view, path.relative_to(view.root).as_posix())
            keys = _identifier_keys(record.meta) if record else set()
            # With no value of theirs left to compare, it may have some.
            if not values or keys & values:
                yield place.name(path), other


__all__ = [
    "ContactPlace",
    "ContactTie",
    "ContactsLeft",
    "contacts_left",
    "place_problems",
    "retired_files",
    "took_in",
    "trace_of",
]
