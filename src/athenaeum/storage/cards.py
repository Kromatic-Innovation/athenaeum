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

import contextlib
import json
import logging
import random
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum.config_core import StorageConfigError
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.page_labels import STRICTER_NOTE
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
    STATE_NO_PLACE,
    STATE_OWNER_SAID,
    STATE_RETURNED,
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
#: How often a card is read again because another process wrote it meanwhile.
_WRITE_TRIES = 30
#: What the text of a card has in it when a status on it is not a final one.
_OPEN_MARKS = tuple(
    mark.encode("ascii")
    for mark in (STATE_UNSURE, STATE_OWNER_SAID, STATE_NO_PLACE, WAITING, ASKED)
)


def _waits() -> Iterator[Callable[[], None]]:
    """For each try of a write that others may be in the way of, how to wait after it."""
    for n in range(_WRITE_TRIES):
        yield lambda n=n: time.sleep(random.uniform(0, 0.005 * (n + 1)))  # type: ignore[misc]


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
    if card.state == STATE_RETURNED:
        return replace(card, state=state)  # something else needs it again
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
        location: str | None = None,
    ) -> None:
        #: The damaged cards a warning has named; the caller keeps it for a whole run.
        self._warned = set() if warned is None else warned
        self._store = store
        self._config = config
        self._rule = rule
        self.rule = rule.name
        self._key = key
        #: *location* is for a caller that looks for cards from before a setting changed.
        self.location = location or card_location(rule, field, config)
        self._dest: Destination = location_destination(store, config, location=self.location)
        self._folder = f"{VAULT_RECORD_DIR}/{rule.name}"
        self._ids: dict[str, str] | None = None
        self._marked = False
        #: Whether new cards are listed in the index file together, by :meth:`flush`. One
        #: that is not listed yet is found by :meth:`_index` of a later run.
        self.list_later = False
        self._unlisted: list[tuple[str, str]] = []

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
        for wait in _waits():
            card = self.find(key)
            found = None if card is None else self._value_at(card, value)
            if card is None or found is None:
                break
            kept = _put_for(card, page, state, seems)
            if not self._change(card.record_id, card, kept):
                wait()  # another process wrote it, or removed it when its value went back
                self._ids = None
                continue
            if found != value:
                return self._written_so(value, page, rule_field, state, seems)
            return kept
        else:
            raise ConflictError(f"a card of {self._folder} kept changing")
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
            self._unlisted.append((key, made.record_id))
            if not self.list_later:
                self.flush()
        self._index()[key] = made.record_id
        if self._value_at(made, value) not in (value, None):
            return self._written_so(value, page, rule_field, state, seems)
        return made

    def flush(self) -> None:
        """List the new cards that are not in the index file yet."""
        if self._unlisted:
            self._write_index(self._unlisted)
            self._unlisted = []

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

    def leave_to(self, record_id: str, held_in: HeldIn) -> bool:
        """Take the value out of the card and name the contact record that has it too.

        ``False`` when the card has none any more, or the value cannot be read there as the
        card has it; then nothing is written.
        """
        for wait in _waits():
            card = self._read(record_id)
            if card is None or card.value is None:
                return False
            there = replace(card, held_in=held_in, value=None)
            if self._value_at(there, card.value) != card.value:
                return False
            if self._change(record_id, card, there, value=card.value):
                return True
            wait()
        raise ConflictError(f"{self._name(record_id)} kept changing")

    def take_back(self, record_id: str, value: str) -> None:
        """Hold *value* in the card itself: the contact record it names is about to go."""
        for wait in _waits():
            card = self._read(record_id)
            if card is None or card.held_in is None:
                return
            if self._change(
                record_id, card, replace(card, held_in=None, value=value), value=value
            ):
                return
            wait()
        raise ConflictError(f"{self._name(record_id)} kept changing")

    def keep(self, record_id: str) -> None:
        """The card stays although no page has its pointer, because a suspect names it."""
        self._alter(
            record_id,
            lambda card: replace(card, state=STATE_UNSURE)
            if card.state == STATE_RETURNED
            else card,
        )

    def returned(self) -> Iterator[Card]:
        """The cards whose value is back on the last page they knew."""
        pages = dir_view(self._dest.root).pages
        for listed in pages.list(f"{self._folder}/"):
            raw = pages.read(listed.key.name)
            if raw is not None and STATE_RETURNED.encode("ascii") in raw:
                card = self._read(listed.key.name.rpartition("/")[2].removesuffix(".md"))
                if card is not None and card.state == STATE_RETURNED and not card.pages:
                    yield card

    def advance(self, record_id: str, page: str, status: str, seems: str = "") -> bool:
        """:meth:`set_statuses`, for *page*, to what its status becomes by *status*, with
        what a model took the value for there, when it *seems* anything."""
        return self._alter(record_id, lambda card: _put_for(card, page, status, seems))

    def set_statuses(self, record_id: str, statuses: Mapping[str, str | None]) -> bool:
        """Give the pages in *statuses* theirs on the card; ``False`` when it cannot be read."""
        return self._alter(record_id, lambda card: card.with_statuses(statuses))

    def let_go(
        self, txn: Transaction, record_id: str, page: str, *, needs: tuple[int, ...] = ()
    ) -> None:
        """Stage in *txn* that *page* is off the card, because its value is back there. Not
        unless the steps *needs*, which put it on the page, were done. The card stays, and
        :meth:`remove` takes it away when nothing needs it."""
        key, version, raw, card = self._stored(record_id)
        data = _with_statuses_of(raw, card.without(page)).encode("utf-8")
        txn.put(self.location, key, data, expect=version, needs=needs)

    def remove(self, record_ids: Iterable[str]) -> None:
        """Remove the cards *record_ids*, whose value is back on every page, in one step.

        One that has a page again, because its value was withheld meanwhile, stays. The index
        says first which go, so that they are not looked for as lost. The contact record a
        card may name stays as it is.

        Raises:
            ConflictError: another process wrote one of them, or the index, at this moment.
        """
        stored = [(one, *self._stored(one)) for one in record_ids]
        going = [
            (one, key, version)
            for one, key, version, _, card in stored
            if card.state == STATE_RETURNED and not card.pages
        ]
        if not going:
            return
        remove_records(self._store, self.location, self._folder, going)

    def _stored(self, record_id: str) -> tuple[Key, str, bytes, Card]:
        """The card as it is now, for a step of a transaction."""
        backend = self._store._locations[self.location].backend
        key = Key("pages", self._name(record_id))
        found, raw = backend.stat(key), backend.read(key)
        card = card_from(raw.decode("utf-8"), self._rule.name)
        if found is None or card is None:
            raise ConflictError(f"{key} changed")
        return key, found.version, raw, card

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

    def _alter(self, record_id: str, alter: Callable[[Card], Card]) -> bool:
        """Write the card as *alter* makes it of what it says now; ``False`` when it cannot be
        read. What another process wrote meanwhile is kept.

        Raises:
            ConflictError: others kept writing it.
        """
        for wait in _waits():
            card = self._read(record_id)
            if card is None:
                return False
            if self._change(record_id, card, alter(card)):
                return True
            wait()
        raise ConflictError(f"{self._name(record_id)} kept changing")

    def _change(
        self, record_id: str, card: Card, changed: Card, *, value: str | None = None
    ) -> bool:
        """Write *changed* over *card*; ``False`` when the card is not that one any more. With
        *value*, the whole card is written, else what it says of its pages."""
        if changed == card:
            return True
        pages, name = dir_view(self._dest.root).pages, self._name(record_id)
        meta = pages.meta(name)  # the version first, so that it is never newer than the text
        raw = pages.read(name)
        try:
            if meta is None or raw is None:
                return False
            if card_from(raw.decode("utf-8"), self._rule.name) != card:
                return False
            text = _with_statuses_of(raw, changed) if value is None else changed.render(value)
            put_record(self._dest, name, text, expect=meta.version)
        except (ConflictError, ValueError):  # written again, or damaged, since it was read
            return False
        return True

    def check_writable(self, record_id: str) -> None:
        """Write the card as it is, for a caller about to write something that goes with it.

        Raises what a real change would: ``AccessDenied`` or another error of the location.
        """
        pages, name = dir_view(self._dest.root).pages, self._name(record_id)
        meta, raw = pages.meta(name), pages.read(name)
        if meta is not None and raw is not None:
            with contextlib.suppress(ConflictError):  # another process has just written it
                put_record(self._dest, name, raw.decode("utf-8"), expect=meta.version)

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
        put_record(self._dest, self._name(card.record_id), card.render(value), expect=None)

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


