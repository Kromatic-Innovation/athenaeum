# SPDX-License-Identifier: Apache-2.0
"""A phone number written directly beside another number is found (athenaeum#4498).

Each case runs through every path that detects a phone: the wiki detector
(:func:`athenaeum.pii.find_inline_phones`), the recogniser behind
``classify`` and the privacy-rule detectors
(:func:`athenaeum.sensitivity.phone_matches`), and the outgoing-text scan
(:func:`athenaeum.outbound_pii.scan_outbound_text`).
"""

from __future__ import annotations

import time

import pytest

from athenaeum.drops import safe_excerpt
from athenaeum.outbound_pii import redact_outbound_text, scan_outbound_text
from athenaeum.pii import find_inline_phones
from athenaeum.privacy_rules import default_rule, detect
from athenaeum.sensitivity import phone_matches, remove_matches
from tests.fixtures.phone_4498_fixtures import CUT_SHORT, FOUND, NOT_FOUND, STILL_WIDE


def _ids(rows: tuple[tuple[str, ...], ...]) -> list[str]:
    return [row[0] for row in rows]


@pytest.mark.parametrize(("label", "text", "expected"), FOUND, ids=_ids(FOUND))
class TestFound:
    def test_wiki_path(self, label: str, text: str, expected: tuple[str, ...]) -> None:
        assert find_inline_phones(text) == list(dict.fromkeys(expected))

    def test_outgoing_path(self, label: str, text: str, expected: tuple[str, ...]) -> None:
        assert [f.value for f in scan_outbound_text(text)] == list(expected)

    def test_positions_name_exactly_the_value(
        self, label: str, text: str, expected: tuple[str, ...]
    ) -> None:
        findings = scan_outbound_text(text)
        assert [text[f.start : f.end] for f in findings] == list(expected)
        spans = [m.span for m in phone_matches(text)]
        assert spans == [(f.start, f.end) for f in findings]
        hits = detect([default_rule()], text)
        assert [h.span for h in hits if h.detector == "phone"] == spans

    def test_removing_the_phone_leaves_every_other_digit(
        self, label: str, text: str, expected: tuple[str, ...]
    ) -> None:
        rest = text
        for value in expected:
            rest = rest.replace(value, "", 1)
        assert remove_matches(text, phone_matches(text)) == rest
        assert redact_outbound_text(text, placeholder="")[0] == rest


@pytest.mark.parametrize("wrap", ["{}", "see {} here"])
@pytest.mark.parametrize(("label", "text"), NOT_FOUND, ids=_ids(NOT_FOUND))
def test_other_numbers_stay_unreported(label: str, text: str, wrap: str) -> None:
    text = wrap.format(text)
    assert find_inline_phones(text) == []
    assert scan_outbound_text(text) == []


@pytest.mark.parametrize(
    ("label", "text", "value"), CUT_SHORT + STILL_WIDE, ids=_ids(CUT_SHORT + STILL_WIDE)
)
def test_known_limits_are_pinned(label: str, text: str, value: str) -> None:
    assert find_inline_phones(text) == [value]
    assert [f.value for f in scan_outbound_text(text)] == [value]


def test_a_numeric_table_with_one_phone() -> None:
    rows = "\n".join(f"{n} {n * 7} {n * 10}" for n in range(100, 140))
    assert find_inline_phones(rows) == []
    assert find_inline_phones(f"{rows}\n555-010-0177\n{rows}") == ["555-010-0177"]


def test_the_masked_excerpt_keeps_the_house_number() -> None:
    excerpt = safe_excerpt("Jane, (555) 010-0177 12 Harbour Road")
    assert "010-0177" not in excerpt
    assert excerpt.endswith(" 12 Harbour Road")


@pytest.mark.parametrize(("start", "piece"), [("+2", "1234 "), ("", "555-010-0177 ")])
def test_time_grows_with_the_text_and_not_with_its_square(start: str, piece: str) -> None:
    # A ratio and not a time limit: CI measures coverage, which makes every step
    # several times slower. Four times the text is 4 when linear, 16 when square.
    def seconds(length: int) -> float:
        text = start + piece * (length // len(piece))
        started = time.process_time()
        find_inline_phones(text)
        scan_outbound_text(text)
        return time.process_time() - started

    # The quickest of three, on both sides: a busy machine only adds time.
    short = min(seconds(50_000) for _ in range(3))
    long = min(seconds(200_000) for _ in range(3))
    assert long < 9 * short
