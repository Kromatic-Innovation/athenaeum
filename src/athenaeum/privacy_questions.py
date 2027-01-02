# SPDX-License-Identifier: Apache-2.0
"""What happens to a withheld value nobody has decided about (athenaeum#4000).

:mod:`athenaeum.privacy_decide` takes such a value off the page at once; its card says for
each page where it stands (:meth:`athenaeum.storage.Card.status`). :func:`review` runs after
the pages of a run are written:

* no model has answered yet: a model is asked again, with the text the pointer stands for.
  It can say that the value is private, and nothing else that counts;
* any other answer, or none often enough: the owner gets one question for the value on that
  page, through :func:`athenaeum.answers.raise_pending_question`. What a model took the value
  for is shown beside it to who may read it (:func:`values_asked_about`);
* the page was merged into another, or split: the status goes to where the pointer is now.

It works from the cards and the pointers alone, so a run that stopped in between is caught up
by the next one, and it raises nothing twice. :func:`settle_question` applies the owner's
answer. ``not private`` is recorded, and :func:`put_back` puts the value back where its
pointer stands (athenaeum#4001). What cannot go back now is tried again on each run.

No question, log line or error has a value in it.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import copy
import functools
import hashlib
import itertools
import logging
import re
from collections import Counter
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from athenaeum.access import acts
from athenaeum.answers import (
    FORMER_ID_RE,
    PendingQuestion,
    parse_pending_questions,
    question_as_read,
    raise_pending_question,
    reword_open_question,
)
from athenaeum.answers import resolve_by_id as resolve_question_by_id
from athenaeum.config_core import ConfigFileError
from athenaeum.decision_framing import (
    NOT_PRIVATE_VERDICT,
    ONE_BY_ONE_VERDICT,
    PRIVACY_CONFLICT_TYPES,
    PRIVACY_GROUP_CONFLICT_TYPE,
    PRIVACY_RULE_CONFLICT_TYPE,
    PRIVACY_VALUE_CONFLICT_TYPE,
    RULE_VERDICT,
    privacy_verdicts,
    read_privacy_verdict,
)
from athenaeum.models import parse_frontmatter, render_frontmatter, resolve_page_type
from athenaeum.page_names import may_be_shortened, was_shortened
from athenaeum.privacy_decide import (
    NO_REPLY,
    UndecidedText,
    Withheld,
    decide_again,
    deciding,
    field_values,
    settle_note,
    waiting_since_now,
)
from athenaeum.privacy_rules import (
    MATCH,
    PageRules,
    PrivacyRuleError,
    active_rules,
    detect,
    holds_adapter_ids,
    may_be_private,
    page_rules,
)
from athenaeum.storage import (
    ASKED,
    BACK,
    BUSY,
    BY_OPERATOR,
    HELD_AGAIN,
    NO_POINTER,
    NO_VALUE,
    OUTCOME_CLEAR,
    OUTCOME_REVOKED,
    READ_ERRORS,
    STATE_MATCHED,
    STATE_NO_PLACE,
    STATE_OWNER_SAID,
    STATE_SINGLE,
    STATE_UNSURE,
    UNNAMED_PAGE,
    WAITING,
    AccessDenied,
    Card,
    Cards,
    Clear,
    Clears,
    ConflictError,
    NotFoundError,
    PointedTo,
    StorageFacade,
    ValueKey,
    append_clears,
    available_adapters,
    clear_page_ref,
    configured_routes,
    dir_view,
    every_cards,
    is_back,
    load_config,
    named_location,
    note_settings,
    own_field,
    pointer_pattern,
    put_value_back,
    read_clears,
    rule_revision,
    shown_page,
    stored_key,
)

__all__ = [
    "JOINED",
    "PutBack",
    "WHAT_HAPPENED",
    "asked_count",
    "awaiting_put_back",
    "name_tells",
    "open_counts",
    "page_pointers",
    "put_back",
    "review",
    "settled_before",
    "unasked_count",
    "settle_question",
    "take_back",
    "values_asked_about",
    "values_on_page",
    "withdrawn_rightly",
]

log = logging.getLogger(__name__)

_SOURCE = "privacy:"
#: A field a rule can be offered for. Its name is shown and becomes the name of the rule.
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
#: The name of a field that may be shown; that of one inside another has dots.
_SHOWN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")
#: The fingerprint of a question.
_MARK = re.compile(r"[0-9a-f]{16}")
#: A uid that can stand in a command.
_SHOWN_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")
_HIDDEN_PAGE = "a page whose name is not shown"
#: More undecided values of one rule than this on one page are one question.
_MOST_SINGLE = 3
_OFFERED = re.compile(r"\(from privacy:[^:()\s]+:[0-9a-f]{32}:([a-z0-9_-]+)\)")
_PENDING, _ARCHIVE = "_pending_questions.md", "_pending_questions_archive.md"
#: The recorded answer of a question that another one about the same value replaced.
JOINED = "settled by another question about the same value on the same page"
#: The recorded answer of a question whose answer was written down before athenaeum was
#: stopped, and that a run finished.
CARRIED_OUT = "the answer you gave before was carried out"
#: What a run may write as an answer. It counts only when no value waits for the question.
CLOSED_BY_A_RUN = frozenset({JOINED, CARRIED_OUT})


@dataclass(frozen=True)
class PutBack:
    """A value the owner said may stand on *page*, and that is not back yet.

    The value itself is only in the card: ``Cards.value_of(record_id)``. *pointer*: the page
    is there and has it, so that the next run can put the value back.
    """

    rule: str
    location: str
    record_id: str
    page: str
    pointer: bool = False
    #: *page* as a list may show it: not with the value in it.
    shown: str = UNNAMED_PAGE


@dataclass(frozen=True)
class _Page:
    """A page others may read that carries a pointer."""

    ref: str
    title: str
    page_type: str | None
    body: str
    retired: bool = False
    location: str = ""
    name: str = ""
    #: Empty when the page has none.
    uid: str = ""
    #: Whether its name lost a value when it was made.
    shortened: bool = False


class _Pointers:
    """Which pages carry the pointer to a card. Reads every page only when it has to.

    A page a rule keeps private as a whole counts as none, also before it has moved
    (athenaeum#4486): nobody is asked about its values.
    """

    def __init__(self, store: StorageFacade, config: dict[str, Any] | None) -> None:
        self._store, self._config = store, config

    @functools.cached_property
    def _whole_pages(self) -> PageRules:
        return page_rules(self._config)

    @functools.cached_property
    def _names(self) -> list[tuple[str, str]]:
        return [
            (location, listed.meta.key.name)
            for location, adapter in available_adapters(self._config).items()
            if adapter.corpus_policy.in_corpus and location in self._store.locations()
            for listed in self._store.pages.list(location=location)
        ]

    @functools.cached_property
    def files(self) -> frozenset[tuple[str, str]]:
        """``(location, name)`` of every page others may read."""
        return frozenset(self._names)

    @functools.cached_property
    def _by_stem(self) -> dict[str, list[tuple[str, str]]]:
        """The files by the name before ``.md``, and by each part of it that ends at a ``-``."""
        found: dict[str, list[tuple[str, str]]] = {}
        for location, name in self._names:
            stem = name.rpartition("/")[2].removesuffix(".md")
            starts = {stem, *(stem[: dash.start()] for dash in re.finditer("-", stem))}
            for start in starts:
                found.setdefault(start, []).append((location, name))
        return found

    def _read(self, location: str, name: str) -> tuple[_Page, str] | None:
        try:
            text = self._store.pages.read(name, location=location).decode("utf-8")
        except (NotFoundError, UnicodeDecodeError):
            return None
        meta, body = parse_frontmatter(text)
        meta = meta if isinstance(meta, dict) else {}
        if self._whole_pages.rule_for(meta) is not None:
            return None
        stem = name.rpartition("/")[2].removesuffix(".md")
        ref = clear_page_ref(meta.get("uid"), stem)
        title = str(meta.get("name") or "")
        retired = str(meta.get("status") or "") == "retired"
        uid = str(meta.get("uid") or "").strip()
        shortened = was_shortened(title, uid or str(meta.get("cluster_id") or ""))
        page_type = resolve_page_type(meta) or None
        page = _Page(ref, title, page_type, body, retired, location, name, uid, shortened)
        return page, text

    @functools.cached_property
    def _every_page(self) -> tuple[dict[str, dict[str, _Page]], dict[str, tuple[str, str]]]:
        """Of one reading of all pages: those with the pointer to a card, and the location and
        name of each page by what a status calls it."""
        pointed: dict[str, dict[str, _Page]] = {}
        by_ref: dict[str, tuple[str, str]] = {}
        for location, name in self._names:
            read = self._read(location, name)
            if read is not None:
                by_ref.setdefault(read[0].ref, (location, name))
                # A long pointer in the frontmatter is folded over two lines.
                for pointer in pointer_pattern().finditer(" ".join(read[1].split())):
                    pointed.setdefault(pointer.group(2), {})[read[0].ref] = read[0]
        return pointed, by_ref

    def named(self, ref: str) -> _Page | None:
        """The page *ref*, with the pointer or not, when its file has the usual name."""
        for location, name in self._by_stem.get(ref.removeprefix("name:"), ()):
            read = self._read(location, name)
            if read is not None and read[0].ref == ref:
                return read[0]
        return None

    def stands(self, record_id: str, ref: str) -> bool:
        """Whether the pointer to the card *record_id* is on the page *ref*."""
        return ref in self._every_page[0].get(record_id, {})

    def page(self, ref: str) -> _Page | None:
        """The page *ref*, with the pointer or not."""
        found = self.named(ref)
        if found is None and (at := self._every_page[1].get(ref)) is not None:
            read = self._read(*at)
            found = None if read is None else read[0]
        return found

    def with_short_names(self) -> list[_Page]:
        """The pages that got a shortened name and still have it. The mark is at the end of
        the file name too, so only few files are read."""
        found = []
        for location, name in self._names:
            if may_be_shortened(name.rpartition("/")[2]):
                read = self._read(location, name)
                if read is not None and read[0].shortened and not read[0].retired:
                    found.append(read[0])
        return found

    def carriers(self, record_id: str, expected: Iterable[str]) -> dict[str, _Page]:
        """The pages with the pointer to *record_id*: *expected* if they have it, else all."""
        found: dict[str, _Page] = {}
        for ref in expected:
            for location, name in self._by_stem.get(ref.removeprefix("name:"), ()):
                read = self._read(location, name)
                if read is not None and read[0].ref == ref and record_id in read[1]:
                    found[ref] = read[0]
                    break
            else:
                return self._every_page[0].get(record_id, {})
        return found


@dataclass
class _Open:
    """A value on a page nobody has decided about."""

    cards: Cards
    card: Card
    page: _Page
    status: str
    value: str

    def advance(self, status: str, seems: str = "") -> None:
        self.cards.advance(self.card.record_id, self.page.ref, status, seems)


def _undecided(status: str) -> bool:
    return status in (STATE_UNSURE, STATE_SINGLE) or status.startswith((WAITING, ASKED))


def _fingerprint(
    key: ValueKey, about: str, before: Collection[str], is_open: Collection[str]
) -> str:
    """The fingerprint of the question *about* something: that of the open one, else one that
    no question had *before*. A question that is asked again is another question, so an
    answer to the first can never count for it."""
    ever = (key.exact(f"question\0{about}\0{n}")[:16] for n in itertools.count())
    return next(one for one in ever if one in is_open or one not in before)


def _open_values(
    store: StorageFacade,
    config: dict[str, Any] | None,
    key: ValueKey,
    replaced: set[str],
    pointers: _Pointers | None = None,
) -> Iterator[_Open]:
    """The undecided values that stand behind a pointer on some page.

    A status for a page the pointer has left goes to the pages it is on now, also that of a
    value which may go back (:func:`_followed`). When such a page has a question of its own,
    the fingerprint of the other goes to *replaced*.
    """
    pointers = pointers or _Pointers(store, config)
    for cards in every_cards(store, config, key):
        for card in cards.with_open_ones():
            card = _followed(cards, card, pointers)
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


def _followed(cards: Cards, card: Card, pointers: _Pointers) -> Card:
    """*card* without the pages its pointer has left, of those a value may go back on.

    The page the pointer is on now starts as a question. After a merge, a fold or a split the
    card says already that the value may go back there (:func:`~athenaeum.storage.carry_put_back`).
    A row in the clears ledger does not: it is synced. A pointer that is on no page leaves
    everything as it is.
    """
    back = [page for page, status in card.statuses.items() if status == STATE_OWNER_SAID]
    statuses: dict[str, str | None] = {}
    for ref in back:
        pages = pointers.carriers(card.record_id, [ref])
        if ref in pages or not pages:
            continue
        statuses[ref] = None
        for new in pages:
            if card.status(new) is None:
                statuses[new] = STATE_UNSURE
    if not statuses:
        return card
    cards.set_statuses(card.record_id, statuses)
    return card.with_statuses(statuses)


def _asked(status: str) -> bool:
    return status.startswith(ASKED) or status == STATE_MATCHED


def _ask_again(found: Iterable[_Open]) -> None:
    """Ask a model about the values none has answered about yet, page by page."""
    by_page: dict[str, list[_Open]] = {}
    for one in found:
        by_page.setdefault(one.page.ref, []).append(one)
    for ones in by_page.values():
        page = ones[0].page
        in_front = "".join(
            f"\n\n{name}: {one.card.pointer}" for one in ones if (name := _field_of(one.card))
        )
        body, withheld = _with_values(page.body + in_front, ones)
        answers, missed = decide_again(
            withheld, body, page_name=page.title, page_type=page.page_type
        )
        for one in ones:
            answer = answers.get(one.card.record_id)
            if answer is None and missed == NO_REPLY:
                continue
            if answer is None:
                one.advance(f"{WAITING}1")
            else:
                status = STATE_MATCHED if answer.decision == MATCH else STATE_UNSURE
                one.advance(status, answer.seems)
        if missed == NO_REPLY:
            return  # nobody can be asked now; the next run tries again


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
        Withheld(
            one.card.record_id,
            one.value,
            one.cards.rule,
            tuple(spans[pointer]),
            _field_of(one.card),
        )
        for pointer, one in by_pointer.items()
        if pointer in spans
    ]


def _squeezed(text: str) -> str:
    return re.sub(r"\W", "", text.casefold())


def _page_words(page: _Page, value: str, config: dict[str, Any] | None) -> str:
    """How a question names *page*: never with the value, or what looks like one, in it."""
    ref = shown_page(page.ref, [value])
    if ref.startswith("name:") and _tells(ref.removeprefix("name:"), value, config):
        ref = UNNAMED_PAGE  # a file name; a uid is random
    named = _HIDDEN_PAGE if ref == UNNAMED_PAGE else ref
    title = " ".join(page.title.split())
    hidden = _squeezed(value) in _squeezed(title) or any(detect(active_rules(config), title))
    return named if not title or hidden or ref == UNNAMED_PAGE else f"{title} ({named})"


def _field_of(card: Card) -> str | None:
    """The frontmatter field the value of *card* was, or was an item of."""
    return own_field(card.rule_field)


def _tells(name: str, value: str, config: dict[str, Any] | None) -> bool:
    """Whether the *name* of a field or file has *value* in it, or anything a detector flags,
    or as many digits as a number."""
    rules = active_rules(config)
    bare = re.sub(r"[^a-z0-9]", "", value.casefold())
    return (
        (bare != "" and bare in re.sub(r"[^a-z0-9]", "", name.casefold()))
        or re.search(r"[0-9]{7}", name) is not None
        or any(detect(rules, name))
        or any(detect(rules, re.sub(r"[_.-]+", " ", name)))
    )


def _field_to_offer(one: _Open, offered: set[str], config: dict[str, Any] | None) -> str | None:
    """The field of *one* when the question about it can offer a rule.

    Once for a field: after that only the value is asked about. Not when the name could tell
    something of the value, nor when no setting names a private location the rule could use.
    """
    name = _field_of(one.card)
    if name is None or name in offered or not _FIELD_NAME.fullmatch(name):
        return None
    if holds_adapter_ids(name):
        return None  # a rule would take the ids out of it, which pages are joined on
    of_rule = next(r for r in active_rules(config) if r.name == one.cards.rule)
    if named_location(of_rule, config) is None:
        return None
    known = {field for rule in active_rules(config) for field in rule.fields}
    if name in known or _rule_name(name) in {rule.name for rule in active_rules(config)}:
        return None
    if _squeezed(name) in _squeezed(one.value) or _tells(name, one.value, config):
        return None
    return name


#: Where the value of a question is shown.
_WHERE_TO_READ = (
    "`athenaeum decisions list --include-sensitive` shows the value, and what a model took it "
    "for if it said so."
)
#: The allowlist is synced, so it lets nothing back on a page.
_ALLOWLIST = (
    "An entry in wiki/_pii-allowlist.yml counts for later notes only and does not answer this: "
    "answer `not private` as well."
    "\n`athenaeum decisions list` shows the id of this question. To answer, type this at a "
    "terminal: "
    "`athenaeum decisions answer --type question --id <id> --answer '{\"verdict\": \"...\"}' "
    "--shown-fingerprint current`, with the answer in place of the three dots."
)


def _single_words(
    ones: Sequence[_Open], field: str | None, key: ValueKey, config: dict[str, Any] | None
) -> tuple[str, str, str]:
    """The question about the one value of *ones*, its text, and what it is about. With
    *field* it offers a rule. It names every page the value is on now."""
    one = ones[0]
    page = " and ".join(
        dict.fromkeys(sorted(_page_words(each.page, each.value, config) for each in ones))
    )
    named, short = _named_too(ones, config), _short_name_words(ones, config)
    listed = f" (list {_list_mark(key, ones)})"
    if field is not None:
        return (
            f"Is the frontmatter field `{field}` private on every page? It was on the page "
            f"{page}. (rule {one.cards.rule})",
            f"The librarian took the field `{field}` off the page {page} because it holds "
            f"something rule {one.cards.rule} may describe. A pointer stands in its place. "
            f"{_WHERE_TO_READ}{named}{short}\n"
            f"Answer `approve`: a new privacy rule keeps `{field}` private when a note brings "
            f"it in, on every page type. Its file is `{_rule_file(field)}`. This value stays "
            "private.\n"
            "Answer `reject`: no rule is added. This value stays private.\n"
            "Answer `not private`: no rule is added, and the value goes back where its "
            "pointer stands on this page.\n"
            f"{_ALLOWLIST}\n"
            f"Without an answer no rule is added and the value stays private.{listed}",
            f"withheld field, {page}",
        )
    kind = f"rule {one.cards.rule}, {_field_words(one, config)}"
    return (
        f"Is the value kept off the page {page} private? ({kind})",
        f"The librarian took a value off the page {page} because it may be private ({kind}). "
        f"Only you can say that it is not. A pointer stands in its place. {_WHERE_TO_READ}"
        f"{named}{short}\n"
        "Answer `private`: the value stays off this page, and nobody asks again.\n"
        "Answer `not private`: the value goes back where its pointer stands on this page.\n"
        f"{_ALLOWLIST}\n"
        f"Without an answer the value stays private.{listed}",
        f"withheld value, {page}",
    )


def _raise_question(
    store: StorageFacade,
    ones: Sequence[_Open],
    fingerprint: str,
    offered: set[str],
    key: ValueKey,
    config: dict[str, Any] | None,
) -> bool:
    """Raise the question about the one value of *ones*, which have it in several spellings."""
    one = ones[0]
    source = f"{_SOURCE}{one.cards.rule}:{one.card.record_id}"
    field = _field_to_offer(one, offered, config)
    if field is not None:
        offered.add(field)
        source = f"{source}:{field}"
    asked, text, entity = _single_words(ones, field, key, config)
    raised = raise_pending_question(
        _wiki(store) / _PENDING,
        asked,
        text,
        entity=entity,
        source=source,
        fingerprint=fingerprint,
        conflict_type=(
            PRIVACY_VALUE_CONFLICT_TYPE if field is None else PRIVACY_RULE_CONFLICT_TYPE
        ),
    )
    return _was_raised(raised)


def _words(
    question: PendingQuestion, ones: Sequence[_Open], key: ValueKey, config: dict[str, Any] | None
) -> tuple[str, str, str]:
    """What *question* has to say when it is about *ones*, from the records and pages alone."""
    if question.conflict_type == PRIVACY_GROUP_CONFLICT_TYPE:
        asked, text, page = _group_words(ones, key, config)
        return asked, text, f"withheld values, {page}"
    offers = question.conflict_type == PRIVACY_RULE_CONFLICT_TYPE
    return _single_words(ones, _field_of(ones[0].card) if offers else None, key, config)


def _shows(
    question: PendingQuestion, ones: Sequence[_Open], key: ValueKey, config: dict[str, Any] | None
) -> bool:
    """Whether *question* says word for word what it has to when it is about *ones*.

    It is read from the queue file, which is synced: whoever can write there could have the
    owner read one page and answer for another. Only its former ids may stand in it as well.
    """
    source = f"{_SOURCE}{re.escape(ones[0].cards.rule)}:[0-9a-f]+"
    if question.conflict_type == PRIVACY_GROUP_CONFLICT_TYPE:
        source += ":[0-9a-f]+"
    elif question.conflict_type == PRIVACY_RULE_CONFLICT_TYPE:
        source += f":{re.escape(_field_of(ones[0].card) or '')}"
    if not re.fullmatch(source, question.source):
        return False
    description = _FORMER.sub("", question.description)
    shown = (question.question, description, question.entity)
    asked, text, entity = question_as_read(*_words(question, ones, key, config))
    wanted = (asked, _FORMER.sub("", text), entity)  # a page can be called that
    return all(a.split() == b.split() for a, b in zip(shown, wanted, strict=True))


def _reword(
    store: StorageFacade,
    question: PendingQuestion,
    ones: Sequence[_Open],
    key: ValueKey,
    config: dict[str, Any] | None,
) -> bool:
    """Make the open *question* say what it is about now: *ones*, each on its page. ``False``
    when it is not open any more. An answer to what it said before is stale then."""
    if _shows(question, ones, key, config):
        return True
    asked, text, entity = _words(question, ones, key, config)
    # A new question line gives a new id; the text keeps the old ones for who still has one.
    before = FORMER_ID_RE.findall(question.description)
    if asked != question.question:
        before.append(question.id)
    text += "".join(f" (its id was {former} before)" for former in before)
    return reword_open_question(
        _wiki(store) / _PENDING, question.id, question=asked, context=text, entity=entity
    )


def _field_words(one: _Open, config: dict[str, Any] | None) -> str:
    name = _field_of(one.card)
    if name is None:
        return one.card.rule_field
    shown = _SHOWN_NAME.fullmatch(name) and not _tells(name, one.value, config)
    return f"field {name}" if shown else "a frontmatter field"


def _page_mark(key: ValueKey, page: str) -> str:
    return key.exact(f"page\0{page}")[:16]


#: The former ids in the text of a question.
_FORMER = re.compile(rf"\s*{FORMER_ID_RE.pattern}")


def _list_mark(key: ValueKey, ones: Iterable[_Open]) -> str:
    """Stands for exactly the values *ones*, each on its page."""
    listed = sorted({f"{one.card.record_id} {one.page.ref}" for one in ones})
    return key.exact("list\0" + "\0".join(listed))[:16]


def _group_words(
    ones: Sequence[_Open], key: ValueKey, config: dict[str, Any] | None
) -> tuple[str, str, str]:
    """The question about *ones*, its text, and how it names their page. The number of values
    is in the text and not in the question, which gives the item its id."""
    rule = ones[0].cards.rule
    names: dict[str, set[str]] = {}
    for one in ones:
        names.setdefault(one.page.ref, set()).add(_page_words(one.page, one.value, config))
    # The name of a page is shown when none of the values is in it.
    shown = [next(iter(n)) if len(n) == 1 else _HIDDEN_PAGE for n in names.values()]
    page = " and ".join(dict.fromkeys(sorted(shown)))
    named, short = _named_too(ones, config), _short_name_words(ones, config)
    return (
        f"Are the values kept off the page {page} private? (rule {rule})",
        f"{len(ones)} values. The librarian took them off the page {page} because they may be "
        f"private (rule {rule}). Only you can say that they are not. A pointer stands in the "
        "place of each. When more values of this rule leave the page, this question is about "
        "them too, and their number here changes. `athenaeum decisions list "
        "--include-sensitive` shows the values, and what a model took each for if it said "
        f"so.{named}{short}\n"
        "Answer `private`: all of them stay off this page, and nobody asks again.\n"
        f"Answer `not private`: these {len(ones)} go back where their pointers stand on "
        "this page.\n"
        "Answer `one by one`: you get a question for each value.\n"
        f"{_ALLOWLIST}\n"
        f"Without an answer the values stay private. (list {_list_mark(key, ones)})",
        page,
    )


def _named_too(ones: Iterable[_Open], config: dict[str, Any] | None) -> str:
    """Says so when the name of a field shows the value that was taken out of the field."""
    if not any(_in_its_name(one) for one in ones):
        return ""
    return (
        " The name of the frontmatter field has the value in it too and still shows it: a name "
        "is never changed. Rename the field on the page if the value is private."
    )


def _in_its_name(one: _Open) -> bool:
    name, value = _field_of(one.card) or "", re.sub(r"[^a-z0-9]", "", one.value.casefold())
    return value != "" and value in re.sub(r"[^a-z0-9]", "", name.casefold())


def _raise_group(
    store: StorageFacade,
    ones: list[_Open],
    before: Collection[str],
    key: ValueKey,
    config: dict[str, Any] | None,
) -> str | None:
    """One question for all of *ones*, values of one rule on one page. Its fingerprint, or
    ``None`` when it could not be raised."""
    rule, ref = ones[0].cards.rule, ones[0].page.ref
    ids = "\0".join(sorted(one.card.record_id for one in ones))
    fingerprint = _fingerprint(key, f"{ref}\0{rule}\0{ids}", before, ())
    question, text, page = _group_words(ones, key, config)
    raised = raise_pending_question(
        _wiki(store) / _PENDING,
        question,
        text,
        entity=f"withheld values, {page}",
        source=f"{_SOURCE}{rule}:{fingerprint}:{_page_mark(key, ref)}",
        fingerprint=fingerprint,
        conflict_type=PRIVACY_GROUP_CONFLICT_TYPE,
    )
    return fingerprint if _was_raised(raised) else None


def asked_count(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion
) -> int:
    """How many values wait for the answer to *question* now, by the private records."""
    asked = f"{ASKED}{question.fingerprint}"
    return sum(
        status == asked
        for _, card in _every_card(store, config)
        for status in card.statuses.values()
    )


def _was_raised(raised: Mapping[str, Any]) -> bool:
    if not raised["ok"]:
        log.warning("privacy: a question could not be raised (%s)", raised["error_code"])
    return bool(raised["ok"])


def _raised_before(store: StorageFacade) -> tuple[set[str], set[str]]:
    """The fingerprints of the questions asked so far, answered or not, and the fields a
    rule was offered for."""
    asked = _privacy_questions(store)
    text = (dir_view(_wiki(store)).files.read(_ARCHIVE) or b"").decode("utf-8", "replace")
    seen = {q.fingerprint for q in asked}
    seen |= {
        line.partition(":")[2].strip()
        for line in text.splitlines()
        if line.startswith("**Fingerprint**:")
    }
    fields = {f"(from {q.source})" for q in asked}
    text = "\n".join([*fields, *(line for line in text.splitlines() if line.startswith("## "))])
    return seen, set(_OFFERED.findall(text))


def _wiki(store: StorageFacade) -> Path:
    return store.directory("wiki")


def _privacy_questions(store: StorageFacade) -> list[PendingQuestion]:
    wiki = _wiki(store)
    if dir_view(wiki).files.meta(_PENDING) is None:
        return []
    questions = parse_pending_questions(wiki / _PENDING)
    return [q for q in questions if q.conflict_type in PRIVACY_CONFLICT_TYPES]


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
    fresh = waiting_since_now()
    put_back(store, config)
    found = list(_open_values(store, config, key, replaced))
    waiting = [
        one
        for one in found
        if one.status.startswith(WAITING) and (one.card.record_id, one.page.ref) not in fresh
    ]
    if waiting:
        _ask_again(waiting)
        found = list(_open_values(store, config, key, replaced))
    if replaced:
        # A question about several values goes on while it has one of them left.
        left = _asked_now(store, config)
        for question in _privacy_questions(store):
            if question.fingerprint in replaced - left and not question.answered:
                resolve_question_by_id(
                    _wiki(store) / _PENDING, question.id, JOINED, agent="librarian"
                )
    _close_carried_out(store, config, key)
    return _raise_due(store, config, key, found)


def _close_carried_out(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey
) -> None:
    """Close the questions the owner has answered and athenaeum could not close, because it was
    stopped. What was left to do of a `private` is done first.

    One that offers a rule stays open unless the value went back: whether the rule was wanted
    is not on record.
    """
    questions = [q for q in _privacy_questions(store) if not q.answered]
    waiting = _asked_now(store, config) if questions else set()
    clears = read_clears(store, key=key) if questions else Clears()
    for question in questions:
        said = _said_to(question, clears)
        if not said or question.fingerprint in waiting:
            continue
        if any(row.outcome == OUTCOME_REVOKED for row in said):
            if question.conflict_type == PRIVACY_RULE_CONFLICT_TYPE:
                continue
            if _private_again(store, config, question, key, _Pointers(store, config)).left:
                continue
        resolve_question_by_id(
            _wiki(store) / _PENDING, question.id, CARRIED_OUT, agent="librarian"
        )


def _open_now(store: StorageFacade, fingerprint: str) -> PendingQuestion | None:
    """The open question with *fingerprint*, as its text is now."""
    return next(
        (
            q
            for q in _privacy_questions(store)
            if q.fingerprint == fingerprint and not q.answered
        ),
        None,
    )


def _raise_due(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey, found: Sequence[_Open]
) -> int:
    """Raise the questions the owner is due for the values *found*; how many.

    A value waits for the owner only while a question in the queue is about it. When its
    question is gone, it is asked about again, unless the owner said that it is private here:
    that stands.
    """
    due: dict[tuple[str, str], list[_Open]] = {}
    before, offered = _raised_before(store)
    clears = read_clears(store, key=key)
    queue = _privacy_questions(store)
    in_queue = {question.fingerprint for question in queue}
    for one in found:
        if one.status.startswith(ASKED) and one.status.removeprefix(ASKED) not in in_queue:
            one.cards.set_statuses(one.card.record_id, {one.page.ref: STATE_UNSURE})
            one.status = STATE_UNSURE
        if one.status not in (STATE_UNSURE, STATE_SINGLE) or one.page.retired:
            continue
        if clears.kept_private(one.page.ref, one.cards.rule, key.of(one.value)):
            one.advance(STATE_MATCHED)
        else:
            due.setdefault((one.cards.rule, one.page.ref), []).append(one)
    groups: dict[tuple[str, str], tuple[PendingQuestion, list[_Open]]] = {}
    cards_now = _with_open_ones(every_cards(store, config, key))
    pointers = _Pointers(store, config)
    for question in queue:
        parts = question.source.split(":")
        if question.answered:
            continue
        ones = [one for one in found if one.status == f"{ASKED}{question.fingerprint}"]
        single = question.conflict_type != PRIVACY_GROUP_CONFLICT_TYPE
        if single and not ones:
            continue
        asked = f"{ASKED}{question.fingerprint}"
        if not _add_those_of_no_page(cards_now, asked, ones, pointers):
            continue
        if single:  # its page may have another name now, or be another page
            _reword(store, question, ones, key, config)
            continue
        if ones:  # its page may have another name now
            _reword(store, question, ones, key, config)
        if len(parts) == 4:
            groups[parts[1], parts[3]] = question, ones
    if not due:
        return 0
    raised = 0
    is_open = {question.fingerprint for question in queue if not question.answered}
    for (rule, ref), ones in due.items():
        # One question for every spelling of an address.
        about = {
            one.card.record_id: _fingerprint(key, f"{ref}\0{key.of(one.value)}", before, is_open)
            for one in ones
        }
        together = [one for one in ones if one.status == STATE_UNSURE]
        values = {about[one.card.record_id] for one in together} - is_open
        joined = None
        if together and (group := groups.get((rule, _page_mark(key, ref)))) is not None:
            # The question says so first: an answer to what it said before cannot cover them.
            current = _open_now(store, group[0].fingerprint)
            if current is None or not _reword(
                store, current, [*group[1], *together], key, config
            ):
                continue
            joined = current.fingerprint
        if joined is None and len(values) > _MOST_SINGLE:
            joined = _raise_group(store, together, before, key, config)
            if joined is None:
                continue
            raised += 1
        if joined is not None:
            for one in together:
                one.advance(f"{ASKED}{joined}")
            ones = [one for one in ones if one.status == STATE_SINGLE]
        for one in ones:
            fingerprint = about[one.card.record_id]
            if fingerprint not in is_open:
                same = [o for o in ones if about[o.card.record_id] == fingerprint]
                if not _raise_question(store, same, fingerprint, offered, key, config):
                    continue
                is_open.add(fingerprint)
                raised += 1
            one.advance(f"{ASKED}{fingerprint}")
    if raised:
        log.info("privacy: %d question(s) about withheld values raised", raised)
    return raised


def unasked_count(store: StorageFacade, config: dict[str, Any] | None) -> tuple[int, int]:
    """How many values wait behind a pointer on a page while no question in the queue is about
    them, and how many wait for the next run to read an answer that is in the queue file.
    Reads only. A run leaves none of the first."""
    pointers = _Pointers(store, config)
    in_queue = {q.fingerprint: q.answered for q in _privacy_questions(store)}
    count = unread = 0
    for _, card in _every_card(store, config):
        for ref, status in card.statuses.items():
            if not _undecided(status) or status.startswith(WAITING):
                continue
            if status.startswith(ASKED) and status.removeprefix(ASKED) in in_queue:
                unread += in_queue[status.removeprefix(ASKED)]
                continue
            pages = pointers.carriers(card.record_id, [ref])
            count += any(not page.retired for page in pages.values())
    return count, unread


def short_names(
    store: StorageFacade, config: dict[str, Any] | None
) -> list[tuple[str, str]]:
    """``(name, uid)`` of each page whose name lost a flagged value when it was made and that
    nobody has renamed since. The uid is empty when the page has none."""
    return sorted((page.title, page.uid) for page in _Pointers(store, config).with_short_names())


def rename_command(uid: str) -> str:
    """How the owner gives the page *uid* another name."""
    return f'`athenaeum entity rename --uid {uid} --name "..." --reslug --apply`'


def _short_name_words(ones: Iterable[_Open], config: dict[str, Any] | None) -> str:
    """What the question about *ones* says when the name of their page was shortened."""
    pages = {one.page.ref: one for one in ones if one.page.shortened}
    said = ""
    for _, one in sorted(pages.items()):
        page, title = one.page, " ".join(one.page.title.split())
        if not _page_words(page, one.value, config).startswith(title):
            continue  # somebody put a value into it since
        how = f": {rename_command(page.uid)}" if _SHOWN_UID.fullmatch(page.uid) else ""
        said += (
            f' The name of the page was shortened to "{title}", because a '
            f"privacy rule flagged a part of it. If that part belongs there, list it in "
            f"wiki/_pii-allowlist.yml and rename the page{how}."
        )
    return said


def _asked_now(store: StorageFacade, config: dict[str, Any] | None) -> set[str]:
    """The fingerprints of the questions some value waits for."""
    return {
        status.removeprefix(ASKED)
        for _, card in _every_card(store, config)
        for status in card.statuses.values()
        if status.startswith(ASKED)
    }


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def settle_question(
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    answer: str,
    *,
    actor: Mapping[str, Any] | None = None,
    ask_now: bool = False,
) -> tuple[str, str]:
    """Apply the owner's *answer* to *question*: what became of it, and what happened.

    ``applied``; ``held`` when it cannot be done now; ``refused`` when it is no answer, or
    *actor* may not give it; ``forbidden`` when this process may not use the private records;
    ``stale`` when ``not private`` or ``approve`` answers a question that does not say, word
    for word, what the records and pages make of it now. All but the first leave everything
    private and the question open.
    Doing it twice is the same as once: the recorded decision is written first, then the
    cards, and a rule last, after everything it needs was checked. With *ask_now* the answer
    ``one by one`` raises the single questions here, and not in the next run.
    """
    if answer in CLOSED_BY_A_RUN:
        done = _is_carried_out if answer == CARRIED_OUT else settled_before
        if done(store, config, question):
            return "applied", answer
        return "refused", "the value is still to be decided about"
    if not _MARK.fullmatch(question.fingerprint):
        return "stale", (
            "the question has lost its fingerprint line, so nobody knows which value it is about. "
            "Delete it from wiki/_pending_questions.md; the next run asks again"
        )
    verdict = read_privacy_verdict(question.conflict_type, answer)
    if verdict is None:
        words = privacy_verdicts(question.conflict_type)
        return "refused", "answer with one of: " + ", ".join(words)
    try:
        if verdict == ONE_BY_ONE_VERDICT:
            return _take_apart(store, config, question, ask_now=ask_now)
        rule: _NewRule | None = None
        if verdict == RULE_VERDICT:
            allowed = acts.authorize_recorded(
                "ingest-answers",
                actor,
                config=config,
                store=store,
                decision_type=PRIVACY_RULE_CONFLICT_TYPE,
            )
            if not allowed.allowed:
                return "refused", f"this actor may not add a privacy rule ({allowed.message})"
            rule = _new_rule(store, question)
            if rule.why_not:
                return "held", rule.why_not
        outcome, detail = _settle(
            store,
            config,
            question,
            private=verdict != NOT_PRIVATE_VERDICT,
            as_shown=verdict in (NOT_PRIVATE_VERDICT, RULE_VERDICT),
        )
        if outcome != "applied" or rule is None:
            return outcome, detail
        why, added = _write_rule(rule)
        return ("held", why) if why else ("applied", f"{added}{detail}")
    except PrivacyRuleError as exc:
        return "held", f"the rule does not fit the other settings: {exc}"
    except ConfigFileError:
        raise
    except AccessDenied:
        return "forbidden", "this caller may not use the private records"
    except READ_ERRORS as exc:
        return "held", f"the private records could not be used ({type(exc).__name__})"


def settled_before(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion
) -> bool:
    """Whether no value waits for the answer to *question* any more, as far as the records
    can be read. Its text may have been changed, so this gives no right to anything."""
    asked = f"{ASKED}{question.fingerprint}"
    if not _MARK.fullmatch(question.fingerprint):
        return False
    try:
        every = list(every_cards(store, config, _key_or_none_needed(store, config)))
        return any(cards.any() for cards in every) and not any(
            asked in card.statuses.values() for cards in every for card in cards.with_open_ones()
        )
    except READ_ERRORS:
        return False


def _is_carried_out(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion
) -> bool:
    """Whether the owner answered *question*, by the sealed rows, and no value waits for it."""
    try:
        said = _said_to(question, read_clears(store, key=stored_key(store, config)))
        return bool(said) and question.fingerprint not in _asked_now(store, config)
    except READ_ERRORS:
        return False


def withdrawn_rightly(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion
) -> bool:
    """Whether every page with a value *question* is about was retired, or is gone."""
    key = stored_key(store, config)
    if key is None:
        return False
    asked = f"{ASKED}{question.fingerprint}"
    return all(
        one.page.retired
        for one in _open_values(store, config, key, set())
        if one.status == asked
    )


def _settle(
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    *,
    private: bool,
    as_shown: bool,
) -> tuple[str, str]:
    """Record the answer. *as_shown*: only when the question says what it has to."""
    key = stored_key(store, config)
    if key is None:
        return "held", "the key of the value hashes is missing"
    asked = f"{ASKED}{question.fingerprint}"
    # Follows the pointer first, for a page that was merged since the last run.
    pointers = _Pointers(store, config)  # one reading of the pages for the whole answer
    values = _open_values(store, config, key, set(), pointers)
    found = [one for one in values if one.status == asked]
    every = list(every_cards(store, config, key))
    if not _add_those_of_no_page(_with_open_ones(every), asked, found, pointers):
        return "held", "the private record of the value cannot be read"
    if not found:
        if not _own_record(every, question):
            return "held", "the private record of the value cannot be read"
        return _settled_already(store, config, question, key, pointers, private=private)
    if as_shown and not _shows(question, found, key, config):
        _reword(store, question, found, key, config)
        now = _open_now(store, question.fingerprint)
        if now is None or not _shows(now, found, key, config):
            return "stale", (
                "the question was changed in the queue file and cannot be put right. Delete it "
                "from wiki/_pending_questions.md; the next run asks again"
            )
        return "stale", (
            "the question did not say what it is about now, for example another page; it is "
            "open and up to date now, so read it again"
        )
    _say(store, config, every, key, found, question.fingerprint, private=private)
    for one in found:
        one.advance(STATE_MATCHED if private else STATE_OWNER_SAID)
    if private:
        taken = _private_again(store, config, question, key, pointers)
        if taken.left:
            return "held", taken.said()
        off = f"; {taken.said()}" if taken.count or taken.stuck else ""
        return "applied", f"the value stays off the page{off}"
    # From here on the answer is recorded, so it is applied whatever happens. The next run does
    # what is left of it.
    said = {(one.card.record_id, one.page.ref) for one in found}
    try:
        done = put_back(store, config, said, pointers)
    except Exception as exc:  # noqa: BLE001 - said to the owner below, value by value
        log.warning("privacy: an answer is not carried out yet (%s)", type(exc).__name__)
        done = {}
    return "applied", _what_happened(store, found, done) + _name_stays(found)


def _settled_already(
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    key: ValueKey,
    pointers: _Pointers,
    *,
    private: bool,
) -> tuple[str, str]:
    """The answer to a *question* no value waits for: an earlier answer was written down, and
    athenaeum was stopped before it could close the question."""
    said = _said_to(question, read_clears(store, key=key))
    if not private:
        if any(row.outcome == OUTCOME_REVOKED for row in said):
            return "refused", (
                "nothing was changed: you answered `private` to this question before, and the "
                "value stays off the page"
            )
        return "applied", "it was settled before"
    taken = _private_again(store, config, question, key, pointers)
    if taken.left:
        return "held", taken.said()
    if taken.count or taken.stuck:
        return "applied", taken.said()
    if any(row.outcome == OUTCOME_CLEAR for row in said):
        if taken.not_there:
            return "applied", (
                "written down for later notes. The value was not on the page: its pointer "
                "stands there, so there was nothing to take off"
            )
        return "applied", (
            "written down for later notes. The privacy rules do not find the value on the page "
            "now, so nothing was taken off it: look at the page yourself"
        )
    return "applied", "the value is off the page already: it was settled before"


def _said_to(question: PendingQuestion, clears: Clears) -> list[Clear]:
    """What the owner said to *question*, as it stands: one row for each value, page and rule."""
    return [
        row
        for row in clears
        if row.by == BY_OPERATOR
        and row.question == question.fingerprint
        and _MARK.fullmatch(question.fingerprint)
    ]


@dataclass
class _Taken:
    """What :func:`_private_again` did: how many values it took off, on how many pages one is
    left because the page could not be changed now, and how many are where no pointer can
    stand, such as the name of a page."""

    count: int = 0
    left: int = 0
    stuck: int = 0
    #: The pointer of every value taken back still stands on its page.
    not_there: bool = False

    def said(self) -> str:
        if self.left:
            return (
                "written down, but the page could not be changed now, so the value is still on "
                "it. The next run takes it off"
            )
        said = []
        if self.count:
            said.append(f"{self.count} value(s) that stood on the page are off it again")
        if self.stuck:
            said.append(
                f"{self.stuck} value(s) are still in the name of the page or in a field that "
                "athenaeum does not change: take them out there yourself"
            )
        return "; ".join(said)


def _private_again(
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    key: ValueKey,
    pointers: _Pointers,
) -> _Taken:
    """Make private what an earlier answer to *question* let back, and take it off its page.

    The rows of that answer say which values on which pages. They are taken back first, so a
    run that finds the question open finishes what is left (:func:`_close_carried_out`).
    """
    said = _said_to(question, read_clears(store, key=key))
    return take_back(store, config, said, key, pointers)


def take_back(
    store: StorageFacade,
    config: dict[str, Any] | None,
    said: Sequence[Clear],
    key: ValueKey,
    pointers: _Pointers | None = None,
) -> _Taken:
    """Make private the values of the operator's rows *said*, each on its page.

    A row that clears gets a ``revoked`` row after it; it keeps ``from``, so that the pages
    an answer was carried between stay known. Then a value that was to go back waits no
    longer, and last it leaves its page. A stop in between leaves the value on the page or
    in its record, and calling this again with the same rows finishes it.
    """
    pointers = pointers or _Pointers(store, config)
    revoked = [
        replace(row, outcome=OUTCOME_REVOKED, at="")
        for row in said
        if row.outcome == OUTCOME_CLEAR
    ]
    append_clears(store, revoked, key=key)
    pointed: set[tuple[str, str, str]] = set()
    for cards, card in _with_open_ones(every_cards(store, config, key)):
        value = cards.value_of(card.record_id)
        if value is not None:
            pointed.update(
                (row.page, row.rule, row.key)
                for row in said
                if row.rule == cards.rule
                and row.key == key.of(value)
                and pointers.stands(card.record_id, row.page)
            )
        for page, status in card.statuses.items():
            if status in (STATE_OWNER_SAID, STATE_NO_PLACE) and any(
                row.page == page and row.rule == cards.rule for row in said
            ):
                value = cards.value_of(card.record_id)
                keys = {row.key for row in said if row.page == page and row.rule == cards.rule}
                if value is not None and key.of(value) in keys:
                    cards.set_statuses(card.record_id, {page: STATE_MATCHED})
    cleared = [row for row in said if row.outcome == OUTCOME_CLEAR]
    taken = _Taken(not_there=all((r.page, r.rule, r.key) in pointed for r in cleared))
    for ref in sorted({row.page for row in said}):
        page = pointers.page(ref)
        keys = {row.key for row in said if row.page == ref}
        if page is not None:
            off = _take_off(store, config, page, keys, key)
            if off is None:
                taken.left += 1
            else:
                taken.count, taken.stuck = taken.count + off[0], taken.stuck + off[1]
    return taken


def page_pointers(store: StorageFacade, config: dict[str, Any] | None) -> _Pointers:
    """The pages and the pointers on them, read when asked for (``.page(ref)``)."""
    return _Pointers(store, config)


def name_tells(name: str, value: str, config: dict[str, Any] | None) -> bool:
    """Whether the *name* of a field or file may not be shown beside *value*."""
    return _tells(name, value, config)


def values_on_page(
    config: dict[str, Any] | None, text: str, key: ValueKey
) -> dict[str, tuple[str, str]]:
    """What the privacy rules can find in the page *text*: ``{hash: (value, detector)}``.

    A value that was a whole frontmatter field is decided about as a whole, so each field
    and item is looked at as it is too; its detector is then ``""`` and the name of the
    field stands in front of it: ``field:<name>``.
    """
    found: dict[str, tuple[str, str]] = {}
    for hit in detect(active_rules(config), text):
        if hit.span is not None:
            value = text[slice(*hit.span)]
            found.setdefault(key.of(value), (value, hit.detector))
    meta = parse_frontmatter(text)[0]
    for name, value in field_values(meta if isinstance(meta, dict) else {}):
        found.setdefault(key.of(value), (value, f"field:{name}"))
    return found


#: How often a page is read again because another process changed it meanwhile.
_PAGE_TRIES = 5


def _take_off(
    store: StorageFacade,
    config: dict[str, Any] | None,
    page: _Page,
    keys: Collection[str],
    key: ValueKey,
) -> tuple[int, int] | None:
    """Take the values with the hashes *keys*, which are on record as private, off *page*: a
    pointer stands for each, as when a note brings one. How many are off, and how many are in
    a place where none can stand; ``None`` when it failed."""

    wanted = set(keys)

    def there(text: str) -> set[str]:
        return values_on_page(config, text, key).keys() & wanted

    try:
        for _ in range(_PAGE_TRIES):
            found = store.pages.meta(page.name, location=page.location)
            if found is None:
                return 0, 0
            text = store.pages.read(page.name, location=page.location).decode("utf-8")
            wanted |= _keep_fields_private(store, config, page.ref, text, wanted, key)
            before = there(text)
            if not before:
                return 0, 0
            meta, body = parse_frontmatter(text)
            with deciding(None, config, None):
                changed, new_body = settle_note(
                    meta,
                    body,
                    store=store,
                    page=page.ref,
                    page_type=page.page_type,
                    page_name=page.title or None,
                    source_ref=f"wiki/{page.name}",
                    only_private=True,
                )
            head = text[: len(text) - len(body)]
            if changed != meta:
                head = render_frontmatter(changed) + "\n"
            new = head + new_body
            try:
                if new != text:
                    store.pages.put(
                        page.name, new.encode("utf-8"), expect=found.version, location=page.location
                    )
            except ConflictError:
                continue
            after = there(new)
            return len(before - after), len(after)
    except ConfigFileError:
        raise
    except (*READ_ERRORS, UndecidedText) as exc:
        log.warning("privacy: a value is not off its page yet (%s)", type(exc).__name__)
    return None


def _keep_fields_private(
    store: StorageFacade,
    config: dict[str, Any] | None,
    ref: str,
    text: str,
    keys: Collection[str],
    key: ValueKey,
) -> set[str]:
    """Put on record as private every whole field of the page *ref* that has one of the values
    *keys* among other words, and return their hashes: what a rule flags in a field leaves
    with the whole field, and is looked up as the whole."""
    rules = {rule.name: rule for rule in active_rules(config)}
    meta = parse_frontmatter(text)[0]
    clears = read_clears(store, key=key)
    rows, wholes = [], set()
    for name, value in field_values(meta if isinstance(meta, dict) else {}):
        hashed = key.of(value)
        if hashed in keys or not may_be_private(name.partition(".")[0]):
            continue
        for hit in detect(tuple(rules.values()), value):
            if hit.span is None or key.of(value[slice(*hit.span)]) not in keys:
                continue
            wholes.add(hashed)
            if not clears.kept_private(ref, hit.rule, hashed):
                rev = rule_revision(rules[hit.rule])
                rows.append(
                    Clear(ref, hit.rule, rev, hashed, by=BY_OPERATOR, outcome=OUTCOME_REVOKED)
                )
    append_clears(store, {row.slot: row for row in rows}.values(), key=key)
    return wholes


def _what_happened(
    store: StorageFacade, found: Iterable[_Open], done: Mapping[tuple[str, str], str]
) -> str:
    """What the owner is told about each of the values *found*. None is left out."""
    outcomes: Counter[str] = Counter()
    for one in found:
        outcome = done.get((one.card.record_id, one.page.ref))
        outcomes[outcome or _as_it_is(store, one)] += 1
    if len(outcomes) == 1:
        return WHAT_HAPPENED[next(iter(outcomes))]
    everything = sum(outcomes.values())
    return "; ".join(
        f"{outcomes[each]} of {everything} values: {words}"
        for each, words in WHAT_HAPPENED.items()
        if outcomes[each]
    )


def _as_it_is(store: StorageFacade, one: _Open) -> str:
    """What became of a value this answer did not come to: another process was faster, its
    record was changed or cannot be read, or something failed."""
    try:
        if one.page.name and is_back(
            store, one.page.name, one.page.location, one.card, one.value
        ):
            return BACK
        card = one.cards.card(one.card.record_id)
        if card is None:
            return NO_VALUE
        return BUSY if card.status(one.page.ref) == STATE_OWNER_SAID else CHANGED
    except READ_ERRORS as exc:
        log.warning("privacy: what became of a value is not known (%s)", type(exc).__name__)
        return CHANGED


def _say(
    store: StorageFacade,
    config: dict[str, Any] | None,
    every: Iterable[Cards],
    key: ValueKey,
    found: Iterable[_Open],
    question: str,
    *,
    private: bool,
) -> None:
    """Write down what the owner says of the values *found*, each for its page, in answer to
    the question with the fingerprint *question*."""
    every = list(every)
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
                question=question,
            )
            rows[row.slot] = row
    for one in found:  # before anything is recorded: an answer is applied whole or not at all
        one.cards.check_writable(one.card.record_id)
    append_clears(store, rows.values(), key=key)


def _name_stays(ones: Iterable[_Open]) -> str:
    """What to do about the name of a page when a value was let back on it."""
    uids = sorted({one.page.uid for one in ones if one.page.shortened})
    commands = " and ".join(rename_command(u) for u in uids if _SHOWN_UID.fullmatch(u))
    if not uids:
        return ""
    how = f" with {commands}" if commands else ""
    return (
        ". The name of the page stays shortened: to have the value in it, list it in "
        f"wiki/_pii-allowlist.yml and rename the page{how}"
    )


def _with_open_ones(every: Iterable[Cards]) -> list[tuple[Cards, Card]]:
    return [(cards, card) for cards in every for card in cards.with_open_ones()]


def _add_those_of_no_page(
    every: Iterable[tuple[Cards, Card]], asked: str, found: list[_Open], pointers: _Pointers
) -> bool:
    """Add to *found* the values with the status *asked* whose page has no pointer to them, or
    is gone; it may come back. ``False`` when one cannot be read."""
    there = {(one.card.record_id, one.page.ref) for one in found}
    for cards, card in every:
        for page, status in card.statuses.items():
            if status != asked or (card.record_id, page) in there:
                continue
            value = cards.value_of(card.record_id)
            if value is None:
                return False
            there_now = pointers.named(page) or _Page(page, "", None, "")
            found.append(_Open(cards, card, there_now, asked, value))
    return True


def _own_record(every: Iterable[Cards], question: PendingQuestion) -> bool:
    """Whether the record *question* names is there or was. A question about several names none."""
    if question.conflict_type == PRIVACY_GROUP_CONFLICT_TYPE:
        return any(cards.any() for cards in every)
    record_id = (question.source.split(":") + ["", ""])[2]
    return any(cards.had(record_id) for cards in every)


def _rule_name(field: str) -> str:
    return field.replace("_", "-")


def _rule_file(field: str) -> str:
    return f"privacy-rules/{_rule_name(field)}.yaml"


@dataclass(frozen=True)
class _NewRule:
    """The rule a question offers. Without *text* there is nothing to write."""

    field: str = ""
    path: str = ""
    text: str = ""
    why_not: str = ""
    root: Path | None = None


def _new_rule(store: StorageFacade, question: PendingQuestion) -> _NewRule:
    """The rule *question* offers, checked with all settings; nothing is written.

    It is made here from the name of the field and the settings, so nothing a note or a model
    wrote is in it. One bad rule file would stop every command.
    """
    parts = question.source.split(":")
    if len(parts) != 4 or not _FIELD_NAME.fullmatch(parts[3]):
        return _NewRule(why_not="the question does not name a field")
    field, path = parts[3], _rule_file(parts[3])
    root = store.directory()
    config = load_config(root)  # as it is now, not as it was when the run began
    if any(field in rule.fields for rule in active_rules(config)):
        return _NewRule(field=field)
    if any(rule.name == _rule_name(field) for rule in active_rules(config)):
        # A written rule takes the place of the shipped one of that name.
        return _NewRule(why_not=f"there is a rule named {_rule_name(field)} already")
    of_rule = next((r for r in active_rules(config) if r.name == parts[1]), None)
    if of_rule is None:
        return _NewRule(why_not=f"rule {parts[1]} is not in the settings any more")
    location = named_location(of_rule, config)
    if location is None:
        return _NewRule(
            why_not="name a private location for these values in the settings first"
        )
    if dir_view(root).files.meta(path) is not None:
        return _NewRule(why_not=f"{path} is there already; nothing was changed")
    rule = {
        "name": _rule_name(field),
        "description": f"The frontmatter field `{field}` of a page, whatever it says.",
        "to": {"field": field, "in": location},
    }
    with_rule = copy.deepcopy(config)
    block = with_rule.setdefault("privacy", {})
    block["rules"] = [*(block.get("rules") or []), rule]
    configured_routes(with_rule)
    text = yaml.safe_dump(rule, sort_keys=False, allow_unicode=True)
    return _NewRule(field, path, text, root=root)


def _write_rule(rule: _NewRule) -> tuple[str, str]:
    """Write *rule*: ``(why not, what was done)``. A file that is there is never changed."""
    if rule.root is None:
        return "", f"a privacy rule for `{rule.field}` is there already; "
    try:
        files = dir_view(rule.root).files
        files.put(rule.path, rule.text.encode("utf-8"), expect=None)
        note_settings(rule.root)  # so the rule is missed if its file is ever lost
    except (ConflictError, OSError) as exc:
        return f"{rule.path} could not be written ({type(exc).__name__}); answer again", ""
    return "", f"added {rule.path}; "


def _take_apart(
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    *,
    ask_now: bool,
) -> tuple[str, str]:
    """Let every value of *question* have a question of its own."""
    key = stored_key(store, config)
    if key is None:
        return "held", "the key of the value hashes is missing"
    asked = f"{ASKED}{question.fingerprint}"
    count = 0
    for cards, card in list(_every_card(store, config)):
        pages = [page for page, status in card.statuses.items() if status == asked]
        for page in pages:
            cards.advance(card.record_id, page, STATE_SINGLE)
        count += len(pages)
    if ask_now:
        _raise_due(store, config, key, list(_open_values(store, config, key, set())))
        return "applied", f"{count} value(s) have a question each now"
    return "applied", f"{count} value(s) get a question each in the next run"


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
    """The answers ``not private`` that wait, because the page or its pointer is away, or could
    not be changed. Reads only."""
    pointers = _Pointers(store, config)
    for cards, card in _every_card(store, config):
        refs = [page for page, status in card.statuses.items() if status == STATE_OWNER_SAID]
        value = cards.value_of(card.record_id) if refs else None
        for page in refs:
            there = page in pointers.carriers(card.record_id, [page])
            shown = UNNAMED_PAGE if value is None else shown_page(page, [value])
            yield PutBack(cards.rule, cards.location, card.record_id, page, there, shown)


def _owner_let(
    clears: Clears | None, rule: str, page: str, key: ValueKey | None, value: str
) -> bool:
    """Whether the clears ledger has a person's word that *value* may stand on *page*."""
    if clears is None or key is None:
        return False
    row = clears.last(page, rule, key.of(value))
    return row is not None and (row.by, row.outcome) == (BY_OPERATOR, OUTCOME_CLEAR)


#: What the name of a suspect file has in it.
SUSPECTS_FOLDER = "/_attribution/suspects/"
#: The page or the card was changed by another process, and the value is not on the page.
CHANGED = "changed"
#: What the owner is told about a value that was to go back.
WHAT_HAPPENED = {
    BACK: "the value is back on the page",
    NO_POINTER: (
        "written down, but its pointer is on no page any more, so there is no place to put it "
        "back; the value stays in its private record"
    ),
    NO_VALUE: "written down, but the private record of the value cannot be read now",
    HELD_AGAIN: (
        "written down, but another rule or setting still keeps the value off the page"
    ),
    BUSY: (
        "written down, but the page could not be changed now; the next run puts the value back"
    ),
    CHANGED: (
        "written down, but the page or the private record was changed at that moment and the "
        "value is not back; look at the page and at the open questions"
    ),
}


def put_back(
    store: StorageFacade,
    config: dict[str, Any] | None,
    only: Collection[tuple[str, str]] | None = None,
    pointers: _Pointers | None = None,
) -> dict[tuple[str, str], str]:
    """Put back what a person said may stand on its page: ``{(record id, page): outcome}``.

    That is what the private card says (:data:`~athenaeum.storage.STATE_OWNER_SAID`). The
    clears ledger has to agree, but a row in it puts nothing back by itself.

    *only* these, else every one. When the pointer went to another page with a merge or a
    split, the card says so. A page it came to in another way gets a question of its own. So
    does a value whose answer the ledger does not have any more, when every one is put back.

    First all values go back, then the records nobody needs are removed
    (:func:`_remove_returned`), so that the pages are read once for it. An error about one
    value stops no other.
    """
    key = stored_key(store, config)
    if key is None:
        return {}
    clears = read_clears(store, key=key)
    pointers = pointers or _Pointers(store, config)
    done: dict[tuple[str, str], str] = {}
    for cards in every_cards(store, config, key):
        for card in cards.with_open_ones():
            try:
                done |= _put_card_back(store, cards, card, only, pointers, clears, key)
            except ConfigFileError:
                raise
            except Exception as exc:  # noqa: BLE001 - the others go on; the next run tries again
                log.warning("privacy: a value is not back yet (%s)", type(exc).__name__)
    counts = Counter(done.values())
    if counts:
        told = ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items()))
        log.info("privacy: values to put back on their page: %s", told)
    _remove_returned(store, config, key)
    return done


