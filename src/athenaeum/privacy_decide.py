# SPDX-License-Identifier: Apache-2.0
"""Match or clear: what happens to a value a privacy rule's detector flagged (athenaeum#3999).

A detector only flags. :func:`settle_text` decides each flagged value of a compiled page:

* **match**: it is what the rule describes. The value goes to the rule's private place and
  a pointer stands in for it on the page;
* **clear**: a person said it is not (:mod:`athenaeum.storage.clears`), or it is the name of
  the page. It stays on the page;
* **unsure**: anything else. It leaves the page too, for its private place, and stays there
  while nobody decides. When a model answered the owner is asked; when none did, a later run
  asks again (:mod:`athenaeum.privacy_questions`, athenaeum#4000).

**A model only takes values off a page. It never lets one stay.** It is asked about values
with no decision yet, in one call per page (:func:`decide_values`), and says of each that it is
a match or that it is not sure. When it found that the page shows a value to be harmless, that
is unsure too, and what it said goes to the owner with the question (:class:`Answer`). No
client, a failed call, a reached budget, a reply that cannot be read, an answer about something
that was not asked, a clears ledger or key that cannot be read: each of these is *unsure*.

The compile reaches the model through a context variable (:func:`deciding`), because the
step sits inside a helper both transports share. Outside such a block no model is asked
and nothing is withheld here; only recorded clears count, and what a setting stores
nowhere is taken out as always.

*Is it this kind of information?* is decided here. *Whose is it?* stays with
:mod:`athenaeum.pii_attribution`, which is asked when a match can be filed.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from athenaeum import contact_patterns, pii, pii_attribution, spend_settings
from athenaeum.clock import now_iso
from athenaeum.models import EntityIndex, TokenUsage, cache_usage_counts
from athenaeum.note_rights import ALL_RIGHTS, NoteRights
from athenaeum.pii_attribution import AttributionContext, raise_key_refusal
from athenaeum.privacy_rules import (
    CLEAR,
    MATCH,
    SCRUBBED_DETECTORS,
    UNSURE,
    PrivacyRule,
    active_rules,
    awake_rules,
    default_rule,
    is_adapter_id,
    may_be_private,
)
from athenaeum.prompt_safety import defang_tag, fence_untrusted
from athenaeum.provider import (
    LLMBackend,
    resolve_max_tokens,
    resolve_thinking,
    response_text,
    with_retry,
)
from athenaeum.storage import (
    ASKED,
    BY_ALLOWLIST,
    DECISIONS,
    DEFAULT_ADAPTER_NAME,
    NUMBER_FIELD,
    STATE_BESIDE,
    STATE_MATCHED,
    STATE_SINGLE,
    STATE_UNSURE,
    UNNAMED_PAGE,
    UNREADABLE,
    WAITING,
    WHOLE_FIELD,
    AccessDenied,
    BackendKeyError,
    Cards,
    Checked,
    Clears,
    ClearsUnreadable,
    ConflictError,
    DiscardedPlacement,
    Held,
    HeldIn,
    HeldMemory,
    Span,
    ValueKey,
    allowed_values,
    field_destination,
    flagged_spans,
    is_sensitive,
    local,
    note_discard,
    open_value_key,
    own_field,
    page_links,
    placement_for,
    pointers_in,
    read_clears,
    read_file,
    recent_holds,
    reconcile_allowlist,
    rule_revision,
    stored_allowlist,
    withheld_marker,
)

if TYPE_CHECKING:
    from athenaeum.provider import MessageParam, ThinkingConfigParam
    from athenaeum.storage import StorageFacade

__all__ = [
    "Answer",
    "FIELD",
    "Flagged",
    "Outcome",
    "PRIVACY_DECIDE_SYSTEM",
    "Settled",
    "UndecidedText",
    "Opened",
    "Standing",
    "Withheld",
    "decide_again",
    "decide_values",
    "deciding",
    "field_values",
    "masked_text",
    "held_memory",
    "parse_decision",
    "remember_held",
    "settle_note",
    "settle_parts",
    "settle_text",
    "starting",
    "undecided",
    "waiting_since_now",
    "was_held",
]

log = logging.getLogger(__name__)

#: The decision step's system prompt; the text is in ``prompts/privacy_decide.md``.
PRIVACY_DECIDE_SYSTEM: str = local.resource(
    "athenaeum.prompts", "privacy_decide.md"
).decode("utf-8")

#: Room for a full list of values with what a clear says about each.
_MAX_TOKENS = 8192
#: The most values one call asks about; the rest are unsure this time.
_MAX_VALUES = 40
_LEAD_CHARS = 600
_WINDOW_CHARS = 400
_TEXT_MAX_CHARS = 12_000
_VALUES_MAX_CHARS = 8_000
#: The longest words about a value the owner is shown: the model's own, and the page's.
_WORDS_MAX_CHARS = 400
#: How the letters of a script that puts spaces between words are named.
_SPACED_SCRIPTS = (
    "LATIN ", "GREEK ", "CYRILLIC ", "ARMENIAN ", "GEORGIAN ", "HEBREW ", "ARABIC ",
    "DEVANAGARI ",
)  # fmt: skip


class UndecidedText(Exception):
    """A text has something undecided that cannot be kept apart, so it is not written.

    So for a detector that failed. Never carries a value. The raw note stays and the next
    run tries again.
    """


#: Stands for the detector of a value that is a whole frontmatter field or an item of one,
#: before the name of the field.
FIELD = WHOLE_FIELD


@dataclass(frozen=True)
class Flagged:
    """One value one rule flagged on a page. ``spans`` are its places in the text.

    ``whole`` is false for what is left of an address or number after a value that is
    stored nowhere was taken out of it.
    """

    id: str
    value: str
    rule: str
    detector: str
    spans: tuple[tuple[int, int], ...]
    whole: bool = True
    #: The frontmatter field the value was in, when *detector* does not say.
    in_field: str | None = None

    @property
    def field(self) -> str | None:
        """The frontmatter field the value stands in."""
        return self.in_field or own_field(self.detector)

    @property
    def exact(self) -> bool:
        """Whether only the same text is the same value: so for all but an address or number."""
        return self.detector not in SCRUBBED_DETECTORS or not self.whole

    @property
    def norm(self) -> str:
        return contact_patterns.normalize_identifier(self.value)


@dataclass(frozen=True)
class Outcome:
    """What was decided for one flagged value. Names the rule and detector, not the value."""

    rule: str
    detector: str
    decision: str
    asked: bool


@dataclass(frozen=True)
class Settled:
    """A settled text. ``cleared`` holds the values that may stay, normalised.

    ``undecided`` has ``(start, end, field)`` for each address and number in ``text`` that
    the scrubber still has to take out and set aside; ``None`` when the text was not looked
    at, so the scrubber looks itself.
    """

    text: str
    outcomes: tuple[Outcome, ...] = ()
    cleared: frozenset[str] = frozenset()
    undecided: tuple[tuple[int, int, str], ...] | None = None
    #: Whether a value a setting stores nowhere was cut out: no pointer shows where.
    discarded: bool = False


@dataclass
class _Decider:
    client: LLMBackend | None
    config: dict[str, Any] | None
    usage: TokenUsage | None
    may_ask: Callable[[], bool]
    #: Since :func:`starting`: why a question got no answer, and whether a text could not
    #: be decided about at all.
    missed: str = ""
    failed: bool = False
    #: Since :func:`starting`: whether a recorded decision could not be read, so that a value
    #: is undecided for no reason of its own.
    unread: bool = False
    #: The damaged cards this run has warned about.
    warned: set[str] = field(default_factory=set)


_DECIDER: ContextVar[_Decider | None] = ContextVar("athenaeum_privacy_decider", default=None)


@contextmanager
def deciding(
    client: LLMBackend | None,
    config: dict[str, Any] | None,
    usage: TokenUsage | None,
    *,
    may_ask: Callable[[], bool] = lambda: True,
) -> Iterator[None]:
    """Let :func:`settle_text` ask *client* inside the block.

    *may_ask* is asked before every call; the run gives its spend limits here. With no
    client every value without a recorded decision is unsure.
    """
    token = _DECIDER.set(_Decider(client, config, usage, may_ask))
    try:
        yield
    finally:
        _DECIDER.reset(token)


@contextmanager
def deciding_or_withholding(config: dict[str, Any] | None) -> Iterator[None]:
    """For a writer that must not leave an undecided value on a page (athenaeum#4003).

    Inside :func:`deciding` nothing changes. Outside it no model is asked, as with no
    client: a value without a recorded clear leaves the page and waits for a decision.
    """
    if _DECIDER.get() is not None:
        yield
        return
    with deciding(None, config, None):
        yield


#: Nobody answered: a limit was reached or the call failed. A reply came that could not be read.
NO_REPLY, BAD_REPLY = "no-reply", "bad-reply"


def held_memory(store: StorageFacade, config: dict[str, Any] | None) -> HeldMemory:
    """What was held before, for whoever :func:`deciding` lets be asked."""
    decider = _DECIDER.get()
    asks = decider is not None and decider.client is not None
    return HeldMemory(store, config, get_privacy_model(config) if asks else "")


def starting() -> None:
    """The caller starts on another note or memory. What was held before it, and whether a
    question about it was answered, is forgotten (:func:`was_held`)."""
    recent_holds(reset=True)
    decider = _DECIDER.get()
    if decider is not None:
        decider.missed, decider.failed = "", False
        decider.unread = False


def was_held() -> tuple[Checked, ...]:
    """What was held for privacy since :func:`starting`; empty for nothing."""
    decider = _DECIDER.get()
    failed = decider is not None and decider.failed
    unread = (Checked(UNNAMED_PAGE, (Held(UNREADABLE, UNREADABLE),)),) if failed else ()
    return (*recent_holds(), *unread)


def undecided(why: str) -> UndecidedText:
    """The error for a page nobody can decide about now, noted for :func:`remember_held`."""
    if (decider := _DECIDER.get()) is not None:
        decider.failed = True
    return UndecidedText(why)


def remember_held(memory: HeldMemory, *, subject: str, digest: str | None) -> bool:
    """Let *memory* know what :func:`was_held` for *subject*, made from bytes with the
    SHA-256 *digest*.

    ``False``, and nothing is remembered, when it is to be tried again without a change:
    nobody answered the question about its values, or a detector or a record of a decision
    failed. Such a failure may be over next time.
    """
    decider = _DECIDER.get()
    found = was_held()
    if decider is None:
        return digest is not None and memory.remember(subject, digest, found, answered=True)
    if decider.failed:
        memory.report(subject, UNREADABLE, found, counted=True)
    elif decider.unread:
        memory.report(subject, DECISIONS, found, counted=False)
    if digest is None or decider.missed == NO_REPLY or decider.unread:
        return False
    return memory.remember(subject, digest, found, answered=not decider.missed)


# ---------------------------------------------------------------------------
# The model call
# ---------------------------------------------------------------------------


def get_privacy_model(config: dict[str, Any] | None = None) -> str:
    """The model of the decision step: env, then ``models.privacy``, then the built-in one.

    The built-in one is the classifier's default. Like every other model setting it does
    not follow ``models.classify``.
    """
    return spend_settings.resolve_model(
        "privacy", "ATHENAEUM_PRIVACY_MODEL", spend_settings.DEFAULT_CLASSIFY_MODEL, config
    )


def _joined(windows: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """*windows* in order, with those that touch made one."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(windows):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _windows(
    text: str, items: Sequence[Flagged]
) -> tuple[list[tuple[int, int]], frozenset[str]]:
    """The parts of *text* the model reads, and the ids of the items it sees in full.

    An item counts as seen only with the text around every place it stands: what makes a
    value private may be said at the last one.
    """
    windows = [(0, min(len(text), _LEAD_CHARS))]
    seen: set[str] = set()
    for item in items:
        around = [
            (max(0, start - _WINDOW_CHARS), min(len(text), end + _WINDOW_CHARS))
            for start, end in item.spans
        ]
        wider = _joined([*windows, *around])
        if sum(end - start for start, end in wider) <= _TEXT_MAX_CHARS:
            windows = wider
            seen.add(item.id)
    return windows, frozenset(seen)


