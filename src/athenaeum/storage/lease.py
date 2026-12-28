# SPDX-License-Identifier: Apache-2.0
"""Leases over compare-and-swap, with a fence and in-process re-entry (athenaeum#3238).

A lease is one object, ``journal:lease/<name>``, holding ``holder``, ``fence`` and
``expires`` (the emulation in :mod:`athenaeum.storage.backend`, or a backend's native
``lease``). The ``journal`` namespace is outside history: the git backend maps it
inside the git directory, and :func:`backend_for_root` gives a plain files location
the same place (``.athenaeum/journal``, or ``<git dir>/athenaeum/journal`` when the
root is a repository, so the two agree on one record).

* **Fence.** Every takeover, and every acquisition after a release, raises the
  fence by one (a release expires the record, it does not delete it). Mutating calls
  made under a lease pass its fence (:meth:`LeaseHandle.fenced_put`); a backend that
  declares ``fenced_writes`` refuses a stale one atomically. On a compare-and-swap-only
  backend a paused holder can still write, but only over the version it expected.
* **Re-entry.** A process holds a lease once, whichever object asked: a later ask in
  the same process through another object (a ``store.lease("run")`` inside a
  :class:`~athenaeum.storage.runlock.RunLock`, or the other way round) joins it and the real
  release happens when the last one lets go. Two objects of the *same* kind (two
  ``RunLock`` instances) are not the same holder and still exclude each other.
* **Guarded leases.** :class:`~athenaeum.storage.runlock.RunLock` and
  :mod:`athenaeum.storage.sync_lease` keep their kernel ``flock`` (which the kernel drops the
  instant a holder dies) and hand it in as the *guard*. The guard is the
  authority over a record left by another guarded holder, so a crashed holder never
  blocks its successor until the TTL runs out; it is never allowed to take a record
  held by a plain (unguarded) lease, so the two kinds still exclude each other.
* **Two named leases, two meanings.** ``run`` means one run at a time (the
  :class:`~athenaeum.storage.runlock.RunLock`); ``txn`` is short and covers one transaction
  commit, one journal recovery or one vault sweep, so a commit never needs ``run`` and
  never fails because a run is in progress. ``store.lease(name, wait=...)`` retries a
  held lease with backoff for a bounded time (``txn`` waits up to 30 seconds by
  default). Every hold is renewed from a daemon thread until it is released, and a hold
  whose renewal finds it taken over reports ``lost``. (Design decision of the
  athenaeum#3238 review.)
* **Recovery.** A lease acquired fresh (not joined) runs the *recover* hook it is given,
  which replays journals whose owner no longer holds its lease
  (:func:`athenaeum.storage.txn.recover`).

* **Threads.** A hold belongs to the *process* (and the location, and the lease name),
  never to a thread: ``store.lease("x")`` from two threads of one process joins one hold,
  with one fence, one record and one renewal thread, and the real release happens when the
  last of them lets go. A thread that joins while another thread's *recover* hook is still
  running does not wait for it; what keeps it from overlapping the replay is the process
  write barrier (:func:`athenaeum.storage.txn.write_barrier`), which recovery, every commit
  and every sweep take, so a joined thread's commit starts after the replay ends. Code that
  needs mutual exclusion *between threads* takes its own :class:`threading.Lock`; a lease
  excludes other processes (and other kinds of holder), not other threads.
* **Dead holders.** A holder whose process died on this machine is taken over at once; one
  on another machine or in another container is held until its record expires. "On this
  machine" means the holder name carries this host's *identity*
  (:func:`local_identity`: the boot id and, on Linux, the pid namespace) as well as its
  hostname and pid. Two containers sharing a hostname (host networking) and a bind-mounted
  root have different pid namespaces, so neither can take the other's live pid for a dead
  one; a holder written without an identity (an older version, or a platform that cannot
  name one) is never proven gone and is held until its record expires.
* **Live holders.** A holder that is still running on this machine is *not* taken over when
  its record runs out: a laptop that slept, a stopped process or a starved renewal thread
  misses renewals without having let go, and goes on writing when it resumes. The holder name
  also carries the process's start time (:func:`_process_start`), so a pid that now belongs
  to another process is not taken for the holder; such a record, like one from an older
  version, is held until it expires. The TTL therefore decides only about a holder nobody
  here can look at (another machine, another container). When a holder resumes and nobody took
  its record, the next renewal revives it under the same fence. Until then a fenced write
  still refuses an expired record.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum.clock import now_epoch
from athenaeum.storage import backend as _b
from athenaeum.storage.backend import (
    ANY,
    Backend,
    ConflictError,
    Key,
    Lease,
    LeaseHeldError,
    LeaseLostError,
)
from athenaeum.storage.backends.files import FilesBackend, NamespaceLayout

__all__ = [
    "DEFAULT_TTL_SECONDS",
    "GUARDED_PREFIX",
    "JOURNAL",
    "LEASE_PREFIX",
    "LeaseHandle",
    "JournalTransitionRefused",
    "acquire",
    "backend_for_git_dir",
    "backend_for_root",
    "discard_migration_staging",
    "lease_key",
    "legacy_journal_backend",
    "local_identity",
    "owner_still_holds",
    "peek",
    "scope_for_root",
    "with_journal",
]

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: the thread lock alone serializes
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

#: The namespace for the backend's own bookkeeping: leases and transaction journals.
JOURNAL = "journal"
#: A lease named ``run`` is the object ``journal:lease/run``.
LEASE_PREFIX = "lease/"
#: Time to live of a lease taken without one given (the holder renews it).
DEFAULT_TTL_SECONDS = 900.0
#: Holder prefix of a lease backed by a kernel lock the caller already holds.
GUARDED_PREFIX = "guarded"

_FILES_JOURNAL_DIRECTORY = ".athenaeum/journal"
_GIT_JOURNAL_DIRECTORY = "athenaeum/journal"
_PROCESS_TOKEN = uuid.uuid4().hex[:8]
#: Separates the process token from the process start time in a holder name.
_START_MARK = ".s"


def lease_key(name: str) -> Key:
    """The key of the lease object called *name*."""
    return Key(JOURNAL, f"{LEASE_PREFIX}{name}")


def canonical_name(backend: Backend, name: str) -> str:
    """*name* as the lease object stores it, or *name* when no such object exists yet.

    On a case-folding volume ``Run`` and ``run`` are one file; the backend reports the
    spelling it stores in ``Meta.key``, so the process-wide hold table and the lease
    record agree on one name per file.
    """
    meta = backend.stat(lease_key(name))
    if meta is not None and meta.key.name.startswith(LEASE_PREFIX):
        return meta.key.name[len(LEASE_PREFIX) :]
    return name


def with_journal(layout: Any, directory: str = _FILES_JOURNAL_DIRECTORY) -> dict[str, Any]:
    """*layout* plus the ``journal`` namespace (a files location needs it for leases)."""
    merged = dict(layout)
    merged.setdefault(JOURNAL, NamespaceLayout(directory))
    return merged


def _git_dir_of(root: Path) -> Path | None:
    dot = root / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        try:
            text = dot.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            target = Path(text[len("gitdir:") :].strip())
            return target if target.is_absolute() else (root / target).resolve()
    return None


def scope_for_root(root: Path | str) -> str:
    """The in-process identity of the location at *root*."""
    return os.path.realpath(os.fspath(root))


def backend_for_root(root: Path | str) -> Backend:
    """A backend holding only the journal of the location at *root*.

    The same place the facade's backend for that location keeps its journal, so a
    :class:`~athenaeum.storage.runlock.RunLock` and ``store.lease("run")`` share one record.
    """
    path = Path(root)
    git = _git_dir_of(path)
    if git is not None:
        _adopt_legacy_journal(path, git)
        return FilesBackend(git, {JOURNAL: NamespaceLayout(_GIT_JOURNAL_DIRECTORY)})
    return FilesBackend(path, {JOURNAL: NamespaceLayout(_FILES_JOURNAL_DIRECTORY)})


class JournalTransitionRefused(_b.BackendError):
    """The journal of a root that became a git repository cannot be carried over yet."""


_ADOPT_LOCK = threading.Lock()
_STAGING_DIRECTORY = "migrating"


def _fsync_path(path: Path) -> None:
    """fsync a file or a directory (the latter so a new directory entry is durable)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _move_without_clobbering(source: Path, dest: Path, staging: Path) -> None:
    """Move *source* to *dest* unless *dest* exists (it then stays and *source* is dropped).

    Copied to *staging*, fsynced, linked into place and the directory fsynced before the
    source goes, so a reader listing the journal never sees a half-written object and a
    power loss never leaves a zero-length destination with the source already gone.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    temp = staging / f"{os.getpid()}-{uuid.uuid4().hex}"
    try:
        shutil.copy2(source, temp)
        _fsync_path(temp)
        try:
            os.link(temp, dest)
        except FileExistsError:
            pass
        _fsync_path(dest.parent)
    finally:
        temp.unlink(missing_ok=True)
    source.unlink(missing_ok=True)


@contextmanager
def _migration_lock(git: Path) -> Iterator[None]:
    """Serialize the journal move across threads *and* processes (a flock in the git dir)."""
    with _ADOPT_LOCK:
        directory = git / "athenaeum"
        directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(directory, os.O_RDONLY)  # flock on the directory itself: no lock file
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing drops the flock


def _clear_staging(git: Path) -> None:
    """Delete migration leftovers. Every staged file is a copy of one still in the old
    location (the source goes only after the copy is linked), so none is ever needed, and
    one must not outlive an erase."""
    staging = git / "athenaeum" / _STAGING_DIRECTORY
    if staging.is_dir():
        for leftover in staging.iterdir():
            leftover.unlink(missing_ok=True)


def _git_root_of(home: Backend) -> Path | None:
    """The ``.git`` directory a :func:`backend_for_root` backend is rooted at, else ``None``."""
    root = getattr(home, "root", None)
    if not isinstance(root, (str, Path)) or Path(root).name != ".git":
        return None
    return Path(root)


def legacy_journal_backend(home: Backend) -> Backend | None:
    """The pre-``git init`` journal location of the repository *home* lives in, while it
    still holds objects (a move that has not finished); ``None`` otherwise. Erase scrubs it
    too, so an unfinished move can never bring an erased value back."""
    root = _git_root_of(home)
    if root is None:
        return None
    legacy = root.parent / _FILES_JOURNAL_DIRECTORY
    if not legacy.is_dir() or not any(p.is_file() for p in legacy.rglob("*")):
        return None
    return FilesBackend(root.parent, {JOURNAL: NamespaceLayout(_FILES_JOURNAL_DIRECTORY)})


def discard_migration_staging(home: Backend) -> None:
    """Remove migration staging copies next to the journal of *home* (erase calls it)."""
    root = _git_root_of(home)
    if root is not None:
        with _migration_lock(root):
            _clear_staging(root)


def _adopt_legacy_journal(root: Path, git: Path) -> None:
    """Carry the journal of a root that gained a git repository into the git directory.

    Before ``git init`` the journal (leases, transaction journals, quarantine, deferral
    records, the erase epoch) lives in ``<root>/.athenaeum/journal``; afterwards every
    reader looks in ``<git dir>/athenaeum/journal`` only. Left alone, pending journals are
    stranded (never replayed) and the lease fence restarts at 1. On the first
    :func:`backend_for_root` after the transition each object moves across, once, under
    a flock in the git directory (so concurrent processes take turns, the later ones
    finding nothing left):

    * transaction, quarantine and deferral records and the erase epoch keep their place and
      are never overwritten (an object already at the new location stays);
    * each lease record moves with its fence, and the higher fence of the two wins, so a
      fence never goes back;
    * a lease still *held* in either location with a lower fence than the other (a process
      started before ``git init`` and still running) blocks the move.

    **It fails closed.** If anything is left in the old location when the move ends (a held
    lease, a filesystem error) :class:`JournalTransitionRefused` is raised and no backend is
    returned: a caller never sees a git-directory journal that is missing objects (which
    would let an erase miss a journal and a later run replay the erased value).
    """
    legacy = root / _FILES_JOURNAL_DIRECTORY
    target = git / _GIT_JOURNAL_DIRECTORY
    if not legacy.is_dir() or legacy.resolve() == target.resolve():
        return
    try:
        with _migration_lock(git):
            _move_journal(root, git, legacy, target)
    except OSError as exc:
        raise JournalTransitionRefused(
            f"{root} became a git repository and its journal under {legacy} could not be "
            f"moved into {target} ({type(exc).__name__}: {exc}); fix that and run again"
        ) from exc


def _move_journal(root: Path, git: Path, legacy: Path, target: Path) -> None:
    _clear_staging(git)
    files = sorted(p for p in legacy.rglob("*") if p.is_file())
    if not files:
        return
    when = now_epoch()
    for source in files:
        rel = source.relative_to(legacy)
        if rel.parts[0] != "lease":
            continue
        dest = target / rel
        held_legacy = _lease_file_held(source, when)
        if held_legacy or (
            dest.is_file()
            and _lease_file_held(dest, when)
            and _lease_file_fence(source) > _lease_file_fence(dest)
        ):
            raise JournalTransitionRefused(
                f"{root} became a git repository while the lease {rel.name!r} is still held "
                f"({legacy if held_legacy else target}); stop the running athenaeum process or "
                f"wait for the lease to expire, and its journal then moves to {target} on the "
                "next run"
            )
    staging = git / "athenaeum" / _STAGING_DIRECTORY
    for source in files:
        rel = source.relative_to(legacy)
        dest = target / rel
        if rel.parts[0] == "lease" and dest.is_file():
            if _lease_file_fence(source) > _lease_file_fence(dest):
                dest.unlink(missing_ok=True)  # an expired lower fence: replace it
            else:
                source.unlink(missing_ok=True)
                continue
        _move_without_clobbering(source, dest, staging)
    for directory in sorted((d for d in legacy.rglob("*") if d.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    left = [p for p in legacy.rglob("*") if p.is_file()]
    if left:
        raise JournalTransitionRefused(
            f"{len(left)} journal object(s) under {legacy} did not move into {target}"
        )
    try:
        legacy.rmdir()
    except OSError:
        pass


def _lease_file_fields(path: Path) -> tuple[str, int, float]:
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return "", 0, 0.0
    return _b._lease_fields(record) if isinstance(record, dict) else ("", 0, 0.0)


def _lease_file_fence(path: Path) -> int:
    return _lease_file_fields(path)[1]


def _lease_file_held(path: Path, when: float) -> bool:
    holder, _, expires = _lease_file_fields(path)
    return expires > when or _lapsed_but_alive(expires, holder, when)


def backend_for_git_dir(git_dir: Path | str) -> Backend:
    """A backend holding only the journal inside the git directory *git_dir*."""
    return FilesBackend(Path(git_dir), {JOURNAL: NamespaceLayout(_GIT_JOURNAL_DIRECTORY)})


@functools.lru_cache(maxsize=1)
def local_identity() -> str | None:
    """A name for this host *and* pid namespace, or ``None`` when none can be read.

    The boot id (``/proc/sys/kernel/random/boot_id`` on Linux, ``kern.bootsessionuuid`` or
    ``kern.boottime`` from ``sysctl`` on macOS) tells two machines, and two boots of one
    machine, apart even when their hostnames and pids coincide; on Linux the pid namespace
    inode (``/proc/self/ns/pid``) additionally tells two containers of one kernel apart. A pid
    proves nothing across any of those boundaries.
    """
    boot = None
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        for name in ("kern.bootsessionuuid", "kern.boottime"):
            try:
                out = subprocess.run(
                    ["sysctl", "-n", name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                continue
            if out:
                boot = out
                break
    if not boot:
        return None
    namespace = ""
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        pass
    return re.sub(r"[^A-Za-z0-9._-]+", "-", f"{boot}.{namespace}".strip("."))


def _holder_is_dead(holder: str) -> bool:
    """Whether *holder* names a process on this host and pid namespace that no longer exists.

    A holder written by this module reads ``<kind>:<host>:<pid>:<token>@<identity>``
    (:func:`local_identity`). Only a process whose identity equals ours, on our hostname, can
    be proven gone; anything else (another machine, another container, a holder written
    without an identity) counts as alive until its record runs out.
    """
    base, at, identity = holder.rpartition("@")
    mine = local_identity()
    if not at or mine is None or identity != mine:
        return False
    parts = base.split(":")
    if len(parts) < 4 or parts[-3] != socket.gethostname() or not parts[-2].isdigit():
        return False
    try:
        os.kill(int(parts[-2]), 0)
    except ProcessLookupError:
        return True
    except OSError:  # PermissionError and the rest: it exists
        return False
    return False


def _process_start(pid: int) -> str | None:
    """When the process *pid* started, as an opaque word, or ``None`` when unknown.

    The same process always gives the same word, whatever the clock or the time zone did
    since; two processes that had one pid in turn give different words. A zombie (exited,
    not yet collected by its parent) runs nothing and gives ``None``.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        fields = stat.rpartition(")")[2].split()  # the command name may hold spaces
        return None if fields[0] in ("Z", "X") else fields[19]  # starttime, ticks since boot
    except (OSError, IndexError):
        pass
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        ).stdout.split(None, 1)
    except (OSError, subprocess.SubprocessError):
        return None
    if len(out) != 2 or out[0].startswith("Z"):
        return None
    return re.sub(r"[^A-Za-z0-9]+", "-", out[1].strip())


