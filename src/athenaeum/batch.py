# SPDX-License-Identifier: Apache-2.0
"""Batch API execution for the librarian's tier-2/tier-3 phases (issue
athenaeum#236) — L4 domain/pipeline.

Contract: an alternate, opt-in EXECUTION STRATEGY for the same tier-2/
tier-3 work ``librarian.py``'s synchronous loop performs — same tier
semantics (see :func:`athenaeum.compile_file.process_one`), different
transport (phased Anthropic Messages Batch API fan-out instead of one
call per file). Factoring rule: this module owns PHASE ASSEMBLY AND
RESULT APPLICATION; submitting, polling and collecting one batch is
:mod:`athenaeum.batch_transport`. It must
NOT diverge on tier semantics (what counts as a match, what a
classification means, how a merge is written) from the synchronous path;
any such divergence belongs in ``tiers.py``/``librarian.py`` and must be
mirrored here, not invented here. The "known divergences" list below is
the complete, deliberate set — anything not listed there is a bug, not a
feature.

Opt-in via ``--batch-mode`` / ``ATHENAEUM_BATCH_MODE`` /
``librarian.batch_mode`` (resolved by
:func:`athenaeum.run_settings.librarian_batch_mode`). When on, the entity-tier
loop is restructured into phased fan-out against the Anthropic Messages
Batch API, which bills all token usage at a 50% discount and completes most
batches within an hour (24h worst case) — well inside the nightly window:

  Phase 1: every ``tier2_classify`` call (one per raw file) in one batch.
  Phase 2: every ``tier3_create`` call (per new entity; depends only on its
           own file's tier-2 output) plus the ``tier3_merge`` calls whose
           target page is touched exactly once this run, in one batch.
           Pages targeted by more than one merge keep the synchronous path,
           applied serially in intake order so each merge sees the previous
           merge's output (simplest correct same-page grouping).

The C4 contradiction detector and resolver calls are NOT batched here —
they run in the merge phase before the entity tiers and stay synchronous;
the issue's cost analysis shows tier-2/tier-3 dominate spend.

Known divergences from the synchronous loop (deliberate, documented):

- Tier 0/1 run for the whole intake window up front, so an entity created
  from file A this run is not Tier-1-matchable by a later file B in the
  same run. The synchronous loop registers creations incrementally.
- The run-level API budget (athenaeum#220) is enforced with the same per-file
  ``>=`` gate as the synchronous loop at every point that spends calls:
  phase-1 assembly, phase-2 assembly (re-checked per file, since phase-1
  spend plus earlier files' tier-3 requests may have exhausted the cap by
  then), and the finalize-time same-page synchronous merges. Each batched
  request counts as one ``api_calls`` attempt at assembly time. To mirror
  the sync loop's guaranteed progress (an admitted file completes all its
  calls past the cap), each gate lets the FIRST file through even at the
  cap — so overshoot is bounded to one file's worth of calls per gate,
  never unbounded. Files deferred at phase 2 or finalize keep their raw
  files on disk and land in the athenaeum#220 deferred manifest; their tier-2 (and,
  at finalize, batched tier-3) spend is wasted — acceptable, the next run
  redoes them.

Polling interval and timeout are module constants — deliberately not a
config surface; the nightly window is latency-tolerant.

SCC membership (L4 domain/pipeline). Issue athenaeum#545 hoisted ``tier0_passthrough``
to the :mod:`athenaeum.intake` leaf, so ``batch.py`` now imports it from
``intake`` at TOP level and the former deferred ``from athenaeum.librarian
import tier0_passthrough`` back-edge (the librarian<->batch cycle) is GONE.
``batch.py`` is now FREE of the librarian import cycle: it imports no SCC
member that imports it back. ``librarian.py`` still function-locally imports
``process_batch_run`` FROM this module in its batch-mode branch, but that is
now a one-way edge (no cycle).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Sequence, cast

from athenaeum import batch_state, privacy_decide, queue_file, spend, storage
from athenaeum import drops as drops_mod
from athenaeum import stuck_ledger as stuck_ledger_mod
from athenaeum.authority import AuthorityManifest
from athenaeum.batch_state import UNREADABLE_CLASSIFICATION
from athenaeum.batch_transport import (
    BatchExecutionError,
    BatchOutcome,
    BatchRequest,
    BatchResults,
    book_batch,
    collect_batch_results,
    execute_batch,
)
from athenaeum.compile_routing import (
    PERSON_ENTITY_TYPE,
    classify_route,
    correspondent_from_raw,
    resolved_correspondent_uid,
    route_question,
)
from athenaeum.identity_resolution import carries_email_shape, prepare_excluded_index
from athenaeum.intake import (
    Tier0Outcome,
    is_structured_jsonl_raw_file,
    tier0_passthrough,
)
from athenaeum.intake_destination import (
    belongs_in_a_private_place,
    destination_for_new_entity,
    store_away_for,
    vault_page_exists,
    without_public_companies,
)
from athenaeum.intake_settings import resolve_drop_action, resolve_drop_log
from athenaeum.logconf import run_id_var
from athenaeum.models import (
    SURFACE_SAME_PAGE_MULTI_MERGE,
    ContentReader,
    EntityAction,
    EntityIndex,
    EscalationItem,
    ProcessingResult,
    RawFile,
    TokenUsage,
    WikiEntity,
    do_not_log,
    parse_frontmatter,
    render_frontmatter,
    resolve_page_type,
    shown_name,
)
from athenaeum.never_ingest import NEVER_INGEST_TIER_ENTITY, check_and_refuse
from athenaeum.note_progress import ALREADY_WRITTEN, NoteProgress, note_finished, progress_of
from athenaeum.note_rights import rights_of
from athenaeum.owner_memory_bridge import is_owner_only_raw, restrict_to_owner
from athenaeum.page_labels import labelled
from athenaeum.page_settings import resolve_page_size_threshold_chars
from athenaeum.person_hints import (
    PersonHintSet,
    build_hint_action,
    build_person_hints,
    cap_hint_claims,
)
from athenaeum.pii_attribution import build_attribution_context
from athenaeum.provider import (
    AnthropicBatchClientBackend,
    TransientAPIError,
    is_api_error,
    is_not_found,
    is_sdk_error,
    is_unreadable_response,
    response_text,
    text_or_truncated,
    with_retry,
)
from athenaeum.questions_aside import about_pages_to_come, for_the_public_queue
from athenaeum.queue_privacy import answered_page
from athenaeum.relatedness import run_index as relatedness_run_index
from athenaeum.relatedness import stamp_related_edges
from athenaeum.relevance_classify import gate_classified_entities, gate_update_actions
from athenaeum.relevance_policy import RelevancePolicy, gate_raw_content
from athenaeum.relevance_policy_file import load_relevance_policy
from athenaeum.run_settings import resolve_batch_failure_report_after
from athenaeum.schema_amendment_proposals import record_field_group_misfits
from athenaeum.schemas import validate_wiki_meta
from athenaeum.screening import keep_note_access, note_access
from athenaeum.self_resolving import flag_self_resolving_claims
from athenaeum.spend import BATCH_RETENTION_DAYS
from athenaeum.spend_settings import resolve_spend_ledger_enabled
from athenaeum.storage import (
    BackendError,
    ReadOnlySurfaceError,
    content_reader_for,
    dir_view,
    discarded_page_types,
    facade_for,
    hold_counts,
    local,
    note_vault_page,
    off_page_fields,
    refuse_read_only_write,
    remove_file,
    screen_raw_for_read,
)
from athenaeum.store_links import admit_page_write
from athenaeum.strict_notes import (
    PAGE_FAILED,
    Hold,
    hold_after_model,
    hold_before_model,
    hold_for_private_page,
    private_pages,
)
from athenaeum.stricter_note import (
    WITHHELD,
    NoteGuard,
    NotPlacedError,
    asked_openly,
    card_kept,
    guard_for,
    keep_off_pages,
    keep_pointers,
    kept_apart,
    ledger_ref,
    ledger_text,
    log_failure,
    note_done,
    private_ref,
    rests_on_a_guard,
)
from athenaeum.structured_upsert import (
    STATUS_APPLIED,
    STATUS_REFUSED,
    tier0_structured_upsert,
)
from athenaeum.tier0_marks import record_correspondent_contact
from athenaeum.tiers import (
    PREAMBLE_ONLY_WHY,
    TIER2_ADDRESS_RESOLVED_MARKER,
    TIER2_ADDRESS_UNRESOLVED_MARKER,
    PreambleOnlyResponseError,
    Tier2ParseStats,
    TruncatedCreateResponseError,
    access_is_stricter_than_default,
    address_questions,
    attach_contradiction_writeback_copy,
    capped_claim_escalations,
    check_page_size_gate,
    classify_read_end,
    existing_body_needs_full_echo,
    first_names,
    for_answered_page,
    gate_create_name_classifications,
    hint_claim_cap,
    hold_past_cap,
    join_claims,
    late_person_claims,
    late_person_passages,
    left_out_escalations,
    mark_namesakes,
    note_excerpt,
    note_start,
    parked,
    parse_merge_ops_response,
    parse_tier2_entities,
    partition_code_artifact_classifications,
    past_cap_updates,
    person_aliases,
    put_update,
    refuse_merge_that_drops_page,
    resolve_address_named_classifications,
    stamp_merge_provenance,
    text_so_far,
    tier1_programmatic_match,
    tier2_classify,
    tier2_reclassify_larger_budget,
    tier2_request_params,
    tier3_create,
    tier3_create_params,
    tier3_entity_from_response,
    tier3_merge,
    tier3_merge_full,
    tier3_merge_params,
    tier4_escalate,
    truncated_create_escalation,
    unread_passages,
    unwritten_claim_escalation,
    unwritten_update_escalation,
    without_addresses,
)
from athenaeum.wiki_write_guard import guard_entity_write_type

if TYPE_CHECKING:
    from athenaeum.person_registry import PersonRegistry
    from athenaeum.pii import ExcludedRecordIndex
    from athenaeum.provider import Anthropic

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Issue athenaeum#1657: create-name-variant evidence, duplicated from
# athenaeum.name_structure because this module cannot import it.
# ---------------------------------------------------------------------------
#
# tiers.gate_create_name_classifications' `variant_candidate_builder`
# parameter (see that function's own docstring for the full account) takes a
# caller-injected evidence builder rather than importing
# athenaeum.name_structure.collect_create_name_variant_candidates directly,
# because name_structure has its own pre-existing, unrelated edge into
# athenaeum.pending_merges (issue athenaeum#1577's write_pending_merge call),
# and pending_merges -> audit_on_touch -> audit -> batch -> tiers already
# reaches back here -- so a batch -> name_structure edge (this module, EITHER
# top-level or function-local; both count for
# tests/test_import_graph_acyclic.py's SCC guard) closes a cycle spanning
# {batch, tiers, audit, audit_on_touch, pending_merges, name_structure}.
# librarian.py sits strictly above that cycle and injects the REAL
# name_structure implementation instead; this module cannot, so it injects
# this small, deliberately-duplicated equivalent. Both are locked together
# by tests/test_create_name_variant_gate_1657.py's parity test -- update both
# in the same commit if the matching rule or the size-threshold arithmetic
# ever changes.
_BATCH_QUALIFIER_RE = re.compile(r"^(?P<base>.+?)\s*\((?P<qualifier>[^()]+)\)$")
_BATCH_GROUP_QUALIFIERS: frozenset[str] = frozenset(
    {"team", "desk", "rota", "crew", "squad", "staff", "the team"}
)


def _batch_normalize_name(name: str) -> str:
    """Duplicate of ``athenaeum.name_structure.normalize_name``."""
    return " ".join(name.split()).casefold()


def _batch_is_create_name_variant(create_name: str, matched_name: str) -> bool:
    """Duplicate of
    ``athenaeum.name_structure.is_create_name_variant_of_matched_page``.
    """
    matched_norm = _batch_normalize_name(matched_name)
    match = _BATCH_QUALIFIER_RE.match(create_name.strip())
    if match is not None:
        base = match.group("base").strip()
        qualifier = match.group("qualifier").strip()
        if (
            base
            and qualifier
            and _batch_normalize_name(qualifier) not in _BATCH_GROUP_QUALIFIERS
            and _batch_normalize_name(base) == matched_norm
        ):
            return True
    create_tokens = _batch_normalize_name(create_name).split()
    matched_tokens = matched_norm.split()
    if not create_tokens or not matched_tokens:
        return False
    if len(create_tokens) <= len(matched_tokens):
        shorter, longer = create_tokens, matched_tokens
    else:
        shorter, longer = matched_tokens, create_tokens
    return longer[: len(shorter)] == shorter


@dataclass(frozen=True)
class _BatchCreateNameVariantCandidate:
    """Duplicate of ``athenaeum.name_structure.CreateNameVariantCandidate``."""

    uid: str
    name: str
    entity_type: str
    body_chars: int
    within_threshold: bool


def _batch_collect_create_name_variant_candidates(
    create_name: str,
    tier1_matched_entities: "Sequence[tuple[str, str, Path]]",
    observation: str,
    config: dict[str, Any] | None,
) -> list[_BatchCreateNameVariantCandidate]:
    """Duplicate of
    ``athenaeum.name_structure.collect_create_name_variant_candidates`` --
    injected as this transport's ``variant_candidate_builder`` (see the
    banner comment above this section for why this module cannot call the
    real one).
    """
    seen_uids: set[str] = set()
    candidates: list[_BatchCreateNameVariantCandidate] = []
    for name, uid_or_name, fpath in tier1_matched_entities:
        if uid_or_name in seen_uids:
            continue
        if not _batch_is_create_name_variant(create_name, name):
            continue
        try:
            text = _read_page_text(fpath)
        except (OSError, UnicodeDecodeError, BackendError, local.LocalRefusal):
            continue
        if text is None:
            continue
        meta, body = parse_frontmatter(text)
        display_name = meta.get("name")
        if not (isinstance(display_name, str) and display_name):
            display_name = name
        seen_uids.add(uid_or_name)
        candidates.append(
            _BatchCreateNameVariantCandidate(
                uid=uid_or_name,
                name=display_name,
                entity_type=resolve_page_type(meta),
                body_chars=len(body),
                within_threshold=(len(body) + len(observation))
                <= resolve_page_size_threshold_chars(config),
            )
        )
    return candidates


#: Characters per token for the submit-time input estimate. A reservation is
#: an ESTIMATE by construction — the exact figure only exists once the batch
#: returns — so this deliberately uses the standard ~4-chars-per-token
#: approximation over the assembled payloads rather than pulling in a
#: tokenizer. The settlement record carries the estimate-vs-actual delta, so
#: the accuracy of this constant is measurable from the ledger rather than
#: being an article of faith.
_CHARS_PER_TOKEN = 4.0


def _same_dir(left: Path, right: Path) -> bool:
    """Whether two paths name one directory (athenaeum#3919), however each is spelled."""
    probe = storage.local.probe
    return probe(left).resolved == probe(right).resolved


def _ledger_batch_ids() -> set[str]:
    """Every batch id a spend-ledger row already accounts for.

    Read from the path the librarian's writers resolve (no config).
    """
    return {
        batch_id
        for row in spend.read_ledger(spend.resolve_ledger_path(None))
        for batch_id in row.get("batch_ids") or []
    }


def _recorded_batch_ids(store: storage.StorageFacade, cache_dir: Path) -> set[str]:
    """Batches whose cost is recorded: in the spend ledger, or settled with counts."""
    return _ledger_batch_ids() | {
        str(r.get("batch_id"))
        for r in spend.read_reservation_ledger(store, cache_dir=cache_dir)
        if r.get("booking")
    }


def _restore_orphans(
    store: storage.StorageFacade,
    *,
    cache_dir: Path,
    config: dict[str, object] | None,
) -> None:
    """Rebuild the handle of a batch only its reservation record names."""
    handles = batch_state.load(cache_dir)
    for record in spend.counted_reservations(store, cache_dir=cache_dir):
        orphan = record.get("orphan")
        batch_id = str(record.get("batch_id"))
        if not orphan or batch_id in handles:
            continue
        refs = {
            cid: batch_state.RefRecord(**entry)
            for cid, entry in (orphan.get("refs") or {}).items()
        }
        if batch_state.record_handle(
            cache_dir,
            batch_id=batch_id,
            knob=str(record.get("knob") or ""),
            refs=refs,
            config=cast("dict[str, Any] | None", config),
            work=orphan.get("work"),
            supersedes=str(orphan.get("supersedes") or ""),
            now=datetime.fromisoformat(str(record["ts"])),
        ):
            batch_state.extend_lease(
                cache_dir, batch_id, config=cast("dict[str, Any] | None", config)
            )
            log.warning(
                "batch %s: restored its pending handle from the reservation "
                "record (athenaeum#4188)",
                batch_id,
            )


def reconcile_batch_spend(
    store: storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    cache_dir: Path | None = None,
    now: "datetime | None" = None,
) -> None:
    """Finish the spend records an interrupted run left behind (athenaeum#4188).

    Run at the start of a run. Idempotent on the batch id:

    - a settlement carrying token counts whose batch is in no spend-ledger row
      is written to the spend ledger now, however old, dated at its settlement
      and marked ``booked_late``. The ledger decides under its own lock, so a
      second sweep, or the collecting run's own later row, leaves the batch out;
    - a reservation carrying an orphaned batch gets its handle back;
    - a reservation still open although the ledger has its batch is settled;
    - a reservation with no handle, older than the batch retention window, is
      settled at its estimate.
    """
    cache_dir = cache_dir if cache_dir is not None else batch_state.resolve_cache_dir()
    records = spend.read_reservation_ledger(store, cache_dir=cache_dir)
    if not records:
        return
    replay = resolve_spend_ledger_enabled(None)
    at = now or datetime.now(timezone.utc)
    ledger_ids = _ledger_batch_ids()

    def _stamp(record: dict[str, Any]) -> "datetime | None":
        try:
            stamp = datetime.fromisoformat(str(record.get("ts")))
        except ValueError:
            return None
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)

    def _age_days(record: dict[str, Any]) -> float | None:
        stamp = _stamp(record)
        return None if stamp is None else (at - stamp).total_seconds() / 86400.0

    for record in records:
        booking = record.get("booking")
        batch_id = str(record.get("batch_id") or "")
        if not replay or not isinstance(booking, dict) or batch_id in ledger_ids:
            continue
        usage = TokenUsage()
        usage.book_batch(
            batch_id, str(record.get("knob") or ""), booking.get("tokens") or []
        )
        if spend.record_spend(
            usage,
            run_type=booking.get("run_type") or spend.RUN_TYPE_LIBRARIAN,
            provider="api",  # only the API provider runs batches
            ts=_stamp(record) or at,
            late=True,
        ):
            log.warning(
                "batch %s: booked its cost to the spend ledger — the run that "
                "collected it stopped first (athenaeum#4188)",
                batch_id,
            )
            ledger_ids.add(batch_id)

    _restore_orphans(store, cache_dir=cache_dir, config=config)
    reservation = _SpendReservation(store=store, config=config, cache_dir=cache_dir)
    handles = batch_state.load(cache_dir)
    for record in spend.outstanding_reservations(store, cache_dir=cache_dir):
        batch_id = str(record.get("batch_id"))
        knob = str(record.get("knob") or "")
        age = _age_days(record)
        if batch_id in ledger_ids:
            reservation.settle_at_estimate(batch_id=batch_id, knob=knob, reason="booked")
        elif batch_id not in handles and age is not None and age > BATCH_RETENTION_DAYS:
            log.warning(
                "batch %s: closing a reservation of $%.4f that no handle covers "
                "and that is past the %.0f-day retention window (athenaeum#4188)",
                batch_id,
                float(record.get("est_usd") or 0.0),
                BATCH_RETENTION_DAYS,
            )
            reservation.settle_at_estimate(
                batch_id=batch_id, knob=knob, reason="no-handle-retention-expired"
            )


def _parent_store(
    root_store: storage.StorageFacade | None,
    knowledge_store: storage.StorageFacade | None,
    wiki_dir: Path,
    function: str,
) -> storage.StorageFacade:
    """The store over the parent of the run's wiki folder *wiki_dir* (athenaeum#3919).

    *root_store* is the run's store when the wiki is its default one and the store is
    rooted at the wiki's parent; otherwise *knowledge_store* is the store the caller
    holds over that folder (the librarian run passes the store its batch block holds
    open, see :func:`athenaeum.librarian._batch_knowledge_scope`). With neither there is
    no store to read the knowledge root through, so this raises :class:`TypeError`
    rather than turning the folder back into a store.
    """
    if root_store is not None:
        return root_store
    if knowledge_store is None:
        raise TypeError(
            f"{function}(): the wiki {str(wiki_dir)!r} is not the default wiki of the "
            "store it was given, so pass knowledge_store=, the store over its parent "
            "folder (athenaeum#3919)"
        )
    return knowledge_store