def _excerpt(text: str, windows: Sequence[tuple[int, int]]) -> str:
    parts = "\n...\n".join(text[start:end] for start, end in windows)
    return parts + ("\n..." if windows[-1][1] < len(text) else "")


def _fenced(text: str, tag: str, max_chars: int) -> str:
    """*text* in the fence *tag*, unable to close it or to open another of the question's."""
    for other in ("page", "flagged_values", "page_text"):
        text = defang_tag(text, other)
    return fence_untrusted(text, tag=tag, max_chars=max_chars)


def _rule_lines(items: Iterable[Flagged], rules: Mapping[str, PrivacyRule]) -> list[str]:
    names = dict.fromkeys(i.rule for i in items)
    return ["Rules:", *(f"\n{name}: {rules[name].description}" for name in names)]


def _user_message(
    items: Sequence[Flagged],
    excerpt: str,
    *,
    page_name: str | None,
    page_type: str | None,
    rules: Mapping[str, PrivacyRule],
) -> str:
    page = json.dumps({"name": page_name or "", "type": page_type or "unknown"}, ensure_ascii=False)
    values = "\n".join(
        json.dumps({"id": i.id, "rule": i.rule, "value": i.value}, ensure_ascii=False)
        for i in items
    )
    return "\n".join(
        [
            *_rule_lines(items, rules),
            "",
            _fenced(page, "page", 1_000),
            "",
            _fenced(values, "flagged_values", 2 * _VALUES_MAX_CHARS),
            "",
            _fenced(excerpt, "page_text", 2 * _TEXT_MAX_CHARS),
        ]
    )


def _no_double_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise _TwoAnswers
    return dict(pairs)


class _TwoAnswers(Exception):
    """A reply names one thing twice, so it does not say one thing."""


def _only_object(text: str) -> dict[str, Any] | None:
    """The JSON object in *text* when there is exactly one, fenced or not; else ``None``.

    :func:`athenaeum.json_utils.extract_json_object` takes the first fenced object. A
    reply may quote the page before it answers, so here a second object anywhere, or a key
    given twice, makes the reply unreadable.
    """
    # Not strict: words copied from a page may have a line break in them.
    decoder = json.JSONDecoder(object_pairs_hook=_no_double_keys, strict=False)
    found: list[dict[str, Any]] = []
    at = text.find("{")
    try:
        while at != -1 and len(found) < 2:
            try:
                value, end = decoder.raw_decode(text, at)
                found.append(value)
            except ValueError:
                end = at + 1
            at = text.find("{", end)
    except (_TwoAnswers, RecursionError):
        return None
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class Answer:
    """What a model said of one value: :data:`MATCH` or :data:`UNSURE`, and nothing else.

    A value it found harmless is unsure as well. ``seems`` then has what it took the value
    for, with words of the page: for the owner to read, next to the value, as the view of a
    model. Nothing else may rest on it. It can have the value in it.
    """

    decision: str
    seems: str = ""

    def __post_init__(self) -> None:
        if self.decision not in (MATCH, UNSURE):
            raise ValueError("a model does not decide that a value may stay")


def _plain(given: Any, limit: int) -> str:
    """*given* as one line of at most *limit* characters; empty when it is no text."""
    text = " ".join(given.split()) if isinstance(given, str) else ""
    text = "".join(c for c in text if c.isprintable())
    return text if len(text) <= limit else ""


@dataclass(frozen=True)
class _Others:
    """What finds the other flagged values in the words a model gives."""

    rules: Sequence[PrivacyRule] = ()
    #: The flagged values of the page.
    values: tuple[str, ...] = ()
    page_type: str | None = None
    config: dict[str, Any] | None = None


def _places(value: str, text: str) -> list[tuple[int, int]]:
    """Where *value* stands in *text*, whose white space is squeezed, in any case."""
    value = " ".join(value.split())
    return [m.span() for m in re.finditer(re.escape(value), text, re.IGNORECASE)] if value else []


