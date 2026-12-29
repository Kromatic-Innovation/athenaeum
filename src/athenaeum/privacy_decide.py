# SPDX-License-Identifier: Apache-2.0
"""Match or clear: what happens to a value a privacy rule's detector flagged (athenaeum#3999).

A detector only flags. :func:`settle_text` decides each flagged value of a compiled page:

* **match**: it is what the rule describes. The value goes to the rule's private place and
  a pointer stands in for it on the page;
* **clear**: it is not. It stays on the page and the decision is recorded
  (:mod:`athenaeum.storage.clears`), so it is not asked again;
* **unsure**: anything else. It does not stay on the page and nothing is recorded.

A model is asked only about values with no decision yet, in one call per page
(:func:`decide_values`). No client, a failed call, a reached budget, a reply that cannot
be read, an answer about something that was not asked, a clears ledger or key that cannot
be read: each of these is *unsure*.

The compile reaches the model through a context variable (:func:`deciding`), because the
step sits inside a helper both transports share. Outside such a block no model is asked
and nothing is withheld here; only recorded clears count.

*Is it this kind of information?* is decided here. *Whose is it?* stays with
:mod:`athenaeum.pii_attribution`, which is asked when a match can be filed.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from athenaeum import contact_patterns, pii, pii_attribution, spend_settings
from athenaeum.clock import now_iso
from athenaeum.models import TokenUsage, cache_usage_counts
from athenaeum.pii_attribution import AttributionContext
from athenaeum.pii_classification_decision import NOT_PII_CLASSES
from athenaeum.privacy_rules import (
    CLEAR,
    MATCH,
    UNSURE,
    PrivacyRule,
    active_rules,
    awake_rules,
    detect,
)
from athenaeum.prompt_safety import defang_tag, fence_untrusted
from athenaeum.provider import (
    LLMBackend,
    resolve_max_tokens,
    resolve_thinking,
    response_text,
    with_retry,
)
from athenaeum.sensitivity import available_classes
from athenaeum.storage import (
    ANY_PAGE,
    BY_ALLOWLIST,
    BY_LIBRARIAN,
    BY_NAME_FIELD,
    BY_OPERATOR,
    OUTCOME_CLEAR,
    OUTCOME_REVOKED,
    STATE_MATCHED,
    STATE_UNSURE,
    AccessDenied,
    Cards,
    Clear,
    Clears,
    ClearsUnreadable,
    ConflictError,
    DiscardedPlacement,
    HeldIn,
    StorageConfigError,
    ValueKey,
    append_clears,
    discard_marker,
    field_destination,
    local,
    note_discard,
    open_value_key,
    placeholder_spans,
    read_clears,
    reconcile_allowlist,
    route_for,
    rule_revision,
)
from athenaeum.verdicts import iter_live_entries

if TYPE_CHECKING:
    from athenaeum.provider import MessageParam, ThinkingConfigParam
    from athenaeum.storage import StorageFacade

__all__ = [
    "Flagged",
    "Outcome",
    "PRIVACY_DECIDE_SYSTEM",
    "Settled",
    "UndecidedText",
    "decide_values",
    "deciding",
    "parse_decision",
    "settle_text",
]

log = logging.getLogger(__name__)

#: The decision step's system prompt; the text is in ``prompts/privacy_decide.md``.
PRIVACY_DECIDE_SYSTEM: str = local.resource(
    "athenaeum.prompts", "privacy_decide.md"
).decode("utf-8")

_PROMPT_SHA256 = hashlib.sha256(PRIVACY_DECIDE_SYSTEM.encode("utf-8")).hexdigest()

_MAX_TOKENS = 2048
#: The most values one call asks about; the rest are unsure this time.
_MAX_VALUES = 40
_LEAD_CHARS = 600
_WINDOW_CHARS = 400
_TEXT_MAX_CHARS = 12_000
_VALUES_MAX_CHARS = 8_000
#: Detectors whose values :func:`~athenaeum.pii_attribution.scrub_compiled_contact_tokens`
#: takes off the page when they stay undecided.
_SCRUBBED_DETECTORS = frozenset({"email", "phone"})


class UndecidedText(Exception):
    """A text has something undecided that cannot be kept apart, so it is not written.

    Never carries a value. The raw note stays and the next run tries again.
    """


@dataclass(frozen=True)
class Flagged:
    """One value one rule flagged on a page. ``spans`` are its places in the text."""

    id: str
    value: str
    rule: str
    detector: str
    spans: tuple[tuple[int, int], ...]

    @property
    def exact(self) -> bool:
        """Whether only the same text is the same value: so for all but an address or number."""
        return self.detector not in _SCRUBBED_DETECTORS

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
    """A settled text. ``cleared`` holds the values that may stay, normalised."""

    text: str
    outcomes: tuple[Outcome, ...] = ()
    cleared: frozenset[str] = frozenset()


@dataclass
class _Decider:
    client: LLMBackend | None
    config: dict[str, Any] | None
    usage: TokenUsage | None
    may_ask: Callable[[], bool]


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


def _excerpt(text: str, items: Sequence[Flagged]) -> tuple[str, frozenset[str]]:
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
    parts = "\n...\n".join(text[start:end] for start, end in windows)
    return parts + ("\n..." if windows[-1][1] < len(text) else ""), frozenset(seen)


def _fenced(text: str, tag: str, max_chars: int) -> str:
    """*text* in the fence *tag*, unable to close it or to open another of the question's."""
    for other in ("page", "flagged_values", "page_text"):
        text = defang_tag(text, other)
    return fence_untrusted(text, tag=tag, max_chars=max_chars)


