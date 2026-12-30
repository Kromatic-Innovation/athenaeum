# SPDX-License-Identifier: Apache-2.0
"""The record of values a privacy rule does not cover (athenaeum#3999).

``wiki/_privacy_clears.jsonl`` has one row per decision that a flagged value may stay on
a page. A row names the page, the rule, the revision of the rule and a keyed hash of the
value (:mod:`athenaeum.storage.value_key`). It never holds the value, a masked value, its
length or where it stands. The last row for a page, a rule and a value counts.

A row stops counting when the rule's description or detectors change, except one an
operator wrote. A ledger that cannot be read in full gives no clears at all: a damaged
line may be the one that took a clear back.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.privacy_rules import PrivacyRule
from athenaeum.storage.backend import ConflictError

#: The open store. Not imported by its type, because the facade imports this module.
StorageFacade = Any

__all__ = [
    "ANY_PAGE",
    "BY_ALLOWLIST",
    "BY_LIBRARIAN",
    "BY_NAME_FIELD",
    "BY_OPERATOR",
    "CLEARS_FILENAME",
    "Clear",
    "Clears",
    "ClearsUnreadable",
    "OUTCOME_CLEAR",
    "OUTCOME_REVOKED",
    "allowlist_rows",
    "append_clears",
    "carry_clears",
    "clear_page_ref",
    "read_clears",
    "reconcile_allowlist",
    "rule_revision",
]

CLEARS_FILENAME = "_privacy_clears.jsonl"
_VERSION = 1

#: The ``page`` of a row that holds on every page.
ANY_PAGE = "*"

OUTCOME_CLEAR = "clear"
OUTCOME_REVOKED = "revoked"

BY_LIBRARIAN = "librarian"
BY_OPERATOR = "operator"
BY_ALLOWLIST = "allowlist"
BY_NAME_FIELD = "name-field"
_WRITERS = frozenset({BY_LIBRARIAN, BY_OPERATOR, BY_ALLOWLIST, BY_NAME_FIELD})
#: What a person said: an answer, an allowlist entry or a "not PII" verdict.
_BY_A_PERSON = frozenset({BY_OPERATOR, BY_ALLOWLIST})

_Slot = tuple[str, str, str]  # page, rule, key


class ClearsUnreadable(Exception):
    """The ledger is there and cannot be read in full. Names the line, never its text."""


@dataclass(frozen=True)
class Clear:
    """One row. ``origin`` is the page the row was copied from (``from`` in the ledger)."""

    page: str
    rule: str
    rev: str
    key: str
    outcome: str = OUTCOME_CLEAR
    by: str = BY_LIBRARIAN
    model: str | None = None
    prompt: str | None = None
    origin: str | None = None

    @property
    def slot(self) -> _Slot:
        return self.page, self.rule, self.key

    def row(self) -> dict[str, Any]:
        return {
            "v": _VERSION,
            "page": self.page,
            "rule": self.rule,
            "rev": self.rev,
            "key": self.key,
            "outcome": self.outcome,
            "by": self.by,
            "model": self.model,
            "prompt": self.prompt,
            "at": now_iso(),
            "from": self.origin,
        }


def _from_row(row: Any) -> Clear:
    texts = {name: row[name] for name in ("page", "rule", "rev", "key", "outcome", "by")}
    if row["v"] != _VERSION or not all(isinstance(t, str) and t for t in texts.values()):
        raise ValueError
    if texts["outcome"] not in (OUTCOME_CLEAR, OUTCOME_REVOKED) or texts["by"] not in _WRITERS:
        raise ValueError
    return Clear(**texts, model=row.get("model"), prompt=row.get("prompt"), origin=row.get("from"))


def rule_revision(rule: PrivacyRule) -> str:
    """What a clear was decided against: the rule's description and detectors, hashed."""
    seen = json.dumps([rule.description, sorted(rule.detectors)], ensure_ascii=False)
    return hashlib.sha256(seen.encode("utf-8")).hexdigest()