def _seems(entry: Mapping[str, Any], excerpt: str, own: Flagged, others: _Others) -> str:
    """The words of the page a "clear" gives for the value *own*, when they are in *excerpt*,
    the text the model was sent. Nothing the model says itself is kept.

    Every other flagged value is blanked, in any spelling, and what is left of one that the
    words cut in two: whoever may read this value may not read those. Empty when a detector
    failed.
    """
    words = _plain(entry.get("because"), _WORDS_MAX_CHARS)
    text = " ".join(excerpt.split())
    starts = [m.start() for m in re.finditer(re.escape(words), text)] if words else []
    if not starts:
        return ""
    blank = [False] * len(words)
    for whole, at in [(words, 0), *((text, start) for start in starts)]:
        found = flagged_spans(others.rules, whole, others.page_type, others.config)
        if found.failed:
            return ""
        spans = [(x.start, x.end) for x in found.spans if _norm(whole[x.start : x.end]) != own.norm]
        for value in others.values:  # also what only a field of the page says is one
            if _norm(value) != own.norm:
                spans += _places(value, whole)
        mine = _places(own.value, whole)
        for start, end in spans:
            if any(a <= start and end <= b for a, b in mine):
                continue  # a part of the value that is shown beside the words
            for i in range(max(start - at, 0), min(end - at, len(words))):
                blank[i] = True
    marked = "".join("\0" if gone else c for c, gone in zip(words, blank, strict=True))
    return re.sub("\0+", "[...]", marked)


def parse_decision(
    text: str,
    asked: Iterable[Flagged],
    excerpt: str = "",
    others: _Others | None = None,
) -> dict[str, Answer]:
    """``{id: Answer}`` from the model's reply about *asked*, which were flagged in
    *excerpt*.

    The reply must hold exactly one JSON object. An entry counts only when it names an id
    that was asked with the rule it was asked for. An id with two different answers, or also
    named under another rule, is unsure, and so is every id that is not named.
    """
    payload = _only_object(text)
    decisions = payload.get("decisions") if payload is not None else None
    items = {item.id: item for item in asked}
    seen: dict[str, set[Answer]] = {item_id: set() for item_id in items}
    for entry in decisions if isinstance(decisions, list) else []:
        if not isinstance(entry, dict):
            continue
        item_id, answer = entry.get("id"), Answer(UNSURE)
        if not isinstance(item_id, str) or item_id not in items:
            continue
        if entry.get("rule") == items[item_id].rule:
            if entry.get("decision") == MATCH:
                answer = Answer(MATCH)
            elif entry.get("decision") == CLEAR:
                answer = Answer(UNSURE, _seems(entry, excerpt, items[item_id], others or _Others()))
        seen[item_id].add(answer)
    return {
        item_id: next(iter(answers)) if len(answers) == 1 else Answer(UNSURE)
        for item_id, answers in seen.items()
    }


def _reply(
    system: str,
    message: str,
    *,
    client: LLMBackend,
    config: dict[str, Any] | None,
    usage: TokenUsage | None,
    missed: Callable[[str], None],
) -> str | None:
    """The model's reply when it has one object in it; else ``None``, and *missed* says why."""
    model = get_privacy_model(config)
    try:
        response = with_retry(
            lambda: client.messages.create(
                model=model,
                max_tokens=resolve_max_tokens(
                    "privacy", "ATHENAEUM_PRIVACY_MAX_TOKENS", _MAX_TOKENS, config
                ),
                thinking=cast(
                    "ThinkingConfigParam",
                    resolve_thinking("privacy", "ATHENAEUM_PRIVACY_THINKING", "disabled", config),
                ),
                system=system,
                messages=cast("list[MessageParam]", [{"role": "user", "content": message}]),
            ),
            description="privacy_decide",
        )
    except Exception as exc:  # noqa: BLE001 -- a failed call leaves every value undecided
        log.warning("privacy: the decision call failed (%s)", type(exc).__name__)
        missed(NO_REPLY)
        return None
    if usage is not None and hasattr(response, "usage"):
        usage.add(*cache_usage_counts(response), model=model, knob="privacy")
    if getattr(response, "stop_reason", None) == "max_tokens":
        log.warning("privacy: the decision reply was cut off")
        missed(BAD_REPLY)
        return None
    try:
        reply = response_text(response)
    except (AttributeError, IndexError, ValueError):
        reply = ""
    if _only_object(reply) is None:
        log.warning("privacy: the decision reply could not be read")
        missed(BAD_REPLY)
        return None
    return reply


def decide_values(
    items: Sequence[Flagged],
    text: str,
    *,
    page_name: str | None,
    page_type: str | None,
    rules: Mapping[str, PrivacyRule],
    client: LLMBackend,
    config: dict[str, Any] | None,
    usage: TokenUsage | None,
    missed: Callable[[str], None] = lambda why: None,
    flagged: Iterable[Flagged] = (),
) -> dict[str, Answer]:
    """Ask the model about *items*, in one call. ``{id: Answer}``; never raises.

    *missed* is told when there is no answer: :data:`NO_REPLY` or :data:`BAD_REPLY`.
    *flagged* are all the flagged values of the page, when *items* are not.

    An id that is not in the answer was not decided about: a call failed, a reply could
    not be read or was cut off, or there was no room for it.

    The model is given ids made for this one call, so that text on the page cannot hold a
    ready answer about them. They are in the user message only; the system prompt, which
    a prompt cache keeps, is the same for every call.
    """
    room, listed = _VALUES_MAX_CHARS, []
    for item in items[:_MAX_VALUES]:
        room -= len(item.value) + 80
        if room < 0:
            break
        listed.append(item)
    windows, shown = _windows(text, listed)
    listed = [item for item in listed if item.id in shown]
    if len(listed) < len(items):
        log.info("privacy: %d flagged value(s) not asked about", len(items) - len(listed))
    if not listed:
        return {}
    ids = {f"v{secrets.token_hex(6)}": item.id for item in listed}
    listed = [replace(item, id=new) for new, item in zip(ids, listed, strict=True)]
    excerpt = _excerpt(text, windows)
    message = _user_message(listed, excerpt, page_name=page_name, page_type=page_type, rules=rules)
    reply = _reply(
        PRIVACY_DECIDE_SYSTEM, message, client=client, config=config, usage=usage, missed=missed
    )
    if reply is None:
        return {}
    values = dict.fromkeys(item.value for item in (*items, *flagged))
    others = _Others(tuple(rules.values()), tuple(values), page_type, config)
    answers = parse_decision(reply, listed, excerpt, others)
    return {ids[new]: answer for new, answer in answers.items()}


@dataclass(frozen=True)
class Withheld:
    """A value taken off a page before, in the text it was taken from (athenaeum#4000)."""

    id: str
    value: str
    rule: str
    spans: tuple[tuple[int, int], ...]
    #: The frontmatter field it was in, when it was in one.
    in_field: str | None = None


def decide_again(
    values: Sequence[Withheld], text: str, *, page_name: str, page_type: str | None
) -> tuple[dict[str, Answer], str]:
    """Ask the model about *values*, in *text*, which has them. ``({id: Answer}, missed)``.

    *missed* is :data:`NO_REPLY` when nobody could be asked, inside :func:`deciding` or
    outside. An id without a decision got no answer that could be used.
    """
    decider = _DECIDER.get()
    if decider is None or decider.client is None or not decider.may_ask():
        return {}, NO_REPLY
    rules = {rule.name: rule for rule in active_rules(decider.config)}
    missed: list[str] = []
    answers = decide_values(
        [Flagged(v.id, v.value, v.rule, "", v.spans, in_field=v.in_field) for v in values],
        text,
        page_name=_Reading(tuple(rules.values()), page_name, page_type, decider.config).text,
        page_type=page_type,
        rules=rules,
        client=decider.client,
        config=decider.config,
        usage=decider.usage,
        missed=missed.append,
    )
    return answers, missed[-1] if missed else ""


# ---------------------------------------------------------------------------
# Finding the flagged values
#
# The detectors read a text once, as it was written. Everything after that works on the
# spans they gave: a second look at a text with parts taken out would miss a value whose
# pattern needs them.
# ---------------------------------------------------------------------------


def _norm(value: str) -> str:
    return contact_patterns.normalize_identifier(value)


def _in_spaced_word(char: str) -> bool:
    """Whether *char* is a digit or a letter of a script that puts spaces between words.

    A superscript, such as the mark of a footnote, is neither.
    """
    return char.isdecimal() or (
        char.isalpha() and unicodedata.name(char, "").startswith(_SPACED_SCRIPTS)
    )


