# SPDX-License-Identifier: Apache-2.0
"""The in-memory backend (storage epic athenaeum#3221, athenaeum#3234).

A ``dict`` behind a lock. It declares every fast path: ``read_many``,
``read_stream``, ``append``, ``move``, ``lease``, ``fenced_writes`` and
``changes`` (a change log, so its cursor stays small). ``lease`` and
``fenced_writes`` run the shared emulation under the backend's own lock, so the
lease check and the write are one atomic step (a stale fence is always refused).
Versions come from a counter that grows on every write, so a compare-and-swap
stays strict even after a rewrite with identical bytes.

Layering: tier 0 foundation. Standard library and
:mod:`athenaeum.storage.backend` only.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from athenaeum.storage.backend import (
    ANY,
    Capabilities,
    Change,
    ChangeSet,
    ConflictError,
    InvalidCursorError,
    Key,
    Lease,
    Meta,
    NotFoundError,
    Page,
    check_data,
    check_delete_expect,
    check_max_bytes,
    check_put_expect,
    emulate_acquire_lease,
    emulate_fenced_put,
    emulate_release_lease,
    emulate_renew_lease,
    line_break,
    name_sort_key,
    page_names,
)

__all__ = ["MemoryBackend"]

_CURSOR_TAG = "seq1:"


@dataclass
class _Object:
    data: bytes
    version: str
    modified: datetime


def _any_data(objects: dict[tuple[str, str], _Object], ignoring: Collection[str]) -> bool:
    return any(namespace not in ignoring for namespace, _name in objects)


class MemoryBackend:
    """A thread-safe in-memory :class:`~athenaeum.storage.backend.Backend`."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._objects: dict[tuple[str, str], _Object] = {}
        self._seq = 0
        # (seq, namespace, name, kind) for every write, for ``changes``.
        self._log: list[tuple[int, str, str, str]] = []
        self.capabilities = Capabilities(
            read_many=True,
            read_stream=True,
            append=True,
            move=True,
            lease=True,
            fenced_writes=True,
            changes=True,
            size=True,
        )

    def holds_data(self, *, ignoring: Collection[str] = ()) -> bool:
        """Whether any object is held outside the namespaces *ignoring*."""
        with self._lock:
            return _any_data(self._objects, ignoring)

    def when_ended(self, told: Callable[[bool], None], *, ignoring: Collection[str] = ()) -> None:
        """Call *told* once this backend is gone, with what :meth:`holds_data` said then.

        It may run in any thread, in the middle of a garbage collection, so *told* must
        take no lock. It must not hold this backend, which would then never end.
        """
        objects = self._objects
        ended = weakref.finalize(self, lambda: told(_any_data(objects, ignoring)))
        ended.atexit = False

    # -- internals ------------------------------------------------------

    def _store(self, key: Key, data: bytes) -> str:
        self._seq += 1
        version = f"m{self._seq}"
        self._objects[(key.namespace, key.name)] = _Object(data, version, self._clock())
        self._log.append((self._seq, key.namespace, key.name, "put"))
        return version

    def _remove(self, key: Key) -> None:
        self._seq += 1
        del self._objects[(key.namespace, key.name)]
        self._log.append((self._seq, key.namespace, key.name, "delete"))

    def _meta(self, key: Key, obj: _Object) -> Meta:
        return Meta(key=key, version=obj.version, size=len(obj.data), modified=obj.modified)

    # -- required -------------------------------------------------------

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes:
        limit = check_max_bytes(max_bytes)
        with self._lock:
            obj = self._objects.get((key.namespace, key.name))
            if obj is None:
                raise NotFoundError(f"{key} does not exist")
            return obj.data if limit is None else obj.data[:limit]

    def size(self, key: Key) -> int | None:
        with self._lock:
            obj = self._objects.get((key.namespace, key.name))
            return None if obj is None else len(obj.data)

    def stat(self, key: Key) -> Meta | None:
        with self._lock:
            obj = self._objects.get((key.namespace, key.name))
            return None if obj is None else self._meta(key, obj)

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        with self._lock:
            names = [n for (ns, n) in self._objects if ns == namespace]
            page, nxt = page_names(names, prefix, after, limit)
            items = tuple(
                self._meta(Key(namespace, n), self._objects[(namespace, n)]) for n in page
            )
        return Page(items=items, next=nxt)

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        check_put_expect(expect)
        payload = check_data(data)
        with self._lock:
            current = self._objects.get((key.namespace, key.name))
            if expect is None and current is not None:
                raise ConflictError(f"put({key}, expect=None) refused: object already exists")
            if isinstance(expect, str) and (current is None or current.version != expect):
                have = None if current is None else current.version
                raise ConflictError(f"put({key}, expect={expect!r}) refused: current is {have!r}")
            return self._store(key, payload)

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        check_delete_expect(expect)
        with self._lock:
            current = self._objects.get((key.namespace, key.name))
            if current is None:
                if isinstance(expect, str):
                    raise ConflictError(f"delete({key}, expect={expect!r}) refused: no such object")
                return False
            if isinstance(expect, str) and current.version != expect:
                raise ConflictError(
                    f"delete({key}, expect={expect!r}) refused: current is {current.version!r}"
                )
            self._remove(key)
            return True

    # -- optional: native fast paths -------------------------------------

    def read_many(self, keys: Sequence[Key]) -> dict[Key, bytes]:
        with self._lock:
            return {
                k: self._objects[(k.namespace, k.name)].data
                for k in keys
                if (k.namespace, k.name) in self._objects
            }

    def read_stream(self, key: Key, chunk_size: int = 65536) -> Iterator[bytes]:
        data = self.read(key)
        return (data[i : i + chunk_size] for i in range(0, len(data), chunk_size))

    #: :meth:`append` honours ``whole_lines`` (athenaeum#4219).
    appends_whole_lines = True

    def append(self, key: Key, data: bytes, *, whole_lines: bool = False) -> None:
        payload = check_data(data)
        with self._lock:
            current = self._objects.get((key.namespace, key.name))
            old = current.data if current else b""
            if whole_lines:
                payload = line_break(old[-1:], payload) + payload
            self._store(key, old + payload)

    def move(self, src: Key, dst: Key) -> None:
        with self._lock:
            obj = self._objects.get((src.namespace, src.name))
            if obj is None:
                raise NotFoundError(f"move source {src} does not exist")
            if (dst.namespace, dst.name) in self._objects:
                raise ConflictError(f"move destination {dst} already exists")
            data = obj.data
            self._remove(src)
            self._store(dst, data)

    def acquire_lease(
        self, key: Key, holder: str, ttl_seconds: float, *, now: float | None = None
    ) -> Lease:
        with self._lock:
            return emulate_acquire_lease(self, key, holder, ttl_seconds, now=now)

    def renew_lease(self, lease: Lease, ttl_seconds: float, *, now: float | None = None) -> Lease:
        with self._lock:
            return emulate_renew_lease(self, lease, ttl_seconds, now=now)

    def release_lease(self, lease: Lease) -> bool:
        with self._lock:
            return emulate_release_lease(self, lease)

    def put_fenced(
        self,
        lease: Lease,
        key: Key,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        now: float | None = None,
    ) -> str:
        with self._lock:
            return emulate_fenced_put(self, lease, key, data, expect=expect, now=now)

    def changes(self, namespace: str, cursor: str | None = None, *, prefix: str = "") -> ChangeSet:
        with self._lock:
            now_seq = self._seq
            names = [n for (ns, n) in self._objects if ns == namespace and n.startswith(prefix)]
            if cursor is None:
                found = [
                    Change("put", Key(namespace, n), self._objects[(namespace, n)].version)
                    for n in sorted(names, key=name_sort_key)
                ]
                return ChangeSet(tuple(found), f"{_CURSOR_TAG}{now_seq}")
            if not cursor.startswith(_CURSOR_TAG) or not cursor[len(_CURSOR_TAG) :].isdigit():
                raise InvalidCursorError(f"not a changes cursor from this backend: {cursor[:16]!r}")
            since = int(cursor[len(_CURSOR_TAG) :])
            existed: dict[str, bool] = {}
            touched: set[str] = set()
            for seq, ns, name, kind in self._log:
                if ns != namespace or not name.startswith(prefix):
                    continue
                if seq <= since:
                    existed[name] = kind == "put"
                else:
                    touched.add(name)
            found = []
            for name in sorted(touched, key=name_sort_key):
                before = existed.get(name, False)
                obj = self._objects.get((namespace, name))
                if obj is None and before:
                    found.append(Change("delete", Key(namespace, name)))
                elif obj is not None:
                    found.append(Change("put", Key(namespace, name), obj.version))
            return ChangeSet(tuple(found), f"{_CURSOR_TAG}{now_seq}")
