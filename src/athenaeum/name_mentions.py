# SPDX-License-Identifier: Apache-2.0
"""Whether one word of a note is part of a longer personal name (athenaeum#4511).

A person page titled with a first name alone must not take a note about somebody
else who has that first name. This module holds the one definition of "part of a
longer personal name", used by tier-1 matching, the person-hint consult and the
passage selection for long notes.

The word is part of a longer name when:

- it lies inside another person's longer name or alias that is already known,
  written in any case and across a line break; or
- a word on the same line, separated by spaces or a hyphen, reads as a name word:
  it is capitalised and is not in :data:`NOT_NAME_WORDS`. An initial (``J.``) and
  a particle before a capitalised word (``van der``) count too.

A word of the page's own names never makes a name longer.

The text often cannot tell. The choices made:

- A capitalised neighbour that is not listed is a name. This prefers a missed
  match over another person's fact on the page. The page then drops off the
  classifier's "already matched" list, so the classifier can name it where it reads
  that far; a skip past that point is counted by tier 1, a rough signal.
- Where case says nothing (all lower case, all capitals, scripts without case),
  only a known longer name counts. This prefers keeping the match.
- A line break ends a name, unless the longer name is a known one.
- Inside an address, URL or handle, another name part makes the word somebody
  else's. A plain ``alex@example.com`` counts, unless the note also uses the word in
  a longer name. Link text is not an address.
- Two indexed first names joined by a hyphen or ``X`` are two people.

None of this changes how long-note passages are chosen for a page whose name is a
full name.

The neighbouring words listed are mostly English.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Hashable, Iterable, Sequence
from typing import Any

#: Reasons a mention does not count, as they are logged. Neither quotes the note.
KNOWN_NAME = "inside another person's known name"
NAME_WORD = "beside another name word"

#: Capitalised words that are not read as part of a name on either side: function
#: words, adverbs, days, months and the nouns that head a section. ``will`` and
#: ``may`` are surnames too, but far more often are not one.
NOT_NAME_WORDS: frozenset[str] = frozenset(
    """
    a about action actions actually additionally after afternoon afterwards again
    against agenda ain all already also although always am an and any anyway apparently
    apr april are aren as asap at attendees aug august background basically bcc be
    because been before being between blockers but by can cc ceo cfo clearly cmo context
    coo could couldn cto currently dec december decision decisions definitely details
    did didn do does doesn don draft during each earlier eg else eod eta etc even
    evening ever every evp feb february feedback finally first follow-up followup for
    fri friday from further furthermore fyi goal goals great had hadn has hasn have
    haven he hence her here hey him his how however hr i ie if in indeed instead into is
    isn it item items its jan january jul july jun june just last later let log mar may
    maybe me meanwhile meeting might minutes mon monday month moreover morning must my
    never next night no noon nor not notes nov november now oct october of off often ok
    okay on only onto ooo or otherwise our out over owner owners per perhaps plan please
    plus pm po present probably project qa quarter re recap recently reminder result
    results review sat saturday second section sep sept september shall she should
    shouldn since so some sometimes soon sorry status still subject summary sun sunday
    sure svp task tasks tba tbd team than thanks that the their them then there
    therefore these they this those though through thu thur thurs thursday thus time
    title to today todo together tomorrow tonight topic topics toward towards tue tues
    tuesday under unless until up update updates upon us usually via vp vs was wasn we
    wed wednesday week weekend were weren wfh what when where whether which while who
    whose why will with without won would wouldn yeah year yes yesterday yet you your
    """.split()
)

#: Not part of a name only when it comes before one: greetings, titles, roles and
#: the words that commonly open a line of a note. After a name several of these are
#: surnames ("Dean", "March"), so there they are read as one.
_NOT_NAME_BEFORE: frozenset[str] = frozenset(
    """
    add added advisor agreed agrees ask asked asking asks assigned aunt best bonjour
    book booked boss both brief briefed bring brother brought bye call called calling
    calls captain caught chair chat chatted check checked cheers chef chief ciao client
    close closed coach cofounder colleague come coming confirm confirmed congrats
    congratulations contact contacted copied cousin customer dad dame date dean dear
    decide decided designer director discuss discussed doctor dr email emailed emails
    engineer father feels find follow followed following forward forwarded found founder
    friend gave get gets getting give goodbye got grandma grandpa hallo hello help
    helped hi hola include included including intern interviewed intro introduce
    introduced invite invited join joined joins judge keep kept know kudos lady lead
    left like loop looped lord made make manager march meet meets mention mentioned
    mentor message messaged met miss mom mother mr mrs ms mum mx need needs note noted
    nudge nudged nurse officer owes paged pair paired partner ping pinged pinging plans
    president prof professor read regards remember remind reminded replied reply report
    reported request requested rev reverend reviewed said salut saw say says schedule
    scheduled see seeing seen senator send sends sent share shared shipped sign signed
    sincerely sir sister sits someone spoke sync synced tagged take talk talked tell
    tells text texted thank thinks thought told took uncle updated visit visited wait
    waiting want wanted wants warned welcome welcomed wrote
    """.split()
)

#: Lower-case words that join a surname to a given name ("Alex van der Berg").
_PARTICLES = frozenset(
    "al ap bin bint da das de del della den der di dos du el ibn la las le los "
    "ten ter van von zu".split()
)

_LETTER = r"(?:[^\W\d_]|[\u0300-\u036f])"
_WORD = rf"{_LETTER}(?:{_LETTER}|['\u2019-](?={_LETTER}))*"
_SPACE = r"[^\S\r\n]+"
_NEXT_WORD = re.compile(rf"(?:{_SPACE}|-)({_WORD})")
_NEXT_INITIAL = re.compile(rf"{_SPACE}([^\W\d_a-z])\.(?![^\W\d_]{{2}})")
_MORE_INITIAL = re.compile(r"([^\W\d_a-z])\.")
_NEXT_PARTICLES = re.compile(
    rf"(?:{_SPACE}(?:{'|'.join(sorted(_PARTICLES))})(?![\w'\u2019]))+" rf"(?:{_SPACE}|-)({_WORD})"
)
_PREV_WORD = re.compile(rf"(?<![\w'\u2019])({_WORD})(?:{_SPACE}|-)\Z")
#: Two first names written as one pair: "Alex-Sam", "Alex X Sam".
_NEXT_PAIR = re.compile(rf"(?:-|{_SPACE}X{_SPACE})({_LETTER}+)(?![\w'\u2019-])")
_PREV_PAIR = re.compile(rf"(?<![\w'\u2019-])({_LETTER}+)(?:-|{_SPACE}X{_SPACE})\Z")
_PREV_PREFIX = re.compile(rf"(?<![\w'\u2019])({_LETTER}{{1,2}})['\u2019]\Z")
_PREV_INITIAL = re.compile(rf"(?<![\w.])([^\W\d_a-z])\.{_SPACE}?\Z")
_CONTRACTION = re.compile(r"(?:['\u2019](?:s|ll|m|d|ve|re|t))\Z", re.IGNORECASE)
_PREFIXED = re.compile(r"(?:d|l|al|el)['\u2019-](.)")
#: How far back a neighbouring word is looked for.
_BACK = 48
#: The characters, besides letters and digits, that join the parts of one address name.
_SEGMENT = re.compile(r"[\w.+-]")
#: The characters an address or URL is written in; brackets and quotes end it.
_ADDRESS_CHAR = re.compile(r"""[^\s\[\](){}<>,;"\u201c\u201d|`*]""")
_URL = re.compile(r"://|\Awww\.|\A(?:[\w-]+\.)+[^\W\d_]{2,}/")
#: What may stand between the parts of a known name: markdown emphasis, a dash,
#: a nickname in parentheses or quotes.
_NAME_GAP = (
    # Not across a new "* " bullet: that is the next item of a list.
    r"""(?:(?!\n[^\S\n]*\*[^\S\n])"""
    r"""(?:[\s*_\u2013]|\([^()\n]{1,30}\)|"[^"\n]{1,30}"|\u201c[^\u201d\n]{1,30}\u201d))+"""
)
#: An ending that makes a token a file name.
_EXTENSION = re.compile(
    r"\.(?:md|markdown|txt|rst|pdf|docx?|xlsx?|pptx?|csv|json|ya?ml|html?|png|jpe?g|gif|zip|eml|py)\Z",
    re.IGNORECASE,
)


