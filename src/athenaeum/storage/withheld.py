# SPDX-License-Identifier: Apache-2.0
"""Cards: where a value a privacy rule takes off a page is found again (athenaeum#3999).

A withheld value leaves a pointer on the page (:func:`athenaeum.storage.markers.pointer_text`,
with the rule's name as its class). The pointer names a card,
``sensitivity/<rule>/<record id>.md`` in the rule's private location. The card holds the
value in its body, or its ``held_in`` names the contact record that holds it, never both.

This module has the format of a card and how one is read. :mod:`athenaeum.storage.cards`
writes them. :func:`card_location` is the one answer to where a card is, for that writer
and for the reader (:meth:`athenaeum.storage.facade.VaultSpace.read`).
:func:`discard_setting` is the one answer to whether a value is kept at all.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.contact_patterns import normalize_identifier
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.page_labels import STRICTER_NOTE, labels_of
from athenaeum.privacy_rules import PrivacyRule, active_rules, default_place, default_rule
from athenaeum.sensitivity import SensitivityConfigError, available_classes
from athenaeum.storage import keep_local
from athenaeum.storage.markers import SENSITIVITY_ROUTED_FLAG, field_class_name, pointer_text
from athenaeum.storage.routing import (
    EXCLUDED,
    available_adapters,
    configured_routes,
    placement_for,
    resolve_storage_mapping,
    route_for,
    route_for_sensitivity_class,
    same_folder,
    settings_over,
    types_off_the_index,
)
from athenaeum.storage.screen import vault_read_targets
from athenaeum.storage.value_key import check_of
from athenaeum.storage.vault_records import value_from_vault_body

__all__ = [
    "Card",
    "CardIndex",
    "HeldIn",
    "STATE_MATCHED",
    "STATE_UNSURE",
    "card_from",
    "card_location",
    "chosen_by",
    "discard_setting",
    "gone_line",
    "held_value",
    "is_class",
    "kept_by_class",
    "read_index",
    "read_locations",
    "rule_named",
    "value_locations",
]

STATE_MATCHED = "matched"
STATE_UNSURE = "unsure"
#: More of what a value can be for one page (:meth:`Card.status`, athenaeum#4000). No model
#: has answered yet; the number after it says how often one failed to.
WAITING = "waiting:"
#: The owner was asked; the fingerprint of the question follows.
ASKED = "asked:"
#: Clear, and left only because it shares text with a value that left.
STATE_BESIDE = "beside"
#: A person said that it may stand on this page, and the pointer still does (athenaeum#4001).
#: Only this status puts a value back: a row in the clears ledger is synced and can be copied
#: to another page.
STATE_OWNER_SAID = "put-back-said"
#: The same, but the page is there and has neither the pointer nor the value: somebody took it
#: out. It waits for nothing. When the pointer is on a page again, it is as before.
STATE_NO_PLACE = "put-back-no-place"
#: Of a card without a page: its value is back on the last one. The card goes when nothing has
#: its pointer any more (athenaeum#4001).
STATE_RETURNED = "returned"
#: Not decided, and the owner wants a question for this value alone.
STATE_SINGLE = "unsure-single"
#: In front of the name of a frontmatter field, in ``rule_field``, when the card has a value
#: that was all of the field or of one item in it; and the same for one that was a number.
WHOLE_FIELD = "field:"
NUMBER_FIELD = "number-field:"
#: How often a model may fail to answer about a value before the owner is asked.
MAX_TRIES = 3
_BODY_LEAD = (
    "A value kept off the page it was found on, by a privacy rule. This record is "
    "outside the corpus: not embedded, recalled, or merge-eligible."
)


def own_field(rule_field: str) -> str | None:
    """The frontmatter field *rule_field* names, when the value was a whole one or an item."""
    for lead in (WHOLE_FIELD, NUMBER_FIELD):
        if rule_field.startswith(lead):
            return rule_field.removeprefix(lead)
    return None


@dataclass(frozen=True)
class HeldIn:
    """The contact record that holds a card's value.

    ``record`` and ``location`` say where it was; ``check`` finds the value in it again
    (:func:`athenaeum.storage.value_key.check_of`). ``filed_here`` is set when this match
    put the value there.
    """

    uid: str
    field: str
    key: str
    location: str
    record: str
    filed_here: bool = False


@dataclass(frozen=True)
class Card:
    """One card. ``value`` is the body; ``None`` when ``held_in`` says who holds it.

    ``pages`` is a hint of which pages have carried the pointer, never a count. ``on`` has
    the status of those for which it is not ``state``.
    """

    record_id: str
    rule: str
    rule_field: str
    state: str
    pages: tuple[str, ...] = ()
    held_in: HeldIn | None = None
    value: str | None = None
    on: tuple[tuple[str, str], ...] = ()
    #: What a model took the value for on a page where nobody has decided about it, in words
    #: for the owner (athenaeum#4000). Nothing is decided by it.
    seems: tuple[tuple[str, str], ...] = ()

    def status(self, page: str) -> str | None:
        """What was decided about the value for *page*; ``None`` when it was never on it."""
        return dict(self.on).get(page, self.state) if page in self.pages else None

    @property
    def statuses(self) -> dict[str, str]:
        return dict.fromkeys(self.pages, self.state) | dict(self.on)

    def private_on(self, page: str) -> bool:
        """Whether the value is to stay off *page*, decided or not."""
        return self.status(page) not in (None, STATE_BESIDE, STATE_OWNER_SAID, STATE_NO_PLACE)

    def with_statuses(self, statuses: Mapping[str, str | None]) -> Card:
        """This card with *statuses* for the pages in it; ``None`` takes a page off."""
        merged = {**self.statuses, **statuses}
        kept = {page: status for page, status in merged.items() if status is not None}
        state = self.state
        if kept:
            state = STATE_MATCHED if STATE_MATCHED in kept.values() else STATE_UNSURE
        on = tuple((page, status) for page, status in kept.items() if status != state)
        seems = tuple((page, text) for page, text in self.seems if page in kept)
        return replace(self, state=state, pages=tuple(kept), on=on, seems=seems)

    def without(self, page: str) -> Card:
        """This card when its value is back on *page*."""
        left = self.with_statuses({page: None})
        return left if left.pages else replace(left, state=STATE_RETURNED)

    def with_view(self, page: str, seems: str) -> Card:
        """This card with *seems* as what a model took the value for on *page*, if anything."""
        views = {**dict(self.seems), page: seems}
        return replace(self, seems=tuple((p, text) for p, text in views.items() if text))

    @property
    def pointer(self) -> str:
        return pointer_text(self.rule, self.record_id)

    def held_meta(self, value: str) -> dict[str, Any]:
        """``held_in`` as a card has it, with the check that finds *value* again."""
        held = {k: v for k, v in vars(self.held_in).items() if v is not False}
        return {**held, "check": check_of(self.record_id, value)}

    def render(self, value: str) -> str:
        """The card's text. *value* itself is in it only when no record holds it."""
        meta: dict[str, Any] = {
            "record_id": self.record_id,
            "sensitivity_class": self.rule,
            SENSITIVITY_ROUTED_FLAG: True,
            "rule_field": self.rule_field,
            "pages": list(self.pages),
            "state": self.state,
            **({"on": dict(self.on)} if self.on else {}),
            **({"seems": dict(self.seems)} if self.seems else {}),
        }
        body = f"{_BODY_LEAD}\n"
        if self.held_in is not None:
            meta["held_in"] = self.held_meta(value)
        else:
            body += f"\n{self.value}\n"
        return render_frontmatter(meta) + "\n" + body


