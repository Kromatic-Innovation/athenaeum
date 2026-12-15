# SPDX-License-Identifier: Apache-2.0
"""The transitional store-argument seam (athenaeum#3940, plan athenaeum#3275).

While the store-reference rename converts the ``knowledge_root`` / ``wiki_root`` /
``raw_root`` parameters of one family at a time, a converted function must keep
accepting what its callers in unconverted families still pass. This module is the one
place that does it, and the one place the later retirement issue deletes:

* :data:`StoreArg` -- what a converted parameter is annotated with: a store or a path.
* :func:`resolve_store_arg` -- a path (or store) and the *kind* of the old parameter to
  ``(store, location)``. A directory is matched to a store by identity (device and
  inode, any spelling of it), never by text prefix.
* :data:`LegacyKnowledgeRoot`, :data:`LegacyWikiRoot`, :data:`LegacyRawRoot` and
  :func:`merge_legacy` -- the old keyword kept as a keyword-only parameter, typed so
  ``mypy`` accepts it and the parameter census can count it.
* :func:`legacy_path` -- the one path escape, for a call into a family that has not
  converted yet.

A type checker sees ``athenaeum.storage.<name>`` as ``Any`` (the package resolves its
names lazily, and a ``TYPE_CHECKING`` import of this module into it turns the whole
package's names into unresolved placeholders), so a converted signature that wants the
checked types imports them from here: ``from athenaeum.storage.transition import
LegacyWikiRoot, StoreArg``.

The detached store of rule 6 is a store over a directory that belongs to no store (a
scratch directory, a test ``tmp_path``). It is never registered anywhere, so nothing
that looks a store up by path can find it. Converting a path never opens or registers a
store: a path that no live store owns resolves to a detached one, so a function that
never opened a store does not change where a later write in the process goes.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, TypeAlias

import athenaeum.storage.paths as _paths
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    NamespaceLayout,
)
from athenaeum.storage.facade import (
    _OPEN_FACADES,
    _RETAINED,
    _RETAINED_LOCK,
    StorageFacade,
    _detached_facade,
    _is_root_of,
)
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME

__all__ = [
    "LegacyKnowledgeRoot",
    "LegacyRawRoot",
    "LegacyWikiRoot",
    "Resolved",
    "StoreArg",
    "as_store",
    "legacy_path",
    "merge_legacy",
    "resolve_store_arg",
]

Kind: TypeAlias = Literal["knowledge_root", "wiki_root", "raw_root"]

#: A store, or the path an unconverted caller still passes.
StoreArg: TypeAlias = StorageFacade | str | os.PathLike[str]


class _Marker:
    """What a ``Legacy*Root`` alias is annotated with; the census looks for the alias name."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def __repr__(self) -> str:
        return f"legacy {self.kind}"


LegacyKnowledgeRoot: TypeAlias = Annotated[StoreArg | None, _Marker("knowledge_root")]
LegacyWikiRoot: TypeAlias = Annotated[StoreArg | None, _Marker("wiki_root")]
LegacyRawRoot: TypeAlias = Annotated[StoreArg | None, _Marker("raw_root")]

_KINDS = ("knowledge_root", "wiki_root", "raw_root")
_SUBDIR = {"wiki_root": "wiki", "raw_root": "raw"}


class Resolved(NamedTuple):
    """A store and the location of it that the old path parameter named.

    ``location`` is ``None`` for a ``knowledge_root`` (the whole store), and the name
    of the location (``DEFAULT_ADAPTER_NAME`` for the default wiki or raw directory) for
    a ``wiki_root`` or ``raw_root``.
    """

    store: StorageFacade
    location: str | None


def _refusal(path: str, kind: str, detail: str) -> TypeError:
    return TypeError(
        f"{path!r} cannot stand for a {kind}: {detail}. The store-reference rename "
        "accepts the directory of a store's wiki, raw or surface root, or a directory "
        "no store owns (athenaeum#3940)"
    )


