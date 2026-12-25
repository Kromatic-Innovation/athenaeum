# SPDX-License-Identifier: Apache-2.0
"""Per-run read counts and bounded, segmented access ledgers (athenaeum#4171).

Two machine-local ledgers record who read what: ``access_audit`` (written by the
facade) and the hash-chained access decision log (written by
:mod:`athenaeum.access.audit`). This module holds what they share.

**Counts.** A granted read by the engine's own system caller (:func:`is_own_read`)
is not written as a row. :func:`count` adds it to a counter held in memory, without
opening a file or taking a lock other than the counter's own, and :func:`flush`
writes one summary row per counter. A flush happens after :data:`FLUSH_BUDGET`
counted reads, :data:`FLUSH_SECONDS` after the first pending one (a daemon timer, so
an idle server flushes too), when the librarian reports its run and at interpreter
exit. A process that is killed without running its exit handlers loses the counts it
had not flushed.

**Segments.** A ledger is its *active* file, at the path it has always had, plus
closed segments listed in a manifest. Rotation renames the active file to a segment,
so a ledger written before segments existed becomes the first segment unchanged.
:meth:`Segments.due_archive` names the oldest segment once a bound is reached.

Layering: storage. Imports :mod:`athenaeum.storage.local` only; the access module
imports this one, never the reverse.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import signal
import threading
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.request_context import RequestContext, current_caller
from athenaeum.storage import local

__all__ = [
    "Bounds",
    "INLINE_ARCHIVE_BYTES",
    "FLUSH_BUDGET",
    "FLUSH_SECONDS",
    "OWN_SYSTEM_CALLERS",
    "READ_OPERATIONS",
    "Segments",
    "append_audit",
    "archive_due_audit",
    "busy",
    "count",
    "countable",
    "defer_archive",
    "flush",
    "is_own_read",
    "pending",
]

_LOGGER = logging.getLogger(__name__)

#: The system callers that are the engine itself. ``hook`` (a read made for an
#: agent's prompt), ``hand-edit``, ``serve`` and ``unattributed`` are not.
OWN_SYSTEM_CALLERS = frozenset({"cli", "scheduled", "librarian"})
#: The storage operations that only read.
READ_OPERATIONS = frozenset({"get", "read", "list", "recall", "history.read", "sync.fetch"})

#: The most seconds a counted read waits for its summary row, and the most counted
#: reads held before a flush.
FLUSH_SECONDS = 60.0
FLUSH_BUDGET = 10_000

#: How often a process that is not rotating looks for a segment past its age.
_ARCHIVE_CHECK_SECONDS = 3600.0

#: The most source bytes one ordinary append compresses before it returns. A
#: larger segment waits for the librarian run or ``athenaeum access log archive``.
INLINE_ARCHIVE_BYTES = 64 * 1024 * 1024

_GENESIS = "0" * 64
_SEGMENT_NAME = re.compile(r"(?:[a-z0-9][a-z0-9_-]{0,63}\.)?[0-9]{12,}")


def time_bounded() -> bool:
    """Whether this work is a hook's: it runs under a short time limit, so it
    rotates a ledger (a rename) but never compresses one."""
    caller = current_caller()
    return caller is not None and (
        caller.system_name == "hook" or caller.request_id == "hook-request"
    )


def is_own_read(caller: RequestContext, op: str) -> bool:
    """Whether *caller* doing *op* is the engine reading for itself.

    A system caller named in :data:`OWN_SYSTEM_CALLERS` with nothing that ties the
    work to a request, a person it acts for or a client.
    """
    return (
        op in READ_OPERATIONS
        and caller.transport == "system"
        and caller.system_name in OWN_SYSTEM_CALLERS
        and not any(
            (
                caller.on_behalf_of,
                caller.request_id,
                caller.identity_key,
                caller.delegation_ceiling,
                caller.host,
                caller.host_application,
                caller.session,
            )
        )
    )


# -- counts -------------------------------------------------------------------

#: ``(count, since) -> None``: write one summary row. Raising keeps the count.
Writer = Callable[[int, str], None]


@dataclass
class _Pending:
    count: int
    since: str
    writer: Writer


_PENDING: dict[Hashable, _Pending] = {}
_DEFERRED: dict[Hashable, Callable[[], None]] = {}
#: Ledgers that could not take a summary row (or could not be opened): their reads
#: are written one by one again, so a broken ledger fails as it did before.
_FAILED: set[Hashable] = set()
#: Ledgers checked for writability since the last flush.
_PROBED: set[Hashable] = set()
_TOTAL = 0
#: Re-entrant: a signal handler may count a read while this thread counts one.
_MUTEX = threading.RLock()
_FLUSHING = threading.Lock()
_TIMER: threading.Timer | None = None
_LOCAL = threading.local()


@contextmanager
def busy() -> Iterator[None]:
    """Mark this thread as holding a ledger or counter lock.

    :func:`flush` does nothing while the mark is set, so a signal handler that
    interrupted an append cannot wait on a lock its own thread holds.
    """
    _LOCAL.depth = getattr(_LOCAL, "depth", 0) + 1
    try:
        yield
    finally:
        _LOCAL.depth -= 1


@contextmanager
def held(name: str, *, cache_dir: Path | str | None = None) -> Iterator[bool]:
    """The ``flock`` kind *name*, safe to ask for again from the same thread.

    Yields True, having taken nothing, when this thread already holds it: that is
    a signal handler that interrupted the holder, and waiting would never end. The
    caller decides what is safe to do without the lock.
    """
    key = name, str(local.cache_root(cache_dir))
    owned: set[tuple[str, str]] = _LOCAL.__dict__.setdefault("locks", set())
    with busy():
        if key in owned:
            yield True
            return
        owned.add(key)  # before the wait, so an interrupted wait is seen too
        try:
            with local.lock(name, cache_dir=cache_dir):
                yield False
        finally:
            owned.discard(key)


def holds(name: str, *, cache_dir: Path | str | None = None) -> bool:
    """Whether this thread holds (or is waiting for) the lock kind *name*."""
    return (name, str(local.cache_root(cache_dir))) in _LOCAL.__dict__.get("locks", ())


@contextmanager
def flush_on_sigterm() -> Iterator[None]:
    """Write pending counts before a plain ``SIGTERM`` ends the process.

    Only where nothing else handles the signal. The process then dies of
    ``SIGTERM`` as it would have. A signal that lands while this thread holds a
    ledger lock writes nothing (:func:`flush` declines).
    """

    def handle(signum: int, _frame: Any) -> None:
        try:
            flush()
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    installed = False
    if (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    ):
        signal.signal(signal.SIGTERM, handle)
        installed = True
    try:
        yield
    finally:
        if installed and signal.getsignal(signal.SIGTERM) is handle:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


def countable(
    ledger_id: Hashable, probe: Callable[[], bool] | None = None, *, every: bool = False
) -> bool:
    """Whether a read for *ledger_id* may be counted instead of written.

    False after a failed flush. *probe* (does the ledger open for append?) runs once
    per flush window, or before every counted read with *every*.
    """
    if ledger_id in _FAILED:
        return False
    if probe is not None and (every or ledger_id not in _PROBED):
        if not probe():
            return False
        _PROBED.add(ledger_id)
    return True


def _arm() -> None:
    """Start the interval timer. Call with :data:`_MUTEX` held."""
    global _TIMER
    if _TIMER is None and (_PENDING or _DEFERRED):
        _TIMER = threading.Timer(FLUSH_SECONDS, _on_timer)
        _TIMER.daemon = True
        try:
            _TIMER.start()
        except RuntimeError:  # no new threads once the interpreter is shutting down
            _TIMER = None


def _on_timer() -> None:
    global _TIMER
    with _MUTEX:
        _TIMER = None
    flush()
    # Compression happens here with no counter lock held, so nobody waits on it.
    with _MUTEX:
        deferred = list(_DEFERRED.values())
        _DEFERRED.clear()
    for archive in deferred:
        try:
            archive()
        except Exception as exc:  # noqa: BLE001 - the next append tries again
            _LOGGER.warning("access ledger not archived: %s", type(exc).__name__)
    with _MUTEX:
        _arm()


def defer_archive(ledger_id: Hashable, archive: Callable[[], None]) -> None:
    """Have the interval timer run *archive*: a summary row never archives itself."""
    with busy(), _MUTEX:
        _DEFERRED[ledger_id] = archive
        _arm()


def count(key: Hashable, writer: Writer) -> None:
    """Add one read to the counter *key*; *writer* writes its summary row."""
    global _TOTAL
    with busy(), _MUTEX:
        held = _PENDING.get(key)
        if held is None:
            _PENDING[key] = _Pending(1, now_iso(), writer)
        else:
            held.count += 1
        _TOTAL += 1
        full = _TOTAL >= FLUSH_BUDGET
        _arm()
    if full:
        flush()


def pending() -> int:
    """Counted reads not yet written."""
    with busy(), _MUTEX:
        return sum(item.count for item in _PENDING.values())


def flush() -> int:
    """Write one summary row per pending counter; return how many were written."""
    global _TOTAL, _TIMER
    if getattr(_LOCAL, "depth", 0):
        return 0
    written = 0
    with busy(), _FLUSHING:
        with _MUTEX:
            keys = list(_PENDING)
            _TOTAL = 0
            _PROBED.clear()
            # a waiting archive keeps its timer, so frequent flushes cannot put it off
            if _TIMER is not None and not _DEFERRED:
                _TIMER.cancel()
                _TIMER = None
        for key in keys:
            with _MUTEX:
                item = _PENDING.pop(key, None)
            if item is None:
                continue
            done = False
            try:
                item.writer(item.count, item.since)
                done = True
                written += 1
                _FAILED.discard(_ledger_of(key))
            except Exception as exc:  # noqa: BLE001 - keep the count and try again
                _FAILED.add(_ledger_of(key))
                _LOGGER.warning(
                    "%d counted read(s) not yet recorded: %s", item.count, type(exc).__name__
                )
            finally:
                if not done:
                    with _MUTEX:
                        held = _PENDING.get(key)
                        if held is None:
                            _PENDING[key] = item
                        else:
                            held.count += item.count
                            held.since = item.since
    with busy(), _MUTEX:
        _arm()
    return written


def _ledger_of(key: Hashable) -> Hashable:
    """A counter key begins with its ledger's id."""
    return key[0] if isinstance(key, tuple) else key


