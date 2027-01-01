# SPDX-License-Identifier: Apache-2.0
"""The byte-level storage backend protocol (storage epic athenaeum#3221, athenaeum#3234).

A *backend* is one storage device. It holds opaque byte objects addressed by a
:class:`Key` (a namespace plus a POSIX-relative name) and knows nothing about
pages, ledgers, authorization or git. Five methods are required:

``read``, ``stat``, ``list``, ``put``, ``delete``.

Everything else is optional and declared in :class:`Capabilities`: ``read_many``,
``read_stream``, ``append``, ``move``, ``lease``, ``fenced_writes`` and
``changes``. Each optional capability has a module-level helper here, named
after it, that uses the backend's native method when the capability is
declared and otherwise *emulates* it over the five required methods. Callers
use the helpers, never the optional methods directly, so a backend that
declares nothing extra still works everywhere. The conformance suite
(:mod:`athenaeum.storage.conformance`) runs every helper against each backend
twice, once with the native fast paths and once through
:class:`~athenaeum.storage.conformance.RequiredOnly`, which hides them.

Versions are opaque tokens compared for equality only. ``put(expect=None)`` is
create-only, ``put(expect="<version>")`` is compare-and-swap, and
``put(expect=ANY)`` (the default) overwrites. ``delete`` takes a version or
``ANY``.

Listing order is the byte order of the UTF-8 name, across directories (so
``a-b`` < ``a.b`` < ``a/b`` < ``ab``).

Layering: tier 0 foundation. Standard library only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from athenaeum.clock import now_epoch
from athenaeum.storage import paths

__all__ = [
    "ANY",
    "Backend",
    "BackendError",
    "BackendKeyError",
    "Capabilities",
    "Change",
    "ChangeSet",
    "ConflictError",
    "InvalidCursorError",
    "Key",
    "Lease",
    "LeaseHeldError",
    "LeaseLostError",
    "Meta",
    "NotFoundError",
    "Page",
    "SEGMENT_WIDTH",
    "acquire_lease",
    "append",
    "changes",
    "check_data",
    "check_delete_expect",
    "check_limit",
    "check_max_bytes",
    "check_put_expect",
    "emulate_acquire_lease",
    "emulate_fenced_put",
    "emulate_release_lease",
    "emulate_renew_lease",
    "fenced_put",
    "list_all",
    "object_size",
    "PageChanged",
    "page_bases",
    "page_changes",
    "logical_name",
    "move",
    "name_sort_key",
    "page_names",
    "read_appended",
    "read_lines",
    "read_many",
    "read_stream",
    "release_lease",
    "renew_lease",
]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BackendError(Exception):
    """Base class of every error a backend raises on purpose."""


class BackendKeyError(BackendError, ValueError):
    """A key (or namespace, or name) a backend cannot address."""


class NotFoundError(BackendError, FileNotFoundError, KeyError):
    """``read`` or ``move`` on a key that does not exist.

    Both an :class:`OSError` and a :class:`KeyError`, so a caller written for
    either kind of store catches it.
    """


class ConflictError(BackendError, RuntimeError):
    """A ``put`` or ``delete`` precondition did not hold (create-only on an
    existing object, a stale version, a version on a missing object)."""


class InvalidCursorError(BackendError, ValueError):
    """A ``changes`` cursor this backend did not issue."""


class LeaseHeldError(ConflictError):
    """The lease is held by someone else and has not expired."""

    def __init__(self, key: Key, holder: str, expires: float) -> None:
        super().__init__(f"lease {key} is held by {holder!r} until {expires:.3f}")
        self.key = key
        self.holder = holder
        self.expires = expires


class LeaseLostError(ConflictError):
    """The caller no longer holds the lease (expired, taken over, or released)."""


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


class _AnyType:
    """The type of :data:`ANY`: "no precondition"."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "ANY"

    def __copy__(self) -> _AnyType:
        return self

    def __deepcopy__(self, memo: object) -> _AnyType:
        return self

    def __reduce__(self) -> str:
        return "ANY"


#: ``put(expect=ANY)`` overwrites; ``delete(expect=ANY)`` removes whatever is there.
ANY: Any = _AnyType()


def _check_segment_text(what: str, text: str) -> None:
    if "\x00" in text or "\\" in text:
        raise BackendKeyError(f"invalid {what} {text!r}: no NUL or backslash")