def _joined_at(text: str, at: int) -> bool:
    """Whether the characters on both sides of *at* surely belong to one word or number.

    Next to a letter of a script without spaces nobody can tell, so the answer is no and
    the value leaves. A point or comma between two digits is a part of the number. An
    underscore is not a part of a word: Markdown puts it around one.
    """
    if not 0 < at < len(text):
        return False
    before, after = text[at - 1], text[at]
    if _in_spaced_word(before) and _in_spaced_word(after):
        return True
    if after in ".,":
        return before.isdecimal() and text[at + 1 : at + 2].isdecimal()
    return before in ".," and after.isdecimal() and text[max(0, at - 2) : at - 1].isdecimal()


def _everywhere(text: str, part: str) -> Iterator[tuple[int, int]]:
    at = text.find(part)
    while at != -1:
        yield at, at + len(part)
        at = text.find(part, at + 1)


def _whole_fields(
    text: str,
    found: Iterable[Span],
    fields: Mapping[tuple[int, int], str],
    may_stay: Callable[[str, str], bool],
) -> list[Span]:
    """*found*, where what a rule flags inside one of *fields* flags the whole field.

    A field in which *may_stay* ``(rule, value)`` holds for everything a rule flags keeps its
    values as they were found: no entry names the words around them.
    """
    listed = list(found)
    out: dict[Span, None] = {}
    leaving: dict[tuple[int, int], bool] = {}
    for span in listed:
        for (start, end), name in fields.items():
            if start <= span.start and span.end <= end and span.dropped is None:
                if (start, end) not in leaving:
                    leaving[start, end] = any(
                        one.rule is not None and not may_stay(one.rule, text[one.start : one.end])
                        for one in listed
                        if start <= one.start and one.end <= end and one.dropped is None
                    )
                if not leaving[start, end]:
                    out[span] = None
                elif span.rule is not None:
                    out[Span(start, end, span.rule, name)] = None
                break
        else:
            out[span] = None
    return list(out)


class _Reading:
    """A text as the detectors of *rules* read it, once.

    ``spans`` are the places of flagged values and of every address and number, and
    ``places`` has for each the places its text leaves with it (:meth:`_places`). The
    values a setting stores nowhere are taken out: ``text`` and all positions are those of
    what is left, and ``dropped`` has the setting for each such value.
    """

    def __init__(
        self,
        rules: Sequence[PrivacyRule],
        text: str,
        page_type: str | None,
        config: dict[str, Any] | None,
        fields: Mapping[tuple[int, int], str] | None = None,
        linked: Sequence[tuple[int, int]] = (),
        may_stay: Callable[[str, str], bool] = lambda _rule, _value: False,
    ) -> None:
        flags = flagged_spans(rules, text, page_type, config)
        found, self.failed, self._kept = flags.spans, flags.failed, flags.pointers
        # A link to a page that is there is left as it is: its name is public already.
        found = [s for s in found if not any(a <= s.start and s.end <= b for a, b in linked)]
        if fields:
            found = _whole_fields(text, found, fields, may_stay)
        places = self._all_places(text, found, linked)

        gone = [False] * len(text)
        self.dropped: dict[str, str] = {}
        for span in found:
            if span.dropped is not None:
                self.dropped[text[span.start : span.end]] = span.dropped
                for a, b in places[span]:
                    gone[a:b] = [True] * (b - a)
        for a, b in self._kept:  # what a pointer leads to was kept by another decision
            gone[a:b] = [False] * (b - a)
        at = [0]
        for char_gone in gone:
            at.append(at[-1] + (not char_gone))
        self.text = "".join(c for c, char_gone in zip(text, gone, strict=True) if not char_gone)

        self.spans: list[Span] = []
        self.places: dict[Span, set[tuple[int, int]]] = {}
        #: Addresses and numbers a value was taken out of: no longer one.
        self.cut: set[Span] = set()
        for span in found:
            start, end = at[span.start], at[span.end]
            if span.dropped is not None or not re.search(r"\w", self.text[start:end]):
                continue
            new = replace(span, start=start, end=end)
            self.spans.append(new)
            moved = {(at[a], at[b]) for a, b in places[span] if at[a] < at[b]}
            self.places.setdefault(new, set()).update(moved)
            if new.scrubbed and end - start < span.end - span.start:
                self.cut.add(new)
        # Where a value was taken out of a place, what is left there may be another flagged
        # text. A decision counts for the text it was made about, so the place is that one's,
        # if that text has the place.
        own = {
            (a, b)
            for span, there in self.places.items()
            for a, b in there
            if _norm(self.text[a:b]) == self.norm(span)
        }
        for span, there in self.places.items():
            there -= {p for p in there & own if _norm(self.text[slice(*p)]) != self.norm(span)}
        self.items = self._items()

    def _all_places(
        self, text: str, found: Sequence[Span], linked: Sequence[tuple[int, int]] = ()
    ) -> dict[Span, set[tuple[int, int]]]:
        """The places the text of each span leaves together with it, with its own.

        A detector may flag a value in one place only, so the others are looked for. For an
        address or number that is every place. Any other text is left where it is a part of
        a longer word or number (``flu`` in ``fluent``); another value beside it, which may
        leave, does not make it one. Nor is it a place inside a pointer, or inside a longer
        value of the same kind (``ann@...`` inside ``joann@...``): that is the longer value's.
        """
        edges = {edge for span in found for edge in (span.start, span.end)}
        same: dict[tuple[str, str], set[tuple[int, int]]] = {}
        out: dict[Span, set[tuple[int, int]]] = {}
        # Addresses and numbers first: their places are edges for the others.
        for span in sorted(found, key=lambda s: not s.scrubbed):
            part = text[span.start : span.end]
            kind = "contact" if span.scrubbed else span.detector
            if (part, kind) not in same:
                taken = [
                    *self._kept,
                    *linked,
                    *(
                        (o.start, o.end)
                        for o in found
                        if o.end - o.start > len(part)
                        and (o.detector == span.detector or (o.scrubbed and span.scrubbed))
                    ),
                ]
                same[part, kind] = {
                    (start, end)
                    for start, end in _everywhere(text, part)
                    if (
                        span.scrubbed
                        or not any(e not in edges and _joined_at(text, e) for e in (start, end))
                    )
                    and not any(a <= start and end <= b for a, b in taken)
                }
                if span.scrubbed:
                    edges.update(edge for place in same[part, kind] for edge in place)
            out[span] = same[part, kind] | {(span.start, span.end)}
        return out

    def _items(self) -> list[Flagged]:
        """The flagged values to decide about; one for each value, rule and detector."""
        slots: dict[tuple[str, str, str, bool], list[tuple[int, int]]] = {}
        for span in self.spans:
            if span.rule is not None:
                slot = (self.norm(span), span.rule, span.detector, span not in self.cut)
                slots.setdefault(slot, []).append((span.start, span.end))
        return [
            Flagged(f"v{n}", self.text[at[0][0] : at[0][1]], rule, detector, tuple(at), whole)
            for n, ((_, rule, detector, whole), at) in enumerate(slots.items(), start=1)
        ]

    def norm(self, span: Span) -> str:
        return _norm(self.text[span.start : span.end])

    def groups(self, decided: Mapping[str, str]) -> Iterator[_Group]:
        """The spans by value, with what was decided about each value.

        A value stays only when every rule that flagged it clears it, so an address or
        number that no rule in effect looks at does not.
        """
        by_norm: dict[str, list[Span]] = {}
        for span in self.spans:
            by_norm.setdefault(self.norm(span), []).append(span)
        for norm, spans in by_norm.items():
            items = [i for i in self.items if i.norm == norm]
            answers = {_answer(decided.get(i.id, UNSURE)) for i in items}
            if any(s.rule is None for s in spans):
                answers.add(UNSURE)
            decision = MATCH if MATCH in answers else CLEAR if answers == {CLEAR} else UNSURE
            chosen = [i for i in items if _answer(decided.get(i.id, UNSURE)) == decision] or items
            item = min(chosen, key=lambda i: i.whole, default=None)
            own = decided.get(item.id, UNSURE) if item is not None else UNSURE
            yield _Group(
                norm=norm,
                decision=decision,
                item=item,
                status=_STATUS.get(decision, own),
                field=next((_CONTACT.field_of(s.detector) for s in spans if s.scrubbed), None),
                places=set().union(*(self.places[s] for s in spans)),
            )


