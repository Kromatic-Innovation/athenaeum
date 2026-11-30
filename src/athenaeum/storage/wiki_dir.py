# SPDX-License-Identifier: Apache-2.0
"""A view over a bare directory, for code that holds only a path (athenaeum#3517).

:func:`dir_view` wraps a directory (whatever it is called, present or not) in a
:class:`DirView`. It generalises the page view of athenaeum#3471: ``wiki_view`` is
``dir_view`` and ``WikiView`` is ``DirView``. Addressing is lexical and relative to
the directory. Building a view registers nothing and creates nothing.

``pages``   ``.md`` pages: ``list``, ``read``, ``meta``, ``put``, ``delete``
``schema``  files under ``_schema/``: ``read``, ``list``
``files``   any relative name (``_``- and ``.``-prefixed, any extension): ``read``,
            ``meta``, ``stamp``, ``list``, ``dirs``, ``put``, ``append``, ``delete``,
            ``move``
``present()``, ``ensure_dir(name)``, ``remove_empty_dir(name)``

No method is called ``exists``, ``stat``, ``rename`` or any other name the storage
boundary lint lists, so a wave lane can call all of them.

Names
    A *page* is a ``.md`` file with no ``_``- or ``.``-prefixed path segment.
    ``pages.list(hidden=True)`` returns every ``.md`` file whose own file name does not
    start with ``_``, inside ``_``- and ``.``-prefixed directories too: what a
    ``rglob("*.md")`` filtered on the file name returns. The keyed page calls
    (``read``, ``meta``, ``put``, ``delete``) accept any name such a listing returns,
    except one under ``_schema/``: a hidden listing does return ``_schema/*.md``, and
    those are read with ``schema.read`` or ``files.read``, never ``pages.read``, which
    raises ``BackendKeyError`` for them. A name that is not a page, an absolute name, an empty one,
    a ``.`` or ``..`` segment and a ``.git`` segment raise
    :class:`~athenaeum.storage.backend.BackendKeyError`.

Listings
    A prefix is a name prefix, as for a store listing: name a directory with its
    trailing slash (``files.list("_verdicts/")``). ``files.list`` returns regular
    files, never anything under ``.git`` and never the backend's temporary files;
    ``recursive=False`` keeps to the directory of the prefix, and *pattern* is an
    ``fnmatch`` pattern applied to the name relative to that directory. ``files.dirs``
    takes a directory and returns its child directories, as names under the view.

Writes
    ``put`` is atomic and returns the version of what was stored. ``expect=None``
    creates and refuses an existing file, ``expect=<version>`` replaces only that
    version, ``expect=ANY`` (the default) writes unconditionally; a refusal is a
    :class:`~athenaeum.storage.backend.ConflictError`. An existing file keeps its mode;
    a new one is ``0600`` (``files.put(mode=...)`` says otherwise), before the umask.
    ``files.append`` is one ``O_APPEND`` write and an ``fsync``; a new file is ``0644``
    unless *mode* is given. In a sensitive location of a live facade a new file is
    always ``0600``, whatever *mode* says, as that facade's own backend writes it.
    ``delete`` removes a regular file, or a symlink itself,
    never a directory. ``files.move`` is one rename. Parents are created.

Symlinks
    A symlinked directory on the way to a name is refused: a read finds nothing, a
    listing leaves it out, a write or a delete raises ``BackendKeyError``. The one
    exception is a link that leads to, or into, one of the *external_roots* the view
    was built with. A symlinked file is followed only to a file inside the directory.
    Every decision is made by :mod:`athenaeum.storage.paths`, on directory descriptors.

Refused directories (:class:`~athenaeum.storage.local.LocalRefusal`)
    The filesystem root, the home directory itself, and the machine-local cache root
    or anything inside it (cache files are reached through registered kinds).

Binding
    When the directory is, or is inside, a location of a live store facade (matched as
    text, like ``place_file``), every call first asks that facade's authorizer and
    writes its audit row (:meth:`StorageFacade._view_gate`): the view has no authorizer
    of its own. On a memory location the name is then mapped through the location's
    layout to a key of that backend (a name no namespace owns goes to a ``loose``
    namespace) and nothing touches the disk; otherwise the bytes are read and written
    beneath the directory. A directory no live facade owns is used directly, which
    grants nothing the path did not already. The binding is decided on every call.

Privacy (athenaeum#3221)
    Every write goes through :func:`_view_write`, the one function here that calls a
    backend write. It decides the object's treatment from its name
    (:func:`_privacy_treatment`) and passes the bytes through :func:`_privacy_step`.
    During the storage wave that step returns them unchanged, so a view write stores
    exactly what it is given: parity with the direct file write it replaces.
    athenaeum#3225 switches screening on inside that step. No public parameter
    selects, skips or weakens it, and none may be added.

The module is ``wiki_dir`` and not ``wiki_view`` so that ``storage.wiki_view`` stays
the function once the module has been imported.

Layering: tier 3 storage. It reaches :mod:`athenaeum.storage.facade` only when that
module is already loaded (no facade can be live otherwise).
"""

