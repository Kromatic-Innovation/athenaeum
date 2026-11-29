# SPDX-License-Identifier: Apache-2.0
"""Crash-safe multi-key writes over compare-and-swap (athenaeum#3238).

A transaction is a list of *steps*, each a compare-and-swap ``put`` or ``delete``
on one object of one location. The steps run in a fixed order whatever order they
were added in:

1. vault versions are created (create-only, never overwritten),
2. pages are written by compare-and-swap (a create is ``expect=None``; a move
   creates its destination here),
3. pages are deleted (a move deletes its source here).

So a page never references a vault version that does not exist (create order:
vault, then page). A vault version is addressed by its content,
``records/<page_type>/<uid>/<content_hash>``, so an update adds a version and
leaves the old one behind.

**A transaction never deletes a vault version.** The spec'd delete order (page,
then its vault versions) cannot be made safe on a create-only, content-addressed
record: a compare-and-swap on the vault object's version cannot see a *new page*
that references the same content, so a delete journaled before, or deferred past,
that page's write would leave it dangling. Deleting a page therefore leaves its vault
versions as orphans, and :func:`sweep` is the only thing that removes one: it re-reads
every reference itself, under the ``txn`` lease, at the moment it deletes. (Design
decision of the athenaeum#3238 review.)

A backend has no multi-key atomic write here, so the transaction writes a journal
first: ``journal:txn/<id>`` (created only, outside history) holding its owner (lease
name, holder, fence) and every step with the version it expects. Replaying a step
is safe at any point: it is applied by compare-and-swap, counted as already applied
when the object holds exactly the bytes the step writes (or is already gone, for a
delete), and **skipped** when the object changed since the journal was written.
:func:`recover` replays the journals of owners that no longer hold their lease, and
runs when a lease is acquired fresh (:func:`athenaeum.storage.lease.acquire`).

**The ``txn`` lease.** Every commit, every recovery and every sweep runs under a
dedicated short ``txn`` lease, held for its own duration only (journal owner = that
hold). The ``run`` lease keeps meaning "one run at a time": a commit never needs it
and never fails because a run is in progress. A commit that finds ``txn`` held by
another process waits (bounded, with backoff). Threads of one process join the same
``txn`` hold, so a process-wide write barrier keeps a sweep from overlapping a commit.

**A journal that cannot be replayed.** One that cannot be decoded, or whose step the
location refuses for good (a namespace it no longer maps), is moved to
``journal:quarantine/<id>`` with the reason, and its page targets stay protected from
:func:`sweep`. One that fails for a transient reason (``OSError``, any other backend
error) stays in place and is deferred to the next acquisition.

:func:`sweep` deletes vault versions no page references, once they are older than a
grace period, under the ``txn`` lease.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from athenaeum.storage import backend as _b
from athenaeum.storage.backend import (
    ANY,
    Backend,
    ConflictError,
    Key,
    LeaseLostError,
    NotFoundError,
)
from athenaeum.storage.lease import (
    JOURNAL,
    LeaseHandle,
    owner_still_holds,
)

__all__ = [
    "GRACE_SECONDS",
    "TXN_LEASE",
    "JOURNAL_PREFIX",
    "QUARANTINE_PREFIX",
    "Resolver",
    "SweepRefused",
    "RecoveryReport",
    "Result",
    "Step",
    "Transaction",
    "TransactionConflict",
    "content_hash",
    "pending_targets",
    "quarantined_journals",
    "recover",
    "sweep",
    "vault_name",
]

log = logging.getLogger(__name__)

#: A transaction ``<id>`` is the object ``journal:txn/<id>``.
JOURNAL_PREFIX = "txn/"
#: The lease every commit, recovery and sweep runs under.
TXN_LEASE = "txn"
#: A journal that cannot be replayed is moved to ``journal:quarantine/<id>``.
QUARANTINE_PREFIX = "quarantine/"
#: A vault version no page references is deleted once it is this old (seconds).
GRACE_SECONDS = 3600.0

APPLIED = "applied"
ALREADY = "already"
SKIPPED = "skipped"

# The order steps run in whatever order they were added.
_VAULT_PUT, _PAGE_PUT, _PAGE_DELETE = 0, 1, 2

#: ``on_step(label)``: ``"journaled"`` once the journal exists, then ``"step:<i>"``
#: after step ``i`` was applied. A test raises from it to stand in for a crash.
StepHook = Callable[[str], None]

#: Held by every commit, recovery and sweep in this process: a sweep never overlaps a writer
#: (across processes the ``txn`` lease does the same).
_WRITE_BARRIER = threading.RLock()


def _reset_barrier_after_fork() -> None:
    global _WRITE_BARRIER
    _WRITE_BARRIER = threading.RLock()


os.register_at_fork(after_in_child=_reset_barrier_after_fork)


class TransactionConflict(ConflictError):
    """A step found its object changed. Steps that did go through stay applied."""

    def __init__(self, skipped: Collection[str], applied: int = 0) -> None:
        super().__init__(f"transaction skipped {sorted(skipped)}: changed since expected")
        self.skipped = tuple(sorted(skipped))
        self.applied = applied


def content_hash(data: bytes) -> str:
    """The address of a vault version: the first 32 hex digits of its SHA-256."""
    return hashlib.sha256(data).hexdigest()[:32]


def vault_name(page_type: str, uid: str, data: bytes) -> str:
    """``records/<page_type>/<uid>/<content_hash>`` for *data*."""
    return f"records/{page_type}/{uid}/{content_hash(data)}"


@dataclass(frozen=True)
class Step:
    """One compare-and-swap ``put`` (``expect``: ``None`` creates, a version swaps) or
    ``delete`` (``expect``: the version to remove) on ``location``'s ``key``."""

    kind: str
    location: str
    key: Key
    expect: str | None
    data: bytes | None = None
    phase: int = _PAGE_PUT

    def label(self) -> str:
        return f"{self.location}:{self.key}"


