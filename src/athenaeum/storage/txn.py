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
A step that *needs* another one is skipped with it, in the commit and in every replay: what a
delete removes may be the only other place of the bytes the page was to get. A delete needs
every page put of its transaction unless its caller names the ones it needs; the journal says
which, and one that does not is read the same way.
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

**``LeaseLostError`` mid-commit means "outcome unknown", never "rolled back".** The
journal is written before the first step, so a holder whose ``txn`` hold is taken over after
that raises :class:`LeaseLostError` from :meth:`Transaction.commit`, writes nothing more, and
leaves its journal in place: the next ``txn`` holder rolls it *forward* (steps already applied
count as done, steps whose object changed since are skipped). A caller that sees the error
must re-read to learn what was applied and must not assume the transaction did not happen. A
loss detected before the journal exists (the lease is already stale at the start) writes
nothing and nothing is replayed. Losing the hold only at the very end, when every step has
run, is not an error: the commit has succeeded, the final journal delete is skipped, and
recovery counts the whole journal as already applied. For the same reason a failed journal
delete after a successful commit is logged, not raised.

**Fencing.** Every put of every step, on every location, goes through
:meth:`LeaseHandle.fenced_put` (atomic where the backend holds the lease object and
declares ``fenced_writes``, check-then-write elsewhere), and every delete is preceded by
:meth:`LeaseHandle.verify`: a holder taken over mid-commit writes nothing more, whichever
location the next step is on (athenaeum#3453).

**Deferred journals.** A journal that fails with a permanent permission error (EACCES,
EPERM, EROFS) is counted in a side record ``journal:deferred/<id>`` (never the journal
itself, never any page bytes); after :data:`MAX_DEFERRALS` it is quarantined. Any other
deferral is recorded too, so ``athenaeum doctor`` can report a journal stuck longer than a
threshold. A journal a *restricted caller* cannot reach is not counted: a privileged
caller replays it.

**Erase.** :func:`scrub_journals` removes the erased uid's steps from every pending and
quarantined journal: the journal is rewritten without them, or deleted when nothing else
remains, so recovery can never write the value back. The rest of a rewritten journal
still replays. An undecodable journal naming the uid is deleted outright.

:func:`sweep` deletes vault versions no page references, once they are older than a
grace period. It scans references and candidates *without* holding ``txn``, then
re-checks only the candidates under ``txn`` and the write barrier, in bounded batches
(athenaeum#3453).

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from athenaeum.storage import backend as _b
from athenaeum.storage.backend import (
    ANY,
    Backend,
    ConflictError,
    Key,
    LeaseHeldError,
    LeaseLostError,
    NotFoundError,
)
from athenaeum.storage.lease import (
    JOURNAL,
    LeaseHandle,
    discard_migration_staging,
    legacy_journal_backend,
    owner_still_holds,
)
from athenaeum.storage.registry import VAULT_RECORD_NAME

__all__ = [
    "BARRIER_WAIT_SECONDS",
    "DEFERRED_PREFIX",
    "DEFERRED_REPORT_SECONDS",
    "ERASE_EPOCH_KEY",
    "GRACE_SECONDS",
    "MAX_DEFERRALS",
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
    "WriteBarrierTimeout",
    "content_hash",
    "deferred_journals",
    "pending_targets",
    "quarantined_journals",
    "bump_erase_epoch",
    "recover",
    "requeue_journal",
    "scrub_journals",
    "sweep",
    "vault_name",
    "write_barrier",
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
#: The side record counting how often a journal was deferred: ``journal:deferred/<id>``.
DEFERRED_PREFIX = "deferred/"
#: A journal failing with a permanent permission error this many times is quarantined.
MAX_DEFERRALS = 5
#: ``athenaeum doctor`` reports a journal still pending after this long (seconds).
DEFERRED_REPORT_SECONDS = 3600.0
#: ``journal:erase-epoch``: bumped by every erase; a transaction staged before it cannot commit.
ERASE_EPOCH_KEY = Key(JOURNAL, "erase-epoch")
#: The in-process write barrier waits this long (seconds), like the cross-process ``txn`` wait.
BARRIER_WAIT_SECONDS = 30.0
#: A sweep deletes at most this many versions per ``txn`` hold, then lets writers in.
SWEEP_BATCH = 64
#: A sweep pauses this long between batches: longer than a waiting writer's backoff cap.
SWEEP_PAUSE_SECONDS = 1.1

APPLIED = "applied"
ALREADY = "already"
SKIPPED = "skipped"

# The order steps run in whatever order they were added.
_VAULT_PUT, _PAGE_PUT, _PAGE_DELETE = 0, 1, 2

#: ``on_step(label)``: ``"journaled"`` once the journal exists, then ``"step:<i>"``
#: after step ``i`` was applied. A test raises from it to stand in for a crash.
StepHook = Callable[[str], None]


class UndoHook(Protocol):
    """Files the undo copy of an object a commit is about to replace or remove.

    *replaced* says that the commit writes the object again rather than removing it.
    Returns the id of the copy, or ``None`` when there was nothing to copy.
    """

    def __call__(self, location: str, key: Key, /, *, replaced: bool) -> str | None: ...


#: Held by every commit, recovery and sweep in this process: a sweep never overlaps a writer
#: (across processes the ``txn`` lease does the same).
_WRITE_BARRIER = threading.RLock()


def _reset_barrier_after_fork() -> None:
    global _WRITE_BARRIER
    _WRITE_BARRIER = threading.RLock()


os.register_at_fork(after_in_child=_reset_barrier_after_fork)


class WriteBarrierTimeout(LeaseHeldError):
    """The in-process write barrier stayed busy for the whole wait; nothing was written."""

    def __init__(self, waited: float) -> None:
        super().__init__(Key(JOURNAL, "write-barrier"), "another thread of this process", 0.0)
        self.args = (f"the in-process write barrier stayed busy for {waited:.0f}s",)


@contextmanager
def write_barrier(timeout: float | None = None) -> Iterator[None]:
    """Hold the process's write barrier, waiting at most *timeout* seconds
    (default :data:`BARRIER_WAIT_SECONDS`); :class:`WriteBarrierTimeout` after that.

    Lock order everywhere: the ``txn`` lease first, then this barrier.
    """
    wait = BARRIER_WAIT_SECONDS if timeout is None else timeout
    barrier = _WRITE_BARRIER
    if not barrier.acquire(timeout=wait):
        raise WriteBarrierTimeout(wait)
    try:
        yield
    finally:
        barrier.release()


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
    #: The number of the step in its transaction, which :attr:`needs` of others name it by.
    id: int = -1
    #: The steps that must be applied before this one may be. ``None``: for a delete, every
    #: page put of the transaction; for a put, none.
    needs: tuple[int, ...] | None = None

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
                    "id": s.id,
                    "needs": None if s.needs is None else list(s.needs),
                }
                for s in _with_needs(steps)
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
            id=int(s.get("id", index)),
            needs=None if s.get("needs") is None else tuple(int(n) for n in s["needs"]),
        )
        for index, s in enumerate(doc["steps"])
    ]
    return owner, _with_needs(steps)


