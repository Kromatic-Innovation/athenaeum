# SPDX-License-Identifier: Apache-2.0
"""How the helpers in ``storage.backend`` choose between a backend's fast path and
their emulation, and what the emulations do at their edges (athenaeum#3234).

``test_backend_conformance.py`` runs the same behavioral suite over both paths;
this module pins the dispatch itself and the failure modes the suite cannot reach.
"""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum.storage import backend as b
from athenaeum.storage.backend import (
    ANY,
    Capabilities,
    ConflictError,
    Key,
    LeaseLostError,
    NotFoundError,
)
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.conformance import RequiredOnly

NS = "pages"


def k(name: str) -> Key:
    return Key(NS, name)


class Spy:
    """A memory backend that records which optional methods the helpers call."""

    def __init__(self, **declared: bool) -> None:
        self.inner = MemoryBackend()
        self.capabilities = Capabilities(**declared)
        self.calls: list[str] = []

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes:
        return self.inner.read(key, max_bytes=max_bytes)

    def stat(self, key: Key) -> Any:
        return self.inner.stat(key)

    def list(self, *args: Any, **kwargs: Any) -> Any:
        return self.inner.list(*args, **kwargs)

    def put(self, key: Key, data: bytes, **kwargs: Any) -> str:
        return self.inner.put(key, data, **kwargs)

    def delete(self, key: Key, **kwargs: Any) -> bool:
        return self.inner.delete(key, **kwargs)

    def read_many(self, keys: Any) -> dict[Key, bytes]:
        self.calls.append("read_many")
        return self.inner.read_many(keys)

    def read_stream(self, key: Key, chunk_size: int = 65536) -> Any:
        self.calls.append("read_stream")
        return self.inner.read_stream(key, chunk_size)

    def append(self, key: Key, data: bytes) -> None:
        self.calls.append("append")
        self.inner.append(key, data)

    def move(self, src: Key, dst: Key) -> None:
        self.calls.append("move")
        self.inner.move(src, dst)

    def changes(self, namespace: str, cursor: Any = None, *, prefix: str = "") -> Any:
        self.calls.append("changes")
        return self.inner.changes(namespace, cursor, prefix=prefix)

    def acquire_lease(self, key: Key, holder: str, ttl: float, *, now: Any = None) -> str:
        self.calls.append("acquire_lease")
        return "native-lease"

    def renew_lease(self, lease: Any, ttl: float, *, now: Any = None) -> str:
        self.calls.append("renew_lease")
        return "native-renewed"

    def release_lease(self, lease: Any) -> bool:
        self.calls.append("release_lease")
        return True

    def put_fenced(self, lease: Any, key: Key, data: bytes, *, expect: Any, now: Any) -> str:
        self.calls.append("put_fenced")
        return "native-fenced"


ALL = dict.fromkeys(
    ("read_many", "read_stream", "append", "move", "lease", "fenced_writes", "changes"), True
)


def test_every_helper_uses_the_native_method_when_the_capability_is_declared() -> None:
    spy = Spy(**ALL)
    lease = b.Lease(k("lease"), "me", 1, 9.0, "v")
    spy.inner.put(k("a"), b"1")
    b.read_many(spy, [k("a")])
    list(b.read_stream(spy, k("a")))
    b.append(spy, k("log"), b"x")
    b.move(spy, k("a"), k("moved"))
    b.changes(spy, NS)
    assert b.acquire_lease(spy, k("lease"), "me", 5) == "native-lease"
    assert b.renew_lease(spy, lease, 5) == "native-renewed"
    assert b.release_lease(spy, lease) is True
    assert b.fenced_put(spy, lease, k("guarded"), b"x") == "native-fenced"
    assert set(spy.calls) == {
        "read_many",
        "read_stream",
        "append",
        "move",
        "changes",
        "acquire_lease",
        "renew_lease",
        "release_lease",
        "put_fenced",
    }


def test_required_only_hides_the_directories_capability() -> None:
    assert RequiredOnly(MemoryBackend()).capabilities.directories is False


def test_no_helper_calls_an_optional_method_the_backend_does_not_declare() -> None:
    spy = Spy()
    _exercise_emulated(spy)
    assert spy.calls == []


