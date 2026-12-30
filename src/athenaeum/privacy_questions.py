# SPDX-License-Identifier: Apache-2.0
"""What happens to a withheld value nobody has decided about (athenaeum#4000).

:mod:`athenaeum.privacy_decide` takes such a value off the page at once; its card says for
each page where it stands (:meth:`athenaeum.storage.Card.status`). :func:`review` runs after
the pages of a run are written:

* no model has answered yet: a model is asked again, with the text the pointer stands for;
* a model was not sure, or failed to answer often enough: the owner gets one question for the
  value on that page, through :func:`athenaeum.answers.raise_pending_question`;
* the page was merged into another, or split: the status goes to where the pointer is now.

It works from the cards and the pointers alone, so a run that stopped in between is caught up
by the next one, and it raises nothing twice. :func:`settle_question` applies the owner's
answer. ``not private`` is recorded and the value may stand on that page from then on; taking
the pointer off the page is athenaeum#4001, which starts from :func:`awaiting_put_back`.

No question, log line or error has a value in it.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import functools
import hashlib
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.answers import PendingQuestion, parse_pending_questions, raise_pending_question
from athenaeum.answers import resolve_by_id as resolve_question_by_id
from athenaeum.config_core import ConfigFileError
from athenaeum.decision_framing import PRIVACY_VALUE_CONFLICT_TYPE, read_privacy_verdict
from athenaeum.models import parse_frontmatter, resolve_page_type
from athenaeum.privacy_decide import NO_REPLY, Withheld, decide_again
from athenaeum.privacy_rules import CLEAR, MATCH, active_rules, detect
from athenaeum.storage import (
    ASKED,
    BY_LIBRARIAN,
    BY_OPERATOR,
    OUTCOME_CLEAR,
    OUTCOME_REVOKED,
    READ_ERRORS,
    STATE_MATCHED,
    STATE_PUT_BACK,
    STATE_UNSURE,
    UNNAMED_PAGE,
    WAITING,
    Card,
    Cards,
    Clear,
    NotFoundError,
    StorageFacade,
    ValueKey,
    append_clears,
    available_adapters,
    clear_page_ref,
    dir_view,
    every_cards,
    pointer_pattern,
    rule_revision,
    shown_page,
    stored_key,
)

__all__ = [
    "JOINED",
    "PutBack",
    "awaiting_put_back",
    "open_counts",
    "review",
    "settle_question",
]

log = logging.getLogger(__name__)

_SOURCE = "privacy:"
_PENDING, _ARCHIVE = "_pending_questions.md", "_pending_questions_archive.md"
#: The recorded answer of a question that another one about the same value replaced.
JOINED = "settled by another question about the same value on the same page"


@dataclass(frozen=True)
class PutBack:
    """A value that may stand on *page* again, where the pointer to its card still is.

    The value itself is only in the card: ``Cards.value_of(record_id)``.
    """

    rule: str
    location: str
    record_id: str
    page: str


@dataclass(frozen=True)
class _Page:
    """A page others may read that carries a pointer."""

    ref: str
    title: str
    page_type: str | None
    body: str


class _Pointers:
    """Which pages carry the pointer to a card. Reads every page only when it has to."""

    def __init__(self, store: StorageFacade, config: dict[str, Any] | None) -> None:
        self._store, self._config = store, config

    @functools.cached_property
    def _names(self) -> list[tuple[str, str]]:
        return [
            (location, listed.meta.key.name)
            for location, adapter in available_adapters(self._config).items()
            if adapter.corpus_policy.in_corpus and location in self._store.locations()
            for listed in self._store.pages.list(location=location)
        ]

    def _read(self, location: str, name: str) -> tuple[_Page, str] | None:
        try:
            text = self._store.pages.read(name, location=location).decode("utf-8")
        except (NotFoundError, UnicodeDecodeError):
            return None
        meta, body = parse_frontmatter(text)
        meta = meta if isinstance(meta, dict) else {}
        stem = name.rpartition("/")[2].removesuffix(".md")
        ref = clear_page_ref(meta.get("uid"), stem)
        title = str(meta.get("name") or "")
        return _Page(ref, title, resolve_page_type(meta) or None, body), text

    @functools.cached_property
    def _all(self) -> dict[str, dict[str, _Page]]:
        found: dict[str, dict[str, _Page]] = {}
        for location, name in self._names:
            read = self._read(location, name)
            if read is not None:
                for pointer in pointer_pattern().finditer(read[1]):
                    found.setdefault(pointer.group(2), {})[read[0].ref] = read[0]
        return found

    def carriers(self, record_id: str, expected: Iterable[str]) -> dict[str, _Page]:
        """The pages with the pointer to *record_id*: *expected* if they have it, else all."""
        found: dict[str, _Page] = {}
        for ref in expected:
            stem = ref.removeprefix("name:")
            for location, name in self._names:
                file_stem = name.rpartition("/")[2].removesuffix(".md")
                if file_stem != stem and not file_stem.startswith(f"{stem}-"):
                    continue
                read = self._read(location, name)
                if read is not None and read[0].ref == ref and record_id in read[1]:
                    found[ref] = read[0]
                    break
            else:
                return self._all.get(record_id, {})
        return found


@dataclass
class _Open:
    """A value on a page nobody has decided about."""

    cards: Cards
    card: Card
    page: _Page
    status: str
    value: str

    def advance(self, status: str) -> None:
        self.cards.advance(self.card.record_id, self.page.ref, status)


def _undecided(status: str) -> bool:
    return status == STATE_UNSURE or status.startswith((WAITING, ASKED))


def _fingerprint(key: ValueKey, page: str, value: str) -> str:
    return key.exact(f"question\0{page}\0{key.of(value)}")[:16]


def _open_values(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey, replaced: set[str]
) -> Iterator[_Open]:
    """The undecided values that stand behind a pointer on some page.

    A status for a page the pointer has left goes to the pages it is on now. When such a
    page has a question of its own, the fingerprint of the other goes to *replaced*.
    """
    pointers = _Pointers(store, config)
    for cards in every_cards(store, config, key):
        for card in cards:
            undecided = {p: s for p, s in card.statuses.items() if _undecided(s)}
            if not undecided:
                continue
            pages = pointers.carriers(card.record_id, undecided)
            statuses: dict[str, str | None] = {}
            for ref, status in undecided.items():
                if ref in pages or not pages:
                    continue  # still there, or on no page now: then there is nothing to ask
                statuses[ref] = None
                for new in pages:
                    there = statuses.get(new) or card.status(new)
                    if there is None or (status.startswith(ASKED) and not _asked(there)):
                        statuses[new] = status
                    elif status.startswith(ASKED) and there != status:
                        replaced.add(status.removeprefix(ASKED))
            if statuses:
                cards.set_statuses(card.record_id, statuses)
                card = card.with_statuses(statuses)
            value = cards.value_of(card.record_id)
            if value is None:
                continue
            for ref, status in card.statuses.items():
                if ref in pages and _undecided(status):
                    yield _Open(cards, card, pages[ref], status, value)


def _asked(status: str) -> bool:
    return status.startswith(ASKED) or status == STATE_MATCHED


def _ask_again(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey, found: Iterable[_Open]
) -> None:
    """Ask a model about the values none has answered about yet, in one call for a page."""
    by_page: dict[str, list[_Open]] = {}
    for one in found:
        by_page.setdefault(one.page.ref, []).append(one)
    revisions = {rule.name: rule_revision(rule) for rule in active_rules(config)}
    for ref, ones in by_page.items():
        page = ones[0].page
        body, withheld = _with_values(page.body, ones)
        answers, missed = decide_again(
            withheld, body, page_name=page.title, page_type=page.page_type
        )
        if missed == NO_REPLY:
            return  # nobody can be asked now; the next run tries again
        for one in ones:
            answer = answers.get(one.card.record_id)
            if answer == CLEAR:
                rule = one.cards.rule
                row = Clear(ref, rule, revisions[rule], key.of(one.value), by=BY_LIBRARIAN)
                append_clears(store, [row])
                one.advance(STATE_PUT_BACK)
            elif answer == MATCH:
                one.advance(STATE_MATCHED)
            else:
                one.advance(f"{WAITING}1" if answer is None else STATE_UNSURE)


def _with_values(body: str, ones: Iterable[_Open]) -> tuple[str, list[Withheld]]:
    """*body* with the values in place of their pointers, and where they are in it."""
    by_pointer = {one.card.pointer: one for one in ones}
    spans: dict[str, list[tuple[int, int]]] = {}
    out: list[str] = []
    length = 0
    for part in re.split("(" + "|".join(map(re.escape, by_pointer)) + ")", body):
        one = by_pointer.get(part)
        text = part if one is None else one.value
        if one is not None:
            spans.setdefault(part, []).append((length, length + len(text)))
        out.append(text)
        length += len(text)
    return "".join(out), [
        Withheld(one.card.record_id, one.value, one.cards.rule, tuple(spans[pointer]))
        for pointer, one in by_pointer.items()
        if pointer in spans
    ]


def _squeezed(text: str) -> str:
    return re.sub(r"\W", "", text.casefold())


def _page_words(page: _Page, value: str, config: dict[str, Any] | None) -> str:
    """How a question names *page*: never with the value, or what looks like one, in it."""
    ref = shown_page(page.ref, [value])
    named = "a page whose name is not shown" if ref == UNNAMED_PAGE else ref
    title = " ".join(page.title.split())
    hidden = _squeezed(value) in _squeezed(title) or any(detect(active_rules(config), title))
    return named if not title or hidden or ref == UNNAMED_PAGE else f"{title} ({named})"


def _raise_question(
    pending: Path, one: _Open, fingerprint: str, config: dict[str, Any] | None
) -> bool:
    page = _page_words(one.page, one.value, config)
    kind = f"rule {one.cards.rule}, {one.card.rule_field}"
    raised = raise_pending_question(
        pending,
        f"Is the value kept off the page {page} private? ({kind})",
        f"The librarian took a value off the page {page} because it may be private ({kind}), "
        "and no model could tell for sure. A pointer stands in its place. Read the page with "
        "include_sensitive=true to see the value.\n"
        "Answer `private`: the value stays off this page, and nobody asks again.\n"
        "Answer `not private`: the value may stand on this page. That is written down now; "
        "the value itself is not back on the page yet.\n"
        "Without an answer the value stays private.",
        entity=f"withheld value, {page}",
        source=f"{_SOURCE}{one.cards.rule}:{one.card.record_id}",
        fingerprint=fingerprint,
        conflict_type=PRIVACY_VALUE_CONFLICT_TYPE,
    )
    if not raised["ok"]:
        log.warning("privacy: a question could not be raised (%s)", raised["error_code"])
    return bool(raised["ok"])


def _raised_before(wiki: Path) -> set[str]:
    """The fingerprints of the questions asked so far, answered or not."""
    seen = {q.fingerprint for q in _privacy_questions(wiki)}
    archived = dir_view(wiki).files.read(_ARCHIVE) or b""
    lines = archived.decode("utf-8", "replace").splitlines()
    return seen | {line.partition(":")[2].strip() for line in lines if "**Fingerprint**:" in line}


def _privacy_questions(wiki: Path) -> list[PendingQuestion]:
    if dir_view(wiki).files.meta(_PENDING) is None:
        return []
    questions = parse_pending_questions(wiki / _PENDING)
    return [q for q in questions if q.conflict_type == PRIVACY_VALUE_CONFLICT_TYPE]


def review(store: StorageFacade, config: dict[str, Any] | None) -> int:
    """Ask a model, and then the owner, about the withheld values nobody decided about.

    Call it inside :func:`~athenaeum.privacy_decide.deciding`, after the pages are written.
    How many questions it raised. A failure to read or write stops nothing: the values are
    off their pages, and the next run goes on from there.
    """
    try:
        key = stored_key(store, config)
        return 0 if key is None else _review(store, config, key)
    except ConfigFileError:
        raise
    except READ_ERRORS as exc:
        log.warning("privacy: questions are left for the next run (%s)", type(exc).__name__)
        return 0


def _review(store: StorageFacade, config: dict[str, Any] | None, key: ValueKey) -> int:
    replaced: set[str] = set()
    found = list(_open_values(store, config, key, replaced))
    waiting = [one for one in found if one.status.startswith(WAITING)]
    if waiting:
        _ask_again(store, config, key, waiting)
        found = list(_open_values(store, config, key, replaced))
    wiki = store.directory("wiki")
    for question in _privacy_questions(wiki) if replaced else ():
        if question.fingerprint in replaced and not question.answered:
            resolve_question_by_id(wiki / _PENDING, question.id, JOINED, agent="librarian")
    unsure = [one for one in found if one.status == STATE_UNSURE]
    before = _raised_before(wiki) if unsure else set()
    raised = 0
    for one in unsure:
        fingerprint = _fingerprint(key, one.page.ref, one.value)
        if fingerprint not in before:  # one question for every spelling of an address
            if not _raise_question(wiki / _PENDING, one, fingerprint, config):
                continue
            before.add(fingerprint)
            raised += 1
        one.advance(f"{ASKED}{fingerprint}")
    if raised:
        log.info("privacy: %d question(s) about withheld values raised", raised)
    return raised


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def settle_question(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion, answer: str
) -> tuple[str, str]:
    """Apply the owner's *answer* to *question*: ``("applied" | "held", what happened)``.

    The recorded decision is written first and the cards after it, and doing it twice is the
    same as once. ``held`` leaves everything private and the question open.
    """
    if answer == JOINED:
        return "applied", JOINED
    private = read_privacy_verdict(answer)
    if private is None:
        return "held", "answer `private` or `not private`"
    try:
        return _settle(store, config, question, private=private)
    except ConfigFileError:
        raise
    except READ_ERRORS as exc:
        return "held", f"the private records could not be used ({type(exc).__name__})"


def _settle(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion, *, private: bool
) -> tuple[str, str]:
    key = stored_key(store, config)
    if key is None:
        return "held", "the key of the value hashes is missing"
    asked = f"{ASKED}{question.fingerprint}"
    # Follows the pointer first, for a page that was merged since the last run.
    found = [one for one in _open_values(store, config, key, set()) if one.status == asked]
    record_id = question.source.rpartition(":")[2]
    every = list(every_cards(store, config, key))
    for cards in every if not found else ():
        card = cards.card(record_id)
        value = None if card is None else cards.value_of(record_id)
        if card is None or value is None:
            continue
        gone = [page for page, status in card.statuses.items() if status == asked]
        if not gone:
            return "applied", "it was settled before"
        # The page is not there any more; it may come back.
        found = [_Open(cards, card, _Page(page, "", None, ""), asked, value) for page in gone]
    if not found:
        return "held", "the private record of the value cannot be read"
    rules = {rule.name: rule for rule in active_rules(config)}
    rows: dict[tuple[str, str, str], Clear] = {}
    for one in found:
        names = {one.cards.rule}
        if not private:
            # Each rule that flags the value has to let it stay, but no answer about one
            # rule takes back what was decided under another.
            names |= {hit.rule for hit in detect(tuple(rules.values()), one.value)}
            names -= _matched_under(every, key, one)
        for name in names:
            row = Clear(
                page=one.page.ref,
                rule=name,
                rev=rule_revision(rules[name]),
                key=key.of(one.value),
                outcome=OUTCOME_REVOKED if private else OUTCOME_CLEAR,
                by=BY_OPERATOR,
            )
            rows[row.slot] = row
    append_clears(store, rows.values())
    for one in found:
        one.advance(STATE_MATCHED if private else STATE_PUT_BACK)
    if private:
        return "applied", "the value stays off the page"
    return "applied", (
        "written down: the value may stand on this page. It is not back on the page yet; "
        "until then its pointer stays and the value is private"
    )


def _matched_under(every: Iterable[Cards], key: ValueKey, one: _Open) -> set[str]:
    """The rules under which the value of *one* was matched for the same page."""
    keys = (key.of(one.value), key.exact(one.value))
    return {
        cards.rule
        for cards in every
        for card in map(cards.find, keys)
        if card is not None and card.status(one.page.ref) == STATE_MATCHED
    }


def awaiting_put_back(
    store: StorageFacade, config: dict[str, Any] | None
) -> Iterator[PutBack]:
    """The values that may stand on their page again and are still behind a pointer.

    What the owner called not private, and what a model cleared after the value had left the
    page. For athenaeum#4001: when the value is back, take the page off the card with
    ``Cards.set_statuses(record_id, {page: None})``.
    """
    for cards, card in _every_card(store, config):
        for page, status in card.statuses.items():
            if status == STATE_PUT_BACK:
                yield PutBack(cards.rule, cards.location, card.record_id, page)


def open_counts(store: StorageFacade, config: dict[str, Any] | None) -> Mapping[str, int]:
    """How many withheld values wait for a model (``waiting``), for the owner (``asked``) and
    to go back on their page (``put_back``), counted once for each page."""
    counts = {"waiting": 0, "asked": 0, "put_back": 0}
    for _, card in _every_card(store, config):
        for status in card.statuses.values():
            if status.startswith(WAITING):
                counts["waiting"] += 1
            elif status == STATE_UNSURE or status.startswith(ASKED):
                counts["asked"] += 1
            elif status == STATE_PUT_BACK:
                counts["put_back"] += 1
    return counts


def _every_card(
    store: StorageFacade, config: dict[str, Any] | None
) -> Iterator[tuple[Cards, Card]]:
    # Nothing is looked up by value here, so a store without a key is read as well.
    key = stored_key(store, config) or ValueKey(hashlib.sha256(b"").digest(), stored=False)
    for cards in every_cards(store, config, key):
        for card in cards:
            yield cards, card