@dataclass(frozen=True)
class Result:
    """What a commit (or a recovery of one journal) did, step by step."""

    outcomes: tuple[str, ...]

    @property
    def skipped(self) -> int:
        return sum(1 for o in self.outcomes if o == SKIPPED)


@dataclass(frozen=True)
class RecoveryReport:
    replayed: tuple[str, ...] = ()
    held: tuple[str, ...] = ()  # owner still holds its lease
    deferred: tuple[str, ...] = ()  # a location this caller cannot reach
    quarantined: tuple[str, ...] = ()  # unreadable or unapplyable: set aside, with the reason


# ---------------------------------------------------------------------------
# Journal encoding
# ---------------------------------------------------------------------------


def _encode(txn_id: str, owner: LeaseHandle, steps: list[Step]) -> bytes:
    return json.dumps(
        {
            "id": txn_id,
            "owner": {"lease": owner.name, "holder": owner.holder, "fence": owner.fence},
            "steps": [
                {
                    "kind": s.kind,
                    "location": s.location,
                    "namespace": s.key.namespace,
                    "name": s.key.name,
                    "expect": s.expect,
                    "data": None if s.data is None else base64.b64encode(s.data).decode("ascii"),
                    "phase": s.phase,
                }
                for s in steps
            ],
        },
        sort_keys=True,
    ).encode("utf-8")


def _decode(raw: bytes) -> tuple[dict[str, Any], list[Step]]:
    doc = json.loads(raw)
    owner = doc["owner"]
    str(owner["lease"]), str(owner["holder"]), int(owner["fence"])
    steps = [
        Step(
            kind=str(s["kind"]),
            location=str(s["location"]),
            key=Key(str(s["namespace"]), str(s["name"])),
            expect=None if s["expect"] is None else str(s["expect"]),
            data=None if s["data"] is None else base64.b64decode(s["data"]),
            phase=int(s["phase"]),
        )
        for s in doc["steps"]
    ]
    return owner, steps


def _journal_key(txn_id: str) -> Key:
    return Key(JOURNAL, f"{JOURNAL_PREFIX}{txn_id}")


# ---------------------------------------------------------------------------
# Applying steps
# ---------------------------------------------------------------------------


