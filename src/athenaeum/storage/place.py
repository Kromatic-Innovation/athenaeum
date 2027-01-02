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

import errno
import hashlib
import json
import logging
import re
import time
import unicodedata
import weakref
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Literal, NamedTuple

import athenaeum
from athenaeum.clock import now_iso, parse_ts
from athenaeum.config_core import StorageConfigError
from athenaeum.models import has_unreadable_frontmatter, note_blocks, parse_frontmatter
from athenaeum.page_labels import held_back
from athenaeum.page_text import member_refs
from athenaeum.privacy_rules import PageRule, page_rules
from athenaeum.request_context import AccessDenied
from athenaeum.storage import local, raw_hold
from athenaeum.storage.attribution_key import AttributionKeyError, stored_attribution_key
from athenaeum.storage.backend import ANY, BackendKeyError
from athenaeum.storage.declared_type import memory_kind, raw_file_types
from athenaeum.storage.facade import StorageFacade, as_store
from athenaeum.storage.local import Area, LocalRefusal, cache_root, probe
from athenaeum.storage.local import area as local_area
from athenaeum.storage.paths import PathRefused, is_within_path, names_within
from athenaeum.storage.presence import MEMORY_AREA as _MEMORY_AREA
from athenaeum.storage.presence import (
    SETTLED_NS,
    LocationAway,
    asking_once,
    folder_name,
    forget_location,
    home_key,
    key_left_behind,
    locations_away,
    missing_or_empty,
    page_stamps,
    remember_locations,
    why_away,
)
from athenaeum.storage.routing import (
    DEFAULT_ADAPTER_NAME,
    FOLDED_TEXT_PREFIX,
    WHOLE_PAGES_DIR,
    PrivateStoreAway,
    ReadOnlySurfaceError,
    available_adapters,
    chosen_private_root,
    configured_routes,
    label_rules,
    location_off_the_index,
    page_rule_for,
    page_write_root_for_class,
    placement_for,
    resolve_adapter_for_class,
    rule_target_names,
    store_opaque_filenames,
    types_off_the_index,
    vault_for_path,
    vault_page_roots,
    vault_route_for_page_type,
    whole_page_folders,
    whole_page_write_root,
)
from athenaeum.storage.screen import (
    needs_processing,
    raw_file_rules,
    rules_configured,
    whole_page_types,
)
from athenaeum.storage.undo import page_uid, undo_copies_below
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view, in_memory
from athenaeum.storage_settings import PRIVATE_RECORD_CLASS

__all__ = [
    "Destination",
    "PrivatePageExists",
    "PrivatePagesUnknown",
    "WholePagePlace",
    "DiscardedPlacement",
    "append_ledger",
    "copies_of_removed_notes",
    "declared_location",
    "field_destination",
    "is_issued",
    "location_destination",
    "location_root",
    "may_mean_page_moved_since",
    "move_record",
    "name_key",
    "note_is_private",
    "location_of_note",
    "place_of_new_page",
    "private_names_away",
    "private_page_called",
    "private_page_matches",
    "private_page_with",
    "private_page_holds",
    "private_pages_in_wiki",
    "private_type_in_wiki",
    "gives_private_type",
    "why_private",
    "left_by_older_versions",
    "gave_to_private_page",
    "note_gives_to_private_page",
    "raw_note_refs",
    "raw_text",
    "whole_page_stores",
    "put_record",
    "record_destination",
    "records_root_for_read",
    "remember_private_pages",
    "forget_private_location",
    "key_is_away",
    "locations_asked_once",
    "private_locations_away",
    "require_no_key_elsewhere",
    "remember_private_locations",
    "require_location",
    "remove_record",
    "remove_record_entry",
    "require_whole_page_place",
    "store_cache_dir",
    "texts_of_raw_note",
    "store_config",
    "store_key",
    "value_class_destination",
    "vault_of_page",
    "whole_page_destination",
]

log = logging.getLogger(__name__)

#: What every uid athenaeum makes itself looks like.
_SAFE_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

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


def in_the_pages_that_are_read(
    store: StorageFacade,
    config: dict[str, Any] | None,
    folder: Path,
    *,
    location: str | None = None,
) -> bool:
    """Whether a page in *folder* may be named on a page of the wiki.

    No, for a folder in a private location, one that is sensitive or not searchable, also
    where that location lies inside the wiki or inside a searchable one. Else it has to be
    in the wiki or in a searchable location. Decided by the settings, so a location whose
    folder is not there yet counts too.
    """
    home = _knowledge_path(store)
    wiki = _adapter_root(location or DEFAULT_ADAPTER_NAME, config, home)
    read: list[Path] = [wiki]
    private: list[Path] = []
    for name, adapter in available_adapters(config).items():
        if name == DEFAULT_ADAPTER_NAME:
            continue
        kept = not adapter.corpus_policy.embedded or adapter.sensitive
        (private if kept else read).append(adapter.resolve_root(home))
    # Containment is by identity (``storage.paths``): a symlink or another spelling of a
    # folder is that folder, and one that is not there yet is matched by its names.
    try:
        inside = names_within(folder, [*read, *private])
        for root, names in zip(private, inside[len(read) :]):
            # A private location around the wiki itself says nothing about its pages.
            if names is not None and names_within(wiki, [root])[0] is None:
                return False
    except PathRefused:
        return False
    return any(names is not None for names in inside[: len(read)])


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


def require_location(
    store: StorageFacade, config: dict[str, Any] | None, *, location: str
) -> None:
    """Raise :class:`PrivateStoreAway` when *location* held something and its folder is
    missing or empty now (athenaeum#4580): nothing is made there beside what is on its disk.

    The store refuses each write there by itself. This is for who has to know before."""
    away = why_away(_knowledge_path(store), config, location, cache_dir=store._cache_dir)
    if away is not None:
        raise PrivateStoreAway(str(away))


