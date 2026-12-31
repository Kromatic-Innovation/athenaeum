# SPDX-License-Identifier: Apache-2.0
"""Puts a withheld value back where its pointer stands on a page (athenaeum#4001).

The page gets the value and leaves the card in one transaction
(:mod:`athenaeum.storage.txn`): the page first, the card after it and only when the page was
written. A process that is killed in between leaves a journal, and whoever takes the ``txn``
lease next finishes it. When the page has changed by then, page and card stay as they are and
the next run starts anew. So there is one copy in the end and never none.

This module decides nothing. Who calls it has the owner's word that the value may stand on
this page, and the check of every page write (:mod:`athenaeum.storage.hold_net`) asks for
that word again: a value nobody cleared does not get past it.

A card goes after that, in a step of its own (:class:`PointedTo`): when no page has a status on
it and no page, card or list of questions in any location has its pointer. What another object
than the card holds, such as a contact record, is never changed.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import backend as _backend
from athenaeum.storage.backend import BackendError, Key, LeaseLostError, NotFoundError
from athenaeum.storage.hold_net import READ_ERRORS, HeldPublicWrite
from athenaeum.storage.markers import POINTER_RE, pointers_in
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from athenaeum.storage.txn import TXN_LEASE, StepHook, TransactionConflict
from athenaeum.storage.withheld import NUMBER_FIELD, STATE_OWNER_SAID, Card, own_field

if TYPE_CHECKING:
    from athenaeum.storage.cards import Cards
    from athenaeum.storage.facade import StorageFacade

__all__ = [
    "BACK",
    "BUSY",
    "HELD_AGAIN",
    "NO_POINTER",
    "NO_VALUE",
    "is_back",
    "PointedTo",
    "put_value_back",
]

log = logging.getLogger(__name__)

#: The location, the namespace and the name of an object.
_Object = tuple[str, str, str]

#: What became of it. The value is on the page and the page is off the card.
BACK = "back"
#: The page has no pointer to the card, nor the value. Nothing was changed.
NO_POINTER = "no-pointer"
#: The card or what it leads to cannot be read. Nothing was changed.
NO_VALUE = "no-value"
#: The check of page writes, or a rule of a sensitivity class, keeps the value off the page.
HELD_AGAIN = "held"
#: The page changed meanwhile, or the write failed. The next try starts anew.
BUSY = "busy"
_TRIES = 10


def _as_it_was(card: Card, value: str) -> str | int | float:
    """A text or number of a frontmatter field from its text on *card*."""
    if card.rule_field.startswith(NUMBER_FIELD):
        for number in (int, float):
            try:
                return number(value)
            except ValueError:
                continue
    return value


def _leaves(part: Any) -> Iterator[str]:
    """The text of everything in *part* that is no list and no mapping."""
    if isinstance(part, dict | list):
        for one in part.values() if isinstance(part, dict) else part:
            yield from _leaves(one)
    else:
        yield str(part)


def _restored(text: str, card: Card, value: str) -> str | None:
    """*text*, a page, with *value* for each pointer to *card*; ``None`` when it has none."""
    meta, body = parse_frontmatter(text)
    head = text[: len(text) - len(body)]
    if not isinstance(meta, dict) or not text.endswith(body):
        meta, head, body = {}, "", text
    found = False

    def in_text(part: str) -> str:
        def sub(match: Any) -> str:
            nonlocal found
            if match.group(2) != card.record_id:
                return str(match.group(0))
            found = True
            return value

        return POINTER_RE.sub(sub, part)

    def in_field(part: Any) -> Any:
        nonlocal found
        if isinstance(part, dict):
            return {name: in_field(one) for name, one in part.items()}
        if isinstance(part, list):
            return [in_field(one) for one in part]
        if not isinstance(part, str):
            return part
        match = POINTER_RE.fullmatch(part.strip())
        if match and match.group(2) == card.record_id and own_field(card.rule_field) is not None:
            found = True
            return _as_it_was(card, value)
        return in_text(part)

    if card.record_id in head:
        restored = in_field(meta)
        if found:
            gap = head[len(head.rstrip("\n")) + 1 :]
            head = render_frontmatter(restored) + gap
    body = in_text(body)
    return head + body if found else None


def _is_there(text: str, card: Card, value: str, *, anywhere: bool = False) -> bool:
    """Whether *text*, a page without the pointer, has the value: somebody wrote it there.

    Only the whole value counts: ``ann@..`` is not in ``joann@..``, nor in
    a longer one that starts with it. One that was a whole field has to be one again, unless
    it may be *anywhere*, because it is known that it was put back.
    """
    meta, body = parse_frontmatter(text)
    fields = list(_leaves(meta))
    if own_field(card.rule_field) is not None and (
        not anywhere or card.rule_field.startswith(NUMBER_FIELD)
    ):
        return value in fields
    whole = re.compile(rf"(?<![\w.+%@-]){re.escape(value)}(?![\w@]|[.-]\w)")
    number = not anywhere and _NUMBER.fullmatch(value) is not None
    return bool(value.strip()) and any(
        not (number and _is_longer(part, *found.span()))
        for part in (*fields, body)
        for found in whole.finditer(part)
    )


_NUMBER = re.compile(r"\+?[\d \t()./-]*\d[\d \t()./-]*")


def _is_longer(text: str, start: int, end: int) -> bool:
    """Whether the number at *start* to *end* of *text* goes on before or after that. The
    number of a list item in front of it (``1. ``) does not count."""
    line = text[text.rfind("\n", 0, start) + 1 : start]
    before = re.search(r"\d[ \t()./-]*$", line) and not re.fullmatch(r"\s*\d+[.)][ \t]+", line)
    return bool(before) or re.match(r"[ \t()./-]*\d", text[end:]) is not None


class PointedTo:
    """Which objects of any location have the pointer to a card.

    Reads every object once. Then it lists them again, and reads what is new or has another
    version, until nothing is: so a page another process wrote meanwhile is seen, also when it
    has not told the card. A list of answered questions does not count, because no text goes
    from it to a page.
    """

    _ROUNDS = 5

    def __init__(self, store: StorageFacade) -> None:
        self._store = store
        self._versions: dict[_Object, str] = {}
        self._pointers: dict[_Object, set[tuple[str, str]]] = {}

    def by_card(self) -> dict[tuple[str, str], set[_Object]] | None:
        """``{(rule, record id): the objects with its pointer}`` as it is at the end of the
        call. ``None`` when an object cannot be read, or the store kept changing: then no card
        may go."""
        try:
            for _ in range(self._ROUNDS):
                now = self._listed()
                new = [at for at, version in now.items() if self._versions.get(at) != version]
                if not new and len(now) == len(self._versions):
                    found: dict[tuple[str, str], set[_Object]] = {}
                    for at, pointers in self._pointers.items():
                        for pointer in pointers:
                            found.setdefault(pointer, set()).add(at)
                    return found
                self._pointers = {at: p for at, p in self._pointers.items() if at in now}
                self._pointers |= {at: self._read(at) for at in new}
                self._versions = now
        except READ_ERRORS as exc:
            log.warning("privacy: records are kept; a page cannot be read (%s)", _name(exc))
            return None
        log.info("privacy: records are kept; the pages kept changing")
        return None

    def _listed(self) -> dict[_Object, str]:
        found: dict[_Object, str] = {}
        for location, at in self._store._locations.items():
            for namespace in ("pages", "queue") if location == DEFAULT_ADAPTER_NAME else ("pages",):
                if at.layout is not None and namespace not in at.layout:
                    continue
                for meta in _backend.list_all(at.backend, namespace, ""):
                    if not meta.key.name.endswith("_archive.md"):
                        found[location, namespace, meta.key.name] = meta.version
        return found

    def _read(self, at: _Object) -> set[tuple[str, str]]:
        location, namespace, name = at
        try:
            data = self._store._locations[location].backend.read(Key(namespace, name))
        except NotFoundError:
            return set()  # it went; the next listing says so
        return pointers_in(data.decode("utf-8", "replace"))


def _name(exc: BaseException) -> str:
    return type(exc).__name__


def put_value_back(
    store: StorageFacade,
    cards: Cards,
    record_id: str,
    *,
    page: str,
    name: str,
    location: str,
    on_step: StepHook | None = None,
) -> str:
    """Put the value of the card *record_id* back on *page*, the page *name* of *location*.

    When somebody has written the value on the page in the pointer's place already, only the
    page leaves the card. *on_step* is that of a transaction, for tests.
    """
    first: tuple[Card, str] | None = None
    for n in range(_TRIES):
        time.sleep(random.uniform(0, 0.02 * n))  # others may put values back at this moment
        try:
            card = cards.card(record_id)
            value = None if card is None else cards.value_of(record_id)
            if first is not None and (card is None or card.status(page) is None):
                # The journal of the first try was finished, or somebody else was faster.
                return BACK if is_back(store, name, location, *first) else NO_VALUE
            if card is None or value is None:
                return NO_VALUE
            first = first or (card, value)
            done, written = _try(store, cards, card, value, page, name, location, on_step)
        except HeldPublicWrite:
            return HELD_AGAIN
        except (TransactionConflict, LeaseLostError, BackendError, OSError) as exc:
            log.info("privacy: putting a value back is tried again (%s)", type(exc).__name__)
            _finish_what_was_begun(store)
            on_step = None
            continue
        if done != BACK or is_back(store, name, location, card, value, written=written):
            return done
        # Another process saved the page over it at that moment.
        cards.set_statuses(record_id, {page: STATE_OWNER_SAID})
        first = None
    return BUSY


def _finish_what_was_begun(store: StorageFacade) -> None:
    """A lease taken anew replays the journal a failed commit left."""
    try:
        store.lease(TXN_LEASE).release()
    except (BackendError, OSError) as exc:
        log.warning("privacy: an unfinished write waits for the next one (%s)", type(exc).__name__)


def is_back(
    store: StorageFacade,
    name: str,
    location: str,
    card: Card,
    value: str,
    *,
    written: bytes | None = None,
) -> bool:
    """Whether the page *name* has the *value* of *card* and not its pointer, read now. So has
    one that is still as this process has *written* it."""
    if store.pages.meta(name, location=location) is None:
        return False
    data = store.pages.read(name, location=location)
    text = data.decode("utf-8")
    return data == written or (
        (card.rule, card.record_id) not in pointers_in(text)
        and _is_there(text, card, value, anywhere=True)
    )


def _try(
    store: StorageFacade,
    cards: Cards,
    card: Card,
    value: str,
    page: str,
    name: str,
    location: str,
    on_step: StepHook | None,
) -> tuple[str, bytes | None]:
    """One try: what became of it, and the page as it was written."""
    found = store.pages.meta(name, location=location)
    if found is None:
        return NO_POINTER, None
    text = store.pages.read(name, location=location).decode("utf-8")
    new = _restored(text, card, value)
    if new is None and not _is_there(text, card, value):
        return NO_POINTER, None
    txn = store.transaction(on_step=on_step)
    # Also when somebody wrote the value there: the card goes only if the page still has it then.
    data = (text if new is None else new).encode("utf-8")
    step = txn.put(location, Key("pages", name), data, expect=found.version)
    if txn.staged(step) != data:
        return HELD_AGAIN, None  # a sensitivity class would take the value off again
    cards.let_go(txn, card.record_id, page, needs=(step,))
    txn.commit()
    return BACK, data