def _exercise_emulated(spy: Spy) -> None:
    spy.inner.put(k("a"), b"1")
    assert b.read_many(spy, [k("a")]) == {k("a"): b"1"}
    assert b"".join(b.read_stream(spy, k("a"))) == b"1"
    b.append(spy, k("log"), b"x")
    assert b.read_appended(spy, k("log")) == b"x"
    b.move(spy, k("a"), k("moved"))
    assert [c.kind for c in b.changes(spy, NS).changes] == ["put", "put"]
    lease = b.acquire_lease(spy, k("lease"), "me", 5, now=1.0)
    b.renew_lease(spy, lease, 5, now=2.0)
    b.fenced_put(spy, lease, k("guarded"), b"x", now=2.0)
    assert b.release_lease(spy, lease) is True


def test_a_partial_declaration_mixes_native_and_emulated_helpers() -> None:
    spy = Spy(read_many=True)
    spy.inner.put(k("a"), b"1")
    b.read_many(spy, [k("a")])
    b.append(spy, k("log"), b"x")
    assert spy.calls == ["read_many"]


def test_required_only_is_the_same_backend_without_its_fast_paths() -> None:
    inner = MemoryBackend()
    wrapped = RequiredOnly(inner)
    b.append(wrapped, k("log"), b"x")
    assert [m.key.name for m in inner.list(NS).items] == ["log/000000000001"]
    b.append(inner, k("native-log"), b"x")
    assert inner.read(k("native-log")) == b"x"


# -- emulated append ---------------------------------------------------------------------


def test_emulated_append_names_segments_with_a_twelve_digit_sequence() -> None:
    backend = RequiredOnly(MemoryBackend())
    for _ in range(11):
        b.append(backend, k("ledger.jsonl"), b"x")
    names = [m.key.name for m in backend.list(NS).items]
    assert names[0] == "ledger.jsonl/000000000001"
    assert names[-1] == "ledger.jsonl/000000000011"
    assert names == sorted(names, key=lambda n: n.encode())
    assert b.SEGMENT_WIDTH == 12


def test_emulated_append_retries_when_another_writer_takes_the_sequence() -> None:
    inner = MemoryBackend()

    class Contended(RequiredOnly):
        stolen = 0

        def put(self, key: Key, data: bytes, *, expect: Any = ANY) -> str:
            if expect is None and self.stolen < 2:
                self.stolen += 1
                self._inner.put(key, b"theirs")  # another writer got this one first
            return super().put(key, data, expect=expect)

    backend = Contended(inner)
    b.append(backend, k("log"), b"mine")
    assert b.read_appended(backend, k("log")) == b"theirstheirsmine"


def test_emulated_append_continues_after_the_highest_existing_segment() -> None:
    backend = RequiredOnly(MemoryBackend())
    backend.put(k("log/000000000007"), b"seven")
    b.append(backend, k("log"), b"-eight")
    assert b.read_appended(backend, k("log")) == b"seven-eight"
    assert backend.stat(k("log/000000000008")) is not None


# -- emulated move ------------------------------------------------------------------------


def test_a_crash_between_the_copy_and_the_delete_leaves_the_object_under_both_names() -> None:
    inner = MemoryBackend()

    class Crashing(RequiredOnly):
        def delete(self, key: Key, *, expect: Any = ANY) -> bool:
            raise RuntimeError("crash after the copy")

    backend = Crashing(inner)
    inner.put(k("src"), b"data")
    with pytest.raises(RuntimeError, match="crash"):
        b.move(backend, k("src"), k("dst"))
    assert inner.read(k("src")) == b"data"
    assert inner.read(k("dst")) == b"data"


def test_a_move_whose_source_changes_midway_does_not_copy_stale_bytes() -> None:
    inner = MemoryBackend()

    class Changing(RequiredOnly):
        def read(self, key: Key) -> bytes:
            data = super().read(key)
            self._inner.put(key, b"changed underneath")
            return data

    inner.put(k("src"), b"before")
    with pytest.raises(ConflictError):
        b.move(Changing(inner), k("src"), k("dst"))
    assert inner.stat(k("dst")) is None
    assert inner.read(k("src")) == b"changed underneath"