def private_locations_away(
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    also: Mapping[str, str] | None = None,
    unused: bool = False,
) -> list[LocationAway]:
    """The private locations that are away. *also*: location -> a sign, seen by the caller
    alone, that it held something. *unused*: those nothing is sent to as well."""
    return locations_away(
        _knowledge_path(store), config, cache_dir=store._cache_dir, also=also, unused=unused
    )


def locations_asked_once(*, remember: bool) -> AbstractContextManager[None]:
    """For a run: look once whether a location ever held anything (athenaeum#4580). With
    *remember* the pages that were opened for it are noted in the cache."""
    return asking_once(remember=remember)


def require_no_key_elsewhere(store: StorageFacade, config: dict[str, Any] | None) -> None:
    """Raise :class:`PrivateStoreAway` when the store's key is in a location chosen for it
    before: a second one must not be made (athenaeum#4580)."""
    left = key_left_behind(_knowledge_path(store), config, cache_dir=store._cache_dir)
    if left is not None:
        raise PrivateStoreAway(str(left))


def remember_private_locations(
    store: StorageFacade, config: dict[str, Any] | None, away: list[LocationAway]
) -> None:
    """For a run: note which private locations hold something, and that those *away* did."""
    remember_locations(_knowledge_path(store), config, cache_dir=store._cache_dir, away=away)
    _remember_routed_pages(store, config)


def forget_private_location(
    store: StorageFacade, config: dict[str, Any] | None, location: str
) -> None:
    """Take *location* for a new one, as its owner says: also the list of its pages goes."""
    memory = _memory(store)
    if "damaged" not in memory and memory["places"].pop(location, None) is not None:
        local_area(_MEMORY_AREA, cache_dir=store._cache_dir).put(
            f"places-{store_key(store)}.json", json.dumps(memory, sort_keys=True).encode("utf-8")
        )
    routed = _routed_lists(store)
    if routed.pop(location, None) is not None:
        _write_routed(store, routed)
    forget_location(_knowledge_path(store), config, location, cache_dir=store._cache_dir)


def key_is_away(store: StorageFacade, config: dict[str, Any] | None) -> bool:
    """Whether the store's key is in a private location that is away."""
    place = chosen_private_root(config, _knowledge_path(store))
    return place is not None and any(
        is_within_path(place, each.root) for each in private_locations_away(store, config)
    )


def require_whole_page_place(
    store: StorageFacade, config: dict[str, Any] | None, *, location: str
) -> None:
    """Refuse when no whole page may be written to *location* now (athenaeum#4486).

    Raises as :func:`athenaeum.storage.whole_page_write_root` does, and
    :class:`PrivateStoreAway` when pages were kept there and their folder is gone: the
    disk is not connected, and whatever is at that path now is another folder.
    """
    require_location(store, config, location=location)
    whole_page_write_root(location, config, _knowledge_path(store))
    if location in _away(store, config):
        raise PrivateStoreAway(
            f"location {location!r} is not there: pages were kept in its folder "
            f"{WHOLE_PAGES_DIR}/, which is gone. If you removed it yourself, make an empty one"
        )


def whole_page_destination(
    store: StorageFacade, config: dict[str, Any] | None, rule: PageRule | None
) -> tuple[Path | None, tuple[Path, ...]]:
    """``(folder a new page goes to, every folder of whole private pages)`` (athenaeum#4486).

    The first is that of the page *rule* that selects the page, ``None`` without one. It
    raises as :func:`require_whole_page_place` does.
    """
    home = _knowledge_path(store)
    root = None
    if rule is not None:
        require_whole_page_place(store, config, location=rule.store)
        root = whole_page_write_root(rule.store, config, home)
    return root, tuple(folder for _name, folder in whole_page_folders(config, home))


class PrivatePageExists(ReadOnlySurfaceError):
    """The page a text is for is in a private store, so no public page may be started.

    A :class:`ReadOnlySurfaceError`, which every writer answers by keeping what it has.
    """


class PrivatePagesUnknown(ReadOnlySurfaceError):
    """The caller may not read every private store, so whether a page is in one is not said.

    The same answer for every page: it must not tell a page that is there from none.
    """


class WholePagePlace(NamedTuple):
    """Where a setting sends a new page whole: the location's name and the folder in it."""

    location: str
    root: Path
    #: The location gives new pages file names without the page's name (athenaeum#3077).
    opaque_filenames: bool = False
    #: ``False`` for another store that is searched: its pages are in the index.
    private: bool = True


class _Kept(NamedTuple):
    """What is known of one file in a folder of whole private pages."""

    stamp: Any
    uid: str
    names: frozenset[str]


#: Folder of whole private pages -> file name -> what is known, for each open store.
_KEPT: weakref.WeakKeyDictionary[Any, dict[Path, dict[str, _Kept]]] = weakref.WeakKeyDictionary()


def name_key(name: str) -> str:
    """How a page's name or uid is remembered: no text of a private page is kept."""
    folded = unicodedata.normalize("NFC", name).strip().casefold()
    return hashlib.sha256(folded.encode("utf-8")).hexdigest()


def _memory(store: StorageFacade) -> dict[str, Any]:
    """``places``: location -> the keys of the uids and names there; ``moved``: uid key -> when.
    ``damaged`` when the list is there and cannot be used: see :func:`_away`."""
    area = local_area(_MEMORY_AREA, cache_dir=store._cache_dir)
    name = f"places-{store_key(store)}.json"
    try:
        if not area.present(name):
            listed = area.locate(name)
            folder, there = probe(listed.parent), probe(listed)
            # Missing only when nothing is there: a list in a shape that cannot be read,
            # such as a folder or a link to nothing, is damaged.
            if not (there.exists or there.is_symlink):
                if folder.is_dir or not (folder.exists or folder.is_symlink):
                    return {"places": {}, "moved": {}}
            raise ValueError("no regular file")
        found = json.loads(area.read(name))
        places = {
            str(location): {"uids": list(kept["uids"]), "names": list(kept["names"])}
            for location, kept in found["places"].items()
        }
        return {"places": places, "moved": dict(found["moved"])}
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,  # also one without read permission
        RecursionError,  # nested without end
        LocalRefusal,
    ):
        log.warning(
            "the list of pages in private stores is damaged. It is made again at the end of a "
            "run in which every such store is there; until then notes that may be about their "
            "pages wait"
        )
        return {"places": {}, "moved": {}, "damaged": True}


