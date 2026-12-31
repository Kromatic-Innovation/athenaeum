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
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum.config_core import StorageConfigError
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.privacy_rules import PrivacyRule, active_rules, default_rule, detect
from athenaeum.storage.attribution_files import mark_cards
from athenaeum.storage.backend import BackendError, ConflictError, Key
from athenaeum.storage.config_file import require_usable_config_file
from athenaeum.storage.markers import POINTER_RE, pointer_text
from athenaeum.storage.place import (
    Destination,
    append_ledger,
    location_destination,
    put_record,
    store_config,
)
from athenaeum.storage.routing import EXCLUDED
from athenaeum.storage.screen import RECORD_ID_RE, VAULT_RECORD_DIR
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view
from athenaeum.storage.withheld import (
    ASKED,
    MAX_TRIES,
    STATE_BESIDE,
    STATE_MATCHED,
    STATE_OWNER_SAID,
    STATE_SINGLE,
    STATE_UNSURE,
    WAITING,
    Card,
    CardIndex,
    HeldIn,
    card_from,
    card_location,
    chosen_by,
    gone_line,
    held_value,
    read_index,
)

if TYPE_CHECKING:
    from athenaeum.storage.facade import StorageFacade
    from athenaeum.storage.txn import Transaction

__all__ = ["Cards", "carry_put_back", "every_cards"]

log = logging.getLogger(__name__)

_INDEX_FILENAME = "_index.jsonl"
_ID_TRIES = 8
#: What the text of a card has in it when a status on it is not a final one.
_OPEN_MARKS = tuple(
    mark.encode("ascii") for mark in (STATE_UNSURE, STATE_OWNER_SAID, WAITING, ASKED)
)


def tries_of(status: str) -> int:
    """How often a model failed to answer, of the status :data:`~.withheld.WAITING`."""
    count = status.removeprefix(WAITING)
    return int(count) if status.startswith(WAITING) and count.isdecimal() else 0


def _status_after(old: str | None, new: str) -> str:
    """What the status *old* for a page becomes when its value is put away as *new*.

    A match, or a question the owner has, is not made undecided again.
    """
    if new.startswith(WAITING):
        tries = tries_of(new) + tries_of(old or "")
        new = STATE_UNSURE if tries >= MAX_TRIES else f"{WAITING}{tries}"
        if old in (STATE_UNSURE, STATE_SINGLE):
            return old
    if new == STATE_MATCHED or old is None:
        return new
    if new in (STATE_OWNER_SAID, STATE_SINGLE) or new.startswith(ASKED):
        return new  # what the owner said, or is asked now
    if new == STATE_BESIDE or old.startswith(ASKED) or old in (STATE_MATCHED, STATE_SINGLE):
        return old
    return new


def _put_for(card: Card, page: str, state: str, seems: str) -> Card:
    if page:
        put = card.with_statuses({page: _status_after(card.status(page), state)})
        return put.with_view(page, seems) if seems else put
    return replace(card, state=STATE_MATCHED) if state == STATE_MATCHED else card


