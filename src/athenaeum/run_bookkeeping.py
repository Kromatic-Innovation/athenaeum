# SPDX-License-Identifier: Apache-2.0
"""Bookkeeping for raw files a run could not compile, or must not take yet (athenaeum#3350).

The records that outlive a run and the decisions read from them:

* the stuck-file ledger: consecutive failures of one file on the same content, the
  backoff between them, and the files a batch request gave no answer for;
* the bound-violation ledger, and the move to quarantine once a file has gone over
  its size, call or time bound too often;
* the never-ingest holdouts, the waits for the embedding model, and the hold that
  keeps all of these files out of a run's intake window.

The run loop (:mod:`athenaeum.librarian`) calls it and hands in its run context, which
is typed ``Any`` here because this module never imports ``librarian``. The thresholds
come from :mod:`athenaeum.run_settings`.

Layering: tier 6 routines.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from athenaeum import batch_state, privacy_decide, queue_file, raw_screening
from athenaeum import storage as _storage
from athenaeum import stuck_ledger as stuck_ledger_mod
from athenaeum.batch_state import is_about_the_request
from athenaeum.clock import now_iso, stamp_is_ahead
from athenaeum.compile_io import (
    file_stamp,
    path_exists,
    read_text,
    remove_path,
    run_raw,
    run_wiki,
    write_text,
)
from athenaeum.config_core import resolve_cache_dir
from athenaeum.models import RawFile, RawFileTooLargeError
from athenaeum.name_embeddings import KIND as NAME_VECTOR_KIND
from athenaeum.name_embeddings import NameVectorCache
from athenaeum.page_labels import PAGE_NOT_WRITTEN, POINTER_REFUSED, labelled
from athenaeum.provider import names_model_access_error
from athenaeum.quarantine import quarantine_file as _quarantine_file
from athenaeum.quarantine import record_attempt as _record_quarantine_attempt
from athenaeum.run_settings import (
    librarian_stuck_file_backoff_base_seconds,
    librarian_stuck_file_threshold,
)
from athenaeum.storage import local as _storage_local
from athenaeum.storage import root_arg
from athenaeum.stricter_note import must_stay_in_raw

log = logging.getLogger(__name__)


# Issue athenaeum#663: a persistent, cross-run ledger of raw files whose processing has
# failed on the same content N consecutive runs. A single reliably-failing LLM
# call (e.g. an entity page large enough to time out every night) otherwise
# makes a raw file a PERMANENT no-progress loop: it is retried whole every
# night, does ~17 units of successful merge work, throws all of it away on the
# one timeout, and is retried identically forever — silently. This ledger
# counts consecutive failures per file (keyed by ref + content hash, so a
# re-edited file gets a fresh count) so a file that has failed ``>=`` the
# threshold can be SKIPPED (it stops burning the entity-phase budget every
# night) and SURFACED as machine-detectable run state instead of vanishing
# into a per-run warning. Written under wiki_root beside the deferred manifest;
# the ``_`` prefix + ``.json`` suffix keep it out of ``rebuild_index`` (which
# only globs ``*.md`` and skips ``_``-prefixed names). Removed when empty.
#
# Issue athenaeum#1597: the manifest name and the ledger load/write/hash
# primitives moved to the :mod:`athenaeum.stuck_ledger` leaf so
# ``status.py`` can read the SAME ledger without importing ``librarian.py``
# (which would reopen the ``{librarian, drain, status}`` SCC athenaeum#640
# dissolved). Issue athenaeum#2443 removed the test-only back-compat
# re-export this module kept under the old name; read
# :data:`athenaeum.stuck_ledger.STUCK_MANIFEST_NAME` directly instead.

# Stable, machine-greppable prefix for the WARNING emitted when a file is
# surfaced as stuck (crossing the threshold, or skipped on a later run). A
# log-scraper / watchdog can grep this without parsing prose — the athenaeum#663
# requirement that a permanently-stuck file be LOUD, not merely logged.
STUCK_FILE_PREFIX = "librarian-stuck-file"

# Issue athenaeum#898: a persistent, cross-run ledger of raw files whose PER-FILE
# byte/LLM-call/wall-clock BOUND has been exceeded on the same content N
# consecutive runs. Mirrors STUCK_MANIFEST_NAME's shape exactly (ref +
# content-hash keying, consecutive count, fail-open on corrupt/missing) but
# is a DELIBERATELY SEPARATE ledger from it: a bound violation is a measured
# resource fact (bytes read, calls spent, wall-clock spent), not a
# processing EXCEPTION, and its disposition on crossing the threshold is
# QUARANTINE (the file is physically moved out of the discovery set — see
# :mod:`athenaeum.quarantine`) rather than the athenaeum#663 stuck-file skip-in-place.
# Written under wiki_root beside the deferred/stuck manifests; the `_` prefix
# + `.json` suffix keep it out of `rebuild_index` exactly like
# STUCK_MANIFEST_NAME. Removed when empty.
QUARANTINE_CANDIDATE_MANIFEST_NAME = "_quarantine_candidates.json"

# Stable, machine-greppable prefix for the WARNING emitted when a raw file is
# quarantined (crossed DEFAULT_QUARANTINE_THRESHOLD consecutive bound
# violations). Mirrors STUCK_FILE_PREFIX's role for athenaeum#663 — a log-scraper /
# watchdog can grep this without parsing prose.
QUARANTINE_FILE_PREFIX = "librarian-quarantine-file"


def wiki_res_or_none(ctx: Any) -> "_storage.Resolved | None":
    """:func:`run_wiki`, or ``None`` when the run's wiki names no usable store.

    The ledger LOADS fail open on this (an unreadable ledger reads as empty); the writes
    call :func:`run_wiki` itself and so still raise (athenaeum#3919).
    """
    try:
        return run_wiki(ctx)
    except (AttributeError, TypeError, ValueError) as exc:
        log.warning("stuck ledgers unreadable: the wiki names no usable store (%s)", exc)
        return None


def _reap_for_run(
    ledger: dict[str, dict[str, Any]], ctx: Any
) -> tuple[dict[str, dict[str, Any]], int]:
    """:func:`stuck_ledger_mod.reap_orphaned_entries` over the run's raw; keeps every entry
    when the raw names no usable store (fail closed, as the reap does on any ambiguity)."""
    try:
        raw = run_raw(ctx)
    except (AttributeError, TypeError, ValueError) as exc:
        log.warning("stuck ledger reap skipped: the raw names no usable store (%s)", exc)
        return dict(ledger), 0
    return stuck_ledger_mod.reap_orphaned_entries(ledger, *raw)


def _stuck_backoff_seconds(failures: int, *, base_seconds: int) -> int:
    """Exponential backoff window (seconds) after a file's *failures*-th
    consecutive failure, before it is retry-eligible again (issue
    athenaeum#1185).

    ``base_seconds * 2 ** (failures - 1)`` — the 1st failure's window is
    ``base_seconds``, the 2nd doubles it, and so on. ``failures <= 0``
    (a file with no recorded failure yet) returns ``0``: a fresh file is
    always immediately eligible, matching pre-athenaeum#1185 behavior. A
    non-positive ``base_seconds`` (backoff disabled) also returns ``0``
    regardless of ``failures``.
    """
    if failures <= 0 or base_seconds <= 0:
        return 0
    return base_seconds * (2 ** (failures - 1))


def stuck_backoff_window_open(entry: dict[str, Any], *, base_seconds: int, now: datetime) -> bool:
    """True when a stuck-ledger *entry* must NOT be retried yet (issue athenaeum#1185).

    See :func:`_stuck_backoff_ends`.
    """
    return _stuck_backoff_ends(entry, base_seconds=base_seconds, now=now) is not None


def _stuck_backoff_ends(
    entry: dict[str, Any], *, base_seconds: int, now: datetime
) -> datetime | None:
    """When a stuck-ledger *entry*'s exponential backoff window ends (issue
    athenaeum#1185), or ``None`` when it may be retried now.

    Reads ``entry["last_failed"]`` — the same ISO-8601 UTC string
    :func:`record_stuck_failure` stamps on every failure — and compares
    against *now* plus the window :func:`_stuck_backoff_seconds` computes
    for this entry's current ``failures`` count. Fails OPEN (returns
    ``None`` — immediately eligible) on a missing/unparseable
    ``last_failed`` or a zero/negative window, rather than silently
    withholding a file forever on a ledger read the caller has no way to
    fix.
    """
    if "waits" in entry:  # athenaeum#4222: a batch request error
        waits = batch_state.backoff_seconds(int(entry["waits"]) + 1)
        window = waits if base_seconds > 0 else 0
    else:
        window = _stuck_backoff_seconds(int(entry.get("failures", 0)), base_seconds=base_seconds)
    if window <= 0:
        return None
    last_failed = entry.get("last_failed")
    if not isinstance(last_failed, str) or not last_failed:
        return None
    try:
        last_failed_at = datetime.strptime(last_failed, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None
    since = now - last_failed_at
    # A failure in the future means the clock moved backwards: due now, not at that
    # date (as BatchHandle.backing_off).
    if stamp_is_ahead(since) or since.total_seconds() >= window:
        return None
    try:
        return last_failed_at + timedelta(seconds=window)
    except OverflowError:  # doubled past the last date there is
        return datetime.max.replace(tzinfo=timezone.utc)


def stuck_content_hash(raw: Any) -> str:
    """Stable short hash of a raw file's content (athenaeum#663 stuck-file ledger key).

    Issue athenaeum#1597: delegates to
    :func:`athenaeum.stuck_ledger.stuck_content_hash` — the shared leaf
    implementation both this module and ``status.py`` use, so the two never
    drift apart on what "held" means."""
    return stuck_ledger_mod.stuck_content_hash(raw)


def load_stuck_ledger(
    store: _storage.StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the persistent stuck-file ledger (athenaeum#663). Missing/corrupt → empty.

    Issue athenaeum#1597: delegates to
    :func:`athenaeum.stuck_ledger.load_stuck_ledger`."""
    return stuck_ledger_mod.load_stuck_ledger(store, location)


def _has_private_notes(config: dict[str, Any] | None) -> bool:
    """Whether a rule can keep a note private: for whole pages, or by the order of labels."""
    return bool(
        _storage.label_rules(config) or _storage.whole_page_types(config) or labelled(config)
    )


def _mark_private(
    store: _storage.StorageFacade, config: dict[str, Any] | None, ledger: dict[str, dict[str, Any]]
) -> None:
    """Mark the entries about notes that belong, or may belong, in a private place, or that
    gave text to a page there."""
    settings = config or _storage.store_config(store)
    ruled = _has_private_notes(settings)
    for ref, entry in ledger.items():
        entry.pop("private", None)
        # A marked entry is never listed in a committed file, whatever the rules say now.
        if entry.keys() & {stuck_ledger_mod.ABOUT_PRIVATE_PAGE, stuck_ledger_mod.NOT_PLACED}:
            entry["private"] = True
        elif ruled and (
            stuck_ledger_mod.is_private_label(str(entry.get("last_error")))
            or raw_screening.may_belong_elsewhere(settings, ref, _storage.raw_text(store, ref))
            or _storage.gave_to_private_page(store, ref)
        ):
            entry["private"] = True


def write_stuck_ledger(
    store: _storage.StorageFacade,
    ledger: dict[str, dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Persist the stuck-file ledger (athenaeum#663), or remove it when empty.

    Issue athenaeum#1597: delegates to
    :func:`athenaeum.stuck_ledger.write_stuck_ledger`."""
    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(Path(store.directory("wiki", location=location)).parent, config):
        _mark_private(store, config, ledger)
        stuck_ledger_mod.write_stuck_ledger(store, ledger, location)


def keep_private_list(ctx: Any) -> None:
    """After a run that went through all it had: make sure that this machine has its list of
    notes about private pages. Readers show no note while there is none (athenaeum#3174)."""
    wiki = wiki_res_or_none(ctx)
    if ctx.dry_run or wiki is None or stuck_ledger_mod.has_private_list(*wiki):
        return
    if _has_private_notes(ctx.config):
        stuck_ledger_mod.start_private_list(*wiki)
        ledger = load_stuck_ledger(*wiki)
        if ledger:  # what an earlier version listed for everybody
            write_stuck_ledger(wiki.store, ledger, config=ctx.config, location=wiki.location)


def load_never_ingest_holdouts(
    store: _storage.StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the never-ingest window-holdout ledger (issue athenaeum#2363). Missing/corrupt -> empty.

    Delegates to :func:`athenaeum.stuck_ledger.load_never_ingest_holdouts` —
    same shared-leaf rationale as :func:`load_stuck_ledger`."""
    return stuck_ledger_mod.load_never_ingest_holdouts(store, location)


def write_never_ingest_holdouts(
    store: _storage.StorageFacade,
    ledger: dict[str, dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Persist the never-ingest window-holdout ledger (athenaeum#2363), or remove when empty.

    Delegates to :func:`athenaeum.stuck_ledger.write_never_ingest_holdouts`."""
    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(Path(store.directory("wiki", location=location)).parent, config):
        stuck_ledger_mod.write_never_ingest_holdouts(store, ledger, location)


def _is_private(raw: Any) -> bool:
    """Whether *raw* is stricter than text with no label (athenaeum#4490)."""
    guard = getattr(raw, "note_guard", None)
    return guard is not None and guard.restricted


def record_unplaced(
    ctx: Any, raws: list[Any], *, ledger: dict[str, dict[str, Any]] | None = None
) -> None:
    """Note the notes whose private card could not be written (athenaeum#4490). Each
    waits longer every time before the model is asked about it again, and is tried until
    the private location takes it: nothing counts toward setting it aside. *ledger* is
    the list the live loop holds; without it the list is read and written here."""

    def wait(entries: dict[str, dict[str, Any]], raw: Any) -> None:
        problem = getattr(getattr(raw, "note_guard", None), "page_problem", None)
        if problem == "queue":
            _wait_for_queue(ctx, entries, raw)
            return
        if problem in ("refused", "file"):
            # A page that will not take the line is not the private location being away:
            # counted like any failure, and the note is set aside in the end.
            crossed = record_stuck_failure(
                entries,
                raw,
                error=POINTER_REFUSED if problem == "refused" else PAGE_NOT_WRITTEN,
                action=None,
                threshold=librarian_stuck_file_threshold(ctx.config),
                now=ctx.now,
            )
            if crossed is not None:
                surface_newly_stuck(ctx, raw, crossed)
            return
        entry = entries.get(raw.ref)
        earlier = (
            entry
            if isinstance(entry, dict) and entry.get("hash") == stuck_content_hash(raw)
            else {}
        )
        failures, waits = int(earlier.get("failures", 0)), int(earlier.get("waits", 0))
        record_stuck_failure(
            entries,
            raw,
            error=PAGE_NOT_WRITTEN if problem == "full" else "NotPlacedError",
            action=None,
            threshold=sys.maxsize,
            now=ctx.now,
        )
        entries[raw.ref] |= {"failures": failures, "waits": waits + 1}

    # Once a run for each note, however often it failed.
    _record_waiting(ctx, list({raw.ref: raw for raw in raws}.values()), ledger, wait)


def _wait_for_queue(ctx: Any, entries: dict[str, dict[str, Any]], raw: Any) -> None:
    ctx.waiting_for_queue.add(raw.ref)
    record_stuck_failure(
        entries,
        raw,
        error=stuck_ledger_mod.QUEUE_UNREADABLE,
        action=None,
        threshold=sys.maxsize,
        now=ctx.now,
        wait=True,
    )


def record_queue_waits(
    ctx: Any, raws: list[Any], *, ledger: dict[str, dict[str, Any]] | None = None
) -> None:
    """Note the notes that had a question to ask while the queue could not be read
    (athenaeum#4534). :func:`hold_out_unworkable_raw` holds each until it can. *ledger* is
    as for :func:`record_unplaced`."""
    _record_waiting(ctx, raws, ledger, functools.partial(_wait_for_queue, ctx))


def _release_queue_waits(
    ctx: Any, ledger: dict[str, dict[str, Any]], wiki: Any
) -> tuple[dict[str, dict[str, Any]], bool]:
    """``(ledger, whether its notes still wait for the queue)``. Once the queue can be read
    their entries go, so that this run takes the notes."""
    waits = {
        ref for ref, e in ledger.items() if e.get("last_error") == stuck_ledger_mod.QUEUE_UNREADABLE
    }
    if not waits:
        return ledger, False
    if queue_file.problem_beside(ctx.wiki_root / queue_file.QUESTIONS_FILE) is not None:
        return ledger, True
    for ref in waits:
        stuck_ledger_mod.forget_failures(ledger, ref)
    write_stuck_ledger(wiki.store, ledger, config=ctx.config, location=wiki.location)
    return ledger, False


def record_refused(ctx: Any, raws: list[Any]) -> None:
    """Count the stricter notes a batch run kept because their new page was refused, as
    the live loop counts a retained note, so that they are not asked about for ever."""

    def count(entries: dict[str, dict[str, Any]], raw: Any) -> None:
        crossed = record_stuck_failure(
            entries,
            raw,
            error="new-page-refused",
            action=None,
            threshold=librarian_stuck_file_threshold(ctx.config),
            now=ctx.now,
        )
        if crossed is not None:
            surface_newly_stuck(ctx, raw, crossed)

    # Once a run for each note, however many of its pages were refused.
    _record_waiting(ctx, list({raw.ref: raw for raw in raws}.values()), None, count)


def _record_waiting(
    ctx: Any,
    raws: list[Any],
    ledger: dict[str, dict[str, Any]] | None,
    record: Callable[[dict[str, dict[str, Any]], Any], None],
) -> None:
    if ctx.dry_run or not raws:
        return
    wiki = None
    if ledger is None:
        wiki = wiki_res_or_none(ctx)
        if wiki is None:
            return
        entries = load_stuck_ledger(wiki.store, location=wiki.location)
    else:
        entries = ledger
    for raw in raws:
        record(entries, raw)
    if wiki is not None:
        write_stuck_ledger(wiki.store, entries, config=ctx.config, location=wiki.location)


def record_stuck_failure(
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    *,
    error: str,
    action: str | None,
    threshold: int,
    now: datetime | None = None,
    error_detail: str | None = None,
    wait: bool = False,
    at_once: bool = False,
) -> dict[str, Any] | None:
    """Increment a raw file's consecutive-failure count in the ledger (athenaeum#663).

    With *wait* the note is not at fault (athenaeum#4486): nothing is counted toward the
    limit, and it is tried again as after a batch request error, one day later at most.
    With *at_once* this failure alone reaches the limit.

    Keyed by ``raw.ref`` + content hash: a content change (author re-edited the
    file) resets the count. Returns the entry when this failure is the one that
    CROSSES the threshold for the first time (so the caller surfaces it exactly
    once), else ``None``. The ``escalated`` flag makes the crossing idempotent
    across runs — a file that stays stuck is not re-surfaced as "newly stuck"
    every night, only skipped.

    *now* (issue athenaeum#1185) is the run's OWN clock — ``ctx.now`` when the
    caller has one, else real wall-clock — threaded through so the
    ``last_failed`` timestamp this stamps is comparable against the SAME
    clock :func:`stuck_backoff_window_open` reads it back with later.
    ``None`` (every pre-athenaeum#1185 caller) falls back to real wall-clock,
    byte-identical to before.

    *error_detail* (issue athenaeum#1653) is the bounded, human-readable detail
    from :func:`athenaeum.stuck_ledger.error_detail` — kept a SEPARATE field
    (``last_error_detail``) from *error* (``last_error``) on purpose:
    ``last_error`` must stay the bare exception class name forever, because
    :func:`athenaeum.stuck_ledger.held_stuck_summary` groups on it and
    ``_RETIRED_LAST_ERRORS`` matches it exactly. When given (non-``None``),
    ``entry["last_error_detail"]`` is set to it. When ``None`` (the default,
    and every pre-athenaeum#1653 caller), any stale value from a prior
    failure is removed so the detail never outlives the ``last_error`` it
    described — a caller that stops passing a detail (or a failure that
    genuinely has none) must not leave a mismatched leftover behind.
    """
    # athenaeum#4490: this list is committed, so it repeats nothing of a stricter note.
    if _is_private(raw):
        action, error_detail = None, None
    key = raw.ref
    content_hash = stuck_content_hash(raw)
    now_str = now_iso(now)
    entry = ledger.get(key)
    if not isinstance(entry, dict) or entry.get("hash") != content_hash:
        # New file, or the content changed since the last failure — fresh count.
        entry = {
            "hash": content_hash,
            "failures": 0,
            "first_failed": now_str,
            "escalated": False,
        }
    if error == "NameCheckStopped":
        # athenaeum#4190: what a release may take back, and what it must not.
        entry["cache_failures"] = _cache_failures(entry) + 1
        if entry.get("last_error") not in (None, error):
            entry["other_error"] = entry["last_error"]
    # athenaeum#4526: what this or the last failure says of a private place stays.
    for said in (entry.get("last_error"), error):
        stuck_ledger_mod.mark_private_reason(entry, said)
    waits = int(entry.get("waits", 0)) + 1
    entry["failures"] = int(entry.get("failures", 0)) + (0 if wait else 1)
    if at_once:
        entry["failures"] = max(entry["failures"], threshold)
    entry.setdefault("first_failed", now_str)
    entry.pop("no_model", None)
    entry.pop("wrote_pages", None)
    # athenaeum#4375: only an earlier version's entry may be released on load.
    if names_model_access_error(error.removeprefix(_BATCH_REQUEST_ERROR), error_detail or ""):
        entry["counted_access_error"] = True
    else:
        entry.pop("counted_access_error", None)
    entry.pop("waits", None)
    if wait:
        entry["waits"] = waits
    entry.pop("faults", None)
    entry["last_failed"] = now_str
    entry["last_error"] = error
    if error_detail is not None:
        entry["last_error_detail"] = error_detail
    else:
        entry.pop("last_error_detail", None)
    if action:
        entry["last_action"] = action
    ledger[key] = entry
    if entry["failures"] >= threshold and not entry.get("escalated"):
        entry["escalated"] = True
        return entry
    return None


def record_machine_failure(
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    exc: BaseException,
    *,
    threshold: int,
    now: datetime | None,
) -> dict[str, Any] | None:
    """Record that the machine refused a write while *raw* compiled.

    Nothing is counted toward the limit; the note waits as after a batch request error,
    longer each time and less than a day. A try that had already written some of the
    note's pages does count: the next one merges the note into them again, so it must
    not go on for ever. Returns what :func:`record_stuck_failure` does.
    """
    entry = ledger.get(raw.ref)
    earlier = (
        entry if isinstance(entry, dict) and entry.get("hash") == stuck_content_hash(raw) else {}
    )
    failures, waits = int(earlier.get("failures", 0)), int(earlier.get("waits", 0))
    wrote = bool(getattr(exc, "athenaeum_pages_written", 0))
    crossed = record_stuck_failure(
        ledger,
        raw,
        error=type(exc).__name__,
        action=getattr(exc, "athenaeum_failing_action", None),
        threshold=threshold if wrote else sys.maxsize,
        now=now,
        error_detail=stuck_ledger_mod.error_detail(exc),
    )
    if wrote:
        ledger[raw.ref]["wrote_pages"] = True
    else:
        ledger[raw.ref] |= {"failures": failures, "waits": waits + 1}
    return crossed


def waiting_label(result: Any) -> str | None:
    """The label that says *result*'s note waits for something outside it, such as a private
    store that was not there (athenaeum#4486), else ``None``. Nothing of it was written."""
    return next((s for s in result.skipped if stuck_ledger_mod.waits_by_itself(s)), None)


def set_aside_at_once(label: str | None, wrote: bool) -> bool:
    """Whether a kept note is not tried again. One that names a page in a private store and
    changed a public page is not: a second try would add its text to that page again
    (athenaeum#4486)."""
    return wrote and label == stuck_ledger_mod.PRIVATE_PAGE_EXISTS


def record_page_changed(
    ctx: Any, ledger: dict[str, dict[str, Any]], raw: Any, message: str
) -> None:
    """Note that *raw* waits because somebody else changed a page while the run worked on it
    (athenaeum#4593). That is no fault of the note, so its count of failures stays and it is
    never set aside: it waits longer each time, up to 20 hours, because each try asks the model
    again. After a few runs in a row the owner is told, once."""
    ctx.page_changed_files.append(raw.ref)
    before = ledger.get(raw.ref)
    earlier = (
        before if isinstance(before, dict) and before.get("hash") == stuck_content_hash(raw) else {}
    )
    failures, tries = int(earlier.get("failures", 0)), int(earlier.get("page_changed", 0)) + 1
    record_stuck_failure(
        ledger,
        raw,
        error=stuck_ledger_mod.PAGE_CHANGED,
        action="page update",
        threshold=sys.maxsize,
        now=ctx.now,
    )
    entry = ledger[raw.ref]
    entry |= {"failures": failures, "page_changed": tries, "waits": tries}
    if tries != stuck_ledger_mod.PAGE_CHANGED_TRIES:
        return
    log.warning(
        "%s: %s waits in raw/: its page changed in %d runs in a row while the run worked on it "
        "(%s). Is a program saving that page all the time? The note is tried again by itself, "
        "after longer pauses, up to 20 hours",
        STUCK_FILE_PREFIX,
        raw.ref,
        tries,
        "a page it is about" if _is_private(raw) else message,
    )


def record_kept_notes(
    ctx: Any, kept: dict[str, tuple[Any, str, bool]], page_changed: Mapping[str, str]
) -> None:
    """Put the notes a batch run kept for a private store, ``ref -> (raw, label, whether a
    page was written)``, into the stuck ledger, as a live run does (athenaeum#4486).
    *page_changed* says of some what somebody did to their page (athenaeum#4593)."""
    ledger_wiki = wiki_res_or_none(ctx)
    if not kept or ctx.dry_run or ledger_wiki is None:
        return
    ledger = load_stuck_ledger(*ledger_wiki)
    threshold = librarian_stuck_file_threshold(ctx.config)
    for raw, label, wrote in kept.values():
        if raw.ref in page_changed:
            record_page_changed(ctx, ledger, raw, page_changed[raw.ref])
            continue
        crossed = record_stuck_failure(
            ledger,
            raw,
            error=label,
            action="tier0_structured_upsert",
            threshold=threshold,
            at_once=set_aside_at_once(label, wrote),
            now=ctx.now,
            wait=stuck_ledger_mod.waits_by_itself(label),
        )
        if crossed is not None:
            surface_newly_stuck(ctx, raw, crossed)
    write_stuck_ledger(ledger_wiki.store, ledger, config=ctx.config, location=ledger_wiki.location)


#: ``last_error`` prefix of a stuck-ledger entry a batch request error wrote.
_BATCH_REQUEST_ERROR = "BatchRequestError:"


def record_request_errors(
    ctx: Any,
    errors: dict[str, tuple[Any, str, str, str]],
    done_refs: Iterable[str],
    retained: Collection[str] = (),
) -> None:
    """Put the files a batch gave no answer for into the stuck ledger (athenaeum#4222).

    An error, an expiry or a cancellation makes the file wait, longer each time in
    a row. Only an error about the request itself counts toward setting it aside,
    and not one of a fault group (:meth:`~athenaeum.batch_transport.BatchResults.fault_of`)
    unless every file of the group is already failing on its own request. A done
    file in *retained* is still in ``raw/`` and keeps its marks. What
    does not count is counted in ``faults``, for a person to look at. A refused key
    makes no file wait (athenaeum#4375). A file that compiled loses its entry.
    """
    ledger_wiki = wiki_res_or_none(ctx)
    if ctx.dry_run or ledger_wiki is None:
        return
    ledger = load_stuck_ledger(*ledger_wiki)
    cleared = [
        ref
        for ref in done_refs
        if (
            stuck_ledger_mod.forget_failures(ledger, ref)
            if ref in retained
            else ledger.pop(ref, None) is not None
        )
    ]
    if not errors and not cleared:
        return
    threshold = librarian_stuck_file_threshold(ctx.config)
    earlier: dict[str, dict[str, Any]] = {}
    for ref, (raw, *_rest) in errors.items():
        entry = dict(ledger.get(ref) or {})  # a copy: the calls below mutate
        earlier[ref] = entry if entry.get("hash") == stuck_content_hash(raw) else {}
    # A group whose files were all failing on their own request already is those
    # files come back together, not a fault.
    faults = {
        group
        for ref, (_raw, _type, _message, group) in errors.items()
        if group
        and not (
            str(earlier[ref].get("last_error", "")).startswith(_BATCH_REQUEST_ERROR)
            and earlier[ref].get("failures", 0) > 0
        )
    }
    for ref, (raw, error_type, message, group) in errors.items():
        if names_model_access_error(error_type, message):
            # athenaeum#4375: nobody could be asked; not about this file.
            stuck_ledger_mod.record_model_access_failure(
                ledger,
                raw,
                error=_BATCH_REQUEST_ERROR + error_type,
                detail=message[:500] or None,
                at=now_iso(ctx.now),
            )
            continue
        previous = earlier[ref]
        about = group not in faults and is_about_the_request(error_type, message)
        crossed = record_stuck_failure(
            ledger,
            raw,
            error=_BATCH_REQUEST_ERROR + error_type,
            action="batch request",
            threshold=threshold if about else sys.maxsize,
            now=ctx.now,
            error_detail=message[:500] or None,
        )
        entry = ledger[ref]
        if not about:
            entry["failures"] = int(previous.get("failures", 0))
        entry["waits"] = int(previous.get("waits", 0)) + 1
        entry.pop("faults", None)
        if not about:
            entry["faults"] = int(previous.get("faults", 0)) + 1
        if entry["failures"] < threshold:
            ctx.request_error_waiting.add(ref)
        if crossed is not None:
            surface_newly_stuck(ctx, raw, crossed)
    write_stuck_ledger(ledger_wiki.store, ledger, config=ctx.config, location=ledger_wiki.location)


def request_error_waits(
    store: _storage.StorageFacade, raws: list[Any], config: dict[str, object]
) -> tuple[set[str], set[str]]:
    """``(waiting, due)`` refs of files a batch request errored (athenaeum#4222).

    *waiting* cannot be taken yet; *due* have finished their wait. A file set
    aside, or edited since, is in neither.
    """
    ledger = load_stuck_ledger(store)
    threshold = librarian_stuck_file_threshold(config)
    base = librarian_stuck_file_backoff_base_seconds(config)
    now = datetime.now(timezone.utc)
    waiting: set[str] = set()
    due: set[str] = set()
    for raw in raws:
        entry = ledger.get(raw.ref)
        if (
            entry is None
            or "waits" not in entry
            or int(entry.get("failures", 0)) >= threshold
            or entry.get("hash") != stuck_content_hash(raw)
        ):
            continue
        # One that waits for the queue is due once that can be read; until then
        # ``held_raw_refs`` has it.
        busy = entry.get(
            "last_error"
        ) != stuck_ledger_mod.QUEUE_UNREADABLE and stuck_backoff_window_open(
            entry, base_seconds=base, now=now
        )
        (waiting if busy else due).add(raw.ref)
    return waiting, due


def surface_newly_stuck(ctx: Any, raw: Any, entry: dict[str, Any]) -> None:
    """Record + loudly log a raw file that just crossed the stuck threshold (athenaeum#663).

    Appends a machine-detectable record to ``ctx.stuck_files`` (exported to
    ``out_run_stats["stuck_files"]``) and emits the greppable
    :data:`STUCK_FILE_PREFIX` WARNING naming the file and its failing action, so
    a permanent no-progress loop surfaces the night it becomes one instead of
    only after someone notices the silent starvation."""
    ctx.stuck_files.append(
        {
            "ref": raw.ref,
            "failures": int(entry.get("failures", 0)),
            "action": entry.get("last_action"),
            "error": entry.get("last_error"),
            # Issue athenaeum#1653: bounded detail alongside the bare class
            # name, so the run summary can root-cause without a log grep.
            "error_detail": entry.get("last_error_detail"),
        }
    )
    if entry.get("last_error") in stuck_ledger_mod.PRIVATE_PAGE_LABELS:
        log.warning(
            "%s: %s names a page that is in a private store. Anything it says about public "
            "pages is written; it is not tried again until its text changes",
            STUCK_FILE_PREFIX,
            raw.ref,
        )
        return
    log.warning(
        "%s: %s has now failed %d consecutive run(s) on action %s (%s) — STUCK; "
        "it will be skipped until its content changes or a human intervenes "
        "(issue athenaeum#663)%s",
        STUCK_FILE_PREFIX,
        raw.ref,
        int(entry.get("failures", 0)),
        entry.get("last_action") or "unknown",
        entry.get("last_error") or "unknown",
        f" detail={entry['last_error_detail']!r}" if entry.get("last_error_detail") else "",
    )


# ---------------------------------------------------------------------------
# Issue athenaeum#898: per-file bound-violation ledger + quarantine. Mirrors the
# athenaeum#663 stuck-file ledger's shape (content-hash-keyed, consecutive count,
# fail-open, escalate-once) but is tracked in its own manifest — see
# QUARANTINE_CANDIDATE_MANIFEST_NAME's module-level comment for why.
# ---------------------------------------------------------------------------


def quarantine_content_hash(raw: Any, *, bound: str) -> str:
    """Stable short "did this file change" fingerprint (athenaeum#898 quarantine-ledger key).

    ``bound`` selects the fingerprint strategy — the two bound categories
    have opposite constraints:

    - ``"bytes"``: deliberately does NOT read ``raw.content`` the way
      :func:`stuck_content_hash` does. A file large enough to cross the
      byte bound is EXACTLY the file this fingerprint must never read in
      full — doing so would defeat the whole point of the bound (and,
      worse, every oversized file's content read would raise
      :class:`~athenaeum.models.RawFileTooLargeError` and fall back to
      hashing the empty string, collapsing every distinct oversized file
      onto the SAME ledger key). Fingerprints ``(size, mtime_ns)`` from a
      single ``stat()`` call instead: cheap, and still changes when the
      file is edited, even to a still-oversized replacement.
    - ``"llm_calls"`` / ``"wall_clock"``: uses the FULL content hash
      (mirrors :func:`stuck_content_hash` exactly) — a file that violates
      either of these bounds was, by construction, already read in full by
      ``process_one`` to spend those calls / that wall-clock, so hashing it
      here costs nothing additional. A stat-based fingerprint would be
      actively WRONG for these two: anything that re-provisions the raw
      checkout without preserving mtimes (a fresh clone, ``rsync`` without
      ``-t``, a tar extract, a backup restore) changes ``(size, mtime_ns)``
      for byte-IDENTICAL content and silently resets the violation count —
      a genuinely pathological file would then never cross the consecutive
      threshold in exactly the cron-style redeploy this repo targets.

    Falls back to hashing the empty string on any read/stat failure (e.g.
    the file vanished between discovery and this call) — fail-open, never
    fail-quarantine.
    """
    if bound == "bytes":
        try:
            st = file_stamp(raw.path)
            payload = f"{st.size}:{st.mtime_ns}"
        except OSError:
            payload = ""
    else:
        try:
            payload = raw.content
        except Exception:  # noqa: BLE001 — an unreadable raw resets, not compounds
            payload = ""
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def load_quarantine_candidates(
    store: _storage.StorageFacade,
    *,
    location: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Load the persistent bound-violation ledger (athenaeum#898). Missing/corrupt → empty.

    Mirrors :func:`load_stuck_ledger`: a corrupt ledger must never wedge a
    run — a parse error is treated as "no violations known", so at worst a
    genuinely-over-bound file gets one more run before it quarantines."""
    wiki_root = root_arg(store, "wiki_root", location=location)
    path = wiki_root / QUARANTINE_CANDIDATE_MANIFEST_NAME
    files = stuck_ledger_mod.private_entries(
        store, QUARANTINE_CANDIDATE_MANIFEST_NAME, location
    )
    if path_exists(path):
        try:
            data = json.loads(read_text(path))
        except (OSError, ValueError):
            data = None
        shared = data.get("files") if isinstance(data, dict) else None
        files = {**(shared if isinstance(shared, dict) else {}), **files}
    return {
        ref: entry
        for ref, entry in files.items()
        if isinstance(entry, dict) and isinstance(entry.get("violations"), int)
    }


def write_quarantine_candidates(
    store: _storage.StorageFacade,
    ledger: dict[str, dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Persist the bound-violation ledger (athenaeum#898), or remove it when empty.

    Mirrors :func:`write_stuck_ledger`: written beside the deferred/stuck
    manifests under wiki_root so it rides the run's git snapshot. An empty
    ledger removes the file so a recovered corpus leaves no stale record."""
    wiki_root = root_arg(store, "wiki_root", location=location)
    path = wiki_root / QUARANTINE_CANDIDATE_MANIFEST_NAME
    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(wiki_root.parent, config):
        _mark_private(store, config, ledger)
        ledger = stuck_ledger_mod.without_private_entries(
            store, QUARANTINE_CANDIDATE_MANIFEST_NAME, ledger, location
        )
        if not ledger:
            if path_exists(path):
                remove_path(path)
            return
        payload = {"updated": now_iso(), "files": ledger}
        write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _record_bound_violation(
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    *,
    bound: str,
    detail: str,
    threshold: int,
    max_attempts: int | None = None,
    retry_delays_days: list[int] | None = None,
    now: datetime | None = None,
    used: float | None = None,
    limit: float | None = None,
) -> dict[str, Any] | None:
    """Increment a raw file's consecutive-bound-violation count (athenaeum#898).

    Retry schedule (issue athenaeum#2075). When ``max_attempts`` is given and
    ``bound`` is ``"llm_calls"`` or ``"wall_clock"``, a violation is one
    tripped ATTEMPT instead of one step toward ``threshold``: the entry gets a
    ``history`` row, a ``retry_after`` stamp ``retry_delays_days[attempt - 1]``
    days out (the entity loop skips the file until then), and the entry is
    returned for quarantine only once ``max_attempts`` attempts have tripped.
    The FIRST wall-clock trip on given content is transient (host load,
    network): it is recorded in ``history`` with ``outcome: "transient"`` but
    neither counted nor delayed, and only a repeat counts. ``"bytes"`` and
    callers that pass no ``max_attempts`` keep the plain contract below.

    Mirrors :func:`record_stuck_failure`'s contract exactly: keyed by
    ``raw.ref`` + content hash (a content change resets the count), returns
    the entry ONLY on the violation that CROSSES the threshold for the first
    time (so the caller quarantines exactly once), else ``None``. Unlike the
    stuck-file ledger's ``escalated`` flag — which keeps a stuck entry around
    so a later run recognizes "already over, skip in place" — this ledger's
    caller REMOVES the entry immediately on crossing (the file is physically
    quarantined, not left in place), so ``escalated`` here is a defensive
    idempotency guard rather than load-bearing steady-state, kept for
    contract parity with the sibling ledger.
    """
    key = raw.ref
    content_hash = quarantine_content_hash(raw, bound=bound)
    now_s = now_iso()
    entry = ledger.get(key)
    if not isinstance(entry, dict) or entry.get("hash") != content_hash:
        # New file, or the content changed since the last violation — fresh count.
        entry = {
            "hash": content_hash,
            "violations": 0,
            "first_violated": now_s,
            "escalated": False,
        }
    scheduled = max_attempts is not None and bound in ("llm_calls", "wall_clock")
    if scheduled:
        assert max_attempts is not None
        history = entry.setdefault("history", [])
        row: dict[str, Any] = {
            "attempt": int(entry.get("violations", 0)) + 1,
            "at": now_s,
            "bound": bound,
            "detail": detail,
            "used": used,
            "limit": limit,
        }
        entry["last_violated"] = now_s
        entry["last_bound"] = bound
        entry["last_detail"] = detail
        if bound == "wall_clock" and not entry.get("wall_clock_seen"):
            entry["wall_clock_seen"] = True
            row["attempt"] = int(entry.get("violations", 0))
            row["outcome"] = "transient"
            entry.pop("retry_after", None)
            history.append(row)
            ledger[key] = entry
            return None
        entry["violations"] = row["attempt"]
        if entry["violations"] >= max_attempts and not entry.get("escalated"):
            row["outcome"] = "parked"
            history.append(row)
            entry["escalated"] = True
            ledger[key] = entry
            return entry
        delays = retry_delays_days or [0]
        delay = delays[min(entry["violations"] - 1, len(delays) - 1)]
        base = now if now is not None else datetime.now(timezone.utc)
        entry["retry_after"] = (base + timedelta(days=delay)).strftime("%Y-%m-%dT%H:%M:%SZ")
        row["outcome"] = "retry_scheduled"
        row["retry_after"] = entry["retry_after"]
        history.append(row)
        ledger[key] = entry
        return None
    entry["violations"] = int(entry.get("violations", 0)) + 1
    entry["last_violated"] = now_s
    entry["last_bound"] = bound
    entry["last_detail"] = detail
    ledger[key] = entry
    if entry["violations"] >= threshold and not entry.get("escalated"):
        entry["escalated"] = True
        return entry
    return None


#: How long a private note that is over a bound waits before it is tried again.
_PRIVATE_RETRY_DAYS = 7


def _quarantine_and_surface(
    ctx: Any, raw: Any, entry: dict[str, Any], *, bound: str, detail: str
) -> bool:
    """Physically quarantine *raw* after it crossed the violation threshold (athenaeum#898).

    Calls :func:`athenaeum.quarantine.quarantine_file` (writes the
    audit-ledger record, then moves the file out of the discovery set — see
    that function's docstring for why the ledger write goes first — and is
    the source :func:`athenaeum.decisions.quarantine_to_decision` renders —
    AC 4/5), appends a machine-detectable record to ``ctx.quarantined_files``
    (exported to ``out_run_stats["quarantined_files"]``, mirroring
    ``ctx.stuck_files``), and emits the greppable :data:`QUARANTINE_FILE_PREFIX`
    WARNING naming the file and the bound it exceeded — the athenaeum#663
    ``surface_newly_stuck`` shape, one step heavier (a physical move + a
    pending decision instead of a skip-in-place log line).

    Code-review finding (athenaeum#898): a bare, unguarded call here meant a
    disk-full/permission error — or the SIGTERM this run's per-file loop
    installs a handler for — landing mid-quarantine either killed the whole
    nightly run (contradicting this codebase's stated fail-open philosophy)
    or left ``entry`` popped from the caller's candidate ledger with no
    audit trail. This now catches any exception from the quarantine attempt,
    logs it loudly, and resets ``entry["escalated"] = False`` **in place**
    (``entry`` is the SAME dict object the caller's ledger holds, so this
    mutation is visible to it) so a FUTURE run's :func:`_record_bound_violation`
    call is eligible to cross the threshold and retry, rather than the
    consecutive count climbing forever with the crossing permanently
    consumed. Returns ``True`` on success (the caller pops the now-terminal
    candidate entry) or ``False`` on failure (the caller leaves it in place,
    retry-eligible).

    A note that belongs in a private place, or may, or that gave text to a page in one, is not
    moved: the folder of quarantined notes is in ``wiki/`` and is committed. It stays in
    ``raw/`` and is tried again after :data:`_PRIVATE_RETRY_DAYS` days (athenaeum#3174).
    """
    try:
        said = raw.content
    except (OSError, ValueError, RawFileTooLargeError):
        said = ""  # too large to read: its type is not known
    # athenaeum#4490: a label is read from the frontmatter of a note that is too large, too.
    wiki = wiki_res_or_none(ctx)
    if (
        must_stay_in_raw(ctx.config, raw)
        or raw_screening.may_belong_elsewhere(ctx.config, raw.ref, said)
        or (wiki is not None and _storage.gave_to_private_page(wiki.store, raw.ref))
    ):
        base = ctx.now if ctx.now is not None else datetime.now(timezone.utc)
        later = base + timedelta(days=_PRIVATE_RETRY_DAYS)
        entry.update(
            escalated=False, kept_private=True, retry_after=later.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        log.warning(
            "%s exceeded its %s bound and stays in raw/: a page of it is, or may belong, in a "
            "private place, or its label is stricter than text with none, so it is not moved "
            "into wiki/. It is tried again in %d days",
            raw.ref,
            bound,
            _PRIVATE_RETRY_DAYS,
        )
        return False
    try:
        wiki_res = run_wiki(ctx)
        raw_res = run_raw(ctx)
        record = _quarantine_file(
            raw,
            wiki_store=wiki_res.store,
            raw_store=raw_res.store,
            location=wiki_res.location,
            raw_location=raw_res.location,
            bound=bound,
            detail=detail,
            violations=int(entry.get("violations", 0)),
            attempts=[a for a in entry.get("history", []) if a.get("outcome") != "transient"]
            or None,
        )
    except Exception:
        log.exception(
            "athenaeum#898: failed to quarantine %s (bound=%s, violations=%d) — "
            "leaving it a pending candidate so the next run retries rather "
            "than losing track of it silently",
            raw.ref,
            bound,
            int(entry.get("violations", 0)),
        )
        entry["escalated"] = False
        return False

    ctx.quarantined_files.append(record)
    log.warning(
        "%s: %s exceeded its %s bound on %d %s (%s) — QUARANTINED; "
        "moved out of the discovery set and a pending decision was created to "
        "review it (issues athenaeum#898, athenaeum#2075)",
        QUARANTINE_FILE_PREFIX,
        raw.ref,
        bound,
        int(entry.get("violations", 0)),
        "retry-schedule attempt(s)" if record.get("attempts") else "consecutive run(s)",
        detail,
    )
    return True


def handle_bound_violation(
    ctx: Any,
    candidates: dict[str, dict[str, Any]],
    raw: Any,
    *,
    bound: str,
    detail: str,
    threshold: int,
    max_attempts: int,
    retry_delays_days: list[int],
    used: float | None = None,
    limit: float | None = None,
) -> None:
    """Record one bound violation and quarantine the file when its schedule is spent.

    The single entry-loop call site for all three bounds (athenaeum#898), plus
    the retry schedule (athenaeum#2075): ledgers the attempt in the
    quarantine ledger (``kind: "attempt"``, AC2) and parks the file for a human
    only once :func:`_record_bound_violation` says the schedule is exhausted.
    """
    crossed = _record_bound_violation(
        candidates,
        raw,
        bound=bound,
        detail=detail,
        threshold=threshold,
        max_attempts=max_attempts,
        retry_delays_days=retry_delays_days,
        now=ctx.now,
        used=used,
        limit=limit,
    )
    entry = candidates.get(raw.ref)
    if entry and entry.get("history") and bound in ("llm_calls", "wall_clock"):
        try:
            wiki_res = run_wiki(ctx)
            _record_quarantine_attempt(
                raw,
                wiki_store=wiki_res.store,
                location=wiki_res.location,
                attempt={**entry["history"][-1], "max_attempts": max_attempts},
            )
        except Exception:
            # Audit-trail write must never fail the run; the candidate
            # manifest still carries the history.
            log.exception("athenaeum#2075: failed to ledger attempt for %s", raw.ref)
    if crossed is not None and _quarantine_and_surface(
        ctx, raw, crossed, bound=bound, detail=detail
    ):
        candidates.pop(raw.ref, None)


def name_vector_cache(ctx: Any) -> NameVectorCache:
    """The run's name embedding cache, stored in its cache dir (athenaeum#4190)."""
    directory = resolve_cache_dir(ctx.cache_dir)
    return NameVectorCache(
        connect=functools.partial(
            _storage_local.sqlite,
            NAME_VECTOR_KIND,
            cache_dir=directory,
            busy_timeout_ms=5_000,
        ),
        set_aside=functools.partial(
            _storage_local.sqlite_set_aside, NAME_VECTOR_KIND, cache_dir=directory
        ),
    )


#: Times one file's content is retried because the name cache works again; a cache
#: that passes the test write and then fails each run would otherwise retry for ever.
_NAME_CHECK_RELEASES = 2

#: Runs a file waits for an installed embedding model that does not answer, before
#: it is compiled with the documented no-match instead.
NAME_MODEL_WAITS = 3


def _cache_failures(entry: dict[str, Any]) -> int:
    """How many of a stuck-ledger entry's failures an unusable name cache caused."""
    counted = entry.get("cache_failures")
    if isinstance(counted, int):
        return counted
    # An entry from before the count was kept: only its last failure is known.
    return 1 if entry.get("last_error") == "NameCheckStopped" else 0


def _releases(entry: dict[str, Any]) -> int:
    """Times a stuck-ledger entry has been released; 0 for anything but a number."""
    count = entry.get("releases")
    return count if isinstance(count, int) else 0


def _release_name_check_holds(ctx: Any, ledger: dict[str, dict[str, Any]]) -> int:
    """Take back the failures recorded only because the name cache could not be used.

    athenaeum#4190: once the cache takes writes again the file can get through,
    so it is tried again, at most :data:`_NAME_CHECK_RELEASES` times. Failures of
    any other kind stay counted. Returns the number of entries changed.
    """
    held = [
        entry
        for entry in ledger.values()
        if _cache_failures(entry) > 0 and _releases(entry) < _NAME_CHECK_RELEASES
    ]
    if not held or not name_vector_cache(ctx).usable():
        return 0
    threshold = librarian_stuck_file_threshold(ctx.config)
    for entry in held:
        entry["releases"] = _releases(entry) + 1
        entry["failures"] = max(0, int(entry.get("failures", 0)) - _cache_failures(entry))
        entry["cache_failures"] = 0
        entry["escalated"] = bool(entry.get("escalated")) and entry["failures"] >= threshold
        other = entry.pop("other_error", None)
        if not entry["failures"]:
            for key in ("last_failed", "last_error", "last_error_detail", "last_action"):
                entry.pop(key, None)
        elif entry.get("last_error") == "NameCheckStopped" and other:
            entry["last_error"] = other
            entry.pop("last_error_detail", None)
    log.info(
        "librarian: name embedding cache usable again; %d file(s) no longer held for it",
        len(held),
    )
    return len(held)


def model_waits(ledger: dict[str, dict[str, Any]], raw: Any) -> int:
    """Runs the file at *raw*'s path has already waited for the embedding model.

    Counted by path, not content, so a file edited before every run still gets
    through.
    """
    count = ledger.get(raw.ref, {}).get("model_waits")
    return count if isinstance(count, int) else 0


def clear_model_waits(ledger: dict[str, dict[str, Any]]) -> None:
    """The embedding model answered: no file is waiting for it any more."""
    for ref, entry in list(ledger.items()):
        if entry.pop("model_waits", None) and set(entry) <= {"hash", "failures", "escalated"}:
            if not entry.get("failures"):
                del ledger[ref]


def record_model_wait(ledger: dict[str, dict[str, Any]], raw: Any) -> None:
    """Count one wait. It is not a failure: it never makes a file stuck."""
    entry = ledger.get(raw.ref)
    waits = model_waits(ledger, raw)
    content_hash = stuck_content_hash(raw)
    if not entry or entry.get("hash") != content_hash:
        entry = ledger[raw.ref] = {"hash": content_hash, "failures": 0, "escalated": False}
    entry["model_waits"] = waits + 1


def hold_out_unworkable_raw(ctx: Any) -> tuple[int, int, int]:
    """Drop stuck / in-backoff / never-ingest raw files BEFORE the window fills.

    Issues athenaeum#1322, athenaeum#2363.

    athenaeum#663 skips a stuck file INSIDE the per-file loop, and
    athenaeum#1185 does the same for a file that has failed at least once and
    is still inside its exponential backoff window. Both skips happen AFTER
    the ``max_files`` window has already been filled, so an unworkable file
    still CONSUMES a slot -- free of LLM cost, but not free of scheduling
    cost.

    Measured on the reference deployment 2026-09-02: 50 permanently-stuck
    files (48 ``mural-board-summary`` + 2 ``claude-session``) filled the
    entire 50-slot window on every run for six hours -- ``files=0 calls=0
    stuck=50 reason=completed`` -- while 4,181 healthy ``relationship-stub``
    records behind them never received a single slot.

    Holding them out HERE keeps every athenaeum#663 / athenaeum#1185
    guarantee (the file stays on disk, the ledger still keys on content hash,
    a content edit still resets the count, the skip is still surfaced LOUDLY
    on ``ctx.stuck_files`` / ``ctx.backoff_skipped_files``) while making the
    window a window of *workable* files. The per-file guards stay exactly
    where they are as a no-op safety net, so a file that crosses either
    threshold mid-run is still caught.

    Only files NAMED in the ledger are content-hashed, so this costs at most
    ``len(ledger)`` reads -- never a hash of the whole backlog.

    Issue athenaeum#2363 addendum: a never-ingest-matched raw (issue
    athenaeum#968) is retained on disk by design and deliberately excluded
    from the ledger above (it must never accrue toward the athenaeum#663
    threshold) -- but that means it was also silently excluded from THIS
    window-scheduling job, reintroducing the exact athenaeum#1322 starvation
    pathology through a different door: a permanently-refused-by-design file
    rediscovered and consuming a slot every run, forever. The SEPARATE
    never-ingest window-holdout ledger (`load_never_ingest_holdouts`) is
    checked here too, with the identical cost discipline -- only files
    already named in THAT ledger are content-hashed, never a re-classify of
    the whole backlog -- and the identical guarantees: the file stays on
    disk, a content edit still re-evaluates it next run, and the hold-out is
    surfaced on ``ctx.never_ingest_held_out_files`` rather than silently
    swallowed. A file already held out for stuck/backoff reasons is not
    double-counted against the never-ingest ledger.

    Returns ``(n_stuck, n_backoff, n_never_ingest)``. A dry run holds nothing
    out, mirroring the ``not ctx.dry_run`` condition on both per-file guards.
    """
    if ctx.dry_run:
        return (0, 0, 0)
    _wres = wiki_res_or_none(ctx)
    if _wres is None:
        return (0, 0, 0)  # both ledgers read as empty
    ledger = load_stuck_ledger(_wres.store, _wres.location)
    ni_ledger = load_never_ingest_holdouts(_wres.store, _wres.location)
    if not ledger and not ni_ledger:
        return (0, 0, 0)
    # Issue athenaeum#1604: an entry whose raw file no longer exists on disk
    # (e.g. a `drive`-sourced import never re-materialized) can never be
    # retried -- it will never again appear in `ctx.raw_files` for any check
    # below to reach. Reaped HERE, at the one place this function already
    # loads the ledger unconditionally on every non-dry-run call -- including
    # the all-stuck case where `ctx.raw_files` empties out entirely and the
    # entity loop's OWN `load_stuck_ledger` / `write_stuck_ledger` pair
    # (inside the `if ctx.raw_files: ... else:` split further down) never
    # runs at all this run. Persisted immediately so any later re-load THIS
    # run reads the reaped ledger fresh off disk rather than racing a stale
    # in-memory copy this function does not share with that loop. The
    # never-ingest holdout ledger gets the identical treatment -- same
    # orphan pathology, same leaf primitive.
    ledger, n_reaped = _reap_for_run(ledger, ctx)
    if n_reaped:
        log.info(
            "librarian-stuck-ledger-reap: dropped %d orphaned stuck-ledger "
            "entr%s (raw file no longer on disk, issue athenaeum#1604)",
            n_reaped,
            "y" if n_reaped == 1 else "ies",
        )
        write_stuck_ledger(_wres.store, ledger, config=ctx.config, location=_wres.location)
    if _release_name_check_holds(ctx, ledger):
        write_stuck_ledger(_wres.store, ledger, config=ctx.config, location=_wres.location)
    ledger, queue_closed = _release_queue_waits(ctx, ledger, _wres)
    ni_ledger, n_ni_reaped = _reap_for_run(ni_ledger, ctx)
    if n_ni_reaped:
        log.info(
            "librarian-never-ingest-holdout-reap: dropped %d orphaned "
            "never-ingest holdout entr%s (raw file no longer on disk, "
            "issue athenaeum#1604)",
            n_ni_reaped,
            "y" if n_ni_reaped == 1 else "ies",
        )
        write_never_ingest_holdouts(
            _wres.store, ni_ledger, config=ctx.config, location=_wres.location
        )
    if not ledger and not ni_ledger:
        return (0, 0, 0)
    threshold = librarian_stuck_file_threshold(ctx.config)
    backoff_base = librarian_stuck_file_backoff_base_seconds(ctx.config)
    now = ctx.now if ctx.now is not None else datetime.now(timezone.utc)
    kept: list[RawFile] = []
    n_stuck = 0
    n_backoff = 0
    n_never_ingest = 0
    for raw in ctx.raw_files:
        held = False
        entry = ledger.get(raw.ref)
        if entry is not None and entry.get("hash") == stuck_content_hash(raw):
            failures = int(entry.get("failures", 0))
            if queue_closed and entry.get("last_error") == stuck_ledger_mod.QUEUE_UNREADABLE:
                ctx.backoff_skipped_files.append(raw.ref)
                ctx.waiting_for_queue.add(raw.ref)
                log.info(
                    "holding %s: it has a question to ask, and the decision queue cannot "
                    "be read",
                    raw.ref,
                )
                n_backoff += 1
                held = True
            elif failures >= threshold:
                ctx.stuck_files.append(
                    {
                        "ref": raw.ref,
                        "failures": failures,
                        "action": entry.get("last_action"),
                        "error": entry.get("last_error"),
                        # Issue athenaeum#1653: same detail field surface_newly_stuck
                        # attaches, so a file held out on a LATER run (not just the
                        # run it first crossed threshold on) still carries it.
                        "error_detail": entry.get("last_error_detail"),
                    }
                )
                log.warning(
                    "%s: holding %s out of this run's intake window — failed %d "
                    "consecutive run(s) on action %s (%s); stuck, needs a human "
                    "(issues athenaeum#663, athenaeum#1322)%s",
                    STUCK_FILE_PREFIX,
                    raw.ref,
                    failures,
                    entry.get("last_action") or "unknown",
                    entry.get("last_error") or "unknown",
                    (
                        f" detail={entry['last_error_detail']!r}"
                        if entry.get("last_error_detail")
                        else ""
                    ),
                )
                n_stuck += 1
                held = True
            elif (
                ends := _stuck_backoff_ends(entry, base_seconds=backoff_base, now=now)
            ) is not None:
                ctx.backoff_skipped_files.append(raw.ref)
                ctx.held_until.append(now_iso(ends))
                log.info(
                    "librarian-stuck-file-backoff: holding %s out of this run's "
                    "intake window — %d consecutive failure(s), still within its "
                    "backoff window (issues athenaeum#1185, athenaeum#1322)",
                    raw.ref,
                    failures,
                )
                n_backoff += 1
                held = True
            # Content unchanged but not (yet) stuck/in-backoff falls through
            # to the never-ingest check below, same as a file with no stuck
            # entry at all -- a file is never held out twice.
        if (
            held
            and str((entry or {}).get("last_error", "")).startswith(_BATCH_REQUEST_ERROR)
            and int((entry or {}).get("failures", 0)) < threshold  # not set aside
        ):
            ctx.request_error_waiting.add(raw.ref)
        if not held:
            ni_entry = ni_ledger.get(raw.ref)
            if ni_entry is not None and ni_entry.get("hash") == stuck_content_hash(raw):
                ctx.never_ingest_held_out_files.append(
                    {"ref": raw.ref, "detail": ni_entry.get("detail")}
                )
                log.info(
                    "librarian-never-ingest-holdout: holding %s out of this "
                    "run's intake window — refused by design on every run "
                    "(%s); never counted as stuck, never deleted (issues "
                    "athenaeum#2363, athenaeum#1322)",
                    raw.ref,
                    ni_entry.get("detail") or "never-ingest",
                )
                n_never_ingest += 1
                held = True
        if not held:
            kept.append(raw)
    if n_stuck or n_backoff or n_never_ingest:
        log.info(
            "Intake window: held %d stuck + %d in-backoff + %d never-ingest "
            "raw file(s) out of selection so they cannot consume slots "
            "(issues athenaeum#1322, athenaeum#2363)",
            n_stuck,
            n_backoff,
            n_never_ingest,
        )
    ctx.raw_files = kept
    return (n_stuck, n_backoff, n_never_ingest)


def hold_out_privacy(ctx: Any) -> int:
    """Leave out the notes held for privacy about which nothing has changed (athenaeum#4002).

    They stay in ``raw/`` and cost no model call. Each is reported again as held, with the
    command that settles it. How many there were.
    """
    if ctx.dry_run or not ctx.raw_files:
        return 0
    store = _storage.facade_for(ctx.knowledge_root, ctx.config)
    memory = privacy_decide.held_memory(store, ctx.config)
    if not memory:
        return 0
    kept: list[RawFile] = []
    for raw in ctx.raw_files:
        before = memory.held(raw.ref, functools.partial(_storage.read_file, raw.path))
        if before is None:
            kept.append(raw)
            continue
        ctx.privacy_held_files.append(raw.ref)
        log.info("librarian-privacy-hold: %s waits; nothing about it has changed", raw.ref)
        for page, held in before:
            _storage.record_hold(page, held, writer="librarian", cache_dir=ctx.cache_dir)
    ctx.raw_files = kept
    return len(ctx.privacy_held_files)


def note_privacy_hold(
    ctx: Any,
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    *,
    written: bool = False,
) -> None:
    """Record that a page of *raw* was held for privacy.

    It is left alone until something that decides about it changes
    (:func:`hold_out_privacy`). When nobody answered the question about its values, or
    something the check needs could not be read, see :func:`wait_for_privacy`. *written*:
    another page of the note was.
    """
    store = _storage.facade_for(ctx.knowledge_root, ctx.config)
    kept = privacy_decide.remember_held(
        privacy_decide.held_memory(store, ctx.config),
        subject=raw.ref,
        digest=raw.read_hash,
    )
    if kept:
        stuck_ledger_mod.forget_failures(ledger, raw.ref)
    else:
        wait_for_privacy(ctx, ledger, raw, written=written)


def wait_for_privacy(
    ctx: Any, ledger: dict[str, dict[str, Any]], raw: Any, *, written: bool
) -> None:
    """Let *raw* wait as after a batch request error: longer each time, less than a day.

    That is never counted as a failure, unless another page of the note was *written*. That
    page gets the note again on each try, so the note has as many as any that fails.
    """
    entry = ledger.get(raw.ref)
    digest = stuck_content_hash(raw)
    earlier = entry if isinstance(entry, dict) and entry.get("hash") == digest else {}
    # Read now: the call below changes the entry in place.
    failures, waits = int(earlier.get("failures", 0)), int(earlier.get("waits", 0))
    crossed = record_stuck_failure(
        ledger,
        raw,
        error="HeldPublicWrite",
        action="privacy decision",
        threshold=librarian_stuck_file_threshold(ctx.config) if written else sys.maxsize,
        now=ctx.now,
        error_detail="the values on its page could not be decided about this time",
    )
    if not written:
        ledger[raw.ref] |= {"failures": failures, "waits": waits + 1}
    elif crossed is not None:
        surface_newly_stuck(ctx, raw, crossed)


def record_batch_holds(ctx: Any, held: Mapping[str, Any]) -> None:
    """:func:`note_privacy_hold` for the notes a batch kept (``BatchRunResult.privacy_held``),
    which it has let the record of holds know about itself."""
    ledger_wiki = wiki_res_or_none(ctx)
    if ctx.dry_run or not held or ledger_wiki is None:
        return
    ledger = load_stuck_ledger(*ledger_wiki)
    for ref, note in held.items():
        if note.remembered:
            stuck_ledger_mod.forget_failures(ledger, ref)
        elif note.waits:
            wait_for_privacy(ctx, ledger, note.raw, written=note.written)
    write_stuck_ledger(ledger_wiki.store, ledger, config=ctx.config, location=ledger_wiki.location)


def log_only_held_files(ctx: Any) -> bool:
    """Say how many files are on hold, and until when, on a run that found no other.

    athenaeum#4375. ``False``, with nothing logged, when no file is held.
    """
    waiting = len(ctx.backoff_skipped_files)
    stuck = len(ctx.stuck_files)
    refused = len(ctx.never_ingest_held_out_files)
    private = len(ctx.privacy_held_files)
    if not waiting + stuck + refused + private:
        return False
    parts = []
    if waiting:
        when = sorted(ctx.held_until)
        until = "later"
        if when:
            until = f"at the first run after {when[0]}"
            if when[-1] != when[0]:
                until += f" (the last of them after {when[-1]})"
        parts.append(f"{waiting} failed before and will be tried again {until}")
    if stuck:
        parts.append(f"{stuck} failed too many times and will not be tried again until edited")
    if refused:
        parts.append(f"{refused} matched a never-ingest rule and will not be compiled")
    if private:
        parts.append(
            f"{private} held for privacy ('athenaeum privacy holds' lists them) and will be "
            "tried again when something that decides about them changes"
        )
    log.info(
        "Nothing compiled: %d raw file(s) found, all on hold. %s.",
        waiting + stuck + refused + private,
        "; ".join(parts),
    )
    return True


def rekey_content_records(
    store: _storage.StorageFacade,
    rewrites: "list[raw_screening.RawRewrite]",
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Carry records keyed on a raw file's content across a screening rewrite (athenaeum#3178).

    The stuck-file ledger, the bound-violation ledger and the never-ingest
    holdout ledger each store a hash of the file's content (or, for the byte
    bound, of its size and mtime). A rewrite changes both, which would read as a
    new file and reset a failure count; each entry that matched the old content
    is moved to the new one. Nothing else about an entry changes.
    """
    from types import SimpleNamespace

    if not rewrites:
        return

    def _fp_hash(fingerprint: str) -> str:
        return hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]

    stuck = load_stuck_ledger(store, location)
    quarantine = load_quarantine_candidates(store, location=location)
    holdouts = load_never_ingest_holdouts(store, location)
    changed = {"stuck": False, "quarantine": False, "holdout": False}
    for rw in rewrites:
        old_hash = stuck_content_hash(SimpleNamespace(content=rw.old_text))
        new_hash = stuck_content_hash(SimpleNamespace(content=rw.new_text))
        for name, ledger, hashes in (
            ("stuck", stuck, {old_hash: new_hash}),
            ("holdout", holdouts, {old_hash: new_hash}),
            (
                "quarantine",
                quarantine,
                {
                    old_hash: new_hash,
                    _fp_hash(rw.old_fingerprint): _fp_hash(rw.new_fingerprint),
                },
            ),
        ):
            entry = ledger.get(rw.ref)
            if isinstance(entry, dict) and entry.get("hash") in hashes:
                entry["hash"] = hashes[entry["hash"]]
                changed[name] = True
    if changed["stuck"]:
        write_stuck_ledger(store, stuck, config=config, location=location)
    if changed["quarantine"]:
        write_quarantine_candidates(store, quarantine, config=config, location=location)
    if changed["holdout"]:
        write_never_ingest_holdouts(store, holdouts, config=config, location=location)
