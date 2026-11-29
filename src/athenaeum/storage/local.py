# SPDX-License-Identifier: Apache-2.0
"""The local face of the storage package: typed machine-local data (athenaeum#3236).

Every machine-local file (caches, indexes, logs, secrets, scratch space,
exports, package resources, subprocesses) is reached through one typed API in
this module, and callers hold no raw paths. The one exception is
:func:`handoff`, which gives a third-party callable the directory of a kind
and nothing else.

A *kind* is registered by name (:func:`register_kind`) with a ``private`` flag.
A private kind's files are created ``0600`` and its directories ``0700``, and
the mode is re-applied on every write, so a file created loose by an older
version is tightened on its next touch.

Store content is not machine-local data. A kind's resolved location may not
fall inside a store location (:func:`register_store_location`), except the
``config`` kind, which is ``athenaeum.yaml`` at the root of the store itself.

The cache root is resolved here exactly as ``athenaeum.config.resolve_cache_dir``
does: ``argument > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``, ``~``
expanded. A parity test pins the two together.

Layering: tier 0 foundation. Standard library and :mod:`athenaeum.clock` only.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.resources
import json
import logging
import os
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from athenaeum.clock import now_iso
from athenaeum.storage.backend import ANY

__all__ = [
    "ANY",
    "HANDOFF_PATH",
    "REFUSED_TOOLS",
    "APIS",
    "Area",
    "Export",
    "Kind",
    "KindError",
    "Ledger",
    "Log",
    "LocalRefusal",
    "Secret",
    "State",
    "StateValue",
    "TempArea",
    "UnknownKindError",
    "VersionConflict",
    "area",
    "cache_root",
    "export",
    "handoff",
    "kind",
    "kinds",
    "ledger",
    "log",
    "lock",
    "log_handler",
    "read_config",
    "register_kind",
    "register_store_location",
    "resource",
    "run",
    "secret",
    "sqlite",
    "state",
    "store_locations",
    "temp",
    "write_config",
]

#: ``ATHENAEUM_CACHE_DIR`` overrides the default cache root.
_CACHE_ENV = "ATHENAEUM_CACHE_DIR"

#: File tools that :func:`run` refuses: files are reached through the store or a
#: kind, never through a subprocess.
REFUSED_TOOLS: frozenset[str] = frozenset({"git", "cp", "mv", "rm", "tar"})

_PRIVATE_FILE_MODE = 0o600
_PRIVATE_DIR_MODE = 0o700


class LocalRefusal(Exception):
    """The local face refused a request (shell, file tool, store location)."""


class KindError(LocalRefusal):
    """A kind was used in a way its registration does not allow."""


class UnknownKindError(KindError, KeyError):
    """No kind is registered under the name."""

    def __str__(self) -> str:
        return Exception.__str__(self)


class VersionConflict(Exception):
    """A compare-and-swap ``put`` saw a version other than the one expected."""


class _HandoffPath:
    """Marker type of :data:`HANDOFF_PATH`."""

    def __repr__(self) -> str:
        return "HANDOFF_PATH"

    def _refuse(self, *_: object) -> Any:
        raise TypeError(
            "HANDOFF_PATH is a sentinel for handoff(kind).call(); it is not a path or a string"
        )

    __str__ = __format__ = __fspath__ = _refuse


#: The sentinel :meth:`Handoff.call` replaces with the kind's directory.
HANDOFF_PATH = _HandoffPath()


# ---------------------------------------------------------------------------
# Kinds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    """A registered machine-local kind.

    ``relpath`` is relative to the anchor: the cache root, or, for the
    ``config`` kind, the store root passed to :func:`read_config`. ``shape`` is
    ``"file"`` or ``"dir"``.
    """

    name: str
    private: bool
    relpath: str
    apis: frozenset[str]
    shape: Literal["file", "dir"] = "file"
    anchor: Literal["cache", "root"] = "cache"


#: The accessors a kind may be registered for. Each accessor refuses a kind
#: that was not registered for it.
APIS: frozenset[str] = frozenset(
    {"state", "ledger", "log", "secret", "sqlite", "area", "handoff", "lock", "config"}
)

_KINDS: dict[str, Kind] = {}
_STORE_LOCATIONS: list[Path] = []


def register_kind(
    name: str,
    *,
    private: bool,
    relpath: str,
    apis: Sequence[str],
    shape: Literal["file", "dir"] = "file",
    anchor: Literal["cache", "root"] = "cache",
) -> Kind:
    """Register a kind. Re-registering an identical kind is a no-op.

    *apis* names the accessors the kind may be used through (see :data:`APIS`).
    A relpath may not equal, contain or sit inside another kind's relpath under
    the same anchor.
    """
    if not name or not name.replace("_", "").isalnum():
        raise KindError(f"kind name {name!r} must be letters, digits and underscores")
    if shape not in ("file", "dir") or anchor not in ("cache", "root"):
        raise KindError(f"kind {name!r}: shape/anchor not recognised")
    rel = Path(relpath)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts or "\x00" in relpath:
        raise KindError(
            f"kind {name!r}: relpath {relpath!r} must be relative and stay inside its anchor"
        )
    api_set = frozenset(apis)
    if not api_set or not api_set <= APIS:
        raise KindError(f"kind {name!r}: apis must be a non-empty subset of {sorted(APIS)}")
    new = Kind(
        name=name,
        private=private,
        relpath=relpath,
        apis=api_set,
        shape=shape,
        anchor=anchor,
    )
    existing = _KINDS.get(name)
    if existing is not None and existing != new:
        raise KindError(f"kind {name!r} is already registered differently")
    for other in _KINDS.values():
        if other.name == name or other.anchor != anchor:
            continue
        theirs = Path(other.relpath).parts
        ours = rel.parts
        n = min(len(theirs), len(ours))
        if theirs[:n] == ours[:n]:
            raise KindError(
                f"kind {name!r}: relpath {relpath!r} overlaps kind {other.name!r} "
                f"({other.relpath!r}); one kind may not equal, contain or sit inside another"
            )
    _KINDS[name] = new
    return new


def kind(name: str) -> Kind:
    """Return the registered kind *name*."""
    try:
        return _KINDS[name]
    except KeyError:
        raise UnknownKindError(f"no kind registered as {name!r}") from None


def kinds() -> dict[str, Kind]:
    """A copy of the registry, by name."""
    return dict(_KINDS)


# Kinds that resolve to today's cache paths (no file moves). Private flags follow
# the mode the writing code gives the file today.
register_kind("audit_log", private=True, relpath="remote-audit.jsonl", apis=("ledger",))
register_kind("access_audit", private=True, relpath="access-audit.jsonl", apis=("ledger",))
register_kind("push_records", private=False, relpath="_push_records.jsonl", apis=("ledger",))
register_kind("push_references", private=False, relpath="_push_references.jsonl", apis=("ledger",))
register_kind("erasure_key", private=True, relpath="_erasure_hmac_key", apis=("secret",))
register_kind("config_env", private=True, relpath="config.env", apis=("secret",))
register_kind(
    "auto_memory_manifest", private=False, relpath="auto-memory-manifest.json", apis=("state",)
)
register_kind("wiki_index", private=False, relpath="wiki-index.db", apis=("sqlite",))
register_kind(
    "wiki_dedupe_embeddings",
    private=False,
    relpath="wiki-dedupe-embeddings.sqlite",
    apis=("sqlite",),
)
register_kind("wiki_vectors", private=False, relpath="wiki-vectors", shape="dir", apis=("handoff",))
register_kind(
    "contact_index", private=True, relpath="contact-index", shape="dir", apis=("area", "handoff")
)
register_kind(
    "entity_index", private=True, relpath="entity-index", shape="dir", apis=("area", "handoff")
)
register_kind("vector_write_lock", private=True, relpath=".vector-write.lock", apis=("lock",))
register_kind("config", private=False, relpath="athenaeum.yaml", anchor="root", apis=("config",))


def _unregister_kind(name: str) -> None:
    """Remove a registered kind (tests only)."""
    _KINDS.pop(name, None)


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def cache_root(cache_dir: Path | str | None = None) -> Path:
    """The cache root: ``argument > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``.

    Reproduces ``athenaeum.config.resolve_cache_dir`` exactly (``~`` expanded,
    not resolved). An empty env value counts as unset.
    """
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env = os.environ.get(_CACHE_ENV)
    if env:
        return Path(env).expanduser()
    return (Path("~/.cache") / "athenaeum").expanduser()


def register_store_location(path: Path | str) -> None:
    """Declare *path* a store location: no non-config kind may resolve inside it."""
    p = Path(path).expanduser().resolve()
    if p not in _STORE_LOCATIONS:
        _STORE_LOCATIONS.append(p)


def store_locations() -> tuple[Path, ...]:
    """The declared store locations."""
    return tuple(_STORE_LOCATIONS)


def _reset_store_locations() -> None:
    """Forget every declared store location (tests only)."""
    _STORE_LOCATIONS.clear()


def _locate(k: Kind, cache_dir: Path | str | None = None, root: Path | str | None = None) -> Path:
    if k.anchor == "root":
        if root is None:
            raise KindError(f"kind {k.name!r} is addressed through its store root, not the cache")
        return Path(root).expanduser() / k.relpath
    path = cache_root(cache_dir) / k.relpath
    if k.name != "config":
        resolved = path.resolve()
        for store in _STORE_LOCATIONS:
            if resolved == store or resolved.is_relative_to(store):
                raise LocalRefusal(
                    f"kind {k.name!r} would live inside a store location; machine-local kinds "
                    "may not share a directory with store content"
                )
    return path


def _need(name: str, api: str, *, shape: str, private: bool | None = None, what: str) -> Kind:
    k = kind(name)
    if api not in k.apis:
        raise KindError(f"kind {name!r} is not registered for {api}; it allows {sorted(k.apis)}")
    if k.anchor != "cache":
        raise KindError(f"kind {name!r} is not a cache kind; {what} cannot use it")
    if k.shape != shape:
        raise KindError(f"kind {name!r} is a {k.shape} kind; {what} needs a {shape} kind")
    if private is True and not k.private:
        raise KindError(f"kind {name!r} is not private; {what} requires a private kind")
    return k


# ---------------------------------------------------------------------------
# File mechanics
# ---------------------------------------------------------------------------


def _file_mode(private: bool) -> int:
    return _PRIVATE_FILE_MODE if private else 0o666


def _ensure_dir(directory: Path, *, private: bool, root: Path) -> None:
    """Create *directory*. A private one, and every level between it and *root*,
    is ``0700``. *root* itself is created ``0700`` only when absent and is never
    tightened when it exists: it is shared with non-private kinds."""
    mode = _PRIVATE_DIR_MODE if private else 0o777
    if not root.is_dir():
        root.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    levels: list[Path] = []
    here = directory
    while here != root and root in here.parents:
        levels.append(here)
        here = here.parent
    for level in reversed(levels):
        if not level.is_dir():
            level.mkdir(mode=mode, exist_ok=True)
        if private:
            os.chmod(level, _PRIVATE_DIR_MODE)


def _prepare_file(k: Kind, path: Path, anchor: Path) -> None:
    _ensure_dir(path.parent, private=k.private, root=anchor)


def _write_atomic(path: Path, data: bytes, *, private: bool) -> None:
    """Replace *path* atomically. A private file is ``0600``. A non-private file
    keeps the mode it already has (as ``atomic_io`` does); a new one takes the umask."""
    keep: int | None = None
    if not private:
        try:
            keep = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _file_mode(private))
    try:
        with os.fdopen(fd, "wb") as fh:
            if private:
                os.fchmod(fh.fileno(), _PRIVATE_FILE_MODE)
            elif keep is not None:
                os.fchmod(fh.fileno(), keep)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _tighten(path: Path, private: bool) -> None:
    if private:
        os.chmod(path, _PRIVATE_FILE_MODE)


def _check_name(name: str) -> str:
    if not name or name.startswith(".") or "/" in name or "\\" in name or "\x00" in name:
        raise KindError(
            f"object name {name!r} must be a plain name: no path parts, no leading dot "
            "(dot-prefixed names are the temporary files of an in-flight write)"
        )
    return name


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FileLock:
    """An exclusive ``flock`` on a sidecar file, held for a compare-and-swap."""

    def __init__(self, path: Path, private: bool) -> None:
        self._path = path
        self._private = private
        self._fd = -1

    def __enter__(self) -> _FileLock:
        self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, _file_mode(self._private))
        _tighten(self._path, self._private)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StateValue:
    """A JSON value and the opaque version token it was read at."""

    value: Any
    version: str


class State:
    """JSON state with compare-and-swap, one file per kind."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def get(self) -> StateValue | None:
        """The current value and version, or ``None`` when nothing is stored."""
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        return StateValue(json.loads(data.decode("utf-8")), _version(data))

    def put(self, value: Any, *, expect: str | None | Any) -> str:
        """Store *value*; return its new version.

        ``expect=None`` creates only, a version token swaps only if the stored
        version still matches, and :data:`ANY` overwrites.
        """
        if not (expect is ANY or expect is None or isinstance(expect, str)):
            raise TypeError(
                f"expect must be ANY, None (create-only) or a version string, not {expect!r}"
            )
        data = json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
        _prepare_file(self._k, self._path, self._anchor)
        with _FileLock(self._path.with_name(self._path.name + ".lock"), self._k.private):
            if expect is not ANY:
                try:
                    current: str | None = _version(self._path.read_bytes())
                except FileNotFoundError:
                    current = None
                if current != expect:
                    raise VersionConflict(
                        f"state {self._k.name!r}: expected version {expect!r}, found {current!r}"
                    )
            _write_atomic(self._path, data, private=self._k.private)
        return _version(data)

    def delete(self) -> None:
        """Remove the stored value; a missing value is not an error.

        Serialised with :meth:`put` on the same lock, so a delete is never
        silently overwritten by a compare-and-swap that already passed its check.
        """
        if not self._path.parent.is_dir():
            return
        with _FileLock(self._path.with_name(self._path.name + ".lock"), self._k.private):
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass


