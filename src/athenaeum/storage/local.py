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
The check runs when an accessor is built and again on every write, so a store
registered after an accessor was created is still enforced. The one gap is a
SQLite connection or a log handler already open: their later writes happen
inside ``sqlite3`` / ``logging``, so they are checked when opened (the handler
also on every emit), not per statement.

Operator override paths: a file kind registered ``overridable`` accepts a full
file path that replaces its cache-relative location while keeping the kind's
private mode and API binding. The caller passes ``override=`` (the value its own
config resolver produced, e.g. ``config.resolve_serve_audit_log``: CLI, env and
yaml tiers already folded) and, when the kind names an ``override_env``,
:mod:`local` reads that variable itself for a caller that has no config. An
explicit ``override`` beats the env var, which beats the cache default. This
module cannot import ``config`` (tier 0), so yaml and CLI tiers stay with the
caller; parity tests pin the env tier to the real resolvers. A blank value at any
tier means unset. The override is a file the operator named: it is created
``0700`` for its parent only when that parent is absent, and an existing parent
is never tightened.

The cache root is resolved here exactly as ``athenaeum.config.resolve_cache_dir``
does: ``argument > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``, ``~``
expanded. A parity test pins the two together.

System lookups (athenaeum#3467), for callers that may import nothing above this
module: :func:`system_file_target` resolves a *named* system file from a small
registered table (so no caller holds the raw path), :func:`which` looks an
executable up on ``PATH``, and :func:`probe` reports whether an operator-supplied
path exists, is a directory or symlink, and where it resolves to. None of them
reads file content, so :func:`probe` does not refuse a store location: an extra
intake root normally sits inside the knowledge root.

Layering: tier 0 foundation. Standard library and :mod:`athenaeum.clock` only.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import importlib.resources
import json
import logging
import os
import shutil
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
from athenaeum.storage import paths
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
    "PathProbe",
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
    "probe",
    "read_config",
    "register_kind",
    "register_store_location",
    "resource",
    "run",
    "secret",
    "sqlite",
    "state",
    "store_locations",
    "system_file_target",
    "temp",
    "which",
    "write_config",
]

#: ``ATHENAEUM_CACHE_DIR`` overrides the default cache root.
_CACHE_ENV = "ATHENAEUM_CACHE_DIR"

#: File tools that :func:`run` refuses: files are reached through the store or a
#: kind, never through a subprocess.
REFUSED_TOOLS: frozenset[str] = frozenset({"git", "cp", "mv", "rm", "tar"})

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC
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
    overridable: bool = False
    override_env: str | None = None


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
    overridable: bool = False,
    override_env: str | None = None,
) -> Kind:
    """Register a kind. Re-registering an identical kind is a no-op.

    *apis* names the accessors the kind may be used through (see :data:`APIS`).
    A relpath may not equal, contain or sit inside another kind's relpath under
    the same anchor. *overridable* lets the accessors take ``override=``, a full
    file path replacing the cache-relative location (file kinds, cache anchor
    only); *override_env* names an environment variable consulted when no
    explicit override is passed, and implies *overridable*.
    """
    if override_env is not None:
        overridable = True
        if not override_env or not override_env.replace("_", "").isalnum():
            raise KindError(f"kind {name!r}: override_env {override_env!r} is not a variable name")
    if overridable and (shape != "file" or anchor != "cache"):
        raise KindError(f"kind {name!r}: only cache file kinds may be overridable")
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
        overridable=overridable,
        override_env=override_env,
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
register_kind(
    "audit_log",
    private=True,
    relpath="remote-audit.jsonl",
    apis=("ledger",),
    override_env="ATHENAEUM_SERVE_AUDIT_LOG",
)
register_kind("access_audit", private=True, relpath="access-audit.jsonl", apis=("ledger",))
register_kind("push_records", private=False, relpath="_push_records.jsonl", apis=("ledger",))
register_kind("push_references", private=False, relpath="_push_references.jsonl", apis=("ledger",))
# ``overridable`` so the ``erasure.key_source.path`` an operator names is accepted
# (athenaeum#3477); the file is still private, and ``_locate`` still refuses a path
# inside a registered store location.
register_kind(
    "erasure_key",
    private=True,
    relpath="_erasure_hmac_key",
    apis=("secret",),
    overridable=True,
)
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

