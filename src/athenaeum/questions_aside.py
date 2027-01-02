# SPDX-License-Identifier: Apache-2.0
"""Where a question goes that names a page kept in a private store (athenaeum#4486).

The queues are files of the wiki, and everybody who reads the wiki reads them. A question that
names a private page is kept whole in ``whole-pages/_questions.md`` of the store the page is
in. When somebody has to answer it, the public queue gets one without a name that leads there:
one for each note, however many questions it raised (athenaeum#4583).

Layering: L4, above :mod:`athenaeum.intake_destination`.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file
from athenaeum.answers import split_question_blocks
from athenaeum.clock import now_iso
from athenaeum.intake_destination import (
    belongs_in_a_private_place,
    destination_for_new_entity,
    private_place_of_page,
    without_public_companies,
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

#: What every public question without a name ends with.
HOW_TO_CLOSE = (
    "An answer to this question changes no page. Make any change by hand, then answer `dismiss` "
    "to close it."
)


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


def _kept(store: StorageFacade, location: str) -> str:
    """The text of the questions kept in the private *location*."""
    name = whole_page_name(SET_ASIDE_NAME)
    if store.pages.meta(name, location=location) is None:
        return ""
    return store.pages.read(name, location=location).decode("utf-8")


def _public_question_of(kept: str, note: str) -> str | None:
    """The id of the last public question that stands for questions of *note* in *kept*."""
    found = re.findall(
        rf"^## \[[^\]\n]*\] Entity: .* \(from {re.escape(note)}\)\n\n"
        r"The public question is ([0-9a-f]{8})\.$",
        kept,
        re.MULTILINE,
    )
    return found[-1] if found else None


def _state_of(store: StorageFacade, queue_at: str | None, key: str) -> str:
    """Whether the public question *key* is ``open``, ``answered``, or not there (``""``)."""
    state = ""
    for name in ("_pending_questions.md", "_pending_questions_archive.md"):
        try:
            text = store.queue.read(name, location=queue_at).decode("utf-8", "replace")
        except (FileNotFoundError, NotFoundError):
            continue
        for block in split_question_blocks(text):
            head, _, rest = block.partition("\n")
            if f"(from {PUBLIC_REF_PREFIX}{key})" in head:
                if name == "_pending_questions.md" and rest.lstrip().startswith("- [ ]"):
                    return "open"
                state = "answered"
    return state


def without_names(
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    location: str | None,
    items: Sequence[EscalationItem],
    *,
    said: str,
    full: str = "",
    queue_at: str | None = None,
    beside: Collection[str] = (),
) -> EscalationItem | None:
    """The one question the public queue may have for *items*, which one note raised: *said*,
    where the full ones are, and how to close it. Those are written to the private *location*
    first, with *full* after their text.

    While an earlier question of the note is open in the queue at *queue_at*, or its source is
    in *beside* (about to be asked), *items* are added to what is kept under its id, and the
    answer is ``None``: nothing more is to be asked. When they cannot be kept now, the public
    question says so, and no name goes anywhere else instead.
    """
    key = secrets.token_hex(4)
    where = "Its private store could not be written, so the full question was not kept."
    try:
        if store is not None and location and is_sensitive(location, config):
            adapter = available_adapters(config).get(location)
            if adapter is not None and not adapter.corpus_policy.in_corpus:
                require_whole_page_place(store, config, location=location)
                kept = _kept(store, location)
                before = _public_question_of(kept, items[0].raw_ref)
                state = "" if before is None else _state_of(store, queue_at, before)
                if before is not None and state != "answered":
                    key = before  # also of a run that stopped before it asked
                blocks = []
                for item in items:
                    parts = [
                        f'Entity: "{item.entity_name}" (from {item.raw_ref})',
                        f"The public question is {key}.",
                        item.description.strip(),
                        item.conflicting_claims.strip(),
                        full,
                    ]
                    block = "\n\n".join(part for part in parts if part)
                    if f"] {block}\n" not in kept:  # kept on another day, maybe
                        blocks.append(f"## [{now_iso()[:10]}] {block}")
                if blocks:
                    keep_questions(store, location, blocks)
                if state == "open" or f"{PUBLIC_REF_PREFIX}{key}" in beside:
                    return None
                where = (
                    f"The full text is in `{whole_page_name(SET_ASIDE_NAME)}` of the private "
                    f"store, under {key}."
                )
    except Exception as exc:  # noqa: BLE001 - the store may go away at any moment
        log.warning(
            "a question about a private page could not be kept in its store (%s)",
            type(exc).__name__,
        )
        key = secrets.token_hex(4)
    # Made anew: an answer to the kind of question it was would be applied to this text.
    return EscalationItem(
        raw_ref=f"{PUBLIC_REF_PREFIX}{key}",
        entity_name="a private page",
        conflict_type="ambiguous",
        description=f"{said} {where} {HOW_TO_CLOSE}",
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
    gave: bool | None = None,
) -> list[EscalationItem]:
    """The questions *items* of the raw note *note*, as they may stand in the public queue.

    A question quotes the note, also when it is about something else. So when the note made a
    page that is kept private, or changed one that goes to a private place (the uids
    *changed*), its questions go without text and heading, as one (:func:`without_names`).
    *private_names* are the private pages the model read in it, made or not, and *gave* is
    whether an earlier run gave its text to one (``None``: as far as is known now). A page made
    under the name of a public company does not count: see :func:`without_public_companies`.
    This is the one place for all of them, whoever raised the question.
    """
    asked = [item for item in items if item.raw_ref == note]
    if not asked:
        return list(items)
    queue_file.require_to_ask(note)
    made = list(made)
    hiding = without_public_companies(
        {entity.name for entity in made}, store, config, index, location=location
    )
    places = [_place_of_new(store, config, entity) for entity in made if entity.name in hiding]
    places += [
        private_place_of_page(store, config, uid, index, location=location) for uid in changed
    ]
    if gave is None:
        gave = gave_to_private_page(store, note)
    if private_names or gave:
        places.append(_only_private_location(config))
    kept_in = [place for place in places if place is not None]
    if not kept_in:
        return list(items)
    where = next(filter(None, kept_in), None)
    rest = [item for item in items if item.raw_ref != note]
    one = without_names(
        store,
        config,
        where,
        asked,
        said="A note raised one or more questions and also gave text to a page that is kept "
        "private. So neither the questions nor the note are shown here.",
        queue_at=location,
        beside={item.raw_ref for item in rest},
    )
    return rest if one is None else [*rest, one]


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