def state(name: str, *, cache_dir: Path | str | None = None) -> State:
    """JSON get/put with compare-and-swap for the file kind *name*."""
    k = _need(name, "state", shape="file", what="state")
    return State(k, _locate(k, cache_dir), cache_root(cache_dir))


# ---------------------------------------------------------------------------
# ledger, log, log_handler
# ---------------------------------------------------------------------------


class Ledger:
    """An append-only JSON-lines file."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def append(self, record: Mapping[str, Any]) -> None:
        """Append one record as a single line, fsynced."""
        line = json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n"
        _append_line(self._k, self._path, self._anchor, line)

    def read(self) -> list[dict[str, Any]]:
        """Every record, oldest first; ``[]`` when the ledger does not exist."""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        return [json.loads(row) for row in text.splitlines() if row.strip()]


def _append_line(k: Kind, path: Path, anchor: Path, line: str) -> None:
    _prepare_file(k, path, anchor)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _file_mode(k.private))
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def ledger(name: str, *, cache_dir: Path | str | None = None) -> Ledger:
    """Append-only JSON-lines ledger for the file kind *name*."""
    k = _need(name, "ledger", shape="file", what="ledger")
    return Ledger(k, _locate(k, cache_dir), cache_root(cache_dir))


class Log:
    """An append-only text log; each :meth:`append` is stamped with the UTC time."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def append(self, message: str) -> None:
        stamp = now_iso()
        for row in str(message).splitlines() or [""]:
            _append_line(self._k, self._path, self._anchor, f"{stamp} {row}\n")

    def read_text(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""


def log(name: str, *, cache_dir: Path | str | None = None) -> Log:
    """Text log for the file kind *name*."""
    k = _need(name, "log", shape="file", what="log")
    return Log(k, _locate(k, cache_dir), cache_root(cache_dir))


def log_handler(name: str, *, cache_dir: Path | str | None = None) -> logging.Handler:
    """A :class:`logging.FileHandler` on the file kind *name*, mode applied.

    The file exists, with the kind's mode, before the handler opens it.
    """
    k = _need(name, "log", shape="file", what="log_handler")
    path = _locate(k, cache_dir)
    _prepare_file(k, path, cache_root(cache_dir))
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _file_mode(k.private))
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    return logging.FileHandler(path, encoding="utf-8")