def _apply(step: Step, backend: Backend, lease: LeaseHandle | None, home: Backend | None) -> str:
    """Apply one step by compare-and-swap; never overwrite what changed since."""
    key = step.key
    if step.kind == "put":
        assert step.data is not None
        try:
            if lease is not None and backend is home:
                lease.fenced_put(backend, key, step.data, expect=step.expect)
            else:
                backend.put(key, step.data, expect=step.expect)
            return APPLIED
        except LeaseLostError:
            raise  # a stale fence is not "changed since"
        except ConflictError:
            try:
                return ALREADY if backend.read(key) == step.data else SKIPPED
            except NotFoundError:
                return SKIPPED
    try:
        assert step.expect is not None
        return APPLIED if backend.delete(key, expect=step.expect) else ALREADY
    except ConflictError:
        return ALREADY if backend.stat(key) is None else SKIPPED


#: ``resolve(location, op)``: the backend a step of kind *op* (``"put"`` or ``"delete"``)
#: may use, or ``None`` when this caller cannot reach it for that operation.
Resolver = Callable[[str, str], "Backend | None"]


def _run(
    steps: list[Step],
    backends: Resolver,
    lease: LeaseHandle | None,
    home: Backend | None,
    hook: StepHook | None,
) -> tuple[str, ...] | None:
    """Apply *steps* in order. ``None`` when a step's location cannot be reached."""
    targets = [backends(s.location, s.kind) for s in steps]
    if any(t is None for t in targets):
        return None
    outcomes: list[str] = []
    for index, (step, backend) in enumerate(zip(steps, targets, strict=True)):
        assert backend is not None
        outcomes.append(_apply(step, backend, lease, home))
        if hook is not None:
            hook(f"step:{index}")
    return tuple(outcomes)


def _ordered(steps: list[Step]) -> list[Step]:
    """Stable sort by phase."""
    return sorted(steps, key=lambda step: step.phase)


# ---------------------------------------------------------------------------
# The transaction
# ---------------------------------------------------------------------------


@dataclass
class _Pending:
    steps: list[Step] = field(default_factory=list)


