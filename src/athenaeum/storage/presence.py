# SPDX-License-Identifier: Apache-2.0
"""Whether the folder of a private location is there, or only should be (athenaeum#4580).

A private location can be on a disk that is not always connected. Its folder is then missing,
or empty: an unmounted disk often leaves one. A writer that made it anew would start a second
page for a person, and a second key, beside those on the disk. So a location named in the
settings that has held something is *away* while its folder is missing or empty, and the
store refuses each write to it (:class:`~athenaeum.storage.routing.PrivateStoreAway`). One
that never held anything is made with its first file.

What held something is remembered in the machine's cache, by name and folder: a location that
the settings move to another folder is a new one. Without that memory, as after the cache was
cleared, the store itself may say so (:func:`_trace`). That the settings name a folder outside
the store is no such sign: a new location is named there too.

Layering: tier 3, storage group, below :mod:`athenaeum.storage.facade`, whose check before
every call asks :func:`why_away`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum.privacy_rules import active_rules, default_place, page_rules
from athenaeum.request_context import AccessDenied
from athenaeum.storage import keep_local
from athenaeum.storage.attribution_key import KEY_NAME
from athenaeum.storage.backend import BackendError
from athenaeum.storage.backends.git import HistoryError, repository
from athenaeum.storage.local import LocalRefusal, cache_root, probe
from athenaeum.storage.local import area as local_area
from athenaeum.storage.markers import pointers_in
from athenaeum.storage.paths import PathRefused, is_within_path
from athenaeum.storage.routing import (
    DEFAULT_ADAPTER_NAME,
    EXCLUDED,
    StorageConfigError,
    available_adapters,
    chosen_private_root,
    configured_routes,
    resolve_storage_adapters,
    route_for_sensitivity_class,
    same_folder,
)
from athenaeum.storage.undo import undo_copies_below
from athenaeum.storage.wiki_dir import dir_view, in_memory
from athenaeum.storage_settings import class_shorthand_rules, resolve_storage_mapping

log = logging.getLogger(__name__)

#: Beside the list of pages in private stores (:mod:`athenaeum.storage.place`).
MEMORY_AREA = "storage_moves"
#: The rows of recorded decisions about values are made with the store's key.
_MADE_WITH_THE_KEY = "_privacy_clears.jsonl"
_UNREADABLE = (OSError, ValueError, LocalRefusal, BackendError, PathRefused)


class LocationAway(NamedTuple):
    """A private location nothing may be written to now: its folder is missing or empty and it
    held something, or what belongs in it is still in another folder."""

    name: str
    root: Path
    state: str  #: ``"is missing"``, ``"is empty"``, or ``""`` for one with other files in it
    sign: str  #: what says that it held something
    #: What to do before ``forget-location``.
    advice: str = "connect its disk"
    left_in: Path | None = None  #: the other folder that has its files

    @property
    def found(self) -> str:
        if self.left_in is not None:
            return f"location {self.name!r} is now {self.root}, but {self.sign}"
        return f"location {self.name!r} is not there: its folder {self.root} {self.state}, " + (
            f"and {self.sign}"
        )

    @property
    def fix(self) -> str:
        command = f"`athenaeum storage forget-location {self.name}`"
        if self.left_in is not None:
            return f"{self.advice}. To start with nothing there instead, run {command}"
        return f"{self.advice}. If you emptied or moved it on purpose, run {command}"

    def __str__(self) -> str:
        return f"{self.found}. {self.fix[0].upper()}{self.fix[1:]}"


#: For a location known only by a sign: the folder may never have been on this computer, or the
#: settings may have named another one before the cache was cleared.
_NEVER_SEEN = (
    "connect its disk. If this computer does not have the private folder, copy it here from the "
    "one that has it. If you chose another folder in the settings, move the files from the old "
    "one to it"
)


def home_key(home: Path) -> str:
    """A name for the knowledge folder *home*, for a machine-local record about it."""
    return hashlib.sha256(str(probe(home).resolved).encode("utf-8")).hexdigest()[:32]


def private_locations(config: dict[str, Any] | None, home: Path) -> dict[str, Path]:
    """The private locations the settings name, with their folders. Not the built-in one for
    private records: it is inside the store and is made again when it is deleted."""
    named = resolve_storage_adapters(config)
    return {
        name: adapter.resolve_root(home)
        for name, adapter in available_adapters(config).items()
        if name in named
        and not in_memory(adapter.resolve_root(home))
        and (adapter.sensitive or not adapter.corpus_policy.in_corpus)
    }


def missing_or_empty(root: Path) -> str:
    """``"is missing"``, ``"is empty"``, or ``""`` for a folder with something in it. A name
    that starts with a dot is nothing: the system makes such files by itself. A folder that
    cannot be listed is there."""
    try:
        with os.scandir(root) as entries:
            return "" if any(not each.name.startswith(".") for each in entries) else "is empty"
    except (FileNotFoundError, NotADirectoryError):
        return "is missing"
    except OSError:
        return ""


class _Memory(NamedTuple):
    #: Location -> its folder when something was in it, and the number the disk gave that one.
    held: dict[str, tuple[str, int]]
    forgotten: dict[str, str]  #: the same for one the operator said is new or emptied
    #: Location -> its folder, and the first sign that it had held something. Nobody saw it.
    signs: dict[str, tuple[str, str]]
    damaged: bool = False


def folder_name(root: Path) -> str:
    """The folder *root* as it is written down: the same when the store is opened through a
    link."""
    return str(probe(root).resolved)


def _number(root: Path) -> int:
    """The inode number of the folder *root*; 0 when it says nothing. The top folder of every
    disk of one kind has the same one, so another disk in its place would look like it."""
    try:
        return 0 if os.path.ismount(root) else os.stat(root).st_ino
    except OSError:
        return 0


def _read(home: Path, cache_dir: Path | str | None) -> _Memory:
    try:
        area = local_area(MEMORY_AREA, cache_dir=cache_dir)
    except LocalRefusal:
        # The cache lies inside a store, where no such list may be: nothing was ever noted, as
        # with a cleared cache. Signs in the store still count. Something in its place that
        # cannot be used, such as a link to itself, may be a list: damaged.
        there = probe(cache_root(cache_dir) / MEMORY_AREA)
        return _Memory({}, {}, {}, there.exists or there.is_symlink)
    name = f"held-locations-{home_key(home)}.json"
    try:
        if not area.present(name) and not probe(area.locate(name)).exists:
            return _Memory({}, {}, {})
        said = json.loads(area.read(name))
        held = {str(k): (str(root), int(number)) for k, (root, number) in said["held"].items()}
        signs = {str(k): (str(root), str(sign)) for k, (root, sign) in said["signs"].items()}
        forgotten = {str(each): str(root) for each, root in said["forgotten"].items()}
        return _Memory(held, forgotten, signs)
    except (KeyError, TypeError, AttributeError, RecursionError, *_UNREADABLE):
        log.warning("the list of private locations that held something is damaged")
        return _Memory({}, {}, {}, True)


def _write(home: Path, cache_dir: Path | str | None, memory: _Memory) -> None:
    said = {"held": memory.held, "forgotten": memory.forgotten, "signs": memory.signs}
    local_area(MEMORY_AREA, cache_dir=cache_dir).put(
        f"held-locations-{home_key(home)}.json", json.dumps(said, sort_keys=True).encode("utf-8")
    )


class _ThisRun(NamedTuple):
    #: Locations asked about that never held anything.
    unused: set[tuple[str, str]]
    #: Those with something in them, with the number of their folder.
    held: dict[tuple[str, str], int]
    remember: bool  #: whether it may write in the cache


_THIS_RUN: _ThisRun | None = None


@contextmanager
def asking_once(*, remember: bool = True) -> Iterator[None]:
    """For a run: whether a location ever held anything is looked for once. Until the run
    itself puts something in it the answer stays, and looking means opening pages. For the
    whole process: a run writes from worker threads too."""
    global _THIS_RUN
    outer, _THIS_RUN = _THIS_RUN, _ThisRun(set(), {}, remember)
    try:
        yield
    finally:
        _THIS_RUN = outer


def why_away(
    home: Path,
    config: dict[str, Any] | None,
    name: str,
    *,
    cache_dir: Path | str | None,
    also: str = "",
) -> LocationAway | None:
    """Why nothing may be written to the location *name* now, ``None`` when it may be.

    *also* is a sign only the caller could see that it held something."""
    if name in (DEFAULT_ADAPTER_NAME, EXCLUDED.name):
        return None  # asked at every write
    root = private_locations(config, home).get(name)
    if root is None:
        return None
    run, folder = _THIS_RUN, folder_name(root)
    asked = (name, folder)
    if not (state := missing_or_empty(root)):
        if run is not None and asked not in run.held:
            run.held[asked] = _number(root)
        return None
    memory = _read(home, cache_dir)
    was, number = memory.held.get(name, ("", 0))
    if run is not None and asked in run.held:
        was, number = folder, run.held[asked]
    if was == folder:
        # The same folder, emptied: athenaeum or its owner took the last file out of it. What
        # an unmounted disk leaves is another one.
        if state == "is empty" and number and _number(root) == number:
            return None
        return LocationAway(name, root, state, "something was in it when it was last seen")
    if memory.damaged:
        return LocationAway(name, root, state, "the list of what was in it was damaged")
    if memory.forgotten.get(name) == folder or (run is not None and asked in run.unused):
        return None
    if was and not missing_or_empty(Path(was)) and not _is_another(config, home, name, Path(was)):
        return _left(config, home, name, root, state, Path(was), "its files")
    if (left := key_left_behind(home, config, cache_dir=cache_dir)) and left.name == name:
        return left
    noted, sign = memory.signs.get(name, ("", ""))
    if noted != folder:
        sign = also or _trace(home, config, name, root, cache_dir)
    if sign:
        return LocationAway(name, root, state, sign, _NEVER_SEEN)
    found = _pointed_at(home, config, name, _other_places(config, home, name, memory), cache_dir)
    if found is None:
        if run is not None:
            run.unused.add(asked)
        return None
    if found.left_in is not None:
        return _left(config, home, name, root, state, found.left_in, "values withheld from pages")
    return LocationAway(
        name, root, state, "a page has a pointer to a value kept in it", _NEVER_SEEN
    )


def _is_another(config: dict[str, Any] | None, home: Path, name: str, folder: Path) -> bool:
    """Whether the settings name *folder* as the folder of another location than *name*."""
    return any(
        same_folder(root, folder)
        for each, root in private_locations(config, home).items()
        if each != name
    )


def _other_places(
    config: dict[str, Any] | None, home: Path, name: str, memory: _Memory
) -> list[Path]:
    """The folders of every other private location, named now or used before."""
    named = private_locations(config, home)
    built_in = EXCLUDED.resolve_root(home)
    places = [root for each, root in named.items() if each != name]
    places += [Path(root) for root, _number in memory.held.values()]
    own = named.get(name, built_in)
    return [
        each
        for number, each in enumerate(places)
        if each not in places[:number]
        and not same_folder(each, own)
        and not same_folder(each, built_in)
    ]


def _in_use(config: dict[str, Any] | None) -> set[str]:
    """The locations some setting sends something to."""
    names = set(resolve_storage_mapping(config).values())
    names.update(name for route in configured_routes(config) for name in route.to)
    names.update(location for _class, location, _setting in class_shorthand_rules(config))
    names.update(rule.store for rule in page_rules(config).rules)
    names.update(rule.location for rule in active_rules(config) if rule.location)
    return names


def _used(config: dict[str, Any] | None, name: str) -> bool:
    """Whether anything is sent to *name*. Settings that cannot be read say yes."""
    try:
        return name in _in_use(config)
    except (StorageConfigError, ValueError):
        return True


def _left(
    config: dict[str, Any] | None,
    home: Path,
    name: str,
    root: Path,
    state: str,
    old: Path,
    what: str,
) -> LocationAway:
    """What belongs in the location *name* is in the folder *old*, and how to move it."""
    shared = any(
        same_folder(each, old) and _used(config, other)
        for other, each in private_locations(config, home).items()
        if other != name
    )
    source, target = shlex.quote(str(old)), shlex.quote(str(root))
    if state and not shared:
        if state == "is empty":
            command = f"mv {source}/* {target}/"
        else:
            command = f"mkdir -p {shlex.quote(str(root.parent))} && mv {source} {target}"
        advice = f"move them: `{command}`"
    else:
        names = [keep_local.FOLDER, *keep_local.LEDGERS]
        # One that is there already is not written over.
        names = [n for n in names if probe(old / n).exists and not probe(root / n).exists]
        files = " ".join(f"{source}/{each}" for each in names)
        own = f"`mkdir -p {target} && mv {files} {target}/`" if files else "the files"
        advice = (
            f"move them: {own}, and the records and the withheld values in sensitivity/ that the "
            "settings now keep there"
        )
    return LocationAway(name, root, state, f"{what} are still in {old}", advice, old)


def key_left_behind(
    home: Path,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | str | None,
    though_forgotten: bool = False,
) -> LocationAway | None:
    """The store's key is in a location the settings chose for it before and not in the one
    they choose now: a second one must not be made (athenaeum#4580). A key in ``wiki/`` or in
    the built-in location is moved by athenaeum itself. Not when the operator said that the
    location starts with nothing, unless *though_forgotten*."""
    try:
        built_in = EXCLUDED.resolve_root(home)
        root = chosen_private_root(config, home) or built_in
        if any(probe(place / KEY_NAME).exists for place in (root, built_in, home / "wiki")):
            return None
        named = private_locations(config, home)
        name = next((each for each, at in named.items() if same_folder(at, root)), EXCLUDED.name)
        memory = _read(home, cache_dir)
        if memory.forgotten.get(name) == folder_name(root) and not though_forgotten:
            return None
        for old in _other_places(config, home, name, memory):
            if probe(old / KEY_NAME).exists:
                what = "the store's key and the records made with it"
                return _left(config, home, name, root, missing_or_empty(root), old, what)
    except (StorageConfigError, AccessDenied, *_UNREADABLE):
        pass
    return None


def _has_undo_copies(root: Path, cache_dir: Path | str | None) -> bool:
    """No when the cache cannot be used: the signs in the store are asked for after this."""
    try:
        return any(True for _ in undo_copies_below(root, cache_dir=cache_dir))
    except _UNREADABLE:
        return False


def _trace(
    home: Path, config: dict[str, Any] | None, name: str, root: Path, cache_dir: Path | str | None
) -> str:
    """What the store itself says of the location *name* having held something, else ``""``.
    The cheapest question first. What cannot be read says nothing."""
    try:
        chosen = chosen_private_root(config, home)
        decided = probe(home / "wiki" / _MADE_WITH_THE_KEY)
        # A key from before this location was chosen is still where it was, and moves there.
        elsewhere = any(
            probe(folder / KEY_NAME).exists
            for folder in (EXCLUDED.resolve_root(home), home / "wiki")
        )
        if chosen is not None and same_folder(chosen, root) and decided.exists and not elsewhere:
            return "decisions were recorded with the store's key, which is kept in it"
        if _has_undo_copies(root, cache_dir):
            return "the cache has undo copies of files in it"
        if is_within_path(root, home):
            repo = repository(home)
            if repo is not None and repo.head() and repo.log(root, follow=False):
                return "the git history has files in it"
    except (HistoryError, StorageConfigError, AccessDenied, *_UNREADABLE):
        pass
    return ""


class _Pointed(NamedTuple):
    """A page has a pointer to a value of a location, which is in *left_in* or nowhere."""

    left_in: Path | None


def _pointed_at(
    home: Path,
    config: dict[str, Any] | None,
    name: str,
    others: list[Path],
    cache_dir: Path | str | None,
) -> _Pointed | None:
    """Whether a page of the wiki has a pointer that leads to the location *name*. Not when
    the value is in the built-in location, from before the settings chose this one.

    A run writes down which pages have pointers, and of what kind, so that the next one opens
    only what changed and what leads here (as for the types of pages, athenaeum#4574)."""
    built_in = EXCLUDED.resolve_root(home)
    leads: dict[str, bool] = {}

    def here(kind: str) -> bool:
        if kind not in leads:
            route = route_for_sensitivity_class(kind, config)
            leads[kind] = route is not None and name in route.targets
        return leads[kind]

    def judged(kind: str, record: str) -> _Pointed | None:
        card = Path("sensitivity") / kind / f"{record}.md"
        if not here(kind) or probe(built_in / card).exists:
            return None
        return _Pointed(next((root for root in others if probe(root / card).exists), None))

    try:
        for rule in active_rules(config):
            leads[rule.name] = (rule.location or default_place(rule, config)) == name
        pages = dir_view(home / "wiki").pages
        before, stamps = _read_pointers(home, cache_dir), page_stamps(home / "wiki")
        settled = time.time_ns() - SETTLED_NS
        known = {n: said for n, said in before.items() if said[0] == stamps.get(n)}
        for listed in pages.list(hidden=True):
            page = listed.key.name
            if page in known and not any(here(kind) for kind in known[page][1]):
                continue
            pointers = _kinds_on(pages, page)
            for kind, record in sorted(pointers):
                if (found := judged(kind, record)) is not None:
                    return found
            stamp = stamps.get(page)
            if stamp is not None and max(stamp[:2]) < settled:
                known[page] = (stamp, sorted({kind for kind, _record in pointers}))
        if _THIS_RUN is not None and _THIS_RUN.remember and known != before:
            _write_pointers(home, cache_dir, known)
    except (StorageConfigError, AccessDenied, *_UNREADABLE):
        pass
    return None


def _kinds_on(pages: Any, name: str) -> set[tuple[str, str]]:
    """The pointers on the page *name*."""
    return pointers_in((pages.read(name) or b"").decode("utf-8", "replace"))


#: How long a page was left alone before it is remembered: on a disk with a coarse clock a
#: change right after the read could leave the same stamp.
SETTLED_NS = 2_000_000_000
#: ExFAT and FAT store no time finer than this.
_COARSE_NS = 10_000_000


def page_stamps(wiki: Path) -> dict[str, list[int]]:
    """The stamp of each page in *wiki* that has one to trust.

    A link has none. ExFAT and FAT keep no change time and give the modified time for it, so a
    page rewritten there with its old size and time keeps its whole stamp. A page with equal
    times therefore has none either, unless another page on its disk shows that the disk keeps
    change times: one that differs from the modified time and is finer than those disks store.
    (Linux can show a differing one on them until it reads the disk again.) On a disk that does
    keep them, equal times are common: on Linux one tick of the clock can cover the write and
    the rename. A second change in that tick is what :data:`SETTLED_NS` is for."""
    pages = dir_view(wiki).pages
    disks: dict[str, int] = {}
    found = (
        pages.stamps(unreadable=lambda _name, _exc: None, leave_out_links=True, devices=disks)
        or {}
    )
    keeps = {disks.get(n) for n, s in found.items() if s[0] != s[1] and s[1] % _COARSE_NS}
    return {n: list(s) for n, s in found.items() if s[0] != s[1] or disks.get(n, -1) in keeps}


#: Counted up by whoever changes what :func:`pointers_in` finds.
_POINTER_RULE = 1


def _pointer_list(home: Path, cache_dir: Path | str | None) -> tuple[Any, str]:
    area = local_area(MEMORY_AREA, cache_dir=cache_dir)
    return area, f"pages-with-pointers-{home_key(home)}.json"


def _read_pointers(
    home: Path, cache_dir: Path | str | None
) -> dict[str, tuple[list[int], list[str]]]:
    """Each page looked at before -> its stamp then, and the kinds of its pointers. Empty, so
    that every page is read, when the list is missing, damaged or of another rule."""
    try:
        area, name = _pointer_list(home, cache_dir)
        said = json.loads(area.read(name)) if area.present(name) else {}
        if said.get("rule") != _POINTER_RULE:
            return {}
        return {str(n): (list(stamp), list(kinds)) for n, (stamp, kinds) in said["pages"].items()}
    except (KeyError, TypeError, AttributeError, RecursionError, *_UNREADABLE):
        return {}


def _write_pointers(
    home: Path, cache_dir: Path | str | None, pages: dict[str, tuple[list[int], list[str]]] | None
) -> None:
    """Write the list, or with ``None`` remove it: it has names of pages."""
    try:
        area, name = _pointer_list(home, cache_dir)
        if pages is not None:
            area.put(name, json.dumps({"rule": _POINTER_RULE, "pages": pages}).encode("utf-8"))
        elif area.present(name):
            area.delete(name)
    except _UNREADABLE as exc:
        log.warning("the list of pages with pointers was not written: %s", type(exc).__name__)


def locations_away(
    home: Path,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | str | None,
    also: Mapping[str, str] | None = None,
    unused: bool = False,
) -> list[LocationAway]:
    """Every private location that is away, and the one the store's key has to be moved to.
    *also*: location -> a sign only the caller sees. *unused*: also those that are named in
    the settings and nothing is sent to, as after everything was moved to another one."""
    found = [
        why_away(home, config, name, cache_dir=cache_dir, also=(also or {}).get(name, ""))
        for name in private_locations(config, home)
        if unused or _used(config, name)
    ]
    away = [each for each in found if each is not None]
    key = key_left_behind(home, config, cache_dir=cache_dir)
    if key is not None and key.name not in {each.name for each in away}:
        away.append(key)
    return away


def remember_locations(
    home: Path,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | str | None,
    away: list[LocationAway] | None = None,
) -> None:
    """Write down which private locations have something in them now, and of those in *away*
    the first sign that they had. For a run: a location that goes away later is then known to
    have been there."""
    memory = _read(home, cache_dir)
    gone = {each.name: each for each in away or ()}
    held, forgotten, signs = dict(memory.held), dict(memory.forgotten), dict(memory.signs)
    looking = False
    key = key_left_behind(home, config, cache_dir=cache_dir, though_forgotten=True)
    for name, root in private_locations(config, home).items():
        if not missing_or_empty(root):
            signs.pop(name, None)
            if key is None or key.name != name:
                forgotten.pop(name, None)
            elif key.left_in and held.get(name, ("",))[0] == folder_name(key.left_in):
                continue  # the key has to be moved here, and where it is must stay known
            held[name] = (folder_name(root), _number(root))
            continue
        looking = True
        each = gone.get(name)
        folder = folder_name(root)
        if each is not None and each.left_in is None and held.get(name, ("",))[0] != folder:
            if signs.get(name, ("",))[0] != folder:
                signs[name] = (folder, each.sign)
            forgotten.pop(name, None)
    if memory.damaged or (held, forgotten, signs) != (
        memory.held,
        memory.forgotten,
        memory.signs,
    ):
        _write(home, cache_dir, _Memory(held, forgotten, signs))
    if not looking:
        _write_pointers(home, cache_dir, None)


def forget_location(
    home: Path, config: dict[str, Any] | None, name: str, *, cache_dir: Path | str | None
) -> None:
    """Take the location *name* for a new one, as the operator says: its first file makes the
    folder again."""
    memory = _read(home, cache_dir)
    held = {each: root for each, root in memory.held.items() if each != name}
    signs = {each: root for each, root in memory.signs.items() if each != name}
    root = private_locations(config, home).get(name, EXCLUDED.resolve_root(home))
    _write(home, cache_dir, _Memory(held, memory.forgotten | {name: folder_name(root)}, signs))


__all__ = [
    "LocationAway",
    "SETTLED_NS",
    "asking_once",
    "folder_name",
    "forget_location",
    "home_key",
    "key_left_behind",
    "locations_away",
    "missing_or_empty",
    "page_stamps",
    "private_locations",
    "remember_locations",
    "why_away",
]