# ---------------------------------------------------------------------------
# secret
# ---------------------------------------------------------------------------


class Secret:
    """Secret bytes in a private file. Never synced, never listed."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def write(self, data: bytes) -> None:
        _prepare_file(self._k, self._path, self._anchor)
        _write_atomic(self._path, bytes(data), private=True)

    def delete(self) -> None:
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass


def secret(name: str, *, cache_dir: Path | str | None = None) -> Secret:
    """Secret bytes for the private file kind *name*."""
    k = _need(name, "secret", shape="file", private=True, what="secret")
    return Secret(k, _locate(k, cache_dir), cache_root(cache_dir))


# ---------------------------------------------------------------------------
# sqlite
# ---------------------------------------------------------------------------


def sqlite(name: str, *, cache_dir: Path | str | None = None) -> sqlite3.Connection:
    """A connection to the SQLite file kind *name*, created with the kind's mode."""
    k = _need(name, "sqlite", shape="file", what="sqlite")
    path = _locate(k, cache_dir)
    _prepare_file(k, path, cache_root(cache_dir))
    fd = os.open(path, os.O_RDWR | os.O_CREAT, _file_mode(k.private))
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    return sqlite3.connect(path)


# ---------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------


def lock(name: str, *, cache_dir: Path | str | None = None) -> AbstractContextManager[object]:
    """An exclusive, blocking ``flock`` on the file kind *name*, as a context manager.

    The kernel drops the lock if the holder dies.
    """
    k = _need(name, "lock", shape="file", what="lock")
    path = _locate(k, cache_dir)
    _prepare_file(k, path, cache_root(cache_dir))
    return _FileLock(path, k.private)