@functools.lru_cache(maxsize=1)
def _own_start(pid: int) -> str | None:
    """This process's :func:`_process_start` (*pid* is the cache key: a fork changes it)."""
    return _process_start(pid)


def _holder_is_alive(holder: str) -> bool:
    """Whether *holder* names a process proven to be still running on this host.

    Needs this host's identity, a running pid *and* the start time recorded in the holder;
    without all three the answer is "not proven", and the record's TTL decides. The
    hostname is not compared: it can change when a laptop wakes on another network.
    """
    base, at, identity = holder.rpartition("@")
    if not at or identity != local_identity():
        return False
    parts = base.split(":")
    if len(parts) < 4 or not parts[-2].isdigit():
        return False
    _, marked, started = parts[-1].partition(_START_MARK)
    return bool(marked) and started == _process_start(int(parts[-2]))


def _lapsed_but_alive(expires: float, holder: str, when: float) -> bool:
    """An unreleased record whose time ran out while its holder is still running here.

    A released record has ``expires`` zero and is free whoever wrote it.
    """
    return 0.0 < expires <= when and _holder_is_alive(holder)


def _holder_id(prefix: str) -> str:
    pid = os.getpid()
    started = _own_start(pid)
    token = _PROCESS_TOKEN if started is None else f"{_PROCESS_TOKEN}{_START_MARK}{started}"
    base = f"{prefix}:{socket.gethostname()}:{pid}:{token}"
    identity = local_identity()
    return base if identity is None else f"{base}@{identity}"