class Transaction:
    """Stages steps, then :meth:`commit` journals and applies them.

    Built by :meth:`athenaeum.storage.facade.StorageFacade.transaction`; usable as a
    context manager (commit on a clean exit, nothing written on an exception).
    *backends* names every location the steps may touch and *home* is the one that
    keeps the journal and the lease (*journal* names a separate backend for them, one
    that outlives the location's own: the facade's is inside the git directory when
    there is one). *gate* is called as ``gate(op, location)`` for
    every step before any backend is touched. *lease* is the lease the commit runs
    under; with none, *acquire_lease* is asked for one for the length of the commit.
    """

    def __init__(
        self,
        *,
        home: str,
        backends: Mapping[str, Backend],
        acquire_lease: Callable[[], LeaseHandle],
        journal: Backend | None = None,
        lease: LeaseHandle | None = None,
        gate: Callable[[str, str], None] | None = None,
        on_step: StepHook | None = None,
    ) -> None:
        if lease is not None and lease.name != TXN_LEASE:
            raise ValueError(
                f"a transaction commits under the {TXN_LEASE} lease, not {lease.name!r}"
            )
        self._home = home
        self._backends = dict(backends)
        self._journal = journal
        self._acquire_lease = acquire_lease
        self._lease = lease
        self._gate = gate
        self._on_step = on_step
        self._pending = _Pending()
        self._done = False

    # -- staging --------------------------------------------------------------

    def _add(self, step: Step) -> int:
        if step.location not in self._backends:
            raise KeyError(f"unknown location {step.location!r}")
        self._pending.steps.append(step)
        return len(self._pending.steps) - 1

    def put(
        self,
        location: str,
        key: Key,
        data: bytes,
        *,
        expect: str | None,
        vault: bool = False,
    ) -> int:
        """Stage a compare-and-swap ``put``. *expect* is required: ``None`` creates,
        a version swaps; ``ANY`` is refused, a transaction never overwrites blind."""
        if expect is ANY:
            raise ValueError("a transaction put needs expect=None or a version, not ANY")
        _b.check_put_expect(expect)
        return self._add(
            Step(
                "put",
                location,
                key,
                expect,
                _b.check_data(data),
                _VAULT_PUT if vault else _PAGE_PUT,
            )
        )

    def put_vault(
        self,
        location: str,
        page_type: str,
        uid: str,
        data: bytes,
        *,
        namespace: str = "pages",
    ) -> str:
        """Stage a new, create-only vault version of *data*; return its content hash.

        The page that references it stores the hash. The version is never rewritten:
        the same bytes address the same object.
        """
        name = vault_name(page_type, uid, data)
        self.put(location, Key(namespace, name), data, expect=None, vault=True)
        return name.rsplit("/", 1)[1]

    def delete(self, location: str, key: Key, *, expect: str) -> int:
        """Stage a page delete by the version *expect*. Its vault versions stay for the sweep."""
        _b.check_delete_expect(expect)
        if expect is ANY:
            raise ValueError("a transaction delete needs the version it removes, not ANY")
        return self._add(Step("delete", location, key, expect, None, _PAGE_DELETE))

    def move(self, location: str, src: Key, dst: Key, *, expect: str) -> None:
        """Create *dst* with *src*'s bytes, then delete *src* (by the version *expect*)."""
        data = self._backends[location].read(src)
        self.put(location, dst, data, expect=None)
        self.delete(location, src, expect=expect)

    # -- committing -----------------------------------------------------------

    def __enter__(self) -> Transaction:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None and not self._done:
            self.commit()

    def commit(self) -> Result:
        """Journal every step, apply them in order, then drop the journal.

        Raises :class:`TransactionConflict` before writing anything when a page's
        expected version is already stale, and after the last step when a step lost a
        race (the others stay applied; the vault versions a lost page write created
        are for :func:`sweep`).
        """
        if self._done:
            raise RuntimeError("transaction already committed")
        self._done = True
        steps = _ordered(self._pending.steps)
        if not steps:
            return Result(())
        if self._gate is not None:
            for step in steps:
                self._gate("put" if step.kind == "put" else "delete", step.location)
        lease = self._lease or self._acquire_lease()  # a fresh one replays orphaned journals
        owned = self._lease is None
        try:
            with _WRITE_BARRIER:
                self._precheck(steps)
                return self._commit_under(steps, lease)
        finally:
            if owned:
                lease.release()

    def _precheck(self, steps: list[Step]) -> None:
        stale: list[str] = []
        for step in steps:
            meta = self._backends[step.location].stat(step.key)
            current = None if meta is None else meta.version
            if step.kind == "put" and step.phase == _VAULT_PUT:
                continue  # create-only and content addressed: a repeat is harmless
            if step.kind == "put" and current != step.expect:
                stale.append(step.label())
            elif step.kind == "delete" and current != step.expect:
                stale.append(step.label())
        if stale:
            raise TransactionConflict(stale)

    def _commit_under(self, steps: list[Step], lease: LeaseHandle) -> Result:
        home = self._backends[self._home]
        journal = self._journal or home
        txn_id = uuid.uuid4().hex
        lease.fenced_put(journal, _journal_key(txn_id), _encode(txn_id, lease, steps), expect=None)
        if self._on_step is not None:
            self._on_step("journaled")
        outcomes = _run(steps, lambda loc, op: self._backends.get(loc), lease, home, self._on_step)
        assert outcomes is not None
        journal.delete(_journal_key(txn_id))
        skipped = [s.label() for s, o in zip(steps, outcomes, strict=True) if o == SKIPPED]
        if skipped:
            raise TransactionConflict(skipped, applied=len(outcomes) - len(skipped))
        return Result(outcomes)


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def recover(
    home: Backend,
    backends: Resolver,
    lease: LeaseHandle,
    *,
    now: float | None = None,
    on_step: StepHook | None = None,
    fenced: Backend | None = None,
) -> RecoveryReport:
    """Replay every journal whose owner lease is not held; the caller holds *lease*.

    *home* is where the journals live; writes to *fenced* (default *home*) are made
    under the lease's fence.

    A journal whose owner still holds its lease (a transaction in flight) is left
    alone. A journal that touches a location *backends* cannot reach is deferred, a
    journal that cannot be read is reported and left. Each replayed journal is
    deleted once every step has been applied or skipped.
    """
    if lease.name != TXN_LEASE:
        raise ValueError(f"recovery runs only under the {TXN_LEASE} lease, not {lease.name!r}")
    with _WRITE_BARRIER:
        return _recover_locked(home, backends, lease, now, on_step, fenced)