@dataclass(frozen=True)
class _Group:
    """One value: what was decided, the item that stands for it, its field when it is an
    address or number, and every place it stands."""

    norm: str
    decision: str
    item: Flagged | None
    field: str | None
    places: set[tuple[int, int]]
    #: What its card says about it for this page (:meth:`~athenaeum.storage.Card.status`).
    status: str


def _answer(decision: str) -> str:
    """The answer in *decision*: a value nobody decided about yet is not sure either."""
    return decision if decision in (MATCH, CLEAR) else UNSURE


#: A clear value is withheld only because one that is not shares text with it.
_STATUS = {MATCH: STATE_MATCHED, CLEAR: STATE_BESIDE}


#: The addresses and numbers the scrubber looks for, whatever the rules in effect are.
_CONTACT = replace(default_rule(), detectors=tuple(sorted(SCRUBBED_DETECTORS)))


# ---------------------------------------------------------------------------
# Settling
# ---------------------------------------------------------------------------


@dataclass
class _Page:
    """What settling one page needs: the page, the store's records and the rules."""

    context: AttributionContext
    uid: str
    page_type: str | None
    name: str | None
    source_ref: str
    rules: dict[str, PrivacyRule]
    key: ValueKey
    #: ``None``: the ledger or the key cannot be used, so no decision is taken from or to it.
    clears: Clears | None
    #: Whether the text goes on the page, so that its pointers are carried by it.
    on_page: bool = True
    #: See :attr:`athenaeum.storage.cards.Cards.list_later`.
    list_later: bool = False
    _cards: dict[tuple[str, str], Cards] = field(default_factory=dict)

    @property
    def store(self) -> StorageFacade:
        assert self.context.store is not None
        return self.context.store

    def cards(self, item: Flagged) -> Cards:
        """The cards of the rule of *item* in the place its field has; one object for each."""
        rule = self.rules[item.rule]
        slot = (rule.name, f"field {rule.field_of(item.detector)}")
        if slot in self._cards:
            return self._cards[slot]
        decider = _DECIDER.get()
        cards = Cards(
            self.store,
            self.context.config,
            rule,
            self.key,
            field=rule.field_of(item.detector),
            warned=None if decider is None else decider.warned,
        )
        cards = self._cards.setdefault((rule.name, cards.location), cards)
        cards.list_later = self.list_later
        self._cards[slot] = cards
        return cards

    @functools.cached_property
    def _text_now(self) -> str | None:
        """The page as it is before this note; ``""`` for a new one, ``None`` when it cannot
        be read."""
        index = self.context.entity_index
        path = None if index is None else index.get_by_uid(self.uid)
        try:
            if path is None:
                stem = self.uid.removeprefix("name:")
                if stem == self.uid:
                    return None if index is None else ""
                data = self.store.pages.read(f"{stem}.md", location=DEFAULT_ADAPTER_NAME)
            else:
                data = read_file(path)
        except (OSError, BackendKeyError, local.LocalRefusal):
            return None
        return "" if data is None else data.decode("utf-8", "replace")

    @functools.cached_property
    def _withholds(self) -> bool:
        """Whether a value is withheld on the page, whatever it is and whichever rule did it."""
        text = self._text_now
        return text is None or bool(pointers_in(text))

    @functools.cached_property
    def _in_clear(self) -> frozenset[str]:
        """The keys of the flagged values that stand on the page."""
        text = self._text_now or ""
        rules = tuple(self.rules.values())
        spans = flagged_spans(rules, text, self.page_type, self.context.config).spans
        return frozenset(self.key.of(text[s.start : s.end]) for s in spans)

    def may_stay(self, rule: str, value: str, *, allowlisted: bool) -> bool:
        """Whether a recorded clear of *value*, or the allowlist, counts for this note.

        It does for a writer who may read the value. For any other the result depends only on
        what the page shows: the allowlist counts on a page where nothing is withheld, and
        what the owner cleared counts where it stands on the page already.
        """
        if self.context.writer.may_read(rule):
            return True
        return not self._withholds if allowlisted else self.key.of(value) in self._in_clear

    def _gone(self, uid: str) -> bool:
        index = self.context.entity_index
        if index is None or index.get_by_uid(uid) is not None:
            return False
        stem = uid.removeprefix("name:")
        if stem == uid:
            return True
        # A page with no uid, such as an auto-memory page, is not in the index.
        pages = self.store.pages
        return pages.meta(f"{stem}.md", location=DEFAULT_ADAPTER_NAME) is None

    def held(self, item: Flagged) -> str | None:
        """What was decided about *item* when it was withheld before.

        Also from a page that does not exist any more: a run that stopped between filing a
        value and writing its new page tries again under another uid, and a merge moves the
        pointer to a page of another uid.
        """
        cards = self.cards(item)
        card = cards.find(cards.key_of(item.value, exact=item.exact))
        if card is None:
            return None
        status = card.status(self.uid)
        if status is not None and card.private_on(self.uid):
            return status
        gone = [s for uid, s in card.statuses.items() if self._gone(uid)]
        if any(s in (STATE_UNSURE, STATE_SINGLE) or s.startswith(ASKED) for s in gone):
            return STATE_UNSURE
        whole = gone and len(gone) == len(card.pages) and card.state == STATE_MATCHED
        return STATE_MATCHED if whole else None


class Opened:
    """What one pass over many texts reads once: the decisions about each page, and the
    cards. :meth:`flush` ends the pass."""

    def __init__(self) -> None:
        self.pages: dict[tuple[str, str | None], tuple[_Page, list[Any]]] = {}

    def page(
        self, context: AttributionContext, *, uid: str, page_type: str | None
    ) -> tuple[_Page, list[Any]]:
        slot = (uid, page_type)
        if slot not in self.pages:
            page, patterns = _open_page(
                context, uid=uid, page_type=page_type, name=None, source_ref=""
            )
            page.list_later = True
            for other, _ in self.pages.values():
                page._cards = other._cards
                break
            self.pages[slot] = page, patterns
        return self.pages[slot]

    def flush(self) -> None:
        for page, _ in self.pages.values():
            for cards in page._cards.values():
                cards.flush()
            return  # they share their cards


class Standing:
    """The recorded decisions of a store, read once: for counting and showing, not writing."""

    def __init__(self, context: AttributionContext) -> None:
        self._key = open_value_key(lambda: context.value_key_secret)
        self._clears: Clears | None = None
        self._context = context
        if context.store is None:
            return
        with suppress(ClearsUnreadable):
            self._clears = read_clears(
                context.store, location=context.location, key=self._key
            )
        self._revs = {rule.name: rule_revision(rule) for rule in active_rules(context.config)}

    @functools.cached_property
    def _entries(self) -> Sequence[pii.PiiAllowlistEntry]:
        """The allowlist, read only when it is asked about: a place for pages has none. When it
        cannot be read, nothing counts as allowed."""
        if self._context.store is None:
            return ()
        try:
            return stored_allowlist(self._context.store, location=self._context.location)[0]
        except ClearsUnreadable as exc:
            log.warning("privacy: %s", exc)
            return ()

    def clears_of(self, uid: str, items: Sequence[Flagged]) -> dict[str, str]:
        """The items with a recorded clear. An allowlist row is left out: only
        :func:`_open_page` checks that the entry it stands for still exists."""
        out: dict[str, str] = {}
        if self._key is None or self._clears is None:
            return out
        for item in items:
            row = self._clears.standing(
                uid, item.rule, self._key.of(item.value), self._revs[item.rule]
            )
            if row is not None and row.by != BY_ALLOWLIST:
                out[item.id] = CLEAR
        return out

    def of(self, uid: str, items: Sequence[Flagged]) -> dict[str, str]:
        """The items that may be shown: a recorded clear, or in the allowlist now."""
        out = self.clears_of(uid, items)
        for item in items:
            if pii.allowlist_matches(item.value, self._entries):
                out[item.id] = CLEAR
        return out


def _could_not_read() -> None:
    decider = _DECIDER.get()
    if decider is not None:
        decider.unread = True


