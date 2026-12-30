# SPDX-License-Identifier: Apache-2.0
"""Writes the cards of :mod:`athenaeum.storage.withheld` (athenaeum#3999).

A card's id is random: a pointer is public, so nothing of the value may be in it. Whether
a value has a card already is answered by ``_index.jsonl`` beside the cards, which maps
the keyed hash of a value to a card; its last line for a hash counts. A card the index
does not name, because a run stopped between the two writes, is read itself and then
listed, so the index can be missing or damaged without a value getting two cards.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum.config_core import StorageConfigError
from athenaeum.page_labels import STRICTER_NOTE
from athenaeum.privacy_rules import PrivacyRule, default_rule, detect
from athenaeum.storage.attribution_files import mark_cards
from athenaeum.storage.backend import ConflictError
from athenaeum.storage.config_file import require_usable_config_file
from athenaeum.storage.markers import pointer_text
from athenaeum.storage.place import (
    Destination,
    append_ledger,
    location_destination,
    put_record,
)
from athenaeum.storage.routing import EXCLUDED
from athenaeum.storage.screen import RECORD_ID_RE, VAULT_RECORD_DIR
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view
from athenaeum.storage.withheld import (
    STATE_MATCHED,
    Card,
    HeldIn,
    card_from,
    card_location,
    chosen_by,
    held_value,
)

if TYPE_CHECKING:
    from athenaeum.storage.facade import StorageFacade

__all__ = ["Cards"]

log = logging.getLogger(__name__)

_INDEX_FILENAME = "_index.jsonl"
_ID_TRIES = 8


class Cards:
    """The cards of one rule for values that belong in *field*, which says their location.

    Two fields can have one location, and then the same cards.
    """

    def __init__(
        self,
        store: StorageFacade,
        config: dict[str, Any] | None,
        rule: PrivacyRule,
        key: ValueKey,
        *,
        field: str | None,
        warned: set[str] | None = None,
    ) -> None:
        #: The damaged cards a warning has named; the caller keeps it for a whole run.
        self._warned = set() if warned is None else warned
        self._store = store
        self._config = config
        self._rule = rule
        self._key = key
        self.location = card_location(rule, field, config)
        self._dest: Destination = location_destination(store, config, location=self.location)
        self._folder = f"{VAULT_RECORD_DIR}/{rule.name}"
        self._ids: dict[str, str] | None = None
        self._marked = False

    def key_of(self, value: str, *, exact: bool) -> str:
        """The hash *value* is found by. *exact*: only the same text is the same value."""
        return self._key.exact(value) if exact else self._key.of(value)

    def _name(self, record_id: str) -> str:
        return f"{self._folder}/{record_id}.md"

    def _read(self, record_id: str) -> Card | None:
        if not RECORD_ID_RE.match(record_id):
            return None
        raw = dir_view(self._dest.root).pages.read(self._name(record_id))
        try:
            return None if raw is None else card_from(raw.decode("utf-8"), self._rule.name)
        except ValueError:
            # As if it were not there: a value in it gets another card. The file is left
            # for a person to look at.
            name = self._name(record_id)
            if name not in self._warned:
                self._warned.add(name)
                log.warning(
                    "privacy: %s cannot be read and is passed over; repair or remove it", name
                )
            return None

    def _index(self) -> dict[str, str]:
        if self._ids is None:
            ids, named, damaged = self._stored_index()
            found: list[tuple[str, str]] = []
            for listed in dir_view(self._dest.root).pages.list(f"{self._folder}/"):
                record_id = listed.key.name.rpartition("/")[2].removesuffix(".md")
                card = None if record_id in named else self._read(record_id)
                if card is None:
                    continue
                if card.held_in is not None:
                    # A card with the value itself is the later one (see :meth:`put`).
                    ids.setdefault(card.held_in.key, record_id)
                    found.append((card.held_in.key, record_id))
                else:
                    for exact in (False, True):
                        key = self.key_of(card.value or "", exact=exact)
                        ids[key] = record_id
                        found.append((key, record_id))
            self._ids = ids
            if self._key.stored and (found or damaged):
                # The last line for a hash counts, so the card that counts is named last.
                winners = [(key, ids[key]) for key, at in found if ids[key] != at]
                self._repair([*found, *winners], damaged=damaged)
        return self._ids

    def _repair(self, rows: list[tuple[str, str]], *, damaged: bool) -> None:
        """List the cards the index file did not name. A failure only costs the next run time."""
        try:
            self._write_index(rows, replace_all=damaged)
        except (ConflictError, OSError) as exc:
            log.warning(
                "privacy: %s/%s could not be repaired: %s",
                self._folder,
                _INDEX_FILENAME,
                type(exc).__name__,
            )

    def _write_index(self, rows: list[tuple[str, str]], *, replace_all: bool = False) -> None:
        name = f"{self._folder}/{_INDEX_FILENAME}"
        lines = "".join(
            json.dumps({"key": key, "id": record_id}, separators=(",", ":")) + "\n"
            for key, record_id in rows
        )
        if replace_all:  # one atomic write: a reader sees the old file or the new one
            dir_view(self._dest.root).files.put(name, lines.encode("utf-8"))
        else:
            append_ledger(self._dest, name, lines)

    def _stored_index(self) -> tuple[dict[str, str], set[str], bool]:
        """``{hash: id}`` of the index file, every id it names, and whether it is damaged."""
        raw = dir_view(self._dest.root).files.read(f"{self._folder}/{_INDEX_FILENAME}")
        try:
            rows = [json.loads(line) for line in (raw or b"").decode("utf-8").splitlines() if line]
            ids = {str(row["key"]): str(row["id"]) for row in rows}
            return ids, {str(row["id"]) for row in rows}, False
        except (ValueError, KeyError, TypeError, RecursionError):
            return {}, set(), True  # every card is read

    def find(self, key: str) -> Card | None:
        """The card of the value whose hash (:meth:`key_of`) is *key*, or ``None``."""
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
        exact: bool = False,
    ) -> Card:
        """Make or update the card of *value* and return it.

        A value that has a card keeps it, and where the card says the value is: only the
        page is added, and a decided value is never made undecided again.

        When the contact record a card names no longer has the value, the value gets a new
        card that holds it. The old card stays as it is: somebody took the value off the
        record, so pointers from before must not lead to it again.

        An address that is written in another way than the card has it (``Ada@`` for
        ``ada@``) gets an *exact* card of its own, so that every pointer gives back what
        stood in its place.
        """
        key = self.key_of(value, exact=exact)
        card = self.find(key)
        pages = card.pages if card is not None else ()
        pages = pages if not page or page in pages else (*pages, page)
        found = None if card is None else self._value_at(card, value)
        if card is not None and found is not None:
            kept = replace(
                card, pages=pages, state=STATE_MATCHED if card.state == STATE_MATCHED else state
            )
            if kept != card:
                self._write(kept, value)
            return kept if found == value else self._written_so(value, page, rule_field, state)
        made = Card(
            record_id=self._new_id(),
            rule=self._rule.name,
            rule_field=rule_field,
            state=state,
            pages=pages,
            held_in=held_in if card is None else None,
            value=None if held_in and card is None else value,
        )
        self._write(made, value)
        if self._key.stored:
            self._write_index([(key, made.record_id)])
        self._index()[key] = made.record_id
        if self._value_at(made, value) not in (value, None):
            return self._written_so(value, page, rule_field, state)
        return made

    def _written_so(self, value: str, page: str, rule_field: str, state: str) -> Card:
        return self.put(value, page=page, rule_field=rule_field, state=state, exact=True)

    def _value_at(self, card: Card, value: str) -> str | None:
        """What a pointer to *card*, the card of *value*, gives; ``None`` when it is gone."""
        if card.held_in is None:
            return card.value
        try:
            dest = location_destination(
                self._store, self._config, location=card.held_in.location
            )
        except StorageConfigError:
            return None
        pages = dir_view(dest.root).pages
        return held_value(
            {"record_id": card.record_id, "held_in": card.held_meta(value)},
            read=pages.read,
            names=lambda: [m.key.name for m in pages.list("")],
        )

    def _write(self, card: Card, value: str) -> None:
        if not self._marked:
            self._marked = True
            self._keep_local()
        put_record(self._dest, self._name(card.record_id), card.render(value))

    def _keep_local(self) -> None:
        """List these cards in the ignore file of a location nobody chose for them.

        The commits athenaeum makes leave them out by themselves
        (:mod:`athenaeum.storage.keep_local`); this is for one made by hand.
        """
        home = self._store.directory()
        if self.location != EXCLUDED.name or chosen_by(
            self._rule.name, self._config, self._dest.root, home
        ):
            return
        require_usable_config_file(home)  # as the write that follows does
        try:
            mark_cards(self._dest.root, self._rule.name)
        except OSError as exc:
            log.warning(
                "privacy: the ignore file of %s could not be changed (%s)",
                self._dest.root,
                type(exc).__name__,
            )

    def _new_id(self) -> str:
        """A random id that no detector of the rule, nor of the shipped one, flags.

        A detector may flag every id, or fail, so the search ends: a pointer is skipped as
        a whole when a page is read again (:func:`~athenaeum.storage.markers.placeholder_spans`).
        """
        record_id = ""
        for _ in range(_ID_TRIES):
            record_id = uuid.uuid4().hex
            text = pointer_text(self._rule.name, record_id)
            start = text.index(record_id)
            end = start + len(record_id)
            hits = (hit.span for hit in detect([self._rule, default_rule()], text))
            if not any(span and span[0] < end and start < span[1] for span in hits):
                break
        return record_id


def note_card_text(
    store: Any, config: dict[str, Any] | None, *, location: str, record_id: str
) -> str | None:
    """The note the card *record_id* of *location* holds, as read back; ``None`` when
    there is no such card or it cannot be read as one."""
    dest = location_destination(store, config, location=location)
    raw = dir_view(dest.root).pages.read(f"{VAULT_RECORD_DIR}/{STRICTER_NOTE}/{record_id}.md")
    if raw is None:
        return None
    card = card_from(raw.decode("utf-8", "replace"), STRICTER_NOTE)
    return None if card is None else card.value


def keep_note_card(
    store: Any,
    config: dict[str, Any] | None,
    *,
    location: str,
    record_id: str,
    text: str,
    page: str = "",
) -> str:
    """Write the card of a note kept off a looser page in *location*; the pointer to it.

    A card that is there gains *page*; one that would not change is not written.
    """
    dest = location_destination(store, config, location=location)
    name = f"{VAULT_RECORD_DIR}/{STRICTER_NOTE}/{record_id}.md"
    raw = dir_view(dest.root).pages.read(name)
    old = None if raw is None else card_from(raw.decode("utf-8"), STRICTER_NOTE)
    pages = old.pages if old is not None else ()
    if page and page not in pages:
        pages = (*pages, page)
    card = Card(
        record_id=record_id,
        rule=STRICTER_NOTE,
        rule_field="note",
        state=STATE_MATCHED,
        pages=pages,
        value=text,
    )
    if card != old:
        home = store.directory()
        if location == EXCLUDED.name and not chosen_by(
            STRICTER_NOTE, config, dest.root, home
        ):
            require_usable_config_file(home)
            mark_cards(dest.root, STRICTER_NOTE)  # out of a commit made by hand
        put_record(dest, name, card.render(text))
    return card.pointer