def _with_needs(steps: Sequence[Step]) -> list[Step]:
    """*steps*, each with the steps it needs written out."""
    puts = tuple(s.id for s in steps if s.kind == "put" and s.phase == _PAGE_PUT)
    return [
        s if s.needs is not None else replace(s, needs=puts if s.kind == "delete" else ())
        for s in steps
    ]


def _read_epoch(backend: Backend) -> bytes | None:
    try:
        return backend.read(ERASE_EPOCH_KEY)
    except (NotFoundError, _b.BackendKeyError):
        return None


def bump_erase_epoch(journal: Backend, lease: LeaseHandle) -> None:
    """Move ``journal:erase-epoch`` (fenced). Every transaction staged earlier then refuses
    to commit (:class:`TransactionConflict`): an erase must not be undone by a commit that
    was staged before it and carries the erased bytes. Coarse on purpose: any erase
    invalidates every transaction in flight; they are cheap to stage again."""
    lease.fenced_put(journal, ERASE_EPOCH_KEY, uuid.uuid4().hex.encode("ascii"), expect=ANY)


def _journal_key(txn_id: str) -> Key:
    return Key(JOURNAL, f"{JOURNAL_PREFIX}{txn_id}")


# ---------------------------------------------------------------------------
# Applying steps
# ---------------------------------------------------------------------------