from __future__ import annotations

import builtins
import dataclasses
import fnmatch
import os
import stat as stat_mod
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from athenaeum.storage import backend as _backend
from athenaeum.storage import local, paths
from athenaeum.storage.backend import (
    ANY,
    BackendKeyError,
    ConflictError,
    Key,
    Meta,
    NotFoundError,
    logical_name,
)
from athenaeum.storage.backends.files import (
    SURFACE_LAYOUT,
    FilesBackend,
    NamespaceLayout,
    wiki_class,
)
from athenaeum.storage.ledger_text import free_text_fields

__all__ = [
    "DirView",
    "Stamp",
    "WikiView",
    "append_file",
    "dir_view",
    "read_file",
    "remove_file",
    "wiki_view",
    "write_file",
]

_PAGES = "pages"
_SCHEMA = "schema"
_FILES = "files"
_LOOSE = "loose"
_SCHEMA_DIR = "_schema"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)

#: The treatments :func:`_privacy_treatment` gives: free text that is screened once the
#: switch is on; a machine record that is checked and refused, never rewritten; not text.
ROUTE = "route"
VERIFY = "verify"
OPAQUE = "opaque"
_ROUTED_CLASSES = frozenset({"pages", "queue", "quarantine"})


@dataclass(frozen=True)
class Stamp:
    """What identifies one state of a regular file: for change detection, not content."""

    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _checked(name: str) -> str:
    """*name* when it is a valid view-relative name, else :class:`BackendKeyError`."""
    Key(_FILES, name)  # non-empty, relative, no empty, '.' or '..' segment
    if any(segment.casefold() == ".git" for segment in name.split("/")):
        raise BackendKeyError(f"invalid name {name!r}: a .git segment is never addressed")
    return name


def _checked_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or prefix.startswith("/"):
        raise BackendKeyError(f"invalid prefix {prefix!r}: must be a relative name prefix")
    if any(s in ("..", ".") or s.casefold() == ".git" for s in prefix.split("/")):
        raise BackendKeyError(f"invalid prefix {prefix!r}")
    return prefix


def _is_page(name: str) -> bool:
    return wiki_class(logical_name(name)) == "pages"


def _descend_page_dirs(directory: str) -> bool:
    return not any(s.startswith(("_", ".")) for s in directory.split("/"))


def _is_hidden_page(name: str) -> bool:
    return name.endswith(".md") and not name.rpartition("/")[2].startswith("_")


def _page_name(name: str) -> str:
    _checked(name)
    if name.split("/", 1)[0] == _SCHEMA_DIR:
        raise BackendKeyError(
            f"{name!r} is a schema file, not a page: read it with schema.read or files.read"
        )
    if not _is_hidden_page(name):
        raise BackendKeyError(f"{name!r} is not a page name")
    return name


def _everything(_name: str) -> bool:
    return True


def _nothing(_name: str) -> bool:
    return False


# ---------------------------------------------------------------------------
# The privacy choke point (athenaeum#3221)
# ---------------------------------------------------------------------------


