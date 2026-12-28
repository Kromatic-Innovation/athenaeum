# SPDX-License-Identifier: Apache-2.0
"""The answers the triage lane gave without a person, and what they hold back (athenaeum#4361).

``wiki/_triage_settled.jsonl`` gets one row *before* such an answer is submitted. If the run
stops in between, the row stands without an answer: the item is then left to a person and is
never settled later.

:func:`held_by` says that a page may not be folded or superseded without a person. Taking an
answer back does not take back the values a fold has passed on, so a page of a settled
answer is held until a person has confirmed the audit sample of that answer, or the answer
has been taken back in full. An answer that was never sampled is never confirmed.

A row holds ids, uids, hashes, a kind, a class, a version and a date: no value of a page and
no text of an answer. Whatever cannot be read holds the page.

Layering: tier 4 (records).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.calibration import (
    AUDIT_KIND,
    CALIBRATION_LEDGER_FILENAME,
    REVIEW_KIND,
    TRIAGE_REVIEW_CONFIRM,
    TRIAGE_TIER_NAME,
)
from athenaeum.clock import now_iso
from athenaeum.models import parse_frontmatter

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Ledger filename under the wiki directory.
SETTLED_FILENAME = "_triage_settled.jsonl"

#: ``channel.adapter`` of an answer file that was settled without a person. The applier
#: checks such an answer again; every other answer is applied as before.
SETTLED_ADAPTER = "athenaeum.triage.auto-settle"

#: The error code of a fold or supersession that has to wait for a person.
ERROR_HELD = "settled_without_a_person"
HELD_MESSAGE = (
    "triage settled a question about one of these pages without a person, and nobody has "
    "confirmed that answer yet, so a person has to decide this one"
)

#: ``BackendKeyError`` and a damaged line are a ``ValueError``.
_UNREADABLE = (ValueError, OSError, storage.local.LocalRefusal)


@dataclass(frozen=True)
class Settled:
    """One answer given without a person. ``pages`` maps a page's uid to the hash it had."""

    id: str
    kind: str
    answer_class: str
    confidence: str
    researcher_version: str
    pages: Mapping[str, str]
    #: The names and the uids of the pages that one of ``pages`` was folded into since.
    kept_names: frozenset[str] = frozenset()
    kept_uids: frozenset[str] = frozenset()
    #: Each such page: its name, and the uids it may have.
    kept: tuple[tuple[str, frozenset[str]], ...] = ()
    #: A person has confirmed it at a terminal, without a sample.
    confirmed: bool = False
    at: str = ""

    def is_about(self, uid: str, name: str) -> bool:
        """Whether it gave the page a value, or a fold passed one on to it."""
        return uid in self.pages or uid in self.kept_uids or name in self.kept_names


_TEXTS = ("id", "kind", "answer_class", "confidence", "researcher_version")


def append_settled(store: StorageFacade, answer: Settled) -> None:
    texts = {name: getattr(answer, name) for name in _TEXTS}
    _append(store, {"at": now_iso(), **texts, "pages": dict(answer.pages)})


def append_confirmed(store: StorageFacade, decision_id: str) -> None:
    """Record that a person finds the answer *decision_id* right."""
    _append(store, {"at": now_iso(), "id": decision_id, "confirmed": True})


def append_reversed(store: StorageFacade, decision_id: str) -> None:
    """Record that the answer *decision_id* has been taken back in full."""
    _append(store, {"at": now_iso(), "id": decision_id, "reversed": True})


def release_answer(store: StorageFacade, decision_id: str) -> None:
    """Free the pages of *decision_id*, if it was settled and stands. While the ledger cannot
    be read nothing is written, and every page stays held."""
    try:
        stands = decision_id in read_settled(store)
    except (*_UNREADABLE, KeyError, TypeError):
        return
    if stands:
        append_reversed(store, decision_id)


def append_written(store: StorageFacade, decision_id: str, pages: Mapping[str, str]) -> None:
    """Record how the pages, ``{uid: hash}``, read once *decision_id* has written them. Before
    the write, so that a pass that goes on from a crash knows them again."""
    _append(store, {"at": now_iso(), "id": decision_id, "wrote": dict(pages)})


def states_of(
    store: StorageFacade, answer: Settled, *, location: str | None = None
) -> dict[str, set[str]]:
    """``{uid: hashes}``: each page as it was judged, or as *answer* itself has left it."""
    found = {uid: {seen} for uid, seen in answer.pages.items()}
    for row in _stored(store, location):
        if row.get("id") == answer.id:
            for uid, left in (row.get("wrote") or {}).items():
                found.setdefault(uid, set()).add(left)
    return found


def _append(store: StorageFacade, row: Mapping[str, Any]) -> None:
    line = json.dumps(dict(row), sort_keys=True, ensure_ascii=False) + "\n"
    store.ledgers.append(SETTLED_FILENAME, line.encode("utf-8"), whole_lines=True)