def _words(name: str) -> list[str]:
    return [w.casefold() for w in re.findall(_WORD, name)]


def _reads_as_name(word: str, mention: str, *, before: bool = False) -> bool:
    """Whether the neighbour *word* of *mention* reads as a name word."""
    prefixed = _PREFIXED.match(word)
    if not (word[0].isupper() or (prefixed and prefixed[1].isupper())):
        return False
    # All capitals next to all capitals: case says nothing.
    if mention.isupper() and word.isupper():
        return False
    bare = _CONTRACTION.sub("", word).casefold()
    return bare not in NOT_NAME_WORDS and not (before and bare in _NOT_NAME_BEFORE)


class _Run:
    """What one run of characters says, worked out once for all the mentions in it.

    Mentions come in order, so one long unbroken run that repeats the name is
    walked and read once, not once a mention.
    """

    def __init__(self, content: str, chars: re.Pattern[str], read: Callable[[str], bool]):
        self._content, self._chars, self._read = content, chars, read
        self._first, self._last, self._said = 0, -1, False

    def __call__(self, start: int, end: int) -> bool:
        if not (self._first <= start and end <= self._last):
            first, last = start, end
            while first and self._chars.match(self._content[first - 1]):
                first -= 1
            while last < len(self._content) and self._chars.match(self._content[last]):
                last += 1
            self._first, self._last = first, last
            self._said = self._read(self._content[first:last])
        return self._said


