# SPDX-License-Identifier: Apache-2.0
"""The plain-files backend (storage epic athenaeum#3221, athenaeum#3234).

One :class:`FilesBackend` is one *location*: a root directory on disk. A
:class:`NamespaceLayout` map says where each namespace lives under the root and
which names belong to it. :data:`KNOWLEDGE_ROOT_LAYOUT` reproduces, byte for
byte, the paths today's code writes under a knowledge directory. Every file the
current code writes there belongs to exactly one namespace:

===========  =====================================================================
namespace    what it holds (path under the knowledge root)
===========  =====================================================================
pages        ``wiki/**/*.md`` with no ``_``- or ``.``-prefixed segment
queue        ``wiki/_pending_questions[_archive].md``, ``wiki/_pending_merges[_archive].md``,
             ``wiki/_deferred_work.md`` and any other ``wiki/_*.md`` not listed below
ledgers      ``wiki/_*.jsonl`` (append-only records), everything under
             ``wiki/_verdicts/``, ``wiki/_transcript_receipts/`` and
             ``wiki/_witness_anchors/`` (including the ``.ots``/``.tsr`` proof files, which
             are immutable evidence kept beside the anchors they prove), and
             ``_store_reviews/`` and ``_store_decisions/`` at the root
state        engine-written derived files: ``wiki/_*.json``, ``wiki/_index.md``,
             ``wiki/_retired_names.yaml``, ``wiki/_fold_evidence/``, and at the root
             ``registry.json`` and ``compiled-exempt.json``
config       operator-owned policy: ``athenaeum.yaml``, ``authority-manifest.yaml``,
             ``writer-registry.yaml``, ``rules/``, ``templates/``, ``wiki/_schema/``
             (shape rules, entity templates, type guidance), ``wiki/_store/``
             (store declarations and review criteria) and ``wiki/_pii-allowlist.yml``;
             names are root-relative, so these read ``wiki/_schema/...``
quarantine   ``wiki/_quarantine/**`` (names relative to that directory) and the
             rejected-page directories ``wiki/_type_rejected/``,
             ``wiki/_field_constraint_rejected/`` and ``wiki/_store_link_rejected/``
             (names relative to ``wiki``, so they read ``_type_rejected/...``)
raw          ``raw/**``
===========  =====================================================================

Machine-local data (the cache directory, the spend ledger, the erasure key) and
the operator-named preserved-log directory are not in this layout. Names are
matched case-sensitively against lower-case reserved names, and a case variant
of one (``_Schema/x.md``) is refused by every namespace, because on a
case-insensitive filesystem it would overwrite the reserved file.
``wiki/_attribution/`` is a contacts-surface artifact that must never be under
``wiki/``; nothing owns it here. A file under
``wiki/`` that no rule claims (for example ``wiki/_notes.txt``) is not
addressable; nothing in the current code writes one.

A namespace's rule is applied to the *logical* name, with a trailing emulated
append segment (``/<12 digits>``) removed, so emulated appends work wherever the
object they belong to is accepted.

Durability: a write goes to a temp file in the target's directory, is
``fsync``-ed, renamed over the target, and the directory is ``fsync``-ed. A
crash before the rename leaves the old object whole; the leftover temp file is
never listed. Compare-and-swap is serialized with an advisory ``flock`` on the
target's parent directory, so two writers (threads or processes) cannot both
pass the version check; no lock file appears on disk. A writer that bypasses
this backend (a plain ``write_text``) is not serialized.

Version tokens come in two forms, and compare-and-swap accepts both.

*Strong*, from ``stat`` and ``put``: ``mtime_ns:size:inode:<content hash>``. The
hash is in every namespace's version, so an inode reused with the same size and
a coarse mtime cannot make a stale compare-and-swap succeed. ``stat`` reads the
file to compute it.

*Stat*, from ``list``: ``stat:mtime_ns:size:inode:ctime_ns``. ``list`` never
opens a file to build it (athenaeum#3444: reading every listed file made a
listing of a real corpus 30 to 90 times slower than a walk plus ``stat``).
Without the hash, an in-place rewrite that keeps inode, size and mtime would
pass a stale CAS, so the token carries ``ctime_ns`` as well: a process cannot
set ctime, and a write advances it.

That is not enough on its own. Default Linux filesystems stamp times from the
kernel's coarse clock, which ticks every 1 to 4 ms, so two writes inside one
tick get equal mtime and ctime: a same-size ``O_TRUNC`` rewrite, or an inode
reused by a temp-file rename, can then reproduce the whole stat. ``list``
therefore applies git's "racily clean" rule: a file whose mtime or ctime is
within :data:`RACY_WINDOW_NS` of now (or in the future) is read and hashed, and
reported with the strong token. A file older than the window cannot share a
tick with a later write, so its stat token is exact. The window is far larger
than any kernel tick. A file in that window that cannot be read is still listed
(athenaeum#4280), with an *unknown* token (``unknown:`` then the stat fields and a
random part): no two listings give the same one, so a cache reads the file again,
and no write or delete accepts it. Residual risk: a clock that moves backwards by more than
the window, or timestamps coarser than the window (some network and FAT-family
mounts, 1 to 2 s).

CAS-critical callers (leases, fences, anything that must not lose an update)
take their token from ``stat()`` or ``put()``, which are always strong. A
listed token is for "has this changed since I listed" and for CAS where a
rare refusal is acceptable.

Compare-and-swap (``put``/``delete`` with ``expect``) checks under the lock: a
stat token compares the five-field stat and reads nothing; a strong token
compares the stat triple first and refuses without reading on a mismatch, and
hashes only when the triple matches. No cache is consulted. A token that is
neither form is a conflict. A list token is stable while the object is
untouched, apart from one flip from the strong to the stat form when a racy
file ages out of the window (a ``changes`` cursor reports it once); ``chmod`` or
a touch also advances ctime and counts as a change. A list version is not equal to
the ``stat`` version of the same object; it is a token ``put`` and ``delete`` accept.

Permissions: the same as today's. A new file is created ``0600`` with the umask
applied (``NamespaceLayout.mode`` says otherwise per namespace); a rewrite keeps
the existing file's mode; a sensitive location always writes ``0600`` files and
``0700`` directories. Native ``append`` creates files with the same mode.

Paths (athenaeum#3505): every name is resolved beneath an open root descriptor by
:mod:`athenaeum.storage.paths`, one ``O_NOFOLLOW`` component at a time, and the
parent descriptor it returns is the object every later ``open``, ``rename``,
``unlink`` and ``fsync`` uses. A symlinked *directory* component is refused (a
:class:`BackendKeyError`). A symlinked *file* is listed and read only when its
target, judged by ``(st_dev, st_ino)`` of the target's directory, lies inside the
key's own mount and names something that mount accepts for the key's namespace
(athenaeum#3513): a ``raw`` name linked to ``athenaeum.yaml``, or a page linked to a
schema file, is not followed. Any other symlink is left out of the listing and
reported in :attr:`~athenaeum.storage.backend.Page.skipped`, and a key that
reaches outside is refused. ``append`` never writes through a symlinked file, and
``put`` replaces the link itself. ``external_roots`` (athenaeum#3517) names directories a
symlinked directory component may lead into: such a link is then walked and listed,
still judged by identity, and a symlinked file is never followed into one.
``read_only_roots`` (athenaeum#3506) is stricter: each entry is one symlink of this
location, by its root-relative place, and the ``(st_dev, st_ino)`` of the one directory
it is declared to lead to. Only that place is followed, only when the link reaches
exactly that directory, and only by ``read``, ``stat``, ``read_stream`` and ``list``: a
``put``, ``append``, ``delete``, ``move`` or directory call addressed through it is
refused. Nothing below the link is followed further. The declared directory is never
opened by its own path, so swapping it for another directory closes the link.

Layering: tier 0 foundation. Standard library and
:mod:`athenaeum.storage.backend` only.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import random
import re
import stat as stat_mod
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

try:  # pragma: no cover - non-POSIX
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from athenaeum.storage import paths
from athenaeum.storage.backend import (
    ANY,
    BackendKeyError,
    Capabilities,
    ConflictError,
    Key,
    Meta,
    NotFoundError,
    Page,
    PageChanged,
    check_data,
    check_delete_expect,
    check_limit,
    check_max_bytes,
    check_put_expect,
    line_break,
    logical_name,
    page_bases,
    page_changes,
    page_names,
)

__all__ = [
    "DEFAULT_HAND_EDITED",
    "FilesBackend",
    "KNOWLEDGE_ROOT_LAYOUT",
    "Mount",
    "NamespaceLayout",
    "RACY_WINDOW_NS",
    "SURFACE_LAYOUT",
    "wiki_class",
]

_LOG = logging.getLogger(__name__)

#: A leftover temp file, from this backend (``.<name>.<8 chars>.tmp``) or from
#: ``atomic_write_text`` (``<name>.<8 chars>.tmp``).
_TEMP_RE = re.compile(r"^.+\.[a-z0-9_]{8}\.tmp$")
#: ``list`` hashes a file whose mtime or ctime is this close to now (git's "racily
#: clean" rule). Ten times the coarse-clock tick of a default Linux filesystem.
RACY_WINDOW_NS = 20_000_000
_TEMP_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789_"
_CHUNK = 65536
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | _CLOEXEC

#: ``list`` is shadowed by the ``list`` method inside the class body.
_Names = list[str]


def _now_ns() -> int:
    """The wall clock ``list`` measures racy files against (a seam for tests)."""
    return time.time_ns()


def _replace(src: str, dst: str, dir_fd: int) -> None:
    """The publish step of a write: the one call a crash test interrupts.

    Both names are in the directory *dir_fd* (never resolved a second time by path).
    """
    os.replace(src, dst, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _lock_fd(fd: int) -> None:
    """Take the advisory exclusive lock on *fd* (released by :func:`_unlock_fd` or on close)."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _scandir(fd: int, display: str) -> Iterator[os.DirEntry[str]]:
    """The entries of the directory *fd* (*display* is its location-relative name; a test seam)."""
    del display
    with os.scandir(fd) as entries:
        yield from list(entries)