def _apply(step: Step, backend: Backend, lease: LeaseHandle | None) -> str:
    """Apply one step by compare-and-swap; never overwrite what changed since.

    Under a lease every step is fenced, on whichever location it touches: a put goes
    through :meth:`LeaseHandle.fenced_put`, a delete is preceded by
    :meth:`LeaseHandle.verify`.
    """
    key = step.key
    if step.kind == "put":
        assert step.data is not None
        try:
            if lease is not None:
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
    if lease is not None:
        lease.verify()  # outside the try: a lost lease is not "changed since"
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
    hook: StepHook | None,
) -> tuple[str, ...] | None:
    """Apply *steps* in order. ``None`` when a step's location cannot be reached.

    A step is skipped when one it needs was skipped, or is not in *steps* any more because an
    erase took it out of the journal.
    """
    steps = _with_needs(steps)
    targets = [backends(s.location, s.kind) for s in steps]
    if any(t is None for t in targets):
        return None
    outcomes: list[str] = []
    done: set[int] = set()
    for index, (step, backend) in enumerate(zip(steps, targets, strict=True)):
        assert backend is not None
        ready = done.issuperset(step.needs or ())
        outcomes.append(_apply(step, backend, lease) if ready else SKIPPED)
        if outcomes[-1] != SKIPPED:
            done.add(step.id)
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
        screen: Callable[[str, Key, bytes], bytes] | None = None,
        applied: Callable[[Sequence[Step], Sequence[str]], None] | None = None,
        undo: UndoHook | None = None,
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
        #: ``screen(location, key, data) -> data``: called on every staged page ``put``
        #: (not a vault version) before it is held, so nothing unscreened is ever journalled.
        self._screen = screen
        #: ``applied(steps, outcomes)``: called once the steps have run, before the journal goes.
        self._applied = applied
        #: ``undo(location, key, replaced=...)``: files the current bytes of an object a step
        #: replaces or removes in the undo area (athenaeum#3790), once per object, after the
        #: pre-check and before the journal; a failure refuses the commit before anything
        #: is written.
        self._undo = undo
        self._pending = _Pending()
        self._done = False
        # The erase epoch at staging time: an erase since then voids this transaction.
        self._epoch = _read_epoch(journal or self._backends[home])

    # -- staging --------------------------------------------------------------

    def _add(self, step: Step) -> int:
        if step.location not in self._backends:
            raise KeyError(f"unknown location {step.location!r}")
        number = len(self._pending.steps)
        for needed in step.needs or ():
            if not 0 <= needed < number or self._pending.steps[needed].phase > step.phase:
                raise ValueError(f"a step cannot need step {needed}, which does not run before it")
        self._pending.steps.append(replace(step, id=number))
        return number

    def put(
        self,
        location: str,
        key: Key,
        data: bytes,
        *,
        expect: str | None,
        vault: bool = False,
        needs: Collection[int] = (),
    ) -> int:
        """Stage a compare-and-swap ``put``. *expect* is required: ``None`` creates,
        a version swaps; ``ANY`` is refused, a transaction never overwrites blind.
        It is skipped when one of the steps *needs*, staged before it, was skipped."""
        if expect is ANY:
            raise ValueError("a transaction put needs expect=None or a version, not ANY")
        _b.check_put_expect(expect)
        if self._screen is not None and not vault:
            data = self._screen(location, key, _b.check_data(data))
        return self._add(
            Step(
                "put",
                location,
                key,
                expect,
                _b.check_data(data),
                _VAULT_PUT if vault else _PAGE_PUT,
                needs=tuple(needs),
            )
        )

    def staged(self, step: int) -> bytes | None:
        """The bytes the staged *step* writes, as the screen left them."""
        return self._pending.steps[step].data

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

    def delete(
        self, location: str, key: Key, *, expect: str, needs: Collection[int] | None = None
    ) -> int:
        """Stage a page delete by the version *expect*. Its vault versions stay for the sweep.

        It is skipped when one of the steps *needs*, staged before it, was skipped; without
        *needs*, when any page put of the transaction was."""
        _b.check_delete_expect(expect)
        if expect is ANY:
            raise ValueError("a transaction delete needs the version it removes, not ANY")
        wanted = None if needs is None else tuple(needs)
        return self._add(Step("delete", location, key, expect, None, _PAGE_DELETE, needs=wanted))

    def move(self, location: str, src: Key, dst: Key, *, expect: str) -> None:
        """Create *dst* with *src*'s bytes, then delete *src* (by the version *expect*)."""
        data = self._backends[location].read(src)
        made = self.put(location, dst, data, expect=None)
        self.delete(location, src, expect=expect, needs=(made,))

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
        are for :func:`sweep`). Raises :class:`LeaseLostError` when the ``txn`` hold was
        taken over: the outcome is then unknown, not rolled back (see the module
        docstring), and the next holder's recovery rolls the journal forward. Once every
        step has run the commit has succeeded: a journal that then cannot be deleted is
        left for recovery and never raised.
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
            with write_barrier():
                self._precheck(steps)
                self._file_undo(steps)
                return self._commit_under(steps, lease)
        finally:
            if owned:
                lease.release()

    def _precheck(self, steps: list[Step]) -> None:
        stale: list[str] = []
        if _read_epoch(self._journal or self._backends[self._home]) != self._epoch:
            raise TransactionConflict(["erase-epoch"])  # staged before an erase: re-stage
        for step in steps:
            meta = self._backends[step.location].stat(step.key)
            current = None if meta is None else meta.version
            if step.kind == "put" and step.phase == _VAULT_PUT:
                continue  # create-only and content addressed: a repeat is harmless
            if current != step.expect and not self._same_object(step, current):
                stale.append(step.label())
        if stale:
            raise TransactionConflict(stale)

    def _file_undo(self, steps: list[Step]) -> None:
        """One undo copy per object the commit replaces or removes (athenaeum#3790).

        A step that creates (``expect`` ``None``) and a vault version replace nothing. An
        object two steps touch is copied once, with its bytes from before the commit.
        """
        if self._undo is None:
            return
        seen: set[tuple[str, Key]] = set()
        # Whether the commit leaves the object there is what its last step does.
        last = {(step.location, step.key): step.kind for step in steps}
        for step in steps:
            if step.phase == _VAULT_PUT or step.expect is None:
                continue
            target = (step.location, step.key)
            if target in seen:
                continue
            seen.add(target)
            self._undo(step.location, step.key, replaced=last[target] == "put")

    def _same_object(self, step: Step, current: str | None) -> bool:
        """Whether *step*'s expected version names the object now at its key.

        A backend may report a cheaper token from ``list`` than from ``stat``; ``put``
        and ``delete`` accept either while the object is unchanged, so the pre-check
        asks the backend instead of comparing strings (athenaeum#3666).
        """
        if current is None or step.expect is None:
            return False
        check = getattr(self._backends[step.location], "version_matches", None)
        return bool(check is not None and check(step.key, step.expect))

    def _commit_under(self, steps: list[Step], lease: LeaseHandle) -> Result:
        home = self._backends[self._home]
        journal = self._journal or home
        txn_id = uuid.uuid4().hex
        journal_version = lease.fenced_put(
            journal, _journal_key(txn_id), _encode(txn_id, lease, steps), expect=None
        )
        if self._on_step is not None:
            self._on_step("journaled")
        outcomes = _run(steps, lambda loc, op: self._backends.get(loc), lease, self._on_step)
        assert outcomes is not None
        if self._applied is not None:
            self._applied(steps, outcomes)
        _drop_journal(journal, lease, txn_id, journal_version)
        skipped = [s.label() for s, o in zip(steps, outcomes, strict=True) if o == SKIPPED]
        if skipped:
            raise TransactionConflict(skipped, applied=len(outcomes) - len(skipped))
        return Result(outcomes)