def _is_address(token: str) -> bool:
    token = token.strip("'.:!?")
    return "@" in token or _URL.search(token) is not None


def _is_address_or_path(token: str) -> bool:
    token = token.strip("'.:!?")
    return "/" in token or _EXTENSION.search(token) is not None or _is_address(token)


class _Addresses:
    """The addresses, handles, URLs and file paths the mentions of a note are in."""

    def __init__(self, content: str, own: frozenset[str]):
        # A segment is read hyphen by hyphen, so "jean-paul" is its two parts too.
        own = own.union(*(w.split("-") for w in own))

        def names_more(segment: str) -> bool:
            parts = _EXTENSION.sub("", segment.rstrip("."))
            return any(w not in own for w in _words(re.sub(r"[._+-]", " ", parts)))

        #: Whether the mention is part of an address, handle or URL itself.
        self.plain = _Run(content, _ADDRESS_CHAR, _is_address)
        self._any = _Run(content, _ADDRESS_CHAR, _is_address_or_path)
        self._more = _Run(content, _SEGMENT, names_more)

    def longer(self, start: int, end: int) -> bool:
        """Whether the mention is inside an address, URL or path naming more than it.

        ``alex.other@example.com``, ``example.com/in/alex-other`` and
        ``wiki/alex-other.md`` name someone else. A plain ``alex@example.com``
        does not say whose it is, and counts as the word on its own does.
        """
        return self._any(start, end) and self._more(start, end)


def _other(
    word: str, mention: str, own: frozenset[str], *, before: bool = False
) -> bool:
    """Whether the neighbour *word* is another name word."""
    bare = _CONTRACTION.sub("", word).casefold()
    return bare not in own and _reads_as_name(word, mention, before=before)


def _one_name(joined: str, firsts: frozenset[str]) -> bool:
    """Whether a hyphenated form is itself an indexed first name."""
    return "-" in joined and joined in firsts


