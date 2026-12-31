# SPDX-License-Identifier: Apache-2.0
"""Where a text has a value a privacy rule flags (athenaeum#3999).

The decision step settles these places and the check before a page is written
(athenaeum#4002) looks for the ones nobody settled, so both must find the same.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from athenaeum.contact_patterns import normalize_identifier
from athenaeum.page_labels import STRICTER_NOTE, labels_of
from athenaeum.privacy_rules import (
    SCRUBBED_DETECTORS,
    PrivacyRule,
    active_rules,
    awake_rules,
    default_rule,
    detect,
)
from athenaeum.sensitivity import available_classes
from athenaeum.storage.markers import placeholder_spans, withheld_marker
from athenaeum.storage.withheld import discard_setting

__all__ = [
    "Flags",
    "Span",
    "flagged_spans",
    "page_links",
    "tellable_name",
    "without_values",
]

#: What the scrubber looks for, whatever the rules in effect are.
_SCRUBBED = replace(default_rule(), detectors=tuple(sorted(SCRUBBED_DETECTORS)))


@dataclass(frozen=True)
class Span:
    """One place a detector flagged. ``rule`` is ``None`` when only the scrubber looks for it.

    ``dropped`` names the setting that stores the value nowhere.
    """

    start: int
    end: int
    rule: str | None
    detector: str
    dropped: str | None = None

    @property
    def scrubbed(self) -> bool:
        return self.detector in SCRUBBED_DETECTORS


@dataclass(frozen=True)
class Flags:
    """What the detectors found in one text. True when anything was found, or one failed."""

    spans: list[Span]
    #: The pointers and markers of ours in the text.
    pointers: list[tuple[int, int]]
    failed: bool

    def __bool__(self) -> bool:
        return bool(self.spans) or self.failed


def _widened(
    start: int,
    end: int,
    scrubbed: bool,
    placeholders: Sequence[tuple[int, int, str]],
    known: set[str],
) -> tuple[int, int] | None:
    """The span to settle for a hit at *start*, *end*; ``None`` when it needs none.

    A hit inside a pointer or a discard marker is part of our own text. One that reaches
    over a pointer's edge takes the whole pointer along, so what it withholds still leads
    to the pointer's value. A name nobody knows may be a value, or a rule since removed: a
    hit in such a pointer moves it whole. The patterns the scrubber looks for cannot reach
    over an edge, so theirs stay as they are.
    """
    for a, b, name in placeholders:
        if end <= a or b <= start:
            continue
        if a <= start and end <= b and name in known:
            return None
        if not scrubbed:
            start, end = min(start, a), max(end, b)
    return start, end


def _known_names(rules: Sequence[PrivacyRule], config: dict[str, Any] | None) -> set[str]:
    """What a pointer may name: the rules in effect, the sensitivity classes and a kept-off
    note."""
    names = {r.name for r in (*rules, *active_rules(config))} | set(available_classes(config))
    return names | {STRICTER_NOTE}


def _outermost(places: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """Those of *places* that lie inside no other. One pass: a page can have thousands."""
    out: set[tuple[int, int]] = set()
    reach = -1
    for start, end in sorted(places, key=lambda p: (p[0], -p[1])):
        if end > reach:
            out.add((start, end))
            reach = end
    return out


def flagged_spans(
    rules: Sequence[PrivacyRule],
    text: str,
    page_type: str | None,
    config: dict[str, Any] | None,
) -> Flags:
    """What *rules* flag in *text*, and what the scrubber looks for besides.

    A value that a setting stores nowhere under one rule is marked so at every place, under
    every rule.
    """
    placeholders = placeholder_spans(text)
    known = _known_names(rules, config) if placeholders else set()
    by_name = {rule.name: rule for rule in rules}
    hits = [(hit, by_name[hit.rule]) for hit in detect(rules, text)]
    flagged = {(hit.detector, hit.span) for hit, _ in hits}
    rest = [h for h in detect([_SCRUBBED], text) if (h.detector, h.span) not in flagged]
    nowhere = functools.cache(
        lambda rule, detector: discard_setting(rule, rule.field_of(detector), page_type, config)
    )
    failed = False
    found: dict[Span, None] = {}
    for hit, rule in [*hits, *((h, None) for h in rest)]:
        if hit.span is None:
            failed = True
            continue
        span = _widened(*hit.span, hit.detector in SCRUBBED_DETECTORS, placeholders, known)
        if span is not None and span[0] < span[1]:
            dropped = nowhere(rule or _SCRUBBED, hit.detector)
            found[Span(*span, rule.name if rule else None, hit.detector, dropped)] = None
    # The number in ``5550100177@example.com`` is a part of the address, not a value.
    longest = _outermost({(s.start, s.end) for s in found if s.scrubbed})
    spans = [s for s in found if not s.scrubbed or (s.start, s.end) in longest]

    def norm(span: Span) -> str:
        return normalize_identifier(text[span.start : span.end])

    gone = {norm(s): s.dropped for s in spans if s.dropped is not None}
    return Flags(
        [replace(s, dropped=gone.get(norm(s))) for s in spans],
        [(a, b) for a, b, name in placeholders if name in known],
        failed,
    )


def without_values(text: str, config: dict[str, Any] | None) -> str:
    """*text* with a fixed marker for each value a rule in effect flags.

    What comes back depends on the text and the settings alone: no decision about a value is
    looked up. A text a detector fails on gives the marker and nothing else.
    """
    if not text.strip():
        return text
    flags = flagged_spans(awake_rules(config), text, None, config)
    if flags.failed:
        return withheld_marker("privacy")
    out: list[str] = []
    at = 0
    for span in sorted(flags.spans, key=lambda s: (s.start, -s.end)):
        if span.rule is None or span.end <= at:
            continue
        if span.start >= at:
            out += [text[at : span.start], withheld_marker(span.rule)]
        at = span.end
    return "".join([*out, text[at:]])


def tellable_name(config: dict[str, Any] | None) -> Callable[[str], bool]:
    """Whether a file name can be told to a caller who sees no private value: none is in it."""
    return functools.partial(_has_no_value, awake_rules(config))


@functools.lru_cache(maxsize=1 << 16)
def _has_no_value(rules: tuple[PrivacyRule, ...], name: str) -> bool:
    return not detect(rules, name)


#: The target of a ``[[link]]``, or of a markdown link to a page.
_LINK_TARGET = re.compile(r"\[\[([^\[\]|#\n]+)|\]\(([^()\s#]+)\.md(?=[)#\s])")


def page_links(
    store: Any, config: dict[str, Any] | None, text: str, *, location: str | None = None
) -> list[tuple[int, int]]:
    """Where *text* names, inside a link, a page of *store* that ``wiki/_index.md`` names too:
    its name is public already, so what a rule flags there is left as it is. A page with a
    stricter label, and every page without a *config*, counts as not named."""
    if config is None:
        return []
    labels = labels_of(config)
    out: list[tuple[int, int]] = []
    for found in _LINK_TARGET.finditer(text):
        group = 1 if found[1] is not None else 2
        name = found[group].strip()
        if "/" in name or name.startswith("."):
            continue
        if store.pages.meta(f"{name}.md", location=location) is None:
            continue
        if labels is not None:
            try:
                there = store.pages.read(f"{name}.md", location=location).decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if labels.restricts(labels.read(there)):
                continue
        out.append(found.span(group))
    return out