def _drop_journal(journal: Backend, lease: LeaseHandle, txn_id: str, version: str) -> None:
    """Delete the journal of a commit whose every step ran, never raising for it.

    The commit has succeeded by now: a journal that cannot be dropped (the hold ran out,
    the object changed or is gone, the backend failed) is logged and left for recovery,
    which counts every one of its steps as already applied and then deletes it. The
    delete is a compare-and-swap on the version this commit wrote, so it cannot remove a
    journal rewritten by an erase (:func:`scrub_journals`) or already replayed by a
    successor.
    """
    key = _journal_key(txn_id)
    try:
        lease.verify()
        journal.delete(key, expect=version)
    except LeaseLostError:
        log.warning("transaction %s: hold lost before its journal was dropped", txn_id)
    except NotFoundError:
        log.debug("transaction %s: journal already gone (replayed by a successor)", txn_id)
    except ConflictError:
        # Rewritten (an erase) or replaced: not the journal this commit wrote, so not ours to drop.
        log.debug("transaction %s: journal changed since it was written; left alone", txn_id)
    except (_b.BackendError, OSError) as exc:
        log.warning(
            "transaction %s committed but its journal was left for recovery: %s",
            txn_id,
            type(exc).__name__,
        )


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
) -> RecoveryReport:
    """Replay every journal whose owner lease is not held; the caller holds *lease*.

    *home* is where the journals live. Every replayed step is fenced by *lease*.

    A journal whose owner still holds its lease (a transaction in flight) is left
    alone. A journal that touches a location *backends* cannot reach is deferred, a
    journal that cannot be read is reported and left. Each replayed journal is
    deleted once every step has been applied or skipped.
    """
    if lease.name != TXN_LEASE:
        raise ValueError(f"recovery runs only under the {TXN_LEASE} lease, not {lease.name!r}")
    with write_barrier():
        return _recover_locked(home, backends, lease, now, on_step)