def _open_page(
    context: AttributionContext,
    *,
    uid: str,
    page_type: str | None,
    name: str | None,
    source_ref: str,
) -> tuple[_Page, list[Any]]:
    """The :class:`_Page` of *uid*, with the allowlist brought into the clears ledger."""
    # athenaeum#4596: a key that could not be written makes the note wait; no card is made.
    raise_key_refusal(context)
    rules = {rule.name: rule for rule in active_rules(context.config)}
    key = open_value_key(lambda: context.value_key_secret)
    clears: Clears | None = None
    patterns: list[Any] = []
    if key is not None and uid:
        assert context.store is not None
        try:
            clears = read_clears(context.store, location=context.location, key=key)
            allowed = allowed_values(context.store, location=context.location)
            patterns = list(allowed.patterns)
            clears = reconcile_allowlist(
                context.store,
                clears,
                allowed.wanted(rules.values(), key),
                location=context.location,
                key=key,
            )
        except AccessDenied:
            raise
        except (ClearsUnreadable, OSError, ConflictError) as exc:
            log.warning("privacy: recorded decisions cannot be used: %s", type(exc).__name__)
            clears, patterns = None, []
    if clears is None and uid:
        _could_not_read()
    # Without the store's key a card is still made, under a key nothing is looked up by.
    page = _Page(
        context=context,
        uid=uid,
        page_type=page_type,
        name=name,
        source_ref=source_ref,
        rules=rules,
        key=key or ValueKey(os.urandom(32), stored=False),
        clears=clears,
    )
    return page, patterns


def _standing_clears(
    context: AttributionContext, uid: str, items: Sequence[Flagged]
) -> dict[str, str]:
    """The items with a recorded clear, for a caller outside :func:`deciding`. Reads only."""
    return Standing(context).clears_of(uid, items) if context.store is not None else {}


def _recorded(page: _Page, items: Sequence[Flagged]) -> dict[str, str]:
    """The decisions *items* already have: a recorded clear, or a value held for this page.

    What a person wrote (an operator's row, the allowlist, a "not PII" verdict) comes
    first, then what was withheld from this page, and last what was withheld from pages that
    are gone. A value the owner is, or will be, asked about is :data:`UNSURE`: no model is
    asked about it any more.
    """
    out: dict[str, str] = {}
    for item in items:
        standing = None
        if page.clears is not None:
            rev = rule_revision(page.rules[item.rule])
            slot = (page.uid, item.rule, page.key.of(item.value))
            standing = page.clears.standing(*slot, rev)
            if page.clears.kept_private(*slot):
                out[item.id] = MATCH
                continue
        if standing is not None and page.may_stay(
            item.rule, item.value, allowlisted=standing.by == BY_ALLOWLIST
        ):
            out[item.id] = CLEAR
            continue
        # For a writer who may not read the value, the note itself is judged.
        status = page.held(item) if page.context.writer.may_read(item.rule) else None
        if status is not None and not status.startswith(WAITING):
            out[item.id] = MATCH if status == STATE_MATCHED else UNSURE
    return out


def _listed(page: _Page, rule: str, value: str, patterns: list[Any]) -> bool:
    """Whether an entry of the allowlist that names no one value clears *value*. One that
    names it is a row of the ledger (:func:`_open_page`)."""
    return pii.allowlist_matches(value, patterns) and page.may_stay(
        rule, value, allowlisted=True
    )


def _may_stay(page: _Page, rule: str, value: str, patterns: list[Any]) -> bool:
    """Whether :func:`_decide` clears *value* of *rule* without asking anybody."""
    if page.clears is None or rule not in page.rules:
        return False
    slot = (page.uid, rule, page.key.of(value))
    if page.clears.kept_private(*slot):
        return False
    standing = page.clears.standing(*slot, rule_revision(page.rules[rule]))
    if standing is not None and page.may_stay(
        rule, value, allowlisted=standing.by == BY_ALLOWLIST
    ):
        return True
    return _listed(page, rule, value, patterns)


def _decide(
    page: _Page,
    items: Sequence[Flagged],
    text: str,
    patterns: list[Any],
    decider: _Decider,
    *,
    shown_name: str,
) -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
    """``{id: decision}``, ``{id: Answer.seems}``, and the ids the model was asked about.

    An item without a decision has none yet: its decision is :data:`WAITING` and how many
    replies about it could not be used this time.
    """
    decided = _recorded(page, items)
    if page.clears is None:
        return {i.id: decided.get(i.id, f"{WAITING}0") for i in items}, {}, frozenset()
    for item in items:
        slot = (page.uid, item.rule, page.key.of(item.value))
        if decided.get(item.id) == CLEAR or page.clears.kept_private(*slot):
            continue
        if _listed(page, item.rule, item.value, patterns):
            decided[item.id] = CLEAR  # a pattern has no one value a row could name
    # What one rule matched is off the page, whatever another rule would say of it.
    matched = {i.norm for i in items if decided.get(i.id) == MATCH}
    open_items = [i for i in items if i.id not in decided and i.norm not in matched]
    asked: frozenset[str] = frozenset()
    seems: dict[str, str] = {}
    no_answer = f"{WAITING}0"
    client = decider.client if open_items else None
    if client is not None and not decider.may_ask():
        client, decider.missed = None, NO_REPLY
    if client is not None:
        asked = frozenset(i.id for i in open_items)
        why: list[str] = []
        answers = decide_values(
            open_items,
            text,
            page_name=shown_name,
            page_type=page.page_type,
            rules=page.rules,
            client=client,
            config=decider.config,
            usage=decider.usage,
            missed=why.append,
            flagged=items,
        )
        if why:
            decider.missed = why[-1]
        if NO_REPLY not in why:
            no_answer = f"{WAITING}1"
        decided |= {item_id: answer.decision for item_id, answer in answers.items()}
        seems = {item_id: answer.seems for item_id, answer in answers.items()}
    return {i.id: decided.get(i.id, no_answer) for i in items}, seems, asked


def _file_contact(page: _Page, item: Flagged, name: str) -> HeldIn | None:
    """File a matched contact value on the contact record of whoever has it.

    ``None`` when no contact record is its place: no setting takes the field off the
    page to a private location, or it is not clear whose the value is. The card then
    holds it.
    """
    context = page.context
    try:
        dest = field_destination(
            page.store,
            context.config,
            uid=page.uid,
            field=name,
            page_type=page.page_type,
            entity_page_type=pii.entity_page_type,
        )
    except DiscardedPlacement:
        return None
    if dest is None or not page.uid or not is_sensitive(dest.location, context.config):
        return None
    same_surface = Path(dest.root) == Path(context.contacts_root)
    index = context.excluded_index if same_surface else None

    def held_in(uid: str, field_name: str, record: Path, *, filed_here: bool = False) -> HeldIn:
        return HeldIn(
            uid=uid,
            field=field_name,
            key=page.key.of(item.value),
            location=dest.location,
            record=record.name,
            filed_here=filed_here,
        )

    records = pii.resolve_contact_records(dest.root, item.value, index=index, filing=True)
    own = pii.resolve_contact_record_for_uid(dest.root, page.uid, filing=True)
    for record in [*records, *([own] if own is not None else [])]:
        meta = pii.read_bounce_record(record)
        uid = pii.uid_on_record(record)
        for listing in pii.RECORDABLE_CONTACT_FIELDS:
            listed = meta.get(listing)
            if uid and isinstance(listed, list) and item.norm in {
                contact_patterns.normalize_identifier(str(v)) for v in listed
            }:
                return held_in(uid, listing, record)
    if page.uid.startswith("name:"):
        return None  # a page with no uid is nobody's, so it gets no contact record
    verdict = pii_attribution.check_contact_attribution(
        item.value,
        target_uid=page.uid,
        target_name=page.name,
        target_type=page.page_type,
        source_ref=page.source_ref,
        writer=pii_attribution.WRITER_PROSE_COMPILE,
        context=context,
    )
    if verdict.disposition != pii_attribution.DISPOSITION_PASS:
        if same_surface:
            pii_attribution.park_suspect(
                context,
                item.value,
                verdict,
                target_uid=page.uid,
                target_name=page.name,
                writer=pii_attribution.WRITER_PROSE_COMPILE,
                source_ref=page.source_ref,
                # The owner sees it on the card; a note from elsewhere raises no question.
                shadow=not context.writer.may_read(item.rule)
                or not pii_attribution.should_enforce_verdict(verdict, context),
                cards=page.cards(item),
            )
        return None
    written = pii.record_contact_value(
        dest,
        item.value,
        uid=page.uid,
        name=page.name,
        usage_class=pii.USAGE_CLASS_UNCLASSIFIED,
        field=name,
        source=page.source_ref,
        observed_at=now_iso(),
        index=index,
    )
    if written.path is None:
        return None
    return held_in(page.uid, name, written.path, filed_here=True)


