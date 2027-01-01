# SPDX-License-Identifier: Apache-2.0
"""Which notes and pages may put nothing in a public place, because their page type is kept in
a location outside the index (athenaeum#3174).

The rule: a stricter note never goes onto a looser page. A note that says it is of such a type
is strict as a whole. It is written only when all the model makes of it is new pages of that
type; any other outcome keeps the note. A page bound for a private place that cannot be
written keeps its note as well. Both transports ask here, before they write anything, and
nothing a caller logs or records of an answer holds text of the note.

Layering: L4, beside :mod:`athenaeum.intake_destination`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from athenaeum import queue_file
from athenaeum.correspondent import correspondent_from_raw
from athenaeum.field_constraints import check_entity_fields, load_field_constraints
from athenaeum.intake_destination import destination_for_new_entity
from athenaeum.models import parse_frontmatter
from athenaeum.schemas import validate_wiki_meta
from athenaeum.storage import (
    ReadOnlySurfaceError,
    StorageConfigError,
    StorageFacade,
    declared_location,
    declared_types,
    fold_type,
    label_not_told,
    note_gives_to_private_page,
    note_is_private,
    page_rule_for,
    types_off_the_index,
)
from athenaeum.stuck_ledger import (
    LABEL_NOT_READ,
    MORE_THAN_ITS_PAGE,
    PAGE_STILL_PUBLIC,
    PRIVATE_PAGE_FAILED,
    TYPE_NOT_READ,
)
from athenaeum.wiki_write_guard import resolve_admitted_wiki_types

if TYPE_CHECKING:
    from athenaeum.models import (
        ClassifiedEntity,
        EntityAction,
        EntityIndex,
        EscalationItem,
        RawFile,
        WikiEntity,
    )

__all__ = [
    "PAGE_FAILED",
    "Hold",
    "declared_location",
    "hold_after_model",
    "hold_before_model",
    "hold_for_private_page",
    "hold_for_uid",
    "memory_location",
    "note_is_private",
    "own_page",
    "page_kept_public",
    "private_pages",
]


class Hold(NamedTuple):
    """Why a note is kept: the ``skipped`` label, and a text for the log and the owner."""

    label: str
    reason: str


PAGE_FAILED = Hold(
    PRIVATE_PAGE_FAILED, "a page that goes to a private place could not be made of it"
)


def memory_location(
    content: str, kind: str, config: dict[str, Any] | None, name: str = ""
) -> str | None:
    """As :func:`declared_location`, for a memory file read as one of the kind *kind*."""
    return declared_location(content, config, name) or types_off_the_index(config).get(
        fold_type(kind)
    )


def page_kept_public(
    uid: str | None, index: EntityIndex, config: dict[str, Any] | None
) -> str | None:
    """The location the page *uid* of the wiki belongs in by its type, else ``None``."""
    private = types_off_the_index(config)
    return private.get(fold_type(index.type_of(uid))) if private and uid else None


def _still_public(location: str) -> Hold:
    return Hold(
        PAGE_STILL_PUBLIC,
        f"it is about a page in wiki/ whose type belongs in {location!r}. Move that page "
        "(docs/modules/routing.md, Whole pages in a vault); the note is then tried again",
    )


def hold_for_uid(
    raw: RawFile, index: EntityIndex, config: dict[str, Any] | None, *, uid: str = ""
) -> Hold | None:
    """Why a structured note, one with a ``uid``, is kept when no page was made of it. *uid*
    is that of the page the note means, where it is not the one the note says."""
    location = declared_location(raw.content, config)
    _said, meta, _readable = declared_types(raw.content)
    uid = uid or str(meta.get("uid") or "").strip()
    if not uid:
        return None
    public = page_kept_public(uid, index, config)
    if public is not None:
        return _still_public(public)
    if location is None:
        return None
    if index.get_by_uid(uid) is not None:
        return Hold(MORE_THAN_ITS_PAGE, f"it belongs in {location!r}, and its uid is that of a "
                    "public page of another type")  # fmt: skip
    return Hold(
        "structured-upsert-no-private-page",
        f"its page belongs in {location!r}, and none can be made without a name and a type as "
        "wiki/_schema/types.md writes it",
    )


def own_page(
    raw: RawFile, action: EntityAction | ClassifiedEntity, config: dict[str, Any] | None
) -> bool:
    """Whether *action* makes a new page of the private type the note *raw* gives itself."""
    new = action.kind == "create" if hasattr(action, "kind") else action.is_new
    kind = fold_type(action.entity_type)
    return new and kind in types_off_the_index(config) and kind in declared_types(raw.content)[0]


def hold_before_model(
    raw: RawFile,
    named: Iterable[str],
    index: EntityIndex,
    config: dict[str, Any] | None,
    *,
    apart: bool = False,
) -> Hold | None:
    """Why a note that names the pages *named* of the wiki is kept before a model is asked.

    With *apart* what a note of a private type says beside its own page can be kept privately
    (:mod:`athenaeum.stricter_note`), so that it is no reason to keep the note."""
    if label_not_told(config, raw.content):
        return Hold(
            LABEL_NOT_READ,
            "its frontmatter cannot be read, so the label a privacy rule asks for is not known. "
            "Put a block that YAML reads at the start of the note",
        )
    uids = list(named)
    for uid in uids:
        public = page_kept_public(uid, index, config)
        if public is not None:
            return _still_public(public)
    location = declared_location(raw.content, config) if uids and not apart else None
    return None if location is None else _more(location)


def _more(location: str) -> Hold:
    return Hold(
        MORE_THAN_ITS_PAGE,
        f"it belongs in {location!r}, and it is also about something else, which would become "
        "public. Split it, or write that part as a note of its own",
    )


def _bound_for_private(kind: str, access: str, config: dict[str, Any] | None) -> bool:
    meta = {"uid": "new", "type": kind, "access": access}
    if fold_type(kind) in types_off_the_index(config):
        return True
    return page_rule_for(meta, config) is not None


def private_pages(items: Iterable[Any], config: dict[str, Any] | None) -> set[str]:
    """The names among *items* (classified entities or actions) of new pages that go to a
    private place."""
    return {
        item.name
        for item in items
        if (item.kind == "create" if hasattr(item, "kind") else item.is_new)
        and _bound_for_private(item.entity_type, item.access, config)
    }


def hold_after_model(
    raw: RawFile,
    actions: Sequence[EntityAction],
    escalations: Sequence[EscalationItem],
    private: Collection[str],
    index: EntityIndex,
    config: dict[str, Any] | None,
    *,
    apart: bool = False,
) -> Hold | None:
    """Why a note is kept, given what the model made of it: *actions*, the questions
    *escalations* about it, and the names *private* of pages that go to a private place.
    *apart* is as for :func:`hold_before_model`."""
    for action in actions:
        public = None if action.kind == "create" else page_kept_public(
            action.existing_uid, index, config
        )  # fmt: skip
        if public is not None:
            return _still_public(public)
    asked = {item.entity_name.strip().casefold() for item in escalations}
    for kind, place in types_off_the_index(config).items() if asked else ():
        if any(name.strip().casefold() in asked for _uid, name, _p in index.pages_of_type(kind)):
            return _still_public(place)
    location = declared_location(raw.content, config)
    if location is not None:
        own = [action for action in actions if own_page(raw, action, config)]
        if not own:
            return Hold(TYPE_NOT_READ, f"it belongs in {location!r} by the type it gives, and "
                        "the model read no new page of that type in it")  # fmt: skip
        if not apart and (len(own) < len(actions) or escalations):
            return _more(location)
    elif any(item.entity_name in private for item in escalations):
        return PAGE_FAILED
    return None


def hold_for_private_page(
    raw: RawFile | None,
    entities: Iterable[WikiEntity],
    escalations: Sequence[EscalationItem],
    private: Collection[str],
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    location: str | None,
    constraints: bool,
    apart: bool = False,
) -> Hold | None:
    """Why a note is kept, asked before the first write of what was made of it.

    A question about a page that goes to a private place, or a check that would refuse that
    page, would put its text in a public file. *constraints* is whether this transport checks
    the declared field constraints. *apart* is as for :func:`hold_before_model`: then only a
    question about the page itself counts.

    Raises:
        QueueUnreadable: there is, or may be, a question to ask and the queue cannot take it.
    """
    strict = not apart and raw is not None and declared_location(raw.content, config) is not None
    if (strict and escalations) or any(item.entity_name in private for item in escalations):
        return PAGE_FAILED
    # Only the transport with *constraints* records the address of a correspondent, and it
    # may ask about it after the pages are written. Whether it will is not known yet.
    if escalations or (constraints and correspondent_from_raw(raw).address):
        queue_file.require_to_ask(None if raw is None else raw.ref)
    gives = bool(private)
    for entity in entities:
        try:
            if destination_for_new_entity(entity, config, store).vault is None:
                continue
            gives = True
        except (ReadOnlySurfaceError, StorageConfigError):
            continue  # answered where the page is written
        rendered = entity.render()
        meta, body = parse_frontmatter(rendered)
        admitted = resolve_admitted_wiki_types(store, location=location)
        try:
            validate_wiki_meta(meta, declared_types=admitted)
        except ValueError:
            return PAGE_FAILED
        if str(meta.get("type") or "").strip() not in admitted or not entity.body.strip():
            return PAGE_FAILED
        rules = load_field_constraints(store, location=location) if constraints else None
        if rules and list(check_entity_fields(meta, rules, body=body, path=entity.filename)):
            return PAGE_FAILED
    if gives and raw is not None:
        note_gives_to_private_page(store, raw.ref)
    return None
