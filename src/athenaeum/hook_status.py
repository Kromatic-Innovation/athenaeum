# SPDX-License-Identifier: Apache-2.0
"""Shipped-hook degradation status (issue athenaeum#2204).

A shipped Claude Code hook (``session-start-recall.sh``, the packaged
``athenaeum-claude-hook`` adapter) can run in a degraded mode for reasons a
user has no way to discover without running something by hand: no cached
``ANTHROPIC_API_KEY`` (LLM topic extraction falls back to a regex/stopword
extractor), the configured search backend's index has never been built
(recall is served from whatever IS ready, which may be nothing on a brand
new session), or a foreground step ran out of its remaining
:func:`athenaeum.config.resolve_hook_budget_seconds` budget and was skipped.
Before this issue the ONLY signal for any of this was a line printed to
stderr, and the shipped ``settings-snippet.json`` ends every hook command
with ``2>/dev/null || true`` -- the one channel that could have shown it was
also the one channel every shipped install throws away.

Three pieces:

- :func:`record_degradation` -- append one event. Called by
  ``session-start-recall.sh`` (via a ``python -c`` one-liner; it has no other
  way to reach this module) and by :mod:`athenaeum.claude_code_adapter`
  directly. Best-effort: never raises, matching every fail-open hook
  contract in this issue.
- :func:`read_latest_degradation` -- read it back. This is what
  :func:`athenaeum.status.status` surfaces under its ``hook_degradation``
  key (AC8), and what :func:`maybe_session_notice` below reads to decide
  whether there is anything to say at all.
- :func:`maybe_session_notice` -- the AC9 "at most once per session" gate.
  Both hooks that can detect a degradation call this with the hook's own
  ``session_id`` (every Claude Code hook payload carries one); whichever
  calls it FIRST for a given session wins the "show it" slot, and every
  later call for that same session (from either hook) sees ``None``. The
  caller is responsible for printing the returned text on its OWN
  ``additionalContext``/``hookSpecificOutput`` channel -- never stderr,
  which is exactly the channel the shipped snippet already discards (AC10).
  This module has no opinion on transport; it only decides WHETHER and
  WHAT, never HOW to deliver it.

Storage: append-only JSONL under ``<cache_dir>/hook_degradation.jsonl`` (AC7:
"a status file under the cache dir"), resolved by the CALLER via
:func:`athenaeum.config_core.resolve_cache_dir` -- this module never resolves a
cache dir itself, matching :mod:`athenaeum.push_metrics`'s own convention of
taking a *cache_dir* parameter rather than re-resolving it. Oldest-first, one
line per event, so "the latest degradation" (what AC8 asks for) is simply
the LAST line -- a scan, not a parse of a single mutated record, so an
operator debugging "recall felt weak last Tuesday" is not limited to
whatever the most recent run happened to overwrite. Every write is one
fsynced ``O_APPEND`` line through the ``hook_degradation`` ledger of
:mod:`athenaeum.storage.local`, so two near-simultaneous writers each land
their own line (nothing here reaches for a real lock; see ``runlock.py``'s
module docstring).

Layering: L3 service. Imports :mod:`athenaeum.storage.local` (L0) at module
scope; nothing else.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Literal

from athenaeum.storage import ANY, local

#: The three degradation kinds AC7 names, verbatim. A plain ``Literal``
#: rather than an ``Enum``: the shell hook reaches this module only via a
#: ``python -c`` one-liner passing a bare string on argv, so a stringly-typed
#: cross-language interface is what actually exists; the ``Literal`` keeps
#: mypy honest for the in-process caller (:mod:`athenaeum.claude_code_adapter`)
#: without pretending the shell side carries anything richer.
DegradationEvent = Literal[
    "no_api_key",
    "index_not_ready",
    "step_timeout",
    "credential_fetch_failed",
    "vector_refresh_failed",
    "vector_query_failed",
    "access_row_lost",
]

#: The two vector-index failures. They are read by kind, not as "the last row":
#: every session start records ``no_api_key`` on a keyless install, which would
#: otherwise hide them. Each has its own once-per-session notice slot.
VECTOR_EVENTS = ("vector_refresh_failed", "vector_query_failed")

#: Vector-manifest key: when the last SUCCESSFUL build started (epoch seconds).
MANIFEST_BUILT_AT = "built_at"

#: How long a failed query is reported when no build has succeeded since. A
#: failed refresh has no such window: it stands until a build succeeds.
QUERY_FAILURE_WINDOW = timedelta(hours=24)

#: What a degradation read or write may fail with and still be swallowed: a refusal
#: from the local face (a cache directory inside a store, an unusable kind) is as
#: much "never block a turn/session" as an ``OSError``.
_NEVER_FAIL = (OSError, local.LocalRefusal)

#: Vector events this process has hit and not yet announced. A hook run is one
#: process per prompt, so this is "what failed on this turn".
_failed_this_process: set[str] = set()

_DEGRADATION_FILENAME = "hook_degradation.jsonl"
_VECTOR_FAILURES_FILENAME = "vector-failures.json"
_NOTICE_SHOWN_DIRNAME = "hook_notice_shown"

#: How recent a degradation must be for :func:`maybe_session_notice` to
#: surface it to a NEW session. The JSONL log itself is history and is never
#: cleared (``athenaeum status`` still reports the latest event with its
#: timestamp); this window only stops a long-resolved event -- an
#: ``index_not_ready`` from before the index was built, a one-off
#: ``step_timeout`` -- from being injected into every later session. It
#: does not hide a degradation that is still live: every event kind is
#: re-recorded on each hook run while its condition persists
#: (``session-start-recall.sh`` re-checks the key and the index at every
#: session start), so a live condition always carries a fresh timestamp.
#: The window only has to span the gap between a session's start and its
#: first prompt, which is where the notice is claimed.
NOTICE_MAX_AGE = timedelta(hours=1)

_LEDGER_SCAN_ROWS = 200

_NOTICE_TEXT: dict[str, str] = {
    "no_api_key": (
        "[athenaeum] Recall is running without a cached ANTHROPIC_API_KEY -- "
        "topic extraction fell back to regex-only. Run `athenaeum status` "
        "for details."
    ),
    "index_not_ready": (
        "[athenaeum] The recall index hasn't finished building yet -- this "
        "session may see fewer results than usual. Run `athenaeum status` "
        "for details."
    ),
    "step_timeout": (
        "[athenaeum] A recall hook step ran out of its foreground budget and "
        "was skipped. Run `athenaeum status` for details."
    ),
    # Issue athenaeum#2205: a configured credential source (a key command,
    # or an explicit `op://` reference) failed, timed out, or returned
    # nothing. Deliberately says nothing about WHICH of the three it was
    # and nothing about the value -- the secret store's own stderr can
    # quote a credential, and this text reaches the model's context.
    "credential_fetch_failed": (
        "[athenaeum] A configured credential source did not return a key -- "
        "recall is running on whatever was already cached. Run "
        "`athenaeum status` for details."
    ),
    "vector_refresh_failed": (
        "[athenaeum] The last vector index refresh failed, so semantic recall may "
        "be out of date until a rebuild succeeds. Run `athenaeum doctor` for "
        "details."
    ),
    "vector_query_failed": (
        "[athenaeum] Semantic recall failed -- these results are keyword matches "
        "only. Run `athenaeum doctor` for details."
    ),
}

_NOTICE_TEXT["access_row_lost"] = (
    "[athenaeum] Access records could not be written; local work went on. Run "
    "`athenaeum doctor` for details."
)

_DEFAULT_NOTICE_TEXT = (
    "[athenaeum] A recall hook degraded this session. Run `athenaeum status` "
    "for details."
)


def record_degradation(
    cache_dir: Path, hook: str, event: DegradationEvent, detail: str = ""
) -> None:
    """Append one degradation event for *hook* (issue athenaeum#2204 AC7).

    *hook* is a short, free-text label naming the caller (e.g.
    ``"session-start"``, ``"user-prompt"``) -- not validated against a fixed
    set, since new hooks may call this without a code change here. *detail*
    is a short human-readable sentence; never raises, never logs -- a
    degradation-tracking write must never itself become a second failure for
    a hook whose whole contract is "never block a turn/session."
    """
    record: dict[str, object] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "hook": hook,
        "event": event,
        "detail": detail,
    }
    if event in VECTOR_EVENTS:
        _failed_this_process.add(event)
        if not _note_vector_failure(cache_dir, record):
            return
    try:
        local.ledger("hook_degradation", cache_dir=cache_dir).append_line(
            json.dumps(record) + "\n"
        )
    except _NEVER_FAIL:
        pass


def _vector_failures(cache_dir: Path) -> dict[str, dict[str, object]]:
    """The standing vector failures, by event: one small state file, so the
    per-prompt path never reads the vector manifest or scans the ledger."""
    try:
        found = local.state("vector_failures", cache_dir=cache_dir).get()
    except (ValueError, *_NEVER_FAIL):
        return {}
    value = found.value if found is not None else None
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if k in VECTOR_EVENTS and isinstance(v, dict)}


def _note_vector_failure(cache_dir: Path, record: dict[str, object]) -> bool:
    """Put *record* in the state file. ``True`` when it also belongs in the
    ledger: a new failure, a different one, or the last row has gone stale, so a
    broken install does not add a row on every prompt."""
    failures = _vector_failures(cache_dir)
    event = str(record["event"])
    previous = failures.get(event, {})
    logged_at = previous.get("logged_at")
    fresh = isinstance(logged_at, str) and not _is_stale(
        {"ts": logged_at}, datetime.now(timezone.utc)
    )
    repeat = fresh and previous.get("detail") == record["detail"]
    failures[event] = {**record, "logged_at": logged_at if repeat else record["ts"]}
    try:
        local.state("vector_failures", cache_dir=cache_dir).put(failures, expect=ANY)
    except (*_NEVER_FAIL, local.VersionConflict):
        pass
    return not repeat


def record_unrecorded_build(cache_dir: Path, detail: str, indexed_at: float) -> None:
    """A build indexed the pages (as of *indexed_at*) but could not record that
    it did. Rebuilding again would not help until the pages change, so the time
    is kept for :func:`athenaeum.search.vector_refresh_needed` to back off on."""
    previous = _vector_failures(cache_dir).get("vector_refresh_failed", {})
    record_degradation(cache_dir, "vector-index", "vector_refresh_failed", detail)
    failures = _vector_failures(cache_dir)
    row = failures.setdefault("vector_refresh_failed", {})
    row["indexed_at"] = indexed_at
    # Kept across repeats, so the notice is said once rather than per session.
    row["unrecorded_since"] = previous.get("unrecorded_since", row.get("ts"))
    try:
        local.state("vector_failures", cache_dir=cache_dir).put(failures, expect=ANY)
    except (*_NEVER_FAIL, local.VersionConflict):
        pass


def clear_vector_failures(cache_dir: Path) -> None:
    """Called by a build that succeeded and recorded it."""
    try:
        if _vector_failures(cache_dir):
            local.state("vector_failures", cache_dir=cache_dir).delete()
    except _NEVER_FAIL:
        pass


def vector_built_at(cache_dir: Path) -> float | None:
    """When the last successful vector build started, or ``None`` when no build
    has recorded one. Only a build that finishes writes it."""
    try:
        found = local.state("vector_manifest", cache_dir=cache_dir).get()
    except (ValueError, *_NEVER_FAIL):
        return None
    value = found.value if found is not None else None
    built = value.get(MANIFEST_BUILT_AT) if isinstance(value, dict) else None
    return float(built) if isinstance(built, (int, float)) else None


def unresolved_vector_failures(cache_dir: Path) -> list[dict[str, object]]:
    """The vector failures no later successful build has cleared, refresh
    first. A query failure also drops out after :data:`QUERY_FAILURE_WINDOW`."""
    failures = _vector_failures(cache_dir)
    now = datetime.now(timezone.utc)
    found = []
    for event in VECTOR_EVENTS:
        row = failures.get(event)
        if row is None:
            continue
        ts = _timestamp(row)
        if event == "vector_query_failed" and ts is not None:
            if now - ts > QUERY_FAILURE_WINDOW:
                continue
        found.append({**row, "event": event})
    return found


def read_recent_events(cache_dir: Path, event: str) -> list[dict[str, object]]:
    """The *event* rows of the last day, newest first; empty when they cannot be read."""
    now = datetime.now(timezone.utc)
    found: list[dict[str, object]] = []
    try:
        rows = local.ledger("hook_degradation", cache_dir=cache_dir).iter_reversed(
            block_size=4096
        )
        for row in islice(rows, _LEDGER_SCAN_ROWS):
            ts = _timestamp(row)
            if row.get("event") == event and ts is not None and now - ts <= QUERY_FAILURE_WINDOW:
                found.append(row)
    except _NEVER_FAIL:
        return found
    return found


def read_latest_degradation(cache_dir: Path) -> dict[str, object] | None:
    """The most recent ledger row that is not a vector failure (those are read
    from their own state file, where a success can clear them), or ``None``.

    Reads from the end of the ledger, no further than :data:`_LEDGER_SCAN_ROWS`,
    and never raises: a corrupt or half-written status file must not break
    ``athenaeum status``."""
    try:
        rows = local.ledger("hook_degradation", cache_dir=cache_dir).iter_reversed(
            block_size=4096
        )
        for row in islice(rows, _LEDGER_SCAN_ROWS):
            if row.get("event") not in VECTOR_EVENTS:
                return row
    except _NEVER_FAIL:
        return None
    return None


_UNRECORDED_NOTICE = (
    "[athenaeum] The vector index is current, but the build record could not be "
    "written. Run `athenaeum doctor` for details."
)


def notice_text(latest: dict[str, object]) -> str:
    """Render the AC9 one-line notice for *latest* (the dict
    :func:`read_latest_degradation` returns). Falls back to a generic line
    for an ``event`` value this module doesn't recognise -- e.g. a future
    caller that records a new event kind before this table is extended --
    rather than raising or saying nothing.
    """
    if "indexed_at" in latest:
        return _UNRECORDED_NOTICE
    event = latest.get("event")
    return _NOTICE_TEXT.get(str(event), _DEFAULT_NOTICE_TEXT)


def _is_stale(latest: dict[str, object], now: datetime) -> bool:
    """True when *latest*'s ``ts`` is older than :data:`NOTICE_MAX_AGE`.

    A missing or unparseable ``ts`` counts as fresh (fail-open, matching
    :func:`maybe_session_notice`'s own "a rare duplicate beats a notice that
    never fires" stance). :func:`record_degradation` always writes an
    ISO-8601 UTC ``ts``, so this only matters for a hand-edited or corrupt
    line.
    """
    ts = _timestamp(latest)
    return ts is not None and now - ts > NOTICE_MAX_AGE


def _timestamp(row: dict[str, object]) -> datetime | None:
    raw = row.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _sanitize_session_id(session_id: str) -> str:
    """A session id reaches this module from untrusted hook stdin JSON; never
    use it as a bare path component. Claude Code session ids are UUIDs in
    practice, so this is defensive, not load-bearing."""
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in session_id)
    return safe or "unknown"


def maybe_session_notice(cache_dir: Path, session_id: str) -> str | None:
    """At most once per *session_id* (issue athenaeum#2204 AC9): if a
    degradation is on record, return its one-line notice text the FIRST
    time this is called for that session, and ``None`` on every later call
    for the same session -- or when nothing is degraded at all.

    Markers are one empty file per session id under
    ``<cache_dir>/hook_notice_shown/``, not a single "last shown" scalar:
    two sessions running concurrently, or several turns within the same
    session, each need the notice exactly once -- a scalar would make a
    second concurrent session either never see it (if it lost the race to
    write the scalar first) or make an EARLIER session see it again (if a
    later session's write overwrote the scalar). A marker-per-session avoids
    both failure modes. Unbounded growth over long-term use is a known,
    accepted cost (cheap, ephemeral cache-dir files, not VCS) -- cleanup is
    out of this issue's scope.

    Only a degradation recorded within :data:`NOTICE_MAX_AGE` counts; an
    older one is treated as "nothing degraded" and no marker is claimed, so
    a later, fresh degradation in the same session can still surface.
    """
    session = _sanitize_session_id(session_id)
    notices = []
    latest = read_latest_degradation(cache_dir)
    if latest is not None and not _is_stale(latest, datetime.now(timezone.utc)):
        notices.append(_claim(cache_dir, session, latest))
    for row in unresolved_vector_failures(cache_dir):
        if row["event"] == "vector_refresh_failed":
            marker = f"{session}--vector_refresh_failed"
            if "indexed_at" in row:
                # One marker for every session: nothing is wrong with recall.
                since = _sanitize_session_id(str(row.get("unrecorded_since")))
                marker = f"unrecorded--{since}"
            notices.append(_claim(cache_dir, marker, row, only_if_marked=True))
    return "\n".join(n for n in notices if n) or None


def maybe_query_failure_notice(cache_dir: Path, session_id: str) -> str | None:
    """The notice for a vector query that failed in THIS process, at most once per
    session. An earlier process's failure is not this turn's: ``doctor`` and
    ``status`` report it, with its time."""
    if "vector_query_failed" not in _failed_this_process:
        return None
    _failed_this_process.discard("vector_query_failed")
    marker = f"{_sanitize_session_id(session_id)}--vector_query_failed"
    row: dict[str, object] = {"event": "vector_query_failed"}
    return _claim(cache_dir, marker, row, only_if_marked=True)


def _claim(
    cache_dir: Path, marker: str, row: dict[str, object], *, only_if_marked: bool = False
) -> str | None:
    """*row*'s notice the first time *marker* is claimed, else ``None``.

    With *only_if_marked* a notice whose marker cannot be written is not shown:
    it could not be held to once per session.
    """
    try:
        markers = local.area("hook_notice_shown", cache_dir=cache_dir)
        if markers.present(marker):
            return None
        markers.put(marker, b"", create_only=True)
    except (*_NEVER_FAIL, local.VersionConflict):
        if only_if_marked:
            return None
        # Couldn't claim the marker (lost a race against a concurrent
        # caller for the SAME session id, or a read-only cache dir) --
        # show the notice anyway. A rare duplicate is a smaller defect
        # than a notice that silently never fires.
        pass
    return notice_text(row)
