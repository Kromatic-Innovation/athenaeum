# SPDX-License-Identifier: Apache-2.0
"""Common spellings of a phone number are found (athenaeum#4500).

``1-555-010-0177``, a whole number in parentheses, and a French number in
pairs. Each case runs through every path that detects a phone, as in
``tests/test_phone_next_to_number.py``. The numbers are reserved for examples:
555-01xx, and for France 01 99 00 xx xx and 06 39 98 xx xx.
"""

from __future__ import annotations

import random
import time

import pytest

from athenaeum.contact_patterns import (
    _EMBEDDED_IDENTIFIER_JOINERS,
    _SurroundingText,
    is_embedded_bare_digit_run,
)
from athenaeum.outbound_pii import redact_outbound_text, scan_outbound_text
from athenaeum.pii import find_inline_phones
from athenaeum.privacy_rules import default_rule, detect
from athenaeum.sensitivity import phone_matches, remove_matches

#: (text, expected values in text order).
FOUND: tuple[tuple[str, tuple[str, ...]], ...] = (
    # The issue's table.
    ("Call (555-010-0177) today", ("555-010-0177",)),
    ("Call 1-555-010-0177 today", ("1-555-010-0177",)),
    ("Call +33 1 23 45 67 89 today", ("+33 1 23 45 67 89",)),
    ("1.555.010.0177", ("1.555.010.0177",)),
    # A 1 in front.
    ("1-(555) 010-0177", ("1-(555) 010-0177",)),
    ("1.(555)010-0177 48 Maple Street", ("1.(555)010-0177",)),
    ("1-(555) 0100177 48 Maple Street", ("1-(555) 0100177",)),
    ("1-555-010-0177 48 Maple Street", ("1-555-010-0177",)),
    ("48 1-555-010-0177", ("1-555-010-0177",)),
    ("1 (555) 010-0177", ("(555) 010-0177",)),
    ("1-555-010-0177\n12 Harbour Road", ("1-555-010-0177",)),
    ("1-555-010-0177 1-555-010-0178", ("1-555-010-0177", "1-555-010-0178")),
    # In parentheses.
    ("(555.010.0177)", ("555.010.0177",)),
    ("(1-555-010-0177)", ("1-555-010-0177",)),
    ("(5550100177)", ("5550100177",)),
    ("(917 555 0177)", ("917 555 0177",)),
    ("(555 010-0177)", ("555 010-0177",)),
    ("(917 555 0177) 12 Harbour Road", ("917 555 0177",)),
    ("(555-010-0177) 12 Harbour Road", ("555-010-0177",)),
    ("(555-010-0177 ext. 4)", ("555-010-0177",)),
    ("Suite 12 (555-010-0177)", ("555-010-0177",)),
    ("(555-010-0177) (555-010-0178)", ("555-010-0177", "555-010-0178")),
    # France.
    ("+33 6 39 98 01 77", ("+33 6 39 98 01 77",)),
    ("+33.1.99.00.01.77", ("+33.1.99.00.01.77",)),
    ("+33-1-99-00-01-77", ("+33-1-99-00-01-77",)),
    ("+331 99 00 01 77", ("+331 99 00 01 77",)),
    ("+33 (0)1 99 00 01 77", ("+33 (0)1 99 00 01 77",)),
    ("+33 (0) 1 99 00 01 77", ("+33 (0) 1 99 00 01 77",)),
    ("+33\u00a01\u00a099\u00a000\u00a001\u00a077", ("+33\u00a01\u00a099\u00a000\u00a001\u00a077",)),
    ("(+33 1 99 00 01 77)", ("+33 1 99 00 01 77",)),
    ("+33 1 99 00 01 77. 12 people", ("+33 1 99 00 01 77",)),
    ("+33 1 99 00 01 77\n12 rue Haute", ("+33 1 99 00 01 77",)),
    ("+33 1 99 00 01 77 +33 1 99 00 01 78", ("+33 1 99 00 01 77", "+33 1 99 00 01 78")),
)

NOT_FOUND: tuple[str, ...] = (
    # A + and a plain list of short numbers.
    "+12 34 56 78 90 12",
    "+33 12 34 56 78 90",
    "+33 0 12 34 56 78",
    "+33 1 23 45 67 890",
    "+33 1 23 45 67 89-12",
    # Pairs of a country whose numbers vary in length: never a number cut short.
    "+45 12 34 56 78 90",
    "+49 1 23 45 67 89",
    # Lists, codes and addresses with a 1 in front.
    "1-100-200-3000",
    "1-(100) 200-3000",
    "1-410-414-416",
    "1.555.010-0177",
    "1-555-010-0177-12",
    "12-1-555-010-0177",
    "1.255.255.255",
    "1.4028.9462.7",
    "1-4028-9462-7",
    "2018-05-06-07",
    # The same, and ids and dates, in parentheses.
    "(410-414-416-412)",
    "(256-257-280)",
    "(2018-05-06-07)",
    "(2026-04-23 05)",
    "(2026-04-23 05 30)",
    "(1777000000)",
    "(1600000000000)",
    "(100 200 3000)",
    "(1920 1080 2560)",
    "(555 010 0177 12)",
    "(5550100177 12 34 56)",
    "(9780306406157)",
    "(192.168.100.200)",
    "(4111 1111 1111 1111)",
    "run (5550100177)",
    "account (555-010-0177)",
)