# ---------------------------------------------------------------------------
# Which namespace owns a name under wiki/
# ---------------------------------------------------------------------------

_CONFIG_DIRS = frozenset({"_schema", "_store"})
_CONFIG_FILES = frozenset({"_pii-allowlist.yml", "_pii-allowlist.yaml"})
_LEDGER_DIRS = frozenset({"_verdicts", "_transcript_receipts", "_witness_anchors"})
_UNOWNED_DIRS = frozenset({"_attribution"})
_ROOT_LEDGER_DIRS = frozenset({"_store_reviews", "_store_decisions"})
_ROOT_STATE_FILES = frozenset({"registry.json", "compiled-exempt.json"})
_STATE_DIRS = frozenset({"_fold_evidence"})
_STATE_FILES = frozenset({"_index.md", "_retired_names.yaml"})
_REJECTED_DIRS = frozenset({"_type_rejected", "_field_constraint_rejected", "_store_link_rejected"})
_QUEUE_FILES = frozenset(
    {
        "_pending_questions.md",
        "_pending_questions_archive.md",
        "_pending_merges.md",
        "_pending_merges_archive.md",
        "_deferred_work.md",
    }
)


def wiki_class(name: str) -> str | None:
    """The namespace that owns a ``wiki/``-relative *name*, or ``None``.

    The single classifier behind the ``pages``, ``queue``, ``ledgers``,
    ``state``, ``config`` (``wiki/`` part) and ``quarantine`` (rejected pages)
    rules, so a name has exactly one owner by construction. Explicit names and
    directories come first; the extension decides only for an engine file no
    rule names.
    """
    segments = name.split("/")
    first = segments[0]
    if not first.startswith("_"):
        if any(s.startswith(("_", ".")) for s in segments) or not name.endswith(".md"):
            return None
        return "pages"
    if first != first.casefold() or first in _UNOWNED_DIRS:
        # Every reserved name is lower case. A case variant (``_Schema``,
        # ``_INDEX.md``) names the same file on a case-insensitive filesystem,
        # so no namespace may take it. ``_attribution/`` is a contacts-surface
        # artifact that must never sit under wiki/, and nothing owns it here.
        return None
    if first in _ROOT_LEDGER_DIRS:
        return None  # a knowledge-root directory, never under wiki/
    if first == "_quarantine" or first in _REJECTED_DIRS:
        return "quarantine"
    if first in _CONFIG_DIRS or name in _CONFIG_FILES:
        return "config"
    if first in _LEDGER_DIRS:
        return "ledgers"
    if first in _STATE_DIRS or name in _STATE_FILES:
        return "state"
    if name in _QUEUE_FILES:
        return "queue"
    if name.endswith(".jsonl"):
        return "ledgers"
    if name.endswith(".json"):
        return "state"
    if name.endswith(".md"):
        return "queue"
    if name.endswith((".yml", ".yaml")):
        return "config"
    return None


def _accepts_all(name: str) -> bool:
    return True


def _descend_all(directory: str) -> bool:
    return True


def _logical(rule: Callable[[str], bool]) -> Callable[[str], bool]:
    def accepts(name: str) -> bool:
        return rule(logical_name(name))

    return accepts


def _wiki(owner: str) -> Callable[[str], bool]:
    return _logical(lambda name: wiki_class(name) == owner)


def _quarantine_primary(name: str) -> bool:
    # A case variant of a rejected-page directory is refused here too: it would
    # alias that directory on a case-insensitive filesystem.
    return logical_name(name).split("/", 1)[0].casefold() not in _REJECTED_DIRS


def _descend_non_hidden(directory: str) -> bool:
    return not any(s.startswith(("_", ".")) for s in directory.split("/"))


def _descend_underscored(directory: str) -> bool:
    return directory.split("/", 1)[0].startswith("_")


def _config_root(name: str) -> bool:
    logical = logical_name(name)
    return logical in _ROOT_CONFIG_FILES or (
        "/" in logical and logical.split("/", 1)[0] in _ROOT_CONFIG_DIRS
    )


def _config_wiki(name: str) -> bool:
    logical = logical_name(name)
    return logical.startswith("wiki/") and wiki_class(logical[len("wiki/") :]) == "config"


def _root_named(*names: str) -> Callable[[str], bool]:
    wanted = frozenset(names)
    return _logical(lambda name: name in wanted)


def _root_dirs(*dirs: str) -> Callable[[str], bool]:
    wanted = frozenset(dirs)
    return _logical(lambda name: name.split("/", 1)[0] in wanted and "/" in name)


_ROOT_CONFIG_FILES = frozenset(
    {"athenaeum.yaml", "authority-manifest.yaml", "writer-registry.yaml"}
)
_ROOT_CONFIG_DIRS = frozenset({"rules", "templates"})


@dataclass(frozen=True)
class Mount:
    """One directory a namespace's names live in.

    ``directory`` is relative to the location root. ``accepts(name)`` takes the
    full namespace name; ``strip`` is the leading part of a name that is not
    part of the path under ``directory`` (``wiki/`` for a config name that
    reads ``wiki/_schema/x``). ``descends(dir)`` takes a mount-relative
    directory and only prunes a listing's walk: names are filtered by
    ``accepts`` either way.
    """

    directory: str
    accepts: Callable[[str], bool] = _accepts_all
    descends: Callable[[str], bool] = _descend_all
    strip: str = ""


@dataclass(frozen=True)
class NamespaceLayout:
    """Where one namespace lives and which names belong to it.

    The primary mount is ``directory`` / ``accepts`` / ``descends``; ``mounts``
    adds more directories the namespace spans. ``mode`` is the permission of a
    file this namespace creates (before the umask), ``0o600`` as today.
    """

    directory: str
    accepts: Callable[[str], bool] = _accepts_all
    descends: Callable[[str], bool] = _descend_all
    mode: int = 0o600
    mounts: tuple[Mount, ...] = ()
    #: ``(name, mode)`` pairs: a file with exactly that name gets that mode instead of
    #: ``mode`` (the rest of the namespace keeps ``mode``).
    name_modes: tuple[tuple[str, int], ...] = ()

    def mode_for(self, name: str) -> int:
        """The mode a new file called *name* gets (before the umask)."""
        for listed, mode in self.name_modes:
            if listed == name:
                return mode
        return self.mode

    @property
    def all_mounts(self) -> tuple[Mount, ...]:
        return (Mount(self.directory, self.accepts, self.descends), *self.mounts)


