# SPDX-License-Identifier: Apache-2.0
"""A value written against another value or a word is found as it is found alone.

Every number is in the reserved ``555-01xx`` range and every address is synthetic.
"""

from __future__ import annotations

import time

import pytest

from athenaeum.contact_patterns import _number_lines, iter_phone_spans
from athenaeum.outbound_pii import redact_outbound_text, scan_outbound_text
from athenaeum.pii import find_inline_emails, find_inline_phones, is_service_address
from athenaeum.privacy_rules import default_rule, detect
from athenaeum.sensitivity import classify, remove_matches
from athenaeum.storage.allowed import AllowlistEntry, allowlist_reason
from athenaeum.storage.markers import pointer_text

PHONES = (
    "+14155550134",
    "+1 415 555 0134",
    "+1-415-555-0134",
    "(415) 555-0134",
    "415-555-0134",
    "415.555.0134",
)
EMAILS = ("jo.doe@example.com", "sam@example.org")
STREETS = ("12 Maple Street", "48 Harbour Rd., Apt 4B")
VALUES = PHONES + EMAILS + STREETS
BETWEEN = ("", " ", "_", "/", "|", "-", ".", "x", "tel:", " or ", ") (", "](", "**", "<br>")


def _nothing_tells_them_apart(first: str, between: str, second: str) -> bool:
    """A unit takes in what is written on to it, and ``+1...34`` the digits after it."""
    if second not in STREETS or between not in ("", "-"):
        return False
    return "Apt" in first or (first == "+14155550134" and between == "")


def _found(text: str) -> list[tuple[str, int, int]]:
    hits = []
    for item in classify(text=text, config=None):
        assert item.match.span is not None
        hits.append((item.match.recognizer, *item.match.span))
    return hits


def _uncovered(text: str, start: int, value: str) -> str:
    """The letters and digits of *value* at *start* that no match covers."""
    covered = {i for _name, a, b in _found(text) for i in range(a, b)}
    return "".join(
        text[i] for i in range(start, start + len(value)) if text[i].isalnum() and i not in covered
    )


@pytest.mark.parametrize("between", BETWEEN, ids=repr)
def test_two_values_together_are_both_found(between: str) -> None:
    missed = []
    for first in VALUES:
        for second in VALUES:
            if _nothing_tells_them_apart(first, between, second):
                continue
            text = first + between + second
            if _uncovered(text, 0, first) or _uncovered(text, len(text) - len(second), second):
                missed.append(text)

    assert missed == []


def test_the_reported_number_pair_on_every_path() -> None:
    text = "tel:+14155550134+1 415 555 0134"
    numbers = ["+14155550134", "+1 415 555 0134"]

    assert find_inline_phones(text) == numbers
    assert [f.value for f in scan_outbound_text(text)] == numbers
    assert [text[h.span[0] : h.span[1]] for h in detect([default_rule()], text)] == numbers
    assert redact_outbound_text(text, placeholder="")[0] == "tel:"


@pytest.mark.parametrize("number", PHONES)
@pytest.mark.parametrize("address", EMAILS)
def test_a_number_and_an_address_together_leave_no_piece(number: str, address: str) -> None:
    for text in (number + address, address + number, f"[{number}](mailto:{address})"):
        for rest in (
            redact_outbound_text(text, placeholder="")[0],
            remove_matches(text, [item.match for item in classify(text=text, config=None)]),
        ):
            assert not any(ch.isdigit() for ch in rest), text
            assert "@" not in rest, text


@pytest.mark.parametrize("value", VALUES)
def test_a_value_against_a_pointer_is_found(value: str) -> None:
    pointer = pointer_text("pii", "0123456789abcdef0123456789abcdef")
    for text in (pointer + value, value + pointer):
        start = text.index(value)
        assert not _uncovered(text, start, value), text
        assert all(b <= text.index(pointer) or a >= text.index(pointer) + len(pointer)
                   for _name, a, b in _found(text)), text


@pytest.mark.parametrize(
    "text",
    [
        "+1 415 555 0134-12",
        "12-(415) 555-0134",
        "word+14155550134",
        "+14155550134word",
        "a+1 415 555 0134b",
        "(415) 555-0134word",
        "word415-555-0134",
        "12 Maple Streetjo.doe@example.com",
        "Apt 4B12 Maple Street",
        "12 Maple Street4155550134",
    ],
)
def test_a_value_against_a_word_is_found(text: str) -> None:
    assert _found(text)


def test_two_addresses_written_together_are_one_span_over_both() -> None:
    text = "jo.doe@example.com" + "sam@example.org"

    assert find_inline_emails(text) == [text]
    assert redact_outbound_text(text, placeholder="")[0] == ""


