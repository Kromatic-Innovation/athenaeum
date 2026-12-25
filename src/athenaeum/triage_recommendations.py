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
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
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
    return Page(str(meta.get("uid") or ""), text, "sha256:" + hashlib.sha256(raw).hexdigest())


def find_page(
    store: StorageFacade, page_id: str, uid: str = "", *, location: str | None = None
) -> Page | None:
    """The live wiki page known as *page_id*, or by *uid* when it has been renamed.

    With a *uid*, another page that has since taken the slug is not accepted.
    """
    try:
        listed = store.pages.list(location=location)
    except _UNREADABLE:
        return None
    listed_names = {entry.meta.key.name for entry in listed}
    names = sorted(
        n for n in listed_names if n.endswith(".md") and "/" not in n and not n.startswith("_")
    )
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
    store: StorageFacade, item: dict[str, Any], *, location: str | None = None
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
    "TriageEvidence",
    "TriageRecommendation",
    "append_recommendation",
    "basis_of",
    "bounded",
    "find_page",
    "printable",
    "read_recommendations",
    "with_quotes",
]
