# SPDX-License-Identifier: Apache-2.0
"""Operator quiesce sentinel for scheduled reasoning-trigger runs (issue athenaeum#1898).

Scheduled ``athenaeum ingest --if-triggered`` runs (a LaunchAgent-style
``StartInterval`` poke, see :mod:`athenaeum.reasoning_triggers`) take the
corpus run lock (:mod:`athenaeum.storage.runlock`) for anywhere from 2 to 29 minutes.
Before this module existed, an operator-driven corpus write lane had no
cooperative way to hold the scheduler off — the only recipe was breaking the
LaunchAgent's schedule out-of-band (``launchctl bootout``), which is fragile
(nothing records that it happened, and re-bootstrapping it is a second manual
step an interrupted operator can forget) and leaves no trace an evaluator can
read. This module is the first-class replacement: a small JSON sentinel,
``<knowledge_root>/.athenaeum-quiesce`` — a sibling of the run lock's own
``<knowledge_root>/.athenaeum.lock`` (:data:`athenaeum.storage.runlock.LOCKFILE_NAME`)
— that a lane writes before it starts, and that ``ingest --if-triggered``
checks before it ever reaches the lock.

**This module owns ALL of the sentinel's I/O** — reading it, writing it,
releasing it, and treating an elapsed ``expires_at`` as absent. That split is
deliberate, not incidental: :mod:`athenaeum.reasoning_triggers` states,
repeatedly and emphatically in its own module docstring, that it is "pure and
side-effect-free" and "contains no I/O at all" — every fact it evaluates is
gathered by its caller and handed in. A quiesce sentinel is exactly such a
fact: :func:`athenaeum._cmd_index._evaluate_ingest_trigger` calls
:func:`read_quiesce_state` here, then passes the result into
:func:`athenaeum.reasoning_triggers.evaluate_triggers`'s ``quiesce=``
keyword — see that function's docstring for where the check sits in its
evaluation order (immediately after ``on_demand``, before every
threshold-driven trigger).

**Sentinel shape** — one JSON object, written atomically
(:func:`athenaeum.storage.filestore.atomic_write_text`, matching every other
cache/knowledge-root sidecar in this codebase)::

    {
      "holder": "tristan@laptop",
      "reason": "backfilling person pages, hold the scheduler off",
      "created_at": "2026-09-25T14:00:00Z",
      "expires_at": "2026-09-25T16:00:00Z"
    }

**Expiry is read-time, not write-time.** :func:`read_quiesce_state` compares
``expires_at`` against "now" on every call and treats a past ``expires_at``
identically to a missing file: ``None``, "nothing is quiesced". Deliberately
a PURE read, mirroring this codebase's other tolerant stamp readers
(:func:`athenaeum.librarian._load_timestamp_stamp`,
:func:`athenaeum.librarian._load_full_compile_stamp`) — none of which mutate
anything on a read, even a malformed or stale one. An expired sentinel is
therefore left on disk (inert — the next read still ignores it) until either
:func:`release_quiesce` removes it explicitly or a fresh :func:`write_quiesce`
overwrites it; nothing here silently unlinks a file out from under a caller
that only asked to READ, which matters because :func:`read_quiesce_state` is
also reached by ``athenaeum ingest --evaluate-only``
(:func:`athenaeum._cmd_index._cmd_ingest_evaluate_only`), a mode documented
as never mutating anything.

Layering: L2 primitive, the same tier as :mod:`athenaeum.intake` (another L2
module whose whole job is filesystem I/O over the knowledge root). Imports
:mod:`athenaeum.storage.filestore` (L0), :mod:`athenaeum.storage.filestore` (L1, for
:func:`athenaeum.clock.now_iso` — the single shared UTC-ISO timestamp
renderer) and :mod:`athenaeum.config` (L2, a peer, for
:func:`athenaeum.config.resolve_quiesce_max_hours`) — every import is at or
below this module's own declared layer.

**Invariant: the CLI is the sentinel's only writer/releaser** (issue
athenaeum#1965). :mod:`athenaeum._cmd_quiesce` is the ONLY module anywhere
in this codebase that calls :func:`write_quiesce` or :func:`release_quiesce`
— every other reader (:mod:`athenaeum._cmd_index`'s trigger evaluation,
``session-end``'s quiesce guard) goes through :func:`read_quiesce_state`
only. That is what makes the holder-aware checks in :func:`write_quiesce`
and :func:`release_quiesce` an actual guarantee rather than a check one
caller happens to make: the CLI derives the caller's holder once
(``_default_holder()``, or an explicit ``--holder``) and is the single
choke point through which that holder reaches these two functions. A second
write/release path anywhere else in ``src/`` would bypass that choke point
and could reintroduce the exact holder-blind clobber this issue closes, even
though each INDIVIDUAL call might look correct in isolation — see
``tests/test_quiesce_single_writer.py`` for the source-scanning guard test
that pins this invariant mechanically.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.config import resolve_quiesce_max_hours
from athenaeum.storage import local

logger = logging.getLogger(__name__)

#: Sentinel basename, created directly under ``knowledge_root`` — a sibling
#: of :data:`athenaeum.storage.runlock.LOCKFILE_NAME` (``.athenaeum.lock``). Not
#: imported from :mod:`athenaeum.storage.runlock` itself: the two files are related
#: only by convention (both live at the knowledge root, both name a
#: single-machine control signal), not by any shared code, and
#: :mod:`athenaeum.storage.runlock` is UNDECLARED in the layer table
#: (``tests/fixtures/layer_declarations.py``) — this module has no need to
#: create a dependency on it just to borrow one string constant.
QUIESCE_FILENAME = ".athenaeum-quiesce"

#: ISO-8601 UTC, second precision — the exact shape :func:`athenaeum.clock.now_iso`
#: renders and the one this module's own reader parses back.
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class QuiesceDurationExceeded(ValueError):
    """Raised by :func:`write_quiesce` when the requested duration exceeds
    the configured maximum (``librarian.quiesce.max_hours``, issue
    athenaeum#1898) — the cap that keeps a crashed or forgotten lane from
    pausing the scheduler indefinitely."""


class QuiesceHeldByAnother(ValueError):
    """Raised by :func:`write_quiesce` (issue athenaeum#1965) when an
    *active* sentinel on disk names a different ``holder`` and the caller
    did not pass ``force=True``. Mirrors :exc:`QuiesceDurationExceeded`:
    both are :exc:`ValueError` subclasses, so a caller that only wants "was
    this rejected" can catch the parent class, while a caller that wants to
    distinguish "too long" from "someone else holds it" can catch the
    specific child. The message names the current holder, its reason and
    its expiry so a caller/log line never has to re-read the sentinel to
    explain the refusal.

    Only an ACTIVE sentinel is contested — a caller may always overwrite an
    expired or malformed sentinel (no holder is knowable for the latter)
    without ``force``; see :func:`write_quiesce`'s docstring.
    """


@dataclass(frozen=True)
class QuiesceState:
    """One active operator quiesce sentinel, as read from disk (issue athenaeum#1898).

    ``created_at``/``expires_at`` are timezone-aware UTC :class:`datetime`
    instances (parsed from the sentinel's ISO-8601 strings) — never naive,
    so every comparison against "now" is unambiguous.
    """

    holder: str
    reason: str
    created_at: datetime
    expires_at: datetime


def quiesce_path(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> Path:
    """Resolve the sentinel path for ``knowledge_root`` (issue athenaeum#1898)."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    return knowledge_dir / QUIESCE_FILENAME


def _marker(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> local.Text:
    """The sentinel file, through the ``quiesce_marker`` kind (athenaeum#3257)."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    return local.text("quiesce_marker", root=knowledge_dir)


def read_quiesce_state(
    store: storage.StoreArg | None = None,
    *,
    now: datetime | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> QuiesceState | None:
    """Read the quiesce sentinel, or ``None`` when nothing is quiesced (issue athenaeum#1898).

    Tolerant, side-effect-free read: a missing file, an unreadable/malformed
    JSON body, a missing/non-string field, an unparsable timestamp, or an
    ``expires_at`` at or before ``now`` (defaults to the real current UTC
    instant; a caller may pin it for a deterministic test) all collapse to
    the same ``None`` — "nothing is quiesced right now". See this module's
    own docstring ("Expiry is read-time, not write-time") for why an expired
    sentinel is left on disk rather than unlinked here.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    try:
        text = _marker(knowledge_dir).read()
        data = None if text is None else json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    holder = data.get("holder")
    reason = data.get("reason")
    created_raw = data.get("created_at")
    expires_raw = data.get("expires_at")
    if not (
        isinstance(holder, str)
        and holder
        and isinstance(reason, str)
        and reason
        and isinstance(created_raw, str)
        and isinstance(expires_raw, str)
    ):
        return None

    try:
        created_at = _parse_timestamp(created_raw)
        expires_at = _parse_timestamp(expires_raw)
    except ValueError:
        return None

    effective_now = now if now is not None else datetime.now(timezone.utc)
    if expires_at <= effective_now:
        return None
    return QuiesceState(
        holder=holder, reason=reason, created_at=created_at, expires_at=expires_at
    )


def write_quiesce(
    store: storage.StoreArg | None = None,
    *,
    holder: str,
    reason: str,
    for_duration: timedelta,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
    force: bool = False,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> QuiesceState:
    """Write a new quiesce sentinel, capped at the configured maximum (issue athenaeum#1898).

    OVERWRITES any existing sentinel (atomically —
    :func:`athenaeum.storage.filestore.atomic_write_text`) **unless** an ACTIVE
    sentinel on disk names a different ``holder`` (issue athenaeum#1965): a
    holder may always extend its OWN quiesce, but a second party's
    write would otherwise silently clobber the first party's barrier — the
    exact defect this issue closes. Pass ``force=True`` to overwrite a
    foreign sentinel anyway. Two carve-outs need no holder check and no
    ``force``, because no live holder is being clobbered:

    - An EXPIRED sentinel is inert (:func:`read_quiesce_state` already
      treats it identically to "nothing is quiesced"), so it is always
      overwritable.
    - An unparseable/malformed sentinel names no knowable holder, so it is
      always overwritable.

    ``for_duration`` must be a positive :class:`~datetime.timedelta` at or
    under :func:`athenaeum.config.resolve_quiesce_max_hours`'s resolved
    ceiling (default 6h); either violation raises rather than silently
    clamping — :exc:`ValueError` for a non-positive duration,
    :exc:`QuiesceDurationExceeded` (a :exc:`ValueError` subclass) for one
    over the cap, :exc:`QuiesceHeldByAnother` (also a :exc:`ValueError`
    subclass) for an unforced foreign overwrite — so a caller that only
    wants "was this rejected" can catch the parent class while a caller
    that wants to distinguish the three can catch the specific child.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if for_duration <= timedelta(0):
        raise ValueError(f"--for must be a positive duration, got {for_duration}")

    effective_now = now if now is not None else datetime.now(timezone.utc)

    existing = read_quiesce_state(knowledge_dir, now=effective_now)
    if existing is not None and existing.holder != holder and not force:
        raise QuiesceHeldByAnother(
            f"quiesce sentinel is held by {existing.holder!r} (reason: "
            f"{existing.reason!r}, expires {now_iso(existing.expires_at)}); "
            f"refusing to overwrite from holder {holder!r} without force "
            "(issue athenaeum#1965)"
        )

    max_hours = resolve_quiesce_max_hours(config)
    max_duration = timedelta(hours=max_hours)
    if for_duration > max_duration:
        raise QuiesceDurationExceeded(
            f"requested duration {for_duration} exceeds the configured maximum "
            f"of {max_hours}h (librarian.quiesce.max_hours) — a crashed or "
            "forgotten lane must not be able to pause the scheduler "
            "indefinitely (issue athenaeum#1898). Release the sentinel and "
            "re-request in shorter increments, or raise the configured "
            "maximum if this ceiling is genuinely too low for your workflow."
        )

    expires_at = effective_now + for_duration
    state = QuiesceState(
        holder=holder, reason=reason, created_at=effective_now, expires_at=expires_at
    )
    payload: dict[str, Any] = {
        "holder": state.holder,
        "reason": state.reason,
        "created_at": now_iso(state.created_at),
        "expires_at": now_iso(state.expires_at),
    }
    _marker(knowledge_dir).write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return state


def release_quiesce(
    store: storage.StoreArg | None = None,
    *,
    holder: str,
    force: bool = False,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> bool:
    """Remove the quiesce sentinel, if present (issue athenaeum#1898; holder
    check added issue athenaeum#1965).

    Idempotent: releasing an already-absent (never written, already
    released, or manually deleted) sentinel is not an error — returns
    ``False`` rather than raising, so ``athenaeum quiesce --release`` can be
    run defensively without first checking ``--status``. Returns ``True``
    only when a file actually existed and was removed.

    ``holder`` is REQUIRED and keyword-only (no default) so this function
    cannot be called in a way that silently skips the check it exists to
    add — a defaulted ``holder=None`` would reproduce the exact bug this
    issue closes. An ACTIVE sentinel (:func:`read_quiesce_state` would
    return it) whose on-disk ``holder`` differs from the ``holder`` argument
    is refused: nothing is removed, a warning naming the on-disk holder is
    logged, and this returns ``False`` — the SAME ``False`` an absent
    sentinel returns; see ``athenaeum._cmd_quiesce``'s ``--release`` handler
    for how the CLI tells the two apart (it checks whether a file is still
    on disk afterward). Pass ``force=True`` to remove a foreign ACTIVE
    sentinel anyway (this still returns ``True``, and logs that a foreign
    sentinel was force-released).

    Two carve-outs need no holder check and no ``force``, mirroring
    :func:`write_quiesce`'s identical carve-outs, because no live holder is
    being overridden:

    - An EXPIRED sentinel is inert (:func:`read_quiesce_state` already
      treats it identically to "nothing is quiesced"), so anyone may clean
      it up.
    - An unparseable/malformed sentinel names no knowable holder, so anyone
      may clean it up.

    Deliberately unconditional on expiry for an owned-or-expired release —
    this removes the file whether or not it was still active, unlike
    :func:`read_quiesce_state`'s "expired == absent" treatment, because an
    explicit ``--release`` is an operator asking to clean up the file
    itself, not merely to stop it from being honored.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    path = quiesce_path(knowledge_dir)
    marker = _marker(knowledge_dir)
    on_disk_holder: str | None = None
    try:
        text = marker.read()
    except OSError:
        # A directory (or an unreadable entry) is not a sentinel file.
        return False
    if text is None:
        return False
    try:
        raw = json.loads(text)
    except ValueError:
        raw = None
    if isinstance(raw, dict):
        candidate = raw.get("holder")
        if isinstance(candidate, str):
            on_disk_holder = candidate

    # Only an ACTIVE sentinel with a DIFFERENT holder is contested. An
    # expired or malformed sentinel is inert/unattributable, so it falls
    # through to the unconditional unlink below regardless of `force`.
    is_contested = (
        on_disk_holder is not None
        and on_disk_holder != holder
        and read_quiesce_state(knowledge_dir) is not None
    )
    if is_contested and not force:
        logger.warning(
            "refusing to release quiesce sentinel %s: held by %r, caller is "
            "%r (pass --force / force=True to override, issue athenaeum#1965)",
            path,
            on_disk_holder,
            holder,
        )
        return False
    if is_contested and force:
        logger.warning(
            "force-releasing quiesce sentinel %s held by %r (caller: %r, "
            "issue athenaeum#1965)",
            path,
            on_disk_holder,
            holder,
        )

    try:
        return marker.delete()
    except OSError as exc:
        logger.warning("failed to remove quiesce sentinel %s: %s", path, exc)
        return False


def _parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp in :data:`_TIMESTAMP_FORMAT` shape.

    Mirrors :func:`athenaeum.librarian._load_timestamp_stamp`'s parse exactly
    (same format string, same ``ValueError`` propagation for the caller to
    catch) — the sentinel's timestamps are written by
    :func:`athenaeum.clock.now_iso`, the identical renderer that stamp uses.
    """
    return datetime.strptime(value, _TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