# ---------------------------------------------------------------------------
# area, temp
# ---------------------------------------------------------------------------


class Area:
    """A private directory of named objects: put, read, list, delete."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def _object(self, name: str) -> Path:
        return self._path / _check_name(name)

    def put(self, name: str, data: bytes) -> None:
        _ensure_dir(self._path, private=True, root=self._anchor)
        _write_atomic(self._object(name), bytes(data), private=True)

    def read(self, name: str) -> bytes:
        return self._object(name).read_bytes()

    def list(self) -> list[str]:
        try:
            return sorted(
                p.name for p in self._path.iterdir() if p.is_file() and not p.name.startswith(".")
            )
        except FileNotFoundError:
            return []

    def delete(self, name: str) -> None:
        try:
            self._object(name).unlink()
        except FileNotFoundError:
            pass


def area(name: str, *, cache_dir: Path | str | None = None) -> Area:
    """A private directory of named objects for the directory kind *name*."""
    k = _need(name, "area", shape="dir", private=True, what="area")
    return Area(k, _locate(k, cache_dir), cache_root(cache_dir))


class TempArea:
    """A private scratch directory with put/read by name; removed on close."""

    def __init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory(prefix="athenaeum-")
        os.chmod(self._dir.name, _PRIVATE_DIR_MODE)

    def _object(self, name: str) -> Path:
        return Path(self._dir.name) / _check_name(name)

    def put(self, name: str, data: bytes) -> None:
        _write_atomic(self._object(name), bytes(data), private=True)

    def read(self, name: str) -> bytes:
        return self._object(name).read_bytes()

    def close(self) -> None:
        self._dir.cleanup()

    def __enter__(self) -> TempArea:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def temp() -> TempArea:
    """A scratch area; use as a context manager so it is removed afterwards."""
    return TempArea()


# ---------------------------------------------------------------------------
# export, config, resource
# ---------------------------------------------------------------------------


class Export:
    """A file the user named. Written atomically, with the user's own umask."""

    def __init__(self, user_path: Path | str) -> None:
        self._path = Path(user_path).expanduser()

    def write(self, data: bytes | str) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(self._path, payload, private=False)

    def read(self) -> bytes:
        return self._path.read_bytes()


