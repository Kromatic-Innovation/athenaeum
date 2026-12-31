# SPDX-License-Identifier: Apache-2.0
"""Where the value of an attribution suspect is: in its private record (athenaeum#4517).

A suspect file (:func:`athenaeum.pii_attribution.park_suspect`) names the record in its
``record`` field, with the pointer a page has, and holds no value. So a value a rule took off a
page is stored once. The record holds it, or names the contact record that has it: only that of
the person the value was parked for. While it was placed on somebody else, the record holds it
too, so a placement on the wrong person can be corrected after the value is taken off there.

A file from before has the value itself. It works as it is, and :func:`refer` turns it into a
reference: the record is written first and the file after it, so a stop in between leaves the
value in both and the next try finishes. An older athenaeum passes a reference over, and when it
parks the same suspect again it writes the value back in; the next run here changes that again.

Layering: routines tier, below :mod:`athenaeum.pii_attribution`, which hands in what it has.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import contact_patterns, pii
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.privacy_rules import default_rule
from athenaeum.storage import (
    STATE_UNSURE,
    BackendError,
    Cards,
    Destination,
    HeldIn,
    StorageConfigError,
    StorageFacade,
    ValueKey,
    available_adapters,
    every_cards,
    is_sensitive,
    pointers_in,
)

__all__ = [
    "PERSON_FIELD",
    "PLACED_FIELD",
    "RECORD_FIELD",
    "Records",
    "is_open",
    "person_of",
    "reader",
    "refer",
]

log = logging.getLogger(__name__)

#: The field of a suspect file that has the pointer to the record of its value.
RECORD_FIELD = "record"
#: The field with the uid whose contact record the value was placed on.
PLACED_FIELD = "placed_on"
#: The field with the uid of the person who stayed, when the one the value was parked for was
#: merged into another before it was placed.
PERSON_FIELD = "merged_into"
#: What a record can fail with that is no reason to stop a run.
_ERRORS = (BackendError, StorageConfigError, OSError, ValueError)


def reader(
    store: StorageFacade | None, config: dict[str, Any] | None
) -> Callable[[Mapping[str, Any]], str]:
    """A function that gives the value of a suspect from its frontmatter; ``""`` when the record
    is gone or cannot be read. A file from before holds the value itself."""

    known: list[Cards] = []

    def read(meta: Mapping[str, Any]) -> str:
        if RECORD_FIELD not in meta:
            return str(meta.get("value") or "")
        if store is None:
            return ""
        try:
            known[:] = known or _all(store, config)
            for name, record_id in pointers_in(str(meta[RECORD_FIELD])):
                for cards in known:
                    if cards.rule == name and (value := cards.value_of(record_id)) is not None:
                        return value
        except _ERRORS as exc:
            log.warning("attribution: a private record cannot be read (%s)", type(exc).__name__)
        return ""

    return read


def _all(store: StorageFacade, config: dict[str, Any] | None) -> list[Cards]:
    """The cards of every rule, and those of the shipped one in each private location: a setting
    may have turned the rule off, or chosen another place, since."""
    key = ValueKey(b"", stored=False)  # nothing is looked up by its value
    found = list(every_cards(store, config, key))
    there = {cards.location for cards in found if cards.rule == default_rule().name}
    found += [
        Cards(store, config, default_rule(), key, field=None, location=name)
        for name, adapter in sorted(available_adapters(config).items())
        if name not in there
        and name in store.locations()
        and is_sensitive(name, config)
        and not adapter.corpus_policy.in_corpus
    ]
    return found


@dataclass
class Records:
    """Finds or makes the records of suspects, for one run or command."""

    store: StorageFacade | None
    config: dict[str, Any] | None
    key: ValueKey | None
    #: The place of the contact records, when the store issued it.
    contacts: Destination | None
    index: pii.ExcludedRecordIndex | None = None
    _known: list[Cards] = field(default_factory=list)
    _open: dict[str, Cards] = field(default_factory=dict)

    def pointer_for(
        self, value: str, uid: str, cards: Cards | None = None, leaving: Path | None = None
    ) -> str | None:
        """The pointer to the record of *value*, which is made when there is none; ``None`` when
        that is not possible now, and then the suspect file has to keep the value.

        *cards* are those a caller has open, which is about to put the value away itself.
        *leaving* is a contact record that is about to go, so no record may rely on it.

        The record of a suspect names a contact record only when that is the one of *uid*. On
        somebody else's it may be by mistake: when it is taken off there, the suspect still
        needs it.
        """
        try:
            cards = cards or self._cards(value)
            if cards is None:
                return None
            there = cards.find(cards.key_of(value, exact=False))
            held_in = self.on_a_contact(value, {uid}, leaving)
            named = None if there is None else there.held_in
            if there is not None and named and (held_in is None or named.uid != uid):
                known = cards.value_of(there.record_id)
                if known is not None:
                    cards.take_back(there.record_id, known)
            card = cards.put(
                value, page="", rule_field=_field(value), state=STATE_UNSURE, held_in=held_in
            )
            return card.pointer if cards.value_of(card.record_id) == value else None
        except _ERRORS as exc:
            log.warning(
                "attribution: a suspect keeps its value; its record could not be written (%s)",
                type(exc).__name__,
            )
            return None

    def settle(self, meta: Mapping[str, Any], needed_by: Callable[[str], bool]) -> bool:
        """Leave one copy of the value of the suspect *meta*, when the contact record of the
        person it was parked for has it as well: its private record then names that one. Not
        when *needed_by* says that another suspect cannot rely on the contact record of that
        person, and not after a merge, which can be undone. Whether anything was written.

        When the private record names the contact record of somebody else, it takes the value
        back, unless the suspect is settled, which it is when its person has the value. An
        earlier version did that, or a suspect that was parked at the same moment."""
        owner = person_of(meta)
        if self.store is None or not owner or RECORD_FIELD not in meta:
            return False
        self._known = self._known or _all(self.store, self.config)
        for name, record_id in pointers_in(str(meta[RECORD_FIELD])):
            for cards in self._known:
                card = cards.card(record_id) if cards.rule == name else None
                if card is None:
                    continue
                value, taken = card.value, False
                if card.held_in is not None and is_open(meta) and card.held_in.uid != owner:
                    value = cards.value_of(record_id)
                    if value is not None:
                        cards.take_back(record_id, value)
                        taken = True
                if value is None:
                    continue
                held_in = self.on_a_contact(value, {owner})
                if held_in is None or meta.get(PERSON_FIELD) or needed_by(owner):
                    return taken
                return cards.leave_to(record_id, held_in) or taken
        return False

    def holds(self, meta: Mapping[str, Any]) -> bool:
        """Whether the suspect *meta*, or its private record, has the value itself, so that it
        is not lost when a contact record loses it."""
        if RECORD_FIELD not in meta or self.store is None:
            return bool(meta.get("value"))
        self._known = self._known or _all(self.store, self.config)
        return any(
            cards.rule == name and (card := cards.card(record_id)) and card.value is not None
            for name, record_id in pointers_in(str(meta[RECORD_FIELD]))
            for cards in self._known
        )

    def on_a_contact(
        self, value: str, owners: set[str], leaving: Path | None = None
    ) -> HeldIn | None:
        """The contact record of one of *owners* that has *value* as it is written, and is not
        *leaving*."""
        place = self.contacts
        if place is None or self.key is None or not is_sensitive(place.location, self.config):
            return None
        for record in pii.resolve_contact_records(place.root, value, index=self.index, filing=True):
            meta, owner = pii.read_bounce_record(record), pii.uid_on_record(record)
            if owner not in owners or (leaving is not None and record.name == leaving.name):
                continue
            for name in pii.RECORDABLE_CONTACT_FIELDS:
                listed = meta.get(name)
                if isinstance(listed, list) and value in map(str, listed):
                    return HeldIn(owner, name, self.key.of(value), place.location, record.name)
        return None

    def _cards(self, value: str) -> Cards | None:
        if self.store is None or self.key is None:
            return None
        name = _field(value)
        if name not in self._open:
            self._open[name] = Cards(self.store, self.config, default_rule(), self.key, field=name)
        return self._open[name]


def person_of(meta: Mapping[str, Any]) -> str:
    """The uid of the person the value was parked for, or of the one who stayed after a merge."""
    return str(meta.get(PERSON_FIELD) or meta.get("target_uid") or "")


def is_open(meta: Mapping[str, Any]) -> bool:
    """Whether the suspect *meta* was not placed on the person it was parked for: it waits, or
    it is on the contact record of somebody else, where it may be by mistake."""
    return not meta.get(PLACED_FIELD) or str(meta[PLACED_FIELD]) != person_of(meta)


def _field(value: str) -> str:
    return "emails" if "@" in contact_patterns.normalize_identifier(value) else "phones"


def refer(text: str, pointer: str) -> str | None:
    """The suspect file *text* with *pointer* in place of its value; ``None`` when it has none."""
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict) or RECORD_FIELD in meta or not meta.get("value"):
        return None
    return (
        render_frontmatter(
            {RECORD_FIELD: pointer, **{k: v for k, v in meta.items() if k != "value"}}
        )
        + "\n"
        + body.lstrip("\n")
    )