def _recover_locked(
    home: Backend,
    backends: Resolver,
    lease: LeaseHandle,
    now: float | None,
    on_step: StepHook | None,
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
            _quarantine(home, lease, meta.key, raw, f"unreadable: {type(exc).__name__}")
            quarantined.append(txn_id)
            continue
        if owner_still_holds(home, owner["lease"], owner["holder"], int(owner["fence"]), when):
            held.append(txn_id)
            continue
        try:
            outcomes = _run(steps, backends, lease, on_step)
        except LeaseLostError:
            raise
        except _b.BackendKeyError as exc:
            # A well-formed journal that can never be applied here (a namespace the
            # location no longer maps): set it aside, never wedge the lease.
            _quarantine(
                home, lease, meta.key, raw, f"cannot be applied: {type(exc).__name__}: {exc}"
            )
            quarantined.append(txn_id)
            continue
        except (_b.BackendError, OSError) as exc:
            # ENOSPC, EACCES, EIO, a flaky backend: left in place, tried again at the next
            # acquisition. A permanent permission error is counted; only MAX_DEFERRALS of
            # them spread over DEFERRED_REPORT_SECONDS quarantine the journal (a flap of
            # a few seconds never does; the doctor lists both).
            count, first = _note_deferral(home, lease, txn_id, exc, when)
            if count >= MAX_DEFERRALS and when - first >= DEFERRED_REPORT_SECONDS:
                _quarantine(
                    home,
                    lease,
                    meta.key,
                    raw,
                    f"deferred {count} times over {(when - first) / 3600:.1f}h on a permanent "
                    f"error: {_errno_name(exc)}",
                )
                quarantined.append(txn_id)
                continue
            log.warning("transaction journal %s deferred: %s", txn_id, type(exc).__name__)
            deferred.append(txn_id)
            continue
        if outcomes is None:
            deferred.append(txn_id)  # a caller that cannot reach it: a privileged one replays it
            continue
        lease.verify()
        home.delete(meta.key)
        _clear_deferral(home, lease, txn_id)
        replayed.append(txn_id)
    return RecoveryReport(tuple(replayed), tuple(held), tuple(deferred), tuple(quarantined))


_PERMANENT_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def _permanent(exc: BaseException) -> bool:
    """Whether *exc* is an operating-system permission error that waiting will not fix.

    An authorizer's refusal (``AccessDenied``, a ``PermissionError``) is not one: it says
    this caller cannot, not that nobody can.
    """
    from athenaeum.storage.authz import AccessDenied

    if isinstance(exc, AccessDenied):
        return False
    return isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and exc.errno in _PERMANENT_ERRNOS
    )


def _errno_name(exc: BaseException) -> str:
    code = getattr(exc, "errno", None)
    return (
        errno.errorcode.get(code, type(exc).__name__)
        if isinstance(code, int)
        else type(exc).__name__
    )


def _deferred_key(txn_id: str) -> Key:
    return Key(JOURNAL, f"{DEFERRED_PREFIX}{txn_id}")


def _note_deferral(
    home: Backend, lease: LeaseHandle, txn_id: str, exc: BaseException, when: float
) -> tuple[int, float]:
    """Record one more deferral of *txn_id* in ``journal:deferred/<id>``; return
    ``(permanent_count, first_seen)``.

    Only a permanent permission error (see :func:`_permanent`) raises the count; any other
    failure just keeps the record (and its first time) fresh for the doctor. The record
    holds only counts, times and an error name. A failure to write it is logged and the
    count comes back as 0: it never wedges the lease or quarantines anything.
    """
    key = _deferred_key(txn_id)
    count, first = 0, when
    try:
        previous = json.loads(home.read(key))
        count, first = int(previous["count"]), float(previous["first"])
    except (NotFoundError, ValueError, KeyError, TypeError, _b.BackendError, OSError):
        pass
    if _permanent(exc):
        count += 1
    note = json.dumps(
        {"count": count, "first": first, "last": when, "error": _errno_name(exc)}, sort_keys=True
    ).encode("utf-8")
    try:
        lease.fenced_put(home, key, note, expect=ANY)
    except LeaseLostError:
        raise
    except (_b.BackendError, OSError) as write_exc:
        log.warning(
            "transaction journal %s: deferral not recorded: %s", txn_id, type(write_exc).__name__
        )
        return 0, when
    return count, first


def _clear_deferral(home: Backend, lease: LeaseHandle, txn_id: str) -> None:
    lease.verify()
    try:
        home.delete(_deferred_key(txn_id))
    except (_b.BackendError, OSError):
        pass


def _quarantine(home: Backend, lease: LeaseHandle, key: Key, raw: bytes, reason: str) -> None:
    """Move a journal aside (``journal:quarantine/<id>``, with the reason) and log it.

    Fenced: a recoverer taken over mid-way writes nothing into quarantine."""
    txn_id = key.name[len(JOURNAL_PREFIX) :]
    log.warning("transaction journal %s set aside: %s", txn_id, reason)
    note = json.dumps(
        {"reason": reason, "journal": base64.b64encode(raw).decode("ascii")}, sort_keys=True
    ).encode("utf-8")
    try:
        lease.fenced_put(home, Key(JOURNAL, f"{QUARANTINE_PREFIX}{txn_id}"), note, expect=ANY)
        lease.verify()
        home.delete(key)
    except LeaseLostError:
        raise
    except (_b.BackendError, OSError) as exc:
        # Leave it where it is; the next acquisition tries again. Never wedge the lease.
        log.warning("transaction journal %s could not be set aside: %s", txn_id, type(exc).__name__)
        return
    _clear_deferral(home, lease, txn_id)