@dataclass
class _SpendReservation:
    """Records a batch's committed-but-unbilled cost (issue athenaeum#1147).

    ``TokenUsage.add_batch_tokens`` fires at COLLECT. Under the athenaeum#1138
    submit/collect split the submitting run's ``usage`` therefore never sees
    the cost of the batch it just submitted — and that cost is committed
    server-side and cannot be halted, so ``spend.ceiling_tripped`` is
    structurally blind to it.

    The three moments must not be collapsed: reserve at submit, settle at
    collect, and count outstanding reservations at ceiling-check time. This
    object owns the first two; :func:`athenaeum.spend.ceiling_tripped` owns
    the third.
    """

    store: storage.StorageFacade
    config: dict[str, object] | None
    cache_dir: Path | None = None
    #: Repeated on a row booked late (athenaeum#4188).
    run_type: str = ""

    def reserve(
        self,
        *,
        batch_id: str,
        knob: str,
        requests: list[BatchRequest],
        orphan: dict[str, Any] | None = None,
    ) -> bool:
        if not batch_id:
            return False
        est_in, est_out, model = _estimate_batch_tokens(
            requests,
            config=self.config,
            store=self.store,
            cache_dir=self.cache_dir,
        )
        # AC5: priced at the 50%-DISCOUNTED batch rate. Pricing a batch
        # reservation at the synchronous rate trips the ceiling roughly 2x too
        # early and defeats the entire purpose of the epic. Routed through
        # ``TokenUsage`` rather than a local multiplication so there is exactly
        # one pricing site in the codebase, and the discount, the cache
        # multipliers, and the per-model rate table all compose the same way
        # they do for real spend.
        priced = TokenUsage()
        priced.add_batch_tokens(est_in, est_out, model=model, knob=knob)
        return spend.record_reservation(
            self.store,
            batch_id=batch_id,
            knob=knob,
            est_input_tokens=est_in,
            est_output_tokens=est_out,
            est_usd=priced.estimated_cost_usd,
            model=model,
            requests=len(requests),
            orphan=orphan,
            config=cast("dict[str, Any] | None", self.config),
            cache_dir=self.cache_dir,
        )

    def settle_measured(
        self,
        *,
        batch_id: str,
        knob: str,
        counts: list[dict[str, Any]],
        result_types: dict[str, int] | None = None,
    ) -> None:
        """Close the reservation with the collected batch's token *counts*.

        A batch whose every request came back ``expired`` books nothing, so
        the actual is genuinely ZERO — which is correct: the API documents an
        expired request as not billed (AC6). The record says so explicitly
        rather than leaving a reader to infer it from a zero.

        The record also carries *counts* (athenaeum#4188), and is written even
        when nothing was reserved (a run killed between the handle and the
        reservation), so the cost stays recoverable.
        """
        records = spend.read_reservation_ledger(self.store, cache_dir=self.cache_dir)
        if any(
            r.get("batch_id") == batch_id
            and r.get("state") == spend.RESERVATION_STATE_SETTLED
            for r in records
        ):
            return  # already settled: never a second settlement
        priced = TokenUsage()
        priced.book_batch(batch_id, knob, counts)
        types = result_types or {}
        record = self._outstanding(batch_id)
        spend.record_settlement(
            self.store,
            batch_id=batch_id,
            knob=knob,
            actual_input_tokens=priced.batch_input_tokens,
            actual_output_tokens=priced.batch_output_tokens,
            actual_usd=priced.estimated_cost_usd,
            est_usd=None if record is None else float(record.get("est_usd") or 0.0),
            reason="collected",
            actual_source=(
                "expired"
                if not priced.estimated_cost_usd and set(types) == {"expired"}
                else "measured"
            ),
            booking={"tokens": counts, "run_type": self.run_type}
            if priced.total_tokens or priced.billable_tokens
            else None,
            config=cast("dict[str, Any] | None", self.config),
            cache_dir=self.cache_dir,
        )

    def settle_at_estimate(self, *, batch_id: str, knob: str, reason: str) -> None:
        """Close a reservation whose actual is unknowable (AC6).

        A handle retired uncollected (athenaeum#1146: past retention,
        unretrievable, or with no applicable context) never yields a real
        figure — but the batch DID run and WAS billed. Settling at zero would
        under-report real spend; leaving it open would leak a permanent
        phantom charge against every future ceiling check. Settling at the
        estimate is the honest close, and ``actual_source="estimate"`` makes
        it distinguishable from a measured one.
        """
        record = self._outstanding(batch_id)
        est_usd = float(record.get("est_usd") or 0.0) if record else 0.0
        est_in = int(record.get("est_input_tokens") or 0) if record else 0
        est_out = int(record.get("est_output_tokens") or 0) if record else 0
        if record is None:
            return
        self._settle(
            batch_id=batch_id,
            knob=knob,
            actual_in=est_in,
            actual_out=est_out,
            actual_usd=est_usd,
            reason=reason,
            actual_source="estimate",
        )

    def _outstanding(self, batch_id: str) -> dict[str, Any] | None:
        for record in spend.outstanding_reservations(
            self.store, cache_dir=self.cache_dir
        ):
            if record.get("batch_id") == batch_id:
                return record
        return None

    def _settle(
        self,
        *,
        batch_id: str,
        knob: str,
        actual_in: int,
        actual_out: int,
        actual_usd: float,
        reason: str,
        actual_source: str,
    ) -> None:
        record = self._outstanding(batch_id)
        if record is None:
            # Nothing outstanding: either this batch was never reserved (a
            # caller with no reservation context) or it already settled.
            # Writing a second settlement would double-count in any future
            # reader, so this is a deliberate no-op.
            return
        spend.record_settlement(
            self.store,
            batch_id=batch_id,
            knob=knob,
            actual_input_tokens=max(0, actual_in),
            actual_output_tokens=max(0, actual_out),
            actual_usd=max(0.0, actual_usd),
            est_usd=float(record.get("est_usd") or 0.0),
            reason=reason,
            actual_source=actual_source,
            config=cast("dict[str, Any] | None", self.config),
            cache_dir=self.cache_dir,
        )


def _estimate_batch_tokens(
    requests: list[BatchRequest],
    *,
    config: dict[str, object] | None,
    store: storage.StorageFacade | None = None,
    cache_dir: Path | None = None,
) -> tuple[int, int, str | None]:
    """Estimate ``(input, output, model)`` for an assembled batch (AC2).

    INPUT comes from the assembled request payloads — the prompts are in hand
    at submit time, so this is the closest thing to a measurement available
    before the batch returns.

    OUTPUT follows the :func:`athenaeum.drain_advisor.observed_tokens_per_file`
    precedent: the recent spend ledger's observed output-tokens-per-file,
    falling back to that module's documented default when there is no usable
    history. Capped per request by its own ``max_tokens``, which the model
    cannot exceed — so a batch of small-budget requests is not estimated as if
    every one ran to the corpus-wide average.
    """
    if not requests:
        return 0, 0, None
    from athenaeum import drain_advisor

    est_input = 0
    for request in requests:
        params = request.params
        text_len = 0
        system = params.get("system")
        if isinstance(system, str):
            text_len += len(system)
        elif isinstance(system, list):
            text_len += sum(
                len(block.get("text", "")) for block in system if isinstance(block, dict)
            )
        for message in params.get("messages", []) or []:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                text_len += len(content)
            elif isinstance(content, list):
                text_len += sum(
                    len(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict)
                )
        est_input += int(text_len / _CHARS_PER_TOKEN)

    observed_output = drain_advisor.DEFAULT_AVG_OUTPUT_TOKENS_PER_FILE
    try:
        ledger_path = spend.resolve_ledger_path(
            cast("dict[str, Any] | None", config),
            cache_dir=cache_dir,
            store=store,
        )
        observed = drain_advisor.observed_tokens_per_file(spend.read_ledger(ledger_path))
        if observed is not None:
            observed_output = observed[1]
    except Exception as exc:  # noqa: BLE001 — an estimate must never break a submit
        log.debug(
            "batch output estimate fell back to the default (%s): %s",
            type(exc).__name__,
            exc,
        )

    est_output = 0
    for request in requests:
        budget = request.params.get("max_tokens")
        cap = budget if isinstance(budget, int) and budget > 0 else None
        per_request = observed_output if cap is None else min(observed_output, cap)
        est_output += int(per_request)

    model = requests[0].params.get("model")
    return est_input, est_output, model if isinstance(model, str) else None