def _kept_in(store: StorageFacade, folder: Path) -> dict[str, _Kept]:
    """The pages in *folder*. Only files that changed since the last question are read.

    Read with the rights of the caller, as is everything here: the engine may read every
    location, and a request for someone who may not is refused (``AccessDenied``)."""
    known = _KEPT.setdefault(as_store(store), {})
    before = known.get(folder, {})

    def look(name: str, stamp: Any) -> _Kept:
        if name in before and before[name].stamp == stamp:
            return before[name]
        data = pages.read(name) or b""
        meta, _body = parse_frontmatter(data.decode("utf-8", "replace"))
        aliases = meta.get("aliases") if isinstance(meta, dict) else None
        said = [meta.get("name") if isinstance(meta, dict) else None]
        said.extend(aliases if isinstance(aliases, list) else ())
        return _Kept(stamp, page_uid(data), frozenset(str(each) for each in said if each))

    pages = dir_view(folder).pages
    stamps: Mapping[str, Any] | None = pages.stamps()
    if stamps is None:  # a link among them, or no folder on disk
        stamps = {meta.key.name: meta.version for meta in pages.list(hidden=True)}
    known[folder] = {
        name: look(name, stamp)
        for name, stamp in stamps.items()
        if not name.startswith(FOLDED_TEXT_PREFIX)  # not a page: what one said before its fold
    }
    return known[folder]


def _away(store: StorageFacade, config: dict[str, Any] | None) -> dict[str, dict[str, list[str]]]:
    """The locations with pages of which the folder is gone, and what was in it.

    Raises :class:`PrivateStoreAway` when the list is damaged and a location a rule names
    has no such folder: it may have held any page."""
    home = _knowledge_path(store)
    adapters = available_adapters(config)
    memory = _memory(store)
    if "damaged" in memory:
        for name, folder in whole_page_folders(config, home):
            if not probe(folder).is_dir:
                raise PrivateStoreAway(
                    f"location {name!r} is not there, and the list of its pages is damaged. If "
                    f"it never had pages, make an empty folder {WHOLE_PAGES_DIR}/ in it"
                )
    return {
        name: kept
        for name, kept in memory["places"].items()
        if kept["uids"]
        and name in adapters
        and not probe(adapters[name].resolve_root(home) / WHOLE_PAGES_DIR).is_dir
    }


def remember_private_pages(
    store: StorageFacade, config: dict[str, Any] | None, *, moved: Iterable[str] = ()
) -> None:
    """Note which pages are in the private stores now. *moved* are the uids of those that
    just left the wiki. A location that is not there keeps what was noted before, and a
    damaged list stays as it is until every location is there."""
    try:
        _away(store, config)
    except PrivateStoreAway:
        return
    memory = _memory(store)
    before = json.dumps(memory, sort_keys=True)
    damaged = memory.pop("damaged", False)
    for location, folder in whole_page_folders(config, _knowledge_path(store)):
        if probe(folder).is_dir:
            kept = _kept_in(store, folder).values()
            memory["places"][location] = {
                "uids": sorted({name_key(each.uid) for each in kept if each.uid}),
                "names": sorted({name_key(name) for each in kept for name in each.names}),
            }
    memory["moved"].update({name_key(uid): now_iso() for uid in moved})
    after = json.dumps(memory, sort_keys=True)
    if after != before:
        area = local_area(_MEMORY_AREA, cache_dir=store._cache_dir)
        try:
            area.put(f"places-{store_key(store)}.json", after.encode("utf-8"))
        except (OSError, LocalRefusal):
            if not damaged:  # what just left the wiki would be noted nowhere
                raise
            log.warning(
                "the list of pages in private stores cannot be written. Notes that may be about "
                "their pages wait while a private store is not there"
            )


def private_names_away(store: StorageFacade, config: dict[str, Any] | None) -> frozenset[str]:
    """The :func:`name_key` of each page name in a private store that is not there now."""
    return frozenset(key for kept in _away(store, config).values() for key in kept["names"])


def _routed_page_with(
    store: StorageFacade, config: dict[str, Any] | None, uid: str
) -> Path | None:
    """The page with *uid* that a ``storage.routes`` rule for its type sent to a private
    location (athenaeum#3174). Every writer starts the name of such a file with the uid, so
    only files with that name are read. The uid is compared as it is and is never part of a
    pattern (athenaeum#4590). A contact record beside them is of no such type."""
    for location, root in vault_page_roots(config, _knowledge_path(store)).items():
        files = dir_view(root).files
        try:
            found = files.list(f"{uid}-", recursive=False, pattern="*.md")
            names = [each.key.name for each in found]
            if files.meta(f"{uid}.md") is not None:
                names.append(f"{uid}.md")
        except (BackendKeyError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno != errno.ENAMETOOLONG:
                raise
            return None  # no file can have such a name
        for name in names:
            data = files.read(name) or b""
            meta, _body = parse_frontmatter(data.decode("utf-8", "replace"))
            kind = str(meta.get("type") or "") if isinstance(meta, dict) else ""
            if page_uid(data) == uid and vault_route_for_page_type(kind, config) == location:
                return root / name
    return None


class _Routed(NamedTuple):
    """What is known of the pages a ``storage.routes`` rule keeps in one location."""

    root: str
    types: list[str]  #: the page types that were sent there
    #: Key of each file name -> its stamp, and the key of its uid when it is such a page.
    files: dict[str, tuple[list[int] | None, str]]


def _routed_list(store: StorageFacade) -> tuple[Area, str]:
    area = local_area(_MEMORY_AREA, cache_dir=store._cache_dir)
    return area, f"routed-pages-{store_key(store)}.json"


def _routed_lists(store: StorageFacade) -> dict[str, _Routed]:
    """Location -> its list. Hashes only. One that cannot be read counts as none."""
    try:
        area, name = _routed_list(store)
        said = json.loads(area.read(name)) if area.present(name) else {}
        return {
            str(location): _Routed(
                str(root),
                list(types),
                {str(n): (stamp and list(stamp), str(uid)) for n, (stamp, uid) in files.items()},
            )
            for location, (root, types, files) in said.items()
        }
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, LocalRefusal):
        log.warning("the list of pages sent to a private location by their type is damaged")
        return {}


