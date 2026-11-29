# SPDX-License-Identifier: Apache-2.0
"""The plain-files backend (storage epic athenaeum#3221, athenaeum#3234).

One :class:`FilesBackend` is one *location*: a root directory on disk. A
:class:`NamespaceLayout` map says where each namespace lives under the root and
which names belong to it. :data:`KNOWLEDGE_ROOT_LAYOUT` reproduces, byte for
byte, the directories today's code writes under a knowledge directory:

===========  ==========================  =====================================
namespace    directory under the root    names it holds
===========  ==========================  =====================================
pages        ``wiki``                    any name with no ``_``-prefixed segment
queue        ``wiki``                    ``_*.md`` sidecars (the pending queues)
ledgers      ``wiki``                    ``_*.jsonl``
state        ``wiki``                    ``_*.json``
quarantine   ``wiki/_quarantine``        everything under it
raw          ``raw``                     everything under it
config       the root itself             ``athenaeum.yaml``
===========  ==========================  =====================================

Several namespaces share ``wiki``, so each one filters by name: ``list`` never
returns another namespace's objects and ``put`` refuses a name that belongs
elsewhere. :data:`SURFACE_LAYOUT` is the layout of a location that is one
surface root (a configured surface, or ``excluded``): ``pages`` is every file
under it.

Durability: a write goes to a temp file in the target's directory, is
``fsync``-ed, renamed over the target, and the directory is ``fsync``-ed. A
crash before the rename leaves the old object whole; the leftover temp file is
never listed. Compare-and-swap is serialized with an advisory ``flock`` on the
target's parent directory, so two writers (threads or processes) cannot both
pass the version check; no lock file appears on disk. A writer that bypasses
this backend (a plain ``write_text``) is not serialized.

Version token: ``mtime_ns:size:inode``, plus a content hash for namespaces
declared hand-edited (a person can save a file without changing its size or
inode, and a restored backup can repeat an mtime).

Permissions: a sensitive location writes files ``0600`` and directories
``0700``; otherwise a new file is ``0644`` and a rewrite keeps the existing
file's mode.

Symlinks: a symlink to a file is listed only when its target resolves inside
the location; any other symlink is left out of the listing and reported in
:attr:`~athenaeum.storage.backend.Page.skipped`. A key whose path resolves
outside the location is refused.

Layering: tier 0 foundation. Standard library and
:mod:`athenaeum.storage.backend` only.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat as stat_mod
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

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
    page_names,
)

__all__ = [
    "DEFAULT_HAND_EDITED",
    "FilesBackend",
    "KNOWLEDGE_ROOT_LAYOUT",
    "NamespaceLayout",
    "SURFACE_LAYOUT",
]

_TEMP_RE = re.compile(r"^\..+\.[a-z0-9_]{8}\.tmp$")
_CHUNK = 65536

#: ``list`` is shadowed by the ``list`` method inside the class body.
_Names = list[str]


def _replace(src: str, dst: str) -> None:
    """The publish step of a write: the one call a crash test interrupts."""
    os.replace(src, dst)


def _lock_fd(fd: int) -> None:
    """Take the advisory exclusive lock on *fd* (released when *fd* closes)."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def _accepts_all(name: str) -> bool:
    return True


def _descend_all(directory: str) -> bool:
    return True


def _is_page(name: str) -> bool:
    # The one segment rule of the wiki scan (models.underscore_segment_excluded).
    return not any(segment.startswith("_") for segment in name.split("/"))


def _descend_page_dir(directory: str) -> bool:
    return not any(segment.startswith("_") for segment in directory.split("/"))


def _in_quarantine(name: str) -> bool:
    return name.split("/", 1)[0] == "_quarantine"


def _underscored_with(suffix: str) -> Callable[[str], bool]:
    def accepts(name: str) -> bool:
        return (
            name.split("/", 1)[0].startswith("_")
            and not _in_quarantine(name)
            and name.endswith(suffix)
        )

    return accepts


def _descend_system_dir(directory: str) -> bool:
    top = directory.split("/", 1)[0]
    return top.startswith("_") and top != "_quarantine"


def _is_config(name: str) -> bool:
    return name == "athenaeum.yaml"


def _descend_none(directory: str) -> bool:
    return False


@dataclass(frozen=True)
class NamespaceLayout:
    """Where one namespace lives and which names belong to it.

    ``directory`` is relative to the location root (``""`` is the root).
    ``accepts(name)`` says whether a namespace-relative name belongs here;
    ``descends(dir)`` says whether a listing needs to walk into a
    namespace-relative directory at all (a pure optimization: names are
    filtered by ``accepts`` either way).
    """

    directory: str
    accepts: Callable[[str], bool] = _accepts_all
    descends: Callable[[str], bool] = _descend_all


#: Today's layout under a knowledge directory (see the module docstring).
KNOWLEDGE_ROOT_LAYOUT: Mapping[str, NamespaceLayout] = {
    "pages": NamespaceLayout("wiki", _is_page, _descend_page_dir),
    "queue": NamespaceLayout("wiki", _underscored_with(".md"), _descend_system_dir),
    "ledgers": NamespaceLayout("wiki", _underscored_with(".jsonl"), _descend_system_dir),
    "state": NamespaceLayout("wiki", _underscored_with(".json"), _descend_system_dir),
    "quarantine": NamespaceLayout("wiki/_quarantine"),
    "raw": NamespaceLayout("raw"),
    "config": NamespaceLayout("", _is_config, _descend_none),
}

