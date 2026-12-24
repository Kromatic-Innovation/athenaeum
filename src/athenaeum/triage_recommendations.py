# SPDX-License-Identifier: Apache-2.0
"""Triage recommendations: the contract and its two sidecars (athenaeum#4155).

A recommendation is the triage lane's third outcome, beside answering an item
and leaving it to the human: a suggested answer, its confidence band, why, the
quotes that support it, and the pages it was based on. Nothing here answers an
item. A recommendation is shown, never applied.

It is kept in two places. The presentation store
(:mod:`athenaeum.decision_presentations`) carries it to every reader of the
queue, but is pruned when an item leaves. The ledger
``wiki/_triage_recommendations.jsonl`` keeps the history.

Both copy page text, so both are bounded (:data:`MAX_QUOTE_CHARS`,
:data:`MAX_RATIONALE_CHARS`, :data:`MAX_EVIDENCE`; an over-long value is
refused, :data:`MAX_VALUE_CHARS`) and both are cleared when a basis page is
erased (:func:`purge_page_recommendations`).

Layering: L4, beside :mod:`athenaeum.decision_presentations`; imports only
that module, :mod:`athenaeum.storage` and the standard library, so
:mod:`athenaeum.erasure` can call it.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.decision_presentations import drop_presentations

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

_PURGE_ATTEMPTS = 5


@dataclass(frozen=True)
class TriageEvidence:
    """One quote from one page. ``page`` must be named in the basis."""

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


def _parse(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            rows.append(row)
    return rows


def _render(rows: list[dict[str, Any]]) -> bytes:
    return "".join(
        json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows
    ).encode("utf-8")


def read_recommendations(wiki_dir: Path) -> list[dict[str, Any]]:
    """Every well-formed ledger row, oldest first; ``[]`` when there is none."""
    try:
        raw = storage.dir_view(wiki_dir).files.read(RECOMMENDATIONS_FILENAME)
    except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
        return []
    return [] if raw is None else _parse(raw.decode("utf-8"))


def append_recommendation(wiki_dir: Path, row: Mapping[str, Any]) -> None:
    storage.append_file(wiki_dir / RECOMMENDATIONS_FILENAME, _render([dict(row)]))


def basis_of(recommendation: Any) -> list[dict[str, str]]:
    """The basis pages of a stored recommendation; ``[]`` for any other value."""
    basis = recommendation.get("basis") if isinstance(recommendation, dict) else None
    return [b for b in basis if isinstance(b, dict)] if isinstance(basis, list) else []


def purge_page_recommendations(
    wiki_dir: Path,
    *,
    files: Collection[str] = (),
    uids: Collection[str] = (),
) -> int:
    """Clear every recommendation resting on one of these pages, in both sidecars.

    A page is matched by filename or uid. The presentation entry is dropped (the
    next read re-frames the item); the ledger row keeps only its id, type, time
    and ``erased``. Both rewrites are redactions: no undo copy of the removed
    text survives. History already committed to a repository is not rewritten.
    Returns how many entries and rows were cleared.
    """
    names, ids = set(files), {u for u in uids if u}

    def rests_on(recommendation: Any) -> bool:
        return any(
            b.get("file") in names or b.get("uid") in ids for b in basis_of(recommendation)
        )

    cleared = drop_presentations(wiki_dir, lambda p: rests_on(p.get("recommendation")))
    view = storage.dir_view(wiki_dir).files
    for attempt in range(_PURGE_ATTEMPTS):
        meta = view.meta(RECOMMENDATIONS_FILENAME)
        raw = None if meta is None else view.read(RECOMMENDATIONS_FILENAME)
        if meta is None or raw is None:
            return cleared
        rows = _parse(raw.decode("utf-8"))
        hits = [i for i, row in enumerate(rows) if rests_on(row)]
        if not hits:
            return cleared
        for i in hits:
            keep = ("at", "id", "type", "state_digest")
            rows[i] = {**{k: rows[i][k] for k in keep if k in rows[i]}, "erased": True}
        try:
            storage.redact_file(
                wiki_dir / RECOMMENDATIONS_FILENAME, _render(rows), expect=meta.version
            )
        except storage.ConflictError:
            if attempt == _PURGE_ATTEMPTS - 1:
                raise
            continue
        return cleared + len(hits)
    return cleared


__all__ = [
    "CONFIDENCE_BANDS",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_LOW",
    "CONFIDENCE_MEDIUM",
    "MAX_EVIDENCE",
    "MAX_QUOTE_CHARS",
    "MAX_RATIONALE_CHARS",
    "MAX_VALUE_CHARS",
    "RECOMMENDATIONS_FILENAME",
    "TriageEvidence",
    "TriageRecommendation",
    "append_recommendation",
    "basis_of",
    "bounded",
    "purge_page_recommendations",
    "read_recommendations",
]
