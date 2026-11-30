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
than any kernel tick. Residual risk: a clock that moves backwards by more than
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

Symlinks: a symlink to a file is listed only when its target resolves inside
the location; any other symlink is left out of the listing and reported in
:attr:`~athenaeum.storage.backend.Page.skipped`. A key whose path resolves
outside the location is refused.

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
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath

try:  # pragma: no cover - non-POSIX
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from athenaeum.storage.backend import (
    ANY,
    BackendKeyError,
    Capabilities,
    ConflictError,
    Key,
    Meta,
    NotFoundError,
    Page,
    check_data,
    check_delete_expect,
    check_limit,
    check_put_expect,
    logical_name,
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

#: ``list`` is shadowed by the ``list`` method inside the class body.
_Names = list[str]


def _now_ns() -> int:
    """The wall clock ``list`` measures racy files against (a seam for tests)."""
    return time.time_ns()


def _replace(src: str, dst: str) -> None:
    """The publish step of a write: the one call a crash test interrupts."""
    os.replace(src, dst)


def _lock_fd(fd: int) -> None:
    """Take the advisory exclusive lock on *fd* (released when *fd* closes)."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)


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
    ) -> None:
        self._root = os.fspath(root)
        self._layout = dict(layout)
        # Mount directories that live at an absolute directory outside the
        # location root (the git backend's journal). They are contained by
        # themselves, and have no path relative to the root.
        self._redirects = {d: os.fspath(target) for d, target in (redirects or {}).items()}
        self._sensitive = sensitive
        del hand_edited  # versions hash every namespace's content
        self.capabilities = Capabilities(
            read_many=True, read_stream=True, append=True, move=True, directories=True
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

    def _mount_dir(self, mount: Mount) -> str:
        if mount.directory in self._redirects:
            return self._redirects[mount.directory]
        return (
            os.path.join(self._root, *mount.directory.split("/")) if mount.directory else self._root
        )

    def _inside(self, path: str) -> bool:
        real = os.path.realpath(path)
        for base in (self._root, *self._redirects.values()):
            resolved = os.path.realpath(base)
            if real == resolved or real.startswith(resolved + os.sep):
                return True
        return False

    def _locate(self, key: Key) -> tuple[NamespaceLayout, str]:
        layout = self._layout_for(key.namespace)
        for mount in layout.all_mounts:
            if mount.accepts(key.name):
                relative = key.name[len(mount.strip) :]
                path = os.path.join(self._mount_dir(mount), *relative.split("/"))
                if not self._inside(path):
                    raise BackendKeyError(f"{key} resolves outside the location")
                return layout, path
        raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")

    def _path(self, key: Key) -> str:
        return self._locate(key)[1]

    # -- version ------------------------------------------------------------

    @staticmethod
    def _version(st: os.stat_result, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()[:32]
        return f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}:{digest}"

    def _read_state(self, path: str) -> tuple[os.stat_result, bytes] | None:
        """``(stat, bytes)`` of a regular file, ``None`` when there is none."""
        try:
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat_mod.S_ISREG(st.st_mode):
                    return None
                return st, fh.read()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    @staticmethod
    def _stat_version(st: os.stat_result) -> str:
        """The token ``list`` reports: stat fields only, no file is read."""
        return f"stat:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}:{st.st_ctime_ns}"

    def _listed_version(self, path: str, st: os.stat_result, now: int) -> str | None:
        """The token ``list`` reports: stat-only, or strong for a racily clean file.

        ``None`` when the file vanished while being read.
        """
        newest = max(st.st_mtime_ns, st.st_ctime_ns)
        if now - newest >= RACY_WINDOW_NS:
            return self._stat_version(st)
        state = self._read_state(path)
        return None if state is None else self._version(*state)

    @staticmethod
    def _stat_regular(path: str) -> os.stat_result | None:
        """``stat`` (following symlinks, as ``open`` does) of a regular file, else ``None``."""
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return st if stat_mod.S_ISREG(st.st_mode) else None

    def _current_version(self, path: str) -> str | None:
        state = self._read_state(path)
        return None if state is None else self._version(*state)

    def _describe(self, path: str) -> str | None:
        """The current stat token, for an error message (reads no file)."""
        st = self._stat_regular(path)
        return None if st is None else self._stat_version(st)

    def _exists(self, path: str) -> bool:
        return self._stat_regular(path) is not None

    def _matches(self, path: str, expect: str) -> bool:
        """Whether the object at *path* is the one *expect* names (either token form).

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
                st = self._stat_regular(path)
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
        st = self._stat_regular(path)
        if st is None or triple != (st.st_mtime_ns, st.st_size, st.st_ino):
            return False
        state = self._read_state(path)
        return state is not None and self._version(*state) == expect

    # -- directory helpers ------------------------------------------------------

    def _makedirs(self, directory: str) -> None:
        missing: list[str] = []
        probe = directory
        while probe and not os.path.isdir(probe):
            missing.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        for path in reversed(missing):
            try:
                os.mkdir(path, 0o700 if self._sensitive else 0o777)
            except FileExistsError:
                continue
            _fsync_dir(os.path.dirname(path))

    @contextmanager
    def _locked(self, directory: str) -> Iterator[None]:
        fd = os.open(directory, os.O_RDONLY)
        try:
            _lock_fd(fd)
            yield
        finally:
            os.close(fd)

    # -- required ---------------------------------------------------------------------

    def read(self, key: Key) -> bytes:
        path = self._path(key)
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise NotFoundError(f"{key} does not exist") from None

    def stat(self, key: Key) -> Meta | None:
        state = self._read_state(self._path(key))
        if state is None:
            return None
        st, data = state
        return Meta(
            key=key,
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
        paths: dict[str, str] = {}
        for mount in layout.all_mounts:
            for name, path in self._walk(mount, prefix, skipped):
                paths.setdefault(name, path)
        page, nxt = page_names(list(paths), prefix, after, limit)
        items: list[Meta] = []
        now = _now_ns()
        for name in page:
            key = Key(namespace, name)
            st = self._stat_regular(paths[name])  # the walk already placed it
            if st is None:  # removed since the walk
                continue
            version = self._listed_version(paths[name], st, now)
            if version is None:
                continue
            items.append(
                Meta(key=key, version=version, size=st.st_size, modified=_utc(st.st_mtime))
            )
        return Page(
            items=tuple(items),
            next=nxt,
            skipped=tuple(s for s in sorted(skipped) if s.startswith(prefix)),
        )

    def _walk(self, mount: Mount, prefix: str, skipped: _Names) -> Iterator[tuple[str, str]]:
        strip = mount.strip
        if prefix.startswith(strip):
            relative_prefix = prefix[len(strip) :]
        elif strip.startswith(prefix):
            relative_prefix = ""
        else:
            return
        base = self._mount_dir(mount)
        stack = [relative_prefix.rpartition("/")[0]]
        while stack:
            rel_dir = stack.pop()
            directory = os.path.join(base, *rel_dir.split("/")) if rel_dir else base
            try:
                entries = list(os.scandir(directory))
            except (FileNotFoundError, NotADirectoryError):
                continue
            for entry in entries:
                relative = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                name = strip + relative
                if entry.name == ".git" or _TEMP_RE.match(entry.name):
                    continue
                if entry.is_symlink():
                    if not mount.accepts(name):
                        continue
                    if not self._inside(entry.path):
                        skipped.append(name)
                    elif os.path.isfile(entry.path):
                        yield name, entry.path
                    else:
                        skipped.append(name)
                elif entry.is_dir(follow_symlinks=False):
                    if mount.descends(relative):
                        stack.append(relative)
                elif entry.is_file(follow_symlinks=False) and mount.accepts(name):
                    yield name, entry.path

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        check_put_expect(expect)
        payload = check_data(data)
        layout, path = self._locate(key)
        parent = os.path.dirname(path)
        self._makedirs(parent)
        with self._locked(parent):
            if expect is None and self._exists(path):
                raise ConflictError(f"put({key}, expect=None) refused: object already exists")
            if isinstance(expect, str) and not self._matches(path, expect):
                raise ConflictError(
                    f"put({key}, expect={expect!r}) refused: current is {self._describe(path)!r}"
                )
            existing_mode = self._existing_mode(path)
            tmp = self._temp_path(parent, os.path.basename(path))
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600 if self._sensitive else layout.mode_for(key.name),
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
                _replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                raise
            _fsync_dir(parent)
            return version

    @staticmethod
    def _temp_path(parent: str, basename: str) -> str:
        suffix = "".join(random.choices(_TEMP_CHARS, k=8))
        return os.path.join(parent, f".{basename}.{suffix}.tmp")

    @staticmethod
    def _existing_mode(path: str) -> int | None:
        try:
            return stat_mod.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            return None

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        check_delete_expect(expect)
        path = self._path(key)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            if isinstance(expect, str):
                raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
            return False
        with self._locked(parent):
            if not self._exists(path):
                if isinstance(expect, str):
                    raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
                return False
            if isinstance(expect, str) and not self._matches(path, expect):
                raise ConflictError(
                    f"delete({key}, expect={expect!r}) refused: current is {self._describe(path)!r}"
                )
            os.unlink(path)
            _fsync_dir(parent)
            return True

    # -- optional: empty directories ---------------------------------------------------------

    #: Children tried to ask a mount whether a directory belongs to it: a directory is
    #: addressable when a file of any usual kind inside it would be accepted.
    _PROBES = tuple("probe" + ext for ext in ("", ".md", ".json", ".jsonl", ".yaml"))

    def _dir_of_key(self, key: Key) -> str:
        """The path of the directory *key* names.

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
                path = os.path.join(self._mount_dir(mount), *relative.split("/"))
                if not self._inside(path):
                    raise BackendKeyError(f"{key} resolves outside the location")
                self._refuse_a_file_path(key, mount, relative, path)
                return path
        raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")

    #: File names the engine reserves under ``wiki/`` and at the root: never a directory.
    _RESERVED_FILES = _STATE_FILES | _QUEUE_FILES | _CONFIG_FILES | _ROOT_STATE_FILES | (
        _ROOT_CONFIG_FILES
    )

    def _refuse_a_file_path(self, key: Key, mount: Mount, relative: str, path: str) -> None:
        """Refuse a directory at a path some namespace classifies as a file.

        The probes only ask the extension rule, which does not know a reserved FILE name
        (``_index.md``) from a directory, so a directory could be made where init later
        writes that file. Refused when the name is a reserved file name under ``wiki/`` or
        the root, or when any other namespace's mount accepts the name as a file at this
        very path.
        """
        if mount.directory in ("wiki", "") and relative in self._RESERVED_FILES:
            raise BackendKeyError(f"{key} is a reserved file name, not a directory")
        for namespace, layout in self._layout.items():
            if namespace == key.namespace:
                continue
            for other in layout.all_mounts:
                if other.directory in self._redirects or not key.name.startswith(other.strip):
                    continue
                if not other.accepts(key.name):
                    continue
                other_path = os.path.join(
                    self._mount_dir(other), *key.name[len(other.strip) :].split("/")
                )
                if other_path == path:
                    raise BackendKeyError(
                        f"{key} would be a directory where namespace {namespace!r} "
                        "keeps a file"
                    )

    def _dir_path(self, target: Key | str, *, removing: bool) -> str:
        """The directory *target* names: a key, or a namespace (``str``) for its own directory.

        A namespace's own directory is the primary mount's (``wiki`` for pages, raw
        ``raw``, ...). The location root itself (the ``config`` namespace's mount) and a
        redirected mount (the journal) are not addressable this way when *removing*,
        and a redirected mount never is: :class:`BackendKeyError`.
        """
        if isinstance(target, Key):
            return self._dir_of_key(target)
        mount = self._layout_for(target).all_mounts[0]
        if mount.directory in self._redirects:
            raise BackendKeyError(f"namespace {target!r} lives outside the location root")
        if removing and not mount.directory:
            raise BackendKeyError(f"namespace {target!r} is the location root; it is not removed")
        path = self._mount_dir(mount)
        if not self._inside(path):
            raise BackendKeyError(f"namespace {target!r} resolves outside the location")
        return path

    def ensure_dir(self, key: Key | str) -> bool:
        """Make the directory *key* names (and its parents); ``True`` when it was created.

        The key addresses a directory the way it would address an object at the same
        path; a namespace name (``str``) addresses that namespace's own directory
        (``raw/``, ``wiki/``), which a key cannot name. A path that is a file, or that
        has a file in the way, or that is a symlink, is a :class:`ConflictError`.
        """
        path = self._dir_path(key, removing=False)
        if os.path.islink(path):
            raise ConflictError(f"ensure_dir({key}) refused: it is a symlink")
        if os.path.isdir(path):
            return False
        try:
            self._makedirs(path)
        except (FileExistsError, NotADirectoryError) as exc:
            raise ConflictError(f"ensure_dir({key}) refused: a file is in the way") from exc
        if not os.path.isdir(path):
            raise ConflictError(f"ensure_dir({key}) refused: a file is in the way")
        return True

    def remove_empty_dir(self, key: Key | str) -> bool:
        """Remove the directory *key* names (a namespace name: its own directory) only
        when it holds nothing.

        ``False`` when there is no such directory. A directory with anything in it
        (a file, a subdirectory), or a symlink, is a :class:`ConflictError` and is left
        alone, as is a path that is a file.
        """
        path = self._dir_path(key, removing=True)
        if os.path.islink(path):
            raise ConflictError(f"remove_empty_dir({key}) refused: it is a symlink")
        if os.path.lexists(path) and not os.path.isdir(path):
            raise ConflictError(f"remove_empty_dir({key}) refused: it is not a directory")
        if not os.path.isdir(path):
            return False
        parent = os.path.dirname(path)
        try:
            os.rmdir(path)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise ConflictError(f"remove_empty_dir({key}) refused: not empty") from exc
            if exc.errno == errno.ENOTDIR:
                raise ConflictError(f"remove_empty_dir({key}) refused: not a directory") from exc
            raise
        _fsync_dir(parent)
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
        path = self._path(key)
        try:
            fh = open(path, "rb")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise NotFoundError(f"{key} does not exist") from None

        def chunks() -> Iterator[bytes]:
            with fh:
                while True:
                    chunk = fh.read(chunk_size)
                    if not chunk:
                        return
                    yield chunk

        return chunks()

    def append(self, key: Key, data: bytes) -> None:
        payload = check_data(data)
        layout, path = self._locate(key)
        parent = os.path.dirname(path)
        self._makedirs(parent)
        existed = os.path.exists(path)
        fd = os.open(
            path,
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600 if self._sensitive else layout.mode_for(key.name),
        )
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        if not existed:
            _fsync_dir(parent)

    def move(self, src: Key, dst: Key) -> None:
        src_path, dst_path = self._path(src), self._path(dst)
        if not os.path.isfile(src_path):
            raise NotFoundError(f"move source {src} does not exist")
        dst_parent = os.path.dirname(dst_path)
        src_parent = os.path.dirname(src_path)
        self._makedirs(dst_parent)
        with self._locked_pair(src_parent, dst_parent):
            if self._exists(dst_path):
                raise ConflictError(f"move destination {dst} already exists")
            if not os.path.isfile(src_path):
                raise NotFoundError(f"move source {src} does not exist")
            os.rename(src_path, dst_path)
            _fsync_dir(dst_parent)
            if src_parent != dst_parent:
                _fsync_dir(src_parent)

    @contextmanager
    def _locked_pair(self, first: str, second: str) -> Iterator[None]:
        directories = sorted({first, second})
        fds: list[int] = []
        try:
            for directory in directories:
                fd = os.open(directory, os.O_RDONLY)
                fds.append(fd)
                _lock_fd(fd)
            yield
        finally:
            for fd in fds:
                os.close(fd)


def _fsync_dir(directory: str) -> None:
    """Make a rename, create or unlink in *directory* durable. Filesystems that
    cannot fsync a directory are skipped."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