#: The layout of a location that is a single surface root.
SURFACE_LAYOUT: Mapping[str, NamespaceLayout] = {"pages": NamespaceLayout("")}

#: Namespaces whose files a person edits by hand, so their version includes a
#: content hash.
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
    ) -> None:
        self._root = os.fspath(root)
        self._layout = dict(layout)
        self._sensitive = sensitive
        self._hand_edited = frozenset(hand_edited)
        self.capabilities = Capabilities(read_many=True, read_stream=True, append=True, move=True)

    # -- addressing -------------------------------------------------------

    @property
    def root(self) -> str:
        return self._root

    def _layout_for(self, namespace: str) -> NamespaceLayout:
        try:
            return self._layout[namespace]
        except KeyError:
            raise BackendKeyError(
                f"unknown namespace {namespace!r}; this location has {sorted(self._layout)}"
            ) from None

    def _base(self, layout: NamespaceLayout) -> str:
        return (
            os.path.join(self._root, *layout.directory.split("/"))
            if layout.directory
            else self._root
        )

    def _inside(self, path: str) -> bool:
        root = os.path.realpath(self._root)
        real = os.path.realpath(path)
        return real == root or real.startswith(root + os.sep)

    def _path(self, key: Key) -> str:
        layout = self._layout_for(key.namespace)
        if not layout.accepts(key.name):
            raise BackendKeyError(f"{key} does not belong to namespace {key.namespace!r}")
        path = os.path.join(self._base(layout), *key.name.split("/"))
        if not self._inside(path):
            raise BackendKeyError(f"{key} resolves outside the location")
        return path

    # -- version ------------------------------------------------------------

    def _version(self, namespace: str, st: os.stat_result, data: bytes | None, path: str) -> str:
        version = f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"
        if namespace in self._hand_edited:
            if data is None:
                try:
                    with open(path, "rb") as fh:
                        data = fh.read()
                except OSError:
                    data = b""
            version += ":" + hashlib.sha256(data).hexdigest()[:32]
        return version

    def _current_version(self, namespace: str, path: str) -> str | None:
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        return self._version(namespace, st, None, path)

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
        path = self._path(key)
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        return Meta(
            key=key,
            version=self._version(key.namespace, st, None, path),
            size=st.st_size,
            modified=_utc(st.st_mtime),
        )

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        check_limit(limit)
        layout = self._layout_for(namespace)
        base = self._base(layout)
        skipped: list[str] = []
        names = [name for name, _ in self._walk(layout, base, prefix, skipped)]
        page, nxt = page_names(names, prefix, after, limit)
        items: list[Meta] = []
        for name in page:
            meta = self.stat(Key(namespace, name))
            if meta is not None:  # removed since the walk
                items.append(meta)
        return Page(
            items=tuple(items),
            next=nxt,
            skipped=tuple(s for s in sorted(skipped) if s.startswith(prefix)),
        )

    def _walk(
        self, layout: NamespaceLayout, base: str, prefix: str, skipped: _Names
    ) -> Iterator[tuple[str, str]]:
        stack = [prefix.rpartition("/")[0]]
        while stack:
            rel_dir = stack.pop()
            directory = os.path.join(base, *rel_dir.split("/")) if rel_dir else base
            try:
                entries = list(os.scandir(directory))
            except (FileNotFoundError, NotADirectoryError):
                continue
            for entry in entries:
                name = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                if entry.name == ".git" or _TEMP_RE.match(entry.name):
                    continue
                if entry.is_symlink():
                    if not layout.accepts(name):
                        continue
                    if not self._inside(entry.path):
                        skipped.append(name)
                    elif os.path.isfile(entry.path):
                        yield name, entry.path
                    else:
                        skipped.append(name)
                elif entry.is_dir(follow_symlinks=False):
                    if layout.descends(name):
                        stack.append(name)
                elif entry.is_file(follow_symlinks=False) and layout.accepts(name):
                    yield name, entry.path

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        check_put_expect(expect)
        payload = check_data(data)
        path = self._path(key)
        parent = os.path.dirname(path)
        self._makedirs(parent)
        with self._locked(parent):
            current = self._current_version(key.namespace, path)
            if expect is None and current is not None:
                raise ConflictError(f"put({key}, expect=None) refused: object already exists")
            if isinstance(expect, str) and current != expect:
                raise ConflictError(
                    f"put({key}, expect={expect!r}) refused: current is {current!r}"
                )
            mode = self._file_mode(path)
            fd, tmp = tempfile.mkstemp(
                prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=parent
            )
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                    os.fchmod(fh.fileno(), mode)
                    st = os.fstat(fh.fileno())
                version = self._version(key.namespace, st, payload, path)
                _replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                raise
            _fsync_dir(parent)
            return version

    def _file_mode(self, path: str) -> int:
        if self._sensitive:
            return 0o600
        try:
            return stat_mod.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            return 0o644

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        check_delete_expect(expect)
        path = self._path(key)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            if isinstance(expect, str):
                raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
            return False
        with self._locked(parent):
            current = self._current_version(key.namespace, path)
            if current is None:
                if isinstance(expect, str):
                    raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
                return False
            if isinstance(expect, str) and current != expect:
                raise ConflictError(
                    f"delete({key}, expect={expect!r}) refused: current is {current!r}"
                )
            os.unlink(path)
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
        path = self._path(key)
        parent = os.path.dirname(path)
        self._makedirs(parent)
        existed = os.path.exists(path)
        fd = os.open(
            path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600 if self._sensitive else 0o644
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
            if self._current_version(dst.namespace, dst_path) is not None:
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