@dataclass(frozen=True)
class Key:
    """A namespace plus a POSIX-relative name. Never a filesystem path."""

    namespace: str
    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.namespace, str) or not isinstance(self.name, str):
            raise BackendKeyError("Key namespace and name must be str")
        if not self.namespace or "/" in self.namespace or self.namespace in (".", ".."):
            raise BackendKeyError(
                f"invalid namespace {self.namespace!r}: non-empty, no '/', not '.' or '..'"
            )
        _check_segment_text("namespace", self.namespace)
        if not self.name or self.name.startswith("/"):
            raise BackendKeyError(f"invalid name {self.name!r}: must be non-empty and relative")
        _check_segment_text("name", self.name)
        if any(segment in ("", ".", "..") for segment in self.name.split("/")):
            raise BackendKeyError(
                f"invalid name {self.name!r}: no empty, '.' or '..' path segments"
            )

    def __str__(self) -> str:
        return f"{self.namespace}:{self.name}"


@dataclass(frozen=True)
class Meta:
    """What ``stat`` and ``list`` say about one object.

    ``version`` is opaque. A backend may report a cheaper token from ``list``
    than from ``stat`` (the files backend does, so a listing reads no file), so
    a version from ``list`` and one from ``stat`` for the same object are not
    comparable. Two guarantees hold for any version a backend reports:

    - ``put(expect=...)`` and ``delete(expect=...)`` accept it while the object
      is unchanged and refuse it (``ConflictError``) once the object's bytes have
      been replaced.
    - Across repeated ``list`` calls an untouched object keeps the same version,
      so diffing listings (the emulated ``changes``) reports only real changes.
      A backend may change a token's form once as the object ages (the files
      backend's racily-clean rule), and a cursor reports that as one change.
      The exception is an object ``list`` can see and cannot read: its version
      says it is unknown, differs on every listing and is accepted by no write
      (athenaeum#4280).

    Callers that must not lose an update (leases, fenced writes) take the token
    from ``stat`` or ``put``, which a backend makes as strong as it can.
    """

    key: Key
    version: str
    size: int
    modified: datetime | None = None


@dataclass(frozen=True)
class Page:
    """One page of a listing.

    ``next`` is the last name on this page when more remain (pass it as
    ``after``), else ``None``. ``skipped`` names entries the backend refused to
    list (a symlink that leaves the location).
    """

    items: tuple[Meta, ...]
    next: str | None = None
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class Capabilities:
    """Optional capabilities a backend declares (declared, not probed)."""

    read_many: bool = False
    read_stream: bool = False
    append: bool = False
    move: bool = False
    lease: bool = False
    fenced_writes: bool = False
    changes: bool = False
    #: ``size(key)`` reports an object's byte size without reading its content.
    size: bool = False
    #: ``ensure_dir`` / ``remove_empty_dir``: an empty directory is addressable.
    directories: bool = False


@runtime_checkable
class Backend(Protocol):
    """The five required methods plus the declared capabilities."""

    capabilities: Capabilities

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes: ...

    def stat(self, key: Key) -> Meta | None: ...

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page: ...

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        """Write the whole object. A whole-file rewrite and an :func:`append` of the
        same object are not safe against each other: an append that had the old file
        open writes into what was replaced. Callers that mix them hold the run lock."""
        ...

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool: ...


# ---------------------------------------------------------------------------
# Argument checks and listing helpers shared by every backend
# ---------------------------------------------------------------------------


def check_put_expect(expect: object) -> None:
    if expect is not ANY and expect is not None and not isinstance(expect, str):
        raise TypeError(f"put expect must be ANY, None or a version string, not {expect!r}")


def check_delete_expect(expect: object) -> None:
    if expect is not ANY and not isinstance(expect, str):
        raise TypeError(f"delete expect must be ANY or a version string, not {expect!r}")


def check_data(data: object) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"data must be bytes, not {type(data).__name__}")
    return bytes(data)