def _names(path: str, root: str) -> list[str] | None:
    """The names from *root* down to *path* (``[]``: the same directory), by identity."""
    try:
        return _paths.names_within(path, [root])[0]
    except (_paths.PathRefused, OSError):
        return None


def _rebased(prefix: str) -> dict[str, NamespaceLayout]:
    """The knowledge-root layout with the directory *prefix* of it moved to ``""``.

    Only what lives under *prefix* is kept: ``"wiki"`` leaves the ``pages``, ``queue``,
    ``ledgers``, ``state``, ``config`` (its ``wiki/`` part) and ``quarantine`` names
    at the root of the directory, ``"raw"`` leaves ``raw``.
    """
    out: dict[str, NamespaceLayout] = {}
    for namespace, layout in KNOWLEDGE_ROOT_LAYOUT.items():
        kept = []
        for mount in layout.all_mounts:
            if mount.directory == prefix:
                kept.append(dataclasses.replace(mount, directory=""))
            elif mount.directory.startswith(prefix + "/"):
                kept.append(
                    dataclasses.replace(mount, directory=mount.directory[len(prefix) + 1 :])
                )
        if not kept:
            continue
        first = kept[0]
        if first.strip:
            # A mount that strips a name prefix cannot be the primary one: the primary
            # accepts nothing and the mount does the work.
            out[namespace] = dataclasses.replace(
                layout,
                directory="",
                accepts=lambda name: False,
                descends=lambda directory: False,
                mounts=tuple(kept),
            )
        else:
            out[namespace] = dataclasses.replace(
                layout,
                directory=first.directory,
                accepts=first.accepts,
                descends=first.descends,
                mounts=tuple(kept[1:]),
            )
    return out


def _live_root(path: str) -> StorageFacade | None:
    """The live store whose knowledge root *path* is, or ``None``; never opens a store.

    As :func:`~athenaeum.storage.facade.facade_for` picks among live stores: the newest
    one somebody holds, else the newest one ``facade_for`` retained.
    """
    with _RETAINED_LOCK:
        kept = {id(facade) for facade in _RETAINED.values()}
        live = sorted(_OPEN_FACADES, key=lambda f: f._serial, reverse=True)
        owned = [f for f in live if _is_root_of(f, path)]
    return next((f for f in owned if id(f) not in kept), owned[0] if owned else None)


def _mounted(relative: list[str]) -> bool:
    """Whether *relative*, a path under a default location's root, is in a mounted directory.

    ``KNOWLEDGE_ROOT_LAYOUT`` mounts ``wiki/`` and ``raw/`` and, at the root itself, only
    the named ledger and config directories and the named state and config files. Any
    other name under the root (``<root>/kb``) belongs to no namespace (athenaeum#3956).
    """
    top = relative[0]
    for layout in KNOWLEDGE_ROOT_LAYOUT.values():
        for mount in layout.all_mounts:
            if mount.directory:
                if mount.directory.split("/", 1)[0] == top:
                    return True
            elif mount.descends(top) or mount.accepts(top):
                return True
    return False


def _matches(path: str, subdir: str) -> tuple[list[tuple[StorageFacade, str]], bool]:
    """The live ``(store, location)`` pairs whose root *path* is, and whether it is inside one.

    A path that is exactly the root of a store's default location is not "inside" it:
    it names no ``subdir`` or surface of that store (rule 5's one exemption). Nor is a
    path under the default location that no namespace mounts (athenaeum#3956).
    """
    found: list[tuple[StorageFacade, str]] = []
    inside = False
    for facade in sorted(list(_OPEN_FACADES), key=lambda f: f._serial, reverse=True):
        for name, loc in facade._locations.items():
            root = loc.root if loc.root is not None else loc.token
            if root is None:
                continue
            relative = _names(path, root)
            if relative is None:
                continue
            if name == DEFAULT_ADAPTER_NAME and (relative == [] or not _mounted(relative)):
                continue
            inside = True
            if name == DEFAULT_ADAPTER_NAME:
                if relative == [subdir]:
                    found.append((facade, name))
            elif relative == []:
                found.append((facade, name))
    return found, inside


