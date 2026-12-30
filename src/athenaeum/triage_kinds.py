# SPDX-License-Identifier: Apache-2.0
"""What kind of queue item this is, and what class an answer to it is (athenaeum#4353).

Agreement between a researcher and the operator is counted per kind, and the
kind cannot be worked out once the item has left the queue, so the triage
ledger records both. :func:`item_kind` is the one place a kind is derived.
:func:`answer_class` reads a value the way the code that applies it does.

Layering: tier 6 (routines); reads no page and writes nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from athenaeum.answers import FOLD_CONFLICT_TYPE, ratify_or_reject
from athenaeum.comparator_answers import (
    ANSWER_CONFIRMED,
    ANSWER_MOOT,
    ANSWER_NO_CONFLICT,
    ANSWER_SPECIFIC,
    ANSWER_SUPERSEDES,
    SHAPE_CONTRADICTION,
    SHAPE_DIRECTION,
    moot_reason,
    question_shape,
    read_answer,
)
from athenaeum.decision_framing import (
    DISMISS_VERDICT,
    MERGE_VERDICTS,
    PRIVACY_VALUE_CONFLICT_TYPE,
    SHORT_NAME_ESCALATED_CONFLICT_TYPE,
    is_coordinate_dismissal,
    match_widen_candidate,
    read_merge_verdict,
    validate_coordinate_payload,
    widen_candidates,
)
from athenaeum.dimensions import (
    DimensionRegistry,
    LifecycleState,
    can_separate,
    compare,
    parsed_coordinate,
    resolve_dimensions,
)
from athenaeum.merge_resolution import write_coordinate

KIND_COORDINATE = "coordinate"
KIND_MERGE = "merge"
KIND_QUESTION_CONTRADICTION = "question-contradiction"
KIND_QUESTION_DIRECTION = "question-direction"
KIND_QUESTION_FOLD = "question-fold"
KIND_QUESTION_WIDEN = "question-widen"
KIND_QUESTION_SHORT_NAME = "question-short-name"
KIND_QUESTION_OTHER = "question-other"

#: The closed list of kinds.
KINDS = (
    KIND_COORDINATE,
    KIND_MERGE,
    KIND_QUESTION_CONTRADICTION,
    KIND_QUESTION_DIRECTION,
    KIND_QUESTION_FOLD,
    KIND_QUESTION_WIDEN,
    KIND_QUESTION_SHORT_NAME,
    KIND_QUESTION_OTHER,
)

#: The only answers triage may give without a person, each with the command that takes it
#: back (athenaeum#4361). ``tests/test_triage_auto_settle.py`` and
#: ``tests/test_triage_merge_settle.py`` settle, apply and reverse every entry and compare
#: every page; an answer without such a test is not here.
#:
#: Left out on purpose: ``coordinate``/``same``, since two pages with one subject can be
#: compared as duplicates and folded, and ``question-contradiction``/``supersedes``, since
#: ``decisions unfold`` puts back neither the contested flags nor the verdict. A merge is
#: only ever approved, and only as :func:`athenaeum.triage_merge_safety.settle_refusal`
#: allows (athenaeum#4362).
REVERSIBLE_ANSWERS = {
    (KIND_COORDINATE, "apart"): "athenaeum decisions challenge-coordinate",
    (KIND_MERGE, "approve"): "athenaeum decisions unfold",
}

#: A page uid, or an id shaped like one: one token, with a digit or 16 hex.
_UID_LIKE = re.compile(r"[0-9a-f]{16}|[\w-]*\d[\w-]*")


def item_kind(item: Mapping[str, Any]) -> str | None:
    """The kind of queue *item*, or ``None`` for a type that has no kind."""
    item_type = item.get("type")
    if item_type == "coordinate":
        return KIND_COORDINATE
    if item_type == "merge":
        return KIND_MERGE
    if item_type != "question":
        return None
    payload = item.get("payload")
    if not isinstance(payload, Mapping):
        return KIND_QUESTION_OTHER
    conflict_type = payload.get("conflict_type")
    if conflict_type == PRIVACY_VALUE_CONFLICT_TYPE:
        return None  # only the owner can know, so no researcher is asked (athenaeum#4000)
    if conflict_type == FOLD_CONFLICT_TYPE:
        return KIND_QUESTION_FOLD
    if conflict_type == SHORT_NAME_ESCALATED_CONFLICT_TYPE:
        return KIND_QUESTION_SHORT_NAME
    description = str(payload.get("description") or "")
    if str(payload.get("source") or "").startswith("comparator:"):
        shape = question_shape(description)
        if shape == SHAPE_CONTRADICTION:
            return KIND_QUESTION_CONTRADICTION
        if shape == SHAPE_DIRECTION:
            return KIND_QUESTION_DIRECTION
        return KIND_QUESTION_OTHER
    if widen_candidates(description):
        return KIND_QUESTION_WIDEN
    return KIND_QUESTION_OTHER


def _comparator_class(payload: Mapping[str, Any], value: str) -> str | None:
    reading = read_answer(
        str(payload.get("source") or ""), str(payload.get("description") or ""), value
    )
    if reading.verdict == ANSWER_MOOT:
        return "moot"
    if not reading.one_line:
        return None
    if reading.verdict == ANSWER_SPECIFIC:
        return "side-a" if reading.side == 0 else "side-b"
    return {
        ANSWER_NO_CONFLICT: "no-conflict",
        ANSWER_SUPERSEDES: "supersedes",
        ANSWER_CONFIRMED: "approve",
    }.get(reading.verdict)


def _separates(registry: DimensionRegistry, pair: str, dims: Mapping[str, Any]) -> bool:
    """Whether the answered values alone put the two pages of *pair* apart.

    Gate 1's test on the values as the applier would write them. Raises when a
    value cannot be written.
    """
    id_a, id_b = pair.split("+", 1)
    apart = False
    for name, values in dims.items():
        dimension = registry.get(name)
        if dimension is None or not isinstance(values, dict) or set(values) - {id_a, id_b}:
            raise ValueError("not a value for this pair")
        meta_a: dict[str, Any] = {}
        meta_b: dict[str, Any] = {}
        for meta, page_id in ((meta_a, id_a), (meta_b, id_b)):
            if page_id in values:
                write_coordinate(meta, dimension, values[page_id])
        if dimension.state != LifecycleState.ENFORCED:
            continue
        # A supplied ``subject`` is ratified, as when the applier re-compares.
        relation = compare(
            dimension,
            parsed_coordinate(dimension, meta_a),
            parsed_coordinate(dimension, meta_b),
            ratified=True,
        )
        apart = apart or (len(values) == 2 and can_separate(dimension, relation))
    return apart


def _coordinate_class(
    payload: Mapping[str, Any], value: str, config: dict[str, Any] | None
) -> str | None:
    if is_coordinate_dismissal(value):
        return "dismiss"
    try:
        answered = json.loads(value)
        if validate_coordinate_payload(answered):
            return None
        pairs = [str(m["pair"]) for m in payload.get("members") or []]
        registry = resolve_dimensions(config)
        separated: set[str] = set()
        for entry in answered["answers"]:
            if entry["pair"] not in pairs:
                return None
            if _separates(registry, entry["pair"], entry["dimensions"]):
                separated.add(entry["pair"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not pairs:
        return None
    return "apart" if separated == set(pairs) else "same"


def answer_class(
    item: Mapping[str, Any], value: str, *, config: dict[str, Any] | None = None
) -> str | None:
    """The class of *value* as an answer to *item*, or ``None`` when unreadable.

    A kind with no closed answer (``question-other``) has none. A ``coordinate``
    answer is ``apart`` when its values separate every pair in the item, and
    ``same`` otherwise.
    """
    kind = item_kind(item)
    payload = item.get("payload")
    if not isinstance(payload, Mapping):
        payload = {}
    if kind == KIND_MERGE:
        decision, _ = read_merge_verdict(value)
        return decision if decision in MERGE_VERDICTS else None
    if kind == KIND_COORDINATE:
        return _coordinate_class(payload, value, config)
    if kind in (KIND_QUESTION_CONTRADICTION, KIND_QUESTION_DIRECTION):
        return _comparator_class(payload, value)
    if kind == KIND_QUESTION_FOLD:
        if moot_reason(value):
            return "moot"
        return {"ratify": "approve", "reject": "reject"}.get(ratify_or_reject(value) or "")
    if kind == KIND_QUESTION_WIDEN:
        offered = widen_candidates(str(payload.get("description") or "")) or []
        return None if match_widen_candidate(value, offered) is None else "pick"
    if kind == KIND_QUESTION_SHORT_NAME:
        target = value.strip()
        if target.lower() == DISMISS_VERDICT:
            return "dismiss"
        return "same" if _UID_LIKE.fullmatch(target) else None
    return None


__all__ = [
    "KINDS",
    "KIND_COORDINATE",
    "KIND_MERGE",
    "KIND_QUESTION_CONTRADICTION",
    "KIND_QUESTION_DIRECTION",
    "KIND_QUESTION_FOLD",
    "KIND_QUESTION_OTHER",
    "KIND_QUESTION_SHORT_NAME",
    "KIND_QUESTION_WIDEN",
    "REVERSIBLE_ANSWERS",
    "answer_class",
    "item_kind",
]
