# SPDX-License-Identifier: Apache-2.0
"""Generic placement entry points: ask the table where a thing goes, then write there.

Plan athenaeum#3526.

A writer that stores a value does not decide where it goes. It asks one of the three
questions below, gets a :class:`Destination` the store issued (or ``None``: the value
stays on its page), and hands that destination to one of the four write helpers. The
answer comes from the placement table of :mod:`athenaeum.storage.placement`, which
compiles every setting that places information; nothing here knows what kind of
information it is placing.

* :func:`field_destination`: one field of the entity with a given uid. The uid is
  resolved to its page type (a uid with no page has none), then the resolution order
  of the table applies: the rule for the field of that page type, the rule for the
  field on every page type, the rule for the whole page type, otherwise ``None``.
* :func:`record_destination`: where a whole record of a page type (or of a class that
  a mapping names) is kept.
* :func:`value_class_destination`: where values of one class found in text are kept,
  or ``None`` when no setting places that class.

Readers ask :func:`records_root_for_read`, which answers as :func:`record_destination`
does but issues nothing a write helper would accept.

Each question reads the one table, so two settings that place the same information in
different places are refused here as they are everywhere else
(:class:`~athenaeum.storage.placement.PlacementConflictError`); a rule that stores the
information nowhere (``to: []``) raises :class:`DiscardedPlacement`, because there is
no place to hand back.

A :class:`Destination` can only be made by this module (its constructor refuses any
other caller), so a writer holding one holds a place the storage layer chose.

:func:`remove_record_entry` is the one cleanup that may touch more than one location: it
removes a stale entry from a record, and the store, not the caller, decides where to look.

The write helpers go through the directory view of the destination's root:
:func:`put_record` and :func:`remove_record` write and remove a page,
:func:`move_record` renames a file, :func:`append_ledger` appends one durable line.
"""

from __future__ import annotations

import hashlib
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum.config_core import StorageConfigError
from athenaeum.privacy_rules import PageRule
from athenaeum.request_context import internal_listing
from athenaeum.storage.facade import StorageFacade, as_store
from athenaeum.storage.local import cache_root, probe
from athenaeum.storage.routing import (
    ReadOnlySurfaceError,
    available_adapters,
    page_rule_for,
    placement_for,
    resolve_adapter_for_class,
    rule_target_names,
    vault_for_path,
    whole_page_folders,
    whole_page_write_root,
)
from athenaeum.storage.undo import page_uid
from athenaeum.storage.wiki_dir import dir_view

__all__ = [
    "Destination",
    "PrivatePageExists",
    "WholePagePlace",
    "DiscardedPlacement",
    "append_ledger",
    "field_destination",
    "is_issued",
    "location_destination",
    "location_root",
    "move_record",
    "place_of_new_page",
    "private_page_matches",
    "private_page_with",
    "put_record",
    "record_destination",
    "records_root_for_read",
    "remove_record",
    "remove_record_entry",
    "require_whole_page_place",
    "store_cache_dir",
    "store_config",
    "store_key",
    "value_class_destination",
    "vault_of_page",
    "whole_page_destination",
]

#: What only this module holds: the constructor of :class:`Destination` refuses without it.
_ISSUER = object()


class DiscardedPlacement(StorageConfigError):
    """A rule stores what was asked about nowhere (``to: []``), so there is no destination."""

    def __init__(self, rule: str | None, subject: str) -> None:
        self.rule = rule
        super().__init__(
            f"{rule or 'a storage rule'} stores {subject} nowhere (to: []); "
            "there is no destination to write it to"
        )


class Destination:
    """A place the storage layer chose: a location name and the directory that holds it.

    Issued by :func:`field_destination`, :func:`record_destination` and
    :func:`value_class_destination` only, and unforgeable: the constructor refuses any
    other caller, the instance is immutable, ``dataclasses.replace``, ``copy`` and
    pickling fail, and :func:`is_issued` (which every write checks) knows only the
    instances this module made, so one built another way (``object.__new__``) is refused.
    """

    __slots__ = ("location", "root", "__weakref__")

    location: str
    root: Path

    def __init__(self, location: str, root: Path, _issuer: object = None) -> None:
        if _issuer is not _ISSUER:
            raise TypeError(
                "a Destination is issued by athenaeum.storage.place "
                "(field_destination, record_destination, value_class_destination)"
            )
        object.__setattr__(self, "location", location)
        object.__setattr__(self, "root", root)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a Destination is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Destination is immutable")

    def __copy__(self) -> Destination:
        raise TypeError("a Destination cannot be copied; ask the store for another")

    def __deepcopy__(self, memo: object) -> Destination:
        raise TypeError("a Destination cannot be copied; ask the store for another")

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("a Destination cannot be pickled; ask the store for another")

    def __repr__(self) -> str:
        return f"Destination(location={self.location!r}, root={self.root!r})"


