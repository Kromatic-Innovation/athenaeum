# SPDX-License-Identifier: Apache-2.0
"""Shared phone-detector fixtures for athenaeum#4498 (a phone next to another number).

``PHONE_RE`` allows spaces and line breaks inside a number, so one capture can
hold a phone number and the digits beside it. Every value is synthetic and uses
the reserved ``555-01xx`` numbers where a phone is meant. Imported by
``tests/test_phone_next_to_number.py``, which runs each case through the wiki
detector, the sensitivity recogniser and the outgoing-text scan.
"""

from __future__ import annotations

#: (label, text, expected values in text order).
FOUND: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # The issue's table.
    ("parens then house number", "(555) 010-0177 12 Harbour Road", ("(555) 010-0177",)),
    ("hyphens then house number", "555-010-0177 1200 Birch Lane", ("555-010-0177",)),
    ("+1 spaced then house number", "+1 555 010 0177 48 Maple Street", ("+1 555 010 0177",)),
    ("parens then year", "(555) 010-0177 2024 update", ("(555) 010-0177",)),
    ("bare then house number", "5550100177 48 Maple Street", ("5550100177",)),
    # Other spellings of a complete number.
    ("dots", "555.010.0177 12 Harbour Road", ("555.010.0177",)),
    ("parens, spaced line number", "(555) 010 0177 12 Harbour Road", ("(555) 010 0177",)),
    ("parens, no space", "(555)010-0177 12 Harbour Road", ("(555)010-0177",)),
    ("+1 hyphens", "+1-555-010-0177 1200 Birch Lane", ("+1-555-010-0177",)),
    ("+1 parens", "+1 (555) 010-0177 48 Maple Street", ("+1 (555) 010-0177",)),
    ("+1 unbroken", "+15550100177 48 Maple Street", ("+15550100177",)),
    ("+1 then an unbroken run", "+1 5550100177 48 Maple Street", ("+1 5550100177",)),
    ("+44 unbroken", "+447700900177 48 Maple Street", ("+447700900177",)),
    ("+44 then an unbroken run", "+44 7700900177 48 Maple Street", ("+44 7700900177",)),
    ("+44 four groups", "+44 20 7946 0177 48 Maple Street", ("+44 20 7946 0177",)),
    ("+44 then two numbers", "+44 7700 900177 48 12 Maple", ("+44 7700 900177",)),
    # Something other than a plain number follows.
    ("date after", "555-010-0177 2026-04-23 met", ("555-010-0177",)),
    ("bare then date", "5550100177 2026-04-23 met", ("5550100177",)),
    ("sentence end", "Call 555-010-0177. 12 people came", ("555-010-0177",)),
    ("spaced hyphen", "555-010-0177 - 12 Harbour Road", ("555-010-0177",)),
    ("year in parens", "555-010-0177 (2024) office", ("555-010-0177",)),
    ("closing paren", "(call 555-010-0177) 12 Harbour Road", ("555-010-0177",)),
    ("no-break space", "555-010-0177\u00a012 Harbour Road", ("555-010-0177",)),
    # The next line starts with a number.
    ("address block", "(555) 010-0177\n12 Harbour Road", ("(555) 010-0177",)),
    ("numbered list", "1. 555-010-0177\n2. 555-010-0178", ("555-010-0177", "555-010-0178")),
    ("spaced, next list item", "917 555 0177\n2. Next item", ("917 555 0177",)),
    ("spaced, trailing spaces", "917 555 0177  \n2. Next item", ("917 555 0177",)),
    ("tab", "555-010-0177\t12", ("555-010-0177",)),
    ("record id on the line above", "ISBN 9780306406157\n555-010-0177", ("555-010-0177",)),
    # A number before the phone.
    ("number before", "12 555-010-0177", ("555-010-0177",)),
    ("suite before", "Suite 4 (555) 010-0177", ("(555) 010-0177",)),
    ("date before", "2026-04-23 555-010-0177", ("555-010-0177",)),
    ("trunk 1 before", "1 555-010-0177", ("555-010-0177",)),
    # Two phones.
    ("two hyphenated", "555-010-0177 555-010-0178", ("555-010-0177", "555-010-0178")),
    ("two bare", "5550100177 5550100178", ("5550100177", "5550100178")),
    ("bare, then bare with a 1", "5550100177 15550100178", ("5550100177", "15550100178")),
    ("bare, then bare with a 44", "5550100177 447700900178", ("5550100177", "447700900178")),
    ("+44 with hyphens and one space", "+44-1632-960 177", ("+44-1632-960 177",)),
    ("two parens", "(555) 010-0177 (555) 010-0178", ("(555) 010-0177", "(555) 010-0178")),
    ("two on two lines", "555-010-0177\n555-010-0178", ("555-010-0177", "555-010-0178")),
    ("number between", "555-010-0177 12 555-010-0178", ("555-010-0177", "555-010-0178")),
    ("the same phone twice", "555-010-0177 555-010-0177", ("555-010-0177", "555-010-0177")),
)