def _after(
    content: str, start: int, end: int, own: frozenset[str], firsts: frozenset[str]
) -> bool | None:
    """What follows says: a longer name, the page's own, or nothing (``None``)."""
    mention = content[start:end]
    initials = own - {mention.casefold()}
    initial = _NEXT_INITIAL.match(content, end)
    if initial and initial[1].isupper():
        # Past any further initials: the page's own surname makes it this page.
        after = initial.end()
        while more := _NEXT_INITIAL.match(content, after) or _MORE_INITIAL.match(content, after):
            after = more.end()
        surname = _NEXT_WORD.match(content, after)
        if surname and _CONTRACTION.sub("", surname[1]).casefold() in initials:
            return False
        return not any(w.startswith(initial[1].casefold()) for w in initials)
    pair = _NEXT_PAIR.match(content, end)
    # "Alex-Marie" is one first name where the index has it, not a pair.
    joined = content[start : pair.end()].casefold() if pair else ""
    if pair and pair[1].casefold() in firsts and not _one_name(joined, firsts):
        third = _NEXT_WORD.match(content, pair.end())
        if not (third and _other(third[1], mention, own)):
            return None
    following = _NEXT_WORD.match(content, end)
    if following and following[1] in _PARTICLES:
        following = _NEXT_PARTICLES.match(content, end)
    if following and _other(following[1], mention, own):
        return True
    return None


def beside_name_word(
    content: str,
    start: int,
    end: int,
    own: frozenset[str] = frozenset(),
    firsts: frozenset[str] = frozenset(),
    addresses: _Addresses | None = None,
) -> bool:
    """Whether ``content[start:end]`` has a neighbour that makes it a longer name.

    *own* holds the case-folded words of the page's own names, *firsts* the first
    names of indexed people.
    """
    mention = content[start:end]
    if (addresses or _Addresses(content, own)).longer(start, end):
        return True
    decided = _after(content, start, end, own, firsts)
    if decided is not None:
        return decided

    before = content[max(0, start - _BACK) : start]
    prefix = _PREV_PREFIX.search(before)
    if prefix:
        return prefix[1][0].isupper()
    initials = own - {mention.casefold()}
    initial = _PREV_INITIAL.search(before)
    if initial and initial[1].isupper():
        return not any(w.startswith(initial[1].casefold()) for w in initials)
    pair = _PREV_PAIR.search(before)
    joined = content[start - len(before) + pair.start() : end].casefold() if pair else ""
    if pair and pair[1].casefold() in firsts and not _one_name(joined, firsts):
        third = _PREV_WORD.search(before[: pair.start()])
        if not (third and _other(third[1], mention, own, before=True)):
            return False
    preceding = _PREV_WORD.search(before)
    if preceding is None:
        return False
    word = preceding[1]
    # "Acme's Alex" is Alex, and so is "QA Alex".
    if _CONTRACTION.search(word) or (word.isupper() and 1 < len(word) <= 4):
        return False
    return _other(word, mention, own, before=True)


def own_mentions(
    content: str,
    spans: list[tuple[int, int]],
    own: frozenset[str],
    known: Sequence[tuple[int, int]] = (),
    firsts: frozenset[str] = frozenset(),
) -> tuple[list[tuple[int, int]], list[str]]:
    """``(spans of *spans* that are the word on its own, reasons the rest are not)``.

    *known* holds the spans of other people's longer names. A plain address or
    handle does not say whose it is: once the note has used the word in a longer
    name, it is not counted either.
    """
    kept: list[tuple[int, int]] = []
    reasons: set[str] = set()
    addresses = _Addresses(content, own)
    for start, end in spans:
        if any(a <= start and end <= b for a, b in known):
            reasons.add(KNOWN_NAME)
        elif beside_name_word(content, start, end, own, firsts, addresses):
            reasons.add(NAME_WORD)
        else:
            kept.append((start, end))
    if reasons:
        kept = [span for span in kept if not addresses.plain(*span)]
    return kept, sorted(reasons)


#: The most words added to a mention on either side, and the most longer names given.
_EXTRA_WORDS = 2
_LONGER_NAMES = 8
_LONGEST_NAME = 80


