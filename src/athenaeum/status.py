# SPDX-License-Identifier: Apache-2.0
"""Athenaeum status — read-only snapshot of a knowledge base, L4 domain/pipeline.

Contract: computes a point-in-time :class:`StatusInfo` snapshot (raw-intake
backlog, entity counts, pending-question count, oversized-page scan, drain
ETA advisory, schema-fragment attribution) by READING the knowledge
directory and git log — it never mutates anything. Factoring rule: any
check here must stay side-effect-free and cheap enough to run between
librarian runs (it backs both the ``athenaeum status`` CLI command and the
MCP status surface); a check that needs to WRITE (e.g. actually retiring a
stale page, actually running a drain) belongs in the module that owns that
mutation (``retire.py``, ``athenaeum.drain``), not here — this module may
only advise, never act.

SCC membership (L4 domain/pipeline). Issue athenaeum#545 hoisted ``discover_raw_files``
to the :mod:`athenaeum.intake` leaf, so ``status.py`` now imports it from
``intake`` (not ``librarian``) at TOP level, and its top-level
``athenaeum.tiers.schema_fragment_state`` import is a normal downward
dependency. ``status.py`` no longer imports ``librarian`` at all, so the former
librarian<->status cycle is GONE: ``librarian.py``'s function-local
``scan_page_sizes`` import is now a one-way edge.

``status.py`` formerly participated in a PRE-EXISTING residual SCC that athenaeum#545 did
NOT target (out of its named scope): ``{librarian, drain, status}``, because it
function-locally imported ``athenaeum.drain`` (backlog-drain advisor) while
``drain`` function-locally imports ``librarian`` and ``librarian`` function-
locally imports ``status`` (``scan_page_sizes``). Issue athenaeum#640 dissolved that
cycle by hoisting ``build_advisory`` DOWN to the :mod:`athenaeum.drain_advisor`
leaf: ``status.py`` now function-locally imports it from ``drain_advisor`` (a
low leaf that imports none of these three), so it no longer reaches up into the
``drain`` orchestrator. The full-graph SCC is now empty and
``tests/test_import_graph_acyclic.py`` pins the baseline at ``[]``.

Issue athenaeum#899's zero-yield counter reads :mod:`athenaeum.zero_yield` (a small L2
leaf that owns the persisted-state sidecar only) at TOP level rather than
reading it via ``librarian.py`` — the same "hoist the shared bit to a leaf
both sides import" shape as ``discover_raw_files`` above, and for the same
reason: ``status.py`` importing ``librarian.py`` would reopen the
``{librarian, drain, status}`` cycle this docstring just finished describing
the dissolution of.

Issue athenaeum#1283's consecutive-refusal counter reads
:mod:`athenaeum.run_summary_log` (a true L2 leaf per its OWN module
docstring's layering note — it imports only ``config``/``store`` and
explicitly never ``librarian``) at TOP level, for the identical reason: it is
already the leaf both ``librarian.py`` (the writer) and this module (a
reader) import, so no cycle opens. Verified against
``tests/test_import_graph_acyclic.py``, which walks function-local imports
too and pins the full-graph SCC baseline at ``[]`` — this module's existing
function-local imports of ``athenaeum.drain_advisor`` and
``athenaeum.verdicts`` a few lines down are NOT the same situation:
``drain_advisor``/``verdicts`` are deferred because eager-importing them
(or a module they transitively touch) would reopen a residual SCC; adding
``run_summary_log`` at the top does not, so it is not deferred.

Issue athenaeum#2536's page-recompile backlog reads
:mod:`athenaeum.page_recompile` at TOP level. That module is L4, the SAME
layer as this one, which ``tests/test_layer_boundary.py`` permits (an
importer's layer must be ``>=``, not ``>``, the imported module's), and it
imports nothing that reaches back here -- its own closure is
``config``/``models``/``footnote_markers``/``page_relations`` (``oversize_split``
was retired by issue athenaeum#2550; ``page_recompile`` no longer imports
it), none of which import ``status``, ``librarian`` or ``drain`` -- so the
dissolved ``{librarian, drain, status}`` cycle described above stays
dissolved. Pinned by ``tests/test_import_graph_acyclic.py``'s ``[]``
baseline.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from athenaeum import queue_file, storage
from athenaeum.clock import now_iso, parse_ts_utc
from athenaeum.config_core import resolve_cache_dir
from athenaeum.footnote_markers import unmarked_sentence_ratio
from athenaeum.hook_status import (
    read_latest_degradation,
    unresolved_vector_failures,
)
from athenaeum.intake import discover_raw_files
from athenaeum.intake_settings import resolve_drop_log
from athenaeum.models import non_mapping_block_body, parse_frontmatter
from athenaeum.page_recompile import (
    BlockedPage,
    CandidateScan,
    RecompileCandidate,
    classify_page_text,
    sort_candidates,
    unless_private,
)
from athenaeum.page_settings import (
    resolve_oversize_hard_ceiling_chars,
    resolve_page_size_threshold_chars,
    resolve_unmarked_sentence_max_ratio,
)
from athenaeum.request_context import current_caller
from athenaeum.run_bookkeeping import stuck_backoff_ends
from athenaeum.run_settings import librarian_stuck_file_backoff_base_seconds
from athenaeum.run_summary_log import read_latest_embedder_counts, read_refusal_streak
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    DirView,
    HistoryError,
    content_reader_for,
    dir_view,
    has_repository,
    load_config,
    load_schema_list,
    local,
    repository,
)
from athenaeum.stuck_ledger import (
    PAGE_CHANGED,
    held_stuck_summary,
    latest_failure,
    load_stuck_ledger,
    notes_waiting,
)
from athenaeum.tiers import schema_fragment_state
from athenaeum.zero_yield import load_state as load_zero_yield_state

# Issue athenaeum#1597 AC3: the entity phase's intake window is reported as
# starved (rather than merely a normal, non-actionable "0 slots used this
# run") when at least this fraction of the CURRENTLY discoverable raw-file
# backlog is permanently held by the stuck ledger. 355 of 358 ledger entries
# were escalated on the reference deployment (an ~0.99 ratio) — 0.9 catches
# that with room to spare while still requiring the backlog to be genuinely
# dominated by stuck entries, not just contain a few.
STUCK_BACKLOG_ALERT_RATIO = 0.9

log = logging.getLogger(__name__)


class StatusInfo(TypedDict):
    """Shape of the dict returned by :func:`status`.

    Public API — downstream tooling (dashboards, CI gates) can import this
    for type-checked access to the status payload. Keys are only ever ADDED
    here (never renamed/removed) so existing consumers stay valid.
    """

    raw_pending: int
    #: athenaeum#3293: dropped files left alone because ``access: drops:`` names nobody.
    held_drops: int
    #: ``None`` when no page was read and none ever measured (athenaeum#4255).
    entity_count: int | None
    entities_by_type: dict[str, int]
    last_commit_date: str
    last_commit_message: str
    #: ``None`` when the queue file cannot be read.
    pending_questions: int | None
    # Issue athenaeum#3372: the API dollar limits in force, as the display lines
    # ``doctor`` also prints (each says whether it is the shipped default).
    spend_limits: list[str]
    # Issue athenaeum#3407: the same two limits as structured fields,
    # ``{"per_run": {...}, "per_day": {...}}``, each ``amount`` (dollars or
    # ``None``), ``source`` and ``is_default``.
    spend_limit_fields: dict[str, dict[str, Any]]
    # Issue athenaeum#1988: count of `email-handle-no-match` corrections
    # currently parked (`_corrections_parked.json`), and the age in days of
    # the oldest one (``None`` when the store is empty/missing).
    corrections_parked: int
    corrections_parked_oldest_days: int | None
    # Issue athenaeum#1730: wiki pages whose share of prose sentences carrying no
    # inline ``[^src-N]`` footnote marker EXCEEDS
    # ``librarian.unmarked_sentence_max_ratio``, each an
    # ``(filename, unmarked, total)`` triple sorted worst-ratio-first. Warn
    # only — a compiled page is a source for the level above, so uncited prose
    # is a provenance gap worth showing, never a reason to refuse a page.
    pages_unmarked: list[tuple[str, int, int]]
    # athenaeum#4255: how many there are, whether the page names are listed, and
    # when the figures that need every page were measured.
    pages_unmarked_count: int | None
    # The pages whose ``related:`` names a page kept in a private place, and how many.
    # ``None`` when they were not looked for or could not be told.
    pages_naming_private: list[str] | None
    pages_naming_private_count: int | None
    pages_listed: bool
    corpus_measured_at: str | None
    # What the last measurement did not reach, as a sentence; ``None`` when it reached all.
    figures_not_reached: str | None
    #: The wiki lists and holds no page.
    no_pages: bool
    pages_skipped: int
    #: ``--scan`` found no page it could read, so nothing was measured.
    scan_failed: bool
    # Issue athenaeum#470: backlog-drain ETA advisory — a human sentence projecting
    # time-to-drain and naming the ``athenaeum drain`` remedy, or ``None`` when
    # the backlog is empty or its projected ETA is at/below
    # ``librarian.drain_warn_days``. Surfaces the same signal the end-of-run
    # WARNING emits, so status/MCP surfaces show it BETWEEN runs.
    drain_advisory: str | None
    # Issue athenaeum#567: live-vs-default state of each operator-tunable schema fragment,
    # as ``{filename: (sha256_hex, is_default)}`` from
    # :func:`athenaeum.tiers.schema_fragment_state`. Surfaces which fragment
    # bytes are in play between runs, the same attribution the run-summary line
    # records; a fragment matching its bundled default has ``is_default=True``.
    schema_fragments: dict[str, tuple[str, bool]]
    # Issue athenaeum#899: the persisted CONSECUTIVE zero-yield run count — how many
    # runs in a row, up to and including the most recently finalized one,
    # spent LLM calls, committed zero files, and made no progress against the
    # deferred set. ``0`` when the most recent run was not zero-yield (or no
    # run has ever finalized). Read directly from :mod:`athenaeum.zero_yield`'s
    # sidecar, the same persisted state the librarian finalize phase writes.
    zero_yield_consecutive: int
    # Issue athenaeum#1283: the persisted CONSECUTIVE athenaeum#1135 zero-progress-
    # refusal count — how many runs in a row, up to and including the most
    # recently finalized one, stopped early for a resource reason (budget/
    # deadline/spend-ceiling) and committed zero files. Deliberately a
    # SEPARATE counter from ``zero_yield_consecutive`` above, not merged into
    # it: the athenaeum#899 zero-yield predicate requires ``api_calls > 0`` (or
    # ``attempted_calls > 0``), which a spend-exhausted refusal that made
    # ZERO calls never satisfies — that gap is the whole reason this issue
    # exists. ``0`` when the most recent run was not a refusal (or no run has
    # ever finalized, or the ledger predates athenaeum#1283 and cannot speak to
    # it — see ``run_summary_log.refusal_in_record``). Read from the athenaeum#1102
    # run-summary ledger via ``run_summary_log.read_refusal_streak``, the
    # same durable record ``RunContext.emit_run_summary`` already writes —
    # no new state file.
    librarian_refusal_consecutive: int
    # Issue athenaeum#1283: the most recent refusal's detail dict
    # (``{"reason": <ctx.entity_exit_reason>, "files": 0}``), or ``None``
    # when ``librarian_refusal_consecutive`` is 0. Carried alongside the
    # count so a caller can name WHY (budget / deadline / spend-ceiling)
    # without a second ledger read.
    librarian_refusal_reason: dict[str, object] | None
    # Issue athenaeum#712: per-branch verdict-ledger duty cycle
    # (nights-in-wave / nights, target <=0.25 — reporting only, enforcing the
    # target is out of scope), or ``None`` when the ledger has never been
    # materialized (``librarian.verdict_ledger_enabled`` off, or a run has
    # never touched it) — the common case, and the ONLY case while the flag
    # is off, so status output is unaffected until an operator opts in.
    verdict_ledger_duty_cycle: dict[str, float] | None
    # Issue athenaeum#1279: the most recent run's raw-intake (C2) cluster-pass
    # embedder provenance — ``{"embed_chromadb": N, "embed_fallback": M,
    # "fallback_ratio": R, "as_of": ts}`` (``R`` is ``None`` when
    # ``N + M == 0``), or ``None`` when no run in the durable run-summary
    # ledger has ever recorded it (ledger predates this issue, or the
    # auto-memory phase has never run). This is the "legible to a lane"
    # fix athenaeum#1005 needed and could not get: which embedder produced
    # the vectors behind the CURRENT run's clusters, from a single read,
    # without re-deriving it from log prose. See
    # :func:`athenaeum.run_summary_log.read_latest_embedder_counts` for the
    # full contract and the documented probe-facing surface.
    embedder_provenance: dict[str, object] | None
    # Issue athenaeum#1279: a standing tally of the embedder distribution
    # recorded on ``raw/_librarian-clusters.jsonl``'s CURRENT rows (the
    # canonical cluster report — see :mod:`athenaeum.clusters`'s module
    # docstring), as ``{EMBEDDER_*: count}``, or ``None`` when the report
    # doesn't exist yet (no cluster pass has ever run). Complementary to
    # ``embedder_provenance`` above: this is a snapshot of the LAST written
    # report's standing state (per cluster, coarser), that field is a
    # per-run, per-FILE trend signal — together they answer both "what does
    # the corpus currently show" and "is this run's chromadb service
    # healthy".
    cluster_embedder_snapshot: dict[str, int] | None
    # Issue athenaeum#1597 AC3: set when the CURRENT raw-intake backlog
    # (``raw_pending`` above) is dominated by permanently-held stuck-ledger
    # entries — i.e. the entity phase's slot budget has nothing workable to
    # give a run, and that is invisible in ``raw_pending`` alone (a "308
    # pending" line reads as a normal backlog, not a stalled one). Shape:
    # ``{"considered": int, "held": int, "ratio": float, "dominant_error":
    # str, "dominant_error_count": int}``, or ``None`` when the backlog is
    # empty or the held fraction is below :data:`STUCK_BACKLOG_ALERT_RATIO`.
    # See :func:`athenaeum.stuck_ledger.held_stuck_summary` for the held
    # predicate — the SAME one :func:`athenaeum.run_bookkeeping.hold_out_unworkable_raw`
    # uses to exclude a file from the entity phase's intake window, so this
    # WARNING and that hold-out never disagree about which files are stuck.
    stuck_backlog_warning: dict[str, object] | None
    # Issue athenaeum#2763: the most recent compile failure still unresolved
    # (``stuck_ledger.latest_failure``: ref/failed_at/error/detail/
    # files_failing, and next_try_after while that file is held for a pause), or ``None``
    # when no pending raw file is failing.
    last_compile_failure: dict[str, Any] | None
    # athenaeum#4593: notes whose page somebody changed while the last run worked on it.
    notes_held_by_an_edit: int
    # Issue athenaeum#716: repair-debt instrumentation for the five-verdict
    # comparator's reversible-operation auto-apply loan (see
    # docs/design/conflict-resolution.md §15) — "reversible => auto" is a
    # loan, and this makes the inflow visible rather than assumed.
    # ``auto_applied_folds`` is a live count over the merge-provenance ledger
    # (``write_kind == "fold-into-existing"`` and ``auto_applied is True``) —
    # real today via the pre-existing T2 reasoning-tier auto-finalize path
    # even before this issue's own comparator-driven auto-fold executes a
    # write (see ``athenaeum.verdict_effects``'s module docstring for that
    # gap). ``unfold_direct`` / ``unfold_queued`` are the persisted
    # :mod:`athenaeum.unfold` outcome counters — both the numerator
    # (``unfold_queued``) and the denominator (``unfold_direct +
    # unfold_queued``) are present, not just ``unfold_queued_fraction``
    # (``None`` when zero unfolds have ever run, rather than a misleading
    # ``0.0``). Never ``None`` itself — always present, zeros when nothing
    # has happened yet, mirroring ``zero_yield_consecutive``'s own
    # always-a-real-count style rather than ``verdict_ledger_duty_cycle``'s
    # opt-in-gated ``None``.
    repair_debt: dict[str, object]
    # Issue athenaeum#1990: the five athenaeum#717 decision-queue budget figures
    # (:func:`athenaeum.decision_budget.budget_report`), or ``None`` on a
    # best-effort read failure (status must never break on this). See
    # that function's docstring for the shape.
    decision_budget: dict[str, object] | None
    # Issue athenaeum#2204: the most recently recorded shipped-hook
    # degradation event (no cached ANTHROPIC_API_KEY, the configured
    # backend's index has never been built, or a foreground step ran out of
    # its budget and was skipped) -- see :mod:`athenaeum.hook_status` for the
    # full shape (``{"ts", "hook", "event", "detail"}``). ``None`` when no
    # shipped hook has ever recorded one.
    hook_degradation: dict[str, object] | None
    # Issue athenaeum#2536: the oversized-page BACKLOG, as one dict, built
    # from the athenaeum#2534 candidate scan -- the chars-vocabulary view
    # (``librarian.page_size_threshold_chars`` /
    # ``librarian.oversize_hard_ceiling_chars``) that agrees with the split
    # machinery about which pages are oversized.
    # One key, so the whole block travels together through
    # ``athenaeum status --json`` (AC5). See
    # :func:`build_page_recompile_backlog` for the field-by-field contract,
    # including the three athenaeum#2525 fields that report ``None`` ("not
    # available") rather than a misleading ``0`` until the plan ledger and
    # the nightly phase exist (AC4).
    page_recompile: dict[str, object]
    # Issue athenaeum#2609: whether drop-ledger logging was on for the most
    # recently CONFIGURED state (read live via
    # :func:`athenaeum.intake_settings.resolve_drop_log`, not from a past run — the
    # off switch can change between runs and the live value is what a
    # reader deciding "do I need to check `athenaeum drops list`" cares
    # about).
    drop_log_enabled: bool
    # Issue athenaeum#2609: the most recent run's drop count, read from the
    # drop ledger itself (the newest row's ``run_id``, then every row
    # sharing it) rather than re-deriving from the run-summary ledger — the
    # SAME ledger ``athenaeum drops list`` reads, so this count and that
    # command's output can never disagree. ``None`` when the drop ledger is
    # empty (no run has ever recorded a drop) or drop logging has never
    # written to it, which reads identically to "nothing to report" — never
    # a misleading ``0`` for "drop logging is off" (see ``drop_log_enabled``
    # above for that distinction).
    recent_drop_count: int | None
    # Issue athenaeum#3169: one row per ``storage.routes`` rule -- ``rule``,
    # ``subject``, ``destination`` (``None`` when the rule discards) and ``in_git``
    # (the destination is inside a git repository, where an erasure does not reach
    # history). Empty without routes.
    storage_routes: list[dict[str, Any]]
    # Why ``storage_routes`` is empty when the rules could not be read (for example a
    # route that still names several destinations); ``None`` when they were read.
    storage_routes_error: str | None
    # Issue athenaeum#3179: the registered names of the sections an entity's vault
    # record can hold (``pii.RECORD_SECTIONS``).
    record_sections: list[str]
    # Issue athenaeum#3298: the break-glass grants in force (not expired, not revoked),
    # each ``id``, ``to``, ``store``, ``requester``, ``approver``, ``expires_at`` and
    # ``reason_ref``; never the reason text. Surfaces the emergency read access to the
    # store's owner. Empty when there is none.
    break_glass_grants: list[dict[str, Any]]
    # Issue athenaeum#3304: the ``access.contact_details`` choice as one line --
    # ``protect (routed to location '<name>')``, ``readable (left in place)``,
    # ``not chosen``, or ``invalid: <reason>``.
    contact_details: str
    # Issue athenaeum#3301: writers seen in a shared store and not yet accepted (``store_id``,
    # full ``fingerprint``, ``first_seen``, self-given and unverified ``label``,
    # ``introducer``), and the keys flagged as in use in two places (``store_id``,
    # ``fingerprint``, ``writer_seq``, ``at``). Both empty on an install that has seen none.
    new_writers: list[dict[str, Any]]
    writer_clone_flags: list[dict[str, Any]]
    # Stores this clone cannot evaluate (``store_id``, ``reason``): shallow history that
    # holds a removal. Shown as a warning; their writers are not listed as new.
    writer_refusals: list[dict[str, Any]]
    # A live process that holds the run lock with an old heartbeat, as one line, or
    # ``None``. It blocks every writing command until a person acts.
    run_lock_stuck: str | None


#: Printed for a :data:`StatusInfo` ``page_recompile`` field whose producer
#: does not exist yet (issue athenaeum#2536 AC4). A dedicated sentinel, not
#: ``0``: "no plan has ever been proposed because nothing can propose one"
#: and "the queue is empty" are different facts, and an operator reading a
#: starvation signal must not be shown the healthy-looking one.
PAGE_RECOMPILE_NOT_AVAILABLE = "not available"

#: The ``page_recompile`` fields that are not produced by the candidate
#: scan itself. Each is ``None`` in :data:`StatusInfo` and prints as
#: :data:`PAGE_RECOMPILE_NOT_AVAILABLE` when its producer has nothing to
#: say. Named here so the test that pins "never as zero" enumerates them
#: from the source of truth rather than from a second hand-maintained list.
#:
#: Issue athenaeum#2547 gave two of the three a producer, and athenaeum#2549
#: the third: ``plans_awaiting_approval``, ``nights_since_progress`` and
#: ``applied_last_7_days`` are all filled from the page-recompile ledger
#: whenever :func:`build_page_recompile_backlog` is given a *store* AND
#: that ledger exists. Every one of the three still reports ``None`` when it
#: does not -- "nothing has ever proposed (or applied) a plan" and "the
#: queue is empty (or nothing applied this week)" are different facts, and
#: only the first is a starvation signal (see
#: :func:`athenaeum.page_recompile_queue.plans_awaiting_approval`).
PAGE_RECOMPILE_PENDING_FIELDS = (
    "plans_awaiting_approval",
    "applied_last_7_days",
    "nights_since_progress",
)

class PageSizeWalk(NamedTuple):
    """The result of ONE walk of ``wiki/*.md`` (issue athenaeum#2536 AC3).

    ``pages_warn``/``pages_flag`` are the issue athenaeum#310 byte buckets
    (empty unless the caller passes byte thresholds; the nightly run's log
    warning is the only reader); ``recompile`` is the athenaeum#2534
    candidate scan. Both are produced
    from the same single read of each page -- the AC3 requirement is that
    status walk the wiki ONCE for page sizes, not that it report one
    vocabulary.
    """

    pages_warn: list[tuple[str, int]]
    pages_flag: list[tuple[str, int]]
    recompile: CandidateScan


def _clamped_flag_bytes(warn_bytes: int, flag_bytes: int) -> int:
    """``flag_bytes``, clamped up to ``warn_bytes`` when an inverted config
    would make the flag bucket no stricter than warn (issue athenaeum#310).
    Logs a single WARNING naming the misconfiguration when it clamps."""
    if flag_bytes <= warn_bytes:
        log.warning(
            "page_flag_bytes (%d) <= page_warn_bytes (%d): flag threshold "
            "clamped up to warn; fix librarian.page_flag_bytes / "
            "page_warn_bytes so flag > warn",
            flag_bytes,
            warn_bytes,
        )
        return max(flag_bytes, warn_bytes)
    return flag_bytes


def scan_page_backlog(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    warn_bytes: int | None = None,
    flag_bytes: int | None = None,
    threshold_chars: int,
    ceiling_chars: int,
    pages: PageTexts | None = None,
    config: dict[str, Any] | None = None,
) -> PageSizeWalk:
    """ONE walk of ``wiki/*.md`` producing BOTH page-size reports (issue
    athenaeum#2536 AC3).

    Status previously would have needed two walks to show both vocabularies
    -- the byte buckets and
    :func:`athenaeum.page_recompile.find_recompile_candidates`'s chars-based
    candidate scan -- each re-reading every page. This reads each page
    exactly once and feeds the SAME text to both classifiers:

    * the byte buckets, inline (they are four lines, and their population is
      narrower: entity pages only, i.e. frontmatter carrying a ``name``);
    * the candidate scan, via
      :func:`athenaeum.page_recompile.classify_page_text` -- the predicates
      extracted from that module's own loop body, so the two surfaces can
      never drift about what "oversized", "blocked" or "inactive" means.

    Ordering of ``recompile.candidates`` is
    :func:`athenaeum.page_recompile.sort_candidates`, identical to the
    standalone scan's.
    """
    wiki_dir = store.directory("wiki", location=location)
    bucket_bytes = warn_bytes is not None and flag_bytes is not None
    if warn_bytes is not None and flag_bytes is not None:
        flag_bytes = _clamped_flag_bytes(warn_bytes, flag_bytes)
    pages_warn: list[tuple[str, int]] = []
    pages_flag: list[tuple[str, int]] = []
    candidates: list[RecompileCandidate] = []
    blocked: list[BlockedPage] = []
    if pages is None:
        pages = _top_level_page_text(store, location=location)
    for page_name, text in pages:
        fpath = wiki_dir / page_name
        if text is None:
            # The candidate scan REPORTS an unreadable page (athenaeum#2534
            # AC2) where the byte buckets silently skip it; preserve both
            # behaviours rather than quietly changing either.
            blocked.append(BlockedPage(path=fpath, uid="", reason="unreadable"))
            continue
        meta, _body = parse_frontmatter(text)
        if bucket_bytes and isinstance(meta, dict) and meta.get("name"):
            assert warn_bytes is not None and flag_bytes is not None
            size = len(text.encode("utf-8"))
            if size > flag_bytes:
                pages_flag.append((fpath.name, size))
            elif size > warn_bytes:
                pages_warn.append((fpath.name, size))
        outcome = classify_page_text(
            fpath, text, threshold=threshold_chars, ceiling=ceiling_chars
        )
        if config is not None:
            outcome = unless_private(outcome, text, store, config, location=location)
        if isinstance(outcome, RecompileCandidate):
            candidates.append(outcome)
        elif isinstance(outcome, BlockedPage):
            blocked.append(outcome)
    pages_warn.sort(key=lambda item: item[1], reverse=True)
    pages_flag.sort(key=lambda item: item[1], reverse=True)
    return PageSizeWalk(
        pages_warn,
        pages_flag,
        CandidateScan(candidates=sort_candidates(candidates), blocked=tuple(blocked)),
    )


def build_page_recompile_backlog(
    scan: CandidateScan,
    *,
    threshold_chars: int,
    ceiling_chars: int,
    store: storage.StorageFacade | None = None,
    location: str | None = None,
) -> dict[str, object]:
    """The issue athenaeum#2536 backlog block, as one JSON-native dict.

    Fields:

    * ``threshold_chars`` / ``ceiling_chars`` -- the resolved
      ``librarian.page_size_threshold_chars`` and
      ``librarian.oversize_hard_ceiling_chars`` the counts below were
      measured against, carried WITH the counts so a reader never has to
      guess which thresholds produced them (AC1).
    * ``backlog`` -- candidates: active pages flagged ``needs_split: true``
      OR over the threshold.
    * ``flagged`` / ``over_ceiling`` -- subsets of ``backlog``, NOT disjoint:
      a flagged page over the ceiling counts in both (AC2 states exactly
      this case).
    * ``blocked`` / ``blocked_by_reason`` -- pages the pass cannot act on,
      with a count per reason (AC1).
    * the :data:`PAGE_RECOMPILE_PENDING_FIELDS`, which the candidate scan
      cannot produce. With *store* given (issues athenaeum#2547 AC9,
      athenaeum#2549 AC6), ``plans_awaiting_approval``, ``nights_since_progress``
      and ``applied_last_7_days`` are all read off the page-recompile
      ledger; each stays ``None`` when that ledger has nothing to say.
      Without *store* all three are ``None``, which is what every
      pre-athenaeum#2547 caller gets.
    * ``pages`` / ``blocked_pages`` -- the page NAMES behind the counts.
      :func:`format_status` prints them only under its ``verbose`` flag
      (AC7); they live in the dict because ``--json`` is a deliberate
      machine read, and because a verbose render must not require a second
      scan to name what the first one counted.
    """
    blocked_by_reason: dict[str, int] = {}
    for page in scan.blocked:
        blocked_by_reason[page.reason] = blocked_by_reason.get(page.reason, 0) + 1
    block: dict[str, object] = {
        "threshold_chars": threshold_chars,
        "ceiling_chars": ceiling_chars,
        "backlog": len(scan.candidates),
        "flagged": sum(1 for c in scan.candidates if c.flagged),
        "over_ceiling": sum(1 for c in scan.candidates if c.over_ceiling),
        "blocked": len(scan.blocked),
        "blocked_by_reason": blocked_by_reason,
        "pages": [
            {
                "name": c.path.name,
                "chars": c.chars,
                "flagged": c.flagged,
                "over_ceiling": c.over_ceiling,
            }
            for c in scan.candidates
        ],
        "blocked_pages": [
            {"name": b.path.name, "reason": b.reason} for b in scan.blocked
        ],
    }
    for field in PAGE_RECOMPILE_PENDING_FIELDS:
        block[field] = None
    if store is not None:
        # Issue athenaeum#2547 AC9. Wrapped: the backlog block is a status
        # read, and a torn or unreadable ledger must degrade to "not
        # available" rather than break `athenaeum status`.
        try:
            from athenaeum.page_recompile_queue import (
                applied_last_7_days,
                nights_since_progress,
                plans_awaiting_approval,
            )

            block["plans_awaiting_approval"] = plans_awaiting_approval(
                store, location=location
            )
            block["nights_since_progress"] = nights_since_progress(store, location=location)
            block["applied_last_7_days"] = applied_last_7_days(store, location=location)
        except Exception as exc:  # noqa: BLE001 - status must never raise
            log.debug("page-recompile queue counts unavailable: %s", exc)
    return block


def scan_unmarked_sentences(
    store: storage.StorageFacade,
    max_ratio: float,
    *,
    location: str | None = None,
    pages: PageTexts | None = None,
) -> list[tuple[str, int, int]]:
    """Wiki pages whose uncited-prose ratio exceeds *max_ratio* (issue athenaeum#1730).

    Returns ``(filename, unmarked, total)`` triples, worst ratio first, for
    every entity page over the threshold. Deterministic: the count comes from
    :func:`athenaeum.footnote_markers.unmarked_sentence_ratio`, the same
    segmentation the compile step uses when it stamps markers on, so a page
    written by the compile scores zero unmarked sentences rather than
    disagreeing with its own writer.

    Warn-only and side-effect-free, this
    module may advise, never act (see the module docstring). A page with no
    prose sentences at all is never flagged: nothing to cite is not the same
    condition as cited nothing.
    """
    wiki_dir = store.directory("wiki", location=location)
    out: list[tuple[str, int, int]] = []
    if pages is None:
        pages = _top_level_page_text(store, location=location)
    for page_name, text in pages:
        fpath = wiki_dir / page_name
        if text is None:
            continue
        meta, body = parse_frontmatter(text)
        if not meta or not meta.get("name"):
            continue
        coverage = unmarked_sentence_ratio(body)
        if coverage.total and coverage.ratio > max_ratio:
            out.append((fpath.name, coverage.unmarked, coverage.total))
    out.sort(key=lambda item: (item[1] / item[2], item[1]), reverse=True)
    return out


#: ``(file name, text)`` of each top-level page; ``None`` text for an unreadable one.
PageTexts = list[tuple[str, "str | None"]]


class OutOfTime(Exception):
    """A walk over the pages reached the time it has to stop at (athenaeum#4592)."""


class WikiPages(PageTexts):
    """The pages of one read, for every figure that needs them all. With *stop*, a
    ``time.monotonic`` value, going over them past it raises :class:`OutOfTime`."""

    def __init__(self, rows: Iterable[tuple[str, str | None]] = (), stop: float | None = None):
        super().__init__(rows)
        self.stop = stop
        #: When the read began: of two measurements the one that began later is newer.
        self.began = time.time()
        self._texts: dict[str, str | None] | None = None

    @staticmethod
    def in_time(stop: float | None) -> None:
        if stop is not None and time.monotonic() >= stop:
            raise OutOfTime

    def __iter__(self) -> Iterator[tuple[str, str | None]]:
        for row in super().__iter__():
            self.in_time(self.stop)
            yield row

    def text(self, name: str) -> str | None:
        """The text of the page *name*; ``None`` when it was not read."""
        self.in_time(self.stop)
        if self._texts is None:
            self._texts = dict(super().__iter__())
        return self._texts.get(name)


def _top_level_page_text(
    store: storage.StorageFacade, *, location: str | None = None, stop: float | None = None
) -> WikiPages:
    """Every page directly inside the store's wiki (no sub-directories), read once.

    One directory view serves the whole walk: building one per page cost more than
    the reads (athenaeum#4255). Past *stop* it raises :class:`OutOfTime`.
    """
    wiki_dir = store.directory("wiki", location=location)
    try:
        if not dir_view(wiki_dir).present():
            return WikiPages()
        door = dir_view(wiki_dir).pages
        names = sorted(m.key.name for m in door.list() if "/" not in m.key.name)
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except OSError as exc:  # closed to reading for now: nothing to measure
        log.warning("status: the wiki could not be listed (%s)", type(exc).__name__)
        return WikiPages()
    found = WikiPages(stop=stop)
    gone = []
    for name in names:
        WikiPages.in_time(stop)
        try:
            data = door.read(name)
            if data is None:
                gone.append(name)
            else:
                found.append((name, data.decode("utf-8")))
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            found.append((name, None))
    # A page removed since the list was made is no page. A wiki that shows none at all now is
    # one that went away, such as an unmounted volume: then they count as unread.
    if gone and not wiki_page_names(dir_view(wiki_dir)):
        found.extend((name, None) for name in gone)
    return found


@dataclass(frozen=True)
class CorpusScan:
    """The figures that need every page, from one read of each."""

    #: ``None`` when no page was read and none ever measured (athenaeum#4255).
    entity_count: int | None
    entities_by_type: dict[str, int]
    recompile: CandidateScan
    pages_unmarked: list[tuple[str, int, int]]
    unread: int
    #: Pages left out because their front matter cannot be read.
    skipped: int = 0
    #: Whether any page could be read. A wiki that is missing, empty in its place or
    #: closed to reading measures nothing: it is not a wiki of no pages.
    measurable: bool = True
    #: ``None`` when it could not be told.
    naming_private: list[str] | None = None
    #: See :func:`_kept_elsewhere`; ``None`` when it could not be told.
    kept_elsewhere: dict[str, Any] | None = None
    #: See :attr:`WikiPages.began`.
    began: float = 0.0


def _usable_front_matter(text: str) -> bool:
    try:
        return non_mapping_block_body(text) is None
    except Exception:  # noqa: BLE001 - one page's text, whatever it raises
        return False


def wiki_page_names(view: DirView) -> list[str] | None:
    """The top-level pages of the wiki *view*; ``None`` when it is missing or cannot be
    listed, which is not the same as a wiki with no page."""
    try:
        if not view.present():
            return None
        return sorted(m.key.name for m in view.pages.list() if "/" not in m.key.name)
    except (OSError, local.LocalRefusal, BackendKeyError):
        return None


def wiki_pages_read(view: DirView, names: list[str]) -> int:
    """How many of *names* can be read. A refused page is one that cannot."""
    count = 0
    for name in names:
        try:
            count += view.pages.read(name) is not None
        except (OSError, local.LocalRefusal, BackendKeyError):
            continue
    return count


def _pages_naming_private(
    store: storage.StorageFacade, config: dict[str, Any], pages: PageTexts
) -> list[str] | None:
    """The *pages* with a row in ``related:`` for a page that is in a private place.

    An earlier version listed such sub-pages on their parent, and nothing removes the rows.
    ``None`` when a private place could not be asked.
    """
    own: set[str] = set()
    named: dict[str, set[str]] = {}
    for name, text in pages:
        meta = parse_frontmatter(text)[0] if text is not None else {}
        own.add(str(meta.get("uid") or ""))
        rows = meta.get("related")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("uid"):
                named.setdefault(str(row["uid"]), set()).add(name)
    found: set[str] = set()
    try:
        for uid in named.keys() - own:
            if storage.private_page_with(store, config, uid) is not None:
                found |= named[uid]
    except (OSError, ValueError, local.LocalRefusal, storage.ReadOnlySurfaceError) as exc:
        log.warning(
            "status: the pages that name a page in a private place were not counted (%s)",
            type(exc).__name__,
        )
        return None
    return sorted(found)


def _kept_elsewhere(
    store: storage.StorageFacade, config: dict[str, Any], read: WikiPages
) -> dict[str, Any] | None:
    """How many files of the wiki a setting keeps in another location, and under which
    settings that was counted. ``None`` when it could not be told."""
    from athenaeum.storage_move import pages_kept_elsewhere, settings_of_kept_pages

    try:
        found = pages_kept_elsewhere(config, store, read.text)
        rows = [[what, to, count] for (what, to), count in sorted(found.pages.items())]
        otherwise = Counter((kind, to) for _name, kind, to in found.otherwise)
        return {
            "settings": settings_of_kept_pages(config),
            "pages": rows,
            "otherwise": [[kind, to, count] for (kind, to), count in sorted(otherwise.items())],
            "unread": found.unread,
        }
    except (
        OSError,
        ValueError,
        local.LocalRefusal,
        storage.BackendError,
        storage.ReadOnlySurfaceError,
    ) as exc:
        log.warning(
            "status: the pages that belong in another location were not counted (%s)",
            type(exc).__name__,
        )
        return None


def scan_corpus(
    store: storage.StorageFacade, config: dict[str, Any], read: WikiPages | None = None
) -> CorpusScan:
    """Count the entities, the recompile backlog and the uncited pages in one walk, over the
    pages in *read* when they were read before."""
    if read is None:
        read = _top_level_page_text(store)
    measurable = any(text is not None for _name, text in read)
    pages = WikiPages(
        ((n, t) for n, t in read if t is None or _usable_front_matter(t)), read.stop
    )
    by_type: dict[str, int] = {}
    count = 0
    for _name, text in pages:
        if text is None:
            continue
        meta, _ = parse_frontmatter(text)
        if not meta or not meta.get("name"):
            continue
        count += 1
        # ``type`` is str in practice (parse_frontmatter coerces the identity
        # fields); cast keeps the permissive dict key the walk always had
        etype = meta.get("type", "unknown")
        etype = etype if isinstance(etype, str) else "other"
        by_type[etype] = by_type.get(etype, 0) + 1
    walk = scan_page_backlog(
        store,
        threshold_chars=resolve_page_size_threshold_chars(config),
        ceiling_chars=resolve_oversize_hard_ceiling_chars(config),
        pages=pages,
        config=config,
    )
    unmarked = scan_unmarked_sentences(
        store, resolve_unmarked_sentence_max_ratio(config), pages=pages
    )
    unread = sum(1 for _name, text in pages if text is None)
    return CorpusScan(
        count,
        by_type,
        walk.recompile,
        unmarked,
        unread,
        len(read) - len(pages),
        measurable,
        _pages_naming_private(store, config, pages),
        _kept_elsewhere(store, config, read),
        read.began,
    )


#: Figures kept between runs. Counts only: a page name would outlive its page.
_KEPT_BACKLOG = (
    "threshold_chars",
    "ceiling_chars",
    "backlog",
    "flagged",
    "over_ceiling",
    "blocked",
    "blocked_by_reason",
)


def _figures_state(wiki: Path, suffix: str = "") -> local.State:
    key = hashlib.sha256(str(local.probe(wiki).resolved).encode("utf-8")).hexdigest()[:16]
    return local.state("status_corpus", key=key + suffix)


def _may_keep() -> bool:
    """Whether this caller sees the whole wiki, so its figures may be kept."""
    caller = current_caller()
    return caller is not None and caller.system_name in ("cli", "hook", "librarian", "scheduled")


def figure_age(at: str) -> str:
    """``"3 h ago"`` for a kept time, or ``"time unknown"`` for an empty, unreadable
    or future one."""
    when = parse_ts_utc(at) if at else None
    if when is None:
        return "time unknown"
    hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
    if hours < 0:
        return "time unknown"
    return f"{hours:.0f} h ago" if hours >= 1 else "under an hour ago"


def figure_is_stale(at: str, hours: int = 24) -> bool:
    age = figure_age(at)
    return age == "time unknown" or (age.endswith(" h ago") and int(age.split()[0]) >= hours)


def refresh_attempted(wiki: Path) -> bool:
    """Whether a measurement that did not save everything began within the last day."""
    try:
        stored = _figures_state(wiki, "-attempt").get()
        value = stored.value if stored is not None else None
        return isinstance(value, dict) and not figure_is_stale(str(value["at"]))
    except (OSError, ValueError, TypeError, KeyError, RecursionError, local.LocalRefusal):
        return False


def unreached_figures(wiki: Path) -> list[str]:
    """The figures the last measurement around a ``run`` or ``ingest`` did not reach before
    its limit, in the order the next one takes them (athenaeum#4592). Not one that was
    measured since."""

    def measured(name: str) -> str:
        if name == CORPUS_FIGURES:
            return corpus_figures_age(wiki)[0]
        kept = kept_check_figure(wiki, name)
        return "" if kept is None else kept[2]

    try:
        stored = _figures_state(wiki, "-attempt").get()
        value = stored.value if stored is not None else None
        names = value.get("unreached") if isinstance(value, dict) else None
        if not isinstance(value, dict) or not isinstance(names, list):
            return []
        return [name for name in map(str, names) if measured(name) < str(value["at"])]
    except (OSError, ValueError, KeyError, RecursionError, local.LocalRefusal):
        return []


def _unreached_line(wiki: Path) -> str | None:
    """Which figures are old because the last measurement stopped at its limit, and how old."""
    said = []
    for name in unreached_figures(wiki):
        if name == CORPUS_FIGURES:
            at, label = corpus_figures_age(wiki)[0], "page figures"
        else:
            kept = kept_check_figure(wiki, name)
            at, label = "" if kept is None else kept[2], f"{name} of `athenaeum doctor`"
        said.append(f"{label} ({figure_age(at) if at else 'never measured'})")
    if not said:
        return None
    return (
        f"Not reached by the last measurement, which stopped at its time limit: {', '.join(said)}. "
        "The next run begins with them; `athenaeum status --scan` and `athenaeum doctor --scan` "
        "have no limit."
    )


def record_refresh_attempt(wiki: Path, unreached: Sequence[str] = ()) -> bool:
    """Record that a measurement begins, or that it stopped before *unreached*; ``False``
    when that cannot be saved."""
    value: dict[str, Any] = {"at": now_iso()}
    if unreached:
        value["unreached"] = list(unreached)
    try:
        _figures_state(wiki, "-attempt").put(value, expect=local.ANY)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.debug("status: measurement attempt not recorded (%s)", type(exc).__name__)
        return False
    return True


def clear_refresh_attempt(wiki: Path) -> None:
    try:
        _figures_state(wiki, "-attempt").delete()
    except (OSError, local.LocalRefusal) as exc:
        log.debug("status: measurement attempt not cleared (%s)", type(exc).__name__)


#: The name of the figures :func:`refresh_corpus_figures` keeps, beside those of the checks.
CORPUS_FIGURES = "corpus"


def _put_newer(state: local.State, value: dict[str, Any], began: float) -> None:
    """Keep *value*, of a measurement that began at *began*, unless one that began later is
    kept: two can run at a time (athenaeum#4592). A time to come is no time."""
    for _ in range(5):
        expect: Any = None
        try:
            stored = state.get()
        except (ValueError, RecursionError):  # damaged: replaced
            stored, expect = None, local.ANY
        if stored is not None:
            expect = stored.version
            other = stored.value.get("began") if isinstance(stored.value, dict) else None
            if isinstance(other, (int, float)) and began < other <= time.time():
                return
        try:
            state.put({**value, "began": began}, expect=expect)
            return
        except local.VersionConflict:
            continue  # another one was kept meanwhile: look at it
    log.debug("status: figures not kept, others were kept each time")


def keep_check_figure(
    wiki: Path, name: str, status: str, detail: str, began: float | None = None
) -> None:
    """Keep the outcome of a ``doctor`` check that read every page (athenaeum#4255).

    *detail* must hold counts only. *began* is when the pages were read, now by default.
    """
    if not _may_keep():
        return
    value = {"measured_at": now_iso(), "status": status, "detail": detail}
    try:
        _put_newer(
            _figures_state(wiki, f"-{name}"), value, time.time() if began is None else began
        )
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.debug("doctor: figure not kept (%s)", type(exc).__name__)


def kept_check_figure(wiki: Path, name: str) -> tuple[str, str, str] | None:
    """``(status, detail, measured at)`` of the last measurement of check *name*."""
    try:
        stored = _figures_state(wiki, f"-{name}").get()
        value = stored.value if stored is not None else None
        if not isinstance(value, dict):
            return None
        return str(value["status"]), str(value["detail"]), str(value["measured_at"])
    except (OSError, ValueError, TypeError, KeyError, RecursionError, local.LocalRefusal):
        return None


def _known_types(wiki: Path) -> frozenset[str]:
    """The entity types of the schema: only these are written to the kept file, so no
    text taken from a page is."""
    from athenaeum.schemas import KNOWN_TYPES

    declared: list[str] = []
    try:
        reader = content_reader_for(wiki.parent, load_config(wiki.parent))
        declared = load_schema_list(reader, wiki / "_schema", "types.md")
    except Exception as exc:  # noqa: BLE001 - the built-in types then decide
        log.debug("status: declared types not read (%s)", type(exc).__name__)
    return KNOWN_TYPES | frozenset(declared) | {"unknown"}


def _keep_figures(
    wiki: Path, scan: CorpusScan, block: dict[str, object], seconds: float = 0.0
) -> None:
    """Save *scan*'s counts for the next ``status``, when this caller read them all."""
    if scan.unread or not scan.measurable or not _may_keep():
        return
    known = _known_types(wiki)
    by_type: dict[str, int] = {}
    for name, count in scan.entities_by_type.items():
        key = name if name in known else "other"
        by_type[key] = by_type.get(key, 0) + count
    value = {
        "measured_at": now_iso(),
        "entity_count": scan.entity_count,
        "entities_by_type": by_type,
        "pages_skipped": scan.skipped,
        "seconds": round(seconds, 1),
        "page_recompile": {key: block[key] for key in _KEPT_BACKLOG},
        "pages_unmarked_count": len(scan.pages_unmarked),
        "pages_naming_private_count": (
            None if scan.naming_private is None else len(scan.naming_private)
        ),
        "kept_elsewhere": scan.kept_elsewhere,
    }
    try:
        _put_newer(_figures_state(wiki), value, scan.began)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.debug("status: corpus figures not kept (%s)", type(exc).__name__)


def _kept_figures(wiki: Path) -> dict[str, Any] | None:
    """The counts of the last measurement, or ``None`` when there is none to use."""
    try:
        stored = _figures_state(wiki).get()
        value = stored.value if stored is not None else None
        if not isinstance(value, dict):
            return None
        if not set(_KEPT_BACKLOG) <= set(value["page_recompile"]):
            return None
        return {
            "measured_at": str(value["measured_at"]),
            "entity_count": int(value["entity_count"]),
            "entities_by_type": dict(value["entities_by_type"]),
            "page_recompile": dict(value["page_recompile"]),
            "pages_unmarked_count": int(value["pages_unmarked_count"]),
            # Not in figures an earlier version kept.
            "pages_naming_private_count": (
                None
                if value.get("pages_naming_private_count") is None
                else int(value["pages_naming_private_count"])
            ),
            "kept_elsewhere": value.get("kept_elsewhere"),
            "pages_skipped": int(value.get("pages_skipped", 0)),
            "seconds": float(value.get("seconds", 0.0)),
        }
    except (OSError, ValueError, TypeError, KeyError, RecursionError, local.LocalRefusal):
        return None


def kept_pages_elsewhere(
    wiki: Path, settings: str
) -> tuple[list[tuple[str, str, int]], list[tuple[str, str, int]], int, str] | None:
    """``([(what, location, files)], [(type written otherwise, location, files)], files that
    cannot be read, measured at)`` of the kept figures; ``None`` when there are none for
    these *settings*."""
    kept = _kept_figures(wiki)
    found = kept["kept_elsewhere"] if kept is not None else None
    if kept is None or not isinstance(found, dict) or found.get("settings") != settings:
        return None
    try:
        rows, otherwise = (
            [(str(what), str(to), int(count)) for what, to, count in found[key]]
            for key in ("pages", "otherwise")
        )
        return rows, otherwise, int(found["unread"]), kept["measured_at"]
    except (KeyError, TypeError, ValueError):
        return None


def corpus_figures_age(wiki: Path) -> tuple[str, float]:
    """``(measured at, seconds it took)`` of the kept figures; ``("", 0.0)`` with none."""
    kept = _kept_figures(wiki)
    return ("", 0.0) if kept is None else (kept["measured_at"], kept["seconds"])


def refresh_corpus_figures(
    store: storage.StorageFacade,
    wiki: Path,
    read: WikiPages | None = None,
    started: float | None = None,
) -> None:
    """Measure the corpus figures and keep them. *read* are the pages when the caller has
    read them, which it began at *started*."""
    config = load_config(wiki.parent)
    if started is None:
        started = time.monotonic()
    scan = scan_corpus(store, config, read)
    block = build_page_recompile_backlog(
        scan.recompile,
        threshold_chars=resolve_page_size_threshold_chars(config),
        ceiling_chars=resolve_oversize_hard_ceiling_chars(config),
    )
    _keep_figures(wiki, scan, block, time.monotonic() - started)


def _record_section_names() -> list[str]:
    try:
        from athenaeum.pii import record_section_names

        return list(record_section_names())
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug("status: record-section list skipped (%s): %s", type(exc).__name__, exc)
        return []


def _spend_limit_lines(config: dict[str, Any]) -> list[str]:
    """Display lines for the API dollar limits in force (issue athenaeum#3372)."""
    from athenaeum.provider import global_provider_is_metered
    from athenaeum.spend_settings import (
        format_spend_limit,
        spend_usd_per_day_limit,
        spend_usd_per_run_limit,
    )

    metered = global_provider_is_metered(config)
    return [
        format_spend_limit("per run", spend_usd_per_run_limit(config), metered=metered),
        format_spend_limit("per day", spend_usd_per_day_limit(config), metered=metered),
    ]


def _spend_limit_fields(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Structured API dollar limits for ``status --json`` (issue athenaeum#3407)."""
    from athenaeum.spend_settings import (
        spend_limit_fields,
        spend_usd_per_day_limit,
        spend_usd_per_run_limit,
    )

    return {
        "per_run": spend_limit_fields(spend_usd_per_run_limit(config)),
        "per_day": spend_limit_fields(spend_usd_per_day_limit(config)),
    }


def _held_drop_count(
    store: storage.StorageFacade, config: dict[str, Any], *, read: bool
) -> int:
    """The dropped files left alone; 0 when they cannot be counted.

    Without *read* no file is opened (athenaeum#4255): a file never taken in is
    counted, one that changed since it was is not.
    """
    try:
        return len(store.raw.held(config, read=read))
    except Exception as exc:  # noqa: BLE001 - a count must not fail status
        log.warning("status: held drops not counted: %s", type(exc).__name__)
        return 0


def _add_next_try(
    failure: dict[str, Any], ledger: dict[str, dict[str, Any]], config: dict[str, Any]
) -> None:
    """Add ``next_try_after`` to *failure* while its note is held for a pause, as a note is
    that the machine refused (athenaeum#4596): a run before that time leaves it alone."""
    entry = ledger[failure["ref"]]
    if "waits" not in entry:
        return
    ends = stuck_backoff_ends(
        entry,
        base_seconds=librarian_stuck_file_backoff_base_seconds(config),
        now=datetime.now(timezone.utc),
    )
    if ends is not None:
        failure["next_try_after"] = now_iso(ends)


def status(store: storage.StorageFacade, *, scan: bool = True) -> StatusInfo:
    """Gather status information about a knowledge base.

    With *scan* false no page is read: the figures that need every page come from
    the last measurement, with when it was taken (athenaeum#4255).
    """
    knowledge_dir = store.directory()
    wiki_root = store.directory("wiki")

    # Resolved once and reused (the page-size thresholds below read it too).
    config = load_config(knowledge_dir)

    # Raw files pending. Issue athenaeum#843: pass `config` so an operator's
    # `librarian.non_intake_sources` exclusions are honoured here too — a
    # backlog count that included dirs the librarian will never process would
    # report work that is never going to drain.
    raw_files = discover_raw_files(
        store, config, reader=content_reader_for(knowledge_dir, config)
    )
    raw_pending = len(raw_files)

    # Issue athenaeum#1597 AC3: is this backlog dominated by permanently-held
    # stuck-ledger entries? Best-effort — a ledger read hiccup must never
    # break status, same discipline as the other advisory sections below.
    stuck_backlog_warning: dict[str, object] | None = None
    last_compile_failure: dict[str, Any] | None = None
    held_by_an_edit = 0
    try:
        ledger = load_stuck_ledger(store)
        held_by_an_edit = notes_waiting(ledger, raw_files, PAGE_CHANGED)
        last_compile_failure = latest_failure(ledger, raw_files)
        if last_compile_failure:
            _add_next_try(last_compile_failure, ledger, config)
        if ledger and raw_files:
            summary = held_stuck_summary(ledger, raw_files)
            considered = summary["considered"]
            held = summary["held"]
            if considered > 0 and (held / considered) >= STUCK_BACKLOG_ALERT_RATIO:
                stuck_backlog_warning = {
                    "considered": considered,
                    "held": held,
                    "ratio": held / considered,
                    "dominant_error": summary["dominant_error"],
                    "dominant_error_count": summary["dominant_error_count"],
                }
                log.warning(
                    "librarian-stuck-backlog: %d/%d pending raw file(s) "
                    "(%.0f%%) are permanently held; dominant last_error=%s "
                    "(%d file(s)) — issue athenaeum#1597",
                    held,
                    considered,
                    (held / considered) * 100,
                    summary["dominant_error"] or "unknown",
                    summary["dominant_error_count"],
                )
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: stuck-backlog check skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # The figures that need every page: one walk, or the last one's counts.
    try:
        no_pages = wiki_page_names(dir_view(wiki_root)) == []
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except OSError:  # closed to reading: not the same as holding no page
        no_pages = False
    measured = scan_corpus(store, config) if scan and not no_pages else None
    scan_failed = measured is not None and not measured.measurable
    if scan_failed:
        measured = None
    # A wiki that shows no page may be an empty mount point: what was last
    # measured is then shown rather than "no pages yet" (athenaeum#4255).
    kept = None if scan and not no_pages else _kept_figures(wiki_root)
    entity_count: int | None = None
    entities_by_type: dict[str, int] = {}
    if measured is not None:
        entity_count, entities_by_type = measured.entity_count, measured.entities_by_type
    elif kept is not None:
        entity_count, entities_by_type = kept["entity_count"], kept["entities_by_type"]

    # Last git commit
    last_commit_date = ""
    last_commit_message = ""
    if has_repository(knowledge_dir):
        handle = repository(knowledge_dir)
        head = None
        try:
            head = None if handle is None else handle.head_info()
        except HistoryError:
            head = None
        if head is not None:
            committed, subject = head
            try:
                # `git log --format=%ai` shape: "2024-04-06 12:00:00 -0700".
                stamp = datetime.fromisoformat(committed)
                last_commit_date = stamp.strftime("%Y-%m-%d %H:%M:%S %z")
            except ValueError:
                last_commit_date = committed.strip()
            last_commit_message = subject.strip()

    # Pending questions
    pending_questions: int | None = 0
    try:
        pq_text = queue_file.read_from(dir_view(wiki_root).files, "_pending_questions.md")
        if pq_text is not None:
            pending_questions = pq_text.count("## [")
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except OSError:  # it cannot be read for now: unknown, not none
        pending_questions = None

    # Issue athenaeum#1988: parked `email-handle-no-match` corrections.
    # Best-effort, same discipline as the other advisory sections here -- a
    # corrupt/missing store must never break status (load_parked_corrections
    # already fails open; the try/except guards the date-arithmetic only).
    corrections_parked = 0
    corrections_parked_oldest_days: int | None = None
    try:
        from athenaeum.corrections import load_parked_corrections

        parked_store = load_parked_corrections(store)
        corrections_parked = len(parked_store)
        if parked_store:
            oldest = min(
                row.get("first_seen", "") for row in parked_store.values()
            )
            if oldest:
                corrections_parked_oldest_days = (date.today() - date.fromisoformat(oldest)).days
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: corrections-parked check skipped (%s): %s", type(exc).__name__, exc
        )

    # Oversized wiki pages (athenaeum#2534) and per-claim provenance
    # (athenaeum#1730): warn-only, from the same walk as the entity counts.
    page_recompile = build_page_recompile_backlog(
        measured.recompile if measured is not None else CandidateScan((), ()),
        threshold_chars=resolve_page_size_threshold_chars(config),
        ceiling_chars=resolve_oversize_hard_ceiling_chars(config),
        store=store,
    )
    pages_unmarked = measured.pages_unmarked if measured is not None else []
    unmarked_count: int | None = len(pages_unmarked) if measured is not None else None
    if measured is not None:
        _keep_figures(wiki_root, measured, page_recompile)
    elif kept is not None:
        page_recompile.update(kept["page_recompile"])
        unmarked_count = kept["pages_unmarked_count"]
    else:
        page_recompile.update({key: None for key in _KEPT_BACKLOG[2:]})
    naming_private = measured.naming_private if measured is not None else None
    naming_count = None if naming_private is None else len(naming_private)
    if measured is None and kept is not None:
        naming_count = kept["pages_naming_private_count"]
    skipped = measured.skipped if measured is not None else (kept or {}).get("pages_skipped", 0)

    # Backlog-drain ETA advisor (issue athenaeum#470): surface the same projection the
    # end-of-run WARNING emits, so status/MCP surfaces show it between runs.
    # Best-effort — a ledger/estimator hiccup must never break status.
    drain_advisory: str | None = None
    try:
        from athenaeum import spend as _spend
        from athenaeum.drain_advisor import build_advisory
        from athenaeum.run_settings import resolve_drain_warn_days

        advisory = build_advisory(
            backlog=raw_pending,
            ledger_records=_spend.read_ledger(
                _spend.resolve_ledger_path(config)
            ),
            warn_days=resolve_drain_warn_days(config),
            config=config,
        )
        if advisory is not None:
            drain_advisory = advisory.summary
    except Exception as exc:  # noqa: BLE001 — advisor must never break status
        log.debug(
            "status: backlog-drain advisor skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # Issue athenaeum#567: schema-fragment divergence — which operator-tunable fragments
    # differ from the bundled default. Observational (read-only); mirrors the
    # attribution the librarian run-summary line records.
    try:
        schema_fragments = schema_fragment_state(store)
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except OSError:  # the wiki is closed to reading for now
        schema_fragments = {}

    # Issue athenaeum#899: the persisted consecutive-zero-yield run count. Read-only
    # (this module never writes the sidecar — the librarian finalize phase
    # does); :func:`athenaeum.zero_yield.load_state` already fails open to
    # ``0`` on a missing/corrupt sidecar, so no additional try/except is
    # needed here. Lives under the CACHE dir, not ``wiki_root`` (see
    # :mod:`athenaeum.zero_yield`'s module docstring for why) — resolved the
    # same way the librarian finalize phase resolves it (``cache_dir=None``:
    # ``ATHENAEUM_CACHE_DIR`` env, else the packaged default), so the read
    # and write sides always agree on the same file.
    zero_yield_consecutive = load_zero_yield_state(resolve_cache_dir())["consecutive"]

    # Issue athenaeum#1283: the persisted consecutive athenaeum#1135 refusal count.
    # Read-only, same discipline as the zero-yield read above: this module
    # never writes the ledger (``RunContext.emit_run_summary`` does), and
    # ``read_refusal_streak`` already fails open to ``(0, None)`` on a
    # missing/corrupt ledger, so no additional try/except is needed here —
    # matches the zero-yield read's own bare (no try/except) shape.
    librarian_refusal_consecutive, librarian_refusal_reason = read_refusal_streak(
        cache_dir=resolve_cache_dir()
    )

    # Issue athenaeum#712: verdict-ledger duty-cycle report. Only computed when
    # the ledger has actually been materialized (flag-off / never-run leaves
    # this None, so status output is unaffected until an operator opts in via
    # librarian.verdict_ledger_enabled). Best-effort — a read hiccup here must
    # never break status, same discipline as the drain advisory above.
    verdict_ledger_duty_cycle: dict[str, float] | None = None
    try:
        from athenaeum.verdicts import duty_cycle_report, ledger_exists

        if ledger_exists(store):
            report = duty_cycle_report(store)
            if report:
                verdict_ledger_duty_cycle = report
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: verdict-ledger duty-cycle report skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # Issue athenaeum#1279: most recent run's raw-intake cluster-pass embedder
    # provenance, read from the durable run-summary ledger. Read-only, same
    # fail-open discipline as the refusal-streak read above (and the same
    # reason: this module never writes the ledger,
    # ``RunContext.emit_run_summary`` does).
    embedder_provenance = read_latest_embedder_counts(cache_dir=resolve_cache_dir())

    # Issue athenaeum#1279: standing embedder-distribution snapshot of the
    # CURRENT cluster report. Function-local import (mirrors the
    # drain-advisor/verdicts imports above): ``merge.py`` does not import
    # ``status``/``librarian``/``drain`` (checked against
    # tests/test_import_graph_acyclic.py), so this cannot reopen the cycle
    # this module's docstring documents dissolving, but importing it lazily
    # here — rather than promoting it to the top-level import block — keeps
    # this new, narrowly-scoped dependency isolated the same way the other
    # best-effort sections are. Best-effort: a read hiccup must never break
    # status, same discipline as every other advisory section here.
    cluster_embedder_snapshot: dict[str, int] | None = None
    try:
        from athenaeum.clusters import resolve_cluster_output_path
        from athenaeum.merge import read_cluster_rows

        cluster_report_path = resolve_cluster_output_path(store, config)
        if local.probe(cluster_report_path).is_file:
            rows = read_cluster_rows(cluster_report_path)
            snapshot: dict[str, int] = {}
            for row in rows:
                embedder = row.get("embedder")
                if isinstance(embedder, str) and embedder:
                    snapshot[embedder] = snapshot.get(embedder, 0) + 1
            cluster_embedder_snapshot = snapshot
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: cluster embedder snapshot skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # Issue athenaeum#716: repair-debt instrumentation. Best-effort — a
    # ledger/sidecar read hiccup here must never break status, same
    # discipline as the drain advisory / cluster-snapshot sections above.
    # Function-local imports mirror those same sections: ``athenaeum.unfold``
    # and ``athenaeum.provenance`` do not import ``status``/``librarian``/
    # ``drain`` (checked against tests/test_import_graph_acyclic.py), so this
    # cannot reopen the cycle this module's docstring documents dissolving.
    repair_debt: dict[str, object] = {
        "auto_applied_folds": 0,
        "unfold_direct": 0,
        "unfold_queued": 0,
        "unfold_queued_fraction": None,
    }
    try:
        from athenaeum.merge_provenance import read_merge_provenance
        from athenaeum.unfold import load_repair_debt_counters

        auto_applied_folds = sum(
            1
            for record in read_merge_provenance(wiki_root)
            if record.get("write_kind") == "fold-into-existing"
            and record.get("auto_applied") is True
        )
        counters = load_repair_debt_counters(resolve_cache_dir())
        unfold_direct = counters["unfold_direct"]
        unfold_queued = counters["unfold_queued"]
        total_unfolds = unfold_direct + unfold_queued
        repair_debt = {
            "auto_applied_folds": auto_applied_folds,
            "unfold_direct": unfold_direct,
            "unfold_queued": unfold_queued,
            "unfold_queued_fraction": (
                (unfold_queued / total_unfolds) if total_unfolds else None
            ),
        }
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: repair-debt instrumentation skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # Issue athenaeum#1990: the five athenaeum#717 decision-queue budget figures.
    # Best-effort — a read hiccup here must never break status, same
    # discipline as the repair-debt/cluster-snapshot sections above.
    decision_budget: dict[str, object] | None = None
    try:
        from athenaeum.decision_budget import budget_report
        from athenaeum.decision_settings import (
            resolve_decisions_budget_decision_minutes_p50_max,
            resolve_decisions_budget_decision_minutes_p95_max,
            resolve_decisions_budget_item_age_p95_days_max,
            resolve_decisions_budget_items_per_day_max,
            resolve_decisions_budget_window_days,
            resolve_decisions_max_item_context_tokens,
            resolve_decisions_max_sources_per_merge,
        )
        from athenaeum.decisions import list_pending_decisions

        pending_items = list_pending_decisions(
            store,
            max_sources_per_merge=resolve_decisions_max_sources_per_merge(config),
            max_item_context_tokens=resolve_decisions_max_item_context_tokens(config),
        )
        decision_budget = budget_report(
            store,
            pending_items,
            items_per_day_max=resolve_decisions_budget_items_per_day_max(config),
            decision_minutes_p50_max=resolve_decisions_budget_decision_minutes_p50_max(
                config
            ),
            decision_minutes_p95_max=resolve_decisions_budget_decision_minutes_p95_max(
                config
            ),
            item_age_p95_days_max=resolve_decisions_budget_item_age_p95_days_max(config),
            window_days=resolve_decisions_budget_window_days(config),
        )
        # Issue athenaeum#1996: the SAME shared surface slice (a) built for the
        # other five figures, extended with one more -- never a third
        # rendering (see format_budget_report's own docstring).
        from athenaeum.calibration import default_acceptance_rubber_stamp_rate

        decision_budget["default_acceptance_rubber_stamp"] = (
            default_acceptance_rubber_stamp_rate(store)
        )
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: decision-budget instrumentation skipped (%s): %s",
            type(exc).__name__,
            exc,
        )

    # Issue athenaeum#2204 AC8: the latest shipped-hook degradation event, if
    # any has ever been recorded. Best-effort, same discipline as every
    # other advisory read above -- a corrupt/missing status file must never
    # break status.
    hook_degradation: dict[str, object] | None = None
    try:
        # An unresolved vector failure outranks whatever a hook recorded last.
        cache = resolve_cache_dir()
        failures = unresolved_vector_failures(cache)
        hook_degradation = failures[0] if failures else read_latest_degradation(cache)
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug(
            "status: hook-degradation read skipped (%s): %s", type(exc).__name__, exc
        )

    # Issue athenaeum#2609: the drop ledger's own most-recent-run count,
    # read directly (never from the run-summary ledger's copy) so this and
    # `athenaeum drops list` can never disagree. Best-effort, same
    # discipline as every other advisory read above.
    drop_log_enabled = True
    recent_drop_count: int | None = None
    try:
        from athenaeum.drops import count_for_run, latest_run_id
        from athenaeum.storage import facade_for

        drop_log_enabled = resolve_drop_log(config)
        _drop_store = facade_for(knowledge_dir, config)
        _latest_run = latest_run_id(_drop_store)
        if _latest_run is not None:
            recent_drop_count = count_for_run(_drop_store, _latest_run)
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug("status: drop-ledger read skipped (%s): %s", type(exc).__name__, exc)

    # Issue athenaeum#3169: targets per storage rule, naming any inside git.
    # Best-effort, same discipline as every other advisory read above.
    storage_routes: list[dict[str, Any]] = []
    storage_routes_error: str | None = None
    try:
        from athenaeum.storage import StorageConfigError, route_target_summary

        try:
            storage_routes = route_target_summary(config, knowledge_dir)
        except StorageConfigError as exc:
            storage_routes_error = str(exc)
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug("status: storage-route summary skipped (%s): %s", type(exc).__name__, exc)

    # Issue athenaeum#3298: emergency read grants in force, shown to the owner. Only the
    # ``athenaeum status`` command calls :func:`status` (``_cmd_lifecycle.cmd_status``), a
    # local command on the machine that holds the store; no MCP or HTTP surface returns
    # it, which ``tests/test_access_break_glass.py`` pins. Best-effort, same discipline as
    # every other advisory read above.
    break_glass_grants: list[dict[str, Any]] = []
    try:
        from datetime import UTC

        from athenaeum import access

        _now = datetime.now(UTC)
        break_glass_grants = [
            g.to_dict(_now) for g in access.admin.active_grants(cache_dir=resolve_cache_dir())
        ]
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug("status: break-glass grants skipped (%s): %s", type(exc).__name__, exc)

    # Issue athenaeum#3301: new writers and clone flags. Best-effort, same discipline as above.
    new_writers: list[dict[str, Any]] = []
    writer_clone_flags: list[dict[str, Any]] = []
    writer_refusals: list[dict[str, Any]] = []
    try:
        from athenaeum import access

        _writers = access.writers.notices(store, config, cache_dir=resolve_cache_dir())
        new_writers = _writers["new_writers"]
        writer_clone_flags = _writers["clone_flags"]
        writer_refusals = _writers["refused"]
    except Exception as exc:  # noqa: BLE001 — must never break status
        log.debug("status: writer notices skipped (%s): %s", type(exc).__name__, exc)

    from athenaeum.run_settings import resolve_lock_warn_stale_after
    from athenaeum.storage import stale_holder

    stuck_lock = stale_holder(knowledge_dir, resolve_lock_warn_stale_after(config))

    return {
        "raw_pending": raw_pending,
        "held_drops": _held_drop_count(store, config, read=scan),
        "entity_count": entity_count,
        "entities_by_type": entities_by_type,
        "last_commit_date": last_commit_date,
        "last_commit_message": last_commit_message,
        "pending_questions": pending_questions,
        "spend_limits": _spend_limit_lines(config),
        "spend_limit_fields": _spend_limit_fields(config),
        "corrections_parked": corrections_parked,
        "corrections_parked_oldest_days": corrections_parked_oldest_days,
        "pages_unmarked": pages_unmarked,
        "pages_unmarked_count": unmarked_count,
        "pages_naming_private": naming_private,
        "pages_naming_private_count": naming_count,
        "pages_listed": measured is not None,
        "pages_skipped": skipped,
        "scan_failed": scan_failed,
        "no_pages": no_pages,
        "figures_not_reached": _unreached_line(wiki_root),
        "corpus_measured_at": (
            now_iso() if measured is not None else kept["measured_at"] if kept else None
        ),
        "drain_advisory": drain_advisory,
        "schema_fragments": schema_fragments,
        "zero_yield_consecutive": zero_yield_consecutive,
        "librarian_refusal_consecutive": librarian_refusal_consecutive,
        "librarian_refusal_reason": librarian_refusal_reason,
        "verdict_ledger_duty_cycle": verdict_ledger_duty_cycle,
        "embedder_provenance": embedder_provenance,
        "cluster_embedder_snapshot": cluster_embedder_snapshot,
        "stuck_backlog_warning": stuck_backlog_warning,
        "last_compile_failure": last_compile_failure,
        "notes_held_by_an_edit": held_by_an_edit,
        "repair_debt": repair_debt,
        "decision_budget": decision_budget,
        "hook_degradation": hook_degradation,
        "page_recompile": page_recompile,
        "drop_log_enabled": drop_log_enabled,
        "recent_drop_count": recent_drop_count,
        "storage_routes": storage_routes,
        "storage_routes_error": storage_routes_error,
        "record_sections": _record_section_names(),
        "break_glass_grants": break_glass_grants,
        "contact_details": _contact_details_line(config),
        "new_writers": new_writers,
        "writer_clone_flags": writer_clone_flags,
        "writer_refusals": writer_refusals,
        "run_lock_stuck": (
            f"{stuck_lock.describe()}. To fix: {stuck_lock.fix()}" if stuck_lock else None
        ),
    }


def _contact_details_line(config: dict[str, Any]) -> str:
    """The ``access.contact_details`` choice as one line (athenaeum#3304)."""
    from athenaeum import access

    try:
        return access.contact_details_choice(config).describe()
    except ValueError as exc:
        return f"invalid: {exc}"


def _format_page_recompile_block(
    block: dict[str, object], *, verbose: bool, unknown: str = ""
) -> list[str]:
    """The issue athenaeum#2536 backlog block, as output lines.

    AC7: NO page name appears unless *verbose* — the default block is counts
    only. AC4: the three :data:`PAGE_RECOMPILE_PENDING_FIELDS` render as
    :data:`PAGE_RECOMPILE_NOT_AVAILABLE`, never as ``0``, for as long as
    they are ``None``; each is formatted through the same ``None``-check so
    a future producer that starts supplying a real figure (including a real
    ``0``) needs no change here.
    """

    def _value(key: str) -> str:
        raw = block.get(key)
        return PAGE_RECOMPILE_NOT_AVAILABLE if raw is None else str(raw)

    def _count(key: str) -> str:
        raw = block.get(key, 0)
        return unknown or _NOT_MEASURED if raw is None else str(raw)

    threshold = block.get("threshold_chars")
    ceiling = block.get("ceiling_chars")
    lines = [
        "Page recompile backlog (chars):",
        f"  backlog (flagged or over threshold): {_count('backlog')}",
        f"  flagged (needs_split: true):         {_count('flagged')}",
        f"  over hard ceiling:                   {_count('over_ceiling')}",
        f"  blocked:                             {_count('blocked')}",
    ]
    blocked_by_reason = block.get("blocked_by_reason") or {}
    if isinstance(blocked_by_reason, dict):
        for reason in sorted(blocked_by_reason):
            lines.append(f"    {reason}: {blocked_by_reason[reason]}")
    lines.extend(
        [
            f"  plans awaiting approval:             {_value('plans_awaiting_approval')}",
            f"  applied in the last 7 days:          {_value('applied_last_7_days')}",
            f"  nights since progress:               {_value('nights_since_progress')}",
            "  thresholds: librarian.page_size_threshold_chars="
            f"{threshold} chars, librarian.oversize_hard_ceiling_chars="
            f"{ceiling} chars",
        ]
    )
    if not verbose:
        return lines
    pages = block.get("pages") or []
    blocked_pages = block.get("blocked_pages") or []
    if isinstance(pages, list) and pages:
        lines.append("  candidate pages:")
        for page in pages:
            if not isinstance(page, dict):  # pragma: no cover - defensive
                continue
            marks = []
            if page.get("flagged"):
                marks.append("flagged")
            if page.get("over_ceiling"):
                marks.append("over ceiling")
            suffix = f", {', '.join(marks)}" if marks else ""
            lines.append(f"    {page.get('name')} ({page.get('chars')} chars{suffix})")
    if isinstance(blocked_pages, list) and blocked_pages:
        lines.append("  blocked pages:")
        for page in blocked_pages:
            if not isinstance(page, dict):  # pragma: no cover - defensive
                continue
            lines.append(f"    {page.get('name')} ({page.get('reason')})")
    return lines


#: Said for a figure no walk of the pages has produced yet (athenaeum#4255).
_NOT_MEASURED = "not measured yet (run `athenaeum status --scan`)"
_NOT_READABLE = "could not be measured (the wiki could not be read)"


def _measured_line(info: StatusInfo) -> str | None:
    """When the page figures shown were measured, for a report that read no page."""
    at = info.get("corpus_measured_at")
    if info.get("pages_listed", True) or at is None:
        return None
    return (
        f"Page figures as of {at or '?'} ({figure_age(at)}); `athenaeum status --scan` "
        "measures them again and lists the pages."
    )


def format_status(info: StatusInfo, *, verbose: bool = False) -> str:
    """Format status dict as human-readable output.

    *verbose* (issue athenaeum#2536 AC7) additionally lists the page NAMES
    behind the page-recompile backlog counts. Keyword-only and defaulted, so
    every pre-athenaeum#2536 caller keeps the counts-only output it had.
    """
    lines = ["Athenaeum Status", "=" * 40]
    if info.get("run_lock_stuck"):
        lines.append(f"WARNING: {info['run_lock_stuck']}")
    unknown = _NOT_READABLE if info.get("scan_failed") else _NOT_MEASURED
    if info.get("no_pages"):
        unknown = "no pages yet"
        if info.get("corpus_measured_at") is not None:
            lines.append("The wiki shows no page now; the page figures are from before.")
    if info.get("pages_skipped"):
        lines.append(f"Pages skipped (front matter cannot be read): {info['pages_skipped']}")
    measured = _measured_line(info)
    if measured is not None:
        lines.append(measured)
    if info.get("figures_not_reached"):
        lines.append(str(info["figures_not_reached"]))

    lines.append(f"Raw files pending:    {info['raw_pending']}")
    if info.get("held_drops"):
        lines.append(
            f"Dropped files held:   {info['held_drops']} (access: drops: names nobody "
            "for them; see `athenaeum doctor`)"
        )

    # Issue athenaeum#1597 AC3: a pending count dominated by permanently-held
    # stuck-ledger entries is not a backlog awaiting capacity — it is entity
    # phase throughput reading as "308 pending" while it is actually
    # "all-slots-skipped" every run. Surfaced loudly, right beside the count
    # it re-contextualizes, naming the dominant `last_error` so the operator
    # does not have to open `wiki/_stuck_files.json` by hand to learn why.
    stuck_backlog_warning = info.get("stuck_backlog_warning")
    if stuck_backlog_warning:
        held = stuck_backlog_warning["held"]
        considered = stuck_backlog_warning["considered"]
        ratio = stuck_backlog_warning["ratio"]
        dominant_error = stuck_backlog_warning.get("dominant_error") or "unknown"
        dominant_count = stuck_backlog_warning.get("dominant_error_count", 0)
        lines.append(
            "WARNING: entity phase starved — "
            f"{held}/{considered} pending raw files ({ratio:.0%}) are "
            "permanently held (stuck) and cannot occupy the entity phase's "
            f"slot budget; dominant last_error={dominant_error} "
            f"({dominant_count} file(s)) — issue athenaeum#1597"
        )

    if edited := info.get("notes_held_by_an_edit"):
        lines.append(
            f"Waiting for a page:   {edited} note(s), because their page was changed while the "
            "run worked on it"
        )

    last_failure = info.get("last_compile_failure")
    if last_failure:
        lines.append(
            f"Last compile:         FAILED ({last_failure['files_failing']} file(s) "
            f"failing; latest {last_failure['failed_at']})"
        )
        lines.append(
            f"  why: {last_failure.get('detail') or last_failure.get('error') or 'unknown'}"
        )
        if after := last_failure.get("next_try_after"):
            lines.append(f"  next try: the first run after {after}")

    count = info["entity_count"]
    lines.append(f"Wiki entities:        {unknown if count is None else count}")

    if info["entities_by_type"]:
        for etype in sorted(info["entities_by_type"]):
            lines.append(f"  {etype}: {info['entities_by_type'][etype]}")

    waiting = info["pending_questions"]
    lines.append(f"Pending questions:    {'unknown' if waiting is None else waiting}")

    # Issue athenaeum#3372: always shown, so a default limit is never invisible.
    for spend_line in info.get("spend_limits", []):
        lines.append(f"Spend limit, {spend_line}")

    # Issue athenaeum#1988: shown only when non-zero (same "quiet when
    # healthy" convention as the zero-yield/refusal counters below).
    corrections_parked = info.get("corrections_parked", 0)
    if corrections_parked:
        oldest = info.get("corrections_parked_oldest_days")
        oldest_text = f", oldest {oldest}d" if oldest is not None else ""
        lines.append(f"Corrections parked:   {corrections_parked}{oldest_text}")

    # Issue athenaeum#470: backlog-drain ETA advisory. Use ``.get`` so pre-athenaeum#470 status
    # dicts (missing the key) still format cleanly; shown only when set (a
    # non-empty backlog projected to exceed librarian.drain_warn_days).
    drain_advisory = info.get("drain_advisory")
    if drain_advisory:
        lines.append(f"Backlog drain:        {drain_advisory}")

    # Issue athenaeum#899: consecutive-zero-yield alarm. Use ``.get`` so pre-athenaeum#899
    # status dicts (missing the key) still format cleanly; shown only when
    # non-zero (mirrors the drain-advisory "only when actionable" pattern
    # above) so a healthy operator's status output stays quiet.
    zero_yield_consecutive = info.get("zero_yield_consecutive", 0)
    if zero_yield_consecutive:
        lines.append(
            f"Zero-yield runs:      {zero_yield_consecutive} consecutive"
        )

    # Issue athenaeum#1283: the athenaeum#1135 zero-progress-refusal streak. Use
    # ``.get`` so pre-athenaeum#1283 status dicts (missing the key) still format
    # cleanly. Deliberately shown starting at a streak of 1 — unlike the
    # zero-yield line above (which is itself an unconditional count once
    # non-zero) and unlike the starvation WARNING's streak-of-3 threshold,
    # this line's whole reason for existing is that a run that refused all
    # work on an exhausted budget must NOT read as healthy even once; the
    # issue's motivation is exactly a single such run reading as healthy.
    # The prefix mirrors ``run_summary_log``'s ``librarian-run-refusal`` alert prefix so a grep
    # for that token also finds this line.
    librarian_refusal_consecutive = info.get("librarian_refusal_consecutive", 0)
    if librarian_refusal_consecutive:
        _refusal_reason = info.get("librarian_refusal_reason") or {}
        _reason_token = _refusal_reason.get("reason") if isinstance(
            _refusal_reason, dict
        ) else None
        lines.append(
            "librarian-run-refusal: "
            f"{librarian_refusal_consecutive} consecutive run(s) refused to "
            f"do any work (reason={_reason_token or 'unknown'}) — issue athenaeum#1283"
        )

    # Issue athenaeum#2609: the run's drop count, with the pointer to how to
    # list them. ``.get`` keeps a pre-athenaeum#2609 status dict formatting
    # cleanly. "disabled" (never "0") when librarian.drop_log/
    # ATHENAEUM_DROP_LOG turned drop logging off, mirroring the run-summary
    # line's own `drops=disabled` convention.
    if not info.get("drop_log_enabled", True):
        lines.append("Drops (most recent run): disabled (librarian.drop_log)")
    else:
        _recent_drops = info.get("recent_drop_count")
        if _recent_drops is not None:
            lines.append(
                f"Drops (most recent run): {_recent_drops} "
                "— see 'athenaeum drops list'"
            )

    # Issue athenaeum#712: verdict-ledger duty cycle (nights-in-wave / nights,
    # target <=25%), one line per branch with an open/closed comparator
    # epoch. ``.get`` keeps a pre-athenaeum#712 status dict formatting cleanly;
    # ``None``/empty (the flag-off default) shows nothing.
    verdict_duty_cycle = info.get("verdict_ledger_duty_cycle")
    if verdict_duty_cycle:
        lines.append("Verdict ledger duty cycle:")
        for branch in sorted(verdict_duty_cycle):
            lines.append(f"  {branch}: {verdict_duty_cycle[branch]:.0%}")

    # Issue athenaeum#1279: latest run's raw-intake (C2) cluster-pass embedder
    # provenance. Shown whenever a run has ever recorded it (not gated on
    # "only when the ratio is alarming") — the whole point of this field is
    # legibility, not just alarming: a lane or operator asking "was the
    # hashing fallback active" must be able to read the answer even on a
    # perfectly healthy run.
    embedder_provenance = info.get("embedder_provenance")
    if embedder_provenance:
        chromadb_n = embedder_provenance.get("embed_chromadb", 0)
        fallback_n = embedder_provenance.get("embed_fallback", 0)
        ratio = embedder_provenance.get("fallback_ratio")
        ratio_str = f"{ratio:.0%}" if isinstance(ratio, (int, float)) else "n/a"
        lines.append(
            "Embedder provenance (latest run, raw-intake C2 pass): "
            f"chromadb={chromadb_n} fallback={fallback_n} "
            f"(fallback_ratio={ratio_str})"
        )

    # Issue athenaeum#1279: standing snapshot of the current cluster report's
    # embedder distribution. Shown whenever the report exists (even an
    # empty/all-chromadb one), same "legible, not just alarm-gated" reasoning
    # as the line above.
    cluster_snapshot = info.get("cluster_embedder_snapshot")
    if cluster_snapshot is not None:
        snapshot_str = ", ".join(
            f"{name}={count}" for name, count in sorted(cluster_snapshot.items())
        ) or "(no clusters recorded)"
        lines.append(f"Cluster report embedder distribution: {snapshot_str}")

    # Issue athenaeum#2536: the oversized-page BACKLOG, in the chars
    # vocabulary the split machinery itself uses — printed immediately
    # BEFORE the byte-based athenaeum#310 lines it supersedes, so the
    # deprecation notice on those lines can point "above" at its
    # replacement. ``.get`` keeps a pre-athenaeum#2536 status dict (missing
    # this key) formatting cleanly, and an absent/empty block prints
    # nothing at all rather than a row of hollow zeros.
    page_recompile = info.get("page_recompile")
    if page_recompile:
        lines.extend(_format_page_recompile_block(page_recompile, verbose=verbose, unknown=unknown))

    # Issue athenaeum#1730: uncited-prose summary. ``.get`` keeps pre-athenaeum#1730
    # status dicts formatting cleanly, same as the block above.
    pages_unmarked = info.get("pages_unmarked")
    over = 0 if pages_unmarked is None else info.get("pages_unmarked_count", len(pages_unmarked))
    pages_unmarked = pages_unmarked or []
    lines.append(
        f"Pages over the uncited-sentence ratio: {unknown if over is None else over}"
    )
    for name, unmarked, total in pages_unmarked:
        pct = round(100 * unmarked / total) if total else 0
        lines.append(f"  [warn] {name} ({unmarked}/{total} sentences uncited, {pct}%)")

    # Only where there is one: most stores keep no page in a private place.
    if naming := info.get("pages_naming_private_count"):
        lines.append(f"Pages whose `related:` names a page in a private place: {naming}")
        lines.extend(f"  [warn] {name}" for name in info.get("pages_naming_private") or [])

    # Issue athenaeum#567: one divergence line per operator-tunable schema fragment —
    # ``default`` when it matches the bundled copy, ``edited (sha8 …)`` when the
    # live bytes differ. ``.get`` keeps pre-athenaeum#567 status dicts formatting cleanly.
    schema_fragments = info.get("schema_fragments") or {}
    if schema_fragments:
        lines.append("Schema fragments:")
        for name in sorted(schema_fragments):
            sha_hex, is_default = schema_fragments[name]
            detail = "default" if is_default else f"edited (sha8 {sha_hex[:8]})"
            lines.append(f"  {name}: {detail}")

    # Issue athenaeum#716: repair-debt instrumentation. ``.get`` keeps a
    # pre-athenaeum#716 status dict (missing this key) formatting cleanly.
    repair_debt = info.get("repair_debt")
    if repair_debt:
        fraction = repair_debt.get("unfold_queued_fraction")
        fraction_str = f"{fraction:.0%}" if isinstance(fraction, (int, float)) else "n/a"
        lines.append(
            "Repair debt: auto-applied folds="
            f"{repair_debt.get('auto_applied_folds', 0)}, unfolds direct="
            f"{repair_debt.get('unfold_direct', 0)} queued="
            f"{repair_debt.get('unfold_queued', 0)} "
            f"(queued fraction={fraction_str})"
        )

    # Issue athenaeum#1990: decision-queue budget figures. ``.get`` keeps a
    # pre-athenaeum#1990 status dict (missing this key) formatting cleanly.
    decision_budget = info.get("decision_budget")
    if decision_budget:
        from athenaeum.decision_budget import format_budget_report

        lines.append("")
        lines.append(format_budget_report(decision_budget))

    # Issue athenaeum#2204 AC8: the latest shipped-hook degradation. ``.get``
    # keeps a pre-athenaeum#2204 status dict (missing this key) formatting
    # cleanly; shown only when set, mirroring the drain-advisory "only when
    # actionable" convention above.
    hook_degradation = info.get("hook_degradation")
    if hook_degradation:
        lines.append(
            "Hook degradation (latest): "
            f"{hook_degradation.get('event', 'unknown')} "
            f"[{hook_degradation.get('hook', 'unknown')}] "
            f"at {hook_degradation.get('ts', 'unknown')} — "
            f"{hook_degradation.get('detail', '')}"
        )

    # Issue athenaeum#3169: the destination of each storage rule. ``.get`` keeps an
    # older status dict formatting cleanly.
    storage_routes = info.get("storage_routes") or []
    if info.get("storage_routes_error"):
        lines.append(f"Storage routes: [warn] not read: {info['storage_routes_error']}")
    if storage_routes:
        lines.append("Storage routes:")
        for row in storage_routes:
            lines.append(
                f"  {row['rule']} ({row['subject']}): {row.get('destination') or 'discarded'}"
            )
            if row.get("in_git"):
                lines.append(
                    f"    [warn] destination {row['destination']!r} is inside a git repository: "
                    "an erasure does not reach its history"
                )

    # Issue athenaeum#3298: emergency read grants in force. ``.get`` keeps an older status
    # dict formatting cleanly; shown only when there is one, like the other alarms above.
    break_glass_grants = info.get("break_glass_grants") or []
    if break_glass_grants:
        lines.append("Break-glass grants in force:")
        for row in break_glass_grants:
            lines.append(
                f"  {row['id']}: {row['to']} may read store {row['store']} until "
                f"{row['expires_at']} (approved by {row['approver']}, reason {row['reason_ref']})"
            )
    # Issue athenaeum#3301: a writer nobody has accepted, and a key seen in two places.
    for row in info.get("new_writers") or []:
        lines.append(
            f"New writer in store {row['store_id']}: {row['fingerprint']} first seen "
            f"{str(row['first_seen'])[:10]}, label {row['label'] or '-'} (unverified), "
            f"introduced by {row['introducer'] or '-'}. Accept it with "
            f"`athenaeum writers accept {row['fingerprint']} --store {row['store_id']} "
            "--as <person>`."
        )
    for row in info.get("writer_refusals") or []:
        lines.append(f"[warn] Writers of store {row['store_id']} not evaluated: {row['reason']}")
    for row in info.get("writer_clone_flags") or []:
        lines.append(
            f"[warn] Key in use in two places: {row['fingerprint']} in store {row['store_id']} "
            f"(different content under writer_seq {row['writer_seq']}); new items from it are held."
        )
    # Issue athenaeum#3304. ``.get`` keeps an older status dict formatting cleanly.
    contact_details = info.get("contact_details")
    if contact_details:
        lines.append(f"Contact details:      {contact_details}")

    record_sections = info.get("record_sections") or []
    if record_sections:
        lines.append(f"Record sections:      {', '.join(record_sections)}")

    if info["last_commit_date"]:
        lines.append(f"Last commit:          {info['last_commit_date']}")
        lines.append(f"  {info['last_commit_message']}")
    else:
        lines.append("Last commit:          (no git history)")

    return "\n".join(lines)
