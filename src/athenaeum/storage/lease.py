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
* **Live holders.** A hold keeps a kernel ``flock`` for its whole life on a small empty
  file beside the journal (``lease-locks/<name>.lock``, never deleted), and an acquisition
  takes it *before* it reads the record. A contended lock means a process of this kernel
  holds the lease, however old its record is (it is stopped, or the machine slept), so the
  ask raises :class:`LeaseHeldError`. The holder name says whether its hold has that lock:
  the token ends in ``k`` (it has) or ``n`` (no ``fcntl``, a filesystem that refuses
  ``flock``, a backend that is not on files, or a forced break of a held lock). The record
  is replaced only by compare-and-swap on the version the decision was made on. A renewal
  that finds its record expired reports the hold ``lost`` and does not revive it: another
  machine sharing the folder may have passed the fence in its own copy, and this one cannot
  know. A lost hold keeps its lock until it is released, so no other process on this machine
  starts while it winds down. ``force`` proceeds without the lock; the process it broke keeps
  holding the lock, so later asks that are not forced are refused until that process ends.
* **Dead holders.** A holder whose process died on this machine is taken over at once: the
  kernel dropped its lock, so an unexpired record of a ``k`` holder of this machine counts
  as let go (the same for a release whose write failed). A holder on another machine, in
  another container, or written by an older version is held until its record expires, or
  taken earlier only when its pid is proven gone. "On this machine" means the holder name
  carries this host's *identity* (:func:`local_identity`: the boot id and, on Linux, the pid
  namespace) as well as its hostname and pid. Two containers sharing a hostname (host
  networking) and a bind-mounted root have different pid namespaces, so neither can take the
  other's live pid for a dead one.
