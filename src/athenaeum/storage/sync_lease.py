# SPDX-License-Identifier: Apache-2.0
"""The per-repository sync lease inside the git directory (athenaeum#2997, slice S11).

Sections 4 (step 1) and 9 of ``docs/design/federation-multi-writer-sync.md``. The
run lock (:class:`athenaeum.storage.runlock.RunLock`) is at the knowledge root and serialises
processes that share one root. Two installs on one machine can still mount the same
clone of a store, so each repository in ``integrate`` mode takes one lease on a lock
file **inside that repository's git directory** for steps 2 to 7 of the sequence.
Nothing inside ``.git`` is tracked, so the file is never committed and never reaches
another writer.

The kernel lock is unchanged: :meth:`athenaeum.storage.filestore.FilesystemStore.lease`, a
single-machine ``flock`` that the kernel drops when its holder dies. No lease spans
machines (section 9 rejects one). Since athenaeum#3238 the hold is also the ``sync``
lease of :mod:`athenaeum.storage.lease` (a record in the git directory's journal, the
kernel lock as its guard), so a ``store.lease("sync")`` in the same process joins it
and a plain one held elsewhere is reported as held.

The sequence spans the compile, so the lease outlives one call: it is taken by
:func:`acquire_repo_lease` (from ``sync_before_compile`` and ``push_after_compile``)
and kept in a process-level table, so a second ask by the *same* process is a
re-entry rather than a self-deadlock (two ``flock`` descriptors on one file conflict
even in one process). :func:`release_repo_lease` ends it after the push;
:func:`release_all_leases` is the safety net for a run that ends without one.

Layering: L4. Imports the store seam only.
"""

from __future__ import annotations

import atexit
import logging
import os
import subprocess
import threading
from pathlib import Path

from athenaeum.storage import lease as _lease_mod
from athenaeum.storage import open_store
from athenaeum.storage.backend import LeaseHeldError as RecordHeldError
from athenaeum.storage.backends.git import git_dir
from athenaeum.storage.filestore import LeaseHeldError

log = logging.getLogger(__name__)

__all__ = [
    "LEASE_FILE",
    "LEASE_HELD",
    "LEASE_NOT_TAKEN",
    "LEASE_TAKEN",
    "acquire_repo_lease",
    "release_all_leases",
    "release_repo_lease",
]

#: The lock file's name inside the git directory.
LEASE_FILE = "athenaeum-sync.lock"

LEASE_TAKEN = "taken"  # this call took it, or this process already held it
LEASE_HELD = "held-elsewhere"  # another process holds it: do not touch the repository
LEASE_NOT_TAKEN = "unavailable"  # no git directory or no flock: proceed unguarded

_TTL_SECONDS = 0.0  # unused by the filesystem adapter; the kernel releases on death
#: Time to live of the ``sync`` record. The sequence spans a compile and the record is
#: not renewed, so it is generous; the kernel lock, not the record, guards the hold.
_RECORD_TTL_SECONDS = 12 * 3600.0
_held: dict[Path, _lease_mod.LeaseHandle | _KernelOnly] = {}
_guard = threading.Lock()


def acquire_repo_lease(repo: Path) -> tuple[str, str]:
    """Try once to take *repo*'s lease; return ``(status, reason)``.

    Never blocks and never raises: a contended lease is ``LEASE_HELD`` and the
    caller skips the repository. ``LEASE_NOT_TAKEN`` (not a git repository, or a
    platform without ``flock``) lets the sync proceed as it did before, which is
    what :class:`~athenaeum.storage.runlock.RunLock` does on such a platform.
    """
    try:
        gdir = git_dir(repo)
    except (subprocess.CalledProcessError, OSError):
        return LEASE_NOT_TAKEN, "no-git-dir"
    key = gdir.resolve()
    scope = _lease_mod.scope_for_root(repo)
    backend = _lease_mod.backend_for_git_dir(gdir)
    with _guard:
        if key in _held:
            return LEASE_TAKEN, ""
        if _lease_mod.peek(scope, "sync") not in (None, "sync"):
            # This process already holds the ``sync`` lease through a ``store.lease``.
            _held[key] = _lease_mod.acquire(backend, "sync", scope=scope, kind="sync")
            return LEASE_TAKEN, ""
        lease = open_store(None, gdir).lease(LEASE_FILE, _TTL_SECONDS)
        try:
            lease.__enter__()
        except LeaseHeldError:
            return LEASE_HELD, "lease-held"
        except RuntimeError:  # no fcntl
            return LEASE_NOT_TAKEN, "no-flock"
        except OSError as exc:
            log.warning("athenaeum sync: lease unavailable in %s: %s", repo, type(exc).__name__)
            return LEASE_NOT_TAKEN, "lease-error"
        try:
            _held[key] = _lease_mod.acquire(
                backend, "sync", scope=scope, kind="sync", ttl=_RECORD_TTL_SECONDS, guard=lease
            )
        except RecordHeldError:
            # A plain ``store.lease("sync")`` elsewhere holds the record.
            lease.__exit__(None, None, None)
            return LEASE_HELD, "lease-held"
        except Exception as exc:  # noqa: BLE001 - the kernel lock still guards the sequence
            log.warning("athenaeum sync: lease record unavailable: %s", type(exc).__name__)
            _held[key] = _KernelOnly(lease)
    return LEASE_TAKEN, ""


class _KernelOnly:
    """A hold with no record: only the kernel lock (the record could not be written)."""

    def __init__(self, lease: object) -> None:
        self._lease = lease

    def release(self) -> None:
        self._lease.__exit__(None, None, None)  # type: ignore[attr-defined]


def release_repo_lease(repo: Path) -> None:
    """Drop *repo*'s lease if this process holds it; a no-op otherwise."""
    try:
        key = git_dir(repo).resolve()
    except (subprocess.CalledProcessError, OSError):
        return
    with _guard:
        lease = _held.pop(key, None)
    if lease is not None:
        lease.release()


def release_all_leases() -> None:
    """Drop every lease this process holds (end of a run, and at exit)."""
    with _guard:
        leases = list(_held.values())
        _held.clear()
    for lease in leases:
        lease.release()


atexit.register(release_all_leases)


def _forget_after_fork() -> None:
    """A forked child holds no lease its parent held."""
    global _guard
    _guard = threading.Lock()
    _held.clear()


os.register_at_fork(after_in_child=_forget_after_fork)
