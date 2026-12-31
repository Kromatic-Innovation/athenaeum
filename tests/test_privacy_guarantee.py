# SPDX-License-Identifier: Apache-2.0
"""What settling a page promises, on random texts and rules (athenaeum#3999).

Every case joins values, pointers, look-alikes and plain words, sets up random rules, and
sends the text through the step both transports use. :class:`Expected` then says, one
character at a time, what must have left the page and what must still be there: it is
written from the promise and not from the code, and it knows positions, so it needs no list
of tricky cases.

A failure prints the seed and the text. ``PRIVACY_GUARANTEE_CASES`` and
``PRIVACY_GUARANTEE_SEED`` run more cases, or one again.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import logging
import os
import random
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import pii_attribution, sensitivity, tiers
from athenaeum.models import parse_frontmatter
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.privacy_decide import deciding
from athenaeum.privacy_rules import CLEAR, MATCH, UNSURE, active_rules, detect
from athenaeum.storage import Clear, append_clears, local, rule_revision
from athenaeum.storage.facade import StorageFacade
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import POINTER_RE, discard_marker, pointer_text
from tests.conftest import _forget_described_stores
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    flagged,
    message,
    opened,
    page,
    seed,
)

CASES = int(os.environ.get("PRIVACY_GUARANTEE_CASES", "200"))
SEED = int(os.environ.get("PRIVACY_GUARANTEE_SEED", "0"))
PAGE_NAME = "Ada Quill"

DETECTORS = {
    "earns": r"\S+ earns \w+",
    "salary": r"Salary: [^\n]*",
    "hall": r"(?i)maple hall",
    "id-number": r"\d{3}-\d{2}-\d{4}",
    "state-and-next": r"IL \d{5}\W+\S+",
    "illness": r"\bgripe\b",
    "code": r"(?<=code )\d+",
    "hall-noted": r"(?<=note )Maple Hall \w+|(?<=ref )MAPLE HALL",
    "illness-in-asia": r"(?<=病:)流感|(?<=โรค:)ไข้หวัด",
}
#: The rules a case may have, with the detector of each.
RULES = {
    "client": "email", "pay": "salary", "earner": "earns", "halls": "hall", "ids": "id-number",
    "tails": "state-and-next", "places": "street-address", "ill": "illness", "codes": "code",
    "ring": "phone", "asia": "illness-in-asia",
    "noted": "hall-noted",
}  # fmt: skip
CONTACT = {"email": "emails", "phone": "phones"}

EMAILS = [
    "ada@home.example.com",
    "Ada@Home.example.com",
    "jo.ada@home.example.com",
    "x@yy.test",
    "x@yy.testing.example",
    "5550100177@home.example.com",
]
PHONES = [
    "555-010-0177",
    "555-010-01774",
    "5550100177",
    "+1 (555) 010-0177",
    "(555) 010-0177",
    "555.010.0177",
    "1-555-010-0177",
    "(555-010-0177)",
    "+33 1 99 00 01 77",
    "(555) 010-0177 12 Harbour Road",
]
STREETS = [
    "48 Maple Street, Springfield, IL 62704",
    "48 Maple Street",
    "1200 Birch Lane, Springfield, IL 62704",
    "1200 Birch Lane",
    "12 Harbour  Road",
    "12 Harbour Road",
]
#: Words and numbers that hold a flagged value and are not one.
LONGER = [
    "gripefruit", "ungripe", "_gripe_", "gripe-like", "212 Harbour Roadway", "7215", "17215",
    "1,7215", "7215.50", "7215, 7215", "v7215", "7215²", "Maple Hallway",
]  # fmt: skip
WORDS = [
    "Ring", "ask", "first", "Salary: 90k, ask", "earns 90k", "Maple Hall", "MAPLE HALL",
    "123-45-6789", "and", "the 1989 Garden Square meeting", "ref", "IL 62704", "note 7",
    "gripe", "a gripe", "code 7215", "GRIPE", "Gripe", "maple hall", "ref MAPLE HALL",
    "note Maple Hall bob. ref MAPLE HALL. See Maple Hall bob@x.test",
]  # fmt: skip
#: Text in languages that put no spaces between words.
UNSPACED = [
    "病:流感", "他的流感好了", "โรค:ไข้หวัด", "เขาเป็นไข้หวัดแล้ว", "患gripe症", "彼の7215番",
    "住12 Harbour Road吗",
]  # fmt: skip
SEPARATORS = [" ", " ", " ", "", ", ", "\n", " - ", ". ", "/", " ("]


@pytest.fixture(scope="module", autouse=True)
def _detectors() -> Iterator[None]:
    class Pattern:
        def __init__(self, name: str, pattern: str) -> None:
            self.name = name
            self._pattern = re.compile(pattern)

        def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
            return [
                sensitivity.SensitivityMatch(recognizer=self.name, value=m.group(0), span=m.span())
                for m in self._pattern.finditer(text)
            ]

    before = sensitivity._REGISTERED_RECOGNIZERS
    sensitivity._REGISTERED_RECOGNIZERS = dict(before)
    for name, pattern in DETECTORS.items():
        sensitivity.register_recognizer(Pattern(name, pattern))
    # Two costs that say nothing about the promise: whether attribution may enforce (it
    # may not, by default) is worked out again for every page, and the audit rows.
    enforced, audit = pii_attribution.attribution_enforced_classes, StorageFacade._audit_row
    pii_attribution.attribution_enforced_classes = lambda *args, **kwargs: frozenset()
    StorageFacade._audit_row = lambda *args, **kwargs: None  # type: ignore[method-assign]
    yield
    pii_attribution.attribution_enforced_classes = enforced
    StorageFacade._audit_row = audit  # type: ignore[method-assign]
    sensitivity._REGISTERED_RECOGNIZERS = before


# -- the cases -----------------------------------------------------------------------------


@dataclass
class Case:
    seed: int
    text: str
    page_type: str | None
    config: dict[str, Any]
    allowed: list[str]

    def decision(self, value: str, rule: str) -> str:
        """What the scripted model says of *value*: the same answer whenever it is asked. A
        "clear" is also what the owner said of it before (:attr:`Expected.let`)."""
        key = f"{self.seed}|{value.strip().lower()}|{rule}"
        return [MATCH, CLEAR, CLEAR, UNSURE][hashlib.sha256(key.encode()).digest()[0] % 4]


def _pointer(rng: random.Random) -> str:
    ident = f"{rng.getrandbits(128):032x}"
    name = rng.choice(["contact-details", "pii", "gone-rule", "123-45-6789", "555-010-0177"])
    real = pointer_text(name, ident)
    return rng.choice(
        [
            real,
            real,
            discard_marker(name),
            real.replace("value withheld", rng.choice([*EMAILS, *PHONES, *STREETS])),
            real[:-1],
        ]
    )


def _settings(rng: random.Random, page_type: str | None) -> dict[str, Any]:
    """Random rules, and for each field where it goes: a place, nowhere, or no setting.

    A setting names every page type, this page's or another's. Where two of them would
    place one field for every page type apart, a store refuses them, so none are made.
    """
    mapped = rng.random() < 0.5
    placed: dict[tuple[str, bool], list[str]] = {}
    types = ["*", page_type or "person", rng.choice(["person", "company", "project"])]

    def route(field: str, *, for_all: str) -> None:
        """*for_all*: what is said of the field for every page type: vault, nowhere, either."""
        for scope in dict.fromkeys(types):
            chance = {"vault": 0.0, "nowhere": 1.0}.get(for_all, 0.3) if scope == "*" else 0.2
            if rng.random() < chance:
                nowhere = for_all == "nowhere" if scope == "*" else rng.random() < 0.6
                placed.setdefault((scope, nowhere), []).append(field)

    for name in ("emails", "phones"):
        route(name, for_all="vault" if mapped else "either")
    rules = []
    whole = []
    for name in rng.sample(sorted(RULES), rng.randint(0, 4)):
        to: dict[str, str] = {"field": f"{name}_notes"}
        kind = rng.choice(["in", "in", "in", "routed", "page-type"])
        if kind == "in":
            to["in"] = "vault"
            route(to["field"], for_all="vault")
        elif kind == "routed":
            route(to["field"], for_all=rng.choice(["nowhere", "nowhere", "kept"]))
            if to["field"] not in [f for (scope, _), fs in placed.items() for f in fs
                                   if scope == "*"]:  # fmt: skip
                placed.setdefault(("*", False), []).append(to["field"])
        else:
            to = {"page_type": f"kind-{name}"}
            whole.append({"page_type": f"kind-{name}", "to": rng.choice([[], ["vault"]])})
        rules.append(
            {
                "name": name,
                "description": f"What {name} is.",
                "detectors": [RULES[name]],
                "to": to,
            }
        )
    routes = [
        {"page_type": scope, "fields": fields, "to": [] if nowhere else ["vault"]}
        for (scope, nowhere), fields in placed.items()
    ]
    storage = {"history": "none", "adapters": MAPPED["storage"]["adapters"]}
    if mapped:
        storage["mapping"] = {"pii": "vault"}
    config: dict[str, Any] = {"storage": {**storage, "routes": [*routes, *whole]}}
    if rules:
        config["privacy"] = {"rules": rules}
    return config


def make_case(number: int) -> Case:
    rng = random.Random(number)
    pool = [
        lambda: rng.choice(EMAILS),
        lambda: rng.choice(PHONES),
        lambda: rng.choice(STREETS),
        lambda: rng.choice(WORDS),
        lambda: rng.choice(LONGER),
        lambda: rng.choice(UNSPACED),
        lambda: _pointer(rng),
    ]
    parts = [rng.choice(pool)()]
    for _ in range(rng.randint(1, 7)):
        parts += [rng.choice(SEPARATORS), rng.choice(pool)()]
    page_type = rng.choice(["person", "person", "company", "project", None])
    config = _settings(rng, page_type)
    values = [*EMAILS, *PHONES, *STREETS]
    allowed = rng.sample(values, rng.choice([0, 0, 1, 2]))
    return Case(number, "".join(parts), page_type, config, allowed)


# -- what must happen ------------------------------------------------------------------------


@dataclass
class Span:
    start: int
    end: int
    rule: str | None
    detector: str
    dropped: bool = False

    @property
    def contact(self) -> bool:
        return self.detector in CONTACT


def _norm(value: str) -> str:
    return value.strip().lower()


def _everywhere(text: str, part: str) -> Iterator[tuple[int, int]]:
    for at in range(len(text)):
        if text.startswith(part, at):
            yield at, at + len(part)


@dataclass
class Expected:
    """The promise, for one case. ``gone[i]``: the character *i* must leave the page."""

    case: Case
    rules: tuple[Any, ...]
    spans: list[Span] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.text = text = self.case.text
        self.dropped = [False] * len(text)
        self.gone = [False] * len(text)
        #: Intervals that leave the page, with what stands there for an entitled reader.
        self.leaving: list[tuple[int, int, str | None]] = []
        #: Words and numbers; ``1,250.50`` is one number. Chinese, Japanese and Thai text
        #: does not show where a word ends, so it has none.
        self.words = [
            m.span() for m in re.finditer(r"[A-Za-z0-9]+(?:(?<=\d)[.,](?=\d)[A-Za-z0-9]+)*", text)
        ]
        self.kept_pointers, self.other_pointers = self._pointers()
        self.spans = self._detected()
        self._drop()
        self._settle()

    def _pointers(self) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        known = {r.name for r in self.rules} | {"pii"}
        shapes = re.compile(r"\[sensitive:([\w-]+)(?::([0-9a-f]{32}))? [^\[\]]*\]")
        kept, other = [], []
        for m in shapes.finditer(self.text):
            name, ident = m.groups()
            exact = pointer_text(name, ident) if ident else discard_marker(name)
            if m.group(0) == exact:
                (kept if name in known else other).append(m.span())
        return kept, other

    def _detected(self) -> list[Span]:
        found = [
            Span(*hit.span, hit.rule, hit.detector)
            for hit in detect(self.rules, self.text)
            if hit.span is not None
        ]
        for name in CONTACT:
            recognizer = sensitivity.available_recognizers(None)[name]
            for match in recognizer.detect(text=self.text, frontmatter=None):
                if not any((s.start, s.end) == match.span and s.detector == name for s in found):
                    found.append(Span(*match.span, None, name))
        out = []
        for span in found:
            if any(a <= span.start and span.end <= b for a, b in self.kept_pointers):
                continue
            if not span.contact:
                for a, b in sorted([*self.kept_pointers, *self.other_pointers]):
                    if a < span.end and span.start < b:
                        span.start, span.end = min(a, span.start), max(b, span.end)
            out.append(span)
        # A number inside an address (and the like) is a part of the longer one.
        return [s for s in out if not (s.contact and self._inside_a_longer(s.start, s.end, out))]

    @staticmethod
    def _inside_a_longer(start: int, end: int, spans: list[Span]) -> bool:
        return any(
            o.contact and o.start <= start and end <= o.end and o.end - o.start > end - start
            for o in spans
        )

    def _belongs_elsewhere(self, start: int, end: int, span: Span) -> bool:
        """Whether a place where *span*'s text stands is a part of something else.

        An address or number is private wherever it stands, so only a longer one counts.
        Any other text is the value only where it stands as words of its own.
        """
        if any(a <= start and end <= b for a, b in self.kept_pointers):
            return True
        if span.contact:
            return self._inside_a_longer(start, end, self.spans)
        # Another value beside it, which may leave, does not make a longer word.
        beside = {edge for s in self.spans for edge in (s.start, s.end)} | self.contact_edges
        if any(a < e < b for a, b in self.words for e in {start, end} - beside):
            return True
        return any(
            o.detector == span.detector and o.start <= start and end <= o.end
            and o.end - o.start > end - start
            for o in self.spans
        )  # fmt: skip

    @functools.cached_property
    def contact_edges(self) -> set[int]:
        contacts = (s for s in self.spans if s.contact)
        return {edge for s in contacts for place in self._places(s) for edge in place}

    def _places(self, span: Span) -> list[tuple[int, int]]:
        own = self.text[span.start : span.end]
        places = {(span.start, span.end)}
        for start, end in _everywhere(self.text, own):
            if not self._belongs_elsewhere(start, end, span):
                places.add((start, end))
        return sorted(places)

    def _stored_nowhere(self, span: Span) -> bool:
        """Whether the rule that flagged *span* sends its field nowhere for this page.

        What is said of the page's own type comes before what is said of every type.
        """
        rule = next((r for r in self.rules if r.name == span.rule), None)
        if rule is None or rule.shipped:
            wanted = [(self.case.page_type, CONTACT.get(span.detector)),
                      ("*", CONTACT.get(span.detector))]  # fmt: skip
        elif rule.page_type:
            wanted = [(rule.page_type, None)]
        else:
            wanted = [(self.case.page_type, rule.field), ("*", rule.field)]
        for scope, name in wanted:
            for r in self.case.config["storage"]["routes"]:
                if r["page_type"] == scope and (
                    name in r["fields"] if "fields" in r else name is None and scope is not None
                ):
                    return not r["to"]
        return False

    def place_of(self, kind: str) -> str:
        """Where a card of the shipped rule is: a place named for the field on every page
        type, else where the store keeps its contact details, else the built-in one."""
        storage = self.case.config["storage"]
        named = any(
            r["page_type"] == "*" and kind in r["fields"] and r["to"]
            for r in storage["routes"]
            if "fields" in r
        )
        return "vault" if named or "mapping" in storage else "excluded"

    def _drop(self) -> None:
        values = {
            _norm(self.text[s.start : s.end]) for s in self.spans if self._stored_nowhere(s)
        }
        for span in self.spans:
            if _norm(self.text[span.start : span.end]) in values:
                span.dropped = True
                for start, end in self._places(span):
                    self.leaving.append((start, end, ""))
                    for i in range(start, end):
                        # What a pointer leads to was kept by a decision of its own.
                        if not any(a <= i < b for a, b in self.kept_pointers):
                            self.dropped[i] = self.gone[i] = True

    def untouched(self) -> list[str]:
        """The words that stay whatever anybody decides, in order.

        No detector flags any part of them, none is a word of a value flagged elsewhere, and
        no address or number stands in them. A word that a flagged value ends in is two.
        Worked out from words, not from the places above.
        """
        flagged = [(s.start, s.end) for s in self.spans] + self.other_pointers
        contacts = {self.text[s.start : s.end] for s in self.spans if s.contact}
        flagged += [place for value in contacts for place in _everywhere(self.text, value)]
        edges = {edge for place in flagged for edge in place}
        words = [
            piece
            for a, b in self.words
            for piece in itertools.pairwise(sorted({a, b} | {e for e in edges if a < e < b}))
        ]
        private = {
            self.text[a:b]
            for a, b in words
            if any(a < end and start < b for start, end in flagged)
        }
        return [
            word
            for a, b in words
            if (word := self.text[a:b]) not in private
            and not any(a < end and start < b for start, end in flagged)
        ]

    def rest(self, start: int, end: int) -> str:
        """The text of a span without the values that are stored nowhere."""
        return "".join(self.text[i] for i in range(start, end) if not self.dropped[i])

    def _says(self, span: Span) -> str:
        value = self.rest(span.start, span.end)
        if span.rule is None or (span.contact and value != self.text[span.start : span.end]):
            return UNSURE
        rule = next(r for r in self.rules if r.name == span.rule)
        if any(_norm(v) == _norm(value) and detect([rule], v) for v in self.case.allowed):
            return CLEAR
        if (_norm(value), span.rule) in self.let:
            return CLEAR
        return MATCH if self.case.decision(value, span.rule) == MATCH else UNSURE

    def _settle(self) -> None:
        live = [s for s in self.spans if not s.dropped]
        answers_of: dict[tuple[str, str], set[str]] = {}
        for span in live:
            if span.rule is not None:
                value = self.rest(span.start, span.end)
                answer = self.case.decision(value, span.rule)
                answers_of.setdefault((_norm(value), span.rule), set()).add(answer)
        #: What the owner said is not private on this page, each value under one rule.
        self.let = {slot for slot, answers in answers_of.items() if answers == {CLEAR}}
        said: dict[str, set[str]] = {}
        #: Values that stand somewhere with a part taken out: one fate for all their places.
        cut = set()
        for span in live:
            value = self.rest(span.start, span.end)
            said.setdefault(_norm(value), set()).add(self._says(span))
            if span.contact and value != self.text[span.start : span.end]:
                cut.add(_norm(value))
        #: What stayed, with the detector that found it.
        self.stayed = {
            (value, span.detector)
            for span in live
            if said[value := _norm(self.rest(span.start, span.end))] == {CLEAR}
        }
        #: An address no rule looks for is set aside, and so is a text that is that address
        #: but for the spaces around it.
        contacts = {_norm(self.rest(s.start, s.end)) for s in live if s.contact}
        contacts -= {_norm(self.rest(s.start, s.end)) for s in live if s.rule is not None}
        #: Every place of a live value: the characters that are left of it, and its fate.
        fates: list[tuple[frozenset[int], tuple[int, int], str]] = []
        owned = {
            place
            for span in live
            for place in self._places(span)
            if _norm(self.rest(*place)) == _norm(self.rest(span.start, span.end))
        }
        for span in live:
            value = self.rest(span.start, span.end)
            if not re.search(r"\w", value):
                continue
            answers = said[_norm(value)]
            if answers == {CLEAR}:
                fate = "stays"
            elif MATCH not in answers and _norm(value) in contacts - cut:
                fate = "aside"
            else:
                fate = "withheld"
            for start, end in self._places(span):
                # A place that lost a value may hold another flagged text now: that one's.
                if (start, end) in owned and _norm(self.rest(start, end)) != _norm(value):
                    continue
                left = frozenset(i for i in range(start, end) if not self.dropped[i])
                if not left:
                    continue
                fates.append((left, (start, end), fate))
        # A piece of a value is worth as much as the value: what partly overlaps something
        # that leaves is withheld as well. So is an address around a withheld value.
        changed = True
        while changed:
            changed = False
            for n, (left, place, fate) in enumerate(fates):
                if fate != "withheld" and any(
                    left & theirs and left - theirs
                    and (other == "withheld" and fate == "aside" or theirs - left)
                    for theirs, _, other in fates
                    if other != "stays"
                ):  # fmt: skip
                    fates[n] = (left, place, "withheld")
                    changed = True
        self.withheld: list[str] = []
        self.set_aside: list[str] = []
        for left, place, fate in fates:
            if fate == "stays":
                continue
            value = self.rest(*place)
            inside = any(f == "withheld" and left < theirs for theirs, _, f in fates)
            (self.withheld if fate == "withheld" else self.set_aside).append(value)
            if fate == "withheld" or not inside:
                self.leaving.append((*place, value if fate == "withheld" else ""))
            for i in left:
                self.gone[i] = True

    def patterns(self) -> tuple[re.Pattern[str], re.Pattern[str]]:
        """What the page must look like, as it is stored and to an entitled reader."""
        stored, shown = [], []
        at = 0
        while at < len(self.text):
            end = at
            while end < len(self.text) and self.gone[end] == self.gone[at]:
                end += 1
            if not self.gone[at]:
                stored.append(re.escape(self.text[at:end]))
                shown.append(re.escape(self.text[at:end]))
            else:
                here = {(a, b, v) for a, b, v in self.leaving if a < end and at < b}
                if len(here) == 1:
                    ((_, _, value),) = here
                    stored.append(_POINTER if value else "")
                    shown.append(re.escape(value or ""))
                else:
                    stored.append(f"(?:{_POINTER}| )*")
                    shown.append("(?s:.*?)")
            at = end
        return re.compile("".join(stored)), re.compile("".join(shown))


_POINTER = (
    r"(?:\[sensitive:[a-z-]+:[0-9a-f]{32} — value withheld; read this page with "
    r"include_sensitive=true to resolve\])"
)


# -- the test --------------------------------------------------------------------------------


class _Log(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.text = ""

    def emit(self, record: logging.LogRecord) -> None:
        self.text += record.getMessage() + "\n"


def _missing(words: list[str], text: str) -> list[str]:
    """The *words* that are not in *text* in their order."""
    out, at = [], 0
    for word in words:
        found = text.find(word, at)
        if found == -1:
            out.append(word)
        else:
            at = found + len(word)
    return out


#: How many cases went all the way: a rule for "new" that lets everything pass shows here.
TALLY = Counter[str]()


def check(case: Case, root: Path) -> None:
    own = page(PERSON_UID, case.page_type or "?", PAGE_NAME)
    root = seed(root, case.config, pages={PERSON_PAGE: own.replace("type: ?\n", "")})
    if case.allowed:
        rows = "".join(f'- value: "{v}"\n  reason: "published"\n' for v in case.allowed)
        (root / "wiki" / "_pii-allowlist.yml").write_text(rows, encoding="utf-8")
    config = load_config(root)
    asked: list[str] = []

    def create(**params: Any) -> Any:
        user = params["messages"][0]["content"]
        asked.append(user)
        rows = [
            {"id": i["id"], "rule": i["rule"], "decision": case.decision(i["value"], i["rule"])}
            for i in flagged(user)
        ]
        return message(json.dumps({"decisions": rows}))

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    expected = Expected(case, active_rules(config))
    log = _Log()
    logging.getLogger().addHandler(log)
    try:
        with opened(root) as store:
            context = build_attribution_context(store, config)
            rules = {rule.name: rule for rule in expected.rules}
            append_clears(
                store,
                [
                    Clear(
                        PERSON_UID,
                        rule,
                        rule_revision(rules[rule]),
                        value_key_for(context, value),
                        "operator",
                    )
                    for value, rule in sorted(expected.let)
                ],
            )

            def settle(text: str) -> str:
                with deciding(client, config, None):
                    out = tiers._scrub_prose_compile_body(
                        text,
                        subject_uid=PERSON_UID,
                        target_name=PAGE_NAME,
                        target_type=case.page_type,
                        source_ref="sessions/note.md",
                        attribution_context=build_attribution_context(store, config),
                    )
                assert out is not None
                return out

            page_now = settle(case.text)
            stored, shown = expected.patterns()
            assert stored.fullmatch(page_now), (
                f"on the page:\n{page_now}\nexpected:\n{stored.pattern}"
            )
            left_out = _missing(expected.untouched(), page_now)
            assert not left_out, f"{left_out!r} is gone from:\n{page_now}"
            revealed = store.vault.resolve(page_now).replace("\u2063", "")
            assert shown.fullmatch(revealed), f"read back:\n{revealed}\nwant:\n{shown.pattern}"
            assert len(asked) <= 1

            held = [store.vault.read(*m.groups()) or "" for m in POINTER_RE.finditer(page_now)]
            for value in expected.withheld:
                assert any(value in h for h in held), f"{value!r} cannot be read back from {held}"

            for card in root.rglob("sensitivity/contact-details/*.md"):
                kind = parse_frontmatter(card.read_text(encoding="utf-8"))[0]["rule_field"]
                place = card.relative_to(root).parts[0]
                assert place == expected.place_of(kind), f"a card for {kind} is in {place}"

            files = "\n".join(
                p.read_text(encoding="utf-8", errors="replace")
                for p in root.rglob("*")
                if p.is_file() and p.name not in ("athenaeum.yaml", "_pii-allowlist.yml")
            )
            # A hash or a time may hold the digits of a value by chance.
            files = re.sub(r"[0-9a-f]{16,}|\d{4}-\d\d-\d\dT[\d:.]+", "", files)
            # A contact record is named after its address, with hyphens for all but letters,
            # and the log names records.
            files, logged = (re.sub(r"contact-[\w-]+\.md", "", t) for t in (files, log.text))
            for value in expected.set_aside:  # one entry stands for every spelling
                kept = value.lower() in files.lower() or any(value in h for h in held)
                assert kept, f"{value!r} is lost"
            left = expected.rest(0, len(case.text)).lower()
            seen = f"{files}\n{asked}\n{logged}".lower()
            for span in expected.spans:
                value = case.text[span.start : span.end].lower()
                if span.dropped and value not in left:
                    assert value not in seen, f"{value!r} is stored nowhere, but was written"
            for value in [*expected.withheld, *expected.set_aside]:
                assert value not in logged, f"{value!r} is in the log"

            first = len(asked)
            again = settle(page_now)
            # What a detector finds depends on the text around it. A value that is not one
            # of those that were found and stayed is new (two parts now side by side, a
            # sentence without the address in it, the start of a longer address, a number the
            # digits before it had hidden), and is settled as new. For a page without one,
            # nothing may change or be asked.
            old = expected.stayed
            pointers = [
                m.span()
                for m in POINTER_RE.finditer(page_now)
                if m.group(0) == pointer_text(*m.groups())
            ]
            new = [
                page_now[a:b]
                for a, b, detector in (
                    (*h.span, h.detector) for h in detect(expected.rules, page_now) if h.span
                )
                if (_norm(page_now[a:b]), detector) not in old
                and not any(c <= a and b <= d for c, d in pointers)
            ]
            if not new:
                TALLY["settled twice"] += 1
                assert again == page_now, f"a second time gives:\n{again}\nafter:\n{page_now}"
                assert len(asked) == first, "a second time asks again"
    finally:
        logging.getLogger().removeHandler(log)
        # Every access is checked against every store this process has opened.
        local._reset_store_locations()
        _forget_described_stores()


def test_nothing_private_stays_and_nothing_else_is_touched(tmp_path: Path) -> None:
    for number in range(SEED, SEED + CASES):
        case = make_case(number)
        try:
            check(case, tmp_path / str(number))
        except Exception as exc:  # noqa: BLE001 -- whatever it is, name the case
            rules = case.config.get("privacy", {}).get("rules", [])
            pytest.fail(
                f"seed {number}: {type(exc).__name__}: {exc}\ntext: {case.text!r}\n"
                f"page type: {case.page_type}\nrules: {[(r['name'], r['to']) for r in rules]}\n"
                f"routes: {case.config['storage']['routes']}\nallowed: {case.allowed}"
            )
    if SEED == 0 and CASES >= 200:
        assert TALLY["settled twice"] > 0.8 * CASES
