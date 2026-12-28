# SPDX-License-Identifier: Apache-2.0
"""The whole-store adapter seam: ``StoreKey``/``ObjectMeta``/``StoreCapabilities``
and the ``Store`` protocol, plus ``FilesystemStore`` (issue athenaeum#976, slice S1
of the whole-store adapter design lock, issue athenaeum#911).

This is the physical layer :mod:`athenaeum.storage` has never had — that module
resolves an entity class to a **surface** (a ``backing_store`` name, a root, and a
corpus policy) and hands back a bare :class:`pathlib.Path`; every caller then
does its own filesystem arithmetic against it. This module generalizes the
*physical* half: a :class:`Store` addresses an object by :class:`StoreKey`
(surface + POSIX-style relative key, never an OS path) and reads/writes bytes
through the protocol, so a future non-filesystem adapter is a second
implementation of this module, not a second front door.

Full rationale: ``docs/extending/whole-store-adapter-design.md`` §6 (the published draft
contract this module implements verbatim from §6.2, plus the §6.1 design
decisions D1-D6). **No existing caller is migrated onto this seam in this
slice** — S2 (athenaeum#977), S3 (athenaeum#978), S4 (athenaeum#979) and S7
(athenaeum#982) do that. ``snapshot`` is implemented for real as of S3
(athenaeum#978) — see :meth:`FilesystemStore.snapshot`. ``lease`` is
implemented for real as of S4 (athenaeum#979) — see :meth:`FilesystemStore.lease`
and :class:`FileLease`. The R3 persistence-class enforcement §5.2 defines is
implemented as of S5 (athenaeum#980) — see :class:`ArtifactDeclaration` and
:data:`ARTIFACT_REGISTRY`.

**The lease primitive and its relationship to** :mod:`athenaeum.storage.runlock`
**(issue athenaeum#979, S4).** The flock + heartbeat + inode-race hardening that
used to live entirely inside :class:`athenaeum.storage.runlock.RunLock` (the CLI's
single-machine mutating-command mutex, issue athenaeum#309/#397/#526/#763) is
MOVED here — :func:`lease_open_fd`, :func:`lease_try_flock`,
:func:`lease_holds_current_inode`, :func:`lease_write_metadata`,
:func:`lease_refresh_heartbeat`, :func:`lease_break_lockfile`, plus the
holder-diagnostic trio :func:`read_holder`/:func:`is_stale`/
:func:`heartbeat_age_seconds` and :func:`_pid_alive` — generalized from
``RunLock``'s hardcoded ``knowledge_root/.athenaeum.lock`` to an arbitrary
``lockfile: Path``, since a lease name is caller-chosen (design note §6.2)
rather than fixed to one CLI convention. :class:`FileLease` (the
``AbstractContextManager[Lease]`` :meth:`FilesystemStore.lease` returns) is
built from exactly these functions — a single non-blocking attempt, with an
optional unconditional ``force`` break, and NO poll loop or
heartbeat-staleness auto-break of its own: those are ``RunLock``-specific
*policy* (the ``wait``/``force``/``break_stale_after``/``warn_stale_after``
knobs its CLI callers configure), layered on top by repeated,
force-escalating calls into this same engine. ``athenaeum.storage.runlock`` imports
these names from here (a normal downward L0→L1-consumer edge — this module
never imports ``athenaeum.storage.runlock`` back, so there is no cycle); see that
module's docstring for the full acquire()/release()/heartbeat() orchestration
that stayed there. Every byte written to the lockfile, every log message, and
every one of ``RunLock``'s existing exceptions/behaviors is unchanged — this
is a relocation of the primitive operations, not a redesign of the lock.

**Published, in part, as of S8 (issue athenaeum#983).** The ``Store`` protocol's
data/error types (:class:`StoreKey`, :class:`ObjectMeta`, :class:`Record`,
:class:`StoreCapabilities`, :class:`Lease`, :class:`Store` itself,
:class:`StoreKeyError`, :class:`StoreConflictError`, :class:`LeaseHeldError`,
:class:`UnknownSurfaceError`) and :class:`FilesystemStore` are now on the
package root's stable ``__all__`` surface (see ``src/athenaeum/__init__.py``
and ``docs/extending/store-contract.md``, the published form of this docstring's §6).
The rest of this module stays internal, same as :mod:`athenaeum.storage` and
:class:`athenaeum.search.SearchBackend`: the S4 lease-primitive internals
(:func:`lease_open_fd` and siblings, :class:`FileLease`), the S5
artifact-registry catalogue (:data:`ARTIFACT_REGISTRY`,
:class:`ArtifactDeclaration`, :data:`PERSISTENCE_CLASSES`,
:data:`OPERATIONAL_SCOPES`), and :func:`append_line_durable` are importable
but not part of the public contract; their signatures may change between
minor releases. The S1 conformance suite for this store lives in the test tree
(``tests/store_conformance_suite.py``, since athenaeum#3225); the published
contract every storage backend must meet is
:mod:`athenaeum.storage.conformance`. Both depend on ``pytest``, a
``dev``-extra-only dependency this always-imported module must not acquire.

Layering: L0/L1 (design note §6.4), and DELIBERATELY LOWER than the design
note's own layering paragraph describes. §6.4 says this module "inherits
storage.py's documented exception ... reach[ing] up to L2 config for adapter
and mapping resolution" and that ``resolve_store_for_class`` therefore lives
here, importing :mod:`athenaeum.storage`. That would create a real edge back
INTO this module from ``storage.py`` (which needs :class:`FilesystemStore` to
implement its side of the wrapper) — and this repo's import-graph guard
(``tests/test_import_graph_acyclic.py``, baseline pinned to ``[]`` since issue
athenaeum#640) counts function-local/deferred imports as graph edges too, so
not even a call-time-deferred import escapes it: any edge in either direction
between two mutually-importing modules is a 2-node SCC, a hard CI-blocking
regression. Concretely this means:

* This module has **no** import of the :mod:`athenaeum.storage` routing
  layer — not even deferred. The one exception is the git backend
  (:mod:`athenaeum.storage.backends.git`, athenaeum#3235), whose own imports
  stop at ``storage.backend`` and ``storage.backends.files``; importing it runs
  the package ``__init__``, which imports nothing at module scope.
  :class:`FilesystemStore` therefore knows nothing about
  ``storage.py``'s adapter/mapping config model; it takes an explicit
  ``roots: Mapping[str, Path]`` (surface name → resolved root) at
  construction instead (see :class:`FilesystemStore`), so surface → root
  resolution is supplied by the caller rather than looked up here.
* ``resolve_store_for_class`` is therefore defined in :mod:`athenaeum.storage`
  (module-level import of THIS module, one direction only — see that
  function's docstring), not here, so there is exactly one implementation
  (D5: "the existing seam is extended, never forked") and no second front
  door.

Only real imports: :mod:`athenaeum.storage.backends.git` for the git operations
the store runs, and :mod:`athenaeum.models` (L1) for
:func:`~athenaeum.models.parse_frontmatter` (``iter_records``' "list + read +
parse" convenience) — all stdlib/yaml-only, so this module stays strictly
import-light: no ``search``, ``librarian``, ``mcp_server``, or third-party
heavy deps (pydantic, anthropic, chromadb). ``tests/test_store_layering.py``
asserts both the import list and the one-directional edge mechanically.
"""

from __future__ import annotations

import os
import re
import socket
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