def requeue_journal(home: Backend, lease: LeaseHandle, txn_id: str) -> None:
    """Move ``journal:quarantine/<id>`` back to ``journal:txn/<id>`` so the next lease
    acquisition replays it again (fenced; the caller holds the ``txn`` lease).

    For a journal that was set aside for a reason since fixed (a permission error cleared,
    a location mapped again). Raises :class:`NotFoundError` when there is no such
    quarantined journal, and :class:`ValueError` when its original journal cannot be
    decoded (nothing to replay) or ``txn/<id>`` exists already.
    """
    if lease.name != TXN_LEASE:
        raise ValueError(f"requeueing runs only under the {TXN_LEASE} lease, not {lease.name!r}")
    note = home.read(Key(JOURNAL, f"{QUARANTINE_PREFIX}{txn_id}"))
    inner = _quarantined_journal(note)
    if inner is None:
        raise ValueError(f"quarantined journal {txn_id} has no original journal to requeue")
    try:
        _decode(inner)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"quarantined journal {txn_id} cannot be decoded: {exc}") from exc
    try:
        lease.fenced_put(home, _journal_key(txn_id), inner, expect=None)
    except ConflictError as exc:
        if isinstance(exc, LeaseLostError):
            raise
        raise ValueError(f"journal txn/{txn_id} already exists") from exc
    lease.verify()
    home.delete(Key(JOURNAL, f"{QUARANTINE_PREFIX}{txn_id}"))
    _clear_deferral(home, lease, txn_id)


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


def deferred_journals(
    root: Any,
    *,
    now: float | None = None,
    threshold: float = DEFERRED_REPORT_SECONDS,
) -> tuple[tuple[str, float, int], ...]:
    """``(id, age_seconds, deferrals)`` of every ``txn/`` journal still pending after
    *threshold* seconds, oldest first (empty when none).

    A commit deletes its journal within moments, so one this old is stuck: its owner is
    gone and a replay keeps failing, or no caller that can reach every location it
    touches has acquired ``txn``. The age counts from the first recorded deferral, else
    from the journal's last change. Read only.
    """
    from athenaeum.storage.lease import backend_for_root

    when = time.time() if now is None else now
    try:
        home = backend_for_root(root)
        listed = _b.list_all(home, JOURNAL, JOURNAL_PREFIX)
    except (_b.BackendError, OSError):
        return ()
    found: list[tuple[str, float, int]] = []
    for meta in listed:
        txn_id = meta.key.name[len(JOURNAL_PREFIX) :]
        started = meta.modified.timestamp() if meta.modified is not None else None
        count = 0
        try:
            record = json.loads(home.read(_deferred_key(txn_id)))
            count = int(record["count"])
            started = (
                min(float(record["first"]), started)
                if started is not None
                else float(record["first"])
            )
        except (NotFoundError, ValueError, KeyError, TypeError, _b.BackendError, OSError):
            pass
        if started is None:
            continue
        age = when - started
        if age > threshold:
            found.append((txn_id, age, count))
    return tuple(sorted(found, key=lambda item: -item[1]))


# ---------------------------------------------------------------------------
# Erase: scrubbing journals
# ---------------------------------------------------------------------------


def _scrub_body(
    body: bytes, match: Callable[[Step], bool], markers: Collection[bytes]
) -> tuple[str, bytes | None]:
    """``("keep", None)``, ``("delete", None)`` or ``("rewrite", new_body)`` for a journal body."""
    try:
        doc = json.loads(body)
        entries = list(doc["steps"])
        _, steps = _decode(body)  # a journal we can replay is a journal we can filter
        for entry, step in zip(entries, steps, strict=True):
            # Written out while all are there: what needs a step taken out must not run.
            entry["id"], entry["needs"] = step.id, list(step.needs or ())
    except (ValueError, KeyError, TypeError):
        # Cannot be parsed, so cannot be filtered: delete it when it names what is erased.
        return ("delete", None) if any(m in body for m in markers) else ("keep", None)
    kept = [
        e
        for e in entries
        if not match(
            Step(
                kind=str(e["kind"]),
                location=str(e["location"]),
                key=Key(str(e["namespace"]), str(e["name"])),
                expect=None,
                phase=int(e["phase"]),
            )
        )
    ]
    if len(kept) == len(entries):
        return "keep", None
    if not kept:
        return "delete", None
    doc["steps"] = kept
    return "rewrite", json.dumps(doc, sort_keys=True).encode("utf-8")