#: Every destination this module issued, by identity (a forged one is not here).
_ISSUED: weakref.WeakValueDictionary[int, Destination] = weakref.WeakValueDictionary()


def is_issued(dest: object) -> bool:
    """Whether *dest* is a :class:`Destination` that :func:`field_destination` and the
    other questions of this module issued."""
    return isinstance(dest, Destination) and _ISSUED.get(id(dest)) is dest


def _issue(location: str, root: Path) -> Destination:
    dest = Destination(location, Path(root), _ISSUER)
    _ISSUED[id(dest)] = dest
    return dest


def _knowledge_path(store: StorageFacade | None) -> Path:
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    return as_store(store).directory()


def _adapter_root(location: str, config: dict[str, Any] | None, knowledge_path: Path) -> Path:
    adapters = available_adapters(config)
    adapter = adapters.get(location)
    if adapter is None:
        raise StorageConfigError(
            f"unknown storage location {location!r}; known locations: {sorted(adapters)}"
        )
    return adapter.resolve_root(knowledge_path)


def record_destination(
    store: StorageFacade | None, config: dict[str, Any] | None, *, page_type: str
) -> Destination:
    """Where a whole record of *page_type* is kept.

    *page_type* is a page type, or a class that ``storage.mapping`` names. With no
    setting for it the default location answers, as :func:`resolve_adapter_for_class`
    does.

    Raises:
        PlacementConflictError: two settings place the same thing apart.
        StorageConfigError: a setting names an unknown location.
    """
    knowledge_path = _knowledge_path(store)
    adapter = resolve_adapter_for_class(page_type, config)
    return _issue(adapter.name, adapter.resolve_root(knowledge_path))


def location_destination(
    store: StorageFacade | None, config: dict[str, Any] | None, *, location: str
) -> Destination:
    """The destination of the location called *location*, which an answer or an operator named.

    For a caller that was told a location name by a placement answer
    (:func:`athenaeum.pii.record_placement`) or by an operator's own command argument, and
    must open that location's directory. The store resolves the name to the directory and
    issues the :class:`Destination`; the caller never builds the path. It does not decide
    anything: it asks no rule, so it answers for any configured location, and a caller that
    wants the place a rule gives a field or a record asks :func:`field_destination` or
    :func:`record_destination`.

    Raises:
        StorageConfigError: *location* is not a configured location.
    """
    return _issue(location, _adapter_root(location, config, _knowledge_path(store)))


def location_root(
    knowledge_root: Path, config: dict[str, Any] | None, *, location: str
) -> Path:
    """The directory of the location called *location*, for a caller that has no store yet.

    The arrival check runs while a store is being opened (athenaeum#3919). Anything that
    has a store asks :func:`location_destination`.

    Raises:
        StorageConfigError: *location* is not a configured location.
    """
    return _adapter_root(location, config, knowledge_root)


def require_whole_page_place(
    store: StorageFacade | None, config: dict[str, Any] | None, *, location: str
) -> None:
    """Refuse when no whole page may be written to *location* now (athenaeum#4486).

    Raises as :func:`athenaeum.storage.whole_page_write_root` does.
    """
    whole_page_write_root(location, config, _knowledge_path(store))


def whole_page_destination(
    store: StorageFacade | None, config: dict[str, Any] | None, rule: PageRule | None
) -> tuple[Path | None, tuple[Path, ...]]:
    """``(folder a new page goes to, every folder of whole private pages)`` (athenaeum#4486).

    The first is that of the page *rule* that selects the page, ``None`` without one. It
    raises as :func:`athenaeum.storage.whole_page_write_root` does.
    """
    home = _knowledge_path(store)
    root = None if rule is None else whole_page_write_root(rule.store, config, home)
    return root, tuple(folder for _name, folder in whole_page_folders(config, home))


class PrivatePageExists(ReadOnlySurfaceError):
    """The page a text is for is in a private store, so no public page may be started.

    A :class:`ReadOnlySurfaceError`, which every writer answers by keeping what it has.
    """


class WholePagePlace(NamedTuple):
    """Where a privacy rule sends a new page: the location's name and the folder in it."""

    location: str
    root: Path


#: Folder of whole private pages -> file name -> (its stamp, its uid), for each open store.
_PRIVATE_UIDS: weakref.WeakKeyDictionary[Any, dict[Path, dict[str, tuple[Any, str]]]] = (
    weakref.WeakKeyDictionary()
)


