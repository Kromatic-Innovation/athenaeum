# SPDX-License-Identifier: Apache-2.0
"""Where a text has a value a privacy rule flags (athenaeum#3999).

The decision step settles these places and the check before a page is written
(athenaeum#4002) looks for the ones nobody settled, so both must find the same.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.privacy_rules import PrivacyRule, active_rules, detect
from athenaeum.sensitivity import available_classes
from athenaeum.storage.markers import placeholder_spans
from athenaeum.storage.routing import route_for

__all__ = ["SCRUBBED_DETECTORS", "flagged_spans"]

#: Detectors whose values :func:`~athenaeum.pii_attribution.scrub_compiled_contact_tokens`
#: takes off the page when they stay undecided.
SCRUBBED_DETECTORS = frozenset({"email", "phone"})


def _discarded(
    rule: PrivacyRule, detector: str, page_type: str | None, config: dict[str, Any] | None
) -> bool:
    """Whether a setting stores the contact values of *detector* on this page nowhere.

    The scrubber drops such a value without a trace; settling it would leave one.
    """
    name = rule.field_of(detector)
    if detector not in SCRUBBED_DETECTORS or page_type is None or name is None:
        return False
    try:
        return route_for(page_type, name, config=config).discarded
    except StorageConfigError:
        return False


def _widened(
    start: int,
    end: int,
    detector: str,
    placeholders: Sequence[tuple[int, int, str]],
    known: set[str],
) -> tuple[int, int] | None:
    """The span to settle for a hit at *start*, *end*; ``None`` when it needs none.

    A hit inside a pointer or a discard marker is part of our own text. One that reaches
    over a pointer's edge takes the whole pointer along, so what it withholds still leads
    to the pointer's value. A name nobody knows may be a value, or a rule since removed: a
    hit in such a pointer moves it whole. Address and number patterns cannot reach over an
    edge, and the scrubber looks for exactly what they match, so theirs stay as they are.
    """
    for a, b, name in placeholders:
        if end <= a or b <= start:
            continue
        if a <= start and end <= b and name in known:
            return None
        if detector not in SCRUBBED_DETECTORS:
            start, end = min(start, a), max(end, b)
    return start, end


def _known_names(rules: Sequence[PrivacyRule], config: dict[str, Any] | None) -> set[str]:
    """What a pointer may name: the rules in effect and the sensitivity classes."""
    return {r.name for r in (*rules, *active_rules(config))} | set(available_classes(config))


def flagged_spans(
    rules: Sequence[PrivacyRule],
    text: str,
    page_type: str | None,
    config: dict[str, Any] | None,
) -> tuple[list[tuple[int, int, str, str]], list[tuple[int, int, str]], bool]:
    """``(start, end, rule, detector)`` of what *rules* flag in *text*; the places of what
    a setting stores nowhere, with the detector's field; and whether a detector failed."""
    placeholders = placeholder_spans(text)
    known = _known_names(rules, config) if placeholders else set()
    by_name = {rule.name: rule for rule in rules}
    hits: list[tuple[int, int, str, str]] = []
    discarded: list[tuple[int, int, str]] = []
    failed = False
    for hit in detect(rules, text):
        if hit.span is None:
            failed = True
            continue
        span = _widened(*hit.span, hit.detector, placeholders, known)
        if span is None or span[1] <= span[0]:
            continue
        rule = by_name[hit.rule]
        if _discarded(rule, hit.detector, page_type, config):
            discarded.append((*span, str(rule.field_of(hit.detector))))
        else:
            hits.append((*span, hit.rule, hit.detector))
    return hits, discarded, failed