def scrub_journals(
    home: Backend,
    lease: LeaseHandle,
    *,
    match: Callable[[Step], bool],
    markers: Collection[bytes] = (),
) -> tuple[str, ...]:
    """Remove every step *match*es from every pending and quarantined journal.

    Each journal is rewritten without those steps (id, owner and the other steps
    unchanged; a quarantine note keeps its reason) or deleted when nothing else is left,
    so no replay can write the erased data back. The remaining steps still replay. A
    journal that cannot be parsed is deleted when its raw bytes contain any of *markers*.
    Returns the ids touched. The caller holds *lease* (``txn``) and the write barrier;
    every write is fenced by it. While a move of the journal out of the pre-``git init``
    location is unfinished that location is scrubbed too, and migration staging copies are
    deleted.
    """
    if lease.name != TXN_LEASE:
        raise ValueError(f"scrubbing runs only under the {TXN_LEASE} lease, not {lease.name!r}")
    touched: list[str] = []
    stores = [home]
    unfinished = legacy_journal_backend(home)  # a move out of the pre-git location not done
    if unfinished is not None:
        stores.append(unfinished)
    for store in stores:
        for prefix in (JOURNAL_PREFIX, QUARANTINE_PREFIX):
            quarantined = prefix == QUARANTINE_PREFIX
            for meta in _b.list_all(store, JOURNAL, prefix):
                txn_id = meta.key.name[len(prefix) :]
                for _ in range(3):
                    found = store.stat(meta.key)
                    if found is None:
                        break
                    try:
                        raw = store.read(meta.key)
                    except NotFoundError:
                        break
                    note: dict[str, Any] | None = None
                    body: bytes | None = raw
                    if quarantined:
                        try:
                            note = json.loads(raw)
                            body = base64.b64decode(note["journal"])
                        except (ValueError, KeyError, TypeError):
                            note, body = None, raw  # an unparsable note: judge its raw bytes
                    assert body is not None
                    verdict, new_body = _scrub_body(body, match, markers)
                    if verdict == "keep":
                        break
                    lease.verify()
                    try:
                        if verdict == "delete":
                            store.delete(meta.key, expect=found.version)
                        else:
                            assert new_body is not None
                            if note is not None:
                                note["journal"] = base64.b64encode(new_body).decode("ascii")
                                new_body = json.dumps(note, sort_keys=True).encode("utf-8")
                            lease.fenced_put(store, meta.key, new_body, expect=found.version)
                    except ConflictError:
                        continue  # changed under us: read it again
                    if verdict == "delete":
                        _clear_deferral(store, lease, txn_id)
                    touched.append(txn_id)
                    break

    discard_migration_staging(home)
    return tuple(touched)


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


class SweepRefused(RuntimeError):
    """The sweep could not read every page that may reference a version; nothing was deleted."""


def _is_vault_record(backend: Backend, name: str, skip: tuple[Backend, str, str]) -> bool:
    vault, _namespace, prefix = skip
    return backend is vault and name.startswith(prefix)


def _references(
    page_sources: Mapping[str, Backend],
    extract: Callable[[bytes], Iterable[str]],
    skip: tuple[Backend, str, str],
) -> set[str]:
    """Every content hash a page of *page_sources* references, read now.

    Raises :class:`SweepRefused` when any page, or any listing, cannot be read: a
    reference we could not see must never be mistaken for no reference.
    """
    found: set[str] = set()
    for location, backend in page_sources.items():
        try:
            for meta in _b.list_all(backend, "pages", ""):
                if _is_vault_record(backend, meta.key.name, skip):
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


def _changed_references(
    page_sources: Mapping[str, Backend],
    cursors: dict[str, str],
    extract: Callable[[bytes], Iterable[str]],
    skip: tuple[Backend, str, str],
) -> set[str]:
    """Hashes referenced by pages created or changed since *cursors*; advances them."""
    found: set[str] = set()
    for location, backend in page_sources.items():
        try:
            result = _b.changes(backend, "pages", cursors[location])
            cursors[location] = result.cursor
            for change in result.changes:
                if change.kind != "put" or _is_vault_record(backend, change.key.name, skip):
                    continue
                try:
                    body = backend.read(change.key)
                except NotFoundError:
                    continue
                found.update(extract(body))
        except Exception as exc:
            raise SweepRefused(
                f"cannot re-read the pages of {location!r} ({type(exc).__name__}); nothing deleted"
            ) from exc
    return found


