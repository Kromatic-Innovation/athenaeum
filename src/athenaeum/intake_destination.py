# SPDX-License-Identifier: Apache-2.0
"""Where the compile write path writes a new page: the decision's store (athenaeum#2999).

``docs/design/federation-intake-routing.md`` sections 4.1 and 4.4, slice S3a of
athenaeum#2625. The compile write path used to derive a page's destination from
its type alone (:func:`athenaeum.storage.page_write_root_for_class`). It now asks
:func:`athenaeum.intake_decision.decide` for the store and writes under that
store's root. ``storage.mapping`` is the default destination, fed to ``decide``
as its ``mapping`` input, so with no decision naming anything else every page
lands where it landed before: no routing change.

Both pipeline transports (:mod:`athenaeum.batch` and :mod:`athenaeum.librarian`)
call :func:`destination_for_entity` at the one place they resolve a write root,
so they cannot diverge.

Fail closed: a decision (other than the mapping default, which keeps today's
refusal and retained raw) that names a store this install does not hold, or
cannot write (read-only, declared refusal, not indexed), writes to the personal
store instead and says so in :attr:`Destination.fallback`. It never writes into
a read-only surface.

Layering: L3. Imports :mod:`athenaeum.storage` (L1) and
:mod:`athenaeum.intake_decision` (L2) and :mod:`athenaeum.relevance_policy` (L2).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.intake_decision import (
    PERSONAL,
    REASON_MAPPING,
    Description,
    IntakeDecision,
    StoreInfo,
    decide,
)
from athenaeum.models import ContentReader, parse_frontmatter
from athenaeum.relevance_policy import RelevancePolicy
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    PageLocator,
    PrivateStoreAway,
    ReadOnlySurfaceError,
    StorageConfigError,
    SurfaceNotIndexedError,
    available_adapters,
    local,
    location_destination,
    name_key,
    page_rule_for,
    page_write_root_for_store,
    private_names_away,
    resolve_adapter_for_class,
    store_opaque_filenames,
    vault_route_for_page_type,
    whole_page_destination,
)

if TYPE_CHECKING:
    from athenaeum.models import WikiEntity
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

_WRITE = frozenset({"read", "compile"})


#: A policy with no rules: S3a routes on ``storage.mapping`` alone. ``route``
#: rows taking effect is slice S3b, so the write path decides with the empty
#: policy rather than the capture policy.
_MAPPING_ONLY_POLICY = RelevancePolicy()


@dataclass(frozen=True)
class Destination:
    """The root a page is written under, and why it is not the decision's store."""

    root: Path
    store: str
    #: ``None`` when the decision's store was used; else why personal was used.
    fallback: str | None = None
    #: The store opted in to uid-only file names for NEW pages (athenaeum#3077).
    opaque_filenames: bool = False
    #: The vault name when the page is a whole page of a type a ``storage.routes``
    #: rule sends to a vault (athenaeum#3174): outside the main index and name
    #: lookup, so callers scope lookups to it and keep it out of the main index.
    vault: str | None = None
    #: Every folder that holds only pages a privacy rule sent to a private store
    #: (athenaeum#4486): a name held in one is held, wherever this page would go.
    whole_pages: tuple[Path, ...] = ()


def _store_word(adapter_name: str) -> str:
    return PERSONAL if adapter_name == DEFAULT_ADAPTER_NAME else adapter_name


def decide_destination(
    entity_type: str | None,
    tags: tuple[str, ...] = (),
    config: dict[str, Any] | None = None,
) -> IntakeDecision:
    """The decision for a kept fact, with ``storage.mapping`` as the default store.

    Raises :class:`StorageConfigError` when the mapping names an unknown
    adapter, exactly as the type-derived route did.
    """
    if "personal" in available_adapters(config):
        raise StorageConfigError(
            "storage.adapters.personal collides with the reserved store word "
            "'personal' (the default wiki surface) -- pick a different adapter name"
        )
    mapping: Mapping[str, str] = {}
    if entity_type:
        mapping = {entity_type: _store_word(resolve_adapter_for_class(entity_type, config).name)}
    stores = {_store_word(n): StoreInfo(rights=_WRITE) for n in available_adapters(config)}
    return decide(
        Description(type=entity_type or None, tags=tags), _MAPPING_ONLY_POLICY, stores, mapping
    )


def resolve_destination(
    decision: IntakeDecision,
    entity_type: str | None,
    config: dict[str, Any] | None,
    store: StorageFacade,
) -> Destination:
    """The write root for *decision*'s store.

    The mapping default raises the storage guards' errors unchanged (the caller
    retains the raw, as before). A store named any other way that this install
    does not hold or cannot write falls back to personal, reported.
    """
    knowledge_dir = store.directory()
    store_id = decision.store or PERSONAL
    try:
        return Destination(
            page_write_root_for_store(store_id, entity_type, config, knowledge_dir),
            store_id,
            opaque_filenames=store_opaque_filenames(store_id, config),
            vault=store_id if vault_route_for_page_type(entity_type, config) == store_id else None,
        )
    except (ReadOnlySurfaceError, SurfaceNotIndexedError, StorageConfigError) as exc:
        if store_id == PERSONAL or decision.reason == REASON_MAPPING:
            raise
        reason = f"store {store_id!r} not writable here ({exc}); wrote to the personal store"
        log.warning("  Intake destination fail-closed: %s", reason)
        return Destination(
            page_write_root_for_store(PERSONAL, entity_type, config, knowledge_dir),
            PERSONAL,
            reason,
            store_opaque_filenames(PERSONAL, config),
        )