@dataclass
class _Hold:
    scope: str
    name: str
    kind: str
    backend: Backend
    lease: Lease
    ttl: float
    clock: Callable[[], float]
    guard: Any
    depth: int = 1
    lost: bool = False
    last_renewed: float = field(default_factory=time.monotonic)
    joiners: dict[str, int] = field(default_factory=dict)
    stop: threading.Event = field(default_factory=threading.Event)


_TABLE: dict[tuple[str, str], _Hold] = {}
_TABLE_LOCK = threading.RLock()


def peek(scope: str, name: str) -> str | None:
    """The kind of the hold this process has on ``(scope, name)``, if any."""
    with _TABLE_LOCK:
        hold = _TABLE.get((scope, name))
        return None if hold is None else hold.kind


class LeaseHandle:
    """One acquisition of a lease: a context manager that gives it back."""

    def __init__(self, hold: _Hold, joined_as: str | None = None) -> None:
        self._hold = hold
        self._released = False
        self._joined_as = joined_as

    @property
    def name(self) -> str:
        return self._hold.name

    @property
    def holder(self) -> str:
        return self._hold.lease.holder

    @property
    def fence(self) -> int:
        return self._hold.lease.fence

    @property
    def lease(self) -> Lease:
        return self._hold.lease

    @property
    def backend(self) -> Backend:
        return self._hold.backend

    @property
    def held(self) -> bool:
        return not self._released

    @property
    def lost(self) -> bool:
        """The renewal found the lease taken over: this hold no longer excludes anyone."""
        return self._hold.lost

    def now(self) -> float:
        return self._hold.clock()

    def verify(self) -> None:
        """Raise :class:`LeaseLostError` unless this hold is still the live holder, now."""
        hold = self._hold
        if hold.lost:
            raise LeaseLostError(f"lease {hold.name} was lost while held")
        _b._check_lease(hold.backend, hold.lease, hold.clock())

    def renew(self, ttl_seconds: float | None = None) -> None:
        """Push the expiry out. Raises :class:`LeaseLostError` when it was taken over."""
        hold = self._hold
        if hold.lost:
            raise LeaseLostError(f"lease {hold.name} was lost while held")
        with _TABLE_LOCK:
            _renew(hold, ttl_seconds or hold.ttl)

    def fenced_put(
        self,
        backend: Backend,
        key: Key,
        data: bytes,
        *,
        expect: str | None | object = ANY,
    ) -> str:
        """``put`` that a stale fence cannot make.

        Atomic when *backend* is the one holding the lease object and declares
        ``fenced_writes``; on any other backend the lease is checked first and the
        write follows (a window the compare-and-swap *expect* still closes).
        """
        hold = self._hold
        if hold.lost:
            raise LeaseLostError(f"lease {hold.name} was lost while held")
        if backend is hold.backend:
            return _b.fenced_put(backend, hold.lease, key, data, expect=expect, now=self.now())
        _b._check_lease(hold.backend, hold.lease, self.now())
        return backend.put(key, data, expect=expect)

    def release(self) -> None:
        """Let go (idempotent). The last holder in the process releases the lease itself."""
        if self._released:
            return
        self._released = True
        hold = self._hold
        with _TABLE_LOCK:
            hold.depth -= 1
            if self._joined_as is not None:
                hold.joiners[self._joined_as] = hold.joiners.get(self._joined_as, 1) - 1
            if hold.depth > 0:
                return
            hold.stop.set()
            if _TABLE.get((hold.scope, hold.name)) is hold:
                del _TABLE[(hold.scope, hold.name)]
        try:
            _b.release_lease(hold.backend, hold.lease)
        except Exception as exc:  # noqa: BLE001 - releasing must never raise past the guard
            log.warning("lease %s: could not release the record: %s", hold.name, type(exc).__name__)
        guard = hold.guard
        if guard is not None:
            guard.__exit__(None, None, None)

    def __enter__(self) -> LeaseHandle:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _takeover(backend: Backend, key: Key, holder: str, ttl: float, when: float) -> Lease:
    """Overwrite another holder's record, fence plus one (the guard proved it gone)."""
    for _ in range(8):
        found = _b._read_lease(backend, key)
        if found is None:
            return _b.acquire_lease(backend, key, holder, ttl, now=when)
        version, record = found
        _, fence, _ = _b._lease_fields(record)
        try:
            new_version = backend.put(
                key, _b._lease_body(holder, fence + 1, when + ttl), expect=version
            )
        except ConflictError:
            continue
        return Lease(key, holder, fence + 1, when + ttl, new_version)
    raise ConflictError(f"lease {key} is too contended to take over")