def test_a_move_whose_source_is_rewritten_after_the_copy_rolls_the_copy_back() -> None:
    inner = MemoryBackend()

    class Rewriting(RequiredOnly):
        def put(self, key: Key, data: bytes, *, expect: Any = ANY) -> str:
            version = super().put(key, data, expect=expect)
            if key.name == "dst":
                self._inner.put(k("src"), b"rewritten after the copy")
            return version

    inner.put(k("src"), b"before")
    with pytest.raises(ConflictError):
        b.move(Rewriting(inner), k("src"), k("dst"))
    assert inner.stat(k("dst")) is None
    assert inner.read(k("src")) == b"rewritten after the copy"


# -- emulated lease and fence ---------------------------------------------------------------


def test_a_corrupt_lease_object_is_treated_as_expired() -> None:
    backend = RequiredOnly(MemoryBackend())
    backend.put(k("lease"), b"not json")
    lease = b.acquire_lease(backend, k("lease"), "me", 5, now=1.0)
    assert lease.fence == 1


def test_the_lease_object_holds_holder_fence_and_expires() -> None:
    import json

    backend = RequiredOnly(MemoryBackend())
    b.acquire_lease(backend, k("lease"), "alice", 30, now=100.0)
    assert json.loads(backend.read(k("lease"))) == {
        "holder": "alice",
        "fence": 1,
        "expires": 130.0,
    }


def test_an_emulated_fenced_put_checks_then_writes_so_a_takeover_in_between_slips_through() -> None:
    """The documented limit of the emulation: check and write are two steps."""
    inner = MemoryBackend()

    class TakenOverMidWrite(RequiredOnly):
        def put(self, key: Key, data: bytes, *, expect: Any = ANY) -> str:
            if key.name == "guarded":
                b.acquire_lease(self._inner, k("lease"), "bob", 10, now=500.0)
            return super().put(key, data, expect=expect)

    backend = TakenOverMidWrite(inner)
    alice = b.acquire_lease(inner, k("lease"), "alice", 10, now=100.0)
    b.fenced_put(backend, alice, k("guarded"), b"stale write", now=101.0)
    assert inner.read(k("guarded")) == b"stale write"
    # ... but the next fenced write from the same stale holder is refused.
    with pytest.raises(LeaseLostError):
        b.fenced_put(backend, alice, k("guarded"), b"again", now=501.0)


# -- changes cursors ---------------------------------------------------------------------------


def test_a_cursor_only_works_against_the_implementation_that_issued_it() -> None:
    native = MemoryBackend()
    emulated = RequiredOnly(MemoryBackend())
    native_cursor = b.changes(native, NS).cursor
    emulated_cursor = b.changes(emulated, NS).cursor
    with pytest.raises(b.InvalidCursorError):
        b.changes(emulated, NS, native_cursor)
    with pytest.raises(b.InvalidCursorError):
        b.changes(native, NS, emulated_cursor)
    with pytest.raises(b.InvalidCursorError):
        b.changes(emulated, NS, "snap1:@@@@")


def test_the_native_change_log_keeps_the_cursor_small() -> None:
    backend = MemoryBackend()
    for i in range(200):
        backend.put(k(f"object-{i:04d}"), b"x")
    assert len(b.changes(backend, NS).cursor) < 20
    assert len(b.changes(RequiredOnly(backend), NS).cursor) > 200


# -- argument checks ------------------------------------------------------------------------------


def test_helpers_reject_nonsense_arguments() -> None:
    backend = MemoryBackend()
    backend.put(k("a"), b"x")
    with pytest.raises(ValueError):
        b.read_stream(backend, k("a"), 0)
    with pytest.raises(TypeError):
        b.append(backend, k("a"), "text")  # type: ignore[arg-type]
    with pytest.raises(NotFoundError):
        b.move(RequiredOnly(backend), k("missing"), k("dst"))


def test_lease_expiry_reads_the_shared_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import clock

    assert abs(clock.now_epoch() - __import__("time").time()) < 5
    monkeypatch.setattr(b, "now_epoch", lambda: 1000.0)
    backend = RequiredOnly(MemoryBackend())
    lease = b.acquire_lease(backend, k("lease"), "me", 30)
    assert lease.expires == 1030.0
    assert b.renew_lease(backend, lease, 10).expires == 1010.0
    b.fenced_put(backend, lease, k("guarded"), b"x")