def sweep(
    vault: Backend,
    location: str,
    lease: LeaseHandle | Callable[[], LeaseHandle],
    *,
    page_sources: Mapping[str, Backend],
    extract: Callable[[bytes], Iterable[str]],
    home: Backend | None = None,
    namespace: str = "pages",
    prefix: str = "records/",
    grace: float = GRACE_SECONDS,
    now: float | None = None,
    batch: int = SWEEP_BATCH,
    pause: float = SWEEP_PAUSE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Delete vault versions under *prefix* that no page references and that are older
    than *grace* seconds; return the names removed.

    The scan (every page of *page_sources* through *extract*, then the candidate list)
    runs **without** the ``txn`` lease and without the write barrier, so commits go on
    meanwhile. A page it cannot read makes it refuse (:class:`SweepRefused`).

    The deletes run in batches of *batch*, each under the ``txn`` lease and the write
    barrier. Before the first delete of a batch the sweep re-reads the pending journals'
    targets and every page created or changed since the scan started (a change cursor
    taken before the scan), and drops any candidate those reference. It calls
    :meth:`LeaseHandle.verify` before every delete: a lost lease raises
    :class:`LeaseLostError` and nothing more is deleted. Between batches it lets go and
    waits *pause* seconds, so a writer that backs off for up to a second gets in.

    *lease* is a callable returning a fresh ``txn`` lease, taken and released per batch
    (the facade's way), or a handle the caller already holds: then the whole sweep,
    scan included, runs inside the caller's hold, and only the barrier is released
    between batches.
    """
    fresh: Callable[[], LeaseHandle] | None = None
    if isinstance(lease, LeaseHandle):
        if lease.name != TXN_LEASE:
            raise ValueError(f"sweep needs the {TXN_LEASE} lease, not {lease.name!r}")
    else:
        fresh = lease
    skip = (vault, namespace, prefix)
    cursors: dict[str, str] = {}
    try:
        for name, backend in page_sources.items():
            cursors[name] = _b.changes(backend, "pages").cursor
    except Exception as exc:
        raise SweepRefused(f"cannot snapshot the pages ({type(exc).__name__})") from exc
    hashes = _references(page_sources, extract, skip)
    when = now if now is not None else time.time()
    candidates: list[str] = []
    for meta in _b.list_all(vault, namespace, prefix):
        name = meta.key.name
        if VAULT_RECORD_NAME.search(name):
            continue  # a routed value record, not a version: no page references it by hash
        if name.rsplit("/", 1)[-1] in hashes:
            continue
        current = vault.stat(meta.key)
        if current is None or current.modified is None:
            continue  # age unknown: kept
        if when - current.modified.timestamp() < grace:
            continue
        candidates.append(name)
    removed: list[str] = []
    size = max(batch, 1)
    for start in range(0, len(candidates), size):
        if start:
            sleep(pause)
        held = fresh() if fresh is not None else lease
        assert isinstance(held, LeaseHandle)
        try:
            if held.name != TXN_LEASE:
                raise ValueError(f"sweep needs the {TXN_LEASE} lease, not {held.name!r}")
            with write_barrier():
                held.renew()  # still the holder, right now: else nothing is deleted
                removed.extend(
                    _delete_batch(
                        vault,
                        location,
                        held,
                        candidates[start : start + size],
                        hashes,
                        cursors,
                        page_sources,
                        extract,
                        home,
                        namespace,
                        skip,
                        when,
                        grace,
                    )
                )
        finally:
            if fresh is not None:
                held.release()
    return removed


def _delete_batch(
    vault: Backend,
    location: str,
    lease: LeaseHandle,
    names: list[str],
    hashes: set[str],
    cursors: dict[str, str],
    page_sources: Mapping[str, Backend],
    extract: Callable[[bytes], Iterable[str]],
    home: Backend | None,
    namespace: str,
    skip: tuple[Backend, str, str],
    when: float,
    grace: float,
) -> list[str]:
    """Re-check *names* against what changed since the scan, then delete the survivors.

    Runs under ``txn`` and the write barrier, so nothing commits meanwhile.
    """
    pending = _pending_names(home, location)
    hashes |= _changed_references(page_sources, cursors, extract, skip)
    removed: list[str] = []
    for name in names:
        if name in pending or VAULT_RECORD_NAME.search(name):
            continue
        if name.rsplit("/", 1)[-1] in hashes:
            continue
        key = Key(namespace, name)
        current = vault.stat(key)
        if current is None or current.modified is None:
            continue
        if when - current.modified.timestamp() < grace:
            continue
        lease.verify()  # still the holder, right now: else nothing more is deleted
        try:
            if vault.delete(key, expect=current.version):
                removed.append(name)
        except ConflictError:
            continue
    return removed


def _pending_names(home: Backend | None, location: str) -> set[str]:
    if home is None:
        return set()
    return {key.name for loc, key in pending_targets(home) if loc == location}
