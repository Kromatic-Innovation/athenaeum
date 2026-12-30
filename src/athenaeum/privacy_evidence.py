# SPDX-License-Identifier: Apache-2.0
"""The words of a page that are given as the reason to leave a value on it (athenaeum#4000).

A model that clears a value copies the words that show it. :func:`evidence_for` looks
whether they are on the page and are more than the value and the name of its field. It
gives back the page's own text, not the model's copy: the whole sentence of each piece, so
that a "not" in front of it is not lost, and the text around the value, where a reason
against the answer would stand. Whether the words mean what the model says is asked in a
second call (:mod:`athenaeum.privacy_decide`).

Layering: tier 0 (foundation). Never logs: all of this is text of a page.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

__all__ = ["Evidence", "evidence_for", "in_spaced_word"]

Place = tuple[int, int]

#: A reason has at most this many pieces, each at most this long.
_MAX_PIECES = 2
_PIECE_MAX_CHARS = 600
#: The words a reason must have besides values and field names. Two, as in "write to", say
#: nothing about a value.
_MIN_WORDS = 3
#: How far a sentence without an end is followed to each side.
_REACH = 400
#: The most text around one value. One that stands in more places than fit here cannot be
#: checked, so it is not cleared.
_WHERE_MAX_CHARS = 2_000

#: Scripts whose words have spaces between them, as the names of their letters begin. Any
#: other script counts as one without.
_SPACED_SCRIPTS = (
    "LATIN ", "GREEK ", "CYRILLIC ", "ARMENIAN ", "GEORGIAN ", "HEBREW ", "ARABIC ",
    "DEVANAGARI ",
)  # fmt: skip

_PARAGRAPH = re.compile(r"\n[^\S\n]*\n\s*")
#: Where a sentence, a list item, a table row or a heading ends.
_SENTENCE = re.compile(
    r"\n(?=[^\S\n]*(?:[-*+>|]|#{1,6}|\d+[.)])[^\S\n])"
    r"|(?<=[.!?])[\"'\u201d\u2019)\]*_]*\s+"
    r"|(?<=[\u3002\uff01\uff1f])"
)
_HEADING = re.compile(r"^#{1,6}[^\S\n]+\S.*$", re.MULTILINE)


@dataclass(frozen=True)
class Evidence:
    """What a second look at a cleared value reads, in the page's own words."""

    where: tuple[str, ...]
    because: tuple[str, ...]


@dataclass(frozen=True)
class _Word:
    text: str
    start: int
    end: int


def in_spaced_word(char: str) -> bool:
    """Whether *char* is a digit or a letter of a script that puts spaces between words.

    A superscript, such as the mark of a footnote, is neither.
    """
    return char.isdecimal() or (
        char.isalpha() and unicodedata.name(char, "").startswith(_SPACED_SCRIPTS)
    )


def _words(text: str, start: int = 0, end: int | None = None) -> list[_Word]:
    """The words of ``text[start:end]``, without letter case, marks and spaces between them.

    A letter of a script without spaces is a word by itself.
    """
    out: list[_Word] = []
    begun: int | None = None
    end = len(text) if end is None else end

    def close(at: int) -> None:
        nonlocal begun
        if begun is not None:
            word = unicodedata.normalize("NFKC", text[begun:at]).casefold()
            out.append(_Word(word, begun, at))
            begun = None

    for at in range(start, end):
        char = text[at]
        if begun is not None and unicodedata.category(char).startswith("M"):
            continue
        if not char.isalnum():
            close(at)
        elif in_spaced_word(char):
            begun = at if begun is None else begun
        else:
            close(at)
            begun = at
            if not text[at + 1 : at + 2] or not unicodedata.category(text[at + 1]).startswith("M"):
                close(at + 1)
    close(end)
    return out


def _runs(words: Sequence[_Word], wanted: Sequence[str]) -> Iterator[int]:
    """Where *wanted* stands in *words*, one after the other."""
    size = len(wanted)
    for at in range(len(words) - size + 1 if size else 0):
        if words[at].text == wanted[0] and [w.text for w in words[at : at + size]] == wanted:
            yield at


def _distance(one: Place, other: Place) -> int:
    return max(one[0] - other[1], other[0] - one[1], 0)