def clear_page_ref(uid: object, stem: str = "") -> str:
    """How a row names a page: its uid, else ``name:<file stem>``; empty when it has neither."""
    text = str(uid or "").strip()
    return text or (f"name:{stem}" if stem else "")


class Clears:
    """The rows of one ledger, last one per page, rule and value; the operator's comes first."""

    def __init__(self, rows: Iterable[Clear] = ()) -> None:
        self._last: dict[_Slot, Clear] = {}
        for row in rows:
            there = self._last.get(row.slot)
            # The operator may answer while a model is being asked. Its row then comes after
            # the operator's, and does not count.
            if there is None or there.by != BY_OPERATOR or row.by == BY_OPERATOR:
                self._last[row.slot] = row

    def last(self, page: str, rule: str, key: str) -> Clear | None:
        return self._last.get((page, rule, key))

    def kept_private(self, page: str, rule: str, key: str) -> bool:
        """Whether a person said that the value is private on *page* (athenaeum#4000)."""
        own = self.last(page, rule, key)
        return own is not None and (own.outcome, own.by) == (OUTCOME_REVOKED, BY_OPERATOR)

    def __iter__(self) -> Any:
        return iter(self._last.values())

    def standing(self, page: str, rule: str, key: str, rev: str) -> Clear | None:
        """The clear that lets the value stay on *page*, or ``None``.

        What a person said comes before what the librarian decided, and then a row for
        *page* before one for every page. A clear the operator took back for *page* is not
        given back by a row for every page. A name-field row is never an answer: it holds
        only while the page has that name.
        """
        if not page:
            return None
        if self.kept_private(page, rule, key):
            return None
        own = self.last(page, rule, key)
        rows = [
            row
            for row in (own, self.last(ANY_PAGE, rule, key))
            if row is not None
            # Only a person decides for every page, whatever uid a note gives its page.
            and (row.page != ANY_PAGE or row.by in _BY_A_PERSON)
            and row.outcome == OUTCOME_CLEAR
            and row.by != BY_NAME_FIELD
            and (row.by == BY_OPERATOR or row.rev == rev)
        ]
        said = [row for row in rows if row.by in _BY_A_PERSON]
        return next(iter([*said, *rows]), None)


def read_clears(store: StorageFacade, *, location: str | None = None) -> Clears:
    """The clears of *store*; none when the ledger does not exist.

    Raises:
        ClearsUnreadable: the ledger exists and any part of it cannot be read.
    """
    try:
        if store.ledgers.meta(CLEARS_FILENAME, location=location) is None:
            return Clears()
        lines = store.ledgers.read(CLEARS_FILENAME, location=location).decode("utf-8").splitlines()
    except (OSError, ValueError) as exc:
        raise ClearsUnreadable(f"{CLEARS_FILENAME} cannot be read: {type(exc).__name__}") from None
    rows = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            rows.append(_from_row(json.loads(line)))
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ClearsUnreadable(f"line {number} of {CLEARS_FILENAME} is damaged") from None
    return Clears(rows)


def append_clears(
    store: StorageFacade, rows: Iterable[Clear], *, location: str | None = None
) -> None:
    """Append *rows* as whole lines; nothing is written for none."""
    text = "".join(json.dumps(r.row(), separators=(",", ":")) + "\n" for r in rows)
    if text:
        store.ledgers.append(
            CLEARS_FILENAME, text.encode("utf-8"), location=location, whole_lines=True
        )