* **When it cannot be looked up.** If the holder or the asker has no kernel lock, an expired
  record that names this host, an equal or unreadable identity and an existing pid is
  refused until :data:`UNPROVEN_GRACE_SECONDS` (one hour) past its expiry, then taken.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import hashlib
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
#: How long past its expiry a record is refused to an asker that cannot find out whether
#: the holder still runs (module docstring, "When it cannot be looked up").
UNPROVEN_GRACE_SECONDS = 3600.0
_LOCK_DIRECTORY = "lease-locks"
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
#: Every open lease lock of this process, so a forked child can close its copies.
_LOCK_FDS: set[int] = set()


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
        name = rel.relative_to("lease").as_posix()
        held_legacy = _lease_file_expires(source) > when or _lock_is_held(_lock_file(legacy, name))
        if (
            held_legacy
            or _lock_is_held(_lock_file(target, name))
            or (
                dest.is_file()
                and _lease_file_expires(dest) > when
                and _lease_file_fence(source) > _lease_file_fence(dest)
            )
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


def _lease_file_fields(path: Path) -> tuple[int, float]:
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return 0, 0.0
    if not isinstance(record, dict):
        return 0, 0.0
    _, fence, expires = _b._lease_fields(record)
    return fence, expires


def _lease_file_fence(path: Path) -> int:
    return _lease_file_fields(path)[0]


def _lease_file_expires(path: Path) -> float:
    return _lease_file_fields(path)[1]


def backend_for_git_dir(git_dir: Path | str) -> Backend:
    """A backend holding only the journal inside the git directory *git_dir*."""
    return FilesBackend(Path(git_dir), {JOURNAL: NamespaceLayout(_GIT_JOURNAL_DIRECTORY)})


_identity: str | None = None


def local_identity() -> str | None:
    """A name for this host *and* pid namespace, or ``None`` when none can be read.

    The boot id (``/proc/sys/kernel/random/boot_id`` on Linux, ``kern.bootsessionuuid`` or
    ``kern.boottime`` from ``sysctl`` on macOS) tells two machines, and two boots of one
    machine, apart even when their hostnames and pids coincide; on Linux the pid namespace
    inode (``/proc/self/ns/pid``) additionally tells two containers of one kernel apart. A pid
    proves nothing across any of those boundaries.
    """
    global _identity
    if _identity is not None:  # only an answer is kept: a failed read is asked again
        return _identity
    boot = None
    try:
        boot = _BOOT_ID.read_text(encoding="ascii").strip()
    except OSError:
        # By absolute path first: cron, launchd and systemd give a short PATH.
        for name in ("kern.bootsessionuuid", "kern.boottime"):
            for program in ("/usr/sbin/sysctl", "/sbin/sysctl", "sysctl"):
                try:
                    boot = subprocess.run(
                        ["sysctl", "-n", name],
                        executable=program,
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=True,
                    ).stdout.strip()
                except (OSError, subprocess.SubprocessError):
                    continue
                if boot:
                    break
            if boot:
                break
    if not boot:
        return None
    namespace = ""
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        pass
    _identity = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{boot}.{namespace}".strip("."))
    return _identity


def _holder_parts(holder: str) -> tuple[str, int, str, str] | None:
    """``(host, pid, marker, identity)`` of a holder this module wrote, else ``None``.

    The marker is ``k``, ``n`` or empty (an older version); identity may be empty.
    """
    base, at, identity = holder.rpartition("@")
    if not at:
        base, identity = holder, ""
    parts = base.split(":")
    if len(parts) < 4 or not parts[-2].isdigit() or int(parts[-2]) <= 0:
        return None
    marker = parts[-1][len(_PROCESS_TOKEN) :]
    return ":".join(parts[1:-2]), int(parts[-2]), marker if marker in ("k", "n") else "", identity


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError and the rest: it exists
        return True
    return True


def _holder_is_dead(holder: str) -> bool:
    """Whether *holder* names a process on this host and pid namespace that no longer exists.

    A holder written by this module reads ``<kind>:<host>:<pid>:<token>@<identity>``
    (:func:`local_identity`). Only a process whose identity equals ours, on our hostname, can
    be proven gone; anything else (another machine, another container, a holder written
    without an identity) counts as alive until its record runs out.
    """
    parts = _holder_parts(holder)
    if parts is None:
        return False
    host, pid, _, identity = parts
    mine = local_identity()
    if not identity or identity != mine or host != socket.gethostname():
        return False
    return not _pid_exists(pid)


def _may_take(holder: str, expires: float, when: float, locked: bool) -> bool:
    """Whether the record of another *holder* may be replaced by an asker whose own kernel
    lock is *locked* (module docstring, "Live holders" to "When it cannot be looked up")."""
    parts = _holder_parts(holder)
    if expires > when:
        if locked and parts is not None and parts[2] == "k":
            host, _, _, identity = parts
            if host == socket.gethostname() and identity and identity == local_identity():
                return True  # we have the lock it kept: it let go, or died
        return _holder_is_dead(holder)
    if parts is None or expires <= 0.0:  # released
        return True
    host, pid, marker, identity = parts
    if not marker or (marker == "k" and locked) or host != socket.gethostname():
        return True
    mine = local_identity()
    if identity and mine and identity != mine:
        return True
    return not _pid_exists(pid) or when >= expires + UNPROVEN_GRACE_SECONDS


def _holder_id(prefix: str, marker: str = "") -> str:
    base = f"{prefix}:{socket.gethostname()}:{os.getpid()}:{_PROCESS_TOKEN}{marker}"
    identity = local_identity()
    return base if identity is None else f"{base}@{identity}"


def _lock_file(journal: Path, name: str) -> Path:
    """The lock file of the lease *name* whose record is in the *journal* directory.

    Outside the journal (the backend lists that). The letters stay as they are, so a
    case-folding volume folds the lock as it folds the record.
    """
    leaf = name.replace("%", "%25").replace("/", "%2F")
    if len(leaf.encode("utf-8")) > 200:
        leaf = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()
    return journal.parent / _LOCK_DIRECTORY / f"{leaf}.lock"


def _lock_path(backend: Backend, name: str) -> Path | None:
    """The lock file of the lease *name* of *backend*; ``None`` when it is not on files."""
    if not isinstance(backend, FilesBackend):
        return None
    key = lease_key(name)
    _, _, base, relative = backend._place(key)
    record = os.path.join(base, relative)
    return _lock_file(Path(record[: -len(key.name)]), name)


def _try_lock(path: Path | None) -> tuple[int | None, bool]:
    """``(descriptor holding the flock, contended)``; ``(None, False)``: there is no lock."""
    if fcntl is None or path is None:
        return None, False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(8):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked, current = os.fstat(fd), os.stat(path)
            except BlockingIOError:
                os.close(fd)
                return None, True
            except BaseException:
                os.close(fd)
                raise
            if (locked.st_dev, locked.st_ino) == (current.st_dev, current.st_ino):
                _LOCK_FDS.add(fd)
                return fd, False
            os.close(fd)  # the file was replaced under us: lock the one there now
    except OSError as exc:
        log.warning("lease lock %s: unavailable: %s", path.name, type(exc).__name__)
    return None, False


def _close_lock(fd: int | None) -> None:
    """Close a lock descriptor, which drops its flock (never ``LOCK_UN``: a forked child
    shares the lock with its parent)."""
    if fd is None or fd not in _LOCK_FDS:
        return
    _LOCK_FDS.discard(fd)
    try:
        os.close(fd)
    except OSError:
        pass


def _lock_is_held(path: Path) -> bool:
    """Whether some process holds the lock at *path* (nothing is created)."""
    if fcntl is None:
        return False
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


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
    lock_fd: int | None = None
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
            try:
                _renew(hold, ttl_seconds or hold.ttl)
            except LeaseLostError:
                hold.lost = True
                raise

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
            # Under the table lock: another thread must not meet our own flock.
            try:
                _b.release_lease(hold.backend, hold.lease)
            except Exception as exc:  # noqa: BLE001 - releasing must never raise past the guard
                log.warning(
                    "lease %s: could not release the record: %s", hold.name, type(exc).__name__
                )
            finally:  # whatever the record says now, this process lets go
                fd, hold.lock_fd = hold.lock_fd, None
                _close_lock(fd)
        guard = hold.guard
        if guard is not None:
            guard.__exit__(None, None, None)

    def __enter__(self) -> LeaseHandle:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _claim(
    backend: Backend,
    key: Key,
    holder: str,
    ttl: float,
    when: float,
    may_take: Callable[[str, float], bool],
    *,
    bump: bool,
) -> Lease:
    """Write *holder* into the record, replacing exactly the version it decided on.

    Another holder's record is replaced only when *may_take* says so about that version; a
    conflict reads again and decides again. The fence goes up by one unless the record is
    this holder's own live one and *bump* is false.
    """
    for _ in range(16):
        found = _b._read_lease(backend, key)
        version, fence = None, 1
        if found is not None:
            version, record = found
            current, fence, expires = _b._lease_fields(record)
            if current != holder and not may_take(current, expires):
                raise LeaseHeldError(key, current, expires)
            if bump or current != holder or expires <= when:
                fence += 1
        try:
            new_version = backend.put(
                key, _b._lease_body(holder, fence, when + ttl), expect=version
            )
        except ConflictError:
            continue
        return Lease(key, holder, fence, when + ttl, new_version)
    raise ConflictError(f"lease {key} is too contended to acquire")


def _held_elsewhere(backend: Backend, key: Key) -> LeaseHeldError:
    """The refusal for a lock another process holds, naming what the record says."""
    found = _b._read_lease(backend, key)
    holder, _, expires = _b._lease_fields(found[1]) if found else ("", 0, 0.0)
    return LeaseHeldError(key, holder or "unknown", expires)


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

    A process that holds the lease's kernel lock excludes every ask on this machine,
    whatever its record's expiry says (module docstring, "Live holders").
    *kind* names who asks (``"lease"``, ``"runlock"``, ``"sync"``): a hold of a
    different kind, or any plain ``"lease"`` hold, is joined; a second ask of the
    same other kind raises :class:`LeaseHeldError`. *guard* is an object with
    ``__exit__`` for a kernel lock the caller already holds; it is released with the
    lease. *force* lets a guarded caller take a record from any holder. *holder*
    overrides the process's holder name (a test standing in for another process): it is
    recorded as given and takes no kernel lock.
    While held the record is renewed from a daemon thread every third of the TTL
    (*renew*), so exclusion lasts as long as the holder lives and ends only some TTL
    after it dies. Of the plain holds, one ``"runlock"`` (and one ``"sync"``) may join,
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
        stand_in = holder is not None
        forced = force and guard is not None
        when = clock()
        inherited = existing.lock_fd if superseding and existing is not None else None
        lock_fd = inherited
        if holder is None:
            if lock_fd is None:
                lock_fd, contended = _try_lock(_lock_path(backend, name))
                if contended and not forced:
                    raise _held_elsewhere(backend, key)
            prefix = GUARDED_PREFIX if guard is not None else "lease"
            holder = _holder_id(prefix, "k" if lock_fd is not None else "n")

        def may_take(current: str, expires: float) -> bool:
            # The caller's guard is the authority over another guarded holder's record.
            if forced or (guard is not None and current.startswith(GUARDED_PREFIX + ":")):
                return True
            if stand_in:
                return expires <= when or _holder_is_dead(current)
            return _may_take(current, expires, when, lock_fd is not None)

        try:
            lease = _claim(backend, key, holder, ttl, when, may_take, bump=superseding)
        except BaseException:
            if lock_fd != inherited:
                _close_lock(lock_fd)
            raise
        if superseding and existing is not None:
            existing.lock_fd = None  # the new hold has it now
        hold = _Hold(scope, name, kind, backend, lease, ttl, clock, guard, lock_fd=lock_fd)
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
    """One renewal of *hold* (the table lock is the caller's).

    :func:`athenaeum.storage.backend.renew_lease` reads the record first and raises
    :class:`LeaseLostError` when it expired, or names another holder or fence.
    """
    hold.lease = _b.renew_lease(hold.backend, hold.lease, ttl, now=hold.clock())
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
            log.warning(
                "lease %s: LOST while held (taken over or expired); no longer renewing", hold.name
            )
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
        hold.lock_fd = None
    _TABLE.clear()
    for fd in list(_LOCK_FDS):  # or the child would keep its parent's locks alive
        _close_lock(fd)


os.register_at_fork(after_in_child=_forget_holds_after_fork)
