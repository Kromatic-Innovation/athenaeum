# SPDX-License-Identifier: Apache-2.0
"""Take back the fold of a person's contact records (athenaeum#4558).

:func:`athenaeum.contact_record_fold.fold_contact_record` writes on the folded record what it
changes on the record that stays, and a hash of what each of the two says then
(:data:`athenaeum.pii.FOLD_UNDO_FIELD`). :func:`undo_contact_folds` takes back exactly that, and
makes the folded record live again.

It acts only when the folded record, and everything the note would take off the other one or
give back there, is still as the fold left it. What came on the record that stays since, and
has nothing to do with that, stays. Otherwise it changes no contact record, says why and names
the files. So it is for a fold from before the notes, and for a value that a record folded in
later says too: that one has to be taken back first.

A do-not-email mark is never taken off when it is not clear whose it is. Then both have it.

The steps are in an order in which each value and mark is on a live record after every one of
them, and each can be done twice: a run that was stopped is finished by running it again.

Layering: L3, beside :mod:`athenaeum.contact_record_fold`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import contact_patterns, pii, storage
from athenaeum.clock import now_iso
from athenaeum.contact_record_fold import (
    _PER_IDENTIFIER_FACT_FIELDS,
    FOLD_FIELDS,
    FOLD_STAMPS,
    _own_text,
    _sha,
    contacts_directory,
    fold_notes,
    sha_about,
    sha_of_marks,
    sha_of_record,
)
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import ConflictError, DirView, dir_view, require_writable_paths
from athenaeum.storage.local import LocalRefusal

log = logging.getLogger(__name__)

REASON_FOLD_UNDONE = "fold-undone"

#: What :func:`athenaeum.contact_record_fold.sha_about` reads.
_ABOUT_ADDRESSES = frozenset({"field_sources", *FOLD_FIELDS, *_PER_IDENTIFIER_FACT_FIELDS})


@dataclass
class ContactUndo:
    """What :func:`undo_contact_folds` did, or would do. File names only, never a value."""

    restored: list[str] = field(default_factory=list)
    left: str = ""  # why some were not changed, or why it stopped
    files: list[str] = field(default_factory=list)  # what to look at then
    stopped: bool = False  # on the way: some of it may be done, and running again goes on
    both_marked: bool = False  # nobody could tell whose a mark is, so both have it

    def add(self, other: ContactUndo) -> None:
        self.restored += other.restored
        self.left = "; ".join(dict.fromkeys(part for part in (self.left, other.left) if part))
        self.files += [name for name in other.files if name not in self.files]
        self.stopped = self.stopped or other.stopped
        self.both_marked = self.both_marked or other.both_marked


class _CannotTell(Exception):
    """Why nobody but a person can say what belongs to whom."""


@dataclass
class _Record:
    name: str
    version: str
    text: str
    meta: dict[str, Any]
    body: str

    @property
    def retired(self) -> bool:
        return self.name.endswith(pii.RETIRED_RECORD_SUFFIX)


def _rendered(meta: Mapping[str, Any], body: str) -> str:
    return render_frontmatter(dict(meta)) + "\n" + body


def _read(view: DirView, name: str) -> _Record | None:
    found = view.files.read_versioned(name)
    if found is None:
        return None
    try:
        text = found[0].decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    meta, body = parse_frontmatter(text)
    return _Record(name, found[1], text, meta, body.removeprefix("\n"))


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


def _into(record: _Record) -> str:
    return str(record.meta.get(pii.FOLDED_INTO_FIELD) or "").strip()


# --- what the ledger of the private folder knows ---


@dataclass
class _Ledger:
    #: The folds that were not taken back, by the name of the retired file, oldest first.
    folded: dict[str, dict[str, Any]]
    #: ``(uid, into)`` -> the keyed hash of the other record as an undo that began leaves it.
    begun: dict[tuple[str, str], str]

    def after(self, other: _Record, mine: _Record) -> bool:
        """Whether *other* was folded after *mine*, or nobody knows."""
        order = list(self.folded)
        places = [order.index(name) for r in (other, mine) if (name := self.name_of(r)) in order]
        return len(places) < 2 or places[0] > places[1]

    def name_of(self, record: _Record) -> str:
        """The name it was put away under; an undo that was stopped can have moved it."""
        if record.retired:
            return record.name
        uid, at = _uid_of(record), record.meta.get(pii.RETIRED_AT_FIELD)
        rows = self.folded.items()
        return next((n for n, row in rows if at and (row["uid"], row["at"]) == (uid, at)), "")


def _ledger(root: Path) -> _Ledger:
    out = _Ledger({}, {})
    for row in pii._read_jsonl(pii.default_record_retirement_log_path(root)):
        name, op = str(row.get("retired_as") or ""), row.get("op")
        pair = (str(row.get("uid") or ""), str(row.get("folded_into") or ""))
        if op == "undo":
            out.begun[pair] = str(row.get("leaves") or "")
            continue
        out.folded.pop(name, None)
        if op == "retire" and pair[1] and pair[0] != pair[1]:
            pair = (pair[0] or Path(str(row.get("record") or "")).stem, pair[1])
            out.folded[name] = {**row, "uid": pair[0]}
            out.begun.pop(pair, None)
    return out


def _came_back_by_hand(view: DirView, row: Mapping[str, Any]) -> bool:
    record = _read(view, str(row.get("record") or "-"))
    return record is not None and bool(record.meta) and _uid_of(record) == row["uid"]


def folded_records_of(where: storage.Destination | Path, uid: str) -> list[str]:
    """The names of the contact records of *uid* that are folded into somebody else's."""
    root = contacts_directory(where)
    view = dir_view(root)
    if not view.present():
        return []
    names = [r.name for r in _retired(view) if _uid_of(r) == uid and _into(r) not in ("", uid)]
    for name, row in _ledger(root).folded.items():
        if row["uid"] == uid and name not in names and not _came_back_by_hand(view, row):
            names.append(name)
    return names