def acquire(
    backend: Backend,
    name: str,
    *,
    scope: str,
    kind: str = "lease",
    ttl: float = DEFAULT_TTL_SECONDS,
    guard: Any = None,
    force: bool = False,
    clock: Callable[[], float] = now_epoch,
    recover: Callable[[LeaseHandle], None] | None = None,
    holder: str | None = None,
    renew: bool = True,
    wait: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> LeaseHandle:
    """Take, or join, the lease *name* of the location *scope*.

    *kind* names who asks (``"lease"``, ``"runlock"``, ``"sync"``): a hold of a
    different kind, or any plain ``"lease"`` hold, is joined; a second ask of the
    same other kind raises :class:`LeaseHeldError`. *guard* is an object with
    ``__exit__`` for a kernel lock the caller already holds; it is released with the
    lease. *force* lets a guarded caller take a record from any holder. *holder*
    overrides the process's holder name (a test standing in for another process).
    While held the record is renewed from a daemon thread every third of the TTL
    (*renew*), and a holder seen running on this machine keeps it even when renewals were
    missed. A dead holder here is taken over at once, one elsewhere some TTL after its last
    renewal. Of the plain holds, one ``"runlock"`` (and one ``"sync"``) may join,
    so two distinct ``RunLock`` objects still exclude each other inside a lease.
    With *wait* > 0 a lease held by another holder is retried with backoff for up to
    that many seconds before :class:`LeaseHeldError` is raised.
    Raises :class:`LeaseHeldError` while another holder keeps the record.
    """
    deadline = time.monotonic() + wait
    delay = 0.05
    while True:
        try:
            return _acquire_once(
                backend, name, scope, kind, ttl, guard, force, clock, recover, holder, renew
            )
        except LeaseHeldError:
            if time.monotonic() + delay > deadline:
                raise
            sleep(delay)
            delay = min(delay * 2, 1.0)


def _acquire_once(
    backend: Backend,
    name: str,
    scope: str,
    kind: str,
    ttl: float,
    guard: Any,
    force: bool,
    clock: Callable[[], float],
    recover: Callable[[LeaseHandle], None] | None,
    holder: str | None,
    renew: bool,
) -> LeaseHandle:
    name = canonical_name(backend, name)
    table_key = (scope, name)
    with _TABLE_LOCK:
        existing = _TABLE.get(table_key)
        superseding = False
        if existing is not None:
            if existing.kind == kind and kind != "lease":
                if not (force and guard is not None):
                    raise LeaseHeldError(
                        existing.lease.key, existing.lease.holder, existing.lease.expires
                    )
                # A forced break of another object's hold in this process: that hold is
                # superseded (its later release finds the record taken and does nothing).
                existing.stop.set()
                del _TABLE[table_key]
                superseding = True
            else:
                if kind != "lease" and existing.joiners.get(kind, 0) > 0:
                    raise LeaseHeldError(
                        existing.lease.key, existing.lease.holder, existing.lease.expires
                    )
                existing.depth += 1
                joined_as = None if kind == "lease" else kind
                if joined_as is not None:
                    existing.joiners[joined_as] = existing.joiners.get(joined_as, 0) + 1
                return LeaseHandle(existing, joined_as)
        key = lease_key(name)
        holder = holder or _holder_id(GUARDED_PREFIX if guard is not None else "lease")
        when = clock()
        if superseding:
            lease = _takeover(backend, key, holder, ttl, when)
        else:
            try:
                found = _b._read_lease(backend, key)
                if found is not None:
                    current, _, expires = _b._lease_fields(found[1])
                    if current != holder and _lapsed_but_alive(expires, current, when):
                        raise LeaseHeldError(key, current, expires)
                lease = _b.acquire_lease(backend, key, holder, ttl, now=when)
            except LeaseHeldError as exc:
                guarded = guard is not None and (
                    force or exc.holder.startswith(GUARDED_PREFIX + ":")
                )
                if not (guarded or _holder_is_dead(exc.holder)):
                    raise
                lease = _takeover(backend, key, holder, ttl, when)
        hold = _Hold(scope, name, kind, backend, lease, ttl, clock, guard)
        _TABLE[table_key] = hold
    handle = LeaseHandle(hold)
    if renew:
        threading.Thread(
            target=_renew_loop, args=(hold,), name=f"athenaeum-lease-{name}", daemon=True
        ).start()
    if recover is not None:
        try:
            recover(handle)
        except BaseException:
            _release_keeping_guard(handle)
            raise
    return handle


def _renew(hold: _Hold, ttl: float) -> None:
    """Push the record's expiry out, reviving one that ran out and that nobody took.

    The caller holds ``_TABLE_LOCK``. Raises :class:`LeaseLostError` when the record is
    another holder's, was released, or changes while it is revived (a compare-and-swap).
    """
    when = hold.clock()
    try:
        hold.lease = _b.renew_lease(hold.backend, hold.lease, ttl, now=when)
    except LeaseLostError:
        mine = hold.lease
        found = _b._read_lease(hold.backend, mine.key)
        if found is None:
            raise
        version, record = found
        holder, fence, expires = _b._lease_fields(record)
        if holder != mine.holder or fence != mine.fence or not 0.0 < expires <= when:
            raise
        try:
            version = hold.backend.put(
                mine.key, _b._lease_body(holder, fence, when + ttl), expect=version
            )
        except ConflictError as exc:
            raise LeaseLostError(f"lease {mine.key} was taken over while renewing") from exc
        hold.lease = Lease(mine.key, holder, fence, when + ttl, version)
        log.warning("lease %s: renewed late (it had run out; nobody had taken it)", hold.name)
    hold.last_renewed = time.monotonic()


def _renew_loop(hold: _Hold) -> None:
    """Keep the record alive while the hold lasts; stop when it ends or is lost."""
    interval = max(hold.ttl / 3.0, 0.05)
    while not hold.stop.wait(interval):
        try:
            with _TABLE_LOCK:
                if hold.stop.is_set():
                    return
                _renew(hold, hold.ttl)
        except LeaseLostError:
            hold.lost = True
            log.warning("lease %s: LOST while held (taken over); no longer renewing", hold.name)
            return
        except Exception as exc:  # noqa: BLE001 - try again next interval, until it ran out
            log.warning("lease %s: could not renew: %s", hold.name, type(exc).__name__)
            if time.monotonic() - hold.last_renewed >= hold.ttl:
                # No renewal succeeded for a whole TTL: another holder may have it now.
                hold.lost = True
                log.warning("lease %s: LOST (no renewal within its TTL)", hold.name)
                return


def _release_keeping_guard(handle: LeaseHandle) -> None:
    """Give the record back after a failed recovery; the caller still owns the guard."""
    hold = handle._hold
    hold.guard = None
    handle.release()


def owner_still_holds(backend: Backend, name: str, holder: str, fence: int, now: float) -> bool:
    """Whether the lease *name* is held right now by exactly *holder* at *fence*."""
    found = _b._read_lease(backend, lease_key(name))
    if found is None:
        return False
    cur_holder, cur_fence, expires = _b._lease_fields(found[1])
    return cur_holder == holder and cur_fence == fence and expires > now


def _forget_holds_after_fork() -> None:
    """A forked child holds nothing: its parent's holds (and their lock) are not its own."""
    global _TABLE_LOCK
    _TABLE_LOCK = threading.RLock()
    for hold in _TABLE.values():
        hold.stop.set()
    _TABLE.clear()


os.register_at_fork(after_in_child=_forget_holds_after_fork)