def _privacy_treatment(name: str) -> str:
    """The treatment of the object called *name* (view-relative): decided by what it is.

    Minimal until athenaeum#3521 replaces it with the registry table: the namespace
    :func:`wiki_class` gives the name decides. Pages, queue files and quarantined
    pages are :data:`ROUTE`; a ledger is :data:`ROUTE` when it declares free-text
    fields and :data:`VERIFY` otherwise; every other name is :data:`VERIFY`.
    """
    owner = wiki_class(logical_name(name))
    if owner in _ROUTED_CLASSES:
        return ROUTE
    if owner == "ledgers" and free_text_fields(name):
        return ROUTE
    return VERIFY


def _privacy_step(treatment: str, name: str, data: bytes, caller: Any) -> bytes:
    """The bytes to store for *data*. During the storage wave: *data*, unchanged.

    athenaeum#3522 makes this record what screening would have done; athenaeum#3225
    makes it apply the facade's screen for :data:`ROUTE` and the refusal for
    :data:`VERIFY`. *caller* is the caller the owning facade checked, ``None`` for a
    view no facade owns (which has no configuration and can never screen).
    """
    del treatment, name, caller
    return data


def _view_write(
    view: DirView,
    op: str,
    name: str,
    data: bytes | None = None,
    *,
    expect: str | None | object = ANY,
    mode: int | None = None,
    modified: float | None = None,
    src: str | None = None,
    overwrite: bool = False,
) -> str | None:
    """Every write of a view: gate, privacy step, then the one backend write.

    *op* is ``put``, ``append`` or ``move`` (*src* to *name*; the bytes are the
    source's). Nothing else in this module calls a backend write.
    """
    engine, caller = view._bound("put")
    if op == "move":
        assert src is not None
        view._bound("delete")
        data = engine.read(src, None)
        if data is None:
            raise NotFoundError(f"move source {src!r} does not exist")
    assert data is not None
    stored = _privacy_step(_privacy_treatment(name), name, data, caller)
    if op == "put":
        return engine.put(name, stored, expect, mode, modified)
    if op == "append":
        engine.append(name, stored, 0o644 if mode is None else mode)
        return None
    assert src is not None
    if stored == data:
        engine.move(src, name, overwrite)
    else:  # the step changed the bytes: the destination gets them, the source goes
        engine.put(name, stored, ANY if overwrite else None, None, None)
        engine.delete(src, ANY)
    return None


# ---------------------------------------------------------------------------
# Engines: where the bytes of a view live
# ---------------------------------------------------------------------------


class _Engine(Protocol):
    def present(self) -> bool: ...
    def ensure_dir(self, name: str) -> bool: ...
    def remove_empty_dir(self, name: str) -> bool: ...
    def read(self, name: str, max_bytes: int | None) -> bytes | None: ...
    def meta(self, name: str) -> Meta | None: ...
    def stamp(self, name: str) -> Stamp | None: ...
    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]: ...
    def dirs(self, directory: str) -> list[str]: ...
    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str: ...
    def append(self, name: str, data: bytes, mode: int) -> None: ...
    def delete(self, name: str, expect: str | object) -> bool: ...
    def move(self, src: str, dst: str, overwrite: bool) -> None: ...


