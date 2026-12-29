# SPDX-License-Identifier: Apache-2.0
"""Writes the cards of :mod:`athenaeum.storage.withheld` (athenaeum#3999).

A card's id is random: a pointer is public, so nothing of the value may be in it. Whether
a value has a card already is answered by ``_index.jsonl`` beside the cards, which maps
the keyed hash of a value to a card and is rebuilt from the cards when it is missing or
damaged.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum.privacy_rules import PrivacyRule, detect
from athenaeum.storage.markers import pointer_text
from athenaeum.storage.place import (
    Destination,
    DiscardedPlacement,
    append_ledger,
    location_destination,
    put_record,
)
from athenaeum.storage.screen import RECORD_ID_RE, VAULT_RECORD_DIR
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view
from athenaeum.storage.withheld import (
    STATE_MATCHED,
    Card,
    HeldIn,
    card_from,
    card_location,
)

if TYPE_CHECKING:
    from athenaeum.storage.facade import StorageFacade

__all__ = ["Cards"]

_INDEX_FILENAME = "_index.jsonl"


class Cards:
    """The cards of one rule in one store.

    Raises:
        DiscardedPlacement: a setting stores what the rule matches nowhere.
    """

    def __init__(
        self, store: StorageFacade, config: dict[str, Any] | None, rule: PrivacyRule, key: ValueKey
    ) -> None:
        self._rule = rule
        self._key = key
        location = card_location(rule, config)
        if location is None:
            raise DiscardedPlacement(None, f"what privacy rule {rule.name!r} matches")
        self._dest: Destination = location_destination(store, config, location=location)
        self._folder = f"{VAULT_RECORD_DIR}/{rule.name}"
        self._ids: dict[str, str] | None = None

    def _name(self, record_id: str) -> str:
        return f"{self._folder}/{record_id}.md"

    def _read(self, record_id: str) -> Card | None:
        if not RECORD_ID_RE.match(record_id):
            return None
        raw = dir_view(self._dest.root).pages.read(self._name(record_id))
        return None if raw is None else card_from(raw.decode("utf-8"), self._rule.name)

    def _index(self) -> dict[str, str]:
        if self._ids is None:
            self._ids = self._stored_index()
        return self._ids

    def _stored_index(self) -> dict[str, str]:
        raw = dir_view(self._dest.root).files.read(f"{self._folder}/{_INDEX_FILENAME}")
        if raw is not None:
            try:
                rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]
                return {str(row["key"]): str(row["id"]) for row in rows}
            except (ValueError, KeyError, TypeError):
                pass  # damaged: read the cards themselves
        found: dict[str, str] = {}
        for listed in dir_view(self._dest.root).pages.list(f"{self._folder}/"):
            record_id = listed.key.name.rpartition("/")[2].removesuffix(".md")
            card = self._read(record_id)
            if card is not None:
                key = card.held_in.key if card.held_in else self._key.of(card.value or "")
                found[key] = record_id
        return found

    def find(self, key: str) -> Card | None:
        """The card of the value whose keyed hash is *key*, or ``None``."""
        record_id = self._index().get(key)
        return None if record_id is None else self._read(record_id)

    def put(
        self,
        value: str,
        *,
        page: str,
        rule_field: str,
        state: str,
        held_in: HeldIn | None = None,
    ) -> Card:
        """Make or update the card of *value* and return it.

        A value that has a card keeps it, and where the card says the value is: only the
        page is added, and a decided value is never made undecided again.
        """
        key = self._key.of(value)
        card = self.find(key)
        if card is not None:
            kept = replace(
                card,
                pages=card.pages if not page or page in card.pages else (*card.pages, page),
                state=STATE_MATCHED if STATE_MATCHED in (state, card.state) else state,
            )
            if kept != card:
                self._write(kept, value)
            return kept
        card = Card(
            record_id=self._new_id(),
            rule=self._rule.name,
            rule_field=rule_field,
            state=state,
            pages=(page,) if page else (),
            held_in=held_in,
            value=None if held_in else value,
        )
        self._write(card, value)
        line = json.dumps({"key": key, "id": card.record_id}, separators=(",", ":")) + "\n"
        append_ledger(self._dest, f"{self._folder}/{_INDEX_FILENAME}", line)
        self._index()[key] = card.record_id
        return card

    def _write(self, card: Card, value: str) -> None:
        if card.value is None:
            card = replace(card, value=value)  # for its check only; ``held_in`` holds it
        put_record(self._dest, self._name(card.record_id), card.render())

    def _new_id(self) -> str:
        """A random id whose pointer no detector of the rule would flag."""
        while True:
            record_id = uuid.uuid4().hex
            if not detect([self._rule], pointer_text(self._rule.name, record_id)):
                return record_id