# The remaining machine-local cache files (athenaeum#3445). Private flag = the mode
# the writing code gives the file today (none narrows it; they take the umask),
# except ``witness_hook_errors``, which may carry prompt fragments and so is private
# from here on. Ledgers are JSON-lines appends, states are one JSON document.
#
# Deliberately NOT kinds, with the reason (a test pins this list against a scan of
# the source, so a new unregistered cache file fails):
# - cli_tool_bridge socket: an AF_UNIX socket made inside a private ``mkdtemp``
#   directory (``0700``, socket ``0600``), never under the cache root, so no cache
#   path could name it; ``sun_path`` is capped at 104 bytes, which a cache path under
#   a long home directory can exceed. A kind would need a path it cannot have. Exempt.
# - ``replay.jsonl`` (spend backtest) and the provider ``tools.json`` / ``mcp.json``:
#   files in a ``tempfile`` directory, which :func:`temp` already covers.
# - ``schedule-run.log`` and ``athenaeum-run.log``: live under the home directory
#   (``~/.local/state``, ``~/Library/Logs``), outside the cache root. They need a
#   home anchor, which is a new anchor type and is left to a follow-up.
# - Store-side files (``registry.json``, ``compiled-exempt.json``,
#   ``athenaeum-sync.lock`` and every ``_``-prefixed ledger): they live in the
#   store, which the facade owns.
# - ``disabled`` (kill switch), the ``push_used_scoring`` reports, ``_asof`` and
#   ``1944/`` outputs: text or derived output with no JSON or ledger shape yet.
# The per-installation screened ledger of raw intake (athenaeum#3239): one
# ``<digest>.json`` per knowledge root, at the path it has always had.
register_kind("raw_screened", private=True, relpath="raw-screened", shape="dir", apis=("area",))
register_kind(
    "spend_ledger",
    private=False,
    relpath="spend.jsonl",
    apis=("ledger",),
    override_env="ATHENAEUM_SPEND_LEDGER",
)
register_kind(
    "batch_reservations", private=False, relpath="batch_reservations.jsonl", apis=("ledger",)
)
register_kind("batch_reconcile", private=False, relpath="batch_reconcile.jsonl", apis=("ledger",))
register_kind("run_summary", private=False, relpath="run_summary.jsonl", apis=("ledger",))
register_kind("hook_degradation", private=False, relpath="hook_degradation.jsonl", apis=("ledger",))
register_kind(
    "witness_hook_errors", private=True, relpath="witness_hook_errors.jsonl", apis=("ledger",)
)
_STATE_KINDS: tuple[tuple[str, str], ...] = (
    ("pending_batches", "pending_batches.json"),
    ("decision_notify_state", "decision-notify-state.json"),
    ("push_failure_state", "push_failure_state.json"),
    ("zero_yield_state", "zero_yield_state.json"),
    ("recovery_yield_state", "recovery_yield_state.json"),
    ("import_memory_state", "import_memory_state.json"),
    ("full_rebuild_marker", "full-rebuild-required.json"),
    ("full_compile_stamp", "full-compile-stamp.json"),
    ("ingest_manifest", "ingest-manifest.json"),
    ("reasoning_trigger_stamp", "reasoning-trigger-stamp.json"),
    ("fts5_manifest", "fts5-manifest.json"),
    ("vector_manifest", "vector-manifest.json"),
    ("spend_limit_notice", "spend-limit-notice.json"),
    ("repair_debt_counters", "repair_debt_counters.json"),
    ("store_access_evidence", "store_access_evidence.json"),
)
# The body-address index (athenaeum#3477): a hash of every address in a wiki page
# body, recomputed by ``athenaeum registry`` on each machine, so a private cache file.
register_kind(
    "body_email_index", private=True, relpath="registry-body-emails.json", apis=("state",)
)
for _name, _relpath in _STATE_KINDS:
    register_kind(_name, private=False, relpath=_relpath, apis=("state",))