def private_page_with(
    store: StorageFacade, config: dict[str, Any] | None, uid: str
) -> Path | None:
    """The page with *uid* that a privacy rule sent whole to a private store, or ``None``.

    Asked for a yes or no, as the store: nothing of the page may leave the caller. Only
    files that changed since the last question are read.
    """
    if not uid:
        return None
    known = _PRIVATE_UIDS.setdefault(as_store(store), {})
    for _name, folder in whole_page_folders(config, _knowledge_path(store)):
        with internal_listing():
            pages = dir_view(folder).pages
            stamps: Mapping[str, Any] | None = pages.stamps()
            if stamps is None:  # a link among them, or no folder on disk
                stamps = {meta.key.name: meta.version for meta in pages.list(hidden=True)}
            before = known.get(folder, {})
            now = {
                name: before[name]
                if name in before and before[name][0] == stamp
                else (stamp, page_uid(pages.read(name)))
                for name, stamp in stamps.items()
            }
        known[folder] = now
        for name, (_stamp, found) in now.items():
            if found == uid:
                return folder / name
    return None


def private_page_matches(
    store: StorageFacade, config: dict[str, Any] | None, matches: Callable[[bytes], bool]
) -> bool:
    """Whether *matches* says yes to the bytes of a page a privacy rule sent whole to a
    private store. Reads them all as the store; only the answer leaves."""
    for _name, folder in whole_page_folders(config, _knowledge_path(store)):
        with internal_listing():
            pages = dir_view(folder).pages
            if any(matches(pages.read(m.key.name) or b"") for m in pages.list(hidden=True)):
                return True
    return False


def place_of_new_page(
    store: StorageFacade, config: dict[str, Any] | None, meta: Mapping[str, Any]
) -> WholePagePlace | None:
    """Where the page with the frontmatter *meta* starts when a privacy rule has a say
    (athenaeum#4486); ``None`` when none has. The one question before a page that is not
    there yet is written to the wiki.

    Raises :class:`PrivatePageExists` when its uid is that of a page in a private store,
    whatever label *meta* has, and as :func:`athenaeum.storage.whole_page_write_root` when
    the place a rule names cannot take it. The writer then keeps its source.
    """
    uid = str(meta.get("uid") or "").strip()
    if not uid:
        return None  # nothing could read such a page in a private store, so none is moved
    rule = page_rule_for(meta, config)
    root, folders = whole_page_destination(store, config, rule)
    if not folders:
        return None
    if private_page_with(store, config, uid) is not None:
        raise PrivatePageExists("the page is in a private store, so no public page is started")
    return None if rule is None or root is None else WholePagePlace(rule.store, root)


def store_config(store: StorageFacade) -> dict[str, Any] | None:
    """The configuration *store* was opened with."""
    return store._config


def store_cache_dir(store: StorageFacade) -> Path:
    """The machine folder *store* files its undo copies in."""
    return cache_root(store._cache_dir)


def store_key(store: StorageFacade | None) -> str:
    """A name for the knowledge folder of *store*, for a machine-local record about it."""
    home = probe(_knowledge_path(store)).resolved
    return hashlib.sha256(str(home).encode("utf-8")).hexdigest()[:32]


def records_root_for_read(
    store: StorageFacade | None, config: dict[str, Any] | None, *, surface_class: str
) -> Path:
    """The directory a reader opens to find the records of *surface_class* (athenaeum#3526).

    The read twin of :func:`record_destination`: the same answer, from the same table,
    but a plain directory rather than an issued :class:`Destination`, so it cannot be
    handed to a write helper. A reader locates the records through this and never builds
    the location itself. *surface_class* is a ``storage.mapping`` key (``"pii"``), not a
    page type; with no setting for it the default location answers, as for a write.

    Raises:
        PlacementConflictError: two settings place the same thing apart.
        StorageConfigError: a setting names an unknown location.
    """
    return record_destination(store, config, page_type=surface_class).root


def vault_of_page(
    store: StorageFacade | None, config: dict[str, Any] | None, page: Path
) -> str | None:
    """The vault the whole page file *page* is under, ``None`` when no vault route holds it.

    Fails closed as :func:`athenaeum.storage.vault_for_path` does: a path the kernel
    cannot resolve is reported as under the first vault, never as under none.
    """
    return vault_for_path(page, config, _knowledge_path(store))