def resolve_store_arg(
    arg: StoreArg, kind: Kind, *, config: dict[str, Any] | None = None
) -> Resolved:
    """The store and location that the old *kind* parameter's value *arg* stood for.

    The rules, in order (*arg*'s path is compared to a store's directories by
    identity, so ``/var/x`` and ``/private/var/x`` are one directory):

    1. A store is returned as it is.
    2. A ``knowledge_root`` that is the root of a live store is that store. Any other
       ``knowledge_root`` gets a detached store over the directory with the
       knowledge-root layout (rule 6's shape; nothing is opened or registered).
    3. The ``wiki/`` (``raw/``) directory of a live store's default location is that
       store's default location.
    4. The root of a live store's other location (a surface) is that location.
    5. Any other path strictly inside a store's location raises :class:`TypeError`.
       Inside the default location means inside a directory a namespace mounts
       (``wiki/``, ``raw/``, and the root's named ledger, state and config entries).
       The root of a live store's default location is not such a path, and neither is
       a path under it that no namespace mounts (``<root>/kb/raw``): for a
       ``wiki_root`` or ``raw_root`` those fall to rule 6, as they do with no store open
       (athenaeum#3956).
    6. A directory no store owns (or the default-location root of rule 5) gets a
       detached store: its one location is that directory, with the names a ``wiki/``
       (``raw/``) directory holds at its top. It is registered nowhere and is never
       found by a path lookup. Writes through it are as unbound as a bare path's were.

    No rule opens or registers a store, so converting a path leaves later writes in the
    process where they went before. *config* is accepted for the callers of
    :func:`as_store` and is not used: only a store opened elsewhere is ever returned.
    """
    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {_KINDS}, not {kind!r}")
    if isinstance(arg, StorageFacade):
        return Resolved(arg, None if kind == "knowledge_root" else DEFAULT_ADAPTER_NAME)
    path = os.path.abspath(os.path.expanduser(os.fspath(arg)))
    if kind == "knowledge_root":
        live = _live_root(path)
        if live is not None:
            return Resolved(live, None)
        return Resolved(_detached_facade(Path(path), KNOWLEDGE_ROOT_LAYOUT), None)
    subdir = _SUBDIR[kind]
    found, inside = _matches(path, subdir)
    if found:
        return Resolved(*found[0])
    if inside:
        raise _refusal(
            path, kind, f"it is inside a store location but is not its {subdir}/ or surface root"
        )
    return Resolved(_detached_facade(Path(path), _rebased(subdir)), DEFAULT_ADAPTER_NAME)


def as_store(
    store_or_root: StoreArg,
    config: dict[str, Any] | None = None,
) -> StorageFacade:
    """A :class:`StorageFacade` unchanged, or the store a root path stands for.

    Transitional (athenaeum#3898, plan athenaeum#3275): a function being converted
    from a ``knowledge_root`` parameter to a store keeps accepting either while its
    callers move. The final child issue of the plan makes this refuse a path.
    It is ``resolve_store_arg(arg, "knowledge_root").store`` (athenaeum#3940).
    """
    return resolve_store_arg(store_or_root, "knowledge_root", config=config).store


