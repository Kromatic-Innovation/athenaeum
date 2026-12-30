# SPDX-License-Identifier: Apache-2.0
"""Pending-batch handle store and raw-file lease (issue athenaeum#1143).

Foundation for the async submit/collect split (parent epic athenaeum#1138).
Under any design where a run SUBMITS an Anthropic batch and exits, leaving
collection to a later run, the raw files that batch was built from are still
sitting in ``raw/``: :func:`athenaeum.intake.discover_raw_files` has no
in-flight or claim concept, and raw files are only unlinked on finalize
success. So run N submits 300 files and exits; run N+1 rediscovers the same
300 and **resubmits them at full price**. That failure is silent — it looks
exactly like normal progress while double-billing.

This module is the sidecar that closes it. For each submitted-but-uncollected
batch it records a HANDLE — the batch id, the knob (``classify`` | ``write``),
when it was submitted, its phase, and the ``custom_id -> raw ref`` mapping with
each ref's absolute path and a content hash taken at claim time — and, over
those refs, a **lease**. The entity-phase claim loop
(:func:`athenaeum.librarian._run_entity_tier_phase`) honours the lease when it
assembles a new cohort, so a leased file is not re-claimed while its batch is
still in flight. An expired lease is released on the next claim pass and its
refs become claimable again, so a lost or abandoned batch cannot strand its
intake forever.

**Store location: the cache dir, not ``wiki_root``.** The handle is
machine-local, in-flight, and mutable. Committing it into the wiki's git
snapshot every run would produce churn and make a collect resumed elsewhere
look like a legitimate corpus change. :mod:`athenaeum.detection_state` and
:mod:`athenaeum.zero_yield` both chose the cache dir for this reason, and this
module follows ``detection_state``'s shape precedent exactly: a single JSON
document at ``<cache_dir>/pending_batches.json``, written through
:func:`athenaeum.storage.filestore.atomic_write_text`, read fail-open.

**Fail-open is load-bearing, not politeness.** A missing, empty, or unparseable
store loads as ``{}`` and logs at WARNING, never raises — a marker store must
never break the run it guards. The cost of a lost store is one cohort
re-claimed early (at worst a duplicate submit, which is what the operator would
have got with no lease at all); the cost of a raising one would be a wedged
nightly run.

**Filtering happens in the claim loop, never inside ``discover_raw_files``.**
That function is pure filesystem discovery with a carefully documented contract
across four issues' worth of semantics; pushing run-state awareness into it
would couple L1 discovery to L3 batch state and break every caller that expects
it to enumerate what is on disk. Its signature and behaviour are untouched by
this module — it still returns leased files, and the claim loop drops them.

**Not behind the :mod:`athenaeum.storage` seam.** That module is the
entity-class -> storage-surface adapter (``resolve_adapter_for_class``,
``corpus_policy_for_class``). A pending batch handle is run state with no
entity class; routing it there would be a category error.

**Layering:** L3 service. Module scope imports the settings modules and
:mod:`athenaeum.storage.filestore` (both L2) and nothing else from the package.
Consumed by the L4 :mod:`athenaeum.librarian` claim pass and clean-exit sweep —
never imports ``librarian`` back.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import config_core, run_settings
from athenaeum.clock import LONGEST_WAIT
from athenaeum.storage import ANY, BackendError, local, read_file

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Sidecar filename under the cache dir.
_STORE_NAME = "pending_batches.json"

#: On-disk document version. Bumped only for a shape change that an older
#: reader could misread; an unknown version loads as empty (fail-open).
STORE_VERSION = 1

#: The two batch knobs a handle can belong to, mirroring
#: :func:`athenaeum.batch_transport.execute_batch`'s own ``knob`` argument.
KNOBS = ("classify", "write")

#: Phase a handle is in. ``submitted`` is the only phase this foundation
#: issue writes; the collect side (a later child of athenaeum#1138) advances it.
DEFAULT_PHASE = "submitted"

#: Phase of a handle whose results were already read, so their tokens are booked
#: and the spend reservation is settled (athenaeum#4159). A later collect reads
#: the results again without booking them a second time.
COLLECTED_PHASE = "collected"

_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

#: athenaeum#4189: the wait after a batch's second consecutive failed attempt;
#: it doubles with each further one, up to the cap.
BACKOFF_BASE_SECONDS = 3600.0
BACKOFF_CAP_SECONDS = LONGEST_WAIT.total_seconds()


def backoff_seconds(failed_attempts: int) -> float:
    """Seconds to wait after *failed_attempts* failures in a row (athenaeum#4189).

    The first failure is retried by the next run.
    """
    if failed_attempts < 2:
        return 0.0
    doublings = min(failed_attempts - 2, 30)
    return min(BACKOFF_BASE_SECONDS * 2**doublings, BACKOFF_CAP_SECONDS)


def _as_count(value: Any) -> int:
    """*value* as a non-negative count; anything else reads as ``0``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(ts: datetime) -> datetime:
    """Coerce *ts* to an aware UTC datetime.

    Every ``now=`` argument this module accepts crosses here first. A NAIVE
    datetime is read as UTC rather than left to :meth:`datetime.astimezone`,
    which would silently reinterpret it as LOCAL time — a lease written on a
    UTC+13 machine would then be hours off, and a naive/aware comparison in
    :meth:`PendingBatch.lease_active` would raise outright. The collect phase
    this module is the foundation for will pass its own timestamps in; this is
    where that stops being a footgun.
    """
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _fmt(ts: datetime) -> str:
    return _as_utc(ts).strftime(_TS_FMT)


def _parse(ts: str) -> datetime | None:
    """Parse a stored ISO-8601 stamp, or ``None`` if it is unusable.

    Fail-open: an unparseable ``leased_until`` is treated as no lease at all
    (the refs become claimable) rather than as an infinite one, because a
    corrupt stamp must never strand intake permanently.
    """
    try:
        parsed = datetime.strptime(ts, _TS_FMT)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class RefRecord:
    """One ``custom_id``'s raw file, as claimed at submit time (AC3).

    ``ref`` is the :attr:`athenaeum.models.RawFile.ref` short reference
    (``<source>/<filename>``) — the same string the claim loop filters on.
    ``path`` is the raw file's ABSOLUTE path, kept so a collect resumed later
    can find the file without re-deriving it from ``raw_root``. ``content_hash``
    is taken **at claim time**, so a collect can tell a file that was rewritten
    under it apart from the one it actually submitted.
    """

    ref: str
    path: str
    content_hash: str
    #: Issue athenaeum#1145: the serving model id this request was submitted
    #: with, read from its ``params["model"]`` at claim time. A later run's
    #: collect books the batch's token usage against THIS model, preserving the
    #: athenaeum#247 per-model attribution ``execute_batch`` performs within a run via
    #: ``model_by_cid`` — which is otherwise unrecoverable once the submitting
    #: run has exited. ``None`` on a handle recorded before athenaeum#1145.
    model: str | None = None


@dataclass(frozen=True)
class PendingBatch:
    """A submitted-but-uncollected batch, and the lease over its raw files."""

    batch_id: str
    knob: str
    submitted_at: str
    phase: str = DEFAULT_PHASE
    #: ISO-8601 ``Z`` stamp, or ``None`` when leasing is disabled
    #: (``resolve_batch_lease_seconds`` returned ``None``) or the lease has
    #: been explicitly released.
    leased_until: str | None = None
    #: ``custom_id -> RefRecord``.
    refs: dict[str, RefRecord] = field(default_factory=dict)
    #: Issue athenaeum#1145: an OPAQUE, JSON-serializable document carrying whatever
    #: the collecting run needs to apply this batch's results through the
    #: normal finalize path. This module round-trips it and never interprets
    #: it: the schema belongs to :mod:`athenaeum.batch`, which is the only
    #: module that knows what a tier-3 merge needs in order to be applied.
    #: Putting it here rather than inventing a second sidecar keeps ONE
    #: atomically-written document per batch, so a handle and the work it
    #: describes can never disagree. ``None`` on a handle recorded before
    #: athenaeum#1145, and on any handle whose knob needs no extra context.
    work: dict[str, Any] | None = None
    #: athenaeum#4188: how many runs have left this batch in flight, and
    #: whether one of them got there through a failed or timed-out poll.
    runs_in_flight: int = 0
    poll_failed: bool = False
    #: athenaeum#4189: consecutive failed attempts to collect, why the last one
    #: failed, and when the next may be made.
    failed_attempts: int = 0
    #: athenaeum#4189: how many of those failures were about this batch itself,
    #: and when the first of them happened. Only these count toward retirement.
    batch_failures: int = 0
    first_failed_at: str | None = None
    last_failure: str = ""
    next_attempt_at: str | None = None

    def backing_off(self, now: datetime | None = None) -> bool:
        """Whether the next attempt on this handle is not due yet."""
        until = _parse(self.next_attempt_at) if self.next_attempt_at else None
        if until is None:
            return False
        # No wait is longer than the cap, so a longer one means the clock moved
        # backwards: due now.
        wait = (until - _as_utc(now or _now())).total_seconds()
        return 0 < wait <= BACKOFF_CAP_SECONDS

    def failing_for_days(self, now: datetime | None = None) -> float:
        """Days since the first failure about this batch itself, or ``0``."""
        since = _parse(self.first_failed_at) if self.first_failed_at else None
        if since is None:
            return 0.0
        return (_as_utc(now or _now()) - since).total_seconds() / 86400.0

    def lease_active(self, now: datetime | None = None) -> bool:
        """Whether this handle's lease is still holding its refs."""
        if not self.leased_until:
            return False
        until = _parse(self.leased_until)
        if until is None:
            return False
        # Strictly ``>``: a lease held exactly to ``leased_until`` has expired
        # AT that instant, not one tick after. Pinned by a boundary test —
        # the tie-break must not flip silently.
        return until > _as_utc(now or _now())


def resolve_cache_dir() -> Path:
    """The cache dir the pending-batch store lives under.

    Mirrors :mod:`athenaeum.detection_state`'s resolution exactly
    (``ATHENAEUM_CACHE_DIR`` env, else ``~/.cache/athenaeum``) so the WRITE side
    (submit, via :func:`record_handle`) and the READ side (the next run's claim
    pass, via :func:`leased_refs`) always agree on the same file across runs.
    """
    return config_core.resolve_cache_dir()


def store_path(cache_dir: Path) -> Path:
    """Absolute path of the sidecar under *cache_dir*."""
    return Path(cache_dir) / _STORE_NAME


def content_hash(path: Path) -> str:
    """Stable short hash of a raw file's bytes, or ``""`` when unreadable.

    Mirrors :func:`athenaeum.run_bookkeeping.stuck_content_hash`'s fail-open
    contract: any read error hashes to the empty string, which simply means a
    later collect cannot prove the file is unchanged — never a raised error at
    claim time.
    """
    try:
        payload = read_file(path)
    except (OSError, BackendError, local.LocalRefusal):
        return ""
    if payload is None:
        return ""
    return hashlib.sha256(payload).hexdigest()[:16]


def _ref_from_json(raw: Any) -> RefRecord | None:
    if not isinstance(raw, dict):
        return None
    ref = raw.get("ref")
    if not isinstance(ref, str) or not ref:
        return None
    path = raw.get("path")
    chash = raw.get("content_hash")
    model = raw.get("model")
    return RefRecord(
        ref=ref,
        path=path if isinstance(path, str) else "",
        content_hash=chash if isinstance(chash, str) else "",
        model=model if isinstance(model, str) else None,
    )


def _handle_from_json(batch_id: str, raw: Any) -> PendingBatch | None:
    if not isinstance(raw, dict):
        return None
    knob = raw.get("knob")
    refs: dict[str, RefRecord] = {}
    raw_refs = raw.get("refs")
    if isinstance(raw_refs, dict):
        for custom_id, entry in raw_refs.items():
            record = _ref_from_json(entry)
            if isinstance(custom_id, str) and record is not None:
                refs[custom_id] = record
    leased_until = raw.get("leased_until")
    submitted_at = raw.get("submitted_at")
    phase = raw.get("phase")
    work = raw.get("work")
    return PendingBatch(
        batch_id=batch_id,
        knob=knob if isinstance(knob, str) else "",
        submitted_at=submitted_at if isinstance(submitted_at, str) else "",
        phase=phase if isinstance(phase, str) else DEFAULT_PHASE,
        leased_until=leased_until if isinstance(leased_until, str) else None,
        refs=refs,
        # Fail-open on shape, like every other field here: a ``work`` document
        # that is not an object reads as absent, which degrades the collect to
        # "retire and re-claim" rather than raising.
        work=work if isinstance(work, dict) else None,
        runs_in_flight=_as_count(raw.get("runs_in_flight")),
        poll_failed=raw.get("poll_failed") is True,
        failed_attempts=_as_count(raw.get("failed_attempts")),
        last_failure=str(raw.get("last_failure") or ""),
        next_attempt_at=raw.get("next_attempt_at")
        if isinstance(raw.get("next_attempt_at"), str)
        else None,
        batch_failures=_as_count(raw.get("batch_failures")),
        first_failed_at=raw.get("first_failed_at")
        if isinstance(raw.get("first_failed_at"), str)
        else None,
    )


def _handle_to_json(handle: PendingBatch) -> dict[str, Any]:
    out: dict[str, Any] = {
        "knob": handle.knob,
        "submitted_at": handle.submitted_at,
        "phase": handle.phase,
        "leased_until": handle.leased_until,
        "refs": {
            custom_id: {
                "ref": record.ref,
                "path": record.path,
                "content_hash": record.content_hash,
                "model": record.model,
            }
            for custom_id, record in sorted(handle.refs.items())
        },
    }
    if handle.work is not None:
        out["work"] = handle.work
    if handle.runs_in_flight:
        out["runs_in_flight"] = handle.runs_in_flight
    if handle.poll_failed:
        out["poll_failed"] = True
    if handle.failed_attempts:
        out["failed_attempts"] = handle.failed_attempts
        out["last_failure"] = handle.last_failure
    if handle.batch_failures:
        out["batch_failures"] = handle.batch_failures
        out["first_failed_at"] = handle.first_failed_at
    if handle.next_attempt_at:
        out["next_attempt_at"] = handle.next_attempt_at
    return out


def load(cache_dir: Path) -> dict[str, PendingBatch]:
    """Return ``batch_id -> PendingBatch`` for every recorded handle, or ``{}``.

    Fail-open (AC2): a missing, empty, unparseable, wrong-shaped, or
    unknown-version store reads as no handles and logs at WARNING rather than
    raising. The worst consequence is a cohort claimed earlier than its lease
    intended; a raising store would wedge the run this sidecar exists to
    protect.
    """
    try:
        stored = local.state("pending_batches", cache_dir=cache_dir).get()
        if stored is None:
            return {}
        raw = stored.value
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning(
            "pending-batch store unreadable (%s: %s) — treating as empty; "
            "leased raw files may be re-claimed early",
            type(exc).__name__,
            exc,
        )
        return {}
    if not isinstance(raw, dict):
        log.warning("pending-batch store is not an object — treating as empty")
        return {}
    version = raw.get("version")
    if version != STORE_VERSION:
        log.warning(
            "pending-batch store version %r is not %d — treating as empty",
            version,
            STORE_VERSION,
        )
        return {}
    handles_raw = raw.get("handles")
    if not isinstance(handles_raw, dict):
        return {}
    out: dict[str, PendingBatch] = {}
    for batch_id, entry in handles_raw.items():
        if not isinstance(batch_id, str) or not batch_id:
            continue
        handle = _handle_from_json(batch_id, entry)
        if handle is not None:
            out[batch_id] = handle
    return out


def _save(cache_dir: Path, handles: Mapping[str, PendingBatch]) -> bool:
    """Persist *handles*, or remove the store when it is empty.

    Best-effort, matching :mod:`athenaeum.detection_state`: a write failure
    warns and returns rather than breaking the run. An empty store is REMOVED
    so a fully-collected machine leaves no stale residue behind (AC7).
    """
    store = local.state("pending_batches", cache_dir=cache_dir)
    if not handles:
        try:
            store.delete()
        except (OSError, local.LocalRefusal) as exc:
            log.warning(
                "pending-batch store removal failed (%s: %s)", type(exc).__name__, exc
            )
            return False
        return True
    payload = {
        "version": STORE_VERSION,
        "handles": {
            batch_id: _handle_to_json(handle)
            for batch_id, handle in sorted(handles.items())
        },
    }
    try:
        store.put(payload, expect=ANY, indent=2, trailing_newline=True)
    except (OSError, local.LocalRefusal) as exc:  # never break a run over a marker write
        log.warning(
            "pending-batch store write failed (%s: %s) — an in-flight batch's "
            "raw files are unleased and may be re-submitted next run",
            type(exc).__name__,
            exc,
        )
        return False
    return True


def record_handle(
    cache_dir: Path,
    *,
    batch_id: str,
    knob: str,
    refs: Mapping[str, Any],
    config: dict[str, Any] | None = None,
    phase: str = DEFAULT_PHASE,
    work: dict[str, Any] | None = None,
    supersedes: str = "",
    now: datetime | None = None,
) -> PendingBatch | None:
    """Record a submitted batch and take a lease over its raw files.

    *refs* maps each request's ``custom_id`` to the
    :class:`~athenaeum.models.RawFile` it was built from — anything exposing
    ``.ref`` and ``.path`` is accepted, matching the duck-typed ``raw: Any``
    convention the librarian's own ledgers use. A :class:`RefRecord` is
    accepted verbatim, so a caller that already hashed its files does not
    re-read them.

    The lease length comes from
    :func:`athenaeum.run_settings.resolve_batch_lease_seconds`; a resolved ``None``
    (the operator set the knob ``<= 0``) records the handle with NO lease —
    the explicit opt-out, not a silent default. Returns the stored handle, or
    ``None`` when *batch_id* is empty (nothing to key on).

    *work* (issue athenaeum#1145) is an opaque JSON document stored verbatim on the
    handle — see :attr:`PendingBatch.work`. This module neither reads nor
    validates it.

    *supersedes* (athenaeum#4188) names an earlier batch whose handle is
    narrowed by this one's refs in the same write, so no file is ever held by
    two handles.

    Idempotent: re-recording the same *batch_id* replaces its handle and
    re-takes the lease from *now*.
    """
    if not batch_id:
        return None
    stamp = _as_utc(now or _now())
    lease_seconds = resolve_lease_seconds(config)
    leased_until = (
        _fmt(stamp + timedelta(seconds=lease_seconds))
        if lease_seconds is not None
        else None
    )
    records: dict[str, RefRecord] = {}
    for custom_id, raw in refs.items():
        if not isinstance(custom_id, str) or not custom_id:
            continue
        if isinstance(raw, RefRecord):
            records[custom_id] = raw
            continue
        ref = getattr(raw, "ref", None)
        path = getattr(raw, "path", None)
        if not isinstance(ref, str) or not ref or not path:
            # A falsy ``path`` (not just ``None``) is rejected: ``Path("")``
            # resolves to the process CWD, which would record a lease against
            # a file that has nothing to do with this batch.
            continue
        absolute = local.probe(path).resolved
        records[custom_id] = RefRecord(
            ref=ref, path=str(absolute), content_hash=content_hash(absolute)
        )
    handle = PendingBatch(
        batch_id=batch_id,
        knob=knob,
        submitted_at=_fmt(stamp),
        phase=phase,
        leased_until=leased_until,
        refs=records,
        work=work,
    )
    handles = load(cache_dir)
    handles[batch_id] = handle
    if supersedes != batch_id:
        _narrow(handles, supersedes, {r.ref for r in records.values()})
    return handle if _save(cache_dir, handles) else None


def retire_handle(cache_dir: Path, batch_id: str) -> None:
    """Drop *batch_id*'s handle entirely — it was collected. No-op if absent.

    This is the collect-side terminal: the batch's results have landed, so
    neither the handle nor its lease has anything left to protect. To free the
    refs while KEEPING the handle (an abandoned-but-not-yet-reconciled batch),
    let the lease expire — :func:`release_expired_leases` clears it
    automatically on the next claim pass.
    """
    if not batch_id:
        return
    handles = load(cache_dir)
    if batch_id in handles:
        del handles[batch_id]
        _save(cache_dir, handles)


def mark_collected(
    cache_dir: Path,
    batch_id: str,
    *,
    renew_lease: bool = False,
    config: dict[str, Any] | None = None,
) -> bool:
    """Record that *batch_id*'s results are booked and settled.

    *renew_lease* re-takes the lease in the same write. Returns whether there
    is such a handle.
    """
    handles = load(cache_dir)
    handle = handles.get(batch_id)
    if handle is None:
        return False
    # The results were read, so no failure is outstanding (athenaeum#4189).
    updated = _recovered(replace(handle, phase=COLLECTED_PHASE))
    if renew_lease:
        seconds = resolve_lease_seconds(config)
        updated = replace(
            updated,
            leased_until=None
            if seconds is None
            else _fmt(_now() + timedelta(seconds=seconds)),
        )
    if updated != handle:
        handles[batch_id] = updated
        _save(cache_dir, handles)
    return True


def _recovered(handle: PendingBatch) -> PendingBatch:
    """*handle* with its failure state cleared."""
    return replace(
        handle,
        poll_failed=False,
        failed_attempts=0,
        last_failure="",
        next_attempt_at=None,
        batch_failures=0,
        first_failed_at=None,
    )


def _narrow(
    handles: dict[str, PendingBatch], batch_id: str, refs: set[str]
) -> bool:
    """Drop *refs* from one handle in *handles*. ``True`` when it changed."""
    handle = handles.get(batch_id) if batch_id and refs else None
    if handle is None:
        return False
    kept = {cid: rec for cid, rec in handle.refs.items() if rec.ref not in refs}
    if len(kept) == len(handle.refs):
        return False
    if not kept:
        del handles[batch_id]
    else:
        work = handle.work
        if work is not None and isinstance(work.get("files"), dict):
            files = {k: v for k, v in work["files"].items() if k not in refs}
            work = {**work, "files": files}
        handles[batch_id] = replace(handle, refs=kept, work=work)
    return True


def drop_refs(cache_dir: Path, batch_id: str, refs: set[str]) -> None:
    """Narrow *batch_id*'s handle to the refs not in *refs* (athenaeum#4159).

    Everything else on the handle is preserved, including ``submitted_at`` (the
    retention check reads it). A handle with no ref left is removed.
    """
    if not batch_id or not refs:
        return
    handles = load(cache_dir)
    if _narrow(handles, batch_id, refs):
        _save(cache_dir, handles)


class Narrower:
    """:func:`drop_refs` for a pass over many files (athenaeum#4159).

    The store is read once, at construction, and written once per
    :meth:`drop` that changes it, so a pass costs one read rather than several
    per file. Construct it after the pass's handles are recorded, and record no
    handle while it is in use: its next write would replace that record.
    """

    def __init__(self, cache_dir: Path, batch_ids: tuple[str, ...]) -> None:
        self._cache_dir = cache_dir
        self._batch_ids = tuple(b for b in batch_ids if b)
        self._handles = load(cache_dir) if self._batch_ids else {}

    def drop(self, ref: str) -> None:
        """Drop *ref* from every handle of this pass, with at most one write."""
        changed = [_narrow(self._handles, b, {ref}) for b in self._batch_ids]
        if any(changed):
            _save(self._cache_dir, self._handles)


def leased_refs(cache_dir: Path, *, now: datetime | None = None) -> set[str]:
    """Every :attr:`~athenaeum.models.RawFile.ref` held by a LIVE lease (AC5).

    An expired lease contributes nothing, so this is safe to call from a
    ``--dry-run`` claim pass that must not write: the answer is identical to
    the one a writing run would compute, it just leaves the expired entries on
    disk for :func:`release_expired_leases` to clear.
    """
    at = _as_utc(now or _now())
    refs: set[str] = set()
    for handle in load(cache_dir).values():
        if handle.lease_active(at):
            refs.update(record.ref for record in handle.refs.values())
    return refs


def release_expired_leases(cache_dir: Path, *, now: datetime | None = None) -> list[str]:
    """Release every lease whose ``leased_until`` has passed (AC6/AC7).

    Called at the top of the claim pass — so an abandoned batch's refs become
    claimable again on the next run rather than being stranded forever — and at
    every clean non-dry-run exit path, so no expired residue outlives the run
    that observed it. The handles themselves are KEPT (a batch whose results
    are still retrievable can still be collected); only the lease is dropped.

    Returns the batch ids released, newest-store-order-independent (sorted), so
    the caller can log exactly what it freed. Never writes when nothing expired.
    """
    at = _as_utc(now or _now())
    handles = load(cache_dir)
    released: list[str] = []
    for batch_id, handle in sorted(handles.items()):
        if handle.leased_until is None:
            continue
        if handle.lease_active(at):
            continue
        released.append(batch_id)
        # ``replace`` keeps ``work``: a ``write`` handle without it cannot be applied.
        handles[batch_id] = replace(handle, leased_until=None)
    if released:
        _save(cache_dir, handles)
    return released


def resolve_lease_seconds(config_data: dict[str, Any] | None) -> float | None:
    """Thin passthrough to :func:`athenaeum.run_settings.resolve_batch_lease_seconds`.

    Kept so callers inside this module (and its tests) name the knob once,
    without shadowing the ``config`` parameter name used by the public
    functions above.
    """
    return run_settings.resolve_batch_lease_seconds(config_data)


def extend_lease(
    cache_dir: Path,
    batch_id: str,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> PendingBatch | None:
    """Re-take *batch_id*'s lease from *now* (issue athenaeum#1146 AC1).

    A batch that has NOT ended at collect time is the one case where the right
    answer is to do nothing except wait longer: it is in flight, already paid
    for, and resubmitting its refs would double-bill work that is coming. But
    a lease that simply runs out mid-flight hands those refs back to the claim
    loop, which then resubmits them — so a keep-the-handle decision has to
    push the lease out too, or it silently becomes a resubmit decision one run
    later.

    A resolved lease length of ``None`` (the operator disabled leasing) clears
    the lease rather than inventing one, matching
    :func:`record_handle`. Returns the updated handle, or ``None`` if there is
    no such handle.
    """
    if not batch_id:
        return None
    handles = load(cache_dir)
    handle = handles.get(batch_id)
    if handle is None:
        return None
    lease_seconds = resolve_lease_seconds(config)
    stamp = _as_utc(now or _now())
    leased_until = (
        _fmt(stamp + timedelta(seconds=lease_seconds))
        if lease_seconds is not None
        else None
    )
    updated = replace(handle, leased_until=leased_until)
    handles[batch_id] = updated
    _save(cache_dir, handles)
    return updated


def mark_in_flight(
    cache_dir: Path,
    batch_id: str,
    *,
    poll_failed: bool | None,
    failure: str = "",
    about_batch: bool = False,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    """Count one more run that left *batch_id* in flight, and re-take its lease.

    *poll_failed* is ``True`` after a failed or timed-out poll, ``False`` after
    a poll that answered "still running" (which clears the failure state), and
    ``None`` when this run did not poll. *failure* names why an attempt to
    collect failed; it is counted and backed off (athenaeum#4189). A timeout
    names none: the batch is still running. *about_batch* marks a failure that
    says something about this batch, not about the API being reachable.
    """
    handles = load(cache_dir)
    handle = handles.get(batch_id)
    if handle is None:
        return
    stamp = _as_utc(now or _now())
    seconds = resolve_lease_seconds(config)
    updated = replace(
        handle,
        runs_in_flight=handle.runs_in_flight + 1,
        leased_until=None
        if seconds is None
        else _fmt(stamp + timedelta(seconds=seconds)),
    )
    if poll_failed is False:
        updated = _recovered(updated)
    elif poll_failed:
        updated = replace(updated, poll_failed=True)
    if failure:
        attempts = handle.failed_attempts + 1
        wait = backoff_seconds(attempts)
        updated = replace(
            updated,
            failed_attempts=attempts,
            last_failure=failure,
            next_attempt_at=_fmt(stamp + timedelta(seconds=wait)) if wait else None,
        )
    if failure and about_batch:
        first = _parse(handle.first_failed_at) if handle.first_failed_at else None
        updated = replace(
            updated,
            batch_failures=handle.batch_failures + 1,
            # A first failure in the future means the clock moved backwards.
            first_failed_at=_fmt(stamp if first is None or first > stamp else first),
        )
    handles[batch_id] = updated
    _save(cache_dir, handles)


def submitted_age_days(
    handle: PendingBatch, *, now: datetime | None = None
) -> float | None:
    """Days since *handle* was submitted, or ``None`` if its stamp is unusable.

    ``None`` is deliberately NOT "old": an unparseable stamp must not be read
    as past the retention window, because that would retire a live, paid-for
    batch on a formatting bug.
    """
    submitted = _parse(handle.submitted_at)
    if submitted is None:
        return None
    return ((_as_utc(now or _now()) - submitted).total_seconds()) / 86400.0


# ---------------------------------------------------------------------------
# Issue athenaeum#1146 AC8 — the reconciliation ledger.
#
# A handle retired WITHOUT being collected is spend that bought nothing. It is
# an accepted failure mode (athenaeum#220's note at ``batch.py``: "their tier-2
# spend is wasted — acceptable, the next run redoes them"), but "accepted" is
# not "invisible": an operator has to be able to see, after the fact, that a
# machine left off for a week cost a cohort's batch spend.
#
# This is the STUB athenaeum#1146 AC8 calls for. athenaeum#1147 owns the full
# reservation/settlement ledger — including pricing the waste — and will
# supersede or absorb this. What is here now is deliberately the minimum that
# makes the fact recoverable: one append-only record per retired-uncollected
# handle, in the same shape and at the same seam as ``spend.jsonl``.
# ---------------------------------------------------------------------------

#: On-disk record version for the reconciliation ledger.
RECONCILE_LEDGER_VERSION = 1

#: Ledger filename, mirroring ``spend.LEDGER_FILENAME``'s convention.
RECONCILE_LEDGER_FILENAME = "batch_reconcile.jsonl"


def reconcile_ledger_path(
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Always ``<cache_dir>/batch_reconcile.jsonl`` — never ``wiki_root``.

    **Docstring correction, athenaeum#2469.** The prior text here (written
    for athenaeum#2437) claimed this function "no longer mirrors
    :func:`athenaeum.spend.durable_ledger_path`" while still resolving into
    *wiki_root* by default with a bare-``exists()`` legacy-cache-dir
    fallback — true at the time, no longer true. This resolver now always
    returns the cache-dir path, and on the way there performs a real
    one-time migration via
    :meth:`athenaeum.storage.facade.StorageFacade.migrate_legacy_ledger` —
    the same method :func:`athenaeum.spend.reservation_ledger_path` calls for
    the sibling batch-reservation ledger: a populated legacy file at
    *wiki_root* has every record merged into the cache-dir file (none
    duplicated, safe under two racing processes) and is then removed, gated
    by the file holding bytes rather than by bare existence. *store*'s wiki
    is where that legacy file is looked for.
    """
    new_path = Path(
        cache_dir if cache_dir is not None else resolve_cache_dir()
    ) / RECONCILE_LEDGER_FILENAME
    store.migrate_legacy_ledger(RECONCILE_LEDGER_FILENAME, new_path)
    return new_path


def record_reconciliation(
    store: StorageFacade,
    *,
    batch_id: str,
    knob: str,
    reason: str,
    refs: list[str],
    submitted_at: str,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Append one retired-uncollected record. ``True`` if it was written.

    Fail-open, like every other write in this module: a ledger that cannot be
    appended to logs at WARNING and returns ``False`` rather than raising. The
    run it is recording has already happened; losing the record is bad, losing
    the run would be worse.
    """
    record = {
        "v": RECONCILE_LEDGER_VERSION,
        "ts": _fmt(now or _now()),
        "batch_id": batch_id,
        "knob": knob,
        "reason": reason,
        "submitted_at": submitted_at,
        "refs": sorted(refs),
        "ref_count": len(set(refs)),
    }
    try:
        path = reconcile_ledger_path(store, cache_dir=cache_dir)
    except (AttributeError, TypeError, ValueError) as exc:
        # The store argument names no usable wiki (not a store, or a location with no
        # folder for ``directory()`` to name): fail open like the append below.
        log.warning(
            "could not resolve the batch-reconciliation ledger for %s (%s: %s) "
            "— the record is lost (issue athenaeum#1146)",
            batch_id,
            type(exc).__name__,
            exc,
        )
        return False
    try:
        local.ledger("batch_reconcile", cache_dir=path.parent).append_line(
            json.dumps(record, sort_keys=True) + "\n"
        )
    except (OSError, local.LocalRefusal) as exc:
        log.warning(
            "could not append the batch-reconciliation record for %s (%s: %s) "
            "— wasted batch spend for %d ref(s) will not be visible after the "
            "fact (issue athenaeum#1146)",
            batch_id,
            type(exc).__name__,
            exc,
            len(set(refs)),
        )
        return False
    return True


def read_reconcile_ledger(
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Read the reconciliation ledger, tolerating a torn trailing line.

    Mirrors :func:`athenaeum.spend.read_ledger`: a partially-written final
    record (the process died mid-append) is skipped, not raised on — the rest
    of the ledger is still good data.
    """
    path = reconcile_ledger_path(store, cache_dir=cache_dir)
    try:
        text = local.ledger("batch_reconcile", cache_dir=path.parent).read_all()
    except (OSError, local.LocalRefusal) as exc:
        log.warning("batch-reconciliation ledger unreadable (%s) — reading empty", exc)
        return []
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


#: Provider error types that say something about the request sent (athenaeum#4222).
#: A classify answer that could not be read: about this file, like a bad request.
UNREADABLE_CLASSIFICATION = "unreadable_classification"
_REQUEST_ERROR_TYPES = frozenset(
    {
        "invalid_request",
        "invalid_request_error",
        "request_too_large",
        UNREADABLE_CLASSIFICATION,
    }
)


def is_about_the_request(error_type: str, message: str) -> bool:
    """Whether a per-request error would recur for the same file (athenaeum#4222).

    Overload, rate limit, server, credential and billing errors would not. An
    exhausted balance arrives as an invalid request, so its message is read too.
    """
    text = message.lower()
    return error_type in _REQUEST_ERROR_TYPES and not (
        "credit balance" in text or "billing" in text
    )