def remove_records(
    store: StorageFacade,
    location: str,
    folder: str,
    going: list[tuple[str, Key, str]],
    *,
    cards: bool = True,
) -> None:
    """Delete the records *going*, ``(id, key, version)``, of *folder* in one step.

    The index beside them says first which go, so that they are not looked for as lost. When
    they are not *cards*, one is not made where there is none.

    Raises:
        ConflictError: another process wrote one of them, or the index, at this moment.
    """
    backend = store._locations[location].backend
    index = Key("pages", f"{folder}/{_INDEX_FILENAME}")
    there = backend.stat(index)
    lines = b"" if there is None else backend.read(index)
    if lines and not lines.endswith(b"\n"):
        lines += b"\n"
    txn = store.transaction()
    after: tuple[int, ...] = ()
    if there is not None or cards:
        said = txn.put(
            location,
            index,
            lines + "".join(gone_line(one) for one, _, _ in going).encode("utf-8"),
            expect=None if there is None else there.version,
        )
        after = (said,)
    for _, key, version in going:
        txn.delete(location, key, expect=version, needs=after)
    txn.commit()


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
    key = ValueKey(b"", stored=False)  # no card is looked up by its value
    try:
        for wait in _waits():
            txn = store.transaction()
            told = 0
            for cards in every_cards(store, store_config(store), key):
                for rule, record_id in sorted(pointed):
                    if rule == cards.rule:
                        told += cards.carry(txn, record_id, pages, target)
            try:
                txn.commit()
            except ConflictError:  # another process wrote a card; what it said is kept
                wait()
                continue
            return told
        raise ConflictError("the cards kept changing")
    except (BackendError, StorageConfigError, OSError, ValueError) as exc:
        log.warning(
            "privacy: what may go back was not carried to the merged page (%s)",
            type(exc).__name__,
        )
        return 0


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
    pages = dir_view(dest.root).pages
    for wait in _waits():
        meta = pages.meta(name)  # the version first, so that it is never newer than the text
        raw = pages.read(name)
        old = None if raw is None else card_from(raw.decode("utf-8"), STRICTER_NOTE)
        carriers = old.pages if old is not None else ()
        if page and page not in carriers:
            carriers = (*carriers, page)
        card = Card(
            record_id=record_id,
            rule=STRICTER_NOTE,
            rule_field="note",
            state=STATE_MATCHED,
            pages=carriers,
            value=text,
        )
        if card == old:
            break
        home = store.directory()
        if location == EXCLUDED.name and not chosen_by(STRICTER_NOTE, config, dest.root, home):
            require_usable_config_file(home)
            mark_cards(dest.root, STRICTER_NOTE)  # out of a commit made by hand
        # Over the version that was read: a page another process added is not lost.
        version = None if meta is None else meta.version
        try:
            put_record(dest, name, card.render(text), expect=version)
        except ConflictError:
            wait()
            continue
        break
    else:
        raise ConflictError("the card of a note kept off a page kept changing")
    return card.pointer
