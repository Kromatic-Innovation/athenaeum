# SPDX-License-Identifier: Apache-2.0
"""Triage recommendations: the contract, its ledger, and quotes (athenaeum#4155).

A recommendation is the triage lane's third outcome, beside answering an item
and leaving it to the human: a suggested answer, its confidence band, why,
where the supporting quotes are, and the pages it was based on. Nothing here
answers an item. A recommendation is shown, never applied.

It is kept in two places. The presentation store
(:mod:`athenaeum.decision_presentations`) carries it to every reader of the
queue, but is pruned when an item leaves. The ledger
``wiki/_triage_recommendations.jsonl`` keeps the history.

**A decline is not a recommendation** (athenaeum#4353). The ledger also holds a
researcher's considered decline: a short reason code and the pages it read.
It goes into no presentation.

**Neither holds page text.** A quote is stored as a locator: page id and uid,
character span, and the page's content hash. The text is read from the live
page when the queue is listed (:func:`with_quotes`), and is not shown when the
page is gone, tombstoned or changed. ``value`` and ``rationale`` are the
researcher's own words, bounded.

Layering: L4; imports :mod:`athenaeum.storage`, :mod:`athenaeum.models`,
:mod:`athenaeum.verdicts` and the standard library.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.verdicts import page_id_for_path

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Ledger filename under the wiki directory.
RECOMMENDATIONS_FILENAME = "_triage_recommendations.jsonl"

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCE_BANDS = (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM, CONFIDENCE_LOW)

MAX_QUOTE_CHARS = 240
MAX_RATIONALE_CHARS = 600
MAX_EVIDENCE = 5
#: A value is submitted as it stands, so it is refused over this, never cut.
MAX_VALUE_CHARS = 8000
MAX_REF_CHARS = 120

#: A decline's reason is a code, so it cannot carry page text (athenaeum#4353).
_REASON_CODE = re.compile(r"[a-z][a-z_-]{0,47}")
REASON_OTHER = "other"

_UNREADABLE = (OSError, UnicodeDecodeError, storage.BackendKeyError, storage.local.LocalRefusal)


@dataclass(frozen=True)
class TriageEvidence:
    """One quote from one page. ``page`` must be named in the basis.

    ``quote`` must be an exact substring of the page's text, frontmatter
    included; anything else is dropped. It is never stored.
    """

    page: str
    quote: str


@dataclass(frozen=True)
class TriageRecommendation:
    """A suggested answer a researcher is not willing, or allowed, to submit.

    ``value`` is one of the item's options when they are closed. ``confidence``
    is a band (:data:`CONFIDENCE_BANDS`), not a number. ``basis`` names, by
    page id (filename slug), every page the recommendation rests on: editing or
    erasing one of them invalidates it. ``ref`` identifies the researcher.
    """

    value: str
    confidence: str
    rationale: str
    evidence: tuple[TriageEvidence, ...] = ()
    basis: tuple[str, ...] = ()
    ref: str = ""
    #: ``{page id: hash}`` of the pages as they were shown, when the researcher says. The
    #: result is then about those bytes, whatever the page says by now (athenaeum#4361).
    shown: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TriageDecline:
    """A researcher looked and will not recommend (athenaeum#4353).

    Stored, so the same unchanged item is not researched again. ``reason`` is a
    short code such as ``not-enough-evidence``: lowercase letters, ``-`` and
    ``_``. Anything else is stored as :data:`REASON_OTHER`. ``basis`` names, by
    page id, the pages the researcher read.
    """

    reason: str
    basis: tuple[str, ...] = ()


class TriageNotReached(Exception):
    """A limit was met before this item was read; the next pass reads it.

    Raised by a researcher (athenaeum#4355). Nothing is stored. ``reason`` is a
    short code naming the limit.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TriageWouldRead(Exception):
    """A preview run: the item would be read by a model. Nothing was called."""


class TriageReadFailed(Exception):
    """Reading this item gave no usable result. Nothing is stored.

    ``reason`` is a short code, never page or reply text.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def reason_code(reason: str) -> str:
    """*reason* when it is a code, else :data:`REASON_OTHER`."""
    return reason if _REASON_CODE.fullmatch(reason) else REASON_OTHER


def bounded(text: str, limit: int) -> str:
    """*text* on one line, cut to *limit* characters."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def printable(text: Any) -> str:
    """*text* as one line with no control or format characters, for a terminal."""
    cleaned = "".join(" " if unicodedata.category(c).startswith("C") else c for c in str(text))
    return " ".join(cleaned.split())


def read_recommendations(store: StorageFacade) -> list[dict[str, Any]]:
    """Every well-formed ledger row, oldest first; ``[]`` when there is none."""
    try:
        if store.ledgers.meta(RECOMMENDATIONS_FILENAME) is None:
            return []
        raw = store.ledgers.read(RECOMMENDATIONS_FILENAME)
    except storage.AccessDenied:
        raise
    except _UNREADABLE:
        return []
    rows: list[dict[str, Any]] = []
    # A damaged line must not hide the rest.
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            rows.append(row)
    return rows


def append_recommendation(store: StorageFacade, row: Mapping[str, Any]) -> None:
    line = json.dumps(dict(row), sort_keys=True, ensure_ascii=False) + "\n"
    store.ledgers.append(RECOMMENDATIONS_FILENAME, line.encode("utf-8"), whole_lines=True)


def basis_of(recommendation: Any) -> list[dict[str, str]]:
    """The basis pages of a stored recommendation; ``[]`` for any other value."""
    basis = recommendation.get("basis") if isinstance(recommendation, dict) else None
    return [b for b in basis if isinstance(b, dict)] if isinstance(basis, list) else []


@dataclass(frozen=True)
class Page:
    """One live page: its uid, its text, and the hash of its bytes."""

    uid: str
    text: str
    hash: str


def _read_page(store: StorageFacade, name: str, location: str | None) -> Page | None:
    """The page at *name*, from one read; ``None`` when unreadable or tombstoned."""
    try:
        raw = store.pages.read(name, location=location)
        text = raw.decode("utf-8")
    except _UNREADABLE:  # AccessDenied is an OSError: no quote for what cannot be read
        return None
    meta, _ = parse_frontmatter(text)
    if not isinstance(meta, dict):
        meta = {}
    if is_tombstone(meta):
        return None
    return Page(str(meta.get("uid") or ""), text, content_hash(raw))


def content_hash(raw: bytes) -> str:
    """The hash a basis page is kept under."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class PageMap:
    """The wiki's page listings, each taken once.

    Good for one pass or one queue listing: a page added later is not seen.
    """

    def __init__(self, store: StorageFacade, *, location: str | None = None) -> None:
        self._store = store
        self._location = location
        self._names: list[str] | None = None
        #: Every wiki file name, hidden ones included; filled by the coordinate
        #: page lookup, which lists them its own way.
        self.all_names: list[str] = []

    def names(self) -> list[str]:
        """Every wiki page's file name, sorted; ``[]`` when unlistable."""
        if self._names is None:
            try:
                listed = self._store.pages.list(location=self._location)
            except _UNREADABLE:
                return []
            found = {entry.meta.key.name for entry in listed}
            self._names = sorted(
                n
                for n in found
                if n.endswith(".md") and "/" not in n and not n.startswith("_")
            )
        return self._names


def find_page(
    store: StorageFacade,
    page_id: str,
    uid: str = "",
    *,
    location: str | None = None,
    pages: PageMap | None = None,
) -> Page | None:
    """The live wiki page known as *page_id*, or by *uid* when it has been renamed.

    With a *uid*, another page that has since taken the slug is not accepted.
    *pages* is a listing shared between lookups.
    """
    names = (pages or PageMap(store, location=location)).names()
    for name in names:
        if page_id_for_path(Path(name)) == page_id:
            page = _read_page(store, name, location)
            if page is not None and (not uid or page.uid == uid):
                return page
    if uid:
        for name in names:
            page = _read_page(store, name, location)
            if page is not None and page.uid == uid:
                return page
    return None


def with_quotes(
    store: StorageFacade,
    item: dict[str, Any],
    *,
    location: str | None = None,
    pages: PageMap | None = None,
) -> dict[str, Any]:
    """*item* with each recommendation quote read from its live page.

    A copy: the stored presentation, and the fingerprint computed from it, keep
    only the locator. A locator whose page is not the one recorded gets no
    ``quote``.
    """
    presentation = item.get("presentation")
    if not isinstance(presentation, dict):
        return item
    recommendation = presentation.get("recommendation")
    if not isinstance(recommendation, dict) or not recommendation.get("evidence"):
        return item
    evidence = []
    for locator in recommendation["evidence"]:
        if not isinstance(locator, dict):
            continue
        entry = dict(locator)
        entry.pop("quote", None)
        page = find_page(
            store,
            str(entry.get("page", "")),
            str(entry.get("uid", "")),
            location=location,
            pages=pages,
        )
        start, end = entry.get("start"), entry.get("end")
        if page is not None and page.hash == entry.get("hash"):
            if isinstance(start, int) and isinstance(end, int):
                entry["quote"] = page.text[start:end]
        evidence.append(entry)
    recommendation = {**recommendation, "evidence": evidence}
    return {**item, "presentation": {**presentation, "recommendation": recommendation}}


__all__ = [
    "CONFIDENCE_BANDS",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_LOW",
    "CONFIDENCE_MEDIUM",
    "MAX_EVIDENCE",
    "MAX_QUOTE_CHARS",
    "MAX_RATIONALE_CHARS",
    "MAX_REF_CHARS",
    "MAX_VALUE_CHARS",
    "RECOMMENDATIONS_FILENAME",
    "Page",
    "PageMap",
    "REASON_OTHER",
    "TriageDecline",
    "TriageEvidence",
    "TriageRecommendation",
    "append_recommendation",
    "basis_of",
    "bounded",
    "content_hash",
    "find_page",
    "printable",
    "read_recommendations",
    "reason_code",
    "with_quotes",
]
