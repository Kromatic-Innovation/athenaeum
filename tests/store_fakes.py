# SPDX-License-Identifier: Apache-2.0
"""Reusable in-memory :class:`~athenaeum.storage.filestore.Store` fake (issue athenaeum#976).

Deliberately not buried inside one test module: per
``docs/extending/whole-store-adapter-design.md`` §9.2, S2 (athenaeum#977) needs a
latency-injecting variant of this fake for its op-count benchmark (P5), and S7
(athenaeum#982) runs ``quarantine.py``'s existing test suite against it
alongside :class:`~athenaeum.storage.filestore.FilesystemStore`. Import it as::

    from tests.store_fakes import InMemoryStore

This module is a test helper, not itself a test module (no ``test_`` prefix,
so pytest does not collect it directly); ``tests/test_store_conformance.py``
is what exercises it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from athenaeum.models import parse_frontmatter
from athenaeum.storage.backend import (
    ANY,
    ConflictError,
    Key,
    Meta,
    NotFoundError,
    Page,
    check_data,
    check_delete_expect,
    check_max_bytes,
    check_put_expect,
    page_names,
)
from athenaeum.storage.filestore import (
    OPERATIONAL_SCOPES,
    PERSISTENCE_CLASSES,
    Lease,
    LeaseHeldError,
    ObjectMeta,
    Record,
    Store,
    StoreCapabilities,
    StoreConflictError,
    StoreKey,
)


@dataclass
class _Object:
    data: bytes
    version: str


class _Conflict(StoreConflictError, ConflictError):
    """A refused precondition, catchable as the old protocol's
    :class:`~athenaeum.storage.filestore.StoreConflictError` or the new protocol's
    :class:`~athenaeum.storage.backend.ConflictError`."""


class _Missing(NotFoundError):
    """A missing key: a ``KeyError`` and a ``FileNotFoundError`` at once, which is
    what both protocols' callers catch."""


#: The default of ``put``/``delete``'s ``expect``: "the caller did not say". The
#: old protocol reads that as ``None`` (``put`` creates only; ``delete`` removes
#: unconditionally), the new one as ``ANY`` (overwrite).
_UNSET: Any = object()


@dataclass(frozen=True)
class DualCapabilities(StoreCapabilities):
    """:class:`~athenaeum.storage.filestore.StoreCapabilities` plus the optional-capability
    flags :class:`~athenaeum.storage.backend.Capabilities` declares, so one
    ``capabilities`` attribute serves both protocols. ``append`` is already a
    field of the old class and means the same thing."""

    read_many: bool = True
    read_stream: bool = False
    move: bool = True
    lease: bool = False
    fenced_writes: bool = False
    changes: bool = False
    size: bool = False