try:  # pragma: no cover - exercised via monkeypatch in athenaeum.storage.runlock's tests
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore[assignment]

from athenaeum.models import parse_frontmatter
from athenaeum.storage import page_changes
from athenaeum.storage.backends.git import _commit_all, _repo_has_remote
from athenaeum.storage.backends.gitexec import GitTimeoutError, run_git
from athenaeum.storage.paths import PathRefused, append_turn, is_within_path, line_break

# ---------------------------------------------------------------------------
# Atomic whole-file write
# ---------------------------------------------------------------------------


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Atomically replace *path* with *text* via a same-dir temp + ``os.replace``.

    Creates the parent directory if needed. On any failure before the rename,
    the temp file is cleaned up and the original *path* is left untouched.

    When *path* already exists, its permission bits are preserved: ``mkstemp``
    creates the temp file ``0600``, which would otherwise silently narrow the
    target's mode on every rewrite, so we ``chmod`` the temp to match the
    existing target before the rename.
    """
    path = Path(path)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)

    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        pass

    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        # Preserve the target's existing permission bits (mkstemp made us 0600).
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# Shared durable-append primitive (design note §4.6 / §6.2, §2.4; issue
# athenaeum#980, slice S5)
# ---------------------------------------------------------------------------


def append_line_durable(path: Path, line: bytes) -> None:
    """``O_APPEND`` + ``fsync``: append *line* to *path*, creating the parent
    directory and the file itself if needed.

    *line* starts on a new line when the file ends part way through one
    (athenaeum#4219); the bytes already there are left as they are.

    THE single implementation of the primitive design note §2.4 found
    duplicated across "12 modules, no shared implementation" — a plain
    ``O_APPEND`` write of one small record is atomic on local filesystems, so
    a crash can at worst leave a torn TRAILING line (every reader in this
    codebase already tolerates that), never corrupt an already-written
    record. :meth:`FilesystemStore.append` is one caller; every per-module
    ``_append_line``/``_append_jsonl_line``/``_append_ledger_line`` helper
    this slice migrated (issue athenaeum#980 AC3) is another — collapsing
    what used to be 12+ independent copies of this exact body onto one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o644)
    try:
        with append_turn(fd):  # no one else's write is mistaken for a cut-off one
            if size := os.fstat(fd).st_size:
                line = line_break(os.pread(fd, 1, size - 1), line) + line
            view = memoryview(line)
            while view:  # a write may take only part of the line (athenaeum#4219)
                view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class StoreKeyError(ValueError):
    """Raised when a :class:`StoreKey`'s ``key`` is not a valid POSIX-relative key.

    ``key`` must never be an OS path (design note §6.2 D2): no leading ``/``,
    no ``\\``, and no ``.``/``..``/empty path segments, since those all carry
    filesystem-specific meaning a non-filesystem adapter cannot honor.
    """


class StoreConflictError(RuntimeError):
    """Raised when a ``put``/``delete`` compare-and-swap precondition (``expect=``)
    is not met.

    Not named by the design note's contract text, which specifies the CAS
    *semantics* (§2.5: ``put(..., expect=None)`` is exclusive create; §6.2 D3:
    versions are opaque tokens compared for equality) without naming an
    exception type. This is S1's conservative fill: one exception type, raised
    by both ``put`` and ``delete`` on any precondition mismatch, on both
    implementations in this slice.
    """


class LeaseHeldError(RuntimeError):
    """Raised by :class:`FileLease`/:meth:`FilesystemStore.lease` when a lease
    cannot be acquired non-blocking and ``force`` was not requested (issue
    athenaeum#979, S4).

    Carries the same holder metadata as :class:`athenaeum.storage.runlock.LockHeld`
    (``holder``, parsed by :func:`read_holder`) without being that class —
    this module cannot import :mod:`athenaeum.storage.runlock` (see the module
    docstring's layering note), so ``RunLock`` catches this at its own call
    site and re-raises its own ``LockHeld`` for its callers, unchanged.
    """

    def __init__(self, name: str, holder: dict[str, str] | None = None) -> None:
        self.name = name
        self.holder = holder or {}
        super().__init__(
            f"lease {name!r} is held"
            + (f" by {self.holder}" if self.holder else " (no holder metadata)")
        )


class StoreCapabilityError(RuntimeError):
    """Raised when an operation needs a capability the target surface does not
    declare (design note §4.4 R1 / §4.5 R2, issue athenaeum#2615).

    The case it exists for: a destructive operation (``delete``, or the source
    side of a ``move``) on a surface that is neither ``versioned`` (so the
    change is recoverable from git) nor ``purgeable`` (so erasure is the
    point). Doing it anyway would be the silent, unrecoverable delete R1
    forbids, so the store refuses, loudly (D6).
    """


class ReadOnlySurfaceError(StoreCapabilityError):
    """Raised when a write is attempted on a surface declared ``read_only``
    (athenaeum#2621).

    A read-only surface is a mount of content this install consumes but never
    changes (a shared git clone). Every write path refuses it, loudly, through
    this one named error. Re-exported by :mod:`athenaeum.storage`, which also
    owns the path-based guard (:func:`athenaeum.storage.require_writable_path`)
    for the writers that write through a ``Path`` rather than the store.
    """


class UnknownSurfaceError(KeyError):
    """Raised by :class:`FilesystemStore` for a ``StoreKey.surface`` absent
    from the ``roots`` mapping it was constructed with.

    The store contract itself has no concept of "known surfaces" — that is
    entirely up to whatever builds a :class:`FilesystemStore`'s ``roots``
    mapping (e.g. :func:`athenaeum.storage.resolve_store_for_class`, which
    resolves it from ``storage.mapping``/``storage.adapters`` and raises its
    own :class:`athenaeum.storage.StorageConfigError` earlier, at *class*
    resolution time, before a :class:`FilesystemStore` even exists). This is
    the later, *surface*-resolution-time counterpart for a ``StoreKey`` whose
    surface was never in the roots this store was given — not part of the
    design note's §6.2 contract text, and a local, honest substitute for a
    silent ``KeyError`` (this module has no import of :mod:`athenaeum.storage`
    to reuse that module's error type — see the module docstring's layering
    note).
    """


# ---------------------------------------------------------------------------
# Core value types (design note §6.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StoreKey:
    """A surface plus a POSIX-style relative key (design note §6.2 D2).

    ``surface`` is a storage-adapter surface name (an
    :class:`athenaeum.storage.StorageAdapter.name`, e.g.
    ``"wiki-markdown-embedded"`` or ``"excluded"``) — never an on-disk root.
    ``key`` is validated at construction so an OS path can never masquerade as
    a key.
    """

    surface: str
    key: str

    def __post_init__(self) -> None:
        _validate_relative_key(self.key)


def _validate_relative_key(key: str) -> None:
    if not key or key.startswith("/") or "\\" in key:
        raise StoreKeyError(
            f"invalid StoreKey.key {key!r}: must be a non-empty POSIX-relative key"
        )
    if any(segment in ("", ".", "..") for segment in key.split("/")):
        raise StoreKeyError(
            f"invalid StoreKey.key {key!r}: no empty, '.', or '..' path segments"
        )


@dataclass(frozen=True)
class ObjectMeta:
    """Listing metadata for one object — the unit :func:`Store.iter_meta` yields.

    ``version`` is an opaque token (design note §6.2 D3): compared for
    equality only, never parsed, never assumed to be a timestamp (§3.5 P2).
    """

    key: StoreKey
    version: str
    size: int


@dataclass(frozen=True)
class Record:
    """One decoded object: its metadata plus parsed frontmatter and body.

    Referenced by :func:`Store.iter_records`'s signature in design note §6.2
    but not itself defined there — the contract's prose is explicit about what
    it collapses ("``iter_meta`` + ``read_many`` + ``parse_frontmatter`` is
    what nearly every caller does", §6.2), so this is S1's conservative
    reading of that sentence into a concrete shape rather than invented scope.
    """

    meta: ObjectMeta
    frontmatter: dict[str, Any]
    body: str


@dataclass(frozen=True)
class Lease:
    """A held lease, returned (as a context manager value) by ``Store.lease()``.

    Referenced by :func:`Store.lease`'s signature in design note §6.2 but not
    itself defined there, for the same reason as :class:`Record`. ``token`` is
    the ISO-8601 acquire timestamp on :class:`FilesystemStore` (S4,
    athenaeum#979) — opaque per D3, like every other version/token this module
    hands out; do not parse it as a timestamp.
    """

    name: str
    token: str


# ---------------------------------------------------------------------------
# Lease primitive internals (design note §6.2 ``lease``; issue athenaeum#979,
# slice S4). MOVED (not copied) from ``athenaeum.storage.runlock.RunLock`` — the
# flock-open, flock-attempt, inode-race guard, and lockfile metadata read/write
# bodies are exactly what backed ``RunLock.acquire``/``release``/``heartbeat``
# before this slice, generalized from a hardcoded ``knowledge_root/.athenaeum.lock``
# to an arbitrary ``lockfile: Path`` (see the module docstring's "lease
# primitive" section for the full relationship to ``athenaeum.storage.runlock``, which
# imports every name below and supplies its own wait/force/staleness POLICY on
# top of them — none of that policy is duplicated here).
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    """True if *pid* names a live process on this machine."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but owned by another user — still a live process.
        return True
    except OSError:
        return False
    return True


def _parse_iso_age_seconds(iso_ts: str | None) -> float | None:
    """Age in seconds of an ISO-8601 timestamp, or ``None`` if unparseable."""
    if not iso_ts:
        return None
    try:
        then = datetime.fromisoformat(iso_ts)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds()


def read_holder(lockfile: Path) -> dict[str, str] | None:
    """Parse the ``key: value`` holder metadata from *lockfile*.

    Returns ``None`` when the file is absent or carries no parseable metadata.
    """
    try:
        text = lockfile.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    holder: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            holder[key.strip()] = value.strip()
    return holder or None


def is_stale(lockfile: Path) -> bool:
    """True if *lockfile* names a PID that is no longer alive.

    Diagnostic only — the kernel already released a dead holder's ``flock``,
    so this does not gate anything here; see ``athenaeum.storage.runlock``'s module
    docstring ("Reading a residual lockfile") for the full reasoning this was
    moved from verbatim.
    """
    holder = read_holder(lockfile)
    if not holder:
        return False
    pid_raw = holder.get("pid")
    if not pid_raw:
        return False
    try:
        pid = int(pid_raw)
    except ValueError:
        return False
    return not _pid_alive(pid)


def heartbeat_age_seconds(lockfile: Path) -> float | None:
    """Age in seconds of the holder's effective heartbeat.

    Prefers the ``heartbeat:`` line; falls back to ``timestamp:`` when absent
    (lockfiles written before the heartbeat field existed).
    """
    holder = read_holder(lockfile)
    if not holder:
        return None
    iso_ts = holder.get("heartbeat") or holder.get("timestamp")
    return _parse_iso_age_seconds(iso_ts)


def lease_open_fd(lockfile: Path) -> int:
    """Open (creating if absent) the fd a lease attempt ``flock``s."""
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    return os.open(lockfile, os.O_RDWR | os.O_CREAT, 0o644)


def lease_try_flock(fd: int) -> bool:
    """Non-blocking ``flock`` attempt on *fd*; ``True`` on success."""
    assert fcntl is not None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def lease_holds_current_inode(fd: int, lockfile: Path) -> bool:
    """True if *fd* refers to the inode currently at *lockfile*.

    After a break (``force=True``) unlinks and re-creates the lockfile, a
    descriptor opened *before* the break refers to an orphan inode: ``flock``
    on it still succeeds (nothing holds the orphan), but any metadata written
    lands in a file no longer at the lock path, so two holders could each
    believe they hold the lease on two different inodes (issue athenaeum#526,
    finding M6). Comparing ``fstat``/``stat`` ``st_ino`` catches that. Any
    ``OSError`` (e.g. the lockfile was unlinked mid-check) means the
    descriptor is not the current inode.
    """
    try:
        return os.fstat(fd).st_ino == os.stat(lockfile).st_ino
    except OSError:
        return False


#: Longest holder command recorded in a lockfile (athenaeum#3362).
_HOLDER_COMMAND_MAX = 120

#: Every character ``str.splitlines()`` (what :func:`read_holder` uses) splits
#: on, the other control characters, and the bidi / zero-width format
#: characters: replaced by a space in anything recorded, so a token can never
#: start a new ``key: value`` line or visually disguise one.
_LINE_UNSAFE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)

#: The only parts of a dash-leading token that are ever recorded: a long flag
#: name, or one single-letter short flag. Nothing else of the token is kept.
_FLAG_NAME = re.compile(r"--[A-Za-z][A-Za-z0-9-]*|-[A-Za-z]")

#: Top-level command words the recorded command may name. Registered once by
#: the CLI entry point from its command table (:func:`register_known_commands`),
#: so this module keeps no hand-maintained list and imports nothing above it.
_known_commands: frozenset[str] = frozenset()


def register_known_commands(names: Iterable[str]) -> None:
    """Tell :func:`holder_command` which words are athenaeum subcommands."""
    global _known_commands
    _known_commands = frozenset(names)


def holder_command(argv: list[str] | None = None) -> str:
    """One-line, secret-free description of the process taking a lock.

    Records exactly three things: the program's basename (the last non-empty
    path component of ``argv[0]``); the first token that is a registered
    athenaeum top-level command (a flag may precede it, so ``athenaeum
    --verbose run --wait 5`` records ``run``); and flag NAMES matched by
    pattern. From a dash-leading token only the part matching
    ``--[A-Za-z][A-Za-z0-9-]*`` (a long flag name; ``--token:abc`` gives
    ``--token``) or exactly one letter after a single dash (``-pS3cret`` gives
    ``-p``) is kept; a token that does not start with a valid flag name (``-5``,
    ``-----BEGIN``, ``--``) records nothing, and a bare ``--`` stops processing
    (everything after it is positional data). A token following a flag is
    treated like any other token, so ``--name --secret`` records two flag
    names. Never recorded: a flag value, a positional argument, or any word
    that is not a registered command. Control, line-separator, bidi and
    zero-width characters are replaced by a space, and the whole is cut to
    :data:`_HOLDER_COMMAND_MAX` characters. Never raises: any failure, or a
    non-string ``argv`` element (skipped), yields at worst an empty string, so
    recording a holder can never wedge a lock acquire.
    """
    try:
        args = [a for a in (sys.argv if argv is None else argv) if isinstance(a, str)]
        if not args:
            return ""
        program = os.path.basename(args[0].rstrip("/\\")) or args[0]
        parts = [program]
        command_found = False
        for token in args[1:]:
            if token == "--":
                break
            if token.startswith("-"):
                match = _FLAG_NAME.match(token)
                if match:
                    parts.append(match.group(0))
            elif not command_found and token in _known_commands:
                command_found = True
                parts.insert(1, token)
        text = _LINE_UNSAFE.sub(" ", " ".join(parts))
        if len(text) > _HOLDER_COMMAND_MAX:
            text = text[: _HOLDER_COMMAND_MAX - 3] + "..."
        return text
    except Exception:  # noqa: BLE001 - diagnostics must never break a lock acquire
        return ""


def _holder_lines() -> str:
    """The ``command:`` / ``label:`` lockfile lines (athenaeum#3362).

    ``label`` is the caller label already used to attribute a run
    (``ATHENAEUM_RUN_TYPE``), omitted when unset.
    """
    lines = f"command: {holder_command()}\n"
    label = " ".join(os.environ.get("ATHENAEUM_RUN_TYPE", "").split())[:60]
    if label:
        lines += f"label: {label}\n"
    return lines


def lease_write_metadata(fd: int) -> str:
    """Truncate *fd* and write this holder's diagnostics. Returns the ISO-8601
    acquire timestamp written (also the ``timestamp:`` line's value)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = (
        f"pid: {os.getpid()}\n"
        f"timestamp: {now_iso}\n"
        f"host: {socket.gethostname()}\n"
        f"heartbeat: {now_iso}\n" + _holder_lines()
    )
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, payload.encode("utf-8", errors="replace"))
    os.fsync(fd)
    return now_iso