# --- one change, as contact_record_fold._change writes it ---


def _take(now: Any, change: Mapping[str, Any]) -> Any:
    """The value *now* without *change*, ``None`` when nothing is left of it. Raises when
    something of the change is not there as the fold left it."""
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
        added, replaced = change["added"], change["replaced"]
        if any(item not in there for item in added) or any(item in there for item in replaced):
            raise _CannotTell
        return [*(item for item in there if item not in added), *replaced] or None
    if change["was"] is None and change["now"] is None:
        return now  # the fold added the field with nothing in it
    if now != change["now"]:
        raise _CannotTell
    return change["was"]


def _repeats(change: Mapping[str, Any], says: Any) -> bool:
    """Whether the value *says* has something that *change* added."""
    if "in" in change:
        there = says if isinstance(says, Mapping) else {}
        return any(_repeats(inner, there.get(name)) for name, inner in change["in"].items())
    if "added" in change:
        return any(item in (says if isinstance(says, list) else [says]) for item in change["added"])
    return change["now"] is not None and says == change["now"]


def _says_too(
    other: Mapping[str, Any],
    fields: Mapping[str, Any],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> bool:
    """Whether the record *other* says something of what the changes *fields* added, or the
    record that stays says something else about its addresses *after* they are taken back."""
    if sha_about(before, other) != sha_about(after, other):
        return True
    for name, change in fields.items():
        if name == pii.DO_NOT_EMAIL_FIELD and _marked(other):
            return True
        if name not in _ABOUT_ADDRESSES and _repeats(change, other.get(name)):
            return True
    return False


def _marked(meta: Mapping[str, Any]) -> bool:
    return pii.do_not_email_state(dict(meta)).marked


def _without_text(body: str, text: str) -> str:
    """*body* without the section *text*, which the fold added below the fields."""
    if not text:
        return body
    head, found, tail = body.partition(text)
    # A paragraph of its own below it is not part of it, and stays.
    alone = (not head.strip() or head.endswith("\n\n")) and re.match(r"\s*$|\n\s*\n", tail)
    if not found or not alone or text in tail:
        raise _CannotTell("the text below the fields, which the fold added, was changed since")
    return "\n\n".join(part for part in (head.rstrip(), tail.strip()) if part.strip()) + "\n"


# --- the plan ---


def _plan(
    mine: list[_Record], others: list[_Record], stays: _Record, into: str, ledger: _Ledger
) -> tuple[dict[str, Any], str]:
    """The fields and the text of *stays* without what the fold of *mine* added. *others* are
    still folded into it."""
    meta, body = dict(stays.meta), stays.body
    notes = _notes(mine, into)
    unchanged = _sha(stays.text) == notes[-1][0]["after"]
    hint = ""
    for note, record in reversed(notes):
        if note.get("unsure"):
            raise _CannotTell("the fold was stopped, and the record was changed before it went on")
        if sha_of_record(record.meta, record.body) != note["folded"]:
            raise _CannotTell("a folded record was changed since the fold")
        later, before = [other for other in others if ledger.after(other, record)], dict(meta)
        if later:
            hint = ". If another person was folded into it later, unfold that one first"
        if sha_about(meta, record.meta) != note["about"]:
            raise _CannotTell(
                "what the record they were folded into says about one of their addresses or "
                f"numbers (or its end, its use, or where it is from) was changed since{hint}"
            )
        marks_as_left = sha_of_marks(meta) == note["marks"]
        for name, change in note["fields"].items():
            if str(name).startswith(pii.DO_NOT_EMAIL_FIELD) and not (
                marks_as_left and (unchanged or isinstance(meta.get(name), Mapping))
            ):
                continue  # not clear whose it is: a bare mark says nothing of its origin
            try:
                value = _take(meta.get(name), change)
            except _CannotTell:
                raise _CannotTell(f"the field {name!r} was changed since the fold{hint}") from None
            if value is None:
                meta.pop(name, None)
            else:
                meta[name] = value
        body = _without_text(body, note["text"])
        for other in later:
            if _says_too(other.meta, note["fields"], before, meta):
                raise _CannotTell(
                    f"{other.name} was folded into the same record later and says something of it "
                    "too. If it is another person's, unfold that person first, then run this again"
                )
    return meta, body


def _notes(mine: list[_Record], into: str) -> list[tuple[dict[str, Any], _Record]]:
    """The notes of *mine*, oldest first; one second can have several, in scan order then."""
    notes = [(note, record) for record in mine for note in fold_notes(record.meta, into)]
    return sorted(notes, key=lambda pair: str(pair[0]["at"]))


def _keyed(mine: list[_Record], into: str, text: str) -> str:
    """A hash of *text* for the ledger that says nothing without the note, which has the key."""
    return _sha(str(_notes(mine, into)[-1][0]["key"]) + text)


def _mark_for(
    mine: list[_Record], others: list[_Record], stays: _Record, into: str
) -> dict[str, Any]:
    """The mark that came on *stays* after the fold, for *mine* to have as well: nothing says
    whose it is."""
    newest = _notes(mine, into)[-1][0]
    if not _marked(stays.meta) or any(_marked(r.meta) for r in [*mine, *others]):
        return {}
    if sha_of_marks(stays.meta) == newest["marks"]:
        return {}  # it was there before
    return {pii.DO_NOT_EMAIL_FIELD: stays.meta[pii.DO_NOT_EMAIL_FIELD]}


# --- the undo ---


def undo_contact_folds(
    where: storage.Destination | Path, uid: str, *, known: bool = False, apply: bool
) -> ContactUndo:
    """Take every contact record of *uid* back out of the record it is folded into.

    For a person whose page is live. *known*: a merge is on record that folded contact records
    of *uid*, so a folder that knows nothing of it is the wrong one. Nothing to do gives an
    empty :class:`ContactUndo`.
    """
    root = contacts_directory(where)
    view, out = dir_view(root), ContactUndo()
    if not view.present() or not pii._present(pii.default_record_retirement_log_path(root)):
        if known:
            out.left = "the private folder they are in, or its list of folded records, is not there"
            return out
        if not view.present():
            return out
    ledger, retired = _ledger(root), list(_retired(view))
    live = [_read(view, name) for name in _live_names(root, uid)]
    of_uid = [r for r in [*live, *retired] if r is not None and _uid_of(r) == uid]
    gone = {
        name: row["folded_into"]
        for name, row in ledger.folded.items()
        if row["uid"] == uid
        and not any(ledger.name_of(r) == name for r in [*of_uid, *retired])
        and not _came_back_by_hand(view, row)
    }
    groups = [_into(r) for r in of_uid if r.retired] + list(gone.values())
    groups += [str(note["into"]) for r in of_uid for note in _all_notes(r) if "into" in note]
    for into in dict.fromkeys(group for group in reversed(groups) if group not in ("", uid)):
        missing = [name for name, other in gone.items() if other == into]
        out.add(_undo_one(view, uid, into, of_uid, retired, ledger, missing, apply=apply))
    return out


def _all_notes(record: _Record) -> list[dict[str, Any]]:
    notes = record.meta.get(pii.FOLD_UNDO_FIELD)
    return [n for n in notes if isinstance(n, dict)] if isinstance(notes, list) else []


def _undo_one(
    view: DirView,
    uid: str,
    into: str,
    of_uid: list[_Record],
    retired: list[_Record],
    ledger: _Ledger,
    missing: list[str],
    *,
    apply: bool,
) -> ContactUndo:
    """Take the records *of_uid* that are folded into the record of *into* back out of it."""
    mine = [record for record in of_uid if fold_notes(record.meta, into)]
    unnoted = [r for r in of_uid if r not in mine and r.retired and _into(r) == into]
    names = {str(note.get("record")) for r in mine for note in fold_notes(r.meta, into)}
    looked_at = [*(r.name for r in [*mine, *unnoted]), *missing, *sorted(names)]
    try:
        if missing:
            raise _CannotTell("a folded record is not where the list of folded records has it")
        if unnoted:
            raise _CannotTell("they were folded before athenaeum wrote down what a fold adds")
        if broken := [record.name for record in retired if not record.meta]:
            looked_at += broken
            raise _CannotTell("a retired record cannot be read, and may be one of this person")
        stays = _read(view, names.pop()) if len(names) == 1 else None
        if stays is None:
            raise _CannotTell("the record they were folded into is not there any more")
        if not stays.meta or _uid_of(stays) != into:
            raise _CannotTell("the record they were folded into cannot be read, or is not theirs")
        others = [record for record in retired if record not in of_uid and _into(record) == into]
        mark = _mark_for(mine, others, stays, into)
        if ledger.begun.get((uid, into)) == _keyed(mine, into, stays.text):
            after = stays.text  # an undo that was stopped has done this part
        else:
            after = _rendered(*_plan(mine, others, stays, into, ledger))
    except _CannotTell as exc:
        return ContactUndo(left=str(exc), files=looked_at)
    except (KeyError, TypeError, AttributeError):
        why = "what the fold wrote down for its undo is damaged"
        return ContactUndo(left=why, files=looked_at)
    carried = any(pii.DO_NOT_EMAIL_FIELD in note["fields"] for note, _ in _notes(mine, into))
    both = bool(mark) or (carried and _marked(parse_frontmatter(after)[0]))
    if not apply:
        names_then = [_first_name(record.name) for record in mine]
        return ContactUndo(restored=names_then, both_marked=both)
    require_writable_paths([view.root], view.root.parent, op="contact-record unfold")
    try:
        done = _write(view, uid, into, mine, stays, after, mark)
        return ContactUndo(restored=done, both_marked=both)
    except (OSError, ConflictError, LocalRefusal) as exc:
        log.warning("the undo of a contact record fold stopped: %s: %s", type(exc).__name__, exc)
        return ContactUndo(left=type(exc).__name__, files=looked_at, stopped=True)


def _live_names(root: Path, uid: str) -> list[str]:
    paths = pii.TolerantRecordIndex(root).all_by_uid(uid)
    return [path.relative_to(root).as_posix() for path in paths]


def _write(
    view: DirView,
    uid: str,
    into: str,
    mine: list[_Record],
    stays: _Record,
    after: str,
    mark: dict[str, Any],
) -> list[str]:
    root = view.root
    made = any(note.get("minted") for note, _ in _notes(mine, into))

    def write_down(op: str, **more: Any) -> None:
        row = {"v": pii.RECORD_RETIREMENT_LOG_VERSION, "at": now_iso(), "op": op}
        row |= {"reason": REASON_FOLD_UNDONE, "uid": uid, "folded_into": into}
        line = json.dumps({**row, "canonical_record": stays.name, **more}, separators=(",", ":"))
        pii._append_jsonl_line(
            pii.default_record_retirement_log_path(root), line + "\n", view=view
        )

    write_down("undo", leaves=_keyed(mine, into, after))
    was = {}
    for record in mine:
        if record.retired:
            first = root / _first_name(record.name)
            free = next(path for path in pii._names_from(first) if not pii._present(path))
            was[id(record)] = record.name
            view.files.move(record.name, free.relative_to(root).as_posix())
            record.name = free.relative_to(root).as_posix()
    if after != stays.text:
        view.pages.put(stays.name, after.encode("utf-8"), expect=stays.version)
    for record in mine:
        # Read again: it is live, so somebody may have written to it.
        if (fresh := _read(view, record.name)) is None or not fresh.meta:
            raise ConflictError(f"{record.name} was changed by another process")
        meta = {k: v for k, v in fresh.meta.items() if k not in FOLD_STAMPS}
        write_down("restore", record=record.name, retired_as=was.get(id(record)))
        data = _rendered(meta if _marked(meta) else {**meta, **mark}, fresh.body)
        view.pages.put(fresh.name, data.encode("utf-8"), expect=fresh.version)
    meta, body = parse_frontmatter(after)
    if made and not set(meta) - {"uid", contact_patterns.PII_FLAG} and not _own_text(body):
        path = root / stays.name
        pii.retire_contact_record(root, path, folded_into=None, reason=REASON_FOLD_UNDONE)
    return [record.name for record in mine]


__all__ = ["ContactUndo", "folded_records_of", "undo_contact_folds"]