def _reset() -> None:
    """Drop every pending count and timer (a forked child, and tests)."""
    global _TOTAL, _TIMER, _MUTEX, _FLUSHING
    if _TIMER is not None:
        _TIMER.cancel()
    _TIMER = None
    _TOTAL = 0
    _MUTEX = threading.RLock()
    _FLUSHING = threading.Lock()
    _PENDING.clear()
    _DEFERRED.clear()
    _FAILED.clear()
    _PROBED.clear()
    _CHECKED.clear()
    _FIRST_TS.clear()
    _PATHS.clear()


atexit.register(flush)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset)


# -- bounds and segments ------------------------------------------------------


@dataclass(frozen=True)
class Bounds:
    """When a ledger's oldest segment leaves it. ``0`` switches a bound off."""

    max_bytes: int = 256 * 1024 * 1024
    max_age_days: float = 90.0
    at_limit: str = "archive"

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> Bounds:
        """The bounds the ``access_ledgers`` settings of *config* ask for."""
        from athenaeum.config import (
            resolve_access_at_limit,
            resolve_access_max_age_days,
            resolve_access_max_bytes,
        )

        return cls(
            max_bytes=resolve_access_max_bytes(config),
            max_age_days=resolve_access_max_age_days(config),
            at_limit=resolve_access_at_limit(config),
        )

    @property
    def segment_bytes(self) -> int:
        return max((self.max_bytes or Bounds.max_bytes) // 8, 1)

    @property
    def segment_age_days(self) -> float:
        return self.max_age_days / 4


def _mtime(path: Path) -> int:
    """*path*'s change time, ``0`` when it is not there."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _now() -> datetime:
    return datetime.now(UTC)


def _older(stamp: object, days: float) -> bool:
    if not days or not isinstance(stamp, str):
        return False
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return _now() - when > timedelta(days=days)


#: Per process: when a ledger was last looked at for archiving, and the time of the
#: first row of its active file.
_CHECKED: dict[Hashable, float] = {}
_FIRST_TS: dict[Hashable, str] = {}
_PATHS: dict[Hashable, tuple[tuple[int, ...], list[Path]]] = {}


@dataclass(frozen=True)
class Segments:
    """One ledger: its active file, closed segments, manifest and archives.

    *chain* names a decision-log chain; ``None`` is the ``access_audit`` ledger.
    """

    cache_dir: Path | str | None = None
    chain: str | None = None

    @property
    def _prefix(self) -> str:
        return "access_audit" if self.chain is None else "access_decision"

    @property
    def id(self) -> tuple[str, str, str]:
        return self._prefix, str(local.cache_root(self.cache_dir)), self.chain or ""

    def active(self) -> local.Ledger:
        if self.chain is None:
            return local.ledger("access_audit", cache_dir=self.cache_dir)
        return local.ledger("access_decision_log", cache_dir=self.cache_dir, key=self.chain)

    def segment(self, name: str) -> local.Ledger:
        return local.ledger(f"{self._prefix}_segment", cache_dir=self.cache_dir, key=name)

    def archive(self, name: str) -> local.Ledger:
        return local.ledger(f"{self._prefix}_archive", cache_dir=self.cache_dir, key=name)

    def name(self, number: int) -> str:
        return f"{number:012d}" if self.chain is None else f"{self.chain}.{number:012d}"

    def _state(self) -> local.State:
        return local.state(f"{self._prefix}_manifest", cache_dir=self.cache_dir, key=self.chain)

    def manifest(self) -> dict[str, Any]:
        """``segments`` (oldest first), ``archives``, the ``start`` anchor of the
        oldest retained row and the ``next`` segment number. ``ValueError`` for a
        manifest that cannot be read."""
        stored = self._state().get()
        value = stored.value if stored is not None else {}
        if not isinstance(value, dict):
            raise ValueError("the access ledger manifest is not a mapping")
        value = {"segments": [], "archives": [], "start": [0, _GENESIS], "next": 1, **value}
        start = value["start"]
        if not (
            isinstance(start, list)
            and len(start) == 2
            and isinstance(start[0], int)
            and isinstance(start[1], str)
            and isinstance(value["next"], int)
        ):
            raise ValueError("the access ledger manifest has a malformed start anchor")
        for kind in ("segments", "archives"):
            if not isinstance(value[kind], list) or not all(
                self._well_formed(entry) for entry in value[kind]
            ):
                raise ValueError(f"the access ledger manifest has a malformed {kind} entry")
        return value

    def _well_formed(self, entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        name = entry.get("name")
        if not isinstance(name, str) or not _SEGMENT_NAME.fullmatch(name):
            return False
        if self.chain is None:
            return True
        numbers = entry.get("first_seq"), entry.get("last_seq")
        hashes = entry.get("start_hash"), entry.get("last_hash")
        return all(isinstance(n, int) for n in numbers) and all(
            isinstance(h, str) for h in hashes
        )

    def save(self, manifest: dict[str, Any]) -> None:
        self._state().put(manifest, expect=local.ANY)

    def closed(self) -> list[tuple[dict[str, Any], local.Ledger]]:
        """Listed segments whose file exists, oldest first.

        A listed file that is absent is skipped: an interrupted rotation lists a
        segment before the rename. A removed segment shows as a gap in the chain.
        """
        found = []
        for entry in self.manifest()["segments"]:
            ledger = self.segment(entry["name"])
            if ledger.present():
                found.append((entry, ledger))
        return found

    def iter_lines(self) -> Iterator[bytes]:
        for _, ledger in self.closed():
            yield from ledger.iter_lines_from(0)
        yield from self.active().iter_lines_from(0)

    def snapshot_lines(self) -> Iterator[bytes]:
        """The rows there are now. Call under the writers' lock, read after it.

        The caller holds the archive lock, so no listed segment is removed meanwhile.
        """
        closed = [ledger for _, ledger in self.closed()]
        active = self.active().snapshot_lines()

        def lines() -> Iterator[bytes]:
            for ledger in closed:
                yield from ledger.iter_lines_from(0)
            yield from active

        return lines()

    def iter_lines_reversed(self) -> Iterator[bytes]:
        yield from self.active().iter_lines_reversed()
        for _, ledger in reversed(self.closed()):
            yield from ledger.iter_lines_reversed()

    def iter_reversed(self) -> Iterator[dict[str, Any]]:
        yield from self.active().iter_reversed()
        for _, ledger in reversed(self.closed()):
            yield from ledger.iter_reversed()

    def live_bytes(self) -> int:
        return self.active().size() + sum(led.size() for _, led in self.closed())

    def archived_bytes(self) -> int:
        return sum(
            self.archive(entry["name"]).size()
            for entry in self.manifest()["archives"]
            if entry.get("mode") != "drop"
        )

    def paths(self) -> list[Path]:
        """This ledger's manifest, segment files and archive files.

        Found by listing the folders, not by reading the manifest, so protection
        does not depend on a readable one. Never refuses: a facade asks this while
        it serves ordinary file operations, also over a store that contains the
        cache folder, which every accessor here would refuse. The listing is read
        again only when a folder changes.
        """
        cache = local.cache_root(self.cache_dir)

        def where(kind: str) -> Path:
            return cache / local.kind(f"{self._prefix}_{kind}").relpath.replace(
                "{key}", self.chain or ""
            )

        folders = [where("segment").parent, where("archive").parent]
        manifest = where("manifest")
        stamp = tuple(_mtime(path) for path in (manifest, *folders))
        kept = _PATHS.get(self.id)
        if kept is None or kept[0] != stamp:
            found = [manifest] if stamp[0] else []
            prefix = "" if self.chain is None else f"{self.chain}."
            for folder in folders:
                try:
                    found += [p for p in folder.iterdir() if p.name.startswith(prefix)]
                except OSError:
                    continue
            kept = _PATHS[self.id] = stamp, found
        return kept[1]

    def _first_ts(self, field: str) -> str | None:
        for line in self.active().iter_lines_from(0):
            if not line.strip():
                continue
            try:
                value = json.loads(line).get(field)
            except (ValueError, AttributeError):
                return None
            return value if isinstance(value, str) else None
        return None

    def due_rotation(self, bounds: Bounds, field: str) -> bool:
        """Whether the active file is full, or its first row (*field* holds its time)
        is old enough to close."""
        size = self.active().size()
        if not size:
            return False
        if bounds.max_bytes and size >= bounds.segment_bytes:
            return True
        if not bounds.max_age_days:
            return False
        kept = _FIRST_TS.get(self.id)
        if kept is None or _older(kept, bounds.segment_age_days):
            kept = self._first_ts(field)
            if kept is None:
                return False
            _FIRST_TS[self.id] = kept
        return _older(kept, bounds.segment_age_days)

    def rotate(self, entry: dict[str, Any]) -> None:
        """Close the active file as *entry*'s segment. Call under the writers' lock.

        The manifest is written first: a crash before the rename leaves a listed,
        absent file, and the rows still in the active one.
        """
        manifest = self.manifest()
        kept = [e for e in manifest["segments"] if e["name"] != entry["name"]]
        manifest["segments"] = [*kept, entry]
        manifest["next"] = manifest["next"] + 1
        self.save(manifest)
        self.active().move_to(self.segment(entry["name"]))
        _FIRST_TS.pop(self.id, None)

    def _newest(self, ledger: local.Ledger) -> object:
        """The time of a closed segment's last row, read from the row itself."""
        field = "at" if self.chain is None else "ts"
        return next(ledger.iter_reversed(), {}).get(field)

    def due_archive(self, bounds: Bounds) -> dict[str, Any] | None:
        """The oldest segment's entry when a bound says it must leave, else ``None``."""
        closed = self.closed()
        if not closed:
            return None
        entry = closed[0][0]
        if bounds.max_bytes and self.live_bytes() > bounds.max_bytes:
            return entry
        if not bounds.max_age_days:
            return None
        return entry if _older(self._newest(closed[0][1]), bounds.max_age_days) else None

    def due(self, bounds: Bounds) -> list[tuple[str | None, int]]:
        """What a bound says should leave now, oldest first, as ``(name, bytes)``.

        A ``None`` name is the active file, which has to be closed first.
        """
        closed = [(entry["name"], led, led.size()) for entry, led in self.closed()]
        live = self.active().size() + sum(size for _, _, size in closed)
        found: list[tuple[str | None, int]] = []

        def leaves(newest: object) -> bool:
            if bounds.max_bytes and live > bounds.max_bytes:
                return True
            return _older(newest, bounds.max_age_days)

        for name, ledger, size in closed:
            if not leaves(self._newest(ledger)):
                return found
            found.append((name, size))
            live -= size
        active = self.active()
        field = "at" if self.chain is None else "ts"
        if self.due_rotation(bounds, field) and leaves(self._newest(active)):
            found.append((None, active.size()))
        return found

    def check_due(self, *, rotated: bool, clock: float) -> bool:
        """Whether this process should look for a segment to archive now."""
        last = _CHECKED.get(self.id)
        if not rotated and last is not None and clock - last < _ARCHIVE_CHECK_SECONDS:
            return False
        _CHECKED[self.id] = clock
        return True

    def compress(self, entry: dict[str, Any]) -> None:
        """Write *entry*'s segment, compressed, to the archive. The segment stays."""
        self.archive(entry["name"]).remove_stale_temps()
        self.segment(entry["name"]).compress_to(self.archive(entry["name"]))

    def retire(self, entry: dict[str, Any], mode: str) -> None:
        """Take *entry* out of the live ledger and remove its segment file.

        Call under the writers' lock, after :meth:`compress` unless *mode* is ``drop``.
        """
        manifest = self.manifest()
        manifest["segments"] = [e for e in manifest["segments"] if e["name"] != entry["name"]]
        manifest["archives"] = [
            *(e for e in manifest["archives"] if e["name"] != entry["name"]),
            {**entry, "mode": mode},
        ]
        if "last_seq" in entry:
            manifest["start"] = [entry["last_seq"], entry["last_hash"]]
        self.save(manifest)
        # also any segment an earlier, interrupted retire left behind
        for done in manifest["archives"]:
            self.segment(done["name"]).remove()


# -- the access_audit ledger --------------------------------------------------


def append_audit(
    record: dict[str, Any],
    *,
    cache_dir: Path | str | None = None,
    bounds: Bounds | None = None,
    archive: bool = True,
) -> None:
    """Append one ``access_audit`` row, rotating and archiving when *bounds* is given.

    With *archive* false (a summary row) nothing is compressed here; the interval
    timer is asked to do it.
    """
    log = Segments(cache_dir)
    rotated = False
    with held("access_audit_lock", cache_dir=cache_dir) as nested:
        if nested:  # a signal handler inside an append: one O_APPEND row, nothing else
            log.active().append(record)
            return
        # Closed before the new row goes in, so a segment's age is its last row's.
        if bounds is not None:
            try:
                if log.due_rotation(bounds, "at"):
                    number = log.manifest()["next"]
                    log.rotate({"name": log.name(number)})
                    rotated = True
            except Exception as exc:  # noqa: BLE001 - the row is appended whatever happens
                _LOGGER.warning("access audit ledger not rotated: %s", type(exc).__name__)
        log.active().append(record)
    if bounds is None or time_bounded():
        return

    def inline() -> None:
        archive_due_audit(
            cache_dir=cache_dir, bounds=bounds, max_source_bytes=INLINE_ARCHIVE_BYTES
        )

    if not archive:
        defer_archive(log.id, inline)
    else:
        try:
            if log.check_due(rotated=rotated, clock=_now().timestamp()):
                inline()
        except Exception as exc:  # noqa: BLE001 - a read never fails for an archive
            _LOGGER.warning("access audit ledger not archived: %s", type(exc).__name__)


def rotate_audit_if_due(*, cache_dir: Path | str | None = None, bounds: Bounds) -> None:
    """Close the ``access_audit`` active file when it is due, without appending."""
    log = Segments(cache_dir)
    with held("access_audit_lock", cache_dir=cache_dir) as nested:
        if not nested and log.due_rotation(bounds, "at"):
            log.rotate({"name": log.name(log.manifest()["next"])})


def archive_due_audit(
    *,
    cache_dir: Path | str | None = None,
    bounds: Bounds,
    max_source_bytes: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Archive (or drop) every ``access_audit`` segment a bound has reached.

    Compression runs outside the writers' lock. Another process already archiving
    is left to it. With *max_source_bytes*, a segment that would take the call past
    it is left for a caller that has the time.
    """
    log = Segments(cache_dir)
    with busy(), local.try_lock("access_ledger_archive_lock", cache_dir=cache_dir) as mine:
        left = max_source_bytes
        while mine and (entry := log.due_archive(bounds)) is not None:
            size = log.segment(entry["name"]).size()
            if left is not None:
                if size > left:
                    return
                left -= size
            if progress is not None:
                progress(f"access audit ledger: {bounds.at_limit} {entry['name']}, {size} bytes")
            if bounds.at_limit != "drop":
                log.compress(entry)
            with held("access_audit_lock", cache_dir=cache_dir) as nested:
                if nested:
                    return
                log.retire(entry, bounds.at_limit)