#: The values this run put away, each with its page, without an answer about them.
_WAITING_NOW: set[tuple[str, str]] = set()


def waiting_since_now() -> frozenset[tuple[str, str]]:
    """The records and pages with a value withheld for want of an answer since the last call.
    A later run asks about them again, not the one that just did."""
    found = frozenset(_WAITING_NOW)
    _WAITING_NOW.clear()
    return found


def _withhold(page: _Page, item: Flagged, state: str, seems: str) -> str:
    """Put the value of *item* in its private place; what stands in for it on the page."""
    rule = page.rules[item.rule]
    name = rule.field_of(item.detector)
    cards = page.cards(item)
    held_in = None
    if (
        state == STATE_MATCHED
        and name in pii.RECORDABLE_CONTACT_FIELDS
        and own_field(item.detector) is None
        and cards.find(cards.key_of(item.value, exact=item.exact)) is None
    ):
        held_in = _file_contact(page, item, name)
    card = cards.put(
        item.value,
        page=page.uid if page.on_page else "",
        rule_field=(
            item.detector
            if own_field(item.detector) is not None
            else name or rule.page_type or item.detector
        ),
        state=state,
        held_in=held_in,
        exact=item.exact,
        seems=seems,
    )
    if state.startswith(WAITING):
        _WAITING_NOW.add((card.record_id, page.uid))
    return card.pointer