def _replaces(copy: Clear, there: Clear) -> bool:
    """Whether the carried clear *copy* takes the place of the row *there* on the target.

    Only what a person said does. Of two rows of the librarian it is not known here which
    has the rule's own revision, and a value left out is only asked about again.
    """
    if (copy.outcome, copy.by) == (OUTCOME_REVOKED, BY_OPERATOR):
        return (there.outcome, there.by) != (OUTCOME_REVOKED, BY_OPERATOR)
    if copy.by not in _BY_A_PERSON or there.by == BY_OPERATOR:
        return False
    if there.by == BY_ALLOWLIST:
        return copy.by == BY_OPERATOR and there.outcome == OUTCOME_CLEAR
    return True


def carry_clears(
    store: StorageFacade, sources: Iterable[str], target: str, *, location: str | None = None
) -> int:
    """Copy the standing clears of the pages *sources* to *target*; how many were copied.

    What a person said is private goes along too, and counts for more than any clear.

    For text that moves to a page about the **same subject**: a merge, a fold, a sub-page
    of one parent. Call it before the page is written. Text that moves to another
    subject's page is a new question, so nothing is carried there.

    Repeating a call adds nothing, and a clear taken back on *target* stays taken back. A
    ledger that cannot be read or written carries nothing and stops no merge: the value is
    then asked about again. A clear given because the page has the value as its name does
    not describe another page, so it is not carried.
    """
    pages = {s for s in sources if s and s not in (target, ANY_PAGE)}
    if not pages or not target:
        return 0
    try:
        clears = read_clears(store, location=location)
        copies: dict[_Slot, Clear] = {}
        for row in clears:
            if row.page not in pages or row.by == BY_NAME_FIELD:
                continue
            if row.outcome != OUTCOME_CLEAR and row.by != BY_OPERATOR:
                continue
            copy = replace(row, page=target, origin=row.page)
            there = copies.get(copy.slot) or clears.last(*copy.slot)
            if there is not None and not _replaces(copy, there):
                continue
            copies[copy.slot] = copy
        append_clears(store, copies.values(), location=location)
    except (ClearsUnreadable, ConflictError, OSError):
        return 0
    return len(copies)


def reconcile_allowlist(
    store: StorageFacade,
    clears: Clears,
    wanted: Mapping[_Slot, str],
    *,
    location: str | None = None,
) -> Clears:
    """Make the ``allowlist`` rows of *clears* equal *wanted* (slot to rule revision).

    An entry that is gone gets a ``revoked`` row, so deleting it from the allowlist takes
    the clear back, also on the pages the row was carried to: a carried row stands as long
    as the entry of the page it came from. An operator's row in the same place is left alone.
    Returns the clears as they stand afterwards.
    """
    rows = allowlist_rows(clears, wanted)
    append_clears(store, rows, location=location)
    return Clears([*clears, *rows])


def allowlist_rows(clears: Clears, wanted: Mapping[_Slot, str]) -> list[Clear]:
    """The rows :func:`reconcile_allowlist` adds to *clears*. Writes nothing."""

    def source_rev(row: Clear) -> str | None:
        """The revision of the entry *row* rests on, through the merges that carried it."""
        seen: set[_Slot] = set()
        at: Clear | None = row
        while at is not None and at.slot not in seen:
            if at.slot in wanted:
                return wanted[at.slot]
            seen.add(at.slot)
            at = clears.last(at.origin, at.rule, at.key) if at.origin else None
        return None

    rows = []
    for row in clears:
        if row.by != BY_ALLOWLIST or row.outcome != OUTCOME_CLEAR or row.slot in wanted:
            continue
        rev = source_rev(row)
        if rev is None:
            rows.append(replace(row, outcome=OUTCOME_REVOKED, origin=None))
        elif rev != row.rev:
            rows.append(replace(row, rev=rev))
    for (page, rule, key), rev in wanted.items():
        there = clears.last(page, rule, key)
        if there is not None and (
            there.by == BY_OPERATOR
            or (there.by, there.outcome, there.rev) == (BY_ALLOWLIST, OUTCOME_CLEAR, rev)
        ):
            continue
        rows.append(Clear(page, rule, rev, key, by=BY_ALLOWLIST))
    return rows