def _write_routed(store: StorageFacade, lists: dict[str, _Routed]) -> None:
    area, name = _routed_list(store)
    area.put(name, json.dumps(lists).encode("utf-8"))


def _types_sent_to(config: dict[str, Any] | None, location: str) -> list[str]:
    kinds = {route.page_type for route in configured_routes(config) if route.page_type}
    return sorted(k for k in kinds if vault_route_for_page_type(k, config) == location)


def _remember_routed_pages(store: StorageFacade, config: dict[str, Any] | None) -> None:
    """Note the uids of the pages a ``storage.routes`` rule keeps in each private location that
    is there (athenaeum#4580). Contact records can be in the same folder by the thousand, so
    only files that changed since are opened."""
    before = _routed_lists(store)
    after = dict(before)
    for location, root in vault_page_roots(config, _knowledge_path(store)).items():
        types = _types_sent_to(config, location)
        if not types or in_memory(root):
            after.pop(location, None)
            continue
        if missing_or_empty(root):
            continue  # what was there is still known
        known = before.get(location)
        same = known is not None and (known.root, known.types) == (folder_name(root), types)
        old = known.files if known is not None and same else {}
        stamps, settled = page_stamps(root), time.time_ns() - _SETTLED_NS
        files: dict[str, tuple[list[int] | None, str]] = {}
        view = dir_view(root).files
        for found in view.list(recursive=False, pattern="*.md"):
            name = found.key.name
            key, stamp = name_key(name), stamps.get(name)
            if stamp is not None and key in old and old[key][0] == stamp:
                files[key] = old[key]
                continue
            uid = _routed_uid(view.read(name) or b"", config, location)
            kept = stamp if stamp is not None and max(stamp[:2]) < settled else None
            files[key] = (kept, name_key(uid) if uid else "")
        after[location] = _Routed(folder_name(root), types, files)
    if after != before:
        _write_routed(store, after)


def _routed_uid(data: bytes, config: dict[str, Any] | None, location: str) -> str:
    """The uid of the page *data* when its type is sent to *location*, else ``""``."""
    meta, _body = parse_frontmatter(data.decode("utf-8", "replace"))
    kind = str(meta.get("type") or "") if isinstance(meta, dict) else ""
    return page_uid(data) if vault_route_for_page_type(kind, config) == location else ""


def _routed_page_away(
    store: StorageFacade, config: dict[str, Any] | None, uid: str
) -> Path | None:
    """Where the page *uid* is that a ``storage.routes`` rule sent to a private location that
    is away now (athenaeum#4580)."""
    home = _knowledge_path(store)
    roots = {n: r for n, r in vault_page_roots(config, home).items() if missing_or_empty(r)}
    lists = _routed_lists(store) if roots else {}
    for location, root in roots.items():
        said = lists.get(location)
        if said is None or said.root != folder_name(root):
            continue
        if any(key == name_key(uid) for _stamp, key in said.files.values()) and why_away(
            home, config, location, cache_dir=store._cache_dir
        ):
            return root / f"{uid}.md"
    return None


def _require_known_pages(store: StorageFacade, config: dict[str, Any] | None) -> None:
    """Raise :class:`PrivateStoreAway` when a location for whole pages is away and there is no
    list of its pages, as after the cache was cleared: any page may be there."""
    home = _knowledge_path(store)
    roots = {n: r for n, r in vault_page_roots(config, home).items() if missing_or_empty(r)}
    if not roots:
        return
    lists, ruled = _routed_lists(store), _memory(store)["places"]
    sent = {name for name, _folder in whole_page_folders(config, home)}
    for location, root in roots.items():
        said = lists.get(location)
        known = said is not None and said.root == folder_name(root)
        if (known or not _types_sent_to(config, location)) and (
            location in ruled or location not in sent
        ):
            continue
        away = why_away(home, config, location, cache_dir=store._cache_dir)
        if away is not None:
            raise PrivateStoreAway(
                f"{away}. Which pages are there is not known on this computer, so a note with "
                "a uid that no page here has waits"
            )


#: Bytes of a page that are read to see its type.
_PAGE_HEAD = 1 << 13


def why_private(
    config: dict[str, Any] | None, name: str, text: str
) -> Literal["type", "unreadable"] | None:
    """Why the file *name* with *text* counts as one of a type kept outside the index or
    discarded: it gives such a ``"type"``, or has a block that is ``"unreadable"`` and may
    give one. ``None`` when it does not."""
    whole = whole_page_types(config)
    if not whole:
        return None
    said, readable = raw_file_types(name, text)
    if not said.isdisjoint(whole):
        return "type"
    return None if readable else "unreadable"