def export(user_path: Path | str) -> Export:
    """The file the user named, to write an export to or read an import from."""
    return Export(user_path)


def _config_kind() -> Kind:
    k = kind("config")
    if "config" not in k.apis:
        raise KindError("kind 'config' is not registered for config")
    return k


def read_config(root: Path | str) -> str | None:
    """The text of ``athenaeum.yaml`` at the store *root*, or ``None`` if absent."""
    path = _locate(_config_kind(), root=root)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def write_config(root: Path | str, text: str) -> None:
    """Write ``athenaeum.yaml`` at the store *root* atomically."""
    path = _locate(_config_kind(), root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, text.encode("utf-8"), private=False)


def resource(package: str, name: str) -> bytes:
    """The bytes of resource *name* shipped inside *package*."""
    rel = Path(name)
    if not name or rel.is_absolute() or ".." in rel.parts:
        raise KindError(f"resource name {name!r} must be relative and stay inside its package")
    return importlib.resources.files(package).joinpath(name).read_bytes()


# ---------------------------------------------------------------------------
# run, handoff
# ---------------------------------------------------------------------------


#: Shells and ``env`` run any command, so they would carry a refused tool past the check.
_REFUSED_LAUNCHERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "env"})


def _tool_name(argument: object) -> str:
    if isinstance(argument, bytes):
        argument = os.fsdecode(argument)
    if not isinstance(argument, (str, os.PathLike)):
        return ""
    return os.path.basename(os.fsdecode(os.fspath(argument))).lower().removesuffix(".exe")