def _name_words(written: str, parts: list[str], word: str) -> str:
    """The words of the known name *parts* as *written* has them, in the order it does.

    At most :data:`_EXTRA_WORDS` on each side of *word* are kept. Nothing else of
    *written* is taken: what stands between the parts of a name is
    free text of the note, and the name is said outside the note.
    """
    found = [re.search(re.escape(part), written, re.IGNORECASE) for part in parts]
    names = [m[0] for m in sorted(filter(None, found), key=lambda m: m.start())]
    wanted = word.casefold()
    at = next((i for i, name in enumerate(names) if wanted in name.casefold()), 0)
    return " ".join(names[max(0, at - _EXTRA_WORDS) : at + _EXTRA_WORDS + 1])


def _longer_name(content: str, start: int, end: int, own: frozenset[str]) -> str:
    """``content[start:end]`` with the name words around it, ``""`` when there are none."""
    mention = content[start:end]
    first, last = start, end
    for _ in range(_EXTRA_WORDS):
        initial = _NEXT_INITIAL.match(content, last)
        if initial and initial[1].isupper():
            last = initial.end()
            continue
        following = _NEXT_WORD.match(content, last)
        if following and following[1] in _PARTICLES:
            following = _NEXT_PARTICLES.match(content, last)
        if not (following and _other(following[1], mention, own)):
            break
        last = following.end()
    for _ in range(_EXTRA_WORDS):
        before = content[max(0, first - _BACK) : first]
        preceding = _PREV_INITIAL.search(before) or _PREV_WORD.search(before)
        if preceding is None:
            break
        word = preceding[1]
        # "Acme's Alex" is Alex, and so is "QA Alex".
        if _CONTRACTION.search(word) or (word.isupper() and 1 < len(word) <= 4):
            break
        if not _other(word, mention, own, before=True):
            break
        first -= len(before) - preceding.start()
    if (first, last) == (start, end):
        return ""
    return _CONTRACTION.sub("", " ".join(content[first:last].split()))


def _known_pattern(parts: list[str]) -> str:
    """A known name as a note may write it, "Longname, Alex" included."""
    escaped = [re.escape(p) for p in parts]
    pattern = r"\b" + _NAME_GAP.join(escaped) + r"\b"
    if len(escaped) == 2:
        # Reversed, but not where a comma on either side makes it a list.
        pattern += rf"|(?<!, )\b{escaped[1]},[^\S\n]*[*_]*{escaped[0]}\b(?![^\S\n]*,)"
    return pattern


class _AnyName(frozenset):
    """Every word, for a caller that has no index of first names."""

    def __contains__(self, word: object) -> bool:
        # Partner words have no hyphen; a joined pair is never taken as one name.
        return "-" not in str(word)


#: ``firsts`` for passage choice: a pair ("Alex-Sam") keeps its passage.
ANY_NAME: frozenset[str] = _AnyName()


