# SPDX-License-Identifier: Apache-2.0
"""What has to hold before an answer may be given without a person (athenaeum#4361).

:mod:`athenaeum.triage` asks here before it submits such an answer, and
:mod:`athenaeum.decision_answers` asks again under the run lock before it writes one, because
the pages, the ledgers and the settings can change in between. Both get their word from the
ledgers as they are at that moment; nothing here is kept between two items.

- :func:`standing`: the kind is switched on, the answer can be taken back, the confidence is
  ``high``, no confirmed-wrong review is raised, and the measured agreement meets the bar.
- :func:`writes_refusal`: the answer only adds values, to pages that have a ``uid``, and every
  value in it keeps the pages apart.
- :func:`pages_as_judged`: the pages still read as they did when they were judged.

Whether a merge may be approved is for :func:`athenaeum.triage_merge_safety.settle_refusal`.

Each returns ``""``, or a short code that says why the answer is not given. Doubt is a
reason: an error in one of these checks must be taken as a refusal by the caller.

Layering: tier 6 (routines). Reads only.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.calibration import triage_confirmed_wrong_threshold_breached
from athenaeum.contact_patterns import is_pii_flagged
from athenaeum.coordinate_record import _fields_of, page_meta, state_of
from athenaeum.dimensions import (
    DimensionRegistry,
    LifecycleState,
    can_separate,
    compare_dimension,
)
from athenaeum.merge_resolution import write_coordinate
from athenaeum.triage_agreement import Agreement, agreement, read_evidence
from athenaeum.triage_kinds import KIND_MERGE, REVERSIBLE_ANSWERS
from athenaeum.triage_recommendations import CONFIDENCE_HIGH, content_hash
from athenaeum.triage_settings import resolve_triage_auto_settle

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

# Why an answer is not given without a person.
NOT_LISTED = "kind_not_listed"
NOT_REVERSIBLE = "answer_not_reversible"
NOT_HIGH = "confidence_not_high"
NOT_THE_READER = "not_the_measured_researcher"
WRONG_REVIEW = "confirmed_wrong_review_raised"
BAR_NOT_MET = "bar_not_met"
REPEATS_A_PAIR = "answer_repeats_a_pair"
ONE_SIDED = "value_for_one_page_only"
SAME_VALUE = "value_does_not_separate"
REPLACES = "would_replace_a_value"
NO_UID = "page_without_a_uid"
PRIVATE_PAGE = "page_marked_as_personal_data"
PAGE_CHANGED = "page_changed_since_it_was_judged"
NOT_SMALL = "merge_not_small_and_safe"
HELD = "page_held_by_another_settled_answer"
CONTACT_RECORD = "page_with_a_contact_record"
UNFOLDED_BEFORE = "merge_of_these_pages_taken_back_before"

#: Words that stand where a value is missing.
_SAYS_NOTHING = frozenset({"unknown", "undeterminable", "none", "null", "na", "tbd"})

#: ``(pair, path_a, path_b, id_a, id_b, {dimension: {page id: value}})``: the plan that
#: ``decision_answers.validate_coordinate_answer`` makes of an answer.
Plan = list[tuple[str, Path, Path, str, str, dict[str, dict[str, Any]]]]


def not_eligible(
    kind: str, answer_class: str, confidence: str, config: Mapping[str, Any] | None
) -> str:
    """Why this sort of answer is never given without a person, whatever was measured."""
    if kind not in resolve_triage_auto_settle(config):
        return NOT_LISTED
    if (kind, answer_class) not in REVERSIBLE_ANSWERS:
        return NOT_REVERSIBLE
    return "" if confidence == CONFIDENCE_HIGH else NOT_HIGH


def standing(
    store: StorageFacade,
    *,
    kind: str,
    answer_class: str,
    confidence: str,
    researcher_version: str,
    config: Mapping[str, Any] | None,
    unsaved: Callable[[], Iterable[Mapping[str, Any]]] = tuple,
) -> tuple[str, Agreement | None]:
    """``(why not, the figure)``. *unsaved* gives agreement rows not in the ledger yet."""
    if why := not_eligible(kind, answer_class, confidence, config):
        return why, None
    # First, since it raises when a ledger cannot be read: the count below would read none.
    evidence = read_evidence(store, unsaved=unsaved())
    found = agreement(
        evidence,
        researcher_version=researcher_version,
        kind=kind,
        answer_class=answer_class,
        confidence=confidence,
        config=config,
        small_and_safe=kind == KIND_MERGE,  # no other merge is approved (athenaeum#4362)
    )
    if triage_confirmed_wrong_threshold_breached(store):
        return WRONG_REVIEW, found
    return ("" if found.met else BAR_NOT_MET), found


def _plain(value: Any) -> str:
    """The letters and digits of *value*, however it is written; ``""`` when it is not plain
    text, or says that nothing is known."""
    if type(value) is not str:
        return ""
    text = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", value).casefold())
    kept = "".join(c for c in text if c.isalnum())
    return "" if kept in _SAYS_NOTHING else kept


def writes_refusal(
    plan: Plan, meta_of: Callable[[Path], Mapping[str, Any]], registry: DimensionRegistry
) -> str:
    """Why *plan* may not be written without a person, or ``""``.

    The whole answer is played through in order, so a second pair that writes to a page
    of the first is judged on what the first one left. A field may be absent before, or be
    left exactly as it is; anything else could not be put back for good.
    """
    now: dict[Path, dict[str, Any]] = {}
    given: set[Path] = set()
    seen: set[str] = set()
    for pair, path_a, path_b, id_a, id_b, dimensions in plan:
        if pair in seen or path_a == path_b:
            return REPEATS_A_PAIR
        seen.add(pair)
        for path in (path_a, path_b):
            meta = now.setdefault(path, dict(meta_of(path)))
            if not str(meta.get("uid") or "").strip():
                return NO_UID
            if is_pii_flagged(meta):
                return PRIVATE_PAGE
        for name, values in dimensions.items():
            dimension = registry.get(name)
            if dimension is None or values.keys() != {id_a, id_b}:
                return ONE_SIDED
            words = [_plain(values[page_id]) for page_id in (id_a, id_b)]
            if not all(words) or words[0] == words[1]:
                return SAME_VALUE
            for page_id, path in ((id_a, path_a), (id_b, path_b)):
                before = now[path]
                after = dict(before)
                write_coordinate(after, dimension, values[page_id])
                fields = _fields_of(dimension)
                if state_of(before, fields) != state_of(after, fields) and any(
                    field in before for field in fields
                ):
                    return REPLACES
                now[path] = after
            relation = compare_dimension(dimension, now[path_a], now[path_b], ratified=True)
            if (
                dimension.state != LifecycleState.ENFORCED
                or not can_separate(dimension, relation)
                or (dimension.values and not set(values.values()) <= set(dimension.values))
            ):
                return SAME_VALUE
            if name == "subject":
                given |= {path_a, path_b}
    # No page is given a subject that another page of the item has, from whichever pair or
    # from before.
    has = {path: _plain(str(meta["subject"])) for path, meta in now.items() if "subject" in meta}
    if any(has[one] == has[two] for one in given for two in has if one != two):
        return SAME_VALUE
    return "" if plan else ONE_SIDED


def read_meta(path: Path) -> dict[str, Any]:
    return page_meta((storage.read_file(path) or b"").decode("utf-8"))


def pages_as_judged(plan: Plan, judged: Mapping[str, Collection[str]]) -> str:
    """Whether every page of *plan* reads as one of the states in *judged*, ``{uid: hashes}``."""
    for path in dict.fromkeys(p for step in plan for p in step[1:3]):
        raw = storage.read_file(path) or b""
        uid = str(page_meta(raw.decode("utf-8")).get("uid") or "")
        if not uid or content_hash(raw) not in judged.get(uid, ()):
            return PAGE_CHANGED
    return ""


def has_written(
    plan: Plan, judged: Mapping[str, str], states: Mapping[str, Collection[str]]
) -> bool:
    """Whether a page of *plan* reads as the answer left it, and not as it was *judged*."""
    for path in {p for step in plan for p in step[1:3]}:
        raw = storage.read_file(path) or b""
        uid, seen = str(page_meta(raw.decode("utf-8")).get("uid") or ""), content_hash(raw)
        if seen != judged.get(uid) and seen in states.get(uid, ()):
            return True
    return False


__all__ = [
    "BAR_NOT_MET",
    "CONTACT_RECORD",
    "HELD",
    "NOT_HIGH",
    "NOT_LISTED",
    "NOT_REVERSIBLE",
    "NOT_SMALL",
    "NOT_THE_READER",
    "NO_UID",
    "ONE_SIDED",
    "PAGE_CHANGED",
    "PRIVATE_PAGE",
    "Plan",
    "REPEATS_A_PAIR",
    "REPLACES",
    "SAME_VALUE",
    "UNFOLDED_BEFORE",
    "WRONG_REVIEW",
    "has_written",
    "not_eligible",
    "pages_as_judged",
    "read_meta",
    "standing",
    "writes_refusal",
]
