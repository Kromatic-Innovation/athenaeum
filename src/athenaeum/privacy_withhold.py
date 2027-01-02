# SPDX-License-Identifier: Apache-2.0
"""Take a value off a page again after the owner called it not private (athenaeum#4584).

:func:`standing` lists what is cleared on one page, :func:`carried` the other pages an
answer was carried to or came from, and :func:`withhold` takes the chosen ones back:
``revoked`` rows by the operator, then the value leaves the page as when a run withholds it
(:func:`athenaeum.privacy_questions.take_back`, the same as for an answer ``private``). No
model is asked. A stop in the middle is finished by doing it again, because what is not
finished is listed like what stands.

Only the owner may: :func:`why_not_allowed`. Nothing here logs or raises a value.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from athenaeum import access, pii
from athenaeum.contact_patterns import normalize_identifier
from athenaeum.models import parse_frontmatter
from athenaeum.privacy_questions import (
    name_tells,
    page_pointers,
    take_back,
    values_on_page,
)
from athenaeum.privacy_rules import active_rules, detect
from athenaeum.privacy_settle import pages_named
from athenaeum.request_context import RequestContext
from athenaeum.storage import (
    ANY_PAGE,
    BY_ALLOWLIST,
    BY_OPERATOR,
    DEFAULT_ADAPTER_NAME,
    OUTCOME_CLEAR,
    STATE_NO_PLACE,
    STATE_OWNER_SAID,
    Clear,
    Clears,
    ClearsUnreadable,
    StorageFacade,
    ValueKey,
    allowed_values,
    clear_page_ref,
    every_cards,
    own_field,
    read_clears,
    rule_revision,
    stored_key,
)

__all__ = [
    "AmbiguousPage",
    "Entry",
    "Outcome",
    "ON_PAGE",
    "NOT_THERE",
    "WAITS",
    "Withholding",
    "why_not_allowed",
]

ON_PAGE = "on the page"
WAITS = "an answer waits to be carried out"
NOT_THERE = "not on the page now"
_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")


class AmbiguousPage(Exception):
    """More than one page has the uid or file name."""


def why_not_allowed(
    store: StorageFacade, config: dict[str, Any] | None, caller: RequestContext
) -> str:
    """Why *caller* may not take an answer back; ``""`` when it may.

    The same right as the answer ``not private``, and only a person: an agent is refused,
    also one that acts for the owner.
    """
    verdict = access.acts.authorize("privacy withhold", caller, config=config, store=store)
    if not verdict.allowed:
        return f"this act is not permitted ({verdict.message})"
    if verdict.kind != "person":
        return "only a person may take an answer back, not an agent"
    return ""


@dataclass(frozen=True)
class Entry:
    """One value that is let onto one page.

    ``rows`` are what :func:`~athenaeum.privacy_questions.take_back` is given. ``value``
    is ``None`` when only its hash is kept; it is for an owner who asked to see it.
    ``listed``: the allowlist has it for this page too.
    """

    ref: str
    hashed: str
    rules: tuple[str, ...]
    kind: str
    state: str
    rows: tuple[Clear, ...]
    value: str | None = None
    listed: bool = False
    #: Whether it was taken back before and is not off the page yet.
    unfinished: bool = False


@dataclass(frozen=True)
class Outcome:
    """What :meth:`Withholding.withhold` did."""

    taken: int
    left: int
    stuck: int


class Withholding:
    """What can be taken back in one store, as it is when this is made.

    Raises:
        ClearsUnreadable: the recorded decisions or their key cannot be read.
    """

    def __init__(self, store: StorageFacade, config: dict[str, Any] | None) -> None:
        self.store, self.config = store, config
        key = stored_key(store, config)
        self.clears: Clears = read_clears(store, key=key)
        if key is None or self.clears.unsealed:
            raise ClearsUnreadable("the store's key does not go with the recorded decisions")
        self.key: ValueKey = key
        self.pointers = page_pointers(store, config)
        self._texts: dict[str, str] = {}
        self._cards: list[tuple[str, str, str, str, str]] | None = None

    # -- what there is -------------------------------------------------------

    def find(self, named: str) -> str | None:
        """The page *named* by uid or file name, as the records call it; ``None`` for
        none. A page that is away is found by what was recorded for it.

        Raises:
            AmbiguousPage: more than one page is meant.
        """
        refs = set()
        for name in pages_named(self.store, named):
            data = self.store.pages.read(name, location=DEFAULT_ADAPTER_NAME)
            meta = parse_frontmatter(data.decode("utf-8", "replace"))[0]
            uid = meta.get("uid") if isinstance(meta, dict) else None
            refs.add(clear_page_ref(uid, name.rpartition("/")[2].removesuffix(".md")))
        if len(refs) > 1:
            raise AmbiguousPage
        if refs:
            return refs.pop()
        recorded = {row.page for row in self.clears} | {page for _, _, page, _, _ in self._held}
        stem = named.removesuffix(".md")
        for ref in (named, stem, f"name:{stem}"):
            if ref != ANY_PAGE and ref in recorded:
                return ref
        return None

    @property
    def _held(self) -> list[tuple[str, str, str, str, str]]:
        """``(hash, rule, page, value, field)`` of the cards with a value that was to go
        back on a page."""
        if self._cards is None:
            self._cards = []
            for cards in every_cards(self.store, self.config, self.key):
                for card in cards.with_open_ones():
                    said = [
                        page
                        for page, status in card.statuses.items()
                        if status in (STATE_OWNER_SAID, STATE_NO_PLACE)
                    ]
                    value = cards.value_of(card.record_id) if said else None
                    if value is None:
                        continue
                    field = own_field(card.rule_field) or ""
                    hashed = self.key.of(value)
                    self._cards += [(hashed, cards.rule, page, value, field) for page in said]
        return self._cards

    def text(self, ref: str) -> str:
        """The text of the page *ref*; empty when it is away."""
        if ref not in self._texts:
            page = self.pointers.page(ref)
            self._texts[ref] = (
                ""
                if page is None
                else self.store.pages.read(page.name, location=page.location).decode("utf-8")
            )
        return self._texts[ref]

    def standing(self, ref: str) -> list[Entry]:
        """The values let onto the page *ref*: by an answer of the operator that stands,
        by one that waits, or taken back and not off the page yet."""
        on_page = values_on_page(self.config, self.text(ref), self.key)
        held = [card for card in self._held if card[2] == ref]
        rows: dict[str, dict[str, Clear]] = {}
        for row in self.clears:
            if row.page != ref or row.by != BY_OPERATOR:
                continue
            if row.outcome == OUTCOME_CLEAR or row.key in on_page:
                rows.setdefault(row.key, {})[row.rule] = row
        for hashed, rule, *_ in held:
            rows.setdefault(hashed, {})
        entries = [self._entry(ref, hashed, said, on_page, held) for hashed, said in rows.items()]
        return sorted(
            (e for e in entries if e is not None),
            key=lambda e: (e.rules, e.kind, e.hashed),
        )

    def _entry(
        self,
        ref: str,
        hashed: str,
        said: dict[str, Clear],
        on_page: dict[str, tuple[str, str]],
        held: Sequence[tuple[str, str, str, str, str]],
    ) -> Entry | None:
        cards = [card for card in held if card[0] == hashed]
        value, found = on_page.get(hashed, (None, ""))
        if value is None and cards:
            value = cards[0][3]
        if value is None:
            value = self._on_record(said, hashed)
        rules = {rule.name: rule for rule in active_rules(self.config)}
        names = set(said) | {card[1] for card in cards}
        hits = list(detect(tuple(rules.values()), value)) if value is not None else []
        names |= {hit.rule for hit in hits}
        rows = []
        for name in sorted(names):
            row = said.get(name)
            if row is None and self.clears.kept_private(ref, name, hashed):
                continue
            if row is None:
                rev = rule_revision(rules[name]) if name in rules else ""
                if not rev:
                    continue
                row = Clear(ref, name, rev, hashed, by=BY_OPERATOR, outcome=OUTCOME_CLEAR)
            rows.append(row)
        if not rows:
            return None
        cleared = any(row.outcome == OUTCOME_CLEAR for row in said.values())
        unfinished = not cleared and hashed in on_page
        if not (cleared or cards or unfinished):
            return None
        state = ON_PAGE if hashed in on_page else WAITS if cards else NOT_THERE
        field = next((card[4] for card in cards if card[4]), "")
        if found.startswith("field:"):
            field, found = found.removeprefix("field:"), ""
        detector = found or next((hit.detector for hit in hits), "")
        if field and (not _FIELD.fullmatch(field) or name_tells(field, value or "", self.config)):
            field = ""
        kind = " in field ".join(part for part in (detector, field) if part)
        if field and not detector:
            kind = f"field {field}"
        return Entry(
            ref,
            hashed,
            tuple(sorted({row.rule for row in rows})),
            kind or "not known, only a hash is kept",
            state,
            tuple(rows),
            value,
            listed=value is not None and self._listed(ref, value),
            unfinished=unfinished,
        )

    def _on_record(self, said: dict[str, Clear], hashed: str) -> str | None:
        """The value from its private record, while one is there."""
        for cards in every_cards(self.store, self.config, self.key):
            if cards.rule in said:
                for card in cards.with_open_ones():
                    value = cards.value_of(card.record_id)
                    if value is not None and self.key.of(value) == hashed:
                        return value
        return None

    # -- the allowlist ---------------------------------------------------------

    def _listed(self, ref: str, value: str) -> bool:
        """Whether the allowlist, or a "not PII" verdict, lets *value* onto *ref*."""
        allowed = allowed_values(self.store)
        norm = normalize_identifier(value)
        if pii.allowlist_matches(value, list(allowed.patterns)):
            return True
        if any(
            page in (ANY_PAGE, ref) and normalize_identifier(other) == norm
            for page, other in allowed.pairs
        ):
            return True
        hashed = self.key.of(value)
        return any(
            row.by == BY_ALLOWLIST
            and row.outcome == OUTCOME_CLEAR
            and row.key == hashed
            and row.page in (ANY_PAGE, ref)
            for row in self.clears
        )

    def only_listed(self, ref: str, entries: Iterable[Entry]) -> list[str]:
        """The values on the page *ref* that stay by the allowlist alone, with no answer
        to take back."""
        answered = {entry.hashed for entry in entries}
        found = []
        for hashed, (value, detector) in values_on_page(
            self.config, self.text(ref), self.key
        ).items():
            if hashed in answered or detector.startswith("field:"):
                continue
            names = [rule.name for rule in active_rules(self.config)]
            if any(self.clears.kept_private(ref, name, hashed) for name in names):
                continue
            if self._listed(ref, value):
                found.append(value)
        return found

    # -- carried answers -------------------------------------------------------

    def carried(self, entry: Entry) -> list[Entry]:
        """The same value on the pages the answer on *entry*'s page was carried to or came
        from, by the ``from`` of the rows, in both directions."""
        links: dict[str, set[str]] = {}
        for row in self.clears:
            if row.key == entry.hashed and row.rule in entry.rules and row.origin:
                links.setdefault(row.page, set()).add(row.origin)
                links.setdefault(row.origin, set()).add(row.page)
        seen, todo = {entry.ref}, [entry.ref]
        while todo:
            for other in links.get(todo.pop(), set()) - seen - {ANY_PAGE}:
                seen.add(other)
                todo.append(other)
        return [
            one
            for ref in sorted(seen - {entry.ref})
            for one in self.standing(ref)
            if one.hashed == entry.hashed
        ]

    # -- taking it back ------------------------------------------------------

    def withhold(self, entries: Collection[Entry]) -> Outcome:
        """Take *entries* back. Call it under the run lock, on a :class:`Withholding`
        made under it."""
        rows = [row for entry in entries for row in entry.rows]
        taken = take_back(self.store, self.config, rows, self.key)
        return Outcome(taken.count, taken.left, taken.stuck)