def check_limit(limit: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit must be a positive integer, not {limit!r}")


def check_max_bytes(max_bytes: int | None) -> int | None:
    """Validate a ``read(..., max_bytes=)`` bound: ``None`` (unbounded) or an int >= 0."""
    if max_bytes is None:
        return None
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
        raise ValueError(f"max_bytes must be None or a non-negative integer, not {max_bytes!r}")
    return max_bytes


def name_sort_key(name: str) -> bytes:
    """The listing order: the UTF-8 bytes of the name (``surrogateescape`` keeps
    a name the filesystem could not decode sortable)."""
    return name.encode("utf-8", "surrogateescape")


def page_names(
    names: Iterable[str], prefix: str, after: str | None, limit: int
) -> tuple[list[str], str | None]:
    """Order, filter and cut *names* into one page: ``(page, next)``."""
    check_limit(limit)
    ordered = sorted((n for n in names if n.startswith(prefix)), key=name_sort_key)
    if after is not None:
        floor = name_sort_key(after)
        ordered = [n for n in ordered if name_sort_key(n) > floor]
    page = ordered[:limit]
    more = len(ordered) > limit
    return page, (page[-1] if more and page else None)


def list_all(
    backend: Backend, namespace: str, prefix: str = "", *, page_size: int = 1000
) -> list[Meta]:
    """Every object under *prefix*, following ``next`` to the end."""
    out: list[Meta] = []
    after: str | None = None
    while True:
        page = backend.list(namespace, prefix, after=after, limit=page_size)
        out.extend(page.items)
        if page.next is None:
            return out
        after = page.next


def _has(backend: Backend, capability: str) -> bool:
    return bool(getattr(backend.capabilities, capability, False))


# ---------------------------------------------------------------------------
# read_many / read_stream / read_lines
# ---------------------------------------------------------------------------


def read_many(backend: Backend, keys: Sequence[Key]) -> dict[Key, bytes]:
    """Read every key that exists; a missing key is left out."""
    if _has(backend, "read_many"):
        return dict(backend.read_many(keys))  # type: ignore[attr-defined]
    out: dict[Key, bytes] = {}
    for key in keys:
        try:
            out[key] = backend.read(key)
        except NotFoundError:
            continue
    return out


def object_size(backend: Backend, key: Key) -> int | None:
    """The byte size of the object at *key*, or ``None`` when there is none.

    A backend that declares ``size`` answers without reading the content. One that
    does not is asked for ``stat``, which may read the whole object to version it.
    """
    if _has(backend, "size"):
        return backend.size(key)  # type: ignore[attr-defined]
    meta = backend.stat(key)
    return None if meta is None else meta.size


def read_stream(backend: Backend, key: Key, chunk_size: int = 65536) -> Iterator[bytes]:
    """The object's bytes in chunks of at most *chunk_size* (none for an empty object).

    Raises :class:`NotFoundError` for a missing key, on the call or on the
    first step of the iteration.
    """
    if chunk_size < 1:
        raise ValueError(f"chunk_size must be positive, not {chunk_size!r}")
    if _has(backend, "read_stream"):
        return iter(backend.read_stream(key, chunk_size))  # type: ignore[attr-defined]
    data = backend.read(key)
    return (data[i : i + chunk_size] for i in range(0, len(data), chunk_size))


def read_lines(backend: Backend, key: Key, chunk_size: int = 65536) -> Iterator[bytes]:
    """The object split on ``b"\\n"``, each line keeping its terminator; a final
    line without one is yielded as is."""
    stream = read_stream(backend, key, chunk_size)

    def lines() -> Iterator[bytes]:
        pending = b""
        for chunk in stream:
            pending += chunk
            start = 0
            while True:
                end = pending.find(b"\n", start)
                if end < 0:
                    break
                yield pending[start : end + 1]
                start = end + 1
            pending = pending[start:]
        if pending:
            yield pending

    return lines()


# ---------------------------------------------------------------------------
# append
# ---------------------------------------------------------------------------

#: Width of the zero-padded sequence in an emulated append segment name, wide
#: enough that byte order equals numeric order.
SEGMENT_WIDTH = 12


def logical_name(name: str) -> str:
    """*name* with a trailing emulated-append segment (``/<12 digits>``) removed.

    A backend that filters names by namespace applies its rule to this, so the
    segment keys :func:`append` creates are accepted wherever the object they
    belong to is.
    """
    head, sep, tail = name.rpartition("/")
    if sep and len(tail) == SEGMENT_WIDTH and tail.isdigit():
        return head
    return name


def _segment_prefix(key: Key) -> str:
    return key.name + "/"


line_break = paths.line_break  # part of this module's interface


def append(
    backend: Backend, key: Key, data: bytes, *, page_size: int = 1000, whole_lines: bool = False
) -> None:
    """Append *data* to *key*.

    An append is not safe against a whole-file rewrite (``put``) of the same object:
    callers that mix them hold the run lock.

    Plain appends add exactly *data*. With *whole_lines*, *data* is complete lines and
    starts on a new line if the object ends part way through one (athenaeum#4219); what
    was there is left as it is. A native backend does that only when it sets
    ``appends_whole_lines``; one that does not appends *data* as given, so a record
    after a cut-off write is joined to it. An emulated append creates each segment whole.

    Native when the backend declares ``append``. Emulated: each call creates one
    segment object ``<name>/<12-digit sequence>`` by exclusive create, retrying
    with the next sequence when another writer took it, so concurrent appends
    each land whole. Read the result back with :func:`read_appended`, never
    ``read(key)``: under emulation the bytes live in the segments.
    """
    data = check_data(data)
    if _has(backend, "append"):
        if whole_lines and getattr(backend, "appends_whole_lines", False):
            backend.append(key, data, whole_lines=True)  # type: ignore[attr-defined]
        else:
            backend.append(key, data)  # type: ignore[attr-defined]
        return
    prefix = _segment_prefix(key)
    seq = _last_segment(backend, key, page_size) + 1
    while True:
        segment = Key(key.namespace, f"{prefix}{seq:0{SEGMENT_WIDTH}d}")
        try:
            backend.put(segment, data, expect=None)
            return
        except ConflictError:
            seq += 1


def _last_segment(backend: Backend, key: Key, page_size: int) -> int:
    prefix = _segment_prefix(key)
    last = 0
    for meta in list_all(backend, key.namespace, prefix, page_size=page_size):
        tail = meta.key.name[len(prefix) :]
        if tail.isdigit():
            last = max(last, int(tail))
    return last


def read_appended(backend: Backend, key: Key, *, page_size: int = 1000) -> bytes:
    """Everything appended to *key* so far, in order.

    Raises :class:`NotFoundError` when nothing was ever appended.
    """
    if _has(backend, "append"):
        return backend.read(key)
    prefix = _segment_prefix(key)
    metas = [
        m
        for m in list_all(backend, key.namespace, prefix, page_size=page_size)
        if m.key.name[len(prefix) :].isdigit()
    ]
    if not metas:
        raise NotFoundError(f"nothing appended to {key}")
    parts = read_many(backend, [m.key for m in metas])
    return b"".join(parts[m.key] for m in metas if m.key in parts)


# ---------------------------------------------------------------------------
# move
# ---------------------------------------------------------------------------


def move(backend: Backend, src: Key, dst: Key) -> None:
    """Rename *src* to *dst*; refuses when *dst* exists.

    Emulated as create *dst* (exclusive) then delete *src* by version. A crash
    between the two leaves the object under both names, never under neither.
    """
    if _has(backend, "move"):
        backend.move(src, dst)  # type: ignore[attr-defined]
        return
    before = backend.stat(src)
    if before is None:
        raise NotFoundError(f"move source {src} does not exist")
    data = backend.read(src)
    after = backend.stat(src)
    if after is None or after.version != before.version:
        raise ConflictError(f"move source {src} changed while it was being copied")
    created = backend.put(dst, data, expect=None)
    try:
        backend.delete(src, expect=before.version)
    except ConflictError:
        try:
            backend.delete(dst, expect=created)
        except ConflictError:
            pass
        raise


# ---------------------------------------------------------------------------
# lease and fenced writes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Lease:
    """A held lease. ``fence`` grows by one on every takeover, so a stale holder's
    fence is lower than the current one."""

    key: Key
    holder: str
    fence: int
    expires: float
    version: str


def _lease_body(holder: str, fence: int, expires: float) -> bytes:
    return json.dumps({"holder": holder, "fence": fence, "expires": expires}).encode("utf-8")


def _read_lease(backend: Backend, key: Key) -> tuple[str, dict[str, Any]] | None:
    """``(version, record)`` of the lease object, or ``None`` when absent."""
    meta = backend.stat(key)
    if meta is None:
        return None
    try:
        record = json.loads(backend.read(key))
    except NotFoundError:
        return None
    except ValueError:
        record = {}
    if not isinstance(record, dict):
        record = {}
    return meta.version, record


def _lease_fields(record: dict[str, Any]) -> tuple[str, int, float]:
    try:
        return str(record["holder"]), int(record["fence"]), float(record["expires"])
    except (KeyError, TypeError, ValueError):
        return "", 0, 0.0


def acquire_lease(
    backend: Backend, key: Key, holder: str, ttl_seconds: float, *, now: float | None = None
) -> Lease:
    """Take the lease at *key* for *holder* for *ttl_seconds*.

    Raises :class:`LeaseHeldError` while another holder's lease is unexpired.
    The same holder acquiring again keeps its fence; a takeover of an expired
    lease bumps it. The lease is a CAS-written object holding ``holder``,
    ``fence`` and ``expires`` (epoch seconds); *now* is injectable for tests.
    """
    if _has(backend, "lease"):
        return backend.acquire_lease(key, holder, ttl_seconds, now=now)  # type: ignore[attr-defined]
    return emulate_acquire_lease(backend, key, holder, ttl_seconds, now=now)


def emulate_acquire_lease(
    backend: Backend, key: Key, holder: str, ttl_seconds: float, *, now: float | None = None
) -> Lease:
    """:func:`acquire_lease` over the required methods only.

    A backend that declares ``lease`` calls this under its own lock, so the
    read-then-write below is atomic there.
    """
    when = now_epoch() if now is None else now
    for _ in range(16):
        found = _read_lease(backend, key)
        if found is None:
            try:
                version = backend.put(key, _lease_body(holder, 1, when + ttl_seconds), expect=None)
            except ConflictError:
                continue
            return Lease(key, holder, 1, when + ttl_seconds, version)
        current_version, record = found
        cur_holder, cur_fence, cur_expires = _lease_fields(record)
        live = cur_expires > when
        if live and cur_holder != holder:
            raise LeaseHeldError(key, cur_holder, cur_expires)
        fence = cur_fence if (live and cur_holder == holder) else cur_fence + 1
        try:
            version = backend.put(
                key, _lease_body(holder, fence, when + ttl_seconds), expect=current_version
            )
        except ConflictError:
            continue
        return Lease(key, holder, fence, when + ttl_seconds, version)
    raise ConflictError(f"lease {key} is too contended to acquire")


def _check_lease(backend: Backend, lease: Lease, when: float) -> str:
    found = _read_lease(backend, lease.key)
    if found is None:
        raise LeaseLostError(f"lease {lease.key} no longer exists")
    version, record = found
    holder, fence, expires = _lease_fields(record)
    if holder != lease.holder or fence != lease.fence:
        raise LeaseLostError(
            f"lease {lease.key} is now held by {holder!r} (fence {fence}), "
            f"not {lease.holder!r} (fence {lease.fence})"
        )
    if expires <= when:
        raise LeaseLostError(f"lease {lease.key} expired")
    return version


def renew_lease(
    backend: Backend, lease: Lease, ttl_seconds: float, *, now: float | None = None
) -> Lease:
    """Push the expiry of a lease still held out to *ttl_seconds* from now.

    Raises :class:`LeaseLostError` when it expired or was taken over.
    """
    if _has(backend, "lease"):
        return backend.renew_lease(lease, ttl_seconds, now=now)  # type: ignore[attr-defined]
    return emulate_renew_lease(backend, lease, ttl_seconds, now=now)


def emulate_renew_lease(
    backend: Backend, lease: Lease, ttl_seconds: float, *, now: float | None = None
) -> Lease:
    """:func:`renew_lease` over the required methods only."""
    when = now_epoch() if now is None else now
    version = _check_lease(backend, lease, when)
    try:
        new_version = backend.put(
            lease.key,
            _lease_body(lease.holder, lease.fence, when + ttl_seconds),
            expect=version,
        )
    except ConflictError as exc:
        raise LeaseLostError(f"lease {lease.key} changed while renewing") from exc
    return Lease(lease.key, lease.holder, lease.fence, when + ttl_seconds, new_version)


def release_lease(backend: Backend, lease: Lease) -> bool:
    """Give the lease up. ``False`` when it is not (or no longer) this holder's.

    The lease object is kept, expired, rather than deleted: its fence survives, so
    the next holder's fence is higher than this one's and stays monotonic.
    """
    if _has(backend, "lease"):
        return bool(backend.release_lease(lease))  # type: ignore[attr-defined]
    return emulate_release_lease(backend, lease)


def emulate_release_lease(backend: Backend, lease: Lease) -> bool:
    """:func:`release_lease` over the required methods only."""
    found = _read_lease(backend, lease.key)
    if found is None:
        return False
    version, record = found
    holder, fence, expires = _lease_fields(record)
    if holder != lease.holder or fence != lease.fence or expires == 0.0:
        return False
    try:
        backend.put(lease.key, _lease_body(holder, fence, 0.0), expect=version)
    except ConflictError:
        return False
    return True


def fenced_put(
    backend: Backend,
    lease: Lease,
    key: Key,
    data: bytes,
    *,
    expect: str | None | object = ANY,
    now: float | None = None,
) -> str:
    """``put`` that refuses unless *lease* is still the current, unexpired lease.

    Raises :class:`LeaseLostError` otherwise. Native when the backend declares
    ``fenced_writes`` (it checks and writes atomically). Emulated, the lease
    check and the write are two steps, so a lease that expires or is taken over
    in between still lets one write through; the fence narrows that window, it
    does not close it. Use a native backend where that matters.
    """
    if _has(backend, "fenced_writes"):
        return backend.put_fenced(lease, key, data, expect=expect, now=now)  # type: ignore[attr-defined]
    return emulate_fenced_put(backend, lease, key, data, expect=expect, now=now)


def emulate_fenced_put(
    backend: Backend,
    lease: Lease,
    key: Key,
    data: bytes,
    *,
    expect: str | None | object = ANY,
    now: float | None = None,
) -> str:
    """:func:`fenced_put` as check-then-write; atomic only under the caller's own lock."""
    _check_lease(backend, lease, now_epoch() if now is None else now)
    return backend.put(key, data, expect=expect)


# ---------------------------------------------------------------------------
# changes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    """One object that changed since a cursor: ``kind`` is ``"put"`` (created or
    rewritten, with its new ``version``) or ``"delete"`` (``version`` is ``None``)."""

    kind: str
    key: Key
    version: str | None = None


@dataclass(frozen=True)
class ChangeSet:
    """Changes in listing order, plus the cursor to ask again from."""

    changes: tuple[Change, ...]
    cursor: str


_SNAPSHOT_TAG = "snap1:"


def _encode_snapshot(snapshot: dict[str, str]) -> str:
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _SNAPSHOT_TAG + base64.urlsafe_b64encode(zlib.compress(raw)).decode("ascii")


def _decode_snapshot(cursor: str) -> dict[str, str]:
    if not cursor.startswith(_SNAPSHOT_TAG):
        raise InvalidCursorError(f"not a changes cursor from this backend: {cursor[:16]!r}")
    try:
        raw = zlib.decompress(base64.urlsafe_b64decode(cursor[len(_SNAPSHOT_TAG) :]))
        snapshot = json.loads(raw)
    except (ValueError, zlib.error) as exc:
        raise InvalidCursorError("corrupt changes cursor") from exc
    if not isinstance(snapshot, dict):
        raise InvalidCursorError("corrupt changes cursor")
    return {str(k): str(v) for k, v in snapshot.items()}


def changes(
    backend: Backend, namespace: str, cursor: str | None = None, *, prefix: str = ""
) -> ChangeSet:
    """What changed under *prefix* since *cursor*.

    With no cursor, every existing object is reported as a ``put`` and the
    returned cursor is the baseline. Emulated by diffing a ``name -> version``
    snapshot carried in the cursor itself, so the cursor grows with the
    namespace; a backend with a native change log keeps it small. A cursor is
    only valid against the implementation (native or emulated) that issued it.
    """
    if _has(backend, "changes"):
        return backend.changes(namespace, cursor, prefix=prefix)  # type: ignore[attr-defined]
    previous = _decode_snapshot(cursor) if cursor is not None else {}
    current = {m.key.name: m.version for m in list_all(backend, namespace, prefix)}
    found: list[Change] = []
    for name in sorted(current.keys() | previous.keys(), key=name_sort_key):
        if name not in current:
            found.append(Change("delete", Key(namespace, name)))
        elif previous.get(name) != current[name]:
            found.append(Change("put", Key(namespace, name), current[name]))
    return ChangeSet(tuple(found), _encode_snapshot(current))


# ---------------------------------------------------------------------------
# Not writing over somebody else's edit
# ---------------------------------------------------------------------------


class PageChanged(ConflictError, OSError):
    """A page was about to be written over although somebody else changed it since this run
    read it (athenaeum#4593). It is as they left it. Also an :class:`OSError`, like every
    other write that fails."""


#: The folder's device and number, and the name of the page in it.
_PagePlace = tuple[int, int, str]


class PageBases:
    """What each page held when a run first read it, while the run works on a note.

    A run reads a page, asks a model and writes the result: seconds later live, hours later
    in a batch. Inside :meth:`watching` the files engine notes the bytes of every page it
    reads, and refuses a write that names no version when the page has others by then. What
    this process writes itself moves the noted bytes on, unless the page had been changed by
    somebody else before: then the text made from the older page must still not replace it.

    The state is the process's, not the context's: a compile reads and writes from worker
    threads, which do not inherit a context variable. Outside the block nothing is noted.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[_PagePlace, bytes] | None = None

    @contextmanager
    def watching(self) -> Iterator[None]:
        with self._lock:
            outer, self._seen = self._seen, {}
        try:
            yield
        finally:
            with self._lock:
                self._seen = outer

    def active(self) -> bool:
        return self._seen is not None

    def saw(self, place: _PagePlace, data: bytes | None) -> None:
        """The page at *place* was read and has *data*, ``None`` for no page. Only the first
        reading counts."""
        with self._lock:
            if self._seen is not None:
                self._seen.setdefault(place, _mark_of(data))

    def known(self, place: _PagePlace) -> bytes | None:
        """The mark of what the page at *place* held, ``None`` when it was not read."""
        with self._lock:
            return None if self._seen is None else self._seen.get(place)

    def wrote(self, place: _PagePlace, before: bytes | None, after: bytes | None) -> None:
        """This process changed the page from *before* to *after*."""
        with self._lock:
            if self._seen is not None and self._seen.get(place) == _mark_of(before):
                self._seen[place] = _mark_of(after)

    @staticmethod
    def same(mark: bytes, data: bytes | None) -> bool:
        return mark == _mark_of(data)


def _mark_of(data: bytes | None) -> bytes:
    """The same for two texts that differ in their line ends only: that is no edit."""
    if data is None:
        return b""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).digest()