def field_destination(
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    *,
    uid: str,
    field: str,
    page_type: str | None = None,
    entity_page_type: Callable[[StorageFacade, dict[str, Any] | None, str], str | None],
) -> Destination | None:
    """Where *field* of the entity *uid* goes; ``None`` when it stays on the page.

    The page type of *uid* decides which rules apply; a uid with no page matches only a
    rule for the field on every page type. See the module docstring for the order.

    *page_type* is the page type of the entity the caller writes for. It is used only
    when *uid* has no page yet; the uid's own page wins when one exists.

    *entity_page_type* answers the page type of a uid's own page; pass
    :func:`athenaeum.pii.entity_page_type`. It resolves a uid through the entity
    index, which is above this package, so the caller hands it in.

    Raises:
        DiscardedPlacement: a rule stores the field nowhere.
        PlacementConflictError: two settings place the same thing apart.
    """
    resolved_type = _page_type_of(store, config, uid, entity_page_type) or page_type
    placed = placement_for(config, page_type=resolved_type, field=field)
    if placed.stays_on_page:
        return None
    if placed.location is None:
        raise DiscardedPlacement(placed.rule, f"field {field!r}")
    return _issue(placed.location, _adapter_root(placed.location, config, _knowledge_path(store)))


def value_class_destination(
    store: StorageFacade | None, config: dict[str, Any] | None, *, value_class: str
) -> Destination | None:
    """Where values of *value_class* found in text are kept; ``None`` when nothing places it.

    The root is the directory under the location that holds that class's records, the
    one value routing writes to. Fails closed on a location that takes part in the corpus.

    Raises:
        DiscardedPlacement: a rule stores the class nowhere.
        SensitivityRoutingError: the location participates in the corpus.
    """
    placed = placement_for(config, value_class=value_class)
    if placed.stays_on_page:
        return None
    if placed.location is None:
        raise DiscardedPlacement(placed.rule, f"value class {value_class!r}")
    from athenaeum.storage.value_routing import vault_root_for_class

    root = vault_root_for_class(value_class, config, _knowledge_path(store))
    return _issue(placed.location, root)


def _page_type_of(
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    uid: str,
    entity_page_type: Callable[[StorageFacade, dict[str, Any] | None, str], str | None],
) -> str | None:
    """The ``type:`` of *uid*'s page, ``None`` when there is no page (or no type)."""
    if store is None:
        raise TypeError("a store is required to read a page type (athenaeum#3919)")
    facade = as_store(store)
    return entity_page_type(facade, config, uid) or None


def remove_record_entry(
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    *,
    uid: str,
    field: str,
    section: str,
    key: str,
    record_placement: Callable[..., Any],
    delete_record_section: Callable[..., bool],
) -> bool:
    """Remove the entry *key* of *section* from *uid*'s record, wherever the store keeps it.

    One store call for a cleanup the caller cannot place (athenaeum#3526, athenaeum#3919).
    The entry was written to the location the route for *field* named at the time. When a
    route still names a location for the field, the entry is removed there. When no route
    names one any more (the rules moved since the entry was written), the entry may sit in
    any location a rule names, so it is removed from each such location that exists.

    Idempotent: a location with no such record or entry is left as it is. Returns
    ``True`` when any location changed. A location whose root is not reachable raises
    :class:`athenaeum.storage.StorageTargetError` naming it.

    The record format and the placement answer belong to the module that writes the
    records, which is above this package: pass :func:`athenaeum.pii.record_placement`
    and :func:`athenaeum.pii.delete_record_section`.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    facade = as_store(store)
    knowledge_path = facade.directory()
    placed = record_placement(
        facade, config, uid, field=field, reader=facade.content_reader()
    )
    if placed.kind == "vault":
        names: list[str] = list(placed.targets)
    else:
        names = [
            name
            for name in sorted(rule_target_names(config))
            if probe(_adapter_root(name, config, knowledge_path)).is_dir
        ]
    changed = False
    for name in names:
        changed |= delete_record_section(
            facade, config, uid, section, key, targets=(name,)
        )
    return changed


def put_record(dest: Destination, name: str, text: str) -> None:
    """Write the page *name* in *dest* (replacing it atomically; the directory is created)."""
    dir_view(_root(dest)).pages.put(name, text.encode("utf-8"))


def move_record(dest: Destination, src: str, dst: str) -> None:
    """Rename the file *src* to *dst* inside *dest* (a move: mode and bytes carry over)."""
    dir_view(_root(dest)).files.move(src, dst)


def remove_record(dest: Destination, name: str) -> bool:
    """Remove the page *name* from *dest*; ``False`` when there was none."""
    return dir_view(_root(dest)).pages.delete(name)


def append_ledger(dest: Destination, relpath: str, line: str) -> None:
    """Append one durable line to the file *relpath* under *dest*."""
    dir_view(_root(dest)).files.append(relpath, line.encode("utf-8"), whole_lines=True)


def _root(dest: Destination) -> Path:
    if not is_issued(dest):
        raise TypeError("a placement write takes a Destination issued by athenaeum.storage.place")
    return dest.root
