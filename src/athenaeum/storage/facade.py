# SPDX-License-Identifier: Apache-2.0
"""The storage facade: every routine's one door to stored data (athenaeum#3237).

:func:`open_store` builds one backend per location (a mix of files, git and
memory is allowed) and returns a :class:`StorageFacade`. A call runs in a fixed
order: resolve every ``(operation, location, key)`` the call touches, ask the
:class:`~athenaeum.storage.authz.Authorizer` about each, append the decision to
the local ``access_audit`` ledger for a sensitive location, and only then call a
backend. A denied call reaches no backend; a failed audit write fails the call.

The caller is ambient: ``with acting_as(caller):`` sets it
(:mod:`athenaeum.request_context`). A call with none set is refused
(:class:`NoCallerError`, athenaeum#3225); there is no unattributed fallback.

``routing.open_store`` still returns the legacy ``FilesystemStore`` for the
callers that have not migrated; the facade reaches the same names through
:attr:`StorageFacade.legacy` until athenaeum#3225.

Layering: the storage seam (tier 3). It must not import an access module.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import errno
import fcntl
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, cast

import athenaeum.storage.registry as _registry
from athenaeum.config import resolve_access_declared
from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.page_labels import STRICTER_NOTE, held_back, labelled
from athenaeum.privacy_rules import own_rules
from athenaeum.request_context import (
    Caller,
    RequestContext,
    acting_as,
    current_caller,
)
from athenaeum.storage import backend as _backend
from athenaeum.storage import hold_net as _hold_net
from athenaeum.storage import intake_roots as _intake_roots
from athenaeum.storage import lease as _lease
from athenaeum.storage import ledger_bounds, local
from athenaeum.storage import paths as _paths
from athenaeum.storage import screen as _screen
from athenaeum.storage import txn as _txn
from athenaeum.storage import undo as _undo
from athenaeum.storage import withheld as _withheld
from athenaeum.storage.authz import (
    OWNER_CALLERS,
    WRITE_OPERATIONS,
    AccessDenied,
    Authorizer,
    Decision,
    DefaultAuthorizer,
    NoStamper,
    SourceStamper,
    VaultReadCheck,
    current_authorizer_factory,
    current_stamper_factory,
)
from athenaeum.storage.backend import (
    ANY,
    Backend,
    BackendKeyError,
    Capabilities,
    ConflictError,
    Key,
    LeaseHeldError,
    Meta,
    NotFoundError,
)
from athenaeum.storage.backends import git as _git
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    SURFACE_LAYOUT,
    FilesBackend,
    NamespaceLayout,
    wiki_class,
)
from athenaeum.storage.backends.git import GitBackend, Repository, has_raw_hold, set_raw_hold
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.config_file import note_settings, require_usable_config_file
from athenaeum.storage.presence import remember_locations, why_away
from athenaeum.storage.routing import (
    DEFAULT_ADAPTER_NAME,
    EXCLUDED,
    Discard,
    PrivateStoreAway,
    Ref,
    StorageAdapter,
    StorageConfigError,
    available_adapters,
    configured_routes,
    corpus_policy_for_class,
    location_for_class,
    main_store_backend,
    note_discard,
    note_private_root,
    resolve,
    warn_class_routes,
)
from athenaeum.storage.screen import AdoptionReport, Classifier, RawScreening, ScreeningError
from athenaeum.storage.wiki_dir import DirView, dir_view, in_memory, scan_memo
from athenaeum.storage.wiki_dir import _Memory as _MemoryEngine

__all__ = [
    "AccessDenied",
    "AdoptionReport",
    "Classifier",
    "ScreeningError",
    "Authorizer",
    "Caller",
    "CapabilityError",
    "Decision",
    "Discard",
    "NoCallerError",
    "PagePolicy",
    "RecallEngine",
    "Ref",
    "SourceStamper",
    "StorageFacade",
    "UnclassifiedPathError",
    "VaultReadAsked",
    "acting_as",
    "as_ref",
    "content_reader_for",
    "facade_for",
    "MISSING",
    "compile_wiki",
    "location_of",
    "root_arg",
    "open_store",
    "run_lock",
]

if TYPE_CHECKING:
    from athenaeum.storage.runlock import RunLock

_log = logging.getLogger(__name__)

#: The short lease a commit, a recovery and a sweep hold (``run`` stays one-run-at-a-time).
TXN_LEASE = "txn"

class NoCallerError(PermissionError):
    """A facade call was made with no ambient caller (athenaeum#3225: always refused)."""


class UnclassifiedPathError(PermissionError):
    """A content read named a path no open store location classifies (athenaeum#3486).

    The path is outside every location root, or inside one but in no namespace of
    it. It is refused, never read from the local filesystem. A ``PermissionError``,
    so a caller that skips an unreadable file does not skip a refusal.
    """


class CapabilityError(RuntimeError):
    """The location's backend does not declare the capability asked for."""


class RecallEngine(Protocol):
    """What :meth:`StorageFacade.recall` calls. Returns hits, each with a ``surface``."""

    def query(
        self,
        query: str,
        *,
        locations: tuple[str, ...],
        index: sqlite3.Connection,
        vectors: local.Handoff,
        **options: Any,
    ) -> Iterable[Any]: ...


_Hits = list[Any]
_Names = list[str]

#: System callers that are the install's owner: trusted for every class, as the command line is.
_OWNER_SYSTEM_CALLERS = OWNER_CALLERS
#: How many pointers inside revealed values one read of a text follows.
_NESTED_READS = 100
#: System callers that are the pipeline (a scheduled job, the compile run): they read pointers
#: as stored and are never handed a value, whatever they are entitled to (athenaeum#3524).
_PIPELINE_SYSTEM_CALLERS = frozenset({"scheduled", "librarian"})


@dataclass(frozen=True)
class PagePolicy:
    """What a page type is allowed to be: the corpus policy plus sensitivity."""

    embedded: bool
    recallable: bool
    merge_eligible: bool
    sensitive: bool


@dataclass(frozen=True)
class Listed:
    """One object of a listing, with the location it was found in."""

    location: str
    meta: Meta


@dataclass
class _Location:
    name: str
    adapter: StorageAdapter
    backend: Backend
    root: str | None
    layout: Mapping[str, NamespaceLayout] | None
    #: The declared history of the location: ``git`` or ``none``.
    history: str = "git"
    #: The path token of a location that has no root on disk (a memory main store,
    #: athenaeum#3517): paths under it classify to this location, nothing is opened.
    token: str | None = None


def _dropped(caller: RequestContext) -> RequestContext:
    """*caller* as the context of an adopted drop: the file arrived, nobody wrote it here.

    A file dropped into the raw tree by an outside program was not written through the
    store, so what it claims about itself is not the adopting routine's doing
    (athenaeum#3293). The transport says so; the rest of the caller is kept.
    """
    return dataclasses.replace(caller, transport="file-drop", channel="file-drop")


def _backend_kind(adapter: StorageAdapter, history: str, root: Path, create: bool) -> str:
    if adapter.backend is not None:
        return adapter.backend
    if (
        adapter.purgeable
        and not adapter.corpus_policy.in_corpus
        and adapter.history != "git"
        and not (root / ".git").exists()
    ):
        # An erasure surface (off-corpus, a vault) is not given a repository of its
        # own by ``create``: history would defeat the erasure (athenaeum#3239).
        return "files"
    if history == "git" and ((root / ".git").exists() or create):
        return "git"
    return "files"


def _build_location(
    name: str,
    adapter: StorageAdapter,
    root: Path,
    layout: Mapping[str, NamespaceLayout],
    history: str,
    create: bool,
    seed_message: str | None = None,
    created_dirs: list[_Created] | None = None,
    hooks_and_signing: bool | None = None,
    read_only_roots: Sequence[tuple[Any, ...]] | None = None,
) -> _Location:
    declared = adapter.history or history
    kind = _backend_kind(adapter, declared, root, create)
    if kind == "memory":
        # The token (athenaeum#3517) lets a directory view over this surface's directory
        # find this location, and so its authorizer, instead of the one around it.
        return _Location(
            name, adapter, _memory_backend(name, root), None, None, declared, token=os.fspath(root)
        )
    if create:
        root = _make_root(root, name, created_dirs if created_dirs is not None else [])
    built: Backend
    if kind == "git":
        built = cast(
            Backend,
            GitBackend.open(
                root,
                layout,
                history="git",
                initialize=create,
                seed_message=seed_message if name == DEFAULT_ADAPTER_NAME else None,
                sensitive=adapter.sensitive,
                hooks_and_signing=hooks_and_signing,
                read_only_roots=read_only_roots,
            ),
        )
    else:
        built = FilesBackend(
            root, layout, sensitive=adapter.sensitive, read_only_roots=read_only_roots
        )
    return _Location(name, adapter, built, os.fspath(root), layout, declared)


class _Created(NamedTuple):
    """A directory this open made, the location it belongs to, and its pinned identity.

    ``ident`` is the ``(st_dev, st_ino)`` read right after its own ``mkdir``: a discard
    removes only that directory, never another one that has taken its name since.
    """

    path: Path
    location: str
    ident: tuple[int, int]


def _make_root(root: Path, location: str, created: list[_Created]) -> Path:
    """Create *root* and its missing ancestors one level at a time, shallowest first.

    Each level is made with ``mkdir`` (no ``exist_ok``) and recorded in *created*
    right after its own ``mkdir`` succeeds, so a failure part-way still leaves every
    level made so far on the list, and a level a peer made in the meantime
    (``FileExistsError``) is never taken for ours. Paths are recorded as
    ``normpath(absolute())``, never resolved: a relative root survives a later
    ``chdir`` and ``a/../b`` names ``b``'s real parent chain. Returns that path, which
    the location is then built on.
    """
    chain: list[Path] = []
    root = Path(os.path.normpath(root.absolute()))
    probe = root
    while not probe.exists():
        chain.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    for level in reversed(chain):
        try:
            os.mkdir(level)
        except FileExistsError:
            continue
        made = os.lstat(level)
        created.append(_Created(level, location, (made.st_dev, made.st_ino)))
    if not os.path.isdir(root):
        raise FileExistsError(errno.EEXIST, "not a directory", os.fspath(root))
    return root


def _deepest_first(dirs: Sequence[_Created]) -> list[_Created]:
    return sorted(dict.fromkeys(dirs), key=lambda d: len(d[0].parts), reverse=True)


def _preflight_created_dirs(dirs: Sequence[Path]) -> None:
    """Refuse, before anything is removed, when a recorded directory holds anything else.

    A recorded directory may hold only other recorded directories (they go first).
    A repository this open created and that still exists is named as such.
    """
    recorded = set(dirs)
    for path in dirs:
        try:
            entries = os.listdir(path)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise ConflictError(f"{path} is not a directory now; nothing is removed") from exc
        extra = [e for e in entries if path / e not in recorded]
        if ".git" in extra:
            raise ConflictError(
                f"{path} still holds the repository this open created; discard it first "
                "(history(...).discard_created_repository()). Nothing is removed"
            )
        if extra:
            raise ConflictError(f"{path} is not empty; nothing is removed")


def _remove_created_dirs(
    dirs: Sequence[Path],
    *,
    preflight: bool = True,
    idents: Mapping[Path, tuple[int, int]] | None = None,
) -> None:
    """Remove *dirs* (deepest first) each only if empty; never recursive.

    Refused before anything is removed, with :class:`ConflictError`, when one is a
    symlink (a path swapped in since: removing under it would follow it) and, with
    *preflight*, when one holds anything that is not itself being removed. Otherwise
    stops at the first non-empty directory with :class:`ConflictError` naming it. A
    directory already gone is fine; one that is a file now is a ``ConflictError``.
    With *idents* (path to the ``(st_dev, st_ino)`` pinned at creation) a directory that
    is another directory now (renamed away and recreated) is refused the same way,
    before anything is removed and again at its own removal.
    """
    idents = idents or {}
    for path in dirs:
        if os.path.islink(path):
            raise ConflictError(f"{path} is a symlink now; the created directories are not removed")
        pinned = idents.get(path)
        if pinned is not None:
            try:
                now = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISDIR(now.st_mode) and (now.st_dev, now.st_ino) != pinned:
                raise ConflictError(
                    f"{path} is not the directory this open created; "
                    "the created directories are not removed"
                )
    if preflight:
        _preflight_created_dirs(dirs)
    recorded = set(dirs)
    for path in dirs:
        # Walk from the nearest ancestor this open did not make, with no-follow
        # descriptors: a created directory swapped for a symlink after the check
        # above can never redirect the removal (athenaeum#3505).
        anchor = path.parent
        while anchor in recorded and anchor.parent != anchor:
            anchor = anchor.parent
        try:
            anchor_fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise ConflictError(f"{anchor} is not a directory now; {path} is not removed") from exc
        try:
            _paths.remove_empty_dirs_under(
                anchor_fd,
                path.relative_to(anchor).parts,
                last_only=True,
                expect_identity=idents.get(path),
            )
        except _paths.DirectoryReplaced as exc:
            raise ConflictError(
                f"{path} is not the directory this open created; it is not removed"
            ) from exc
        except _paths.PathRefused as exc:
            raise ConflictError(
                f"{path} is behind a symlink now; the created directories are not removed"
            ) from exc
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise ConflictError(f"{path} is not empty; it is not removed") from exc
            if exc.errno == errno.ENOTDIR:
                raise ConflictError(f"{path} is not a directory now; it is not removed") from exc
            raise
        finally:
            os.close(anchor_fd)


#: The namespaces ``namespace_modes`` may name: what ``athenaeum init`` writes.
_MODE_NAMESPACES = frozenset({"pages", "raw", "config", "state"})


def _checked_modes(namespace_modes: Mapping[str, int] | None) -> dict[str, int]:
    """*namespace_modes* checked: only :data:`_MODE_NAMESPACES`, plain ``0o000``-``0o777``."""
    modes = dict(namespace_modes or {})
    refused = sorted(set(modes) - _MODE_NAMESPACES)
    if refused:
        raise ValueError(
            f"namespace_modes may name only {sorted(_MODE_NAMESPACES)}, not {refused}"
        )
    for ns, mode in modes.items():
        if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 0o777:
            raise ValueError(
                f"namespace_modes[{ns!r}] must be a permission between 0o000 and 0o777 "
                f"(no setuid, setgid or sticky bit), not {mode!r}"
            )
    return modes


#: For a namespace named here the mode applies ONLY to these files; every other file of
#: the namespace keeps its own mode (``0600``). ``state`` holds personal data in its
#: other files (``registry.json``, the ``_*.json`` ledgers), and init writes only its index.
_MODE_FILE_ALLOWLIST: Mapping[str, tuple[str, ...]] = {"state": ("_index.md",)}


def _with_modes(
    layout: Mapping[str, NamespaceLayout], modes: Mapping[str, int]
) -> Mapping[str, NamespaceLayout]:
    out: dict[str, NamespaceLayout] = {}
    for ns, spec in layout.items():
        if ns not in modes:
            out[ns] = spec
        elif ns in _MODE_FILE_ALLOWLIST:
            pairs = tuple((name, modes[ns]) for name in _MODE_FILE_ALLOWLIST[ns])
            out[ns] = dataclasses.replace(spec, name_modes=pairs)
        else:
            out[ns] = dataclasses.replace(spec, mode=modes[ns])
    return out


def _mark_store_root(locations: Mapping[str, _Location]) -> Path | None:
    """Write the store's marker (a minimal ``athenaeum.yaml``) at the knowledge root when
    it has none (operator ruling on athenaeum#3646, 2026-12-14): called on a store's first
    allowed write, so a store opened only to read writes nothing.

    Every store in use then carries its marker, so a write under it through a view no
    open store owns is refused (:func:`athenaeum.storage.wiki_dir._store_root_of`). An
    existing file is never touched. A main store in memory, or a root that does not
    exist, has nothing to mark. A root that cannot be written (a read-only mount opened
    for reading) is not refused for it: the failure is logged once per root. Returns the
    knowledge root when this call wrote the marker, else ``None``.
    """
    main = locations.get(DEFAULT_ADAPTER_NAME)
    if main is None or main.root is None or not os.path.isdir(main.root):
        return None
    if local.has_config(main.root):
        return None  # a configured (or already marked) store: nothing to create
    _refuse_marker_over_home(Path(main.root))
    try:
        return Path(main.root) if local.ensure_config_marker(main.root) else None
    except OSError as exc:
        key = os.fspath(main.root)
        if key not in _MARKER_FAILURES:
            _MARKER_FAILURES.add(key)
            _log.warning(
                "could not write the store marker athenaeum.yaml at %s (%s); writes under "
                "it through a view no open store owns are not detected",
                key,
                exc,
            )
        return None


def _refuse_marker_over_home(root: Path) -> None:
    """Refuse to mark the home directory, the filesystem root or any ancestor of home.

    Every write under a marked directory that no open store owns is refused, so a marker
    there would turn the whole home directory into one store's content (athenaeum#3646).
    A store whose root is one of them cannot write: it raises
    :class:`~athenaeum.storage.local.LocalRefusal` naming the directory, before the write.
    """
    try:
        holds_home = _paths.is_within_path(os.path.expanduser("~"), root)
    except _paths.PathRefused:
        holds_home = True  # not provably apart from home: fail closed
    if holds_home:
        raise local.LocalRefusal(
            f"refusing to make {os.fspath(root)!r} a store's root: it is the home directory, "
            "the filesystem root or a directory that contains the home directory, and every "
            "write under a store's root must go through that store. Give the store a "
            "directory of its own (for example ~/knowledge)"
        )


#: Roots whose marker could not be written, so the warning is logged once.
_MARKER_FAILURES: set[str] = set()


def open_store(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    *,
    create: bool = False,
    authorizer: Authorizer | None = None,
    stamper: SourceStamper | None = None,
    cache_dir: Path | str | None = None,
    vault_read_allowed: VaultReadCheck | None = None,
    classifier: Classifier | None = None,
    class_read_policy_unrestricted: bool = False,
    seed_message: str | None = None,
    create_surfaces: bool = True,
    namespace_modes: Mapping[str, int] | None = None,
) -> StorageFacade:
    """Build the facade: one backend per location of *config*.

    The default location is the whole knowledge root; every other location is a
    single surface root. Each location's root is registered with the local face
    (:func:`athenaeum.storage.local.register_store_location`), which then refuses
    a machine-local kind inside it. *authorizer* defaults to
    :class:`~athenaeum.storage.authz.DefaultAuthorizer` over today's checks
    (*vault_read_allowed* is its per-caller vault read predicate,
    ``(caller, location) -> bool``). *classifier* finds the spans of free text a
    rule acts on before a raw, queue, quarantine or page object is written; it
    defaults to :class:`athenaeum.sensitivity_routing.SensitivityClassifier` over
    *config* when value routing is on (athenaeum#3239). The vault join checks a
    class's ``read_policy`` first: the install's owner (``system:cli`` / ``hook`` /
    ``scheduled``) is authorized for every class, anyone else reads only a class marked
    ``access: open`` (athenaeum#3457). *class_read_policy_unrestricted* ``True`` skips
    that class check for every caller, for a server whose own access decision is the
    gate.

    With *create*, *seed_message* makes the knowledge root's repository and its first
    commit in the one step (:meth:`GitBackend.open`); what happened is
    ``store.init_result(DEFAULT_ADAPTER_NAME)``. *create_surfaces* ``False`` creates
    only the knowledge root: a surface living in a directory of its own (``excluded/``)
    is not made. *namespace_modes* (``{namespace: mode}``) sets the mode a new file gets
    in those namespaces of the knowledge root (before the umask), e.g. ``{"pages":
    0o666, "raw": 0o666}`` for ordinary ``0644`` files; the default is each
    namespace's own mode (``0600``). A sensitive location stays ``0600`` whatever is
    asked. All three default to today's behaviour.
    """
    from athenaeum.storage_settings import (
        resolve_privacy_rules,
        resolve_storage_git_hooks_and_signing,
        resolve_storage_history,
    )

    if resolve_privacy_rules(config) is not None:
        # A privacy rule with no private place is refused before anything is written.
        configured_routes(config)
    warn_class_routes(config)
    root = Path(knowledge_root)
    # Fixed here, so that everything this store writes, and a reopened one too, follows
    # one directory when the environment changes afterwards (athenaeum#3181).
    cache_dir = local.cache_root(cache_dir)
    # What this open was asked for, kept so a directory view can reopen the store after
    # the caller drops it (:func:`_revive`). Never ``create`` or a seed.
    options: dict[str, Any] = {
        "authorizer": authorizer,
        "stamper": stamper,
        "cache_dir": cache_dir,
        "vault_read_allowed": vault_read_allowed,
        "classifier": classifier,
        "class_read_policy_unrestricted": class_read_policy_unrestricted,
        "namespace_modes": namespace_modes,
    }
    history = resolve_storage_history(config)
    # athenaeum#3507: the git hooks-and-signing setting of this config, carried by each git
    # backend. No config means no setting: nothing is recorded, nothing else is changed.
    hooks_and_signing = (
        None if config is None else resolve_storage_git_hooks_and_signing(config)
    )
    modes = _checked_modes(namespace_modes)
    if seed_message is not None and (
        labelled(config)
        or own_rules(config)
        or RawScreening(config, root, cache_dir=cache_dir).active
    ):
        raise ValueError(
            "seed_message is refused while raw screening is configured: it would commit "
            "unscreened raw files; open without it and call history(...).seed(message)"
        )
    locations: dict[str, _Location] = {}
    created_dirs: list[_Created] = []
    memory_main = main_store_backend(config) == "memory"
    # athenaeum#3506: the outside folders a symlink under raw/ may lead to. Declared in
    # ``storage.intake_roots``, read only, and none until the first run has recorded them.
    # Each is pinned to the directory it was when checked here (device and inode).
    intake = _intake_roots.usable(config, root, cache_dir)
    try:
        for name, adapter in available_adapters(config).items():
            if name == DEFAULT_ADAPTER_NAME:
                loc_root, layout = root, KNOWLEDGE_ROOT_LAYOUT
                layout = _with_modes(layout, modes)
            else:
                loc_root, layout = adapter.resolve_root(root), SURFACE_LAYOUT
            if memory_main and adapter.backend is None:
                # athenaeum#3517: the main store in memory. Nothing is made on disk, with
                # ``create`` or without; the root is only the token its paths are named by.
                locations[name] = _Location(
                    name,
                    adapter,
                    _memory_backend(name, loc_root),
                    None,
                    layout,
                    adapter.history or history,
                    token=os.fspath(loc_root),
                )
                continue
            locations[name] = _build_location(
                name,
                adapter,
                loc_root,
                layout,
                history,
                create and (create_surfaces or name == DEFAULT_ADAPTER_NAME),
                seed_message,
                created_dirs,
                hooks_and_signing,
                [
                    (r.link, r.identity, r.target) if r.extra else (r.link, r.identity)
                    for r in intake
                    if r.identity is not None
                ]
                if name == DEFAULT_ADAPTER_NAME
                else None,
            )
        for location in locations.values():
            if location.root is not None:
                local.register_store_location(location.root)
        if authorizer is None:
            # athenaeum#3292: the entry point's authorizer (the access module's), when
            # one is installed; otherwise today's checks.
            factory = current_authorizer_factory()
            authorizer = (
                factory(config, root, vault_read_allowed=vault_read_allowed, cache_dir=cache_dir)
                if factory is not None
                else DefaultAuthorizer(config, root, vault_read_allowed=vault_read_allowed)
            )
        if stamper is None:
            # athenaeum#3293: the entry point's stamper (the access module's), when one
            # is installed; otherwise raw items are stored as given.
            stamper_factory = current_stamper_factory()
            stamper = stamper_factory(config, root) if stamper_factory is not None else NoStamper()
        if classifier is None and _screen.routing_enabled(config):
            from athenaeum import sensitivity_routing

            classifier = cast(Classifier, sensitivity_routing.SensitivityClassifier(config))
        store = StorageFacade(
            config=config,
            knowledge_root=root,
            locations=locations,
            authorizer=authorizer,
            stamper=stamper,
            cache_dir=cache_dir,
            classifier=classifier,
            class_read_policy_unrestricted=class_read_policy_unrestricted,
            intake_roots=intake,
        )
        note_private_root(config, Path(root))
        holds = store._screening.active or labelled(config) or own_rules(config)
        if holds and not has_raw_hold(root):
            # Whole-directory commits made behind the facade's back (the legacy store, a
            # restore) honour the same hold; a hold the legacy store registered is kept.
            set_raw_hold(root, store._screening.hold())
        store._created_root_dirs = tuple(_deepest_first(created_dirs))
        _describe(store, config, Path(os.path.abspath(root)), options)
        _warn_if_memory_ended(store)
    except BaseException:
        # A later step failed: take back the repositories this call created, so a
        # failed create leaves nothing behind that it made.
        for built in locations.values():
            made = getattr(built.backend, "init_result", None)
            if made is not None and made.created and built.root is not None:
                shutil.rmtree(Path(built.root) / ".git", ignore_errors=True)
        try:
            made_dirs = _deepest_first(created_dirs)
            _remove_created_dirs(
                [c.path for c in made_dirs],
                preflight=False,
                idents={c.path: c.ident for c in made_dirs},
            )
        except (ConflictError, OSError):
            pass  # best effort: the original failure is the one to report
        raise
    return store


def content_reader_for(
    knowledge_root: Path | str, config: dict[str, Any] | None = None
) -> _ContentReader:
    """The content reader of the store at *knowledge_root* (athenaeum#3486).

    For a caller that holds a path and no store. The store is :func:`facade_for`'s:
    a live facade on this root when there is one (so its authorizer and vault grants
    apply), otherwise one opened with *config* (the one at *knowledge_root* when
    ``None``) and kept. Opening a fresh store per call would add a facade every
    directory view of this root then also asks. A caller that already holds a store
    passes ``store.content_reader()`` instead.
    """
    return facade_for(knowledge_root, config).content_reader()


#: The order facades were opened in: a stable order for the ones that share a root.
_SERIAL = itertools.count()

#: Every live facade, so :func:`place_file` can find the one that owns a path.
#: Weak: a facade the caller dropped stops owning anything.
#: The operations that can make a folder that is not there.
_MAKES_FILES = frozenset({"put", "append", "move", "answer"})
_OPEN_FACADES: weakref.WeakSet[StorageFacade] = weakref.WeakSet()


def close_facade(facade: StorageFacade) -> None:
    """Stop *facade* owning anything, without waiting for it to be garbage collected.

    A dropped facade leaves :data:`_OPEN_FACADES` because that set is weak; this removes
    it at once, so no owner lookup, ``place_file``, ``facade_for`` or repository gate
    sees it afterwards, exactly as for a dropped one. Everything else (the
    ``_DESCRIBED`` table, retained facades) is keyed by description, not by facade, and
    a dropped facade never cleared it either. The object itself stays usable by whoever
    still holds it. Closing twice, or a store that was never
    registered, does nothing (athenaeum#4070).
    """
    _OPEN_FACADES.discard(facade)


def _owning_facade(text: str) -> StorageFacade | None:
    """The live facade whose location root is the longest prefix of *text*, by text alone."""
    best: tuple[int, StorageFacade] | None = None
    for facade in list(_OPEN_FACADES):
        for root, _name in facade._tokens:
            prefix = os.path.normpath(root).rstrip(os.sep) + os.sep
            if text.startswith(prefix) and (best is None or len(prefix) > best[0]):
                best = (len(prefix), facade)
    return best[1] if best is not None else None


def _same_tree(one: str | os.PathLike[str], other: str | os.PathLike[str]) -> bool:
    """Whether one of two directories is the other or inside it, by identity.

    A path that cannot be resolved is not provably elsewhere, so it counts as related:
    the authorizer is asked rather than skipped.
    """
    try:
        return _related(one, other)
    except (_paths.PathRefused, PermissionError):
        return True


def _related(one: str | os.PathLike[str], other: str | os.PathLike[str]) -> bool:
    """:func:`_same_tree`, raising where a path cannot be resolved or examined."""
    return _paths.is_within_path(one, other) or _paths.is_within_path(other, one)


def _gate_repository(root: Path, op: str, paths: Sequence[Path] = ()) -> None:
    """The authorization step of a :class:`Repository` found by path (athenaeum#3519).

    What is asked about: every location whose root is at, inside or above one of
    *paths* (absolute, already resolved inside the repository), or, with no paths, at,
    inside or above the repository *root*. So a call that names where it reads is
    judged on the locations that hold those paths and the ones a listing below them
    would enter, and a call on the whole repository on every location in it. One
    refusal refuses the call: nothing is filtered out of an answer.

    Who is asked does not depend on which facades happen to be alive (athenaeum#3513).
    Every way a covered location was opened in this process is asked, as a directory
    view does it (:meth:`athenaeum.storage.wiki_dir.DirView._owners`): one whose facade
    was dropped is reopened first (:func:`_revive`), and a covered root that was once
    opened in a way that can no longer be reopened refuses the call
    (:class:`~athenaeum.storage.local.LocalRefusal`), as does a reopening that fails.
    Such a forgotten root covers what its store's own place covers: where the kernel
    put it while it was described and, by identity, wherever that directory has been
    renamed to since (:data:`_FORGOTTEN_PLACES`). So it does not refuse every repository
    because the spelling it was opened by cannot be resolved; it does when a recorded
    place no longer resolves, or when nothing was recorded.
    Facades opened the same way are asked once. A repository no store was opened on
    in this process asks nobody.

    The caller rule is the facade's own, shared and not copied: the caller comes
    from :meth:`StorageFacade._caller` and the decision from :meth:`StorageFacade._gate`
    (so a sensitive location is audited too). So a call with no ambient caller is
    refused (:class:`NoCallerError`), and whatever the authorizer decides for the
    ambient caller stands, exactly as for the same operation on the same location
    through the facade.
    """
    targets = [os.fspath(path) for path in paths] or [os.fspath(root)]

    def covered(location_root: str | os.PathLike[str]) -> bool:
        return any(_same_tree(location_root, target) for target in targets)

    with _RETAINED_LOCK:
        described = [
            (text, description)
            for (text, _uid), (description, registry) in _DESCRIBED.items()
            if registry is not None  # a memory token is in no repository
        ]
        forgotten = {lost_root: set(uids) for lost_root, uids in _FORGOTTEN.items()}
        places = {lost_root: set(was) for lost_root, was in _FORGOTTEN_PLACES.items()}
    facades = sorted(_OPEN_FACADES, key=lambda f: f._serial)  # held for the whole call
    live = {f._description.uid for f in facades if f._description is not None}
    wanted: dict[int, _Description] = {}
    for text, description in described:
        if description.uid not in live and description.uid not in wanted and covered(text):
            wanted[description.uid] = description
    for description in wanted.values():
        try:
            reopened = _revive(description)
        except (AccessDenied, NoCallerError, local.LocalRefusal):
            raise  # already a refusal: passed on as it is
        except Exception as exc:
            raise local.LocalRefusal(
                f"{op} on the repository {root} is refused: the store at "
                f"{description.knowledge_root} was opened on it earlier in this process "
                "and could not be reopened, so its checks cannot be repeated"
            ) from exc
        if reopened._description is None or reopened._description.uid != description.uid:
            raise local.LocalRefusal(
                f"{op} on the repository {root} is refused: the store at "
                f"{description.knowledge_root} did not reopen the way it was first opened"
            )
        facades.append(reopened)
        live.add(description.uid)

    above: set[tuple[int, int]] | None = None

    def target_ids() -> set[tuple[int, int]]:
        """Identity of every target's deepest existing directory and of each ancestor."""
        nonlocal above
        if above is None:
            found: set[tuple[int, int]] = set()
            for target in targets:
                fd, _remaining = _paths._containing_dir(target)
                try:
                    found.update(_paths.ancestor_ids(fd))
                finally:
                    os.close(fd)
            above = found
        return above

    def lost_covered(lost_root: str) -> bool:
        """Whether a forgotten root holds, or is held by, a target.

        Judged at each place the kernel put the root while it was described: by path,
        and by the directory's identity, so a store renamed since is still found under
        the target that now holds it. A recorded place that can no longer be resolved
        is not provably elsewhere and refuses. The spelling the root was opened by is
        judged too when it resolves; one the kernel cannot resolve (``..`` through a
        directory that is not there) says nothing about where the store is, and refuses
        only when no place was recorded.
        """
        was = places.get(lost_root, set())
        try:
            for place, ident in was:
                if any(_related(place, target) for target in targets):
                    return True
                if ident is not None and ident in target_ids():
                    return True
        except (_paths.PathRefused, PermissionError):
            return True
        try:
            return any(_related(lost_root, target) for target in targets)
        except PermissionError:
            return True
        except _paths.PathRefused:
            return not was

    for lost_root, uids in forgotten.items():
        if uids - live and lost_covered(lost_root):
            raise local.LocalRefusal(
                f"{op} on the repository {root} is refused: it holds a store location "
                "that was once opened in a way this process can no longer reopen, so its "
                "checks cannot be repeated; restart the process"
            )
    asked: set[int] = set()
    for facade in facades:
        uid = None if facade._description is None else facade._description.uid
        if uid is not None and uid in asked:
            continue  # opened the same way as one already asked: the same answer
        names = [
            loc.name
            for loc in facade._locations.values()
            if loc.root is not None and covered(loc.root)
        ]
        if names:
            if uid is not None:
                asked.add(uid)
            facade._gate(facade._caller(), op, names)


def _take_repository_lease(root: Path) -> tuple[str, str]:
    from athenaeum.storage.sync_lease import acquire_repo_lease

    return acquire_repo_lease(root)


def _release_repository_lease(root: Path) -> None:
    from athenaeum.storage.sync_lease import release_repo_lease

    release_repo_lease(root)


_git.set_repository_services(
    gate=_gate_repository, leases=(_take_repository_lease, _release_repository_lease)
)


def run_lock(root: str | os.PathLike[str], **options: Any) -> RunLock:
    """A :class:`~athenaeum.storage.runlock.RunLock` on the knowledge root *root*, not yet acquired.

    The spelled-out constructor for callers that may not import ``athenaeum.storage.runlock``
    (athenaeum#3519); *options* are ``RunLock``'s own (``wait``, ``force``,
    ``break_stale_after``, ``warn_stale_after``, ``heartbeat_interval``).
    """
    from athenaeum.storage.runlock import RunLock

    return RunLock(Path(root), **options)


def _view_roots() -> list[tuple[StorageFacade, _Location, str]]:
    """``(facade, location, root or token as absolute text)`` of every live facade.

    For a directory view (athenaeum#3517), oldest facade first. The text only names
    the directory: :func:`athenaeum.storage.paths.names_within` decides by identity
    which of them an addressed path is inside, so no spelling of a path unbinds it.
    """
    out: list[tuple[StorageFacade, _Location, str]] = []
    for facade in sorted(_OPEN_FACADES, key=lambda f: f._serial):
        out.extend((facade, location, text) for location, text in facade._view_roots)
    return out


def _memory_backend(name: str, root: Path) -> Backend:
    """The backend for location *name* at *root*, which is kept in memory (athenaeum#3221).

    A second store opened on the same root while the first is live sees the first one's
    content, as two stores over one directory do: the run opens its store again for some
    phases, and what those write must not be lost with them. The content lasts as long as
    a live store holds it.
    """
    for facade in sorted(_OPEN_FACADES, key=lambda f: f._serial):
        for location, text in facade._view_roots:
            if location.name == name and location.root is None and _is_at(root, text):
                return location.backend
    return MemoryBackend()


@dataclass(eq=False)
class _MemoryRoot:
    """The last memory backend a root had: the backend while it lives, then its end."""

    name: str  # the location
    root: str  # absolute text
    backend: weakref.ref[MemoryBackend]
    #: Set when the backend is gone: whether it held data at that point.
    held: bool = False

    def ended(self, held: bool) -> None:
        self.held = held  # from a garbage collection: takes no lock

    def lost(self) -> bool:
        """Whether a store opened now, on a backend of its own, misses data."""
        backend = self.backend()  # still alive when only its closed store is held
        return self.held if backend is None else backend.holds_data(ignoring=_BOOKKEEPING)


#: Namespaces that hold only a backend's own leases and journals, never a user's data.
_BOOKKEEPING = (_lease.JOURNAL,)

#: One entry for each root that has a memory backend, or had one that ended with data.
_MEMORY_ROOTS: list[_MemoryRoot] = []
_MEMORY_ROOTS_LOCK = threading.Lock()


def _warn_if_memory_ended(store: StorageFacade) -> None:
    """Log one warning when *store* starts empty on a root whose memory store held data.

    A memory location's content ends with the last store open on its root
    (:func:`_memory_backend`). The next store to open the root would otherwise find
    nothing there without a word (athenaeum#4288).
    """
    lost: list[str] = []
    with _MEMORY_ROOTS_LOCK:
        for location, text in store._view_roots:
            backend = location.backend
            if not isinstance(backend, MemoryBackend):
                continue
            earlier = [r for r in _MEMORY_ROOTS if r.name == location.name and _is_at(text, r.root)]
            if any(r.backend() is backend for r in earlier):
                continue  # shared with a live store: nothing ended
            if any(r.lost() for r in earlier):
                lost.append(location.name)
            entry = _MemoryRoot(location.name, text, weakref.ref(backend))
            backend.when_ended(entry.ended, ignoring=_BOOKKEEPING)
            _MEMORY_ROOTS[:] = [
                r
                for r in _MEMORY_ROOTS
                if r not in earlier and (r.held or r.backend() is not None)
            ] + [entry]
    if lost:
        _log.warning(
            "the store at %s is kept in memory and starts empty: an earlier store there "
            "held data, which ended with it (locations: %s)",
            os.path.abspath(store._knowledge_root),
            ", ".join(sorted(lost)),
        )


def _is_at(root: str | os.PathLike[str], text: str) -> bool:
    """Whether *root* is the directory *text* names, by identity, any spelling of it."""
    try:
        return _paths.names_within(root, [text])[0] == []
    except _paths.PathRefused:
        return False


def _in_memory(path: str | os.PathLike[str]) -> tuple[StorageFacade, _Location, str] | None:
    """The live facade and in-memory location that own *path*, and its name in there.

    The innermost location wins, and the newest facade among equals, as
    :func:`facade_for` picks one. ``None`` when no live store keeps *path* in memory.
    """
    roots = [
        entry
        for facade in sorted(_OPEN_FACADES, key=lambda f: f._serial, reverse=True)
        if any(location.root is None for location, _text in facade._view_roots)
        for entry in ((facade, location, text) for location, text in facade._view_roots)
    ]
    if not roots:
        return None
    try:
        found = _paths.names_within(path, [text for _facade, _location, text in roots])
    except _paths.PathRefused:
        return None
    owners = [(names, root) for names, root in zip(found, roots) if names is not None]
    if not owners:
        return None
    names, (facade, location, _text) = min(owners, key=lambda owner: len(owner[0]))
    return None if location.root is not None else (facade, location, "/".join(names))


def _memory_probe(path: Path, resolved: Path, listable: bool) -> local.PathProbe | None:
    """What :func:`athenaeum.storage.local.probe` says of a path kept in memory."""
    owner = _in_memory(path)
    if owner is None:
        return None
    _facade, location, name = owner
    engine = _MemoryEngine(
        location.backend,
        location.layout if location.layout is not None else SURFACE_LAYOUT,
        _classify,
        "",
        "",
    )
    stamp = engine.stamp(name) if name else None
    if stamp is not None:
        return local.PathProbe(
            exists=True,
            is_dir=False,
            is_symlink=False,
            resolved=resolved,
            is_file=True,
            size=stamp.size,
            mtime_ns=stamp.mtime_ns,
            ctime_ns=stamp.ctime_ns,
            ino=stamp.ino,
            listable=False if listable else None,
        )
    modified = engine.dir_modified_ns(name)
    if modified is None:
        return None
    return local.PathProbe(
        exists=True,
        is_dir=True,
        is_symlink=False,
        resolved=resolved,
        size=0,
        mtime_ns=modified,
        ctime_ns=modified,
        ino=0,
        listable=True if listable else None,
    )


def _memory_tree_stamp(path: str | os.PathLike[str]) -> str:
    """:func:`athenaeum.storage.local.tree_stamp` of a folder kept in memory; ``""`` when
    it is not one."""
    if not in_memory(path):
        return ""
    rows = [
        f"{meta.key.name}:{meta.size}:{meta.version}" for meta in dir_view(path).files.list()
    ]
    return hashlib.sha256("\n".join(sorted(rows)).encode("utf-8")).hexdigest()[:16]


def _memory_config(knowledge_root: str | os.PathLike[str]) -> dict[str, Any] | None:
    """The configuration of the live store whose main location, at *knowledge_root*, is in
    memory; ``None`` when there is none. Such a root has no ``athenaeum.yaml`` to read."""
    owner = _in_memory(knowledge_root)
    if owner is None or owner[1].name != DEFAULT_ADAPTER_NAME or owner[2]:
        return None
    return copy.deepcopy(owner[0]._config or {})


#: Facades :func:`facade_for` opened, newest last; at most :data:`_RETAINED_MAX`.
#: Keyed by the root as text and a fingerprint of the configuration it was opened with.
_RETAINED: OrderedDict[tuple[str, str], StorageFacade] = OrderedDict()
_RETAINED_MAX = 8
_RETAINED_LOCK = threading.RLock()


@dataclass(frozen=True, eq=False)
class _Description:
    """What a facade was opened with: enough to open an equal one.

    ``config`` is a private deep copy, so changing the caller's dictionary after the
    open changes nothing here. ``uid`` is never reused.
    """

    uid: int
    config: dict[str, Any] | None
    fingerprint: str
    knowledge_root: Path
    options: dict[str, Any]


#: Every distinct way each location root was opened: ``(root as absolute text,
#: description uid) -> (description, the root as the store-location registry spells it,
#: or None for a memory token)``, newest last, at most :data:`_DESCRIBED_MAX` entries.
#:
#: A facade is held weakly, so one its caller dropped stops answering for its
#: directories. A directory view that then addresses one of them must not fall back to
#: plain file access (the authorizer would silently stop being asked), so it reopens
#: the store from EVERY description that covers the path and asks them all: the last
#: one to open a root does not get to speak for the stricter ones before it.
_DESCRIBED: OrderedDict[tuple[str, int], tuple[_Description, str | None]] = OrderedDict()
_DESCRIBED_MAX = 64
_UIDS = itertools.count(1)

#: Roots (registry spelling, or token text) of descriptions that fell out of
#: :data:`_DESCRIBED`, with the uids lost. Such a root can no longer be reopened the way
#: it was once opened, so a view refuses it unless a facade with that very description
#: is still live. A uid leaves only when the store is opened again in the very same way
#: at the very same place (:func:`_describe`), which puts the description back in
#: :data:`_DESCRIBED`; nothing else shrinks this: forgetting a refusal would be failing
#: open.
_FORGOTTEN: dict[str, set[int]] = {}
_FORGOTTEN_TOKENS: list[str] = []

#: The forgotten descriptions themselves, by uid, oldest first, so an identical opening
#: can be recognised (athenaeum#3554). The option objects are held, not their ids: an
#: object that is still referenced cannot have its identity reused by another. At most
#: :data:`_FORGOTTEN_DESCRIPTIONS_MAX`; one that falls out can never be reconnected, and
#: its roots stay refused.
_FORGOTTEN_DESCRIPTIONS: OrderedDict[int, _Description] = OrderedDict()
_FORGOTTEN_DESCRIPTIONS_MAX = 256

#: Where each forgotten root was while it was described, keyed as :data:`_FORGOTTEN` is:
#: ``(path, identity)`` pairs from :func:`_place_now`, taken when the store was opened
#: and not when it was forgotten. The key keeps the caller's spelling, which may never
#: have been resolvable (``t/new/../k`` where ``new`` never existed: the store is at
#: ``t/k``) or may stop being so (``t/link/../k`` once ``link`` is removed: the store is
#: wherever ``link`` led). Without this the repository gate could only call such a root
#: "not provably elsewhere" and refuse every repository in the process (athenaeum#3513).
_FORGOTTEN_PLACES: dict[str, set[tuple[str, tuple[int, int] | None]]] = {}

#: The same for the roots still in :data:`_DESCRIBED`, by its key.
_DESCRIBED_PLACES: dict[tuple[str, int], set[tuple[str, tuple[int, int] | None]]] = {}


def _place_now(spelling: str) -> tuple[str, tuple[int, int] | None] | None:
    """Where the kernel puts *spelling* at this moment, or ``None`` if it cannot say.

    The path is the one the kernel reports for the deepest existing directory it
    reaches (symlinks and ``..`` in an ``open``'s order, never the textual collapse,
    which names another directory when ``..`` follows a symlink), with the names that
    are yet to be created after it. The ``(st_dev, st_ino)`` is given when the directory
    itself exists: a directory keeps its identity when it is renamed, so the place can
    be recognised afterwards under another name.
    """
    try:
        fd, remaining = _paths._containing_dir(spelling)
    except (_paths.PathRefused, OSError):
        return None
    try:
        ident = _paths.identity(fd)
        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is not None:  # macOS
            raw = fcntl.fcntl(fd, getpath, bytes(1024))
            reached = os.fsdecode(raw.split(b"\0", 1)[0])
        else:  # Linux
            reached = os.readlink(f"/proc/self/fd/{fd}")
        st = os.stat(reached)
    except OSError:
        return None
    finally:
        os.close(fd)
    if not os.path.isabs(reached) or (st.st_dev, st.st_ino) != ident:
        return None  # not a name of the directory that was reached
    return os.path.join(reached, *remaining), (None if remaining else ident)


_BY_IDENTITY = ("authorizer", "stamper", "vault_read_allowed", "classifier")


def _same_options(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two sets of open options are the same: objects by identity, values by value.

    Identity, not equality, on purpose: a looser authorizer must never pass for a stricter
    one (athenaeum#3554). The cost falls on callers that build a fresh callable per open
    (a new ``vault_read_allowed`` lambda on every call): each open is then a new
    description, about 32 such opens push older ones out of the
    :data:`_DESCRIBED_MAX`-entry table, and their roots stay refused by directory views
    until the process restarts. Pass a stable, module- or instance-level callable when
    the same store is opened repeatedly (athenaeum#3513).
    """
    for key in a.keys() | b.keys():
        left, right = a.get(key), b.get(key)
        if key in _BY_IDENTITY:
            if left is not right:
                return False
        elif key == "cache_dir":
            if (None if left is None else os.fspath(left)) != (
                None if right is None else os.fspath(right)
            ):
                return False
        elif left != right:
            return False
    return True


def _view_root_places(
    store: StorageFacade,
) -> list[tuple[str, str | None, set[tuple[str, tuple[int, int] | None]]]]:
    """``(root as absolute text, registry spelling or None for a memory token, where the
    kernel puts the root at this moment)`` for each of *store*'s location roots."""
    out: list[tuple[str, str | None, set[tuple[str, tuple[int, int] | None]]]] = []
    for location, text in store._view_roots:
        registry = (
            None
            if location.root is None
            else os.fspath(Path(location.root).expanduser().absolute())
        )
        places = (
            set()  # a memory token is at no place
            if registry is None
            else {
                place
                for spelling in (registry, text)
                if (place := _place_now(spelling)) is not None
            }
        )
        out.append((text, registry, places))
    return out


def _placed_as_forgotten(
    lost_root: str, registry: str | None, places: set[tuple[str, tuple[int, int] | None]]
) -> bool:
    """Whether a forgotten root is, at this moment, exactly where it was recorded.

    Every recorded place (path and directory identity) must be one of *places*: a
    directory renamed away, replaced by another under the same name, or created since
    is another place, and a root with no recorded place cannot be shown to be the same
    one. A memory token has no place; its text is the whole of what it names.
    """
    if registry is None:
        return True
    was = _FORGOTTEN_PLACES.get(lost_root, set())
    return bool(was) and was <= places


def _describe(
    store: StorageFacade, config: dict[str, Any] | None, root: Path, options: dict[str, Any]
) -> None:
    """Record how *store* was opened, under the uid of an identical earlier opening.

    Identical: the same configuration, the same knowledge root, and the same options
    (:func:`_same_options`: the authorizer and the other callables are the very same
    objects, never merely equal ones). An opening identical to a forgotten one at the
    very place it was forgotten at is that description again (athenaeum#3554): it goes
    back into :data:`_DESCRIBED` and the root stops being refused for it. Anything else
    is a new description, and answers for no forgotten one.
    """
    fingerprint = _config_fingerprint(config)
    with _RETAINED_LOCK:
        roots = _view_root_places(store)

        def same(d: _Description) -> bool:
            return (
                d.fingerprint == fingerprint
                and d.knowledge_root == root
                and _same_options(d.options, options)
            )

        def lost_here(uid: int) -> list[tuple[str, str | None, set[Any]]]:
            return [
                (text if registry is None else registry, registry, places)
                for text, registry, places in roots
                if uid in _FORGOTTEN.get(text if registry is None else registry, ())
            ]

        def reconnects(d: _Description) -> bool:
            # All of it or none: a reconnected description is live under its old uid, so
            # it must not be met while one of its forgotten roots is somewhere else, or
            # is not a root of this store at all.
            here = lost_here(d.uid)
            everywhere = {lost for lost, uids in _FORGOTTEN.items() if d.uid in uids}
            return (
                bool(here)
                and everywhere == {lost for lost, _registry, _places in here}
                and all(_placed_as_forgotten(*lost) for lost in here)
            )

        description = next((d for d, _registry in _DESCRIBED.values() if same(d)), None)
        if description is None:
            description = next(
                (d for d in _FORGOTTEN_DESCRIPTIONS.values() if same(d) and reconnects(d)),
                None,
            )
        if description is None:
            kept = dict(options)
            if kept.get("namespace_modes") is not None:
                kept["namespace_modes"] = dict(kept["namespace_modes"])
            description = _Description(
                next(_UIDS), copy.deepcopy(config), fingerprint, root, kept
            )
        for lost_root, registry, places in lost_here(description.uid):
            if not _placed_as_forgotten(lost_root, registry, places):
                continue  # somewhere else now: this root stays forgotten
            _FORGOTTEN[lost_root].discard(description.uid)
            if not _FORGOTTEN[lost_root]:
                del _FORGOTTEN[lost_root]
                _FORGOTTEN_PLACES.pop(lost_root, None)
                if lost_root in _FORGOTTEN_TOKENS:
                    _FORGOTTEN_TOKENS.remove(lost_root)
        if not any(description.uid in uids for uids in _FORGOTTEN.values()):
            _FORGOTTEN_DESCRIPTIONS.pop(description.uid, None)
        for text, registry, places in roots:
            _DESCRIBED[(text, description.uid)] = (description, registry)
            if registry is not None:
                _DESCRIBED_PLACES.setdefault((text, description.uid), set()).update(places)
            _DESCRIBED.move_to_end((text, description.uid))
        while len(_DESCRIBED) > _DESCRIBED_MAX:
            (text, uid), (gone, registry) = _DESCRIBED.popitem(last=False)
            lost_root = text if registry is None else registry
            _FORGOTTEN.setdefault(lost_root, set()).add(uid)
            _FORGOTTEN_PLACES.setdefault(lost_root, set()).update(
                _DESCRIBED_PLACES.pop((text, uid), ())
            )
            if registry is None and text not in _FORGOTTEN_TOKENS:
                _FORGOTTEN_TOKENS.append(text)
            _FORGOTTEN_DESCRIPTIONS[uid] = gone
            _FORGOTTEN_DESCRIPTIONS.move_to_end(uid)
        while len(_FORGOTTEN_DESCRIPTIONS) > _FORGOTTEN_DESCRIPTIONS_MAX:
            _FORGOTTEN_DESCRIPTIONS.popitem(last=False)
        store._description = description


def _described() -> list[tuple[str, _Description]]:
    """``(location root as absolute text, description)`` for every way a root was opened."""
    with _RETAINED_LOCK:
        return [(text, description) for (text, _uid), (description, _r) in _DESCRIBED.items()]


def _forgotten_tokens() -> list[str]:
    with _RETAINED_LOCK:
        return list(_FORGOTTEN_TOKENS)


def _forgotten_unmet(root: str, live: set[int]) -> bool:
    """Whether *root* was once opened in a way that is neither live nor reopenable."""
    with _RETAINED_LOCK:
        return bool(_FORGOTTEN.get(root, set()) - live)


def _revive(description: _Description) -> StorageFacade:
    """Reopen, and keep, a store exactly as *description* says it was opened."""
    with _RETAINED_LOCK:
        opened = open_store(
            copy.deepcopy(description.config), description.knowledge_root, **description.options
        )
        # Kept under a key ``facade_for`` never asks for: this facade carries the
        # original caller's authorizer, which is not what a configuration alone means.
        key = (os.fspath(description.knowledge_root), f"revived:{opened._serial}")
        _RETAINED[key] = opened
        while len(_RETAINED) > _RETAINED_MAX:
            _RETAINED.popitem(last=False)
        return opened


def _audit_ledgers() -> list[Path]:
    """The access-audit ledger of every live facade."""
    relpath = local.kind("access_audit").relpath
    caches = {facade._audit_cache_dir for facade in list(_OPEN_FACADES)}
    found = {cache / relpath for cache in caches}
    for cache in caches:
        found.update(ledger_bounds.Segments(cache).paths())
    return sorted(found)


def _fingerprint_keys(value: Any) -> Any:
    """*value* with every mapping key made a string that keeps its type apart.

    YAML reads keys such as ``yes`` or ``1`` as non-strings, and ``json.dumps`` cannot
    sort a mapping that mixes key types. A string key keeps its text; any other key
    becomes its type name and ``repr``, so ``True`` and ``"True"`` stay distinct.
    """
    if isinstance(value, Mapping):
        return {
            (key if isinstance(key, str) else f"\x00{type(key).__name__}:{key!r}"): (
                _fingerprint_keys(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_fingerprint_keys(item) for item in value]
    return value


def _config_fingerprint(config: dict[str, Any] | None) -> str:
    text = json.dumps(_fingerprint_keys(config), sort_keys=True, default=repr)
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _is_root_of(facade: StorageFacade, knowledge_root: str) -> bool:
    """Whether *knowledge_root* is *facade*'s knowledge root, by identity (any spelling)."""
    try:
        found = _paths.names_within(knowledge_root, [os.path.abspath(facade._knowledge_root)])
    except _paths.PathRefused:
        return False
    return found[0] == []


def facade_for(
    knowledge_root: str | os.PathLike[str], config: dict[str, Any] | None = None
) -> StorageFacade:
    """The facade of *knowledge_root*: a live one, or one opened and kept (athenaeum#3517).

    A facade somebody else opened on this root and still holds is returned as it is,
    whatever *config* says (the newest when there are several): the caller's own store
    wins over one this function kept. Otherwise the facade this function opened
    earlier for the same root and the same configuration is returned, or one is opened
    with *config* (``load_config(knowledge_root)`` when ``None``) and kept alive in a
    small process-level table (the eight most recently used). A different
    configuration is a different entry, never a stale facade. The root is matched by
    identity, so any spelling of it finds the same facade. Never creates the root.
    The caller is ambient, as for every facade call.
    """
    text = os.path.abspath(os.fspath(knowledge_root))
    with _RETAINED_LOCK:
        kept = {id(facade) for facade in _RETAINED.values()}
        for live in sorted(_OPEN_FACADES, key=lambda f: f._serial, reverse=True):
            if id(live) not in kept and _is_root_of(live, text):
                return live
        if config is None:
            from athenaeum.storage.loading import load_config

            config = load_config(Path(knowledge_root))
        fingerprint = _config_fingerprint(config)
        for key, facade in _RETAINED.items():
            if key[1] == fingerprint and _is_root_of(facade, text):
                _RETAINED.move_to_end(key)
                return facade
        opened = open_store(config, Path(knowledge_root))
        _RETAINED[(text, fingerprint)] = opened
        while len(_RETAINED) > _RETAINED_MAX:
            _RETAINED.popitem(last=False)
        return opened


#: The layout namespace a location must hold to stand for a ``wiki/`` or ``raw/`` folder.
_CONTENT: dict[str, str] = {"wiki": "pages", "raw": "raw"}


def location_of(
    store: StorageFacade,
    folder: str | os.PathLike[str],
    namespace: Literal["wiki", "raw"],
) -> str:
    """The location of *store* whose *namespace* folder *folder* is (athenaeum#3919).

    *folder* is the ``wiki/`` (``raw/``) directory of *store*'s default location, which
    gives ``DEFAULT_ADAPTER_NAME``, or
    the root of another location of *store* whose layout holds *namespace*'s content,
    which gives that location's name. A surface holds pages at its top, so its root is
    a ``"wiki"`` location and never a ``"raw"`` one. The folder is compared by identity
    (device and inode, any spelling of it), never by text prefix, and only *store* is
    searched: this never opens a store or makes one over the folder.

    This is how a command turns a ``--wiki-root`` / ``--raw-root`` folder the user
    names into a location of the store it opened. Any other folder (one inside the
    store that is neither, or one outside it) raises :class:`TypeError` naming
    the folder and the store, with what to pass instead.
    """
    if namespace not in ("wiki", "raw"):
        raise ValueError(f"namespace must be 'wiki' or 'raw', not {namespace!r}")
    path = os.path.abspath(os.path.expanduser(os.fspath(folder)))
    for name, loc in store._locations.items():
        root = loc.root if loc.root is not None else loc.token
        if root is None:
            continue
        try:
            relative = _paths.names_within(path, [root])[0]
        except (_paths.PathRefused, OSError):
            continue
        if name == DEFAULT_ADAPTER_NAME:
            if relative == [namespace]:
                return name
        elif relative == [] and loc.layout is not None and _CONTENT[namespace] in loc.layout:
            return name
    raise TypeError(
        f"{path!r} is not the {namespace}/ folder of the store at "
        f"{store._knowledge_root!r} or the root of one of its locations. Pass "
        f"<knowledge-root>/{namespace}, or declare the folder as a location of the store "
        "in its storage configuration (athenaeum#3919)"
    )


#: The default of a converted public parameter, so a call that passes nothing is told
#: apart from one that passes ``None`` (athenaeum#3917).
MISSING: Any = object()


def root_arg(
    store: Any, kind: str, *, default: Any = MISSING, location: str | None = None
) -> Any:
    """The directory of *store* that a converted root parameter stands for (athenaeum#3917).

    *store* is the converted parameter: an open store. The directory comes back from the
    store's :meth:`~athenaeum.storage.StorageFacade.directory`, so the function's
    path-based body runs on the directory the old *kind* parameter (``knowledge_root``,
    ``wiki_root`` or ``raw_root``) named. With no argument given, *default* (the old
    parameter's default) is returned when there is one; otherwise ``TypeError`` is raised.
    A folder raises ``TypeError`` too (athenaeum#3919): pass the store, and a surface as
    *location*.

    *location* names the store's location for a ``wiki_root`` or ``raw_root`` (a
    surface; ``None`` is the default location).
    """
    if store is MISSING:
        store = None
    if store is None:
        if default is not MISSING:
            return default
        raise TypeError("a store is required (athenaeum#3940)")
    if not isinstance(store, StorageFacade):
        raise TypeError(
            f"{kind} takes the open store, not {type(store).__name__} {store!r}: open the "
            "knowledge root with storage.facade_for and name a surface with location= "
            "(athenaeum#3919)"
        )
    if kind == "knowledge_root":
        # No location here, unlike the wiki/raw branches below: a knowledge root is the
        # store's root, and ``directory()`` with no namespace refuses one.
        return store.directory()
    located = DEFAULT_ADAPTER_NAME if location is None else location
    if kind == "wiki_root":
        return store.directory("wiki", location=located)
    if kind == "raw_root":
        return store.directory("raw", location=located)
    raise ValueError(f"kind must be knowledge_root, wiki_root or raw_root, not {kind!r}")


def compile_wiki(store: Any, wiki_location: str | None) -> tuple[Resolved, Path, Path]:
    """The wiki a per-file compile writes, its folder, and the knowledge root.

    *store* is the open store of the knowledge root and *wiki_location* one of its
    locations (``None``: the default one). A folder is refused (athenaeum#3919): the
    compile reads the knowledge root and writes the wiki through one store.
    """
    if not isinstance(store, StorageFacade):
        raise TypeError(
            f"store must be an open StorageFacade, not {type(store).__name__}: open the "
            "knowledge root with athenaeum.storage.open_facade and name a surface with "
            "wiki_location (athenaeum#3919)"
        )
    wiki = Resolved(store, wiki_location or DEFAULT_ADAPTER_NAME)
    return (
        wiki,
        root_arg(store, "wiki_root", location=wiki_location),
        root_arg(store, "knowledge_root"),
    )


#: The kinds of folder a question may act in, each with the rule of the
#: discovery that reads it.
_PAGES, _RAW, _INTAKE = "pages", "raw", "intake"


@dataclass(frozen=True)
class _OwnRoots:
    """Where *store*'s pages and intake are, and what a question never acts on."""

    roots: list[str]
    kinds: list[str]
    #: Answer records and sensitive locations, wherever they lie.
    barred: list[str]
    #: How many of the first roots are the store's own ``wiki/`` and ``raw/``,
    #: whose rules also hold for any other root inside them.
    own: int
    #: Raw source folders discovery skips whole.
    skipped: frozenset[str]


def _own_roots(store: StorageFacade, config: dict[str, Any] | None) -> _OwnRoots:
    from athenaeum.config import resolve_extra_intake_roots
    from athenaeum.storage.loading import load_config
    from athenaeum.storage.routing import available_adapters

    home = Path(store._knowledge_root)
    found: list[tuple[Path, str]] = [(home / "wiki", _PAGES), (home / "raw", _RAW)]
    barred = [home / "raw" / "answers"]
    for name, loc in store._locations.items():
        root = loc.root if loc.root is not None else loc.token
        if root is not None and loc.adapter.sensitive:
            barred.append(Path(root))
        elif root is not None and name != DEFAULT_ADAPTER_NAME:
            found.append((Path(root), _PAGES))
    if config is None:
        config = store._config if store._config is not None else load_config(home)
    skipped = _screen.out_of_scope_sources(config)
    for name, adapter in available_adapters(config).items():
        if adapter.sensitive:
            barred.append(adapter.resolve_root(home))
        elif name != DEFAULT_ADAPTER_NAME:
            found.append((adapter.resolve_root(home), _PAGES))
    extras = resolve_extra_intake_roots(home, config)
    declared = _intake_roots.intake_roots_in_use(config, home, store._cache_dir)
    found += [
        (root, _INTAKE)
        for root in [
            *extras,
            *_linked_memory(home, extras),
            *(Path(d.target) for d in declared),
        ]
    ]
    # A root that holds the whole store would take its settings and history in.
    found = [(r, kind) for r, kind in found if not _paths.is_within_path(home, r)]
    return _OwnRoots(
        [os.fspath(r) for r, _ in found],
        [kind for _, kind in found],
        [os.fspath(r) for r in barred],
        2,
        skipped,
    )


def _linked_memory(home: Path, intake: Sequence[Path]) -> list[Path]:
    """The folders that links under an intake root lead to inside the projects directory.

    Intake discovery follows those links whether or not they are declared, so
    what it reads there is the store's own.
    """
    from athenaeum.session_recovery import default_projects_root

    projects = default_projects_root()
    found: list[Path] = []
    for link in _intake_roots.linked_folders(home):
        place = home / link.link
        # The link itself sits under an intake root; where it leads is judged below.
        if any(_paths.is_within_path(place.parent, root) for root in intake):
            try:
                if _paths.is_within_path(link.target, projects):
                    found.append(Path(link.target))
            except (_paths.PathRefused, OSError):
                continue
    return found


def _is_own_file(names: Sequence[str], kind: str, skipped: frozenset[str]) -> bool:
    """Whether *names*, the path below a root of *kind*, is a page or note there."""
    # Dot names are refused everywhere: a history or an editor keeps its files there.
    if not names or not names[-1].lower().endswith(".md"):
        return False
    if any(name.startswith(".") for name in names):
        return False
    if kind == _PAGES:
        return wiki_class("/".join(names)) == "pages"
    if kind == _RAW:
        # The engine's own files directly in raw/ all start ``_``; another note
        # there is a raw memory. In a folder, discovery's skip set decides.
        if len(names) == 1:
            return not names[0].startswith("_")
        return names[0] not in skipped
    return names[-1] not in _screen.AUTO_MEMORY_SKIP_NAMES


def own_files(
    store: StorageFacade, *, config: dict[str, Any] | None = None
) -> Callable[[str | os.PathLike[str]], bool]:
    """:func:`question_may_act_on` for many paths: *store*'s roots are read once."""
    try:
        own = _own_roots(store, config)
    except (_paths.PathRefused, OSError):
        return lambda path: False

    def may_act(path: str | os.PathLike[str]) -> bool:
        try:
            found = _paths.names_within(os.fspath(path), own.roots)
            barred = _paths.names_within(os.fspath(path), own.barred)
        except (_paths.PathRefused, OSError):
            return False
        inside = [(names, kind) for names, kind in zip(found, own.kinds) if names is not None]
        if not inside or any(names is not None for names in barred):
            return False
        # The deepest root holding the file says which rule reads it.
        names, kind = min(inside, key=lambda item: len(item[0]))
        # An intake root configured inside wiki/ or raw/ opens nothing they close.
        if kind == _INTAKE and not all(
            _is_own_file(below, own.kinds[n], own.skipped)
            for n, below in enumerate(found[: own.own])
            if below is not None
        ):
            return False
        return _is_own_file(names, kind, own.skipped)

    return may_act


def question_may_act_on(
    store: StorageFacade,
    path: str | os.PathLike[str],
    *,
    config: dict[str, Any] | None = None,
) -> bool:
    """Whether a queued question may act on *path*: a question acts only on files
    of its own store.

    True when *path*, with symlinks followed, is a Markdown file of *store* that
    discovery would read: a page under a wiki or declared surface (no ``_`` or
    ``.`` name), a file in a raw source folder discovery does not skip, or a note
    under an intake root. Names starting ``.``, answer records and sensitive
    locations never are. *config* is the store's settings; ``None`` uses
    the ones it was opened with, or reads them from its directory. A path that
    cannot be resolved answers ``False``.
    """
    return own_files(store, config=config)(path)


@dataclass
class CheckedFiles:
    """The files a question was checked against, and those found moved since."""

    #: ``absolute path -> real path`` at the check.
    found: dict[str, str] = field(default_factory=dict)
    moved: list[str] = field(default_factory=list)
    #: The paths a write or delete was let through to.
    written: list[str] = field(default_factory=list)


_CHECKED: ContextVar[CheckedFiles | None] = ContextVar("athenaeum_checked_files", default=None)


def _where(path: str | os.PathLike[str]) -> str:
    """Where *path* leads now, to tell later whether it moved. No containment is
    decided from it (that is :mod:`athenaeum.storage.paths`)."""
    return os.fspath(local.probe(os.fspath(path)).resolved)


def remember_checked(found: dict[str, str], path: str | os.PathLike[str]) -> None:
    """Record in *found* the real path *path* is being checked at."""
    found[os.path.abspath(path)] = _where(path)


def pin_checked(path: str | os.PathLike[str]) -> None:
    """Hold *path* to where it is now, inside a :func:`checked_files` block."""
    checked = _CHECKED.get()
    if checked is not None:
        remember_checked(checked.found, path)


@contextlib.contextmanager
def checked_files(found: dict[str, str] | None = None) -> Iterator[CheckedFiles]:
    """Hold each file of *found* to the real path it was checked at."""
    checked = CheckedFiles({} if found is None else found)
    token = _CHECKED.set(checked)
    try:
        yield checked
    finally:
        _CHECKED.reset(token)


def refuse_if_any_moved() -> None:
    """Raise :class:`ConflictError` when any pinned file has moved since the check.

    Called before the first write, so that nothing is left half done.
    """
    checked = _CHECKED.get()
    if checked is None:
        return
    for path, pinned in checked.found.items():
        if _where(path) != pinned:
            checked.moved.append(path)
            raise ConflictError(f"{path} moved since it was checked")


def refuse_if_moved(path: str | os.PathLike[str]) -> None:
    """Raise :class:`ConflictError` when *path* no longer is the file that was checked.

    Called right before a write or a delete. A path nothing was checked for passes.
    Before the first write every pinned file is compared.
    """
    checked = _CHECKED.get()
    if checked is None:
        return
    if not checked.written:
        refuse_if_any_moved()
    pinned = checked.found.get(os.path.abspath(path))
    if pinned is not None and _where(path) != pinned:
        checked.moved.append(os.fspath(path))
        raise ConflictError(f"{os.fspath(path)} moved since it was checked")
    checked.written.append(os.fspath(path))


def roots_more_private_than(store: StorageFacade, *, location: str | None = None) -> list[Path]:
    """The surface roots that fewer may read than *store*'s wiki (athenaeum#4239).

    A sensitive surface, one that is never recalled, or another store's.
    *location* names a surface wiki to compare with (``None``: the default wiki).
    """
    from athenaeum.storage.loading import load_config
    from athenaeum.storage.routing import available_adapters

    home = Path(store._knowledge_root)
    adapters = available_adapters(load_config(home))
    own = location or DEFAULT_ADAPTER_NAME
    wiki = adapters[own]
    return [
        local.probe(adapter.resolve_root(home)).resolved
        for name, adapter in adapters.items()
        # A queue's own pages are never withheld from it.
        if name != own
        and (
            adapter.sensitive
            or not adapter.corpus_policy.recallable
            or adapter.store_id not in (None, wiki.store_id)
        )
    ]


def page_locations(store: StorageFacade) -> tuple[str, ...]:
    """The locations of *store* that hold pages, the default one first.

    Every location that is not sensitive, and each sensitive one a whole page type is
    routed to. A sensitive location that only takes field values holds no page.
    """
    from athenaeum.storage.loading import load_config
    from athenaeum.storage.routing import vault_page_roots

    home = Path(store._knowledge_root)
    config = store._config if store._config is not None else load_config(home)
    vaults = vault_page_roots(config, home)
    names = [
        name
        for name, loc in store._locations.items()
        if not loc.adapter.sensitive or name in vaults
    ]
    return tuple(sorted(names, key=lambda name: name != DEFAULT_ADAPTER_NAME))


def refused_locations(
    store: StorageFacade, surfaces: Iterable[Any], *, location: str | None = None
) -> frozenset[str]:
    """The locations among the wiki at *location* and the indexed *surfaces* that the
    ambient caller may not read.

    Empty, with nothing asked, where the wiki is the only one: a caller who may not read
    that is refused each page as before.
    """
    from athenaeum.storage.routing import as_indexed_surface

    # A surface's prefix is its location's name; an intake folder is part of the wiki's.
    names = [
        s.prefix
        for s in map(as_indexed_surface, surfaces)
        if not s.intake and s.prefix in store._locations
    ]
    if not names:
        return frozenset()
    names.append(location or DEFAULT_ADAPTER_NAME)
    return frozenset(name for name in names if store.read_refusal(name) is not None)


def is_refused_location(store: StorageFacade, location: str) -> bool:
    """Whether the ambient caller may not read *location*. One this store does not know, for
    it was opened with other settings, is not refused; a server's store knows all of its own.
    A refusal is logged as a denied read. A yes is not logged: nothing has been read yet.
    """
    if location not in store._locations or not store.would_refuse_read(location):
        return False
    return store.read_refusal(location) is not None


def side_view(
    store: StorageFacade, side: Literal["wiki", "raw"], *, location: str | None = None
) -> DirView:
    """The files of the ``wiki`` or ``raw`` side of *store* (at *location*), by name."""
    return dir_view(store.directory(side, location=location))


def page_file_names(store: StorageFacade, location: str) -> list[str]:
    """The names of the page files in *location*, below its page folder; ``[]`` for none."""
    view = dir_view(store.directory("wiki", location=location))
    return [m.key.name for m in view.files.list(pattern="*.md")] if view.present() else []


def is_raw_path(store: StorageFacade, path: str | os.PathLike[str]) -> bool:
    """Whether *path*, as written, is that of a raw note of *store*, not of a page."""
    try:
        return store.ref_for_path(path).namespace == "raw"
    except ValueError:
        return False


def spells_path_in(store: StorageFacade, text: str, location: str) -> bool:
    """Whether *text* holds the path of something in *location*, as the store spells it."""
    root = os.fspath(store.directory("wiki", location=location)).rstrip(os.sep)
    return f"{root}{os.sep}" in text


def locations_of_path(
    store: StorageFacade, path: str | os.PathLike[str]
) -> frozenset[str]:
    """The locations of *store* that *path* is in, as written and with symlinks followed.

    Two when a link in one location leads into another. Empty when *path* is in none
    of them, or cannot be examined: the caller decides what an unknown place means.
    """
    found: set[str] = set()
    try:
        found.add(store.ref_for_path(path).location or DEFAULT_ADAPTER_NAME)
    except ValueError:
        pass
    try:
        inside = [
            (len(names), name)
            for (_root, name), names in zip(
                store._tokens, _paths.names_within(path, [root for root, _name in store._tokens])
            )
            if names
        ]
    except (_paths.PathRefused, OSError, ValueError):
        return frozenset()
    if inside:
        # The deepest root holding the file is the location it is in.
        found.add(min(inside)[1])
    return frozenset(found)


class Resolved(NamedTuple):
    """A store and a location of it: what stands for a run's wiki or raw folder.

    ``location`` is ``None`` for the whole store (a knowledge root), and the name of the
    location (``DEFAULT_ADAPTER_NAME`` for the default wiki or raw directory, a
    surface's name for its root) for a wiki or raw folder.
    """

    store: StorageFacade
    location: str | None


def as_store(store: StorageFacade) -> StorageFacade:
    """*store* unchanged; a path raises ``TypeError`` (athenaeum#3919).

    A function that takes a store takes an open one. Nothing turns a folder into a store
    without opening it: open the knowledge root with :func:`facade_for` (what every
    command does) or :func:`open_store`, and name a folder of it with
    :func:`location_of`.
    """
    if isinstance(store, StorageFacade):
        return store
    raise TypeError(
        f"as_store takes an open store, not {type(store).__name__} {store!r}: open the "
        "knowledge root with storage.facade_for(root, config) and name one of its folders "
        "with storage.location_of(store, folder, namespace) (athenaeum#3919)"
    )


def as_ref(store: StorageFacade, ref: Ref) -> Ref:
    """*ref* unchanged; a path raises ``TypeError`` (athenaeum#3919).

    Code outside the storage package names store content by a store and a name: a
    :class:`Ref` from ``store.<namespace>.ref(name)``. The undo area takes a file named
    by its path through :func:`athenaeum.storage.put_undo_for_path` and
    :func:`athenaeum.storage.find_undo_for_path`.
    """
    if isinstance(ref, Ref):
        return ref
    raise TypeError(
        f"as_ref takes a Ref, not {type(ref).__name__} {ref!r}: name store content with "
        "store.<namespace>.ref(name), or copy a file named by its path into the undo area "
        "with storage.put_undo_for_path / storage.find_undo_for_path (athenaeum#3919)"
    )


def owns_path(store: StorageFacade, path: str | os.PathLike[str]) -> bool:
    """Whether *store* has a namespace for the operator-named *path*, by its text alone.

    The question :meth:`StorageFacade.ref_for_path` answers by raising ``ValueError``,
    without handing a :class:`Ref` out of the storage package: code outside it names
    store content by a store and a name, never by a path (athenaeum#3919).
    """
    try:
        store.ref_for_path(path)
    except ValueError:
        return False
    return True


def place_file(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    overwrite: bool = False,
    store: StorageFacade | None = None,
) -> Literal["written", "skipped"]:
    """Write *data* at the operator-named *path*; never replace a file unless asked.

    The path is classified by its text against the open stores' location roots
    (no ``stat``, no ``resolve``, no symlink following). Inside a store the owning
    facade's ``put`` does the write: ``expect=None`` (create only if absent, a
    conflict means ``"skipped"``), or ``ANY`` with *overwrite*. Outside every
    store the file is probed and written through :func:`athenaeum.storage.local.export`.
    With *store* given, that store does the write and the path must be in it (the
    facade a caller opened with its own file modes, athenaeum#3919).

    Refusals propagate and are never ``"skipped"``: a path a store owns that maps
    to no namespace (``ValueError``), a write the facade's authorizer or caller
    check denies, and a path inside a store location that no open facade
    describes (:class:`~athenaeum.storage.local.LocalRefusal`).
    """
    text = os.path.normpath(os.fspath(path))
    if store is not None:
        owner: StorageFacade | None = store
    else:
        owner = _owning_facade(text) if os.path.isabs(text) else None
    if owner is not None:
        ref = owner.ref_for_path(text)
        try:
            owner.put(ref, data, expect=ANY if overwrite else None)
        except ConflictError:
            return "skipped"
        return "written"
    target = Path(text)
    local._refuse_in_store("export target", target)
    if not overwrite and target.exists():
        return "skipped"
    local.export(target).write(data)
    return "written"


class Space:
    """The typed helper for one namespace (``pages``, ``raw``, ``queue`` ...)."""

    def __init__(self, facade: StorageFacade, namespace: str) -> None:
        self._facade = facade
        self.namespace = namespace

    def ref(
        self,
        name: str,
        *,
        page_type: str | None = None,
        location: str | None = None,
    ) -> Ref:
        return Ref(self.namespace, name, page_type, location)

    def read(
        self,
        name: str,
        *,
        page_type: str | None = None,
        field: str | None = None,
        location: str | None = None,
    ) -> bytes:
        return self._facade.read(self.ref(name, page_type=page_type, location=location), field)

    def read_many(
        self,
        names: Sequence[str],
        *,
        page_type: str | None = None,
        location: str | None = None,
    ) -> dict[str, bytes]:
        refs = {n: self.ref(n, page_type=page_type, location=location) for n in names}
        got = self._facade.read_many(list(refs.values()))
        return {n: got[r] for n, r in refs.items() if r in got}

    def stat(
        self,
        name: str,
        *,
        page_type: str | None = None,
        field: str | None = None,
        location: str | None = None,
    ) -> Meta | None:
        return self._facade.stat(self.ref(name, page_type=page_type, location=location), field)

    def meta(
        self,
        name: str,
        *,
        page_type: str | None = None,
        field: str | None = None,
        location: str | None = None,
    ) -> Meta | None:
        """:meth:`stat` under a name the storage boundary lint does not list."""
        return self.stat(name, page_type=page_type, field=field, location=location)

    def put(
        self,
        name: str,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        page_type: str | None = None,
        field: str | None = None,
        location: str | None = None,
    ) -> dict[str, str]:
        return self._facade.put(
            self.ref(name, page_type=page_type, location=location), data, expect=expect, field=field
        )

    def append(
        self,
        name: str,
        data: bytes,
        *,
        page_type: str | None = None,
        location: str | None = None,
        whole_lines: bool = False,
    ) -> None:
        ref = self.ref(name, page_type=page_type, location=location)
        self._facade.append(ref, data, whole_lines=whole_lines)

    def delete(
        self,
        name: str,
        *,
        expect: str | object = ANY,
        page_type: str | None = None,
        field: str | None = None,
        location: str | None = None,
    ) -> bool:
        return self._facade.delete(
            self.ref(name, page_type=page_type, location=location), expect=expect, field=field
        )

    def list(self, prefix: str = "", *, location: str | None = None) -> list[Listed]:
        return self._facade.list(self.namespace, prefix, location=location)


class QueueSpace(Space):
    """The queue helper: answering a decision is an operation of its own."""

    def answer(
        self,
        name: str,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        location: str | None = None,
    ) -> dict[str, str]:
        return self._facade._write("answer", self.ref(name, location=location), data, expect, None)


class RawSpace(Space):
    """The raw helper: dropped files are unadopted until :meth:`adopt` screens them."""

    def adopt(self, name: str | None = None) -> AdoptionReport:
        """Screen the unadopted raw file *name* (or every one) in place; see the facade."""
        return self._facade._adopt_raw(name)

    def unadopted(self) -> list[str]:
        """Names of the raw files neither screened nor adopted, sorted (read-only)."""
        facade = self._facade
        facade._gate(facade._caller(), "list", [DEFAULT_ADAPTER_NAME])
        return [key.name for key in facade._unadopted_raw(DEFAULT_ADAPTER_NAME)]

    def held(self, config: dict[str, Any] | None = None, *, read: bool = True) -> list[str]:
        """The dropped files nobody can be named for, which stay as they are, sorted.

        *config* is the caller's, for a store that was opened without it. Only an
        ``access:`` policy can hold a file, so with none nothing more is opened or read.
        With *read* false no file is opened: one never taken in counts, one that was is
        taken to be unchanged.
        """
        under = self._under(config)
        return [] if under is None else under._held(read)

    def names(self) -> list[str]:
        """The name of every raw file, taken in or not, sorted."""
        facade = self._facade
        facade._gate(facade._caller(), "list", [DEFAULT_ADAPTER_NAME])
        backend = facade._locations[DEFAULT_ADAPTER_NAME].backend
        return sorted(m.key.name for m in _backend.list_all(backend, "raw", ""))

    def would_hold(self, name: str, config: dict[str, Any] | None = None) -> bool:
        """Whether to leave *name*, a file behind a link, which nothing can label.

        That is one nobody is named for, and one given to somebody else: taken as it is,
        it would be compiled without their label.
        """
        under = self._under(config)
        if under is None or getattr(under._facade._stamper, "holds_drop", None) is None:
            return False
        facade = under._facade
        ref = Ref("raw", name, None, DEFAULT_ADAPTER_NAME)
        apart = getattr(facade._stamper, "labels_drop_apart", None)
        theirs = apart is not None and apart(name)
        return facade._screening.active and (theirs or facade._holds_drop(facade._caller(), ref))

    def settle_drops(self, config: dict[str, Any] | None = None) -> list[str]:
        """Label the dropped files given to somebody else, and return the held ones.

        A drop of the owner is left as it is, as on an install with one principal. For
        a caller about to mark raw files screened, which would take a held one in.
        """
        under = self._under(config)
        if under is None:
            return []
        apart = getattr(under._facade._stamper, "labels_drop_apart", None)
        if apart is not None and under._facade._screening.active:
            for name in under.unadopted():
                if apart(name):
                    under._facade._adopt_raw(name)
        return under._held()

    def _under(self, config: dict[str, Any] | None) -> RawSpace | None:
        """The raw helper of this store as *config* opens it; ``None`` with no policy."""
        facade = self._facade
        if config is None:
            config = facade._config
        if config is None:
            from athenaeum.storage.loading import load_config

            config = load_config(facade._knowledge_root)
        from athenaeum.config import resolve_access_drops

        policy, drops = resolve_access_drops(config)
        if not policy:
            return None
        if isinstance(drops, Mapping) and "default" in drops:
            owners = set(map(str, drops.values()))
        else:
            owners = {drops} if isinstance(drops, str) else set()
        if owners == {"owner"}:
            return None  # every drop is the owner's: none is held, none is labelled apart
        opened = open_store(config, facade._knowledge_root, cache_dir=facade._cache_dir)
        return RawSpace(opened, self.namespace)

    def _held(self, read: bool = True) -> list[str]:
        facade = self._facade
        if not facade._screening.active or getattr(facade._stamper, "holds_drop", None) is None:
            return []  # nothing is ever unadopted, or nothing is ever held
        caller = facade._caller()
        facade._gate(caller, "list", [DEFAULT_ADAPTER_NAME])
        ledger = facade._screening.load()
        backend = facade._locations[DEFAULT_ADAPTER_NAME].backend
        found = []
        # The name is asked first, and only a file nobody is named for is looked at.
        for meta in _backend.list_all(backend, "raw", ""):
            key = meta.key
            ref = Ref("raw", key.name, None, DEFAULT_ADAPTER_NAME)
            if not facade._holds_drop(caller, ref):
                continue
            if not read and f"raw/{key.name}" in ledger:
                continue
            if facade._is_unadopted(key, ledger):
                found.append(key.name)
        return sorted(found)


class VaultSpace:
    """The one place a pointer becomes a value again (athenaeum#3524).

    Text leaves the store with its pointers in place. :meth:`resolve` reveals or withholds
    each pointer for the ambient caller. Only the two delivery edges call it (an entity
    read that asks for sensitive values, and the command-line query); recall never
    reveals a value, it only asks whether the caller may read a record. A pipeline caller
    (``system:scheduled``, ``system:librarian``) is never handed a value, whatever it may
    otherwise read, so compile, merge and index builds see pointers only.

    Every read passes the class ``read_policy`` and then the authorizer for the vault
    location (which audits a sensitive one in ``access_audit``) before the backend is
    touched. A refusal, an unknown class or record, a record that is not what the pointer
    named: all answer ``None`` alike, so a failure cannot be used to probe the vault.
    """

    def __init__(self, facade: StorageFacade) -> None:
        self._facade = facade

    def locations(self, sensitivity_class: str) -> tuple[str, ...]:
        """The locations *sensitivity_class* is stored in, primary first.

        A pointer left by a privacy rule names the rule instead of a class
        (athenaeum#3999).
        """
        return _withheld.read_locations(sensitivity_class, self._facade._config)

    def may_read(self, location: str, caller: RequestContext | None = None) -> bool:
        """Whether *caller* (the ambient one by default) may read the vault *location*.

        The authorizer's answer, with the same ``access_audit`` row as a read of a record in it.
        """
        facade = self._facade
        try:
            facade._gate(facade._caller() if caller is None else caller, "read", [location])
        except AccessDenied:
            return False
        return True

    def may_show(self, sensitivity_class: str) -> bool:
        """Whether the ambient caller may read the values pointers name under this class or rule.

        Asked for the name, not for one record, so the answer says nothing about a value: its
        read policy, then each location its values are kept in, as :meth:`may_read` does.
        """
        facade = self._facade
        caller = facade._caller()
        found = _withheld.value_locations(sensitivity_class, facade._config)
        places = [n for n in found if n in facade._locations]
        if _withheld.kept_by_class(sensitivity_class, facade._config):
            places = places[:1]
        return (
            bool(places)
            and facade._class_read_allowed(caller, sensitivity_class)
            and all(self.may_read(place, caller) for place in places)
        )

    def note_cards(self, pointers: Iterable[str], location: str) -> dict[str, str]:
        """``{pointer: card text}`` for the kept-off notes of *location* the ambient caller
        may read (athenaeum#4490).

        A decision or listing read, so the location authorizer decides (:meth:`may_read`,
        with its audit row) and the class read policy does not. A pipeline caller is never
        handed a value. Each text is marked as :meth:`resolve` marks one, so that a write
        refuses it.
        """
        facade = self._facade
        caller = facade._caller()
        if caller.transport == "system" and caller.system_name in _PIPELINE_SYSTEM_CALLERS:
            return {}
        if location not in facade._locations or not self.may_read(location, caller):
            return {}
        shown: dict[str, str] = {}
        for pointer in pointers:
            match = _screen._POINTER_RE.fullmatch(pointer)
            if match is None or match.group(1) != STRICTER_NOTE:
                continue
            # Read as :meth:`read` reads a record, through this store's own backend and
            # after its own check: a directory view would ask every store of the folder.
            try:
                raw = facade._locations[location].backend.read(
                    _screen.unowned_record_key(STRICTER_NOTE, match.group(2))
                )
            except (OSError, KeyError, ValueError):
                continue
            card = _withheld.card_from(raw.decode("utf-8", "replace"), STRICTER_NOTE)
            if card is not None and card.value is not None:
                shown[pointer] = _screen.REVEALED_MARK + card.value
        return shown

    def read_check(self) -> VaultReadAsked:
        """A ``vault -> bool`` check for the ambient caller, asking the authorizer once per vault.

        For the places that gate a page's values on a vault grant (``vault_read_allowed``
        in the entity and decision reads). ``denied`` says whether any vault refused.
        """
        return VaultReadAsked(self, self._facade._caller())

    def read(
        self,
        sensitivity_class: str,
        record_id: str,
        *,
        authorized: Callable[[str], bool] | None = None,
    ) -> str | None:
        """The value of one record, or ``None``.

        The class's ``read_policy`` is always applied (see
        ``open_store(class_read_policy_unrestricted=...)``), then any *authorized* check
        (``class -> bool``) the caller adds; both run before any location is asked.
        A pipeline caller is refused alike. The value is returned as stored: text built
        from it for delivery goes through :meth:`resolve`, which marks it.
        """
        facade = self._facade
        if not isinstance(record_id, str) or not isinstance(sensitivity_class, str):
            return None
        record_id, sensitivity_class = record_id.strip(), sensitivity_class.strip()
        if not _screen.RECORD_ID_RE.match(record_id) or not _screen.CLASS_RE.match(
            sensitivity_class
        ):
            return None
        caller = facade._caller()
        if caller.transport == "system" and caller.system_name in _PIPELINE_SYSTEM_CALLERS:
            return None
        # The class's own ``read_policy`` runs first, before any location is asked or
        # audited (the legacy read's order), and is not optional: *authorized* can only
        # narrow it further.
        if not facade._class_read_allowed(caller, sensitivity_class):
            return None
        if authorized is not None and not authorized(sensitivity_class):
            return None
        key = _screen.unowned_record_key(sensitivity_class, record_id)
        raw = None
        for location in self._read_order(sensitivity_class):
            try:
                facade._gate(caller, "read", [location])
            except AccessDenied:
                continue
            backend = facade._locations[location].backend
            try:
                raw = backend.read(key)
                break
            except (OSError, KeyError, ValueError):
                continue
        if raw is None:
            return None
        try:
            from athenaeum.models import parse_frontmatter

            meta, body = parse_frontmatter(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not meta.get(_screen.SENSITIVITY_ROUTED_FLAG):
            return None
        if str(meta.get("sensitivity_class", "")).strip() != sensitivity_class:
            return None
        if "held_in" in meta:
            return self._held_value(caller, meta)
        return _screen.value_from_vault_body(body)

    def _read_order(self, name: str) -> list[str]:
        """The locations one record of *name* is looked for in, in order.

        A class has one. A name that is no class came from a privacy rule, which may have
        moved or gone since: its own locations are tried first, then every other private
        one (athenaeum#3999).
        """
        facade = self._facade
        first = [n for n in self.locations(name) if n in facade._locations]
        if _withheld.kept_by_class(name, facade._config):
            return first[:1]
        rest = (
            n
            for n, loc in facade._locations.items()
            if loc.adapter.sensitive and not loc.adapter.corpus_policy.in_corpus
        )
        return list(dict.fromkeys([*first, *sorted(rest)]))

    def _held_value(self, caller: RequestContext, card: Mapping[str, Any]) -> str | None:
        """The value of a card whose contact record holds it (athenaeum#3999), or ``None``.

        One step, to the location the card names, which is checked and audited like the
        card's own.
        """
        facade = self._facade
        held = card.get("held_in")
        location = held.get("location") if isinstance(held, Mapping) else None
        if not isinstance(location, str) or location not in facade._locations:
            return None
        if not facade._sensitive(location):
            return None
        try:
            facade._gate(caller, "read", [location])
        except AccessDenied:
            return None
        backend = facade._locations[location].backend

        def read(name: str) -> bytes | None:
            try:
                return backend.read(Key("pages", name))
            except (OSError, KeyError, ValueError):
                return None

        return _withheld.held_value(
            card,
            read=read,
            names=lambda: [m.key.name for m in _backend.list_all(backend, "pages", "")],
        )

    def resolve(
        self,
        text: str,
        *,
        authorized: Callable[[str], bool] | None = None,
    ) -> str:
        """Replace each resolvable pointer in *text* with its value (:meth:`_reveal_pointers`)."""
        return self._reveal_pointers(text, authorized=authorized)

    def _reveal_pointers(
        self,
        text: str,
        *,
        authorized: Callable[[str], bool] | None = None,
    ) -> str:
        """Replace each resolvable pointer in *text* with its value; leave the rest.

        A value may hold a pointer itself, when text around one was withheld later
        (athenaeum#3999). It is followed too, each with its own check and audit row, but
        not to a value it is inside of, and at most :data:`_NESTED_READS` times for one
        text: a value may hold many pointers to values that hold many. What is not
        followed stays a pointer.

        A pointer that is withheld, missing or mismatched stays exactly as it was, so the
        three cannot be told apart. Each revealed value is prefixed with
        :data:`~athenaeum.storage.screen.REVEALED_MARK`, and a write refuses text that
        carries it, so revealed text is never stored back.
        """

        left = _NESTED_READS

        def reveal(part: str, following: tuple[tuple[str, str], ...]) -> str:
            def sub(match: re.Match[str]) -> str:
                nonlocal left
                name, record_id = match.group(1), match.group(2)
                if following:
                    if (name, record_id) in following or left <= 0:
                        return match.group(0)
                    left -= 1
                value = self.read(name, record_id, authorized=authorized)
                if value is None:
                    return match.group(0)
                inner = reveal(value, (*following, (name, record_id)))
                return _screen.REVEALED_MARK + inner

            return _screen._POINTER_RE.sub(sub, part)

        return reveal(text, ())

    def read_page(
        self,
        body: str,
        *,
        unredacted: bool,
        authorized: Callable[[str], bool] | None = None,
    ) -> str:
        """The text of the page whose *body* a reader holds, redacted or not.

        A reader never fetches a withheld value itself (athenaeum#3664): it asks for the
        page redacted (*unredacted* false, the body as it is stored, pointers in place) or
        unredacted. Unredacted, this layer puts back each value the ambient caller is
        allowed to read. Every refusal, failure and mismatch leaves the
        pointer in place, so the result is never more revealing than :meth:`resolve`.
        """
        if not unredacted:
            return body
        return self._reveal_pointers(body, authorized=authorized)


    def read_fields(self, frontmatter: Any) -> Any:
        """*frontmatter*, or any value in one, with each value the caller may read put back.

        For a reader who asked for the page unredacted, like :meth:`read_page` for its text: a
        pointer can stand for one text of a field (athenaeum#4000).
        """
        if isinstance(frontmatter, dict):
            return {name: self.read_fields(value) for name, value in frontmatter.items()}
        if isinstance(frontmatter, list):
            return [self.read_fields(value) for value in frontmatter]
        if isinstance(frontmatter, str):
            return self._reveal_pointers(frontmatter)
        return frontmatter


class VaultReadAsked:
    """A ``vault -> bool`` read check for one caller, asking the facade's authorizer once per vault.

    Built by :meth:`VaultSpace.read_check` for the caller ambient at that moment, so the
    one decision (and its audit row) is the facade's, not a second gate's.
    """

    def __init__(self, vault: VaultSpace, caller: RequestContext) -> None:
        self._vault = vault
        self._caller = caller
        self._answers: dict[str, bool] = {}
        self.denied = False

    def __call__(self, location: str) -> bool:
        if location not in self._answers:
            allowed = self._vault.may_read(location, self._caller)
            self._answers[location] = allowed
            self.denied = self.denied or not allowed
        return self._answers[location]


#: Namespaces whose objects are screened on the way in, and those whose
#: frontmatter fields a ``storage.routes`` rule routes (a page's own fields are
#: routed when it is resolved).
_SCREENED_NAMESPACES = _registry.ROUTED_NAMESPACES
_FIELD_NAMESPACES = frozenset({"raw", "quarantine"})

#: The outcomes :meth:`StorageFacade._privacy_outcome` reports (athenaeum#3522).
PRIVACY_UNCHANGED = "unchanged"
PRIVACY_WOULD_REWRITE = "would_rewrite"
PRIVACY_WOULD_REFUSE = "would_refuse"


class _FoundClasses:
    """A classifier that remembers the classes it found: names of classes, never a span."""

    def __init__(self, inner: Classifier) -> None:
        self._inner = inner
        self._frontmatter = _screen._takes_frontmatter(inner)
        self.found: set[str] = set()

    def classify(self, text: str, **kwargs: Any) -> list[_screen.Span]:
        if not self._frontmatter:
            kwargs.pop("frontmatter", None)
        spans = self._inner.classify(text, **kwargs)
        self.found.update(span.cls for span in spans)
        return spans


class StorageFacade:
    """The one door to stored data. Build it with :func:`open_store`."""

    def __init__(
        self,
        *,
        config: dict[str, Any] | None,
        knowledge_root: Path,
        locations: Mapping[str, _Location],
        authorizer: Authorizer,
        stamper: SourceStamper,
        cache_dir: Path | str | None,
        classifier: Classifier | None = None,
        class_read_policy_unrestricted: bool = False,
        intake_roots: Sequence[_intake_roots.IntakeRoot] = (),
    ) -> None:
        self._config = config
        self._classifier = classifier
        self._class_read_policy_unrestricted = class_read_policy_unrestricted
        self._rules = _screen.rules_configured(config)
        self._screening = RawScreening(config, knowledge_root, cache_dir=cache_dir)
        self._knowledge_root = knowledge_root
        self._locations = dict(locations)
        self._authorizer = authorizer
        self._stamper = stamper
        self._cache_dir = cache_dir
        # The access audit log of this store: fixed now, so a store that outlives a
        # change of the cache directory never writes into another one (athenaeum#3181).
        self._audit_cache_dir = local.cache_root(cache_dir)
        self._engine: RecallEngine | None = None
        self._invalidators: list[Callable[[Ref], None]] = []
        self._legacy: Any = None
        self.pages = Space(self, "pages")
        self.raw = RawSpace(self, "raw")
        self.queue = QueueSpace(self, "queue")
        self.ledgers = Space(self, "ledgers")
        self.state = Space(self, "state")
        self.config = Space(self, "config")
        self.quarantine = Space(self, "quarantine")
        self.vault = VaultSpace(self)
        # Longest root first, so a surface inside the knowledge root wins.
        self._created_root_dirs: tuple[_Created, ...] = ()
        #: The knowledge root whose marker (``athenaeum.yaml``) this store wrote, if any,
        #: and whether it has tried yet: on its first write (athenaeum#3646).
        self._created_marker: Path | None = None
        self._marker_tried = False
        self._locations_noted: set[str] = set()
        self._tokens = sorted(
            (
                (root, loc.name)
                for loc in self._locations.values()
                if (root := loc.root if loc.root is not None else loc.token) is not None
            ),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        #: ``(directory text, declared root)`` of each intake root (athenaeum#3506), under
        #: the text it was declared with and the text symlinks resolve it to, longest
        #: first: a path under one maps to the raw key the link gives it.
        self._intake_tokens = sorted(
            {
                (text, declared)
                for declared in intake_roots
                for text in (declared.target, os.fspath(local.probe(declared.target).resolved))
            },
            key=lambda item: len(item[0]),
            reverse=True,
        )
        #: Each location with its root (or token) as absolute text, for
        #: :func:`_view_roots` (athenaeum#3517).
        self._view_roots = tuple(
            (self._locations[name], os.path.abspath(root)) for root, name in self._tokens
        )
        self._serial = next(_SERIAL)
        #: How this facade was opened (set by :func:`open_store`), for :func:`_revive`.
        self._description: _Description | None = None
        _OPEN_FACADES.add(self)

    # -- legacy ---------------------------------------------------------------

    @property
    def legacy(self) -> Any:
        """The legacy ``FilesystemStore`` for this configuration (until athenaeum#3225).

        UNGATED: it bypasses the authorizer and the audit. Nothing on the facade
        forwards to it implicitly; reaching it is an explicit choice.
        """
        if self._legacy is None:
            from athenaeum.storage.routing import open_store as legacy_open_store

            self._legacy = legacy_open_store(self._config, self._knowledge_root)
        return self._legacy

    # -- the folder of a location, for code that still needs a path ---------------

    def directory(
        self, namespace: Literal["wiki", "raw"] | None = None, *, location: str | None = None
    ) -> Path:
        """The folder a file path names this store's *namespace* by (athenaeum#3919).

        For code that genuinely needs a file path; its call sites are counted by their own
        census (``tests/storage_wave/path_params.py``), which may only shrink. Read and
        write store content through the store, not through this path.

        - ``namespace=None``: the knowledge root (*location* must be ``None``).
        - ``"wiki"`` / ``"raw"`` with no *location* (or the default one): ``<root>/wiki``
          or ``<root>/raw``.
        - With another *location* (a surface): that location's root, whatever the
          namespace, because a surface holds its names at its top.

        A location kept in memory (athenaeum#3517) has no folder on disk: its path is the
        token directory views classify to it, and nothing exists there.
        """
        if namespace not in (None, "wiki", "raw"):
            raise ValueError(f"namespace must be None, 'wiki' or 'raw', not {namespace!r}")
        root = Path(self._knowledge_root)
        if namespace is None:
            if location is not None:
                raise ValueError("a location names a namespace's folder: pass namespace too")
            return root
        if location is None or location == DEFAULT_ADAPTER_NAME:
            return root / namespace
        try:
            loc = self._locations[location]
        except KeyError:
            raise ValueError(f"this store has no location {location!r}") from None
        return Path(loc.root if loc.root is not None else str(loc.token))

    # -- the caller, the check, the audit -----------------------------------------

    def _caller(self) -> RequestContext:
        caller = current_caller()
        if caller is None:
            raise NoCallerError(
                "no caller is set; run the work inside `with acting_as(caller):` "
                "(Caller.system(name) for a routine an entry point started)"
            )
        return caller

    def _class_read_allowed(self, caller: RequestContext, sensitivity_class: str) -> bool:
        """Whether *caller* may read values of *sensitivity_class* by its ``read_policy``.

        The same decision the legacy read makes
        (:func:`athenaeum.sensitivity_routing.class_read_authorized`). The install's
        owner (``system:cli`` / ``hook`` / ``scheduled``) is trusted for every class;
        any other caller reads only an ``access: open`` class or a built-in class with no
        read policy (athenaeum#3304), where the vault grant then decides. Fails closed.
        """
        unrestricted = self._class_read_policy_unrestricted or (
            caller.transport == "system" and caller.system_name in _OWNER_SYSTEM_CALLERS
        )
        from athenaeum import sensitivity_routing

        if sensitivity_routing.class_read_authorized(
            sensitivity_class, self._config, unrestricted=unrestricted
        ):
            return True
        if _withheld.is_class(sensitivity_class, self._config):
            return False
        # A privacy rule has no read policy: like a built-in class, the grant on its
        # location decides. A name that is neither, a rule since removed, is for the
        # install's owner (athenaeum#3999).
        owner = caller.transport == "system" and caller.system_name in _OWNER_SYSTEM_CALLERS
        if sensitivity_class == STRICTER_NOTE:  # the location's grant decides, as for a rule
            return True
        return owner or _withheld.rule_named(sensitivity_class, self._config) is not None

    def _sensitive(self, location: str) -> bool:
        return self._locations[location].adapter.sensitive

    def _audit(self, caller: RequestContext, op: str, location: str, decision: Decision) -> None:
        """Record *op* in the access audit ledger.

        A row that cannot be written refuses everyone but the owner working on this
        machine: a policy written to let someone else in must not make the ledger a
        condition of local work. The authorizer says who that is, and counts the loss.
        """
        try:
            self._audit_row(caller, op, location, decision)
        except (OSError, local.LocalRefusal) as exc:  # the row could not be written
            local_owner = getattr(self._authorizer, "is_local_owner", None)
            if local_owner is None or not local_owner(caller):
                raise
            lost = getattr(self._authorizer, "lost_row")
            lost("access audit ledger", self._audit_cache_dir, exc)

    def _audit_row(
        self, caller: RequestContext, op: str, location: str, decision: Decision
    ) -> None:
        # Called through the module so a test can make it fail; never a key or value.
        bounds, counts = self._ledger_settings()
        row: dict[str, Any] = {
            "principal": caller.label(),
            "op": op,
            "location": location,
            "outcome": "granted" if decision.allowed else "denied",
        }
        if caller.request_id:
            row["request_id"] = caller.request_id
        if (
            counts
            and decision.allowed
            and ledger_bounds.is_own_read(caller, op)
            and self._may_summarise(caller, op, location)
        ):
            log = ledger_bounds.Segments(self._audit_cache_dir)
            ledger_id, cache_root = log.id, log.id[1]
            # Under a policy the ledger is opened before every counted read, so one
            # that stops opening refuses the read at once, as a row per read did.
            under_policy = (self._config or {}).get("access") is not None

            def opens() -> bool:
                if not under_policy:
                    return log.active().could_append()
                # the lock too: a row per read needs both
                with ledger_bounds.held("access_audit_lock", cache_dir=cache_root):
                    return log.active().could_append()

            if ledger_bounds.countable(ledger_id, opens, every=under_policy):

                def write(count: int, since: str) -> None:
                    ledger_bounds.append_audit(
                        {
                            "at": datetime.now(timezone.utc).isoformat(),
                            **row,
                            "count": count,
                            "since": since,
                        },
                        cache_dir=cache_root,
                        bounds=bounds,
                        archive=False,
                    )

                ledger_bounds.count((ledger_id, row["principal"], op, location), write)
                return
        ledger_bounds.append_audit(
            {"at": datetime.now(timezone.utc).isoformat(), **row},
            cache_dir=self._audit_cache_dir,
            bounds=bounds,
        )

    def _may_summarise(self, caller: RequestContext, op: str, location: str) -> bool:
        """Whether this store's authorizer lets an own read be counted (athenaeum#4171).

        An authorizer that cannot say (no ``summarises_own_read``) knows nothing of
        an ``access:`` block, so under one every read is a row.
        """
        asks = getattr(self._authorizer, "summarises_own_read", None)
        if asks is None:
            return (self._config or {}).get("access") is None
        return bool(asks(caller, op, location))

    def _counts_read(self, caller: RequestContext, op: str, location: str) -> bool:
        """Whether this granted *op* is recorded in a count rather than as a row."""
        return (
            self._ledger_settings()[1]
            and ledger_bounds.is_own_read(caller, op)
            and self._may_summarise(caller, op, location)
        )

    def _ledger_settings(self) -> tuple[ledger_bounds.Bounds, bool]:
        """The access ledgers' bounds, and whether the engine's own reads are counted."""
        from athenaeum.config import resolve_access_own_reads

        return (
            ledger_bounds.Bounds.from_config(self._config),
            resolve_access_own_reads(self._config) == "counts",
        )

    def _refuses_all_that(self, config: dict[str, Any]) -> bool:
        """Whether this store already refuses every write that *config* would refuse.

        It does when it was opened with the same settings (as they were then: a
        dictionary changed afterwards does not count) and, where they declare an access
        policy, under an authorizer that enforces one. An authorizer the caller passes is
        trusted to enforce it: the check is only that it is not the default one.
        """
        opened = self._description
        if opened is None or opened.fingerprint != _config_fingerprint(config):
            return False
        return not resolve_access_declared(config) or not isinstance(
            self._authorizer, DefaultAuthorizer
        )

    def _gate(
        self,
        caller: RequestContext,
        op: str,
        locations: Sequence[str],
        *,
        drop_denied: bool = False,
        intake: bool = False,
    ) -> list[str]:
        """Check every location, audit the sensitive ones, raise on a denial (or drop it).

        *intake* marks the creation of a new raw item. An authorizer may define
        ``check_intake(caller, location)`` to decide that separately from any other
        ``put``; one that does not is asked about the ``put`` as before.
        """
        if op in WRITE_OPERATIONS:
            self._require_usable_settings()
        for name in locations:
            if name not in self._locations:
                raise AccessDenied(op, name, "unknown location")
        check_intake = getattr(self._authorizer, "check_intake", None) if intake else None
        decisions = [
            (
                name,
                check_intake(caller, name)
                if check_intake is not None
                else self._authorizer.check(caller, op, name),
            )
            for name in locations
        ]
        for name, decision in decisions:
            if self._sensitive(name):
                self._audit(caller, op, name, decision)
        allowed = [name for name, decision in decisions if decision.allowed]
        if not drop_denied:
            for name, decision in decisions:
                if not decision.allowed:
                    raise AccessDenied(op, name, decision.reason)
        if op in _MAKES_FILES:
            for name in allowed:
                away = why_away(
                    self._knowledge_root, self._config, name, cache_dir=self._cache_dir
                )
                if away is not None:
                    raise PrivateStoreAway(str(away))
        if allowed and op in WRITE_OPERATIONS and not self._marker_tried:
            # Opened for writing: the store marks its root on its first allowed write
            # (operator ruling on athenaeum#3646), so a read-only use writes nothing. The
            # flag is set only once that step has passed: a root refused for the marker
            # (the home directory) refuses every write, not only the first.
            self._created_marker = _mark_store_root(self._locations)
            self._marker_tried = True
        return allowed

    def _note_page_write(self, namespace: str, name: str) -> None:
        """After a page was written: record that the store has settings (athenaeum#4552).
        Made with a page, so it is committed with that page. In a store that keeps no history,
        which has no other trace of them, the first note in ``raw/`` makes the record too."""
        hidden = any(part.startswith(("_", ".")) for part in name.split("/"))
        if hidden or not name.endswith(".md") or namespace not in ("pages", "raw"):
            return
        if namespace == "pages" or not self.has_history(DEFAULT_ADAPTER_NAME):
            note_settings(self._knowledge_root)

    def _note_location_used(self, location: str) -> None:
        """After something was written to *location*: a private one that goes away is then
        known to have held something, also when no run has seen it (athenaeum#4580)."""
        if location in self._locations_noted:
            return
        self._locations_noted.add(location)
        if location in (DEFAULT_ADAPTER_NAME, EXCLUDED.name):
            return
        try:
            remember_locations(self._knowledge_root, self._config, cache_dir=self._cache_dir)
        except (OSError, ValueError, local.LocalRefusal, StorageConfigError) as exc:
            _log.warning("that %r was used is not noted: %s", location, type(exc).__name__)

    def _require_usable_settings(self) -> None:
        """Refuse a write while the store's ``athenaeum.yaml`` cannot be used, and in a
        store opened on the defaults that stood in for one: the rules in it may route or
        hold what is about to be written."""
        require_usable_config_file(self._knowledge_root)
        if isinstance(self._config, UnusableConfig):
            raise ConfigFileError(
                f"{self._config.reason} when this process started. It can be used now, but "
                "this process still has the default settings; start it again to write"
            )

    def read_refusal(self, location: str | None = None) -> str | None:
        """Why the ambient caller may not read *location* (the default one), or ``None``.

        The authorizer's own answer, logged as any read is. For a surface that
        has to tell "you may not read this store" from "nothing matched": a
        listing or a search of a location the caller may not read is empty, not
        an error.
        """
        name = DEFAULT_ADAPTER_NAME if location is None else location
        try:
            self._gate(self._caller(), "read", [name])
        except AccessDenied as exc:
            return exc.reason or "not-permitted"
        return None

    def would_refuse_read(self, location: str) -> bool:
        """Whether the ambient caller would be refused a read of *location*.

        Only for leaving something out of an answer: nothing in *location* is read, so the
        store writes no row of its access audit. A policy still notes in the access decision
        log that it was asked. Whoever reads there asks :meth:`read_refusal` or is asked by
        the read.
        """
        caller = self._caller()
        return (
            location not in self._locations
            or not self._authorizer.check(caller, "read", location).allowed
        )

    def _view_gate(self, op: str, location: str) -> RequestContext:
        """The check and the audit for a directory view call (athenaeum#3517).

        :func:`athenaeum.storage.wiki_dir.dir_view` has no authorizer of its own: every
        call of a view bound to this facade comes here first. The ambient caller is
        checked and audited exactly as :meth:`_gate` does, and a denial is
        :class:`~athenaeum.storage.authz.AccessDenied`. A call with no ambient caller is
        refused (:class:`NoCallerError`), as the facade refuses its own calls
        (athenaeum#3225).
        """
        if location not in self._locations:
            raise AccessDenied(op, location, "unknown location")
        caller = self._caller()
        self._gate(caller, op, [location])
        return caller

    def _in_git_tree(self, loc: _Location) -> bool:
        """Whether *loc*'s root sits in a git working tree: the legacy ``_surface_repo`` rule.

        Walks up from the root (or its nearest existing ancestor) to the first
        ``.git``. A repository that is a strict ancestor of the knowledge root
        while the knowledge root is not itself one is ignored, so an unrelated
        repository higher up is never taken for this store's. A memory location
        has no root and is never versioned.
        """
        if loc.root is None:
            return False
        probe = Path(loc.root)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        found = next((c for c in (probe, *probe.parents) if (c / ".git").exists()), None)
        if found is None:
            return False
        return found == self._knowledge_root or found not in self._knowledge_root.parents

    def _require_destructive_ok(self, location: str, op: str) -> None:
        """Refuse *op* on a location that is neither versioned nor purgeable.

        The legacy store's check (``FilesystemStore._require_destructive_ok``, design
        note §4.4 R1) on the facade's own view of the location -- the legacy store
        cannot open a memory-backed one: a delete or move there would be
        unrecoverable. A declared ``history: none`` is accepted, as there.
        """
        loc = self._locations[location]
        if loc.history == "none" or loc.adapter.purgeable or self._in_git_tree(loc):
            return
        from athenaeum.storage.filestore import StoreCapabilityError

        raise StoreCapabilityError(
            f"{op} refused on surface {location!r}: it is neither versioned "
            "(recoverable from git) nor purgeable (erasure is its point), so "
            "the change would be unrecoverable (design note §4.4 R1)"
        )

    def _resolve(self, ref: Ref, field: str | None) -> list[tuple[str, Key]] | Discard:
        return resolve(ref, field, config=self._config)

    def _plan(
        self, op: str, ref: Ref, field: str | None
    ) -> tuple[RequestContext, list[tuple[str, Key]]] | None:
        caller = self._caller()
        targets = self._resolve(ref, field)
        if isinstance(targets, Discard):
            if op in ("put", "append", "answer"):
                note_discard(targets.rule)
            return None
        locations = [loc for loc, _ in targets]
        # A keyed read inside a scan (athenaeum#4229) is decided once per location,
        # by the rules a view's read follows. No other operation is remembered.
        once = scan_memo() if op == "read" else None
        if once is not None:
            locations = [n for n in locations if (caller, op, self._serial, n) not in once]
        self._gate(caller, op, locations)  # a refusal raises, so none is remembered
        if once is not None:
            once.update(
                ((caller, op, self._serial, n), caller)
                for n in locations
                if not self._counts_read(caller, op, n)
            )
        return caller, targets

    # -- keyed operations -------------------------------------------------------

    def read(self, ref: Ref, field: str | None = None, *, max_bytes: int | None = None) -> bytes:
        """Read *ref*; with *max_bytes* at most that many leading bytes (athenaeum#3486).

        The bound is applied by the backend, so an object that grew since a
        ``stat`` is still never read whole. A backend is called with ``max_bytes``
        only when a bound is given.
        """
        plan = self._plan("read", ref, field)
        if plan is None:
            raise NotFoundError(f"{ref.name} is discarded by routing and stored nowhere")
        location, key = plan[1][0]
        backend = self._locations[location].backend
        if max_bytes is None:
            return backend.read(key)
        return backend.read(key, max_bytes=max_bytes)

    def size(self, ref: Ref, field: str | None = None) -> int | None:
        """The byte size of *ref*, or ``None`` when it does not exist (athenaeum#3486).

        Checked and audited as a read. A backend that declares ``size`` answers
        without reading the content; ``stat`` may read the whole object to version it.
        """
        plan = self._plan("read", ref, field)
        if plan is None:
            return None
        location, key = plan[1][0]
        return _backend.object_size(self._locations[location].backend, key)

    def content_reader(self) -> _ContentReader:
        """A reader of store content for callers that hold only a path (athenaeum#3486).

        Every read is classified by the path's text (:meth:`ref_for_path`), then
        checked, audited and routed like :meth:`read`. A path no location of this
        store classifies raises :class:`UnclassifiedPathError`; it is never read
        from the local filesystem.
        """
        return _ContentReader(self)

    def read_many(self, refs: Sequence[Ref]) -> dict[Ref, bytes]:
        """Read every ref that exists; a missing (or discarded) one is left out.

        Every location of every ref is checked before any backend is called.
        """
        caller = self._caller()
        plans: list[tuple[Ref, tuple[str, Key]]] = []
        for ref in refs:
            targets = self._resolve(ref, None)
            if not isinstance(targets, Discard):
                plans.append((ref, targets[0]))
        self._gate(caller, "read", sorted({loc for _, (loc, _) in plans}))
        out: dict[Ref, bytes] = {}
        for ref, (location, key) in plans:
            try:
                out[ref] = self._locations[location].backend.read(key)
            except NotFoundError:
                continue
        return out

    def stat(self, ref: Ref, field: str | None = None) -> Meta | None:
        plan = self._plan("read", ref, field)
        if plan is None:
            return None
        location, key = plan[1][0]
        return self._locations[location].backend.stat(key)

    def meta(self, ref: Ref, field: str | None = None) -> Meta | None:
        """:meth:`stat` under a name the storage boundary lint does not list."""
        return self.stat(ref, field)

    def put(
        self,
        ref: Ref,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        field: str | None = None,
    ) -> dict[str, str]:
        return self._write("put", ref, data, expect, field)

    def _write(
        self, op: str, ref: Ref, data: bytes, expect: str | None | object, field: str | None
    ) -> dict[str, str]:
        """Resolve, authorize, screen, stamp, write -- in that order.

        Every location the call will touch (the object's and each vault a span
        routes to) is authorized before any backend is called. Vault records
        are written before the screened bytes; the stamper sees only the
        screened bytes, once; a value with no vault is replaced in memory and
        reaches no backend.
        """
        caller = self._caller()
        targets = self._resolve(ref, field)
        if isinstance(targets, Discard):
            if op in ("put", "append", "answer"):
                note_discard(targets.rule)
            return {}
        job = self._screen_job(ref, data, [loc for loc, _ in targets])
        # A put that must create its raw item is new intake, not a change to the store.
        intake = op == "put" and ref.namespace == "raw" and expect is None
        self._gate(caller, op, [loc for loc, _ in targets], intake=intake)
        data = self._screen_apply(caller, ref, data, job, [loc for loc, _ in targets])
        stamped: dict[str, bytes] = {}
        if ref.namespace == "raw":
            fresh: bytes | None = None
            for location, key in targets:
                existing = self._stored_raw(location, key)
                if existing is not None:
                    stamped[location] = self._stamp_raw(caller, ref, data, existing, location)
                    continue
                if fresh is None:  # one label for every location a new item is written to
                    fresh = self._stamp_raw(caller, ref, data, None, location)
                stamped[location] = fresh
        with _undo.undo_operation():
            for location, key in targets:
                self._undo_copy(location, key, replaced=True)
            written = {
                location: self._locations[location].backend.put(
                    key, stamped.get(location, data), expect=expect
                )
                for location, key in targets
            }
        self._note_page_write(ref.namespace, ref.name)
        for location in written:
            self._note_location_used(location)
        if ref.namespace == "raw" and op == "put":
            for location, _ in targets:  # each location is recorded with its own bytes
                self._mark_adopted(ref, [location], stamped.get(location, data))
        return written

    def _undo_copy(self, location: str, key: Key, *, replaced: bool = False) -> str | None:
        """File the current bytes of *key* in the undo area before it is replaced or removed.

        The one undo hook of the facade (athenaeum#3790): ``put`` over an existing
        object and ``delete`` call it before the backend acts, and so does a transaction
        commit for each step. (``move`` never overwrites: it refuses an existing
        destination, so it removes nothing.) Returns the entry id, or ``None``
        when there is nothing to copy (the object does not exist yet: a create) or the
        registry declares the object exempt (:func:`athenaeum.storage.registry.undo_treatment`).
        A copy that cannot be filed raises :class:`~athenaeum.storage.undo.UndoCopyError`,
        so the write is refused and the object stays as it was. *replaced* is recorded in
        the entry: the object is written again, not removed (athenaeum#4412).
        """
        if _registry.undo_treatment(key.namespace, key.name) != _registry.UNDO_COPY:
            return None
        backend = self._locations[location].backend
        try:
            data = backend.read(key)
        except NotFoundError:
            return None
        except BackendKeyError:
            return None
        except OSError as exc:
            raise _undo.UndoCopyError(
                f"the undo copy of {location}:{key.namespace}:{key.name} could not be read "
                f"({exc}); the write is refused and the object is unchanged"
            ) from exc
        physical = self._physical_of(location, key)
        mode: int | None = None
        if physical is not None:
            try:
                st = os.lstat(physical)
                mode = stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else None
            except OSError:
                mode = None
        identity = (
            os.path.realpath(physical)
            if physical is not None
            else f"{self._serial}:{location}:{key.namespace}:{key.name}"
        )
        return _undo.file_copy(
            identity,
            data,
            ref=Ref(key.namespace, key.name, None, location),
            path=physical if physical is not None else f"{key.namespace}:{key.name}",
            mode=mode,
            cache_dir=self._cache_dir,
            replaced=replaced,
        )

    def _view_undo_copy(
        self, path: str, data: bytes, mode: int | None, *, replaced: bool = False
    ) -> str:
        """File *data*, the current bytes of the file at the absolute *path* that a directory
        view is about to replace or remove, in the undo area (athenaeum#3790).

        The view's choke point decides whether the object is copied
        (:func:`athenaeum.storage.registry.undo_treatment`) and reads the bytes; this
        files them under the store's cache directory, with the reference when a namespace
        of this store owns *path*, so :func:`~athenaeum.storage.undo.find_undo` finds it
        whichever path wrote it.
        """
        try:
            ref: Ref | None = self.ref_for_path(path)
        except ValueError:
            ref = None
        return _undo.file_copy(
            os.path.realpath(path),
            data,
            ref=ref,
            path=path,
            mode=mode,
            cache_dir=self._cache_dir,
            replaced=replaced,
        )

    def forget_undo(self, ref: Ref, *, pages: Iterable[bytes | None] = ()) -> list[str]:
        """Remove every undo copy this store filed for *ref*; return the removed ids.

        For an erasure that removes an object with :meth:`delete` (the off-corpus erasure):
        the delete files an undo copy like any other, and an erased object's bytes must
        not outlive the erasure in the undo area (athenaeum#3790). Gated as ``erase`` on the
        ref's locations: removing a copy is as destructive as an erasure. *pages* holds the
        bytes of the erased page: copies with its uid go too, whatever its name was then.
        """
        plan = self._plan("erase", ref, None)
        if plan is None:
            return []
        removed: list[str] = []
        uids = {_undo.page_uid(data) for data in pages} - {""}
        for location, key in plan[1]:
            removed += self._forget_undo_at(location, key, uids)
        return removed

    def _physical_of(self, location: str, key: Key) -> str | None:
        """The on-disk path of *key* at *location* when that location is a directory, else
        ``None`` (an undo entry records it as its ``path``)."""
        backend = self._locations[location].backend
        root = getattr(backend, "root", None)
        rel_path = getattr(backend, "rel_path", None)
        if not isinstance(root, str) or rel_path is None:
            return None
        return os.path.join(root, str(rel_path(key)))

    def _forget_undo_at(
        self, location: str, key: Key, uids: Collection[str] = ()
    ) -> list[str]:
        """Remove every undo entry filed for *key* at *location*, matched by its reference,
        by its on-disk path (an entry filed by path alone has no reference), or by *uids*."""
        return _undo.forget_undo_for(
            Ref(key.namespace, key.name, None, location),
            self._physical_of(location, key),
            cache_dir=self._cache_dir,
            uids=uids,
        )

    def _forget_undo_path(self, path: str, pages: Iterable[bytes | None] = ()) -> list[str]:
        """Remove every undo entry filed for the file at the absolute *path* (an erasure),
        or for a page with the uid of one of *pages* (its bytes), whatever its name was then."""
        uids = {_undo.page_uid(data) for data in pages} - {""}
        try:
            ref: Ref | None = self.ref_for_path(path)
        except ValueError:
            ref = None
        return _undo.forget_undo_for(ref, path, cache_dir=self._cache_dir, uids=uids)

    def _screen_apply(
        self,
        caller: RequestContext,
        ref: Ref,
        data: bytes,
        job: _screen.ScreenJob | None,
        locations: Sequence[str],
        *,
        chunk: bool | None = None,
    ) -> bytes:
        """Apply the screen to *data*: the one path of every screened write.

        Authorizes the vault locations the *job* routes to, writes the vault records,
        returns the screened bytes (a ledger's rows are screened too). A private value no
        rule places refuses the write (:class:`ScreeningError`) before any record. Last,
        a page with a value nobody cleared is held (:meth:`_hold_uncleared`).

        *locations* are where *data* goes. *chunk* is ``None`` for a whole object; for
        bytes that are appended it says whether they are whole lines.
        """
        if job is not None:
            self._gate(caller, "put", list(job.vault_locations))
            data = job.apply(self._store_vault_record).encode("utf-8")
        data = self._screen_ledger(caller, ref.namespace, ref.name, data)
        self._hold_uncleared(caller, ref, data, locations, chunk=chunk)
        return data

    def _public_page_locations(self, ref: Ref, locations: Sequence[str]) -> list[str]:
        """Those of *locations* where *ref* is a page others may read."""
        return [
            loc
            for loc in locations
            if self._locations[loc].adapter.corpus_policy.in_corpus
            and _hold_net.is_public_page(
                ref.namespace, ref.name, in_wiki=loc == DEFAULT_ADAPTER_NAME
            )
        ]

    def _uncleared(
        self, ref: Ref, data: bytes, locations: Sequence[str], chunk: bool | None = None
    ) -> _hold_net.Checked:
        """The first of *locations* that must not get *data*, as the page's name in a report
        and what is held; nothing held when every one may (athenaeum#4002). Settings that
        cannot be used are an error, not a hold: the rules in them are not known."""
        public = self._public_page_locations(ref, locations)
        if public:
            self._require_usable_settings()
        for location in public:
            try:
                stored: bytes | None = self._locations[location].backend.read(
                    Key(ref.namespace, ref.name)
                )
            except (OSError, BackendKeyError):
                stored = None  # nothing there that could already have the value
            whole = data
            if chunk is not None:
                current = stored or b""
                gap = _backend.line_break(current[-1:], data) if chunk else b""
                whole = current + gap + data
            found = _hold_net.uncleared(
                self,
                self._config,
                ref.name,
                whole,
                stored,
                routed=self._classifier is not None,
            )
            if found.held:
                return found
        return _hold_net.Checked("", ())

    def _hold_uncleared(
        self,
        caller: RequestContext,
        ref: Ref,
        data: bytes,
        locations: Sequence[str],
        *,
        chunk: bool | None = None,
    ) -> None:
        """Raise :class:`~athenaeum.storage.hold_net.HeldPublicWrite` for a page that gets a
        value nobody cleared (athenaeum#4002). Never changes *data*."""
        page, held, state = self._uncleared(ref, data, locations, chunk)
        if held:
            _hold_net.record_hold(
                page, held, writer=caller.label(), cache_dir=self._cache_dir, state=state
            )
            raise _hold_net.HeldPublicWrite(page, held)

    def _hold_for_view(
        self,
        namespace: str,
        name: str,
        data: bytes,
        location: str,
        caller: RequestContext,
        *,
        chunk: bool | None,
    ) -> None:
        """:meth:`_hold_uncleared` for a view of a page that another store owns as well."""
        self._hold_uncleared(caller, Ref(namespace, name), data, [location], chunk=chunk)

    def undecided_values(self, name: str, data: bytes) -> tuple[str, tuple[_hold_net.Held, ...]]:
        """What on the page *name* with *data* nobody has decided about (athenaeum#4002).

        The page's name in a report, and the counts by rule. Unlike :meth:`would_hold` it
        also counts what the stored page has already, and reports nothing.
        """
        self._gate(self._caller(), "read", [DEFAULT_ADAPTER_NAME])
        self._require_usable_settings()
        page, held, _ = _hold_net.uncleared(
            self, self._config, name, data, None, routed=self._classifier is not None
        )
        return page, held

    def would_hold(self, target: Ref | Path, data: bytes) -> bool:
        """Whether a write of *data* to *target* would be held (athenaeum#4002).

        For a writer that skips such a page and keeps its source. A hold is reported here
        as the write would report it. Nothing is written. A path that is no name of this
        store is not held here; the write itself decides about it.
        """
        caller = self._caller()
        try:
            ref = target if isinstance(target, Ref) else self.ref_for_path(target)
        except ValueError:
            return False
        targets = self._resolve(ref, None)
        if isinstance(targets, Discard):
            return False
        locations = [loc for loc, _ in targets]
        self._gate(caller, "put", locations)
        page, held, state = self._uncleared(ref, data, locations)
        if held:
            _hold_net.record_hold(
                page, held, writer=caller.label(), cache_dir=self._cache_dir, state=state
            )
        return bool(held)

    def _stamp_raw(
        self,
        caller: RequestContext,
        ref: Ref,
        data: bytes,
        existing: bytes | None,
        location: str | None = None,
    ) -> bytes:
        """*data* as the raw item *ref* is stored (athenaeum#3293).

        A new item is stamped. A rewrite of an item the store knows (adopted, or written
        through it) keeps the label it stored: a stamper that defines
        ``carry(context, ref, data, stored)`` is given the stored bytes and writes that
        core into *data*. A rewrite of a file that is NOT known to the store (an outside
        program dropped it and nothing has adopted it) trusts nothing in its bytes: the
        write is the adoption of *data*, stamped as a drop, and a drop held in
        quarantine is refused as an append to one is.
        """
        if existing is None:
            return self._stamper.stamp(caller, ref, data)
        if self._raw_unadopted(ref.name, location or ref.location, existing):
            if self._holds_drop(caller, ref):
                raise _screen.HeldFileError(
                    f"raw:{ref.name} is held in quarantine: no principal is mapped to it"
                )
            return self._stamper.stamp(_dropped(caller), ref, data)
        carry = getattr(self._stamper, "carry", None)
        if carry is None:
            return self._stamper.stamp(caller, ref, data)
        return bytes(carry(caller, ref, data, existing))

    def _raw_unadopted(self, name: str, location: str | None, stored: bytes) -> bool:
        """Whether the stored raw file *name* is one the store has not adopted or written.

        The predicate of :meth:`_adopt_raw` and ``raw.unadopted``: the file's bytes are
        not the ones recorded in the adoption ledger. With no screening configured
        nothing adopts a file and every stored raw file is read as the store's own.
        """
        if (location or DEFAULT_ADAPTER_NAME) != DEFAULT_ADAPTER_NAME:
            return False
        return self._screening.is_unadopted(name, stored)

    def _stored_raw(self, location: str, key: Key) -> bytes | None:
        """The bytes now stored at *key* of *location*, or ``None`` when there are none."""
        backend = self._locations[location].backend
        try:
            return backend.read(key) if backend.stat(key) is not None else None
        except NotFoundError:
            return None

    def _stamp_view_raw(
        self,
        name: str,
        location: str | None,
        data: bytes,
        caller: RequestContext,
        existing: bytes | None,
    ) -> bytes:
        """*data* as a directory view stores the raw item *name* (see :meth:`_stamp_raw`)."""
        ref = Ref("raw", name, None, location)
        return self._stamp_raw(caller or self._caller(), ref, data, existing, location)

    def _mark_view_raw(self, name: str, location: str | None, data: bytes) -> None:
        """Record the bytes a directory view stored for the raw item *name* as the store's."""
        self._mark_adopted(Ref("raw", name, None, location), [location or ""], data)

    def _screen_for_view(
        self,
        treatment: str,
        namespace: str,
        name: str,
        data: bytes,
        location: str | None,
        caller: RequestContext,
        *,
        chunk: bool | None = None,
    ) -> bytes:
        """The bytes a directory view stores for *data* (athenaeum#3225), or a refusal.

        *treatment* is what the artifact registry declares for the object. ``route``
        screens as :meth:`_write` does (vault record first, then the pointer);
        ``verify`` refuses a private value and never changes the bytes (a ledger's rows
        are checked field by field, as for a facade write); ``opaque`` is untouched.
        *chunk*: see :meth:`_screen_apply`.
        """
        if treatment == _registry.OPAQUE:
            return data
        ref = Ref(namespace, name)
        in_place = [location] if location is not None else []
        if treatment == _registry.ROUTE or namespace == "ledgers":
            job = self._screen_job(ref, data, in_place)
            return self._screen_apply(caller, ref, data, job, in_place, chunk=chunk)
        if self._classifier is None:
            return data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScreeningError(
                f"{namespace}:{name} is not UTF-8 text, so it cannot be screened"
            ) from exc
        if self._classifier.classify(text, page_type=None, source=None):
            raise ScreeningError(
                f"{namespace}:{name} is a machine record and holds a private value"
            )
        return data

    @staticmethod
    def _refuse_revealed(namespace: str, name: str, data: bytes) -> None:
        """Refuse *data* that carries a revealed value's mark (athenaeum#3524)."""
        if _screen.REVEALED_MARK.encode("utf-8") in data:
            _screen.refuse_revealed(data.decode("utf-8", "replace"), f"{namespace}:{name}")

    def _screen_job(
        self, ref: Ref, data: bytes, locations: Sequence[str]
    ) -> _screen.ScreenJob | None:
        """What screening *data* would do, or ``None`` when no rule applies. Pure."""
        namespace = ref.namespace
        if _registry.privacy_treatment(namespace, ref.name) != _registry.ROUTE:
            return None
        self._refuse_revealed(namespace, ref.name, data)
        if namespace not in _SCREENED_NAMESPACES:
            return None  # a ledger's declared fields are screened by _screen_ledger
        if namespace == "pages" and any(
            self._locations[loc].adapter.corpus_policy.in_corpus is False for loc in locations
        ):
            return None  # a page already routed to a vault is the vault's own content
        fields = namespace in _FIELD_NAMESPACES
        if self._classifier is None and not (fields and self._rules):
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScreeningError(
                f"{namespace}:{ref.name} is not UTF-8 text, so it cannot be screened"
            ) from exc
        return _screen.build_job(
            text,
            config=self._config,
            classifier=self._classifier,
            adapters={name: loc.adapter for name, loc in self._locations.items()},
            locations=frozenset(self._locations),
            raw_ref=f"raw:raw/{ref.name}" if namespace == "raw" else f"{namespace}:{ref.name}",
            page_type=ref.page_type,
            source=ref.name.split("/", 1)[0] if namespace == "raw" and "/" in ref.name else None,
            fields=fields,
        )

    def rewrites(self, ref: Ref, data: bytes) -> bool:
        """Whether a ``put`` of *data* at *ref* would store it rewritten by screening.

        Pure: it classifies as the write would, and stores, authorizes and audits
        nothing. It lets a mover tell a copy the store screened from a different object
        (athenaeum#3661). A ledger's rows (screened by :meth:`_screen_ledger`) and a raw
        object's stamp are not covered. Bytes the screen cannot read raise as the write
        would.
        """
        targets = self._resolve(ref, None)
        if isinstance(targets, Discard):
            return False
        job = self._screen_job(ref, data, [loc for loc, _ in targets])
        return job is not None and job.changed

    def _screen_ledger(
        self, caller: RequestContext, namespace: str, name: str, data: bytes
    ) -> bytes:
        """Screen the rows written to a ledger (a no-op for any other namespace).

        The fields the ledger declares as free text are screened; a private value in any
        other field refuses the write (:func:`athenaeum.storage.screen.screen_ledger`). Only
        ``.jsonl`` objects are rows; any other ledger object is stored as given.
        """
        if namespace != "ledgers" or self._classifier is None:
            return data
        if _registry.privacy_treatment(namespace, name) == _registry.OPAQUE:
            # Rows are JSON lines; the namespace also holds binary proofs (``.ots``,
            # ``.tsr`` under ``_witness_anchors/``) that carry no text to screen.
            return data
        self._refuse_revealed(namespace, name, data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScreeningError(
                f"ledgers:{name} is not UTF-8 text, so it cannot be screened"
            ) from exc
        return _screen.screen_ledger(
            text,
            name=name,
            config=self._config,
            classifier=self._classifier,
            adapters={n: loc.adapter for n, loc in self._locations.items()},
            locations=frozenset(self._locations),
            authorize=lambda vaults: self._gate(caller, "put", list(vaults)),
            store=self._store_vault_record,
        ).encode("utf-8")

    def _privacy_outcome(
        self, treatment: str, namespace: str, name: str, data: bytes, location: str | None
    ) -> tuple[str, list[str]]:
        """What screening *data* as ``namespace:name`` would do: ``(outcome, classes)``.

        The view's privacy audit (athenaeum#3522) asks this before every write of a view
        bound to this facade; nothing is applied. *outcome* is ``unchanged``,
        ``would_rewrite`` or ``would_refuse``; *classes* are the sensitivity classes the
        classifier found, sorted, never a value. The decision mirrors :meth:`_write`: a
        ledger (any treatment but ``opaque``) is screened as :meth:`_screen_ledger` screens
        it; another ``route`` object as :meth:`_screen_job` builds its job; a ``verify``
        object is refused when the classifier finds anything in it (the refusal
        athenaeum#3225 switches on); an ``opaque`` one is never classified. Bytes that are
        not UTF-8 text cannot be screened, so they would be refused, with no class; so
        would any write whose screening decision raises (a classifier failing closed, a
        routing configuration it cannot read), because :meth:`_write` raises the same.
        Pure: it classifies, and never stores, authorizes or audits.
        """
        if self._classifier is None or treatment == _registry.OPAQUE:
            return PRIVACY_UNCHANGED, []
        seen = _FoundClasses(self._classifier)
        adapters = {n: loc.adapter for n, loc in self._locations.items()}
        locations = frozenset(self._locations)
        try:
            text = data.decode("utf-8")
            if namespace == "ledgers":
                _lines, _rows, slots = _screen._ledger_slots(
                    text,
                    name=name,
                    config=self._config,
                    classifier=seen,
                    adapters=adapters,
                    locations=locations,
                )
                changed = any(slot.job.changed for slot in slots)
            elif treatment == _registry.ROUTE and namespace in _SCREENED_NAMESPACES:
                place = self._locations.get(location) if location is not None else None
                if (
                    namespace == "pages"
                    and place is not None
                    and place.adapter.corpus_policy.in_corpus is False
                ):
                    return PRIVACY_UNCHANGED, []  # a vault's own page is never screened
                job = _screen.build_job(
                    text,
                    config=self._config,
                    classifier=seen,
                    adapters=adapters,
                    locations=locations,
                    raw_ref=f"raw:raw/{name}" if namespace == "raw" else f"{namespace}:{name}",
                    source=name.split("/", 1)[0] if namespace == "raw" and "/" in name else None,
                    fields=namespace in _FIELD_NAMESPACES,
                )
                changed = job is not None and job.changed
            else:
                if seen.classify(text, page_type=None, source=None):
                    raise ScreeningError(f"{namespace}:{name} is a verify object")
                changed = False
        except UnicodeDecodeError:
            return PRIVACY_WOULD_REFUSE, []
        except Exception:  # noqa: BLE001 - whatever stops the decision stops the write
            # A refusal of the screen (ScreeningError), a classifier that fails closed
            # (sensitivity_routing.SensitivityRoutingError) or a routing configuration it
            # cannot read (StorageConfigError): :meth:`_write` raises each of these out of
            # the same calls, so once screening is on the write would be refused.
            return PRIVACY_WOULD_REFUSE, sorted(seen.found)
        return (PRIVACY_WOULD_REWRITE if changed else PRIVACY_UNCHANGED), sorted(seen.found)

    def _store_vault_record(
        self,
        targets: tuple[str, ...],
        sensitivity_class: str,
        base_id: str,
        value: str,
        source_ref: str,
    ) -> str:
        """Write one record to every target (idempotent) and return its id.

        The id is derived from the raw reference, class and span; when an
        existing record under it holds a different value, the next
        deterministic id is used, so a retry of the same text converges.
        """
        if not _screen.CLASS_RE.match(sensitivity_class):
            raise ScreeningError(f"{source_ref}: {sensitivity_class!r} is not a class name")
        try:
            primary = self._locations[targets[0]].backend
            for probe in range(_screen._MAX_ID_PROBES):
                record_id = _screen.next_record_id(base_id, probe)
                try:
                    existing = primary.read(_screen.vault_record_key(sensitivity_class, record_id))
                except NotFoundError:
                    break
                from athenaeum.models import parse_frontmatter

                if (
                    _screen.value_from_vault_body(
                        parse_frontmatter(existing.decode("utf-8"))[1]
                    )
                    == value
                ):
                    break
            else:
                raise ScreeningError(f"{source_ref}: no free vault record id -- failing closed")
            rendered = _screen.render_vault_record(
                record_id=record_id,
                sensitivity_class=sensitivity_class,
                source_ref=source_ref,
                value=value,
            ).encode("utf-8")
            key = _screen.vault_record_key(sensitivity_class, record_id)
            for name in targets:
                self._locations[name].backend.put(key, rendered, expect=ANY)
        except ScreeningError:
            raise
        except Exception as exc:
            raise ScreeningError(
                f"{source_ref}: failed to write class {sensitivity_class!r} to its vault "
                f"({type(exc).__name__}) -- failing closed"
            ) from exc
        return record_id

    # -- unscreened raw: the hold, adoption -------------------------------------------

    def _is_unadopted(self, key: Key, ledger: dict[str, dict[str, str]]) -> bool:
        if key.namespace != "raw" or not self._screening.in_scope(key.name):
            return False
        if f"raw/{key.name}" not in ledger:
            return True
        try:
            data: bytes | None = self._locations[DEFAULT_ADAPTER_NAME].backend.read(key)
        except (NotFoundError, OSError):
            data = None
        return self._screening.is_unadopted(key.name, data, ledger)

    def _unadopted_raw(self, location: str) -> list[Key]:
        """The raw objects of *location* neither screened nor adopted (none with no hold)."""
        if not self._screening.active or location != DEFAULT_ADAPTER_NAME:
            return []
        ledger = self._screening.load()
        backend = self._locations[location].backend
        keys = [m.key for m in _backend.list_all(backend, "raw", "")]
        return [key for key in keys if self._is_unadopted(key, ledger)]

    def _raw_out_of_commits(self, location: str) -> list[Key]:
        """:meth:`_unadopted_raw`, and what the store wrote and holds (athenaeum#4486)."""
        held = self._unadopted_raw(location)
        if not self._screening.active or location != DEFAULT_ADAPTER_NAME:
            return held
        known = self._screening.load().items()
        names = [rel[4:] for rel, entry in known if entry.get("state") == _screen.STATE_HELD]
        return list(dict.fromkeys([*held, *(Key("raw", name) for name in names)]))

    def _with_held(
        self,
        location: str,
        held: Sequence[Key],
        position: int,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """Add the held raw paths to a call's ``exclude`` (positional at *position*, or keyword)."""
        backend = self._locations[location].backend
        rels = {str(backend.rel_path(key)) for key in held}  # type: ignore[attr-defined]
        if len(args) > position:
            args = (*args[:position], {*args[position], *rels}, *args[position + 1 :])
        else:
            kwargs = {**kwargs, "exclude": {*kwargs.get("exclude", ()), *rels}}
        return args, kwargs

    def _mark_adopted(self, ref: Ref, locations: Sequence[str], data: bytes) -> None:
        if (
            self._screening.active
            and DEFAULT_ADAPTER_NAME in locations
            and self._screening.in_scope(ref.name)
        ):
            state = self._screening.written_state(ref.name, data)
            self._screening.mark(ref.name, RawScreening.sha(data), state)

    def _adopt_raw(self, name: str | None) -> AdoptionReport:
        """Screen unadopted raw files in place, by compare-and-swap, and record them.

        For each file not yet screened: read it with its version, screen it (vault
        records first), call the stamper once with the ambient context, replace
        the bytes only if the version is unchanged, and mark the bytes written.
        A file rewritten meanwhile, one over the size limit, one that is not
        UTF-8 or cannot be screened without being processed stays unadopted and
        is named in the report. Nothing here puts a value in the report or a log.
        """
        caller = self._caller()
        home = DEFAULT_ADAPTER_NAME
        self._gate(caller, "read", [home])
        self._gate(caller, "put", [home])
        report = AdoptionReport()
        screening = self._screening
        backend = self._locations[home].backend
        names = (
            [name]
            if name is not None
            else sorted(m.key.name for m in _backend.list_all(backend, "raw", ""))
        )
        ledger = screening.load()
        adapters = {n: loc.adapter for n, loc in self._locations.items()}
        for item in names:
            if not screening.in_scope(item):
                continue
            key = Key("raw", item)
            try:
                meta = backend.stat(key)
                if meta is None:
                    continue
                data = backend.read(key)
            except NotFoundError:
                continue
            entry = ledger.get(f"raw/{item}")
            if entry is not None and entry.get("sha") == RawScreening.sha(data):
                report.already.append(item)
                continue
            if screening.max_bytes and len(data) > screening.max_bytes:
                report.failed.append(item)
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                report.failed.append(item)
                continue
            if held_back(self._config, text) or _screen.needs_processing(
                text, item, screening.whole, screening.labels
            ):
                report.needs_processing.append(item)
                continue
            ref = Ref("raw", item, None, home)
            if self._holds_drop(caller, ref):
                _log.warning(
                    "raw adoption: %s is held in quarantine: no principal is mapped to it", item
                )
                report.quarantined.append(item)
                continue
            try:
                job = _screen.build_job(
                    text,
                    config=self._config,
                    classifier=self._classifier,
                    adapters=adapters,
                    locations=frozenset(self._locations),
                    raw_ref=f"raw:raw/{item}",
                    source=item.split("/", 1)[0] if "/" in item else None,
                    fields=True,
                )
                screened = text
                if job is not None:
                    self._gate(caller, "put", list(job.vault_locations))
                    screened = job.apply(self._store_vault_record)
                out = self._stamper.stamp(_dropped(caller), ref, screened.encode("utf-8"))
                if out != data:
                    backend.put(key, out, expect=meta.version)
                else:
                    current = backend.stat(key)
                    if current is None or current.version != meta.version:
                        raise ConflictError("rewritten while being screened")
            except (
                ScreeningError,
                ConflictError,
                NotFoundError,
                OSError,
                BackendKeyError,  # under a read-only intake root: it cannot be rewritten
            ) as exc:
                _log.warning("raw adoption: %s stays unadopted (%s)", item, type(exc).__name__)
                report.failed.append(item)
                continue
            ledger[f"raw/{item}"] = {"sha": RawScreening.sha(out), "state": _screen.STATE_SCREENED}
            report.adopted.append(item)
        if name is None:
            present = set(names)
            for rel in [r for r in ledger if r.startswith("raw/") and r[4:] not in present]:
                del ledger[rel]
        screening.save(ledger)
        return report

    def append(self, ref: Ref, data: bytes, *, whole_lines: bool = False) -> None:
        """Append *data* to *ref*. *whole_lines*: see
        :func:`athenaeum.storage.backend.append`."""
        caller = self._caller()
        targets = self._resolve(ref, None)
        if isinstance(targets, Discard):
            note_discard(targets.rule)
            return
        locs = [loc for loc, _ in targets]
        if self._public_page_locations(ref, locs) or (
            ref.namespace in ("pages", "queue")
            and self._classifier is not None
            and all(self._locations[loc].adapter.corpus_policy.in_corpus for loc in locs)
        ):
            # A value can be split across two appends, so the whole resulting object
            # is screened and written by compare-and-swap, never a chunk on its own.
            self._gate(caller, "append", locs)
            self._append_screened(caller, ref, data, targets, whole_lines)
            return
        if ref.namespace == "raw" and (self._classifier is not None or self._rules):
            # The same for a raw file, which must also stay listed: the whole file is
            # screened, so it is adopted by the append (athenaeum#3457).
            self._gate(caller, "append", locs)
            self._append_raw_screened(caller, ref, data, targets, whole_lines)
            return
        job = self._screen_job(ref, data, locs)
        self._gate(caller, "append", locs)
        if job is not None:
            # An appended chunk is screened like a put: records first, then the bytes.
            self._gate(caller, "put", list(job.vault_locations))
            data = job.apply(self._store_vault_record).encode("utf-8")
        # Each ledger append is whole rows, so the chunk is screened row by row.
        data = self._screen_ledger(caller, ref.namespace, ref.name, data)
        for location, key in targets:
            backend = self._locations[location].backend
            chunk = data
            if ref.namespace == "raw" and backend.stat(key) is None:
                # Only the write that creates an item is stamped: a chunk appended to
                # an existing item is not a new item (athenaeum#3293).
                chunk = self._stamper.stamp(caller, ref, data)
            _backend.append(backend, key, chunk, whole_lines=whole_lines)

    def _append_screened(
        self,
        caller: RequestContext,
        ref: Ref,
        data: bytes,
        targets: list[tuple[str, Key]],
        whole_lines: bool,
    ) -> None:
        for location, key in targets:
            backend = self._locations[location].backend
            meta = backend.stat(key)
            current = b"" if meta is None else backend.read(key)
            gap = _backend.line_break(current[-1:], data) if whole_lines else b""
            whole = current + gap + data
            job = self._screen_job(ref, whole, [location])
            whole = self._screen_apply(caller, ref, whole, job, [location])
            backend.put(key, whole, expect=None if meta is None else meta.version)

    def _append_raw_screened(
        self,
        caller: RequestContext,
        ref: Ref,
        data: bytes,
        targets: list[tuple[str, Key]],
        whole_lines: bool,
    ) -> None:
        """Append to a raw file by screening the whole resulting file and swapping it in.

        A value can be split across two appends, so the chunk alone is never the unit.
        The file is read with its version, the whole screened (vault records first), only
        the bytes the screen or the append added are stamped (all of them when the file
        was dropped by an outside program and is being adopted by this write), and the
        result replaces it by compare-and-swap. The file is then recorded as screened, so
        it stays in ``raw.list`` and is not held back from history. A dropped file that
        adoption would refuse (too large, not text, needs processing) refuses the append
        and stays held.
        """
        for location, key in targets:
            backend = self._locations[location].backend
            meta = backend.stat(key)
            current = b"" if meta is None else backend.read(key)
            home = location == DEFAULT_ADAPTER_NAME
            adopting = (
                meta is not None
                and home
                and self._screening.active
                and self._screening.is_unadopted(key.name, current)
            )
            if adopting:
                self._require_adoptable(key.name, current)
            gap = _backend.line_break(current[-1:], data) if whole_lines else b""
            whole = current + gap + data
            job = self._screen_job(ref, whole, [location])
            screened = whole
            if job is not None:
                self._gate(caller, "put", list(job.vault_locations))
                screened = job.apply(self._store_vault_record).encode("utf-8")
            kept = 0 if adopting else len(os.path.commonprefix([current, screened]))
            # Only the write that creates an item, or adopts a dropped one, is stamped; a
            # chunk appended to an existing item is not a new item (athenaeum#3293).
            stamped = adopting or not current
            tail = screened[kept:]
            if stamped:
                tail = self._stamper.stamp(_dropped(caller) if adopting else caller, ref, tail)
            out = screened[:kept] + tail
            backend.put(key, out, expect=None if meta is None else meta.version)
            if home:
                self._mark_adopted(Ref("raw", key.name, None, location), [location], out)

    def _holds_drop(self, caller: RequestContext, ref: Ref) -> bool:
        """Whether the stamper holds the dropped file *ref* back instead of adopting it.

        A stamper may define ``holds_drop(context, ref)``; one that does not holds nothing.
        A held file is not adopted: it stays where it is, out of ``raw.list``, history and
        push, and is named in the adoption report (athenaeum#3293).
        """
        holds = getattr(self._stamper, "holds_drop", None)
        return bool(holds is not None and holds(_dropped(caller), ref))

    def _require_adoptable(self, name: str, data: bytes) -> None:
        """Raise :class:`ScreeningError` for a raw file adoption would leave unadopted."""
        if self._holds_drop(self._caller(), Ref("raw", name, None, DEFAULT_ADAPTER_NAME)):
            raise _screen.HeldFileError(
                f"raw:{name} is held in quarantine: no principal is mapped to it"
            )
        screening = self._screening
        if screening.max_bytes and len(data) > screening.max_bytes:
            raise ScreeningError(f"raw:{name} is over the size limit; it stays unadopted")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ScreeningError(f"raw:{name} is not UTF-8 text; it stays unadopted") from exc
        if held_back(self._config, text) or _screen.needs_processing(
            text, name, screening.whole, screening.labels
        ):
            raise ScreeningError(
                f"raw:{name} cannot be screened without being processed; it stays unadopted"
            )

    def delete(self, ref: Ref, *, expect: str | object = ANY, field: str | None = None) -> bool:
        plan = self._plan("delete", ref, field)
        if plan is None:
            return False
        for location, _ in plan[1]:
            self._require_destructive_ok(location, "delete")
        deleted = False
        with _undo.undo_operation():
            for location, key in plan[1]:
                self._undo_copy(location, key)
            for location, key in plan[1]:
                deleted = self._locations[location].backend.delete(key, expect=expect) or deleted
        return deleted

    def _directory_target(self, op: str, ref: Ref) -> tuple[Backend, Key | str] | None:
        """The backend and key of a directory *ref* after the *op* gate; ``None`` if discarded.

        A *ref* named ``""`` or ``"."`` addresses its namespace's own directory (``raw/``,
        ``wiki/``): the target is then the namespace name. Only the directory operations
        accept it; every other operation still refuses an empty name.
        """
        caller = self._caller()
        own = ref.name in ("", ".")
        if own:
            # A namespace's own directory is not a routed object: no page type, and the
            # location is the one pinned or the default. (``resolve`` would build a Key.)
            if ref.page_type is not None:
                raise ValueError("a namespace's own directory takes no page type")
            location, key = ref.location or DEFAULT_ADAPTER_NAME, None
        else:
            targets = self._resolve(ref, None)
            if isinstance(targets, Discard):
                return None
            if len(targets) != 1:
                raise ValueError(f"{ref.name} resolves to {len(targets)} locations, not one")
            location, key = targets[0]
        self._gate(caller, op, [location])
        backend = self._locations[location].backend
        if not getattr(backend.capabilities, "directories", False):
            raise CapabilityError(f"location {location!r} declares no directories")
        return backend, ref.namespace if own else cast(Key, key)

    def ensure_dir(self, ref: Ref) -> bool:
        """Make the empty directory *ref* names; ``True`` when this call created it.

        Authorized as a ``put``: a caller who may not write the location may not
        create a directory in it. A path that is a file raises
        :class:`~athenaeum.storage.backend.ConflictError`; a discarded ref creates nothing.
        """
        target = self._directory_target("put", ref)
        if target is None:
            return False
        return bool(target[0].ensure_dir(target[1]))  # type: ignore[attr-defined]

    def remove_empty_dir(self, ref: Ref) -> bool:
        """Remove the directory *ref* names only when nothing is in it.

        ``True`` when it was removed, ``False`` when there is no such directory.
        A directory holding anything raises
        :class:`~athenaeum.storage.backend.ConflictError` and is left alone: this is
        how a rollback removes the directories it made without ever taking content.
        Authorized as a ``delete``.
        """
        target = self._directory_target("delete", ref)
        if target is None:
            return False
        return bool(target[0].remove_empty_dir(target[1]))  # type: ignore[attr-defined]

    def list(
        self, namespace: str, prefix: str = "", *, location: str | None = None
    ) -> list[Listed]:
        """Objects under *prefix*, from every location the caller may read.

        A location the caller may not read is left out, not refused.
        """
        caller = self._caller()
        candidates = [
            loc.name
            for loc in self._locations.values()
            if (location is None or loc.name == location)
            and (loc.layout is None or namespace in loc.layout)
            and (namespace == "pages" or loc.name == DEFAULT_ADAPTER_NAME)
        ]
        readable = self._gate(caller, "list", candidates, drop_denied=True)
        out: list[Listed] = []
        hide = namespace == "raw" and self._screening.active
        ledger = self._screening.load() if hide else {}
        for name in readable:
            metas = _backend.list_all(self._locations[name].backend, namespace, prefix)
            if hide and name == DEFAULT_ADAPTER_NAME:
                metas = [m for m in metas if not self._is_unadopted(m.key, ledger)]
            out.extend(Listed(name, meta) for meta in metas)
        return out

    def move(self, src: Ref, dst: Ref) -> None:
        """Rename within one location; refuses a move between locations."""
        caller = self._caller()
        a, b = self._resolve(src, None), self._resolve(dst, None)
        if isinstance(a, Discard) or isinstance(b, Discard):
            raise ValueError("a discarded reference cannot be moved")
        if len(a) != 1 or len(b) != 1 or a[0][0] != b[0][0]:
            raise ValueError("move needs one location for both references")
        location = a[0][0]
        self._gate(caller, "move", [location])
        self._require_destructive_ok(location, "move")
        src_key, dst_key = a[0][1], b[0][1]
        text_ns = _SCREENED_NAMESPACES - {"raw"}  # pages, queue, quarantine: one screen
        crossing = src_key.namespace != dst_key.namespace
        if crossing and dst_key.namespace in _SCREENED_NAMESPACES | {"ledgers"} and not (
            src_key.namespace in text_ns and dst_key.namespace in text_ns
        ):
            # A rename into a screened namespace from one that is not screened the same
            # way would carry bytes past the screen: put them instead.
            raise ScreeningError(
                f"cannot move {src_key.namespace}:{src_key.name} to the "
                f"{dst_key.namespace} namespace; write the content with put so it is screened"
            )
        backend = self._locations[location].backend
        marked: bytes | None = None
        if (
            src_key.namespace == "raw"
            and self._screening.active
            and location == DEFAULT_ADAPTER_NAME
        ):
            data = backend.read(src_key)
            if self._screening.is_unadopted(src_key.name, data):
                if crossing:
                    raise ScreeningError(
                        f"raw:{src_key.name} is not screened yet; adopt it before moving it"
                    )
            else:
                marked = data  # the moved file is as screened as it was
        if self._public_page_locations(Ref(dst_key.namespace, dst_key.name), [location]):
            # A held page must not become public by a rename out of a queue or a quarantine.
            self._hold_uncleared(
                caller,
                Ref(dst_key.namespace, dst_key.name),
                backend.read(src_key),
                [location],
            )
        _backend.move(backend, src_key, dst_key)
        if marked is not None:
            self._mark_adopted(Ref("raw", dst_key.name, None, location), [location], marked)

    def erase(self, ref: Ref, *, uid: str | None = None) -> int:
        """Delete *ref* from every location that holds it, then tell every cache.

        Also deletes, at once and whatever their age (no sweep grace), every content-addressed
        vault version ``records/<page_type>/<uid>/*`` of the page in every location that
        holds pages, and scrubs the page's steps out of every pending and quarantined
        transaction journal, so no recovery can write the value back (an erased uid's
        steps are removed from a journal, which is deleted when nothing else remains;
        its other steps still replay). *uid* defaults to the stem of the page name; a page
        ref without a ``page_type`` must pass it (then every type's ``records/*/<uid>/``
        goes).

        Runs under the ``txn`` lease and the write barrier, taken as a storage-internal hold:
        it needs ``erase`` on the page's locations and ``delete`` on every location that
        holds a version, not ``put`` on the default location. Journal steps are scrubbed only
        for the page's own ``(location, key)`` targets and for vault versions of the uid at
        locations the caller may delete on; a pending write elsewhere is left alone, and the
        scrub is audited. Refuses, before deleting anything, a location declared
        non-purgeable, and a page ref with neither ``page_type`` nor ``uid=``. Every delete
        is fenced by the lease. Bumps ``journal:erase-epoch``, so a transaction staged before
        the erase raises :class:`TransactionConflict` when committed. Returns how many pages
        and vault versions went.

        Not covered: a version history (git) keeps what it already committed.
        """
        plan = self._plan("erase", ref, None)
        if plan is None:
            return 0
        caller, targets = plan
        for location, _ in targets:
            if not self._locations[location].adapter.purgeable:
                raise ValueError(f"location {location!r} is declared non-purgeable; erase refused")
        if ref.namespace == "pages" and ref.page_type is None and uid is None:
            raise ValueError(
                "erase of a page needs its page_type (the vault versions are filed under it) "
                "or an explicit uid=; refusing to report success after deleting nothing"
            )
        if uid is None and ref.namespace == "pages":
            uid = PurePosixPath(ref.name).stem
        page_type = ref.page_type if ref.namespace == "pages" else None
        sources = [
            name
            for name, loc in self._locations.items()
            if loc.layout is None or "pages" in loc.layout
        ]
        version_prefix = (
            None
            if uid is None
            else (f"records/{page_type}/{uid}/" if page_type is not None else "records/")
        )

        def is_version(name: str) -> bool:
            parts = name.split("/")
            return (
                uid is not None
                and len(parts) >= 4
                and parts[0] == "records"
                and parts[2] == uid
                and (page_type is None or parts[1] == page_type)
            )

        target_pairs = {(location, key) for location, key in targets}
        uids: set[str] = set()
        for location, key in targets:
            with contextlib.suppress(BackendKeyError, NotFoundError):
                uids.add(_undo.page_uid(self._locations[location].backend.read(key)))
        uids.discard("")
        held = self._take_lease(caller, TXN_LEASE)  # a fresh hold replays orphaned journals first
        try:
            with _txn.write_barrier():
                held.renew()
                versions: list[tuple[str, Key]] = []
                if version_prefix is not None:
                    for name in sources:
                        for meta in _backend.list_all(
                            self._locations[name].backend, "pages", version_prefix
                        ):
                            if is_version(meta.key.name):
                                versions.append((name, meta.key))
                # Every refusal comes before the first delete.
                self._gate(caller, "delete", sorted({name for name, _ in versions}))
                for name, _ in versions:
                    if not self._locations[name].adapter.purgeable:
                        raise ValueError(
                            f"location {name!r} is declared non-purgeable; erase refused"
                        )
                # A journal step is scrubbed only where this caller may delete: the page's
                # own targets, and vault versions of the uid at a location it may delete on.
                # A pending write to anywhere else is left for someone who can touch it.
                deletable = set(self._gate(caller, "delete", sources, drop_denied=True))
                # Journals first: a recovery must not write the page or a version back.
                markers = [f'"{key.name}"'.encode() for _, key in targets]
                if uid is not None and page_type is not None:
                    markers.append(f"records/{page_type}/{uid}/".encode())
                scrubbed = _txn.scrub_journals(
                    self._journal_backend(),
                    held,
                    match=lambda step: (
                        (step.location, step.key) in target_pairs
                        or (
                            step.location in deletable
                            and step.key.namespace == "pages"
                            and is_version(step.key.name)
                        )
                    ),
                    markers=markers,
                )
                if scrubbed:  # journals live in the default location: record that they were edited
                    self._audit(caller, "erase", DEFAULT_ADAPTER_NAME, Decision.allow())
                # Whatever was staged before now must not commit: it may carry the bytes.
                _txn.bump_erase_epoch(self._journal_backend(), held)
                count = 0
                for location, key in targets:
                    held.verify()
                    count += int(self._locations[location].backend.delete(key))
                for name, key in versions:
                    held.verify()
                    count += int(self._locations[name].backend.delete(key))
        finally:
            held.release()
        # An undo copy holds the bytes from before the erasure: none may outlive it.
        for location, key in targets:
            self._forget_undo_at(location, key, uids)
        for invalidate in list(self._invalidators):
            invalidate(ref)
        return count

    def register_cache_invalidator(self, fn: Callable[[Ref], None]) -> None:
        """Call *fn(ref)* after every :meth:`erase`."""
        self._invalidators.append(fn)

    # -- leases, transactions and the sweep ---------------------------------------------

    def created_root_dirs(self) -> tuple[Path, ...]:
        """The directories ``open_store(create=True)`` made, deepest first.

        The knowledge root and each ancestor that did not exist, then any surface
        root made inside it. Empty when everything already existed, or after
        :meth:`discard_created_root`.
        """
        return tuple(c.path for c in self._created_root_dirs)

    def discard_created_root(self) -> None:
        """Remove exactly the directories :meth:`created_root_dirs` lists, each only if empty.

        The rollback of an init, run after ``history(...).discard_created_repository()``
        (a repository inside the root makes it non-empty). Deepest first; never
        recursive. A directory with anything in it stops the removal with
        :class:`~athenaeum.storage.backend.ConflictError` naming it, the rest stay.
        A directory already gone is fine; one that is now a symlink is refused before
        any removal. A directory this open did not create is never touched.
        Refused up front, nothing removed, while a recorded directory holds anything
        else, such as the repository this open created. Authorized as a ``delete`` on
        the knowledge root's location and on every location whose directories are
        removed.
        """
        recorded = self._created_root_dirs
        self._gate(
            self._caller(),
            "delete",
            sorted({DEFAULT_ADAPTER_NAME, *(c.location for c in recorded)}),
        )
        marker = self._created_marker
        pinned = next((c.ident for c in recorded if c.path == marker), None)
        if marker is not None and pinned is not None:
            # The marker this open wrote into a root it created goes with that root
            # (athenaeum#3646), only while that root is still the very directory made
            # (by identity) and the file is still the untouched marker; anything else
            # is left, and the removal below reports it.
            try:
                now = os.stat(marker)
                if (now.st_dev, now.st_ino) == pinned and local.is_config_marker(marker):
                    local.remove_config(marker)
                    self._created_marker = None
            except OSError:
                pass
        try:
            _remove_created_dirs(
                [c.path for c in recorded], idents={c.path: c.ident for c in recorded}
            )
        finally:
            self._created_root_dirs = tuple(c for c in recorded if os.path.lexists(c.path))

    def init_result(self, location: str) -> Any:
        """What opening *location* with ``create`` did: an ``InitResult``, else ``None``.

        ``None`` when the open found a repository already there, made none (a files
        or memory location), or was not asked to create.
        """
        if location not in self._locations:
            raise AccessDenied("init_result", location, "unknown location")
        return getattr(self._locations[location].backend, "init_result", None)

    def _journal_home(self) -> _Location:
        return self._locations[DEFAULT_ADAPTER_NAME]

    def _journal_backend(self) -> Backend:
        """Where leases and journals live: the same place a ``RunLock`` on this root uses.

        Inside the git directory when the root is a repository, else under
        ``.athenaeum/journal``, whatever the location's own backend is. A memory
        location keeps them in itself.
        """
        home = self._journal_home()
        return home.backend if home.root is None else _lease.backend_for_root(home.root)

    def _reachable(self, caller: RequestContext, location: str, op: str) -> Backend | None:
        """The backend of *location* when the caller may do *op* there, else ``None``."""
        if location not in self._locations:
            return None
        try:
            self._gate(caller, op, [location])
        except AccessDenied:
            return None
        return self._locations[location].backend

    def lease(
        self,
        name: str,
        *,
        ttl: float | None = None,
        wait: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> _lease.LeaseHandle:
        """Take (or, in this process, join) the lease *name*; a context manager.

        ``run`` is "one run at a time"; ``txn`` is the short lease a transaction commit,
        a recovery and a sweep each hold for their own length. *wait* retries a lease
        another holder has, with backoff, for that many seconds (default: 30 for
        ``txn``, none for any other name). *ttl* defaults to 60 seconds for ``txn`` and
        15 minutes otherwise; a held lease is renewed until released.

        Taking a lease writes its object, so the authorizer is asked for a ``put`` on
        the default location. A fresh acquisition first replays the transaction
        journals whose owner no longer holds its lease. The lease is held by the
        process, so a ``RunLock`` on the same root and this call are one hold.
        """
        caller = self._caller()
        self._gate(caller, "put", [DEFAULT_ADAPTER_NAME])
        return self._take_lease(caller, name, ttl=ttl, wait=wait, clock=clock)

    def _take_lease(
        self,
        caller: RequestContext,
        name: str,
        *,
        ttl: float | None = None,
        wait: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> _lease.LeaseHandle:
        """:meth:`lease` without asking the authorizer about a ``put`` on the default
        location: a storage-internal hold for an action the caller was already authorized
        for (erase, requeue), whose lease object is bookkeeping, not a wiki write."""
        home = self._journal_home()
        journal = self._journal_backend()
        scope = (
            _lease.scope_for_root(home.root)
            if home.root is not None
            else f"memory:{id(home.backend)}"
        )

        def recover(handle: _lease.LeaseHandle) -> None:
            if handle.name != TXN_LEASE:
                # Recovery runs only under the txn lease: take it (bounded wait), which
                # replays orphaned journals as it is acquired, and let it go again.
                try:
                    self.lease(TXN_LEASE).release()
                except LeaseHeldError:
                    pass  # someone else holds txn and will recover
                return
            _txn.recover(
                journal,
                lambda loc, op: self._reachable(caller, loc, op),
                handle,
            )

        is_txn = name == TXN_LEASE
        extra: dict[str, Any] = {} if clock is None else {"clock": clock}
        return _lease.acquire(
            journal,
            name,
            scope=scope,
            ttl=ttl if ttl is not None else (60.0 if is_txn else _lease.DEFAULT_TTL_SECONDS),
            wait=wait if wait is not None else (30.0 if is_txn else 0.0),
            recover=recover,
            **extra,
        )

    def requeue_journal(self, txn_id: str) -> None:
        """Move a quarantined journal back so the next ``txn`` acquisition replays it.

        For one set aside for a reason since fixed (``athenaeum doctor`` lists them and
        says why). Needs ``put`` on the default location, where journals live.
        """
        caller = self._caller()
        self._gate(caller, "put", [DEFAULT_ADAPTER_NAME])
        with self._take_lease(caller, TXN_LEASE) as held, _txn.write_barrier():
            _txn.requeue_journal(self._journal_backend(), held, txn_id)

    def transaction(
        self,
        lease: _lease.LeaseHandle | None = None,
        *,
        on_step: _txn.StepHook | None = None,
    ) -> _txn.Transaction:
        """Stage compare-and-swap steps across locations; ``commit`` journals and applies them.

        Every step is checked with the authorizer (``put`` or ``delete`` on its
        location) before any backend is touched, a page others may read already when it
        is staged. Without *lease* the commit takes
        the short ``txn`` lease for its length (never ``run``).
        """
        caller = self._caller()

        def gate(op: str, location: str) -> None:
            self._gate(caller, op, [location])

        return _txn.Transaction(
            home=DEFAULT_ADAPTER_NAME,
            backends={name: loc.backend for name, loc in self._locations.items()},
            acquire_lease=lambda: self.lease(TXN_LEASE),
            journal=self._journal_backend(),
            lease=lease,
            gate=gate,
            on_step=on_step,
            screen=lambda location, key, data: self._screen_staged(caller, location, key, data),
            applied=self._after_commit,
            undo=self._undo_copy,
        )

    def _after_commit(self, steps: Sequence[_txn.Step], skipped: Sequence[str]) -> None:
        self._mark_applied_raw(steps, skipped)
        for step in steps:
            if step.kind == "put" and step.label() not in skipped:
                self._note_page_write(step.key.namespace, step.key.name)
                self._note_location_used(step.location)

    def _screen_staged(self, caller: RequestContext, location: str, key: Key, data: bytes) -> bytes:
        """Screen (and, for raw, stamp) a transaction ``put`` as it is staged.

        Runs before the step is held, so no unscreened byte is journalled. Vault
        records are written first, as for a put.
        """
        ref = Ref(key.namespace, key.name, None, location)
        if self._public_page_locations(ref, [location]):
            self._gate(caller, "put", [location])  # the check below reads the page
        job = self._screen_job(ref, data, [location])
        data = self._screen_apply(caller, ref, data, job, [location])
        if key.namespace == "raw":
            data = self._stamp_raw(caller, ref, data, self._stored_raw(location, key), location)
        return data

    def _mark_applied_raw(self, steps: Sequence[_txn.Step], outcomes: Sequence[str]) -> None:
        for step, outcome in zip(steps, outcomes, strict=True):
            if (
                step.kind == "put"
                and step.key.namespace == "raw"
                and step.data is not None
                and outcome == _txn.APPLIED
            ):
                ref = Ref("raw", step.key.name, None, step.location)
                self._mark_adopted(ref, [step.location], step.data)

    def sweep_vault(
        self,
        location: str,
        extract: Callable[[bytes], Iterable[str]],
        *,
        lease: _lease.LeaseHandle | None = None,
        grace: float = _txn.GRACE_SECONDS,
        now: float | None = None,
    ) -> _Names:
        """Delete vault versions of *location* no page references, past the grace period.

        The sweep scans the pages of every location itself; *extract* maps a page's
        bytes to the content hashes it references. It needs permission to list and
        read every location holding pages (a refusal raises ``AccessDenied`` before
        anything is deleted). The scan runs without the ``txn`` lease; the deletes run in
        batches, each under a ``txn`` lease taken and released here (with a *lease* given,
        the whole sweep runs inside the caller's hold). See :func:`athenaeum.storage.txn.sweep`.
        """
        caller = self._caller()
        sources = [
            name
            for name, loc in self._locations.items()
            if loc.layout is None or "pages" in loc.layout
        ]
        self._gate(caller, "delete", [location])
        self._gate(caller, "list", sources)
        self._gate(caller, "read", sources)
        return _txn.sweep(
            self._locations[location].backend,
            location,
            lease if lease is not None else (lambda: self.lease(TXN_LEASE)),
            page_sources={name: self._locations[name].backend for name in sources},
            extract=extract,
            home=self._journal_backend(),
            grace=grace,
            now=now,
        )

    # -- history and sync -----------------------------------------------------------

    def history(self, location: str) -> _HistoryAccess:
        return _HistoryAccess(self, location)

    def sync(self, location: str) -> _SyncAccess:
        return _SyncAccess(self, location)

    def repository(self, location: str) -> Repository | None:
        """The repository that contains *location*'s root, or ``None`` (athenaeum#3519).

        Unlike :meth:`history`, this answers for a surface mounted below its
        repository's top level. Each call on the handle passes the authorizer.
        """
        if location not in self._locations:
            raise AccessDenied("repository", location, "unknown location")
        root = self._locations[location].root
        return None if root is None else _git.repository(root)

    def has_history(self, location: str) -> bool:
        """Whether *location* declares the history capability; ``False`` for an unknown one."""
        loc = self._locations.get(location)
        return loc is not None and bool(getattr(loc.backend.capabilities, "history", False))

    def migrate_legacy_ledger(self, name: str, new_path: Path) -> None:
        """Move the machine-local ledger *name* left in this store's wiki to *new_path*.

        A no-op unless a populated file of that name is still there. Every step on it
        goes through a directory view, which asks each live store that owns the path; a
        live *self* is therefore the store asked, and no other is opened. A store that
        was closed opens its root's own again. See
        :func:`athenaeum.storage.legacy_ledger.migrate_legacy_ledger`.
        """
        from athenaeum.storage.legacy_ledger import migrate_legacy_ledger

        def bound(root: str) -> StorageFacade:
            return self if self in _OPEN_FACADES else facade_for(root)

        migrate_legacy_ledger(self.directory("wiki") / name, new_path, open_store=bound)

    def release_all_leases(self) -> None:
        """Drop every repository sync lease this process holds (the end of a run)."""
        from athenaeum.storage.sync_lease import release_all_leases

        release_all_leases()

    def _capability(self, location: str, attr: str) -> Any:
        if location not in self._locations:
            raise AccessDenied(attr, location, "unknown location")
        inner = getattr(self._locations[location].backend, attr, None)
        if inner is None:
            raise CapabilityError(f"location {location!r} declares no {attr}")
        return inner

    def sync_locations(self, read_only: bool | None = None) -> tuple[str, ...]:
        """Locations whose backend declares sync, optionally by their ``read_only`` flag."""
        return tuple(
            loc.name
            for loc in self._locations.values()
            if getattr(loc.backend.capabilities, "sync", False)
            and (read_only is None or loc.adapter.read_only is read_only)
        )

    # -- questions about the layout ---------------------------------------------------

    def locations(self) -> tuple[str, ...]:
        return tuple(self._locations)

    def capabilities(self, location: str) -> Capabilities:
        return self._locations[location].backend.capabilities

    def location_for(self, page_type: str | None) -> str:
        return location_for_class(page_type, self._config)

    def policy(self, page_type: str | None) -> PagePolicy:
        corpus = corpus_policy_for_class(page_type, self._config)
        return PagePolicy(
            embedded=corpus.embedded,
            recallable=corpus.recallable,
            merge_eligible=corpus.merge_eligible,
            sensitive=self._locations[self.location_for(page_type)].adapter.sensitive,
        )

    # -- path tokens ---------------------------------------------------------------

    def ref_for_path(self, path: str | os.PathLike[str]) -> Ref:
        """The :class:`Ref` of *path*, by its text alone.

        Matches the path against each location's registered root (the longest
        wins) and classifies the rest through that location's layout. Never
        touches the filesystem: no ``stat``, no ``resolve``, no symlink
        following. Raises ``ValueError`` for a path that is relative, outside
        every root, a root itself, or in no namespace.

        A path under a declared intake root (``storage.intake_roots``,
        athenaeum#3506) maps to the ``raw`` name its link gives it: with
        ``raw/auto-memory/x`` linked to ``/outside/x``, both
        ``<root>/raw/auto-memory/x/a.md`` and ``/outside/x/a.md`` are
        ``raw:auto-memory/x/a.md``. The text only chooses the name. Reading that
        name walks the link, and the walk decides by device and inode whether
        the link still leads to the declared folder. This one case does look at
        the filesystem: an outside path is mapped only while the link at its
        declared place leads to the declared folder, so a path under a folder
        that is no longer linked maps to nothing.
        """
        text = os.path.normpath(os.fspath(path))
        if not os.path.isabs(text):
            raise ValueError(f"{os.fspath(path)!r} is not an absolute path")
        for root, name in self._tokens:
            prefix = os.path.normpath(root)
            if text.startswith(prefix.rstrip(os.sep) + os.sep):
                relative = text[len(prefix.rstrip(os.sep)) + 1 :].replace(os.sep, "/")
                layout = self._locations[name].layout or {}
                found = _classify(layout, relative)
                if found is None:
                    raise ValueError(f"{os.fspath(path)!r} belongs to no namespace of {name!r}")
                return Ref(found[0], found[1], None, name)
        for target, declared in self._intake_tokens:
            prefix = target.rstrip(os.sep) + os.sep
            if text.startswith(prefix):
                if not _intake_roots.leads_to(self._knowledge_root, declared):
                    continue
                relative = f"{declared.link}/{text[len(prefix) :].replace(os.sep, '/')}"
                layout = self._locations[DEFAULT_ADAPTER_NAME].layout or {}
                found = _classify(layout, relative)
                if found is None:
                    break
                return Ref(found[0], found[1], None, DEFAULT_ADAPTER_NAME)
        raise ValueError(f"{os.fspath(path)!r} is under no registered location root")

    # -- recall --------------------------------------------------------------------

    def register_index(self, engine: RecallEngine) -> None:
        """Register the engine :meth:`recall` calls."""
        self._engine = engine

    def recall(self, query: str, **options: Any) -> _Hits:
        """Run *query* over the locations the caller may read; drop any other hit.

        The engine is told which locations to search and is given the local
        index and a handoff for the vector client, but a hit is kept only if
        its ``surface`` names a readable location, so an engine that ignores
        the list still cannot leak.
        """
        if self._engine is None:
            raise CapabilityError("no recall engine is registered (register_index)")
        caller = self._caller()
        candidates = [
            loc.name
            for loc in self._locations.values()
            if corpus_policy_for_class_of(loc.adapter).recallable
        ]
        readable = self._gate(caller, "recall", candidates, drop_denied=True)
        if not readable:
            return []
        index = local.sqlite("wiki_index", cache_dir=self._cache_dir)
        try:
            hits = list(
                self._engine.query(
                    query,
                    locations=tuple(readable),
                    index=index,
                    vectors=local.handoff("wiki_vectors", cache_dir=self._cache_dir),
                    **options,
                )
            )
        finally:
            index.close()
        kept: list[Any] = []
        for hit in hits:
            surface = (
                hit.get("surface") if isinstance(hit, Mapping) else getattr(hit, "surface", None)
            )
            location = DEFAULT_ADAPTER_NAME if surface == "wiki" else surface
            if location in readable:
                kept.append(hit)
        return kept


def corpus_policy_for_class_of(adapter: StorageAdapter) -> Any:
    """The corpus policy of one location (an adapter), not of a page class."""
    return adapter.corpus_policy


class _ContentReader:
    """What ``athenaeum.models.ContentReader`` asks of a store: size, and a bounded read."""

    def __init__(self, facade: StorageFacade) -> None:
        self._facade = facade

    def _ref(self, path: str | os.PathLike[str]) -> Ref:
        # ``absolute()`` keeps a literal ``~`` literal and makes a relative path
        # absolute against the working directory, as the models read always did.
        absolute = Path(path).absolute()
        try:
            return self._facade.ref_for_path(absolute)
        except ValueError as exc:
            raise UnclassifiedPathError(f"refused: {exc}") from exc

    def size(self, path: str | os.PathLike[str]) -> int:
        size = self._facade.size(self._ref(path))
        if size is None:
            raise FileNotFoundError(f"{path} does not exist")
        return size

    def read(self, path: str | os.PathLike[str], max_bytes: int | None = None) -> bytes:
        return self._facade.read(self._ref(path), max_bytes=max_bytes)


class _HistoryAccess:
    """``history`` of one location; each method passes the authorizer first."""

    _READ = frozenset(
        {
            "head",
            "read_at",
            "list_at",
            "changed",
            "content_id",
            "read_pinned",
            "uncommitted",
            "deletion_messages",
        }
    )
    _COMMIT = frozenset(
        {
            "snapshot",
            "commit",
            "restore",
            "pin",
            "initialize",
            "seed",
            "discard_created_repository",
        }
    )

    def __init__(self, facade: StorageFacade, location: str) -> None:
        self._facade = facade
        self._location = location

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        op = (
            "history.read"
            if name in self._READ
            else "history.commit"
            if name in self._COMMIT
            else None
        )
        if op is None:
            raise AttributeError(f"history has no operation {name!r}")

        def call(*args: Any, **kwargs: Any) -> Any:
            caller = self._facade._caller()
            self._facade._gate(caller, op, [self._location])
            inner = self._facade._capability(self._location, "history")
            held = self._facade._raw_out_of_commits(self._location)
            if held and name == "commit":
                keys, rest = (args[0], args[1:]) if args else (kwargs.pop("keys"), ())
                kept = [k for k in keys if k not in set(held)]
                if not kept:
                    return inner.head()  # nothing but held raw files was named
                args = (kept, *rest)
            elif held and name in ("snapshot", "restore", "seed"):
                args, kwargs = self._facade._with_held(self._location, held, 1, args, kwargs)
            return getattr(inner, name)(*args, **kwargs)

        return call


class _SyncAccess:
    """``sync`` of one location; each method passes the authorizer first."""

    _FETCH = frozenset({"remote", "fetch", "pull", "rewritten_since"})
    _PUSH = frozenset({"integrate", "push"})

    def __init__(self, facade: StorageFacade, location: str) -> None:
        self._facade = facade
        self._location = location

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        op = "sync.fetch" if name in self._FETCH else "sync.push" if name in self._PUSH else None
        if op is None:
            raise AttributeError(f"sync has no operation {name!r}")

        def call(*args: Any, **kwargs: Any) -> Any:
            caller = self._facade._caller()
            self._facade._gate(caller, op, [self._location])
            inner = self._facade._capability(self._location, "sync")
            held = self._facade._raw_out_of_commits(self._location)
            if held and name == "push":
                args, kwargs = self._facade._with_held(self._location, held, 0, args, kwargs)
            return getattr(inner, name)(*args, **kwargs)

        return call


def _classify(layout: Mapping[str, NamespaceLayout], relative: str) -> tuple[str, str] | None:
    """``(namespace, name)`` that owns the location-relative path *relative*, by text."""
    for namespace, ns_layout in layout.items():
        for mount in ns_layout.all_mounts:
            if not mount.directory:
                inner = relative
            elif relative.startswith(mount.directory + "/"):
                inner = relative[len(mount.directory) + 1 :]
            else:
                continue
            name = mount.strip + inner
            if mount.accepts(name):
                return namespace, name
    return None