def _with_statuses_of(raw: bytes, card: Card) -> str:
    """The text *raw* of a card with the pages and statuses of *card*."""
    meta, body = parse_frontmatter(raw.decode("utf-8"))
    meta |= {"pages": list(card.pages), "state": card.state}
    meta |= {"on": dict(card.on), "seems": dict(card.seems)}
    for name in ("on", "seems"):
        if not meta[name]:
            del meta[name]
    return render_frontmatter(meta) + "\n" + body.lstrip("\n")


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
        self.rule = rule.name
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

    def name_of(self, record_id: str) -> str:
        """The object of :attr:`location` that is the card *record_id*."""
        return self._name(record_id)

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
            stored = self._stored_index()
            ids, named = dict(stored.rows), stored.named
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
            if self._key.stored and (found or stored.damaged):
                # The last line for a hash counts, so the card that counts is named last.
                winners = [(key, ids[key]) for key, at in found if ids[key] != at]
                self._repair([*found, *winners], damaged=stored.damaged)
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

    def _stored_index(self) -> CardIndex:
        """The index file as it is. When it is damaged, every card is read."""
        return read_index(
            dir_view(self._dest.root).files.read(f"{self._folder}/{_INDEX_FILENAME}")
        )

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
        seems: str = "",
    ) -> Card:
        """Make or update the card of *value* and return it.

        A value that has a card keeps it, and where the card says the value is: only the
        status for *page* changes, to *state* or what :func:`_status_after` makes of it, and
        *seems*, what a model took the value for there.

        When the contact record a card names no longer has the value, the value gets a new
        card that holds it. The old card stays as it is: somebody took the value off the
        record, so pointers from before must not lead to it again.

        An address that is written in another way than the card has it (``Ada@`` for
        ``ada@``) gets an *exact* card of its own, so that every pointer gives back what
        stood in its place.
        """
        key = self.key_of(value, exact=exact)
        card = self.find(key)
        found = None if card is None else self._value_at(card, value)
        if card is not None and found is not None:
            kept = _put_for(card, page, state, seems)
            if kept != card:
                self._write(kept, value)
            if found != value:
                return self._written_so(value, page, rule_field, state, seems)
            return kept
        made = Card(
            record_id=self._new_id(),
            rule=self._rule.name,
            rule_field=rule_field,
            state=card.state if card is not None else STATE_UNSURE,
            pages=card.pages if card is not None else (),
            held_in=held_in if card is None else None,
            value=None if held_in and card is None else value,
            on=card.on if card is not None else (),
        )
        made = _put_for(made, page, state, seems)
        self._write(made, value)
        if self._key.stored:
            self._write_index([(key, made.record_id)])
        self._index()[key] = made.record_id
        if self._value_at(made, value) not in (value, None):
            return self._written_so(value, page, rule_field, state, seems)
        return made

    def __iter__(self) -> Iterator[Card]:
        """Every card there is that can be read."""
        for listed in dir_view(self._dest.root).pages.list(f"{self._folder}/"):
            card = self._read(listed.key.name.rpartition("/")[2].removesuffix(".md"))
            if card is not None:
                yield card

    def any(self) -> bool:
        """Whether there is a card, readable or not, or was one."""
        pages = dir_view(self._dest.root).pages
        there = next(iter(pages.list(f"{self._folder}/")), None) is not None
        stored = self._stored_index()
        return there or bool(stored.rows or stored.gone)

    def had(self, record_id: str) -> bool:
        """Whether the card *record_id* is there or was, before its value went back."""
        if self.card(record_id) is not None:
            return True
        stored = self._stored_index()
        return record_id in stored.gone or record_id in stored.named

    def with_open_ones(self) -> Iterator[Card]:
        """The cards that wait for something on a page. The others are read, but not parsed,
        because there can be thousands."""
        pages = dir_view(self._dest.root).pages
        for listed in pages.list(f"{self._folder}/"):
            raw = pages.read(listed.key.name)
            if raw is not None and any(mark in raw for mark in _OPEN_MARKS):
                card = self._read(listed.key.name.rpartition("/")[2].removesuffix(".md"))
                if card is not None and any(s != STATE_MATCHED for s in card.statuses.values()):
                    yield card

    def card(self, record_id: str) -> Card | None:
        """The card *record_id*, or ``None`` when it is not here or cannot be read."""
        return self._read(record_id)

    def value_of(self, record_id: str) -> str | None:
        """The value the card *record_id* holds or leads to, or ``None`` when it is gone."""
        card = self._read(record_id)
        if card is None or card.held_in is None:
            return None if card is None else card.value
        raw = dir_view(self._dest.root).pages.read(self._name(record_id))
        meta, _ = parse_frontmatter((raw or b"").decode("utf-8"))
        return self._held_value(card.held_in, meta)

    def advance(self, record_id: str, page: str, status: str, seems: str = "") -> bool:
        """:meth:`set_statuses`, for *page*, to what its status becomes by *status*, with
        what a model took the value for there, when it *seems* anything."""
        card = self._read(record_id)
        if card is None:
            return False
        self._change(record_id, card, _put_for(card, page, status, seems))
        return True

    def set_statuses(self, record_id: str, statuses: Mapping[str, str | None]) -> bool:
        """Give the pages in *statuses* theirs on the card; ``False`` when it cannot be read."""
        card = self._read(record_id)
        if card is None:
            return False
        self._change(record_id, card, card.with_statuses(statuses))
        return True

    def let_go(
        self,
        txn: Transaction,
        record_id: str,
        page: str,
        *,
        keep: bool,
        needs: tuple[int, ...] = (),
    ) -> None:
        """Stage in *txn* that *page* is off the card, and unless *keep* that the card goes.

        A card that has a status for another page never goes: a value may have been withheld
        there since the caller looked.
        The index says so of a card that goes, first, so that it is not looked for as lost.
        Neither happens unless the steps *needs*, which put the value on the page, were done.
        The contact record a card may name stays as it is.
        """
        backend = self._store._locations[self.location].backend
        key = Key("pages", self._name(record_id))
        found, raw = backend.stat(key), backend.read(key)
        card = card_from(raw.decode("utf-8"), self._rule.name)
        if found is None or card is None:
            raise ConflictError(f"{key} changed")
        if not keep and set(card.statuses) - {page}:
            raise ConflictError(f"{key} changed")
        if not keep:
            index = Key("pages", f"{self._folder}/{_INDEX_FILENAME}")
            there = backend.stat(index)
            lines = b"" if there is None else backend.read(index)
            if lines and not lines.endswith(b"\n"):
                lines += b"\n"
            said = txn.put(
                self.location,
                index,
                lines + gone_line(record_id).encode("utf-8"),
                expect=None if there is None else there.version,
                needs=needs,
            )
            txn.delete(self.location, key, expect=found.version, needs=(*needs, said))
            return
        changed = _with_statuses_of(raw, card.with_statuses({page: None}))
        data = changed.encode("utf-8")
        txn.put(self.location, key, data, expect=found.version, needs=needs)

    def carry(self, txn: Transaction, record_id: str, sources: set[str], target: str) -> bool:
        """Stage in *txn* that the card says of *target* what it says of *sources*: that the
        value may go back there. ``False`` when it does not say so of each, or says something
        else of *target* already."""
        backend = self._store._locations[self.location].backend
        key = Key("pages", self._name(record_id))
        found = backend.stat(key)
        if found is None:
            return False
        raw = backend.read(key)
        card = card_from(raw.decode("utf-8"), self._rule.name)
        said = set() if card is None else {card.status(page) for page in sources} - {None}
        if card is None or card.status(target) is not None or not said:
            return False
        if said != {STATE_OWNER_SAID}:
            return False
        moved = card.with_statuses({target: STATE_OWNER_SAID})
        data = _with_statuses_of(raw, moved).encode("utf-8")
        txn.put(self.location, key, data, expect=found.version)
        return True

    def _change(self, record_id: str, card: Card, changed: Card) -> None:
        if changed != card:
            name = self._name(record_id)
            raw = dir_view(self._dest.root).pages.read(name)
            put_record(self._dest, name, _with_statuses_of(raw or b"", changed))

    def check_writable(self, record_id: str) -> None:
        """Write the card as it is, for a caller about to write something that goes with it.

        Raises what a real change would: ``AccessDenied`` or another error of the location.
        """
        name = self._name(record_id)
        if (raw := dir_view(self._dest.root).pages.read(name)) is not None:
            put_record(self._dest, name, raw.decode("utf-8"))

    def _written_so(
        self, value: str, page: str, rule_field: str, state: str, seems: str
    ) -> Card:
        return self.put(
            value, page=page, rule_field=rule_field, state=state, exact=True, seems=seems
        )

    def _value_at(self, card: Card, value: str) -> str | None:
        """What a pointer to *card*, the card of *value*, gives; ``None`` when it is gone."""
        if card.held_in is None:
            return card.value
        meta = {"record_id": card.record_id, "held_in": card.held_meta(value)}
        return self._held_value(card.held_in, meta)

    def _held_value(self, held_in: HeldIn, meta: Mapping[str, Any]) -> str | None:
        try:
            dest = location_destination(self._store, self._config, location=held_in.location)
        except StorageConfigError:
            return None
        pages = dir_view(dest.root).pages
        return held_value(
            meta,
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


def every_cards(
    store: StorageFacade, config: dict[str, Any] | None, key: ValueKey
) -> Iterator[Cards]:
    """The cards of every rule in effect, in each location a field of the rule has."""
    for rule in active_rules(config):
        seen: set[str] = set()
        for field in (*rule.fields, None):
            cards = Cards(store, config, rule, key, field=field)
            if cards.location not in seen:
                seen.add(cards.location)
                yield cards


def carry_put_back(
    store: StorageFacade, sources: Iterable[str], target: str, text: str
) -> int:
    """Tell the cards that text of the pages *sources* is on the page *target* now, which has
    *text*; of how many values that was told.

    For what :func:`~athenaeum.storage.clears.carry_clears` is for: a merge, a fold, a
    sub-page. Call it after the page was written. A value that may go back on every one of
    *sources* its card knows may then go back on *target*. This is the only way that goes to
    another page: a row in the synced clears ledger is not enough. A caller who may not write
    the cards, or a write that fails, stops no merge; the owner is asked about the new page.
    """
    pages = {s for s in sources if s and s != target}
    # A long pointer in the frontmatter is folded over two lines.
    pointed = {(m.group(1), m.group(2)) for m in POINTER_RE.finditer(" ".join(text.split()))}
    if not pages or not target or not pointed:
        return 0
    try:
        txn = store.transaction()
        told = 0
        key = ValueKey(b"", stored=False)  # no card is looked up by its value
        for cards in every_cards(store, store_config(store), key):
            for rule, record_id in sorted(pointed):
                if rule == cards.rule:
                    told += cards.carry(txn, record_id, pages, target)
        txn.commit()
    except (BackendError, StorageConfigError, OSError, ValueError) as exc:
        log.warning(
            "privacy: what may go back was not carried to the merged page (%s)",
            type(exc).__name__,
        )
        return 0
    return told
