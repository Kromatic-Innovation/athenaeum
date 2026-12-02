# SPDX-License-Identifier: Apache-2.0
"""The backend conformance suite (storage epic athenaeum#3221, athenaeum#3234).

:class:`BackendConformanceTests` holds the contract every
:class:`~athenaeum.storage.backend.Backend` must meet. A test module subclasses
it and supplies :meth:`~BackendConformanceTests.make_backend`::

    class TestMyBackend(BackendConformanceTests):
        def make_backend(self):
            return MyBackend(...)

    class TestMyBackendEmulated(TestMyBackend):
        def make_backend(self):
            return RequiredOnly(super().make_backend())

The second class runs the same tests with every optional capability hidden, so
each helper in :mod:`athenaeum.storage.backend` runs its emulation over the
five required methods. The tests call the helpers, never a backend's optional
methods, so both runs check the same observable behavior.

The backend must offer at least two namespaces, named in :attr:`namespaces`.

Layering: standard library and :mod:`athenaeum.storage.backend` only. It does
not import pytest: the checks are plain ``assert`` statements.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from athenaeum.storage import backend as b
from athenaeum.storage.backend import (
    ANY,
    Backend,
    Capabilities,
    ConflictError,
    Key,
    LeaseHeldError,
    LeaseLostError,
    Meta,
    NotFoundError,
    Page,
)

__all__ = ["BackendConformanceTests", "RequiredOnly"]


class RequiredOnly:
    """Wraps a backend so only the five required methods are visible.

    Every optional capability is declared ``False`` and the optional methods
    are not reachable, so each helper takes its emulation path.
    """

    def __init__(self, inner: Backend) -> None:
        self._inner = inner
        self.capabilities = Capabilities()

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes:
        if max_bytes is None:
            return self._inner.read(key)
        return self._inner.read(key, max_bytes=max_bytes)

    def stat(self, key: Key) -> Meta | None:
        return self._inner.stat(key)

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        return self._inner.list(namespace, prefix, after=after, limit=limit)

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        return self._inner.put(key, data, expect=expect)

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        return self._inner.delete(key, expect=expect)


@contextmanager
def _raises(*exc_types: type[BaseException]) -> Iterator[None]:
    try:
        yield
    except exc_types:
        return
    except BaseException as exc:
        raise AssertionError(
            f"expected {[t.__name__ for t in exc_types]}, got {type(exc).__name__}: {exc}"
        ) from exc
    raise AssertionError(f"expected {[t.__name__ for t in exc_types]}, nothing was raised")


def _race(count: int, work: Callable[[int], Any]) -> list[Any]:
    """Run *work(i)* on *count* threads released together; each result is the
    return value or the exception raised."""
    barrier = threading.Barrier(count)
    results: list[Any] = [None] * count

    def run(i: int) -> None:
        barrier.wait()
        try:
            results[i] = work(i)
        except BaseException as exc:  # noqa: BLE001 - the caller classifies it
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


class BackendConformanceTests:
    """The contract. Subclass and implement :meth:`make_backend`."""

    #: Two namespaces the backend under test can address.
    namespaces: tuple[str, str] = ("pages", "raw")

    backend: Backend

    def make_backend(self) -> Backend:
        raise NotImplementedError

    def setup_method(self, method: object = None) -> None:
        self.backend = self.make_backend()
        self.ns = self.namespaces[0]
        self.other_ns = self.namespaces[1]

    #: Per namespace, a ``(prefix, suffix)`` that turns a plain test name into a
    #: name the namespace accepts. A backend that takes any name needs none.
    vocab: dict[str, tuple[str, str]] = {}

    def key(self, name: str, namespace: str | None = None) -> Key:
        ns = namespace or self.ns
        prefix, suffix = self.vocab.get(ns, ("", ""))
        return Key(ns, f"{prefix}{name}{suffix}")

    def plain(self, name: str, namespace: str | None = None) -> str:
        """The plain test name behind a listed *name* (the inverse of :meth:`key`)."""
        prefix, suffix = self.vocab.get(namespace or self.ns, ("", ""))
        assert name.startswith(prefix) and name.endswith(suffix), name
        return name[len(prefix) : len(name) - len(suffix)]

    def prefix(self, text: str, namespace: str | None = None) -> str:
        """A listing prefix for the plain prefix *text*."""
        return self.vocab.get(namespace or self.ns, ("", ""))[0] + text

    # -- keys ----------------------------------------------------------------

    def test_invalid_keys_are_refused(self) -> None:
        for name in ("", "/a", "a//b", "a/./b", "a/../b", "a\\b", "a/", "a\x00b", ".."):
            with _raises(b.BackendKeyError):
                Key(self.ns, name)
        for ns in ("", "a/b", ".", "..", "a\x00"):
            with _raises(b.BackendKeyError):
                Key(ns, "x")

    # -- read / stat / put ---------------------------------------------------------

    def test_capabilities_are_declared(self) -> None:
        caps = self.backend.capabilities
        for name in (
            "read_many",
            "read_stream",
            "append",
            "move",
            "lease",
            "fenced_writes",
            "changes",
            "size",
        ):
            assert isinstance(getattr(caps, name), bool), name
        assert isinstance(getattr(caps, "directories", False), bool)

    # -- empty directories (only a backend that declares ``directories``) -------------

    def test_an_empty_directory_is_created_idempotently_and_removed(self) -> None:
        if not getattr(self.backend.capabilities, "directories", False):
            return
        key = self.key("empty-dir")
        assert self.backend.ensure_dir(key) is True  # type: ignore[attr-defined]
        assert self.backend.ensure_dir(key) is False  # type: ignore[attr-defined]
        assert self.backend.remove_empty_dir(key) is True  # type: ignore[attr-defined]
        assert self.backend.remove_empty_dir(key) is False  # type: ignore[attr-defined]

    def test_a_directory_with_anything_in_it_is_not_removed(self) -> None:
        if not getattr(self.backend.capabilities, "directories", False):
            return
        inner = self.key("full-dir/x")
        key = Key(inner.namespace, inner.name.rsplit("/", 1)[0])
        try:
            self.backend.ensure_dir(key)  # type: ignore[attr-defined]
        except b.BackendKeyError:
            return  # this namespace's names cannot address a bare directory
        self.backend.put(inner, b"1")
        with _raises(ConflictError):
            self.backend.remove_empty_dir(key)  # type: ignore[attr-defined]
        assert self.backend.read(inner) == b"1"
        self.backend.delete(inner)
        assert self.backend.remove_empty_dir(key) is True  # type: ignore[attr-defined]

    def test_a_file_in_the_way_of_a_directory_is_refused(self) -> None:
        if not getattr(self.backend.capabilities, "directories", False):
            return
        key = self.key("a-file")
        self.backend.put(key, b"1")
        with _raises(ConflictError):
            self.backend.ensure_dir(key)  # type: ignore[attr-defined]
        assert self.backend.read(key) == b"1"

    def test_a_namespace_own_directory_is_created_and_removed_only_when_empty(self) -> None:
        if not getattr(self.backend.capabilities, "directories", False):
            return
        try:
            self.backend.ensure_dir(self.ns)  # type: ignore[attr-defined]
        except b.BackendKeyError:
            return  # this namespace's directory is not addressable (a redirected mount)
        assert self.backend.ensure_dir(self.ns) is False  # type: ignore[attr-defined]
        try:
            removed = self.backend.remove_empty_dir(self.ns)  # type: ignore[attr-defined]
        except b.BackendKeyError:
            return  # the location root is never removed
        assert removed is True
        assert self.backend.remove_empty_dir(self.ns) is False  # type: ignore[attr-defined]
        assert self.backend.ensure_dir(self.ns) is True  # type: ignore[attr-defined]
        key = self.key("inside")
        self.backend.put(key, b"1")
        with _raises(ConflictError):
            self.backend.remove_empty_dir(self.ns)  # type: ignore[attr-defined]
        assert self.backend.read(key) == b"1"

    def test_an_empty_name_is_still_not_a_key(self) -> None:
        with _raises(b.BackendKeyError):
            Key(self.ns, "")

    def test_read_of_a_missing_key_raises_not_found(self) -> None:
        with _raises(NotFoundError):
            self.backend.read(self.key("missing.md"))
        with _raises(FileNotFoundError):
            self.backend.read(self.key("missing.md"))
        with _raises(KeyError):
            self.backend.read(self.key("missing.md"))

    def test_stat_of_a_missing_key_is_none(self) -> None:
        assert self.backend.stat(self.key("missing.md")) is None

    def test_put_then_read_round_trips_any_bytes(self) -> None:
        for i, data in enumerate((b"hello\n", b"", b"\xff\x00\xfe binary", "é✓".encode())):
            key = self.key(f"obj{i}.md")
            self.backend.put(key, data)
            assert self.backend.read(key) == data

    def test_backend_bounded_read(self) -> None:
        data = bytes(range(256)) * 4
        key = self.key("bounded.bin")
        self.backend.put(key, data)
        assert self.backend.read(key, max_bytes=10) == data[:10]
        assert self.backend.read(key, max_bytes=len(data)) == data
        assert self.backend.read(key, max_bytes=len(data) + 100) == data
        assert self.backend.read(key, max_bytes=0) == b""
        assert self.backend.read(key, max_bytes=None) == data
        assert self.backend.read(key) == data
        with _raises(ValueError):
            self.backend.read(key, max_bytes=-1)
        with _raises(NotFoundError):
            self.backend.read(self.key("missing"), max_bytes=10)

    def test_object_size_matches_stat_and_is_none_for_a_missing_key(self) -> None:
        key = self.key("sized.bin")
        self.backend.put(key, b"x" * 321)
        meta = self.backend.stat(key)
        assert meta is not None
        assert b.object_size(self.backend, key) == meta.size == 321
        assert b.object_size(self.backend, self.key("missing")) is None
        self.backend.put(self.key("empty.bin"), b"")
        assert b.object_size(self.backend, self.key("empty.bin")) == 0

    def test_put_returns_the_version_stat_reports(self) -> None:
        key = self.key("a.md")
        version = self.backend.put(key, b"one")
        meta = self.backend.stat(key)
        assert meta is not None
        assert meta.version == version
        assert meta.size == 3
        assert meta.key == key

    def test_stat_modified_is_a_datetime_or_none(self) -> None:
        key = self.key("a.md")
        self.backend.put(key, b"x")
        meta = self.backend.stat(key)
        assert meta is not None
        assert meta.modified is None or hasattr(meta.modified, "year")

    def test_put_defaults_to_overwrite(self) -> None:
        key = self.key("a.md")
        self.backend.put(key, b"one")
        self.backend.put(key, b"two")
        assert self.backend.read(key) == b"two"
        self.backend.put(key, b"three", expect=ANY)
        assert self.backend.read(key) == b"three"

    def test_put_expect_none_is_create_only(self) -> None:
        key = self.key("a.md")
        self.backend.put(key, b"one", expect=None)
        with _raises(ConflictError):
            self.backend.put(key, b"two", expect=None)
        assert self.backend.read(key) == b"one"

    def test_put_with_a_version_is_compare_and_swap(self) -> None:
        key = self.key("a.md")
        v1 = self.backend.put(key, b"one")
        v2 = self.backend.put(key, b"two", expect=v1)
        assert v2 != v1
        with _raises(ConflictError):
            self.backend.put(key, b"three", expect=v1)
        assert self.backend.read(key) == b"two"
        self.backend.put(key, b"three", expect=v2)
        assert self.backend.read(key) == b"three"

    def test_put_with_a_version_on_a_missing_key_conflicts(self) -> None:
        with _raises(ConflictError):
            self.backend.put(self.key("a.md"), b"x", expect="no-such-version")
        assert self.backend.stat(self.key("a.md")) is None

    def test_put_rejects_a_bad_expect_and_non_bytes(self) -> None:
        key = self.key("a.md")
        with _raises(TypeError):
            self.backend.put(key, b"x", expect=3)
        with _raises(TypeError):
            self.backend.put(key, "text")  # type: ignore[arg-type]

    # -- delete -----------------------------------------------------------------------

    def test_delete_any_removes_or_reports_absent(self) -> None:
        key = self.key("a.md")
        assert self.backend.delete(key) is False
        self.backend.put(key, b"x")
        assert self.backend.delete(key) is True
        assert self.backend.stat(key) is None
        assert self.backend.delete(key, expect=ANY) is False

    def test_delete_with_a_version_is_compare_and_swap(self) -> None:
        key = self.key("a.md")
        v1 = self.backend.put(key, b"one")
        v2 = self.backend.put(key, b"two")
        with _raises(ConflictError):
            self.backend.delete(key, expect=v1)
        assert self.backend.read(key) == b"two"
        assert self.backend.delete(key, expect=v2) is True

    def test_delete_with_a_version_on_a_missing_key_conflicts(self) -> None:
        with _raises(ConflictError):
            self.backend.delete(self.key("a.md"), expect="v")

    def test_delete_rejects_none(self) -> None:
        with _raises(TypeError):
            self.backend.delete(self.key("a.md"), expect=None)

    # -- list -----------------------------------------------------------------------------

    def _seed(self, names: list[str], namespace: str | None = None) -> None:
        for name in names:
            self.backend.put(self.key(name, namespace), name.encode())

    def test_list_of_an_empty_namespace_is_empty(self) -> None:
        page = self.backend.list(self.ns)
        assert page.items == ()
        assert page.next is None

    def test_list_orders_by_utf8_bytes_across_directories(self) -> None:
        names = ["ab", "a/b", "a.b", "a-b", "z", "é", "c/a/c", "B"]
        self._seed(names)
        listed = [self.plain(m.key.name) for m in self.backend.list(self.ns).items]
        assert listed == sorted(names, key=lambda n: n.encode("utf-8"))
        assert listed[:4] == ["B", "a-b", "a.b", "a/b"]

    def test_list_prefix_is_a_string_prefix(self) -> None:
        self._seed(["ab", "a/b", "a.b", "a-b", "z"])
        assert [
            self.plain(m.key.name) for m in self.backend.list(self.ns, self.prefix("a")).items
        ] == [
            "a-b",
            "a.b",
            "a/b",
            "ab",
        ]
        assert [
            self.plain(m.key.name) for m in self.backend.list(self.ns, self.prefix("a/")).items
        ] == ["a/b"]
        assert self.backend.list(self.ns, self.prefix("nothing")).items == ()

    def test_list_paginates_with_after_and_limit(self) -> None:
        names = [f"n{i:02d}" for i in range(10)]
        self._seed(names)
        seen: list[str] = []
        after: str | None = None
        pages = 0
        while True:
            page = self.backend.list(self.ns, after=after, limit=3)
            assert len(page.items) <= 3
            seen += [self.plain(m.key.name) for m in page.items]
            pages += 1
            if page.next is None:
                break
            after = page.next
        assert seen == names
        assert pages == 4
        tail = self.backend.list(self.ns, after=self.key("n07").name, limit=100)
        assert [self.plain(m.key.name) for m in tail.items] == ["n08", "n09"]
        assert tail.next is None

    def test_list_a_full_last_page_has_no_next(self) -> None:
        self._seed(["a", "b", "c"])
        page = self.backend.list(self.ns, limit=3)
        assert len(page.items) == 3
        assert page.next is None

    def test_list_rejects_a_bad_limit(self) -> None:
        with _raises(ValueError):
            self.backend.list(self.ns, limit=0)

    def test_list_metas_match_stat(self) -> None:
        self._seed(["a.md", "d/b.md"])
        for meta in self.backend.list(self.ns).items:
            stat = self.backend.stat(meta.key)
            assert stat is not None
            # ``version`` may differ: a listing is allowed the cheaper token (athenaeum#3444).
            assert (stat.key, stat.size, stat.modified) == (meta.key, meta.size, meta.modified)

    def test_a_listed_version_is_accepted_by_put_and_delete(self) -> None:
        self._seed(["a.md", "b.md"])
        listed = {m.key: m.version for m in self.backend.list(self.ns).items}
        self.backend.put(self.key("a.md"), b"new", expect=listed[self.key("a.md")])
        assert self.backend.delete(self.key("b.md"), expect=listed[self.key("b.md")]) is True

    def test_a_listed_version_is_refused_once_the_bytes_are_replaced(self) -> None:
        for name, other in (("a.md", b"different length"), ("b.md", b"b.md".upper())):
            self._seed([name])
            listed = {m.key: m.version for m in self.backend.list(self.ns).items}[self.key(name)]
            self.backend.put(self.key(name), other)
            with _raises(ConflictError):
                self.backend.put(self.key(name), b"stale", expect=listed)
            with _raises(ConflictError):
                self.backend.delete(self.key(name), expect=listed)
            assert self.backend.read(self.key(name)) == other

    def test_an_untouched_object_keeps_its_listed_version(self) -> None:
        self._seed(["a.md", "d/b.md"])
        first = {m.key: m.version for m in self.backend.list(self.ns).items}
        again = {m.key: m.version for m in self.backend.list(self.ns).items}
        assert first == again

    def test_namespaces_are_isolated(self) -> None:
        self.backend.put(self.key("same.md"), b"in-first")
        self.backend.put(self.key("same.md", self.other_ns), b"in-second")
        self.backend.put(self.key("only-first.md"), b"x")
        assert self.backend.read(self.key("same.md")) == b"in-first"
        assert self.backend.read(self.key("same.md", self.other_ns)) == b"in-second"
        assert [
            self.plain(m.key.name, self.other_ns) for m in self.backend.list(self.other_ns).items
        ] == ["same.md"]
        assert self.backend.stat(self.key("only-first.md", self.other_ns)) is None
        self.backend.delete(self.key("same.md"))
        assert self.backend.read(self.key("same.md", self.other_ns)) == b"in-second"

    # -- concurrency ---------------------------------------------------------------------

    def test_racing_compare_and_swap_has_exactly_one_winner(self) -> None:
        key = self.key("race.md")
        v0 = self.backend.put(key, b"base")
        results = _race(8, lambda i: self.backend.put(key, f"w{i}".encode(), expect=v0))
        winners = [r for r in results if isinstance(r, str)]
        losers = [r for r in results if isinstance(r, ConflictError)]
        assert len(winners) == 1, results
        assert len(losers) == 7, results
        assert self.backend.stat(key).version == winners[0]  # type: ignore[union-attr]

    def test_racing_create_only_has_exactly_one_winner(self) -> None:
        key = self.key("created.md")
        results = _race(8, lambda i: self.backend.put(key, f"w{i}".encode(), expect=None))
        winners = [r for r in results if isinstance(r, str)]
        assert len(winners) == 1, results
        assert sum(isinstance(r, ConflictError) for r in results) == 7, results

    # -- read_many / read_stream / read_lines -------------------------------------------------

    def test_read_many_omits_missing_keys(self) -> None:
        self._seed(["a", "b"])
        keys = [self.key("a"), self.key("nope"), self.key("b")]
        assert b.read_many(self.backend, keys) == {
            self.key("a"): b"a",
            self.key("b"): b"b",
        }
        assert b.read_many(self.backend, []) == {}

    def test_read_stream_reassembles_in_chunks(self) -> None:
        data = bytes(range(256)) * 5
        key = self.key("big.bin")
        self.backend.put(key, data)
        for size in (1, 7, 256, 100000):
            chunks = list(b.read_stream(self.backend, key, size))
            assert b"".join(chunks) == data
            assert all(0 < len(c) <= size for c in chunks)

    def test_read_stream_of_empty_and_missing(self) -> None:
        key = self.key("empty")
        self.backend.put(key, b"")
        assert list(b.read_stream(self.backend, key)) == []
        with _raises(NotFoundError):
            list(b.read_stream(self.backend, self.key("missing")))

    def test_read_lines_keeps_terminators_and_a_torn_tail(self) -> None:
        key = self.key("log.jsonl")
        self.backend.put(key, b'{"a":1}\n{"b":2}\n\n{"torn":')
        assert list(b.read_lines(self.backend, key, 4)) == [
            b'{"a":1}\n',
            b'{"b":2}\n',
            b"\n",
            b'{"torn":',
        ]
        self.backend.put(key, b"")
        assert list(b.read_lines(self.backend, key)) == []

    # -- append ------------------------------------------------------------------------------------

    def test_append_accumulates_in_order(self) -> None:
        key = self.key("ledger.jsonl")
        with _raises(NotFoundError):
            b.read_appended(self.backend, key)
        for i in range(5):
            b.append(self.backend, key, f"line {i}\n".encode())
        assert b.read_appended(self.backend, key) == b"".join(
            f"line {i}\n".encode() for i in range(5)
        )

    def test_append_pages_through_more_segments_than_one_page_holds(self) -> None:
        key = self.key("many.log")
        for i in range(7):
            b.append(self.backend, key, f"{i};".encode(), page_size=2)
        assert b.read_appended(self.backend, key, page_size=2) == b"0;1;2;3;4;5;6;"

    def test_append_accepts_non_utf8_and_empty_data(self) -> None:
        key = self.key("raw.log")
        b.append(self.backend, key, b"\xff\x00")
        b.append(self.backend, key, b"")
        b.append(self.backend, key, b"\xfe")
        assert b.read_appended(self.backend, key) == b"\xff\x00\xfe"

    def test_concurrent_appends_each_land_whole(self) -> None:
        key = self.key("busy.log")
        lines = [f"writer-{i}-{'x' * 50}\n".encode() for i in range(12)]
        results = _race(12, lambda i: b.append(self.backend, key, lines[i]))
        assert all(r is None for r in results), results
        got = b.read_appended(self.backend, key)
        assert sorted(got.splitlines(keepends=True)) == sorted(lines)

    def test_append_does_not_disturb_other_objects(self) -> None:
        self.backend.put(self.key("other.md"), b"keep")
        b.append(self.backend, self.key("ledger.log"), b"x\n")
        assert self.backend.read(self.key("other.md")) == b"keep"

    # -- move ------------------------------------------------------------------

    def test_move_renames_and_keeps_the_bytes(self) -> None:
        src, dst = self.key("src.md"), self.key("dir/dst.md")
        self.backend.put(src, b"\xffpayload")
        b.move(self.backend, src, dst)
        assert self.backend.stat(src) is None
        assert self.backend.read(dst) == b"\xffpayload"

    def test_move_across_namespaces(self) -> None:
        src, dst = self.key("src.md"), self.key("dst.md", self.other_ns)
        self.backend.put(src, b"data")
        b.move(self.backend, src, dst)
        assert self.backend.stat(src) is None
        assert self.backend.read(dst) == b"data"

    def test_move_refuses_an_existing_destination(self) -> None:
        src, dst = self.key("src.md"), self.key("dst.md")
        self.backend.put(src, b"src")
        self.backend.put(dst, b"dst")
        with _raises(ConflictError):
            b.move(self.backend, src, dst)
        assert self.backend.read(src) == b"src"
        assert self.backend.read(dst) == b"dst"

    def test_move_of_a_missing_source_raises_not_found(self) -> None:
        with _raises(NotFoundError):
            b.move(self.backend, self.key("nope"), self.key("dst"))
        assert self.backend.stat(self.key("dst")) is None

    # -- lease and fenced writes -----------------------------------------------------------------

    def test_lease_is_exclusive_until_it_expires(self) -> None:
        key = self.key("leases/run")
        first = b.acquire_lease(self.backend, key, "alice", 10, now=100.0)
        assert (first.holder, first.fence) == ("alice", 1)
        with _raises(LeaseHeldError):
            b.acquire_lease(self.backend, key, "bob", 10, now=105.0)
        again = b.acquire_lease(self.backend, key, "alice", 10, now=105.0)
        assert again.fence == 1
        takeover = b.acquire_lease(self.backend, key, "bob", 10, now=200.0)
        assert (takeover.holder, takeover.fence) == ("bob", 2)

    def test_lease_renew_and_release(self) -> None:
        key = self.key("leases/run")
        lease = b.acquire_lease(self.backend, key, "alice", 10, now=100.0)
        renewed = b.renew_lease(self.backend, lease, 10, now=108.0)
        assert renewed.expires == 118.0
        assert renewed.fence == lease.fence
        with _raises(LeaseHeldError):
            b.acquire_lease(self.backend, key, "bob", 10, now=112.0)
        assert b.release_lease(self.backend, renewed) is True
        assert b.release_lease(self.backend, renewed) is False
        assert b.acquire_lease(self.backend, key, "bob", 10, now=112.0).holder == "bob"

    def test_a_stale_holder_cannot_renew_or_release(self) -> None:
        key = self.key("leases/run")
        old = b.acquire_lease(self.backend, key, "alice", 10, now=100.0)
        new = b.acquire_lease(self.backend, key, "bob", 10, now=200.0)
        with _raises(LeaseLostError):
            b.renew_lease(self.backend, old, 10, now=201.0)
        assert b.release_lease(self.backend, old) is False
        assert b.renew_lease(self.backend, new, 10, now=201.0).holder == "bob"

    def test_an_expired_lease_cannot_be_renewed(self) -> None:
        key = self.key("leases/run")
        lease = b.acquire_lease(self.backend, key, "alice", 10, now=100.0)
        with _raises(LeaseLostError):
            b.renew_lease(self.backend, lease, 10, now=111.0)

    def test_fences_only_grow(self) -> None:
        key = self.key("leases/run")
        fences = []
        for i, holder in enumerate(("a", "b", "c", "d")):
            fences.append(b.acquire_lease(self.backend, key, holder, 1, now=100.0 + 10 * i).fence)
        assert fences == [1, 2, 3, 4]

    def test_racing_lease_acquire_has_exactly_one_winner(self) -> None:
        key = self.key("leases/race")
        results = _race(8, lambda i: b.acquire_lease(self.backend, key, f"h{i}", 60, now=100.0))
        winners = [r for r in results if isinstance(r, b.Lease)]
        assert len(winners) == 1, results
        assert sum(isinstance(r, LeaseHeldError) for r in results) == 7, results

    def test_fenced_put_writes_only_under_the_current_lease(self) -> None:
        lease_key, target = self.key("leases/w"), self.key("guarded.md")
        old = b.acquire_lease(self.backend, lease_key, "alice", 10, now=100.0)
        b.fenced_put(self.backend, old, target, b"alice-1", now=101.0)
        assert self.backend.read(target) == b"alice-1"
        new = b.acquire_lease(self.backend, lease_key, "bob", 10, now=200.0)
        with _raises(LeaseLostError):
            b.fenced_put(self.backend, old, target, b"alice-2", now=201.0)
        assert self.backend.read(target) == b"alice-1"
        b.fenced_put(self.backend, new, target, b"bob-1", now=201.0)
        assert self.backend.read(target) == b"bob-1"

    def test_fenced_put_passes_the_expectation_through(self) -> None:
        lease_key, target = self.key("leases/w"), self.key("guarded.md")
        lease = b.acquire_lease(self.backend, lease_key, "alice", 10, now=100.0)
        b.fenced_put(self.backend, lease, target, b"one", expect=None, now=101.0)
        with _raises(ConflictError):
            b.fenced_put(self.backend, lease, target, b"two", expect=None, now=101.0)
        assert self.backend.read(target) == b"one"

    def test_fenced_put_refuses_an_expired_lease(self) -> None:
        lease_key, target = self.key("leases/w"), self.key("guarded.md")
        lease = b.acquire_lease(self.backend, lease_key, "alice", 10, now=100.0)
        with _raises(LeaseLostError):
            b.fenced_put(self.backend, lease, target, b"late", now=111.0)
        assert self.backend.stat(target) is None

    # -- changes ------------------------------------------------------------------

    def test_changes_reports_puts_and_deletes_since_a_cursor(self) -> None:
        self._seed(["keep.md", "edit.md", "gone.md"])
        baseline = b.changes(self.backend, self.ns)
        assert [(c.kind, self.plain(c.key.name)) for c in baseline.changes] == [
            ("put", "edit.md"),
            ("put", "gone.md"),
            ("put", "keep.md"),
        ]
        self.backend.put(self.key("edit.md"), b"edited, longer")
        self.backend.put(self.key("new.md"), b"new")
        self.backend.delete(self.key("gone.md"))
        later = b.changes(self.backend, self.ns, baseline.cursor)
        assert [(c.kind, self.plain(c.key.name)) for c in later.changes] == [
            ("put", "edit.md"),
            ("delete", "gone.md"),
            ("put", "new.md"),
        ]
        versions = {self.plain(c.key.name): c.version for c in later.changes}
        assert versions["gone.md"] is None
        quiet = b.changes(self.backend, self.ns, later.cursor)
        assert quiet.changes == ()
        # A listing may report a cheaper token than ``stat``; it must still be a version
        # ``put`` accepts (athenaeum#3444).
        self.backend.put(self.key("edit.md"), b"again", expect=versions["edit.md"])

    def test_changes_ignores_an_object_created_and_deleted_between_cursors(self) -> None:
        baseline = b.changes(self.backend, self.ns)
        self.backend.put(self.key("blink.md"), b"x")
        self.backend.delete(self.key("blink.md"))
        assert b.changes(self.backend, self.ns, baseline.cursor).changes == ()

    def test_changes_honors_prefix_and_namespace(self) -> None:
        self._seed(["a/1", "b/1"])
        self._seed(["a/9"], self.other_ns)
        baseline = b.changes(self.backend, self.ns, prefix=self.prefix("a/"))
        assert [self.plain(c.key.name) for c in baseline.changes] == ["a/1"]
        self.backend.put(self.key("a/2"), b"x")
        self.backend.put(self.key("b/2"), b"x")
        self.backend.put(self.key("a/8", self.other_ns), b"x")
        later = b.changes(self.backend, self.ns, baseline.cursor, prefix=self.prefix("a/"))
        assert [self.plain(c.key.name) for c in later.changes] == ["a/2"]

    def test_changes_rejects_a_foreign_cursor(self) -> None:
        with _raises(b.InvalidCursorError):
            b.changes(self.backend, self.ns, "garbage")