def rule_named(name: str, config: dict[str, Any] | None) -> PrivacyRule | None:
    """The rule in effect called *name*; ``None`` when there is none or none can be read."""
    try:
        return next((r for r in active_rules(config) if r.name == name), None)
    except StorageConfigError:
        return None


def is_class(name: str, config: dict[str, Any] | None) -> bool:
    """Whether *name* is a sensitivity class; so is any name while they cannot be read."""
    try:
        return name in available_classes(config)
    except (SensitivityConfigError, ValueError):
        return True


def kept_by_class(name: str, config: dict[str, Any] | None) -> bool:
    """Whether a sensitivity class called *name* says where records under that name are.

    Not when a privacy rule has the name too and no setting gives the class a place: then
    the rule says it.
    """
    if not is_class(name, config):
        return False
    unplaced = ((), (EXCLUDED.name,))
    return (
        rule_named(name, config) is None or vault_read_targets(name, config) not in unplaced
    )


def discard_setting(
    rule: PrivacyRule, field: str | None, page_type: str | None, config: dict[str, Any] | None
) -> str | None:
    """The setting that stores a value of *rule* nowhere on a page of *page_type*, if any.

    *field* is the one the value belongs in (:meth:`PrivacyRule.field_of`). This is the
    only answer that lets a value be dropped; :func:`card_location` never does.
    """
    if rule.page_type is not None:
        placed = placement_for(config, page_type=rule.page_type)
    elif field is not None:
        placed = placement_for(config, page_type=page_type, field=field)
    else:
        return None
    return placed.rule if placed.discarded else None


def _place_of_the_group(rule: PrivacyRule, config: dict[str, Any] | None) -> str | None:
    """The place of the fields a written rule stands for, for a value that has none of them.

    Fields kept for every page type share one location.
    """
    if rule.uses_default_place:
        return None
    placed = (placement_for(config, field=name).location for name in rule.fields)
    return next((name for name in placed if name is not None), None)