@pytest.mark.parametrize(("text", "expected"), FOUND)
def test_found_on_every_path(text: str, expected: tuple[str, ...]) -> None:
    assert find_inline_phones(text) == list(expected)
    findings = scan_outbound_text(text)
    assert [f.value for f in findings] == list(expected)
    spans = [(f.start, f.end) for f in findings]
    assert [text[start:end] for start, end in spans] == list(expected)
    assert [m.span for m in phone_matches(text)] == spans
    hits = detect([default_rule()], text)
    assert [h.span for h in hits if h.detector == "phone"] == spans


@pytest.mark.parametrize(("text", "expected"), FOUND)
def test_removing_the_phone_leaves_the_rest(text: str, expected: tuple[str, ...]) -> None:
    rest = text
    for value in expected:
        rest = rest.replace(value, "", 1)
    assert remove_matches(text, phone_matches(text)) == rest
    assert redact_outbound_text(text, placeholder="")[0] == rest


@pytest.mark.parametrize("wrap", ["{}", "see {} here", "{}\n"])
@pytest.mark.parametrize("text", NOT_FOUND)
def test_other_numbers_stay_unreported(text: str, wrap: str) -> None:
    text = wrap.format(text)
    assert find_inline_phones(text) == []
    assert scan_outbound_text(text) == []


@pytest.mark.parametrize(
    ("piece", "size"),
    [
        ("1-555-010-0177 ", 500_000),
        ("1-555-010-017 ", 500_000),
        ("(555-010-0177) ", 500_000),
        ("(5550100177) ", 500_000),
        ("+33 1 99 00 01 77 ", 500_000),
        ("+33 1 99 00 01 7 ", 500_000),
        # Reading the line or the token again for each number took 8 s for the
        # first and well over a minute for the second.
        ("5550100177, ", 500_000),
        ("5550100177/", 100_000),
    ],
)
def test_time_grows_with_the_text_and_not_with_its_square(piece: str, size: int) -> None:
    # A ratio and not a time limit: CI measures coverage, which makes every step
    # several times slower. Four times the text is 4 when linear, 16 when square.
    def seconds(length: int) -> float:
        text = piece * (length // len(piece))
        started = time.process_time()
        find_inline_phones(text)
        return time.process_time() - started

    # The quickest of three, on both sides: a busy machine only adds time.
    short = min(seconds(size // 4) for _ in range(3))
    long = min(seconds(size) for _ in range(3))
    assert long < 9 * short


def _embedded_by_definition(source: str, start: int, end: int) -> bool:
    """The rule as its docstring states it, read from the whole text each time."""

    def in_token(ch: str) -> bool:
        return ch.isalnum() or ch in _EMBEDDED_IDENTIFIER_JOINERS

    if not source[start:end].isdigit():
        return False
    if start > 0 and source[start - 1] in _EMBEDDED_IDENTIFIER_JOINERS:
        left = start - 1
        while left > 0 and in_token(source[left - 1]):
            left -= 1
        if any(ch.isalpha() for ch in source[left:start]):
            return True
    if end < len(source) and source[end] in _EMBEDDED_IDENTIFIER_JOINERS:
        right = end
        while right < len(source) and in_token(source[right]):
            right += 1
        if any(ch.isalpha() for ch in source[end:right]):
            return True
    line = source[:start].split("\n")[-1]
    return line.count("`") % 2 == 1


def test_remembering_the_line_changes_no_answer() -> None:
    rng = random.Random(4500)
    pieces = ["5550100177", "12", "\u00b2", "a", "id", "`", "\n", "\r"]
    pieces += [" ", ", ", "/", "-", "_", ":"]
    for _ in range(3000):
        source = "".join(rng.choices(pieces, k=rng.randint(1, 14)))
        runs = []
        at = 0
        while at < len(source):
            end = at
            while end < len(source) and source[end].isdigit():
                end += 1
            if end > at:
                runs.append((at, end))
            at = max(end, at + 1)
        expected = [_embedded_by_definition(source, *run) for run in runs]
        assert [is_embedded_bare_digit_run(source, *run) for run in runs] == expected
        in_order = _SurroundingText(source)
        assert [in_order.embeds_bare_run(*run) for run in runs] == expected
        backwards = _SurroundingText(source)
        assert [backwards.embeds_bare_run(*run) for run in reversed(runs)] == expected[::-1]