class InMemoryStore:
    """A ``dict``-backed :class:`~athenaeum.storage.filestore.Store` fake — no filesystem at all.

    **Dual protocol** (athenaeum#3234): the same instance also implements
    :class:`~athenaeum.storage.backend.Backend`. A method takes either key type
    and dispatches on it: ``StoreKey(surface, key)`` follows the old protocol,
    ``Key(namespace, name)`` the new one, and both address the same objects
    (surface = namespace, key = name). The two differ only in defaults: an
    omitted ``expect`` means create-only for a ``StoreKey`` ``put`` and
    ``ANY`` (overwrite) for a ``Key`` one; ``delete(StoreKey, expect=None)``
    removes unconditionally while ``delete(Key, expect=None)`` is a
    ``TypeError``. ``ANY`` is accepted for either. Declares ``read_many``,
    ``append`` and ``move`` as fast paths; everything else is emulated by the
    helpers in ``athenaeum.storage.backend``.

    Declares the same capability profile as
    :class:`~athenaeum.storage.filestore.FilesystemStore` for everything but ``versioned``
    (``False`` — no git tree to snapshot) so the conformance suite exercises
    identical behavior on both implementations. There is no path
    escape hatch on the capabilities. Version tokens are a content hash rather than
    :class:`~athenaeum.storage.filestore.FilesystemStore`'s ``mtime_ns:size`` — both are
    valid per D3 ("opaque; equality only"), and using a different scheme here
    is a deliberate cross-check that no test or caller accidentally parses a
    version token instead of comparing it.

    ``lease`` (issue athenaeum#979, S4) is real here too, but — deliberately —
    NOT implemented the same way as :class:`~athenaeum.storage.filestore.FilesystemStore`'s
    ``flock``-backed one. There is no kernel to release a mutex when a holder
    dies, so ``ttl_seconds`` does genuine work: a lease name maps to
    ``(token, expiry)`` in :attr:`_leases`, and it is available again once
    ``time.monotonic()`` passes ``expiry`` — the design note's other-adapter
    half of "mapping onto flock for the filesystem adapter and onto a lease
    row / conditional put elsewhere" (§4.6). This is the non-filesystem lease
    path ``tests/test_store_conformance.py``'s expiry test exercises.
    """

    def __init__(self) -> None:
        self._objects: dict[StoreKey, _Object] = {}
        self._leases: dict[str, tuple[str, float]] = {}
        self._lock = threading.RLock()
        self.capabilities: StoreCapabilities = DualCapabilities(
            classes=PERSISTENCE_CLASSES,
            operational_scopes=OPERATIONAL_SCOPES,
            versioned=False,
            purgeable=True,
            compare_and_swap=True,
            leases=True,
            append=True,
            bulk_list=True,
            bulk_read=True,
            cheap_local_scan=True,
        )

    @staticmethod
    def _version_for(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    # -- key mapping (one dict serves both protocols) ----------------------

    @staticmethod
    def _sk(key: StoreKey | Key) -> StoreKey:
        if isinstance(key, Key):
            return StoreKey(surface=key.namespace, key=key.name)
        return key

    @staticmethod
    def _label(key: StoreKey | Key) -> str:
        return str(key) if isinstance(key, Key) else f"{key.surface}:{key.key}"

    # -- reads ------------------------------------------------------------

    def read(self, key: StoreKey | Key, *, max_bytes: int | None = None) -> bytes:
        limit = check_max_bytes(max_bytes)
        with self._lock:
            obj = self._objects.get(self._sk(key))
        if obj is None:
            raise _Missing(f"{self._label(key)} does not exist")
        return obj.data if limit is None else obj.data[:limit]

    def read_many(self, keys: Sequence[Any]) -> dict[Any, bytes]:
        out: dict[Any, bytes] = {}
        with self._lock:
            for key in keys:
                obj = self._objects.get(self._sk(key))
                if obj is not None:
                    out[key] = obj.data
        return out

    def stat(self, key: StoreKey | Key) -> Meta | None:
        with self._lock:
            obj = self._objects.get(self._sk(key))
        if obj is None:
            return None
        sk = self._sk(key)
        return Meta(
            key=Key(sk.surface, sk.key), version=obj.version, size=len(obj.data), modified=None
        )

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        with self._lock:
            names = [k.key for k in self._objects if k.surface == namespace]
            page, nxt = page_names(names, prefix, after, limit)
            items = tuple(
                Meta(
                    key=Key(namespace, name),
                    version=self._objects[StoreKey(namespace, name)].version,
                    size=len(self._objects[StoreKey(namespace, name)].data),
                    modified=None,
                )
                for name in page
            )
        return Page(items=items, next=nxt)

    def iter_meta(self, surface: str, prefix: str = "") -> Iterator[ObjectMeta]:
        for key, obj in sorted(self._objects.items(), key=lambda kv: (kv[0].surface, kv[0].key)):
            if key.surface != surface or not key.key.startswith(prefix):
                continue
            yield ObjectMeta(key=key, version=obj.version, size=len(obj.data))

    def iter_records(self, surface: str, prefix: str = "") -> Iterator[Record]:
        for meta in self.iter_meta(surface, prefix):
            frontmatter, body = parse_frontmatter(self.read(meta.key).decode("utf-8"))
            yield Record(meta=meta, frontmatter=frontmatter, body=body)

    # -- writes -------------------------------------------------------------

    def put(self, key: StoreKey | Key, data: bytes, *, expect: Any = _UNSET) -> str:
        """Old protocol (``StoreKey``): ``None``/omitted creates only, a version
        is compare-and-swap. New protocol (``Key``): omitted is ``ANY``."""
        if expect is _UNSET:
            expect = ANY if isinstance(key, Key) else None
        check_put_expect(expect)
        payload = check_data(data)
        sk = self._sk(key)
        label = self._label(key)
        with self._lock:
            current = self._objects.get(sk)
            if expect is None:
                if current is not None:
                    raise _Conflict(
                        f"put({label}, expect=None) refused: object "
                        "already exists (expect=None is exclusive create)"
                    )
            elif expect is not ANY and (current is None or current.version != expect):
                have = None if current is None else current.version
                raise _Conflict(
                    f"put({label}, expect={expect!r}) refused: current version is {have!r}"
                )
            version = self._version_for(payload)
            self._objects[sk] = _Object(data=payload, version=version)
            return version

    def append(self, key: StoreKey | Key, line: bytes) -> None:
        sk = self._sk(key)
        with self._lock:
            current = self._objects.get(sk)
            data = (current.data if current is not None else b"") + check_data(line)
            self._objects[sk] = _Object(data=data, version=self._version_for(data))

    def delete(self, key: StoreKey | Key, *, expect: Any = _UNSET) -> bool:
        """Old protocol: ``None``/omitted deletes unconditionally. New protocol:
        omitted or ``ANY`` does; ``None`` is a ``TypeError``."""
        if expect is _UNSET or (expect is None and not isinstance(key, Key)):
            expect = ANY
        check_delete_expect(expect)
        sk = self._sk(key)
        label = self._label(key)
        with self._lock:
            current = self._objects.get(sk)
            if current is None:
                if expect is not ANY:
                    raise _Conflict(
                        f"delete({label}, expect={expect!r}) refused: object does not exist"
                    )
                return False
            if expect is not ANY and current.version != expect:
                raise _Conflict(
                    f"delete({label}, expect={expect!r}) refused: "
                    f"current version is {current.version!r}"
                )
            del self._objects[sk]
            return True

    def move(self, src: StoreKey | Key, dst: StoreKey | Key) -> None:
        s, d = self._sk(src), self._sk(dst)
        with self._lock:
            if s not in self._objects:
                raise _Missing(f"move source {self._label(src)} does not exist")
            if d in self._objects:
                raise _Conflict(f"move destination {self._label(dst)} already exists")
            self._objects[d] = self._objects.pop(s)

    # -- recoverability / concurrency / lifecycle ------------------------

    def snapshot(self, label: str) -> str | None:
        return None

    def lease(self, name: str, ttl_seconds: float) -> AbstractContextManager[Lease]:
        return _InMemoryLease(self, name, ttl_seconds)

    def bootstrap(self) -> None:
        """No directory concept to create; matches
        :meth:`~athenaeum.storage.filestore.FilesystemStore.bootstrap`'s non-destructive
        ``mkdir(exist_ok=True)`` by doing nothing to existing state."""


class _InMemoryLease:
    """The ``AbstractContextManager[Lease]`` :meth:`InMemoryStore.lease` returns.

    Genuinely TTL-driven (unlike :class:`athenaeum.storage.filestore.FileLease`, which
    ignores ``ttl_seconds`` because the kernel already reclaims a dead
    holder's ``flock`` — see that class's docstring): a name is unavailable
    only until ``time.monotonic()`` passes the expiry this instance set on
    acquire, so a holder that stops calling :meth:`heartbeat` (or crashes,
    with nothing to release it) is naturally reclaimable once its TTL lapses
    — the "lease row" half of design note §4.6, as opposed to the "flock"
    half.
    """

    def __init__(self, store: InMemoryStore, name: str, ttl_seconds: float) -> None:
        self._store = store
        self._name = name
        self._ttl = ttl_seconds
        self._token: str | None = None

    def __enter__(self) -> Lease:
        now = time.monotonic()
        held = self._store._leases.get(self._name)
        if held is not None and held[1] > now:
            raise LeaseHeldError(
                self._name, {"expires_in_seconds": f"{held[1] - now:.3f}"}
            )
        token = f"{now:.9f}"
        self._store._leases[self._name] = (token, now + self._ttl)
        self._token = token
        return Lease(name=self._name, token=token)

    def heartbeat(self) -> None:
        """Renew: push this lease's expiry another ``ttl_seconds`` out. No-op
        if not currently held (mirrors ``FileLease.heartbeat``)."""
        if self._token is None:
            return
        current = self._store._leases.get(self._name)
        if current is not None and current[0] == self._token:
            self._store._leases[self._name] = (self._token, time.monotonic() + self._ttl)

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._token is None:
            return
        current = self._store._leases.get(self._name)
        if current is not None and current[0] == self._token:
            del self._store._leases[self._name]
        self._token = None


class NoRecoveryStore(InMemoryStore):
    """An :class:`InMemoryStore` declaring NEITHER ``versioned`` nor
    ``purgeable`` (design note §4.4 R1; issue athenaeum#978, slice S3).

    The fake R1's honest-refusal rule is written against: "a destructive
    store operation MUST either (i) run against a surface whose adapter
    declares ``versioned`` ... or (ii) refuse." A store with neither flag
    set is the starkest case — there is no declared alternative at all — so
    injecting this into a Tier-A/Tier-B call site's ``store=`` parameter
    proves the call refuses rather than silently degrading to an
    unrecoverable delete, without needing a real (non-)git-repo fixture.
    Everything else is inherited unchanged from :class:`InMemoryStore`.
    """

    def __init__(self) -> None:
        super().__init__()
        self.capabilities = dataclasses.replace(
            self.capabilities, versioned=False, purgeable=False
        )


class NoCheapScanStore(InMemoryStore):
    """An :class:`InMemoryStore` declaring ``cheap_local_scan=False`` (design
    note §7 honest-refusal rule; issue athenaeum#981, slice S6).

    Stands in for a non-filesystem adapter (remote or encrypted) where a
    full-corpus scan-on-query is a genuine per-query round-trip rather than a
    free local re-read. Injecting this into :meth:`~athenaeum.search.KeywordBackend.query`'s
    ``store=`` parameter proves the backend refuses rather than silently
    paying that cost, without needing a real non-filesystem adapter.
    Everything else is inherited unchanged from :class:`InMemoryStore`.
    """

    def __init__(self) -> None:
        super().__init__()
        self.capabilities = dataclasses.replace(
            self.capabilities, cheap_local_scan=False
        )


class LatencyInjectingStore:
    """Wraps any :class:`~athenaeum.storage.filestore.Store` implementation, counting
    ``iter_meta``/``read_many`` CALLS and optionally sleeping on each one.

    This is the fake design note §3.5 P5 asks for: "The guard is an
    operation-count assertion against a latency-injecting fake adapter."
    Counting calls (not objects/entries) is what makes the S2 (athenaeum#977) op-count
    guard meaningful — a per-page ``stat()``/``read()`` walk costs nothing
    extra on a local filesystem test, so a naive test could pass even with an
    O(N) round-trip design. Injecting a real, non-zero ``latency_seconds`` per
    call and asserting wall-clock time proves the bound holds even when each
    call has a genuine cost: ``iter_meta_calls`` stays 1 and
    ``read_many_calls`` stays at most 1 (batching every changed key)
    regardless of corpus size ``N`` — see
    ``tests/benchmarks/test_index_build_opcount.py``.

    Every other :class:`~athenaeum.storage.filestore.Store` method delegates unchanged to
    *inner* — this fake only instruments the two bulk primitives the design
    note's P1/P3 constraints are about.
    """

    def __init__(self, inner: Store, *, latency_seconds: float = 0.0) -> None:
        self._inner = inner
        self.latency_seconds = latency_seconds
        self.iter_meta_calls = 0
        self.read_many_calls = 0
        self.capabilities = inner.capabilities

    def _sleep(self) -> None:
        if self.latency_seconds:
            time.sleep(self.latency_seconds)

    # -- instrumented bulk primitives (design note P1/P3) ------------------

    def iter_meta(self, surface: str, prefix: str = "") -> Iterator[ObjectMeta]:
        self.iter_meta_calls += 1
        self._sleep()
        yield from self._inner.iter_meta(surface, prefix)

    def read_many(self, keys: Sequence[StoreKey]) -> Mapping[StoreKey, bytes]:
        self.read_many_calls += 1
        self._sleep()
        return self._inner.read_many(keys)

    # -- everything else: unmodified passthrough ---------------------------

    def read(self, key: StoreKey) -> bytes:
        return self._inner.read(key)

    def iter_records(self, surface: str, prefix: str = "") -> Iterator[Record]:
        return self._inner.iter_records(surface, prefix)

    def put(self, key: StoreKey, data: bytes, *, expect: str | None = None) -> str:
        return self._inner.put(key, data, expect=expect)

    def append(self, key: StoreKey, line: bytes) -> None:
        self._inner.append(key, line)

    def delete(self, key: StoreKey, *, expect: str | None = None) -> bool:
        return self._inner.delete(key, expect=expect)

    def move(self, src: StoreKey, dst: StoreKey) -> None:
        self._inner.move(src, dst)

    def snapshot(self, label: str) -> str | None:
        return self._inner.snapshot(label)

    def lease(self, name: str, ttl_seconds: float) -> AbstractContextManager[Lease]:
        return self._inner.lease(name, ttl_seconds)

    def bootstrap(self) -> None:
        self._inner.bootstrap()