def gives_private_type(config: dict[str, Any] | None, name: str, text: str) -> bool:
    """Whether the file *name* with *text* gives a type kept outside the index or discarded,
    or has a block that cannot be read and may give one."""
    return why_private(config, name, text) is not None


def raw_text(store: StorageFacade, name: str) -> str:
    """The text of *name* below ``raw/``, ``""`` when there is none that can be read."""
    return _text_or_empty(dir_view(store.directory("raw")).files, name)


def _text_or_empty(files: Any, name: str) -> str:
    try:
        return (files.read(name) or b"").decode("utf-8", "replace")
    except (OSError, ValueError, local.LocalRefusal, BackendKeyError):
        return ""


def left_by_older_versions(
    store: StorageFacade, config: dict[str, Any] | None
) -> tuple[list[str], list[str], list[str]]:
    """What older versions left in ``wiki/`` of notes whose type is kept in a private place:
    ``(files in quarantine, memory pages made of such a file)`` (athenaeum#3174). A memory
    page names its files; one whose file is gone from ``raw/`` is told by that name alone.
    Third, the files in quarantine whose frontmatter cannot be read, whatever else is known."""
    if not whole_page_types(config):
        return [], [], []
    root = dir_view(store.directory()).files
    try:
        aside = [m.key.name for m in root.list("wiki/_quarantine/")]
        pages = [m.key.name for m in root.list("wiki/", recursive=False, pattern="auto-*.md")]
    except (OSError, local.LocalRefusal, BackendKeyError):
        return [], [], []
    texts = {name: _text_or_empty(root, name) for name in aside}
    made = []
    for page in pages:
        sources = member_refs(_text_or_empty(root, page))
        files = (f"raw/auto-memory/{source}" for source in sources)
        if any(why_private(config, f, _text_or_empty(root, f)) == "type" for f in files):
            made.append(page)
    unread = [name for name in aside if note_blocks(texts[name])[1] is not None]
    return [n for n in aside if why_private(config, n, texts[n]) == "type"], made, unread


#: How pages are judged below. Whoever changes ``raw_file_types``, or what it calls, counts it
#: up: the lists other versions wrote then count for nothing. ``__version__``, which is in the
#: list too, is that of the installed package and does not change with the source.
_PLAIN_RULE = 2
_SETTLED_NS = SETTLED_NS


def _plain_list(store: StorageFacade) -> tuple[Area, str]:
    """Where this machine keeps the pages :func:`private_type_in_wiki` found harmless."""
    area = local_area(_MEMORY_AREA, cache_dir=store._cache_dir)
    return area, f"plain-pages-{store_key(store)}.json"


def _read_plain(store: StorageFacade, judged_by: list[Any]) -> dict[str, Any]:
    """Each page found harmless by the rule *judged_by* -> its stamp then. Empty, so that
    every page is read, when the list is missing, damaged or of another rule."""
    try:
        area, name = _plain_list(store)
        said = json.loads(area.read(name)) if area.present(name) else {}
    except (OSError, ValueError, RecursionError, LocalRefusal):
        return {}
    if not isinstance(said, dict) or said.get("judged_by") != judged_by:
        return {}
    pages = said.get("pages")
    return pages if isinstance(pages, dict) else {}


def _forget_plain(store: StorageFacade) -> None:
    """Remove the list: it has names of pages, also of some deleted since."""
    try:
        area, name = _plain_list(store)
        if area.present(name):
            area.delete(name)
    except (OSError, LocalRefusal) as exc:
        log.warning("the list of pages already looked at was not removed: %s", type(exc).__name__)


def _stamps(store: StorageFacade) -> dict[str, list[int]]:
    return page_stamps(store.directory("wiki"))


def private_type_in_wiki(
    store: StorageFacade, config: dict[str, Any] | None, *, remember: bool = False
) -> str | None:
    """The first page in ``wiki/`` of a type kept outside the index (athenaeum#3174). A page
    that cannot be read may be one. Reads the start of each page until it finds one, but not
    of a page that was found harmless before and has the same stamp (athenaeum#4574).

    *remember*: write down what was found harmless, of every page. Not for a command that
    only looks."""
    found = _private_pages(store, config, remember=remember)
    first = None
    for page in found:
        first = first or (page.name if page.why is not None else None)
        # When it writes the list, to the end: the next run need not look at these.
        if first is not None and not remember:
            break
    found.close()
    return first


class PageFound(NamedTuple):
    """A page :func:`private_pages_in_wiki` has something to say about."""

    name: str
    #: As :func:`why_private` says it; ``None`` when the page counts as public.
    why: Literal["type", "unreadable"] | None
    #: Whether its frontmatter is to be corrected.
    broken: bool


def private_pages_in_wiki(
    store: StorageFacade, config: dict[str, Any] | None
) -> list[PageFound]:
    """The pages of a type kept outside the index, those that may be of one because they cannot
    be read, and those whose frontmatter is broken though their type is plain. Empty when no
    setting names such a type: then no page is looked at."""
    return list(_private_pages(store, config))


def _private_pages(
    store: StorageFacade, config: dict[str, Any] | None, *, remember: bool = False
) -> Generator[PageFound]:
    """What :func:`private_pages_in_wiki` gives, one by one."""
    private = types_off_the_index(config)
    if not private:
        if remember:
            _forget_plain(store)
        return
    judged_by = [_PLAIN_RULE, athenaeum.__version__, sorted(private)]
    before = _read_plain(store, judged_by)
    # Taken before any page is read: a page that changes meanwhile has another one next time.
    stamps = _stamps(store)
    settled = time.time_ns() - _SETTLED_NS
    plain = {name: stamp for name, stamp in stamps.items() if before.get(name) == stamp}
    try:
        yield from _look(store, private, stamps, plain)
    finally:
        keep = {n: s for n, s in plain.items() if max(s[0], s[1]) < settled}
        if remember and keep != before:
            _write_plain(store, {"judged_by": judged_by, "pages": keep})