del _name, _relpath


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
    # Not resolved: containment is decided by identity (paths.is_within_path) every
    # time a location is checked, so a spelling, a symlink or a case alias of it is
    # the same store without comparing any string.
    p = Path(path).expanduser().absolute()
    if p not in _STORE_LOCATIONS:
        _STORE_LOCATIONS.append(p)


def store_locations() -> tuple[Path, ...]:
    """The declared store locations."""
    return tuple(_STORE_LOCATIONS)


def _reset_store_locations() -> None:
    """Forget every declared store location (tests only)."""
    _STORE_LOCATIONS.clear()


def _refuse_in_store(label: str, path: Path) -> None:
    """Refuse when *path* resolves inside a declared store location.

    Called when an accessor is built and again on every write, against the store
    locations declared *now*, so a store registered later is still enforced.
    """
    for store in _STORE_LOCATIONS:
        try:
            inside = paths.is_within_path(path, store)
        except paths.PathRefused:
            # A path the kernel cannot resolve is not provably outside. This holds
            # whether or not the store directory exists yet.
            inside = True
        if inside:
            raise _store_refusal(label)


def _store_refusal(label: str) -> LocalRefusal:
    return LocalRefusal(
        f"{label} would live inside a store location; machine-local kinds "
        "may not share a directory with store content"
    )