def _found(
    text: str, seen: Iterable[Place], piece: str, spans: Sequence[Place]
) -> tuple[Place, Place] | None:
    """The part of *seen* that has *piece*, and where in it: the place nearest to *spans*."""
    wanted = [word.text for word in _words(piece)]
    found: list[tuple[int, Place, Place]] = []
    for part in seen:
        words = _words(text, *part)
        for at in _runs(words, wanted):
            place = (words[at].start, words[at + len(wanted) - 1].end)
            found.append((min(_distance(place, span) for span in spans), part, place))
    if not found:
        return None
    return min(found)[1:]


def _telling(text: str, place: Place, taken: Iterable[Place], names: Iterable[str]) -> int:
    """How many words of *place* are left without those *taken* and without *names*."""
    taken = list(taken)
    words = [
        w
        for w in _words(text, *place)
        if not any(w.start < end and start < w.end for start, end in taken)
    ]
    for name in sorted((_words(n) for n in names), key=len, reverse=True):
        for at in reversed(list(_runs(words, [w.text for w in name]))):
            del words[at : at + len(name)]
    return len(words)


def _sentences(text: str, part: Place) -> list[list[Place]]:
    """The sentences of *part*, by paragraph."""
    out: list[list[Place]] = []
    at = part[0]
    for gap in [*_PARAGRAPH.finditer(text, *part), None]:
        stop = part[1] if gap is None else gap.start()
        sentences: list[Place] = []
        begun = at
        for end in _SENTENCE.finditer(text, at, stop):
            sentences.append((begun, end.start()))
            begun = end.end()
        sentences.append((begun, stop))
        out.append([(a, b) for a, b in sentences if a < b])
        at = stop if gap is None else gap.end()
    return out


def _around(text: str, part: Place, place: Place, beside: int) -> str:
    """The sentences *place* is in, with *beside* more on each side, in one line."""
    for sentences in _sentences(text, part):
        inside = [n for n, (a, b) in enumerate(sentences) if a < place[1] and place[0] < b]
        if inside:
            first = sentences[max(0, inside[0] - beside)][0]
            last = sentences[min(len(sentences) - 1, inside[-1] + beside)][1]
            break
    else:
        first, last = place
    first = min(place[0], max(first, place[0] - _REACH))
    last = max(place[1], min(last, place[1] + _REACH))
    return " ".join(text[first:last].split())


def _heading_over(text: str, part: Place, place: Place) -> str:
    """The last heading above *place* in *part*; ``""`` when it has none."""
    over = [m.group() for m in _HEADING.finditer(text, part[0], place[0])]
    return " ".join(over[-1].split()) if over else ""


def evidence_for(
    text: str,
    seen: Sequence[Place],
    spans: Sequence[Place],
    because: Sequence[str],
    *,
    taken: Iterable[Place],
    names: Iterable[str],
    in_field: bool = False,
) -> Evidence | None:
    """What *text* has for the reason *because*; ``None`` when it is no reason.

    *seen* are the parts of *text* the model was given, *spans* the places of the value.
    Each piece of *because* must stand in one of the parts, whatever its spaces, marks and
    letter case. *taken*, the places of all flagged values and pointers, and *names*, those
    of the fields, do not count as words of a reason. A value *in_field* has no heading.
    """
    if not spans or not 0 < len(because) <= _MAX_PIECES:
        return None
    names, taken = list(names), list(taken)
    telling = 0
    reasons: dict[str, None] = {}
    for piece in because:
        found = _found(text, seen, piece, spans) if len(piece) <= _PIECE_MAX_CHARS else None
        if found is None:
            return None
        part, place = found
        telling += _telling(text, place, taken, names)
        reasons[_around(text, part, place, 0)] = None
    if telling < _MIN_WORDS:
        return None
    where: dict[str, None] = {}
    for span in spans:
        held = next((p for p in seen if p[0] <= span[0] and span[1] <= p[1]), None)
        if held is None:
            return None
        if not in_field and (heading := _heading_over(text, held, span)):
            where[heading] = None
        where[_around(text, held, span, 1)] = None
    if sum(map(len, where)) > _WHERE_MAX_CHARS:
        return None
    return Evidence(tuple(where), tuple(reasons))
