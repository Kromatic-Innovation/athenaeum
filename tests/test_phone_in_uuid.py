# SPDX-License-Identifier: Apache-2.0
"""The digits of a UUID are not a phone number; a number beside one is (athenaeum#4002)."""

from __future__ import annotations

import random
import uuid
from collections.abc import Callable

import pytest

from athenaeum import sensitivity
from athenaeum.pii import find_inline_phones
from athenaeum.privacy_rules import active_rules
from athenaeum.storage.flagged import flagged_spans

#: One that was reported as ``8706-4977-9169``, and one as ``70293815-5351``.
KNOWN = ["6689216f-8706-4977-9169-d1168b20012d", "70293815-5351-42c1-a8fb-46b52a2d551f"]
NUMBERS = ["+1 415 555 0134", "415-555-0134", "(415) 555-0134", "4155550134", "+44 20 7946 0177"]
SAMPLE = 100_000


def _uuid(rnd: random.Random) -> str:
    return str(uuid.UUID(int=rnd.getrandbits(128), version=4))


def _hex(rnd: random.Random, digits: int) -> str:
    return f"{rnd.getrandbits(4 * digits):0{digits}x}"


def _stamp(rnd: random.Random, form: str) -> str:
    parts = (rnd.randint(2020, 2035), rnd.randint(1, 12), rnd.randint(1, 28))
    return form.format(*parts, rnd.randint(0, 23), rnd.randint(0, 59), rnd.randint(0, 59))


#: What athenaeum itself writes on a page or in a file name.
REFS: dict[str, Callable[[random.Random], str]] = {
    "session": _uuid,
    "upper-case": lambda r: _uuid(r).upper(),
    "footnote": lambda r: f"[^src-1]: **Source:** inferred - `{_uuid(r)}#turn{r.randint(1, 999)}`",
    "transcript": lambda r: f"projects/{_uuid(r)}.jsonl",
    "sha1": lambda r: _hex(r, 40),
    "sha256": lambda r: _hex(r, 64),
    "short-hash": lambda r: _hex(r, 16),
    "record-id": lambda r: _hex(r, 32),
    "uid-or-run-id": lambda r: _hex(r, 8),
    "raw-name": lambda r: _stamp(r, "{:04}{:02}{:02}T{:02}{:02}{:02}Z-") + _hex(r, 8) + ".md",
    "timestamp": lambda r: _stamp(r, "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z"),
    "local-time": lambda r: _stamp(r, "{:04}-{:02}-{:02} {:02}:{:02}:{:02}+00:00"),
}


@pytest.mark.parametrize("known", KNOWN)
def test_every_reader_of_the_detector_agrees(known: str) -> None:
    text = f"Said in `{known}`."
    assert find_inline_phones(text) == []
    phone = sensitivity._REGISTERED_RECOGNIZERS["phone"]
    assert list(phone.detect(text=text, frontmatter=None)) == []
    assert flagged_spans(active_rules(None), text, None, None).spans == []


@pytest.mark.parametrize("kind", REFS)
def test_no_reference_athenaeum_writes_is_a_phone_number(kind: str) -> None:
    rnd = random.Random(4002)
    refs = [REFS[kind](rnd) for _ in range(SAMPLE)]
    assert [ref for ref in refs if find_inline_phones(ref)] == []


@pytest.mark.parametrize("number", NUMBERS)
def test_a_number_beside_a_uuid_is_found(number: str) -> None:
    rnd = random.Random(4002)
    for known in [*KNOWN, *(_uuid(rnd) for _ in range(500))]:
        for text in (
            f"{known} {number}",
            f"{number} {known}",
            f"{known}, {number}",
            f"{known}\n{number}\n{known}",
            f"({known}) {number}",
        ):
            assert find_inline_phones(text) == [number], text


@pytest.mark.parametrize(
    "text",
    [
        "8706-497-9169",  # the same digits, not in a UUID
        "415-555-0134-extra",
        "f-415-555-0134",
        "x6689216f-415-555-0134",
    ],
)
def test_what_only_looks_a_little_like_a_uuid_is_read_as_before(text: str) -> None:
    from athenaeum.contact_patterns import _UUID_RE

    assert _UUID_RE.search(text) is None