def _recover_locked(
    home: Backend,
    backends: Resolver,
    lease: LeaseHandle,
    now: float | None,
    on_step: StepHook | None,
    fenced: Backend | None,
) -> RecoveryReport:
    when = lease.now() if now is None else now
    replayed: list[str] = []
    held: list[str] = []
    deferred: list[str] = []
    quarantined: list[str] = []
    for meta in _b.list_all(home, JOURNAL, JOURNAL_PREFIX):
        txn_id = meta.key.name[len(JOURNAL_PREFIX) :]
        try:
            raw = home.read(meta.key)
        except NotFoundError:
            continue
        try:
            owner, steps = _decode(raw)
        except (ValueError, KeyError, TypeError) as exc:
            _quarantine(home, meta.key, raw, f"unreadable: {type(exc).__name__}")
            quarantined.append(txn_id)
            continue
        if owner_still_holds(home, owner["lease"], owner["holder"], int(owner["fence"]), when):
            held.append(txn_id)
            continue
        try:
            outcomes = _run(steps, backends, lease, fenced or home, on_step)
        except LeaseLostError:
            raise
        except _b.BackendKeyError as exc:
            # A well-formed journal that can never be applied here (a namespace the
            # location no longer maps): set it aside, never wedge the lease.
            _quarantine(home, meta.key, raw, f"cannot be applied: {type(exc).__name__}: {exc}")
            quarantined.append(txn_id)
            continue
        except (_b.BackendError, OSError) as exc:
            # ENOSPC, EACCES, EIO, a flaky backend: transient. Leave the journal where
            # it is and try again at the next acquisition.
            log.warning("transaction journal %s deferred: %s", txn_id, type(exc).__name__)
            deferred.append(txn_id)
            continue
        if outcomes is None:
            deferred.append(txn_id)
            continue
        home.delete(meta.key)
        replayed.append(txn_id)
    return RecoveryReport(tuple(replayed), tuple(held), tuple(deferred), tuple(quarantined))


def _quarantine(home: Backend, key: Key, raw: bytes, reason: str) -> None:
    """Move a journal aside (``journal:quarantine/<id>``, with the reason) and log it."""
    txn_id = key.name[len(JOURNAL_PREFIX) :]
    log.warning("transaction journal %s set aside: %s", txn_id, reason)
    note = json.dumps(
        {"reason": reason, "journal": base64.b64encode(raw).decode("ascii")}, sort_keys=True
    ).encode("utf-8")
    try:
        home.put(Key(JOURNAL, f"{QUARANTINE_PREFIX}{txn_id}"), note, expect=ANY)
        home.delete(key)
    except (_b.BackendError, OSError) as exc:
        # Leave it where it is; the next acquisition tries again. Never wedge the lease.
        log.warning("transaction journal %s could not be set aside: %s", txn_id, type(exc).__name__)


def _quarantined_journal(raw: bytes) -> bytes | None:
    try:
        return base64.b64decode(json.loads(raw)["journal"])
    except (ValueError, KeyError, TypeError):
        return None


def pending_targets(home: Backend) -> set[tuple[str, Key]]:
    """Every ``(location, key)`` a journal still on disk, quarantined ones included,
    will write or delete."""
    found: set[tuple[str, Key]] = set()
    for prefix in (JOURNAL_PREFIX, QUARANTINE_PREFIX):
        for meta in _b.list_all(home, JOURNAL, prefix):
            try:
                raw = home.read(meta.key)
                if prefix == QUARANTINE_PREFIX:
                    inner = _quarantined_journal(raw)
                    if inner is None:
                        continue
                    raw = inner
                _, steps = _decode(raw)
            except (NotFoundError, ValueError, KeyError, TypeError):
                continue
            found.update((s.location, s.key) for s in steps)
    return found