class _Disk:
    """A view's bytes beneath its directory: the files backend plus the path primitive."""

    def __init__(self, root: Path, external: tuple[str, ...], sensitive: bool = False) -> None:
        self._root = root
        self._external = external
        #: A sensitive location: a new file is ``0600`` whatever mode was asked for.
        self._sensitive = sensitive

    def _backend(
        self,
        accepts: Callable[[str], bool] = _everything,
        descends: Callable[[str], bool] = _everything,
        mode: int = 0o600,
    ) -> FilesBackend:
        layout = {_FILES: NamespaceLayout("", accepts, descends, mode)}
        return FilesBackend(self._root, layout, external_roots=self._external)

    @contextmanager
    def _fds(self) -> Iterator[tuple[int, list[int]] | None]:
        """``(root descriptor, external root descriptors)``; ``None`` when there is no root."""
        opened: list[int] = []
        try:
            try:
                root_fd = os.open(self._root, _DIR_FLAGS)
            except (FileNotFoundError, NotADirectoryError):
                yield None
                return
            opened.append(root_fd)
            for path in self._external:
                try:
                    opened.append(os.open(path, _DIR_FLAGS))
                except (FileNotFoundError, NotADirectoryError):
                    continue
            yield root_fd, opened[1:]
        finally:
            for fd in opened:
                os.close(fd)

    @contextmanager
    def _at(self, name: str, *, strict: bool) -> Iterator[tuple[int, str] | None]:
        """``(parent directory descriptor, leaf)`` of *name*, through the primitive.

        ``None`` when a directory on the way is missing. A refused component (a
        symlinked directory) is ``None`` too, or a :class:`BackendKeyError` when *strict*.
        """
        with self._fds() as fds:
            if fds is None:
                yield None
                return
            try:
                parent_fd, leaf = paths.resolve_beneath(
                    fds[0], name, external_roots=fds[1], stored_name=False
                )
            except (FileNotFoundError, NotADirectoryError):
                yield None
                return
            except paths.PathRefused as exc:
                if strict:
                    raise BackendKeyError(f"{name!r} resolves outside the directory") from exc
                yield None
                return
            try:
                yield parent_fd, leaf
            finally:
                os.close(parent_fd)

    def _refused_on_the_way(self, name: str) -> bool:
        """Whether a directory component of *name* is refused (not the leaf)."""
        try:
            with self._at(name, strict=True):
                return False
        except BackendKeyError:
            return True

    def _reading(self, name: str, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except NotFoundError:
            return None
        except BackendKeyError:
            if self._refused_on_the_way(name):
                return None  # a symlinked directory: a read finds nothing there
            raise

    # -- the directory ---------------------------------------------------------

    def present(self) -> bool:
        return self._root.is_dir()

    def ensure_dir(self, name: str) -> bool:
        if not name:
            if self._root.is_dir():  # the root is followed, as it is when opened
                return False
            return self._backend().ensure_dir(_FILES)
        return self._backend().ensure_dir(Key(_FILES, name))

    def remove_empty_dir(self, name: str) -> bool:
        return self._backend().remove_empty_dir(Key(_FILES, name))

    # -- reads -----------------------------------------------------------------

    def read(self, name: str, max_bytes: int | None) -> bytes | None:
        backend, key = self._backend(), Key(_FILES, name)
        if max_bytes is None:
            return self._reading(name, lambda: backend.read(key))

        def bounded() -> bytes:
            stream = backend.read_stream(key, max(max_bytes, 1))
            try:
                return next(iter(stream), b"")[:max_bytes]
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()

        return self._reading(name, bounded)

    def meta(self, name: str) -> Meta | None:
        return self._reading(name, lambda: self._backend().stat(Key(_FILES, name)))

    def stamp(self, name: str) -> Stamp | None:
        with self._at(name, strict=False) as at:
            if at is None:
                return None
            try:
                st = os.stat(at[1], dir_fd=at[0], follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                return None
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        return Stamp(st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)

    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]:
        return _backend.list_all(self._backend(accepts, descends), _FILES, prefix)

    def dirs(self, directory: str) -> list[str]:
        with self._fds() as fds:
            if fds is None:
                return []
            try:
                dfd = paths.open_dir_beneath(fds[0], directory, external_roots=fds[1])
            except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                return []
            try:
                found = []
                for entry in os.listdir(dfd):
                    if entry.casefold() == ".git":
                        continue
                    try:
                        child = paths.open_dir_beneath(dfd, entry, external_roots=fds[1])
                    except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                        continue  # a file, or a symlink that leads nowhere allowed
                    os.close(child)
                    found.append(f"{directory}/{entry}" if directory else entry)
            finally:
                os.close(dfd)
        return sorted(found, key=_backend.name_sort_key)

    # -- writes (reached only through _view_write and delete) -------------------

    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str:
        new_mode = 0o600 if mode is None or self._sensitive else mode
        backend, key = self._backend(mode=new_mode), Key(_FILES, name)
        version = backend.put(key, data, expect=expect)
        if modified is None:
            return version
        with self._at(name, strict=True) as at:
            if at is not None:
                os.utime(at[1], (modified, modified), dir_fd=at[0], follow_symlinks=False)
        stored = backend.stat(key)
        return version if stored is None else stored.version

    def append(self, name: str, data: bytes, mode: int) -> None:
        self._backend(mode=0o600 if self._sensitive else mode).append(Key(_FILES, name), data)

    def delete(self, name: str, expect: str | object) -> bool:
        if expect is not ANY:
            return self._backend().delete(Key(_FILES, name), expect=expect)
        with self._at(name, strict=True) as at:
            if at is None:
                return False
            parent_fd, leaf = at
            try:
                st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if not (stat_mod.S_ISREG(st.st_mode) or stat_mod.S_ISLNK(st.st_mode)):
                    return False  # a directory (or a device) is never removed
                os.unlink(leaf, dir_fd=parent_fd)
            except (FileNotFoundError, NotADirectoryError):
                return False
            _fsync_quiet(parent_fd)
            return True

    def move(self, src: str, dst: str, overwrite: bool) -> None:
        backend = self._backend()
        for _attempt in range(3):
            try:
                backend.move(Key(_FILES, src), Key(_FILES, dst))
                return
            except ConflictError:
                if not overwrite:
                    raise
            # The destination exists and is to be replaced: one rename onto it.
            with self._at(src, strict=True) as s, self._at(dst, strict=True) as d:
                if s is None or d is None:
                    continue
                try:
                    source = os.stat(s[1], dir_fd=s[0], follow_symlinks=False)
                    target = os.stat(d[1], dir_fd=d[0], follow_symlinks=False)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if not stat_mod.S_ISREG(source.st_mode):
                    raise NotFoundError(f"move source {src!r} does not exist")
                if stat_mod.S_ISDIR(target.st_mode):
                    raise ConflictError(f"move destination {dst!r} is a directory")
                os.rename(s[1], d[1], src_dir_fd=s[0], dst_dir_fd=d[0])
                _fsync_quiet(d[0])
                _fsync_quiet(s[0])
                return
        raise ConflictError(f"move of {src!r} to {dst!r} kept racing another writer")


def _fsync_quiet(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


class _Memory:
    """A view's bytes in the memory backend of the location that owns the directory.

    A name is the view's directory within the location (*sub*) plus the view-relative
    name, classified through the location's layout into a key; a name no namespace owns
    lives in the ``loose`` namespace under its location-relative path.
    """

    def __init__(
        self,
        backend: Any,
        layout: Mapping[str, NamespaceLayout],
        sub: str,
        classify: Callable[[Mapping[str, NamespaceLayout], str], tuple[str, str] | None],
    ) -> None:
        self._backend = backend
        self._layout = layout
        self._sub = sub
        self._classify = classify
        self._paths = FilesBackend("", layout)  # for ``rel_path`` only: nothing is opened

    def _key(self, name: str) -> Key:
        full = f"{self._sub}/{name}" if self._sub else name
        owner = self._classify(self._layout, full)
        return Key(*owner) if owner is not None else Key(_LOOSE, full)

    def _objects(self) -> dict[str, Meta]:
        """Every object under the view's directory, by view-relative name."""
        out: dict[str, Meta] = {}
        inside = f"{self._sub}/" if self._sub else ""
        for namespace in (*self._layout, _LOOSE):
            for meta in _backend.list_all(self._backend, namespace):
                if namespace == _LOOSE:
                    full = meta.key.name
                else:
                    try:
                        full = self._paths.rel_path(meta.key).as_posix()
                    except BackendKeyError:
                        continue
                if full.startswith(inside) and ".git" not in full.split("/"):
                    name = full[len(inside) :]
                    out.setdefault(name, dataclasses.replace(meta, key=Key(_FILES, name)))
        return out

    def present(self) -> bool:
        return True

    def ensure_dir(self, name: str) -> bool:
        return False  # a memory location has no directories to make

    def remove_empty_dir(self, name: str) -> bool:
        return False

    def read(self, name: str, max_bytes: int | None) -> bytes | None:
        try:
            data = bytes(self._backend.read(self._key(name)))
        except NotFoundError:
            return None
        return data if max_bytes is None else data[:max_bytes]

    def meta(self, name: str) -> Meta | None:
        found = self._backend.stat(self._key(name))
        return None if found is None else dataclasses.replace(found, key=Key(_FILES, name))

    def stamp(self, name: str) -> Stamp | None:
        found = self._backend.stat(self._key(name))
        if found is None:
            return None
        at = int(found.modified.timestamp() * 1_000_000_000)
        return Stamp(found.size, at, at, 0)

    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]:
        start = prefix.rpartition("/")[0]
        out = []
        for name, meta in self._objects().items():
            if not name.startswith(prefix) or not accepts(name):
                continue
            parts = name.split("/")[:-1]
            walked = ["/".join(parts[: i + 1]) for i in range(len(parts))]
            if all(descends(d) for d in walked if len(d) > len(start)):
                out.append(meta)
        return sorted(out, key=lambda m: _backend.name_sort_key(m.key.name))

    def dirs(self, directory: str) -> list[str]:
        inside = f"{directory}/" if directory else ""
        found = {
            inside + name[len(inside) :].split("/", 1)[0]
            for name in self._objects()
            if name.startswith(inside) and "/" in name[len(inside) :]
        }
        return sorted(found, key=_backend.name_sort_key)

    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str:
        return str(self._backend.put(self._key(name), data, expect=expect))

    def append(self, name: str, data: bytes, mode: int) -> None:
        _backend.append(self._backend, self._key(name), data)

    def delete(self, name: str, expect: str | object) -> bool:
        return bool(self._backend.delete(self._key(name), expect=expect))

    def move(self, src: str, dst: str, overwrite: bool) -> None:
        source, target = self._key(src), self._key(dst)
        if overwrite and self._backend.stat(source) is not None:
            self._backend.delete(target)
        _backend.move(self._backend, source, target)


# ---------------------------------------------------------------------------
# The view
# ---------------------------------------------------------------------------


def _rekeyed(metas: Sequence[Meta], namespace: str, strip: int = 0) -> list[Meta]:
    return [dataclasses.replace(m, key=Key(namespace, m.key.name[strip:])) for m in metas]


class _Pages:
    """The pages of a view (see the module docstring for what a page name is)."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def list(self, prefix: str = "", *, hidden: bool = False) -> list[Meta]:
        """Pages whose name starts with *prefix*, sorted; ``[]`` for a missing directory."""
        engine, _ = self._view._bound("list")
        rule = (_is_hidden_page, _everything) if hidden else (_is_page, _descend_page_dirs)
        return _rekeyed(engine.listing(_checked_prefix(prefix), *rule), _PAGES)

    def read(self, name: str) -> bytes | None:
        """The page's bytes, or ``None`` when there is no such page."""
        _page_name(name)
        return self._view._bound("read")[0].read(name, None)

    def meta(self, name: str) -> Meta | None:
        """What is known about the page, or ``None`` when there is no such page."""
        _page_name(name)
        found = self._view._bound("read")[0].meta(name)
        return None if found is None else _rekeyed([found], _PAGES)[0]

    def put(self, name: str, data: bytes, *, expect: str | None | object = ANY) -> str:
        """Write a page and return its new version (see the module docstring for *expect*)."""
        version = _view_write(self._view, "put", _page_name(name), data, expect=expect)
        assert version is not None
        return version

    def delete(self, name: str, *, expect: str | object = ANY) -> bool:
        """Remove the page; ``False`` when there was none."""
        _page_name(name)
        return self._view._bound("delete")[0].delete(name, expect)


class _Schema:
    """The files under ``_schema/`` of a view, by their name under that directory."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def read(self, name: str) -> bytes | None:
        """The bytes of ``_schema/<name>``, or ``None`` when there is no such file."""
        full = _checked(f"{_SCHEMA_DIR}/{name}" if name else name)
        return self._view._bound("read")[0].read(full, None)

    def list(self, prefix: str = "") -> list[Meta]:
        """Schema files whose name starts with *prefix*, sorted."""
        engine, _ = self._view._bound("list")
        full = f"{_SCHEMA_DIR}/{_checked_prefix(prefix)}"
        return _rekeyed(
            engine.listing(full, _everything, _everything), _SCHEMA, len(_SCHEMA_DIR) + 1
        )


class _Files:
    """Any file of a view by its relative name: ``_``- and ``.``-prefixed, any extension."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def read(self, name: str, max_bytes: int | None = None) -> bytes | None:
        """The file's bytes (at most *max_bytes* of them), or ``None`` when there is none."""
        _checked(name)
        return self._view._bound("read")[0].read(name, max_bytes)

    def meta(self, name: str) -> Meta | None:
        """Version, size and modified time of the file, or ``None`` when there is none."""
        _checked(name)
        return self._view._bound("read")[0].meta(name)

    def stamp(self, name: str) -> Stamp | None:
        """The file's :class:`Stamp`; ``None`` when it is absent or not a regular file."""
        _checked(name)
        return self._view._bound("read")[0].stamp(name)

    def list(
        self, prefix: str = "", *, recursive: bool = True, pattern: str | None = None
    ) -> builtins.list[Meta]:
        """Regular files whose name starts with *prefix*, sorted (see the module docstring)."""
        engine, _ = self._view._bound("list")
        _checked_prefix(prefix)
        base = len(prefix.rpartition("/")[0])
        start = base + 1 if base else 0

        def matches(name: str) -> bool:
            return pattern is None or fnmatch.fnmatchcase(name[start:], pattern)

        return engine.listing(prefix, matches, _everything if recursive else _nothing)

    def dirs(self, prefix: str = "") -> builtins.list[str]:
        """The directories directly inside the directory *prefix*, sorted."""
        directory = prefix.strip("/")
        if directory:
            _checked(directory)
        return self._view._bound("list")[0].dirs(directory)

    def put(
        self,
        name: str,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        mode: int | None = None,
        modified: float | None = None,
    ) -> str:
        """Write the file atomically and return its new version.

        *mode* is the mode of a new file (``0600`` when ``None``; an existing file
        keeps its own); *modified* sets the modified time after the write.
        """
        version = _view_write(
            self._view, "put", _checked(name), data, expect=expect, mode=mode, modified=modified
        )
        assert version is not None
        return version

    def append(self, name: str, data: bytes, *, mode: int = 0o644) -> None:
        """Append *data* exactly as given, durably; a new file takes *mode*."""
        _view_write(self._view, "append", _checked(name), data, mode=mode)

    def delete(self, name: str, *, expect: str | object = ANY) -> bool:
        """Remove the file (or the symlink itself); ``False`` when nothing was there."""
        _checked(name)
        return self._view._bound("delete")[0].delete(name, expect)

    def move(self, src: str, dst: str, *, overwrite: bool = False) -> None:
        """Rename *src* to *dst* inside the view; an existing *dst* is a
        :class:`~athenaeum.storage.backend.ConflictError` unless *overwrite*."""
        _checked(src)
        _view_write(self._view, "move", _checked(dst), src=src, overwrite=overwrite)


def _same_dir(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    """Whether *a* and *b* are the same existing directory, by identity."""
    try:
        first, second = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _refuse_root(root: Path) -> None:
    for what, other in (
        ("the filesystem root", os.sep),
        ("the home directory", os.path.expanduser("~")),
    ):
        if _same_dir(root, other):
            raise local.LocalRefusal(f"a directory view over {what} is refused")
    try:
        cached = paths.is_within_path(root, local.cache_root())
    except paths.PathRefused:
        cached = True  # not provably outside
    if cached:
        raise local.LocalRefusal(
            "a directory view inside the machine-local cache root is refused; "
            "cache files are reached through their registered kinds (storage.local)"
        )


class DirView:
    """Pages, schema files and plain files of one directory (see the module docstring)."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        external_roots: Sequence[str | os.PathLike[str]] = (),
    ) -> None:
        self._root = Path(root)
        _refuse_root(self._root)
        # The text a live facade's roots are matched against; a relative directory is
        # made absolute on each call, since it follows the working directory.
        self._text = os.path.abspath(self._root) if self._root.is_absolute() else None
        self._disk = _Disk(self._root, tuple(os.fspath(p) for p in external_roots))
        self.pages = _Pages(self)
        self.schema = _Schema(self)
        self.files = _Files(self)

    @property
    def root(self) -> Path:
        return self._root

    def _bound(self, op: str) -> tuple[_Engine, Any]:
        """``(engine, caller)`` for one call: the owning facade is asked first, if any."""
        facade = sys.modules.get("athenaeum.storage.facade")
        text = self._text if self._text is not None else os.path.abspath(self._root)
        owner = None if facade is None else facade._owning_location(text)
        if facade is None or owner is None:
            return self._disk, None
        store, location, sub = owner
        caller = store._view_gate(op, location.name)
        if location.root is None:
            layout = location.layout if location.layout is not None else SURFACE_LAYOUT
            return _Memory(location.backend, layout, sub, facade._classify), caller
        if location.adapter.sensitive:
            return _Disk(self._root, self._disk._external, sensitive=True), caller
        return self._disk, caller

    def present(self) -> bool:
        """Whether the directory exists."""
        return self._bound("list")[0].present()

    def exists(self) -> bool:
        """Deprecated alias of :meth:`present` (a name the boundary lint flags)."""
        return self.present()

    def ensure_dir(self, name: str = "") -> bool:
        """Make the directory, or the sub-directory *name*; ``True`` when it was created."""
        if name:
            _checked(name)
        return self._bound("put")[0].ensure_dir(name)

    def remove_empty_dir(self, name: str) -> bool:
        """Remove the sub-directory *name* when it is empty; ``False`` when there is none.

        A directory that holds anything is a
        :class:`~athenaeum.storage.backend.ConflictError`, as on the store facade.
        """
        _checked(name)
        return self._bound("delete")[0].remove_empty_dir(name)


WikiView = DirView


def dir_view(
    root: str | os.PathLike[str],
    *,
    external_roots: Sequence[str | os.PathLike[str]] = (),
) -> DirView:
    """A :class:`DirView` over *root*, which need not exist and registers nothing."""
    return DirView(root, external_roots=external_roots)


def wiki_view(wiki_root: str | os.PathLike[str]) -> DirView:
    """:func:`dir_view` under the name athenaeum#3471 gave it."""
    return dir_view(wiki_root)


# -- one file by its path ------------------------------------------------------


def _file(path: str | os.PathLike[str]) -> tuple[_Files, str]:
    target = Path(path)
    return dir_view(target.parent).files, target.name


def read_file(path: str | os.PathLike[str], max_bytes: int | None = None) -> bytes | None:
    """``dir_view(parent).files.read(name, max_bytes)`` for the file at *path*."""
    files, name = _file(path)
    return files.read(name, max_bytes)


def write_file(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    expect: str | None | object = ANY,
    mode: int | None = None,
) -> str:
    """``dir_view(parent).files.put(name, data, expect=..., mode=...)`` for *path*."""
    files, name = _file(path)
    return files.put(name, data, expect=expect, mode=mode)


def append_file(path: str | os.PathLike[str], data: bytes, *, mode: int = 0o644) -> None:
    """``dir_view(parent).files.append(name, data, mode=...)`` for *path*."""
    files, name = _file(path)
    files.append(name, data, mode=mode)


def remove_file(path: str | os.PathLike[str]) -> bool:
    """``dir_view(parent).files.delete(name)`` for *path*."""
    files, name = _file(path)
    return files.delete(name)