def _rejected_page(name: str) -> bool:
    return logical_name(name).split("/", 1)[0] in _REJECTED_DIRS


def _descend_rejected(directory: str) -> bool:
    return directory.split("/", 1)[0] in _REJECTED_DIRS


#: Today's layout under a knowledge directory (see the module docstring).
KNOWLEDGE_ROOT_LAYOUT: Mapping[str, NamespaceLayout] = {
    "pages": NamespaceLayout("wiki", _wiki("pages"), _descend_non_hidden),
    "queue": NamespaceLayout("wiki", _wiki("queue"), _descend_underscored),
    "ledgers": NamespaceLayout(
        "wiki",
        _wiki("ledgers"),
        _descend_underscored,
        mounts=(
            Mount(
                "",
                _root_dirs(*_ROOT_LEDGER_DIRS),
                lambda d: d.split("/", 1)[0] in _ROOT_LEDGER_DIRS,
            ),
        ),
    ),
    "state": NamespaceLayout(
        "wiki",
        _wiki("state"),
        _descend_underscored,
        mounts=(
            Mount(
                "",
                _root_named(*_ROOT_STATE_FILES),
                lambda d: d in _ROOT_STATE_FILES,
            ),
        ),
    ),
    "config": NamespaceLayout(
        "",
        _config_root,
        lambda d: d.split("/", 1)[0] in _ROOT_CONFIG_DIRS or d in _ROOT_CONFIG_FILES,
        mounts=(Mount("wiki", _config_wiki, _descend_underscored, strip="wiki/"),),
    ),
    "quarantine": NamespaceLayout(
        "wiki/_quarantine",
        _quarantine_primary,
        mounts=(Mount("wiki", _rejected_page, _descend_rejected),),
    ),
    "raw": NamespaceLayout("raw"),
}

#: The layout of a location that is a single surface root.
SURFACE_LAYOUT: Mapping[str, NamespaceLayout] = {"pages": NamespaceLayout("")}

#: Accepted and ignored: every namespace's version carries a content hash now.
DEFAULT_HAND_EDITED: frozenset[str] = frozenset({"pages", "queue", "config"})


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