def _live_call_error(raw: RawFile, exc: Exception) -> tuple[RawFile, str, str, str]:
    """A ``request_errors`` entry for a live classify call that raised.

    The provider's error type where it gives one, so an error about the request
    counts toward setting the file aside and an outage only makes it wait.
    """
    root = exc.__cause__ or exc
    body = getattr(root, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    error_type = error.get("type") if isinstance(error, dict) else None
    return raw, str(error_type or type(root).__name__), str(exc), ""


def orphaned_refs(
    store: storage.StorageFacade, *, cache_dir: Path | None = None
) -> set[str]:
    """Files of a submitted batch that only its reservation record names."""
    handles = batch_state.load(cache_dir or batch_state.resolve_cache_dir())
    return {
        str(entry.get("ref"))
        for record in spend.counted_reservations(store, cache_dir=cache_dir)
        if record.get("orphan") and str(record.get("batch_id")) not in handles
        for entry in (record["orphan"].get("refs") or {}).values()
    }


class _BatchItemError(Exception):
    """A required per-request batch result was errored/canceled/expired."""


class _PageGone(Exception):
    """The page a note updates went away after its batch was sent."""


def _note_request_error(
    result: "BatchRunResult", st: "_FileState", results: Any, cid: str
) -> None:
    """Record why the provider errored *st*'s request *cid*, if it did."""
    error = getattr(results, "errors", {}).get(cid)
    if error is not None:
        fault = getattr(results, "fault_of", lambda _cid: "")(cid)
        result.request_errors[st.raw.ref] = (st.raw, *error, fault)


@dataclass
class _FileState:
    """Per-raw-file bookkeeping across the batch phases."""

    raw: RawFile
    #: The note's own ``access:`` level, read before its text is flagged.
    note_access: str = ""
    matched: list[tuple[str, str, Path]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    actions: list[EntityAction] = field(default_factory=list)
    t2_id: str | None = None
    create_ids: list[tuple[str, EntityAction]] = field(default_factory=list)
    # (custom_id, action, page_path, meta-parsed-at-assembly,
    #  existing_body-read-at-assembly). Issue athenaeum#469: existing_body is retained
    #  so the patch-mode ops can be applied deterministically at finalize.
    merge_ids: list[tuple[str, EntityAction, Path, dict, str]] = field(
        default_factory=list
    )
    sync_merges: list[EntityAction] = field(default_factory=list)
    # Issue athenaeum#1175: tier-3 CREATES that take the synchronous path because
    # the ``write`` knob is not batched this run. The merge counterpart
    # (``sync_merges``) already existed for same-page groups; this is its
    # create-side twin, and both run through the same finalize-time budget
    # gate.
    sync_creates: list[EntityAction] = field(default_factory=list)
    # Issue athenaeum#1175: classifications produced SYNCHRONOUSLY because the
    # ``classify`` knob is not batched this run. ``None`` means "this file's
    # classifications come from the tier-2 batch response"; a list means they
    # are already parsed and the batch-response path is skipped entirely
    # (including its athenaeum#476 truncation retry, which ``tier2_classify``
    # performs for itself).
    classified: list[Any] | None = None
    created: list[WikiEntity] = field(default_factory=list)
    # Issue athenaeum#1126: Tier-4 escalations for declined address-shaped
    # classifications, built at classification time and flushed at finalize
    # (in BOTH branches that unlink the raw file) so the fact survives even
    # when the declined address was this file's only classification. Issue
    # athenaeum#1182 reuses this SAME carrier (not a parallel channel) for
    # page-size-gate suppressions found at batch-assembly time (before a
    # merge item is ever built) -- despite the field name, this is the
    # general "escalation raised before finalize, for this file" list; both
    # kinds are flushed identically and both count toward
    # BatchRunResult.escalated.
    address_escalations: list[EscalationItem] = field(default_factory=list)
    #: The new private pages the model read in the note, made or not.
    private_names: set[str] = field(default_factory=set)
    failed: bool = False
    done: bool = False
    # athenaeum#4542: the synchronous transport's drop bookkeeping. A note Tier 0 handled
    # without a page change is not a drop. ``relevance_drops`` are ``(reason, excerpt)``
    # of the items the relevance policy left out; rows are written when the note is done
    # with, never before: ``drops restore`` looks for the copy of the file by the row's time.
    handled_no_op: bool = False
    relevance_drops: list[tuple[str, str]] = field(default_factory=list)
    # Issue athenaeum#2360: pages updated by the tier-0 structured upsert, and
    # whether a refusal means the raw must stay on disk.
    updated_uids: list[str] = field(default_factory=list)
    retain_raw: bool = False
    # Set when the budget re-check at phase-2 assembly or before the
    # finalize-time sync merges defers this file (athenaeum#220): raw stays on
    # disk, ref goes to the deferred manifest, nothing is written.
    deferred: bool = False
    # Issue athenaeum#1144: this file's batch was still running at the run's
    # wall-clock deadline. Distinct from ``deferred`` (never submitted, no
    # spend) and from ``failed`` (submitted and lost): the work is submitted,
    # PAID FOR, and recoverable from the athenaeum#1143 handle by a later run's
    # collect pass. Raw stays on disk, nothing is written, and a lease keeps
    # the next run from resubmitting it.
    in_flight: bool = False
    # Issue athenaeum#2653: the tier-2 person-hint candidates built at assembly
    # (the same ``build_person_hints`` the synchronous transport calls).
    # ``None`` on a state rebuilt from a resume handle; recomputed at parse time.
    hint_set: PersonHintSet | None = None
    #: athenaeum#4513: the uids offered as hints at submit, read back from a
    #: classify handle. ``None`` on a handle that did not record them.
    hinted_at_submit: list[str] | None = None


@dataclass
class BatchRunResult:
    """Aggregate outcome of :func:`process_batch_run`."""

    created: int = 0
    updated: int = 0
    escalated: int = 0
    skipped: int = 0
    #: Files that dropped ALL entities on unparseable Tier-2 JSON, even after
    #: the athenaeum#472 control-character repair pass. (The batch transport cannot
    #: retry a single request synchronously, so repair is its only recovery
    #: mechanism — the sync path additionally retries once.)
    degraded: int = 0
    #: Files that dropped ALL entities because the Tier-2 response was
    #: TRUNCATED at the output-token budget (``stop_reason == "max_tokens"``),
    #: leaving an unterminated array (issue athenaeum#476). Kept SEPARATE from
    #: ``degraded`` (a genuine parse failure). The batch transport cannot retry
    #: a single request with a bigger budget synchronously, so a truncated
    #: file is preserved and retried on the next run — but the raised default
    #: ``max_tokens`` (athenaeum#476) makes a truncation far rarer to begin with.
    truncated: int = 0
    #: Issue athenaeum#1248: Tier-3 merges the ``log_demote`` disposition
    #: actually moved into the preserved-log area, across BOTH of this
    #: transport's merge-dispatch sites — the batch-submission assembly
    #: loop (an over-threshold page never becomes a batch request) and the
    #: finalize-time ``sync_merges`` fallback (mirrors the synchronous
    #: transport's ``tier3_derive_actions`` exactly). Derived from the same
    #: per-file escalations flushed via ``tier4_escalate`` (by
    #: ``conflict_type == "oversize_log_demote"``), the same way
    #: ``athenaeum.models.ProcessingResult.oversize_log_demoted`` is.
    #:
    #: Issue athenaeum#2550 removed this field's two siblings,
    #: ``oversize_suppressed`` and ``oversize_split`` — see that model
    #: field's docstring for why.
    oversize_log_demoted: int = 0
    #: Issue athenaeum#1196: NEW entity writes this run's finalize loop refused
    #: because their ``type`` was outside declared ∪ ``KNOWN_TYPES`` (the
    #: write-boundary guard — see ``athenaeum.wiki_write_guard``). Not
    #: counted in ``created``.
    type_rejected: int = 0
    #: Issue athenaeum#1949: Tier-3 merge writes this run's routing guard
    #: REFUSED because they targeted a person page other than the raw note's
    #: own named correspondent, whose page received no write at all. Mirrors
    #: ``athenaeum.models.ProcessingResult.misrouted_updates_prevented`` on
    #: the synchronous transport, and is excluded from ``updated`` for the
    #: same reason: a refused write never reached disk.
    misrouted_prevented: int = 0
    #: Writes refused because the page lives on a ``read_only`` surface
    #: (athenaeum#2621); the raw file is retained, never deleted.
    read_only_refused: int = 0
    #: athenaeum#4222: ``ref -> (raw, error type, message, fault group)`` per
    #: file whose request got no message (see
    #: :meth:`~athenaeum.batch_transport.BatchResults.fault_of`).
    request_errors: dict[str, tuple[RawFile, str, str, str]] = field(
        default_factory=dict
    )
    failed_refs: list[str] = field(default_factory=list)
    #: ``ref -> (raw, label, whether a page was written)`` of notes kept for a private store
    #: (athenaeum#4486), for the ledger a live run keeps of them.
    kept_notes: dict[str, tuple[RawFile, str, bool]] = field(default_factory=dict)
    #: ``ref -> what happened to the page`` of those whose page somebody changed meanwhile
    #: (athenaeum#4593). They are in ``kept_notes`` and ``failed_refs`` too.
    page_changed: dict[str, str] = field(default_factory=dict)
    #: athenaeum#4002: the notes that stay in ``raw/`` because a page of them was held for
    #: privacy, by ref. One that also failed is in ``failed_refs`` too.
    privacy_held: dict[str, HeldNote] = field(default_factory=dict)
    #: athenaeum#4490: failed notes whose private card could not be written.
    unplaced: list[RawFile] = field(default_factory=list)
    #: Stricter notes kept because their new page was refused (athenaeum#4490).
    refused: list[RawFile] = field(default_factory=list)
    #: Every note that was worked through and stays in ``raw/``, for whatever reason: its
    #: text is not released to the next commit (athenaeum#3178).
    retained_refs: list[str] = field(default_factory=list)
    deferred_refs: list[str] = field(default_factory=list)
    #: Issue athenaeum#1144: files whose batch was still in flight when the run's
    #: wall-clock deadline arrived. Kept SEPARATE from ``failed_refs`` (which
    #: means "retry from scratch next run") and from ``deferred_refs`` (which
    #: means "never submitted, no spend"): this cohort is submitted and billed,
    #: and a later run collects it from the recorded handle rather than
    #: redoing it. Conflating the three would either double-bill the cohort or
    #: report committed spend as wasted.
    in_flight_refs: list[str] = field(default_factory=list)
    #: Batch ids left running at the deadline, in submit order — the handles
    #: recorded for them.
    in_flight_batch_ids: list[str] = field(default_factory=list)
    #: athenaeum#4159: a between-files deadline check stopped the run. The files
    #: not reached are in ``in_flight_refs`` (held by a handle) or
    #: ``deferred_refs`` (no paid result to keep).
    deadline_tripped: bool = False
    #: athenaeum#4159: files fully finalized by this call.
    files_done: int = 0


@dataclass
class _ResumedWork:
    """A previously-submitted batch's results, re-entering :func:`process_batch_run`.

    Issue athenaeum#1145. The collect path does NOT get its own write path: it
    hands the pipeline a set of already-built :class:`_FileState` objects plus
    the results the batch produced, and the SAME body runs from there —
    classification parsing, tier-3 assembly, the spend ceiling, and finalize,
    with its per-file "all calls succeeded before anything is written"
    guarantee and its raw-unlink-on-success. AC2 is structural, not a
    convention someone has to remember.

    Two entry points, one per knob:

    - a ``classify`` handle supplies *t2_results* and leaves *t3_results*
      ``None``, so the run parses the classifications, assembles a NEW tier-3
      batch, and submits it — the pipelining case (AC7), still subject to the
      spend ceiling and to athenaeum#1144's deadline;
    - a ``write`` handle supplies *t3_results* over states whose
      ``create_ids`` / ``merge_ids`` were restored from the handle, so the run
      goes straight to finalize.
    """

    states: list["_FileState"]
    t2_results: dict[str, Any] = field(default_factory=dict)
    #: ``None`` means "assemble and submit tier-3 normally".
    t3_results: dict[str, Any] | None = None
    #: athenaeum#4159: the handle these results came from. It is narrowed as
    #: files finish, so whatever is not reached stays collectable.
    batch_id: str = ""


#: Version of the opaque ``work`` document :func:`_record_submitted` writes onto
#: an athenaeum#1143 handle. Bumped only for a shape change an older reader could
#: misread; an unknown version is ignored (the handle then retires uncollected
#: and its refs are re-claimed from scratch, which is safe — never silent).
WORK_DOC_VERSION = 1


def _note_access(raw: RawFile) -> str:
    """The ``access:`` level *raw* carries, or ``""``."""
    return note_access(raw.content)


def _action_to_json(action: EntityAction) -> dict[str, Any]:
    return {
        "kind": action.kind,
        "name": action.name,
        "entity_type": action.entity_type,
        "tags": list(action.tags),
        "access": action.access,
        "existing_uid": action.existing_uid,
        "observations": action.observations,
        **({"others": list(action.others)} if action.others else {}),
        # Issue athenaeum#2653: a hint-derived action keeps its verify guards
        # (tier-3 presence_only / verify note) across a spilled work document.
        "from_person_hint": action.from_person_hint,
        "cut_from_name": list(action.cut_from_name),
        "new_uid": action.new_uid,
    }


def _action_from_json(raw: Any) -> EntityAction | None:
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    name = raw.get("name")
    if kind not in ("create", "update") or not isinstance(name, str) or not name:
        return None
    tags = raw.get("tags")
    uid = raw.get("existing_uid")
    cut = raw.get("cut_from_name")
    return EntityAction(
        kind=kind,
        name=name,
        entity_type=str(raw.get("entity_type") or ""),
        tags=[str(t) for t in tags] if isinstance(tags, list) else [],
        access=str(raw.get("access") or ""),
        existing_uid=uid if isinstance(uid, str) else None,
        observations=str(raw.get("observations") or ""),
        others=tuple(str(n) for n in raw.get("others") or ()),
        # Absent on a work document written before athenaeum#2653: not a hint.
        from_person_hint=raw.get("from_person_hint") is True,
        cut_from_name=tuple(str(v) for v in cut) if isinstance(cut, list) else (),
        new_uid=str(raw.get("new_uid") or ""),
    )


def _escalation_to_json(item: EscalationItem) -> dict[str, Any]:
    return {
        "raw_ref": item.raw_ref,
        "entity_name": item.entity_name,
        "conflict_type": item.conflict_type,
        "description": item.description,
        **({"page_type": item.page_type} if item.page_type else {}),
    }


def _escalation_from_json(raw: Any) -> EscalationItem | None:
    if not isinstance(raw, dict):
        return None
    ref = raw.get("raw_ref")
    if not isinstance(ref, str) or not ref:
        return None
    return EscalationItem(
        raw_ref=ref,
        entity_name=str(raw.get("entity_name") or ""),
        conflict_type=str(raw.get("conflict_type") or ""),
        description=str(raw.get("description") or ""),
        page_type=str(raw.get("page_type") or ""),
    )


def _tier3_work_document(states: list["_FileState"]) -> dict[str, Any]:
    """Everything a later run needs to finalize a spilled tier-3 batch.

    A ``classify`` handle needs none of this — its refs are enough, because
    the collecting run re-runs the (programmatic, free) tier-0/1 pass and
    re-parses the classifications from the batch response. A ``write`` handle
    is the opposite: the parse already happened in the submitting run, and the
    per-request application context (which entity to create, which page to
    merge into, and the body the merge ops were generated against) exists
    nowhere else once that run exits.

    ``meta`` is deliberately NOT stored (only the ``needs_split`` bool the
    athenaeum#2078 size gate sets on it). It is re-parsed from the target page
    at collect time, so no YAML scalar (a date, most commonly) has to survive
    a JSON round-trip and come back as a string that ``render_frontmatter``
    would then write back differently. The body the ops apply to IS stored,
    because the ops were anchored against it. (Detecting a page that CHANGED
    under a pending handle is athenaeum#1146's job, not this one's.)
    """
    files: dict[str, Any] = {}
    for st in states:
        if not (st.create_ids or st.merge_ids):
            continue
        files[st.raw.ref] = {
            "path": str(st.raw.path),
            "skipped": list(st.skipped),
            "relevance_drops": [list(pair) for pair in st.relevance_drops],
            "escalations": [
                _escalation_to_json(e) for e in st.address_escalations
            ],
            "private_names": sorted(st.private_names),
            "sync_merges": [_action_to_json(a) for a in st.sync_merges],
            "creates": {cid: _action_to_json(a) for cid, a in st.create_ids},
            "merges": {
                cid: {
                    "action": _action_to_json(action),
                    "page_path": str(page_path),
                    "existing_body": existing_body,
                    # Issue athenaeum#2078 AC1: the oversize gate flags ``meta``
                    # in memory at assembly; ``meta`` is re-parsed at collect
                    # time, so the flag (a plain bool, JSON-safe) rides here.
                    "needs_split": _meta.get("needs_split") is True,
                }
                for cid, action, page_path, _meta, existing_body in st.merge_ids
            },
        }
    return {"version": WORK_DOC_VERSION, "files": files}


def _read_page_text(path: Path) -> str | None:
    """The page at *path* as text, or ``None`` when there is no such page."""
    raw = dir_view(path.parent).pages.read(path.name)
    return None if raw is None else raw.decode("utf-8")


def _ref_records(
    raw_by_cid: dict[str, RawFile], model_by_cid: dict[str, str | None]
) -> dict[str, batch_state.RefRecord]:
    """Build the handle's ``custom_id -> RefRecord`` map, models included.

    Hashing here rather than letting :func:`athenaeum.batch_state.record_handle`
    duck-type the ``RawFile`` is what lets the per-request MODEL ride along
    (athenaeum#1145 AC5) — ``record_handle`` accepts a ``RefRecord`` verbatim.
    """
    records: dict[str, batch_state.RefRecord] = {}
    for custom_id, raw in raw_by_cid.items():
        absolute = local.probe(raw.path).resolved
        records[custom_id] = batch_state.RefRecord(
            ref=raw.ref,
            path=str(absolute),
            content_hash=batch_state.content_hash(absolute),
            model=model_by_cid.get(custom_id),
        )
    return records


def _record_submitted(
    batch_id: str,
    refs: dict[str, batch_state.RefRecord],
    *,
    knob: str,
    cache_dir: Path,
    config: dict[str, object] | None,
    work: dict[str, Any] | None = None,
    supersedes: str = "",
) -> dict[str, Any] | None:
    """Persist an athenaeum#1143 handle as soon as the API accepts a batch.

    Written before the reservation and the first poll (athenaeum#4188), so a
    kill, a poll error or a poll timeout leaves the paid batch collectable and
    its files leased. *supersedes* is the classify batch whose files this
    write batch now holds; the handle store is updated in one write.

    Returns ``None`` when the handle is written, else the document a later run
    needs to find the batch (see :func:`athenaeum.batch_transport._abandon_unrecorded`).
    """
    try:
        written = batch_state.record_handle(
            cache_dir,
            batch_id=batch_id,
            knob=knob,
            refs=refs,
            config=cast("dict[str, Any] | None", config),
            work=work,
            supersedes=supersedes,
        )
    except Exception:  # a marker store must never crash a run
        log.exception("could not record the pending-batch handle for %s", batch_id)
        written = None
    if written is not None:
        return None
    return {
        "refs": {cid: asdict(rec) for cid, rec in refs.items()},
        "work": work,
        "supersedes": supersedes,
    }


def _book_in_flight(
    batch_id: str,
    raw_by_cid: dict[str, RawFile],
    *,
    knob: str,
    result: BatchRunResult,
) -> None:
    """Report a batch left running for a later run (its handle is recorded)."""
    result.in_flight_batch_ids.append(batch_id)
    log.warning(
        "batch %s (%s) left in flight: %d file(s) leased for collection by a "
        "later run",
        batch_id,
        knob,
        len({raw.ref for raw in raw_by_cid.values()}),
    )


def _mark_collected_handle(
    batch_id: str, *, cache_dir: Path, config: dict[str, object] | None
) -> str:
    """Move a batch's handle to collected before its results are applied.

    athenaeum#4159: a deadline trip, a signal or a hard kill during the
    per-file work leaves the paid results collectable. Returns the batch id the
    handle is keyed on, or ``""`` when there is none.
    """
    try:
        held = batch_state.mark_collected(
            cache_dir,
            batch_id,
            renew_lease=True,
            config=cast("dict[str, Any] | None", config),
        )
    except Exception:  # a marker store must never wedge a run
        log.exception("could not record the collected batch %s", batch_id)
        return ""
    return batch_id if held else ""


@dataclass
class ExcludedIndexCache:
    """The excluded-record indexes one run's address lookups share (athenaeum#4191).

    One per contacts surface, built on first need. An index scans its surface
    only on its first lookup, and a writer handed it registers what it writes.
    """

    indexes: "dict[Path, ExcludedRecordIndex]" = field(default_factory=dict)

    def get(
        self, store: storage.StorageFacade, config: dict[str, object] | None
    ) -> "ExcludedRecordIndex":
        settings = cast("dict[str, Any] | None", config)
        built = prepare_excluded_index(store, config=settings, cache_dir=None, filing=True)
        return self.indexes.setdefault(built.contacts_root, built)


@dataclass(frozen=True)
class HeldNote:
    """A note in ``raw/`` because a page of it was held for privacy (athenaeum#4002)."""

    raw: RawFile
    #: The next runs leave it alone until something that decides about it changes.
    remembered: bool
    #: Another page of it was written.
    written: bool
    #: Not remembered, and nothing else is known to be wrong with it: it is tried again later.
    waits: bool


def _retain_on_label_change(st: _FileState, page: Path) -> None:
    """A label changed while the note was compiled: *page* is not written and the raw file
    waits (athenaeum#4490)."""
    log.warning(
        "  Not written (a label changed during the compile): %s from %s", page.name, st.raw.ref
    )
    st.retain_raw = True


def _shown_error(exc: BaseException, config: Any) -> object:
    """*exc* as a log line says it. With a label rule its type, status code and request id
    only: a batch error's message can repeat text of a stricter note (athenaeum#4490)."""
    if not labelled(config):
        return exc
    found: dict[str, object] = {}
    error: BaseException | None = exc
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        for name in ("status_code", "request_id"):
            value = getattr(error, name, None)
            if isinstance(value, int) or (isinstance(value, str) and value):
                found.setdefault(name, value)
        error = getattr(error, "last_error", None) or error.__cause__
    return " ".join([type(exc).__name__, *(f"{name}={value}" for name, value in found.items())])


def _note_held(
    result: BatchRunResult,
    raw: RawFile,
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    failure: Exception | None = None,
    *,
    written: bool = False,
    other: bool = False,
) -> None:
    """When a page of *raw* was held for privacy, say so in *result* and let the next run
    leave the note alone until something that decides about it changes (athenaeum#4002).

    That it does not when the note ended with a *failure* of another kind, or with an *other*
    page refused: the rest of it is tried again.
    """
    if isinstance(failure, queue_file.QueueUnreadable):
        queue_file.note_waits(raw.ref)
    if isinstance(failure, storage.PrivateStoreAway):
        # What the note needs is on a disk that is not connected: it waits (athenaeum#4580).
        result.kept_notes[raw.ref] = (raw, stuck_ledger_mod.PRIVATE_STORE_AWAY, written)
        return
    if isinstance(failure, storage.PageChanged):
        result.kept_notes[raw.ref] = (raw, stuck_ledger_mod.PAGE_CHANGED, written)
        result.page_changed[raw.ref] = str(failure)
        return
    if not privacy_decide.was_held():
        return
    other |= failure is not None and not isinstance(
        failure, storage.HeldPublicWrite | privacy_decide.UndecidedText
    )
    remembered = not other and privacy_decide.remember_held(
        privacy_decide.held_memory(store, config),
        subject=raw.ref,
        digest=raw.read_hash,
    )
    result.privacy_held[raw.ref] = HeldNote(raw, remembered, written, waits=not other)


def _keep_note(result: BatchRunResult, st: _FileState, hold: Hold) -> None:
    """Keep the note of *st* and write nothing of it, as a live run does (athenaeum#3174)."""
    log.warning("  Raw %s is kept: %s", st.raw.ref, hold.reason)
    st.address_escalations.clear()  # they quote the note, for a public queue
    st.skipped.append(hold.label)
    st.retain_raw = st.done = True
    result.kept_notes[st.raw.ref] = (st.raw, hold.label, False)


def _actions_of(st: _FileState) -> list[EntityAction]:
    """What is done with the note of *st*, also when its work was sent by an earlier run."""
    created = [action for _cid, action in st.create_ids]
    merged = [entry[1] for entry in st.merge_ids]
    return [*created, *st.sync_creates, *merged, *st.sync_merges]


def process_batch_run(
    raw_files: list[RawFile],
    index: EntityIndex,
    store: storage.StorageFacade,
    client: Anthropic,
    valid_types: list[str],
    valid_tags: list[str],
    valid_access: list[str],
    *,
    usage: TokenUsage,
    config: dict[str, object] | None,
    max_api_calls: int,
    provider: str = "api",
    sleep: Callable[[float], None] = time.sleep,
    write_client: "Anthropic | None" = None,
    deadline: float | None = None,
    cache_dir: Path | None = None,
    resume: _ResumedWork | None = None,
    on_file_done: Callable[[RawFile, int, int, int], None] | None = None,
    batch_classify: bool = True,
    batch_write: bool = True,
    audit_hook: "Callable[[str, Path, dict[str, Any], str], object] | None" = None,
    never_ingest_manifest: AuthorityManifest | None = None,
    relevance_policy: RelevancePolicy | None = None,
    person_registry: "PersonRegistry | None" = None,
    location: str | None = None,
    knowledge_store: storage.StorageFacade | None = None,
    excluded_indexes: ExcludedIndexCache | None = None,
    tier0_marks: "Callable[[RawFile], Tier0Outcome | None] | None" = None,
) -> BatchRunResult:
    """Process the intake window through the Batch API phases (issue athenaeum#236).

    ``tier0_marks`` is the synchronous transport's Tier 0 steps after the
    structured upsert (:func:`athenaeum.tier0_marks.tier0_marks`), handed in because
    this module does not import the librarian. A file it answers for is done with
    no model call (athenaeum#4298).

    ``audit_hook`` (issue athenaeum#1627): called as ``audit_hook(uid, path,
    meta, body)`` for a merge's TARGET page immediately before the merge
    request is built/sent — both at request-ASSEMBLY time (the batched
    patch-mode request, below) and at the ``sync_merges`` FINALIZE fallback
    (unbatched write knob / same-page multi-merge / anchor-unsafe body).
    The same closure :func:`athenaeum.compile_file.process_one` is given for
    the synchronous transport — see
    :meth:`athenaeum.librarian.RunContext.build_audit_hook`, the ONE place
    it is built, so a tier-3 merge is re-audited before it rewrites a page
    regardless of which transport reaches it. ``audit_hook=None`` (every
    pre-athenaeum#1627 caller) disables the hook entirely.

    Mirrors the per-file semantics of :func:`athenaeum.compile_file.process_one`
    (tier 0/1 programmatic pass, per-file failure isolation, write-only-when-
    all-calls-succeeded, tier-4 escalation, raw deletion on success) while
    fanning the tier-2/tier-3 LLM calls out into two Messages Batch API
    submissions. See the module docstring for phase layout, budget
    semantics, and documented divergences from the synchronous loop.

    ``client`` serves the tier-2 classify batch (the ``classify`` knob).
    ``write_client`` (issue athenaeum#841) serves the tier-3 batch AND the
    synchronous same-page merge / truncation-retry fallbacks below it (the
    ``write`` knob) — ``None`` (every pre-athenaeum#841 caller) falls back to
    *client*, preserving the old single-client behavior byte-for-byte. In
    practice the two rarely differ in batch mode: the startup guard
    (:func:`athenaeum.librarian._resolve_run_config`) already rejects a
    ``classify``/``write`` combination where either resolves to
    ``claude-cli``, so both must resolve to ``api`` for a batch run to even
    start — but a distinct API key/timeout per knob is still honored.

    Issue athenaeum#483: the configured spend ceiling (athenaeum#378) is enforced at each
    phase boundary — before the tier-2 submit and before the tier-3 submit
    — since a submitted batch runs to completion server-side and cannot be
    halted mid-flight. A breach defers every not-yet-written file rather
    than submitting the next (potentially large) batch, mirroring the sync
    loop's "log loudly and defer the rest, never silently continue". The
    check is per-phase, so overshoot is bounded to at most one phase's cost
    instead of the whole run. *provider* selects the ceiling UNIT (dollars
    for the metered ``api`` path — always the case in batch mode, which is
    Anthropic-endpoint-only; tokens for ``claude-cli``).

    Issue athenaeum#1144: *deadline* is the run's wall-clock deadline as an
    absolute :func:`time.monotonic` instant, threaded down into
    :func:`execute_batch`. This is a BOUNDED WAIT, not submit-and-exit: when
    the batch ends inside the window the run continues synchronously into the
    next phase exactly as before, byte-for-byte. Only when the window runs out
    does the run persist an athenaeum#1143 handle for the still-running batch, mark
    that batch's files ``in_flight`` (NOT ``failed``, NOT ``deferred``), and
    return — so a later run collects work that is already paid for instead of
    resubmitting or discarding it. ``None`` preserves today's behaviour
    exactly: no deadline, no handle, no in-flight refs.

    *cache_dir* is where the handle store lives; ``None`` resolves it via
    :func:`athenaeum.batch_state.resolve_cache_dir`, which is what production
    wants and what keeps the submit side and a later run's collect side
    pointing at the same file.

    Issue athenaeum#1175: *batch_classify* / *batch_write* select which knobs
    this run actually batches. A knob resolved OFF takes the SYNCHRONOUS path
    inside this same function — ``tier2_classify`` per file at assembly, or
    ``tier3_create`` / ``tier3_merge`` per action at finalize — so the two can
    be mixed. The combination that matters is ``write`` batched with
    ``classify`` synchronous: ``write`` is nearly all the spend and is where a
    50% discount pays, while ``classify`` is the knob whose latency an
    operator most wants to keep interactive. Both ``True`` (every
    pre-athenaeum#1175 caller) is today's behaviour, byte-for-byte.

    Issue athenaeum#1145: *resume* re-enters this pipeline mid-way with a
    previously-submitted batch's results (see :class:`_ResumedWork`). It is
    what :func:`collect_pending_batches` uses, so a collected batch is applied
    by THIS function rather than by a second write path. When *resume* is
    supplied, *raw_files* is not read: the states come from the handle.

    Issue athenaeum#2363: *never_ingest_manifest* threads in the same
    :mod:`athenaeum.never_ingest` gate :func:`athenaeum.compile_file.process_one`
    checks for the synchronous transport. This function does not call
    ``process_one`` (it replicates the tier-0 steps inline, same as the
    ``tier0_structured_upsert`` call just below), so without this parameter
    a never-ingest-matched raw would reach Tier 2/3 classification
    unrefused on the batch transport and then be unlinked at finalize —
    both transports must refuse and retain the same files identically.
    ``None`` (every pre-athenaeum#2363 caller) is a complete no-op, matching
    :func:`athenaeum.compile_file.process_one`'s own default.

    *knowledge_store* (athenaeum#3919) is the store over the parent folder of the wiki
    *store* and *location* name. The address gate's identity records, the attribution
    context and a new page's destination are read through it, as the synchronous
    transport reads them through the store it opens over that folder. It is needed only
    when the wiki is not the default wiki of a store rooted at its parent (a surface
    elsewhere); then a call without it raises
    :class:`TypeError`. The librarian run passes it.

    Issue athenaeum#4159: *deadline* is also checked between files once results
    are in hand — in the loop that parses tier-2 results and in the finalize
    loop. Each always handles one file first (so a run makes progress), so the
    stop is bounded by one file's work per loop, plus the tier-3 assembly and
    submit of the files already parsed. Those are still submitted: the expired
    deadline leaves that batch for a later run to collect, so their parsing is
    not repeated. Collected results are written to a handle before any per-file
    work and the handle is narrowed as files finish, so a trip or a kill loses
    no paid result. A file leaves the handle just before its first page write,
    so a kill during its writes re-claims it.

    *on_file_done* is called as ``(raw, created, updated, escalated)`` after
    each file is fully finalized, with that file's own counts.
    """
    wiki_res = storage.Resolved(store, location)
    wiki_dir = store.directory("wiki", location=location)
    # athenaeum#3919: the store over the wiki's parent, which the knowledge-root reads below
    # go through: the run's store when the wiki is the default one of a store rooted there,
    # else *knowledge_store*, the store the caller holds over that folder.
    # athenaeum#4191: shared with the caller's other batches when it passes one.
    excluded_indexes = excluded_indexes or ExcludedIndexCache()
    root_store: storage.StorageFacade | None = None
    if (
        wiki_res.location in (None, storage.DEFAULT_ADAPTER_NAME)
        and _same_dir(wiki_res.store.directory(), wiki_dir.parent)
        and _same_dir(wiki_res.store.directory("wiki"), wiki_dir)
    ):
        root_store = wiki_res.store
    parent_store = _parent_store(root_store, knowledge_store, wiki_dir, "process_batch_run")
    effective_write_client = write_client if write_client is not None else client
    effective_cache_dir = (
        cache_dir if cache_dir is not None else batch_state.resolve_cache_dir()
    )
    # Issue athenaeum#1147: one reservation recorder for the whole run, shared by
    # both phase submits and by the collect path.
    reservation = _SpendReservation(
        store=store, config=config, cache_dir=effective_cache_dir, run_type=usage.run_type
    )
    from athenaeum.owner_settings import resolve_owner
    from athenaeum.storage import load_config

    owner = resolve_owner(config)
    result = BatchRunResult()

    def _expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    # athenaeum#4159: the handles holding this run's collected, unapplied results.
    t2_batch_id = t3_batch_id = ""
    if resume is not None:
        if resume.t3_results is None:
            t2_batch_id = resume.batch_id
        else:
            t3_batch_id = resume.batch_id
    # Issue athenaeum#1145: a resumed run enters with its states already built from
    # the handle, so the tier-0/1 + phase-1 assembly loop below iterates
    # nothing (its cohort was claimed and submitted by an earlier run).
    states: list[_FileState] = list(resume.states) if resume is not None else []
    # A resumed ``write`` handle arrives with its tier-3 results already in
    # hand: its classifications were parsed by the SUBMITTING run, so it must
    # skip the tier-2 parse below entirely. Not merely a wasted pass — that
    # loop sets ``st.done`` on a state it finds no actions for, and a ``done``
    # state finalizes by unlinking the raw file and writing nothing, silently
    # destroying the very work this collect exists to apply.
    _t3_seeded = resume is not None and resume.t3_results is not None
    t2_requests: list[BatchRequest] = []
    # ``custom_id -> RawFile`` for each phase, so a deadline spill can record
    # the athenaeum#1143 handle's ref map without re-deriving it from the request ids.
    t2_raw_by_cid: dict[str, RawFile] = {}
    t3_raw_by_cid: dict[str, RawFile] = {}
    # Issue athenaeum#2363 addendum: never-ingest refusals this run, accumulated
    # here (not written per-file) and merged into the on-disk window-holdout
    # ledger ONCE after the assembly loop below -- same cost discipline as
    # the sync transport's own single end-of-loop write.
    ni_holdout_updates: dict[str, dict[str, Any]] = {}

    # --- Tier 0/1 + phase-1 assembly (budget gate per file, athenaeum#220) ---
    def _guard(raw: RawFile) -> NoteGuard | None:
        return guard_for(
            raw,
            wiki_res.store,
            cast("dict[str, Any] | None", config),
            root=wiki_dir.parent,
            location=wiki_res.location,
        )

    for i, raw in enumerate([] if resume is not None else raw_files):
        if usage.api_calls >= max_api_calls:
            log.warning(
                "API call budget exhausted (%d/%d) at batch assembly — "
                "deferring remaining intake",
                usage.api_calls,
                max_api_calls,
            )
            result.deferred_refs = [r.ref for r in raw_files[i:]]
            break
        st = _FileState(raw=raw)
        states.append(st)
        log.info("Processing (batch): %s", raw.ref)
        privacy_decide.starting()
        try:
            # Issue athenaeum#3168: the same first-read screen process_one runs
            # (free-text value routing, then dropping fields a `to: []` rule
            # discards), before any tier reads the raw. A routing error
            # propagates to the handler below and leaves the raw on disk.
            screen_raw_for_read(raw, config=config, knowledge_root=wiki_dir.parent)
            _guard(raw)  # athenaeum#4490: before any gate changes the text

            # Issue athenaeum#2363: the never-ingest class gate, entity tier --
            # mirrors athenaeum.compile_file.process_one's own check (the only
            # other entity-tier call site of check_and_refuse) so the batch
            # transport refuses the same files the synchronous transport
            # does, before Tier 0 passthrough or any LLM tier sees the raw.
            # A no-op unless a manifest was threaded in AND it declares at
            # least one never_ingest_classes entry -- dark by default,
            # identical contract to process_one's own check. A refused file
            # is excluded from this run and left on disk -- never deleted
            # (see athenaeum.never_ingest's module docstring).
            if (
                never_ingest_manifest is not None
                and never_ingest_manifest.never_ingest_classes
            ):
                _ni_meta, _ni_body = parse_frontmatter(raw.content)
                ni_refusal = check_and_refuse(
                    _ni_meta,
                    _ni_body,
                    manifest=never_ingest_manifest,
                    origin_scope=raw.source,
                    filename=raw.path.name,
                    tier=NEVER_INGEST_TIER_ENTITY,
                    cache_dir=effective_cache_dir,
                    dry_run=False,
                )
                if ni_refusal is not None:
                    st.skipped.append(f"never-ingest:{ni_refusal.class_slug}")
                    st.retain_raw = True
                    st.done = True
                    # Issue athenaeum#2363 addendum: record into the
                    # window-holdout ledger (never the stuck ledger -- a
                    # never-ingest refusal is never a failure) so a future
                    # run's `hold_out_unworkable_raw` can keep this file
                    # out of the `max_files` intake window without it ever
                    # being deleted or counted as stuck.
                    ni_holdout_updates[raw.ref] = {
                        "hash": stuck_ledger_mod.stuck_content_hash(raw),
                        "detail": f"never-ingest:{ni_refusal.class_slug}",
                    }
                    continue

            # Issue athenaeum#2644: the relevance-policy gate -- the SAME
            # ``gate_raw_content`` decision ``compile_file.process_one`` makes,
            # ahead of the Tier-0 paths and every LLM tier. A raw covered
            # WHOLE is done (skipped, no pages; ``st.done`` finalizes it by
            # deleting the raw exactly as for any consumed raw); a MIXED raw
            # continues with only its uncovered items.
            _discarded_types = discarded_page_types(config)
            if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
                _rp_gate = gate_raw_content(
                    relevance_policy,
                    raw.content,
                    jsonl=raw.path.suffix.lower() == ".jsonl",
                    discarded=_discarded_types,
                )
                if _rp_gate.fully_dropped:
                    st.skipped.append(_rp_gate.reason)
                    st.done = True
                    continue
                st.relevance_drops += [(d.reason, d.excerpt) for d in _rp_gate.drops]
                raw._content = _rp_gate.kept_content

            passthrough = tier0_passthrough(raw, index, store, valid_types, location=location)
            if passthrough is not None:
                log.info(
                    "  T0 passthrough: %s → %s",
                    passthrough.name,
                    passthrough.filename,
                )
                st.created.append(passthrough)
                st.done = True
                continue

            # Issue athenaeum#2360: configured-type structured upsert, the
            # same deterministic step the synchronous path runs after
            # passthrough. Without it a uid-bound update would silently
            # degrade to name matching here. A refusal leaves the raw on disk.
            su_outcome = tier0_structured_upsert(
                raw, index, store, valid_types, config=config, location=location
            )
            if su_outcome is not None:
                if su_outcome.status == STATUS_REFUSED:
                    _note_held(result, raw, facade_for(wiki_dir.parent, config), config)
                    st.skipped.append(su_outcome.skipped_label)
                    st.retain_raw = True
                    if su_outcome.field_group_misfits:
                        # Issue athenaeum#2197: same schema-amendment
                        # proposal rail the synchronous path raises from
                        # (see athenaeum.compile_file.process_one) -- the
                        # batch transport must not silently drop the same
                        # misfit signal.
                        record_field_group_misfits(
                            su_outcome.field_group_misfits,
                            store=wiki_res.store,
                            location=wiki_res.location,
                            uid=su_outcome.uid,
                        )
                elif su_outcome.status == STATUS_APPLIED:
                    st.updated_uids.append(su_outcome.uid)
                st.done = True
                continue

            # athenaeum#4298: the other Tier 0 steps, as the synchronous path runs them.
            if tier0_marks is not None:
                try:
                    marked = tier0_marks(raw)
                except Exception as exc:  # noqa: BLE001 -- logged below
                    log_failure(log, raw)
                    _note_held(result, raw, facade_for(wiki_dir.parent, config), config, exc)
                    st.failed = True
                    continue
                if marked is not None:
                    if marked.refusal is not None:
                        log.warning("  Refused (read-only surface): %s", marked.refusal)
                        result.read_only_refused += 1
                        st.skipped.append("read-only-surface")
                        st.retain_raw = True
                    elif marked.uid:
                        st.updated_uids.append(marked.uid)
                    else:
                        st.handled_no_op = True
                    st.done = True
                    continue

            # Issue athenaeum#2653: person-hint candidates (literal registry hits
            # plus the owner's reserved slot) from the SAME helper the sync
            # transport uses, so both decide identically on the same input.
            st.hint_set = build_person_hints(
                raw, wiki_res.store, index, person_registry, config, location=wiki_res.location
            )
            # Issue athenaeum#662: filter junk-name matches before they cost a tier-3 call.
            st.matched = tier1_programmatic_match(raw, index, config=config)
            # Issue athenaeum#1866: a uid that is a hint candidate must not ALSO
            # be a tier1 match (it would bypass classify-then-verify).
            if st.hint_set.uids:
                st.matched = [m for m in st.matched if m[1] not in st.hint_set.uids]
            for name, _uid, fpath in st.matched:
                log.info("  T1 match: %s → %s", name, fpath.name)
            hold = hold_before_model(
                raw,
                [uid for _n, uid, _p in st.matched],
                index,
                config,
                apart=kept_apart(_guard(raw)),
            )
            if hold is not None:
                _keep_note(result, st, hold)
                continue

            # Deterministic self-resolving-document guard (athenaeum#300 follow-up,
            # athenaeum#304): flag embedded self-confirmation claims BEFORE the
            # tier2 request is assembled, mirroring the sync path in
            # compile_file.process_one (see the longer comment there for the
            # disk-vs-downstream-wiki persistence distinction). Mutates
            # only this in-memory RawFile's cached content.
            st.note_access = _note_access(raw)
            raw._content = flag_self_resolving_claims(raw.content)

            # Empty content short-circuits without an API call, exactly
            # like tier2_classify's early return on the sync path.
            if raw.content.strip():
                matched_names = [name for name, _, _ in st.matched]
                if not batch_classify:
                    # Issue athenaeum#1175: the ``classify`` knob is not batched
                    # this run. Call the SAME synchronous classifier the
                    # non-batch loop uses — including its own athenaeum#472
                    # repair and athenaeum#476 bigger-budget retries — rather
                    # than reimplementing tier-2 semantics here. ``api_calls``
                    # is NOT bumped by hand: ``tier2_classify`` records its
                    # own attempt through ``add_tokens``, and double-counting
                    # would eat the athenaeum#220 budget twice per file.
                    sync_stats = Tier2ParseStats()
                    st.classified = tier2_classify(
                        raw,
                        matched_names,
                        valid_types,
                        valid_tags,
                        valid_access,
                        AnthropicBatchClientBackend(client),
                        store=store,
                        location=location,
                        usage=usage,
                        config=config,
                        stats=sync_stats,
                        person_candidates=st.hint_set.candidates or None,
                        relevance_policy=relevance_policy,
                    )
                    result.degraded += sync_stats.degraded
                    result.truncated += sync_stats.truncated
                else:
                    st.t2_id = f"t2-{i}"
                    # Each batched request counts as one api_call attempt,
                    # recorded at assembly time (athenaeum#220 budget semantics).
                    usage.api_calls += 1
                    t2_raw_by_cid[st.t2_id] = raw
                    t2_requests.append(
                        BatchRequest(
                            custom_id=st.t2_id,
                            params=tier2_request_params(
                                raw,
                                matched_names,
                                valid_types,
                                valid_tags,
                                valid_access,
                                store=store,
                                location=location,
                                config=config,
                                person_candidates=st.hint_set.candidates or None,
                                relevance_policy=relevance_policy,
                            ),
                        )
                    )
        except Exception as exc:  # noqa: BLE001 -- logged below
            log_failure(log, raw)
            _note_held(result, raw, facade_for(wiki_dir.parent, config), config, exc)
            st.failed = True
            if st.t2_id is not None:
                t2_raw_by_cid.pop(st.t2_id, None)  # no request was built for it

    if ni_holdout_updates:
        # Issue athenaeum#2363 addendum: load-merge-write ONCE, never per
        # refusal -- and load (not overwrite) first, so a never-ingest raw
        # the SYNCHRONOUS transport recorded on a prior run is not clobbered
        # by this transport's own write.
        _ni_ledger = stuck_ledger_mod.load_never_ingest_holdouts(wiki_res.store, wiki_res.location)
        _ni_ledger.update(ni_holdout_updates)
        stuck_ledger_mod.write_never_ingest_holdouts(
            wiki_res.store, _ni_ledger, wiki_res.location
        )

    # --- Phase 1: tier-2 classification batch ---
    # Issue athenaeum#483: enforce the spend ceiling BEFORE submitting tier-2. Any
    # spend already accrued (the synchronous auto-memory merge/resolver phase
    # runs before the entity tiers) is reflected in ``usage`` by now; if it
    # has breached the ceiling we must not submit another batch that would run
    # to completion server-side. Defer every not-yet-resolved file and fall
    # through to finalize (which still writes the zero-cost T0 passthroughs).
    t2_results: dict[str, Any] = BatchResults(
        resume.t2_results if resume is not None else None
    )
    # A resumed run submits no tier-2 batch, so there is no pre-submit ceiling
    # decision to make here — the athenaeum#483 gate exists to refuse a SUBMIT, and
    # refusing one that is not happening would defer every collected file
    # instead of applying results already paid for. The tier-3 gate below is
    # NOT skipped: a resumed classify handle can still submit a new tier-3
    # batch, and that submit faces the ceiling. A handle first read by this run
    # has its cost booked into ``usage`` (athenaeum#1145 AC1, reason 1). A
    # ``collected`` handle does not (athenaeum#4159): an earlier run booked and
    # settled it, so the per-run ceiling here does not see that cost. The
    # per-day ceiling sees it only through the earlier run's spend-ledger row,
    # on the day it was written; its settled reservation no longer counts.
    t2_ceiling = (
        None
        if resume is not None
        else spend.ceiling_tripped(
            usage,
            provider=provider,
            config=config,
            # Issue athenaeum#1147 AC4/AC7: the athenaeum#483 pre-submit check is
            # PRESERVED, not replaced — it simply now counts committed
            # in-flight cost as well as this run's own accrual.
            store=store,
            cache_dir=effective_cache_dir,
        )
    )
    if t2_ceiling is not None:
        pending = [st for st in states if not st.done and not st.failed]
        log.error(
            "Spend ceiling reached (%s) before the tier-2 batch — deferring "
            "%d file(s), not submitting (issue athenaeum#483)",
            t2_ceiling,
            len(pending),
        )
        for st in pending:
            st.deferred = True
    elif t2_requests:
        # Built before the submit: the handle must follow the accept at once.
        t2_records = _ref_records(
            t2_raw_by_cid, {r.custom_id: r.params.get("model") for r in t2_requests}
        )
        hinted = {st.t2_id: sorted(st.hint_set.uids) for st in states if st.t2_id and st.hint_set}
        try:
            deadline_spill = True
            t2_outcome = execute_batch(
                client,
                t2_requests,
                description="tier2_classify",
                usage=usage,
                knob="classify",
                sleep=sleep,
                deadline=deadline,
                reservation=reservation,
                on_submitted=lambda batch_id: _record_submitted(
                    batch_id,
                    t2_records,
                    knob="classify",
                    cache_dir=effective_cache_dir,
                    config=config,
                    work={"hinted": hinted},
                ),
            )
        except BatchExecutionError as exc:
            deadline_spill = False
            if exc.batch_id:
                log.error(
                    "Tier-2 batch %s failed (%s) — it was submitted, so a later "
                    "run collects it",
                    exc.batch_id,
                    _shown_error(exc, config),
                )
                t2_outcome = BatchOutcome(batch_id=exc.batch_id, in_flight=True)
                batch_state.mark_in_flight(
                    effective_cache_dir,
                    exc.batch_id,
                    poll_failed=True,
                    failure="" if exc.still_running else _failure_text("poll-error", exc),
                    about_batch=_is_about_the_batch(exc),
                    config=cast("dict[str, Any] | None", config),
                )
            else:
                log.error(
                    "Tier-2 batch failed (%s) — affected files retried next run",
                    _shown_error(exc, config),
                )
                t2_outcome = BatchOutcome()
        if t2_outcome.in_flight:
            # Issue athenaeum#1144: the classify batch is still running and paid
            # for. Every file with a request in it goes in-flight — not
            # failed (which would retry, and re-bill, the same work) and
            # not deferred (which would claim nothing was submitted).
            if deadline_spill:
                batch_state.mark_in_flight(
                    effective_cache_dir,
                    t2_outcome.batch_id,
                    poll_failed=False,
                    config=cast("dict[str, Any] | None", config),
                )
            _book_in_flight(
                t2_outcome.batch_id, t2_raw_by_cid, knob="classify", result=result
            )
            for st in states:
                if st.t2_id is not None and not st.failed and not st.done:
                    st.in_flight = True
        elif t2_outcome.batch_id:
            t2_results = t2_outcome.results
            t2_batch_id = _mark_collected_handle(
                t2_outcome.batch_id, cache_dir=effective_cache_dir, config=config
            )

    # Parse classifications and build per-file actions (same shape as
    # process_one: creates from tier-2, updates from tier-1 matches).
    parsed_any = False
    parse_tripped = False
    def _defer_live_call(st: _FileState) -> bool:
        """Defer *st*, with no call, when a limit is already reached (athenaeum#4303)."""
        reason = (
            f"API call budget {usage.api_calls}/{max_api_calls}"
            if usage.api_calls >= max_api_calls
            else spend.ceiling_tripped(
                usage,
                provider=provider,
                config=config,
                store=store,
                cache_dir=effective_cache_dir,
            )
        )
        if reason is None:
            return False
        log.warning("batch: %s before a live classify call — deferring %s", reason, st.raw.ref)
        st.deferred = True
        return True

    for st in [] if _t3_seeded else states:
        late_left: dict[str, list[tuple[int, str]]] = {}
        if st.failed or st.done or st.deferred or st.in_flight:
            continue
        if parsed_any and (parse_tripped or _expired()):
            # athenaeum#4159: stop applying results. A file with a tier-2
            # result stays in the classify handle for a later run.
            parse_tripped = result.deadline_tripped = True
            if t2_batch_id and st.t2_id is not None:
                st.in_flight = True
            else:
                st.deferred = True
            continue
        parsed_any = True
        classified = []
        if st.hint_set is None:
            # A state rebuilt from a resume handle: recompute (deterministic on
            # the same raw + corpus) so the parse sees the same candidate set.
            st.hint_set = build_person_hints(
                st.raw,
                wiki_res.store,
                index,
                person_registry,
                config,
                location=wiki_res.location,
            )
            # The match pass was re-run too, so a hinted person is taken out of
            # it again, as at submit (athenaeum#4513): only the people hinted
            # then, so a page created since is matched.
            submitted = st.hinted_at_submit
            offered = st.hint_set.uids if submitted is None else set(submitted)
            st.matched = [m for m in st.matched if m[1] not in offered]
        _hint_candidates = st.hint_set.candidates or None
        if st.classified is not None:
            # Issue athenaeum#1175: produced synchronously at assembly, already
            # parsed and already through tier2_classify's own repair/retry
            # ladder. The batch-response path below (and its athenaeum#476
            # truncation retry) does not apply.
            classified = st.classified
        elif st.t2_id is not None:
            msg = t2_results.get(st.t2_id)
            if msg is None:
                log.error(
                    "Tier-2 batch result failed for %s — retried next run",
                    st.raw.ref,
                )
                _note_request_error(result, st, t2_results, st.t2_id)
                st.failed = True
                continue
            try:
                # Issue athenaeum#578: response_text skips any leading thinking block
                # (tier-2 classify runs disabled today; the helper is
                # text-block-equivalent for a text-only response and keeps the
                # batch site robust if the posture changes).
                text = response_text(msg)
            except Exception:  # noqa: BLE001 -- logged below
                log_failure(log, st.raw)
                st.failed = True
                continue
            # athenaeum#472: repair bare control chars inside string values before
            # discarding a whole file's entities, and count any that still
            # degrade so the run summary can surface it. athenaeum#476: pass the
            # response's stop_reason so a max_tokens truncation is counted as
            # ``truncated`` (distinct from a genuine parse ``degraded``).
            t2_stats = Tier2ParseStats()
            _parse_guard = _guard(st.raw)  # athenaeum#4490
            classified = parse_tier2_entities(
                text,
                st.raw.ref,
                valid_types,
                valid_tags,
                valid_access,
                owner=owner,
                stats=t2_stats,
                stop_reason=getattr(msg, "stop_reason", None),
                store=store,
                person_candidates=_hint_candidates,
                private=_parse_guard is not None and _parse_guard.restricted,
            )
            # athenaeum#476: a batch response TRUNCATED at max_tokens dropped every
            # entity — retry ONCE synchronously with a LARGER budget (the same
            # bigger-budget retry the sync path uses). This closes the gap athenaeum#472
            # left, where the retry existed only on the sync path; the tier-3
            # full-echo fallback below is the established precedent for a live
            # call at batch finalize. A retry that recovers clears the
            # truncation; one that still truncates leaves the file preserved
            # (never unlinked) for the next run.
            if t2_stats.truncated:
                if _defer_live_call(st):
                    continue
                retry_names = [name for name, _, _ in st.matched]
                try:
                    retry_entities, retry_stats = tier2_reclassify_larger_budget(
                        st.raw,
                        retry_names,
                        valid_types,
                        valid_tags,
                        valid_access,
                        AnthropicBatchClientBackend(client),
                        store=store,
                        location=location,
                        usage=usage,
                        config=config,
                        owner=owner,
                        person_candidates=_hint_candidates,
                        relevance_policy=relevance_policy,
                    )
                except Exception as exc:  # noqa: BLE001 - holds this file, not the run
                    log.warning(
                        "batch: larger-budget classify call failed for %s: %s",
                        st.raw.ref,
                        exc,
                    )
                    result.request_errors[st.raw.ref] = _live_call_error(st.raw, exc)
                    st.failed = True
                    continue
                if not retry_stats.degraded and not retry_stats.truncated:
                    log.info(
                        "tier2-classify-truncation-retry-recovered ref=%s: batch "
                        "retry with a larger max_tokens budget parsed successfully",
                        st.raw.ref,
                    )
                    classified = retry_entities
                    t2_stats.truncated -= 1
                    t2_stats.repaired += retry_stats.repaired
            result.degraded += t2_stats.degraded
            result.truncated += t2_stats.truncated
            if t2_stats.degraded or t2_stats.truncated:
                # athenaeum#4292: kept, and counted toward setting it aside.
                result.request_errors[st.raw.ref] = (
                    st.raw,
                    UNREADABLE_CLASSIFICATION,
                    "the classifier's answer could not be read",
                    "",
                )
                st.failed = True
                continue
            if st.hint_set.candidates:
                # athenaeum#4303: as the sync transport, one live call, like the
                # truncation retry above.
                aliases = person_aliases(person_registry, st.hint_set.uids)
                people = [
                    (c["uid"], c["name"], aliases.get(c["uid"], ()))
                    for c in st.hint_set.candidates
                ]
                # A call is made only for a person named past what was read.
                read_end = classify_read_end(st.raw.content, config)
                if late_person_passages(st.raw.content, people, read_end)[1] and (
                    _defer_live_call(st)
                ):
                    continue
                late_stats = Tier2ParseStats()
                try:
                    late, late_left = late_person_claims(
                        st.raw,
                        st.hint_set.candidates,
                        aliases,
                        [matched for matched, _, _ in st.matched],
                        valid_types,
                        valid_tags,
                        valid_access,
                        AnthropicBatchClientBackend(client),
                        store=store,
                        location=location,
                        usage=usage,
                        config=config,
                        stats=late_stats,
                        relevance_policy=relevance_policy,
                    )
                except Exception as exc:  # noqa: BLE001 - holds this file, not the run
                    log.warning(
                        "batch: late-people classify call failed for %s: %s",
                        st.raw.ref,
                        exc,
                    )
                    result.request_errors[st.raw.ref] = _live_call_error(st.raw, exc)
                    st.failed = True
                    continue
                classified = join_claims(classified, late)
                result.degraded += late_stats.degraded
                result.truncated += late_stats.truncated
                if late_stats.degraded or late_stats.truncated:
                    result.request_errors[st.raw.ref] = (
                        st.raw,
                        UNREADABLE_CLASSIFICATION,
                        "the classifier's answer could not be read",
                        "",
                    )
                    st.failed = True
                    continue
                t2_stats.unwritten.extend(late_stats.unwritten)
            for name, text, why in t2_stats.unwritten:
                progress = progress_of(st.raw, wiki_res.store, wiki_res.location)
                if progress.has_text_about(name, index):
                    log.info("  Not asked about: %s (%s)", ALREADY_WRITTEN, st.raw.ref)
                    st.relevance_drops.append((ALREADY_WRITTEN, ""))
                    st.handled_no_op = True
                    continue
                st.address_escalations.append(
                    unwritten_claim_escalation(
                        name, st.raw.ref, why, text.strip() or st.raw.content
                    )
                )
            log.info(
                "  T2 classified %d new entities (%s)", len(classified), st.raw.ref
            )
        # Issue athenaeum#2690: an owner-only bridge note may only touch the
        # owner's page; same deterministic scope as ``compile_file.process_one``,
        # applied before any gate or tier-3 call.
        if is_owner_only_raw(parse_frontmatter(st.raw.content)[0]):
            _owner_uid = st.hint_set.owner_uid
            classified = restrict_to_owner(classified, _owner_uid, st.raw.ref)
            st.matched = [m for m in st.matched if m[1] == _owner_uid]
        # Same rule as ``compile_file.process_one`` (athenaeum#320 §5).
        keep_note_access(classified, st.note_access)
        private_names = private_pages(classified, config)
        st.private_names = hiding = without_public_companies(
            private_names, parent_store, config, index, location=location
        )
        do_not_log(private_names)
        # Issue athenaeum#680: never mint a wiki entity from a filename/path (a code
        # artifact) — the repo is the source of truth for its own code, so a
        # memory of it is stale by construction. Dropped at creation, on the
        # batch transport too (complementary to athenaeum#662's read-side stopwords).
        classified, _dropped_code = partition_code_artifact_classifications(
            classified, config
        )
        for _name in _dropped_code:
            log.info(
                "  T3 create skipped (issue athenaeum#680, code artifact): %s (%s)",
                shown_name(_name),
                st.raw.ref,
            )
        # Issue athenaeum#1126: batch-transport parity with process_one — never
        # mint a NEW entity named after a bare email address. One
        # ExcludedRecordIndex per run is shared by every address lookup, built
        # only when a name carries an address (athenaeum#4191). entity_index=index
        # (athenaeum#2180) IS shared across this transport's whole run,
        # mirroring the sync transport and this module's own existing
        # entity_index=index threading (e.g. pii_attribution.
        # build_attribution_context above) — see
        # docs/design/librarian-email-gate-index-coherence.md.
        # athenaeum#3919: the gate reads the knowledge root's identity records beside the
        # wiki, so it needs the store over the wiki's parent: the run's store when the wiki
        # is the default one of a store rooted there or a surface, else *parent_store*.
        address_store: storage.StorageFacade
        address_location: str | None
        if root_store is not None or location not in (
            None,
            storage.DEFAULT_ADAPTER_NAME,
        ):
            address_store, address_location = store, location
        else:
            address_store, address_location = parent_store, None
        # A person's answer said whose page the statement goes to.
        _answered_uid = answered_page(st.raw, address_store, config)
        _answered_page = index.get_by_uid(_answered_uid) if _answered_uid else None
        if _answered_page is not None:
            classified = [for_answered_page(st.raw, _answered_uid, _answered_page)]
            st.matched = []
        address_outcome = resolve_address_named_classifications(
            classified,
            store=address_store,
            location=address_location,
            config=config,
            excluded_index=excluded_indexes.get(address_store, config)
            if any(carries_email_shape(c.name) for c in classified)
            else None,
            entity_index=index,
            look_up=rights_of(st.raw).may_read(),
        )
        classified = address_outcome.kept
        # athenaeum#4490: an address from a stricter note is not logged.
        _guarded = _guard(st.raw)
        _private = _guarded is not None and _guarded.restricted
        for _address, _uid, _display_name in address_outcome.resolved:
            log.info(
                "%s: address=%s uid=%s name=%r (%s)",
                TIER2_ADDRESS_RESOLVED_MARKER,
                WITHHELD if _private else without_addresses(_address),
                _uid,
                WITHHELD if _private else _display_name,
                st.raw.ref,
            )
        st.address_escalations.extend(
            address_questions(
                address_outcome.declined, st.raw, look_up=rights_of(st.raw).may_read()
            )
        )
        for _ref_name, _reason in address_outcome.declined:
            log.warning(
                "%s: ref=%s address=%s reason=%s",
                TIER2_ADDRESS_UNRESOLVED_MARKER,
                st.raw.ref,
                WITHHELD if _private else without_addresses(_ref_name),
                _reason,
            )
        # Issue athenaeum#1173: create-path name gate, same call as the sync
        # transport (compile_file.process_one) — sits immediately after the
        # athenaeum#1126 address gate above and BEFORE actions are built, so a
        # rejected/escalated name never reaches a tier-3 create action (batch
        # request or sync-create) on this transport either.
        # Issue athenaeum#1170: `index` (already a local parameter here) is
        # threaded through, symmetric with the sync transport above.
        # Issue athenaeum#1657: thread this raw file's own tier-1 matches
        # (`st.matched`, already collected above) plus a batch-wrapped
        # client (same `AnthropicBatchClientBackend` boundary the 3 existing
        # LLMBackend hand-offs in this function use) so a create whose name
        # is a name-structure variant of one of them reaches the fold/mint
        # model decision on this transport too. Passed as `variant_client`,
        # deliberately NOT as `client` (left at its default `None`, as
        # before this issue) — `client` here would also feed
        # `validate_create_name`'s athenaeum#1615 meaning-based-fallback
        # confirmation, which this transport has never wired a client for;
        # `gate_create_name_classifications`'s docstring covers why this
        # issue keeps that pairing unchanged rather than incidentally
        # switching it on.
        name_gate_outcome = gate_create_name_classifications(
            classified,
            st.raw.ref,
            st.raw.content,
            config,
            index=index,
            usage=usage,
            tier1_matched_entities=st.matched,
            variant_client=AnthropicBatchClientBackend(client),
            variant_candidate_builder=_batch_collect_create_name_variant_candidates,
        )
        classified = name_gate_outcome.kept
        st.address_escalations.extend(name_gate_outcome.escalations)
        # Issue athenaeum#2647: the relevance policy's post-classify gate -- the
        # SAME ``gate_classified_entities`` call ``compile_file.process_one``
        # makes. The escalation (reasoning tier) is a live call, through the
        # same batch-wrapped client the name gate above uses.
        _rel_jsonl = st.raw.path.suffix.lower() == ".jsonl"
        _rel_drops: list[Any] = []
        _discarded_types = discarded_page_types(config)
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            try:
                _rel_outcome = gate_classified_entities(
                    classified,
                    relevance_policy,
                    raw_ref=st.raw.ref,
                    raw_content=st.raw.content,
                    jsonl=_rel_jsonl,
                    client=AnthropicBatchClientBackend(client),
                    usage=usage,
                    config=config,
                    discarded=_discarded_types,
                )
            except Exception:  # noqa: BLE001 -- logged below
                # A failed reasoning-tier call is a per-file failure (raw kept,
                # retried next run), never a run abort and never a drop.
                log_failure(log, st.raw)
                st.failed = True
                continue
            classified = _rel_outcome.kept
            _rel_drops.extend(_rel_outcome.drops)
        # Issue athenaeum#2653: hint-derived claims are capped and built by the
        # same helpers the sync transport uses (the owner is exempt from the cap).
        _claimed = list(classified)
        classified, _ = cap_hint_claims(
            classified,
            st.hint_set.owner_uid,
            st.raw.ref,
            cap=hint_claim_cap(st.raw.content),
        )
        st.address_escalations.extend(
            capped_claim_escalations(_claimed, classified, st.raw.ref)
        )
        for c in classified:
            if c.from_person_hint:
                st.actions.append(build_hint_action(c))
                continue
            st.actions.append(
                EntityAction(
                    kind="create" if c.is_new else "update",
                    name=c.name,
                    entity_type=c.entity_type if c.is_new else "",
                    tags=c.tags if c.is_new else [],
                    access=c.access if c.is_new else "",
                    existing_uid=c.existing_uid,
                    cut_from_name=c.cut_from_name,
                    new_uid=c.new_uid,
                    observations=c.observations
                    or note_start(st.raw.content, c.name, config),
                )
            )
        left_out: dict[str, list[tuple[int, str]]] = {}
        _firsts = first_names(st.matched, index)
        for name, uid_or_name, _fpath in st.matched:
            excerpt, left_out[name] = note_excerpt(
                st.raw.content, name, first_name=_firsts.get(name, "")
            )
            st.actions.append(
                EntityAction(
                    kind="update",
                    name=name,
                    entity_type="",
                    tags=[],
                    access="",
                    existing_uid=uid_or_name,
                    observations=excerpt,
                )
            )
        if not is_owner_only_raw(parse_frontmatter(st.raw.content)[0]):
            st.actions.extend(past_cap_updates(st.actions, st.hint_set.past_cap))
        mark_namesakes(st.actions, st.raw.content, index, person_registry)
        # Issue athenaeum#2647: the Tier-3 relevance gate (updates onto a covered
        # page), shared with ``compile_file.process_one``.
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            st.actions, _rel_update_drops = gate_update_actions(
                st.actions,
                relevance_policy,
                index=index,
                raw_content=st.raw.content,
                jsonl=_rel_jsonl,
                raw_ref=st.raw.ref,
                discarded=_discarded_types,
            )
            _rel_drops.extend(_rel_update_drops)
        st.actions, unchecked = hold_past_cap(
            st.actions,
            st.raw.content,
            st.hint_set.past_cap,
            person_aliases(
                person_registry, [*st.hint_set.uids, *(uid for uid, _name in st.hint_set.past_cap)]
            ),
            [c["name"] for c in st.hint_set.candidates],
        )
        # athenaeum#4308: not for a note that is dropped, or kept to one page, on purpose.
        unread = (
            []
            if is_owner_only_raw(parse_frontmatter(st.raw.content)[0])
            or is_structured_jsonl_raw_file(st.raw)
            else unread_passages(st.raw.content, config)
        )
        st.address_escalations.extend(
            left_out_escalations(
                st.actions,
                left_out,
                st.raw.ref,
                late_left,
                unchecked,
                unread,
                withhold_unread=access_is_stricter_than_default(st.raw.content),
            )
        )
        hold = hold_after_model(
            st.raw,
            st.actions,
            asked_openly(_guard(st.raw), st.address_escalations),
            hiding,
            index,
            config,
            apart=kept_apart(_guard(st.raw)),
        )
        if hold is not None:
            _keep_note(result, st, hold)
            continue
        st.relevance_drops += [(d.reason, d.excerpt) for d in _rel_drops]
        # athenaeum#4490: before any page body is read for a merge request, a page the
        # note may not join gets a pointer and the note's actions for it are dropped.
        try:
            guard = _guard(st.raw)
            if guard is not None:
                st.actions, kept_off = keep_off_pages(guard, st.actions, index, st.raw)
                st.updated_uids.extend(kept_off)
        except NotPlacedError as exc:
            log.warning("  %s; the note stays in raw/", exc)
            st.failed = True
            continue
        # The address of a sender is recorded, asked about or logged below (athenaeum#4588).
        if not st.actions and not correspondent_from_raw(st.raw).address:
            log.info("  No actions needed for %s", st.raw.ref)
            st.done = True

    # --- Phase 2 assembly: creates + unique-target merges ---
    # Group merges by target page: a page touched by exactly one merge
    # this run can be batched (its body is stable until the result lands);
    # a page touched by 2+ merges keeps the synchronous path, serialized
    # in intake order during finalization below. Two updates of one note are such a group.
    merges_of: dict[Path | None, int] = {}
    for st in states:
        if st.failed or st.done or st.deferred or st.in_flight:
            continue
        for action in st.actions:
            if action.kind == "update" and action.existing_uid:
                target = index.page_for_update(action.existing_uid)
                merges_of[target] = merges_of.get(target, 0) + 1

    t3_requests: list[BatchRequest] = []
    # Re-check the run budget per file before assembling its tier-3
    # requests: phase-1 spend plus earlier files' tier-3 requests may have
    # exhausted the cap by now, and the phase-1 gate alone would let every
    # admitted file bump ``api_calls`` past the cap unbounded. Mirroring
    # the sync loop's guaranteed progress (an admitted file completes all
    # its calls), the FIRST file that spends phase-2 budget proceeds even
    # at the cap, so overshoot is bounded to one file's worth of requests.
    # A deferred file keeps its raw on disk and lands in the athenaeum#220 deferred
    # manifest; its tier-2 spend is wasted — acceptable, the next run
    # re-classifies it.
    phase2_spent = False
    for i, st in enumerate(states):
        if st.failed or st.done or st.deferred or st.in_flight:
            continue
        if phase2_spent and usage.api_calls >= max_api_calls:
            log.warning(
                "API call budget exhausted (%d/%d) at phase-2 assembly — "
                "deferring %s",
                usage.api_calls,
                max_api_calls,
                st.raw.ref,
            )
            st.deferred = True
            continue
        # Fix for mid-assembly failures: if this file throws after some of
        # its requests were appended, drop them (and their attempt counts)
        # before submit so the batch carries no spend for a file that can
        # never be written.
        requests_mark = len(t3_requests)
        calls_mark = usage.api_calls
        try:
            for j, action in enumerate(st.actions):
                if action.kind == "create":
                    if not batch_write:
                        # Issue athenaeum#1175: the ``write`` knob is not batched
                        # this run — this create runs live at finalize,
                        # through the same finalize-time budget gate the
                        # same-page synchronous merges already use.
                        st.sync_creates.append(action)
                        continue
                    cid = f"t3-{i}-c{j}"
                    t3_raw_by_cid[cid] = st.raw
                    usage.api_calls += 1
                    t3_requests.append(
                        BatchRequest(
                            custom_id=cid,
                            params=tier3_create_params(
                                action,
                                st.raw.ref,
                                store=store,
                                location=location,
                                config=config,
                            ),
                        )
                    )
                    st.create_ids.append((cid, action))
                elif action.kind == "update" and action.existing_uid:
                    existing_path = index.page_for_update(action.existing_uid)
                    existing_text = (
                        _read_page_text(existing_path) if existing_path else None
                    )
                    if existing_path is None or existing_text is None:
                        st.address_escalations.append(
                            unwritten_update_escalation(action, st.raw.ref, st.raw.content)
                        )
                        continue
                    if not batch_write or merges_of.get(existing_path, 0) > 1:
                        # Issue athenaeum#1175: an unbatched ``write`` knob routes
                        # EVERY merge down the path same-page groups already
                        # take, so there is one synchronous merge
                        # implementation, not two.
                        st.sync_merges.append(action)
                        continue
                    meta, existing_body = parse_frontmatter(existing_text)
                    # Anchor safety (issue athenaeum#562 / audit M20): a body that would
                    # break the <existing_page> fence can't use the batched patch
                    # path — hand it to the synchronous merge, which routes it to
                    # the anchor-free full-echo fallback.
                    if existing_body_needs_full_echo(existing_body):
                        st.sync_merges.append(action)
                        continue
                    # Issue athenaeum#1182: page-size invariant, enforced BEFORE a
                    # batch merge item is ASSEMBLED — no request is ever
                    # submitted for an over-threshold page, so it costs no
                    # spend and receives no merge. Reuses check_page_size_gate
                    # (same function tier3_derive_actions's synchronous
                    # "update" branch calls, now also passed existing_path/
                    # existing_meta/wiki_root so a configured split/log_demote
                    # can actually fire — issue athenaeum#1248); the escalation
                    # is carried on st.address_escalations, which finalize
                    # already flushes through the SAME tier4_escalate() call
                    # every other per-file escalation on this transport uses
                    # (see that field's docstring for the "flushed in BOTH
                    # branches that unlink the raw file" contract).
                    oversize_escalation = check_page_size_gate(
                        action,
                        existing_body,
                        st.raw.ref,
                        config,
                        existing_path=existing_path,
                        existing_meta=meta,
                        store=store,
                        location=location,
                    )
                    if oversize_escalation is not None:
                        st.address_escalations.append(oversize_escalation)
                        continue
                    # Issue athenaeum#1627 (audit-on-touch): re-audit the
                    # TARGET page before the batched merge REQUEST below is
                    # even assembled — mirrors tier3_derive_actions's
                    # synchronous placement (right before its own
                    # tier3_merge call), just at this transport's assembly
                    # point instead of its (much later, async) collection
                    # point. `meta` is mutated in place on a successful
                    # audit; it is the SAME dict `st.merge_ids` below
                    # carries through to the eventual `pending_updates`
                    # write in the collection loop, so no second write
                    # happens here.
                    if audit_hook is not None:
                        audit_hook(action.existing_uid or "", existing_path, meta, existing_body)
                    cid = f"t3-{i}-m{j}"
                    t3_raw_by_cid[cid] = st.raw
                    usage.api_calls += 1
                    t3_requests.append(
                        BatchRequest(
                            custom_id=cid,
                            params=tier3_merge_params(
                                action,
                                existing_body,
                                st.raw.ref,
                                config=config,
                                # Issue athenaeum#1181/#1184: this IS the one call
                                # site that builds the batched patch-mode
                                # request, so it is also the only place that
                                # can record its (now section-scoped) echoed
                                # chars — batch mode had never called
                                # record_merge_echo for this request at all
                                # before, unlike the sync transport.
                                usage=usage,
                                # Issue athenaeum#2590: same per-type guidance
                                # keying as the sync transport — the TARGET
                                # page's type, never action.entity_type.
                                store=store,
                                location=location,
                                target_type=resolve_page_type(meta) or None,
                            ),
                        )
                    )
                    st.merge_ids.append(
                        (cid, action, existing_path, meta, existing_body)
                    )
            if len(t3_requests) > requests_mark or st.sync_merges or st.sync_creates:
                phase2_spent = True
        except Exception:  # noqa: BLE001 -- logged below
            log_failure(log, st.raw)
            # Drop this file's already-appended requests and restore their
            # attempt counts — they are never submitted, so they must not
            # consume budget or batch spend.
            # Every cid of this file, including one whose request was never
            # built: the write handle must not list it (athenaeum#4188).
            for cid in [c for c, raw in t3_raw_by_cid.items() if raw is st.raw]:
                del t3_raw_by_cid[cid]
            del t3_requests[requests_mark:]
            usage.api_calls = calls_mark
            st.failed = True

    # --- Phase 2: tier-3 batch ---
    # Issue athenaeum#483: re-check the spend ceiling before the tier-3 submit. The
    # tier-2 batch's cost is now in ``usage``, so a run that stayed under the
    # ceiling through tier-2 but would blow it on tier-3 stops here: the
    # assembled tier-3 requests are dropped (never submitted) and every file
    # with pending tier-3 work — batched creates/merges OR finalize-time sync
    # merges — is deferred rather than half-written. Finalize checks
    # ``st.deferred`` first, so a deferred file never tries to read a result
    # from the (unsubmitted) batch.
    # A resumed ``write`` handle goes straight to finalize; a resumed
    # ``classify`` handle leaves ``t3_results`` unseeded and assembles/submits
    # a new tier-3 batch below, exactly like a fresh cohort.
    t3_results: dict[str, Any] = (
        BatchResults(resume.t3_results) if resume is not None and _t3_seeded else {}
    )
    t3_ceiling = (
        None
        if _t3_seeded
        else spend.ceiling_tripped(
            usage,
            provider=provider,
            config=config,
            store=store,
            cache_dir=effective_cache_dir,
        )
    )
    t3_pending = [
        st
        for st in states
        if not st.failed
        and not st.done
        and not st.deferred
        and not st.in_flight
        and (st.create_ids or st.merge_ids or st.sync_merges or st.sync_creates)
    ]
    if t3_ceiling is not None and t3_pending:
        log.error(
            "Spend ceiling reached (%s) before the tier-3 batch — deferring "
            "%d file(s) with pending writes, not submitting (issue athenaeum#483)",
            t3_ceiling,
            len(t3_pending),
        )
        for st in t3_pending:
            st.deferred = True
    elif t3_requests:
        t3_records = _ref_records(
            t3_raw_by_cid, {r.custom_id: r.params.get("model") for r in t3_requests}
        )
        # Issue athenaeum#1145: a tier-3 batch's application context — which
        # entity to create, which page to merge into, the body the ops were
        # anchored against — exists nowhere else once this run exits. A file
        # that failed during assembly has nothing in the batch.
        t3_work = _tier3_work_document([s for s in states if not s.failed])
        try:
            deadline_spill = True
            t3_outcome = execute_batch(
                effective_write_client,
                t3_requests,
                description="tier3_derive_actions",
                usage=usage,
                knob="write",
                sleep=sleep,
                deadline=deadline,
                reservation=reservation,
                on_submitted=lambda batch_id: _record_submitted(
                    batch_id,
                    t3_records,
                    knob="write",
                    cache_dir=effective_cache_dir,
                    config=config,
                    work=t3_work,
                    supersedes=t2_batch_id,
                ),
            )
        except BatchExecutionError as exc:
            deadline_spill = False
            if exc.batch_id:
                log.error(
                    "Tier-3 batch %s failed (%s) — it was submitted, so a later "
                    "run collects it",
                    exc.batch_id,
                    _shown_error(exc, config),
                )
                t3_outcome = BatchOutcome(batch_id=exc.batch_id, in_flight=True)
                batch_state.mark_in_flight(
                    effective_cache_dir,
                    exc.batch_id,
                    poll_failed=True,
                    failure="" if exc.still_running else _failure_text("poll-error", exc),
                    about_batch=_is_about_the_batch(exc),
                    config=cast("dict[str, Any] | None", config),
                )
            else:
                log.error(
                    "Tier-3 batch failed (%s) — affected files retried next run",
                    _shown_error(exc, config),
                )
                t3_outcome = BatchOutcome()
        if t3_outcome.batch_id and t3_outcome.batch_id == t2_batch_id:
            # One handle per batch id: the write record replaced the
            # classify one, so there is nothing left there to narrow.
            t2_batch_id = ""
        if t3_outcome.in_flight:
            # Issue athenaeum#1144: same as tier-2. A file whose tier-3
            # requests are in this batch cannot finalize — its
            # write-only-when-all-calls-succeeded guarantee is unmet — so
            # it goes in-flight rather than being half-written.
            if deadline_spill:
                batch_state.mark_in_flight(
                    effective_cache_dir,
                    t3_outcome.batch_id,
                    poll_failed=False,
                    config=cast("dict[str, Any] | None", config),
                )
            _book_in_flight(
                t3_outcome.batch_id, t3_raw_by_cid, knob="write", result=result
            )
            for st in states:
                if st.create_ids or st.merge_ids:
                    st.in_flight = True
        elif t3_outcome.batch_id:
            t3_results = t3_outcome.results
            t3_batch_id = _mark_collected_handle(
                t3_outcome.batch_id, cache_dir=effective_cache_dir, config=config
            )

    # --- Finalize per file, in intake order ---
    # All of a file's calls must have succeeded before anything is written
    # (mirrors process_one / tier3_derive_actions's defer-writes-until-success).
    # Same-page synchronous merges execute here, serialized in intake
    # order, re-reading the page fresh so each sees the previous write.
    resolved_config = config if config is not None else load_config(wiki_dir.parent)
    # Issue athenaeum#2216: one AttributionContext for the whole finalize pass,
    # reusing the EntityIndex this run already built (`index`) rather than
    # paying a second O(corpus) scan — the same sharing
    # `pii_attribution.build_attribution_context`'s own docstring documents
    # for the librarian compile loop. Threaded into every one of this
    # function's five tier-3 call sites below so the prose-compile scrub
    # (design `attribution-verification.md` §10.2) runs on this transport's
    # output exactly as it does on the synchronous one.
    # athenaeum#4191: the attribution checks read the run's index too.
    run_context = build_attribution_context(
        parent_store,
        resolved_config,
        entity_index=index,
        excluded_index=excluded_indexes.get(parent_store, resolved_config),
    )
    deferred_now: list[str] = []
    sync_merges_started = False
    # athenaeum#4159: a file is released from the handles just before its first
    # page write, once its model calls have all succeeded: a kill during the
    # writes then re-claims it instead of replaying its creates and merges.
    # Every handle of this pass is recorded by now.
    held_by = batch_state.Narrower(effective_cache_dir, (t2_batch_id, t3_batch_id))
    _release = held_by.drop

    def _in_order() -> Iterator[_FileState]:
        """Yield each state; after its loop body, release it from the handles."""
        for st in states:
            before = (result.created, result.updated, result.escalated)
            yield st
            ref = st.raw.ref
            if ref in result.in_flight_refs:
                continue  # still held for a later run
            _release(ref)
            if ref in result.failed_refs or ref in deferred_now:
                continue
            result.files_done += 1
            if on_file_done is not None:
                on_file_done(
                    st.raw,
                    result.created - before[0],
                    result.updated - before[1],
                    result.escalated - before[2],
                )

    def _record(
        st: _FileState, rows: list[tuple[str, str | None, str]], guard: "NoteGuard | None"
    ) -> None:
        """Write the drop rows ``(stage, reason, text)`` of the note of *st*."""
        for stage, reason, text in rows:
            drops_mod.record_drop(
                facade_for(wiki_dir.parent, config),
                raw_ref=ledger_ref(guard, st.raw.ref),
                content=ledger_text(guard, text),
                note=st.raw.content,
                stage=stage,
                reason=reason,
                run_id=run_id_var.get(),
            )

    def _item_rows(st: _FileState) -> list[tuple[str, str | None, str]]:
        return [(drops_mod.DROP_STAGE_OTHER, r, t) for r, t in st.relevance_drops]

    def _consume(st: _FileState, *, nothing_made: bool) -> bool:
        """Remove the raw file of a finished note; ``False`` when it has to stay.

        A note nothing was made from is a drop, disposed of as on the synchronous
        transport (athenaeum#4542): its card when it has a stricter label, its drop-ledger
        rows and ``librarian.drop_action``. The card and the rows come before the file
        is deleted.
        """
        raw = st.raw
        notes = facade_for(wiki_dir.parent, config)
        settings = cast("dict[str, Any] | None", config)
        done = progress_of(raw, wiki_res.store, wiki_res.location)
        dropped = nothing_made and not st.handled_no_op and not done.has_written
        quote = "" if done.private_names else raw.content
        rows = _item_rows(st)
        if dropped:
            # One row for the whole note; the policy's reason when only it left items out.
            if rows and not st.skipped:
                rows = [(drops_mod.DROP_STAGE_OTHER, st.relevance_drops[-1][0], quote)]
            else:
                stage = drops_mod.DROP_STAGE_OTHER if st.skipped else drops_mod.DROP_STAGE_CLASSIFY
                rows.append((stage, st.skipped[-1] if st.skipped else None, quote))
        if raw.not_asked:  # before the file is removed, so that it stays when refused
            rows.append((drops_mod.DROP_STAGE_OTHER, raw.not_asked, raw.content))
        if not resolve_drop_log(settings):
            rows = []
        try:
            guard = _guard(raw) if rows else None
            if guard is not None:
                ledger_text(guard, "")  # the card, before anything happens to the file
            if not card_kept(raw, notes, settings, root=wiki_dir.parent):
                return False
            moved = dropped and resolve_drop_action(settings) == "quarantine"
            if moved:  # before the rows, so that no row claims a move that failed
                drops_mod.quarantine_raw_file(notes, raw, cache_dir=effective_cache_dir)
                log.info("  Quarantined (dropped): %s", raw.path)
            _record(st, rows, guard)
            raw.not_asked = ""  # its row is written: the caller writes none
            if not moved:
                remove_file(raw.path)
                note_done(raw)
                log.info("  Deleted: %s", raw.path)
        except NotPlacedError as exc:
            log.warning("  %s; the note stays in raw/", exc)
            return False
        except Exception:  # noqa: BLE001 -- logged below
            log_failure(log, raw)
            return False
        note_finished(raw)
        return True

    def _rows_of_the_kept(st: _FileState) -> None:
        """The rows of the items left out of a note that changed on disk and so stays."""
        if st.retain_raw or not st.relevance_drops:
            return
        if resolve_drop_log(cast("dict[str, Any] | None", config)):
            try:
                _record(st, _item_rows(st), _guard(st.raw))
            except NotPlacedError as exc:
                log.warning("  %s; no drop row", exc)
            except Exception:  # noqa: BLE001 -- logged below (athenaeum#4581)
                log_failure(log, st.raw)
                result.failed_refs.append(st.raw.ref)

    finalized_any = False
    for st in _in_order():
        if st.failed:
            result.failed_refs.append(st.raw.ref)
            continue
        if st.in_flight:
            # Issue athenaeum#1144: submitted, billed, and recoverable from the
            # recorded handle. Write nothing and unlink nothing — the raw file
            # is what a later run's collect pass applies the result TO.
            result.in_flight_refs.append(st.raw.ref)
            continue
        if st.deferred:
            deferred_now.append(st.raw.ref)
            continue
        attribution_context = replace(run_context, writer=rights_of(st.raw))
        if finalized_any and _expired():
            # athenaeum#4159: keep the result if a handle holds this file's.
            result.deadline_tripped = True
            held = (t3_batch_id and (st.create_ids or st.merge_ids)) or (
                t2_batch_id and st.t2_id is not None
            )
            (result.in_flight_refs if held else deferred_now).append(st.raw.ref)
            continue
        finalized_any = True
        privacy_decide.starting()
        # Budget gate for the same-page synchronous merges below: each one
        # is a live API call at finalize time, so over-cap files defer here
        # too (their batched tier-3 spend is wasted — acceptable, the next
        # run redoes them). As at phase-2 assembly, the first file to run
        # sync merges proceeds even at the cap (guaranteed progress,
        # one-file overshoot — mirroring the sync loop).
        _sync_work = st.sync_merges or st.sync_creates
        if _sync_work and sync_merges_started and usage.api_calls >= max_api_calls:
            log.warning(
                "API call budget exhausted (%d/%d) before synchronous "
                "merges — deferring %s",
                usage.api_calls,
                max_api_calls,
                st.raw.ref,
            )
            deferred_now.append(st.raw.ref)
            continue
        if st.done:
            if st.address_escalations and (guard := _guard(st.raw)) is not None:
                try:
                    st.address_escalations = guard.redact(st.address_escalations)
                except NotPlacedError as exc:
                    log.warning("  %s; the note stays in raw/", exc)
                    result.failed_refs.append(st.raw.ref)
                    continue
            _release(st.raw.ref)
            result.created += len(st.created)
            result.skipped += len(st.skipped)
            if st.address_escalations:
                # Issue athenaeum#1126: this file's ONLY classification(s)
                # were declined address-shaped ones (no other actions), so
                # ``st.done`` was set at classification time with nothing
                # else to write. Flush the escalation(s) before unlinking —
                # otherwise the raw file's deletion below destroys the fact.
                _demoted = sum(
                    1
                    for _e in st.address_escalations
                    if _e.conflict_type == "oversize_log_demote"
                )
                progress = progress_of(st.raw, wiki_res.store, wiki_res.location)
                try:
                    fresh = progress.unasked(st.address_escalations)
                    st.address_escalations = for_the_public_queue(
                        parent_store,
                        resolved_config,
                        fresh,
                        note=st.raw.ref,
                        made=st.created,
                        changed=st.updated_uids,
                        private_names=st.private_names | progress.private_names,
                        index=index,
                        location=location,
                    )
                    tier4_escalate(
                        st.address_escalations,
                        wiki_dir / "_pending_questions.md",
                        config=resolved_config,
                        store=parent_store,
                    )
                    progress.asked(
                        fresh, st.address_escalations, private=st.address_escalations != fresh
                    )
                except Exception:
                    # Such as a private place that cannot be written: this note waits,
                    # the others of the run do not.
                    log.exception("Failed to process %s", st.raw.ref)
                    result.failed_refs.append(st.raw.ref)
                    continue
                result.escalated += len(st.address_escalations)
                # Issue athenaeum#1248: same derived-from-conflict_type counting
                # as the main finalize branch below and the synchronous
                # transport's _apply_tier3_results. Issue athenaeum#2550
                # removed the sibling oversize_suppressed/oversize_split
                # counting that used to sit here.
                result.oversize_log_demoted += _demoted
            result.updated += len(st.updated_uids)
            if st.retain_raw or st.raw.changed_on_disk():
                log.warning("  Retained (not deleted): %s", st.raw.path)
                result.retained_refs.append(st.raw.ref)
                _rows_of_the_kept(st)
                continue
            if not _consume(st, nothing_made=not (st.created or st.updated_uids)):
                result.failed_refs.append(st.raw.ref)
            continue
        _wrote = False
        try:
            new_entities: list[WikiEntity] = []
            pending_updates: list[tuple[Path, str]] = []
            updated_uids: list[str] = []
            escalations: list[EscalationItem] = list(st.address_escalations)

            for cid, action in st.create_ids:
                msg = t3_results.get(cid)
                if msg is None:
                    raise _BatchItemError(cid)
                # Issue athenaeum#1171: PreambleOnlyResponseError is caught HERE,
                # scoped to just this one create action, so a preamble-only
                # response does not abort the whole raw file's batch result
                # (mirrors tiers.tier3_derive_actions' sync-path handling —
                # the two transports must agree on this behaviour).
                try:
                    # Issue athenaeum#578: tier-3 create enables adaptive thinking —
                    # the text read skips any leading thinking block.
                    # Issue athenaeum#2112: stop_reason is read FIRST (shared
                    # helper), so a thinking-only max_tokens result escalates
                    # instead of raising response_text's ValueError out of the
                    # whole raw file. The batch result message carries its own
                    # stop_reason, mirroring the merge branch below.
                    new_entity = tier3_entity_from_response(
                        action,
                        msg,
                        st.raw.ref,
                        getattr(msg, "stop_reason", None),
                        usage=usage,
                        config=config,
                        attribution_context=attribution_context,
                    )
                except PreambleOnlyResponseError:
                    log.warning(
                        "tier3-create-preamble-rejected-skipped ref=%s name=%s: "
                        "action skipped, NOT treated as a raw-file failure",
                        st.raw.ref,
                        shown_name(action.name),
                    )
                    escalations.append(
                        truncated_create_escalation(
                            action, st.raw.ref, why=PREAMBLE_ONLY_WHY
                        )
                    )
                    continue
                except TruncatedCreateResponseError:
                    # Issue athenaeum#2112: same per-action (never per-file)
                    # scope as the preamble rejection above, plus an explicit
                    # escalation — nothing was written for this entity.
                    escalations.append(
                        truncated_create_escalation(action, st.raw.ref)
                    )
                    continue
                new_entities.append(new_entity)

            guard = _guard(st.raw)
            # Asked again, before any page gets a line about the note: the work may have
            # been sent before the setting was made.
            _actions = _actions_of(st)
            hold = hold_after_model(
                st.raw,
                _actions,
                asked_openly(guard, escalations),
                without_public_companies(
                    private_pages(_actions, resolved_config),
                    parent_store,
                    resolved_config,
                    index,
                    location=location,
                ),
                index,
                resolved_config,
                apart=kept_apart(guard),
            )
            if hold is not None:
                _release(st.raw.ref)
                _keep_note(result, st, hold)
                result.skipped += 1
                result.retained_refs.append(st.raw.ref)
                continue
            for cid, action, page_path, meta, existing_body in st.merge_ids:
                if guard is not None:
                    # A batch can be collected after the page or the settings changed.
                    now = _read_page_text(page_path)
                    if now is not None and not guard.accepts(now):
                        guard.keep_off(page_path, index=index)
                        st.updated_uids.append(action.existing_uid or "")
                        continue
                msg = t3_results.get(cid)
                if msg is None:
                    raise _BatchItemError(cid)
                so_far = text_so_far(pending_updates, page_path)
                if so_far is not None:  # sent by a version that batched both
                    meta, existing_body = parse_frontmatter(so_far)
                # Issue athenaeum#469: apply the batched patch-mode ops deterministically;
                # a live full-echo fallback runs only when the patch response is
                # unparseable, truncated, or fails to apply.
                merge_stop_reason = getattr(msg, "stop_reason", None)
                # Issue athenaeum#578: patch merge enables adaptive thinking —
                # the text read skips any leading thinking block.
                # Issue athenaeum#2110: same as tier3_merge — a thinking-only
                # max_tokens result is the handled truncation, not an error.
                # Issue athenaeum#2112 replaced this site's hand-rolled
                # try/except with the shared helper so the rule lives in
                # exactly one place.
                merge_text = text_or_truncated(msg, merge_stop_reason)
                # Issue athenaeum#2216: the scrub's real target type, resolved
                # from the TARGET page's own frontmatter (already in `meta`)
                # — never `action.entity_type`, which is always "" for a
                # merge action. `or None` turns resolve_page_type's own ""
                # (genuinely no `type:` set) into the "unknown" sentinel too.
                merge_target_type = resolve_page_type(meta) or None
                updated_body, esc, needs_fallback = parse_merge_ops_response(
                    merge_text,
                    action,
                    st.raw.ref,
                    existing_body,
                    stop_reason=merge_stop_reason,
                    store=store,
                    # Issue athenaeum#1463: same shared ``usage`` instance the
                    # synchronous transport threads through — accumulates
                    # citation_only_merges/full_merges identically on both
                    # transports (see TokenUsage's own docstring).
                    usage=usage,
                    attribution_context=attribution_context,
                    target_type=merge_target_type,
                )
                if needs_fallback:
                    updated_body, esc = tier3_merge_full(
                        action,
                        existing_body,
                        st.raw.ref,
                        AnthropicBatchClientBackend(effective_write_client),
                        usage=usage,
                        config=config,
                        attribution_context=attribution_context,
                        target_type=merge_target_type,
                        store=store,
                        location=location,
                    )
                if esc:
                    # Issue athenaeum#2519: same durable write-back stamp as
                    # the st.sync_merges loop below -- this is the OTHER
                    # merge-escalation site in this transport, reached for
                    # an action whose patch-mode (or full-echo fallback)
                    # call actually went through the batch API
                    # (``st.merge_ids`` / ``t3_results``), not the
                    # synchronous ``st.sync_merges`` path. Same page_path/
                    # meta/existing_body already unpacked above, no second
                    # lookup needed.
                    attach_contradiction_writeback_copy(
                        esc,
                        existing_path=page_path,
                        store=store,
                        location=location,
                        observations=action.observations,
                        existing_body=existing_body,
                        source_text=st.raw.content,
                    )
                    escalations.append(esc)
                if updated_body:
                    stamp_merge_provenance(meta, config=config)
                    put_update(
                        pending_updates,
                        updated_uids,
                        page_path,
                        render_frontmatter(meta) + "\n" + updated_body,
                        action.existing_uid or "",
                    )

            if st.sync_merges or st.sync_creates:
                sync_merges_started = True
            # Issue athenaeum#1175: unbatched tier-3 creates, live at finalize.
            # Ordered before the merges so a file's creates and merges execute
            # in the same relative order the batched path applies them in.
            for action in st.sync_creates:
                # Issue athenaeum#1171: same per-action rejection handling as the
                # batched create loop above — see that block's comment.
                try:
                    new_entity = tier3_create(
                        action,
                        st.raw.ref,
                        AnthropicBatchClientBackend(effective_write_client),
                        store=store,
                        location=location,
                        usage=usage,
                        config=config,
                        attribution_context=attribution_context,
                    )
                except PreambleOnlyResponseError:
                    log.warning(
                        "tier3-create-preamble-rejected-skipped ref=%s name=%s: "
                        "action skipped, NOT treated as a raw-file failure",
                        st.raw.ref,
                        shown_name(action.name),
                    )
                    escalations.append(
                        truncated_create_escalation(
                            action, st.raw.ref, why=PREAMBLE_ONLY_WHY
                        )
                    )
                    continue
                except TruncatedCreateResponseError:
                    # Issue athenaeum#2112: tier3_create raises this for a
                    # thinking-only max_tokens response; same per-action scope
                    # and explicit escalation as the batched create loop above.
                    escalations.append(
                        truncated_create_escalation(action, st.raw.ref)
                    )
                    continue
                new_entities.append(new_entity)
            for action in st.sync_merges:
                existing_path = index.page_for_update(action.existing_uid or "")
                page_text = None
                waiting = False
                if existing_path is not None:
                    page_text = text_so_far(pending_updates, existing_path)
                    waiting = page_text is not None
                    if page_text is None:
                        page_text = _read_page_text(existing_path)
                if existing_path is None or page_text is None:
                    # It was there when the batch was sent.
                    raise _PageGone(action.existing_uid or "")
                if guard is not None:
                    if not guard.accepts(page_text):
                        guard.keep_off(existing_path, index=index)
                        st.updated_uids.append(action.existing_uid or "")
                        continue
                    guard.saw(existing_path, page_text)
                meta, existing_body = parse_frontmatter(page_text)

                # Issue athenaeum#1182: page-size invariant, enforced BEFORE the
                # merge prompt is built or any model call is made — mirrors
                # tier3_derive_actions's synchronous "update" branch exactly
                # (same check_page_size_gate call, now also passed
                # existing_path/existing_meta/wiki_root — issue athenaeum#1248),
                # since this loop is that same synchronous merge, just
                # reached from the batch transport's finalize step instead
                # of process_one.
                oversize_escalation = check_page_size_gate(
                    action,
                    existing_body,
                    st.raw.ref,
                    config,
                    # as in tier3_derive_actions: not while an update waits (athenaeum#4594)
                    existing_path=None if waiting else existing_path,
                    existing_meta=meta,
                    store=store,
                    location=location,
                )
                if oversize_escalation is not None:
                    escalations.append(oversize_escalation)
                    continue

                # Issue athenaeum#1627 (audit-on-touch): re-audit the TARGET
                # page before the merge call below rewrites it — mirrors
                # the assembly-site call above and tier3_derive_actions's
                # synchronous placement.
                if audit_hook is not None:
                    audit_hook(action.existing_uid or "", existing_path, meta, existing_body)

                updated_body, esc = tier3_merge(
                    action,
                    existing_body,
                    st.raw.ref,
                    AnthropicBatchClientBackend(effective_write_client),
                    usage=usage,
                    config=config,
                    store=store,
                    location=location,
                    # Issue athenaeum#1289: this loop (``st.sync_merges``) is
                    # reached for THREE reasons (see the append sites above:
                    # ``not batch_write``, a same-page multi-merge group, or
                    # an anchor-unsafe body) — only the middle one is the
                    # declared ``SURFACE_SAME_PAGE_MULTI_MERGE`` surface.
                    # When ``batch_write`` is False the write knob is not
                    # batched at ALL this run, so every merge lands here
                    # regardless of same-page grouping — tagging those as
                    # the same-page surface would overcount it, so leave
                    # them unattributed instead. The anchor-unsafe reason is
                    # harmless either way: tier3_merge re-checks it first and
                    # routes straight to tier3_merge_full, which always tags
                    # its OWN declared surface regardless of what is passed
                    # here.
                    surface=(
                        SURFACE_SAME_PAGE_MULTI_MERGE if batch_write else None
                    ),
                    attribution_context=attribution_context,
                    # Issue athenaeum#2216: resolved from `meta` (already
                    # read above), never `action.entity_type` — see the
                    # batched-merge loop's own comment above for why.
                    target_type=resolve_page_type(meta) or None,
                )
                if updated_body is None and action.unwritten_why:
                    escalations.append(
                        unwritten_claim_escalation(
                            action.name, st.raw.ref, action.unwritten_why, action.observations
                        )
                    )
                if esc:
                    # Issue athenaeum#2519: same durable write-back stamp as
                    # the synchronous path (tier3_derive_actions) — this
                    # loop is that same merge, reached via the batch
                    # transport's finalize step.
                    attach_contradiction_writeback_copy(
                        esc,
                        existing_path=existing_path,
                        store=store,
                        location=location,
                        observations=action.observations,
                        existing_body=existing_body,
                        source_text=st.raw.content,
                    )
                    escalations.append(esc)
                if updated_body:
                    stamp_merge_provenance(meta, config=config)
                    put_update(
                        pending_updates,
                        updated_uids,
                        existing_path,
                        render_frontmatter(meta) + "\n" + updated_body,
                        action.existing_uid or "",
                    )

            # Issue athenaeum#1949: the same routing guard
            # `compile_file._apply_tier3_results` applies on the synchronous
            # path, at the same point (before the merge writes). This guard
            # can PREVENT a write, which is wiki-visible, and this
            # transport's standing contract with the synchronous one — see
            # the `stamp_related_edges` comment below — is that a
            # write-boundary behaviour belongs on both or on neither.
            # The lookup shares the run's excluded-record index (athenaeum#4191).
            _release(st.raw.ref)
            if guard is not None:  # athenaeum#4490: the label first, then the place
                for _new in new_entities:
                    guard.label_new_entity(_new)
            _away = store_away_for(new_entities, resolved_config, parent_store)
            if _away is not None:  # as compile_file._apply_tier3_results (athenaeum#4486)
                log.warning("  Refused (read-only surface): %s", _away)
                log.warning("  Retained (not deleted): %s", st.raw.path)
                result.read_only_refused += 1
                result.kept_notes[st.raw.ref] = (
                    st.raw, stuck_ledger_mod.PRIVATE_STORE_AWAY, False
                )
                result.retained_refs.append(st.raw.ref)
                continue
            _private_names = without_public_companies(
                private_pages(_actions, resolved_config),
                parent_store,
                resolved_config,
                index,
                location=location,
            )
            # Asked before the check below says so of this run.
            _gave = storage.gave_to_private_page(parent_store, st.raw.ref)
            # And once more, with the questions the merges raised.
            _open = asked_openly(guard, escalations)
            hold = hold_after_model(
                st.raw, _actions, _open, _private_names, index, resolved_config,
                apart=kept_apart(guard),
            ) or hold_for_private_page(
                st.raw, new_entities, _open, _private_names, parent_store, resolved_config,
                location=location, constraints=False, apart=kept_apart(guard),
            )  # fmt: skip
            if hold is not None:
                _keep_note(result, st, hold)
                result.skipped += 1
                result.retained_refs.append(st.raw.ref)
                continue
            # The same last guard as ``compile_file._apply_tier3_results``: a merge
            # that would drop most of a page is queued instead of written.
            _admitted: list[int] = []
            for _idx, (_path, _content) in enumerate(pending_updates):
                _shrunk = refuse_merge_that_drops_page(
                    _read_page_text(_path),
                    _content,
                    source_ref=st.raw.ref,
                    source_text=st.raw.content,
                    page_name=_path.name,
                )
                if _shrunk is None:
                    _admitted.append(_idx)
                else:
                    # The same page path every contradiction block names.
                    _kept = _shrunk.conflicting_claims
                    attach_contradiction_writeback_copy(
                        _shrunk,
                        existing_path=_path,
                        store=wiki_res.store,
                        observations="",
                        existing_body="",
                        location=wiki_res.location,
                    )
                    _shrunk.conflicting_claims = _kept
                    escalations.append(_shrunk)
            _sender_index = (
                excluded_indexes.get(wiki_res.store, resolved_config)
                if correspondent_from_raw(st.raw).address
                else None
            )
            _route = classify_route(
                correspondent_uid=resolved_correspondent_uid(
                    st.raw,
                    index=index,
                    store=wiki_res.store,
                    location=wiki_res.location,
                    config=resolved_config,
                    excluded_index=_sender_index,
                ),
                pending_updates=pending_updates,
                updated_uids=updated_uids,
                # No field-constraint guard runs on this transport, so the
                # shrink guard above is all that can hold a merge back here.
                admitted=_admitted,
                raw=st.raw,
            )
            for _reason in _route.reasons:
                log.warning(
                    "  Routing divergence (%s): %s", st.raw.ref, _reason
                )
            if _route.asks:
                escalations.append(
                    route_question(st.raw, _route, parked(st.raw.content, st.raw.ref))
                )
            elif _route.prevented:
                escalations.append(
                    EscalationItem(
                        raw_ref=st.raw.ref,
                        entity_name=_route.correspondent_uid,
                        conflict_type="ambiguous",
                        description=(
                            f"Refused {len(_route.prevented)} update(s) from "
                            f"{st.raw.ref} to a person page other than the "
                            f"correspondent's ({_route.correspondent_uid}), whose "
                            "own page received no write at all. Reasons: "
                            + "; ".join(_route.reasons)
                            + f"\n\nThe note:\n\n{parked(st.raw.content, st.raw.ref)}"
                        ),
                    )
                )

            # athenaeum#4490: the card gets the questions before any page is written, so
            # that a card that cannot be written leaves every page as it was.
            # athenaeum#4562: and they are asked before any page is written, so that a
            # question that cannot be saved leaves every page as it was.
            progress = progress_of(st.raw, wiki_res.store, wiki_res.location)

            def _ask(
                items: list[EscalationItem],
                to_come: Sequence[WikiEntity] = (),
                *,
                st: _FileState = st,
                guard: NoteGuard | None = guard,
                progress: NoteProgress = progress,
                made: list[WikiEntity] = new_entities,
                changed: list[str] = updated_uids,
                private: set[str] = st.private_names | _private_names,
                gave: bool = _gave,
            ) -> int:
                """Ask those of *items* that no earlier run asked. Returns how many. The
                pages of *to_come* are not written yet."""
                fresh = progress.unasked(items)
                asked = about_pages_to_come(fresh, to_come)
                if guard is not None:
                    # The one question that stands for them may have been asked as well.
                    asked = progress.unasked(guard.redact(asked))
                items = asked
                if items:
                    items = for_the_public_queue(
                        parent_store,
                        resolved_config,
                        items,
                        note=st.raw.ref,
                        made=[*st.created, *made],
                        changed=[*st.updated_uids, *changed],
                        private_names=private | progress.private_names,
                        index=index,
                        location=location,
                        gave=gave,
                    )
                    tier4_escalate(
                        items,
                        wiki_dir / "_pending_questions.md",
                        config=resolved_config,
                        store=parent_store,
                    )
                progress.asked([*fresh, *asked], items, private=items != asked)
                # athenaeum#1248: counted by conflict_type, as on the synchronous transport.
                result.oversize_log_demoted += sum(
                    1 for item in asked if item.conflict_type == "oversize_log_demote"
                )
                return len(items)

            _asked = _ask(escalations, new_entities)

            # All calls for this file succeeded — apply writes (updates
            # first, then creates, matching the synchronous order).
            _applied_updated_uids: list[str] = []
            # athenaeum#2619: set when the store-boundary link guard refuses a
            # write; the raw is then retained, never deleted.
            _link_refused = False
            _private_exists = False
            # athenaeum#4002: set when one was refused for another reason than privacy.
            _refused_otherwise = st.retain_raw
            _prevented_uids: list[str] = []
            _ro_refused = 0
            for _update_idx, (path, content) in enumerate(pending_updates):
                if _update_idx not in _admitted:
                    continue
                if _update_idx in _route.prevented:
                    result.misrouted_prevented += 1
                    if _update_idx < len(updated_uids):
                        _prevented_uids.append(str(updated_uids[_update_idx]).strip())
                    continue
                if progress.has_text(path):
                    log.info("  An earlier run wrote this note to its page: %s", path.name)
                    st.handled_no_op = True  # so the note is not taken for a dropped one
                    continue
                _ro_refusal = refuse_read_only_write(
                    path, wiki_dir.parent, resolved_config, op="compile update"
                )
                if _ro_refusal is not None:
                    log.warning("  Refused (read-only surface): %s", _ro_refusal)
                    _ro_refused += 1
                    continue
                if guard is not None and not guard.may_write(path, content):
                    _retain_on_label_change(st, path)
                    continue
                _held = hold_counts()
                if not admit_page_write(
                    store,
                    path,
                    content,
                    index=index,
                    config=resolved_config,
                    source="batch-merge",
                    location=location,
                ):
                    _link_refused = True
                    _refused_otherwise |= hold_counts() == _held
                    continue
                if guard is not None:
                    content = keep_pointers(_read_page_text(path), content)
                progress.writing(path, content)
                dir_view(path.parent).pages.put(path.name, content.encode("utf-8"))
                progress.wrote(path)
                _wrote = True
                if _update_idx < len(updated_uids):
                    _applied_updated_uids.append(str(updated_uids[_update_idx]).strip())
            # Issue athenaeum#1576: the same compile-time ``related:`` stamp
            # ``compile_file._apply_tier3_results`` applies on the synchronous
            # path, at the same point (after the merge writes, before the
            # create loop renders). The batch and synchronous transports must
            # produce byte-identical wiki output --
            # ``TestBatchSyncEquivalence::test_wiki_output_identical`` is that
            # contract -- so a write-boundary behaviour added to one belongs on
            # both or on neither.
            stamp_related_edges(
                new_entities,
                relatedness_run_index(store, location=location),
                keep_out=lambda e: belongs_in_a_private_place(
                    store, resolved_config, parse_frontmatter(e.render())[0], location=location
                ),
            )
            written_entities: list[WikiEntity] = []
            # Per-type target surface (athenaeum#2618), resolved up front so a
            # class mapped to a non-indexed surface raises before any write.
            # A class mapped to a READ-ONLY surface (athenaeum#2621) is refused
            # per entity: nothing is written, the raw is retained (see below).
            _create_roots: list[Path | None] = []
            _create_vaults: list[str | None] = []
            for _e in new_entities:
                try:
                    _dest = destination_for_new_entity(
                        _e, resolved_config, parent_store
                    )
                    _create_roots.append(_dest.root)
                    # athenaeum#3174: a name already held in the vault is an
                    # update there, not a second page; keep the raw.
                    if vault_page_exists(
                        _dest,
                        _e.name,
                        reader=content_reader_for(wiki_dir.parent, resolved_config),
                    ):
                        log.warning("  Refused (page already in vault %s)", _dest.vault)
                        _link_refused = _refused_otherwise = True
                        _private_exists = True
                        _create_roots[-1] = None
                        _create_vaults.append(None)
                    else:
                        _create_vaults.append(_dest.vault)
                except ReadOnlySurfaceError as _exc:
                    log.warning("  Refused (read-only surface): %s", _exc)
                    _ro_refused += 1
                    _create_roots.append(None)
                    _create_vaults.append(None)
            for entity, _create_root, _create_vault in zip(
                new_entities, _create_roots, _create_vaults
            ):
                if _create_root is None:
                    continue
                if guard is not None and guard.note_changed():
                    _retain_on_label_change(st, _create_root / entity.filename)
                    continue
                rendered = entity.render()
                if guard is not None:
                    rendered = guard.label_new_page(rendered)
                # Same schema gate as process_one: re-parse the rendered
                # frontmatter so the validator sees the on-disk bytes.
                rendered_meta, _ = parse_frontmatter(rendered)
                validate_wiki_meta(
                    rendered_meta, declared_types=valid_types, off_page=off_page_fields(config)
                )
                # Write-boundary type guard (issue athenaeum#1196): same
                # backstop as process_one/_apply_tier3_results — refuse a
                # type outside declared ∪ KNOWN_TYPES regardless of whether
                # an upstream clamp already should have caught it.
                if not guard_entity_write_type(
                    store,
                    entity.filename,
                    rendered,
                    rendered_meta,
                    source="batch",
                    location=location,
                    private_ref=private_ref(guard),
                ):
                    result.type_rejected += 1
                    if private_ref(guard) is not None:
                        st.retain_raw = True
                        result.refused.append(st.raw)
                    continue
                _ro_refusal = refuse_read_only_write(
                    _create_root / entity.filename,
                    wiki_dir.parent,
                    resolved_config,
                    op="compile create",
                )
                if _ro_refusal is not None:
                    log.warning("  Refused (read-only surface): %s", _ro_refusal)
                    _ro_refused += 1
                    continue
                _held = hold_counts()
                if not admit_page_write(
                    store,
                    _create_root / entity.filename,
                    rendered,
                    index=index,
                    config=resolved_config,
                    source="batch-create",
                    location=location,
                ):
                    _link_refused = True
                    _refused_otherwise |= hold_counts() == _held
                    if private_ref(guard) is not None and hold_counts() == _held:
                        result.refused.append(st.raw)  # no privacy hold covers it
                    continue
                progress.writing(_create_root / entity.filename, rendered)
                dir_view(_create_root).pages.put(
                    entity.filename, rendered.encode("utf-8")
                )
                progress.wrote(_create_root / entity.filename)
                _wrote = True
                if _create_vault is None:
                    index.register(entity, root=_create_root)
                else:
                    note_vault_page(_create_vault)  # never in the main name index
                written_entities.append(entity)
                if _create_vault is None:
                    log.info("  Created: %s → %s", entity.name, entity.filename)
                else:  # athenaeum#3174: a vault page's title and file name are not logged
                    log.info("  Created: 1 page in vault %s", _create_vault)

            # athenaeum#4588: the address of the note's sender, as on the synchronous path.
            _sender = ProcessingResult(st.raw)
            _late: list[EscalationItem] = []
            record_correspondent_contact(
                _sender,
                raw=st.raw,
                created_people=[
                    e for e in written_entities
                    if str(e.type).strip().casefold() == PERSON_ENTITY_TYPE
                ],
                escalations=_late,
                store=wiki_res.store,
                location=wiki_res.location,
                knowledge_store=parent_store,
                index=index,
                config=resolved_config,
                excluded_index=_sender_index,
            )
            st.handled_no_op |= _sender.handled_no_op
            if _sender.retain_raw:
                st.retain_raw = True
                result.refused.append(st.raw)
            _asked += _ask(_late)

            result.created += len(written_entities)
            # Issue athenaeum#1949: a refused misroute is never counted as an
            # update — it never reached disk, same posture as the synchronous
            # transport's `result.updated` exclusion.
            result.updated += len(_applied_updated_uids) + len(st.updated_uids)
            result.escalated += _asked
            result.skipped += len(st.skipped)
            if _private_exists:
                result.kept_notes[st.raw.ref] = (
                    st.raw,
                    stuck_ledger_mod.PRIVATE_PAGE_EXISTS,
                    bool(written_entities or _applied_updated_uids),
                )
            # Issue athenaeum#2468 removed the durable per-file compile-route
            # ledger row the synchronous transport used to write here too
            # (issue athenaeum#1949's `compile_routing.record_compile_route`)
            # -- nothing outside its own tests ever read it.
            if _ro_refused:
                # Issue athenaeum#2621: a read-only refusal never consumes the raw.
                result.read_only_refused += _ro_refused
                log.warning("  Retained (not deleted): %s", st.raw.path)
            elif _link_refused:
                _note_held(
                    result,
                    st.raw,
                    facade_for(wiki_dir.parent, config),
                    config,
                    written=_wrote,
                    other=_refused_otherwise,
                )
                log.warning("  Retained (a page was held or refused): %s", st.raw.path)
            elif st.retain_raw or st.raw.changed_on_disk():
                log.warning("  Retained (not deleted): %s", st.raw.path)
                _rows_of_the_kept(st)
            elif not _consume(
                st,
                nothing_made=not (
                    written_entities or _applied_updated_uids or st.updated_uids
                ),
            ):
                result.failed_refs.append(st.raw.ref)
            else:
                continue  # the raw file is gone
            result.retained_refs.append(st.raw.ref)
        except _PageGone as gone:
            # No page has a line of this note yet, and none gets one: a later run reads it
            # whole, so no page gets its part twice (:func:`_states_for_write_handle`). A
            # pointer to a stricter note may be there, and is not written a second time.
            log.warning(
                "merge target %s is gone, keeping the note for a later run (%s)",
                gone,
                st.raw.ref,
            )
            result.retained_refs.append(st.raw.ref)
        except _BatchItemError as exc:
            log.error(
                "Batch result failed for %s (request %s) — retried next run",
                st.raw.ref,
                exc,
            )
            _note_request_error(result, st, t3_results, str(exc))
            result.failed_refs.append(st.raw.ref)
        except TransientAPIError as exc:
            log.error(
                "Gave up after %d retries (transient API overload) %s: %s",
                exc.attempts,
                st.raw.ref,
                type(exc.last_error).__name__,
            )
            result.failed_refs.append(st.raw.ref)
        except Exception as exc:  # noqa: BLE001 -- logged below
            if isinstance(exc, ValueError) and private_pages(_actions_of(st), resolved_config):
                _keep_note(result, st, PAGE_FAILED)  # the message may quote the page
                result.retained_refs.append(st.raw.ref)
                continue
            log_failure(log, st.raw)
            _note_held(
                result, st.raw, facade_for(wiki_dir.parent, config), config, exc, written=_wrote
            )
            result.failed_refs.append(st.raw.ref)

    # athenaeum#4490: a note whose card could not be written waits longer each time.
    result.unplaced = [
        st.raw
        for st in states
        if st.raw.note_guard is not None
        and st.raw.note_guard.unplaced
        and st.raw.ref in result.failed_refs
    ]
    # Intake order: files deferred at phase-2/finalize precede the tail
    # deferred at phase-1 assembly (raw_files[i:]).
    result.deferred_refs = deferred_now + result.deferred_refs
    return result


# ---------------------------------------------------------------------------
# Issue athenaeum#1145 — the collect-only adoption path.
#
# A run whose only work is collecting a PRIOR run's batch is a valid and
# useful run. This phase executes at the START of the entity phase, before
# the claim loop and before any new submission, for three independent
# reasons — any one of which alone forces the ordering:
#
#   1. Ceiling correctness. Collected batch cost enters ``usage`` via
#      ``add_batch_tokens``. Submitting first evaluates the pre-submit
#      ceiling check against a ``usage`` missing the cost the run is about to
#      book.
#   2. Index freshness. Collected tier-3 creates mutate the corpus that a new
#      cohort's ``tier1_programmatic_match`` reads. Submitting first means the
#      new cohort cannot tier-1-match entities this very run created.
#   3. Lease release. Leased refs must be released before the claim loop
#      computes the new submit set, or that set is computed against a stale
#      exclusion and either double-claims or starves.
# ---------------------------------------------------------------------------


@dataclass
class BatchCollectResult:
    """Aggregate outcome of :func:`collect_pending_batches`."""

    created: int = 0
    updated: int = 0
    escalated: int = 0
    skipped: int = 0
    degraded: int = 0
    truncated: int = 0
    #: Issue athenaeum#1248: summed from each inner process_batch_run() call's
    #: BatchRunResult.oversize_log_demoted — see that field's docstring.
    #: Issue athenaeum#2550 removed this field's two siblings,
    #: oversize_suppressed and oversize_split.
    oversize_log_demoted: int = 0
    #: Issue athenaeum#1196: same write-boundary-guard counter as
    #: :attr:`BatchRunResult.type_rejected`, folded up from the underlying
    #: :func:`process_batch_run` call this collect delegates to.
    type_rejected: int = 0
    #: Refs whose results were applied and whose raw file was consumed. These
    #: ARE files drained this run, even though they were never in this run's
    #: claim — the athenaeum#470 backlog-drain advisor must see them.
    collected_refs: list[str] = field(default_factory=list)
    #: Of those, the refs whose raw file stays in ``raw/`` (athenaeum#4526).
    retained_refs: list[str] = field(default_factory=list)
    #: Refs whose application failed; raw stays on disk, re-claimed next run.
    #: athenaeum#4222: ``ref -> (raw, error type, message, fault group)`` per
    #: file whose request got no message (see
    #: :meth:`~athenaeum.batch_transport.BatchResults.fault_of`).
    request_errors: dict[str, tuple[RawFile, str, str, str]] = field(
        default_factory=dict
    )
    failed_refs: list[str] = field(default_factory=list)
    #: ``ref -> note`` of every note a collected batch was about.
    files: dict[str, RawFile] = field(default_factory=dict)
    #: Refs that update, or may be about, a page which went to a private store meanwhile
    #: (athenaeum#4486).
    #: Nothing is written for them; the raw stays on disk. No failure.
    kept_refs: list[str] = field(default_factory=list)
    #: As :attr:`BatchRunResult.kept_notes`.
    kept_notes: dict[str, tuple[RawFile, str, bool]] = field(default_factory=dict)
    #: ``ref -> what happened to the page`` of those whose page somebody changed meanwhile
    #: (athenaeum#4593). They are in ``kept_notes`` and ``failed_refs`` too.
    page_changed: dict[str, str] = field(default_factory=dict)
    #: athenaeum#4002: the notes that stay in ``raw/`` because a page of them was held for
    #: privacy, by ref. One that also failed is in ``failed_refs`` too.
    privacy_held: dict[str, HeldNote] = field(default_factory=dict)
    #: athenaeum#4490: failed notes whose private card could not be written.
    unplaced: list[RawFile] = field(default_factory=list)
    #: Stricter notes kept because their new page was refused (athenaeum#4490).
    refused: list[RawFile] = field(default_factory=list)
    #: Refs still held by a batch that had not ended at collect time, plus any
    #: whose collect pipelined into a NEW batch that then spilled (athenaeum#1144).
    in_flight_refs: list[str] = field(default_factory=list)
    #: Batch ids retired (results consumed) and kept (still in flight).
    retired_handles: list[str] = field(default_factory=list)
    kept_handles: list[str] = field(default_factory=list)
    #: athenaeum#4189: batch ids this run did not poll: backing off, or every
    #: file held by another batch.
    backed_off: list[str] = field(default_factory=list)
    #: athenaeum#4189: ``id:attempts:reason`` per batch retired for failing.
    retired_failing: list[str] = field(default_factory=list)
    #: Issue athenaeum#1146 AC7: every reconciliation outcome, counted by reason.
    #: Keys are reconciliation reasons (``collected``, ``in-flight``,
    #: ``raw-mutated``, …). None of these is silent —
    #: the run summary renders the whole map, so an operator sees "3 handles
    #: kept in flight, 1 retired past retention, 2 refs discarded as mutated"
    #: without reading the log.
    reconciliation: dict[str, int] = field(default_factory=dict)
    #: athenaeum#4159: the run deadline stopped the apply between files.
    deadline_tripped: bool = False

    def _count(self, reason: str, n: int = 1) -> None:
        if n:
            self.reconciliation[reason] = self.reconciliation.get(reason, 0) + n


def _raw_file_from_record(
    record: batch_state.RefRecord, reader: ContentReader
) -> tuple[RawFile | None, str | None]:
    """Rebuild the :class:`RawFile` a ref record points at, or say why not.

    Returns ``(raw, None)`` when the file is present AND unchanged since claim
    time, else ``(None, reason)`` with a reconciliation reason.

    Two distinct discards, with the same remedy and different causes
    (athenaeum#1146 AC4/AC5):

    - **missing** — the file is gone. It cannot be finalized (finalize unlinks
      it on success) and there is nothing left to apply a result to.
    - **mutated** — the file is there but its bytes differ from the hash taken
      at claim time. The result describes CONTENT THAT NO LONGER EXISTS;
      applying it would write a classification of the old text onto the new.
      This is the case most likely to be missed, because everything about the
      handle still looks valid.

    An empty stored hash means the file was unreadable at claim time
    (athenaeum#1143's fail-open), so unchanged-ness cannot be PROVEN either way.
    That is treated as "not disproven" and the result is applied — the same
    direction athenaeum#1143 already chose, rather than discarding paid-for work
    on the absence of evidence.
    """
    path = Path(record.path)
    if dir_view(path.parent).files.stamp(path.name) is None:
        return None, "raw-missing"
    from athenaeum.intake import RAW_FILE_RE

    source = record.ref.split("/", 1)[0] if "/" in record.ref else path.parent.name
    m = RAW_FILE_RE.match(path.name)
    raw = RawFile(
        path=path,
        source=source,
        timestamp=m.group(1) if m else "",
        uuid8=m.group(2) if m else "",
        reader=reader,
    )
    if record.content_hash:
        # The bytes compared are the ones used from here on, so an edit made after the
        # comparison counts as an edit (athenaeum#4002).
        try:
            _ = raw.content
        except (OSError, ValueError, BackendError, local.LocalRefusal):
            return None, "raw-mutated"
        if (raw.read_hash or "")[: len(record.content_hash)] != record.content_hash:
            return None, "raw-mutated"
    return raw, None


def _log_discard(reason: str, ref: str, batch_id: str) -> None:
    log.warning(
        "collect: %s — discarding the result for %s (batch %s); its raw file "
        "is re-claimed from scratch",
        "leased raw file is gone"
        if reason == "raw-missing"
        else "a relevance-policy `never` rule now covers the whole raw"
        if reason == "relevance-policy"
        else "leased raw file CHANGED since claim time",
        ref,
        batch_id,
    )


def _keep_for_moved_page(
    out: "BatchCollectResult", ref: str, batch_id: str, dropped: list[str]
) -> None:
    """Apply nothing for the file *ref*, and keep it: its page is in a private store by now."""
    _log_discard("page-moved", ref, batch_id)
    out._count("page-moved")
    out.kept_refs.append(ref)
    dropped.append(ref)


def _recorded_hints(work: dict[str, Any] | None, custom_id: str) -> list[str] | None:
    """The uids a classify handle recorded as hinted, or ``None`` if unreadable."""
    hinted = (work or {}).get("hinted")
    uids = hinted.get(custom_id) if isinstance(hinted, dict) else None
    if isinstance(uids, list) and all(isinstance(uid, str) for uid in uids):
        return uids
    return None


def _states_for_classify_handle(
    handle: batch_state.PendingBatch,
    index: EntityIndex,
    *,
    config: dict[str, object] | None,
    out: "BatchCollectResult",
    reader: ContentReader,
    store: storage.StorageFacade,
    relevance_policy: RelevancePolicy | None = None,
) -> tuple[list[_FileState], list[str]]:
    """Rebuild the per-file states a collected ``classify`` batch applies to.

    The raw is re-read from disk here, so the athenaeum#2644 relevance gate is
    re-applied exactly as the submitting run applied it: covered items never
    reach the write tier. A raw that is now covered WHOLE (a ``never`` rule
    added since submit) is handed back as dropped and stays on disk, so the
    next run's gate drops it with full drop accounting.

    The tier-0/1 pass is re-run rather than restored: it is programmatic and
    free, and re-running it against the CURRENT index is strictly better than
    replaying a stale match set — a page created since the submit is now
    tier-1-matchable. ``tier0_passthrough`` is deliberately not re-run: a
    passthrough file never gets a tier-2 request, so no ref in a classify
    handle can be one.
    """
    knowledge_dir = store.directory()
    states: list[_FileState] = []
    dropped: list[str] = []
    for custom_id, record in sorted(handle.refs.items()):
        raw, reason = _raw_file_from_record(record, reader)
        if raw is None:
            _log_discard(reason or "raw-missing", record.ref, handle.batch_id)
            out._count(reason or "raw-missing")
            dropped.append(record.ref)
            continue
        # athenaeum#4486: the model was told that the page is known, so its answer leaves the
        # page out. With the page in a private store the note would be used up for nothing.
        if storage.may_mean_page_moved_since(
            store, cast("dict[str, Any] | None", config), handle.submitted_at, raw.content
        ):
            _keep_for_moved_page(out, record.ref, handle.batch_id, dropped)
            continue
        # athenaeum#3168: the raw is re-read from disk, so re-apply the
        # first-read screen the submitting run applied.
        screen_raw_for_read(raw, config=config, knowledge_root=knowledge_dir)
        guard_for(raw, store, config, root=knowledge_dir)
        _discarded_types = discarded_page_types(config)
        left_items: list[tuple[str, str]] = []
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            _rp_gate = gate_raw_content(
                relevance_policy,
                raw.content,
                jsonl=raw.path.suffix.lower() == ".jsonl",
                discarded=_discarded_types,
            )
            left_items = [(d.reason, d.excerpt) for d in _rp_gate.drops]
            if _rp_gate.fully_dropped:
                _log_discard("relevance-policy", record.ref, handle.batch_id)
                out._count("relevance-policy")
                dropped.append(record.ref)
                continue
            raw._content = _rp_gate.kept_content
        st = _FileState(raw=raw)
        st.relevance_drops = left_items
        # Same in-memory guard the submitting run applied before assembling
        # the request, so the observations this file contributes are the same
        # bytes either transport would have produced.
        st.note_access = _note_access(raw)
        raw._content = flag_self_resolving_claims(raw.content)
        st.matched = tier1_programmatic_match(raw, index, config=config)
        st.t2_id = custom_id
        st.hinted_at_submit = _recorded_hints(handle.work, custom_id)
        states.append(st)
    return states, dropped


def _in_private_store(
    store: storage.StorageFacade, config: dict[str, Any] | None, uid: str
) -> bool:
    try:
        return storage.private_page_with(store, config, uid) is not None
    except storage.PrivateStoreAway:  # and which pages it had is not known
        return True


def _updates_page_that_moved(entry: dict[str, Any], moved: Callable[[str], bool]) -> bool:
    """Whether the work document *entry* of a file updates a page *moved* says yes to."""
    merges = entry.get("merges")
    specs = merges.values() if isinstance(merges, dict) else ()
    sync = entry.get("sync_merges")
    found = [spec.get("action") for spec in specs if isinstance(spec, dict)]
    found.extend(sync if isinstance(sync, list) else ())
    actions = (_action_from_json(each) for each in found)
    return any(a is not None and moved(a.existing_uid or "") for a in actions)


def _states_for_write_handle(
    handle: batch_state.PendingBatch,
    *,
    out: "BatchCollectResult",
    reader: ContentReader,
    rescreen: Callable[[RawFile], None],
    moved: Callable[[str], bool] = lambda uid: False,
) -> tuple[list[_FileState], list[str]]:
    """Rebuild the per-file states a collected ``write`` batch applies to.

    *moved* says whether the page with a uid went to a private store since the batch was
    sent (athenaeum#4486). A file that updates one is dropped whole and its note is kept:
    :attr:`BatchCollectResult.kept_refs`.

    Everything comes from the handle's ``work`` document — see
    :func:`_tier3_work_document`. A handle with no usable document (recorded
    before athenaeum#1145, or written by a newer version this reader does not
    understand) yields no states: it retires uncollected and its refs are
    re-claimed from scratch. Wasteful, but never silent and never wrong.
    """
    work = handle.work
    if not isinstance(work, dict) or work.get("version") != WORK_DOC_VERSION:
        return [], sorted({r.ref for r in handle.refs.values()})
    files = work.get("files")
    if not isinstance(files, dict):
        return [], sorted({r.ref for r in handle.refs.values()})

    record_by_ref = {r.ref: r for r in handle.refs.values()}
    states: list[_FileState] = []
    dropped: list[str] = []
    for ref in sorted(files):
        entry = files[ref]
        record = record_by_ref.get(ref)
        if not isinstance(entry, dict) or record is None:
            dropped.append(ref)
            continue
        raw, reason = _raw_file_from_record(record, reader)
        if raw is None:
            _log_discard(reason or "raw-missing", ref, handle.batch_id)
            out._count(reason or "raw-missing")
            dropped.append(ref)
            continue
        if _updates_page_that_moved(entry, moved):
            _keep_for_moved_page(out, ref, handle.batch_id, dropped)
            continue
        rescreen(raw)
        st = _FileState(raw=raw)
        skipped = entry.get("skipped")
        st.skipped = [str(x) for x in skipped] if isinstance(skipped, list) else []
        left_out = entry.get("relevance_drops")
        st.relevance_drops = [
            (str(pair[0]), str(pair[1]))
            for pair in (left_out if isinstance(left_out, list) else [])
            if isinstance(pair, list) and len(pair) == 2
        ]
        escalations = entry.get("escalations")
        if isinstance(escalations, list):
            st.address_escalations = [
                e
                for e in (_escalation_from_json(x) for x in escalations)
                if e is not None
            ]
        names = entry.get("private_names")
        st.private_names = {str(x) for x in names} if isinstance(names, list) else set()
        sync_merges = entry.get("sync_merges")
        if isinstance(sync_merges, list):
            st.sync_merges = [
                a for a in (_action_from_json(x) for x in sync_merges) if a is not None
            ]
            if len(st.sync_merges) != len(sync_merges):
                st.retain_raw = True  # what was lost cannot be said: keep the note
        creates = entry.get("creates")
        if isinstance(creates, dict):
            for cid in sorted(creates):
                action = _action_from_json(creates[cid])
                if action is None:
                    st.retain_raw = True
                    continue
                # The document may be from a run that did not record the note's level.
                keep_note_access([action], _note_access(raw))
                st.create_ids.append((cid, action))
        merges = entry.get("merges")
        page_gone = False
        if isinstance(merges, dict):
            for cid in sorted(merges):
                spec = merges[cid]
                if not isinstance(spec, dict):
                    st.retain_raw = True
                    continue
                action = _action_from_json(spec.get("action"))
                page_path = spec.get("page_path")
                existing_body = spec.get("existing_body")
                if action is None or not isinstance(page_path, str):
                    st.retain_raw = True  # what it held cannot be said: keep the note
                    continue
                page = Path(page_path)
                page_text = _read_page_text(page)
                if page_text is None:
                    # The page was moved, renamed or removed since. The note is still
                    # there: keep all of it, and a later run reads it against the pages of
                    # then. What it says about other pages waits too, or they would get
                    # it twice. No copy goes into a question.
                    log.warning(
                        "collect: merge target %s is gone, keeping its note for a later "
                        "run (%s, batch %s)",
                        page_path,
                        ref,
                        handle.batch_id,
                    )
                    page_gone = True
                    break
                # ``meta`` is re-parsed from the page rather than restored from
                # the handle, so no YAML scalar has to survive a JSON round
                # trip. The BODY is the stored one, which the merge ops were
                # anchored against -- unless the page changed since
                # (athenaeum#4159). Then the current body is used, so the edit
                # survives: ops that no longer apply take the full-merge fallback.
                meta, current_body = parse_frontmatter(page_text)
                stored_body = existing_body if isinstance(existing_body, str) else ""
                if current_body.strip() != stored_body.strip():
                    stored_body = current_body
                if spec.get("needs_split") is True:
                    meta["needs_split"] = True
                st.merge_ids.append(
                    (
                        cid,
                        action,
                        page,
                        meta,
                        stored_body,
                    )
                )
        if page_gone:
            _log_discard("page-gone", ref, handle.batch_id)
            out._count("page-gone")
            dropped.append(ref)
            continue
        states.append(st)
    return states, dropped


def _retire_uncollected(
    cache_dir: Path,
    store: storage.StorageFacade,
    handle: batch_state.PendingBatch,
    *,
    reason: str,
    out: "BatchCollectResult",
    reservation: "_SpendReservation | None" = None,
) -> None:
    """Retire a handle whose results were never applied, and RECORD it (AC8).

    Retiring releases the lease with the handle in one atomic store write, so
    the refs are claimable again on the next pass — nothing is stranded. What
    is lost is the batch's spend, which is an accepted failure mode but not an
    invisible one: a ledger record makes it recoverable after the fact.
    """
    refs = sorted({r.ref for r in handle.refs.values()})
    log.warning(
        "collect: retiring batch %s (%s) UNCOLLECTED — reason=%s; its %d raw "
        "file(s) are re-claimed from scratch and its batch spend is wasted "
        "(issue athenaeum#1146)",
        handle.batch_id,
        handle.knob,
        reason,
        len(refs),
    )
    batch_state.record_reconciliation(
        store,
        batch_id=handle.batch_id,
        knob=handle.knob,
        reason=reason,
        refs=refs,
        submitted_at=handle.submitted_at,
        cache_dir=cache_dir,
    )
    # Issue athenaeum#1147 AC6: close the reservation. This batch's real cost is
    # unknowable — it ran, it was billed, and its results are gone — so it
    # settles at the ESTIMATE. Leaving it open would leak a permanent phantom
    # charge against every future ceiling check, which is precisely the
    # failure the reservation ledger exists to prevent.
    if reservation is not None:
        reservation.settle_at_estimate(
            batch_id=handle.batch_id, knob=handle.knob, reason=reason
        )
    batch_state.retire_handle(cache_dir, handle.batch_id)
    out.retired_handles.append(handle.batch_id)
    out._count(reason)


def _failure_text(reason: str, exc: BaseException) -> str:
    """A one-token failure reason for the handle and the run summary."""
    cause = exc.__cause__ or exc
    return f"{reason}({type(cause).__name__})"


#: athenaeum#4189: a batch that keeps failing is retired once it has also been
#: failing for this long.
BATCH_FAILURE_RETIRE_AFTER_DAYS = 3


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc.__cause__ or exc, "status_code", None)
    return status if isinstance(status, int) else None


def _is_about_the_batch(exc: BaseException) -> bool:
    """Whether a failed attempt says something about this batch (athenaeum#4189).

    A 4xx other than 401, 402, 403, 408 and 429, or results that cannot be read or
    parsed. A connection error, a timeout, a 5xx or anything unrecognised says
    the API could not be asked, so it never retires a batch.
    """
    root = exc.__cause__ or exc
    if isinstance(root, UnicodeEncodeError):
        return False  # a credential that cannot be sent as a header
    if is_unreadable_response(root):
        return True
    status = _status_of(exc)
    if status is not None:
        # 401, 402 and 403 are about the account, 408 and 429 about the moment.
        return 400 <= status < 500 and status not in (401, 402, 403, 408, 429)
    if is_api_error(root):
        return False
    return is_sdk_error(root) or isinstance(
        root, (ValueError, KeyError, TypeError, AttributeError)
    )


def _keep_handle(
    cache_dir: Path,
    handle: batch_state.PendingBatch,
    *,
    reason: str,
    config: dict[str, object] | None,
    out: "BatchCollectResult",
    extend: bool,
    error: BaseException | None = None,
    now: "datetime | None" = None,
    store: "storage.StorageFacade | None" = None,
    reservation: "_SpendReservation | None" = None,
) -> None:
    """Keep a handle (and, when *extend*, push its lease out) — AC1.

    Keeping without extending is a resubmit decision in disguise: the lease
    runs out, the claim loop hands the refs back, and the next run submits
    work that is still in flight and already paid for.

    The one exception (athenaeum#4189): a failure about this batch itself (see
    :func:`_is_about_the_batch`) that reaches the report threshold, at least
    :data:`BATCH_FAILURE_RETIRE_AFTER_DAYS` after the first such failure in a
    row, retires the handle through :func:`_retire_uncollected`. A batch that
    is still running, or an API that cannot be reached, is never retired here.
    """
    attempts = handle.batch_failures + 1
    about_batch = error is not None and _is_about_the_batch(error)
    if error is not None and _status_of(error) in (401, 403):
        log.error(
            "collect: the API refused the credentials for batch %s (HTTP %s); "
            "it is kept until they are fixed",
            handle.batch_id,
            _status_of(error),
        )
    if (
        error is not None
        and about_batch
        and store is not None
        and attempts >= resolve_batch_failure_report_after(config)
        and handle.failing_for_days(now) >= BATCH_FAILURE_RETIRE_AFTER_DAYS
    ):
        out.retired_failing.append(
            f"{handle.batch_id}:{attempts}:{_failure_text(reason, error)}"
        )
        _retire_uncollected(
            cache_dir,
            store,
            handle,
            reason="repeated-failure",
            out=out,
            reservation=reservation,
        )
        return
    if extend:
        # "in-flight" is the one reason where the poll answered; "deadline",
        # "held-by-orphan" and "backoff" did not poll (athenaeum#4189).
        batch_state.mark_in_flight(
            cache_dir,
            handle.batch_id,
            poll_failed=True if error else (False if reason == "in-flight" else None),
            failure=_failure_text(reason, error) if error else "",
            about_batch=about_batch,
            config=cast("dict[str, Any] | None", config),
            now=now,
        )
    out.kept_handles.append(handle.batch_id)
    out.in_flight_refs.extend(sorted({r.ref for r in handle.refs.values()}))
    out._count(reason)


def collect_pending_batches(
    index: EntityIndex,
    store: storage.StorageFacade,
    client: Anthropic,
    valid_types: list[str],
    valid_tags: list[str],
    valid_access: list[str],
    *,
    usage: TokenUsage,
    config: dict[str, object] | None,
    max_api_calls: int,
    provider: str = "api",
    sleep: Callable[[float], None] = time.sleep,
    write_client: "Anthropic | None" = None,
    deadline: float | None = None,
    cache_dir: Path | None = None,
    now: "datetime | None" = None,
    on_file_done: Callable[[RawFile, int, int, int], None] | None = None,
    batch_classify: bool = True,
    batch_write: bool = True,
    person_registry: "PersonRegistry | None" = None,
    location: str | None = None,
    knowledge_store: storage.StorageFacade | None = None,
    excluded_indexes: ExcludedIndexCache | None = None,
) -> BatchCollectResult:
    """Collect every outstanding athenaeum#1143 handle, oldest first.

    For each handle: retrieve the batch by id; if it has ENDED, read its
    results, apply them through :func:`process_batch_run` (via
    :class:`_ResumedWork` — the same finalize path, never a parallel one), and
    retire the handle, which releases its lease in the same atomic store write.

    Every other way a handle can fail to be collectable is enumerated and
    reconciled (issue athenaeum#1146). The distinction that governs the whole
    function, and that is routinely conflated with OPPOSITE correct responses:

    ==========================================  =================================
    Batch ``processing_status != "ended"``      Keep the handle, EXTEND the
                                                lease, do not resubmit — the
                                                work is in flight and paid for.
    Per-request ``result.type == "expired"``    That request never reached the
                                                model and is NOT billed —
                                                ordinary per-file failure path,
                                                raw stays, retried next run.
    ==========================================  =================================

    Treating the first as the second resubmits work that is already paid for
    and running. Treating the second as the first strands files forever.

    Collecting a ``classify`` handle and submitting the resulting tier-3 batch
    within the same run is supported and is the point: the resumed run reaches
    the normal tier-3 assembly, spend ceiling, and submit.

    *knowledge_store* (athenaeum#3919) is the store over the parent folder of the wiki,
    as for :func:`process_batch_run`; a collected ``classify`` handle reads the knowledge
    root through it. It is needed only when the wiki is not the default wiki of a store
    rooted at its parent, and the librarian run passes it.
    """
    wiki_res = storage.Resolved(store, location)
    wiki_dir = store.directory("wiki", location=location)
    # athenaeum#3919: the store over the wiki's parent, which the knowledge-root reads below
    # go through: the run's store when the wiki is the default one of a store rooted there,
    # else *knowledge_store*, the store the caller holds over that folder.
    root_store: storage.StorageFacade | None = None
    if (
        wiki_res.location in (None, storage.DEFAULT_ADAPTER_NAME)
        and _same_dir(wiki_res.store.directory(), wiki_dir.parent)
        and _same_dir(wiki_res.store.directory("wiki"), wiki_dir)
    ):
        root_store = wiki_res.store
    parent_store = _parent_store(root_store, knowledge_store, wiki_dir, "collect_pending_batches")
    effective_cache_dir = (
        cache_dir if cache_dir is not None else batch_state.resolve_cache_dir()
    )
    reservation = _SpendReservation(
        store=store, config=config, cache_dir=effective_cache_dir, run_type=usage.run_type
    )
    out = BatchCollectResult()
    # One excluded-record index for every handle applied here (athenaeum#4191).
    excluded_indexes = excluded_indexes or ExcludedIndexCache()
    relevance_policy: RelevancePolicy | None = None  # athenaeum#2644, loaded lazily
    handles = batch_state.load(effective_cache_dir)
    if not handles:
        return out
    # athenaeum#4188: files of a batch whose handle could not be restored; an
    # older handle that still lists them must not apply or resubmit them.
    held_elsewhere = orphaned_refs(store, cache_dir=effective_cache_dir)
    # The raw files a handle points at are re-read through the store (athenaeum#3486).
    reader = content_reader_for(wiki_dir.parent, config)

    # Oldest first, ``write`` before ``classify`` (athenaeum#4159): a write
    # result replaces a page body, so it lands before newer work reads the page.
    for batch_id, handle in sorted(
        handles.items(),
        key=lambda kv: (kv[1].knob != "write", kv[1].submitted_at, kv[0]),
    ):
        if out.deadline_tripped:
            _keep_handle(
                effective_cache_dir,
                handle,
                reason="deadline",
                config=config,
                out=out,
                extend=True,
            )
            continue
        if held_elsewhere:
            own = {c: r for c, r in handle.refs.items() if r.ref not in held_elsewhere}
            if handle.refs and not own:
                out.backed_off.append(batch_id)
                _keep_handle(
                    effective_cache_dir,
                    handle,
                    reason="held-by-orphan",
                    config=config,
                    out=out,
                    extend=True,
                )
                continue
            handle = replace(handle, refs=own)
        knob = handle.knob
        batch_api = (
            write_client if knob == "write" and write_client is not None else client
        )

        # AC3, first half: a batch past the API's retention window cannot be
        # collected however well-formed its handle is. Checked BEFORE the
        # retrieve — it is the one un-collectable case that can be decided
        # without a network call, and deciding it locally means an expired
        # handle still reconciles when the API is unreachable.
        age = batch_state.submitted_age_days(handle, now=now)
        if age is not None and age > BATCH_RETENTION_DAYS:
            _retire_uncollected(
                effective_cache_dir,
                wiki_res.store,
                handle,
                reason="retention-expired",
                out=out,
                reservation=reservation,
            )
            continue

        # athenaeum#4189: a handle that failed waits before it is asked again.
        # The lease is still extended, so its files are not resubmitted.
        if handle.backing_off(now):
            out.backed_off.append(batch_id)
            _keep_handle(
                effective_cache_dir,
                handle,
                reason="backoff",
                config=config,
                out=out,
                extend=True,
                now=now,
            )
            continue

        try:
            batch = with_retry(
                lambda: batch_api.messages.batches.retrieve(batch_id),
                description=f"batch poll (collect {batch_id})",
            )
        except Exception as exc:  # noqa: BLE001 — narrowed by is_not_found below
            # AC3, second half. ``with_retry`` has already exhausted its
            # retries; what is left is a decision about WHICH failure this is,
            # and it is made conservatively — see :func:`~athenaeum.provider.is_not_found`.
            if is_not_found(exc):
                _retire_uncollected(
                    effective_cache_dir,
                    wiki_res.store,
                    handle,
                    reason="unretrievable",
                    out=out,
                    reservation=reservation,
                )
            else:
                log.warning(
                    "collect: could not retrieve batch %s (%s: %s) — keeping "
                    "the handle; a transient failure must never retire a live "
                    "batch",
                    batch_id,
                    type(exc).__name__,
                    exc,
                )
                _keep_handle(
                    effective_cache_dir,
                    handle,
                    reason="retrieve-error",
                    config=config,
                    out=out,
                    extend=True,
                    error=exc,
                    now=now,
                    store=wiki_res.store,
                    reservation=reservation,
                )
            continue

        if getattr(batch, "processing_status", None) != "ended":
            # AC1. INFO, not an error: most batches finish inside an hour, and
            # a run that arrives early is the expected case, not a fault.
            log.info(
                "collect: batch %s (%s) is still in flight — keeping the "
                "handle and extending its lease, not resubmitting its %d ref(s)",
                batch_id,
                knob,
                len({r.ref for r in handle.refs.values()}),
            )
            _keep_handle(
                effective_cache_dir,
                handle,
                reason="in-flight",
                config=config,
                out=out,
                extend=True,
            )
            continue

        if knob == "classify":
            if relevance_policy is None:
                # Loaded once per collect pass, only when a classify handle
                # needs it; an invalid policy raises (fail closed), as at submit.
                relevance_policy = load_relevance_policy(wiki_res.store, location=wiki_res.location)
            states, dropped = _states_for_classify_handle(
                handle,
                index,
                config=config,
                out=out,
                reader=reader,
                relevance_policy=relevance_policy,
                store=parent_store,
            )
        elif knob == "write":

            def rescreen(raw: RawFile, policy: Any = relevance_policy) -> None:
                # athenaeum#4490: a card keeps a note as a compile screens it, so a
                # re-read raw is screened and gated again before anything may copy it.
                knowledge = wiki_dir.parent
                if not rests_on_a_guard(config, knowledge):
                    return
                screen_raw_for_read(raw, config=config, knowledge_root=knowledge)
                guard_for(raw, parent_store, config, root=knowledge)
                discarded = discarded_page_types(config)
                if (policy is not None and policy.rules) or discarded:
                    raw._content = gate_raw_content(
                        policy,
                        raw.content,
                        jsonl=raw.path.suffix.lower() == ".jsonl",
                        discarded=discarded,
                    ).kept_content

            states, dropped = _states_for_write_handle(
                handle,
                out=out,
                reader=reader,
                rescreen=rescreen,
                moved=lambda uid: (
                    index.page_for_update(uid) is None
                    and _in_private_store(
                        parent_store, cast("dict[str, Any] | None", config), uid
                    )
                ),
            )
        else:
            log.warning(
                "collect: handle %s has an unknown knob %r", batch_id, knob
            )
            _retire_uncollected(
                effective_cache_dir,
                wiki_res.store,
                handle,
                reason="unknown-knob",
                out=out,
                reservation=reservation,
            )
            continue

        out.failed_refs.extend(ref for ref in dropped if ref not in out.kept_refs)
        if not states:
            _retire_uncollected(
                effective_cache_dir,
                wiki_res.store,
                handle,
                reason="only-moved-pages" if set(dropped) & set(out.kept_refs) else "no-context",
                out=out,
                reservation=reservation,
            )
            continue

        model_by_cid = {cid: rec.model for cid, rec in handle.refs.items()}
        result_types: dict[str, int] = {}
        booked = (
            handle.phase == batch_state.COLLECTED_PHASE
            or batch_id in _recorded_batch_ids(wiki_res.store, effective_cache_dir)
        )
        counts: list[dict[str, Any]] = []
        try:
            results = collect_batch_results(
                batch_api,
                batch_id,
                model_by_cid,
                description=f"collect {knob}",
                knob=knob,
                out_result_types=result_types,
                out_counts=counts,
            )
        except BatchExecutionError as exc:
            log.warning(
                "collect: could not read results for batch %s (%s) — keeping "
                "the handle for a later run",
                batch_id,
                _shown_error(exc, config),
            )
            _keep_handle(
                effective_cache_dir,
                handle,
                reason="results-unreadable",
                config=config,
                out=out,
                extend=True,
                error=exc,
                now=now,
                store=wiki_res.store,
                reservation=reservation,
            )
            continue

        # Issue athenaeum#1147: the reservation this batch's SUBMITTING run
        # wrote (possibly on an earlier accounting day) settles here, with the
        # collect run's day and the estimate-vs-actual delta. A batch whose
        # every request expired settles at ZERO, which is correct: the API
        # documents an expired request as not billed. A batch already recorded
        # by an earlier run is not booked again (athenaeum#4188).
        if not booked:
            book_batch(
                counts,
                batch_id=batch_id,
                knob=knob,
                usage=usage,
                reservation=reservation,
                result_types=result_types,
            )
        batch_state.mark_collected(effective_cache_dir, batch_id)

        # AC2 + AC7: per-request terminals, counted by type. These map onto the
        # EXISTING per-file failure path below (a ``None`` result raises
        # ``_BatchItemError`` at finalize, the raw stays on disk, the ref lands
        # in ``failed_refs``) — deliberately NOT onto the keep-the-handle path.
        for rtype, count in sorted(result_types.items()):
            out._count(f"request-{rtype}", count)

        resumed = (
            _ResumedWork(states=states, t2_results=results, batch_id=batch_id)
            if knob == "classify"
            else _ResumedWork(states=states, t3_results=results, batch_id=batch_id)
        )
        applied = process_batch_run(
            [],
            index,
            store,
            client,
            valid_types,
            valid_tags,
            valid_access,
            usage=usage,
            config=config,
            max_api_calls=max_api_calls,
            provider=provider,
            sleep=sleep,
            write_client=write_client,
            deadline=deadline,
            cache_dir=effective_cache_dir,
            resume=resumed,
            on_file_done=on_file_done,
            location=location,
            # Issue athenaeum#1175: a collected classify handle that pipelines
            # into tier-3 must honour THIS run's per-knob selection, not the
            # selection the submitting run happened to have.
            batch_classify=batch_classify,
            batch_write=batch_write,
            # Issue athenaeum#2653: a collected classify result is parsed
            # against the same person-hint candidates the submit run offered.
            person_registry=person_registry,
            relevance_policy=relevance_policy,
            excluded_indexes=excluded_indexes,
        )

        out.created += applied.created
        out.updated += applied.updated
        out.escalated += applied.escalated
        out.skipped += applied.skipped
        out.degraded += applied.degraded
        out.truncated += applied.truncated
        out.oversize_log_demoted += applied.oversize_log_demoted  # issue athenaeum#1248
        out.type_rejected += applied.type_rejected  # issue athenaeum#1196
        out.failed_refs.extend(applied.failed_refs)
        out.unplaced.extend(applied.unplaced)
        out.files.update({st.raw.ref: st.raw for st in states})
        out.refused.extend(applied.refused)
        out.request_errors.update(applied.request_errors)
        out.privacy_held.update(applied.privacy_held)
        out.in_flight_refs.extend(applied.in_flight_refs)
        out.kept_notes.update(applied.kept_notes)
        out.retained_refs.extend(applied.retained_refs)
        out.page_changed.update(applied.page_changed)
        unresolved = (
            set(applied.failed_refs)
            | set(applied.kept_notes)
            | set(applied.deferred_refs)
            | set(applied.in_flight_refs)
            | set(applied.privacy_held)
        )
        collected = sorted({st.raw.ref for st in states} - unresolved)
        out.collected_refs.extend(collected)
        out._count("collected", len(collected))
        # The handle's results have been consumed, whatever became of the
        # files downstream — a file whose collect pipelined into a NEW batch is
        # now held by that batch's OWN handle, and one that failed keeps its
        # raw on disk for a fresh claim. Retiring drops the handle and its
        # lease in one atomic store write.
        if applied.deadline_tripped:
            out.deadline_tripped = True
            batch_state.drop_refs(effective_cache_dir, batch_id, set(dropped))
        if applied.deadline_tripped and batch_id in batch_state.load(effective_cache_dir):
            batch_state.extend_lease(
                effective_cache_dir,
                batch_id,
                config=cast("dict[str, Any] | None", config),
            )
            out.kept_handles.append(batch_id)
        else:
            batch_state.retire_handle(effective_cache_dir, batch_id)
            out.retired_handles.append(batch_id)
        log.info(
            "collect: applied batch %s (%s) — created=%d updated=%d "
            "escalated=%d failed=%d",
            batch_id,
            knob,
            applied.created,
            applied.updated,
            applied.escalated,
            len(applied.failed_refs),
        )

    return out