def quarantined_journals(root: Any) -> tuple[str, ...]:
    """Ids of the journals set aside under the location at *root* (empty when none).

    Read only. ``athenaeum doctor`` reports them; each one holds the original journal
    and the reason it could not be replayed.
    """
    from athenaeum.storage.lease import backend_for_root

    try:
        listed = _b.list_all(backend_for_root(root), JOURNAL, QUARANTINE_PREFIX)
    except (_b.BackendError, OSError):
        return ()
    return tuple(m.key.name[len(QUARANTINE_PREFIX) :] for m in listed)


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


class SweepRefused(RuntimeError):
    """The sweep could not read every page that may reference a version; nothing was deleted."""


def _references(
    page_sources: Mapping[str, Backend],
    extract: Callable[[bytes], Iterable[str]],
    skip: tuple[Backend, str, str],
) -> set[str]:
    """Every content hash a page of *page_sources* references, read now.

    Raises :class:`SweepRefused` when any page, or any listing, cannot be read: a
    reference we could not see must never be mistaken for no reference.
    """
    vault, namespace, prefix = skip
    found: set[str] = set()
    for location, backend in page_sources.items():
        try:
            for meta in _b.list_all(backend, "pages", ""):
                if backend is vault and meta.key.name.startswith(prefix):
                    continue  # a vault record, not a page
                try:
                    body = backend.read(meta.key)
                except NotFoundError:
                    continue  # deleted since the listing: it references nothing now
                found.update(extract(body))
        except Exception as exc:
            raise SweepRefused(
                f"cannot read the pages of {location!r} ({type(exc).__name__}); nothing deleted"
            ) from exc
    return found


def sweep(
    vault: Backend,
    location: str,
    lease: LeaseHandle,
    *,
    page_sources: Mapping[str, Backend],
    extract: Callable[[bytes], Iterable[str]],
    home: Backend | None = None,
    namespace: str = "pages",
    prefix: str = "records/",
    grace: float = GRACE_SECONDS,
    now: float | None = None,
) -> list[str]:
    """Delete vault versions under *prefix* that no page references and that are older
    than *grace* seconds; return the names removed.

    The sweep reads the references itself: it scans the ``pages`` of every location in
    *page_sources* and asks *extract* (page bytes in, content hashes out) what each
    references; a page it cannot read makes it refuse (:class:`SweepRefused`) and
    delete nothing. A version a pending journal (*home*) will still write or delete is
    kept too, and so is one whose age is unknown.

    Runs only under the ``txn`` lease, renewed first (a lost lease raises
    :class:`LeaseLostError`). Every commit and recovery runs under that lease too (other
    processes wait for it) and takes the process's write barrier, which the sweep holds
    throughout, so nothing re-references a version between the scan and its delete.
    """
    if lease.name != TXN_LEASE:
        raise ValueError(f"sweep needs the {TXN_LEASE} lease, not {lease.name!r}")
    with _WRITE_BARRIER:
        lease.renew()
        when = lease.now() if now is None else now
        # Journals first: a commit that journals after this point needs the txn lease,
        # which we hold; one journaled before it is read here and again before deleting.
        pending = _pending_names(home, location)
        hashes = _references(page_sources, extract, (vault, namespace, prefix))
        pending |= _pending_names(home, location)
        removed: list[str] = []
        for meta in _b.list_all(vault, namespace, prefix):
            name = meta.key.name
            if name in pending or name.rsplit("/", 1)[-1] in hashes:
                continue
            current = vault.stat(meta.key)
            if current is None or current.modified is None:
                continue
            if when - current.modified.timestamp() < grace:
                continue
            lease.verify()  # still the holder, right now: else nothing more is deleted
            try:
                if vault.delete(meta.key, expect=current.version):
                    removed.append(name)
            except ConflictError:
                continue
        return removed


def _pending_names(home: Backend | None, location: str) -> set[str]:
    if home is None:
        return set()
    return {key.name for loc, key in pending_targets(home) if loc == location}
