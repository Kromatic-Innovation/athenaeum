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
  :class:`~athenaeum.runlock.RunLock`, or the other way round) joins it and the real
  release happens when the last one lets go. Two objects of the *same* kind (two
  ``RunLock`` instances) are not the same holder and still exclude each other.
* **Guarded leases.** :class:`~athenaeum.runlock.RunLock` and
  :mod:`athenaeum.sync_lease` keep their kernel ``flock`` (which the kernel drops the
  instant a holder dies) and hand it in as the *guard*. The guard is the
  authority over a record left by another guarded holder, so a crashed holder never
  blocks its successor until the TTL runs out; it is never allowed to take a record
  held by a plain (unguarded) lease, so the two kinds still exclude each other.
* **Two named leases, two meanings.** ``run`` means one run at a time (the
  :class:`~athenaeum.runlock.RunLock`); ``txn`` is short and covers one transaction
  commit, one journal recovery or one vault sweep, so a commit never needs ``run`` and
  never fails because a run is in progress. ``store.lease(name, wait=...)`` retries a
  held lease with backoff for a bounded time (``txn`` waits up to 30 seconds by
  default). Every hold is renewed from a daemon thread until it is released, and a hold
  whose renewal finds it taken over reports ``lost``. (Design decision of the
  athenaeum#3238 review.)
* **Recovery.** A lease acquired fresh (not joined) runs the *recover* hook it is given,
  which replays journals whose owner no longer holds its lease
  (:func:`athenaeum.storage.txn.recover`).

A holder whose process died on this machine is taken over at once (its pid is gone);
one on another machine, or one that merely stopped, is held until its record expires.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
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
    "acquire",
    "backend_for_git_dir",
    "backend_for_root",
    "lease_key",
    "owner_still_holds",
    "peek",
    "scope_for_root",
    "with_journal",
]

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


def lease_key(name: str) -> Key:
    """The key of the lease object called *name*."""
    return Key(JOURNAL, f"{LEASE_PREFIX}{name}")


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
    :class:`~athenaeum.runlock.RunLock` and ``store.lease("run")`` share one record.
    """
    path = Path(root)
    git = _git_dir_of(path)
    if git is not None:
        return FilesBackend(git, {JOURNAL: NamespaceLayout(_GIT_JOURNAL_DIRECTORY)})
    return FilesBackend(path, {JOURNAL: NamespaceLayout(_FILES_JOURNAL_DIRECTORY)})


def backend_for_git_dir(git_dir: Path | str) -> Backend:
    """A backend holding only the journal inside the git directory *git_dir*."""
    return FilesBackend(Path(git_dir), {JOURNAL: NamespaceLayout(_GIT_JOURNAL_DIRECTORY)})


def _holder_is_dead(holder: str) -> bool:
    """Whether *holder* names a process on this machine that no longer exists.

    A holder written by this module reads ``<kind>:<host>:<pid>:<token>``. Only a
    process on this host can be proven gone; anything else counts as alive until its
    record runs out.
    """
    parts = holder.split(":")
    if len(parts) < 4 or parts[-3] != socket.gethostname() or not parts[-2].isdigit():
        return False
    try:
        os.kill(int(parts[-2]), 0)
    except ProcessLookupError:
        return True
    except OSError:  # PermissionError and the rest: it exists
        return False
    return False


def _holder_id(prefix: str) -> str:
    return f"{prefix}:{socket.gethostname()}:{os.getpid()}:{_PROCESS_TOKEN}"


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
            hold.lease = _b.renew_lease(
                hold.backend, hold.lease, ttl_seconds or hold.ttl, now=hold.clock()
            )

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


def _renew_loop(hold: _Hold) -> None:
    """Keep the record alive while the hold lasts; stop when it ends or is lost."""
    interval = max(hold.ttl / 3.0, 0.05)
    while not hold.stop.wait(interval):
        try:
            with _TABLE_LOCK:
                if hold.stop.is_set():
                    return
                hold.lease = _b.renew_lease(hold.backend, hold.lease, hold.ttl, now=hold.clock())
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