def _put_card_back(
    store: StorageFacade,
    cards: Cards,
    card: Card,
    only: Collection[tuple[str, str]] | None,
    pointers: _Pointers,
    clears: Clears | None,
    key: ValueKey,
) -> dict[tuple[str, str], str]:
    """:func:`put_back` for the pages of one *card*."""
    if only is None:
        back = {
            page: STATE_OWNER_SAID
            for page, status in card.statuses.items()
            if status == STATE_NO_PLACE and pointers.carriers(card.record_id, [page])
        }
        if back:  # somebody took the pointer out, and it is on that page or another one now
            cards.set_statuses(card.record_id, back)
            card = card.with_statuses(back)
    wanted = {
        page
        for page, status in card.statuses.items()
        if status == STATE_OWNER_SAID and (only is None or (card.record_id, page) in only)
    }
    value = cards.value_of(card.record_id) if wanted else None
    if value is None:
        return {(card.record_id, ref): NO_VALUE for ref in wanted}
    now = _followed(cards, card, pointers)
    done = {(card.record_id, ref): NO_POINTER for ref in wanted - set(now.statuses)}
    for ref, status in now.statuses.items():
        if status != STATE_OWNER_SAID or (ref in card.statuses and ref not in wanted):
            continue
        if not _owner_let(clears, cards.rule, ref, key, value):
            if only is None:
                revoked = clears is not None and clears.kept_private(
                    ref, cards.rule, key.of(value)
                )
                after = STATE_MATCHED if revoked else STATE_UNSURE
                cards.set_statuses(card.record_id, {ref: after})
            continue
        page = pointers.carriers(card.record_id, [ref]).get(ref) or pointers.page(ref)
        done[card.record_id, ref] = NO_POINTER if page is None else put_value_back(
            store, cards, card.record_id, page=ref, name=page.name, location=page.location
        )
        if only is None and page is not None and done[card.record_id, ref] == NO_POINTER:
            cards.set_statuses(card.record_id, {ref: STATE_NO_PLACE})
            log.warning(
                "privacy: a value you called not private is not on page %s, nor is its pointer: "
                "somebody took it out. It stays in its private record, and nothing waits for it",
                shown_page(ref, [value]),
            )
    return done