def _parsed(raw: bytes | None, name: str) -> list[dict[str, Any]]:
    """The rows of the ledger *name*; raises ``ValueError`` on a damaged line."""
    rows = []
    for number, line in enumerate((raw or b"").decode("utf-8").splitlines(), start=1):
        if line.strip():
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if not isinstance(row, dict):
                raise ValueError(f"line {number} of {name} is damaged")
            rows.append(row)
    return rows


def _stored(
    store: StorageFacade, location: str | None = None, name: str = SETTLED_FILENAME
) -> list[dict[str, Any]]:
    if store.ledgers.meta(name, location=location) is None:
        return []
    return _parsed(store.ledgers.read(name, location=location), name)


def read_settled(
    store: StorageFacade, *, location: str | None = None, taken_back: bool = False
) -> dict[str, Settled]:
    """The settled answers of *store*, by decision id, without the ones taken back unless
    *taken_back*.

    Raises when the ledger is there and cannot be read.
    """
    rows = _stored(store, location)
    return _standing(r for r in rows if not (taken_back and r.get("reversed") is True))


def damaged_ledger(store: StorageFacade) -> str:
    """Which line of which ledger keeps every hold from being read, and what to do about it."""
    try:
        held_answers(store)
    except (*_UNREADABLE, KeyError, TypeError) as exc:
        return (
            f"{exc}. No page can be folded until it is repaired: restore that line from a "
            "backup, or remove it if it is only the cut-off end of a write"
        )
    return ""


def _standing(rows: Iterable[Mapping[str, Any]]) -> dict[str, Settled]:
    found: dict[str, Settled] = {}
    for row in rows:
        if row.get("reversed") is True:
            found.pop(str(row["id"]), None)
        if row.get("reversed") is True or "wrote" in row:
            continue
        if "followed" in row or "confirmed" in row:
            into = row.get("followed")
            page = [(str(into["page"]), frozenset(into["uids"]))] if into else []
            if (given := found.get(str(row["id"]))) is not None:
                found[given.id] = replace(
                    given,
                    kept_names=given.kept_names | {name for name, _uids in page},
                    kept_uids=given.kept_uids.union(*(uids for _name, uids in page)),
                    kept=(*given.kept, *page),
                    confirmed=given.confirmed or row.get("confirmed") is True,
                )
            continue
        texts: dict[str, Any] = {name: str(row[name]) for name in _TEXTS}
        found[texts["id"]] = Settled(**texts, pages=dict(row["pages"]), at=str(row.get("at")))
    return found


def anything_settled(store: StorageFacade) -> bool:
    """Whether an answer can hold a page at all; ``True`` when that cannot be told."""
    try:
        return bool(_stored(store))
    except _UNREADABLE:
        return True


def still_settled(store: StorageFacade, decision_id: str) -> bool:
    """Whether *decision_id* was settled and not taken back, and ``True`` when that cannot
    be told."""
    try:
        return decision_id in read_settled(store)
    except (*_UNREADABLE, KeyError, TypeError):
        return True


def settled_kind(store: StorageFacade, decision_id: str) -> str:
    """The kind of the item *decision_id* if it was ever settled, or ``""``, also when that
    cannot be told."""
    try:
        given = read_settled(store, taken_back=True).get(decision_id)
    except (*_UNREADABLE, KeyError, TypeError):
        return ""
    return given.kind if given else ""


def was_settled(store: StorageFacade, decision_id: str) -> bool:
    """Whether *decision_id* was ever settled, also when that was taken back since, and
    ``True`` when that cannot be told."""
    try:
        return any(str(row.get("id")) == decision_id for row in _stored(store))
    except (ValueError, storage.local.LocalRefusal):
        return True


CONFIRMED, OVERTURNED, NAMES_NOBODY = "confirmed", "overturned", "names-nobody"


def _reviews(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, ...], str]:
    """``{(decision id, researcher version, confidence): what its sample was found to be}``.

    An overturn outweighs any confirmation, and a confirmation that names nobody lifts
    nothing."""
    samples: dict[str, tuple[str, ...]] = {}
    said: dict[str, str] = {}
    for row in rows:
        if row.get("tier") != TRIAGE_TIER_NAME:
            continue
        audit_id = str(row.get("id"))
        if row.get("kind") == AUDIT_KIND:
            samples[audit_id] = tuple(
                str(row.get(name) or "")
                for name in ("proposal_id", "researcher_version", "confidence")
            )
        elif row.get("kind") == REVIEW_KIND and not row.get("not_applicable"):
            right = row.get("human_verdict") == TRIAGE_REVIEW_CONFIRM and not row.get("overturned")
            if said.get(audit_id) != OVERTURNED:
                named = NAMES_NOBODY if row.get("names_nobody") else CONFIRMED
                said[audit_id] = named if right else OVERTURNED
    return {samples[i]: found for i, found in said.items() if i in samples}