def _write_plain(store: StorageFacade, said: dict[str, Any]) -> None:
    try:
        area, name = _plain_list(store)
        area.put(name, json.dumps(said).encode("utf-8"))
    except (OSError, LocalRefusal) as exc:
        log.warning("the list of pages already looked at was not written: %s", type(exc).__name__)


def _look(
    store: StorageFacade,
    private: Mapping[str, str],
    stamps: dict[str, list[int]],
    plain: dict[str, list[int]],
) -> Iterator[PageFound]:
    """The search of :func:`_private_pages`; *plain* has the pages that
    need no look, and gets those found harmless and whole."""
    pages = dir_view(store.directory("wiki")).files
    for found in pages.list(recursive=False, pattern="*.md"):
        name = found.key.name
        if name.startswith("_") or name in plain:
            continue
        data = pages.read(name, _PAGE_HEAD) or b""
        head = data.decode("utf-8", "replace")
        # It goes on, and what was cut off may say more.
        cut = len(data) == _PAGE_HEAD
        if cut and (has_unreadable_frontmatter(head) or note_blocks(head)[1] is not None):
            head = (pages.read(name) or b"").decode("utf-8", "replace")
        said, readable = raw_file_types(name, head)
        broken = note_blocks(head)[1] is not None
        if not said.isdisjoint(private):
            yield PageFound(name, "type", broken)
        elif not readable:
            yield PageFound(name, "unreadable", broken)
        elif broken:
            yield PageFound(name, None, broken)
        elif name in stamps:
            plain[name] = stamps[name]


def private_page_holds(
    store: StorageFacade, config: dict[str, Any] | None, uid: str, note: str
) -> bool:
    """Whether the private page *uid* says all that the structured note *note* does, in the
    same words: a run that was stopped had written it and not removed the note."""
    try:
        path = private_page_with(store, config, uid)
        data = None if path is None else dir_view(path.parent).files.read(path.name)
    except (OSError, ReadOnlySurfaceError, StorageConfigError, local.LocalRefusal, BackendKeyError):
        return False
    if data is None:
        return False
    meta, body = parse_frontmatter(data.decode("utf-8", "replace"))
    said, text = parse_frontmatter(note)
    if not isinstance(meta, dict) or not isinstance(said, dict):
        return False
    return text.strip() == body.strip() and all(
        meta.get(key) == value for key, value in said.items() if key != "intake_format"
    )


def stored_key_of(store: StorageFacade, config: dict[str, Any] | None) -> bytes | None:
    """:func:`~athenaeum.storage.attribution_key.stored_attribution_key` for *store*: its
    key, ``None`` when none is found. Makes and writes nothing."""
    return stored_attribution_key(_knowledge_path(store), config)


def key_store_is_away(store: StorageFacade, config: dict[str, Any] | None) -> bool:
    """Whether the folder chosen for the key is in a private store that is away, or is gone
    while one is: then no key found, or another one, says nothing about the pages there.
    Also when it cannot be told whether it is in one, as for a folder that cannot be opened."""
    home = _knowledge_path(store)
    place = chosen_private_root(config, home)
    if place is None or not (away := _away(store, config)):
        return False
    adapters = available_adapters(config)
    try:
        # The folder may be there again, made empty by this run.
        return not probe(place).is_dir or any(
            is_within_path(place, adapters[location].resolve_root(home)) for location in away
        )
    except (OSError, PathRefused):
        return True


def private_page_with(
    store: StorageFacade, config: dict[str, Any] | None, uid: str
) -> Path | None:
    """The page with *uid* that a privacy rule, or a ``storage.routes`` rule for its type,
    sent whole to a private store, or ``None``. For one a privacy rule sent to a store that
    is not there now: the folder it was in.

    Asked for a yes or no: nothing of the page may leave the caller.
    """
    if not uid:
        return None
    home = _knowledge_path(store)
    for _name, folder in whole_page_folders(config, home):
        for name, kept in _kept_in(store, folder).items():
            if kept.uid == uid:
                return folder / name
    if (routed := _routed_page_with(store, config, uid)) is not None:
        return routed
    if (gone := _routed_page_away(store, config, uid)) is not None:
        return gone
    for location, there in _away(store, config).items():
        if name_key(uid) in there["uids"]:
            return available_adapters(config)[location].resolve_root(home) / WHOLE_PAGES_DIR
    return None


def whole_page_stores(store: StorageFacade, config: dict[str, Any] | None) -> frozenset[str]:
    """The names of the private stores that hold whole pages, or that a rule sends them to."""
    return frozenset(name for name, _folder in whole_page_folders(config, _knowledge_path(store)))


def may_mean_page_moved_since(
    store: StorageFacade, config: dict[str, Any] | None, when: str, text: str
) -> bool:
    """Whether *text* may be about a page that left the wiki after *when* (an ISO time).

    For work that was sent out while the page was public (athenaeum#4486): it names the
    page, or an address, which a contact record may tie to the page. Says yes when the page's
    store is not there and so cannot be asked, and when the list of such pages is damaged.
    """
    since = parse_ts(when)
    memory = _memory(store)
    if "damaged" in memory and page_rules(config):
        return True
    moved = {
        key
        for key, at in memory["moved"].items()
        if since is None or (parse_ts(at) or since) >= since
    }
    if not moved:
        return False
    if "@" in text or any(moved & set(kept["uids"]) for kept in _away(store, config).values()):
        return True
    folded = unicodedata.normalize("NFC", text).casefold()
    return any(
        unicodedata.normalize("NFC", said).casefold() in folded
        for _name, folder in whole_page_folders(config, _knowledge_path(store))
        for kept in _kept_in(store, folder).values()
        if name_key(kept.uid) in moved
        for said in (kept.uid, *kept.names)
    )