#: The one of the process.
page_bases = PageBases()


# ---------------------------------------------------------------------------
# Telling a command that it changed a page
# ---------------------------------------------------------------------------


class PageChanges:
    """Tells a command that it changed a page or a note, so that it refreshes the index.

    Every engine that changes a file of a store calls :meth:`note` (one file) or
    :meth:`note_tree` (git moved the working tree). Outside a :meth:`recording` block
    both do nothing.

    The state is the process's, not the context's: a compile writes from worker
    threads, which do not inherit a context variable.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._on_change: Callable[[], None] | None = None
        self._every = False
        self._pending = False

    @contextmanager
    def recording(self, on_change: Callable[[], None], *, every: bool = False) -> Iterator[None]:
        """Record changes until the block ends.

        *on_change* is called before the first change, and before the first one after
        each :meth:`settled`; with *every*, before each change. It must not raise and
        must not change a page.
        """
        with self._lock:
            outer = self._on_change, self._every, self._pending
            self._on_change, self._every, self._pending = on_change, every, False
        try:
            yield
        finally:
            with self._lock:
                self._on_change, self._every, self._pending = outer

    def note(self, name: str) -> None:
        """The file *name* is about to be written or removed.

        Only a file an index can hold counts: a Markdown file whose name does not start
        with ``_`` or ``.``. One that turns out not to be indexed costs one comparison.
        """
        leaf = name.rpartition("/")[2]
        if leaf.endswith(".md") and leaf[0] not in "._":
            self.note_tree()

    def note_tree(self) -> None:
        """Any file of a store may be about to change."""
        if self._on_change is None or (self._pending and not self._every):
            return
        with self._lock:
            if self._on_change is not None and (self._every or not self._pending):
                self._pending = True
                self._on_change()

    def pending(self) -> bool:
        """Whether this command changed something since the index was last refreshed."""
        return self._on_change is not None and self._pending

    def settled(self) -> None:
        """The index holds every change noted so far."""
        with self._lock:
            self._pending = False


#: The one recorder of the process.
page_changes = PageChanges()