def _chosen_for(name: str, config: dict[str, Any] | None) -> set[str]:
    """The locations a setting names for what the rule or class *name* keeps.

    Empty when it is in ``excluded`` only for want of a place.
    """
    found: set[str | None] = set()
    if is_class(name, config):
        decision = route_for_sensitivity_class(name, config) or route_for(name, config=config)
        if decision.rule is not None:
            found.update(decision.targets)
    rule = rule_named(name, config)
    if rule is not None:
        found |= {rule.location, default_place(rule, config)}
        found |= {placement_for(config, field=field).location for field in rule.fields}
        if rule.page_type is not None:
            found.add(placement_for(config, page_type=rule.page_type).location)
    return {location for location in found if location is not None}


def chosen_by(name: str, config: dict[str, Any] | None, folder: Path, root: Path) -> bool:
    """Whether the settings of the store at *root* choose *folder* for the cards of *name*.

    A frontmatter field of a page (:func:`~athenaeum.storage.markers.field_class_name`) is in
    a private location only because a route or a mapping sent it there. No rule can have
    such a name; a class can, and then the class answers.
    """
    if name.startswith(field_class_name("")) and not is_class(name, config):
        return True
    adapters = available_adapters(config)
    return any(
        same_folder(adapters[location].resolve_root(root), folder)
        for location in _chosen_for(name, config)
        if location in adapters
    )


keep_local.set_cards_chosen(
    lambda folder, name: any(
        chosen_by(name, config, folder, root) for root, config in settings_over(folder)
    )
)


def card_location(rule: PrivacyRule, field: str | None, config: dict[str, Any] | None) -> str:
    """The private location that keeps a card of *rule* for a value that belongs in *field*.

    A sensitivity class of the same name keeps its own place. Otherwise it is where the
    rule's page type, or *field* on every page type, is placed. A value of the shipped
    rule with no field of its own goes to :func:`~athenaeum.privacy_rules.default_place`.
    For any other rule it goes where the rule's fields are. A value none of these gives a
    private place goes to the built-in ``excluded`` location. The page's type does not
    count, so that a value has one card on all pages.

    Raises:
        StorageConfigError: a class keeps its records in a location that is unknown or not
            private.
    """
    of_class = kept_by_class(rule.name, config)
    name: str | None = None
    if of_class:
        name = vault_read_targets(rule.name, config)[0]
    elif rule.location is not None:
        name = rule.location
    elif rule.page_type is not None:
        name = placement_for(config, page_type=rule.page_type).location
    elif field is not None:
        name = placement_for(config, field=field).location
    else:
        name = default_place(rule, config) or _place_of_the_group(rule, config)
    name = name or EXCLUDED.name
    adapter = available_adapters(config).get(name)
    if adapter is not None and adapter.sensitive and not adapter.corpus_policy.in_corpus:
        return name
    if of_class:
        raise StorageConfigError(
            f"privacy rule {rule.name!r}: location {name!r} is unknown or not private"
        )
    return EXCLUDED.name


def named_location(rule: PrivacyRule, config: dict[str, Any] | None) -> str | None:
    """The private location a setting names for what *rule* keeps, or ``None``.

    The built-in ``excluded`` does not count when it is used for want of another: naming it
    in a setting would have what is in it committed.
    """
    location = card_location(rule, None, config)
    return location if location in _chosen_for(rule.name, config) else None


def read_locations(name: str, config: dict[str, Any] | None) -> tuple[str, ...]:
    """The locations the records a pointer names under *name* are read from, primary first.

    *name* is a sensitivity class or a privacy rule; a class comes first. The cards of a
    rule can be in one place for each of its fields. Notes kept off a looser page are in
    the location ``privacy.labels.private_part`` names, or in the private location that whole
    pages of the note's type go to (athenaeum#3174).
    """
    if name == STRICTER_NOTE:
        try:
            labels = labels_of(config)
            by_type = types_off_the_index(config).values()
            adapters = available_adapters(config)
        except StorageConfigError:
            return ()
        kept_in = {} if labels is None else {labels.store: None}
        for place in by_type:
            if (at := adapters.get(place)) and at.sensitive and not at.corpus_policy.in_corpus:
                kept_in[place] = None
        return tuple(kept_in)
    rule = rule_named(name, config)
    if rule is None or kept_by_class(name, config):
        return vault_read_targets(name, config)
    found: dict[str, None] = {}
    for field in (*rule.fields, None):
        try:
            found[card_location(rule, field, config)] = None
        except StorageConfigError:
            continue
    return tuple(found)