def run(argv: Sequence[str | os.PathLike[str]], **kw: Any) -> subprocess.CompletedProcess[Any]:
    """The one way to run a subprocess: :func:`subprocess.run` with a vetted argv.

    Refuses ``shell=True``, a string in place of an argument list, an
    ``argv[0]`` that is not a string or path, the file tools ``git``, ``cp``,
    ``mv``, ``rm`` and ``tar`` (files are reached through the store or a kind),
    and the launchers ``sh``, ``bash``, ``zsh`` and ``env``.
    """
    if kw.get("shell"):
        raise LocalRefusal("local.run refuses shell=True; pass an argument list")
    if isinstance(argv, (str, bytes)) or not argv:
        raise LocalRefusal("local.run takes a non-empty argument list, not a string")
    if not isinstance(argv[0], (str, os.PathLike)):
        raise LocalRefusal("local.run needs argv[0] to be a string or path")
    for candidate in (argv[0], kw.get("executable")):
        tool = _tool_name(candidate)
        if tool in REFUSED_TOOLS:
            raise LocalRefusal(
                f"local.run refuses {tool!r}: files are reached through the store or a kind"
            )
        if tool in _REFUSED_LAUNCHERS:
            raise LocalRefusal(f"local.run refuses {tool!r}: it can run any command")
    kw.pop("shell", None)
    return subprocess.run(list(argv), **kw)


def _substitute(value: Any, directory: Path, found: list[int]) -> Any:
    if value is HANDOFF_PATH:
        found[0] += 1
        return directory
    if isinstance(value, tuple):
        items = [_substitute(v, directory, found) for v in value]
        return type(value)(*items) if hasattr(value, "_fields") else type(value)(items)
    if isinstance(value, list):
        return type(value)([_substitute(v, directory, found) for v in value])
    if isinstance(value, defaultdict):
        out = type(value)(value.default_factory)
        for key, v in value.items():
            out[key] = _substitute(v, directory, found)
        return out
    if isinstance(value, dict):
        return type(value)((key, _substitute(v, directory, found)) for key, v in value.items())
    return value


class Handoff:
    """The directory of one kind, handed to a callable that needs a path."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def call(self, target: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """Call *target* with every :data:`HANDOFF_PATH` replaced by the kind's directory.

        The sentinel is replaced at the top level of the arguments and inside
        any list, tuple or dict among them (their types are kept), and refuses
        when there is none. The directory is a :class:`Path`
        and exists, with the kind's mode, when *target* runs.
        """
        found = [0]
        new_args = [_substitute(a, self._path, found) for a in args]
        new_kw = {key: _substitute(v, self._path, found) for key, v in kw.items()}
        if not found[0]:
            raise LocalRefusal("handoff.call needs HANDOFF_PATH in the arguments; none was found")
        _ensure_dir(self._path, private=self._k.private, root=self._anchor)
        return target(*new_args, **new_kw)


def handoff(name: str, *, cache_dir: Path | str | None = None) -> Handoff:
    """The only way a path reaches code: hand the directory kind *name* to a callable."""
    k = _need(name, "handoff", shape="dir", what="handoff")
    return Handoff(k, _locate(k, cache_dir), cache_root(cache_dir))