#: (label, text) pairs that must report nothing.
NOT_FOUND: tuple[tuple[str, str], ...] = (
    ("issue list", "410-414-416-412"),
    ("issue list then a number", "410-414-416-412 12"),
    ("short issue list then a number", "256-257-280 12"),
    ("spaced issue list", "410 414 416 412 419"),
    ("spaced issue list with four-digit numbers", "refs 998 999 1000 1001 done"),
    ("spaced numbers ending like a phone", "123 456 789 0123"),
    ("powers of two", "256 512 1024 2048"),
    ("plus-prefixed list", "+410 414 416 412 419"),
    ("number then a range", "12 410-414 4160"),
    ("datetime", "2026-04-23 05"),
    ("datetime with minutes", "2026-04-23 05 30"),
    ("date then date", "2026-04-23 2026-04-24"),
    ("date then epoch seconds", "2026-04-23 1777000000"),
    ("date then epoch milliseconds", "2026-04-23 1600000000000"),
    ("date then an 11-digit run id", "2026-04-23 12345678901"),
    ("year range then a number", "2019-2020 12 34"),
    ("isbn, spaced", "978 0 306 40615 7"),
    ("isbn, hyphens, then a number", "978-0-306-40615-7 12"),
    ("isbn then numbers", "9780306406157 12 34 56"),
    ("isbn-10 behind its label", "ISBN-10 0306406157"),
    ("isbn-10 behind its label, high first digit", "ISBN-10 5550100177"),
    ("labelled isbn then a run", "ISBN 9780306406157 5550100177"),
    ("spaced number before another on its line", "refs 917 555 0177 48"),
    ("card-like groups", "1234 5678 9012 3456"),
    ("receipt then a number", "receipt 4471-2290-8831 12"),
    ("labelled account id then a number", "account 206-555-0142 12"),
    ("labelled run id then a number", "run 5550100177 48"),
    ("bare id in a row of numbers", "5550100177 12 34 56"),
    ("column of bare ids", "3141592653\n3141592654\n3141592655\n3141592656"),
    # Never a cut-off part of a number the detector cannot see the end of.
    ("+44, hyphens and one space, then a number", "+44-1632-960 177 48"),
    ("pair-grouped +33", "+33 1 23 45 67 89"),
    ("pair-grouped +33 then a number", "+33 1 23 45 67 89 12"),
)

#: (label, text, value). Known limits, pinned so that a change is noticed: the
#: value is found, but with the neighbouring digits still in it.
STILL_WIDE: tuple[tuple[str, str, str], ...] = (
    # `91 5550100177` may be a country code, so digits in front of a run stay.
    ("number before a bare run", "91 5550100177", "91 5550100177"),
    # Four groups are a valid shape for a number outside +1.
    ("+44 with room for one more group", "+44 7700 900177 48 Maple", "+44 7700 900177 48"),
)