class PersonNames:
    """The names person pages answer to, for telling one word from a longer name.

    *entries* is ``(name or alias, page)`` of every indexed person key; *page* is
    any hashable identity of the page.
    """

    def __init__(self, entries: Iterable[tuple[str, Hashable]]) -> None:
        # Built once per note from every person name, so only split, not parsed.
        self._names: dict[Hashable, list[str]] = {}
        self._longer: dict[str, list[tuple[str, Hashable]]] = {}
        firsts: set[str] = set()
        for name, page in entries:
            firsts.update(name.casefold().split()[:1])
            self._names.setdefault(page, []).append(name)
            words = name.casefold().replace("-", " ").split()
            if len(words) > 1:
                # A hyphenated first name is looked up whole and in its parts.
                for word in {*words, *name.casefold().split()}:
                    self._longer.setdefault(word, []).append((name, page))
        self._firsts = frozenset(firsts)

    def standalone(self, content: str, word: str, page: Hashable) -> tuple[int, int, list[str]]:
        """``(mentions, mentions of the word on its own, reasons the rest were not)``."""
        spans = [
            m.span() for m in re.finditer(r"\b" + re.escape(word) + r"\b", content, re.IGNORECASE)
        ]
        if not spans:
            return 0, 0, []
        own, known = self._own_and_known(content, word, page)
        stands = [(a, b) for a, b, _parts in known]
        kept, reasons = own_mentions(content, spans, own, stands, self._firsts)
        return len(spans), len(kept), reasons

    def others(self, content: str, word: str, page: Hashable) -> list[str]:
        """The longer names of other people that *word* stands in, as *content* writes them.

        Known names, and runs of name words around a mention. An address, path or
        handle gives none.
        """
        own, known = self._own_and_known(content, word, page)
        addresses = _Addresses(content, own)
        found: dict[str, str] = {}
        for match in re.finditer(r"\b" + re.escape(word) + r"\b", content, re.IGNORECASE):
            start, end = match.span()
            around = next((k for k in known if k[0] <= start and end <= k[1]), None)
            if addresses.plain(start, end) or addresses.longer(start, end):
                continue
            if around is not None:
                name = _name_words(content[around[0] : around[1]], around[2], word)
            elif beside_name_word(content, start, end, own, self._firsts, addresses):
                name = _longer_name(content, start, end, own)
            else:
                continue
            if name and len(name) <= _LONGEST_NAME and len(found) < _LONGER_NAMES:
                found.setdefault(name.casefold(), name)
        return list(found.values())

    def _own_and_known(
        self, content: str, word: str, page: Hashable
    ) -> tuple[frozenset[str], list[tuple[int, int, list[str]]]]:
        """The words of *page*'s names, and where other people's known names stand."""
        own = frozenset(w for n in (word, *self._names.get(page, ())) for w in _words(n))
        known: list[tuple[int, int, list[str]]] = []
        lowered = content.lower()
        for name, other in self._longer.get(word.casefold(), ()):
            parts = name.split()
            if other == page or name.casefold() == word.casefold():
                continue
            if any(part.lower() not in lowered for part in parts):
                continue
            found = re.finditer(_known_pattern(parts), content, re.IGNORECASE)
            known += [(*m.span(), parts) for m in found]
        return own, known


def quoted(names: Sequence[str]) -> str:
    """*names* as they are said outside a note: each in quotation marks."""
    return ", ".join('"{}"'.format(name.replace('"', "")) for name in names)


class Namesakes:
    """For each person page, the others its one-word names could be taken for.

    What a merge and the classifier are told comes from here, so both are told the same.
    *index* is the entity index, of which the person pages are read, and *registry* the
    person registry, which may hold pages the index does not. Both are read once, when
    first asked.
    """

    def __init__(self, content: str, index: Any, registry: Any = None) -> None:
        self._content, self._index, self._registry = content, index, registry
        self._people: list[tuple[str, str, Hashable]] | None = None
        self._names: PersonNames | None = None

    def _read(self) -> list[tuple[str, str, Hashable]]:
        """``(name or alias, uid, page)``, a page being its uid, or its path without one.

        The names of a folded page are names of the page it was folded into.
        """
        entries = [
            (key, self._live(entry[0]), self._live(entry[0]) or entry[1])
            for key, entry in self._index.items()
            if getattr(entry, "type", None) == "person"
        ]
        if self._registry is not None:
            entries += [
                (k, self._live(e.uid), self._live(e.uid) or e.path)
                for k, e in self._registry.items()
            ]
        return list(dict.fromkeys(entries))

    def _live(self, uid: str) -> str:
        """*uid*, or that of the page it was folded into."""
        ask = getattr(self._index, "uid_for_update", None)
        return ask(uid) if uid and ask is not None else uid

    def of(self, uid: str) -> tuple[str, ...]:
        """The longer names in the note that have a one-word name or alias of page *uid*."""
        if self._people is None:
            self._people = self._read()
        uid = self._live(uid)
        single = [(k, page) for k, u, page in self._people if u == uid and len(k.split()) == 1]
        if not single:
            return ()
        if self._names is None:
            self._names = PersonNames((key, page) for key, _uid, page in self._people)
        found = {
            name.casefold(): name
            for key, page in single
            for name in self._names.others(self._content, key, page)
        }
        return tuple(found.values())
