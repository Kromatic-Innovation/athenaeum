# SPDX-License-Identifier: Apache-2.0
"""Crash-safe multi-key writes over compare-and-swap (athenaeum#3238).

A transaction is a list of *steps*, each a compare-and-swap ``put`` or ``delete``
on one object of one location. The steps run in a fixed order whatever order they
were added in:

1. vault versions are created (create-only, never overwritten),
2. pages are written by compare-and-swap (a create is ``expect=None``; a move
   creates its destination here),
3. pages are deleted (a move deletes its source here),
4. vault versions of a deleted page are deleted, each only when its page's delete
   went through.

So a page never references a vault version that does not exist (create order:
vault, then page), and a vault version is never deleted while a page still
references it (delete order: page, then vault). A vault version is addressed by its
content, ``records/<page_type>/<uid>/<content_hash>``, so an update adds a version
and leaves the old one for :func:`sweep`.

A backend has no multi-key atomic write here, so the transaction writes a journal
first: ``journal:txn/<id>`` (created only, outside history) holding its owner (lease
name, holder, fence) and every step with the version it expects. Replaying a step
is safe at any point: it is applied by compare-and-swap, counted as already applied
when the object holds exactly the bytes the step writes (or is already gone, for a
delete), and **skipped** when the object changed since the journal was written.
:func:`recover` replays the journals of owners that no longer hold their lease, and
runs when a lease is acquired fresh (:func:`athenaeum.storage.lease.acquire`).

:func:`sweep` deletes vault versions no page references, once they are older than a
grace period, and only under the run lease.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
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
    "JOURNAL_PREFIX",
    "RecoveryReport",
    "Result",
    "Step",
    "Transaction",
    "TransactionConflict",
    "content_hash",
    "pending_targets",
    "recover",
    "sweep",
    "vault_name",
]

log = logging.getLogger(__name__)

#: A transaction ``<id>`` is the object ``journal:txn/<id>``.
JOURNAL_PREFIX = "txn/"
#: A vault version no page references is deleted once it is this old (seconds).
GRACE_SECONDS = 3600.0

APPLIED = "applied"
ALREADY = "already"
SKIPPED = "skipped"

# The order steps run in whatever order they were added.
_VAULT_PUT, _PAGE_PUT, _PAGE_DELETE, _VAULT_DELETE = 0, 1, 2, 3

#: ``on_step(label)``: ``"journaled"`` once the journal exists, then ``"step:<i>"``
#: after step ``i`` was applied. A test raises from it to stand in for a crash.
StepHook = Callable[[str], None]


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
    after: int | None = None  # index of the step this one only follows through on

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
    corrupt: tuple[str, ...] = ()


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
                    "after": s.after,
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
            after=None if s["after"] is None else int(s["after"]),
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


def _run(
    steps: list[Step],
    backends: Callable[[str], Backend | None],
    lease: LeaseHandle | None,
    home: Backend | None,
    hook: StepHook | None,
) -> tuple[str, ...] | None:
    """Apply *steps* in order. ``None`` when a step's location cannot be reached."""
    targets = [backends(s.location) for s in steps]
    if any(t is None for t in targets):
        return None
    outcomes: list[str] = []
    for index, (step, backend) in enumerate(zip(steps, targets, strict=True)):
        assert backend is not None
        if step.after is not None and outcomes[step.after] == SKIPPED:
            outcomes.append(SKIPPED)
        else:
            outcomes.append(_apply(step, backend, lease, home))
        if hook is not None:
            hook(f"step:{index}")
    return tuple(outcomes)