def _refuse_dir_in_store(label: str, dir_fd: int) -> None:
    """:func:`_refuse_in_store` for a directory already open: the one a write will use."""
    for store in _STORE_LOCATIONS:
        try:
            store_fd = os.open(store, _DIR_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            continue  # a store that does not exist holds nothing yet
        try:
            inside = paths.is_within(dir_fd, store_fd)
        finally:
            os.close(store_fd)
        if inside:
            raise _store_refusal(label)


def _open_parent(path: Path) -> int:
    """The parent directory of *path*, opened the way the kernel resolves it (links followed)."""
    return os.open(path.parent, _DIR_FLAGS)


def _open_checked(path: Path, flags: int, mode: int, *, guard: str | None) -> int:
    """Open *path*, judging containment on the very directory the open then uses.

    The parent is opened once; a symlinked leaf is chased to the directory that really
    holds the file, that directory is checked against the store locations by identity
    (``guard`` names the kind; only the config kind, which lives in a store, passes
    ``None``), and the file is opened in it with ``O_NOFOLLOW``. Nothing is resolved a
    second time: a leaf swapped for a symlink after the chase is refused, not followed.
    """
    parent_fd = _open_parent(path)
    try:
        try:
            dir_fd, name, owned = paths.chase_leaf(parent_fd, path.name)
        except paths.PathRefused as exc:
            raise LocalRefusal(f"{path}: {exc}") from exc
        try:
            if guard is not None:
                _refuse_dir_in_store(guard, dir_fd)
            try:
                return paths.open_at(name, flags | os.O_NOFOLLOW | _CLOEXEC, mode, dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LocalRefusal(f"{path}: became a symlink while being opened") from exc
                raise
        finally:
            if owned:
                os.close(dir_fd)
    finally:
        os.close(parent_fd)


def _override_path(k: Kind, override: Path | str | None) -> Path | None:
    """The operator override for *k*: explicit argument, else its env var, else ``None``."""
    if override is not None and not k.overridable:
        raise KindError(f"kind {k.name!r} is not overridable")
    for candidate in (override, os.environ.get(k.override_env) if k.override_env else None):
        if candidate is not None and str(candidate).strip():
            # Collapse ``..`` so a path that starts inside the cache root and climbs out
            # of it is anchored where it really is, not tightened above it. Only when the
            # kernel agrees the collapse is the same place: ``a/link/..`` is refused, never
            # collapsed to ``a`` (the check and the writer once disagreed on it).
            try:
                return Path(paths.physical_normalize(Path(candidate).expanduser()))
            except paths.PathRefused as exc:
                raise KindError(f"kind {k.name!r}: override {candidate!s}: {exc}") from exc
    return None


def _locate(
    k: Kind,
    cache_dir: Path | str | None = None,
    root: Path | str | None = None,
    override: Path | str | None = None,
) -> Path:
    if k.anchor == "root":
        if root is None:
            raise KindError(f"kind {k.name!r} is addressed through its store root, not the cache")
        path = Path(root).expanduser() / k.relpath
    else:
        path = _override_path(k, override) or cache_root(cache_dir) / k.relpath
    if k.name != "config":
        _refuse_in_store(f"kind {k.name!r}", path)
    return path


def _anchor(k: Kind, path: Path, cache_dir: Path | str | None) -> Path:
    """The directory below which :func:`_ensure_dir` may create levels: the cache
    root, or, for an override path the operator named, that file's own parent."""
    if k.overridable and not path.is_relative_to(cache_root(cache_dir)):
        return path.parent
    return cache_root(cache_dir)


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
    """Every write path starts here: refuse a store location, then make the directories."""
    _guard(k, path)
    _ensure_dir(path.parent, private=k.private, root=anchor)


def _guard_label(k: Kind) -> str | None:
    """The store-location label of *k*, ``None`` for the config kind (it may live in a store)."""
    return None if k.name == "config" else f"kind {k.name!r}"


def _guard(k: Kind, path: Path) -> None:
    if k.name != "config":
        _refuse_in_store(f"kind {k.name!r}", path)


def _write_atomic(path: Path, data: bytes, *, private: bool, guard: str | None) -> None:
    """Replace *path* atomically. A private file is ``0600``. A non-private file
    keeps the mode it already has (as ``atomic_io`` does); a new one takes the umask.

    *guard* is required: it names the kind for the store-location check made on the
    very directory the write then uses. Only the config kind, which lives in a
    store, passes ``None``."""
    parent_fd = _open_parent(path)
    try:
        if guard is not None:
            _refuse_dir_in_store(guard, parent_fd)
        name = path.name
        keep: int | None = None
        if not private:
            try:
                keep = stat.S_IMODE(os.stat(name, dir_fd=parent_fd).st_mode)
            except FileNotFoundError:
                pass
        tmp = f".{name}.{os.getpid()}.{uuid.uuid4().hex}"
        fd = paths.open_at(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
            _file_mode(private),
            parent_fd,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                if private:
                    os.fchmod(fh.fileno(), _PRIVATE_FILE_MODE)
                elif keep is not None:
                    os.fchmod(fh.fileno(), keep)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(parent_fd)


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
    """An exclusive ``flock`` on a sidecar file, held for a compare-and-swap.

    *guard* is required, as for :func:`_write_atomic`: the lock file is created in the
    kind's directory, so it gets the same store-location check on the directory it is
    opened in.
    """

    def __init__(self, path: Path, private: bool, *, guard: str | None) -> None:
        self._path = path
        self._private = private
        self._guard = guard
        self._fd = -1

    def __enter__(self) -> _FileLock:
        if self._guard is not None:
            _refuse_in_store(self._guard, self._path)
        self._fd = _open_checked(
            self._path, os.O_RDWR | os.O_CREAT, _file_mode(self._private), guard=self._guard
        )
        if self._private:
            os.fchmod(self._fd, _PRIVATE_FILE_MODE)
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
        with _FileLock(
            self._path.with_name(self._path.name + ".lock"),
            self._k.private,
            guard=_guard_label(self._k),
        ):
            if expect is not ANY:
                try:
                    current: str | None = _version(self._path.read_bytes())
                except FileNotFoundError:
                    current = None
                if current != expect:
                    raise VersionConflict(
                        f"state {self._k.name!r}: expected version {expect!r}, found {current!r}"
                    )
            _write_atomic(self._path, data, private=self._k.private, guard=_guard_label(self._k))
        return _version(data)

    def delete(self) -> None:
        """Remove the stored value; a missing value is not an error.

        Serialised with :meth:`put` on the same lock, so a delete is never
        silently overwritten by a compare-and-swap that already passed its check.
        """
        _guard(self._k, self._path)
        if not self._path.parent.is_dir():
            return
        with _FileLock(
            self._path.with_name(self._path.name + ".lock"),
            self._k.private,
            guard=_guard_label(self._k),
        ):
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass


def state(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> State:
    """JSON get/put with compare-and-swap for the file kind *name*."""
    k = _need(name, "state", shape="file", what="state")
    path = _locate(k, cache_dir, override=override)
    return State(k, path, _anchor(k, path, cache_dir))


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
    fd = _open_checked(
        path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k)
    )
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def ledger(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> Ledger:
    """Append-only JSON-lines ledger for the file kind *name*."""
    k = _need(name, "ledger", shape="file", what="ledger")
    path = _locate(k, cache_dir, override=override)
    return Ledger(k, path, _anchor(k, path, cache_dir))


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


def log(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> Log:
    """Text log for the file kind *name*."""
    k = _need(name, "log", shape="file", what="log")
    path = _locate(k, cache_dir, override=override)
    return Log(k, path, _anchor(k, path, cache_dir))


class _GuardedFileHandler(logging.FileHandler):
    """A file handler that re-checks the store locations on every emit."""

    def __init__(self, k: Kind, path: Path) -> None:
        self._kind = k
        super().__init__(path, encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _guard(self._kind, Path(self.baseFilename))
        except LocalRefusal:
            self.handleError(record)
            return
        super().emit(record)


def log_handler(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> logging.Handler:
    """A :class:`logging.FileHandler` on the file kind *name*, mode applied.

    The file exists, with the kind's mode, before the handler opens it.
    """
    k = _need(name, "log", shape="file", what="log_handler")
    path = _locate(k, cache_dir, override=override)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    fd = _open_checked(
        path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k)
    )
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    return _GuardedFileHandler(k, path)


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
        _write_atomic(self._path, bytes(data), private=True, guard=_guard_label(self._k))

    def delete(self) -> None:
        _guard(self._k, self._path)
        try:
            parent_fd = _open_parent(self._path)
        except FileNotFoundError:
            return
        try:
            _refuse_dir_in_store(f"kind {self._k.name!r}", parent_fd)
            try:
                os.unlink(self._path.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        finally:
            os.close(parent_fd)


def secret(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> Secret:
    """Secret bytes for the private file kind *name*."""
    k = _need(name, "secret", shape="file", private=True, what="secret")
    path = _locate(k, cache_dir, override=override)
    return Secret(k, path, _anchor(k, path, cache_dir))


# ---------------------------------------------------------------------------
# sqlite
# ---------------------------------------------------------------------------


def sqlite(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> sqlite3.Connection:
    """A connection to the SQLite file kind *name*, created with the kind's mode.

    The store-location check runs when the connection is opened; statements run
    later inside ``sqlite3`` are not checked.
    """
    k = _need(name, "sqlite", shape="file", what="sqlite")
    path = _locate(k, cache_dir, override=override)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    # The file is created through the checked descriptor; ``sqlite3`` itself can only be
    # handed a path, so it reopens that path (the one window the standard library leaves).
    fd = _open_checked(path, os.O_RDWR | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k))
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    return sqlite3.connect(path)


# ---------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------


def lock(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> AbstractContextManager[object]:
    """An exclusive, blocking ``flock`` on the file kind *name*, as a context manager.

    The kernel drops the lock if the holder dies.
    """
    k = _need(name, "lock", shape="file", what="lock")
    path = _locate(k, cache_dir, override=override)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    return _FileLock(path, k.private, guard=_guard_label(k))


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
        obj = self._object(name)
        _guard(self._k, self._path)
        _ensure_dir(self._path, private=True, root=self._anchor)
        _write_atomic(obj, bytes(data), private=True, guard=_guard_label(self._k))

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
        obj = self._object(name)
        _guard(self._k, self._path)
        try:
            obj.unlink()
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
        obj = self._object(name)
        _refuse_in_store("temp area", obj)
        _write_atomic(obj, bytes(data), private=True, guard="temp area")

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
        _refuse_in_store("export target", self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(self._path, payload, private=False, guard="export target")

    def size(self) -> int:
        """The file's size in bytes, from ``stat``; the file is not read."""
        return self._path.stat().st_size

    def read(self, max_bytes: int | None = None) -> bytes:
        """The file's bytes; with *max_bytes*, at most that many (a bounded read)."""
        if max_bytes is None:
            return self._path.read_bytes()
        with self._path.open("rb") as fh:
            return fh.read(max_bytes)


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
    _write_atomic(path, text.encode("utf-8"), private=False, guard=None)


#: Named system files :func:`system_file_target` may resolve. Callers name the
#: file; only this table holds the path.
_SYSTEM_FILES: Mapping[str, str] = {"localtime": "/etc/localtime"}


def system_file_target(name: str) -> str:
    """The fully resolved target of the registered system file *name* (symlinks followed).

    ``"localtime"`` is ``/etc/localtime``, which is normally a symlink into the zoneinfo
    tree. The file need not exist: like :func:`os.path.realpath`, a dangling or absent
    path resolves to the path itself. An unregistered *name* raises :class:`UnknownKindError`.
    """
    try:
        path = _SYSTEM_FILES[name]
    except KeyError:
        raise UnknownKindError(f"no system file registered under {name!r}") from None
    return os.path.realpath(path)


def which(name: str) -> str | None:
    """Where the executable *name* is, or ``None``.

    A bare name is looked up on ``PATH`` (:func:`shutil.which`). A name that is itself a
    path (relative to the working directory, or absolute) also counts when something
    exists at it, whether or not it is executable, matching how an operator-supplied
    ``..._BIN`` override has always been accepted.
    """
    found = shutil.which(name)
    if found is not None:
        return found
    return name if os.path.exists(name) else None


@dataclass(frozen=True)
class PathProbe:
    """What :func:`probe` found at a path. Nothing is read from it."""

    exists: bool
    is_dir: bool
    is_symlink: bool
    resolved: Path


def probe(path: Path | str) -> PathProbe:
    """Look at an operator-supplied *path* without reading or changing it.

    ``exists`` and ``is_dir`` follow symlinks (a dangling link does not exist); ``is_symlink``
    does not. ``resolved`` is the path with symlinks followed and made absolute, even when
    it does not exist. Store locations are not refused: only metadata is looked at.
    """
    p = Path(path)
    return PathProbe(
        exists=p.exists(),
        is_dir=p.is_dir(),
        is_symlink=p.is_symlink(),
        resolved=p.resolve(),
    )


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
        _guard(self._k, self._path)
        _ensure_dir(self._path, private=self._k.private, root=self._anchor)
        return target(*new_args, **new_kw)


def handoff(name: str, *, cache_dir: Path | str | None = None) -> Handoff:
    """The only way a path reaches code: hand the directory kind *name* to a callable."""
    k = _need(name, "handoff", shape="dir", what="handoff")
    return Handoff(k, _locate(k, cache_dir), cache_root(cache_dir))
