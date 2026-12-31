# SPDX-License-Identifier: Apache-2.0
"""Puts a withheld value back where its pointer stands on a page (athenaeum#4001).

The page gets the value and its card is let go in one transaction
(:mod:`athenaeum.storage.txn`): the page first, the card after it and only when the page was
written. A process that is killed in between leaves a journal, and whoever takes the ``txn``
lease next finishes it. When the page has changed by then, page and card stay as they are and
the next run starts anew. So there is one copy in the end and never none.

This module decides nothing. Who calls it has the owner's word that the value may stand on
this page, and the check of every page write (:mod:`athenaeum.storage.hold_net`) asks for
that word again: a value nobody cleared does not get past it.

A card goes only when no other page has a status on it and no page, card or list of questions
in any location has its pointer. What another object than the card holds, such as a contact
record, is never changed.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import backend as _backend
from athenaeum.storage.backend import BackendError, Key, LeaseLostError
from athenaeum.storage.hold_net import READ_ERRORS, HeldPublicWrite
from athenaeum.storage.markers import POINTER_PREFIX, POINTER_RE
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from athenaeum.storage.txn import TXN_LEASE, StepHook, TransactionConflict
from athenaeum.storage.withheld import NUMBER_FIELD, Card, own_field

if TYPE_CHECKING:
    from athenaeum.storage.cards import Cards
    from athenaeum.storage.facade import StorageFacade

__all__ = [
    "BACK",
    "BUSY",
    "HELD_AGAIN",
    "NO_POINTER",
    "NO_VALUE",
    "PointedTo",
    "put_value_back",
]

log = logging.getLogger(__name__)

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
_TRIES = 3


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


def _is_there(text: str, card: Card, value: str) -> bool:
    """Whether *text*, a page without the pointer, has the value: somebody wrote it there.

    Only the whole value counts: ``ann@..`` is not in ``joann@..``, nor in
    a longer one that starts with it.
    """
    if own_field(card.rule_field) is None:
        whole = rf"(?<![\w.+%@-]){re.escape(value)}(?![\w@]|[.-]\w)"
        return bool(value.strip()) and re.search(whole, text) is not None
    return value in _leaves(parse_frontmatter(text)[0])


class PointedTo:
    """Which objects of any location have the pointer to a card.

    Reads everything once and keeps that for the values of one answer, because a store has
    many pages. A process that withholds a value again meanwhile says so on its card first, and
    a card that names another page does not go (:meth:`~.cards.Cards.let_go`). A list of
    answered questions does not count, because no text goes from it to a page.
    """

    _POINTER = re.compile(rb"\[%s:([^:\]\s]+):([^:\]\s]+)" % POINTER_PREFIX.encode())

    def __init__(self, store: StorageFacade) -> None:
        self._store = store
        self._found: dict[tuple[str, str], set[tuple[str, str]]] | None = None

    def forget(self) -> None:
        """Read everything again the next time."""
        self._found = None

    def off(self, card: Card, name: str, location: str) -> None:
        """The page *name* has not the pointer to *card* any more."""
        if self._found is not None:
            self._found.get((card.rule, card.record_id), set()).discard((location, name))

    def others(self, card: Card, *, but: set[tuple[str, str]]) -> bool:
        """Whether an object not in *but* has it. Also when that cannot be told: then the
        card stays."""
        try:
            if self._found is None:
                self._found = self._read()
        except READ_ERRORS as exc:
            log.warning(
                "privacy: a record is kept; a page cannot be read (%s)", type(exc).__name__
            )
            return True
        return bool(self._found.get((card.rule, card.record_id), set()) - but)

    def _read(self) -> dict[tuple[str, str], set[tuple[str, str]]]:
        found: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for location, at in self._store._locations.items():
            for namespace in ("pages", "queue") if location == DEFAULT_ADAPTER_NAME else ("pages",):
                if at.layout is not None and namespace not in at.layout:
                    continue
                for meta in _backend.list_all(at.backend, namespace, ""):
                    name = meta.key.name
                    if name.endswith("_archive.md"):
                        continue
                    for pointer in self._POINTER.findall(at.backend.read(meta.key)):
                        rule, record_id = (part.decode("utf-8", "replace") for part in pointer)
                        found.setdefault((rule, record_id), set()).add((location, name))
        return found


def put_value_back(
    store: StorageFacade,
    cards: Cards,
    record_id: str,
    *,
    page: str,
    name: str,
    location: str,
    others: PointedTo | None = None,
    on_step: StepHook | None = None,
) -> str:
    """Put the value of the card *record_id* back on *page*, the page *name* of *location*.

    When somebody has written the value on the page in the pointer's place already, only the
    card is let go. *others* is kept by the caller for the values of one answer. *on_step* is
    that of a transaction, for tests.
    """
    others = others or PointedTo(store)
    first: tuple[Card, str] | None = None
    for _ in range(_TRIES):
        try:
            card = cards.card(record_id)
            value = None if card is None else cards.value_of(record_id)
            if first is not None and (card is None or card.status(page) is None):
                # The journal of the first try was finished, or somebody else was faster.
                return BACK if _has(store, name, location, *first) else NO_VALUE
            if card is None or value is None:
                return NO_VALUE
            first = first or (card, value)
            done = _try(store, cards, card, value, page, name, location, others, on_step)
        except HeldPublicWrite:
            return HELD_AGAIN
        except (TransactionConflict, LeaseLostError, BackendError, OSError) as exc:
            log.info("privacy: putting a value back is tried again (%s)", type(exc).__name__)
            _finish_what_was_begun(store)
            others.forget()
            on_step = None
            continue
        return done
    return BUSY


def _finish_what_was_begun(store: StorageFacade) -> None:
    """A lease taken anew replays the journal a failed commit left."""
    try:
        store.lease(TXN_LEASE).release()
    except (BackendError, OSError) as exc:
        log.warning("privacy: an unfinished write waits for the next one (%s)", type(exc).__name__)


def _has(store: StorageFacade, name: str, location: str, card: Card, value: str) -> bool:
    """Whether the page *name* has the *value* of *card*, read now."""
    if store.pages.meta(name, location=location) is None:
        return False
    text = store.pages.read(name, location=location).decode("utf-8")
    return _is_there(text, card, value)


def _try(
    store: StorageFacade,
    cards: Cards,
    card: Card,
    value: str,
    page: str,
    name: str,
    location: str,
    others: PointedTo,
    on_step: StepHook | None,
) -> str:
    found = store.pages.meta(name, location=location)
    if found is None:
        return NO_POINTER
    text = store.pages.read(name, location=location).decode("utf-8")
    new = _restored(text, card, value)
    if new is None and not _is_there(text, card, value):
        return NO_POINTER
    with_others = set(card.statuses) - {page}
    own = (cards.location, cards.name_of(card.record_id))
    txn = store.transaction(on_step=on_step)
    # Also when somebody wrote the value there: the card goes only if the page still has it then.
    data = (text if new is None else new).encode("utf-8")
    step = txn.put(location, Key("pages", name), data, expect=found.version)
    if txn.staged(step) != data:
        return HELD_AGAIN  # a sensitivity class would take the value off again
    keep = bool(with_others) or others.others(card, but={(location, name), own})
    cards.let_go(txn, card.record_id, page, keep=keep, needs=(step,))
    txn.commit()
    if POINTER_RE.search(value):  # it came to the page with the value
        others.forget()
    else:
        others.off(card, name, location)
    return BACK