def _ordered(steps: list[Step]) -> list[Step]:
    """Stable sort by phase, with ``after`` indices rewritten to the new positions."""
    order = sorted(range(len(steps)), key=lambda i: steps[i].phase)
    position = {old: new for new, old in enumerate(order)}
    return [
        Step(
            s.kind,
            s.location,
            s.key,
            s.expect,
            s.data,
            s.phase,
            None if s.after is None else position[s.after],
        )
        for s in (steps[i] for i in order)
    ]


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

    def delete(
        self,
        location: str,
        key: Key,
        *,
        expect: str,
        vault_versions: Iterable[tuple[str, Key]] = (),
    ) -> int:
        """Stage a page delete; each of *vault_versions* (``(location, key)``) goes
        only after it, and only if it went through."""
        _b.check_delete_expect(expect)
        if expect is ANY:
            raise ValueError("a transaction delete needs the version it removes, not ANY")
        parent = self._add(Step("delete", location, key, expect, None, _PAGE_DELETE))
        for vault_location, vault_key in vault_versions:
            meta = self._backends[vault_location].stat(vault_key)
            if meta is None:
                continue
            self._add(
                Step(
                    "delete",
                    vault_location,
                    vault_key,
                    meta.version,
                    None,
                    _VAULT_DELETE,
                    after=parent,
                )
            )
        return parent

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
            self._precheck(steps)
            return self._commit_under(steps, lease)
        finally:
            if owned:
                lease.release()

    def _precheck(self, steps: list[Step]) -> None:
        stale: list[str] = []
        for step in steps:
            if step.after is not None:
                continue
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
        outcomes = _run(steps, self._backends.get, lease, home, self._on_step)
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
    backends: Callable[[str], Backend | None],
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
    when = lease.now() if now is None else now
    replayed: list[str] = []
    held: list[str] = []
    deferred: list[str] = []
    corrupt: list[str] = []
    for meta in _b.list_all(home, JOURNAL, JOURNAL_PREFIX):
        txn_id = meta.key.name[len(JOURNAL_PREFIX) :]
        try:
            owner, steps = _decode(home.read(meta.key))
        except NotFoundError:
            continue
        except (ValueError, KeyError, TypeError) as exc:
            log.warning("transaction journal %s is unreadable: %s", txn_id, type(exc).__name__)
            corrupt.append(txn_id)
            continue
        if owner_still_holds(home, owner["lease"], owner["holder"], int(owner["fence"]), when):
            held.append(txn_id)
            continue
        outcomes = _run(steps, backends, lease, fenced or home, on_step)
        if outcomes is None:
            deferred.append(txn_id)
            continue
        home.delete(meta.key)
        replayed.append(txn_id)
    return RecoveryReport(tuple(replayed), tuple(held), tuple(deferred), tuple(corrupt))


def pending_targets(home: Backend) -> set[tuple[str, Key]]:
    """Every ``(location, key)`` a journal still on disk will write or delete."""
    found: set[tuple[str, Key]] = set()
    for meta in _b.list_all(home, JOURNAL, JOURNAL_PREFIX):
        try:
            _, steps = _decode(home.read(meta.key))
        except (NotFoundError, ValueError, KeyError, TypeError):
            continue
        found.update((s.location, s.key) for s in steps)
    return found


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


def sweep(
    vault: Backend,
    location: str,
    lease: LeaseHandle,
    *,
    referenced: Collection[str],
    home: Backend | None = None,
    namespace: str = "pages",
    prefix: str = "records/",
    grace: float = GRACE_SECONDS,
    now: float | None = None,
) -> list[str]:
    """Delete vault versions under *prefix* that no page references and that are older
    than *grace* seconds; return the names removed.

    Runs only under the ``run`` lease, which is renewed first (a lease that was lost
    raises :class:`LeaseLostError` and nothing is deleted). *referenced* is every
    vault name a page stores; a name a pending journal will still write or delete is
    kept too (*home* is where those journals live). A version whose age is unknown is
    never deleted.
    """
    if lease.name != "run":
        raise ValueError(f"sweep needs the run lease, not {lease.name!r}")
    lease.renew()
    when = lease.now() if now is None else now
    protected = set(referenced)
    if home is not None:
        protected.update(key.name for loc, key in pending_targets(home) if loc == location)
    removed: list[str] = []
    for meta in _b.list_all(vault, namespace, prefix):
        name = meta.key.name
        if name in protected:
            continue
        current = vault.stat(meta.key)
        if current is None or current.modified is None:
            continue
        if when - current.modified.timestamp() < grace:
            continue
        try:
            if vault.delete(meta.key, expect=current.version):
                removed.append(name)
        except ConflictError:
            continue
    return removed
