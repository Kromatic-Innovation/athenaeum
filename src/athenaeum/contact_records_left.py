# SPDX-License-Identifier: Apache-2.0
"""Which contact files of a person stay after ``athenaeum retire`` (athenaeum#4570).

Retiring a page renames its contact records to ``.retired``, and a merge or a repair did the same
before. Those files stay, without a time limit, and so does what somebody else's record took
over. :func:`contacts_left` names them for the owner who ran the command. A name can be made from
an address, so nothing here may go into a log, a commit message or an answer over HTTP.

Layering: L3, beside :mod:`athenaeum.contact_record_undo`. Read-only.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from athenaeum import pii
from athenaeum.contact_record_fold import _identifier_keys
from athenaeum.contact_record_undo import (
    _came_back_by_hand,
    _into,
    _ledger,
    _read,
    _retired,
    _uid_of,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import DirView, undo_copies_below


@dataclass
class ContactsLeft:
    """What stays of one person. File names only, never a value."""

    uid: str
    files: list[str] = field(default_factory=list)
    #: ``(file, uid)`` of the records of others that took values of this person over.
    with_others: list[tuple[str, str]] = field(default_factory=list)
    #: ``.retired`` files that cannot be read, so they may be of this person.
    unread: list[str] = field(default_factory=list)
    copies: int = 0
    copies_until: date | None = None  # in the local time zone

    def __bool__(self) -> bool:
        return bool(self.files or self.with_others or self.copies)


def retired_files(view: DirView, uid: str) -> list[Path]:
    """The ``.retired`` records of *uid* in the contacts folder *view*."""
    if not view.present():
        return []
    return [view.root / record.name for record in _retired(view) if _uid_of(record) == uid]


def _took_over(view: DirView, uid: str) -> set[str]:
    """The uids the records of *uid* were folded into, over any number of merges."""
    steps = {(_uid_of(record), _into(record)) for record in _retired(view)}
    for row in _ledger(view.root).folded.values():
        if not _came_back_by_hand(view, row):
            steps.add((row["uid"], str(row["folded_into"])))
    found, todo = set[str](), {uid}
    while todo:
        todo = {into for who, into in steps if who in todo and into} - found - {uid}
        found |= todo
    return found


def contacts_left(
    view: DirView,
    uid: str,
    *,
    cache_dir: Path | None,
    window_days: int,
    renamed: Collection[Path] = (),
    removed: Collection[Path] = (),
) -> ContactsLeft:
    """What stays of *uid* in the contacts folder *view*, and in the undo area.

    For a dry run: *renamed* are the live records that would become ``.retired``, *removed*
    the files that would go.
    """
    out, root = ContactsLeft(uid), view.root
    if not view.present():
        return out
    index = pii.TolerantRecordIndex(root)

    def name(path: Path) -> str:
        return path.relative_to(root).as_posix()

    def listed(path: Path) -> set[str]:
        record = _read(view, name(path))
        return set() if record is None else _identifier_keys(record.meta)

    own = [*index.all_by_uid(uid), *retired_files(view, uid)]
    values = {key for path in own for key in listed(path)}
    out.files = [
        name(pii._retired_path_for(path) if path in renamed else path)
        for path in own
        if path not in removed
    ]
    out.unread = [r.name for r in _retired(view) if not r.meta and r.name not in out.files]
    others = _took_over(view, uid)
    copies: list[float] = []
    of_others: list[tuple[float, set[str]]] = []
    for path, at, data in undo_copies_below(root, cache_dir=cache_dir):
        meta, _ = parse_frontmatter(data.decode("utf-8", "replace"))
        if any(pii._in_whole_pages(part) for part in path.parts):
            continue
        whose, keys = str(meta.get("uid") or ""), _identifier_keys(meta)
        if whose == uid:
            values |= keys
            copies.append(at)
        elif whose in others:
            of_others.append((at, keys))
    copies += [at for at, keys in of_others if keys & values]
    for other in sorted(others):
        for path in [*index.all_by_uid(other), *retired_files(view, other)]:
            # With no value of theirs left to compare, it may have some.
            if not values or listed(path) & values:
                out.with_others.append((name(path), other))
    out.copies = len(copies)
    if copies:
        out.copies_until = datetime.fromtimestamp(max(copies) + window_days * 86400).date()
    return out


__all__ = ["ContactsLeft", "contacts_left", "retired_files"]