def _remove_returned(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey
) -> None:
    """Remove the records whose value is back on every page and that nothing points to.

    One that another page has the pointer to stays, and that page gets a question, so that no
    value waits behind a pointer without one. What cannot be removed now, the next run removes.
    """
    try:
        left = {
            (cards.rule, card.record_id): cards
            for cards in every_cards(store, config, key)
            for card in cards.returned()
        }
        found = PointedTo(store).by_card() if left else None
        if found is None:
            return
        needed = _needed(left, found)
        by_cards: dict[int, tuple[Cards, list[str]]] = {}
        for (rule, record_id), cards in left.items():
            if (rule, record_id) not in needed:
                by_cards.setdefault(id(cards), (cards, []))[1].append(record_id)
        for cards, record_ids in by_cards.values():  # at once: nothing may be written between
            try:
                cards.remove(record_ids)
            except READ_ERRORS as exc:
                log.info("privacy: records are removed later (%s)", type(exc).__name__)
        if not needed:
            return
        pages = _Pointers(store, config)
        for one in needed:
            keep = False
            for location, namespace, name in found.get(one, ()):
                if SUSPECTS_FOLDER in f"/{name}":
                    keep = True  # until the suspect is placed (athenaeum#4517)
                read = (
                    pages._read(location, name)
                    if namespace == "pages" and (location, name) in pages.files
                    else None
                )
                if read is None:
                    continue
                whole = pointer_pattern().finditer(" ".join(read[1].split()))
                if any(pointer.group(2) == one[1] for pointer in whole):
                    left[one].advance(one[1], read[0].ref, STATE_UNSURE)
                    continue
                keep = True
                log.warning(
                    "privacy: page %s has a pointer that was cut short. Its value stays in its "
                    "private record; put the whole pointer or the value there, or take it out",
                    shown_page(read[0].ref, [left[one].value_of(one[1]) or ""]),
                )
            if keep:
                left[one].keep(one[1])  # it is not looked for on each run
    except ConfigFileError:
        raise
    except Exception as exc:  # noqa: BLE001 - the values are back; the next run removes them
        log.warning("privacy: records are removed later (%s)", type(exc).__name__)