def private_page_matches(
    store: StorageFacade, config: dict[str, Any] | None, matches: Callable[[bytes], bool]
) -> bool:
    """Whether *matches* says yes to the bytes of a page a privacy rule sent whole to a
    private store. Only the answer leaves."""
    for _name, folder in whole_page_folders(config, _knowledge_path(store)):
        pages = dir_view(folder).pages
        if any(matches(pages.read(m.key.name) or b"") for m in pages.list(hidden=True)):
            return True
    return False


def private_page_called(store: StorageFacade, config: dict[str, Any] | None, slug: str) -> bool:
    """Whether a private store has, or may have, a page whose file is called *slug*. It may when
    a location with pages is away, or cannot be looked into.

    Asked for a yes or no: nothing of the page may leave the caller."""
    try:
        folders = whole_page_folders(config, _knowledge_path(store))
        names = [name for _location, folder in folders for name in _kept_in(store, folder)]
        return f"{slug}.md" in names or bool(_away(store, config))
    except (OSError, StorageConfigError, AccessDenied, ReadOnlySurfaceError, LocalRefusal):
        return True


def copies_of_removed_notes(
    store: StorageFacade, *, cache_dir: Path | str | None = None
) -> Iterator[tuple[str, float, bytes]]:
    """``(<source>/<file name>, when (epoch), bytes)`` of each undo copy of a raw note."""
    raw = _knowledge_path(store) / "raw"
    for path, when, data in undo_copies_below(raw, cache_dir=cache_dir):
        (inside,) = names_within(path, [raw])
        if inside is not None and len(inside) > 1:
            yield f"{inside[0]}/{inside[-1]}", when, data


def _made_page_is_private(store: StorageFacade, config: dict[str, Any] | None, uid: str) -> bool:
    """Whether the page made for *uid* while it was flagged is in a private store: its uid is
    another one, which follows from *uid* and the store's key (athenaeum#4490).

    Raises :class:`PrivateStoreAway` when the key cannot be asked and *uid* is none that
    athenaeum makes, so that it may be such a value.
    """
    home = _knowledge_path(store)
    if uid.isdigit() or not (whole_page_folders(config, home) or vault_page_roots(config, home)):
        return False
    secret, known = None, not key_store_is_away(store, config)
    try:
        secret = stored_key_of(store, config) if known else None
    except (AttributionKeyError, AccessDenied):
        known = False
    if not known and _SAFE_UID.fullmatch(uid) is None:
        raise PrivateStoreAway(
            "the store's key cannot be asked, so whether the page is in a private store is not "
            "known"
        )
    return secret is not None and (
        private_page_with(store, config, ValueKey(secret).page_id("uid", uid)) is not None
    )


def place_of_new_page(
    store: StorageFacade, config: dict[str, Any] | None, meta: Mapping[str, Any]
) -> WholePagePlace | None:
    """Where the page with the frontmatter *meta* starts when a privacy rule, or a setting
    that sends its whole type to another location, has a say; ``None`` when none has. The one
    question before a page that is not there yet is written to the wiki. A privacy rule comes
    first.

    Raises :class:`PrivatePageExists` when its uid is that of a page in a private store,
    whatever label *meta* has. Raises :class:`PrivatePagesUnknown` for every page when the
    caller may not read a private store with whole pages, and as
    :func:`athenaeum.storage.whole_page_write_root` when the place a rule names cannot take
    it. The writer then keeps its source.
    """
    uid = str(meta.get("uid") or "").strip()
    kind = str(meta.get("type") or "").strip()
    routed = location_off_the_index(kind, config)
    if not uid and routed is None:
        return None  # nothing could read such a page in a private store, so none is moved
    home = _knowledge_path(store)
    try:  # first: a later refusal names a location
        for _name, folder in whole_page_folders(config, home):
            _kept_in(store, folder)
        for folder in vault_page_roots(config, home).values():
            dir_view(folder).files.meta(f"{WHOLE_PAGES_DIR}.md")
    except AccessDenied:
        raise PrivatePagesUnknown(
            "a new page is started only for someone who may read every private store, so that "
            "it is no public copy of a page there"
        ) from None
    if not uid:
        raise ReadOnlySurfaceError(
            f"pages of type {kind!r} are kept in {routed!r}, and one without a uid could not be "
            "read there"
        )
    rule = page_rule_for(meta, config)
    root, _folders = whole_page_destination(store, config, rule)
    if private_page_with(store, config, uid) is not None or _made_page_is_private(
        store, config, uid
    ):
        raise PrivatePageExists("the page is in a private store, so no public page is started")
    _require_known_pages(store, config)
    if rule is not None and root is not None:
        return WholePagePlace(rule.store, root, store_opaque_filenames(rule.store, config))
    if routed is None:
        location = resolve_adapter_for_class(kind, config).name
        if location == DEFAULT_ADAPTER_NAME:
            return None
        root = page_write_root_for_class(kind, config, home)
        return WholePagePlace(location, root, store_opaque_filenames(location, config), False)
    if vault_route_for_page_type(kind, config) != routed:
        raise ReadOnlySurfaceError(
            f"pages of type {kind!r} are kept in {routed!r}, which is not indexed and not "
            "marked sensitive, so no page is written there"
        )
    require_location(store, config, location=routed)
    # The checks are those of a privacy rule. Such pages are at the top of the location.
    whole = whole_page_write_root(routed, config, home)
    return WholePagePlace(routed, whole.parent, store_opaque_filenames(routed, config))