def _utc(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


class FilesBackend:
    """A :class:`~athenaeum.storage.backend.Backend` over a directory tree."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        layout: Mapping[str, NamespaceLayout] = KNOWLEDGE_ROOT_LAYOUT,
        *,
        sensitive: bool = False,
        hand_edited: Collection[str] = DEFAULT_HAND_EDITED,
        redirects: Mapping[str, str | os.PathLike[str]] | None = None,
        external_roots: Sequence[str | os.PathLike[str]] = (),
        read_only_roots: Sequence[tuple[Any, ...]] | None = None,
    ) -> None:
        self._root = os.fspath(root)
        # Directories a symlinked directory component may lead into (athenaeum#3517):
        # the caller names them, :mod:`paths` judges each link by identity.
        self._external = tuple(os.fspath(p) for p in external_roots)
        # Declared intake links (athenaeum#3506): ``(root-relative place of the symlink,
        # identity of the directory it leads to)``, longest place first. ``None`` means
        # the location has no such notion; an empty list means it has, and none is
        # declared (the refusal then says what would have to be declared).
        # An entry may carry a third item, the absolute directory of a declared root that no
        # symlink leads to (athenaeum#3544): its place is virtual, and the directory is opened
        # by that path and judged by identity all the same.
        self._links: list[tuple[str, tuple[int, int], str | None]] = sorted(
            ((e[0], e[1], e[2] if len(e) > 2 else None) for e in read_only_roots or ()),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        self._declares_intake = read_only_roots is not None
        self._layout = dict(layout)
        # Mount directories that live at an absolute directory outside the
        # location root (the git backend's journal). They are contained by
        # themselves, and have no path relative to the root.
        self._redirects = {d: os.fspath(target) for d, target in (redirects or {}).items()}
        self._sensitive = sensitive
        del hand_edited  # versions hash every namespace's content
        self.capabilities = Capabilities(
            read_many=True, read_stream=True, append=True, move=True, size=True, directories=True
        )

    # -- addressing -------------------------------------------------------

    @property
    def root(self) -> str:
        return self._root

    def layout_for(self, namespace: str) -> NamespaceLayout:
        """The layout of *namespace*; :class:`BackendKeyError` when this location has none."""
        return self._layout_for(namespace)

    def rel_path(self, key: Key) -> PurePosixPath:
        """The path of *key* relative to the location root, as the backend writes it.

        Mount-aware and pure (nothing is read from disk): the first mount of the
        key's namespace that accepts the name decides. :class:`BackendKeyError`
        when no mount accepts it, or when the mount is redirected outside the
        root and so has no path under it.
        """
        for mount in self.layout_for(key.namespace).all_mounts:
            if mount.accepts(key.name):
                if mount.directory in self._redirects:
                    raise BackendKeyError(f"{key} lives outside the location root")
                relative = key.name[len(mount.strip) :]
                return PurePosixPath(mount.directory, relative)
        raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")

    def key_for(self, rel_path: str | PurePosixPath) -> Key | None:
        """The key that owns the root-relative path *rel_path*, or ``None``.

        The inverse of :meth:`rel_path`, using the same per-mount classifier as
        :meth:`list`. A path no namespace owns, an absolute path, one with a
        ``..`` segment, and a path in a redirected mount are ``None``.
        """
        path = PurePosixPath(rel_path)
        if path.is_absolute() or ".." in path.parts or path == PurePosixPath("."):
            return None
        rel = path.as_posix()
        for namespace, layout in self._layout.items():
            for mount in layout.all_mounts:
                if mount.directory in self._redirects:
                    continue
                if not mount.directory:
                    inner = rel
                elif rel.startswith(mount.directory + "/"):
                    inner = rel[len(mount.directory) + 1 :]
                else:
                    continue
                name = mount.strip + inner
                if mount.accepts(name):
                    try:
                        return Key(namespace, name)
                    except BackendKeyError as exc:
                        # A name a mount accepts but a Key cannot hold (a backslash or NUL
                        # in a file name). It is outside the object model, as it is for
                        # ``list``; say so rather than drop it silently from a caller
                        # (``GitHistory.changed``) that would otherwise never learn of it.
                        _LOG.warning("key_for: %r is not addressable: %s", rel, exc)
                        return None
        return None

    def _layout_for(self, namespace: str) -> NamespaceLayout:
        try:
            return self._layout[namespace]
        except KeyError:
            raise BackendKeyError(
                f"unknown namespace {namespace!r}; this location has {sorted(self._layout)}"
            ) from None

    def _mount_place(self, mount: Mount) -> tuple[str, str]:
        """``(base directory path, directory relative to it)`` of *mount*."""
        if mount.directory in self._redirects:
            return self._redirects[mount.directory], ""
        return self._root, mount.directory

    def _place(self, key: Key) -> tuple[NamespaceLayout, Mount, str, str]:
        """``(layout, mount, base path, name relative to the base)``. Pure: nothing is read."""
        layout = self._layout_for(key.namespace)
        for mount in layout.all_mounts:
            if mount.accepts(key.name):
                base, directory = self._mount_place(mount)
                relative = key.name[len(mount.strip) :]
                return layout, mount, base, f"{directory}/{relative}" if directory else relative
        raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")

    # -- descriptors -----------------------------------------------------------------

    def _dir_mode(self) -> int:
        return 0o700 if self._sensitive else 0o777

    def _open_base(self, base: str, create: bool) -> int | None:
        """The descriptor of the location root *base* (the trust anchor, named by the operator).

        ``None`` when it does not exist and *create* is false.
        """
        try:
            return os.open(base, _DIR_FLAGS)
        except FileNotFoundError:
            if not create:
                return None
        missing: list[str] = []
        probe = base
        while probe and not os.path.isdir(probe):
            missing.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        for path in reversed(missing):
            if paths.make_dir(path, self._dir_mode()):
                _fsync_path(os.path.dirname(path))
        return os.open(base, _DIR_FLAGS)

    def _open_roots(self, stack: ExitStack) -> dict[str, int]:
        """Descriptors of the location root and the redirect targets that exist."""
        roots: dict[str, int] = {}
        for base in (self._root, *self._redirects.values()):
            if base in roots:
                continue
            fd = self._open_base(base, False)
            if fd is not None:
                roots[base] = stack.enter_context(_closing(fd))
        return roots

    def _open_external(self, stack: ExitStack) -> list[int]:
        """Descriptors of the declared external roots that exist."""
        out: list[int] = []
        for path in self._external:
            try:
                out.append(stack.enter_context(_closing(os.open(path, _DIR_FLAGS))))
            except (FileNotFoundError, NotADirectoryError):
                continue
        return out

    def _mount_fd(
        self, stack: ExitStack, mount: Mount, base_fd: int | None
    ) -> Callable[[], int | None]:
        """The open directory of *mount*, opened on first use and closed with *stack*.

        ``None`` when it does not exist, or is reached through a symlink. Needed only
        to judge a symlinked file, so most calls never open it.
        """
        cache: list[int | None] = []

        def get() -> int | None:
            if not cache:
                fd: int | None = None
                if base_fd is not None:
                    try:
                        fd = paths.open_dir_beneath(base_fd, self._mount_place(mount)[1])
                    except (OSError, paths.PathRefused):
                        fd = None
                    else:
                        stack.enter_context(_closing(fd))
                cache.append(fd)
            return cache[0]

        return get

    @staticmethod
    def _follow_leaf(
        parent_fd: int, leaf: str, mount: Mount, mount_fd: int | None
    ) -> tuple[int, str, bool]:
        """:func:`paths.follow_leaf`, only to a file of the leaf's own mount and namespace.

        A symlinked file is followed only when its target is inside the mount's own
        directory (identity) and is a name the mount accepts (athenaeum#3513): a ``raw``
        name linked to ``athenaeum.yaml``, or a page linked to a schema file, is refused
        with :class:`paths.PathRefused`. The names leading down to the target are found
        by inode, never read from the link's text.
        """
        dfd, name, owned = paths.follow_leaf(
            parent_fd, leaf, [] if mount_fd is None else [mount_fd]
        )
        if not owned:  # not a symlink
            return dfd, name, owned
        try:
            assert mount_fd is not None  # a followed link was placed inside it
            names = paths.names_beneath(dfd, mount_fd)
            if names is None or not mount.accepts(mount.strip + "/".join([*names, name])):
                raise paths.PathRefused(
                    f"symlink {leaf!r} leads to a file that is not of its own namespace"
                )
        except BaseException:
            os.close(dfd)
            raise
        return dfd, name, owned

    def _refusal(self, key: Key | str, exc: paths.PathRefused) -> str:
        """The message of a key the walk refused."""
        if isinstance(exc, _ReadOnlyRoot):
            return (
                f"{key} is under a read-only intake root: it is read, never written, "
                "moved or deleted through the store"
            )
        if self._declares_intake and isinstance(exc, paths.SymlinkRefused):
            return (
                f"{key} resolves outside the location: {exc}; "
                "the target is not a declared intake root (storage.intake_roots)"
            )
        return f"{key} resolves outside the location"

    def _enter_link(
        self, base: str, base_fd: int, relative: str, *, virtual: bool = False
    ) -> tuple[int, str] | None:
        """``(descriptor of a declared link's directory, the rest of *relative*)``, or ``None``.

        *relative* is entered only when it starts with the exact place of a declared
        link (athenaeum#3506), that place is a symlink reached without following any
        other link, and the link leads to exactly the directory recorded for it
        (:func:`paths.open_link_dir`). The place is root-relative, so a name of another
        namespace (``wiki/...``) never matches a link declared under ``raw/``. The
        caller closes the descriptor. With *virtual* only the declared roots that no symlink
        leads to are tried (athenaeum#3544): their place is not on disk, so the walk cannot
        be asked to refuse it first.
        """
        if base != self._root:
            return None
        for place, want, directory in self._links:
            if relative == place:
                rest = ""
            elif relative.startswith(place + "/"):
                rest = relative[len(place) + 1 :]
            else:
                continue
            if virtual and directory is None:
                continue
            if directory is not None:
                try:
                    return paths.open_declared_dir(directory, want), rest
                except (OSError, paths.PathRefused):
                    continue
            try:
                parent_fd, leaf = paths.resolve_beneath(base_fd, place, stored_name=False)
            except (OSError, paths.PathRefused):
                continue
            try:
                return paths.open_link_dir(parent_fd, leaf, want), rest
            except (OSError, paths.PathRefused):
                continue
            finally:
                os.close(parent_fd)
        return None

    def _resolve(
        self,
        base: str,
        base_fd: int,
        relative: str,
        stack: ExitStack,
        *,
        create: bool,
        stored_name: bool,
        write: bool,
    ) -> tuple[int, str]:
        """:func:`paths.resolve_beneath` for this location: ``(parent descriptor, leaf)``.

        A symlinked directory the walk refuses is entered when it is a declared intake
        link (:meth:`_enter_link`) and the call is a read; below it nothing is followed
        and nothing is created. A *write* that would pass through one raises
        :class:`_ReadOnlyRoot`.
        """
        entered = self._enter_link(base, base_fd, relative, virtual=True) if self._links else None
        try:
            if entered is not None:
                raise paths.SymlinkRefused("a declared root that no symlink leads to")
            return paths.resolve_beneath(
                base_fd,
                relative,
                external_roots=self._open_external(stack),
                create_mode=self._dir_mode() if create else None,
                on_create=_fsync_fd,
                stored_name=stored_name,
            )
        except paths.SymlinkRefused:
            if entered is None:
                entered = self._enter_link(base, base_fd, relative)
            if entered is None:
                raise
            link_fd, rest = entered
            try:
                if not rest:
                    raise  # the link itself is not an object
                if write:
                    raise _ReadOnlyRoot("under a read-only intake root") from None
                return paths.resolve_beneath(link_fd, rest, stored_name=stored_name)
            finally:
                os.close(link_fd)

    def _open_dir(
        self, base: str, base_fd: int, relative: str, external: Sequence[int]
    ) -> int:
        """:func:`paths.open_dir_beneath` for a listing, entering a declared intake link."""
        entered = self._enter_link(base, base_fd, relative, virtual=True) if self._links else None
        try:
            if entered is not None:
                raise paths.SymlinkRefused("a declared root that no symlink leads to")
            return paths.open_dir_beneath(base_fd, relative, external_roots=external)
        except paths.SymlinkRefused:
            if entered is None:
                entered = self._enter_link(base, base_fd, relative)
            if entered is None:
                raise
            link_fd, rest = entered
            try:
                return paths.open_dir_beneath(link_fd, rest)
            finally:
                os.close(link_fd)

    @contextmanager
    def _target(
        self,
        key: Key,
        *,
        create: bool = False,
        stored_name: bool = False,
        write: bool = False,
    ) -> Iterator[_Target]:
        """Resolve *key* to ``(parent directory descriptor, leaf)`` through the primitive.

        With *create* the missing directories are made. ``parent_fd`` is ``None`` when a
        directory on the way is absent (and *create* is false), or a file stands where a
        directory is needed (a read of such a key finds nothing, as before).

        The leaf is the key's own spelling: every spelling of an entry opens the same
        object, so a read, stat, append or delete needs nothing more. *stored_name* asks
        for the spelling the directory stores, which only a write that renames onto the
        leaf needs (so replacing ``Ada.md`` through ``ada.md`` keeps the name ``Ada.md``).

        A *write* (put, append, delete, move) does not pass through a read-only root.
        """
        layout, mount, base, relative = self._place(key)
        with ExitStack() as stack:
            base_fd = self._open_base(base, create)
            if base_fd is None:
                yield _Target(key, layout, None, relative.rpartition("/")[2], mount, lambda: None)
                return
            stack.enter_context(_closing(base_fd))
            mount_fd = self._mount_fd(stack, mount, base_fd)
            try:
                parent_fd, leaf = self._resolve(
                    base,
                    base_fd,
                    relative,
                    stack,
                    create=create,
                    stored_name=stored_name,
                    write=write,
                )
            except (FileNotFoundError, NotADirectoryError):
                if create:
                    raise
                yield _Target(key, layout, None, relative.rpartition("/")[2], mount, mount_fd)
                return
            except paths.PathRefused as exc:
                raise BackendKeyError(self._refusal(key, exc)) from exc
            stack.enter_context(_closing(parent_fd))
            yield _Target(key, layout, parent_fd, leaf, mount, mount_fd)

    @contextmanager
    def _followed(self, t: _Target) -> Iterator[tuple[int, str]]:
        """``(directory descriptor, name)`` of the entry *t* denotes, a symlinked leaf followed.

        A link is followed only to a file of the key's own mount and namespace
        (identity, not strings: :meth:`_follow_leaf`); any other link is a
        :class:`BackendKeyError`. A missing directory is a :class:`FileNotFoundError`.
        """
        if t.parent_fd is None:
            raise FileNotFoundError(t.leaf)
        try:
            dfd, name, owned = self._follow_leaf(t.parent_fd, t.leaf, t.mount, t.mount_fd())
        except paths.PathRefused as exc:
            raise BackendKeyError(f"{t.key} resolves outside the location: {exc}") from exc
        try:
            yield dfd, name
        finally:
            if owned:
                os.close(dfd)

    @contextmanager
    def _vetted(self, t: _Target) -> Iterator[tuple[int, str]]:
        """:meth:`_followed` for a write: a link whose target directory is missing is refused.

        Where such a link leads cannot be judged by identity (there is no directory to
        open), so it is neither followed nor silently replaced: :class:`BackendKeyError`.
        A dangling link into a directory that exists is judged like any other link.
        """
        with ExitStack() as stack:
            try:
                entered = stack.enter_context(self._followed(t))
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise BackendKeyError(
                    f"{t.key} is a symlink into a directory that does not exist"
                ) from exc
            yield entered

    # -- version ------------------------------------------------------------------------

    @staticmethod
    def _version(st: os.stat_result, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()[:32]
        return f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}:{digest}"

    def _read_state(
        self, t: _Target, *, limit: int | None = None
    ) -> tuple[os.stat_result, bytes] | None:
        """``(stat, bytes)`` of a regular file, ``None`` when there is none.

        With *limit*, at most that many bytes are read (athenaeum#3486): a file that
        grew after a size check is not read in full.
        """
        try:
            with self._followed(t) as (dfd, name):
                fd = self._open_regular(name, dfd)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BackendKeyError(f"{t.key} resolves outside the location") from exc
            raise
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as fh:
            return os.fstat(fh.fileno()), (fh.read() if limit is None else fh.read(limit))

    @staticmethod
    def _open_regular(name: str, dir_fd: int) -> int | None:
        """A read descriptor on the regular file *name* in *dir_fd*, never through a link.

        ``None`` when the name is something else: a key that names a directory is a
        record that does not exist, not an ``IsADirectoryError``. The descriptor is
        closed before returning ``None``.
        """
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        try:
            regular = stat_mod.S_ISREG(os.fstat(fd).st_mode)
        except BaseException:
            os.close(fd)
            raise
        if not regular:
            os.close(fd)
            return None
        return fd

    @staticmethod
    def _stat_version(st: os.stat_result) -> str:
        """The token ``list`` reports: stat fields only, no file is read."""
        return f"stat:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}:{st.st_ctime_ns}"

    def _listed_version(self, t: _Target, st: os.stat_result, now: int) -> str | None:
        """The token ``list`` reports: stat-only, or strong for a racily clean file.

        ``None`` when the file vanished while being read. A racily clean file that
        cannot be read gets an unknown token (athenaeum#4280): one file never fails
        the listing of the others, and ``read`` of it still raises.
        """
        newest = max(st.st_mtime_ns, st.st_ctime_ns)
        if now - newest >= RACY_WINDOW_NS:
            return self._stat_version(st)
        try:
            state = self._read_state(t)
        except OSError as exc:  # containment refusals are BackendKeyError, not this
            _LOG.debug("list: a file could not be read (%s)", type(exc).__name__)
            return f"unknown:{self._stat_version(st)}:{os.urandom(8).hex()}"
        return None if state is None else self._version(*state)

    def _stat_regular(self, t: _Target) -> os.stat_result | None:
        """``stat`` of a regular file (a symlinked leaf followed, like ``open``), else ``None``.

        One ``lstat`` settles the usual case, a name that is not a link. Only a link is
        chased (and judged by where it leads), so a listing costs one ``stat`` per file.
        """
        if t.parent_fd is None:
            return None
        try:
            st = os.stat(t.leaf, dir_fd=t.parent_fd, follow_symlinks=False)
            if stat_mod.S_ISLNK(st.st_mode):
                with self._followed(t) as (dfd, name):
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return st if stat_mod.S_ISREG(st.st_mode) else None

    def _current_version(self, t: _Target) -> str | None:
        state = self._read_state(t)
        return None if state is None else self._version(*state)

    def _describe(self, t: _Target) -> str | None:
        """The current stat token, for an error message (reads no file)."""
        st = self._stat_regular(t)
        return None if st is None else self._stat_version(st)

    def _exists(self, t: _Target) -> bool:
        return self._stat_regular(t) is not None

    def _matches(self, t: _Target, expect: str) -> bool:
        """Whether the object at *t* is the one *expect* names (either token form).

        A stat token is checked from ``stat`` alone. A strong token compares the
        stat triple first and reads the file only when the triple matches, so a
        stale token is refused without opening the file.
        """
        fields = expect.split(":")
        try:
            if fields[0] == "stat":
                if len(fields) != 5:
                    return False
                want = tuple(int(f) for f in fields[1:])
                st = self._stat_regular(t)
                return st is not None and want == (
                    st.st_mtime_ns,
                    st.st_size,
                    st.st_ino,
                    st.st_ctime_ns,
                )
            if len(fields) != 4:
                return False
            triple = tuple(int(f) for f in fields[:3])
        except ValueError:
            return False
        st = self._stat_regular(t)
        if st is None or triple != (st.st_mtime_ns, st.st_size, st.st_ino):
            return False
        state = self._read_state(t)
        return state is not None and self._version(*state) == expect

    def version_matches(self, key: Key, expect: str) -> bool:
        """Whether the object at *key* is the one *expect* names, in either token form.

        The same equivalence ``put`` and ``delete`` apply under their lock, without
        writing: a ``list`` (stat) token and a ``stat`` (strong) token for the same
        unchanged object both match. A transaction's pre-check uses it so it keeps
        the promise :class:`Meta` makes (athenaeum#3666).
        """
        with self._target(key) as t:
            return t.parent_fd is not None and self._matches(t, expect)

    # -- pages a run is working on (athenaeum#4593) ------------------------------------------

    @staticmethod
    def _page_place(t: _Target) -> tuple[int, int, str] | None:
        """Where the page *t* is, for :data:`page_bases`; ``None`` when no run is watching, and
        for a file that is no page."""
        if t.parent_fd is None or not page_bases.active():
            return None
        if not t.leaf.endswith(".md") or t.leaf[0] in "._":
            return None
        return (*paths.identity(t.parent_fd), t.leaf)

    def _watched(self, t: _Target) -> _Watched | None:
        """The page *t* as it is now, when the run that watches has read it before."""
        place = self._page_place(t)
        if place is None or (mark := page_bases.known(place)) is None:
            return None
        return _Watched(place, mark, self._read_state(t))

    @staticmethod
    def note_removal(parent_fd: int, leaf: str) -> None:
        """This process is about to remove the page *leaf* of the open folder *parent_fd*."""
        if not page_bases.active():
            return
        place = (*paths.identity(parent_fd), leaf)
        if page_bases.known(place) is None:
            return
        try:
            fd = os.open(leaf, _READ_FLAGS, dir_fd=parent_fd)
        except OSError:
            return
        with os.fdopen(fd, "rb") as fh:
            page_bases.wrote(place, fh.read(), None)

    def _refuse_if_changed(self, t: _Target, watched: _Watched) -> None:
        if page_bases.same(watched.mark, watched.data):
            return
        name = "a page in a private location" if self._sensitive else t.leaf
        what = "was removed or renamed" if watched.state is None else "changed"
        raise PageChanged(f"{name} {what} since this run read it, and is left as it is")

    def _refuse_if_changed_since(self, t: _Target, watched: _Watched) -> None:
        """The same again right before the replace: writing and syncing the new text takes
        time. The bytes are read again only when the file is not the one that was compared."""
        now, then = self._stat_regular(t), watched.state
        if now is not None and then is not None and _same_file(now, then[0]):
            return
        if now is None and then is None:
            return
        self._refuse_if_changed(t, _Watched(watched.place, watched.mark, self._read_state(t)))

    # -- locking --------------------------------------------------------------------------

    @contextmanager
    def _locked(self, parent_fd: int) -> Iterator[None]:
        _lock_fd(parent_fd)
        try:
            yield
        finally:
            _unlock_fd(parent_fd)

    @contextmanager
    def _locked_pair(self, first: int, second: int) -> Iterator[None]:
        by_identity = {paths.identity(fd): fd for fd in (first, second)}
        locked: list[int] = []
        try:
            for key in sorted(by_identity):
                _lock_fd(by_identity[key])
                locked.append(by_identity[key])
            yield
        finally:
            for fd in locked:
                _unlock_fd(fd)

    # -- required ---------------------------------------------------------------------------

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes:
        limit = check_max_bytes(max_bytes)
        with self._target(key) as t:
            state = self._read_state(t, limit=limit)
            if limit is None and (place := self._page_place(t)) is not None:
                page_bases.saw(place, None if state is None else state[1])
        if state is None:
            raise NotFoundError(f"{key} does not exist")
        return state[1]

    def size(self, key: Key) -> int | None:
        """The size of a regular file from ``stat`` alone: the content is not read."""
        with self._target(key) as t:
            st = self._stat_regular(t)
        return None if st is None else st.st_size

    def stat(self, key: Key) -> Meta | None:
        """Metadata of *key*, or ``None``; ``Meta.key`` names the object as its directory stores it.

        On a case- or normalisation-folding volume every spelling of a file opens the
        same object, so the key reported back carries the leaf spelling the directory
        stores (the spelling ``list`` reports), not the caller's. A lease table or a
        journal that keys by the reported key then holds one record per file. The
        directory components keep the caller's spelling: the leaf is the only part
        the callers that key by name (a lease, a record) vary.
        """
        with self._target(key, stored_name=True) as t:
            state = self._read_state(t)
        if state is None:
            return None
        st, data = state
        head, sep, _ = key.name.rpartition("/")
        return Meta(
            key=Key(key.namespace, f"{head}{sep}{t.leaf}"),
            version=self._version(st, data),
            size=st.st_size,
            modified=_utc(st.st_mtime),
        )

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        check_limit(limit)
        layout = self._layout_for(namespace)
        skipped: _Names = []
        found: dict[str, tuple[str, str, str, Mount]] = {}
        with ExitStack() as stack:
            roots = self._open_roots(stack)
            external = self._open_external(stack)
            for mount in layout.all_mounts:
                for name, where in self._walk(mount, prefix, skipped, roots, external):
                    found.setdefault(name, (*where, mount))
            page, nxt = page_names(list(found), prefix, after, limit)
            now = _now_ns()
            versions = self._list_versions(
                namespace, layout, page, found, roots, now, external
            )
        items = [versions[name] for name in page if name in versions]
        return Page(
            items=tuple(items),
            next=nxt,
            skipped=tuple(s for s in sorted(skipped) if s.startswith(prefix)),
        )

    def _list_versions(
        self,
        namespace: str,
        layout: NamespaceLayout,
        page: Sequence[str],
        found: Mapping[str, tuple[str, str, str, Mount]],
        roots: Mapping[str, int],
        now: int,
        external: Sequence[int] = (),
    ) -> dict[str, Meta]:
        """``Meta`` of each listed name, one directory descriptor open at a time."""
        by_dir: dict[tuple[str, str], list[str]] = {}
        for name in page:
            base, rel_dir, _leaf, _mount = found[name]
            by_dir.setdefault((base, rel_dir), []).append(name)
        out: dict[str, Meta] = {}
        for (base, rel_dir), names in by_dir.items():
            try:
                dfd = self._open_dir(base, roots[base], rel_dir, external)
            except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                continue
            stack = ExitStack()
            openers: dict[int, Callable[[], int | None]] = {}
            try:
                for name in names:
                    key = Key(namespace, name)
                    mount = found[name][3]
                    mount_fd = openers.setdefault(
                        id(mount), self._mount_fd(stack, mount, roots[base])
                    )
                    t = _Target(key, layout, dfd, found[name][2], mount, mount_fd)
                    st = self._stat_regular(t)  # the walk already placed it
                    if st is None:  # removed since the walk
                        continue
                    version = self._listed_version(t, st, now)
                    if version is None:
                        continue
                    out[name] = Meta(
                        key=key, version=version, size=st.st_size, modified=_utc(st.st_mtime)
                    )
            finally:
                stack.close()
                os.close(dfd)
        return out

    def _walk(
        self,
        mount: Mount,
        prefix: str,
        skipped: _Names,
        roots: Mapping[str, int],
        external: Sequence[int] = (),
    ) -> Iterator[tuple[str, tuple[str, str, str]]]:
        """``(name, (base, directory relative to base, leaf))`` of each accepted file.

        With *external* roots a symlinked directory is entered when the primitive allows
        it (it leads into one of them), each such directory once.
        """
        strip = mount.strip
        if prefix.startswith(strip):
            relative_prefix = prefix[len(strip) :]
        elif strip.startswith(prefix):
            relative_prefix = ""
        else:
            return
        base, mount_dir = self._mount_place(mount)
        base_fd = roots.get(base)
        if base_fd is None:
            return
        stack = [relative_prefix.rpartition("/")[0]]
        linked: set[str] = set()
        entered: set[tuple[int, int]] = set()
        while stack:
            rel_dir = stack.pop()
            full = "/".join(p for p in (mount_dir, rel_dir) if p)
            try:
                dfd = self._open_dir(base, base_fd, full, external)
            except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                continue
            try:
                if rel_dir in linked:
                    if paths.identity(dfd) in entered:
                        continue  # a link back into a directory already listed
                    entered.add(paths.identity(dfd))
                try:
                    entries = list(_scandir(dfd, full or "."))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                for entry in entries:
                    relative = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    name = strip + relative
                    if entry.name == ".git" or _TEMP_RE.match(entry.name):
                        continue
                    if entry.is_symlink():
                        if (external or self._links) and entry.is_dir():
                            try:
                                child = f"{full}/{entry.name}" if full else entry.name
                                os.close(self._open_dir(base, base_fd, child, external))
                            except (paths.PathRefused, OSError):
                                skipped.append(name)  # it leads nowhere that was declared
                                continue
                            if mount.descends(relative):
                                linked.add(relative)
                                stack.append(relative)
                            continue
                        if not mount.accepts(name):
                            continue
                        if self._link_is_inside_file(dfd, entry.name, mount, base_fd):
                            yield name, (base, full, entry.name)
                        else:
                            skipped.append(name)
                    elif entry.is_dir(follow_symlinks=False):
                        if mount.descends(relative):
                            stack.append(relative)
                    elif entry.is_file(follow_symlinks=False) and mount.accepts(name):
                        yield name, (base, full, entry.name)
            finally:
                os.close(dfd)

    def _link_is_inside_file(self, dfd: int, leaf: str, mount: Mount, base_fd: int) -> bool:
        """A symlink listed only when it leads to a regular file of its own namespace."""
        with ExitStack() as stack:
            try:
                tfd, name, owned = self._follow_leaf(
                    dfd, leaf, mount, self._mount_fd(stack, mount, base_fd)()
                )
            except (paths.PathRefused, OSError):
                return False
        try:
            return stat_mod.S_ISREG(os.stat(name, dir_fd=tfd, follow_symlinks=False).st_mode)
        except OSError:
            return False
        finally:
            if owned:
                os.close(tfd)

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        """Replace the file. ``append`` does not take the lock this holds, so the two
        are not safe against each other: callers that mix them hold the run lock."""
        check_put_expect(expect)
        payload = check_data(data)
        with self._target(key, create=True, stored_name=True, write=True) as t:
            assert t.parent_fd is not None
            parent = t.parent_fd
            with self._vetted(t):  # a symlinked leaf must lead inside; it is then replaced
                pass
            with self._locked(parent):
                if expect is None and self._exists(t):
                    raise ConflictError(f"put({key}, expect=None) refused: object already exists")
                if isinstance(expect, str) and not self._matches(t, expect):
                    raise ConflictError(
                        f"put({key}, expect={expect!r}) refused: current is {self._describe(t)!r}"
                    )
                watched = self._watched(t)
                unversioned = expect is ANY
                if watched is not None and unversioned:
                    self._refuse_if_changed(t, watched)
                page_changes.note(t.leaf)
                existing_mode = self._existing_mode(t)
                tmp = self._temp_name(t.leaf)
                fd = paths.open_at(
                    tmp,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                    0o600 if self._sensitive else t.layout.mode_for(t.key.name),
                    parent,
                )
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(payload)
                        fh.flush()
                        os.fsync(fh.fileno())
                        if self._sensitive:
                            os.fchmod(fh.fileno(), 0o600)
                        elif existing_mode is not None:
                            os.fchmod(fh.fileno(), existing_mode)
                        st = os.fstat(fh.fileno())
                    version = self._version(st, payload)
                    if watched is not None and unversioned:
                        self._refuse_if_changed_since(t, watched)
                    _replace(tmp, t.leaf, parent)
                except BaseException:
                    try:
                        os.unlink(tmp, dir_fd=parent)
                    except FileNotFoundError:
                        pass
                    raise
                if watched is not None:
                    page_bases.wrote(watched.place, watched.data, payload)
                _fsync_fd(parent)
                return version

    @staticmethod
    def _temp_name(basename: str) -> str:
        suffix = "".join(random.choices(_TEMP_CHARS, k=8))
        return f".{basename}.{suffix}.tmp"

    def _existing_mode(self, t: _Target) -> int | None:
        try:
            with self._followed(t) as (dfd, name):
                return stat_mod.S_IMODE(os.stat(name, dir_fd=dfd).st_mode)
        except FileNotFoundError:
            return None

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        check_delete_expect(expect)
        with self._target(key, write=True) as t:
            if t.parent_fd is None:
                if isinstance(expect, str):
                    raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
                return False
            with self._locked(t.parent_fd):
                if not self._exists(t):
                    if isinstance(expect, str):
                        raise ConflictError(
                            f"delete({key}, expect={expect!r}) refused: no such object"
                        )
                    return False
                if isinstance(expect, str) and not self._matches(t, expect):
                    raise ConflictError(
                        f"delete({key}, expect={expect!r}) refused: "
                        f"current is {self._describe(t)!r}"
                    )
                page_changes.note(t.leaf)
                self.note_removal(t.parent_fd, t.leaf)
                os.unlink(t.leaf, dir_fd=t.parent_fd)
                _fsync_fd(t.parent_fd)
                return True

    # -- optional: empty directories ---------------------------------------------------------

    #: Children tried to ask a mount whether a directory belongs to it: a directory is
    #: addressable when a file of any usual kind inside it would be accepted.
    _PROBES = tuple("probe" + ext for ext in ("", ".md", ".json", ".jsonl", ".yaml"))

    def _dir_of_key(self, key: Key) -> tuple[str, str]:
        """``(base path, directory relative to it)`` of the directory *key* names.

        A directory belongs to the namespace that would own a file inside it, decided by
        the same ``accepts`` rule as for files (so ownership, the ``strip`` prefix and the
        refusal of case variants are the files' own). The name itself being an accepted
        name also counts (a directory named like a page). Never decided by ``descends``,
        which only prunes a listing walk.
        """
        layout = self._layout_for(key.namespace)
        for mount in layout.all_mounts:
            if not key.name.startswith(mount.strip):
                continue
            if mount.accepts(key.name) or any(
                mount.accepts(f"{key.name}/{probe}") for probe in self._PROBES
            ):
                relative = key.name[len(mount.strip) :]
                if not relative:
                    continue
                base, directory = self._mount_place(mount)
                self._refuse_a_file_path(key, mount, relative)
                return base, f"{directory}/{relative}" if directory else relative
        raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")

    #: File names the engine reserves under ``wiki/`` and at the root: never a directory.
    _RESERVED_FILES = _STATE_FILES | _QUEUE_FILES | _CONFIG_FILES | _ROOT_STATE_FILES | (
        _ROOT_CONFIG_FILES
    )

    def _refuse_a_file_path(self, key: Key, mount: Mount, relative: str) -> None:
        """Refuse a directory at a path some namespace classifies as a file.

        The probes only ask the extension rule, which does not know a reserved FILE name
        (``_index.md``) from a directory, so a directory could be made where init later
        writes that file. Refused when the name is a reserved file name under ``wiki/`` or
        the root, or when any other namespace's mount accepts the name as a file at this
        very path, decided by the path (:meth:`key_for`, the classifier files use, prefixes
        included) and not by the requested name.
        """
        if mount.directory in ("wiki", "") and relative in self._RESERVED_FILES:
            raise BackendKeyError(f"{key} is a reserved file name, not a directory")
        if mount.directory in self._redirects:
            return  # a redirected mount: not a path under the root
        owner = self.key_for(PurePosixPath(mount.directory, relative))
        if owner is not None and owner.namespace != key.namespace:
            raise BackendKeyError(
                f"{key} would be a directory where namespace {owner.namespace!r} keeps a file"
            )

    def _dir_place(self, target: Key | str, *, removing: bool) -> tuple[str, str]:
        """``(base path, directory relative to it)`` of the directory *target* names: a key,
        or a namespace (``str``) for its own directory. Pure: nothing is read from disk.

        A namespace's own directory is the primary mount's (``wiki`` for pages, raw
        ``raw``, ...); the relative part is empty when that is the location root itself
        (the ``config`` namespace's mount). The root is not addressable this way when
        *removing*, and a redirected mount (the journal) never is:
        :class:`BackendKeyError`.
        """
        if isinstance(target, Key):
            return self._dir_of_key(target)
        mount = self._layout_for(target).all_mounts[0]
        if mount.directory in self._redirects:
            raise BackendKeyError(f"namespace {target!r} lives outside the location root")
        if removing and not mount.directory:
            raise BackendKeyError(f"namespace {target!r} is the location root; it is not removed")
        return self._root, mount.directory

    @contextmanager
    def _dir_target(
        self, target: Key | str, base: str, relative: str, *, create: bool
    ) -> Iterator[tuple[int | None, str, int | None]]:
        """``(parent descriptor, leaf, base descriptor)`` of the directory at *relative*
        under *base*, through the primitive: the parent directories are walked without
        following a link, so containment is the walk's and no path is checked as text.

        With *create* the missing parents are made. The parent is ``None`` when a
        directory on the way is absent or is a file (and *create* is false).
        """
        leaf = relative.rpartition("/")[2]
        with ExitStack() as stack:
            base_fd = self._open_base(base, create)
            if base_fd is None:
                yield None, leaf, None
                return
            stack.enter_context(_closing(base_fd))
            try:
                parent_fd, leaf = self._resolve(
                    base, base_fd, relative, stack, create=create, stored_name=False, write=True
                )
            except (FileNotFoundError, NotADirectoryError):
                if create:
                    raise
                yield None, leaf, base_fd
                return
            except paths.PathRefused as exc:
                raise BackendKeyError(self._refusal(target, exc)) from exc
            stack.enter_context(_closing(parent_fd))
            yield parent_fd, leaf, base_fd

    def _refuse_dir_link(self, what: str, parent_fd: int, leaf: str, base_fd: int) -> None:
        """A symlink where a directory is addressed: never followed. One that leads out of
        the location is a :class:`BackendKeyError`, one that stays inside a
        :class:`ConflictError` (judged by the identity of the directory it points into)."""
        try:
            dfd, _name, owned = paths.follow_leaf(parent_fd, leaf, [base_fd])
        except (paths.PathRefused, OSError) as exc:
            raise BackendKeyError(f"{what} resolves outside the location") from exc
        if owned:
            os.close(dfd)
        raise ConflictError(f"{what} refused: it is a symlink")

    def ensure_dir(self, key: Key | str) -> bool:
        """Make the directory *key* names (and its parents); ``True`` when it was created.

        The key addresses a directory the way it would address an object at the same
        path; a namespace name (``str``) addresses that namespace's own directory
        (``raw/``, ``wiki/``), which a key cannot name. A path that is a file, or that
        has a file in the way, or that is a symlink, is a :class:`ConflictError`.
        """
        base, relative = self._dir_place(key, removing=False)
        what = f"ensure_dir({key})"
        try:
            if not relative:  # the location root itself: the operator's anchor
                if os.path.islink(base):
                    raise ConflictError(f"{what} refused: it is a symlink")
                existing = self._open_base(base, False)
                if existing is not None:
                    os.close(existing)
                    return False
                made = self._open_base(base, True)
                assert made is not None
                os.close(made)
                return True
            with self._dir_target(key, base, relative, create=True) as (parent_fd, leaf, base_fd):
                assert parent_fd is not None and base_fd is not None
                try:
                    st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    created = paths.make_dir(leaf, self._dir_mode(), parent_fd)
                    if created:
                        _fsync_fd(parent_fd)
                    return created
                if stat_mod.S_ISLNK(st.st_mode):
                    self._refuse_dir_link(what, parent_fd, leaf, base_fd)
                if stat_mod.S_ISDIR(st.st_mode):
                    return False
                raise ConflictError(f"{what} refused: a file is in the way")
        except (FileExistsError, NotADirectoryError) as exc:
            raise ConflictError(f"{what} refused: a file is in the way") from exc

    def remove_empty_dir(self, key: Key | str) -> bool:
        """Remove the directory *key* names (a namespace name: its own directory) only
        when it holds nothing.

        ``False`` when there is no such directory. A directory with anything in it
        (a file, a subdirectory), or a symlink, is a :class:`ConflictError` and is left
        alone, as is a path that is a file.
        """
        base, relative = self._dir_place(key, removing=True)
        what = f"remove_empty_dir({key})"
        with self._dir_target(key, base, relative, create=False) as (parent_fd, leaf, base_fd):
            if parent_fd is None or base_fd is None:
                return False
            try:
                st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if stat_mod.S_ISLNK(st.st_mode):
                self._refuse_dir_link(what, parent_fd, leaf, base_fd)
            if not stat_mod.S_ISDIR(st.st_mode):
                raise ConflictError(f"{what} refused: it is not a directory")
            try:
                os.rmdir(leaf, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    raise ConflictError(f"{what} refused: not empty") from exc
                if exc.errno == errno.ENOTDIR:
                    raise ConflictError(f"{what} refused: not a directory") from exc
                raise
            _fsync_fd(parent_fd)
            return True

    # -- optional: native fast paths ---------------------------------------------------------

    def read_many(self, keys: Sequence[Key]) -> dict[Key, bytes]:
        out: dict[Key, bytes] = {}
        for key in keys:
            try:
                out[key] = self.read(key)
            except NotFoundError:
                continue
        return out

    def read_stream(self, key: Key, chunk_size: int = _CHUNK) -> Iterator[bytes]:
        try:
            with self._target(key) as t, self._followed(t) as (dfd, name):
                fd = self._open_regular(name, dfd)
        except (FileNotFoundError, NotADirectoryError):
            raise NotFoundError(f"{key} does not exist") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BackendKeyError(f"{key} resolves outside the location") from exc
            raise
        if fd is None:
            raise NotFoundError(f"{key} does not exist")
        fh = os.fdopen(fd, "rb")

        def chunks() -> Iterator[bytes]:
            with fh:
                while True:
                    chunk = fh.read(chunk_size)
                    if not chunk:
                        return
                    yield chunk

        return chunks()

    #: :meth:`append` honours ``whole_lines`` (athenaeum#4219).
    appends_whole_lines = True

    def append(self, key: Key, data: bytes, *, whole_lines: bool = False) -> None:
        """Add to the file in place. Not safe against a ``put`` that replaces it:
        callers that mix the two hold the run lock."""
        payload = check_data(data)
        with self._target(key, create=True, write=True) as t:
            assert t.parent_fd is not None
            with self._vetted(t):  # a link that leads out or nowhere is named as such
                pass
            # Never through a symlinked file (athenaeum#3513), wherever it leads: the
            # bytes land in the key's own entry or nowhere.
            dfd, name = t.parent_fd, t.leaf
            refusal = f"{key} is a symlink: append never writes through one"
            page_changes.note(name)
            watched = self._watched(t)
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                existed = True
            except FileNotFoundError:
                existed = False
            else:
                if stat_mod.S_ISLNK(st.st_mode):
                    raise BackendKeyError(refusal)
            try:
                fd = paths.open_at(
                    name,
                    os.O_APPEND
                    | os.O_CREAT
                    | (os.O_RDWR if whole_lines else os.O_WRONLY)  # to read the last byte
                    | os.O_NOFOLLOW
                    | _CLOEXEC,
                    0o600 if self._sensitive else t.layout.mode_for(t.key.name),
                    dfd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:  # became a symlink after the look
                    raise BackendKeyError(refusal) from exc
                raise
            try:
                # every append takes its turn, so a ``whole_lines`` one never reads
                # another's half-written line as a cut-off one (athenaeum#4219)
                with paths.append_turn(fd):
                    if whole_lines and (size := os.fstat(fd).st_size):
                        payload = line_break(os.pread(fd, 1, size - 1), payload) + payload
                    view = memoryview(payload)
                    while view:
                        view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            if watched is not None:
                page_bases.wrote(watched.place, watched.data, (watched.data or b"") + payload)
            if not existed:
                _fsync_fd(dfd)

    def move(self, src: Key, dst: Key) -> None:
        with self._target(src, write=True) as s:
            if self._stat_regular(s) is None:
                raise NotFoundError(f"move source {src} does not exist")
            with self._target(dst, create=True, write=True) as d:
                assert s.parent_fd is not None and d.parent_fd is not None
                with self._locked_pair(s.parent_fd, d.parent_fd):
                    if self._exists(d):
                        raise ConflictError(f"move destination {dst} already exists")
                    if self._stat_regular(s) is None:
                        raise NotFoundError(f"move source {src} does not exist")
                    page_changes.note(s.leaf)
                    page_changes.note(d.leaf)
                    left, taken = self._watched(s), self._watched(d)
                    moved = self._read_state(s) if taken is not None else None
                    os.rename(s.leaf, d.leaf, src_dir_fd=s.parent_fd, dst_dir_fd=d.parent_fd)
                    if left is not None:
                        page_bases.wrote(left.place, left.data, None)
                    if taken is not None and moved is not None:
                        page_bases.wrote(taken.place, taken.data, moved[1])
                    _fsync_fd(d.parent_fd)
                    if paths.identity(s.parent_fd) != paths.identity(d.parent_fd):
                        _fsync_fd(s.parent_fd)


class _ReadOnlyRoot(paths.PathRefused):
    """A write, or a directory call, addressed through a declared read-only intake link."""


def _same_file(one: os.stat_result, other: os.stat_result) -> bool:
    """Whether nothing was written between the two: the modified time alone can be set back."""
    fields = ("st_mtime_ns", "st_ctime_ns", "st_size", "st_ino")
    return all(getattr(one, name) == getattr(other, name) for name in fields)


@dataclass(frozen=True)
class _Watched:
    """A page a run has read: where it is, the mark of what it held, and what is there now."""

    place: tuple[int, int, str]
    mark: bytes
    state: tuple[os.stat_result, bytes] | None

    @property
    def data(self) -> bytes | None:
        return None if self.state is None else self.state[1]


@dataclass
class _Target:
    """One key resolved through :mod:`athenaeum.storage.paths`.

    ``parent_fd`` is the open parent directory (``None`` when a directory on the way
    is absent), ``leaf`` the on-disk name. ``mount`` is the mount the key lives in and
    ``mount_fd()`` opens its directory: both are needed only to judge a symlinked leaf
    (:meth:`FilesBackend._follow_leaf`).
    """

    key: Key
    layout: NamespaceLayout
    parent_fd: int | None
    leaf: str
    mount: Mount
    mount_fd: Callable[[], int | None]


@contextmanager
def _closing(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def _fsync_fd(fd: int) -> None:
    """Make a rename, create or unlink in the directory *fd* durable. Filesystems that
    cannot fsync a directory are skipped."""
    try:
        os.fsync(fd)
    except OSError:
        pass


def _fsync_path(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY | _CLOEXEC)
    except OSError:
        return
    try:
        _fsync_fd(fd)
    finally:
        os.close(fd)
