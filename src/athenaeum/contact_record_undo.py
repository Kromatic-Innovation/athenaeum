# SPDX-License-Identifier: Apache-2.0
"""Take back the fold of a person's contact records (athenaeum#4558).

:func:`athenaeum.contact_record_fold.fold_contact_record` writes on the folded record what it
changes on the record that stays (:data:`athenaeum.pii.FOLD_UNDO_FIELD`).
:func:`undo_contact_fold` takes back exactly that, and makes the folded record live again:

- what came on the record that stays since the fold stays there. A newer fact about an address
  that goes back, such as a bounce, goes with the address;
- a do-not-email mark is never taken off both. One from after the fold may be about either
  person, so both have it.

When it cannot tell, it changes nothing, says why and names the files. A fold from before the
notes is such a case. So is a value or mark that another record says too, as long as that one is
folded into the same person: it has to be taken back first.

The steps are in an order in which each value and mark is on a live record after every one of
them, and each can be done twice: a run that was stopped is finished by running it again.

Layering: L3, beside :mod:`athenaeum.contact_record_fold`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import contact_patterns, pii, storage
from athenaeum.clock import now_iso
from athenaeum.contact_record_fold import (
    _PER_IDENTIFIER_FACT_FIELDS,
    FOLD_FIELDS,
    _fact_entries,
    _fact_identifier,
    _field_values,
    _identifier_keys,
    _own_text,
    _value_key,
    contacts_directory,
    fold_notes,
    missing_values,
)
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import ConflictError, DirView, dir_view, require_writable_paths
from athenaeum.storage.local import LocalRefusal

log = logging.getLogger(__name__)

REASON_FOLD_UNDONE = "fold-undone"

_STAMPS = (
    pii.FOLDED_INTO_FIELD,
    pii.RETIRED_AT_FIELD,
    pii.RETIRED_REASON_FIELD,
    pii.FOLD_UNDO_FIELD,
)


@dataclass
class ContactUndo:
    """What :func:`undo_contact_fold` did, or would do. File names only, never a value."""

    restored: list[str] = field(default_factory=list)
    left: str = ""  # why nothing was changed, or why it stopped
    files: list[str] = field(default_factory=list)  # what to look at then
    stopped: bool = False  # on the way: some of it may be done, and running again goes on


class _CannotTell(Exception):
    """Why nobody but a person can say what belongs to whom."""


@dataclass
class _Record:
    name: str
    version: str
    meta: dict[str, Any]
    body: str
    changed: bool = False

    @property
    def retired(self) -> bool:
        return self.name.endswith(pii.RETIRED_RECORD_SUFFIX)

    def data(self) -> bytes:
        return (render_frontmatter(self.meta) + "\n" + self.body).encode("utf-8")


def _read(view: DirView, name: str) -> _Record | None:
    found = view.files.read_versioned(name)
    if found is None:
        return None
    try:
        meta, body = parse_frontmatter(found[0].decode("utf-8"))
    except UnicodeDecodeError:
        meta, body = {}, ""
    return _Record(name, found[1], meta, body.removeprefix("\n"))


def _retired(view: DirView) -> Iterator[_Record]:
    for listed in view.files.list():
        name = listed.key.name
        if name.endswith(pii.RETIRED_RECORD_SUFFIX) and not pii._in_whole_pages(name):
            if (record := _read(view, name)) is not None:
                yield record


def _first_name(name: str) -> str:
    """The name a retired record had: :func:`athenaeum.pii.retire_contact_record` adds to it."""
    return re.sub(r"(\.\d+)?" + re.escape(pii.RETIRED_RECORD_SUFFIX) + "$", "", name)


def _uid_of(record: _Record) -> str:
    return str(record.meta.get("uid") or Path(_first_name(record.name)).stem).strip()


def retired_records_of(where: storage.Destination | Path, page: str) -> list[str]:
    """The retired records of the person whose uid is *page*, or begins that page name."""
    root = contacts_directory(where)
    view = dir_view(root)
    if not view.present():
        return []
    uids = ((record.name, _uid_of(record)) for record in _retired(view))
    return [name for name, uid in uids if page == uid or page.startswith(f"{uid}-")]


# --- one change, as contact_record_fold._change writes it ---


def _take(now: Any, change: Mapping[str, Any]) -> Any:
    """The value *now* without *change*; ``None`` when nothing is left of it."""
    if "in" in change:
        if not isinstance(now, Mapping | None):
            raise _CannotTell
        out = dict(now or {})
        for name, inner in change["in"].items():
            if (value := _take(out.get(name), inner)) is None:
                out.pop(name, None)
            else:
                out[name] = value
        return out or None
    if "added" in change:
        there = now if isinstance(now, list) else [] if now is None else [now]
        out_list = [item for item in there if item not in change["added"]]
        return [*out_list, *(i for i in change["replaced"] if i not in out_list)] or None
    if now == change["now"]:
        return change["was"]
    if now == change["was"] or change["now"] is None:  # taken back before, or set since
        return now
    raise _CannotTell


def _repeats(change: Mapping[str, Any], says: Any) -> bool:
    """Whether the value *says* has something that *change* added."""
    if "in" in change:
        there = says if isinstance(says, Mapping) else {}
        return any(_repeats(inner, there.get(name)) for name, inner in change["in"].items())
    if "added" in change:
        return any(item in (says if isinstance(says, list) else [says]) for item in change["added"])
    return change["now"] is not None and says == change["now"]


def _says_too(
    other: Mapping[str, Any], fields: Mapping[str, Any], now: Mapping[str, Any]
) -> bool:
    """Whether the record *other* says something of what the changes *fields* added to *now*.

    By item, and only for what is still there: else two people could each wait for the other.
    """
    for name, change in fields.items():
        if name == "field_sources":
            continue
        found = _repeats(change, other.get(name))
        if name == pii.DO_NOT_EMAIL_FIELD:
            found = pii.do_not_email_state(dict(other)).marked
        elif name in FOLD_FIELDS:
            keys = {_value_key(name, value) for value in _field_values(other, name)}
            found = any(_value_key(name, value) in keys for value in change.get("added", []))
        elif name == pii.IDENTIFIER_VALIDITY_FIELD:
            there = _fact_entries(now, name)
            ended = {_fact_identifier(e) for e in _fact_entries(other, name) if _ends(e)}
            found = any(
                _ends(entry) and entry in there and _fact_identifier(entry) in ended
                for entry in change.get("added", [])
            )
        if found:
            return True
    return False


def _ends(entry: Mapping[str, Any]) -> bool:
    return entry.get("valid_until") is not None


def _without_text(body: str, text: str) -> str:
    """*body* without *text*, which the fold added below the fields."""
    if not text:
        return body
    if text in body:
        head, _, tail = body.partition(text)
        return "\n\n".join(part for part in (head.rstrip(), tail.strip()) if part.strip()) + "\n"
    if text.splitlines()[0] in body.splitlines():
        raise _CannotTell("the text below the fields, which the fold added, was changed since")
    return body  # taken off before


# --- the plan ---


def _plan(
    mine: list[_Record], others: list[_Record], stays: _Record, into: str
) -> _Record:
    """The record that stays without what the fold of *mine* added. What goes to *mine* is set
    on them; *others* are still folded into it."""
    meta, body = dict(stays.meta), stays.body
    notes = [note for record in mine for note in fold_notes(record.meta, into)]
    notes.sort(key=lambda note: str(note["at"]))  # one second can have several: in scan order
    added: dict[str, set[str]] = {name: set() for name in FOLD_FIELDS}
    for note in reversed(notes):
        if note.get("unsure"):
            raise _CannotTell("the fold was stopped, and the record was changed before it went on")
        for other in others:
            # What one that was put away before said was there already, and not added.
            if str(other.meta.get(pii.RETIRED_AT_FIELD) or "") < note["at"]:
                continue
            if _says_too(other.meta, note["fields"], stays.meta):
                raise _CannotTell(
                    f"{other.name} is folded into the same record and says something of it too. "
                    "If it is another person's, unfold that person first, then run this again"
                )
        for name, change in note["fields"].items():
            if name in _PER_IDENTIFIER_FACT_FIELDS and "added" in change:
                # What an entry replaced is out of date when a newer one is there.
                newer = [e for e in _fact_entries(meta, name) if e not in change["added"]]
                ids = {_fact_identifier(entry) for entry in newer}
                back = [e for e in change["replaced"] if _fact_identifier(e) not in ids]
                change = {**change, "replaced": back}
            if name in FOLD_FIELDS:
                added[name] |= {_value_key(name, value) for value in change.get("added", [])}
            try:
                value = _take(meta.get(name), change)
            except _CannotTell:
                if name == pii.DO_NOT_EMAIL_FIELD:
                    continue  # changed since, so it stays; the other person gets their own
                raise _CannotTell(f"the field {name!r} was changed since the fold") from None
            if value is None:
                meta.pop(name, None)
            else:
                meta[name] = value
        body = _without_text(body, note["text"])
    _move_newer_facts(meta, mine)
    _check_sources(meta, added)
    _keep_marks(stays.meta, meta, mine, others, notes)
    lost = missing_values(stays.meta, meta)
    for record in mine:
        lost = missing_values(lost, record.meta)
    if lost:
        raise _CannotTell("an address the fold added is not on the folded record any more")
    return _Record(
        stays.name, stays.version, meta, body, changed=(meta, body) != (stays.meta, stays.body)
    )


def _move_newer_facts(meta: dict[str, Any], mine: list[_Record]) -> None:
    listed = _identifier_keys(meta)
    for name in _PER_IDENTIFIER_FACT_FIELDS:
        stay = []
        for entry in _fact_entries(meta, name):
            about = _fact_identifier(entry)
            owners = [record for record in mine if about in _identifier_keys(record.meta)]
            if about in listed or not owners:
                stay.append(entry)
                continue
            theirs = _fact_entries(owners[0].meta, name)
            kept = [fact for fact in theirs if _fact_identifier(fact) != about]
            owners[0].meta[name] = [*kept, entry]
            owners[0].changed = True
        if len(stay) != len(_fact_entries(meta, name)):
            meta[name] = stay
            if not stay:
                del meta[name]


def _check_sources(meta: Mapping[str, Any], added: Mapping[str, set[str]]) -> None:
    """Raise when it says where an address is from that is no longer there."""
    sources = meta.get("field_sources")
    for name, entries in (sources if isinstance(sources, Mapping) else {}).items():
        gone = added.get(name, set()) - {_value_key(name, v) for v in _field_values(meta, name)}
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping) and _value_key(name, entry.get("value", "")) in gone:
                raise _CannotTell("where an address is from was changed since the fold")


def _keep_marks(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    mine: list[_Record],
    others: Iterable[_Record],
    notes: list[dict[str, Any]],
) -> None:
    def marked(meta: Mapping[str, Any]) -> bool:
        return pii.do_not_email_state(dict(meta)).marked

    if not marked(before) or any(marked(record.meta) for record in mine):
        return
    if not marked(after):
        raise _CannotTell("the do-not-email mark is not on the folded record any more")
    if not notes[0].get("marked") and not any(marked(record.meta) for record in others):
        # It came after the fold, and nothing says whose it is.
        mine[0].meta[pii.DO_NOT_EMAIL_FIELD] = after[pii.DO_NOT_EMAIL_FIELD]
        mine[0].changed = True


# --- the undo ---


def undo_contact_fold(
    where: storage.Destination | Path, uid: str, into: str, *, since: str, apply: bool
) -> ContactUndo:
    """Take the contact records of *uid* back out of the record of *into*.

    *since* is when the merge was recorded: a record put away after it without a note is from
    before this was written down. Nothing to do gives an empty :class:`ContactUndo`.
    """
    root = contacts_directory(where)
    view = dir_view(root)
    if not uid or not into or uid == into or not view.present():
        return ContactUndo()
    retired = list(_retired(view))
    live = [_read(view, name) for name in _live_names(root, uid)]
    of_uid = [r for r in [*live, *retired] if r is not None and _uid_of(r) == uid]
    mine = [record for record in of_uid if fold_notes(record.meta, into)]
    unnoted = [
        record
        for record in of_uid
        if record not in mine
        and record.retired
        and str(record.meta.get(pii.FOLDED_INTO_FIELD) or "") == into
        and str(record.meta.get(pii.RETIRED_AT_FIELD) or "") >= since
    ]
    if not mine and not unnoted:
        return ContactUndo()
    names = {str(n.get("record")) for r in mine for n in fold_notes(r.meta, into)}
    looked_at = [r.name for r in [*mine, *unnoted]] + sorted(names)
    try:
        if unnoted:
            raise _CannotTell("they were folded before athenaeum wrote down what a fold adds")
        if broken := [record.name for record in retired if not record.meta]:
            looked_at += broken
            raise _CannotTell("a retired record cannot be read, and may be one of this person")
        stays = _read(view, names.pop()) if len(names) == 1 else None
        if stays is not None and not stays.meta:
            raise _CannotTell("the record they were folded into cannot be read")
        if stays is None or _uid_of(stays) != into:
            raise _CannotTell("the record they were folded into is not there any more")
        others = [
            record
            for record in retired
            if record not in of_uid and str(record.meta.get(pii.FOLDED_INTO_FIELD) or "") == into
        ]
        after = _plan(mine, others, stays, into)
    except _CannotTell as exc:
        return ContactUndo(left=str(exc), files=looked_at)
    except (KeyError, TypeError, AttributeError):
        why = "what the fold wrote down for its undo is damaged"
        return ContactUndo(left=why, files=looked_at)
    if not apply:
        return ContactUndo(restored=[_first_name(record.name) for record in mine])
    require_writable_paths([root], root.parent, op="contact-record unfold")
    made = any(note.get("minted") for r in mine for note in fold_notes(r.meta, into))
    try:
        return ContactUndo(restored=_write(view, mine, after, into, made=made))
    except (OSError, ConflictError, LocalRefusal) as exc:
        log.warning("the undo of a contact record fold stopped: %s: %s", type(exc).__name__, exc)
        return ContactUndo(left=type(exc).__name__, files=looked_at, stopped=True)


def _live_names(root: Path, uid: str) -> list[str]:
    paths = pii.TolerantRecordIndex(root).all_by_uid(uid)
    return [path.relative_to(root).as_posix() for path in paths]


def _write(
    view: DirView, mine: list[_Record], after: _Record, into: str, *, made: bool
) -> list[str]:
    root = view.root
    for record in mine:
        if record.changed:
            record.version = view.files.put(record.name, record.data(), expect=record.version)
    was = {}
    for record in mine:
        if record.retired:
            first = root / _first_name(record.name)
            free = next(path for path in pii._names_from(first) if not pii._present(path))
            was[id(record)] = record.name
            view.files.move(record.name, free.relative_to(root).as_posix())
            record.name = free.relative_to(root).as_posix()
    if after.changed:
        view.pages.put(after.name, after.data(), expect=after.version)
    for record in mine:
        uid = _uid_of(record)
        # Read again: it is live, so somebody may have written to it.
        if (fresh := _read(view, record.name)) is None or not fresh.meta:
            raise ConflictError(f"{record.name} was changed by another process")
        fresh.meta = {k: v for k, v in fresh.meta.items() if k not in _STAMPS}
        view.pages.put(fresh.name, fresh.data(), expect=fresh.version)
        row = {
            "v": pii.RECORD_RETIREMENT_LOG_VERSION,
            "at": now_iso(),
            "op": "restore",
            "reason": REASON_FOLD_UNDONE,
            "record": record.name,
            "retired_as": was.get(id(record)),
            "uid": uid,
            "folded_into": into,
            "canonical_record": after.name,
        }
        pii._append_jsonl_line(
            pii.default_record_retirement_log_path(root),
            json.dumps(row, separators=(",", ":")) + "\n",
            view=view,
        )
    empty = not set(after.meta) - {"uid", contact_patterns.PII_FLAG} and not _own_text(after.body)
    if made and empty:
        path = root / after.name
        pii.retire_contact_record(root, path, folded_into=None, reason=REASON_FOLD_UNDONE)
    return [record.name for record in mine]


__all__ = ["ContactUndo", "retired_records_of", "undo_contact_fold"]
