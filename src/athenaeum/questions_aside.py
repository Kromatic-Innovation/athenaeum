# SPDX-License-Identifier: Apache-2.0
"""Where a question goes that names a page kept in a private store (athenaeum#4486).

The queues are files of the wiki, and everybody who reads the wiki reads them. A question that
names a private page is kept whole in ``whole-pages/_questions.md`` of the store the page is
in. When somebody has to answer it, the public queue gets one without a name that leads there.

Layering: L4, above :mod:`athenaeum.intake_destination`.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file
from athenaeum.clock import now_iso
from athenaeum.intake_destination import (
    belongs_in_a_private_place,
    destination_for_new_entity,
    private_place_of_page,
)
from athenaeum.models import EscalationItem, parse_frontmatter
from athenaeum.page_labels import PUBLIC_REF_PREFIX
from athenaeum.privacy_rules import page_rules
from athenaeum.storage import (
    ConflictError,
    NotFoundError,
    ReadOnlySurfaceError,
    StorageConfigError,
    available_adapters,
    gave_to_private_page,
    is_sensitive,
    require_whole_page_place,
    types_off_the_index,
    whole_page_name,
)

if TYPE_CHECKING:
    from athenaeum.models import EntityIndex, WikiEntity
    from athenaeum.storage import StorageFacade

__all__ = [
    "SET_ASIDE_NAME",
    "about_pages_to_come",
    "for_the_public_queue",
    "keep_questions",
    "without_names",
]

log = logging.getLogger(__name__)

#: Where questions that name a private page are kept, beside the pages.
SET_ASIDE_NAME = "_questions.md"


def keep_questions(store: StorageFacade, location: str, blocks: Sequence[str]) -> None:
    """Add *blocks* to the questions kept in the private *location*. One that is there already
    is not added again."""
    name = whole_page_name(SET_ASIDE_NAME)
    for attempt in range(3):
        meta = store.pages.meta(name, location=location)
        try:
            old = None if meta is None else store.pages.read(name, location=location)
        except (FileNotFoundError, NotFoundError):
            continue
        text = "# Questions about pages in this folder\n" if old is None else old.decode("utf-8")
        for block in blocks:
            if block not in text:
                text = f"{text.rstrip()}\n\n---\n\n{block}\n"
        try:
            store.pages.put(
                name,
                text.encode("utf-8"),
                expect=None if meta is None else meta.version,
                location=location,
            )
        except ConflictError:
            if attempt == 2:
                raise
            continue
        # Private text: no copy of an older version belongs in the machine's undo folder.
        store.forget_undo(store.pages.ref(name, location=location))
        return
    raise ConflictError(f"{name} in {location!r} is written by somebody else all the time")


def without_names(
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    location: str | None,
    item: EscalationItem,
    *,
    said: str,
    full: str = "",
) -> EscalationItem:
    """*item* as the public queue may have it: *said*, and where the full one is. That one is
    written to the private *location* first, with *full* after its text. When that is not
    possible now, *said* is all there is: no name goes anywhere else instead."""
    key = secrets.token_hex(4)
    where = "Its private store could not be written, so the full question was not kept."
    try:
        if store is not None and location and is_sensitive(location, config):
            adapter = available_adapters(config).get(location)
            if adapter is not None and not adapter.corpus_policy.in_corpus:
                require_whole_page_place(store, config, location=location)
                parts = [
                    f'## [{now_iso()[:10]}] Entity: "{item.entity_name}" (from {item.raw_ref})',
                    f"The public question is {key}.",
                    item.description.strip(),
                    item.conflicting_claims.strip(),
                    full,
                ]
                keep_questions(store, location, ["\n\n".join(part for part in parts if part)])
                where = (
                    f"The full question is in `{whole_page_name(SET_ASIDE_NAME)}` of the private "
                    f"store, under {key}."
                )
    except Exception as exc:  # noqa: BLE001 - the store may go away at any moment
        log.warning(
            "a question about a private page could not be kept in its store (%s)",
            type(exc).__name__,
        )
    # Made anew: an answer to the kind of question it was would be applied to this text.
    return EscalationItem(
        raw_ref=f"{PUBLIC_REF_PREFIX}{key}",
        entity_name="a private page",
        conflict_type="ambiguous",
        description=f"{said} {where}",
    )


def about_pages_to_come(
    items: Sequence[EscalationItem], made: Iterable[WikiEntity]
) -> list[EscalationItem]:
    """*items*, where one about a page of *made* says that the page is not there yet.

    Questions are asked before the pages of their note are written (athenaeum#4562), and a
    page may still be refused or fail after that.
    """
    to_come = {entity.name.casefold() for entity in made}
    out = []
    for item in items:
        if not item.compiled_page and item.entity_name.casefold() in to_come:
            head, gap, rest = item.description.partition("\n\n")
            head = f"{head.rstrip()} When this was asked, the page did not exist yet."
            item = replace(item, description=f"{head}{gap}{rest}")
        out.append(item)
    return out


def for_the_public_queue(
    store: StorageFacade,
    config: dict[str, Any] | None,
    items: Sequence[EscalationItem],
    *,
    note: str,
    made: Iterable[WikiEntity] = (),
    changed: Iterable[str] = (),
    private_names: Collection[str] = (),
    index: EntityIndex | None = None,
    location: str | None = None,
) -> list[EscalationItem]:
    """The questions *items* of the raw note *note*, as they may stand in the public queue.

    A question quotes the note, also when it is about something else. So when the note made a
    page that is kept private, or changed one that goes to a private place (the uids
    *changed*), every question that quotes it goes without its text and heading. *private_names*
    are the private pages the model read in it, made or not. This is the one place for all of
    them, whoever raised the question.
    """
    asked = [item for item in items if item.raw_ref == note]
    if not asked:
        return list(items)
    queue_file.require_to_ask(note)
    places = [_place_of_new(store, config, entity) for entity in made]
    places += [
        private_place_of_page(store, config, uid, index, location=location) for uid in changed
    ]
    if private_names or gave_to_private_page(store, note):  # the second: by an earlier run
        places.append(_only_private_location(config))
    kept_in = [place for place in places if place is not None]
    if not kept_in:
        return list(items)
    where = next(filter(None, kept_in), None)
    return [
        without_names(
            store,
            config,
            where,
            item,
            said="A note raised this question and also gave text to a page that is kept private. "
            "So neither the question nor the note is shown here.",
        )
        if item.raw_ref == note
        else item
        for item in items
    ]


def _place_of_new(
    store: StorageFacade, config: dict[str, Any] | None, entity: WikiEntity
) -> str | None:
    try:
        return destination_for_new_entity(entity, config, store).vault
    except (ReadOnlySurfaceError, StorageConfigError):
        meta, _body = parse_frontmatter(entity.render())
        return "" if belongs_in_a_private_place(store, config, meta or {}) else None


def _only_private_location(config: dict[str, Any] | None) -> str:
    """The location private pages go to, when there is one only; else ``""``."""
    named = {rule.store for rule in page_rules(config).rules}
    named.update(types_off_the_index(config).values())
    return next(iter(named)) if len(named) == 1 else ""