def _partly(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """Whether *a* and *b* overlap and neither is inside the other."""
    return a[0] < b[0] < a[1] < b[1] or b[0] < a[0] < b[1] < a[1]


def _around(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """Whether *b* is inside *a*."""
    return a[0] <= b[0] and b[1] <= a[1]


def _divided(
    groups: Iterable[_Group], *, withhold: bool = True
) -> tuple[dict[tuple[int, int], tuple[Flagged, str]], dict[tuple[int, int], str]]:
    """Where a pointer goes, with the item and state it stands for, and what the scrubber
    takes out, with its field.

    An address or number no rule looks for is the scrubber's, and any undecided one when
    not *withhold*. When it, or a value that may stay, partly overlaps something that leaves
    the page, it is withheld too, so that no piece of either is left; so is an undecided one
    around a withheld value, so that it can be read back whole. One that lies inside a
    withheld value is on that value's card.
    """
    withheld: dict[tuple[int, int], tuple[Flagged, str]] = {}
    aside: dict[tuple[int, int], str] = {}
    items: dict[tuple[int, int], tuple[Flagged, str]] = {}
    for group in groups:
        item = group.item
        for place in group.places:
            if item is not None:
                items.setdefault(place, (item, group.status))
            if group.decision == MATCH and item is not None:
                withheld[place] = (item, STATE_MATCHED)
            elif group.decision == UNSURE and group.field and (item is None or not withhold):
                aside[place] = group.field
            elif group.decision == UNSURE and item is not None:
                withheld.setdefault(place, (item, group.status))
    moved = True
    while moved:
        moved = False
        leaving = [*withheld, *aside]
        for place, stands_for in items.items():
            if place not in withheld and any(
                _partly(place, other)
                or (place in aside and other in withheld and _around(place, other))
                for other in leaving
            ):
                aside.pop(place, None)
                withheld[place] = stands_for
                moved = True
    return withheld, {
        place: name
        for place, name in aside.items()
        if not any(_around(other, place) for other in withheld)
    }


def _rewritten(
    text: str,
    stand_ins: Mapping[tuple[int, int], str],
    aside: Mapping[tuple[int, int], str],
) -> tuple[str, tuple[tuple[int, int, str], ...]]:
    """*text* with its stand-ins, and where the places *aside* are in it.

    Places that overlap are replaced as one, by all their stand-ins.
    """
    regions: list[tuple[int, int, list[str]]] = []
    for (start, end), stand_in in sorted(stand_ins.items()):
        if regions and start < regions[-1][1]:
            a, b, there = regions[-1]
            regions[-1] = (a, max(b, end), there if stand_in in there else [*there, stand_in])
        else:
            regions.append((start, end, [stand_in]))
    out: list[str] = []
    moved: list[tuple[int, int, str]] = []
    at = length = 0
    for start, end, there in [*regions, (len(text), len(text), [])]:
        # What the scrubber takes out lies between two regions, whole or, when no rule
        # looks for it, as the part that is left of it.
        for (a, b), name in aside.items():
            if a < start and at < b:
                a, b = max(a, at), min(b, start)
                moved.append((a - at + length, b - at + length, name))
        for part in (text[at:start], " ".join(there)):
            out.append(part)
            length += len(part)
        at = end
    return "".join(out), tuple(sorted(moved))


def settle_text(
    text: str,
    *,
    page: str,
    page_type: str | None,
    page_name: str | None,
    source_ref: str,
    context: AttributionContext,
    need_answer: bool = False,
    fields: Mapping[tuple[int, int], str] | None = None,
    on_page: bool = True,
    keep_cleared: bool = True,
    opened: Opened | None = None,
    only_private: bool = False,
) -> Settled:
    """Settle every value the privacy rules flag in *text*, the body of page *page*.

    Returns the text with a pointer for each value that is matched or undecided and without
    the values a setting stores nowhere, and the values that may stay. An email address or
    phone number no rule looks for stays; ``athenaeum privacy scrub`` can take it off a page
    later.

    *fields* names the places in *text* that are each the whole value of a frontmatter field.
    What a rule flags in one is decided about, and leaves, as a whole.

    With *need_answer* nothing is withheld for want of one: the text is that of a page that
    is there already. With *only_private* only what is on record as private leaves it.

    For text about the page that does not go on it (:mod:`athenaeum.queue_privacy`):
    without *on_page* the page does not count as one that carries the pointers, and without
    *keep_cleared* no value stays. *opened* keeps what was read for the next text.

    Raises:
        UndecidedText: a detector failed, or with *need_answer* not one of the values could be
            decided about now. Nothing is on the page yet; the note is retried.
    """
    if context.store is None:
        return Settled(text)
    decider = _DECIDER.get()
    rules = awake_rules(context.config)
    linked = page_links(context.store, context.config, text, location=context.location)
    this: list[tuple[_Page, list[Any]]] = []

    def this_page() -> tuple[_Page, list[Any]]:
        if not this:
            this.append(
                opened.page(context, uid=page, page_type=page_type)
                if opened is not None
                else _open_page(
                    context, uid=page, page_type=page_type, name=page_name, source_ref=source_ref
                )
            )
            this[0][0].on_page = on_page
        return this[0]

    def may_stay(rule: str, value: str) -> bool:
        if decider is None or not keep_cleared:
            return False
        state, patterns = this_page()
        return _may_stay(state, rule, value, patterns)

    reading = _Reading(rules, text, page_type, context.config, fields, linked, may_stay)
    items = reading.items
    if reading.failed:
        if decider is None:
            return Settled(text)
        decider.failed = True
        raise UndecidedText("a privacy detector failed, so the page was not written")
    for setting in reading.dropped.values():
        note_discard(setting)
    if decider is None:
        groups = list(reading.groups(_standing_clears(context, page, items) if items else {}))
        _, aside = _divided((g for g in groups if g.field is not None), withhold=False)
        undecided = _rewritten(reading.text, {}, aside)[1]
        return Settled(reading.text, (), _cleared(groups), undecided, bool(reading.dropped))
    decided: dict[str, str] = {}
    seems: dict[str, str] = {}
    asked: frozenset[str] = frozenset()
    stand_ins: dict[tuple[int, int], str] = {}
    if items:
        state, patterns = this_page()
        decided, seems, asked = _decide(
            state,
            [i for i in items if i.whole],
            reading.text,
            patterns,
            decider,
            # The name goes into the question, so it is read like the text.
            shown_name=_Reading(rules, page_name or "", page_type, context.config).text,
        )
        if need_answer and decided and all(d.startswith(WAITING) for d in decided.values()):
            raise UndecidedText("no value could be decided about")
        if not keep_cleared:
            decided = {i: d for i, d in decided.items() if d != CLEAR}
        if only_private:
            decided = {i.id: MATCH if decided.get(i.id) == MATCH else CLEAR for i in items}
    groups = list(reading.groups(decided))
    withheld, aside = _divided(groups)
    made: dict[tuple[str, str, str, str], str] = {}
    for (start, end), (item, card_state) in sorted(withheld.items()):
        written = reading.text[start:end]
        slot = (item.rule, item.detector, card_state, written)
        if slot not in made:
            made[slot] = _withhold(
                state, replace(item, value=written), card_state, seems.get(item.id, "")
            )
        stand_ins[start, end] = made[slot]
    settled, undecided = _rewritten(reading.text, stand_ins, aside)
    outcomes = tuple(
        Outcome(i.rule, i.detector, _answer(decided.get(i.id, UNSURE)), i.id in asked)
        for i in items
    )
    if outcomes:
        counts = {d: sum(o.decision == d for o in outcomes) for d in (MATCH, CLEAR, UNSURE)}
        log.info("privacy: page %s: %s", page, ", ".join(f"{n} {d}" for d, n in counts.items()))
    return Settled(settled, outcomes, _cleared(groups), undecided, bool(reading.dropped))


def masked_text(
    text: str, *, page: str, standing: Standing | None, config: dict[str, Any] | None
) -> tuple[str, int]:
    """*text* with a fixed marker for each value a rule flags and nobody cleared, and how many.

    Reads only: no model is asked, no card or decision is written. Without *standing*
    nothing is looked up at all, and every flagged value is masked. A text a detector fails
    on gives nothing but the marker.
    """
    reading = _Reading(awake_rules(config), text, None, config)
    if reading.failed:
        return withheld_marker("privacy"), 1
    decided = standing.of(page, reading.items) if standing and reading.items else {}
    withheld, _ = _divided(reading.groups(decided))
    stand_ins = {place: withheld_marker(item.rule) for place, (item, _) in withheld.items()}
    return _rewritten(reading.text, stand_ins, {})[0], len(withheld) + len(reading.dropped)


def _cleared(groups: Iterable[_Group]) -> frozenset[str]:
    """The values that may stay, normalised."""
    return frozenset(g.norm for g in groups if g.decision == CLEAR)


def settle_parts(
    parts: Sequence[str],
    *,
    store: StorageFacade,
    page: str,
    page_type: str | None,
    page_name: str | None,
    source_ref: str,
    entity_index: EntityIndex | None = None,
    context: Callable[[], AttributionContext] | None = None,
    fields: Mapping[int, str] | None = None,
    writer: NoteRights = ALL_RIGHTS,
    only_private: bool = False,
) -> list[str]:
    """Settle the texts a writer other than the tier-3 merge puts on page *page*.

    For a writer whose text is not scrubbed. *parts* are settled together, so a page costs at
    most one call. Outside :func:`deciding` the parts come back as they are. *context* gives the
    attribution context when the caller has one for many pages. *fields* names those of
    *parts*, by their number, that are the value of a frontmatter field, as a card does
    (:func:`~athenaeum.storage.own_field`). *writer* is what the writer of the note may read.

    Raises:
        UndecidedText: as :func:`settle_text`; nothing may be written.
    """
    given = list(parts)
    decider = _DECIDER.get()
    if decider is None or not page:
        return given
    config = decider.config
    rules = awake_rules(config)
    if not any(flagged_spans(rules, part, page_type, config) for part in given):
        return given
    # Tells the texts apart again. Its number is new each time, so no text can have it.
    mark = f"\n\n<!-- {secrets.token_hex(8)} -->\n\n"
    built = (
        context()
        if context is not None
        else pii_attribution.build_attribution_context(store, config, entity_index=entity_index)
    )
    joined, whole, lead = _as_one_text(given, fields or {}, mark, rules, config)
    settled = settle_text(
        joined,
        page=page,
        page_type=page_type,
        page_name=page_name,
        source_ref=source_ref,
        context=built if writer is ALL_RIGHTS else replace(built, writer=writer),
        fields=whole,
        only_private=only_private,
    ).text.split(mark)
    if len(settled) != len(given):
        decider.failed = True
        raise UndecidedText("a flagged value reaches over the end of a text")
    return [part.removeprefix(before) for part, before in zip(settled, lead, strict=True)]


def settle_note(
    meta: Mapping[str, Any], body: str, *, store: StorageFacade, page_type: str | None, **page: Any
) -> tuple[dict[str, Any], str]:
    """:func:`settle_parts` for the *body* of a note and the frontmatter it brings along.

    Each text and number in a field is looked at on its own, also inside lists and mappings;
    the rest of the field stays as it is. When it is private, or nobody is sure, a pointer
    stands for it (athenaeum#4000). What no detector flags is not noticed, nor is the name of
    a field, nor a field athenaeum reads itself or a setting keeps anywhere else.
    """
    decider = _DECIDER.get()
    config = None if decider is None else decider.config
    leaves: list[tuple[tuple[Any, ...], str, str]] = []
    rules = awake_rules(config) if decider is not None else ()
    for name, value in meta.items() if decider is not None else ():
        if (
            isinstance(name, str)
            and may_be_private(name)
            and placement_for(config, page_type=page_type, field=name).stays_on_page
        ):
            for path, leaf in _leaves(value, (name,)):
                shown = ".".join(str(part) for part in path if not isinstance(part, int))
                written = str(leaf)
                if is_adapter_id(name, written):
                    continue
                # Only what is flagged goes into the question, so a long list costs nothing.
                if flagged_spans(rules, _lead(shown, rules, config) + written, page_type, config):
                    kind = WHOLE_FIELD if isinstance(leaf, str) else NUMBER_FIELD
                    leaves.append((path, written, f"{kind}{shown}"))
    text, *values = settle_parts(
        [body, *(written for _, written, _ in leaves)],
        store=store,
        page_type=page_type,
        fields={n: named for n, (_, _, named) in enumerate(leaves, start=1)},
        **page,
    )
    changed = dict(meta)
    for (path, before, _), after in zip(leaves, values, strict=True):
        if after != before:
            changed = _with_leaf(changed, path, after)
    return changed, text


def _as_one_text(
    parts: Sequence[str],
    fields: Mapping[int, str],
    mark: str,
    rules: Sequence[PrivacyRule],
    config: dict[str, Any] | None,
) -> tuple[str, dict[tuple[int, int], str], list[str]]:
    """*parts* as one text, with *mark* between them: the text, where in it each of *fields*
    is, and what was put before each part. The name of a field is read with its value: it can
    say what the value is."""
    named = {n: _lead(own_field(name) or "", rules, config) for n, name in fields.items()}
    lead = [named.get(n, "") for n in range(len(parts))]
    whole: dict[tuple[int, int], str] = {}
    at = 0
    for number, part in enumerate(parts):
        at += len(lead[number])
        if number in fields:
            whole[at, at + len(part)] = fields[number]
        at += len(part) + len(mark)
    return mark.join(map("".join, zip(lead, parts, strict=True))), whole, lead


def _lead(name: str, rules: Sequence[PrivacyRule], config: dict[str, Any] | None) -> str:
    """What stands before the value of the field *name* in a question. Nothing when the name
    itself has something flagged in it: a pointer cannot stand in a name."""
    lead = f"{' '.join(name.split())}: "
    return "" if flagged_spans(rules, lead, None, config) else lead


def _leaves(
    value: Any, path: tuple[Any, ...]
) -> Iterator[tuple[tuple[Any, ...], str | int | float]]:
    """The texts and numbers in *value*, the value of a field, each with where it is."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from _leaves(inner, (*path, key))
    elif isinstance(value, list):
        for number, inner in enumerate(value):
            yield from _leaves(inner, (*path, number))
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        yield path, value


def field_values(meta: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """Each text and number in the frontmatter *meta*, with the name of its field."""
    for name, value in meta.items():
        for path, leaf in _leaves(value, (name,)):
            yield ".".join(str(part) for part in path if not isinstance(part, int)), str(leaf)


def _with_leaf(within: Any, path: tuple[Any, ...], value: str) -> Any:
    """A copy of *within* that has *value* at *path*."""
    if not path:
        return value
    copied = list(within) if isinstance(within, list) else dict(within)
    copied[path[0]] = _with_leaf(within[path[0]], path[1:], value)
    return copied