def _user_message(
    items: Sequence[Flagged],
    excerpt: str,
    *,
    page_name: str | None,
    page_type: str | None,
    rules: Mapping[str, PrivacyRule],
) -> str:
    lines = ["Rules:"]
    for name in dict.fromkeys(i.rule for i in items):
        lines.append(f"\n{name}: {rules[name].description}")
    page = json.dumps({"name": page_name or "", "type": page_type or "unknown"}, ensure_ascii=False)
    values = "\n".join(
        json.dumps({"id": i.id, "rule": i.rule, "value": i.value}, ensure_ascii=False)
        for i in items
    )
    return "\n".join(
        [
            *lines,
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
    decoder = json.JSONDecoder(object_pairs_hook=_no_double_keys)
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


def parse_decision(text: str, asked: Iterable[Flagged]) -> dict[str, str]:
    """``{id: match | clear}`` from the model's reply; every other id is unsure.

    The reply must hold exactly one JSON object. An entry counts only when it names an id
    that was asked with the rule it was asked for. An id with two different answers, or
    also named under another rule, is unsure.
    """
    payload = _only_object(text)
    decisions = payload.get("decisions") if payload is not None else None
    rule_of = {item.id: item.rule for item in asked}
    seen: dict[str, set[str]] = {}
    for entry in decisions if isinstance(decisions, list) else []:
        if not isinstance(entry, dict):
            continue
        item_id, rule = entry.get("id"), entry.get("rule")
        if isinstance(item_id, str) and item_id in rule_of:
            answer = str(entry.get("decision")) if rule == rule_of[item_id] else UNSURE
            seen.setdefault(item_id, set()).add(answer)
    return {
        item_id: next(iter(answers))
        for item_id, answers in seen.items()
        if len(answers) == 1 and answers <= {MATCH, CLEAR}
    }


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
) -> dict[str, str]:
    """Ask the model about *items*, in one call. ``{id: match | clear}``; never raises.

    An id that is not in the answer is unsure: the call failed, the reply could not be
    read or was cut off, or the model was not sure.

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
    excerpt, shown = _excerpt(text, listed)
    listed = [item for item in listed if item.id in shown]
    if len(listed) < len(items):
        log.info("privacy: %d flagged value(s) not asked about", len(items) - len(listed))
    if not listed:
        return {}
    ids = {f"v{secrets.token_hex(6)}": item.id for item in listed}
    listed = [replace(item, id=new) for new, item in zip(ids, listed, strict=True)]
    model = get_privacy_model(config)
    message = _user_message(
        listed, excerpt, page_name=page_name, page_type=page_type, rules=rules
    )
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
                system=PRIVACY_DECIDE_SYSTEM,
                messages=cast("list[MessageParam]", [{"role": "user", "content": message}]),
            ),
            description="privacy_decide",
        )
    except Exception as exc:  # noqa: BLE001 -- a failed call leaves every value undecided
        log.warning("privacy: the decision call failed (%s)", type(exc).__name__)
        return {}
    if usage is not None and hasattr(response, "usage"):
        usage.add(*cache_usage_counts(response), model=model, knob="privacy")
    if getattr(response, "stop_reason", None) == "max_tokens":
        log.warning("privacy: the decision reply was cut off")
        return {}
    try:
        answers = parse_decision(response_text(response), listed)
    except (AttributeError, IndexError, ValueError):
        log.warning("privacy: the decision reply could not be read")
        return {}
    return {ids[item_id]: decision for item_id, decision in answers.items()}


# ---------------------------------------------------------------------------
# Finding the flagged values
# ---------------------------------------------------------------------------


def _discarded(
    rule: PrivacyRule, detector: str, page_type: str | None, config: dict[str, Any] | None
) -> bool:
    """Whether a setting stores the contact values of *detector* on this page nowhere.

    The scrubber drops such a value without a trace; settling it would leave one.
    """
    name = rule.field_of(detector)
    if detector not in _SCRUBBED_DETECTORS or page_type is None or name is None:
        return False
    try:
        return route_for(page_type, name, config=config).discarded
    except StorageConfigError:
        return False


def _widened(
    start: int,
    end: int,
    detector: str,
    placeholders: Sequence[tuple[int, int, str]],
    known: set[str],
) -> tuple[int, int] | None:
    """The span to settle for a hit at *start*, *end*; ``None`` when it needs none.

    A hit inside a pointer or a discard marker is part of our own text. One that reaches
    over a pointer's edge takes the whole pointer along, so what it withholds still leads
    to the pointer's value. A name nobody knows may be a value, or a rule since removed: a
    hit in such a pointer moves it whole. Address and number patterns cannot reach over an
    edge, and the scrubber looks for exactly what they match, so theirs stay as they are.
    """
    for a, b, name in placeholders:
        if end <= a or b <= start:
            continue
        if a <= start and end <= b and name in known:
            return None
        if detector not in _SCRUBBED_DETECTORS:
            start, end = min(start, a), max(end, b)
    return start, end


def _known_names(rules: Sequence[PrivacyRule], config: dict[str, Any] | None) -> set[str]:
    """What a pointer may name: the rules in effect and the sensitivity classes."""
    return {r.name for r in (*rules, *active_rules(config))} | set(available_classes(config))


def _hits(
    rules: Sequence[PrivacyRule],
    text: str,
    page_type: str | None,
    config: dict[str, Any] | None,
) -> tuple[list[tuple[int, int, str, str]], list[tuple[int, int, str]], bool]:
    """``(start, end, rule, detector)`` of what *rules* flag in *text*; the places of what
    a setting stores nowhere, with the detector's field; and whether a detector failed."""
    placeholders = placeholder_spans(text)
    known = _known_names(rules, config) if placeholders else set()
    by_name = {rule.name: rule for rule in rules}
    hits: list[tuple[int, int, str, str]] = []
    discarded: list[tuple[int, int, str]] = []
    failed = False
    for hit in detect(rules, text):
        if hit.span is None:
            failed = True
            continue
        span = _widened(*hit.span, hit.detector, placeholders, known)
        if span is None or span[1] <= span[0]:
            continue
        rule = by_name[hit.rule]
        if _discarded(rule, hit.detector, page_type, config):
            discarded.append((*span, str(rule.field_of(hit.detector))))
        else:
            hits.append((*span, hit.rule, hit.detector))
    return hits, discarded, failed


def _without_discarded(
    rules: Sequence[PrivacyRule], text: str, page_type: str | None, config: dict[str, Any] | None
) -> str:
    """*text* without the values a setting stores nowhere, when a longer value holds one.

    The scrubber drops such a value from the page, but the longer one is stored first.
    """
    hits, discarded, _failed = _hits(rules, text, page_type, config)
    others = {(start, end) for start, end, *_rest in hits}
    if not any(
        a < end and start < b and (a, b) != (start, end)
        for a, b, _ in discarded
        for start, end in others
    ):
        return text
    for name in {(text[a:b], name): name for a, b, name in discarded}.values():
        note_discard(route_for(page_type, name, config=config).rule)
    return _replaced(text, {((a, b), "") for a, b, _ in discarded})


def _flagged(
    rules: Sequence[PrivacyRule],
    text: str,
    page_type: str | None,
    config: dict[str, Any] | None,
) -> tuple[list[Flagged], bool]:
    """The flagged values of *text*, and whether a detector failed on it.

    A value a setting stores nowhere is not among them, whichever other rule flags it too:
    it is left to the scrubber, which drops it.
    """
    hits, dropped, failed = _hits(rules, text, page_type, config)
    discarded = {contact_patterns.normalize_identifier(text[a:b]) for a, b, _ in dropped}
    spans: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    for start, end, rule, detector in hits:
        slot = (contact_patterns.normalize_identifier(text[start:end]), rule, detector)
        spans.setdefault(slot, []).append((start, end))
    items = [
        Flagged(f"v{n}", text[places[0][0] : places[0][1]], rule, detector, tuple(places))
        for n, ((norm, rule, detector), places) in enumerate(spans.items(), start=1)
        if norm not in discarded
    ]
    return items, failed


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
    _cards: dict[str, Cards] = field(default_factory=dict)

    @property
    def store(self) -> StorageFacade:
        assert self.context.store is not None
        return self.context.store

    def cards(self, rule: str) -> Cards:
        if rule not in self._cards:
            self._cards[rule] = Cards(
                self.store, self.context.config, self.rules[rule], self.key
            )
        return self._cards[rule]

    def _gone(self, uid: str) -> bool:
        index = self.context.entity_index
        return index is not None and index.get_by_uid(uid) is None

    def held(self, item: Flagged) -> str | None:
        """How *item* was matched before: ``"here"`` for this page, ``"gone"``, or ``None``.

        ``"gone"``: no page that carried the pointer exists. A run that stopped between
        filing a value and writing its new page tries again under another uid.
        """
        try:
            cards = self.cards(item.rule)
            card = cards.find(cards.key_of(item.value, exact=item.exact))
        except DiscardedPlacement:
            return None
        if card is None or card.state != STATE_MATCHED:
            return None
        if self.uid in card.pages:
            return "here"
        return "gone" if all(self._gone(uid) for uid in card.pages) else None

    def clear_of(self, item: Flagged, *, by: str, model: str | None = None) -> Clear:
        prompt = None if model is None else _PROMPT_SHA256
        return Clear(
            page=self.uid,
            rule=item.rule,
            rev=rule_revision(self.rules[item.rule]),
            key=self.key.of(item.value),
            by=by,
            model=model,
            prompt=prompt,
        )

    def record(self, rows: Sequence[Clear]) -> bool:
        """Write *rows*; ``False`` when they could not be written, so do not count."""
        try:
            append_clears(self.store, rows, location=self.context.location)
        except AccessDenied:
            raise
        except (OSError, ConflictError) as exc:
            log.warning("privacy: clears could not be recorded (%s)", type(exc).__name__)
            return False
        return True


def _allowed_values(context: AttributionContext) -> tuple[set[tuple[str, str]], list[Any]]:
    """The ``(page, value)`` pairs settled as not private elsewhere, and the pattern entries."""
    assert context.store is not None
    entries, errors = pii.stored_pii_allowlist(context.store, location=context.location)
    if errors:
        log.warning("privacy: %d allowlist entries cannot be used", len(errors))
    pairs = {(ANY_PAGE, e.value) for e in entries if e.value is not None}
    for _, verdict in iter_live_entries(context.store, location=context.location):
        if verdict.verdict not in NOT_PII_CLASSES or not verdict.separator:
            continue
        value = str(verdict.separator[0])
        # The pair is ``<page>+<value>`` in sorted order (athenaeum.verdicts.make_pair_key).
        page = verdict.pair.removeprefix(f"{value}+").removesuffix(f"+{value}")
        if page and page != verdict.pair:
            pairs.add((page, value))
    return pairs, [e for e in entries if e.pattern is not None]


def _open_page(
    context: AttributionContext,
    *,
    uid: str,
    page_type: str | None,
    name: str | None,
    source_ref: str,
) -> tuple[_Page, list[Any]]:
    """The :class:`_Page` of *uid*, with the allowlist brought into the clears ledger."""
    rules = {rule.name: rule for rule in active_rules(context.config)}
    key = open_value_key(lambda: context.value_key_secret)
    clears: Clears | None = None
    patterns: list[Any] = []
    if key is not None and uid:
        assert context.store is not None
        try:
            clears = read_clears(context.store, location=context.location)
            allowed, patterns = _allowed_values(context)
            wanted = {
                (page, rule.name, key.of(value)): rule_revision(rule)
                for page, value in allowed
                for rule in rules.values()
                if detect([rule], value)
            }
            clears = reconcile_allowlist(
                context.store, clears, wanted, location=context.location
            )
        except AccessDenied:
            raise
        except (ClearsUnreadable, OSError, ConflictError) as exc:
            log.warning("privacy: recorded decisions cannot be used: %s", type(exc).__name__)
            clears, patterns = None, []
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
    """The items with a recorded clear, for a caller outside :func:`deciding`.

    Reads only. An allowlist row is left out: only :func:`_open_page` checks that the
    entry it stands for still exists.
    """
    key = open_value_key(lambda: context.value_key_secret)
    if key is None or context.store is None:
        return {}
    try:
        clears = read_clears(context.store, location=context.location)
    except ClearsUnreadable:
        return {}
    revs = {rule.name: rule_revision(rule) for rule in active_rules(context.config)}
    found = {
        i.id: clears.standing(uid, i.rule, key.of(i.value), revs[i.rule]) for i in items
    }
    return {
        i: CLEAR
        for i, row in found.items()
        if row is not None and row.by != BY_ALLOWLIST
    }


def _recorded(page: _Page, items: Sequence[Flagged]) -> dict[str, str]:
    """The decisions *items* already have: a recorded clear, or a value held for this page.

    What a person wrote (an operator's row, the allowlist, a "not PII" verdict) comes
    first, then a match for this page, then this page's own clear, and last a match for
    pages that are gone.
    """
    out: dict[str, str] = {}
    for item in items:
        standing = None
        if page.clears is not None:
            rev = rule_revision(page.rules[item.rule])
            standing = page.clears.standing(page.uid, item.rule, page.key.of(item.value), rev)
        if standing is not None and standing.by in (BY_OPERATOR, BY_ALLOWLIST):
            out[item.id] = CLEAR
            continue
        held = page.held(item)
        if held == "here":
            out[item.id] = MATCH
        elif standing is not None:
            out[item.id] = CLEAR
        elif held == "gone":
            out[item.id] = MATCH
    return out


def _decide(
    page: _Page,
    items: Sequence[Flagged],
    text: str,
    patterns: list[Any],
    decider: _Decider,
) -> tuple[dict[str, str], frozenset[str]]:
    """``{id: decision}`` for every item, and the ids the model was asked about."""
    decided = _recorded(page, items)
    if page.clears is None:
        return {i.id: decided.get(i.id, UNSURE) for i in items}, frozenset()
    named = set(pii.name_field_pii_values({"name": page.name})) if page.name else set()
    rows: dict[str, Clear] = {}
    for item in items:
        if item.id in decided and decided[item.id] == CLEAR:
            continue
        if item.value in named:
            decided[item.id] = CLEAR
            row = page.clear_of(item, by=BY_NAME_FIELD)
            if page.clears.last(*row.slot) != row:
                rows[item.id] = row
        elif pii.allowlist_matches(item.value, patterns):
            decided[item.id] = CLEAR  # a pattern has no one value a row could name
    # What one rule matched is off the page, whatever another rule would say of it.
    matched = {i.norm for i in items if decided.get(i.id) == MATCH}
    open_items = [i for i in items if i.id not in decided and i.norm not in matched]
    asked: frozenset[str] = frozenset()
    if open_items and decider.client is not None and decider.may_ask():
        asked = frozenset(i.id for i in open_items)
        answers = decide_values(
            open_items,
            text,
            page_name=page.name,
            page_type=page.page_type,
            rules=page.rules,
            client=decider.client,
            config=decider.config,
            usage=decider.usage,
        )
        model = get_privacy_model(decider.config)
        for item in open_items:
            if item.id in answers:
                decided[item.id] = answers[item.id]
                row = page.clear_of(item, by=BY_LIBRARIAN, model=model)
                last = page.clears.last(*row.slot)
                if answers[item.id] == CLEAR:
                    rows[item.id] = row
                elif last is not None and last.outcome == OUTCOME_CLEAR:
                    # An older clear that no longer counts here must not count elsewhere.
                    rows[item.id] = replace(row, outcome=OUTCOME_REVOKED)
    if rows and not page.record(list(rows.values())):
        for item_id, row in rows.items():
            if row.outcome == OUTCOME_CLEAR:
                decided[item_id] = UNSURE
    return {i.id: decided.get(i.id, UNSURE) for i in items}, asked


def _file_contact(page: _Page, item: Flagged, name: str) -> HeldIn | None:
    """File a matched contact value on the contact record of whoever has it.

    ``None`` when no contact record is its place: no setting takes the field off the
    page, or it is not clear whose the value is. The card then holds it.
    """
    context = page.context
    dest = field_destination(
        page.store,
        context.config,
        uid=page.uid,
        field=name,
        page_type=page.page_type,
        entity_page_type=pii.entity_page_type,
    )
    if dest is None or not page.uid:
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

    records = pii.resolve_contact_records(dest.root, item.value, index=index)
    own = pii.resolve_contact_record_for_uid(dest.root, page.uid)
    for record in [*records, *([own] if own is not None else [])]:
        meta = pii.read_bounce_record(record)
        uid = pii.uid_on_record(record)
        for listing in pii.RECORDABLE_CONTACT_FIELDS:
            listed = meta.get(listing)
            if uid and isinstance(listed, list) and item.norm in {
                contact_patterns.normalize_identifier(str(v)) for v in listed
            }:
                return held_in(uid, listing, record)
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
                shadow=not pii_attribution.should_enforce_verdict(verdict, context),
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


def _withhold(page: _Page, item: Flagged, text: str, state: str) -> str:
    """Put *text*, *item*'s value as it is written at one place, in its private place.

    Returns what stands in for it on the page.
    """
    rule = page.rules[item.rule]
    name = rule.field_of(item.detector)
    try:
        cards = page.cards(item.rule)
        held_in = None
        if (
            state == STATE_MATCHED
            and name in pii.RECORDABLE_CONTACT_FIELDS
            and cards.find(cards.key_of(text, exact=item.exact)) is None
        ):
            held_in = _file_contact(page, item, name)
        card = cards.put(
            text,
            page=page.uid,
            rule_field=name or rule.page_type or item.detector,
            state=state,
            held_in=held_in,
            exact=item.exact,
        )
    except DiscardedPlacement as exc:
        if state != STATE_MATCHED:
            raise UndecidedText(
                f"a value flagged by privacy rule '{rule.name}' is undecided, and a setting "
                "stores what that rule matches nowhere"
            ) from None
        note_discard(exc.rule)
        return discard_marker(rule.name)
    return card.pointer


def _places(text: str, items: Sequence[Flagged], item: Flagged) -> list[tuple[int, int]]:
    """Every place *item*'s value stands in *text*, flagged there or not.

    A place inside a longer flagged value (``ann@...`` inside ``joann@...``) is that
    value's, not this one's.
    """
    longer = [s for other in items if other.norm != item.norm for s in other.spans]
    out = set(item.spans)
    for token in {text[a:b] for a, b in item.spans}:
        for found in re.finditer(re.escape(token), text):
            start, end = found.span()
            if not any(a <= start and end <= b and b - a > end - start for a, b in longer):
                out.add((start, end))
    return sorted(out)


def _replaced(text: str, replacements: Iterable[tuple[tuple[int, int], str]]) -> str:
    """*text* with each span replaced; spans that overlap are replaced as one."""
    regions: list[tuple[int, int, list[str]]] = []
    for (start, end), stand_in in sorted(replacements):
        if regions and start < regions[-1][1]:
            a, b, stand_ins = regions[-1]
            if stand_in not in stand_ins:
                stand_ins.append(stand_in)
            regions[-1] = (a, max(b, end), stand_ins)
        else:
            regions.append((start, end, [stand_in]))
    for start, end, stand_ins in reversed(regions):
        text = text[:start] + " ".join(stand_ins) + text[end:]
    return text


def settle_text(
    text: str,
    *,
    page: str,
    page_type: str | None,
    page_name: str | None,
    source_ref: str,
    context: AttributionContext,
) -> Settled:
    """Settle every value the privacy rules flag in *text*, the body of page *page*.

    Returns the text with a pointer for each matched value, and the values that may stay.
    An undecided email address or phone number is left for the scrubber, which the caller
    runs next; any other undecided value is withheld here, so none is left on the page.

    Raises:
        UndecidedText: a detector failed, or an undecided value has no place to be kept.
            Nothing is on the page yet; the note is retried.
    """
    if context.store is None:
        return Settled(text)
    decider = _DECIDER.get()
    rules = awake_rules(context.config)
    if decider is not None:
        text = _without_discarded(rules, text, page_type, context.config)
    items, failed = _flagged(rules, text, page_type, context.config)
    if failed and decider is not None:
        raise UndecidedText("a privacy detector failed, so the page was not written")
    if not items:
        return Settled(text)
    if decider is None:
        return Settled(text, cleared=_cleared(items, _standing_clears(context, page, items)))
    state, patterns = _open_page(
        context, uid=page, page_type=page_type, name=page_name, source_ref=source_ref
    )
    decided, asked = _decide(state, items, text, patterns, decider)
    replacements: list[tuple[tuple[int, int], str]] = []
    by_value: dict[str, list[Flagged]] = {}
    for item in items:
        by_value.setdefault(item.norm, []).append(item)
    for same in by_value.values():
        matched = next((i for i in same if decided[i.id] == MATCH), None)
        if matched is not None:
            chosen, card_state = matched, STATE_MATCHED
        elif all(decided[i.id] == CLEAR for i in same):
            continue
        elif any(i.detector in _SCRUBBED_DETECTORS for i in same):
            continue
        else:
            chosen = next(i for i in same if decided[i.id] == UNSURE)
            card_state = STATE_UNSURE
        stand_ins: dict[str, str] = {}
        for start, end in {span for i in same for span in _places(text, items, i)}:
            written = text[start:end] if chosen.exact else chosen.value
            if written not in stand_ins:
                stand_ins[written] = _withhold(state, chosen, written, card_state)
            replacements.append(((start, end), stand_ins[written]))
    outcomes = tuple(Outcome(i.rule, i.detector, decided[i.id], i.id in asked) for i in items)
    counts = {d: sum(o.decision == d for o in outcomes) for d in (MATCH, CLEAR, UNSURE)}
    log.info("privacy: page %s: %s", page, ", ".join(f"{n} {d}" for d, n in counts.items()))
    return Settled(_replaced(text, set(replacements)), outcomes, _cleared(items, decided))


def _cleared(items: Sequence[Flagged], decided: Mapping[str, str]) -> frozenset[str]:
    """The values every rule that flagged them lets stay."""
    kept = {i.norm for i in items if decided.get(i.id) == CLEAR}
    return frozenset(kept - {i.norm for i in items if decided.get(i.id) != CLEAR})