@pytest.mark.parametrize(
    "text",
    [
        # Ids, hashes and links, alone and side by side.
        "req_1700000000_1700000123",
        "ord_4155550134 12 Boxes",
        "SKU4155550134 3 Items",
        "INV513992446443|SKU4814449791",
        "https://example.com/items/0487915834 - 978-793-39630-6",
        "https://example.com/a?id=073828519012&t=1036909669;ref=12",
        "ticket_97542350590:978-685-99353-9",
        "550e8400-e29b-41d4-a716-446655440000",
        "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        # A longer number is not cut down to a shorter one.
        "+33 1 23 45 67 890",
        "+33 1 23 45 67 89-12",
        "1-100-200-3000",
        "1-555-010-0177-12",
        # A short street word inside a longer word ends nothing.
        "12 Contact Steve",
        "2 Big Stan 2024",
    ],
)
def test_other_texts_gain_no_number_or_street(text: str) -> None:
    assert [name for name, _a, _b in _found(text) if name != "email"] == []


def test_the_digits_of_a_uuid_stay_with_it() -> None:
    text = "550e8400-e29b-41d4-a716-446655440000 +1 415 555 0134"

    assert find_inline_phones(text) == ["+1 415 555 0134"]


@pytest.mark.parametrize(
    "text",
    [
        "41555501344155550134",  # two bare numbers with nothing between them
        "4155550134word",  # a bare number against a word, as an id is written
        "415-555-0134-12",  # dashed groups with more digits joined on: a longer number
        "12-415-555-0134",
    ],
)
def test_known_limits_are_pinned(text: str) -> None:
    assert find_inline_phones(text) == []


@pytest.mark.parametrize(
    "unit", ["415-555-0134", "+14155550134", "jo@example.com", "12 Maple Street", "a@" + "b.co"]
)
def test_long_runs_of_values_are_read_quickly(unit: str) -> None:
    text = unit * (40_000 // len(unit))
    started = time.monotonic()

    _found(text)

    assert time.monotonic() - started < 10


@pytest.mark.parametrize("text", ("1e+3424967845", "2.5e-3424967845", "+7.07106781"))
def test_an_exponent_and_a_decimal_are_no_number(text: str) -> None:
    assert find_inline_phones(text) == []


@pytest.mark.parametrize("number", ("+1.4155550134", "+7.9165550134"))
def test_a_code_and_a_dot_before_ten_digits_is_a_number(number: str) -> None:
    assert find_inline_phones(f"reach {number}") == [number]


@pytest.mark.parametrize(
    "text, number",
    (
        ("_4155550134_", "4155550134"),
        ("__4155550134__", "4155550134"),
        ("_020 7946 0958_", "020 7946 0958"),
        ("id:+14155550134", "+14155550134"),
        ("ID +14155550134", "+14155550134"),
        ("job +14155550134", "+14155550134"),
        ("Tel.4155550134", "4155550134"),
    ),
)
def test_a_number_behind_a_mark_or_a_label_is_found(text: str, number: str) -> None:
    assert find_inline_phones(text) == [number]


@pytest.mark.parametrize("number", ("020 7946 0958", "415 555 0134", "+44 20 7946 0958"))
def test_a_number_an_address_is_written_on_to_leaves_no_piece(number: str) -> None:
    text = f"call {number}sam@example.org now"

    assert not _uncovered(text, 5, number)
    assert not _uncovered(text, 5 + len(number), "sam@example.org")


TWO_JOINED = "cara.private@home.example.com" + "team@group.calendar.google.com"


def test_two_joined_addresses_are_no_service_address() -> None:
    assert is_service_address("team@group.calendar.google.com")
    assert not is_service_address(TWO_JOINED)


def test_a_pattern_does_not_allow_two_joined_addresses() -> None:
    value = "cara.private@home.example.com" + "sam@fernhill.example.org"
    pattern = AllowlistEntry(reason="ours", pattern=r".*@fernhill\.example\.org")
    exact = AllowlistEntry(reason="seen", value=value)

    assert allowlist_reason("sam@fernhill.example.org", [pattern]) is not None
    assert allowlist_reason(value, [pattern]) is None
    assert allowlist_reason(value, [exact]) is not None


@pytest.mark.parametrize(
    "text",
    (
        "See git@github.com" + "cara.private@home.example.com:notes here.",
        "ssh root@host.example" + "cara.private@home.example.com now",
    ),
)
def test_an_address_joined_behind_a_remote_is_still_a_value(text: str) -> None:
    hits = detect([default_rule()], text)
    assert any("cara.private@home.example.com" in text[h.span[0] : h.span[1]] for h in hits)


class _Counted(str):
    looks = 0

    def find(self, *args: object) -> int:  # type: ignore[override]
        _Counted.looks += 1
        return str.find(self, *args)  # type: ignore[arg-type]


def test_a_long_line_of_numbers_has_its_ends_looked_for_once() -> None:
    assert _number_lines(_Counted("+14155550134 " * 5000))
    assert _Counted.looks == 1


def test_a_phone_behind_a_letter_and_a_digit_is_found() -> None:
    text = "Apt 3E+1 415 555 0134"
    assert any("415 555 0134" in text[a:b] for a, b in iter_phone_spans(text))
