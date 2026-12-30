# SPDX-License-Identifier: Apache-2.0
"""The words of a page that are given as the reason to leave a value on it (athenaeum#4000).

A model that clears a value copies the words that show it. :func:`evidence_for` looks
whether they are on the page and are more than the value and the name of its field. It
gives back the page's own text, not the model's copy: the whole sentence of each piece and
the ones beside it, so that a "not" in front of it is not lost, and what the page says around
the value, where a reason against the answer would stand: the sentences beside it, the
headings it is under, the line that introduces its list or table, and the names of the
columns. Text that is left out of a sentence is marked with :data:`LEFT_OUT`. Whether the
words mean what the model says is asked in a second call (:mod:`athenaeum.privacy_decide`).

Layering: tier 0 (foundation). Never logs: all of this is text of a page.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

__all__ = ["LEFT_OUT", "Evidence", "evidence_for", "in_spaced_word"]

Place = tuple[int, int]

#: A reason has at most this many pieces, each at most this long.
_MAX_PIECES = 2
_PIECE_MAX_CHARS = 600
#: The words a reason must have besides values and field names. Two, as in "write to", say
#: nothing about a value. One is enough in the label of a value (:meth:`_Lines.labels`).
_MIN_WORDS = 3
#: Words that say what kind of value it is, not whose: no reason by themselves.
_KINDS = frozenset(
    "address addr cell cellphone contact contacts e email fax mail mob mobile no nr nos "
    "signal telegram whatsapp "
    "number numbers phone phones ph street t tel telephone "
    "adresse adressen anschrift fon handy kontakt mobil mobilnummer nummer rufnummer strasse "
    "telefon telefonnummer "
    "adresses courriel coordonn\u00e9es m\u00e9l num\u00e9ro portable rue "
    "t\u00e9l t\u00e9l\u00e9phone "
    "celular contacto correo direcci\u00f3n m\u00f3vil n\u00famero tel\u00e9fono "
    "cellulare contatto indirizzo numero telefono via "
    "contato endere\u00e7o morada telefone telem\u00f3vel "
    "adres mobiel nummers telefoon telefoonnummer".split()
)
#: How far a sentence is followed to each side.
_REACH = 400
#: Stands for the rest of a sentence that is longer.
LEFT_OUT = "..."
#: The most text around one value. One that stands in more places than fit here cannot be
#: checked, so it is not cleared.
_WHERE_MAX_CHARS = 3_000

#: Scripts whose words have spaces between them, as the names of their letters begin. Any
#: other script counts as one without.
_SPACED_SCRIPTS = (
    "LATIN ", "GREEK ", "CYRILLIC ", "ARMENIAN ", "GEORGIAN ", "HEBREW ", "ARABIC ",
    "DEVANAGARI ",
)  # fmt: skip

_PARAGRAPH = re.compile(r"\n[^\S\n]*\n\s*")
_ITEM = r"(?:[-*+]|\d+[.)])[^\S\n]"
#: Where a sentence, a list item, a table row or a heading ends. Not every full stop does:
#: see :func:`_is_short`.
_SENTENCE = re.compile(
    rf"\n(?=[^\S\n]*(?:{_ITEM}|[>|]|#{{1,6}}[^\S\n]))"
    r"|(?<=[.!?])[\"'\u201d\u2019)\]*_]*\s+"
    r"|(?<=[\u3002\uff01\uff1f])"
)
_ITEM_LINE = re.compile(rf"[^\S\n]*{_ITEM}")
_HEADING_LINE = re.compile(r" {0,3}(#{1,6})[^\S\n]+\S")
_UNDERLINE = re.compile(r" {0,3}(=+|-+)[^\S\n]*$")
_COLUMNS = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
#: What stands between a label and its value, and where a label can begin on a line.
_LABEL_ENDS = re.compile(r"(?:[:\uff1a=<(]|\s[-\u2013\u2014])[\s*_`\"\u201c<(]*$")
_LABEL_BEGINS = re.compile(r"[;,.!?\u2022\u00b7]\s+")
_IN_BRACKETS = re.compile(r"[\s*_`>]*\(([^()\n]*)\)")
_BOLD_LINE = re.compile(r"[^\S\n]*(\*\*|__)\S.*\1:?[^\S\n]*$")
#: A full stop after one of these, after a word of up to three letters or after a number is
#: not taken for the end of a sentence. Too much text is passed on then, never too little.
_LONGER_SHORT_FORMS = frozenset(
    {"prof", "dept", "capt", "sept", "assn", "approx", "attn", "messrs", "corp", "univ", "resp"}
)
#: What a reader of the page does not see: the address of a link, the page a wiki link leads
#: to when it has a text of its own, and the mark of a footnote.
_UNSEEN = re.compile(
    r"(?<=\])\([^()\s]*(?:\s+\"[^\"\n]*\")?\)|(?<=\[\[)[^\[\]|\n]*\||\[\^[^\]\s]+\]"
)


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


def _unseen(text: str) -> list[Place]:
    return [match.span() for match in _UNSEEN.finditer(text)]


def _outside(words: Iterable[_Word], places: Sequence[Place]) -> list[_Word]:
    """Those of *words* that no one of *places* has a part of."""
    return [w for w in words if not any(w.start < end and start < w.end for start, end in places)]


def _found(
    text: str,
    seen: Iterable[Place],
    piece: str,
    spans: Sequence[Place],
    taken: Sequence[Place],
) -> Place | None:
    """Where one of the parts *seen* has *piece*: the place nearest to *spans*. The piece may
    be copied with what a reader does not see (:data:`_UNSEEN`), or without it. Not inside one
    of *taken*, the flagged values: the word "bookings" is in ``bookings@...`` too."""
    copied = _words(piece)
    wanted = [word.text for word in copied]
    read = [word.text for word in _outside(copied, _unseen(piece))]
    unseen = _unseen(text)
    found: list[tuple[int, Place]] = []
    for part in seen:
        words = _words(text, *part)
        for there, given in ((words, wanted), (_outside(words, unseen), read)):
            for at in _runs(there, given):
                place = (there[at].start, there[at + len(given) - 1].end)
                if any(a <= place[0] and place[1] <= b for a, b in taken):
                    continue
                found.append((min(_distance(place, span) for span in spans), place))
    return min(found)[1] if found else None


def _telling(
    text: str, place: Place, taken: Iterable[Place], names: Iterable[str]
) -> list[_Word]:
    """The words of *place* that are left without those *taken* and without *names*."""
    words = _outside(_words(text, *place), [*taken, *_unseen(text)])
    for name in sorted((_words(n) for n in names), key=len, reverse=True):
        for at in reversed(list(_runs(words, [w.text for w in name]))):
            del words[at : at + len(name)]
    return words


def _is_short(text: str, at: int) -> bool:
    """Whether the full stop before *at* follows a short form, an initial or a number."""
    before = re.search(r"([^\W_]+)\.$", text[max(0, at - 20) : at])
    if before is None:
        return False
    word = before.group(1).casefold()
    return len(word) <= 3 or word.isdecimal() or word in _LONGER_SHORT_FORMS


def _sentences(text: str) -> list[list[Place]]:
    """The sentences of *text*, by paragraph. A table row is one."""
    out: list[list[Place]] = []
    at = 0
    for gap in [*_PARAGRAPH.finditer(text), None]:
        stop = len(text) if gap is None else gap.start()
        sentences: list[Place] = []
        begun = at
        for end in _SENTENCE.finditer(text, at, stop):
            line = text[text.rfind("\n", 0, end.start()) + 1 : end.start()]
            if "\n" not in end.group() and line.lstrip().startswith("|"):
                continue
            if _is_short(text, end.start()) and "\n" not in end.group():
                continue
            sentences.append((begun, end.start()))
            begun = end.end()
        sentences.append((begun, stop))
        out.append([(a, b) for a, b in sentences if a < b])
        at = stop if gap is None else gap.end()
    return out


def _cut(text: str, first: int, last: int, place: Place) -> str:
    """``text[first:last]`` in one line, no further than :data:`_REACH` from *place*. What is
    left out is left out between two words, and marked."""
    begin, end = max(first, place[0] - _REACH), min(last, place[1] + _REACH)
    if begin > first:
        space = re.search(r"\s", text[begin : place[0]])
        begin = place[0] if space is None else begin + space.end()
    if end < last:
        spaces = [m.start() for m in re.finditer(r"\s", text[place[1] : end])]
        end = place[1] + (spaces[-1] if spaces else 0)
    return " ".join(
        [
            *([LEFT_OUT] if begin > first else []),
            *text[begin:end].split(),
            *([LEFT_OUT] if end < last else []),
        ]
    )


def _around(text: str, sentences: Sequence[Sequence[Place]], place: Place) -> str:
    """The sentences *place* is in, with one more on each side in the same paragraph."""
    for paragraph in sentences:
        inside = [n for n, (a, b) in enumerate(paragraph) if a < place[1] and place[0] < b]
        if inside:
            first = paragraph[max(0, inside[0] - 1)][0]
            last = paragraph[min(len(paragraph) - 1, inside[-1] + 1)][1]
            return _cut(text, min(first, place[0]), max(last, place[1]), place)
    return _cut(text, *place, place)


def _touched(first: int, last: int, places: Iterable[Place]) -> bool:
    return any(a < last and first < b for a, b in places)


class _Lines:
    """The lines of a page, for what stands above a value and says what it is."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._places: list[Place] = []
        at = 0
        for line in text.split("\n"):
            self._places.append((at, at + len(line)))
            at += len(line) + 1
        self._lines = [text[a:b] for a, b in self._places]
        #: The first line of the code block or comment each line is in, or ``None``.
        self._code = self._code_blocks()

    def _code_blocks(self) -> list[int | None]:
        """Nothing in a code block or an HTML comment is a heading, a list or a table. A fence
        or a comment that is never closed is none: it would hide every heading under it."""
        code: list[int | None] = [None] * len(self._lines)
        number, in_list = 0, False
        while number < len(self._lines):
            line = self._lines[number]
            fence = _FENCE.match(line)
            if fence is not None:
                mark = re.compile(rf"\s*{fence.group(1)}{fence.group(1)[0]}*\s*$")
                end = next(
                    (n for n in range(number + 1, len(self._lines)) if mark.match(self._lines[n])),
                    None,
                )
                if end is not None:
                    code[number : end + 1] = [number] * (end + 1 - number)
                    number = end + 1
                    continue
            closed = self._end_of_comment(number)
            if closed is not None:
                code[number + 1 : closed + 1] = [number] * (closed - number)
                number = closed + 1
                continue
            if not self._blank(number):
                if self._indent(number) < 4:
                    in_list = _ITEM_LINE.match(line) is not None or (
                        in_list and (self._indent(number) > 0 or not self._blank(number - 1))
                    )
                elif not in_list and (
                    number == 0 or self._blank(number - 1) or code[number - 1] is not None
                ):
                    above = code[number - 1] if number else None
                    code[number] = number if above is None else above
            number += 1
        return code

    def _end_of_comment(self, number: int) -> int | None:
        """The last line of the HTML comment that begins on line *number* and goes on after
        it. One that begins inside a line ends with its paragraph, or is none."""
        line = self._lines[number]
        at = line.rfind("<!--")
        if at == -1 or "-->" in line[at:]:
            return None
        for n in range(number + 1, len(self._lines)):
            if "-->" in self._lines[n]:
                return n
            if self._blank(n) and line[:at].strip():
                return None
        return None

    def _level(self, number: int) -> int:
        """How deep a heading line *number* is; 0 for a line that is none."""
        if self._code[number] is not None:
            return 0
        heading = _HEADING_LINE.match(self._lines[number])
        if heading is not None:
            return len(heading.group(1))
        under = self._lines[number + 1] if number + 1 < len(self._lines) else ""
        line = self._lines[number]
        if _UNDERLINE.match(under) and line.strip() and "|" not in line and not self._item(number):
            return 1 if "=" in under else 2
        return 0

    def _item(self, number: int) -> bool:
        return self._code[number] is None and _ITEM_LINE.match(self._lines[number]) is not None

    def _blank(self, number: int) -> bool:
        return not self._lines[number].strip()

    def _indent(self, number: int) -> int:
        line = self._lines[number].expandtabs(4)
        return len(line) - len(line.lstrip())

    def _sentence(self, number: int) -> Place:
        """The end of the text on line *number*, from which its last sentences are taken."""
        first, last = self._places[number]
        return max(first, last - 1), last

    def _above(self, number: int) -> int | None:
        """The last line above *number* with something on it."""
        return next((n for n in range(number - 1, -1, -1) if not self._blank(n)), None)

    def _bare(self, number: int, taken: Sequence[Place]) -> bool:
        """Whether the paragraph of line *number* has only values in it, and no word."""
        last = number
        while last + 1 < len(self._lines) and not self._blank(last + 1):
            last += 1
        first = self._places[self._top_of_text(number)][0]
        return not _outside(_words(self._text, first, self._places[last][1]), taken)

    def over(self, place: Place, taken: Sequence[Place]) -> tuple[list[Place], list[Place]]:
        """Whole lines above *place* that say what is under them, and the ends of the texts
        that introduce it. *taken* are the places of all flagged values."""
        number = next(n for n, (_, end) in enumerate(self._places) if place[0] <= end)
        whole: list[Place] = []
        introducing: list[Place] = []
        depth = self._level(number) or 7
        for n in range(number - 1, -1, -1):
            level = self._level(n)
            if 0 < level < depth:
                whole.append(self._places[n])
                depth = level
        top = self._top_of_table(number)
        if top is not None:
            if top != number:
                whole.append(self._places[top])
        else:
            top, parents = self._top_of_list(number)
            whole.extend(self._places[n] for n in parents)
        listed = top != number or self._item(number)
        before = self._above(top)
        while before is not None:
            block = self._code[before]
            line = self._lines[before]
            if block is None and (self._level(before) or _UNDERLINE.match(line)):
                break
            if listed or self._introduces(line) or self._bare(number, taken):
                introducing.append(self._sentence(before))
            if block is None:
                break
            before = self._above(block)  # what introduces it can stand above a code block
        return sorted(whole), introducing

    @staticmethod
    def _introduces(line: str) -> bool:
        return line.rstrip(" *_").endswith((":", "\uff1a")) or _BOLD_LINE.match(line) is not None

    def _top_of_table(self, number: int) -> int | None:
        """The line with the names of the columns, when line *number* is in a table."""
        if self._code[number] is not None:
            return None
        first = number
        while first >= 0 and "|" in self._lines[first]:
            if first and _COLUMNS.match(self._lines[first]) and "|" in self._lines[first - 1]:
                return first - 1
            first -= 1
        return None

    def labels(self, span: Place, taken: Sequence[Place]) -> list[Place]:
        """Where the page puts a name to the value at *span*: before it on its own line, up to
        a colon, a dash or a bracket, or behind it in brackets; in a table, the other cells of
        its row and the header of its column. *taken* are the places of all flagged values."""
        number = next(n for n, (_, end) in enumerate(self._places) if span[0] <= end)
        first, last = self._places[number]
        found: list[Place] = []
        header = self._top_of_table(number)
        if header is not None:
            cells, above = self._cells(number), self._cells(header)
            own = next((n for n, (a, b) in enumerate(cells) if a <= span[0] < b), None)
            # A cell with another value, or behind one, belongs to that one.
            others = [n for n, (a, b) in enumerate(cells) if n != own and _touched(a, b, taken)]
            after = max((n for n in others if own is not None and n < own), default=-1)
            more = own is not None and any(n > own for n in others)
            until = own if more and own is not None else len(cells)
            found = [cell for n, cell in enumerate(cells) if after < n < until and n != own]
            if own is not None:
                found += above[own : own + 1] if header != number else []
                first, last = cells[own]
        start = span[0]
        for before in sorted((t for t in taken if first <= t[0] < start), reverse=True):
            if before[1] <= start and not _words(self._text, before[1], start):
                start = before[0]  # a second value under the same label
            elif before[1] <= start:
                first = max(first, before[1])
                its_own = _IN_BRACKETS.match(self._text, first, start)
                first = first if its_own is None else its_own.end()
                break
        ahead = self._text[first:start]
        if header is not None or _LABEL_ENDS.search(ahead):
            begin = max((m.end() for m in _LABEL_BEGINS.finditer(ahead)), default=0)
            found.append((first + begin, start))
        behind = _IN_BRACKETS.match(self._text, span[1], last)
        if behind is not None and not _touched(*behind.span(1), taken):
            found.append(behind.span(1))
        return found

    def _cells(self, number: int) -> list[Place]:
        """The cells of a table row."""
        first, last = self._places[number]
        line = self._text[first:last]
        begin = len(line) - len(line.lstrip())
        begin += line[begin : begin + 1] == "|"
        cells: list[Place] = []
        for bar in [*re.finditer(r"(?<!\\)\|", line), None]:
            stop = len(line) if bar is None else bar.start()
            if stop >= begin:
                cells.append((first + begin, first + stop))
                begin = stop + 1
        return cells

    def _top_of_list(self, number: int) -> tuple[int, list[int]]:
        """The first line of the list line *number* is in, and the items above it that it is
        under. The line itself, when it is in none."""
        parents: list[int] = []
        first = number
        while first > 0 and not self._item(first) and not self._blank(first - 1):
            if self._level(first - 1):
                break
            first -= 1  # up to the item this line goes on
        if not self._item(first):
            return self._top_of_text(number), parents
        depth = self._indent(first)
        for n in range(first - 1, -1, -1):
            if self._blank(n):
                continue
            if self._level(n):
                break
            if self._item(n):
                first = n
                if self._indent(n) < depth:
                    parents.append(n)
                    depth = self._indent(n)
            elif not self._indent(n) and not self._goes_on(n):
                break
        return first, parents

    def _goes_on(self, number: int) -> bool:
        """Whether a line without an indent goes on with a list item above it."""
        while number > 0 and not self._blank(number - 1):
            number -= 1
            if self._item(number):
                return True
            if self._level(number):
                return False
        return False

    def _top_of_text(self, number: int) -> int:
        block = self._code[number]
        if block is not None:
            return block
        while number > 0 and not self._blank(number - 1) and not self._level(number - 1):
            number -= 1
        return number

    def under_heading(self, place: Place) -> Place | None:
        """The start of the text under the heading *place* is in."""
        number = next(n for n, (_, end) in enumerate(self._places) if place[0] <= end)
        if not self._level(number):
            return None
        for n in range(number + 1, len(self._lines)):
            if not self._blank(n) and not _UNDERLINE.match(self._lines[n]):
                return None if self._level(n) else (self._places[n][0], self._places[n][0] + 1)
        return None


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
    letter case, with or without the address of a link. *taken*, the places of all flagged
    values and pointers, and *names*, those of the fields, do not count as words of a
    reason. It takes three words, or one in a label of the value. A value *in_field* is
    under nothing and has no label but the name of the field.
    """
    if not spans or not 0 < len(because) <= _MAX_PIECES:
        return None
    names, taken = list(names), list(taken)
    telling, labelled = 0, False
    reasons: dict[str, None] = {}
    sentences, lines = _sentences(text), _Lines(text)
    labels = [] if in_field else [part for span in spans for part in lines.labels(span, taken)]
    for piece in because:
        fits = len(piece) <= _PIECE_MAX_CHARS
        place = _found(text, seen, piece, spans, taken) if fits else None
        if place is None:
            return None
        words = _telling(text, place, taken, names)
        telling += len(words)
        labelled = labelled or any(
            word.text not in _KINDS
            and not word.text.isdecimal()
            and any(a <= word.start and word.end <= b for a, b in labels)
            for word in words
        )
        reasons[_around(text, sentences, place)] = None
    if telling < _MIN_WORDS and not labelled:
        return None
    where: dict[str, None] = {}
    for span in spans:
        if not in_field:
            whole, introducing = lines.over(span, taken)
            where |= {_cut(text, *line, (line[0], line[0])): None for line in whole}
            where |= {_around(text, sentences, end): None for end in introducing}
        where[_around(text, sentences, span)] = None
        if not in_field and (under := lines.under_heading(span)) is not None:
            where[_around(text, sentences, under)] = None
    if sum(map(len, where)) > _WHERE_MAX_CHARS:
        return None
    return Evidence(tuple(where), tuple(reasons))
