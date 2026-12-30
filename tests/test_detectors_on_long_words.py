# SPDX-License-Identifier: Apache-2.0
"""The contact detectors on one very long word: same matches, no more work (athenaeum#4514)."""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import contact_patterns, corrections, pii, pii_restore, sensitivity

SRC = Path(contact_patterns.__file__).parent
LONGEST = 200_000
#: One word of each kind, by its repeated part.
WORDS = {
    "letters": "a",
    "digits": "1",
    "letters and dots": "ab.",
    "base64": "QWxhZGRpbjpvcGVu+/9",
    "base64 for urls": "QWxhZGRpbjpvcGVu-_9",
    "hexadecimal": "0a1b",
    "digits and dots": "12.",
    "digits and hyphens": "123-",
    "at signs": "a@",
}


def _found(text: str) -> list[tuple[str, Any]]:
    recognizers = sensitivity.available_recognizers(None)
    return [
        (name, match.span)
        for name in ("email", "phone", "street-address")
        for match in recognizers[name].detect(text=text, frontmatter=None)
    ]


def _word(part: str, length: int) -> str:
    return (part * (length // len(part) + 1))[:length]


def _times_the_work(run: Callable[[str], object], text: Callable[[int], str]) -> float:
    """Time for one long text over the time for the same amount of text in 16 short ones.

    About 1 when the work grows with the length, about 16 when it grows with its square.
    Both are timed here and now, so the speed of the machine cancels out. A detector that is
    slow is stopped at a shorter length.
    """
    ratio = 0.0
    for length in (LONGEST // 16, LONGEST):
        long, short = text(length), text(length // 16)
        times = []
        for texts in ([long], [short] * 16):
            best = float("inf")
            for _ in range(3):
                started = time.process_time()
                for one in texts:
                    run(one)
                best = min(best, time.process_time() - started)
            times.append(best)
        ratio = times[0] / max(times[1], 1e-6)
        if times[1] > 0.0005 and ratio > 6:
            return ratio
    return ratio


@pytest.mark.parametrize("detector", ["email", "phone", "street-address"])
@pytest.mark.parametrize("kind", WORDS)
def test_the_work_grows_with_the_length_of_a_word(detector: str, kind: str) -> None:
    detect = sensitivity.available_recognizers(None)[detector].detect
    ratio = _times_the_work(
        lambda text: detect(text=text, frontmatter=None),
        lambda length: f"Note {_word(WORDS[kind], length)} end.",
    )
    assert ratio < 6


@pytest.mark.parametrize(
    "run",
    [
        contact_patterns.find_inline_emails,
        contact_patterns.find_first_email,
        pii.find_inline_phones,
        corrections._holds_an_address,
        pii_restore.classify,
    ],
    ids=lambda run: run.__name__,
)
def test_each_way_to_look_for_a_contact_is_bounded(run: Callable[[str], object]) -> None:
    assert _times_the_work(run, lambda length: _word("a", length)) < 6


def test_the_blanks_after_a_unit_are_read_once() -> None:
    detect = sensitivity.available_recognizers(None)["street-address"].detect
    ratio = _times_the_work(
        lambda text: detect(text=text, frontmatter=None),
        lambda length: f"12 Maple Street, Apt{' ' * length}!",
    )
    assert ratio < 6


def test_a_long_number_after_a_country_code_is_read_once() -> None:
    detect = sensitivity.available_recognizers(None)["phone"].detect
    ratio = _times_the_work(
        lambda text: detect(text=text, frontmatter=None),
        lambda length: f"+44 {'1' * length}. 12",
    )
    assert ratio < 6


def test_no_character_is_read_for_two_at_signs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same for addresses, as a count and not as a time."""
    read: list[int] = []

    class Counted(str):
        def __getitem__(self, key: Any) -> str:
            part = super().__getitem__(key)
            read.append(len(part))
            return part

    for part in WORDS.values():
        read.clear()
        text = Counted(f"{_word(part, LONGEST)}@example.org and ada@example.org")
        assert len(list(contact_patterns.iter_email_spans(text))) >= 1
        assert sum(read) <= len(text)


def test_only_the_detector_searches_with_the_email_pattern() -> None:
    """A search with the bare pattern anywhere else brings the slow scan back."""
    uses = [
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if re.search(r"^[^#]*\bEMAIL_(?:RE|PATTERN)\b(?!`)", path.read_text(encoding="utf-8"), re.M)
    ]
    assert uses == ["contact_patterns.py"]


@pytest.mark.parametrize("kind", WORDS)
def test_a_contact_beside_a_long_word_is_found(kind: str) -> None:
    word = _word(WORDS[kind], 5_000)
    for value in ("ada.quill@example.org", "(555) 010-0177", "12 Maple Street"):
        text = f"{word} {value} {word}"
        assert value in [text[start:end] for _name, (start, end) in _found(text)]
    glued = f"{word}@example.org"
    if kind not in ("base64", "at signs"):  # those hold a character no address has
        assert ("email", (0, len(glued))) in _found(glued)
    inside = f"{word}/ada.quill@example.org/{word}"
    assert "ada.quill@example.org" in contact_patterns.find_inline_emails(inside)


PIECES = (
    "ada.quill@example.org", "x@y.test", "a@b.test1@c.test", "@", "a@", ".com", "@example.org", ".",
    "%", "+", "-", "_", "é", "٣", "a" * 40, "Ab1" * 9, "1" * 30, "QWx+/9=" * 5, " ", "\n", ",", "/",
    "(555) 010-0177", "+1-555-010-0177", "5550100177", "12 Maple Street", ", Apt", " Suite #", "#",
    " 4B", "  ", "\t", "St", "1 A", ", Springfield, IL 62704", "example.co.uk", "a.b@c-d.e.test",
)  # fmt: skip


def test_the_same_matches_as_the_plain_patterns() -> None:
    """On random texts, against the patterns as they are written down or were before."""
    street = sensitivity._STREET_ADDRESS_RE
    before = street.pattern.replace(r"\s*(?:#\s*)?(?P<unit_no>", r"\s*#?\s*(?P<unit_no>")
    assert before != street.pattern
    picked = random.Random(4514)
    emails = streets = 0
    for _ in range(20_000):
        text = "".join(picked.choices(PIECES, k=picked.randint(1, 9)))
        expected = [m.span() for m in contact_patterns.EMAIL_RE.finditer(text)]
        assert list(contact_patterns.iter_email_spans(text)) == expected, text
        old = [(m.span(), m.groupdict()) for m in re.finditer(before, text)]
        assert [(m.span(), m.groupdict()) for m in street.finditer(text)] == old, text
        emails, streets = emails + len(expected), streets + len(old)
    assert emails > 10_000 and streets > 500


def test_two_very_long_numbers_are_no_port_range() -> None:
    """``int`` refuses more than 4,300 digits, which stopped the run."""
    assert contact_patterns.is_port_range("60000-65000")
    assert contact_patterns.is_port_range("0060000-65535")
    assert not contact_patterns.is_port_range("60000-65536")
    text = f"{'1' * 5_000}-{'2' * 5_000}"
    assert not contact_patterns.is_port_range(text)
    pii.find_inline_phones(text)