def value_locations(name: str, config: dict[str, Any] | None) -> tuple[str, ...]:
    """Every location a value can be in whose pointer names *name*.

    The records are in :func:`read_locations`. The value itself can be on the contact record
    of whoever has it, which is where the rule's field goes for the type of their page.
    """
    found = dict.fromkeys(read_locations(name, config))
    rule = rule_named(name, config)
    if rule is not None and not kept_by_class(name, config):
        types = {route.page_type for route in configured_routes(config) if route.page_type}
        for page_type in sorted({*types, *resolve_storage_mapping(config)}):
            for field in rule.fields:
                place = placement_for(config, page_type=page_type, field=field).location
                if place is not None:
                    found[place] = None
    return tuple(found)


@dataclass(frozen=True)
class CardIndex:
    """What the index file beside the cards of a rule says (:func:`read_index`)."""

    #: The hash of a value and its card, in the order of the lines. Not those of :attr:`gone`.
    rows: tuple[tuple[str, str], ...] = ()
    #: The cards that went when their value was put back. One the index names and does not
    #: call gone, and that is not there, is lost: nobody knows what it said.
    gone: frozenset[str] = frozenset()
    #: Whether a line cannot be read. Then nothing in the file counts.
    damaged: bool = False

    @property
    def named(self) -> set[str]:
        """The cards that should be there."""
        return {record_id for _, record_id in self.rows}


def read_index(raw: bytes | None) -> CardIndex:
    """The index file *raw*; ``None`` when there is none. The last line about a card counts,
    so one that came back is there again."""
    rows: list[tuple[str, str]] = []
    went: dict[str, int] = {}  # how many rows there were when the card went
    try:
        for line in (raw or b"").decode("utf-8").splitlines():
            if not line:
                continue
            row = json.loads(line)
            key, record_id = str(row["key"]), str(row["id"])
            if row.get("gone"):
                went[record_id] = len(rows)
            else:
                rows.append((key, record_id))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return CardIndex(damaged=True)
    there = tuple(one for at, one in enumerate(rows) if at >= went.get(one[1], 0))
    return CardIndex(there, frozenset(went) - {record_id for _, record_id in there})


def gone_line(record_id: str) -> str:
    """The line that says the card *record_id* went with its value, for the index file."""
    row = {"key": "", "id": record_id, "gone": True}
    return json.dumps(row, separators=(",", ":")) + "\n"


def card_from(text: str, rule: str) -> Card | None:
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict) or str(meta.get("sensitivity_class") or "") != rule:
        return None
    pages = meta.get("pages")
    held, on, seems = meta.get("held_in"), meta.get("on"), meta.get("seems")
    if isinstance(held, dict):
        try:
            held_in = HeldIn(
                **{k: str(held[k]) for k in ("uid", "field", "key", "location", "record")},
                filed_here=held.get("filed_here") is True,
            )
        except KeyError:
            return None
        value = None
    else:
        held_in, value = None, value_from_vault_body(body)
        if value is None:
            return None
    return Card(
        record_id=str(meta.get("record_id") or ""),
        rule=rule,
        rule_field=str(meta.get("rule_field") or ""),
        state=str(meta.get("state") or STATE_MATCHED),
        pages=tuple(str(p) for p in pages) if isinstance(pages, list) else (),
        held_in=held_in,
        value=value,
        on=tuple((str(p), str(s)) for p, s in on.items()) if isinstance(on, dict) else (),
        seems=(
            tuple((str(p), str(s)) for p, s in seems.items()) if isinstance(seems, dict) else ()
        ),
    )


def held_value(
    meta: Mapping[str, Any],
    *,
    read: Callable[[str], bytes | None],
    names: Callable[[], list[str]],
) -> str | None:
    """The value a card's ``held_in`` leads to, or ``None``.

    *read* gives a record of the location ``held_in`` names and *names* lists its records.
    The record and field named are tried first, then the others, because contact records
    are merged and renamed, and an address that is replaced moves to another field.
    Only the very value the card was made for is an answer.
    """
    held = meta.get("held_in")
    record_id = str(meta.get("record_id") or "")
    if not isinstance(held, dict):
        return None
    field, check = str(held.get("field") or ""), held.get("check")

    def value_in(name: str) -> str | None:
        raw = read(name)
        if raw is None:
            return None
        try:
            record, _ = parse_frontmatter(raw.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(record, dict):
            return None
        for name_of_list in dict.fromkeys((field, *default_rule().fields)):
            listed = record.get(name_of_list)
            for item in listed if isinstance(listed, list) else []:
                if normalize_identifier(str(item)) and check_of(record_id, str(item)) == check:
                    return str(item)
        return None

    first = str(held.get("record") or "")
    found = value_in(first) if first else None
    if found is not None:
        return found
    others = (n for n in names() if n != first and "/" not in n and n.endswith(".md"))
    return next((v for v in map(value_in, others) if v is not None), None)


def note_pointer(record_id: str) -> str:
    """The pointer a page carries to a note kept off it (athenaeum#4490)."""
    return pointer_text(STRICTER_NOTE, record_id)