def lease_refresh_heartbeat(fd: int, acquired_at: str) -> None:
    """Rewrite only the ``heartbeat:`` line on *fd*, keeping ``pid``/``timestamp``/
    ``host`` (``timestamp`` pinned to *acquired_at*, the original acquire time).

    **Never shrinks the file, and never calls ``ftruncate`` (issue
    athenaeum#2229).** The previous implementation did ``ftruncate(fd, 0)``
    then ``write(payload)``, which opens a window where a contending reader
    with no flock (:func:`read_holder`, used to render a ``LockHeld``
    message) can land between the truncate and the write and see an empty
    file. Writing the new payload before any size change closes that
    specific window, but is not sufficient on its own: the ISO-8601
    ``heartbeat`` timestamp occasionally drops its fractional-second suffix
    when the microsecond happens to be exactly 0, so a later payload can be a
    few bytes SHORTER than what is already on disk. Overwriting in place
    with a shorter buffer leaves the old tail (bytes beyond the new
    payload's length) on disk until something truncates it off, so a
    truncate-after-write reopens the identical kind of window, just for the
    tail: a reader could land in it and see ``new_prefix + old_tail``, which
    is exactly as malformed as the all-empty case.

    So instead of ever truncating, a payload shorter than the file's
    CURRENT on-disk size is padded with trailing blank lines up to that
    size before the single ``os.write`` call. ``read_holder``'s line parser
    only treats a line with a ``:`` as a key/value pair, so trailing blank
    lines are inert and the lockfile format (the ``key: value`` lines
    themselves) is unaffected. A payload longer than the current size needs
    no special handling: ``os.write`` past the current end-of-file extends
    the file as part of the same call. Either way there is exactly one
    ``os.write`` and the file's size never decreases, so a reader's
    ``read_text()`` always lands either entirely before it (complete OLD
    payload, possibly with OLD padding) or entirely after it (complete NEW
    payload, possibly with NEW padding) — never a mix. This relies on a
    single small (well under one page) ``os.write`` being atomic with
    respect to a concurrent whole-file read on a local filesystem, the same
    assumption the issue's own suggested fix ("write the new content first")
    already makes.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = (
        f"pid: {os.getpid()}\n"
        f"timestamp: {acquired_at}\n"
        f"host: {socket.gethostname()}\n"
        f"heartbeat: {now_iso}\n" + _holder_lines()
    )
    data = payload.encode("utf-8", errors="replace")
    os.lseek(fd, 0, os.SEEK_SET)
    current_size = os.fstat(fd).st_size
    if len(data) < current_size:
        data += b"\n" * (current_size - len(data))
    written = os.write(fd, data)
    if written != len(data):
        # A SHORT write (ENOSPC is the realistic cause) would leave exactly the
        # `new_prefix + old_tail` state the single-write design exists to make
        # impossible, so it must be loud rather than silently persisted. Not
        # retried: a second write would itself be a second window.
        raise OSError(
            f"partial heartbeat write: {written} of {len(data)} bytes "
            "reached the lockfile"
        )
    os.fsync(fd)


def lease_break_lockfile(lockfile: Path) -> None:
    """Unlink *lockfile* so a fresh ``flock`` inode can be acquired.

    No-op (not an error) when already absent.
    """
    try:
        os.unlink(lockfile)
    except FileNotFoundError:
        pass


class FileLease:
    """The concrete ``AbstractContextManager[Lease]`` :meth:`FilesystemStore.lease`
    returns (issue athenaeum#979, S4).

    A single acquire attempt per instance: non-blocking, with an optional
    unconditional ``force`` break first. No poll loop and no
    heartbeat-staleness auto-break — those are ``athenaeum.storage.runlock.RunLock``'s
    policy, layered on top by calling this repeatedly (see the module
    docstring). Raises :class:`LeaseHeldError` from ``__enter__`` when
    contended. ``fd`` is exposed (read-only, set only while held) so a caller
    that needs the raw descriptor — ``RunLock`` mirrors it onto its own
    ``_fd`` for its existing test-observable surface — can get it without
    reaching into a private attribute.
    """

    def __init__(self, lockfile: Path, *, force: bool = False) -> None:
        self._lockfile = lockfile
        self._force = force
        self._fd: int | None = None
        self._acquired_at: str | None = None
        self._prior: bytes | None = None

    @property
    def fd(self) -> int | None:
        return self._fd

    def __enter__(self) -> Lease:
        if fcntl is None:
            raise RuntimeError(
                "FilesystemStore.lease() requires POSIX fcntl; unavailable on "
                "this platform"
            )
        if self._try_claim():
            return Lease(name=self._lockfile.name, token=self._acquired_at or "")
        if self._force and self._try_claim(force=True):
            return Lease(name=self._lockfile.name, token=self._acquired_at or "")
        raise LeaseHeldError(self._lockfile.name, read_holder(self._lockfile))

    def _try_claim(self, *, force: bool = False) -> bool:
        """One open+flock(+inode-check) attempt; optionally break first.

        Returns ``True`` (and sets ``self._fd``/``self._acquired_at``) only
        when this instance now genuinely holds the CURRENT inode's ``flock``.
        Any failure closes its own fd before returning ``False`` — never
        leaks a descriptor.
        """
        if force:
            lease_break_lockfile(self._lockfile)
        fd = lease_open_fd(self._lockfile)
        if lease_try_flock(fd) and lease_holds_current_inode(fd, self._lockfile):
            self._fd = fd
            self._prior = os.pread(fd, 65536, 0)
            self._acquired_at = lease_write_metadata(fd)
            return True
        os.close(fd)
        return False

    def restore_metadata(self) -> None:
        """Put back the metadata this claim found (a caller that took the kernel lock but
        then could not take the rest, so it never became the holder).

        The claim wrote this process's own pid and a fresh heartbeat straight away, so a
        contender never reads the previous holder's stale heartbeat while this lock is
        held. The old content goes back in one write, padded with blank lines to the
        current size rather than truncated (:func:`lease_refresh_heartbeat` explains why a
        reader must never see a shorter file mid-write).
        """
        fd, prior = self._fd, self._prior
        if fd is None or prior is None:
            return
        size = os.fstat(fd).st_size
        data = prior + b"\n" * max(0, size - len(prior))
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.fsync(fd)

    def heartbeat(self) -> None:
        """Refresh the lockfile's ``heartbeat`` line. No-op when not held."""
        if self._fd is None:
            return
        lease_refresh_heartbeat(self._fd, self._acquired_at or "")

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


#: The artifact registry moved to :mod:`athenaeum.storage.registry` (athenaeum#3240).
#: These names resolve there on first use, so importing this module stays light and
#: every importer of the old names keeps working.
_REGISTRY_NAMES = frozenset(
    {"ARTIFACT_REGISTRY", "ArtifactDeclaration", "OPERATIONAL_SCOPES", "PERSISTENCE_CLASSES"}
)


def __getattr__(name: str) -> Any:
    if name in _REGISTRY_NAMES:
        import importlib

        return getattr(importlib.import_module("athenaeum.storage.registry"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class StoreCapabilities:
    """What a :class:`Store` (really: one of its surfaces) declares it can do.

    Declared, not probed (design note §6.1 D4): a caller checks a flag before
    relying on the capability rather than trying the operation and catching a
    failure. There is no path escape hatch: a caller that needs a location
    derives it from the roots it already holds.
    """

    classes: frozenset[str]
    operational_scopes: frozenset[str]
    versioned: bool
    purgeable: bool
    compare_and_swap: bool
    leases: bool
    append: bool
    bulk_list: bool
    bulk_read: bool
    cheap_local_scan: bool
    # Multi-writer sync (athenaeum#2931, design note federation-multi-writer-sync
    # §3.3): the store is versioned by git AND has a remote, so several installs
    # may each write it and be integrated by a merge commit. ``has_remote`` is
    # the fact the invariant needs; it is declared alongside, never inferred.
    has_remote: bool = False
    multi_writer: bool = False
    # The DECLARED history setting (athenaeum#3160): ``"git"`` or ``"none"``.
    # Distinct from ``versioned``, which stays a fact about the location (is it
    # in fact a git working tree). ``"none"`` says the operator chose plain
    # files; ``git`` with ``versioned=False`` says the repository is missing.
    history: str = "git"

    def __post_init__(self) -> None:
        if self.multi_writer and not (self.versioned and self.has_remote):
            raise ValueError(
                "multi_writer requires a store that is versioned by git and has a remote "
                f"(versioned={self.versioned}, has_remote={self.has_remote})"
            )

    @property
    def declares_no_history(self) -> bool:
        """True when the operator declared ``history: none`` (athenaeum#3164).

        The one predicate the destructive paths share: under a declared
        ``none`` there is no restore point by choice, so a retirement proceeds
        as a plain removal. Branches on the DECLARED value, never on whether a
        ``.git`` exists; under ``git`` the ``versioned`` fact still decides.
        """
        return self.history == "none"


_NO_RESTORE_POINT_NOTED: set[tuple[str, str]] = set()


def note_no_restore_point(logger: Any, knowledge_root: Path, what: str) -> None:
    """Log, once per process (one CLI run), that *what* is removed with no restore point."""
    key = (str(knowledge_root), what)
    if key in _NO_RESTORE_POINT_NOTED:
        return
    _NO_RESTORE_POINT_NOTED.add(key)
    logger.info(
        "%s: storage.history is none at %s: removing with no restore point "
        "(nothing can be restored)",
        what,
        knowledge_root,
    )


# ---------------------------------------------------------------------------
# The protocol (design note §6.2, transcribed verbatim)
# ---------------------------------------------------------------------------


@runtime_checkable
class Store(Protocol):
    """The whole-store adapter protocol (design note §6.2).

    D1: the unit is a record, not a path — ``iter_records`` fuses list + read
    + parse into one iteration. D2: keys, not paths. D3: versions are opaque
    tokens. D4: capabilities are declared, per surface, and checked. D6: fail
    closed, loudly — every implementation raises rather than degrading
    silently on a precondition mismatch or an unsupported capability.
    """

    capabilities: StoreCapabilities

    # --- reads ---------------------------------------------------------
    def read(self, key: StoreKey) -> bytes: ...

    def read_many(self, keys: Sequence[StoreKey]) -> Mapping[StoreKey, bytes]: ...

    def iter_meta(self, surface: str, prefix: str = "") -> Iterator[ObjectMeta]: ...

    def iter_records(self, surface: str, prefix: str = "") -> Iterator[Record]: ...

    # --- writes ----------------------------------------------------------
    def put(self, key: StoreKey, data: bytes, *, expect: str | None = None) -> str: ...

    def append(self, key: StoreKey, line: bytes) -> None: ...

    def delete(self, key: StoreKey, *, expect: str | None = None) -> bool: ...

    def move(self, src: StoreKey, dst: StoreKey) -> None: ...

    # --- recoverability (R1) --------------------------------------------
    def snapshot(self, label: str) -> str | None: ...

    # --- concurrency -----------------------------------------------------
    def lease(self, name: str, ttl_seconds: float) -> AbstractContextManager[Lease]: ...

    # --- lifecycle ---------------------------------------------------------
    def bootstrap(self) -> None: ...


# ---------------------------------------------------------------------------
# FilesystemStore
# ---------------------------------------------------------------------------




class FilesystemStore:
    """``Store`` over :mod:`athenaeum.storage.filestore` + :mod:`pathlib` (issue athenaeum#976).

    One instance can address every surface *roots* names, rooted wherever
    *roots* says — not one instance per surface. ``StoreKey.surface`` picks
    the surface per call, matching the protocol's "keys carry surface" shape
    (design note §6.2 D2).

    *roots* is an explicit ``{surface_name: absolute_root}`` mapping supplied
    by the caller — this class has NO knowledge of
    :mod:`athenaeum.storage`'s adapter/mapping config model (see the module
    docstring's layering note: that import would cycle back from
    ``storage.py``). :func:`athenaeum.storage.resolve_store_for_class` is the
    caller that builds *roots* from real config, one entry per configured
    adapter, each resolved via
    :meth:`athenaeum.storage.StorageAdapter.resolve_root`. A ``StoreKey``
    naming a surface absent from *roots* raises :class:`UnknownSurfaceError`
    (fail-closed — D6).

    ``versioned`` (design note §4.4 R1, wired in S3, athenaeum#978): ``True``
    iff ``knowledge_root/.git`` exists at construction time — the same
    precondition ``librarian.git_snapshot`` checked before this slice moved
    its body onto :meth:`snapshot`, now expressed as a declared capability
    rather than an ad-hoc check duplicated at every destructive call site. A
    caller that needs a fresh read re-constructs the store (e.g. via
    :func:`athenaeum.storage.resolve_store_for_class`) rather than expecting
    this instance to notice a ``git init`` that happened after it was built —
    consistent with D4 ("declared, not probed"): the declaration is a
    snapshot-in-time of the adapter's capability, not a live re-check on every
    access. ``leases`` is ``True`` unconditionally as of S4 (athenaeum#979) —
    see :meth:`lease` and :class:`FileLease`. Every capability this slice's
    conformance suite exercises is now real: ``compare_and_swap``, ``append``,
    ``bulk_list``, ``bulk_read``, ``cheap_local_scan``, ``leases``.

    Text-only in this slice: ``put``/``append`` route through
    :func:`athenaeum.storage.filestore.atomic_write_text`, which is str-based (design
    note §6.4: "``FilesystemStore`` is implementable without weakening
    the atomic-write primitive's L0 rule ... it needs no change to serve as
    ``put``'s implementation"). *data*/*line* are therefore decoded as UTF-8
    before the write, matching every existing store artifact
    (markdown/JSONL); a caller writing non-UTF-8 bytes gets an honest
    ``UnicodeDecodeError`` rather than a silently truncated write.
    """

    def __init__(
        self,
        knowledge_root: Path,
        roots: Mapping[str, Path],
        *,
        non_purgeable_surfaces: Collection[str] = (),
        read_only_surfaces: Collection[str] = (),
        history: str = "git",
        surface_history: Mapping[str, str] | None = None,
        write_gate: Callable[[str], str | None] | None = None,
    ) -> None:
        self._knowledge_root = Path(knowledge_root)
        # Declared history (athenaeum#3160): the installation's, plus any
        # per-surface override. Under ``none`` nothing here runs git to commit.
        self._history = history
        self._surface_history = dict(surface_history or {})
        self._roots = dict(roots)
        # Surfaces whose adapter declares ``purgeable: false`` (R2, athenaeum#2615).
        # Empty by default, so every surface keeps the store-level
        # ``purgeable=True`` it always had.
        self._non_purgeable = frozenset(non_purgeable_surfaces)
        # Surfaces whose adapter declares ``read_only: true`` (athenaeum#2621):
        # every mutating method refuses a key on one of these.
        self._read_only = frozenset(read_only_surfaces)
        # Asked only when a mutating method runs (never on a read): returns a
        # refusal reason for a surface whose store declaration does not grant
        # this install compile (access S3, athenaeum#2988), else ``None``.
        self._write_gate = write_gate
        _versioned = (self._knowledge_root / ".git").exists()
        _has_remote = _versioned and _repo_has_remote(self._knowledge_root)
        self.capabilities = StoreCapabilities(
            classes=__getattr__("PERSISTENCE_CLASSES"),
            operational_scopes=__getattr__("OPERATIONAL_SCOPES"),
            # design note §4.4 R1 / issue athenaeum#978 (S3): declared from
            # whether *knowledge_root* is actually a git working tree, so a
            # Tier-A/Tier-B caller gating on this flag gets the identical
            # refusal the old ad-hoc ``(knowledge_root / ".git").exists()``
            # check gave — just expressed as a capability instead of a
            # duplicated filesystem probe.
            versioned=_versioned,
            has_remote=_has_remote,
            multi_writer=_versioned and _has_remote,
            history=history,
            purgeable=True,
            compare_and_swap=True,
            leases=True,  # S4 (athenaeum#979): FileLease over flock, see .lease()
            append=True,
            bulk_list=True,
            bulk_read=True,
            cheap_local_scan=True,
        )

    # -- per-surface capabilities (design note §4.5 R2, athenaeum#2615) ----

    def _surface_repo(self, surface: str) -> Path | None:
        """The git working-tree root that holds *surface*'s own root, or ``None``.

        Found by walking up from the surface root (or its nearest existing
        ancestor) to the first directory containing ``.git``. Two guards keep
        this from ever picking a repository the deployment did not mean:
        the knowledge root's own repo is returned as-is, and a repo that is a
        STRICT ANCESTOR of the knowledge root while the knowledge root is not
        itself a repo is ignored (an unrelated repo higher up the tree must
        never be treated as this store's, or ``snapshot`` would ``git add -A``
        it). Raises :class:`UnknownSurfaceError` for an unknown *surface*.
        """
        root = self._root_for_surface(surface)
        probe = root
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        found: Path | None = None
        for candidate in (probe, *probe.parents):
            if (candidate / ".git").exists():
                found = candidate
                break
        if found is None:
            return None
        knowledge = self._knowledge_root
        if found == knowledge:
            return found
        # ``found`` is a strict ancestor of the knowledge root when the knowledge
        # root lies inside it (decided by identity, athenaeum#3505).
        try:
            strict_ancestor = is_within_path(knowledge, found)
        except (PathRefused, OSError):
            strict_ancestor = False
        if strict_ancestor:
            return None
        return found

    def surface_repo(self, surface: str) -> Path | None:
        """Public form of :meth:`_surface_repo` (athenaeum#2620)."""
        return self._surface_repo(surface)

    def history_for(self, surface: str) -> str:
        """The declared history of *surface*: its own override, else the installation's."""
        return self._surface_history.get(surface, self._history)

    def capabilities_for(self, surface: str) -> StoreCapabilities:
        """The capability profile of *surface* (design note §4.5 R2).

        ``versioned`` is true only when the surface's OWN root sits inside a
        git working tree; ``purgeable`` is true unless the surface's adapter
        declared otherwise. Every other flag is the store-level value. The
        store-level :attr:`capabilities` stays the default-surface (knowledge
        root) profile, unchanged, so existing callers keep working.
        ``has_remote`` and ``multi_writer`` follow the surface's own repository.
        """
        repo = self._surface_repo(surface)
        has_remote = repo is not None and _repo_has_remote(repo)
        return replace(
            self.capabilities,
            versioned=repo is not None,
            has_remote=has_remote,
            multi_writer=has_remote,
            history=self.history_for(surface),
            purgeable=surface not in self._non_purgeable,
        )

    def versioned_surface_repos(self) -> dict[Path, tuple[str, ...]]:
        """``{git working-tree root: surfaces held in it}`` for every versioned
        surface, in stable (sorted) order."""
        grouped: dict[Path, list[str]] = {}
        for surface in sorted(self._roots):
            repo = self._surface_repo(surface)
            if repo is not None:
                grouped.setdefault(repo, []).append(surface)
        return {repo: tuple(names) for repo, names in grouped.items()}

    def own_repo_surfaces(self) -> dict[Path, tuple[str, ...]]:
        """The versioned surfaces that live in a git repository OTHER than the
        knowledge root's — the ones the run must pull and push on their own."""
        return {
            repo: names
            for repo, names in self.versioned_surface_repos().items()
            if repo != self._knowledge_root
        }

    def push_repos(self) -> dict[Path, tuple[str, ...]]:
        """:meth:`sync_repos` minus repositories held only by read-only surfaces.

        What the post-run push iterates (athenaeum#2621): a read-only mount is
        pulled but never pushed.
        """
        return {
            repo: names
            for repo, names in self.sync_repos().items()
            if not all(name in self._read_only for name in names)
        }

    def read_only_pull_repos(self) -> dict[Path, tuple[str, ...]]:
        """:meth:`sync_repos` narrowed to repositories held only by read-only
        surfaces: the mounts pulled before every index build (athenaeum#2621)."""
        return {
            repo: names
            for repo, names in self.sync_repos().items()
            if all(name in self._read_only for name in names)
        }

    def sync_repos(self) -> dict[Path, tuple[str, ...]]:
        """:meth:`own_repo_surfaces` narrowed to repos that have a remote."""
        return {
            repo: names
            for repo, names in self.own_repo_surfaces().items()
            if _repo_has_remote(repo)
        }

    def _require_writable(self, surface: str, op: str) -> None:
        if surface in self._read_only:
            raise ReadOnlySurfaceError(
                f"{op} refused on surface {surface!r}: it is declared read_only "
                "(a shared mount this install never writes)"
            )
        if self._write_gate is not None:
            reason = self._write_gate(surface)
            if reason:
                raise ReadOnlySurfaceError(f"{op} refused on surface {surface!r}: {reason}")

    def read_only_surfaces(self) -> frozenset[str]:
        """The surfaces this store refuses to write (athenaeum#2621)."""
        return self._read_only

    def _require_destructive_ok(self, surface: str, op: str) -> None:
        caps = self.capabilities_for(surface)
        if caps.declares_no_history:
            return  # the operator accepted that nothing can be restored (athenaeum#3164)
        if not caps.versioned and not caps.purgeable:
            raise StoreCapabilityError(
                f"{op} refused on surface {surface!r}: it is neither versioned "
                "(recoverable from git) nor purgeable (erasure is its point), so "
                "the change would be unrecoverable (design note §4.4 R1)"
            )

    # -- path / version resolution --------------------------------------

    def _root_for_surface(self, surface: str) -> Path:
        try:
            return self._roots[surface]
        except KeyError:
            raise UnknownSurfaceError(
                f"store operation on unknown surface {surface!r}; known surfaces: "
                f"{sorted(self._roots)}"
            ) from None

    def _path_for(self, key: StoreKey) -> Path:
        return self._root_for_surface(key.surface) / key.key

    def path_of(self, key: StoreKey) -> Path:
        """Where *key* lives on disk: the surface's root joined with the key.

        Purely lexical: it reads no file, so it names a location whether or not an
        object is there. It raises :class:`UnknownSurfaceError` for a surface this
        store was not built with.
        """
        return self._path_for(key)

    @staticmethod
    def _version_for(path: Path) -> str | None:
        """``mtime_ns:size`` (design note §3.5 P2) — ``None`` when *path* is absent."""
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return f"{info.st_mtime_ns}:{info.st_size}"

    # -- reads ------------------------------------------------------------

    def read(self, key: StoreKey) -> bytes:
        return self._path_for(key).read_bytes()

    def read_many(self, keys: Sequence[StoreKey]) -> Mapping[StoreKey, bytes]:
        """Missing keys are silently omitted (design note §6.3: "no ``exists()``")."""
        out: dict[StoreKey, bytes] = {}
        for key in keys:
            try:
                out[key] = self._path_for(key).read_bytes()
            except FileNotFoundError:
                continue
        return out

    def iter_meta(self, surface: str, prefix: str = "") -> Iterator[ObjectMeta]:
        root = self._root_for_surface(surface)
        if not root.exists():
            return
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            # A surface rooted at a git repository's top level (athenaeum#2615)
            # must not list git's own metadata as stored objects.
            if ".git" in path.relative_to(root).parts:
                continue
            if not rel.startswith(prefix):
                continue
            info = path.stat()
            yield ObjectMeta(
                key=StoreKey(surface=surface, key=rel),
                version=f"{info.st_mtime_ns}:{info.st_size}",
                size=info.st_size,
            )

    def meta_of(self, key: StoreKey) -> ObjectMeta | None:
        """What :meth:`iter_meta` says of the one object *key*, without listing."""
        path = self._root_for_surface(key.surface) / key.key
        if not path.is_file():
            return None
        info = path.stat()
        version = f"{info.st_mtime_ns}:{info.st_size}"
        return ObjectMeta(key=key, version=version, size=info.st_size)

    def iter_records(self, surface: str, prefix: str = "") -> Iterator[Record]:
        for meta in self.iter_meta(surface, prefix):
            frontmatter, body = parse_frontmatter(self.read(meta.key).decode("utf-8"))
            yield Record(meta=meta, frontmatter=frontmatter, body=body)

    # -- writes -------------------------------------------------------------

    def put(self, key: StoreKey, data: bytes, *, expect: str | None = None) -> str:
        """Compare-and-swap write (design note §6.2 D3, §2.5).

        ``expect=None`` is exclusive create — it refuses when *key* already
        exists (design note §2.5: "a compare-and-swap against 'no existing
        version' *is* exclusive create"). ``expect=<token>`` refuses unless
        the current version equals *expect* exactly.
        """
        self._require_writable(key.surface, "put")
        path = self._path_for(key)
        current = self._version_for(path)
        if expect is None:
            if current is not None:
                raise StoreConflictError(
                    f"put({key.surface}:{key.key}, expect=None) refused: object "
                    "already exists (expect=None is exclusive create)"
                )
        elif current != expect:
            raise StoreConflictError(
                f"put({key.surface}:{key.key}, expect={expect!r}) refused: "
                f"current version is {current!r}"
            )
        page_changes.note(path.name)
        atomic_write_text(path, data.decode("utf-8"))
        new_version = self._version_for(path)
        if new_version is None:  # pragma: no cover - defensive, atomic_write_text just wrote it
            raise RuntimeError(f"put({key.surface}:{key.key}) succeeded but the object vanished")
        return new_version

    def append(self, key: StoreKey, line: bytes) -> None:
        """``O_APPEND`` + ``fsync`` (design note §4.6 / §6.2) via
        :func:`append_line_durable` — the primitive the 12 duplicated
        per-module ledger writers §2.4 counts collapse onto."""
        self._require_writable(key.surface, "append")
        append_line_durable(self._path_for(key), line)

    def delete(self, key: StoreKey, *, expect: str | None = None) -> bool:
        """``expect=None`` deletes unconditionally (``False`` if already absent,
        matching "no ``exists()``", §6.3); ``expect=<token>`` is a CAS delete."""
        self._require_writable(key.surface, "delete")
        self._require_destructive_ok(key.surface, "delete")
        path = self._path_for(key)
        current = self._version_for(path)
        if current is None:
            if expect is not None:
                raise StoreConflictError(
                    f"delete({key.surface}:{key.key}, expect={expect!r}) refused: "
                    "object does not exist"
                )
            return False
        if expect is not None and current != expect:
            raise StoreConflictError(
                f"delete({key.surface}:{key.key}, expect={expect!r}) refused: "
                f"current version is {current!r}"
            )
        page_changes.note(path.name)
        path.unlink()
        return True

    def move(self, src: StoreKey, dst: StoreKey) -> None:
        """A key change (design note §6.3: "no directory concept... quarantine's
        'move it so the walk stops finding it' is rewritten as a key change").

        Refuses rather than clobbering when *dst* already exists — the design
        note leaves ``move``'s overwrite behavior unstated, and D6 ("fail
        closed, loudly") is the conservative default absent an explicit
        ``expect=`` parameter on this method.
        """
        self._require_writable(src.surface, "move")
        self._require_writable(dst.surface, "move")
        self._require_destructive_ok(src.surface, "move")
        src_path = self._path_for(src)
        dst_path = self._path_for(dst)
        if not src_path.exists():
            raise FileNotFoundError(f"move source {src.surface}:{src.key} does not exist")
        if dst_path.exists():
            raise StoreConflictError(f"move destination {dst.surface}:{dst.key} already exists")
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        page_changes.note(src_path.name)
        page_changes.note(dst_path.name)
        os.replace(src_path, dst_path)

    # -- recoverability / concurrency / lifecycle ------------------------

    def snapshot(self, label: str) -> str | None:
        """Stage every change under ``knowledge_root`` and commit if there is
        anything staged (design note §4.4 R1; issue athenaeum#978, slice S3).

        MOVED (not copied) from ``librarian.git_snapshot``
        (``librarian.py:492-518`` prior to this slice) — same three
        ``subprocess`` calls (``git status --porcelain`` / ``git add -A`` /
        ``git commit -m``), now against ``self._knowledge_root`` instead of a
        passed-in ``knowledge_root`` argument. ``librarian.py`` no longer
        defines ``git_snapshot`` at all; every former call site now goes
        through this method (the storage boundary lint,
        ``tests/storage_wave/test_storage_boundary.py``, fails on a git call outside
        ``athenaeum.storage``).

        Returns the new commit SHA (``git rev-parse HEAD``) on a real commit,
        or ``None`` when there was nothing to commit — a legitimate outcome
        under the protocol's ``str | None`` return type, not a failure. A
        caller that has already checked ``capabilities.versioned`` (``True``
        only when ``knowledge_root/.git`` existed at construction, see
        ``__init__``) will not hit the "no ``.git``" branch below in normal
        operation; the check is kept anyway as the same defensive fail-closed
        posture ``git_snapshot`` always had, in case ``.git`` is removed
        out-of-band between construction and this call.
        """
        sha = None if self._history == "none" else _commit_all(self._knowledge_root, label)
        # R2 (athenaeum#2615): a surface that is its own git repository is a
        # restore point of its own. Committed here so every existing caller
        # gets it for free; the return value stays the knowledge root's SHA.
        for repo, surfaces in self.own_repo_surfaces().items():
            if all(name in self._read_only for name in surfaces):
                continue  # a read-only mount is never committed into (athenaeum#2621)
            if all(self.history_for(name) == "none" for name in surfaces):
                continue  # declared plain files: no git call (athenaeum#3160)
            _commit_all(repo, label)
        return sha

    def snapshot_surfaces(self, label: str) -> dict[str, str]:
        """Commit every versioned surface that has changes; return one restore
        point (commit SHA) per such surface (athenaeum#2615).

        Surfaces that share a repository share a commit and so a SHA. A
        versioned surface with nothing to commit is absent from the result.
        A failing ``git commit`` raises (never silently skipped).
        """
        points: dict[str, str] = {}
        for repo, surfaces in self.versioned_surface_repos().items():
            if all(name in self._read_only for name in surfaces):
                continue
            if all(self.history_for(name) == "none" for name in surfaces):
                continue  # declared plain files: no git call (athenaeum#3160)
            sha = _commit_all(repo, label)
            if sha is not None:
                for surface in surfaces:
                    points[surface] = sha
        return points

    def uncommitted_paths(self, paths: Sequence[Path]) -> list[Path]:
        """Return the subset of *paths* ``git status --porcelain`` reports as
        having any local change (modified, staged, or untracked) under
        ``knowledge_root`` (issue athenaeum#1944).

        Sibling of :meth:`snapshot` — same ``git status --porcelain``
        primitive this class already owns, scoped to specific paths rather
        than the whole tree, for a caller (``athenaeum subject-population
        --apply``) that must refuse to write a page with uncommitted local
        changes rather than silently mixing its own edit into them. Returns
        every element of *paths* unchanged (fails CLOSED, never silently
        clean) when ``knowledge_root`` is not a git repository, or the
        ``git`` invocation itself fails to run at all.
        """
        knowledge_root = self._knowledge_root
        existing = [p for p in paths if Path(p).exists()]
        if not existing:
            return []
        if not (knowledge_root / ".git").exists():
            return list(existing)

        try:
            result = run_git(
                knowledge_root,
                "status",
                "--porcelain",
                "-z",
                "--",
                *[str(p) for p in existing],
                check=False,
                text=True,
            )
        except (OSError, GitTimeoutError):
            return list(existing)
        if result.returncode != 0:
            return list(existing)

        dirty: set[Path] = set()
        # Porcelain v1 with ``-z``: NUL-separated records, each "XY " + path,
        # and a rename/copy emits the ORIGINAL path as its own following
        # record (destination first, which is the one that matters here).
        #
        # ``-z`` rather than the newline format on purpose. Under the default
        # ``core.quotePath=true``, plain ``--porcelain`` renders any path with
        # non-ASCII bytes or shell-special characters as a C-quoted,
        # backslash-escaped literal (``"caf\303\251.md"``). That literal does
        # not match the real filename, so a dirty page would read CLEAN and
        # this guard would fail OPEN -- the exact opposite of the fail-closed
        # contract the docstring above states, on precisely the accented and
        # punctuated page names a knowledge wiki is full of. ``-z`` never
        # quotes or escapes, so there is nothing to unescape and no
        # ``core.quotePath`` dependency. It also removes the newline format's
        # other ambiguity: a filename may legitimately begin or end with a
        # space, which the old ``.strip()`` silently corrupted.
        records = result.stdout.split("\0")
        index = 0
        while index < len(records):
            record = records[index]
            index += 1
            if not record:
                continue
            status, rel = record[:2], record[3:]
            if "R" in status or "C" in status:
                index += 1  # skip the rename/copy source path record
            if not rel:
                continue
            dirty.add((knowledge_root / rel).resolve())
        return [p for p in existing if Path(p).resolve() in dirty]

    def lease(
        self, name: str, ttl_seconds: float, *, force: bool = False
    ) -> AbstractContextManager[Lease]:
        """A ``flock``-backed lease at ``knowledge_root/name`` (design note
        §6.2; issue athenaeum#979, S4) — a single non-blocking attempt.

        ``ttl_seconds`` is accepted for protocol conformance and is not used
        by this adapter: the kernel already releases ``flock`` the instant a
        holder's process dies, which is a stronger guarantee than any
        application-level timer could give, so there is nothing here for a
        TTL to add (§4.6: "mapping onto flock for the filesystem adapter and
        onto a lease row / conditional put elsewhere" — this is the "onto
        flock" half; a database/lease-row adapter is where ``ttl_seconds``
        does real work, since IT has no kernel to release anything on death —
        see ``tests/store_fakes.py``'s ``InMemoryStore.lease`` for that other
        half). ``force`` is additive keyword-only surface beyond the
        ``Store`` protocol's two positional parameters (harmless to a
        ``runtime_checkable`` ``Protocol``, which checks attribute presence,
        not exact signatures) — :class:`athenaeum.storage.runlock.RunLock` is the
        caller that uses it, to implement its own ``--force``/auto-break
        policy on top of this one primitive (see the module docstring).
        Raises :class:`LeaseHeldError` when contended and ``force`` is not
        set (or the forced break still loses the race to another holder).
        """
        return FileLease(self._knowledge_root / name, force=force)

    def bootstrap(self) -> None:
        """Create *knowledge_root* if absent. Non-destructive, matching
        ``mkdir(parents=True, exist_ok=True)`` — never touches existing content.
        ``athenaeum init``'s ``git init`` step is not part of this slice."""
        self._knowledge_root.mkdir(parents=True, exist_ok=True)


# ``resolve_store_for_class`` is defined in :mod:`athenaeum.storage`, not
# here — see this module's docstring ("Layering") for why: this module has
# no import of ``athenaeum.storage``, so the class → surface → roots
# resolution that function needs (``storage.available_adapters`` /
# ``storage.resolve_adapter_for_class``) can only live on that side of the
# one-directional edge without creating a 2-node import-graph SCC.