def _key(answer: Settled) -> tuple[str, ...]:
    return (answer.id, answer.researcher_version, answer.confidence)


def _held(rows_of: Callable[[str], list[dict[str, Any]]]) -> list[tuple[Settled, str]]:
    """The settled answers nobody has confirmed, each with what its sample was found to be.

    *rows_of* reads a ledger by name."""
    settled = _standing(rows_of(SETTLED_FILENAME))
    if not settled:
        return []
    reviews = _reviews(rows_of(CALIBRATION_LEDGER_FILENAME))
    found = ((answer, reviews.get(_key(answer), "")) for answer in settled.values())
    return [
        (answer, said)
        for answer, said in found
        if said != CONFIRMED and not (answer.confirmed and said != OVERTURNED)
    ]


def held_answers(store: StorageFacade) -> list[tuple[Settled, str]]:
    """The answers that hold pages now, oldest first; raises when that cannot be read."""
    return _held(lambda name: _stored(store, name=name))


def _in(folder: Path) -> Callable[[str], list[dict[str, Any]]]:
    return lambda name: _parsed(storage.read_file(folder / name), name)


def confirmed_count(store: StorageFacade, kind: str, researcher_version: str) -> int:
    """How many settled answers of *kind* by *researcher_version* a person has confirmed."""
    held = {answer.id for answer, _said in held_answers(store)}
    return sum(
        answer.kind == kind and answer.researcher_version == researcher_version
        for answer in read_settled(store).values()
        if answer.id not in held
    )


def held_by(paths: Iterable[Path | None], *, apart_from: str = "") -> str:
    """Why no page of *paths* may be folded or superseded without a person, or ``""``.

    The answer is the id of the settled item, or a text when the ledgers cannot be read.
    Any page counts, not only the two of one pair: a fold with a third page passes the
    settled value on as well. A page is known by its uid, so a rename does not free it.
    *apart_from* is the merge that is being decided: its own row does not hold it back
    (athenaeum#4362).
    """
    pages = [Path(path) for path in paths if path is not None]
    for folder in dict.fromkeys(path.parent for path in pages):
        try:
            held = _held(_in(folder))
            known = [(_uid(p), p.stem) for p in pages if p.parent == folder] if held else []
        except storage.AccessDenied:
            raise
        except (*_UNREADABLE, KeyError, TypeError) as exc:
            return f"a ledger or a page cannot be read ({type(exc).__name__})"
        for answer, _said in held:
            if answer.id != apart_from and any(answer.is_about(*page) for page in known):
                return answer.id
    return ""


def follow_fold(
    store: StorageFacade, sources: Iterable[Path | None], target: Path, draft: str = ""
) -> str:
    """Call before *sources* are folded into *target*, whoever decided it: what triage settled
    about one of them is known of the kept page from then on, by its name and by every uid it
    can have, its own or that of the *draft*.

    Returns why the fold must not be made, or ``""``. Answers that are confirmed count too:
    they can still be overturned.
    """
    pages = [Path(path) for path in sources if path is not None and Path(path) != target]
    try:
        settled = _standing(_in(target.parent)(SETTLED_FILENAME)).values()
        known = [(_uid(path), path.stem) for path in pages] if settled else []
        for answer in settled:
            if any(answer.is_about(uid, name) for uid, name in known):
                into = {_uid(target), _uid_in(draft)} - {""}
                row = {"page": target.stem, "uids": sorted(into)}
                _append(store, {"at": now_iso(), "id": answer.id, "followed": row})
    except storage.AccessDenied:
        raise
    except (*_UNREADABLE, KeyError, TypeError) as exc:
        return (
            f"{SETTLED_FILENAME} has to say that the kept page takes on a value nobody has "
            f"confirmed, and that could not be recorded ({type(exc).__name__}: {exc})"
        )
    return ""


def _uid(path: Path) -> str:
    return _uid_in((storage.read_file(path) or b"").decode("utf-8"))


def _uid_in(text: str) -> str:
    meta, _body = parse_frontmatter(text)
    return str(meta.get("uid") or "") if isinstance(meta, dict) else ""


__all__ = [
    "damaged_ledger",
    "anything_settled",
    "ERROR_HELD",
    "HELD_MESSAGE",
    "SETTLED_ADAPTER",
    "SETTLED_FILENAME",
    "Settled",
    "append_confirmed",
    "append_reversed",
    "append_settled",
    "append_written",
    "confirmed_count",
    "follow_fold",
    "held_answers",
    "held_by",
    "read_settled",
    "release_answer",
    "settled_kind",
    "states_of",
    "still_settled",
    "was_settled",
]