def _needed(
    left: Mapping[tuple[str, str], Cards],
    found: Mapping[tuple[str, str], Collection[tuple[str, str, str]]],
) -> set[tuple[str, str]]:
    """Those of the cards *left* that something has the pointer to, by *found*. One of them
    does not count for that, unless it is needed itself: its value can have a pointer in it."""
    own = {
        (cards.location, "pages", cards.name_of(one[1])): one for one, cards in left.items()
    }
    needed: set[tuple[str, str]] = set()
    more = {one for one in left if set(found.get(one, ())) - own.keys()}
    while more:
        needed |= more
        more = {
            one
            for one in left.keys() - needed
            if any(own.get(at) in needed for at in found.get(one, ()))
        }
    return needed


def values_asked_about(
    store: StorageFacade,
    config: dict[str, Any] | None,
    fingerprint: str,
    allowed: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """The values the question *fingerprint* is about, for an owner who asked to see them, each
    with what a model took it for; empty when it said nothing that can be shown.

    Read as a reader of the page would (:class:`~athenaeum.storage.facade.VaultSpace`), so a
    caller who may not read a location gets nothing from it. *allowed* is one more check, by
    location.
    """
    asked = f"{ASKED}{fingerprint}"
    found: dict[str, str] = {}
    try:
        for cards, card in _every_card(store, config):
            if asked in card.statuses.values() and (allowed is None or allowed(cards.location)):
                value = store.vault.read(cards.rule, card.record_id)
                if value is not None:
                    on = [page for page, status in card.statuses.items() if status == asked]
                    views = [text for page, text in card.seems if page in on]
                    found[value] = next(iter(views), found.get(value, ""))
    except AccessDenied:
        return {}  # this caller may not read the records at all
    return found


def open_counts(store: StorageFacade, config: dict[str, Any] | None) -> Mapping[str, int]:
    """How many withheld values wait for a model (``waiting``), for the owner (``asked``) and
    to go back on their page (``put_back``), counted once for each page."""
    counts = {"waiting": 0, "asked": 0, "put_back": 0}
    for _, card in _every_card(store, config):
        for status in card.statuses.values():
            if status.startswith(WAITING):
                counts["waiting"] += 1
            elif status in (STATE_UNSURE, STATE_SINGLE) or status.startswith(ASKED):
                counts["asked"] += 1
            elif status == STATE_OWNER_SAID:
                counts["put_back"] += 1
    return counts


def _key_or_none_needed(store: StorageFacade, config: dict[str, Any] | None) -> ValueKey:
    """The key, or another where nothing is looked up by value: a store without one is read too."""
    return stored_key(store, config) or ValueKey(hashlib.sha256(b"").digest(), stored=False)


def _every_card(
    store: StorageFacade, config: dict[str, Any] | None
) -> Iterator[tuple[Cards, Card]]:
    for cards in every_cards(store, config, _key_or_none_needed(store, config)):
        for card in cards.with_open_ones():
            yield cards, card