def merge_legacy(
    store: StoreArg | None,
    *,
    kind: Kind = "knowledge_root",
    knowledge_root: StoreArg | None = None,
    wiki_root: StoreArg | None = None,
    raw_root: StoreArg | None = None,
) -> Resolved:
    """Resolve the one store a converted function was given, under any of its names.

    *store* is the converted parameter (a path there stands for *kind*); the three
    keywords are the old ones, passed on as the function received them. Raises
    :class:`TypeError` when *store* and a legacy keyword are both given, when the
    legacy keywords name different stores, and when none is given. With no store open,
    a ``knowledge_root`` and its own ``wiki`` and ``raw`` directories (or those two
    alone) are not different stores: they resolve to one detached store over the root.
    A function whose old parameter was optional tests for ``None`` before calling this.
    """
    legacy: list[tuple[Kind, StoreArg]] = []
    if knowledge_root is not None:
        legacy.append(("knowledge_root", knowledge_root))
    if wiki_root is not None:
        legacy.append(("wiki_root", wiki_root))
    if raw_root is not None:
        legacy.append(("raw_root", raw_root))
    if store is not None and legacy:
        raise TypeError(f"pass the store or {legacy[0][0]}=, not both (athenaeum#3940)")
    if store is not None:
        return resolve_store_arg(store, kind)
    if not legacy:
        raise TypeError("a store is required (athenaeum#3940)")
    resolved = [(name, resolve_store_arg(value, name)) for name, value in legacy]
    first = resolved[0][1]
    for name, other in resolved[1:]:
        if other.store is not first.store:
            one = _one_knowledge_root(legacy, resolved)
            if one is not None:
                return one
            raise TypeError(f"{resolved[0][0]}= and {name}= name different stores (athenaeum#3940)")
    return first


def _one_knowledge_root(
    legacy: list[tuple[Kind, StoreArg]], resolved: list[tuple[Kind, Resolved]]
) -> Resolved | None:
    """The detached store over the one knowledge root that *legacy* paths all describe.

    With no store open, ``raw_root=<k>/raw``, ``wiki_root=<k>/wiki`` and
    ``knowledge_root=<k>`` each resolve to a store of their own, though they name one
    directory tree (athenaeum#3956). They are one store when every value is a path, every
    one resolved to a detached store, and each ``wiki``/``raw`` directory sits directly
    under the ``knowledge_root``, or under the same directory when none is given. The
    result is a detached store over that root, with the knowledge-root layout.
    """
    roots: list[str] = []
    for (name, value), (_, got) in zip(legacy, resolved):
        if isinstance(value, StorageFacade) or got.store._detached is None:
            return None
        path = os.path.abspath(os.path.expanduser(os.fspath(value)))
        if name != "knowledge_root":
            if os.path.basename(path) != _SUBDIR[name]:
                return None
            path = os.path.dirname(path)
        roots.append(path)
    if not all(_names(root, roots[0]) == [] for root in roots[1:]):
        return None
    store = _detached_facade(Path(roots[0]), KNOWLEDGE_ROOT_LAYOUT)
    return Resolved(store, None if resolved[0][0] == "knowledge_root" else DEFAULT_ADAPTER_NAME)


def legacy_path(store_or_resolved: StorageFacade | Resolved, kind: Kind) -> Path:
    """The directory a store stands for under the old *kind* name (transitional).

    The only public path escape: it is for a call into a family that still takes a
    path, and the legacy census counts each use. A ``knowledge_root`` is the store's
    root; a ``wiki_root`` is ``<root>/wiki``, the surface root, or the detached
    directory; a ``raw_root`` is ``<root>/raw`` likewise.
    """
    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {_KINDS}, not {kind!r}")
    if isinstance(store_or_resolved, Resolved):
        store, location = store_or_resolved
    else:
        store, location = store_or_resolved, None
    root = store._knowledge_root
    if kind == "knowledge_root":
        return Path(root)
    if store._detached is not None:
        # A detached store over a whole knowledge root (merge_legacy's one-root case)
        # keeps wiki/ and raw/ under it; any other detached store is the directory itself.
        if store._locations[DEFAULT_ADAPTER_NAME].layout is KNOWLEDGE_ROOT_LAYOUT:
            return Path(root) / _SUBDIR[kind]
        return Path(root)
    if location is not None and location != DEFAULT_ADAPTER_NAME:
        loc = store._locations[location]
        return Path(loc.root if loc.root is not None else str(loc.token))
    return Path(root) / _SUBDIR[kind]
