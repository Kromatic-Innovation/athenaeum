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
answer. ``not private`` is recorded, and :func:`put_back` puts the value back where its
pointer stands (athenaeum#4001). What cannot go back now is tried again on each run. Only a
person's word puts anything back: what a model cleared later waits for
``athenaeum privacy put-back``.

No question, log line or error has a value in it.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import copy
import functools
import hashlib
import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from athenaeum.access import acts
from athenaeum.answers import PendingQuestion, parse_pending_questions, raise_pending_question
from athenaeum.answers import resolve_by_id as resolve_question_by_id
from athenaeum.config_core import ConfigFileError
from athenaeum.decision_framing import (
    NOT_PRIVATE_VERDICT,
    PRIVACY_CONFLICT_TYPES,
    PRIVACY_RULE_CONFLICT_TYPE,
    PRIVACY_VALUE_CONFLICT_TYPE,
    RULE_VERDICT,
    privacy_verdicts,
    read_privacy_verdict,
)
from athenaeum.models import parse_frontmatter, resolve_page_type
from athenaeum.privacy_decide import (
    FIELD,
    NO_REPLY,
    Withheld,
    decide_again,
    waiting_since_now,
)
from athenaeum.privacy_rules import CLEAR, MATCH, PrivacyRuleError, active_rules, detect
from athenaeum.storage import (
    ASKED,
    BACK,
    BUSY,
    BY_LIBRARIAN,
    BY_OPERATOR,
    HELD_AGAIN,
    NO_POINTER,
    NO_VALUE,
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
    Clears,
    ConflictError,
    NotFoundError,
    StorageFacade,
    ValueKey,
    append_clears,
    available_adapters,
    clear_page_ref,
    configured_routes,
    dir_view,
    every_cards,
    load_config,
    named_location,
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
    "awaiting_put_back",
    "open_counts",
    "put_back",
    "put_back_said",
    "review",
    "settled_before",
    "settle_question",
]

log = logging.getLogger(__name__)

_SOURCE = "privacy:"
#: A field a rule can be offered for. Its name is shown and becomes the name of the rule.
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_OFFERED = re.compile(r"\(from privacy:[^:()\s]+:[0-9a-f]{32}:([a-z0-9_-]+)\)")
_PENDING, _ARCHIVE = "_pending_questions.md", "_pending_questions_archive.md"
#: The recorded answer of a question that another one about the same value replaced.
JOINED = "settled by another question about the same value on the same page"


@dataclass(frozen=True)
class PutBack:
    """A value that may stand on *page* again, where the pointer to its card still is.

    The value itself is only in the card: ``Cards.value_of(record_id)``. *said*: a person has
    said so, and not only a model.
    """

    rule: str
    location: str
    record_id: str
    page: str
    said: bool = False
    #: *page* as a list may show it: not with the value in it.
    shown: str = UNNAMED_PAGE


@dataclass(frozen=True)
class _Page:
    """A page others may read that carries a pointer."""

    ref: str
    title: str
    page_type: str | None
    body: str
    location: str = ""
    name: str = ""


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
        return _Page(ref, title, resolve_page_type(meta) or None, body, location, name), text

    @functools.cached_property
    def _all(self) -> dict[str, dict[str, _Page]]:
        found: dict[str, dict[str, _Page]] = {}
        for location, name in self._names:
            read = self._read(location, name)
            if read is not None:
                # A long pointer in the frontmatter is folded over two lines.
                for pointer in pointer_pattern().finditer(" ".join(read[1].split())):
                    found.setdefault(pointer.group(2), {})[read[0].ref] = read[0]
        return found

    def page(self, ref: str) -> _Page | None:
        """The page *ref*, with the pointer or not."""
        for location, name in self._names:
            file_stem = name.rpartition("/")[2].removesuffix(".md")
            if file_stem.startswith(ref.removeprefix("name:")):
                read = self._read(location, name)
                if read is not None and read[0].ref == ref:
                    return read[0]
        for location, name in self._names:  # a file of another name than its uid
            read = self._read(location, name)
            if read is not None and read[0].ref == ref:
                return read[0]
        return None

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
        in_front = "".join(
            f"\n\n{name}: {one.card.pointer}" for one in ones if (name := _field_of(one.card))
        )
        body, withheld = _with_values(page.body + in_front, ones)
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


def _field_of(card: Card) -> str | None:
    """The frontmatter field the value of *card* is, when it is a whole one."""
    name = card.rule_field.removeprefix(FIELD)
    return name if name != card.rule_field else None


def _field_to_offer(one: _Open, offered: set[str], config: dict[str, Any] | None) -> str | None:
    """The field of *one* when the question about it can offer a rule.

    Once for a field: after that only the value is asked about. Not when the name could tell
    something of the value, nor when no setting names a private location the rule could use.
    """
    name = _field_of(one.card)
    if name is None or name in offered or not _FIELD_NAME.fullmatch(name):
        return None
    of_rule = next(r for r in active_rules(config) if r.name == one.cards.rule)
    if named_location(of_rule, config) is None:
        return None
    known = {field for rule in active_rules(config) for field in rule.fields}
    if name in known or _rule_name(name) in {rule.name for rule in active_rules(config)}:
        return None
    if _squeezed(name) in _squeezed(one.value):
        return None
    return None if any(detect(active_rules(config), name)) else name


def _raise_question(
    store: StorageFacade,
    one: _Open,
    fingerprint: str,
    offered: set[str],
    config: dict[str, Any] | None,
) -> bool:
    pending = _wiki(store) / _PENDING
    page = _page_words(one.page, one.value, config)
    source = f"{_SOURCE}{one.cards.rule}:{one.card.record_id}"
    field = _field_to_offer(one, offered, config)
    if field is not None:
        offered.add(field)
        raised = raise_pending_question(
            pending,
            f"Is the frontmatter field `{field}` private on every page? It was on the page "
            f"{page}. (rule {one.cards.rule})",
            f"The librarian took the field `{field}` off the page {page} because it holds "
            f"something rule {one.cards.rule} may describe. A pointer stands in its place. "
            "Read the page with include_sensitive=true to see the value.\n"
            f"Answer `approve`: a new privacy rule keeps `{field}` private when a note brings "
            f"it in, on every page type. Its file is `{_rule_file(field)}`. This value stays "
            "private.\n"
            "Answer `reject`: no rule is added. This value stays private.\n"
            "Answer `not private`: no rule is added, and the value goes back where its "
            "pointer stands on this page.\n"
            "Without an answer no rule is added and the value stays private.",
            entity=f"withheld field, {page}",
            source=f"{source}:{field}",
            fingerprint=fingerprint,
            conflict_type=PRIVACY_RULE_CONFLICT_TYPE,
        )
        return _was_raised(raised)
    kind = f"rule {one.cards.rule}, {_field_words(one.card)}"
    raised = raise_pending_question(
        pending,
        f"Is the value kept off the page {page} private? ({kind})",
        f"The librarian took a value off the page {page} because it may be private ({kind}), "
        "and no model could tell for sure. A pointer stands in its place. Read the page with "
        "include_sensitive=true to see the value.\n"
        "Answer `private`: the value stays off this page, and nobody asks again.\n"
        "Answer `not private`: the value goes back where its pointer stands on this page.\n"
        "Without an answer the value stays private.",
        entity=f"withheld value, {page}",
        source=source,
        fingerprint=fingerprint,
        conflict_type=PRIVACY_VALUE_CONFLICT_TYPE,
    )
    return _was_raised(raised)


def _field_words(card: Card) -> str:
    name = _field_of(card)
    if name is None:
        return card.rule_field
    return f"field {name}" if _FIELD_NAME.fullmatch(name) else "a frontmatter field"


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
        _ask_again(store, config, key, waiting)
        found = list(_open_values(store, config, key, replaced))
    for question in _privacy_questions(store) if replaced else ():
        if question.fingerprint in replaced and not question.answered:
            resolve_question_by_id(_wiki(store) / _PENDING, question.id, JOINED, agent="librarian")
    unsure = [one for one in found if one.status == STATE_UNSURE]
    before, offered = _raised_before(store) if unsure else (set(), set())
    raised = 0
    for one in unsure:
        fingerprint = _fingerprint(key, one.page.ref, one.value)
        if fingerprint not in before:  # one question for every spelling of an address
            if not _raise_question(store, one, fingerprint, offered, config):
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
    store: StorageFacade,
    config: dict[str, Any] | None,
    question: PendingQuestion,
    answer: str,
    *,
    actor: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Apply the owner's *answer* to *question*: what became of it, and what happened.

    ``applied``; ``held`` when it cannot be done now; ``refused`` when it is no answer, or
    *actor* may not give it. The last two leave everything private and the question open.
    Doing it twice is the same as once: a rule is written first, then the recorded decision,
    then the cards.
    """
    if answer == JOINED:
        return "applied", JOINED
    verdict = read_privacy_verdict(question.conflict_type, answer)
    if verdict is None:
        words = privacy_verdicts(question.conflict_type)
        return "refused", "answer with one of: " + ", ".join(words)
    try:
        added = ""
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
            why, added = _add_rule(store, question)
            if why:
                return "held", why
        outcome, detail = _settle(
            store, config, question, private=verdict != NOT_PRIVATE_VERDICT
        )
        return outcome, f"{added}{detail}"
    except PrivacyRuleError as exc:
        return "held", f"the rule does not fit the other settings: {exc}"
    except ConfigFileError:
        raise
    except READ_ERRORS as exc:
        return "held", f"the private records could not be used ({type(exc).__name__})"


def settled_before(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion
) -> bool:
    """Whether no value waits for the answer to *question* any more, as far as the records
    can be read. Its text may have been changed, so this gives no right to anything."""
    asked = f"{ASKED}{question.fingerprint}"
    try:
        cards = [card for _, card in _every_card(store, config)]
    except READ_ERRORS:
        return False
    return bool(cards) and all(asked not in card.statuses.values() for card in cards)


def _settle(
    store: StorageFacade, config: dict[str, Any] | None, question: PendingQuestion, *, private: bool
) -> tuple[str, str]:
    key = stored_key(store, config)
    if key is None:
        return "held", "the key of the value hashes is missing"
    asked = f"{ASKED}{question.fingerprint}"
    # Follows the pointer first, for a page that was merged since the last run.
    found = [one for one in _open_values(store, config, key, set()) if one.status == asked]
    record_id = (question.source.split(":") + ["", ""])[2]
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
    _say(store, config, every, key, found, private=private)
    for one in found:
        one.advance(STATE_MATCHED if private else STATE_PUT_BACK)
    if private:
        return "applied", "the value stays off the page"
    done = put_back(store, config, {(one.card.record_id, one.page.ref) for one in found})
    words = [WHAT_HAPPENED[outcome] for outcome in dict.fromkeys(done.values())]
    return "applied", "; ".join(words or [WHAT_HAPPENED[BUSY]])


def _say(
    store: StorageFacade,
    config: dict[str, Any] | None,
    every: Iterable[Cards],
    key: ValueKey,
    found: Iterable[_Open],
    *,
    private: bool,
) -> None:
    """Write down what the owner says of the values *found*, each for its page."""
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
            )
            rows[row.slot] = row
    append_clears(store, rows.values())


def _rule_name(field: str) -> str:
    return field.replace("_", "-")


def _rule_file(field: str) -> str:
    return f"privacy-rules/{_rule_name(field)}.yaml"


def _add_rule(store: StorageFacade, question: PendingQuestion) -> tuple[str, str]:
    """Write the rule *question* offers: ``(why not, what was done)``.

    The rule is made here from the name of the field and the settings, so nothing a note or a
    model wrote is in it. All settings are checked with it first: one bad rule file would
    stop every command. A file that is there is never changed.
    """
    parts = question.source.split(":")
    if len(parts) != 4 or not _FIELD_NAME.fullmatch(parts[3]):
        return "the question does not name a field", ""
    field, path = parts[3], _rule_file(parts[3])
    root = store.directory()
    config = load_config(root)  # as it is now, not as it was when the run began
    if any(field in rule.fields for rule in active_rules(config)):
        return "", f"a privacy rule for `{field}` is there already; "
    if any(rule.name == _rule_name(field) for rule in active_rules(config)):
        # A written rule takes the place of the shipped one of that name.
        return f"there is a rule named {_rule_name(field)} already", ""
    of_rule = next((r for r in active_rules(config) if r.name == parts[1]), None)
    if of_rule is None:
        return f"rule {parts[1]} is not in the settings any more", ""
    location = named_location(of_rule, config)
    if location is None:
        return "name a private location for these values in the settings first", ""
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
    try:
        dir_view(root).files.put(path, text.encode("utf-8"), expect=None)
    except ConflictError:
        return f"{path} is there already; nothing was changed", ""
    return "", f"added {path}; "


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
    """The values that may stand on their page again and are still behind a pointer."""
    key = stored_key(store, config)
    clears = None if key is None else read_clears(store)
    for cards, card in _every_card(store, config):
        for page, status in card.statuses.items():
            if status == STATE_PUT_BACK:
                value = None if key is None else cards.value_of(card.record_id)
                said = value is not None and _owner_let(clears, cards.rule, page, key, value)
                shown = UNNAMED_PAGE if value is None else shown_page(page, [value])
                yield PutBack(cards.rule, cards.location, card.record_id, page, said, shown)


def _owner_let(
    clears: Clears | None, rule: str, page: str, key: ValueKey | None, value: str
) -> bool:
    """Whether a person said that *value* may stand on *page*. No word of a model counts."""
    if clears is None or key is None:
        return False
    row = clears.last(page, rule, key.of(value))
    return row is not None and (row.by, row.outcome) == (BY_OPERATOR, OUTCOME_CLEAR)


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
}


def put_back(
    store: StorageFacade,
    config: dict[str, Any] | None,
    only: Collection[tuple[str, str]] | None = None,
) -> dict[tuple[str, str], str]:
    """Put back what a person said may stand on its page: ``{(record id, page): outcome}``.

    *only* these, else every one. A pointer that went to another page with a merge or a split
    is followed when the answer went there too. When the answer did not, the other page gets a
    question of its own.
    """
    key = stored_key(store, config)
    if key is None:
        return {}
    clears = read_clears(store)
    pointers = _Pointers(store, config)
    done: dict[tuple[str, str], str] = {}
    for cards in every_cards(store, config, key):
        for card in cards:
            wanted = [
                page
                for page, status in card.statuses.items()
                if status == STATE_PUT_BACK and (only is None or (card.record_id, page) in only)
            ]
            value = cards.value_of(card.record_id) if wanted else None
            for ref in wanted:
                if value is None:
                    done[card.record_id, ref] = NO_VALUE
                elif _owner_let(clears, cards.rule, ref, key, value):
                    let_on = functools.partial(_owner_let, clears, cards.rule, key=key, value=value)
                    done[card.record_id, ref] = _put_back_one(
                        store, cards, card, ref, pointers, let_on
                    )
    counts = Counter(done.values())
    if counts:
        told = ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items()))
        log.info("privacy: values to put back on their page: %s", told)
    return done


def _put_back_one(
    store: StorageFacade,
    cards: Cards,
    card: Card,
    ref: str,
    pointers: _Pointers,
    let_on: Callable[[str], bool],
) -> str:
    carried = pointers.carriers(card.record_id, [ref])
    targets = [carried[ref]] if ref in carried else []
    if not targets and carried:
        moved: dict[str, str | None] = {ref: None}
        for new, page in carried.items():
            if card.status(new) is None:
                moved[new] = STATE_PUT_BACK if let_on(new) else STATE_UNSURE
            if let_on(new) and card.status(new) in (None, STATE_PUT_BACK):
                targets.append(page)
        cards.set_statuses(card.record_id, moved)
        if not targets:
            return NO_POINTER
    elif not targets:
        there = pointers.page(ref)
        targets = [] if there is None else [there]
    outcomes = [
        put_value_back(
            store,
            cards,
            card.record_id,
            page=page.ref,
            name=page.name,
            location=page.location,
        )
        for page in targets
    ]
    return next((o for o in outcomes if o != BACK), BACK) if outcomes else NO_POINTER


def put_back_said(
    store: StorageFacade, config: dict[str, Any] | None, waiting: Collection[PutBack]
) -> dict[tuple[str, str], str]:
    """Put back *waiting* because the owner says so now, also what only a model cleared."""
    key = stored_key(store, config)
    if key is None:
        return {}
    wanted = {(one.record_id, one.page) for one in waiting}
    every = list(every_cards(store, config, key))
    found = [
        _Open(cards, card, _Page(page, "", None, ""), status, value)
        for cards in every
        for card in cards
        for page, status in card.statuses.items()
        if status == STATE_PUT_BACK and (card.record_id, page) in wanted
        if (value := cards.value_of(card.record_id)) is not None
    ]
    _say(store, config, every, key, found, private=False)
    return put_back(store, config, wanted)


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