def destination_for_entity(
    entity_type: str | None,
    config: dict[str, Any] | None,
    store: StorageFacade,
    decision: IntakeDecision | None = None,
    tags: tuple[str, ...] = (),
) -> Destination:
    """The compile write path's one call: *decision* when handed, else decided here."""
    if decision is None:
        decision = decide_destination(entity_type, tags, config)
    return resolve_destination(decision, entity_type, config, store)


def destination_for_new_entity(
    entity: WikiEntity,
    config: dict[str, Any] | None,
    store: StorageFacade,
    *,
    entity_type: str | None = None,
    decision: IntakeDecision | None = None,
) -> Destination:
    """Resolve *entity*'s destination AND apply its file-name policy to it.

    The one call every write path that creates a NEW page uses
    (athenaeum#3126): the store's ``opaque_filenames`` choice is set on
    ``entity.opaque_filename`` here, where the destination is resolved, so a
    caller cannot resolve a root and forget the flag. *entity_type* overrides
    ``entity.type`` when the caller routes by a different type. A privacy rule that
    selects the page by its label or type decides before anything else. Raises what
    :func:`destination_for_entity` raises, before touching *entity*, and
    :class:`PrivateStoreAway` when a page with its name is in a private store that is not
    there now (athenaeum#4486): the note must not start a second, public page.
    """
    kind = entity_type if entity_type is not None else entity.type
    # What the page will say, so that its label is read as an existing page's is.
    rendered, _ = parse_frontmatter(entity.render())
    rule = page_rule_for({**(rendered or {}), "type": kind}, config)
    root, folders = whole_page_destination(store, config, rule)
    if rule is not None and root is not None:
        dest = Destination(
            root,
            rule.store,
            opaque_filenames=store_opaque_filenames(rule.store, config),
            vault=rule.store,
        )
    else:
        dest = destination_for_entity(kind, config, store, decision, tags=tuple(entity.tags))
    entity.opaque_filename = dest.opaque_filenames
    if name_key(entity.name) in private_names_away(store, config):
        raise PrivateStoreAway(
            "a page with the name of a new page is in a private store that is not there"
        )
    return replace(dest, whole_pages=folders) if folders else dest


def store_away_for(
    entities: Iterable[WikiEntity], config: dict[str, Any] | None, store: StorageFacade
) -> PrivateStoreAway | None:
    """Why a note with the new pages *entities* has to wait: one of them needs a private store
    that is not there now or takes no page (athenaeum#4486); ``None`` when none does.

    Asked before anything of the note is written, so a later try adds nothing twice.
    """
    for entity in entities:
        try:
            destination_for_new_entity(entity, config, store)
        except PrivateStoreAway as exc:
            return exc
        except ReadOnlySurfaceError as exc:
            meta, _ = parse_frontmatter(entity.render())
            if page_rule_for(meta, config) is not None:
                return PrivateStoreAway(str(exc))
        except StorageConfigError:
            continue  # answered where the page is written
    return None


def vault_page_exists(dest: Destination, name: str, *, reader: ContentReader) -> bool:
    """Whether *dest*'s vault already holds a page named (or aliased) *name*.

    The lookup for an update to a vault page runs inside the vault only
    (athenaeum#3174): the index is built over the vault's own root, so a name
    that matches a page in the main store or in another vault is not a match,
    and a vault page's name never matches a lookup in the main store. ``False``
    for a destination that is not a vault.

    A page a privacy rule moved to a private store was in the main store before, so its
    name is looked for whatever the destination is (athenaeum#4486): the next note about it
    must not start a second, public page.
    """
    if dest.vault is not None and PageLocator(dest.root, reader=reader).locate_name(name):
        return True
    for folder in dest.whole_pages:
        if PageLocator(folder, reader=reader).locate_name(name) is not None:
            log.info("a page with the name of a new page is in a private store already")
            return True
    return False


def in_the_pages_that_are_read(
    store: StorageFacade,
    config: dict[str, Any] | None,
    folder: Path,
    *,
    location: str | None = None,
) -> bool:
    """Whether *folder* is in the wiki, or in a searchable location that is not sensitive.

    Decided by the settings, so a location whose folder is not there yet counts too.
    """
    home = location_destination(store, config, location=DEFAULT_ADAPTER_NAME).root
    wiki = home
    if location not in (None, DEFAULT_ADAPTER_NAME):
        wiki = location_destination(store, config, location=location).root
    roots = [wiki] + [
        adapter.resolve_root(home.parent)
        for adapter in available_adapters(config).values()
        if adapter.corpus_policy.embedded and not adapter.sensitive
    ]
    resolved = local.probe(folder).resolved
    return any(
        root == resolved or root in resolved.parents
        for root in (local.probe(each).resolved for each in roots)
    )
