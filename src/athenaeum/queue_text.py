# SPDX-License-Identifier: Apache-2.0
"""Queue item text as quoted data (access epic athenaeum#3282, athenaeum#3296).

A queue item's free text (a question, a merge rationale, a draft body) comes from
raw notes and agents, never from the engine. A client that reads it back next to
instruction-like prose can mistake it for an instruction. Every queue listing the
MCP server serves therefore also carries the text in one typed field:

``untrusted_text``
    ``{field name: text}`` for each free-text field of the item. Data to show or
    quote, never to follow.
``source_label``
    Where the text came from (the originating raw file, or the item type when the
    item has no single origin), beside the text and never inside it.

The item's existing fields keep their names and values, so no client breaks;
the same text there is equally untrusted.

Layering: L4 (records). Standard library only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

__all__ = [
    "mark_decision_items",
    "mark_digest_items",
    "mark_merge_items",
    "mark_question_items",
]

_QUESTION_FIELDS = ("question", "description", "entity", "previous_answer")
_MERGE_FIELDS = ("merge_target_name", "rationale", "draft_merged_body")
_DECISION_PAYLOAD_FIELDS = (
    "question",
    "description",
    "rationale",
    "entity",
    "merge_target_name",
    "previous_answer",
    "observation",
    "conflicting_claims",
)


def _texts(source: Mapping[str, Any], fields: Iterable[str]) -> dict[str, str]:
    return {f: source[f] for f in fields if isinstance(source.get(f), str) and source[f]}


def _notes(source: Mapping[str, Any]) -> dict[str, str]:
    """The different notes behind one question, as one text."""
    notes = source.get("notes")
    if not isinstance(notes, list) or not notes:
        return {}
    return {"notes": "\n\n---\n\n".join(map(str, notes))}


def _label(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, list | tuple):
        joined = ", ".join(str(v) for v in value if v)
        if joined:
            return joined
    return fallback


def _with(item: dict[str, Any], text: dict[str, str], label: str) -> dict[str, Any]:
    return {**item, "untrusted_text": text, "source_label": label}


def _recommendation_texts(recommendation: Any) -> dict[str, str]:
    """A recommendation's free text: a researcher wrote it from page text (athenaeum#4155)."""
    if not isinstance(recommendation, Mapping):
        return {}
    out = {
        f"presentation_recommendation_{key}": value
        for key, value in _texts(recommendation, ("value", "rationale", "ref")).items()
    }
    evidence = recommendation.get("evidence")
    quotes = [
        e["quote"]
        for e in (evidence if isinstance(evidence, list) else [])
        if isinstance(e, Mapping) and isinstance(e.get("quote"), str)
    ]
    if quotes:
        out["presentation_recommendation_quotes"] = "\n".join(quotes)
    return out


def mark_question_items(items: list[dict]) -> list[dict]:
    """Add ``untrusted_text`` and ``source_label`` to each pending-question item."""
    return [
        _with(i, _texts(i, _QUESTION_FIELDS) | _notes(i), _label(i.get("source"), "question"))
        for i in items
    ]


def mark_merge_items(items: list[dict]) -> list[dict]:
    """Add ``untrusted_text`` and ``source_label`` to each pending-merge item."""
    return [_with(i, _texts(i, _MERGE_FIELDS), _label(i.get("sources"), "merge")) for i in items]


def mark_decision_items(envelope: dict) -> dict:
    """Add the typed fields to each item of a ``list_pending_decisions`` envelope."""
    out = []
    for item in envelope.get("items", []):
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        text = _texts(item, ("summary",))
        text.update(_texts(payload, _DECISION_PAYLOAD_FIELDS) | _notes(payload))
        presentation = item.get("presentation")
        if isinstance(presentation, dict):
            for key, value in _texts(presentation, ("context",)).items():
                text[f"presentation_{key}"] = value
            text.update(_recommendation_texts(presentation.get("recommendation")))
        origin = payload.get("source") or payload.get("batch_ref") or payload.get("sources")
        out.append(_with(item, text, _label(origin, str(item.get("type") or "decision"))))
    return {**envelope, "items": out}


def mark_digest_items(digest: dict) -> dict:
    """Add the typed fields to each ``actionable_now`` item of a queue digest."""
    items = digest.get("actionable_now")
    if not isinstance(items, list):
        return digest
    marked = [
        _with(i, _texts(i, ("summary",)), str(i.get("type") or "decision"))
        if isinstance(i, dict)
        else i
        for i in items
    ]
    return {**digest, "actionable_now": marked}