def texts_of_raw_note(store: StorageFacade, raw_ref: str) -> list[str]:
    """The text of each raw note *raw_ref*, ``<source>/<file name>``, can mean: the file may be
    in a folder below that of its source. One that cannot be read is ``""``.
    For a yes or no about the note: nothing of it may leave the caller."""
    source, _, name = raw_ref.partition("/")
    view = dir_view(_knowledge_path(store))
    texts = []
    try:
        for each in list(view.files.list(f"raw/{source}/")) if source and name else []:
            if each.key.name.rpartition("/")[2] == name.rpartition("/")[2]:
                data = view.files.read(each.key.name)
                texts.append("" if data is None else data.decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        texts.append("")
    return texts


def declared_location(
    content: str, config: dict[str, Any] | None, name: str = ""
) -> str | None:
    """The location outside the index a note belongs in by the type it gives itself, else
    ``None``. Frontmatter that cannot be read may say so, and counts as if it did. *name*,
    the path below the raw folder, counts for a memory file."""
    private = types_off_the_index(config)
    if not private:
        return None
    said, readable = raw_file_types(name, content)
    hit = next((private[each] for each in sorted(said) if each in private), None)
    return hit if hit is not None or readable else next(iter(private.values()))


def raw_note_refs(store: StorageFacade, location: str | None = None) -> list[str]:
    """``<source>/<file name>`` of each file right below the folder of a source in ``raw/``."""
    try:
        folder = dir_view(store.directory("raw", location=location))
        names = [found.key.name for found in folder.files.list()]
    except (OSError, LocalRefusal):
        return []
    return [name for name in names if name.count("/") == 1]


def note_is_private(store: Any, raw_ref: str, content: str = "", *, whole: bool = True) -> bool:
    """Whether the raw note *raw_ref* belongs in a private place, or may: no record in the wiki
    and no log line names or quotes it. The one answer for everything that writes such a record.

    It does by the type it gives, by a label that a privacy rule picks or that is stricter than
    none, and when what it says cannot be read. It may when a rule asks for a label or a type
    that it does not give. One that gave text to a page in a private store does too
    (:func:`gave_to_private_page`). A memory file counts only when it is picked: the others are
    compiled into public pages. *content* is the text of the note, or a part of it; without it
    the file is read. With *whole* false, what the part does not say is not known, for a memory
    file too."""
    if not isinstance(store, StorageFacade):
        return False
    config = store_config(store)
    if not rules_configured(config):
        return False
    texts = [content] if content else texts_of_raw_note(store, raw_ref) or [""]
    return any(
        _may_be_private(config, raw_ref, text, whole) for text in texts
    ) or gave_to_private_page(store, raw_ref)


#: The notes of which this machine made, or began to make, text in a private store.
_GAVE_LIST = "_notes_of_private_pages.json"


def gave_to_private_page(store: StorageFacade, raw_ref: str) -> bool:
    """Whether a run on this machine put text of the note *raw_ref* on a page in a private
    store. The note itself need not say so, and the page does not name its note."""
    return raw_ref in _notes_of_private_pages(store)


def _notes_of_private_pages(store: StorageFacade) -> list[str]:
    try:
        # Refused when the cache lies inside a store: then nothing was ever put there.
        area, name = raw_hold.own_list(store, _GAVE_LIST)
        found = json.loads(area.read(name))
    except (OSError, ValueError, LocalRefusal):
        return []
    return [ref for ref in found if isinstance(ref, str)] if isinstance(found, list) else []


def note_gives_to_private_page(store: StorageFacade, raw_ref: str) -> None:
    """Remember that of the note *raw_ref*. Called before the page is written, so that a run
    that is stopped after it leaves the answer. Notes that are gone are forgotten."""
    before = _notes_of_private_pages(store)
    if raw_ref not in before:
        area, name = raw_hold.own_list(store, _GAVE_LIST)
        kept = [ref for ref in before if texts_of_raw_note(store, ref)]
        area.put(name, json.dumps([*kept, raw_ref]).encode("utf-8"))


def _may_be_private(
    config: dict[str, Any] | None, raw_ref: str, text: str, whole: bool
) -> bool:
    if held_back(config, text) or declared_location(text, config, raw_ref) is not None:
        return True
    rules = label_rules(config)
    folders, _, name = raw_ref.rpartition("/")
    if "auto-memory" in folders.split("/"):
        if raw_file_rules(rules, name, text):
            return True
        # One that discovery does not take is compiled into no page, as any other file there.
        if whole and memory_kind(name, parse_frontmatter(text)[0]) is not None:
            return False
    # Records of that class are kept in a location of their own, and no note makes a page of it.
    types = whole_page_types(config) - {PRIVATE_RECORD_CLASS}
    return needs_processing(text, raw_ref, types, rules)


def location_of_note(store: Any, raw_ref: str, content: str = "") -> str | None:
    """The location outside the index that :func:`note_is_private` found, or ``None``."""
    if not isinstance(store, StorageFacade):
        return None
    config = store_config(store)
    if not types_off_the_index(config):
        return None
    texts = [content] if content else []
    found = [declared_location(text, config, raw_ref) for text in texts]
    if not any(found):
        texts = texts_of_raw_note(store, raw_ref)
        found = [declared_location(text, config, raw_ref) for text in texts]
    return next(filter(None, found), None)


def store_config(store: StorageFacade) -> dict[str, Any] | None:
    """The configuration *store* was opened with."""
    return store._config


def store_cache_dir(store: StorageFacade) -> Path:
    """The machine folder *store* files its undo copies in."""
    return cache_root(store._cache_dir)


def store_key(store: StorageFacade | None) -> str:
    """A name for the knowledge folder of *store*, for a machine-local record about it."""
    return home_key(_knowledge_path(store))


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


def put_record(
    dest: Destination, name: str, text: str, *, expect: str | None | object = ANY
) -> None:
    """Write the page *name* in *dest* (replacing it atomically; the directory is created).

    *expect* is the version it has to have still, ``None`` when there may be none; else
    :class:`~athenaeum.storage.backend.ConflictError`.
    """
    dir_view(_root(dest)).pages.put(name, text.encode("utf-8"), expect=expect)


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
