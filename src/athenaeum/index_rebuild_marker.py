# SPDX-License-Identifier: Apache-2.0
"""The "full index rebuild required" marker (issue athenaeum#3320).

A full index rebuild re-embeds the whole corpus. On a large wiki that takes
far longer than the SessionEnd deadline allows, so :func:`athenaeum.librarian.session_end`
never attempts one. When it finds the index cannot be reused (a metadata-schema
roll, an embedding-model swap, a missing index file), it records this marker
and returns. Before this marker existed, every session close started the
doomed rebuild again, was killed at the deadline, and left the index on the
old format for the next close to try again.

The full rebuild has one owner: :func:`athenaeum.librarian.reindex` when run
with no session deadline, which is what the nightly ``athenaeum run``
(``refresh_index_after_run``) and an explicit ``athenaeum reindex`` both
call. ``reindex`` records each attempt here, records a failure when one
raises, and deletes the marker once a rebuild completes. Later session ends
then go back to incremental work.

An attempt that was killed outright (a ``timeout``, a reboot) never reaches
the code that would record its failure. So :func:`record_attempt_started`
counts any earlier attempt that is still marked in progress as a failure
first. ``consecutive_failures`` therefore counts kills as well as errors.
``athenaeum doctor`` warns once it reaches
:data:`FAILURE_WARN_THRESHOLD`.

The marker lives at ``<cache_dir>/full-rebuild-required.json``, next to the
index it describes. Writes are atomic, and reads are tolerant: a missing or
corrupt file reads as "no marker", because the marker is advisory. The index
manifest stays the source of truth for whether the index is usable.

Every update is a read-modify-write on the ``full_rebuild_marker`` state kind
(athenaeum#3262): it reads the marker and its version, plans the new marker from
what it read, and stores it only if the version still matches. When another
process changed the marker in between, the update re-reads and plans again, up to
:data:`_ATTEMPTS` times, so a concurrent deferral or attempt is never replayed over
and lost.

Layering: L2 leaf. Imports :mod:`athenaeum.storage` (lazily resolved) and
:mod:`athenaeum.clock` only. Callers resolve the cache dir and pass it in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.storage import ANY, local

log = logging.getLogger(__name__)

#: File name of the marker under the index cache dir.
MARKER_NAME = "full-rebuild-required.json"

#: Consecutive failed attempts (errors or kills) at which ``athenaeum doctor``
#: stops reporting the pending rebuild as routine and warns.
FAILURE_WARN_THRESHOLD = 3

_FORMAT_VERSION = 1

#: Planning attempts an update makes before it gives up on a marker that keeps changing.
_ATTEMPTS = 8


@dataclass(frozen=True)
class FullRebuildMarker:
    """What the marker file records."""

    reason: str
    backend: str
    first_recorded_at: str
    last_deferred_at: str | None = None
    #: How many session ends skipped the rebuild because of this marker.
    deferrals: int = 0
    #: Rebuild attempts started since the marker was recorded.
    attempts: int = 0
    #: Attempts in a row that did not complete (raised, or were killed).
    consecutive_failures: int = 0
    #: Set while an attempt is running; still set later means it was killed.
    attempt_started_at: str | None = None
    last_failure_at: str | None = None
    last_failure: str | None = None

    @property
    def failing(self) -> bool:
        """True once failures have reached :data:`FAILURE_WARN_THRESHOLD`."""
        return self.consecutive_failures >= FAILURE_WARN_THRESHOLD


def marker_path(cache_dir: Path) -> Path:
    """Where the marker lives for the index under ``cache_dir``."""
    return cache_dir / MARKER_NAME


def _state(cache_dir: Path) -> local.State:
    return local.state("full_rebuild_marker", cache_dir=cache_dir)


def _from_payload(payload: Any, path: Path) -> FullRebuildMarker | None:
    if not isinstance(payload, dict):
        return None
    try:
        return FullRebuildMarker(
            reason=str(payload["reason"]),
            backend=str(payload.get("backend", "")),
            first_recorded_at=str(payload["first_recorded_at"]),
            last_deferred_at=_opt_str(payload.get("last_deferred_at")),
            deferrals=int(payload.get("deferrals", 0)),
            attempts=int(payload.get("attempts", 0)),
            consecutive_failures=int(payload.get("consecutive_failures", 0)),
            attempt_started_at=_opt_str(payload.get("attempt_started_at")),
            last_failure_at=_opt_str(payload.get("last_failure_at")),
            last_failure=_opt_str(payload.get("last_failure")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("ignoring malformed full-rebuild marker at %s: %s", path, exc)
        return None


def read_marker(cache_dir: Path) -> FullRebuildMarker | None:
    """The marker under ``cache_dir``, or ``None`` if absent or unreadable."""
    path = marker_path(cache_dir)
    try:
        found = _state(cache_dir).get()
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("ignoring unreadable full-rebuild marker at %s: %s", path, exc)
        return None
    if found is None:
        return None
    return _from_payload(found.value, path)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _update(
    cache_dir: Path,
    plan: Callable[[FullRebuildMarker | None], FullRebuildMarker | None],
) -> FullRebuildMarker | None:
    """Read the marker, plan its successor with *plan*, and store it if nothing changed.

    *plan* gets the marker as just read (``None`` when absent or unreadable) and
    returns the marker to store, or ``None`` to store nothing. A marker that changed
    since it was read makes the store fail on its version; the update then reads again
    and plans again from what is there now, never replaying the stale plan.
    """
    state = _state(cache_dir)
    path = marker_path(cache_dir)
    for _ in range(_ATTEMPTS):
        expect: Any
        try:
            found = state.get()
        except (OSError, ValueError) as exc:
            # A marker that cannot be read has no version to compare. The marker is
            # advisory and a corrupt one reads as "no marker", so it is replaced.
            log.warning("replacing unreadable full-rebuild marker at %s: %s", path, exc)
            existing, expect = None, ANY
        else:
            existing = None if found is None else _from_payload(found.value, path)
            expect = None if found is None else found.version
        marker = plan(existing)
        if marker is None:
            return None
        payload = {"format_version": _FORMAT_VERSION, **asdict(marker)}
        try:
            state.put(payload, expect=expect, indent=2, sort_keys=False, trailing_newline=True)
        except local.VersionConflict:
            continue
        return marker
    raise local.VersionConflict(
        f"full-rebuild marker at {path} kept changing; gave up after {_ATTEMPTS} attempts"
    )


def record_deferred(cache_dir: Path, *, reason: str, backend: str) -> FullRebuildMarker:
    """Record that a session end skipped a required full rebuild.

    Creates the marker on the first deferral and bumps ``deferrals`` after
    that. The reason and backend are refreshed each time, since the blocker
    the session end saw is the current one.
    """

    def plan(existing: FullRebuildMarker | None) -> FullRebuildMarker:
        now = now_iso()
        if existing is None:
            return FullRebuildMarker(
                reason=reason,
                backend=backend,
                first_recorded_at=now,
                last_deferred_at=now,
                deferrals=1,
            )
        return _replace(
            existing,
            reason=reason,
            backend=backend,
            last_deferred_at=now,
            deferrals=existing.deferrals + 1,
        )

    marker = _update(cache_dir, plan)
    assert marker is not None
    return marker


def record_attempt_started(cache_dir: Path, *, reason: str, backend: str) -> FullRebuildMarker:
    """Record that a full rebuild is starting.

    Creates the marker if none exists, so a rebuild the nightly run starts
    before any session end saw the problem is tracked too. If an earlier
    attempt is still marked in progress, that attempt never finished and
    never recorded an outcome, so it was killed: it counts as a failure.
    """

    def plan(existing: FullRebuildMarker | None) -> FullRebuildMarker:
        now = now_iso()
        if existing is None:
            return FullRebuildMarker(
                reason=reason,
                backend=backend,
                first_recorded_at=now,
                attempts=1,
                attempt_started_at=now,
            )
        failures = existing.consecutive_failures
        last_failure_at = existing.last_failure_at
        last_failure = existing.last_failure
        if existing.attempt_started_at is not None:
            failures += 1
            last_failure_at = existing.attempt_started_at
            last_failure = (
                "the attempt started at "
                f"{existing.attempt_started_at} never finished (killed or timed out)"
            )
        return _replace(
            existing,
            reason=reason or existing.reason,
            backend=backend or existing.backend,
            attempts=existing.attempts + 1,
            consecutive_failures=failures,
            attempt_started_at=now,
            last_failure_at=last_failure_at,
            last_failure=last_failure,
        )

    marker = _update(cache_dir, plan)
    assert marker is not None
    return marker


def record_attempt_failed(cache_dir: Path, error: str) -> FullRebuildMarker | None:
    """Record that the running attempt raised ``error``."""

    def plan(existing: FullRebuildMarker | None) -> FullRebuildMarker | None:
        if existing is None:
            return None
        return _replace(
            existing,
            consecutive_failures=existing.consecutive_failures + 1,
            attempt_started_at=None,
            last_failure_at=now_iso(),
            last_failure=error,
        )

    return _update(cache_dir, plan)


def clear(cache_dir: Path) -> bool:
    """Delete the marker. Returns True if there was one to delete."""
    if not local.probe(marker_path(cache_dir)).exists:
        return False
    _state(cache_dir).delete()
    return True


def _replace(marker: FullRebuildMarker, **changes: Any) -> FullRebuildMarker:
    return FullRebuildMarker(**{**asdict(marker), **changes})


def describe(marker: FullRebuildMarker) -> str:
    """One-line human summary, shared by ``doctor`` and the session-end log."""
    parts = [f"full index rebuild pending since {marker.first_recorded_at} ({marker.reason})"]
    if marker.deferrals:
        parts.append(f"skipped by {marker.deferrals} session end(s)")
    if marker.consecutive_failures:
        parts.append(f"{marker.consecutive_failures} failed attempt(s) in a row")
        if marker.last_failure:
            parts.append(f"last: {marker.last_failure}")
    return "; ".join(parts)
