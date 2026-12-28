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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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


def append_settled(store: StorageFacade, answer: Settled) -> None:
    _append(store, {"at": now_iso(), **answer.__dict__, "pages": dict(answer.pages)})


def append_reversed(store: StorageFacade, decision_id: str) -> None:
    """Record that the answer *decision_id* has been taken back in full."""
    _append(store, {"at": now_iso(), "id": decision_id, "reversed": True})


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


def _parsed(raw: bytes | None) -> list[dict[str, Any]]:
    """The rows of a ledger; raises ``ValueError`` on a damaged line."""
    rows = [json.loads(x) for x in (raw or b"").decode("utf-8").splitlines() if x.strip()]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("a ledger line is not a record")
    return rows


def _stored(store: StorageFacade, location: str | None = None) -> list[dict[str, Any]]:
    if store.ledgers.meta(SETTLED_FILENAME, location=location) is None:
        return []
    return _parsed(store.ledgers.read(SETTLED_FILENAME, location=location))


def read_settled(store: StorageFacade, *, location: str | None = None) -> dict[str, Settled]:
    """The settled answers of *store*, by decision id, without the ones taken back.

    Raises when the ledger is there and cannot be read.
    """
    return _standing(_stored(store, location))


def _standing(rows: Iterable[Mapping[str, Any]]) -> dict[str, Settled]:
    found: dict[str, Settled] = {}
    for row in rows:
        if row.get("reversed") is True:
            found.pop(str(row["id"]), None)
        if row.get("reversed") is True or "wrote" in row:
            continue
        texts = {
            name: str(row[name])
            for name in ("id", "kind", "answer_class", "confidence", "researcher_version")
        }
        found[texts["id"]] = Settled(**texts, pages=dict(row["pages"]))
    return found


def still_settled(store: StorageFacade, decision_id: str) -> bool:
    """Whether *decision_id* was settled and not taken back, and ``True`` when that cannot
    be told."""
    try:
        return decision_id in read_settled(store)
    except (*_UNREADABLE, KeyError, TypeError):
        return True


def was_settled(store: StorageFacade, decision_id: str) -> bool:
    """Whether *decision_id* was ever settled, also when that was taken back since, and
    ``True`` when that cannot be told."""
    try:
        return any(str(row.get("id")) == decision_id for row in _stored(store))
    except (ValueError, storage.local.LocalRefusal):
        return True


def _confirmed(folder: Path) -> set[tuple[str, ...]]:
    """``(decision id, researcher version, confidence)`` of each sample that a person has
    confirmed and nobody has overturned."""
    samples: dict[str, tuple[str, ...]] = {}
    said: dict[str, bool] = {}
    for row in _parsed(storage.read_file(folder / CALIBRATION_LEDGER_FILENAME)):
        if row.get("tier") != TRIAGE_TIER_NAME:
            continue
        audit_id = str(row.get("id"))
        if row.get("kind") == AUDIT_KIND:
            samples[audit_id] = tuple(
                str(row.get(name) or "")
                for name in ("proposal_id", "researcher_version", "confidence")
            )
        elif row.get("kind") == REVIEW_KIND:
            right = row.get("human_verdict") == TRIAGE_REVIEW_CONFIRM and not (
                row.get("overturned") or row.get("names_nobody")
            )
            said[audit_id] = said.get(audit_id, True) and right
    return {samples[i] for i, right in said.items() if right and i in samples}


def held_by(paths: Iterable[Path | None]) -> str:
    """Why no page of *paths* may be folded or superseded without a person, or ``""``.

    The answer is the id of the settled item, or a text when the ledgers cannot be read.
    Any page counts, not only the two of one pair: a fold with a third page passes the
    settled value on as well. A page is known by its uid, so a rename does not free it.
    """
    pages = [Path(path) for path in paths if path is not None]
    for folder in dict.fromkeys(path.parent for path in pages):
        try:
            settled = _standing(_parsed(storage.read_file(folder / SETTLED_FILENAME)))
            if not settled:
                continue
            confirmed = _confirmed(folder)
            uids = {_uid(path) for path in pages if path.parent == folder}
        except storage.AccessDenied:
            raise
        except (*_UNREADABLE, KeyError, TypeError) as exc:
            return f"a ledger or a page cannot be read ({type(exc).__name__})"
        for answer in settled.values():
            if (answer.id, answer.researcher_version, answer.confidence) in confirmed:
                continue
            if uids & answer.pages.keys():
                return answer.id
    return ""


def _uid(path: Path) -> str:
    meta, _body = parse_frontmatter((storage.read_file(path) or b"").decode("utf-8"))
    return str(meta.get("uid") or "") if isinstance(meta, dict) else ""


__all__ = [
    "ERROR_HELD",
    "HELD_MESSAGE",
    "SETTLED_ADAPTER",
    "SETTLED_FILENAME",
    "Settled",
    "append_reversed",
    "append_settled",
    "append_written",
    "held_by",
    "read_settled",
    "states_of",
    "still_settled",
    "was_settled",
]
