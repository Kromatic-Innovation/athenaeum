# SPDX-License-Identifier: Apache-2.0
"""Knowledge librarian — the nightly run loop, L4 domain/pipeline.

Contract: owns the top-level ``athenaeum run`` orchestration — discovering
raw intake, driving it through the four programmatic/LLM tiers below, and
calling out to the other seven SCC siblings for the passes that happen
around that loop (clustering/merge, wiki-page dedup, retire, reresolve,
batch mode, status/page-size checks, pending-merge revalidation). It is the
run loop's HUB, not a general dumping ground: helper logic that belongs to
one of those passes belongs in ITS module, not here.

  Tier 1: Programmatic entity matching (no LLM)
  Tier 2: Classification via fast LLM
  Tier 3: Content writing via capable LLM
  Tier 4: Human escalation to _pending_questions.md

Usage:
  athenaeum run [--raw-root PATH] [--wiki-root PATH] [--dry-run]

Environment:
  ANTHROPIC_API_KEY          Required for Tier 2/3 LLM calls.
  ATHENAEUM_CLASSIFY_MODEL   Override the Tier 2 model (default: config.DEFAULT_CLASSIFY_MODEL)
  ATHENAEUM_WRITE_MODEL      Override the Tier 3 model (default: tiers.DEFAULT_WRITE_MODEL)
  ATHENAEUM_MAX_FILES        Override the per-run intake batch size (default: 50)
  ATHENAEUM_BATCH_MODE       Opt into Batch API mode for tier-2/3 calls (default: off)

Layering and the SCC (read this before touching any of librarian / merge /
tiers / pending_merges / batch / status / retire / wiki_dedupe): these
modules are L4 domain/pipeline. Historically they formed ONE ~12,000-line
mutually-recursive cycle held together by function-local (deferred) imports
BACK into ``librarian`` for three shared raw-intake primitives. Issue athenaeum#545
HOISTED those three primitives — ``discover_raw_files``,
``discover_auto_memory_files``, ``tier0_passthrough`` — DOWN to the
:mod:`athenaeum.intake` leaf module (``vecmath`` from athenaeum#542 is the precedent),
so the modules that need them import from ``intake`` at TOP level and the
librarian-centered back-edges are gone. ``batch``, ``status``, ``retire``, and
``wiki_dedupe`` are now fully free of the librarian cycle.

``librarian.py`` is still the run-loop hub: it imports :mod:`athenaeum.merge`
at TOP level (the C1-C4 cluster/merge pass, a normal downward dependency) and
re-exports the three hoisted primitives from ``intake`` for backward
compatibility. It still owns these deferred (function-local) imports, which
are NOT librarian<->sibling cycle back-edges and stay deferred:

- ``_run_retire_pass``: local ``from athenaeum.retire import
  run_retire_pass``. ``retire.py`` never imports librarian back; deferred so
  a retire failure stays best-effort/isolated.
- ``_run_reresolve_pass``: local ``from athenaeum.tiers import
  reresolve_open_questions``. ``tiers.py`` no longer imports librarian back
  (its ``discover_auto_memory_files`` now comes from ``intake`` at top level);
  deferred to keep the reresolve pass isolated.
- run loop: local ``from athenaeum.wiki_dedupe import
  propose_wiki_page_merges`` and ``from athenaeum.batch import
  process_batch_run`` — neither module imports librarian back; deferred for
  best-effort/optional-branch isolation, not cycle-breaking.
- run loop: local ``from athenaeum.status import build_page_recompile_backlog,
  scan_page_backlog`` (issue athenaeum#2536; ``scan_page_sizes`` until then).
  ``status.py`` no longer imports librarian (it gets ``discover_raw_files``
  from ``intake`` now); this is a one-way edge kept deferred for best-effort
  page-size guardrail isolation.
- run loop: local ``from athenaeum.pending_merges import
  revalidate_pending_merges`` — ``pending_merges`` does not import librarian;
  deferred for best-effort framing.
- run loop: local ``from athenaeum.drain_advisor import build_advisory``
  (backlog-drain advisor). ``drain_advisor`` is a low leaf that does NOT import
  librarian back, so this is a one-way edge. Issue athenaeum#640 moved ``build_advisory``
  there from the ``drain`` orchestrator precisely so this run-loop call no longer
  reaches up into ``drain`` (``drain`` still imports ``librarian.run`` back,
  function-locally — now a one-directional ``drain`` -> ``librarian`` edge).

The three residual SCCs that athenaeum#545 left in place were all dissolved in issue athenaeum#640
(``{librarian, drain, status}``, ``{merge, pending_merges, calibration,
reasoning_tiers}`` and ``{tiers, contradictions, resolutions, answers}``); the
full-graph SCC is now empty and ``tests/test_import_graph_acyclic.py`` pins the
baseline at ``[]``. Do not reintroduce a cycle.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import json
import logging
import os
import re
import signal
import sys
import time
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, ParamSpec, TypeVar, cast

from athenaeum import (
    batch_state,
    contact_index_cache,
    entity_index_cache,
    entity_resolution,
    identity_resolution,
    pii,
    pii_attribution,
    push_state,
    raw_screening,
    run_overrides,
    spend,
    sync_integrate,
    zero_yield,
)
from athenaeum import drops as drops_mod
from athenaeum import storage as _storage
from athenaeum import stuck_ledger as stuck_ledger_mod
from athenaeum._retry import TransientAPIError
from athenaeum.adapter_provenance import (
    SOURCE_OBJECT_ID_KEYS,
    record_adapter_provenance_for_pages,
)
from athenaeum.audit_on_touch import AuditOnTouchCounters
from athenaeum.authority import AuthorityManifest, load_authority_manifest
from athenaeum.bounce_contract import (
    check_tier0_bounce_conformance,
    check_tier0_bounce_verdict_conformance,
)
from athenaeum.bounce_join import WIKI_BOUNCED_FIELD
from athenaeum.clock import now_iso
from athenaeum.clusters import (
    EMBEDDER_CHROMADB_DEFAULT,
    EMBEDDER_FALLBACK_HASHING,
    cluster_auto_memory_files,
    prune_cluster_rotations,
    resolve_cluster_output_path,
    resolve_cluster_threshold,
    resolve_rotation_retention,
    write_cluster_report,
)
from athenaeum.compile_routing import (
    PERSON_ENTITY_TYPE,
    CorrespondentRef,
    classify_route,
    correspondent_from_raw,
    resolve_correspondent_page,
    resolved_correspondent_uid,
)
from athenaeum.compiled_exempt import load_exempt
from athenaeum.config import (
    DEFAULT_KNOWLEDGE_ROOT as _DEFAULT_KNOWLEDGE_ROOT_TEMPLATE,
)
from athenaeum.config import (
    DEFAULT_LIBRARIAN_MAX_FILES,
    effective_raw_file_llm_call_limit,
    effective_raw_file_runtime_limit,
    preflight_model_rates,
    resolve_attribution_escalate,
    resolve_attribution_max_escalations_per_run,
    resolve_audit_on_touch_freshness_hours,
    resolve_authority_manifest_path,
    resolve_auto_apply_proposals_enabled,
    resolve_batch_failure_report_after,
    resolve_batch_mode,
    resolve_corrections_max_escalations_per_run,
    resolve_corrections_runtime_share,
    resolve_delta_max_affected_clusters,
    resolve_delta_max_affected_members,
    resolve_dimension_proposals_dry_run,
    resolve_dimension_proposals_enabled,
    resolve_drop_action,
    resolve_drop_log,
    resolve_ephemeral_scopes,
    resolve_extra_intake_roots,
    resolve_full_compile_every_days,
    resolve_heartbeat_interval,
    resolve_hold_unscreened_raw,
    resolve_intake_runtime_floor,
    resolve_maintenance_scan_interval_hours,
    resolve_max_api_calls,
    resolve_max_files,
    resolve_model_rates,
    resolve_operational_markers,
    resolve_owner_bridge_memory_types,
    resolve_page_recompile_mode,
    resolve_person_registry_root,
    resolve_pre_entity_runtime_share,
    resolve_pull_before_run,
    resolve_push_after_run,
    resolve_push_branch,
    resolve_push_remote,
    resolve_quarantine_max_attempts,
    resolve_quarantine_retry_delays_days,
    resolve_retire,
    resolve_rule_proposals_enabled,
    resolve_rule_proposals_max_usd,
    resolve_search_backend,
    resolve_shape_rules_runtime_share,
    resolve_signal_mining_dry_run,
    resolve_signal_mining_enabled,
    resolve_storage_config_with_adapter,
)
from athenaeum.config import resolve_cache_dir as _resolve_cache_dir_config
from athenaeum.config import resolve_non_intake_sources as _resolve_non_intake_sources
from athenaeum.contact_patterns import (
    HardBounceFact,
)
from athenaeum.corrections import (
    discard_pending_value,
    find_open_pending_ref,
    new_pending_ref,
    open_correction_ids,
    pending_vault_targets,
    render_correction_id_marker,
    run_correction_phase,
    store_pending_value,
)
from athenaeum.delta import (
    _relpath_for,
    compute_affected_clusters,
    splice_cluster_report,
)
from athenaeum.entity_resolution import normalize_name
from athenaeum.erasure import key_source_from_config
from athenaeum.field_constraints import guard_entity_field_constraints
from athenaeum.intake import (
    _AUTO_MEMORY_SKIP_NAMES,
    Tier0Outcome,
    check_raw_retention,
    discover_auto_memory_files,
    discover_raw_files,
    round_robin_by_source,
    tier0_passthrough,
)
from athenaeum.intake_audit import (
    discover_unclaimed_shape_rule_candidates,
    run_intake_audit,
)
from athenaeum.intake_destination import destination_for_new_entity, vault_page_exists
from athenaeum.intake_waiting import (
    NOT_AUTO_MEMORY,
    OWNER_AUTO_MEMORY,
    OWNER_ENTITY,
    OWNER_STORE_INTAKE,
    POLICY_EXCLUDED,
    classify_waiting,
    held_raw_refs,
    never_claimable_auto_memory,
)
from athenaeum.logconf import run_id_var
from athenaeum.merge import (
    RunDeadlineExceeded,
    derive_topic_slug,
    merge_clusters_to_wiki,
    read_cluster_rows,
)
from athenaeum.models import (
    ACCESS_LEVELS,
    RETIRED_STATUS,
    AutoMemoryFile,
    ContentReader,
    EntityAction,
    EntityIndex,
    EscalationItem,
    PageIndexRecord,
    ProcessingResult,
    RawFile,
    RawFileOverBudgetError,
    RawFileTooLargeError,
    TokenUsage,
    WikiEntity,
    blank_identity_pages,
    configure_model_rates,
    parse_access,
    parse_frontmatter,
    parse_frontmatter_selective,
    render_frontmatter,
    reset_blank_identity_pages,
)
from athenaeum.name_embeddings import KIND as NAME_VECTOR_KIND
from athenaeum.name_embeddings import (
    NameCheckStopped,
    NameModelUnavailable,
    NameVectorCache,
    embedder_installed,
)
from athenaeum.name_structure import collect_create_name_variant_candidates
from athenaeum.never_ingest import (
    NEVER_INGEST_TIER_ENTITY,
    check_and_refuse,
    filter_never_ingest,
)
from athenaeum.owner_memory_bridge import (
    bridge_owner_memories,
    is_owner_only_raw,
    restrict_to_owner,
)
from athenaeum.person_hints import (
    build_hint_action,
    build_person_hints,
    cap_hint_claims,
    owner_uid_from_config,
)
from athenaeum.person_registry import PERSON_TYPE, PersonRegistry
from athenaeum.pii import (
    OBSERVED_CONTACT_OTHER_ENTITY,
    OBSERVED_CONTACT_RECORD_WITHOUT_UID,
    PII_ENTITY_CLASS,
    PLACEMENT_FILED,
    PLACEMENT_MERGE_PROPOSED,
    DoNotEmailFact,
    ExcludedRecordIndex,
    detect_do_not_email_fact,
    mark_bounced,
    mask_contact_address,
    record_observed_contact_value,
)
from athenaeum.progress import DeadlineWatch, PhaseHeartbeat
from athenaeum.provider import (
    ClaudeCliNotLoggedInError,
    LLMBackend,
    LLMClientCache,
    ProviderConfigError,
    build_llm_client,
    capabilities_for_knob,
    is_model_access_error,
    names_model_access_error,
    preflight_provider,
    resolve_provider,
)
from athenaeum.provider_gate import store_allowed_providers
from athenaeum.quarantine import quarantine_file as _quarantine_file
from athenaeum.quarantine import record_attempt as _record_quarantine_attempt
from athenaeum.registry import assert_handles_placed, collect_handles
from athenaeum.relatedness import run_index as relatedness_run_index
from athenaeum.relatedness import stamp_related_edges
from athenaeum.relevance_classify import (
    gate_auto_memory_classes,
    gate_classified_entities,
    gate_update_actions,
)
from athenaeum.relevance_policy import (
    RelevancePolicy,
    filter_relevance_never,
    gate_raw_content,
    load_relevance_policy,
    policy_hash_token,
)
from athenaeum.rule_proposals import (
    _get_rule_proposals_model,
    run_rule_proposal_detection,
)
from athenaeum.rules import run_shape_rule_phase
from athenaeum.run_summary_log import (  # issue athenaeum#1102: canonical home now
    CORRECTIONS_BACKLOG_ALERT_PREFIX,
    CORRECTIONS_BACKLOG_GROWTH_THRESHOLD,
    CORRECTIONS_CARRIED_FIELD,
    CORRECTIONS_PHASE,
    CORRECTIONS_PROCESSED_FIELD,
    ENTITY_PACE_PHASE,
    REASON_SKIPPED_DEADLINE,
    REASON_SKIPPED_INTERVAL,
    REASON_SKIPPED_UNCHANGED,
    REGRESSION_ALERT_PREFIX,
    RUN_SUMMARY_PREFIX,
    SCAN_INPUTS_FIELD,
    SCAN_SPENT_FIELD,
    SCAN_STORE_FIELD,
    STALL_ALERT_PREFIX,
    STALL_FIELD,
    STALL_STREAK_THRESHOLD,
    STARVATION_ALERT_PREFIX,
    STARVATION_FIELD,
    STARVATION_STREAK_THRESHOLD,
    build_economics_and_alerts,
    build_page_recompile_entry,
    entity_pace,
    last_phase_pass,
    last_phase_seconds,
    read_combined_starvation_priority,
    read_corrections_backlog_growth_streak,
    read_run_summary_history,
    read_stall_streaks,
    read_starvation_streaks,
    render_unsupported_format_fields,
    write_run_summary_record,
)
from athenaeum.schema_amendment_proposals import record_field_group_misfits
from athenaeum.schemas import KNOWN_TYPES, validate_wiki_meta
from athenaeum.self_resolving import flag_self_resolving_claims
from athenaeum.sensitivity_routing import (
    SensitivityRoutingError,
    refuse_unrouted_value_classes,
)
from athenaeum.storage import (
    STORE_RAW_DIRNAME,
    BackendError,
    DiscardedPlacement,
    FilesystemStore,  # noqa: F401 — FilesystemStore kept importable: existing tests patch librarian.FilesystemStore (athenaeum#2614)
    ReadOnlySurfaceError,
    StorageConfigError,
    StorageTargetError,
    content_reader_for,
    discard_counts,
    discarded_page_types,
    load_config,
    load_entity_index,
    load_schema_list,
    note_discard,
    note_vault_page,
    open_history_store,
    refuse_read_only_write,
    require_writable_path,
    reset_discard_counts,
    reset_vault_page_counts,
    resolve_indexed_surfaces,
    resolve_locator_surfaces,
    vault_page_counts,
)
from athenaeum.storage import local as _storage_local
from athenaeum.store_access_evidence import record_fetch, record_push
from athenaeum.store_links import admit_page_write
from athenaeum.structured_upsert import (
    STATUS_APPLIED as STRUCTURED_UPSERT_APPLIED,
)
from athenaeum.structured_upsert import (
    STATUS_REFUSED as STRUCTURED_UPSERT_REFUSED,
)
from athenaeum.structured_upsert import (
    tier0_structured_upsert,
)
from athenaeum.t1_census import get_t1_census, reset_t1_census
from athenaeum.tiers import (
    TIER2_ADDRESS_RESOLVED_MARKER,
    TIER2_ADDRESS_UNRESOLVED_MARKER,
    Tier2ParseStats,
    UnreadableClassificationError,
    attach_contradiction_writeback_copy,
    capped_claim_escalations,
    first_names,
    gate_create_name_classifications,
    hint_claim_cap,
    hold_past_cap,
    join_claims,
    late_person_claims,
    left_out_escalations,
    note_excerpt,
    parked,
    partition_code_artifact_classifications,
    past_cap_updates,
    person_aliases,
    refuse_merge_that_drops_page,
    resolve_address_named_classifications,
    schema_fragment_state,
    tier1_programmatic_match,
    tier2_classify,
    tier3_derive_actions,
    tier4_escalate,
    type_guidance_state,
    unwritten_claim_escalation,
)
from athenaeum.wiki_write_guard import guard_entity_write_type, resolve_admitted_wiki_types

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# One-path storage helpers (athenaeum#3272 to athenaeum#3274). Code that holds
# only a path reaches it through the storage package: metadata through
# ``local.probe``, bytes through ``storage.read_file`` / ``write_file`` /
# ``remove_file``. Every refusal a storage door can raise is an ``OSError`` here,
# so the ``except OSError`` guards that wrapped the old direct calls still hold.
# ---------------------------------------------------------------------------

_STORAGE_REFUSALS = (
    _storage.BackendKeyError,
    _storage.ConflictError,
    _storage_local.LocalRefusal,
)

#: The default of a converted public parameter, so a call that passes nothing is told
#: apart from one that passes ``None`` (athenaeum#3917).
_MISSING: Any = object()


def _root_arg(
    store: Any, kind: str, *, default: Any = _MISSING, location: str | None = None
) -> Any:
    """The directory of *store* that a converted root parameter stands for (athenaeum#3917).

    *store* is the converted parameter: an open store. The directory comes back from the
    store's :meth:`~athenaeum.storage.StorageFacade.directory`, so the function's
    path-based body runs on the directory the old *kind* parameter (``knowledge_root``,
    ``wiki_root`` or ``raw_root``) named. With no argument given, *default* (the old
    parameter's default) is returned when there is one; otherwise ``TypeError`` is raised.
    A folder raises ``TypeError`` too (athenaeum#3919): pass the store, and a surface as
    *location*.

    *location* names the store's location for a ``wiki_root`` or ``raw_root`` (a
    surface; ``None`` is the default location).
    """
    if store is _MISSING:
        store = None
    if store is None:
        if default is not _MISSING:
            return default
        raise TypeError("a store is required (athenaeum#3940)")
    if not isinstance(store, _storage.StorageFacade):
        raise TypeError(
            f"{kind} takes the open store, not {type(store).__name__} {store!r}: open the "
            "knowledge root with storage.facade_for and name a surface with location= "
            "(athenaeum#3919)"
        )
    if kind == "knowledge_root":
        # No location here, unlike the wiki/raw branches below: a knowledge root is the
        # store's root, and ``directory()`` with no namespace refuses one.
        return store.directory()
    located = _storage.DEFAULT_ADAPTER_NAME if location is None else location
    if kind == "wiki_root":
        return store.directory("wiki", location=located)
    if kind == "raw_root":
        return store.directory("raw", location=located)
    raise ValueError(f"kind must be knowledge_root, wiki_root or raw_root, not {kind!r}")


#: The locations a store alone stands for: a surface's root needs its directory passed.
_DEFAULT_LOCATIONS = (None, _storage.DEFAULT_ADAPTER_NAME)


def _default_wiki_store(ctx: Any) -> "_storage.StorageFacade | None":
    """The run's store when the run's wiki is that store's default wiki, else ``None``.

    athenaeum#3919: a surface, or a wiki in another store than the knowledge root's, is
    ``None``; the callee then opens a store for that wiki.
    """
    wiki = getattr(ctx, "wiki_res", None)
    knowledge = getattr(ctx, "knowledge_res", None)
    if (
        wiki is None
        or knowledge is None
        or wiki.location not in _DEFAULT_LOCATIONS
        or wiki.store is not knowledge.store
    ):
        return None
    return cast("_storage.StorageFacade", wiki.store)


def _wiki_res(ctx: Any) -> _storage.Resolved:
    """The run's wiki as the store that holds it and the location in it (athenaeum#3919).

    A callee that takes a store and a location reaches the run's wiki whatever it is: the
    default wiki of the store or a surface of it. :func:`run` always sets it; a context
    without it raises :class:`TypeError` rather than turning the wiki folder into a store.
    """
    return _run_res(ctx, "wiki_res")


def _run_res(ctx: Any, name: str) -> _storage.Resolved:
    """*ctx*'s ``knowledge_res``, ``wiki_res`` or ``raw_res``; ``TypeError`` when unset."""
    res = getattr(ctx, name, None)
    if res is None:
        raise TypeError(
            f"the run context has no {name}: build it with the run's store and locations "
            "(athenaeum#3919)"
        )
    return res


@contextlib.contextmanager
def _batch_knowledge_scope(
    ctx: Any, scope: _storage.StorageFacade, wiki: _storage.Resolved
) -> Iterator[_storage.StorageFacade]:
    """The store over the parent folder of the run's wiki *wiki*, for the batch transport.

    The batch block holds *scope* open on the run's knowledge root. When the wiki folder
    sits directly in that root (``<root>/wiki``, or a surface at ``<root>/<name>``) that is
    the store; otherwise one is opened on the wiki's parent for the block, as
    :func:`_compile_store` opens one on it for each file of the synchronous transport.
    The batch transport reads the knowledge root beside the wiki through it instead of
    turning the wiki's parent back into a store (athenaeum#3919).
    """
    from athenaeum.store_decisions import open_store_scope

    wiki_parent = Path(_root_arg(wiki.store, "wiki_root", location=wiki.location)).parent
    probe = _storage.local.probe
    if probe(wiki_parent).resolved == probe(ctx.knowledge_root).resolved:
        yield scope
        return
    with open_store_scope(wiki_parent, ctx.config) as opened:
        yield opened


def _raw_res(ctx: Any) -> _storage.Resolved:
    """The run's raw directory as a store and location; see :func:`_wiki_res`."""
    return _run_res(ctx, "raw_res")


def _raw_folder(ctx: Any) -> str | None:
    """The folder of the run's raw intake the run is limited to, ``None`` for all of it.

    athenaeum#3919: the walks for entity intake, shape rules, the intake audit,
    corrections and the retention check take it beside :func:`_raw_res`, so refs and
    ledger keys stay the ones a run over all of the intake gives.
    """
    return getattr(ctx, "raw_folder", None)


def _wiki_res_or_none(ctx: Any) -> "_storage.Resolved | None":
    """:func:`_wiki_res`, or ``None`` when the run's wiki names no usable store.

    The ledger LOADS fail open on this (an unreadable ledger reads as empty); the writes
    call :func:`_wiki_res` itself and so still raise (athenaeum#3919).
    """
    try:
        return _wiki_res(ctx)
    except (AttributeError, TypeError, ValueError) as exc:
        log.warning("stuck ledgers unreadable: the wiki names no usable store (%s)", exc)
        return None


def _reap_for_run(
    ledger: dict[str, dict[str, Any]], ctx: Any
) -> tuple[dict[str, dict[str, Any]], int]:
    """:func:`stuck_ledger_mod.reap_orphaned_entries` over the run's raw; keeps every entry
    when the raw names no usable store (fail closed, as the reap does on any ambiguity)."""
    try:
        raw = _raw_res(ctx)
    except (AttributeError, TypeError, ValueError) as exc:
        log.warning("stuck ledger reap skipped: the raw names no usable store (%s)", exc)
        return dict(ledger), 0
    return stuck_ledger_mod.reap_orphaned_entries(ledger, *raw)


def _knowledge_store(ctx: Any) -> Any:
    """The run's knowledge root as a store (athenaeum#3919).

    For a callee that is handed the wiki's and the raw side's store and location apart
    from it, so the wiki need not be ``<knowledge root>/wiki``.
    """
    return _run_res(ctx, "knowledge_res").store


def _wiki_store(ctx: Any) -> Any:
    """The store whose ``wiki/`` is the run's wiki, for a callee that takes only a store.

    athenaeum#3919. Raises :class:`ValueError` when the wiki is not ``<knowledge
    root>/wiki``: a store has no other wiki to hand on, and the caller's own guard
    (every user is best-effort) turns that into a skipped step.
    """
    if Path(ctx.wiki_root) != Path(ctx.knowledge_root) / "wiki":
        raise ValueError("the wiki is not <knowledge root>/wiki; no store names it")
    return _knowledge_store(ctx)


def _require(function: str, **given: Any) -> None:
    """Raise ``TypeError`` as Python does for a required argument left at ``_MISSING``.

    A parameter after a converted one gets the ``_MISSING`` default so the old call
    forms (the root passed by its old keyword) keep working (athenaeum#3917).
    """
    missing = [name for name, value in given.items() if value is _MISSING]
    if missing:
        names = ", ".join(repr(name) for name in missing)
        raise TypeError(f"{function}() missing required argument(s): {names}")


def _path_exists(path: Path) -> bool:
    """Whether *path* exists (symlinks followed)."""
    return _storage_local.probe(path).exists


def _path_is_file(path: Path) -> bool:
    """Whether *path* is a regular file (symlinks followed)."""
    return _storage_local.probe(path).is_file


def _path_is_dir(path: Path) -> bool:
    """Whether *path* is a directory (symlinks followed)."""
    return _storage_local.probe(path).is_dir


def _file_stamp(path: Path) -> Any:
    """The ``size`` / ``mtime_ns`` stamp of the regular file at *path*; ``OSError`` if none."""
    try:
        found = _storage.dir_view(path.parent).files.stamp(path.name)
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if found is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return found


def _read_bytes(path: Path) -> bytes:
    """The bytes of the file at *path*; ``OSError`` when it is absent or refused."""
    try:
        data = _storage.read_file(path)
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return data


def _read_text(path: Path) -> str:
    """The text of the file at *path* (UTF-8, universal newlines, as ``read_text``)."""
    text = _read_bytes(path).decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def _write_text(path: Path, text: str) -> None:
    """Atomically replace the file at *path* with *text* (parents created)."""
    try:
        _storage.write_file(path, text.encode("utf-8"))
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc


def _write_page_text(path: Path, text: str) -> None:
    """Atomically replace the page at *path* with *text*, byte for byte."""
    name = path.name
    if not name.endswith(".md") or name.startswith(("_", ".")):
        _write_text(path, text)
        return
    try:
        _storage.dir_view(path.parent).pages.put(name, text.encode("utf-8"))
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc


def _remove_path(path: Path) -> None:
    """Remove the file at *path*; a missing file is an error as for ``unlink``."""
    try:
        removed = _storage.remove_file(path)
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if not removed:
        raise FileNotFoundError(2, "No such file or directory", str(path))


# One undo copy per object: the explicit copy below (filed in the caller's cache
# directory) is the operation's copy, so the storage layer does not file a second one
# (athenaeum#3790).
@_storage.undo_operation()
def _remove_raw_with_undo(
    store: _storage.StorageFacade, path: Path, cache_dir: Path | None
) -> None:
    """Copy the raw file at *path* into the shared undo area, then remove it (athenaeum#3618).

    The copy is the same on every storage medium and is read through the facade, which
    reads a raw file the hold (athenaeum#3178) still keeps out of history: the held file is
    copied to the undo area (never to the store, never committed) and removed. If the copy
    cannot be written the file is not removed and the error propagates like any other
    failed removal, so no ledger row claims a removal that did not happen.
    """
    try:
        _storage.put_undo_for_path(store, path, cache_dir=cache_dir, refuse_outside=True)
    except Exception as exc:  # fail closed: no undo copy, no removal
        raise OSError(
            f"no undo copy of {path} ({type(exc).__name__}: {exc}); not removed"
        ) from exc
    _remove_path(path)


# Defaults — can be overridden via CLI args or the run() API.
# The pre-expanded runtime default, derived from the single tilde-template
# source of truth in ``config`` (issue athenaeum#537). ``.expanduser()`` yields the same
# value as the former ``Path.home() / "knowledge"`` literal, but the
# ``~/knowledge`` string now lives in exactly one module. These constants are
# used directly as real filesystem paths (function defaults below), so they must
# be expanded here rather than left in tilde form.
DEFAULT_KNOWLEDGE_ROOT = _DEFAULT_KNOWLEDGE_ROOT_TEMPLATE.expanduser()

# Run-level API call budget.
# Raised 200 -> 800 (issue athenaeum#220): the 2026-06-11 nightly observed 404 calls
# hit the 200 cap with intake remaining — now that the athenaeum#187 confirmation
# pass runs at full coverage, a busy night legitimately needs more than 200
# calls, and the budget-tripped run stopped early while reporting success.
# The cap is a ceiling, not a target: quiet runs never approach it and pay
# nothing extra. Operators can override via `librarian.max_api_calls`
# (yaml), `ATHENAEUM_MAX_API_CALLS` (env), or `--max-api-calls` (CLI flag,
# wins over both).
# The budget is run-level: one TokenUsage is created at run start and
# threaded through the cluster/merge/reresolve phases, so their API spend
# counts against the cap. The entity-tier loop is the enforcement point —
# it is the last phase, so it defers remaining intake when the budget is
# spent. The merge-phase resolver additionally has its own per-run cap
# (`contradiction.resolve_max_per_run`). The default is
# `athenaeum.config.DEFAULT_LIBRARIAN_MAX_API_CALLS`, read through
# `athenaeum.config.resolve_max_api_calls`.

# Per-run intake batch size (issue athenaeum#232). Precedence: `--max-files` (CLI
# flag, wins) > `ATHENAEUM_MAX_FILES` (env) > `librarian.max_files` (yaml)
# > this default. Resolved by `librarian_max_files()` below.
DEFAULT_MAX_FILES = DEFAULT_LIBRARIAN_MAX_FILES

# Run-level wall-clock deadline in seconds (issue athenaeum#396). Budget caps
# (`--max-files` / `--max-api-calls`) bound how MUCH a run does, but nothing
# bounded how LONG it ran: a post-checkpoint phase that stopped making
# progress (the athenaeum#396 incident: a hung `claude -p` merge subprocess) ran ~15h
# holding the run-lock until externally killed. The nightly run's ~1h cap
# came from an external `timeout` wrapper, not athenaeum itself, so any
# un-wrapped run (a manual backlog drain) was unbounded. This default gives
# every run an INTERNAL deadline of roughly the nightly external cap so a
# manual/un-wrapped run is bounded by default. Precedence: `--max-runtime`
# (CLI flag, wins) > `ATHENAEUM_MAX_RUNTIME` (env) > `librarian.max_runtime`
# (yaml) > this default. Resolved by `librarian_max_runtime()` below. A
# resolved value <= 0 disables the deadline (explicit opt-out escape hatch).
DEFAULT_MAX_RUNTIME = 3600  # 1 hour

# Issue athenaeum#897: distinct exit codes for a graceful internal stop vs a hard
# external kill, so the SessionEnd wrapper (and any other rc-reading caller)
# can tell "clean, resumable, partial-progress run" apart from "the process
# was killed" without parsing log text. Full contract/table: docs/reference/exit-codes.md.
#
# EX_TEMPFAIL (BSD sysexits.h, /usr/include/sysexits.h on most systems) —
# "temporary failure; user is invited to retry". `run()` returns this when
# ITS OWN wall-clock deadline (`stop_on_deadline` / `ctx.deadline_tripped`)
# trips: partial progress is already committed, the deferred intake is left
# on disk, and the next run picks it up. This is the ONLY code an athenaeum
# internal check returns for a deadline trip — never 124.
#
# Shares its integer value with the UNRELATED EXIT_LOCK_HELD
# (`src/athenaeum/_cli_shared.py`) — a run-lock-contention code returned
# before any pipeline work starts, so none of this constant's
# "partial-progress, resumable" semantics apply to it. See
# docs/reference/exit-codes.md ("`75` also collides with `EXIT_LOCK_HELD`", issue
# athenaeum#1379) for the collision; renumbering either constant is a
# separate, open decision not made there.
EXIT_GRACEFUL_PARTIAL = 75

# Reserved for the EXTERNAL killer — matches coreutils `timeout`(1), which
# itself exits 124 when it SIGTERMs (then, after a grace period, SIGKILLs) a
# child that overran its wall clock. athenaeum's own signal handler
# (`_install_interrupt_guard`, installed opt-in via `install_signal_handlers`)
# does its own best-effort partial-progress commit before calling
# ``sys.exit(EXIT_EXTERNAL_KILL)`` — but the STOP REQUEST there originates
# OUTSIDE athenaeum's own deadline logic (a delivered SIGTERM/SIGINT), so it
# keeps this code rather than EXIT_GRACEFUL_PARTIAL. athenaeum's own
# `run()`/`stop_on_deadline` code paths must NEVER return this value
# themselves (issue athenaeum#897 AC2) — only the signal handler does.
EXIT_EXTERNAL_KILL = 124

# Issue athenaeum#1135: a run that stopped early for a RESOURCE reason (the
# run-level API-call budget, a metered/subscription spend ceiling, or the
# athenaeum#440 entity-phase runtime-share reserve) and, as a result, committed
# ZERO files is a DEGRADED REFUSAL, not a success -- before this issue such a
# run fell all the way through to the default `return 0` (the same code a
# fully-successful run returns), making it indistinguishable from success by
# exit code alone. Distinct from EXIT_GRACEFUL_PARTIAL (75): that code is
# reserved for athenaeum's own WALL-CLOCK deadline trip specifically (and is
# already non-zero regardless of files committed, so it does not need this
# code layered on top). Distinct from EXIT_EXTERNAL_KILL (124): nothing
# external intervened here. `run()` returns this value ONLY when (a) the
# entity phase's `reason` (`RunContext.entity_exit_reason`) names an early
# stop that is not a plain "completed", AND (b) the run committed zero files
# (`RunContext.files_processed_count == 0` -- the same figure the athenaeum#899
# zero-yield alarm uses for "files actually drained this run"), AND (c) the
# caller did not pass `allow_degraded=True` (the CLI `--allow-degraded`
# escape hatch for a deliberate deterministic-phases-only run). The
# `librarian-run-degraded` marker line (see `_run_finalize_phase`) is emitted
# whenever (a) and (b) hold, REGARDLESS of `allow_degraded` -- the exit code
# is the opt-out, the log line never is.
EXIT_LIBRARIAN_REFUSAL = 3

# SessionEnd path outer kill timeout + inner-runtime derivation (issue
# athenaeum#896). A SessionEnd wrapper that invokes ``athenaeum session-end``
# (the deployment's own hook script, not shipped here) may kill the process
# externally after ``KNOWLEDGE_REBUILD_TIMEOUT`` seconds
# (``timeout --signal=TERM``). Before this issue, ``cmd_session_end`` passed
# no ``max_runtime``, so the INNER deadline resolved to ``DEFAULT_MAX_RUNTIME``
# (3600s) — four times the wrapper's 900s outer default — so the
# graceful-stop path (partial-progress commit, issue athenaeum#337/athenaeum#396) could
# never win the race: every budget-tripped SessionEnd run was externally
# SIGTERM'd instead of exiting cleanly through ``_stop_on_deadline``.
#
# ``KNOWLEDGE_REBUILD_TIMEOUT`` is read by BOTH sides — such a wrapper
# script and :func:`session_end_outer_timeout` below — so the env var IS the
# single definition: set it once and both the external kill and this
# derivation move together. Documented in ``docs/reference/environment.md``.
DEFAULT_SESSION_END_OUTER_TIMEOUT = 900  # matches the wrapper's REBUILD_TIMEOUT default

# Slack subtracted from the outer timeout to get the inner deadline: time
# reserved for the graceful-stop commit itself (``git_snapshot``, deferred
# manifest write) plus the CLI's own startup/lock-acquire overhead to
# complete AFTER the inner deadline trips but BEFORE the outer kill would
# land. 120s comfortably covers both on the small, session-scoped diffs this
# path handles. Precedence: ``ATHENAEUM_SESSION_END_RUNTIME_MARGIN`` (env) >
# ``librarian.session_end_runtime_margin`` (yaml) > this default. Resolved
# by :func:`session_end_runtime_margin` below.
DEFAULT_SESSION_END_RUNTIME_MARGIN = 120

# Per-run caps ``cmd_session_end`` passes explicitly (issue athenaeum#896) instead of
# falling through to the nightly-run defaults (``DEFAULT_MAX_FILES`` = 50,
# ``DEFAULT_LIBRARIAN_MAX_API_CALLS`` = 800). SessionEnd is INCREMENTAL and
# SESSION-scoped (``session=`` narrows ``ingest``'s new/changed detection to
# one ``originSessionId``) — a single session's raw intake is a handful of
# files, not a whole night's backlog, so the nightly-sized windows are far
# more headroom than this path ever needs and would let a runaway run spend
# most of the (now much shorter, athenaeum#896) inner deadline before either cap
# bites. Kept conservative: generous enough for a genuinely busy session,
# small enough that the caps — not just the deadline — bound a runaway run.
SESSION_END_MAX_FILES = 20
SESSION_END_MAX_API_CALLS = 100

# Fraction of ``max_runtime`` the ENTITY phase may spend claiming new files
# (issue athenaeum#440). ``run_deadline`` is a single run-level budget shared by every
# phase, and the entity loop only stops when that WHOLE budget is gone — so a
# slow entity phase starves everything downstream of it. Measured on the live
# corpus: entity consumed 3690s of a 3944s window (93.6%), and the C4
# contradiction detector — which runs after it — got 0 seconds on every one of
# 10+ consecutive nights. Reserving a tail makes the downstream phases'
# budget structural instead of "whatever entity happens to leave": the entity
# loop stops CLAIMING new files once ``share * max_runtime`` is spent, defers
# the rest (resumable, exactly like the athenaeum#220 budget trip), and lets the run
# fall through to the auto-memory / C2-C4 block.
#
# NOTE the granularity: the check sits at the per-file boundary, so a file
# already started may overrun the share by its own duration. This bounds when
# the phase stops TAKING work, not when it stops working.
#
# Precedence: ``ATHENAEUM_ENTITY_RUNTIME_SHARE`` (env) >
# ``librarian.entity_runtime_share`` (yaml) > this default. A resolved value
# outside ``0 < share < 1`` disables the reserve entirely (entity may use the
# whole window) — the explicit opt-out that restores pre-athenaeum#440 behaviour.
DEFAULT_ENTITY_RUNTIME_SHARE = 0.6

# Fraction of ``max_runtime`` the wiki-dedup pass may spend, measured from the
# START of that phase (its own budget, not the run's). The pass is diagnostic
# and its pair backlog can be far larger than one night, so without its own
# limit it consumed the whole run deadline and starved the entity and
# auto-memory phases. 0.25 keeps it well inside the entity phase's own share
# (``DEFAULT_ENTITY_RUNTIME_SHARE``, 0.6 of ``max_runtime`` from run start), so
# those phases still start. Precedence: ``ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE``
# (env) > ``librarian.wiki_dedup_runtime_share`` (yaml) > this default. A
# numeric value outside ``0 < share < 1`` means no phase limit (dedup is
# bounded only by the run deadline, the behaviour before athenaeum#4135).
DEFAULT_WIKI_DEDUP_RUNTIME_SHARE = 0.25

# Manifest written next to _pending_questions.md when a budget-tripped run
# defers intake (issue athenaeum#220). Overwritten on every tripped run; removed by
# the next clean run.
DEFERRED_MANIFEST_NAME = "_deferred_work.md"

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

# Consecutive-failure count at which a raw file is treated as stuck (skipped +
# surfaced) rather than retried again. Resolved via
# :func:`librarian_stuck_file_threshold` (env > yaml > this default).
DEFAULT_STUCK_FILE_THRESHOLD = 3

# Issue athenaeum#1185: base backoff window (seconds) BETWEEN a raw file's
# consecutive failures, BEFORE it crosses DEFAULT_STUCK_FILE_THRESHOLD and
# becomes permanently stuck. Resolved via
# :func:`librarian_stuck_file_backoff_base_seconds` (env > yaml > this
# default). The window for a file's Nth consecutive failure is
# ``base_seconds * 2 ** (N - 1)`` (exponential, doubling each failure) --
# see ``_stuck_backoff_seconds``. 3600 (1 hour) is deliberately LONGER than
# the ~30-minute run cadence, so a file's 2nd attempt is not simply "the
# very next scheduled run" (which would be no backoff at all in practice) --
# it genuinely skips at least one run, spacing the (still-bounded, still
# exactly DEFAULT_STUCK_FILE_THRESHOLD-many) attempts before quarantine
# across a wider window instead of three consecutive cadence ticks.
DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS = 3600

# Stable, machine-greppable prefix for the WARNING emitted when a file is
# surfaced as stuck (crossing the threshold, or skipped on a later run). A
# log-scraper / watchdog can grep this without parsing prose — the athenaeum#663
# requirement that a permanently-stuck file be LOUD, not merely logged.
STUCK_FILE_PREFIX = "librarian-stuck-file"

# Stable, machine-greppable prefix for the WARNING emitted when a raw file
# fails entity-phase processing (issue athenaeum#800). Before this, the failure
# reason lived only in an ERROR-level `log.exception`/`log.error` line and in
# the run's trailing "Failed files" summary (filename only, no reason) — a
# 2026-08-06 run (631aaade) recorded three failed files with no error text
# captured at any level the operator's log sweep captured. This line carries
# both the file path and the exception type/message at a WARNING level.
ENTITY_FILE_FAILURE_PREFIX = "librarian-entity-file-failure"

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

# Consecutive-bound-violation count at which a raw file is quarantined.
# Resolved via :func:`librarian_quarantine_threshold` (env > yaml > this
# default). Deliberately lower than DEFAULT_STUCK_FILE_THRESHOLD (issue
# athenaeum#898 AC 3 calls for a default of 2): a bound violation is a resource
# fact the run already measured directly, not an inferred-from-an-exception
# failure, so it warrants a shorter leash before the file is pulled from the
# discovery set entirely.
DEFAULT_QUARANTINE_THRESHOLD = 2

# Stable, machine-greppable prefix for the WARNING emitted when a raw file is
# quarantined (crossed DEFAULT_QUARANTINE_THRESHOLD consecutive bound
# violations). Mirrors STUCK_FILE_PREFIX's role for athenaeum#663 — a log-scraper /
# watchdog can grep this without parsing prose.
QUARANTINE_FILE_PREFIX = "librarian-quarantine-file"

# Stable, machine-greppable prefix for the WARNING emitted when a run trips
# the zero-yield predicate at finalize (issue athenaeum#899): it spent at least one
# LLM call, committed zero files, and made no progress against the previous
# run's deferred set. Mirrors STUCK_FILE_PREFIX / QUARANTINE_FILE_PREFIX's
# role — a silent, months-long waste pattern (406 of 856 all-time runs
# processed zero files) is otherwise visible only by reading log archives
# after the fact; this line makes it a signal the operator sees the next
# morning. See :mod:`athenaeum.zero_yield` for the persisted cross-run state
# (consecutive count + previous-run deferred set) this predicate reads and
# updates.
ZERO_YIELD_PREFIX = "librarian-zero-yield"

# Issue athenaeum#1177 (AC2): consecutive-zero-yield count at which the ALERT
# (distinct from the per-trip WARNING logged under ZERO_YIELD_PREFIX above,
# which fires every zero-yield run regardless of streak length) escalates.
# Resolved via :func:`librarian_zero_yield_alert_threshold` (env > yaml >
# this default), mirroring DEFAULT_STUCK_FILE_THRESHOLD /
# DEFAULT_QUARANTINE_THRESHOLD's precedence exactly. At the observed ~40
# librarian runs/day, a default of 3 alerts within roughly two hours of
# zero-yield runs starting — the four-day silent incident this issue exists
# to prevent a recurrence of is ~160 runs; 3 is nowhere near that.
DEFAULT_ZERO_YIELD_ALERT_THRESHOLD = 3

# Stable, machine-greppable prefix for the ALERT line (distinct from
# ZERO_YIELD_PREFIX's per-trip WARNING) emitted once a run's consecutive
# zero-yield streak reaches DEFAULT_ZERO_YIELD_ALERT_THRESHOLD (or its env/
# yaml override).
ZERO_YIELD_ALERT_PREFIX = "librarian-zero-yield-alert"

# Issue athenaeum#1229 part 4: a push rejected for the SAME reason on repeated
# runs must surface, not retry silently forever -- the exact gap a real
# deployment hit (GH001, an oversized blob) for four days / 1,527 commits
# before anyone noticed, because `git_push`'s existing per-attempt WARNING
# (below) looks identical to an ordinary one-off transient failure. Mirrors
# ZERO_YIELD_PREFIX/ZERO_YIELD_ALERT_PREFIX's two-tier shape exactly: the
# per-attempt WARNING already exists (`athenaeum-push-failed:`, unchanged)
# and fires every failed push regardless of streak length; this is the
# escalation, a separately-greppable ERROR line once the SAME reason has
# recurred `DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD`-many (or the env-tuned)
# consecutive times. Persisted cross-run state lives in
# :mod:`athenaeum.push_state` (see that module's docstring for why the
# cache dir, not `wiki_root`).
PUSH_FAILURE_ALERT_PREFIX = "librarian-push-failure-alert"

# Consecutive-same-reason push failures at which the ALERT fires. 3 mirrors
# DEFAULT_STUCK_FILE_THRESHOLD / DEFAULT_ZERO_YIELD_ALERT_THRESHOLD's own
# default exactly: `push_after_run` is opt-in and typically runs once per
# nightly librarian invocation, so 3 consecutive same-reason failures means
# an operator is alerted within ~3 nightly cycles of a persistent problem
# (a real misconfiguration or a hard limit like GH001) rather than after the
# four-day / ~120-run silence the motivating incident actually ran to.
# Resolved via :func:`librarian_push_failure_alert_threshold` (env override
# only -- see that function's docstring for why `config` is not threaded
# through `git_push`).
DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD = 3

# Fallback valid values if schema files are missing.
#
# Issue athenaeum#964: a ``FALLBACK_TYPES`` used to be defined here AND, separately,
# as a same-purpose-but-drifted frozenset in ``schemas.py`` (issue athenaeum#964's own
# evidence section named both). Collapsed to the ONE definition —
# ``schemas.KNOWN_TYPES`` (imported above), used directly at the one call site
# below — this module no longer defines its own copy. Widens what a
# ``types.md``-missing fallback accepts (12 known types instead of 9) rather
# than narrowing it, so no previously-valid write is newly rejected.
FALLBACK_ACCESS = list(ACCESS_LEVELS)
FALLBACK_TAGS = [
    "active",
    "archived",
    "blocked",
]

# Raw-intake discovery + tier-0 passthrough primitives (RAW_FILE_RE,
# AUTO_MEMORY_FILE_RE, _AUTO_MEMORY_SKIP_NAMES, discover_raw_files,
# discover_auto_memory_files, tier0_passthrough) moved DOWN to the
# :mod:`athenaeum.intake` leaf module in issue athenaeum#545 to dissolve the
# librarian-centered import SCC. They are re-imported at the top of this
# module (``from athenaeum.intake import ...``) so this module's own call
# sites, the public ``athenaeum.discover_raw_files`` re-export, and existing
# ``from athenaeum.librarian import ...`` call sites all keep working.


def rebuild_index(
    store: _storage.StorageFacade = _MISSING,
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Rebuild _index.md from all entity pages in the wiki."""
    wiki_root = _root_arg(store, "wiki_root", location=location)
    from datetime import date

    by_type: dict[str, list[tuple[str, str, str]]] = {}
    for _listed in _storage.dir_view(wiki_root).files.list(
        "", recursive=False, pattern="*.md"
    ):
        fpath = wiki_root / _listed.key.name
        if fpath.name.startswith("_"):
            continue
        try:
            text = _read_text(fpath)
        except (OSError, UnicodeDecodeError):
            continue
        # Issue athenaeum#2178: only uid/name/type feed this scan (unlike
        # EntityIndex, this reads meta["type"] directly rather than through
        # resolve_page_type, so "metadata" is deliberately not requested) --
        # a selective parse skips constructing every other frontmatter key.
        meta, _ = parse_frontmatter_selective(text, {"uid", "name", "type", "status"})
        if not meta or not meta.get("name"):
            continue
        # Issue athenaeum#3560: a reversibly retired page leaves the index.
        if meta.get("status") == RETIRED_STATUS:
            continue
        etype = str(meta.get("type", "unknown"))
        uid = str(meta.get("uid", ""))
        name = str(meta.get("name", fpath.stem))
        by_type.setdefault(etype, []).append((name, uid, fpath.name))

    lines = [
        "# Knowledge Wiki Index",
        "",
        "Auto-maintained by the knowledge librarian. Lists all entity pages",
        "grouped by type.",
        "",
        f"_Last updated: {date.today().isoformat()}_",
        f"_Total entities: {sum(len(v) for v in by_type.values())}_",
        "",
    ]
    for etype in sorted(by_type.keys()):
        lines.append(f"## {etype.title()}")
        lines.append("")
        for name, uid, filename in sorted(by_type[etype], key=lambda x: x[0].lower()):
            label = f"`{uid}` " if uid else ""
            lines.append(f"- {label}[{name}]({filename})")
        lines.append("")

    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(wiki_root.parent, config):
        _storage.dir_view(wiki_root).files.put("_index.md", "\n".join(lines).encode("utf-8"))
    log.info(
        "Rebuilt _index.md with %d entities", sum(len(v) for v in by_type.values())
    )


@dataclass
class SurfaceSyncState:
    """Per-surface git sync bookkeeping for one run (design note §4.5 R2,
    issue athenaeum#2615).

    A storage surface whose root is its own git repository (and which has a
    remote) is pulled before the run and pushed after it, exactly like the
    knowledge repo. ``heads_at_start`` maps each such repo to its HEAD once
    the pre-run pull is done (so the post-run push only pushes this run's
    commits); ``results`` carries one row per surface per operation —
    ``{"surface", "op", "outcome"}`` with ``outcome`` one of ``ok`` /
    ``failed`` / ``skipped`` — rendered into the run summary so a failed or
    skipped sync is never silent. Empty for a deployment with no extra
    surfaces.
    """

    heads_at_start: dict[Path, str | None] = field(default_factory=dict)
    results: list[dict[str, str]] = field(default_factory=list)

    def record(self, surfaces: tuple[str, ...], op: str, outcome: str, reason: str = "") -> None:
        for surface in surfaces:
            row = {"surface": surface, "op": op, "outcome": outcome}
            if reason:
                row["reason"] = reason
            self.results.append(row)

    def as_profile_fields(self) -> dict[str, object]:
        """Flat ``key=value`` tokens for the run-summary line."""
        fields: dict[str, object] = {}
        for outcome in ("ok", "failed", "skipped"):
            names = [f"{r['surface']}:{r['op']}" for r in self.results if r["outcome"] == outcome]
            if names:
                fields[outcome] = ",".join(names)
        why = [
            f"{r['surface']}:{r['op']}={r['reason']}"
            for r in self.results
            if r["outcome"] == "failed" and r.get("reason")
        ]
        if why:
            fields["failed_why"] = ",".join(why)
        unmounted = [
            f"{r['surface']}={r['reason']}"
            for r in self.results
            if r["op"] == "mount" and r["outcome"] == "skipped" and r.get("reason")
        ]
        if unmounted:
            fields["unmounted"] = ",".join(unmounted)
        reminted = sum(int(r["reason"]) for r in self.results if r["op"] == "uid-reminted")
        if reminted:
            fields["uid_reminted"] = reminted
        fields["reason"] = (
            "failed" if any(r["outcome"] == "failed" for r in self.results) else "completed"
        )
        return fields


def _surface_sync_repos(
    knowledge_store: _storage.StorageFacade,
    config: dict | None,
    surface_sync: "SurfaceSyncState",
    *,
    for_push: bool = False,
) -> dict[Path, tuple[str, ...]]:
    """Surfaces that are their own git repo with a remote; a discovery failure
    is recorded (and logged), never swallowed silently. *for_push* drops
    read-only mounts (athenaeum#2621: pulled, never pushed)."""
    try:
        knowledge_root = _root_arg(knowledge_store, "knowledge_root")
        store = open_history_store(config, knowledge_root)
        return store.push_repos() if for_push else store.sync_repos()
    except Exception as exc:  # noqa: BLE001 — recorded in the run summary below
        log.warning("surface sync: could not enumerate surface repositories: %s", exc)
        surface_sync.record(("*",), "discover", "failed", type(exc).__name__)
        return {}


def _capture_surface_heads(
    store: _storage.StorageFacade,
    *,
    config: dict | None,
    surface_sync: SurfaceSyncState,
) -> None:
    """Record each syncable surface repo's HEAD (call right after the pre-run pull)."""
    for repo in _surface_sync_repos(store, config, surface_sync):
        surface_sync.heads_at_start[repo] = _capture_head(repo)


def pull_read_only_surfaces(
    store: _storage.StorageFacade = _MISSING,
    config: dict | None = None,
) -> dict[str, bool]:
    """Pull every read-only mount that is its own git repository (athenaeum#2621).

    Called before each index build, independent of ``librarian.pull_before_run``
    (a read-only surface exists to be kept current). Returns ``{surface: ok}``.
    A failed pull is logged as a WARNING (``git_pull`` does it) and reported
    here as ``False``; it never raises, and the last good checkout stays on
    disk, so the index build that follows still serves it. A deployment with no
    read-only surface returns ``{}``.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    if config is None:
        config = load_config(knowledge_root)
    try:
        repos = open_history_store(config, knowledge_root).read_only_pull_repos()
    except Exception as exc:  # noqa: BLE001 — a discovery failure must not block the index
        log.warning("read-only surface pull: could not enumerate surfaces: %s", exc)
        return {}
    outcome: dict[str, bool] = {}
    for repo, surfaces in repos.items():
        ok = git_pull(repo, remote=resolve_push_remote(config), branch=None)
        if not ok:
            log.warning(
                "read-only surface pull failed for %s; indexing the last good copy",
                ", ".join(surfaces),
            )
        for name in surfaces:
            outcome[name] = ok
    return outcome


def _maybe_pull_before_run(
    store: _storage.StorageFacade,
    *,
    config: dict | None,
    pull_before_run: bool,
    dry_run: bool,
    surface_sync: SurfaceSyncState | None = None,
) -> None:
    """Pull the knowledge repo before the run starts, iff opted in.

    Issue athenaeum#399 gating, symmetric to :func:`_maybe_push_after_run`: (a)
    explicit opt-in, (b) not a ``--dry-run``, (c) a real git repo exists at
    ``knowledge_root``. Reuses the SAME remote/branch resolvers as the
    post-run push (``resolve_push_remote`` / ``resolve_push_branch``) — pull
    and push address the same knowledge remote, so there is no separate
    pull_remote/pull_branch config surface. Pull failure is non-fatal —
    ``git_pull`` logs a warning; the run proceeds against the local tree.

    Issue athenaeum#2615: when *surface_sync* is supplied, every surface that is
    its own git repository with a remote is pulled the same way, and each
    outcome (including a failure) is recorded per surface on *surface_sync*.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    if not pull_before_run or dry_run:
        return
    # athenaeum#2935: a repository whose store declares ``sync.mode: integrate``
    # (and this install has not narrowed) is synced by the integrate sequence
    # instead of ``git pull --ff-only``; every other repository is unchanged.
    integrated = (
        _integrate_before_compile(store, config, surface_sync)
        if surface_sync is not None
        else set()
    )
    if (
        _own_repository(knowledge_root) is not None
        and _resolved(knowledge_root) not in integrated
    ):
        git_pull(
            knowledge_root,
            remote=resolve_push_remote(config),
            branch=resolve_push_branch(config),
        )
    if surface_sync is None:
        return
    for repo, surfaces in _surface_sync_repos(
        store, config, surface_sync
    ).items():
        if _resolved(repo) in integrated:
            continue
        # branch=None: a surface repo syncs its OWN current branch/upstream.
        # ``librarian.push_branch`` names the knowledge repo's branch and must
        # not be forced onto a separate repository (PR athenaeum#2672 review).
        ok = git_pull(repo, remote=resolve_push_remote(config), branch=None)
        surface_sync.record(surfaces, "pull", "ok" if ok else "failed")


def _maybe_push_after_run(*args: Any, **kwargs: Any) -> None:
    """:func:`_push_after_run`, then drop any repository lease this run still holds.

    The sync lease (athenaeum#2997) spans the compile, and a run that does not push
    never reaches ``push_after_compile``, which would have dropped it.
    """
    try:
        _push_after_run(*args, **kwargs)
    finally:
        _storage.release_all_leases()


def _push_after_run(
    store: _storage.StorageFacade,
    *,
    config: dict | None,
    push_after_run: bool,
    dry_run: bool,
    head_at_start: str | None,
    surface_sync: SurfaceSyncState | None = None,
) -> None:
    """Push the knowledge repo iff the run committed at least one new commit.

    Issue athenaeum#284 gating: (a) explicit opt-in, (b) not a ``--dry-run``,
    (c) HEAD moved during the run. Push failure is non-fatal — ``git_push``
    logs a warning; the run's exit code is unchanged.

    Issue athenaeum#761: a *skipped* push is no longer silent. When push is
    opted in (``push_after_run`` true) but the push is not attempted — dry-run,
    no pre-run HEAD, or no new commits — a single ``INFO`` line records that it
    was skipped and why, so an operator reading the run log can tell a push
    that happened (``git_push`` logs "Pushed …"), from one that was skipped
    (and why), from one that failed (``git_push`` logs ``athenaeum-push-failed:``).
    A run that never opted in stays silent — the default is off, and logging a
    skip on every non-opted-in run would be pure noise.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    if not push_after_run:
        return
    if dry_run:
        log.debug("post-run push skipped: --dry-run (issue athenaeum#284)")
        return
    # Issue athenaeum#2615: surfaces that are their own git repository are
    # pushed independently of the knowledge repo's own gating below (which
    # returns early), each with its outcome recorded per surface.
    integrated: set[Path] = set()
    if surface_sync is not None:
        integrated = _integrate_push(store, config, surface_sync)
        _push_surface_repos(
            store, config=config, surface_sync=surface_sync, skip=integrated
        )
    if _resolved(knowledge_root) in integrated:
        return  # pushed (or reported) by the integrate sequence, athenaeum#2935
    if head_at_start is None:
        log.info(
            "post-run push skipped: no pre-run HEAD captured — nothing to push "
            "(issue athenaeum#284)"
        )
        return
    head_now = _capture_head(knowledge_root)
    if head_now is None or head_now == head_at_start:
        log.info(
            "post-run push skipped: no new commits this run (HEAD unchanged at "
            "%s) (issue athenaeum#284)",
            (head_at_start or "?")[:12],
        )
        return
    git_push(
        knowledge_root,
        remote=resolve_push_remote(config),
        branch=resolve_push_branch(config),
    )


def _push_surface_repos(
    store: _storage.StorageFacade,
    *,
    config: dict | None,
    surface_sync: SurfaceSyncState,
    skip: set[Path] | None = None,
) -> None:
    """Push each own-repo surface whose HEAD moved this run; record every outcome."""
    for repo, surfaces in _surface_sync_repos(
        store, config, surface_sync, for_push=True
    ).items():
        if skip and _resolved(repo) in skip:
            continue
        start = surface_sync.heads_at_start.get(repo)
        if start is None:
            log.info("post-run push skipped for %s: no pre-run HEAD captured", ", ".join(surfaces))
            surface_sync.record(surfaces, "push", "skipped", "no-pre-run-head")
            continue
        if _capture_head(repo) in (None, start):
            log.info("post-run push skipped for %s: no new commits this run", ", ".join(surfaces))
            surface_sync.record(surfaces, "push", "skipped", "no-new-commits")
            continue
        ok = git_push(
            repo,
            remote=resolve_push_remote(config),
            branch=None,  # the surface repo's own current branch (see pull above)
            track_failure_streak=False,
        )
        surface_sync.record(surfaces, "push", "ok" if ok else "failed")


def _integrate_plans(
    store: _storage.StorageFacade,
    config: dict | None,
    surface_sync: SurfaceSyncState,
) -> list["sync_integrate.RepoSyncPlan"]:
    """The syncable repositories that act in integrate mode (athenaeum#2935).

    A discovery or declaration failure is logged and recorded, and means "no
    integrate": the repository then syncs exactly as it did before.
    """
    try:
        plans = sync_integrate.plan_repo_syncs(
            store, config
        )
    except Exception as exc:  # noqa: BLE001 — falls back to today's fast-forward sync
        log.warning("integrate sync: could not plan repositories: %s", exc)
        surface_sync.record(("*",), "integrate-plan", "failed", type(exc).__name__)
        return []
    return [p for p in plans if p.decision.integrate]


def _report_sync(
    surface_sync: SurfaceSyncState,
    plan: "sync_integrate.RepoSyncPlan",
    report: "sync_integrate.SyncReport",
) -> None:
    for step in report.steps:
        surface_sync.record((plan.label,), step.step, step.outcome, step.reason)
    # Local pages re-minted because two installs minted one uid (athenaeum#2996).
    reminted = len(report.integrate.reminted) if report.integrate else 0
    reminted += report.push.reminted if report.push else 0
    if reminted:
        surface_sync.record((plan.label,), "uid-reminted", "ok", str(reminted))


def _own_repository(repo_dir: Path, remote: str = "origin") -> Any:
    """The repository whose top level IS *repo_dir* (a git working tree), else ``None``.

    ``storage.repository`` walks up to a containing repository; a knowledge root with no
    repository of its own inside someone else's checkout must be skipped, never synced
    (the old code required a ``.git`` in the root itself).
    """
    top = _storage.repository_root(repo_dir)
    if top is None or _resolved(top) != _resolved(repo_dir):
        return None
    return _storage.repository(repo_dir, remote=remote)


def _resolved(path: Path) -> Path:
    """*path* with symlinks followed and made absolute (no filesystem read)."""
    return _storage_local.probe(path).resolved


def _integrate_before_compile(
    store: _storage.StorageFacade,
    config: dict | None,
    surface_sync: SurfaceSyncState,
) -> set[Path]:
    """Steps 2 to 4 of the sync sequence for every repository in integrate mode.

    Returns the resolved repository paths it handled. A local ``integrate`` on a
    store that does not declare it is ignored and reported, never acted on.
    """
    handled: set[Path] = set()
    try:
        every = sync_integrate.plan_repo_syncs(
            store, config
        )
    except Exception as exc:  # noqa: BLE001 — falls back to today's fast-forward sync
        log.warning("integrate sync: could not plan repositories: %s", exc)
        surface_sync.record(("*",), "integrate-plan", "failed", type(exc).__name__)
        return handled
    for plan in every:
        if plan.decision.local_ignored:
            log.warning(
                "sync mode: local sync_mode %r on %s is ignored: the store declares %r "
                "and a local setting may only narrow it",
                plan.decision.local,
                plan.label,
                plan.decision.declared,
            )
            surface_sync.record((plan.label,), "sync-mode", "skipped", "local-setting-ignored")
        if not plan.decision.integrate:
            continue
        handled.add(_resolved(plan.repo))
        if plan.branch is None:
            surface_sync.record((plan.label,), "integrate", "skipped", "detached-head")
            continue
        report = sync_integrate.sync_before_compile(
            plan.repo,
            plan.branch,
            _settings_with_held_filing(store, config, plan),
        )
        _report_sync(surface_sync, plan, report)
    return handled


def _settings_with_held_filing(
    store: _storage.StorageFacade,
    config: dict | None,
    plan: "sync_integrate.RepoSyncPlan",
) -> "sync_integrate.SyncSettings":
    """The plan's settings with the held-page decision filer wired in (athenaeum#2995).

    A repository whose store declares no ``store_id`` (or any failure reading it)
    keeps the settings as planned: its held pages are still held and kept, only
    no decision is filed.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    try:
        from dataclasses import replace

        from athenaeum.config import resolve_owner_asserter
        from athenaeum.store_access import StoreDeclaration, load_store_declaration
        from athenaeum.store_decisions import open_store_scope, resolve_mounts

        roots = plan.settings.page_roots
        declaration = None
        for root in roots:
            declaration = load_store_declaration(_resolved(plan.repo / root.rel))
            if isinstance(declaration, StoreDeclaration):
                break
        if not isinstance(declaration, StoreDeclaration):
            return plan.settings
        held_store = store
        filer = sync_integrate.make_held_filer(
            plan.repo,
            roots,
            store=held_store,
            store_id=declaration.store_id,
            mounts=resolve_mounts(held_store, config),
            asserter=resolve_owner_asserter(config),
        )

        def file_under_store(*args: Any, **kwargs: Any) -> Any:
            # The decision queue is the store's own: the write is gated by it (athenaeum#3864).
            with open_store_scope(knowledge_root, config):
                return filer(*args, **kwargs)

        return replace(plan.settings, file_held=file_under_store)
    except Exception as exc:  # noqa: BLE001 - never fail the sync for a decision
        log.warning("held-page decisions unavailable: %s", type(exc).__name__)
        return plan.settings


def _filing_checks_after_push(
    store: _storage.StorageFacade,
    config: dict | None,
    plan: "sync_integrate.RepoSyncPlan",
    outcome: "sync_integrate.PushOutcome",
    report: "sync_integrate.SyncReport",
) -> None:
    """The filing checks on what a successful push published (athenaeum#2928).

    Runs after the push has been recorded and cannot change it: a failure here is a
    ``filing-checks`` row in the run summary and nothing else.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    if not outcome.ok:
        return
    try:
        from athenaeum import sync_filing_checks
        from athenaeum.config import resolve_owner_asserter
        from athenaeum.store_access import StoreDeclaration, load_store_declaration
        from athenaeum.store_decisions import open_store_scope, resolve_mounts

        roots = plan.settings.page_roots
        declaration = None
        for root in roots:
            declaration = load_store_declaration(_resolved(plan.repo / root.rel))
            if isinstance(declaration, StoreDeclaration):
                break
        if not isinstance(declaration, StoreDeclaration):
            return
        # The filing writes are gated by the open store (athenaeum#3864).
        with open_store_scope(knowledge_root, config):
            filing_store = store
            sync_filing_checks.run_after_push(
                plan.repo,
                outcome,
                roots,
                store=filing_store,
                store_id=declaration.store_id,
                report=report,
                mounts=resolve_mounts(filing_store, config),
                asserter=resolve_owner_asserter(config),
            )
    except Exception as exc:  # noqa: BLE001 - never fail the sync for a check
        log.warning("filing checks after push could not start: %s", type(exc).__name__)
        report.add("filing-checks", "failed", "check-crashed")


def _integrate_push(
    store: _storage.StorageFacade,
    config: dict | None,
    surface_sync: SurfaceSyncState,
) -> set[Path]:
    """Steps 6 and 7 for every repository in integrate mode; returns those handled.

    Unlike the fast-forward push this does not wait for "HEAD moved this run": a
    repository whose last push was contended is still ahead of its remote, and the
    next run must integrate and push it.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    handled: set[Path] = set()
    for plan in _integrate_plans(store, config, surface_sync):
        handled.add(_resolved(plan.repo))
        if plan.branch is None:
            surface_sync.record((plan.label,), "push", "skipped", "detached-head")
            continue
        report = sync_integrate.SyncReport()
        outcome = sync_integrate.push_after_compile(
            plan.repo,
            plan.branch,
            _settings_with_held_filing(store, config, plan),
            report,
        )
        _filing_checks_after_push(store, config, plan, outcome, report)
        _report_sync(surface_sync, plan, report)
        if outcome.ok:
            log.info("Pushed %s to %s", plan.label, plan.settings.remote)
            if _resolved(plan.repo) == _resolved(knowledge_root):
                push_state.write_state(_resolve_cache_dir(None), consecutive=0, last_reason="")
        else:
            detail = f": {outcome.detail}" if outcome.detail else ""
            _report_push_failure(
                plan.settings.remote,
                plan.branch,
                f"push: failed, reason: {outcome.reason}{detail}",
                track_failure_streak=_resolved(plan.repo) == _resolved(knowledge_root),
            )
    return handled


def _capture_head(repo_dir: Path) -> str | None:
    """Return the HEAD sha of the knowledge repo, or ``None`` if unreachable.

    Used by the post-run push hook (issue athenaeum#284) to detect whether the run
    produced any commit across librarian / retire / future commit sites
    without threading a flag through each one.
    """
    repo = _storage.repository(repo_dir)
    if repo is None:
        return None
    try:
        return repo.head()
    except _storage.HistoryError:
        return None
    except _storage.AccessDenied as exc:
        log.warning("cannot read HEAD of %s (%s); treating it as unreadable", repo_dir, exc)
        return None


def _report_push_failure(
    remote: str,
    branch: str | None,
    reason: str,
    *,
    returncode: int | None = None,
    track_failure_streak: bool = True,
) -> None:
    """The ``athenaeum-push-failed`` warning and the failure-streak alert (athenaeum#1229).

    Shared by :func:`git_push` and the integrate sequence's contended push
    (athenaeum#2935), so both fire the same warning and feed the same streak.
    """
    # Non-fatal: surface the failure with a distinct log line so an
    # operator (or the routine watching the run) can see exactly which
    # remote rejected the push and why. Commits remain intact locally.
    log.warning(
        "athenaeum-push-failed: git push %s%s exited %s (commits "
        "remain local; next run retries): %s",
        remote,
        f" {branch}" if branch else "",
        returncode if returncode is not None else "without success",
        reason,
    )
    if not track_failure_streak:
        return
    _push_cache_dir = _resolve_cache_dir(None)
    _previous_push_state = push_state.load_state(_push_cache_dir)
    _consecutive = (
        _previous_push_state["consecutive"] + 1
        if _previous_push_state["last_reason"] == reason[: push_state.MAX_REASON_LENGTH]
        else 1
    )
    push_state.write_state(_push_cache_dir, consecutive=_consecutive, last_reason=reason)
    _push_alert_threshold = librarian_push_failure_alert_threshold()
    if _consecutive >= _push_alert_threshold:
        log.error(
            "%s: git push %s%s has failed for the SAME reason on %d "
            "consecutive attempt(s) — at or past the alert threshold of "
            "%d (ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD, issue athenaeum#1229); "
            "commits remain local and keep being retried automatically, "
            "but this is no longer a silent retry: %s",
            PUSH_FAILURE_ALERT_PREFIX,
            remote,
            f" {branch}" if branch else "",
            _consecutive,
            _push_alert_threshold,
            reason,
        )


def git_push(
    repo_dir: Path,
    remote: str = "origin",
    branch: str | None = None,
    *,
    track_failure_streak: bool = True,
) -> bool:
    """Push the knowledge repo's current branch to *remote* (issue athenaeum#284).

    *repo_dir* is the git working tree to sync: a knowledge root's folder or a surface
    repository's. It names a repository, not store content, so it is a folder
    (athenaeum#3919).

    Returns ``True`` when the push succeeded, ``False`` otherwise. A failure
    is logged as a clearly-marked WARNING and does NOT roll back the
    committed run — commits remain locally and the next run's push picks
    them up (``git push`` is idempotent). The push uses the operator's
    ambient git credentials (credential helper / SSH); athenaeum itself
    handles no tokens or secrets.

    When *branch* is ``None``, ``git push`` defaults to the configured
    upstream for the current branch (the conventional nightly setup).
    Passing an explicit branch makes the refspec deterministic.

    Issue athenaeum#1229 part 4: every attempt updates a small cross-run streak
    in :mod:`athenaeum.push_state` — how many CONSECUTIVE attempts have
    failed for the exact same reason text. A success resets it to zero,
    unconditionally. A failure for the SAME reason as last time extends it;
    a failure for a DIFFERENT reason starts a fresh streak of 1 (a new kind
    of failure is not evidence the old one is still happening). Once the
    streak reaches :func:`librarian_push_failure_alert_threshold`, a
    SEPARATE, louder ``PUSH_FAILURE_ALERT_PREFIX`` ERROR line fires in
    addition to (not instead of) the existing per-attempt WARNING below —
    mirrors :data:`ZERO_YIELD_PREFIX`/:data:`ZERO_YIELD_ALERT_PREFIX`'s
    two-tier shape exactly. This never changes the return value or makes a
    push failure fatal: the non-fatal-retry behaviour is correct for a
    one-off transient failure; the defect this closes is that repeating it
    forever for the SAME reason was previously invisible, not that a single
    failure needs to become an error.
    """
    repo = _own_repository(repo_dir, remote=remote)
    if repo is None:
        log.warning("No git repository at %s — skipping git push", repo_dir)
        return False

    _push_cache_dir = _resolve_cache_dir(None)
    try:
        result = repo.push(branch=branch, upstream=True)
        failure: str | None = None if result.ok else (result.detail.strip() or None)
    except _storage.HistoryError as exc:  # a timeout or a git that would not run
        result = None
        failure = f"{type(exc).__name__}: {exc}"
    record_push(
        repo_dir,
        remote,
        result.ok if result else False,
        result.detail if result else (failure or ""),
    )
    if result is None or not result.ok:
        returncode = result.returncode if result is not None else -1
        reason = failure or f"exit {returncode}"
        _report_push_failure(
            remote,
            branch,
            reason,
            returncode=returncode,
            track_failure_streak=track_failure_streak,
        )
        return False
    if track_failure_streak:
        push_state.write_state(_push_cache_dir, consecutive=0, last_reason="")
    log.info(
        "Pushed knowledge commits to %s%s",
        remote,
        f" {branch}" if branch else "",
    )
    return True


def git_pull(
    repo_dir: Path,
    remote: str = "origin",
    branch: str | None = None,
) -> bool:
    """Pull the knowledge repo's current branch from *remote* (issue athenaeum#399).

    *repo_dir* is the git working tree to sync: a knowledge root's folder or a surface
    repository's. It names a repository, not store content, so it is a folder
    (athenaeum#3919).

    Runs ``git pull --ff-only --autostash``. ``--ff-only`` refuses to create
    a merge commit on divergent history — this is a compilation pipeline,
    not a collaborative branch, so a fast-forward is the only sync shape we
    want. ``--autostash`` handles the librarian's common dirty-working-tree
    starting state (uncommitted raw intake from ``remember`` appends,
    ``.athenaeum.lock``, contact-sync state): it stashes local changes
    before the ff-only merge and re-applies them after, so a routine dirty
    tree does not block the pull.

    Returns ``True`` when the pull succeeded, ``False`` otherwise. A failure
    — diverged history that ``--ff-only`` rejects, an autostash re-apply
    conflict, or any other non-zero exit — is logged as a clearly-marked
    WARNING and is NEVER fatal: the run proceeds against the local tree
    exactly as it would have before this pull existed. Athenaeum performs no
    credential handling; the operator's ambient git credentials (credential
    helper / SSH) are used.

    When *branch* is ``None``, ``git pull`` defaults to the configured
    upstream for the current branch. Passing an explicit branch makes the
    refspec deterministic.

    Before pulling it fetches, and refuses to pull (returns ``False``, logged) when the
    fetch fails, when an incoming ``_store/access.yaml`` has uncommitted local changes
    (the autostash would merge them into bytes no one recorded), or when an incoming
    ``_store/access.yaml`` version cannot be recorded as arrived (athenaeum#3300). After a
    successful pull it records every ``_store/access.yaml`` version between the old and
    new ``HEAD`` as a check. The pull merges the tip that was fetched and recorded, so a
    push that lands in between is not pulled this time (the next run fetches it).
    """
    repo = _own_repository(repo_dir, remote=remote)
    if repo is None:
        log.warning("No git repository at %s — skipping git pull", repo_dir)
        return False

    try:
        # A store declaration that arrives here is recorded before it lands in the tree
        # (athenaeum#3300): fetch first, so the incoming range is known. A fetch that
        # fails means no pull, because the range cannot be recorded.
        old_head = repo.head()
        try:
            tip = repo.fetch(branch)
        except _storage.HistoryError as exc:
            record_fetch(repo_dir, remote, False)
            log.warning(
                "athenaeum-pull-failed: git fetch %s%s raised %s, so nothing was pulled "
                "(run proceeds against local tree): %s",
                remote,
                f" {branch}" if branch else "",
                type(exc).__name__,
                exc,
            )
            return False
        refusal = sync_integrate.declaration_pull_guard(repo, tip)
        if refusal is not None:
            log.warning(
                "athenaeum-pull-failed: nothing was pulled (run proceeds against local tree): %s",
                refusal,
            )
            return False
        # Merge the tip that was fetched and recorded, not a second fetch: a push that
        # lands after the guard cannot reach the tree unrecorded.
        result = repo.pull(ff_only=True, autostash=True, branch=branch, rev=tip)
        if result.ok and not sync_integrate.note_pulled_declarations(repo, old_head):
            # The pull merges the tip that was fetched and recorded, so this is only reached
            # when it landed more than that tip; a declaration in the tree is not recorded
            # as arrived and nothing records it later.
            log.error(
                "athenaeum-pull-failed: the pull landed a store declaration that could not "
                "be recorded as arrived; treat the pull as failed"
            )
            record_fetch(repo_dir, remote, False)
            return False
    except _storage.HistoryError as exc:  # a timeout or a git that would not run
        record_fetch(repo_dir, remote, False)
        log.warning(
            "athenaeum-pull-failed: git pull %s%s raised %s (run proceeds against "
            "local tree): %s",
            remote,
            f" {branch}" if branch else "",
            type(exc).__name__,
            exc,
        )
        return False
    record_fetch(repo_dir, remote, result.ok)
    if not result.ok:
        # Non-fatal: surface the failure with a distinct log line so an
        # operator (or the routine watching the run) can see exactly which
        # remote/branch failed to fast-forward and why. The run proceeds
        # against the local tree — never abort, never roll back.
        log.warning(
            "athenaeum-pull-failed: git pull %s%s exited %d (run proceeds "
            "against local tree): %s",
            remote,
            f" {branch}" if branch else "",
            result.returncode,
            result.detail.strip(),
        )
        return False
    log.info(
        "Pulled knowledge repo from %s%s",
        remote,
        f" {branch}" if branch else "",
    )
    return True


def _retain_raw_on_read_only(result: ProcessingResult, exc: Exception) -> ProcessingResult:
    """Record a read-only-surface refusal so the raw is KEPT, never consumed (athenaeum#2621).

    The entity loop deletes (or quarantines) a raw whose ``process_one``
    returned without ``retain_raw``; a refusal must not lose the user's input.
    The refusal is counted on ``result.read_only_refused`` and named in
    ``result.skipped``.
    """
    log.warning("  Refused (read-only surface): %s: %s", type(exc).__name__, exc)
    result.read_only_refused += 1
    result.skipped.append("read-only-surface")
    result.retain_raw = True
    return result


def tier0_handle_upsert(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = _MISSING,
    valid_types: list[str] = _MISSING,
    dry_run: bool = False,
    *,
    person_registry: "PersonRegistry | None" = None,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically merge a pre-structured seed's source-handle keys onto
    an EXISTING entity page, LLM-free (issue athenaeum#486).

    *person_registry* (issue athenaeum#1183, keyword-only, ``None`` default):
    when supplied AND the seed declares ``type: person``, entity resolution
    below (both the uid-declared and the name/alias-fallback branch) resolves
    against :class:`~athenaeum.person_registry.PersonRegistry` instead of
    *index* — a person page is demoted out of *index*'s name/alias keys by
    athenaeum#1183 (see :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`), so
    ``index.lookup(name)`` can no longer find one. The merge/write mechanics
    below this resolution step are UNCHANGED either way: they operate on
    whatever ``existing_path`` was resolved to, on disk, exactly as before.
    ``None`` (every pre-athenaeum#1183 caller) leaves a ``type: person`` seed on
    the original *index*-resolved path, byte-for-byte unchanged.

    athenaeum#454 seeds source handles (athenaeum#453's schema) by writing raw intake that carries
    ``uid``/``type``/``name`` plus the source-handle frontmatter keys. When the
    entity is NEW, :func:`tier0_passthrough` promotes it verbatim and the handles
    land as frontmatter. When it already EXISTS, tier0 declines (uid in index,
    the idempotency gate) and — before this path existed — the raw fell through
    to the Tier 2/3 LLM tiers, which classify the handle block as prose and fold
    it into the page body. The structured ``source_handles`` schema (athenaeum#453) was
    lost, so ``registry.json`` could not resolve the seeded entity and athenaeum#454's
    "seed via raw intake, no hand-edit" acceptance was unreachable.

    This path applies the seed's populated source-handle keys directly onto the
    existing page's frontmatter, verbatim — never through the LLM — so a re-seed
    onto a known entity lands as frontmatter, exactly like a first seed does
    through tier0 passthrough.

    Entity resolution (issue athenaeum#692): a seed rarely knows the wiki's internal
    ``uid`` — an agent or athenaeum#454 source-handle seed names the company but supplies
    only ``type``/``name`` plus the handle keys. When the raw declares a ``uid``
    it is used directly (the athenaeum#486 path); when it does not, the EXISTING entity is
    resolved deterministically by name/alias via the index, and the handles are
    upserted onto that page. Before athenaeum#692 the uid-less shape fell through to the
    LLM tiers, which flattened the handle block into the page body as prose and
    lost the athenaeum#453 schema — the bug this closes.

    Eligibility (ALL required, else return ``None`` so the caller falls through
    to Tier 1/2/3 with today's behaviour intact): frontmatter parses;
    ``type``/``name`` are non-empty; ``type`` is in the allowlist; the raw
    carries at least one *populated* source handle; and the entity ALREADY
    exists — resolved by ``uid`` when the raw declares one, otherwise by
    name/alias (matching an entity-format page of the same ``type``). A
    pre-structured raw that carries no source handle (an ordinary note re-intake)
    is left to the LLM tiers untouched. A handle seed that resolves to no
    existing entity (or a cross-type / non-entity page) is logged at WARNING and
    declined — it fails loudly rather than silently degrading to body prose.

    Idempotent (AC #4 — "re-running the same seed is a no-op"): the write is
    gated on an actual source-handle delta. When the seed introduces no new or
    changed handle value, the page is left byte-for-byte unchanged and this
    returns ``(entity, False)`` — no rewrite, no ``updated`` bump. When a handle
    is added or changed, the page is rewritten with the merged frontmatter (and
    ``updated`` stamped to today) and ``(entity, True)`` is returned.
    """
    _require("tier0_handle_upsert", valid_types=valid_types)
    meta, _ = parse_frontmatter(raw.content)
    if not meta:
        return None
    uid = str(meta.get("uid", "") or "").strip()
    etype = str(meta.get("type", "") or "").strip()
    name = str(meta.get("name", "") or "").strip()
    # type + name are always required; uid is resolved by name below when the
    # seed does not self-declare one (issue athenaeum#692).
    if not etype or not name:
        return None
    if etype not in valid_types:
        return None

    incoming = collect_handles(meta)
    if not incoming:
        # Not a handle seed — leave it to the LLM tiers unchanged.
        return None

    target_registry = person_registry if etype == PERSON_TYPE else None

    if uid:
        if target_registry is not None:
            _entry = target_registry.get_by_uid(uid)
            existing_path = _entry.path if _entry is not None else None
        else:
            existing_path = index.get_by_uid(uid)
        if existing_path is None or not _path_exists(existing_path):
            # New entity — tier0_passthrough owns it; nothing to upsert onto.
            return None
    else:
        # athenaeum#692: a source-handle seed that carries the handle frontmatter +
        # ``type``/``name`` but NO internal ``uid`` (the normal shape — an agent
        # or seed naming a company does not know its wiki uid). Before this, such
        # a raw fell through to the LLM tiers and its handle block was flattened
        # into the page BODY as prose, silently losing the athenaeum#453 schema. Resolve
        # the EXISTING entity deterministically by name/alias and upsert onto it,
        # exactly as the uid-bearing path does.
        if target_registry is not None:
            registry_resolved = target_registry.lookup(name)
            if registry_resolved is None or not registry_resolved.uid:
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) carries source handles "
                    "%s but names no existing person-registry entry and declares "
                    "no uid — not placed as frontmatter; fix the seed's name/uid",
                    name,
                    etype,
                    sorted(incoming),
                )
                return None
            uid, existing_path = registry_resolved.uid, registry_resolved.path
            if not _path_exists(existing_path):
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) matched person-registry "
                    "entry %s, but that page no longer exists on disk — source "
                    "handles %s not placed",
                    name,
                    etype,
                    existing_path.name,
                    sorted(incoming),
                )
                return None
        else:
            resolved = index.lookup(name)
            if resolved is None:
                # Names no existing entity — this deterministic path only UPSERTS
                # onto an existing page (creating a new entity is tier0_passthrough's
                # job, which requires a uid). Fail LOUDLY rather than let the handle
                # block degrade to prose downstream (the actual athenaeum#692 defect).
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) carries source handles "
                    "%s but names no existing entity and declares no uid — not "
                    "placed as frontmatter; fix the seed's name/uid",
                    name,
                    etype,
                    sorted(incoming),
                )
                return None
            resolved_uid, existing_path = resolved.uid, resolved.path
            if (
                not resolved_uid
                or not _path_exists(existing_path)
                or not index.has_entity_format(existing_path)
            ):
                # Matched a name-only (non-entity-format) page — no uid to key on and
                # not a source-handle target. Surface it, then leave it unchanged.
                log.warning(
                    "  T0 handle-upsert: seed for %r (%s) matched a non-entity page "
                    "%s — source handles %s not placed; fix the seed's name/uid",
                    name,
                    etype,
                    existing_path.name,
                    sorted(incoming),
                )
                return None
            uid = resolved_uid

    existing_meta, existing_body = parse_frontmatter(
        _read_text(existing_path)
    )
    if not existing_meta:
        return None

    # Guard against a cross-type upsert: a name can resolve to a same-named
    # entity of a different type. Only upsert when the existing page's type
    # matches the seed's declared type (a uid-bearing seed is trusted as before).
    existing_type = str(existing_meta.get("type", "") or "").strip()
    if existing_type and existing_type != etype:
        log.warning(
            "  T0 handle-upsert: seed for %r declares type %s but the matched "
            "page %s is type %s — source handles not placed",
            name,
            etype,
            existing_path.name,
            existing_type,
        )
        return None

    # Merge the seed's populated handle keys onto the existing frontmatter, in
    # cleaned/canonical form (so the compiled page matches athenaeum#453's schema and the
    # registry resolves it). Only keys the seed actually populates are touched.
    existing_handles = collect_handles(existing_meta)
    changed = any(existing_handles.get(key) != value for key, value in incoming.items())

    merged_meta = dict(existing_meta)
    for key, value in incoming.items():
        merged_meta[key] = value

    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=uid,
        type=etype,
        name=name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if not changed:
        # True no-op: the handles already match. Do not rewrite (byte-for-byte
        # stable across re-seeds), do not bump ``updated``.
        return entity, False

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee tier0
    # passthrough gives. Source-handle keys ride through via extra="allow".
    validate_wiki_meta(merged_meta, declared_types=valid_types, config=config)

    if dry_run:
        return entity, True

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        existing_path, _root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    _write_page_text(
        existing_path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


def tier0_bounce_mark(
    raw: RawFile,
    store: _storage.StorageFacade = _MISSING,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    excluded_index: ExcludedRecordIndex | None = None,
    *,
    location: str | None = None,
) -> HardBounceFact | None:
    """Deterministically recognize + mark a hard-bounce fact, LLM-free (issue athenaeum#765).

    A hard-bounce fact arrives as an ORDINARY free-text raw-intake note — the
    same ``remember()`` call every other fact uses. No new intake schema, no
    ``type:`` field, no dedicated code path: this is just one more
    decline-or-apply branch in the SAME tier dispatch every raw file already
    goes through in :func:`process_one`, mirroring :func:`tier0_handle_upsert`'s
    shape (deterministic, eligibility-gated, ``None`` falls through to
    Tier 1/2/3 with today's behaviour intact).

    Eligibility (ALL required, else ``None``):

    - the raw's OWN frontmatter carries a non-empty ``observed_at`` and
      ``source`` — both PRE-EXISTING generic per-claim fields (athenaeum#424,
      athenaeum#90) every ``remember()`` call can already carry, not a new
      schema; and
    - the body text is recognized by :func:`athenaeum.contact_patterns.detect_hard_bounce_fact`
      — exactly one email-shaped identifier plus a ``5.x.x`` hard-bounce
      diagnostic. A ``4.x`` (transient) diagnostic, or a note naming zero or
      several addresses, never matches and is left for the LLM tiers.

    On a match, the mark is written to the identifier's contact record on
    the PII/contacts surface (:func:`athenaeum.pii.mark_bounced`) unless
    *dry_run*, mirroring :func:`tier0_handle_upsert`'s dry-run posture
    (detect and report, never write).

    The eligibility decision itself lives in
    :func:`athenaeum.bounce_contract.check_tier0_bounce_conformance`, which
    this function calls and then does nothing but write on top of (issue athenaeum#854).
    That is deliberate: the same decision is published as a read-only
    conformance check a producer can run BEFORE submitting a batch
    (``athenaeum bounce-contract``, ``docs/extending/tier0-bounce-note-contract.md``),
    and sharing one code path is what stops the published contract from
    drifting away from the gate it describes. Behaviour here is unchanged —
    a non-conforming note still falls through to Tier 1/2/3 with no error.

    Args:
        excluded_index: The batch's shared
            :class:`~athenaeum.pii.ExcludedRecordIndex`, threaded straight
            through to :func:`~athenaeum.pii.mark_bounced` (issue athenaeum#883).
            It is built ONCE at the ``ctx.raw_files`` compile-loop level and
            passed DOWN — never built here, which would rebuild it once per
            raw file and defeat the fix entirely. ``None`` (every existing
            caller, and every test calling this directly) keeps today's
            unindexed per-call scan and today's behaviour exactly.
    """
    check = check_tier0_bounce_conformance(raw.content)
    if not check.conforms:
        return None

    # `conforms` is exactly the conjunction the eligibility list above states,
    # so these three are populated together and never None here.
    fact = check.fact
    assert (
        fact is not None and check.observed_at is not None and check.source is not None
    )
    source: str | dict[str, Any] = check.source

    if dry_run:
        return fact

    # A bounce names an address, not an owner: no uid, so no field rule applies. The
    # store says where the contact records of the ``pii`` class are kept.
    contacts_dest = _storage.record_destination(store, config, page_type=PII_ENTITY_CLASS)
    mark_bounced(
        contacts_dest,
        fact.identifier,
        diagnostic=fact.diagnostic,
        observed_at=check.observed_at,
        source=source,
        index=excluded_index,
    )
    return fact


def tier0_bounce_verdict_mark(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = _MISSING,
    dry_run: bool = False,
    *,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically stamp a verified-undeliverable, non-RFC bounce
    verdict onto an EXISTING wiki page's ``bounced:`` frontmatter field
    (issue athenaeum#1341 — a narrow, scoped REVERSAL of athenaeum#852's
    read-only stance on that field).

    **Why athenaeum#852's read-only stance is reversed, narrowly.**
    athenaeum#852 decided the wiki ``bounced:`` field
    (:data:`athenaeum.bounce_join.WIKI_BOUNCED_FIELD`) is written by "a
    producer outside athenaeum" and athenaeum only ever reads it, via
    :func:`athenaeum.bounce_join.wiki_bounced_value`, reached from
    :func:`athenaeum.bounce_divergence.compute_divergence`, from the public
    :func:`athenaeum.deliverability_for_page` consumer API
    (:mod:`athenaeum.bounce_join`, issue athenaeum#2470) and via this
    module's own frontmatter reads, below. That held because
    every non-RFC verdict already had SOME producer. It no longer holds for
    one narrow class: voltaire's historical bounce-bio backfill normalizes
    the verifalia verdicts it recognizes into RFC 3463-conforming notes
    (caught by :func:`tier0_bounce_mark` above), but explicitly leaves a bare
    SMTP ``550``/``552`` reply — and any other verified-permanent, non-RFC
    verdict — un-normalized, because "a separate, athenaeum-side structured
    path handles those, not this one." Before this function, that path did
    not exist: such a note fell through Tier 0 entirely and compiled as
    ordinary LLM-reasoned prose, silently losing the structured fact. This
    function is that path — scoped to exactly the verdict class athenaeum#852
    left an actual gap for, nothing broader.

    **WIKI surface only — never PII.** This function takes no
    contacts-root/excluded-surface argument at all (mirroring
    :func:`tier0_do_not_email_mark`'s own hard constraint) and never calls
    :func:`athenaeum.pii.mark_bounced`. :mod:`athenaeum.bounce_join`'s
    ``hard_bounced`` (PII, RFC ``5.x.x`` only) vs. ``wiki_verdict`` (wiki,
    opaque union) separation is exactly what a verified-but-non-RFC verdict
    is supposed to land on — the wiki half — and this function writes
    nothing else. It never promotes a verdict written here into a PII mark;
    nothing in this codebase reads ``bounced:`` back into
    :func:`~athenaeum.pii.mark_bounced` either.

    Eligibility is
    :func:`athenaeum.bounce_contract.check_tier0_bounce_verdict_conformance`,
    which this function calls and then does nothing but write on top of —
    same drift-prevention shape as :func:`tier0_bounce_mark` sharing
    :func:`~athenaeum.bounce_contract.check_tier0_bounce_conformance`. A note
    already carrying an RFC ``5.x.x`` code is declined by that check
    directly (not merely left unclaimed by dispatch order), so calling this
    function out of order, or directly in a test, cannot double-write a note
    :func:`tier0_bounce_mark` already claimed.

    **Target-page resolution mirrors :func:`tier0_do_not_email_mark`
    exactly** (issue athenaeum#692's uid-then-name-fallback): the raw's own
    ``uid`` frontmatter, when present, pins the EXACT target page (an
    unresolvable pin FAILS LOUDLY — logged at WARNING, declines — rather than
    silently falling back to name/alias resolution); otherwise the detected
    address is resolved by name/alias against an existing entity-format page.
    Either way this is an UPSERT onto an EXISTING page only — a brand-new
    address is left to the LLM tiers, it never creates a page.

    Idempotent: once the target page already carries a non-empty
    ``bounced:`` value — whichever producer wrote it, this function included
    on an earlier run — this is a no-op (``(entity, False)``, no rewrite):
    existing evidence, from any producer, is never overwritten by a later,
    possibly differently-worded verdict about the same address. Otherwise
    ``bounced:`` is set to the verbatim diagnostic line the verdict was found
    on, and ``(entity, True)`` is returned.

    Respects *dry_run* exactly like :func:`tier0_bounce_mark` /
    :func:`tier0_do_not_email_mark`: detect and report, never write.
    """
    check = check_tier0_bounce_verdict_conformance(raw.content)
    if not check.conforms:
        return None

    # `conforms` is exactly the conjunction the eligibility list above
    # states, so these are populated together and never None here.
    fact = check.fact
    assert (
        fact is not None and check.observed_at is not None and check.source is not None
    )

    meta, _ = parse_frontmatter(raw.content)
    pinned_uid = str(meta.get("uid", "") or "").strip()
    if pinned_uid:
        existing_path = index.get_by_uid(pinned_uid)
        if existing_path is None or not _path_exists(existing_path):
            log.warning(
                "  T0 bounce-verdict: note pins uid %r but it does not "
                "resolve to an existing page — mark NOT placed; falling "
                "through would silently degrade to body prose (fix the "
                "note's uid)",
                pinned_uid,
            )
            return None
        resolved_uid = pinned_uid
    else:
        resolved = index.lookup(fact.identifier)
        if resolved is None:
            # Names no existing entity — this deterministic path only
            # UPSERTS onto an existing page; a brand-new address is left to
            # the LLM tiers, matching tier0_do_not_email_mark's fallback shape.
            log.info(
                "  T0 bounce-verdict: verdict for %r names no existing "
                "entity and pins no uid — leaving to LLM tiers",
                fact.identifier,
            )
            return None
        resolved_uid, existing_path = resolved.uid, resolved.path
        if (
            not resolved_uid
            or not _path_exists(existing_path)
            or not index.has_entity_format(existing_path)
        ):
            log.warning(
                "  T0 bounce-verdict: verdict for %r matched a non-entity "
                "page %s — mark not placed",
                fact.identifier,
                existing_path.name,
            )
            return None

    existing_meta, existing_body = parse_frontmatter(
        _read_text(existing_path)
    )
    if not existing_meta:
        return None

    already_verdicted = bool(
        str(existing_meta.get(WIKI_BOUNCED_FIELD, "") or "").strip()
    )

    existing_type = str(existing_meta.get("type", "") or "").strip()
    existing_name = str(existing_meta.get("name", "") or "").strip()
    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=resolved_uid,
        type=existing_type,
        name=existing_name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if already_verdicted:
        # True no-op: some producer (possibly this one, on an earlier run)
        # already recorded a bounced: value. Do not rewrite, do not clobber
        # existing evidence with a possibly-differently-worded verdict.
        return entity, False

    merged_meta = dict(existing_meta)
    merged_meta[WIKI_BOUNCED_FIELD] = fact.diagnostic

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee
    # tier0_do_not_email_mark gives, and (like that sibling) BEFORE the
    # dry-run short-circuit, so a dry-run preview also catches a schema
    # violation rather than reporting success on a merge that would fail to
    # write.
    validate_wiki_meta(merged_meta, config=config)

    if dry_run:
        return entity, True

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        existing_path, _root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    _write_page_text(
        existing_path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


def tier0_do_not_email_mark(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = _MISSING,
    dry_run: bool = False,
    *,
    config: dict[str, object] | None = None,
    location: str | None = None,
) -> tuple[WikiEntity, bool] | None:
    """Deterministically stamp ``do_not_email: true`` onto an EXISTING wiki
    page's frontmatter from a free-text opt-out statement, LLM-free (issue
    athenaeum#1121).

    Frontmatter is schema-driven and never LLM-authored (the Tier-3 prompts
    explicitly forbid the model from touching it), so a do-not-email
    statement compiled through the ordinary LLM tiers can only ever land as
    body prose — reading, to a human, as an unambiguous opt-out, and reading,
    to :func:`athenaeum.pii.do_not_email_state` (the sole structured
    consumer), as unmarked. This tier-0 step closes that gap the same way
    :func:`tier0_handle_upsert` closes the equivalent gap for source-handle
    seeds: a deterministic merge onto an EXISTING page's frontmatter,
    schema-gated by :func:`validate_wiki_meta`, idempotent, LLM-free.

    Recognition is :func:`athenaeum.pii.detect_do_not_email_fact` — exactly
    one email-shaped token plus a recognized do-not-email instruction or
    reported-opt-out phrase, and NOT a hard-bounce report (that shape belongs
    to :func:`tier0_bounce_mark` exclusively). A statement that does not
    conform declines (``None``) and falls through to Tier 1/2/3 with today's
    behaviour intact — nothing here is a new intake schema or a new
    ``type:`` field.

    Target-page resolution mirrors :func:`tier0_handle_upsert`'s shape
    exactly (issue athenaeum#692's uid-then-name-fallback), because a bare
    reported-opt-out statement about an address usually resolves, by name,
    to an ADDRESS-NAMED page — which is frequently not the page the read
    path actually consults for that person. A producer that already knows
    the correct target page pins it explicitly:

    - the raw's own frontmatter carries a ``uid`` → that EXACT page is the
      target, no name/alias resolution involved. A pinned uid that does not
      resolve to an existing page FAILS LOUDLY (logged at WARNING, declines)
      rather than falling through to the LLM tiers and silently degrading to
      body prose — the exact defect this issue exists to close, so silently
      falling through here would reproduce it in a new place.
    - no ``uid`` → resolve the detected email address by name/alias against
      an existing entity-format page, exactly as :func:`tier0_handle_upsert`
      does for a uid-less handle seed. No match declines and falls through
      to Tier 1/2/3 unchanged (a statement about a brand-new address is not
      this function's job — it does not create pages).

    Never writes to the excluded/PII contacts surface (athenaeum#960 forbids
    backfill there; athenaeum#1039's guard flags it) — the wiki page is the
    sole authoring surface for this mark.

    Idempotent: once ``do_not_email`` is already truthy on the existing
    page, this is a no-op (``(entity, False)``, no rewrite, no ``updated``
    bump) — provenance is recorded on first write and never overwritten by
    a later, possibly differently-worded statement about the same address.
    Otherwise ``do_not_email: true``, ``do_not_email_reason`` (the
    statement's own wording), and ``do_not_email_date`` (the raw's
    ``observed_at``, when present) are merged onto the existing frontmatter
    and ``(entity, True)`` is returned.
    """
    meta, body_text = parse_frontmatter(raw.content)
    fact: DoNotEmailFact | None = detect_do_not_email_fact(body_text)
    if fact is None:
        return None

    pinned_uid = str(meta.get("uid", "") or "").strip()
    if pinned_uid:
        existing_path = index.get_by_uid(pinned_uid)
        if existing_path is None or not _path_exists(existing_path):
            log.warning(
                "  T0 do-not-email: statement pins uid %r but it does not "
                "resolve to an existing page — mark NOT placed; falling "
                "through would silently degrade to body prose (fix the "
                "statement's uid)",
                pinned_uid,
            )
            return None
        resolved_uid = pinned_uid
    else:
        resolved = index.lookup(fact.identifier)
        if resolved is None:
            # Names no existing entity — this deterministic path only
            # UPSERTS onto an existing page; a brand-new address is left to
            # the LLM tiers, matching tier0_handle_upsert's uid-less
            # fallback shape.
            log.info(
                "  T0 do-not-email: statement for %r names no existing "
                "entity and pins no uid — leaving to LLM tiers",
                fact.identifier,
            )
            return None
        resolved_uid, existing_path = resolved.uid, resolved.path
        if (
            not resolved_uid
            or not _path_exists(existing_path)
            or not index.has_entity_format(existing_path)
        ):
            log.warning(
                "  T0 do-not-email: statement for %r matched a non-entity "
                "page %s — mark not placed",
                fact.identifier,
                existing_path.name,
            )
            return None

    existing_meta, existing_body = parse_frontmatter(
        _read_text(existing_path)
    )
    if not existing_meta:
        return None

    already_marked = bool(existing_meta.get("do_not_email"))

    existing_type = str(existing_meta.get("type", "") or "").strip()
    existing_name = str(existing_meta.get("name", "") or "").strip()
    existing_aliases = existing_meta.get("aliases")
    existing_tags = existing_meta.get("tags")
    entity = WikiEntity(
        uid=resolved_uid,
        type=existing_type,
        name=existing_name,
        aliases=[
            str(a)
            for a in (existing_aliases if isinstance(existing_aliases, list) else [])
            if a
        ],
        access=str(existing_meta.get("access", "internal")),
        tags=[
            str(t)
            for t in (existing_tags if isinstance(existing_tags, list) else [])
            if t
        ],
        created=str(existing_meta.get("created", date.today().isoformat())),
        updated=str(existing_meta.get("updated", date.today().isoformat())),
        body=existing_body,
    )

    if already_marked:
        # True no-op: already marked, provenance already recorded. Do not
        # rewrite, do not touch the existing reason/date.
        return entity, False

    merged_meta = dict(existing_meta)
    merged_meta["do_not_email"] = True
    merged_meta["do_not_email_reason"] = fact.reason
    observed_at = meta.get("observed_at")
    if observed_at is not None:
        merged_meta["do_not_email_date"] = str(observed_at)

    updated_today = date.today().isoformat()
    merged_meta["updated"] = updated_today
    entity.updated = updated_today

    # Schema-gate the merged frontmatter before write — same guarantee
    # tier0_handle_upsert gives, and (like that sibling) BEFORE the dry-run
    # short-circuit, so a dry-run preview also catches a schema violation
    # rather than reporting success on a merge that would fail to write.
    validate_wiki_meta(merged_meta, config=config)

    if dry_run:
        return entity, True

    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    # Raises ReadOnlySurfaceError; ``process_one`` turns that into a retained
    # raw (never the "handled, delete it" no-op outcome).
    require_writable_path(
        existing_path, _root_arg(store, "knowledge_root"), config, op="tier-0 page update"
    )

    _write_page_text(
        existing_path,
        render_frontmatter(merged_meta) + "\n" + existing_body,
    )
    return entity, True


#: :func:`_pick_correspondent_entity` decline reasons (issue athenaeum#2209).
#: Carried on :class:`_CorrespondentPick` rather than pre-rendered into text
#: so the caller — the only place that knows the masked address — builds the
#: final escalation description.
_DECLINE_SEVERAL_NO_MATCH = "several_no_match"
_DECLINE_NAME_MISMATCH = "name_mismatch"
_DECLINE_LOCAL_PART_MISMATCH = "local_part_mismatch"

#: Characters a human name or an email local part may use as word
#: separators. Stripped entirely when normalizing for a match (so
#: ``jane.doe``, ``jane_doe`` and ``janedoe`` all collapse to ``janedoe``),
#: and split on when tokenizing a page's name into words.
_NAME_MATCH_SEPARATORS_RE = re.compile(r"[.\-_\s]+")


@dataclass(frozen=True)
class _CorrespondentPick:
    """Result of :func:`_pick_correspondent_entity`.

    ``entity`` is the matched page, or ``None`` when nothing may be
    recorded. ``decline_kind``/``decline_names`` are set only when ``entity``
    is ``None`` and the caller must escalate — they carry enough structured
    context for the caller to render a tailored description without this
    function needing to know about masking or :class:`EscalationItem` at all.
    """

    entity: WikiEntity | None
    decline_kind: str = ""
    decline_names: tuple[str, ...] = ()


def _normalize_for_local_part_match(text: str) -> str:
    """Casefold *text* with every name/local-part separator stripped out.

    Shared normalization for both sides of the C2 (design §10.1 step 3)
    comparison: ``Jane-Doe``, ``jane.doe``, ``jane_doe`` and ``janedoe`` all
    collapse to ``janedoe``.
    """
    return _NAME_MATCH_SEPARATORS_RE.sub("", text).casefold()


def _accepted_local_part_forms(name: str) -> set[str]:
    """The local-part strings that count as naming *name*, per issue athenaeum#2209.

    Two forms, built from *name*'s whitespace/separator-delimited tokens:

    - the full token join, normalized (covers "full name", ``first.last``
      and ``firstlast`` as ONE check, since normalizing strips the
      separator that is the only difference between them);
    - ``flast`` — the first token's initial plus the LAST token, normalized.
      For three-or-more tokens this uses the FIRST and LAST tokens only, per
      the issue's rule; the middle token(s) still count toward the full join.

    A single token alone (just a first name, or just a last name) is
    deliberately never one of these forms — :func:`_pick_correspondent_entity`
    relies on that to decline a first-name-only local part.
    """
    tokens = [t for t in _NAME_MATCH_SEPARATORS_RE.split(name.strip()) if t]
    if not tokens:
        return set()
    forms = {_normalize_for_local_part_match("".join(tokens))}
    if len(tokens) >= 2:
        flast = tokens[0][0] + tokens[-1]
        forms.add(_normalize_for_local_part_match(flast))
    return forms


def _local_part_matches_name(
    local_part: str, name: str, aliases: list[str] | None = None
) -> bool:
    """True when *local_part* name-matches *name* or one of *aliases*.

    Strips a ``+tag`` suffix before comparing (``jane.doe+work`` matches
    exactly as ``jane.doe`` would) and never matches an empty local part.
    """
    bare_local = local_part.split("+", 1)[0]
    normalized_local = _normalize_for_local_part_match(bare_local)
    if not normalized_local:
        return False
    forms = set(_accepted_local_part_forms(name))
    for alias in aliases or ():
        forms |= _accepted_local_part_forms(alias)
    return normalized_local in forms


def _pick_correspondent_entity(
    created_people: list[WikiEntity],
    ref: CorrespondentRef,
) -> _CorrespondentPick:
    """Which newly-created person page is the correspondent, or a decline.

    Implements design ``docs/design/attribution-verification.md`` §10.1
    steps 2-3 (step 1 — the resolved-correspondent check — runs in the
    caller, :func:`_record_correspondent_contact`, before this is ever
    called, because it needs an :class:`~athenaeum.models.EntityIndex` this
    function does not take):

    - a non-empty ``correspondent_name`` must exact-match (case-insensitive)
      a created page's ``name`` or one of its ``aliases`` — EVEN WHEN only
      one page was created. This is the fix: the old shortcut returned the
      sole created page unconditionally, which is exactly wrong for an intro
      email (the correspondent is the introducer, who already has a page;
      the one page created is the introducee's). No match declines, for one
      page or several.
    - with no name and exactly one created page, the address's local part
      must name-match that page (:func:`_local_part_matches_name`) — a first
      name alone does not count.
    - with no name and SEVERAL created pages, there is nothing to
      disambiguate with: decline. Unchanged from before this issue
      (athenaeum#1948's own behavior).

    Attaching an address to the wrong person is precisely the failure mode
    athenaeum#1948 exists to stop, so every ambiguous case declines the write.
    """
    if not created_people:
        return _CorrespondentPick(entity=None)

    display_name = ref.display_name.strip()
    if display_name:
        wanted = display_name.casefold()
        matches = [
            e
            for e in created_people
            if e.name.strip().casefold() == wanted
            or wanted in {a.strip().casefold() for a in e.aliases}
        ]
        if len(matches) == 1:
            return _CorrespondentPick(entity=matches[0])
        return _CorrespondentPick(
            entity=None,
            decline_kind=_DECLINE_NAME_MISMATCH,
            decline_names=tuple(sorted(e.name for e in created_people)),
        )

    if len(created_people) == 1:
        candidate = created_people[0]
        local_part = ref.address.split("@", 1)[0]
        if _local_part_matches_name(local_part, candidate.name, candidate.aliases):
            return _CorrespondentPick(entity=candidate)
        return _CorrespondentPick(
            entity=None,
            decline_kind=_DECLINE_LOCAL_PART_MISMATCH,
            decline_names=(candidate.name,),
        )

    return _CorrespondentPick(
        entity=None,
        decline_kind=_DECLINE_SEVERAL_NO_MATCH,
        decline_names=tuple(sorted(e.name for e in created_people)),
    )


def _record_correspondent_contact(
    result: ProcessingResult,
    *,
    raw: "RawFile | None",
    created_people: list[WikiEntity],
    escalations: list[EscalationItem],
    store: _storage.StorageFacade | None = None,
    index: EntityIndex,
    config: dict[str, object] | None,
    excluded_index: ExcludedRecordIndex | None,
    location: str | None = None,
    knowledge_store: _storage.StorageFacade | None = None,
) -> None:
    """Record the correspondent's address on a page this compile just created.

    Closes the half of athenaeum#859/#884 that was never built (issue
    athenaeum#1948). That design put the ``email -> contact record -> uid ->
    wiki page`` resolution inside the librarian, so a correction keyed on an
    address resolves at tier 0 and no external caller needs the uid. But a
    correspondent met for the FIRST time has no contact record for that chain
    to walk: the correction raises a tier, the prose half creates the person
    page, and nothing ever writes the address down. Every later correction for
    the same person therefore resolves to zero again
    (``email-handle-no-match``) and pays another tier escalation,
    indefinitely — measured at 34 of 40 raised-tier corrections from one
    submitter.

    So: at the moment a person page is created from a note whose frontmatter
    names the correspondent's address, record that address on the page's
    excluded contact record. This is the one point in the pipeline where the
    raw note's frontmatter and the uid it just landed on are both in hand —
    the same property that makes this function's neighbour,
    :func:`~athenaeum.adapter_provenance.record_adapter_provenance_for_pages`,
    live here too.

    Three properties worth stating because each is a thing this must NOT do:

    - **The address never touches the wiki.** It goes to
      :func:`~athenaeum.pii.record_observed_contact_value` and lands only on
      the excluded surface, with provenance pointing at the raw file and usage
      class :data:`~athenaeum.pii.USAGE_CLASS_OBSERVED`. The page body and the
      page frontmatter are not modified here at all.
    - **A contested address is never claimed.** Ownership is checked before
      anything is written (see that function's docstring); a decline writes
      nothing and escalates, which leaves the ambiguous case resolving exactly
      as it does today.
    - **This never creates a page.** It only ever annotates a page some other
      part of this function already decided to write — the athenaeum#884
      zero-match carve-out (a bare ``handle: {email}`` must never auto-create
      a person) is untouched, because the create decision is upstream and the
      significance gate stays voltaire's.

    **athenaeum#2209 — the correspondent shortcut.** Before anything else, this
    checks whether the address already resolves to an EXISTING page via
    :func:`~athenaeum.compile_routing.resolve_correspondent_page` (design
    ``docs/design/attribution-verification.md`` §10.1 step 1). When it does,
    no created page is the correspondent — the address already has an
    owner — and this records and escalates NOTHING. That is the fix for an
    intro email: the correspondent (the ``From`` address) is the introducer,
    who usually already has a page, so the one page a compile creates is the
    introducee's. The old shortcut handed the introducer's address to
    whichever single page got created, regardless of whose it actually was.
    Every escalation raised below shows the address masked
    (:func:`~athenaeum.pii.mask_contact_address`, design §8.1) in both its
    description and its ``entity_name`` — never the raw value, because
    ``_pending_questions.md`` lives in the wiki.

    Fail-open, like every other observability/annotation write on this path: a
    surface write that raises is logged and swallowed, never allowed to fail a
    compile whose wiki writes have already landed. The step-1 resolve call
    below is wrapped the same way even though
    :func:`~athenaeum.compile_routing.resolve_correspondent_page` already
    catches internally — belt and suspenders, since this function must never
    propagate.

    *knowledge_store* is the store of the knowledge root the wiki sits in, which the
    correspondent lookup and the attribution check read the contacts surface through;
    :func:`_apply_tier3_results` passes the store it runs under. ``None`` reads it
    through *store*, which is then the knowledge root (athenaeum#3919).
    """
    if raw is None:
        return
    identity_store = knowledge_store if knowledge_store is not None else store
    try:
        _root_arg(identity_store, "knowledge_root")
    except Exception:  # fail-open: a refused argument records nothing
        log.warning(
            "  Could not resolve the knowledge root for %s; correspondent address "
            "not recorded (athenaeum#3917)",
            raw.ref,
            exc_info=True,
        )
        return
    ref = correspondent_from_raw(raw)
    if not ref.address:
        return

    masked = mask_contact_address(ref.address)

    resolved_page: Path | None = None
    try:
        resolved_page = resolve_correspondent_page(
            ref,
            index=index,
            store=identity_store,
            config=config,
            excluded_index=excluded_index,
        )
    except Exception:
        log.warning(
            "  Could not resolve correspondent address for %s; routing guard "
            "disabled for this file (issue athenaeum#2209)",
            raw.ref,
            exc_info=True,
        )
        resolved_page = None

    if resolved_page is not None:
        # Design §10.1 step 1: the address already has an owner. Record
        # nothing, and — unlike every decline below — raise no escalation;
        # there is no question for a human here.
        log.info(
            "  Correspondent address for %s already resolves to %s; "
            "recording nothing (issue athenaeum#2209)",
            raw.ref,
            resolved_page,
        )
        return

    pick = _pick_correspondent_entity(created_people, ref)
    entity = pick.entity
    if entity is None:
        if pick.decline_kind == _DECLINE_SEVERAL_NO_MATCH:
            description = (
                f"Raw file names correspondent {masked} but created "
                f"{len(pick.decline_names)} person pages "
                f"({', '.join(pick.decline_names)}); cannot tell which one "
                "the address belongs to, so it was not recorded on any of "
                "them (issue athenaeum#1948)."
            )
        elif pick.decline_kind == _DECLINE_NAME_MISMATCH:
            description = (
                f"Raw file names correspondent {masked} as "
                f"{ref.display_name!r}, but no created person page's name "
                f"or alias matches it (created: "
                f"{', '.join(pick.decline_names)}); the address was not "
                "recorded on any of them (issue athenaeum#2209)."
            )
        elif pick.decline_kind == _DECLINE_LOCAL_PART_MISMATCH:
            description = (
                f"Raw file names correspondent {masked}; the address's "
                "local part does not name-match the one person page this "
                f"file created ({pick.decline_names[0]!r}), so it was not "
                "recorded (issue athenaeum#2209)."
            )
        else:
            return
        escalations.append(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=ref.display_name or masked,
                conflict_type="ambiguous",
                description=description,
            )
        )
        return

    # athenaeum#3168: the one point this writer asks where the address goes. A
    # rule with `to: []` discards it: no record, no attribution log row, no
    # parked suspect, nothing derived from the address. The page is unchanged.
    # A routing misconfiguration is not caught here: a refusal from the store
    # propagates, never read as "no rule" (athenaeum#3526).
    try:
        contacts_dest = _storage.field_destination(
            identity_store, config, uid=entity.uid, field="emails", page_type=entity.type
        )
    except DiscardedPlacement as discarded:
        note_discard(discarded.rule)
        return
    if contacts_dest is None:
        # No rule places the address: the contact record is kept where the
        # contact records of the `pii` class are kept, as it always was.
        contacts_dest = _storage.record_destination(
            identity_store, config, page_type=PII_ENTITY_CLASS
        )
    try:
        # Issue athenaeum#2210: the attribution seam runs HERE, in the
        # caller, before `record_observed_contact_value` is invoked at all —
        # not inside that function. `pii` must not import the L3 sibling
        # `pii_attribution` in any form (that module already imports `pii`
        # at module scope; a reverse edge, even function-local/deferred,
        # would close a 2-node import cycle — see pii.py's own note on
        # `record_observed_contact_value`). Passes the `EntityIndex` this
        # pass already has in hand; the child-C indexes (athenaeum#2215)
        # are memoized against that SAME index object's identity
        # (`pii_attribution._cached_child_c_indexes`), so passing it here
        # still costs no second O(corpus) scan per correspondent. The
        # target of this write is always a freshly created PERSON page
        # (`created_people`/`_pick_correspondent_entity` only ever select
        # from person pages this compile just made), so `target_type` is
        # hardcoded rather than threaded through from a page read.
        attribution_context = pii_attribution.build_attribution_context(
            identity_store,
            config,
            excluded_index=excluded_index,
            entity_index=index,
        )
        av_verdict = pii_attribution.check_contact_attribution(
            ref.address,
            target_uid=entity.uid,
            target_name=entity.name,
            target_type="person",
            source_ref=raw.ref,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            context=attribution_context,
        )
        withheld = pii_attribution.should_enforce_verdict(av_verdict, attribution_context)
        if av_verdict.disposition != pii_attribution.DISPOSITION_PASS:
            pii_attribution.park_suspect(
                attribution_context,
                ref.address,
                av_verdict,
                target_uid=entity.uid,
                target_name=entity.name,
                writer=pii_attribution.WRITER_OBSERVED_CONTACT,
                source_ref=raw.ref,
                shadow=not withheld,
            )
        if withheld:
            # Withheld under the resolved attribution mode (design §9.1,
            # issue athenaeum#2220): D1-narrow in every mode, or — under
            # `enforce`/an `auto`-enforced class — any other suspect
            # verdict. Never mint, never classify: this writer's write
            # primitive is not even called.
            log.info(
                "  Correspondent address for %s (uid %s) is withheld under "
                "the current attribution mode; not recorded (issue "
                "athenaeum#2220)",
                entity.name,
                entity.uid,
            )
            return
        written = record_observed_contact_value(
            contacts_dest,
            ref.address,
            uid=entity.uid,
            name=entity.name,
            source=raw.ref,
            observed_at=ref.observed_at,
            # The batch index covers one surface; a rule that places the address
            # elsewhere resolves by a scan of that place instead.
            index=(
                excluded_index
                if excluded_index is not None
                and _resolved(excluded_index.contacts_root) == _resolved(contacts_dest.root)
                else None
            ),
        )
    except Exception:
        log.warning(
            "  Could not record correspondent address for %s (uid %s) from %s",
            entity.name,
            entity.uid,
            raw.ref,
            exc_info=True,
        )
        return

    if written.outcome == OBSERVED_CONTACT_OTHER_ENTITY:
        escalations.append(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=entity.name,
                conflict_type="ambiguous",
                description=(
                    f"Correspondent address {masked} on {raw.ref} already "
                    f"belongs to {'/'.join(written.uids)} on the contacts "
                    f"surface, but this file created person page "
                    f"{entity.uid}. No contact record was written (issue "
                    "athenaeum#1948)."
                ),
            )
        )
        return
    if written.outcome == OBSERVED_CONTACT_RECORD_WITHOUT_UID:
        escalations.append(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=entity.name,
                conflict_type="ambiguous",
                description=(
                    f"Correspondent address {masked} on {raw.ref} is already "
                    "on the contacts surface but no record says whose it "
                    f"is, so it was not claimed for the person page "
                    f"{entity.uid} this file created (issue athenaeum#1948)."
                ),
            )
        )
        return
    if written.path is not None:
        result.correspondent_contacts_recorded += 1
        log.info(
            "  Recorded correspondent address for %s (uid %s) from %s",
            entity.name,
            entity.uid,
            raw.ref,
        )


def _compile_wiki(store: Any, wiki_location: str | None) -> tuple[_storage.Resolved, Path, Path]:
    """The wiki a per-file compile writes, its folder, and the knowledge root.

    *store* is the open store of the knowledge root and *wiki_location* one of its
    locations (``None``: the default one). A folder is refused (athenaeum#3919): the
    compile reads the knowledge root and writes the wiki through one store.
    """
    if not isinstance(store, _storage.StorageFacade):
        raise TypeError(
            f"store must be an open StorageFacade, not {type(store).__name__}: open the "
            "knowledge root with athenaeum.storage.open_facade and name a surface with "
            "wiki_location (athenaeum#3919)"
        )
    wiki = _storage.Resolved(store, wiki_location or _storage.DEFAULT_ADAPTER_NAME)
    return (
        wiki,
        _root_arg(store, "wiki_root", location=wiki_location),
        _root_arg(store, "knowledge_root"),
    )


def _compile_root(ctx: Any) -> Path:
    """The folder of the store whose location is the run's wiki.

    The knowledge root when the wiki is its ``wiki/`` folder or a surface directly
    under it, else the parent of a ``wiki/`` folder. Any other folder raises
    :class:`TypeError`: the compile reads the schema and names pages from the wiki's
    parent folder, so a surface elsewhere would fail on every file (athenaeum#3919).
    """
    from athenaeum.store_decisions import open_store_scope

    wiki_root = Path(ctx.wiki_root)
    if wiki_root == Path(ctx.knowledge_root) / "wiki":
        return Path(ctx.knowledge_root)
    with open_store_scope(Path(ctx.knowledge_root), ctx.config) as store:
        try:
            _storage.location_of(store, wiki_root, "wiki")
        except TypeError:
            if wiki_root.name != "wiki":
                raise
            return wiki_root.parent
    probe = _storage.local.probe
    if probe(wiki_root.parent).resolved != probe(Path(ctx.knowledge_root)).resolved:
        raise TypeError(
            f"the wiki surface {wiki_root} is not directly under the knowledge root "
            f"{ctx.knowledge_root}; a run cannot compile into it"
        )
    return Path(ctx.knowledge_root)


def _contacts_folder(ctx: Any, base: Path) -> Path:
    """The folder the contact records beside the run's wiki are kept in.

    *base* is the folder the run's wiki sits in: a store is opened on it to ask, and
    closed again (athenaeum#3919).
    """
    from athenaeum.store_decisions import open_store_scope

    with open_store_scope(base, ctx.config) as store:
        return _storage.record_destination(store, ctx.config, page_type=PII_ENTITY_CLASS).root


@contextlib.contextmanager
def _compile_store(ctx: Any) -> Iterator[tuple[_storage.StorageFacade, str | None]]:
    """The store and wiki location the entity loop compiles one raw file into.

    The run's store when it was given one whose default wiki is the run's; otherwise a
    store opened for the file on :func:`_compile_root`.
    """
    given = _default_wiki_store(ctx)
    if given is not None:
        yield given, None
        return
    from athenaeum.store_decisions import open_store_scope

    with open_store_scope(_compile_root(ctx), ctx.config) as opened:
        yield opened, _storage.location_of(opened, ctx.wiki_root, "wiki")


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _under_call_config(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run *fn* while the knowledge root is also open with the call's own ``config``.

    *fn* writes through the store it is given, and its ``config`` is a second source of
    refusals: a write that either one denies is refused, as for a ``read_only`` surface
    (athenaeum#3919). A write by path asks every store that is open on its location, so
    a ``config`` that differs from the store's is enforced by holding a store opened
    with it for the call.
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        from athenaeum.store_decisions import open_store_scope

        given = signature.bind(*args, **kwargs).arguments
        store: Any = given.get("store")  # _compile_wiki refuses anything but a store
        location = given.get("wiki_location")
        root = _compile_wiki(store, location)[2]
        config = given.get("config")
        if config is None:
            config = load_config(root)
        if store._refuses_all_that(config):
            return fn(*args, **kwargs)
        held = store._config
        with open_store_scope(root, resolve_storage_config_with_adapter(config, held, location)):
            return fn(*args, **kwargs)

    return wrapper


@_under_call_config
def _apply_tier3_results(
    result: ProcessingResult,
    *,
    new_entities: list[WikiEntity],
    pending_updates: list[tuple[Path, str]],
    updated_uids: list[str],
    escalations: list[EscalationItem],
    store: _storage.StorageFacade,
    wiki_location: str | None = None,
    index: EntityIndex,
    config: dict[str, object] | None,
    incoming_handles: dict[str, object] | None = None,
    raw: RawFile | None = None,
    excluded_index: ExcludedRecordIndex | None = None,
) -> None:
    """Write a Tier-3 result set to disk and fold it into *result* in place.

    *store* is the open store of the knowledge root and *wiki_location* the location
    of it whose pages are written, ``None`` for the default one (athenaeum#3919). The
    merge and create writes and the field-constraint and type guards' parked copies
    and ledgers are gated and screened by it, and a new page's destination and the
    correspondent's contact record are resolved through it.

    Shared by :func:`process_one`'s clean-completion path and its
    over-budget partial-progress path (issue athenaeum#994) so both apply the
    EXACT same write/validate/register/escalate sequence — the two paths
    must be indistinguishable on disk for the entities that made it in
    either way. Callers pass either a full Tier-3 result (clean completion)
    or the partial payload carried on a caught
    :class:`~athenaeum.models.RawFileOverBudgetError` (bound tripped
    mid-file); this function does not know or care which.

    ``incoming_handles`` (issue athenaeum#1109) is :func:`athenaeum.registry.collect_handles`
    applied to the source raw file's OWN frontmatter, or ``None``/``{}`` when
    it carried none. When non-empty, every key it names must appear on at
    least one of *new_entities* / *pending_updates* — Tier 2/3 has no schema
    awareness of the athenaeum#453 source-handle keys and would otherwise fold them
    into page-body prose, the exact defect athenaeum#1109 exists to close.
    Checked BEFORE any write below, so a miss refuses the whole batch rather
    than partially writing it: :func:`athenaeum.registry.assert_handles_placed`
    raises :class:`~athenaeum.registry.UnplaceableSourceHandleError`, which
    propagates out of this function (and out of :func:`process_one`)
    uncaught — the same "raw stays on disk, run continues, failure is
    ledgered" contract every other Tier-2/3 processing failure already gets
    from the entity-sweep loop's generic exception handler. The over-budget
    partial-progress call site deliberately passes ``None`` here — see its
    call site's comment — to preserve issue athenaeum#994's guarantee that
    already-computed partial progress always lands durably.

    ``raw`` (issue athenaeum#1462, keyword-only, ``None`` default) is the raw
    file this whole result set was derived from. When supplied, this is the
    one place in the pipeline where a raw record's frontmatter and the
    uid(s) it just landed on are both known at once — see
    :mod:`athenaeum.adapter_provenance`'s module docstring for why that
    makes this the compile-time join point the ledger is written from.
    ``None`` (every pre-athenaeum#1462 caller, and any caller with no raw
    file to attribute to) skips the ledger write entirely.

    ``excluded_index`` (issue athenaeum#1948, keyword-only, ``None`` default)
    is the compile run's shared
    :class:`~athenaeum.pii.ExcludedRecordIndex`, threaded in for
    :func:`_record_correspondent_contact` below — the one thing in this
    function that reads or writes the excluded contacts surface. ``None``
    keeps the unindexed per-call behaviour (a fresh surface scan), exactly as
    :func:`~athenaeum.pii.record_observed_contact_value` documents; it never
    disables the recording itself.
    """
    _wres, wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    if incoming_handles:
        _written_metas: list[dict[str, object]] = []
        for _, _pending_content in pending_updates:
            _pending_meta, _ = parse_frontmatter(_pending_content)
            if _pending_meta:
                _written_metas.append(_pending_meta)
        for _entity in new_entities:
            _entity_meta, _ = parse_frontmatter(_entity.render())
            if _entity_meta:
                _written_metas.append(_entity_meta)
        assert_handles_placed(incoming_handles, _written_metas)

    # Issue athenaeum#1416: uids from `updated_uids` whose paired merge write
    # actually landed on disk (i.e. was NOT refused by the field-constraint
    # guard below). `tier3_derive_actions` appends to `pending_updates` and
    # `updated_uids` together, one call site, in lockstep (see that
    # function's `pending_updates.append` / `updated_uids.append` pair), so
    # index i of one is index i of the other for every real caller; every
    # direct test call site passes them pre-paired the same way. Built here
    # instead of just reusing `updated_uids` so a refused merge is excluded
    # from both the adapter-provenance ledger below and `result.updated` —
    # counting an uncommitted write as "updated" would misreport AC7's
    # refuse-and-surface contract as a silent success.
    # Write-boundary field-constraint guard (issue athenaeum#1416): the merge
    # path writes an EXISTING page, so unlike the type guard below there is no
    # "new page" to admit/refuse by type — this is the join point for AC5's
    # counter-example (a Tier-3 merge writing a forbidden field onto an
    # already-existing page). A deployment with no declared
    # wiki/_schema/field-constraints.md pays one fast no-op check and never
    # reaches the parse below (see guard_entity_field_constraints's own fast
    # path). A refused merge leaves the pre-existing page byte-for-byte
    # untouched — the violating content is parked and ledgered, never applied
    # and never counted in result.updated.
    #
    # Evaluated as its own pass, BEFORE the athenaeum#1949 routing verdict
    # below, because that verdict has to know which updates will ACTUALLY be
    # written: an update to the correspondent's own page that this guard
    # refuses must not count as "the correspondent was written", or a
    # genuinely misrouted sibling write would be logged instead of prevented.
    # Nothing is written in this pass.
    _field_admitted: list[int] = []
    for _update_idx, (_update_path, _update_content) in enumerate(pending_updates):
        _update_meta, _ = parse_frontmatter(_update_content)
        _update_admitted, _ = guard_entity_field_constraints(
            _wres.store,
            _update_path.name,
            _update_content,
            _update_meta or {},
            source="tier3-merge",
            location=_wres.location,
        )
        if not _update_admitted:
            result.field_constraint_rejected += 1
            continue
        _current = _storage.dir_view(_update_path.parent).pages.read(_update_path.name)
        _shrunk = refuse_merge_that_drops_page(
            None if _current is None else _current.decode("utf-8"),
            _update_content,
            source_ref=raw.ref if raw else "",
            source_text=raw.content if raw else "",
            page_name=_update_path.name,
        )
        if _shrunk is not None:
            # The block names the page the way every contradiction block does,
            # and keeps its own copy of the text.
            _kept = _shrunk.conflicting_claims
            attach_contradiction_writeback_copy(
                _shrunk,
                existing_path=_update_path,
                store=_wres.store,
                observations="",
                existing_body="",
                location=_wres.location,
            )
            _shrunk.conflicting_claims = _kept
            escalations.append(_shrunk)
            if raw is None:
                result.retain_raw = True
            continue
        _field_admitted.append(_update_idx)

    # Issue athenaeum#1949: now ask whether this file's updates are going
    # where its own frontmatter says they should. A one-correspondent
    # conversation summary names its correspondent, and that correspondent
    # resolves uniquely through the SAME `email -> uid` lookup the corrections
    # path uses (athenaeum#858/#884) -- so the compile already has a reliable
    # answer for which page the note belongs on and simply never consulted it.
    # A file naming no correspondent, or one whose address does not resolve
    # uniquely, yields an inactive verdict and nothing below changes: the
    # guard cannot touch ordinary intake.
    _route = classify_route(
        correspondent_uid=resolved_correspondent_uid(
            raw,
            index=index,
            store=_wres.store,
            location=_wres.location,
            config=config,
            excluded_index=excluded_index,
        ),
        pending_updates=pending_updates,
        updated_uids=updated_uids,
        admitted=_field_admitted,
    )
    for _reason in _route.reasons:
        # Logged with its reason either way (AC1) -- the ledger row below is
        # the durable half, this is the operator-visible half.
        log.warning("  Routing divergence (%s): %s", raw.ref if raw else "?", _reason)
    if _route.prevented and raw is not None:
        escalations.append(
            EscalationItem(
                raw_ref=raw.ref,
                entity_name=_route.correspondent_uid,
                conflict_type="ambiguous",
                description=(
                    f"Refused {len(_route.prevented)} update(s) from {raw.ref} to a "
                    f"person page other than the correspondent's "
                    f"({_route.correspondent_uid}), whose own page received no "
                    "write at all. Reasons: " + "; ".join(_route.reasons)
                    + f"\n\nThe note:\n\n{parked(raw.content, raw.ref)}"
                ),
            )
        )

    _admitted_updated_uids: list[str] = []
    _prevented_uids: list[str] = []
    for _update_idx in _field_admitted:
        _update_path, _update_content = pending_updates[_update_idx]
        if _update_idx in _route.prevented:
            # Issue athenaeum#1949: the misroute shape. Refused BEFORE the
            # write, so the unrelated person's page is left byte-for-byte
            # untouched and the update is never counted in `result.updated`
            # -- same posture as the type/field-constraint guard above.
            result.misrouted_updates_prevented += 1
            if _update_idx < len(updated_uids):
                _prevented_uids.append(str(updated_uids[_update_idx]).strip())
            continue
        # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
        _ro_refusal = refuse_read_only_write(
            _update_path, knowledge_root, config, op="compile update"
        )
        if _ro_refusal is not None:
            log.warning("  Refused (read-only surface): %s", _ro_refusal)
            _retain_raw_on_read_only(result, ReadOnlySurfaceError(_ro_refusal))
            continue
        if not admit_page_write(
            _wres.store, _update_path, _update_content, index=index, config=config,
            source="tier3-merge", location=_wres.location,
        ):
            result.store_link_rejected += 1
            result.retain_raw = True  # a refused page must not consume its raw
            continue
        _write_page_text(_update_path, _update_content)
        if _update_idx < len(updated_uids):
            _admitted_updated_uids.append(updated_uids[_update_idx])

    # Issue athenaeum#1462: uids this call actually WROTE (never a
    # type-rejected create, nor a field-constraint-rejected merge — see the
    # ``continue``s above/below), for the adapter-provenance ledger call at
    # the end of this function.
    _written_uids: list[str] = list(_admitted_updated_uids)

    # Issue athenaeum#1948: the person pages this call actually created, for
    # the correspondent-contact recording after the create loop. Person-typed
    # only, and populated only after a create survives both write-boundary
    # guards — a refused page must never acquire a contact record.
    _created_people: list[WikiEntity] = []

    # Issue athenaeum#1576: stamp compile-time ``related:`` edges onto the
    # pages this call is about to create. Placed HERE, immediately before the
    # write loop and after the merge writes above, for three reasons:
    #
    # * this is the single write boundary for newly-created entities, shared
    #   by process_one's clean-completion and over-budget partial-progress
    #   paths, so both get edges or neither does;
    # * the index reflects the wiki as it stands, which is what makes every
    #   proposed edge point at a page that already exists (athenaeum#1576 AC5:
    #   compilation writes edges going forward, nothing is backfilled);
    # * it runs before ``entity.render()`` below, so the edges land in the
    #   bytes that the schema/type/field-constraint guards actually validate,
    #   rather than being appended to a page that already passed them.
    #
    # Purely deterministic and offline -- no LLM call, no network, no metered
    # spend (athenaeum#1576 AC6). Existing ``related:`` rows (the oversize-split
    # ``split-from``/``split-into`` pairs) are preserved, never replaced.
    step = phase_clock()
    stamp_related_edges(new_entities, relatedness_run_index(_wres.store, location=_wres.location))
    _log_slow_step("entity/related-page-index", step)

    # Resolve each entity's target surface up front (athenaeum#2618): a class
    # mapped to a non-indexed surface raises BEFORE any create is written.
    _page_config = config if config is not None else load_config(knowledge_root)
    # A class mapped to a READ-ONLY surface (athenaeum#2621) is refused per
    # entity instead: nothing is written for it, the raw is retained and the
    # refusal counted; the other entities in the file are unaffected.
    _create_roots: list[Path | None] = []
    _create_vaults: list[str | None] = []
    for _e in new_entities:
        try:
            _dest = destination_for_new_entity(_e, _page_config, store)
            _create_roots.append(_dest.root)
            # athenaeum#3174: a page of a type routed to a vault is looked up
            # in that vault only; a name already held there is an update, not
            # a second page, so nothing is created and the raw is kept.
            if vault_page_exists(
                _dest, _e.name, reader=content_reader_for(knowledge_root, _page_config)
            ):
                log.warning("  Refused (page already in vault %s)", _dest.vault)
                result.retain_raw = True
                _create_vaults.append(None)
                _create_roots[-1] = None
            else:
                _create_vaults.append(_dest.vault)
        except ReadOnlySurfaceError as _exc:
            _retain_raw_on_read_only(result, _exc)
            _create_roots.append(None)
            _create_vaults.append(None)

    for entity, _create_root, _create_vault in zip(new_entities, _create_roots, _create_vaults):
        if _create_root is None:
            continue
        page_path = _create_root / entity.filename
        rendered = entity.render()
        # Schema-gate the LLM-produced entity before write. Re-parse the
        # rendered frontmatter so the validator sees exactly the bytes
        # that would land on disk — this round-trip catches YAML-render
        # quirks (numeric coercion, quoting drift, key reordering edge
        # cases) that a direct dict-validate would miss. Deliberate; do
        # NOT collapse to validating ``entity`` directly without first
        # re-parsing ``rendered``.
        rendered_meta, _ = parse_frontmatter(rendered)
        validate_wiki_meta(
            rendered_meta,
            declared_types=resolve_admitted_wiki_types(_wres.store, location=_wres.location),
            config=config,
        )
        # Write-boundary type guard (issue athenaeum#1196): a backstop BEHIND
        # validate_wiki_meta's UserWarning-only check above — a type outside
        # declared ∪ KNOWN_TYPES is refused here regardless of whether any
        # upstream clamp (tier0_passthrough / parse_tier2_entities) already
        # should have caught it. The rejected write is parked under
        # wiki_root/_type_rejected/ and ledgered, never applied to wiki/, and
        # never counted in result.created.
        if not guard_entity_write_type(
            _wres.store,
            entity.filename,
            rendered,
            rendered_meta,
            source="tier3-create",
            location=_wres.location,
        ):
            result.type_rejected += 1
            continue
        # Write-boundary field-constraint guard (issue athenaeum#1416),
        # same shape as the type guard immediately above: a declared
        # per-type field constraint (e.g. an operator's "no personal
        # address on a company page" rule) is checked against the
        # LLM-produced entity's ACTUAL rendered frontmatter, not merely
        # prompted for — this is what makes the writer constrained rather
        # than just biased (AC5). A deployment with no declared
        # field-constraints.md pays one fast no-op check and never parks
        # anything. The rejected write is parked under
        # wiki_root/_field_constraint_rejected/ and ledgered, never
        # applied to wiki/, and never counted in result.created.
        (
            _create_admitted,
            _create_violations,
        ) = guard_entity_field_constraints(
            _wres.store,
            entity.filename,
            rendered,
            rendered_meta,
            source="tier3-create",
            location=_wres.location,
        )
        if not _create_admitted:
            result.field_constraint_rejected += 1
            log.info(
                "  Refused (field constraint): %s -- %d violation(s)",
                "a vault page" if _create_vault else entity.name,
                len(_create_violations),
            )
            continue
        _ro_refusal = refuse_read_only_write(
            page_path, knowledge_root, config, op="compile create"
        )
        if _ro_refusal is not None:
            _retain_raw_on_read_only(result, ReadOnlySurfaceError(_ro_refusal))
            continue
        # Store-boundary link guard (athenaeum#2619): refuse a page that links
        # to a page on a more private surface than the one it lands on.
        if not admit_page_write(
            _wres.store,
            page_path,
            rendered,
            index=index,
            config=config,
            source="tier3-create",
            location=_wres.location,
        ):
            result.store_link_rejected += 1
            result.retain_raw = True  # a refused page must not consume its raw
            continue
        _write_page_text(page_path, rendered)
        if _create_vault is None:
            index.register(entity, root=_create_root)
        else:
            note_vault_page(_create_vault)  # never in the main name index
        result.created.append(entity)
        _written_uids.append(entity.uid)
        if str(entity.type).strip().casefold() == PERSON_ENTITY_TYPE:
            _created_people.append(entity)
        if _create_vault is None:
            log.info("  Created: %s → %s", entity.name, entity.filename)
        else:  # athenaeum#3174: a vault page's title and file name are not logged
            log.info("  Created: 1 page in vault %s", _create_vault)

    # Issue athenaeum#1948: now that every create for this file has either
    # landed or been refused, record the correspondent's address (if the raw
    # note named one) on the person page that was created for them. Placed
    # HERE rather than inside the loop above for two reasons: the ambiguity
    # check needs to see ALL the person pages this file created before it can
    # say whether exactly one of them is the correspondent, and a page
    # refused by the type/field-constraint guards above must never get a
    # contact record (it is not in `_created_people`, so it cannot). Any
    # escalation it appends is picked up by the `escalations` handling below,
    # which has not run yet.
    _record_correspondent_contact(
        result,
        raw=raw,
        created_people=_created_people,
        escalations=escalations,
        store=_wres.store,
        location=_wres.location,
        knowledge_store=store,
        index=index,
        config=config,
        excluded_index=excluded_index,
    )

    # Issue athenaeum#1462: ledger the source-object <-> page join for every
    # uid this call just wrote, from the raw record's own frontmatter. A
    # no-op when `raw` is absent (see this function's docstring) or the raw
    # file's source has no declared id-key convention
    # (`adapter_provenance.SOURCE_OBJECT_ID_KEYS`) — see that module for the
    # full mechanism this closes over :func:`athenaeum.tiers.tier3_create`'s
    # fixed-field write path. The ledger is in the store of this knowledge root
    # (athenaeum#3662), opened only for a source that can have provenance.
    if raw is not None and _written_uids and raw.source in SOURCE_OBJECT_ID_KEYS:
        try:
            _provenance_store = store
        except (StorageConfigError, BackendError) as exc:
            # Fail-open like the ledger write itself: an audit trail never breaks a compile.
            log.warning("adapter-provenance: store not opened, nothing recorded: %s", exc)
        else:
            record_adapter_provenance_for_pages(
                raw.source,
                raw.ref,
                raw.content,
                _written_uids,
                store=_provenance_store,
            )

    # Issue athenaeum#2468 removed the durable per-file `raw ref -> written
    # uid(s)` compile-route ledger this call site used to write (issue
    # athenaeum#1949's `compile_routing.record_compile_route`) -- nothing
    # outside its own tests ever read it. `classify_route`'s routing GUARD
    # above (which admits/prevents/logs each update) is unchanged; only the
    # durable row is gone.

    result.updated.extend(_admitted_updated_uids)
    result.escalated.extend(escalations)
    # Issue athenaeum#1248: derived from the escalations just folded in
    # above, by conflict_type — see ProcessingResult.oversize_log_demoted's
    # docstring for why this is derived rather than an independent counter
    # threaded through tier3_derive_actions's return tuple. Issue
    # athenaeum#2550 removed the sibling oversize_suppressed/oversize_split
    # counting that used to sit here.
    result.oversize_log_demoted += sum(
        1 for _e in escalations if _e.conflict_type == "oversize_log_demote"
    )

    # --- Tier 4: Escalation ---
    if escalations:
        # wiki_root is <knowledge_root>/wiki; the config sits at the
        # knowledge_root level. Reuse the caller's resolved config when
        # provided; otherwise resolve it here so the auto-apply lane
        # (issue athenaeum#156) sees the operator's yaml settings.
        tier4_escalate(
            escalations,
            wiki_root / "_pending_questions.md",
            config=config if config is not None else load_config(knowledge_root),
            store=store,
        )


def tier0_marks(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade,
    valid_types: list[str],
    *,
    config: dict[str, Any] | None,
    dry_run: bool = False,
    person_registry: "PersonRegistry | None" = None,
    excluded_index: ExcludedRecordIndex | None = None,
    location: str | None = None,
) -> Tier0Outcome | None:
    """The Tier 0 steps after the structured upsert, for both transports.

    In order: source-handle upsert (athenaeum#486), hard-bounce mark
    (athenaeum#765), bounce verdict (athenaeum#1341), do-not-email mark
    (athenaeum#1121). The first step that takes the file answers; ``None`` means
    none did, and the file goes on to the other tiers unchanged. No step calls a
    model.
    """
    try:
        upsert = tier0_handle_upsert(
            raw,
            index,
            store,
            valid_types,
            dry_run=dry_run,
            person_registry=person_registry,
            config=config,
            location=location,
        )
        if upsert is not None:
            entity, changed = upsert
            log.info(
                "  T0 handle-upsert: %s → %s (%s)",
                entity.name,
                entity.filename,
                "source handles merged" if changed else "no handle delta, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")

        # Anything that does not conform (ambiguous identifier, a 4.x code,
        # missing observed_at/source) falls through; see the step's docstring.
        bounce_fact = tier0_bounce_mark(
            raw,
            store,
            config=config,
            dry_run=dry_run,
            excluded_index=excluded_index,
            location=location,
        )
        if bounce_fact is not None:
            log.info(
                "  T0 bounce-mark: %s marked non-deliverable on the contacts surface",
                bounce_fact.identifier,
            )
            return Tier0Outcome()

        # A note with an RFC 5.x.x code was claimed by the bounce mark above.
        verdict = tier0_bounce_verdict_mark(
            raw, index, store, dry_run=dry_run, config=config, location=location
        )
        if verdict is not None:
            entity, changed = verdict
            log.info(
                "  T0 bounce-verdict: %s → %s (%s)",
                entity.name,
                entity.filename,
                "bounced: stamped" if changed else "already carries a bounced: value, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")

        opt_out = tier0_do_not_email_mark(
            raw, index, store, dry_run=dry_run, config=config, location=location
        )
        if opt_out is not None:
            entity, changed = opt_out
            log.info(
                "  T0 do-not-email: %s → %s (%s)",
                entity.name,
                entity.filename,
                "do_not_email stamped" if changed else "already marked, no-op",
            )
            return Tier0Outcome(uid=entity.uid if changed else "")
    except ReadOnlySurfaceError as exc:
        return Tier0Outcome(refusal=exc)
    return None


@_under_call_config
def process_one(
    raw: RawFile,
    index: EntityIndex,
    store: _storage.StorageFacade = _MISSING,
    client: LLMBackend | None = _MISSING,
    valid_types: list[str] = _MISSING,
    valid_tags: list[str] = _MISSING,
    valid_access: list[str] = _MISSING,
    dry_run: bool = False,
    usage: TokenUsage | None = None,
    config: dict[str, object] | None = None,
    excluded_index: ExcludedRecordIndex | None = None,
    *,
    max_api_calls_for_file: int | None = None,
    max_runtime_for_file: float | None = None,
    calls_before_file: int = 0,
    started_at_file: float | None = None,
    before_classify: "Callable[[], None] | None" = None,
    write_client: LLMBackend | None = None,
    never_ingest_manifest: AuthorityManifest | None = None,
    relevance_policy: RelevancePolicy | None = None,
    person_registry: PersonRegistry | None = None,
    audit_hook: "Callable[[str, Path, dict[str, Any], str], object] | None" = None,
    wiki_location: str | None = None,
) -> ProcessingResult:
    """Process a single raw file through all tiers.

    *store* is the open store of the knowledge root and *wiki_location* the location
    of it that is compiled into, ``None`` for the default one (athenaeum#3919). The
    Tier 0 passthrough, upsert and bounce writes, the raw move, the amendment proposals
    and the Tier-3 page writes are gated and screened by it, and the per-file
    attribution context reads the knowledge root through it.

    ``audit_hook`` (issue athenaeum#1627): passed straight through to
    :func:`~athenaeum.tiers.tier3_derive_actions`, which calls it for an
    ``update`` action's TARGET page immediately before merging into it. Build
    one via :meth:`RunContext.build_audit_hook` — a plain closure, not a
    direct import, deliberately: :mod:`athenaeum.tiers` cannot import
    :mod:`athenaeum.audit_on_touch` at all (that module imports
    :mod:`athenaeum.audit`, which imports :mod:`athenaeum.batch`, which
    imports :mod:`athenaeum.tiers` — a direct edge would close that cycle,
    see ``tier3_derive_actions``'s own docstring). ``audit_hook=None`` (every
    pre-athenaeum#1627 caller) disables the hook entirely.

    ``client`` serves Tier 2 (:func:`tier2_classify` — the ``classify``
    knob). ``write_client`` (issue athenaeum#841) serves Tier 3
    (:func:`tier3_derive_actions` — the ``write`` knob); ``None`` (every
    pre-athenaeum#841 caller) falls back to *client*, preserving the old
    single-client behavior byte-for-byte.

    ``config`` is the resolved athenaeum.yaml dict (issue athenaeum#232) — it routes
    the ``models:`` section to the Tier 2/3 calls. ``None`` (legacy/test
    callers) keeps env > code-default model resolution.

    ``excluded_index`` is the compile run's shared
    :class:`~athenaeum.pii.ExcludedRecordIndex` (issue athenaeum#883). This function
    does not use it itself — it only threads it to :func:`tier0_bounce_mark`,
    which is the one tier that writes to an excluded surface. It is built once
    for the whole ``ctx.raw_files`` loop ABOVE this function, so the
    O(corpus) contacts scan is paid once per run rather than once per
    conforming bounce note. ``None`` keeps the unindexed per-call behaviour.

    ``max_api_calls_for_file`` / ``max_runtime_for_file`` / ``calls_before_file`` /
    ``started_at_file`` (issue athenaeum#898) are this file's per-file LLM-call and
    wall-clock bound, checked AFTER Tier 3's LLM-call phase
    (:func:`tier3_derive_actions`) completes but BEFORE any of this file's
    writes start — see :class:`~athenaeum.models.RawFileOverBudgetError`'s
    docstring for why the check has to sit exactly there.
    ``max_api_calls_for_file=None`` / ``max_runtime_for_file=None`` (the
    default, and what every caller other than the entity-loop passes)
    disables the respective check — unbounded, matching pre-athenaeum#898
    behaviour. ``calls_before_file`` is ``usage.api_calls`` and
    ``started_at_file`` is ``time.monotonic()``, both snapshotted by the
    caller at the moment THIS file started, so the deltas measured here are
    this file's own spend, not the phase's running total.

    Issue athenaeum#2216: an :class:`~athenaeum.pii_attribution.AttributionContext`
    is built HERE, once per raw file, reusing the ``index``/``excluded_index``
    this call already has in hand (no second O(corpus) scan), and threaded to
    :func:`~athenaeum.tiers.tier3_derive_actions` so the prose-compile scrub
    runs on the synchronous transport too — the same context-build shape
    :func:`athenaeum.batch.process_batch_run` uses for the batch transport,
    just at this function's own per-file granularity rather than once per run.

    Raises :class:`~athenaeum.sensitivity_routing.SensitivityRoutingError`
    (issue athenaeum#1025, uncaught — the caller's existing generic
    exception handling covers it) when ``sensitivity.routing`` is enabled
    and a detected sensitive value in ``raw.content``'s body cannot be
    safely routed/redacted. See :func:`athenaeum.storage.value_routing.screen_raw_for_read`.

    ``never_ingest_manifest`` (issue athenaeum#968) is the authority manifest
    loaded ONCE for the whole ``ctx.raw_files`` loop, same threading shape as
    ``excluded_index`` above. Checked HERE, at the per-file COMPILE choke
    point, deliberately never at discovery -- :func:`athenaeum.intake.
    discover_raw_files`'s return value must stay byte-identical for
    ``backlog_price_sheet.py`` / ``ordinary_night_table.py`` (issue athenaeum#713,
    held pending an operator decision), which call it directly for their own
    backlog counts. ``None`` (every pre-athenaeum#968 caller, and any caller that
    does not thread a manifest) disables the check entirely -- matching an
    empty/absent ``never_ingest_classes`` manifest key exactly.
    """
    _require(
        "process_one",
        client=client,
        valid_types=valid_types,
        valid_tags=valid_tags,
        valid_access=valid_access,
    )
    _wres, wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    effective_write_client = write_client if write_client is not None else client
    result = ProcessingResult(raw_file=raw)

    # --- Sensitivity routing (issue athenaeum#1025; design note
    # docs/design/sensitivity-value-routing.md, the standing filter at raw-sweep
    # intake — slice 4/4, wiring slices 2/3's already-tested mechanism in).
    # Runs FIRST, before Tier 0's passthrough write and before Tier 1/2/3
    # read `raw.content` at all (§0/§1/§4) — this is the ONE dispatch point
    # every tier passes through (verified in the design note's spike:
    # tier0_passthrough, tier1_programmatic_match, and both LLM exposures —
    # Tier 2's classify prompt, Tier 3's `raw.content[:2000]` fallback
    # observation — all read this same in-memory `RawFile.content`), so one
    # hook here is structurally sufficient for all four tiers. Scoped to the
    # BODY only, never the frontmatter block (§4's YAML-safety argument):
    # ``preamble`` below is the untouched slice up to and including the
    # frontmatter delimiter (or the whole string, unstructured raw with no
    # frontmatter at all), spliced back onto the redacted body so a routed
    # value's substitution can never corrupt frontmatter. Fails closed by
    # construction (§6/AC10): a `SensitivityRoutingError` propagates out of
    # this function uncaught, straight into the entity-tier sweep loop's
    # existing generic exception handler — unmodified by this slice — which
    # already leaves the raw file untouched on disk and writes no wiki page
    # for it. Skipped under `dry_run`, matching every other side-effecting
    # Tier-0 step below (`tier0_passthrough`/`tier0_handle_upsert`/
    # `tier0_bounce_mark` all take a `dry_run` flag and avoid writes) — a
    # vault record is itself a disk write this preview mode must not make,
    # and `dry_run`'s own early return before Tier 2/3 (below) means no LLM
    # call is at risk from skipping this either way.
    raw_meta, raw_body = parse_frontmatter(raw.content)
    # Issue athenaeum#1109: snapshot the raw's OWN populated source handles (if any)
    # before anything downstream touches raw_meta/raw_body, so the Tier 2/3
    # write path below can verify they actually reach frontmatter and not
    # just page-body prose. `{}` for the overwhelming majority of raws that
    # carry no source handle at all.
    incoming_handles = collect_handles(raw_meta)
    if not dry_run:
        # athenaeum#3168: routes free-text values and drops fields a `to: []`
        # rule discards, in one helper shared with the batch transport. The raw
        # file on disk is not touched, so a dropped file nobody adopted reaches the
        # tiers screened too (athenaeum#3523: the storage package's read screen).
        raw_meta, raw_body = _storage.screen_raw_for_read(
            raw, config=config, knowledge_root=knowledge_root
        )
        incoming_handles = collect_handles(raw_meta)

    # Sticky intake access (issue athenaeum#320 §5): an `access:` stamped on the raw
    # file at remember() time by the intake screener is CALLER-AUTHORITATIVE —
    # it must survive compile onto the wiki page, not be re-guessed by the LLM
    # tiers (which classify access from scratch and can drop or widen it). Read
    # from the frontmatter parsed above, before the self-resolving-claims
    # mutation below touches raw._content again. Tier 0 already honors raw
    # `access:` verbatim; this pins the same guarantee onto the Tier-2/3 LLM
    # path for the unstructured medical notes that never reach Tier 0. Empty
    # when the raw carries none.
    sticky_access = parse_access(raw_meta)

    # Issue athenaeum#968: the never-ingest class gate, entity tier. A no-op
    # unless a manifest was threaded in AND it declares at least one
    # never_ingest_classes entry -- dark by default, identical contract to
    # the auto-memory gate. A refused file is excluded from compilation this
    # run and ledgered ids-only to ``_never_ingest_refusals.jsonl``; it is
    # NEVER deleted from disk (see ``athenaeum.never_ingest``'s module
    # docstring) and is simply re-evaluated (and, if still matching,
    # re-refused) idempotently the next run.
    if never_ingest_manifest is not None and never_ingest_manifest.never_ingest_classes:
        ni_refusal = check_and_refuse(
            raw_meta,
            raw_body,
            manifest=never_ingest_manifest,
            origin_scope=raw.source,
            filename=raw.path.name,
            tier=NEVER_INGEST_TIER_ENTITY,
            cache_dir=_resolve_cache_dir(None),
            dry_run=dry_run,
        )
        if ni_refusal is not None:
            result.skipped.append(f"never-ingest:{ni_refusal.class_slug}")
            # Issue athenaeum#2363: the "NEVER deleted from disk" promise above
            # was previously undermined downstream -- a normal return with
            # only ``skipped`` set is exactly what the entity loop's unlink
            # branch treats as "safe to delete". ``retain_raw`` keeps the
            # file on disk; ``retain_raw_by_design`` tells the entity loop
            # this retention is the permanent, by-design outcome (see
            # ``athenaeum.never_ingest``'s module docstring) rather than a
            # transient failure to track toward the stuck-file threshold.
            result.retain_raw = True
            result.retain_raw_by_design = True
            return result

    # Issue athenaeum#2644: the relevance-policy gate. Deterministic -- declared
    # type/tags/uid only, no LLM -- and ahead of every tier, so the Tier-0
    # passthrough / structured-upsert paths (which never reach an LLM) are
    # stopped too. The SAME ``gate_raw_content`` call sits in
    # ``batch.process_batch_run``. A raw the policy covers WHOLE is consumed
    # like any other nothing-created raw (skipped reason -> drop ledger, raw
    # deleted by the entity loop); a MIXED raw continues with only its
    # uncovered items. ``None``/empty policy: skipped entirely.
    # athenaeum#3168: page types a `to: []` rule discards are not captured; the
    # same gate that applies the policy answers it, so the gate runs for them too.
    _discarded_types = discarded_page_types(config)
    if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
        gate = gate_raw_content(
            relevance_policy,
            raw.content,
            jsonl=raw.path.suffix.lower() == ".jsonl",
            discarded=_discarded_types,
        )
        if gate.fully_dropped:
            result.skipped.append(gate.reason)
            return result
        if gate.drops:
            result.relevance_drops.extend(gate.drops)
            raw._content = gate.kept_content
            raw_meta, raw_body = parse_frontmatter(raw.content)
            incoming_handles = collect_handles(raw_meta)
            sticky_access = parse_access(raw_meta)

    # --- Tier 0: passthrough for pre-structured raw-intake ---
    # When upstream producers already emit valid wiki-schema frontmatter,
    # promote verbatim without LLM classification. Preserves custom
    # namespaces the LLM tiers would otherwise drop.
    passthrough = tier0_passthrough(
        raw,
        index,
        _wres.store,
        valid_types,
        dry_run=dry_run,
        person_registry=person_registry,
        location=_wres.location,
    )
    if passthrough is not None:
        log.info(
            "  T0 passthrough: %s → %s",
            passthrough.name,
            passthrough.filename,
        )
        result.created.append(passthrough)
        return result

    # --- Tier 0 (structured upsert): a raw of a type configured under
    # `librarian.structured_upsert` whose uid already resolves is merged onto
    # that page section-by-section (issue athenaeum#2360). Inert (returns None)
    # for every unconfigured type. A configured-type raw that cannot be
    # applied is REFUSED: recorded as skipped, left on disk, and never passed
    # on to the uid-bind path or the LLM tiers.
    su_outcome = tier0_structured_upsert(
        raw, index, _wres.store, valid_types, config=config, dry_run=dry_run,
        location=_wres.location,
    )
    if su_outcome is not None:
        if su_outcome.status == STRUCTURED_UPSERT_REFUSED:
            result.skipped.append(su_outcome.skipped_label)
            result.retain_raw = True
            if su_outcome.field_group_misfits and not dry_run:
                # Issue athenaeum#2197: a declared single-valued field-group
                # misfit also raises, or grows, ONE schema-amendment
                # proposal per (page type, field group) shape in the
                # pending-decisions queue -- never a migration, never a
                # config write (see athenaeum.schema_amendment_proposals's
                # module docstring). Gated on `dry_run` (post-merge review
                # of athenaeum#2197): a read-only preview must not append to
                # the on-disk proposal ledger or create a visible pending
                # decision, mirroring every other side-effecting write this
                # function already guards the same way.
                record_field_group_misfits(
                    su_outcome.field_group_misfits,
                    store=_wres.store,
                    location=_wres.location,
                    uid=su_outcome.uid,
                )
        elif su_outcome.status == STRUCTURED_UPSERT_APPLIED:
            result.updated.append(su_outcome.uid)
        return result

    # --- Tier 0 marks: handle upsert, bounce mark, bounce verdict, do-not-email.
    # One function, shared with the batch transport (athenaeum#4298).
    marked = tier0_marks(
        raw,
        index,
        _wres.store,
        valid_types,
        config=config,
        dry_run=dry_run,
        person_registry=person_registry,
        excluded_index=excluded_index,
        location=_wres.location,
    )
    if marked is not None:
        if marked.refusal is not None:
            return _retain_raw_on_read_only(result, marked.refusal)
        if marked.uid:
            result.updated.append(marked.uid)
        else:
            # Issue athenaeum#2609 (Seer review, PR athenaeum#2639): the note is
            # already on a page or on the contacts surface, so this is not data
            # loss. See ``ProcessingResult.handled_no_op``'s docstring.
            result.handled_no_op = True
        return result

    # --- uid bind (issue athenaeum#1982): an explicit top-level `uid:` on raw
    # intake binds the merge target directly and takes precedence over EVERY
    # tier below that would otherwise resolve by name -- the tier-0
    # person-registry consult just below (by name/alias, via
    # :func:`athenaeum.identity_resolution.match_person_mentions`),
    # :func:`athenaeum.tiers.tier1_programmatic_match` (raw-content
    # word-boundary scan against the wiki index's name/alias keys), and the
    # tier-2/3 create-name gate's own name/meaning-based resolver
    # (:func:`athenaeum.tiers.gate_create_name_classifications` ->
    # :func:`athenaeum.tiers.validate_create_name`). All three resolve by
    # NAME; none of them ever consults a raw file's own ``uid:``
    # declaration -- which is why a generic bare-first-name draft whose
    # target page's alias was deliberately dropped (so name resolution no
    # longer reaches it) escalated as ambiguous instead of landing on the
    # page it actually named.
    #
    # Deterministic and LLM-free: a plain :meth:`~athenaeum.models.
    # EntityIndex.get_by_uid` lookup decides WHICH page this binds to, no
    # classify/confirm call is made for the binding decision itself. When it
    # resolves, this file's merge target is already settled, so the
    # person-hint consult, tier1 match, and tier2 classify/create-name-gate
    # below are skipped entirely for this file (every one of them is gated
    # on ``uid_bound_action is None``) -- the write itself still goes
    # through Tier 3's ordinary write-merge LLM call below, exactly like a
    # tier1-matched update does.
    uid_bind_value = str(raw_meta.get("uid", "") or "").strip()
    uid_bound_action: EntityAction | None = None
    if uid_bind_value:
        bound_path = index.get_by_uid(uid_bind_value)
        if bound_path is not None and _path_exists(bound_path):
            bound_meta, _ = parse_frontmatter(_read_text(bound_path))
            bound_name = str((bound_meta or {}).get("name", "") or "").strip()
            file_name = str(raw_meta.get("name", "") or "").strip()
            # AC3: the merge still binds by uid even when the names differ --
            # only a mismatch COUNTER is recorded, never a refusal.
            if file_name and bound_name and file_name.casefold() != bound_name.casefold():
                result.uid_bind_mismatch += 1
                log.info(
                    "  uid-bind: %s declares name=%r but bound uid=%s is "
                    "named %r -- binding by uid anyway (issue athenaeum#1982)",
                    raw.ref,
                    file_name,
                    uid_bind_value,
                    bound_name,
                )
            result.uid_bound += 1
            log.info(
                "  uid-bind: %s -> %s (matched by uid=%s, name resolution skipped)",
                raw.ref,
                bound_path.name,
                uid_bind_value,
            )
            if dry_run:
                log.info(
                    "  [DRY RUN] uid-bind matched %s -- LLM tiers skipped",
                    bound_path.name,
                )
                return result
            raw._content = flag_self_resolving_claims(raw.content)
            uid_bound_action = EntityAction(
                kind="update",
                name=bound_name or file_name,
                entity_type="",
                tags=[],
                access="",
                existing_uid=uid_bind_value,
                observations="",
            )
            _excerpt, _left = note_excerpt(raw.content, bound_name or file_name)
            uid_bound_action.observations = _excerpt
            uid_left_out = {uid_bound_action.name: _left}
        else:
            # AC2: the uid names no existing page -- fall back to today's
            # name resolution below, and record the miss so the run summary
            # (and its durable ledger copy) show it rather than silently
            # dropping back to pre-athenaeum#1982 behaviour unremarked.
            result.uid_bind_unresolved += 1
            log.info(
                "  uid-bind: %s declares uid=%s but no existing page matches "
                "-- falling back to name resolution (issue athenaeum#1982)",
                raw.ref,
                uid_bind_value,
            )

    # Declared once, ahead of the branch, so mypy sees one binding each
    # (not a redefinition) across the uid-bound fast path and the ordinary
    # name-resolution path below -- both assign these, never re-annotate.
    actions: list[EntityAction]
    address_escalations: list[EscalationItem]
    hint_decisions: dict[str, tuple[str, str]]
    if uid_bound_action is not None:
        actions = [uid_bound_action]
        address_escalations = left_out_escalations(actions, uid_left_out, raw.ref)
        hint_decisions = {}
    else:
        # --- Tier 0 (person-registry consult): resolve a mention of an
        # EXISTING type: person record via the consult-only registry into a
        # HINT for the reasoning tiers, LLM-free (issue athenaeum#1866).
        #
        # Reassessed for athenaeum#1597 AC1's follow-on (tier1 restored to
        # matching persons -- DEMOTED_NAME_MATCH_TYPES removed). This step's
        # ORIGINAL rationale -- "runs before Tier 1 because Tier 1 no longer
        # matches person names at all" -- is now stale: tier1 CAN match a
        # person page again. KEPT ANYWAY, deliberately, for a measured reason,
        # not by default: on today's UNMIGRATED corpus (person pages still
        # living under wiki_root, pre-athenaeum#1247) this step and tier1 both
        # match against the SAME underlying data (a person page's `name`/
        # `aliases` fields), using the identical literal-substring mechanism
        # (:func:`athenaeum.identity_resolution.match_person_mentions` here,
        # :func:`athenaeum.tiers.tier1_programmatic_match` there), so running
        # this step first and folding its hit into a hint (rather than letting
        # tier1 re-discover the identical uid moments later) costs nothing —
        # see the filtering of `matched` immediately below, which is what keeps
        # tier1 from double-dispatching the same uid as an unconditional
        # `raw.content[:2000]` update.
        # Revisit if either changes: athenaeum#1247 relocates person pages out
        # of `wiki_root` (this step's `person_registry` root and tier1's
        # `EntityIndex` root would then diverge), or a caller ever runs the
        # entity pipeline with `person_registry=None` (this step never engages,
        # and tier1 restoration becomes the only remaining match path).
        #
        # Issue athenaeum#1866: this step used to attribute a bounded excerpt to
        # the matched page directly and RETURN — a raw file it claimed was
        # claimed whole, and no other entity that same file mentioned was ever
        # tier1/2/3-processed on that run. It now builds a HINT list and falls
        # through: the tier-2 classifier (which already reads the whole file on
        # the classify model, per issue athenaeum#1866's motivation) decides,
        # per candidate, whether the file actually asserts anything about that
        # person; tier-3 `tiers.tier3_merge` verifies and writes an affirmed
        # claim. The rest of the file is processed exactly as any other raw
        # file — no more single-entity claiming.
        # Issue athenaeum#1684: a `.jsonl` shaped as structured machine records
        # (the contact-sync `semantic.jsonl` shape that polluted 950 person
        # pages) is excluded from person hinting ENTIRELY, before
        # `match_person_mentions` ever scans its content — see
        # `athenaeum.intake.is_structured_jsonl_raw_file`'s docstring for the
        # exact shape test and its conservative failure defaults.
        # Issue athenaeum#1716 (moved, athenaeum#1866): `match_person_mentions`
        # can resolve one raw file against many person pages at once (e.g. a
        # memo naming a whole team). Two independent caps now apply, at two
        # different points in the pipeline, deliberately not conflated: this
        # block caps how many hits become CANDIDATES in the tier-2 prompt
        # (`PERSON_HINT_MAX_CANDIDATES`, larger — a candidate is cheap, just a
        # few hundred prompt tokens on a call already made); the action-building
        # step near the end of this function caps how many hint-derived ACTIONS
        # actually get built from the classifier's response
        # (`PERSON_OBSERVATION_MAX_FANOUT`, the pre-existing, narrower cap —
        # see that constant's docstring in `athenaeum.intake`). Both log
        # anything over their cap rather than dropping it silently.
        # Issue athenaeum#2653: the candidate list (literal registry hits plus
        # the owner's reserved slot) is built by ONE helper shared with the
        # batch transport -- see athenaeum.person_hints.build_person_hints.
        hint_set = build_person_hints(
            raw, _wres.store, index, person_registry, config, location=_wres.location
        )
        person_hints = hint_set.candidates
        hint_uids = hint_set.uids

        # --- Tier 1: Programmatic matching ---
        # Issue athenaeum#662: pass config so junk-name matches (here/get/main/reach/lane a
        # and operator-tuned stopwords) are filtered before they cost a tier-3 call.
        matched = tier1_programmatic_match(raw, index, config=config)
        # Issue athenaeum#1866: a uid this file's tier-0 person-registry consult
        # already turned into a hint candidate must not ALSO become a tier1
        # match — matched_names below feeds the "already matched (skip these)"
        # list tier 2 sees, and the unconditional `raw.content[:2000]` update
        # tier1 hits build near the end of this function. Both would bypass the
        # classify-then-verify path this issue exists to enforce. Dropped
        # BEFORE `matched_names` is built (not filtered out later) so neither
        # list-mode ever sees the uid.
        if hint_uids:
            _hint_shadowed = [m for m in matched if m[1] in hint_uids]
            matched = [m for m in matched if m[1] not in hint_uids]
            if _hint_shadowed:
                log.info(
                    "  T1 match dropped (issue athenaeum#1866, now a person "
                    "hint instead): %s",
                    [name for name, _uid, _fpath in _hint_shadowed],
                )
        # Issue athenaeum#2690: an owner-only bridge note may only touch the
        # owner's page, so no literal name match may reach another page.
        _owner_only = is_owner_only_raw(raw_meta)
        if _owner_only:
            matched = [m for m in matched if m[1] == hint_set.owner_uid]
        matched_names = [name for name, _, _ in matched]
        # Issue athenaeum#1184: the fan-out driver — how many existing entities this
        # ONE file's index-key hits dispatched a merge decision for. Recorded on
        # the result (not a separate return value) so every existing caller of
        # ``process_one`` keeps working unchanged.
        result.matched = len(matched)

        for name, uid_or_name, fpath in matched:
            log.info("  T1 match: %s → %s", name, fpath.name)

        if dry_run:
            log.info(
                "  [DRY RUN] T1 matched %d, skipped %d — LLM tiers skipped",
                len(matched),
                len(result.skipped),
            )
            log.info(
                "  [DRY RUN] Raw content preview: %s", raw.content[:120].replace("\n", " ")
            )
            return result

        # Deterministic self-resolving-document guard (issue athenaeum#300 follow-up,
        # athenaeum#304): flag embedded self-confirmation claims BEFORE any LLM stage
        # sees the text, so the untrusted-data boundary doesn't depend on the
        # model choosing to notice the claim itself. Mutates only this
        # in-memory RawFile's cached content, not the raw file on disk, so
        # each future run re-reads the real, unflagged raw file — but the
        # flagged text DOES persist downstream into this run's wiki writes
        # (Tier 2's own observations, and the raw.content[:2000] fallback
        # below), by design: the warning is meant to survive into whatever
        # Tier 3 sees, not just the classify prompt.
        raw._content = flag_self_resolving_claims(raw.content)

        # --- Tier 2: Classification ---
        # athenaeum#472: thread a stats object so a response that drops all entities on
        # unparseable JSON (even after the repair pass + one retry) is counted and
        # surfaced in the run summary instead of vanishing into a warning log.
        t2_stats = Tier2ParseStats()
        assert client is not None, "client required for non-dry-run"
        _fill_before = getattr(index.name_vectors, "fill_seconds", 0.0)
        if before_classify is not None:
            before_classify()
        classified = tier2_classify(
            raw,
            matched_names,
            valid_types,
            valid_tags,
            valid_access,
            client,
            store=_wres.store,
            location=_wres.location,
            usage=usage,
            config=config,
            stats=t2_stats,
            person_candidates=person_hints or None,
            relevance_policy=relevance_policy,
        )
        result.degraded += t2_stats.degraded
        result.truncated += t2_stats.truncated  # issue athenaeum#476
        late_left: dict[str, list[tuple[int, str]]] = {}
        if hint_set.candidates and not (t2_stats.degraded or t2_stats.truncated):
            # athenaeum#4303: the classifier read only the start of a long note.
            late_stats = Tier2ParseStats()
            late, late_left = late_person_claims(
                raw,
                hint_set.candidates,
                person_aliases(person_registry, hint_set.uids),
                matched_names,
                valid_types,
                valid_tags,
                valid_access,
                client,
                store=_wres.store,
                location=_wres.location,
                usage=usage,
                config=config,
                stats=late_stats,
                relevance_policy=relevance_policy,
            )
            classified = join_claims(classified, late)
            result.degraded += late_stats.degraded
            result.truncated += late_stats.truncated
            t2_stats.degraded += late_stats.degraded
            t2_stats.truncated += late_stats.truncated
            t2_stats.unwritten.extend(late_stats.unwritten)
            t2_stats.hint_drops.update(late_stats.hint_drops)
        if t2_stats.degraded or t2_stats.truncated:
            # athenaeum#4292: what the note said is unknown, so it is kept. The
            # failure count and back-off bound how often it is paid for again.
            raise UnreadableClassificationError(t2_stats.degraded, t2_stats.truncated)
        log.info("  T2 classified %d new entities", len(classified))
        if _owner_only:
            # Issue athenaeum#2690: deterministic owner-only scope, before tier 3.
            classified = restrict_to_owner(classified, hint_set.owner_uid, raw.ref)
        # Issue athenaeum#1866: one decision per hinted candidate, defaulting to
        # "the classifier never asserted anything about this person" — every
        # branch below (a dropped item, a fan-out-capped action, a write-merge
        # verdict) OVERWRITES this default; a candidate that never appears in
        # any of them genuinely was not asserted.
        hint_decisions = {uid: ("classify", "not_asserted") for uid in hint_uids}
        for _uid, _reason in t2_stats.hint_drops.items():
            hint_decisions[_uid] = ("classify", _reason)

        # Enforce the sticky intake access (issue athenaeum#320 §5) on every NEW entity the
        # LLM created from this raw: the screener's label is authoritative and is
        # never downgraded — take the more restrictive of (raw label, LLM guess).
        # Scoped to new entities only; a merge into a pre-existing page (below) does
        # not relabel that page from this one raw file.
        if sticky_access:
            from athenaeum.screening import more_restrictive

            for c in classified:
                c.access = more_restrictive(c.access, sticky_access)

        # Issue athenaeum#680: a candidate whose name is a filename/path (a code artifact)
        # must NOT become a wiki entity — the repo is the source of truth for its own
        # code, so a memory of it is stale by construction and costs a session to
        # disprove. Drop it AT CREATION, before the tier-3 create call (complementary
        # to, and no change to, athenaeum#662's read-side stopword gate).
        classified, _dropped_code = partition_code_artifact_classifications(
            classified, config
        )
        for _name in _dropped_code:
            log.info("  T3 create skipped (issue athenaeum#680, code artifact): %s", _name)

        # Issue athenaeum#1126: a candidate whose name is a bare email address must
        # not become a NEW entity named after that address — resolve it to the
        # entity that owns the address (via the sanctioned recall reverse lookup)
        # or decline it loudly rather than mint an orphan address-named page.
        # excluded_index is the run's shared ExcludedRecordIndex
        # (athenaeum#883, athenaeum#1124) so the O(corpus) contacts scan is paid
        # once, not per address. entity_index=index (athenaeum#2180) is this
        # run's own EntityIndex — already kept coherent with every create via
        # `index.register()` below and already threaded to the sibling
        # pii_attribution calls in this same scope — so a candidate's
        # uid->page lookup reuses it instead of a fresh full scan per
        # candidate. See docs/design/librarian-email-gate-index-coherence.md.
        address_outcome = resolve_address_named_classifications(
            classified,
            store=_wres.store,
            location=_wres.location,
            config=config,
            excluded_index=excluded_index,
            entity_index=index,
        )
        classified = address_outcome.kept
        for _address, _uid, _display_name in address_outcome.resolved:
            log.info(
                "%s: address=%s uid=%s name=%r",
                TIER2_ADDRESS_RESOLVED_MARKER,
                _address,
                _uid,
                _display_name,
            )
        address_escalations = []
        for _ref_name, _reason in address_outcome.declined:
            log.warning(
                "%s: ref=%s address=%s reason=%s",
                TIER2_ADDRESS_UNRESOLVED_MARKER,
                raw.ref,
                _ref_name,
                _reason,
            )
            address_escalations.append(
                EscalationItem(
                    raw_ref=raw.ref,
                    entity_name=_ref_name,
                    conflict_type="classification_failed",
                    description=(
                        f"This statement's subject ({_ref_name!r}) is an email "
                        "address that resolves to no known entity (reason: "
                        f"{_reason}); no address-named page was created "
                        "(athenaeum#1126). The statement text follows so the "
                        f"fact is not lost:\n\n{parked(raw.content, raw.ref)}"
                    ),
                )
            )

        # Issue athenaeum#1173: create-path name gate. Sits immediately after the
        # athenaeum#1126 address gate above (same "kept" chaining) and BEFORE
        # actions are built — a rejected/escalated name never reaches a tier-3
        # create action. See gate_create_name_classifications' docstring.
        # Issue athenaeum#1170: `index` (already a local parameter here) is threaded
        # through so a colliding create disambiguates against — or escalates
        # for — the existing page instead of minting a duplicate.
        # Issue athenaeum#1615: thread the same tier-2 client through so a missed
        # exact-name lookup falls back to the meaning-based (embedding + tier-2
        # confirmation) resolver instead of creating unconditionally.
        # Issue athenaeum#1657: thread this raw file's own tier-1 matches so a
        # create whose name is a name-structure variant of one of them reaches
        # the fold/mint model decision instead of minting unconditionally.
        name_gate_outcome = gate_create_name_classifications(
            classified,
            raw.ref,
            raw.content,
            config,
            index=index,
            client=client,
            usage=usage,
            tier1_matched_entities=matched,
            variant_candidate_builder=collect_create_name_variant_candidates,
        )
        classified = name_gate_outcome.kept
        address_escalations.extend(name_gate_outcome.escalations)
        # athenaeum#4190: embedding the page names is work for every file, so it
        # is left out of this file's own time limit.
        if started_at_file is not None:
            started_at_file += (
                getattr(index.name_vectors, "fill_seconds", 0.0) - _fill_before
            )

        # Issue athenaeum#2647: the relevance policy's post-classify gate -- the
        # SAME ``gate_classified_entities`` call sits in
        # ``batch.process_batch_run``. A confident ``never`` match is dropped;
        # an unsure one escalates to the reasoning tier and, if that is
        # unsure too, is dropped (never held). ``None``/empty policy: no-op.
        _rel_jsonl = raw.path.suffix.lower() == ".jsonl"
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            _rel_outcome = gate_classified_entities(
                classified,
                relevance_policy,
                raw_ref=raw.ref,
                raw_content=raw.content,
                jsonl=_rel_jsonl,
                client=client,
                usage=usage,
                config=config,
                discarded=_discarded_types,
            )
            classified = _rel_outcome.kept
            result.relevance_drops.extend(_rel_outcome.drops)
            for _rd in _rel_outcome.drops:
                if _rd.existing_uid in hint_decisions:
                    hint_decisions[_rd.existing_uid] = ("classify", "dropped")

        # Build actions
        actions = []
        # Issue athenaeum#1866: hint-derived actions (a candidate the tier-2
        # classifier affirmed a claim for) are capped SEPARATELY from ordinary
        # classify/tier1 actions, at the pre-existing, narrower
        # `PERSON_OBSERVATION_MAX_FANOUT` — see that constant's docstring in
        # `athenaeum.intake` for why this cap moved here rather than being
        # removed.
        # Issue athenaeum#2653: the owner's claim is exempt from that cap.
        _claimed = list(classified)
        classified, _capped_uids = cap_hint_claims(
            classified, hint_set.owner_uid, raw.ref, cap=hint_claim_cap(raw.content)
        )
        address_escalations.extend(capped_claim_escalations(_claimed, classified, raw.ref))
        address_escalations.extend(
            unwritten_claim_escalation(name, raw.ref, why, text.strip() or raw.content)
            for name, text, why in t2_stats.unwritten
        )
        for _capped_uid in _capped_uids:
            hint_decisions[_capped_uid] = ("classify", "dropped")
        for c in classified:
            if c.from_person_hint:
                actions.append(build_hint_action(c))
                continue
            actions.append(
                EntityAction(
                    kind="create" if c.is_new else "update",
                    name=c.name,
                    entity_type=c.entity_type if c.is_new else "",
                    tags=c.tags if c.is_new else [],
                    access=c.access if c.is_new else "",
                    existing_uid=c.existing_uid,
                    observations=c.observations or raw.content[:2000],
                )
            )

        # Every match is an update, a page with no uid included: one that cannot
        # be told apart is escalated, never dropped (athenaeum#4282).
        left_out: dict[str, list[tuple[int, str]]] = {}
        _firsts = first_names(matched, index)
        for name, uid_or_name, _fpath in matched:
            excerpt, left_out[name] = note_excerpt(
                raw.content, name, first_name=_firsts.get(name, "")
            )
            actions.append(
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

        if not _owner_only:
            actions.extend(past_cap_updates(actions, hint_set.past_cap))

        # Issue athenaeum#2647: a fact landing on an EXISTING page is judged by
        # that page's own type/tags/uid -- the Tier-3 relevance gate, shared
        # with ``batch.process_batch_run`` and run before any Tier-3 call.
        if (relevance_policy is not None and relevance_policy.rules) or _discarded_types:
            actions, _rel_update_drops = gate_update_actions(
                actions,
                relevance_policy,
                index=index,
                raw_content=raw.content,
                jsonl=_rel_jsonl,
                raw_ref=raw.ref,
                discarded=_discarded_types,
            )
            result.relevance_drops.extend(_rel_update_drops)
            for _rd in _rel_update_drops:
                if _rd.existing_uid in hint_decisions:
                    hint_decisions[_rd.existing_uid] = ("classify", "dropped")

        # athenaeum#4307: after the relevance gate, so what it drops is not asked about.
        actions, unchecked = hold_past_cap(
            actions,
            raw.content,
            hint_set.past_cap,
            person_aliases(
                person_registry, [*hint_set.uids, *(uid for uid, _name in hint_set.past_cap)]
            ),
            [c["name"] for c in hint_set.candidates],
        )
        address_escalations.extend(
            left_out_escalations(actions, left_out, raw.ref, late_left, unchecked)
        )

        if not actions:
            log.info("  No actions needed for %s", raw.ref)
            # Issue athenaeum#1866: no hint-derived action was built at all (every
            # hinted candidate is either unasserted or was dropped at classify
            # time), so `hint_decisions` is already final — no write-merge stage
            # runs on this early-return path.
            result.person_hint_decisions = sorted(
                (uid, tier, verdict) for uid, (tier, verdict) in hint_decisions.items()
            )
            if address_escalations or incoming_handles:
                # Issue athenaeum#1126: the raw file is unlinked after this run
                # regardless of outcome (below, on the write path) — if the ONLY
                # classification for this file was a declined address, the
                # early return above would otherwise destroy the fact silently.
                # Flush the escalation(s) through the same write/escalate seam
                # the normal completion path uses.
                #
                # Issue athenaeum#1109: also reached (with `address_escalations` possibly
                # empty) when this raw carries populated source handles but Tier
                # 1/2 found NO action to take for it at all — the most direct
                # form of "these handles are about to be silently dropped".
                # `_apply_tier3_results` raises before this would otherwise be a
                # silent no-op return.
                _apply_tier3_results(
                    result,
                    new_entities=[],
                    pending_updates=[],
                    updated_uids=[],
                    escalations=address_escalations,
                    store=store,
                    wiki_location=wiki_location,
                    index=index,
                    config=config,
                    incoming_handles=incoming_handles,
                    raw=raw,
                    excluded_index=excluded_index,
                )
            return result

    # --- Tier 3: LLM-call phase (issue athenaeum#898: writes NOTHING yet) ---
    # Issue athenaeum#994: the per-file LLM-call / wall-clock bound is now
    # checked INCREMENTALLY, inside tier3_derive_actions itself, after each
    # entity action — not once here, after the whole file's actions have
    # all already run. A trip raises RawFileOverBudgetError carrying
    # whatever completed before the bound tripped (see that exception's
    # docstring); caught below, that partial progress is written durably
    # before re-raising, rather than discarded.
    assert effective_write_client is not None, "write client required for non-dry-run"
    # Issue athenaeum#1866: snapshot BEFORE the call — `usage.person_hint_decisions`
    # is a run-wide accumulator (mirrors `usage.api_calls`'s own
    # `calls_before_file` snapshot immediately below), not per-file, so only
    # entries appended from THIS index onward belong to this file's hints.
    _hint_decisions_before = len(usage.person_hint_decisions) if usage is not None else 0
    # Issue athenaeum#2216: one AttributionContext per raw file, reusing the
    # EntityIndex/ExcludedRecordIndex this call already has in hand (no
    # second O(corpus) scan) — the same sharing build_attribution_context's
    # own docstring documents. Without this, a plain synchronous run never
    # reaches the prose-compile scrub at all, since tier3_derive_actions
    # (and tier3_create/tier3_merge below it) only scrub when given a real
    # context.
    step = phase_clock()
    attribution_context = pii_attribution.build_attribution_context(
        store,
        config,
        excluded_index=excluded_index,
        entity_index=index,
    )
    _log_slow_step("entity/attribution-context", step)
    try:
        new_entities, pending_updates, updated_uids, escalations = tier3_derive_actions(
            raw,
            actions,
            index,
            _wres.store,
            effective_write_client,
            location=_wres.location,
            usage=usage,
            config=config,
            attribution_context=attribution_context,
            max_api_calls_for_file=max_api_calls_for_file,
            max_runtime_for_file=max_runtime_for_file,
            calls_before_file=calls_before_file,
            started_at_file=started_at_file,
            audit_hook=audit_hook,
        )
    except RawFileOverBudgetError as exc:
        # Issue athenaeum#994: land the partial progress BEFORE propagating
        # the error, so the entity loop's over-bound handling (which never
        # unlinks the raw file and records a quarantine-ledger violation,
        # unchanged from athenaeum#898) sits on top of durable partial work
        # instead of discarding it. Mirrors the full-completion write path
        # below exactly, applied to the exception's partial payload instead
        # of a clean return.
        #
        # Issue athenaeum#1109: `incoming_handles` is deliberately NOT passed here
        # (left at its default, `None`). This is athenaeum#994's partial-progress
        # path — the whole point is that already-computed work lands durably
        # no matter what. Refusing this write over a handle-placement miss
        # would risk losing legitimate partial progress the budget trip cut
        # short before it got there. The over-budget/quarantine-ledger path
        # (unchanged) still flags this file, so it is retried next run.
        _apply_tier3_results(
            result,
            new_entities=exc.new_entities,
            pending_updates=exc.pending_updates,
            updated_uids=exc.updated_uids,
            escalations=address_escalations + exc.escalations,
            store=store,
            wiki_location=wiki_location,
            index=index,
            config=config,
            raw=raw,
            excluded_index=excluded_index,
        )
        raise

    # Issue athenaeum#1866: fold in the write-merge stage's own verdicts —
    # `tiers.tier3_merge`/`tiers.parse_merge_ops_response` append directly
    # to `usage.person_hint_decisions` for every hint-derived action this
    # file's tier3_derive_actions call just ran, mirroring the
    # `citation_only_merges`/`full_merges` out-param convention. These
    # OVERWRITE the "classify" default recorded above — a candidate that
    # reached write-merge has a more specific, final verdict than
    # "not_asserted".
    if usage is not None:
        for _uid, _tier, _verdict in usage.person_hint_decisions[_hint_decisions_before:]:
            if _uid in hint_decisions:
                hint_decisions[_uid] = (_tier, _verdict)
    result.person_hint_decisions = sorted(
        (uid, tier, verdict) for uid, (tier, verdict) in hint_decisions.items()
    )

    # All LLM calls succeeded AND this file is within its per-file budget.
    _apply_tier3_results(
        result,
        new_entities=new_entities,
        pending_updates=pending_updates,
        updated_uids=updated_uids,
        escalations=address_escalations + escalations,
        store=store,
        wiki_location=wiki_location,
        index=index,
        config=config,
        incoming_handles=incoming_handles,
        raw=raw,
        excluded_index=excluded_index,
    )
    return result


def _write_cluster_report_and_prune(
    clusters: list,
    output_path: Path,
    store: _storage.StorageFacade,
    resolved_config: dict[str, object] | None,
) -> None:
    """Write *clusters* to the canonical report and prune old rotations (athenaeum#311)."""
    knowledge_root = _root_arg(store, "knowledge_root")
    from athenaeum.store_decisions import open_store_scope

    # The report write and the rotation prune are gated by the open store (athenaeum#3863).
    with open_store_scope(knowledge_root, resolved_config):
        canonical, timestamped = write_cluster_report(clusters, output_path)
        log.info(
            "cluster report written: %s (rotated copy: %s)",
            canonical,
            timestamped,
        )
        if timestamped is not None:
            retention = resolve_rotation_retention(
                store, config=resolved_config
            )
            try:
                pruned = prune_cluster_rotations(output_path, keep=retention)
                if pruned:
                    log.info(
                        "pruned %d old cluster rotation(s) (retention=%d)",
                        len(pruned),
                        retention,
                    )
            except Exception as exc:  # noqa: BLE001 — rotation prune is non-fatal
                log.warning("cluster rotation prune failed (non-fatal): %s", exc)


def _run_cluster_pass(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    changed_paths: set[Path] | None = None,
    out_embedder_counts: dict[str, int] | None = None,
) -> set[str] | None:
    """Cluster discovered auto-memory files and write the JSONL report.

    Reuses the recall-index chromadb collection via
    :class:`athenaeum.search.VectorBackend`; falls back to a hashing-
    trick vector if the index is unavailable.

    ``out_embedder_counts`` (issue athenaeum#1279) is threaded straight through to
    every :func:`athenaeum.clusters.cluster_auto_memory_files` call this
    function makes (whole-corpus and, via :func:`_delta_cluster_pass`, the
    delta pool) — see that function's own ``out_embedder_counts`` docstring.
    ``None`` (the default) skips it entirely.

    Returns:
        - ``None`` in the whole-corpus mode (the merge pass should recompile
          every cluster), including the dry-run, empty-input, and
          no-extra-roots short circuits, AND every delta fallback (D1-D3/D2).
        - ``set[str]`` when the delta path (issue athenaeum#370 PR2) engaged: the NEW
          cluster ids that were (re)clustered and written this pass, so the
          merge pass can recompile ONLY those and leave every unaffected
          ``wiki/auto-*.md`` untouched.

    ``changed_paths`` (issue athenaeum#370 PR2) is the set of absolute auto-memory paths
    that changed this run. When provided AND delta is viable, only those files
    and their affected clusters are re-clustered + spliced into the existing
    report. ``None`` (the default) preserves the whole-corpus behaviour
    byte-for-byte.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    if not auto_memory_files:
        return None

    resolved_config = config if config is not None else load_config(knowledge_root)
    indexed_roots = resolve_extra_intake_roots(knowledge_root, config=resolved_config)
    if not indexed_roots:
        log.info("cluster pass: no extra intake roots configured — skipping")
        return None

    threshold = resolve_cluster_threshold(
        store, config=resolved_config
    )

    # Issue athenaeum#370: a dry-run must not cluster at all — ``cluster_auto_memory_files``
    # opens the chromadb collection (loading ONNX) to fetch embeddings. Return
    # BEFORE that call so a dry-run stays a cheap preview even if some other
    # caller reaches this pass under dry_run (defense-in-depth: ``run()`` also
    # guards the call site, and ``ingest(dry_run=True)`` no longer invokes run).
    if dry_run:
        log.info(
            "  [DRY RUN] cluster pass: %d auto-memory file(s) — skipping "
            "clustering (no chromadb/model load)",
            len(auto_memory_files),
        )
        return None

    cache_dir = _resolve_cache_dir_config()
    output_path = resolve_cluster_output_path(
        store, config=resolved_config
    )

    # Issue athenaeum#370 PR2: delta-scoped cluster pass. Only reachable when a caller
    # threads ``changed_paths`` (ingest / session_end); the nightly ``run``
    # never does, so it always takes the whole-corpus path below. An EMPTY set
    # is a valid delta ("no auto-memory changed this run") — distinct from
    # ``None`` (whole-corpus) — and resolves to a no-op merge that rewrites
    # nothing, so an entity-only ingest never churns the auto-memory wiki.
    if changed_paths is not None:
        affected_ids = _delta_cluster_pass(
            auto_memory_files,
            changed_paths,
            output_path,
            indexed_roots=indexed_roots,
            cache_dir=cache_dir,
            threshold=threshold,
            store=store,
            resolved_config=resolved_config,
            out_embedder_counts=out_embedder_counts,
        )
        if affected_ids is not None:
            return affected_ids
        # else: a fallback trigger fired (already logged) — fall through to the
        # whole-corpus compile below, which is always correct.

    clusters = cluster_auto_memory_files(
        auto_memory_files,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        out_embedder_counts=out_embedder_counts,
    )

    log.info(
        "cluster pass: %d auto-memory file(s) → %d cluster(s) at cos>=%.2f",
        len(auto_memory_files),
        len(clusters),
        threshold,
    )

    _write_cluster_report_and_prune(
        clusters, output_path, store, resolved_config
    )
    return None


def _delta_cluster_pass(
    auto_memory_files: list[AutoMemoryFile],
    changed_paths: set[Path],
    output_path: Path,
    *,
    indexed_roots: list[Path],
    cache_dir: Path,
    threshold: float,
    store: _storage.StorageFacade | None = None,
    resolved_config: dict[str, object] | None,
    out_embedder_counts: dict[str, int] | None = None,
) -> set[str] | None:
    """Delta-scoped cluster pass (issue athenaeum#370 PR2). ``None`` = fall back to full.

    Reads the prior cluster report, computes the affected scope, re-clusters
    only the affected pool, splices the result back into the report, and returns
    the NEW cluster ids for the merge pass to recompile. Any fallback trigger
    (D1-D3/D2) returns ``None`` after logging its reason.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    prior_rows = read_cluster_rows(output_path)
    scope = compute_affected_clusters(
        changed_paths,
        prior_rows,
        auto_memory_files,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        max_affected_clusters=resolve_delta_max_affected_clusters(resolved_config),
        max_affected_members=resolve_delta_max_affected_members(resolved_config),
    )
    if scope is None:
        return None

    new_partial = cluster_auto_memory_files(
        scope.pool,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        out_embedder_counts=out_embedder_counts,
    )
    spliced = splice_cluster_report(prior_rows, scope.affected_ids, new_partial)

    # Issue athenaeum#681: complete-linkage formation splits a re-clustered pool into
    # several cliques, most of which are byte-identical to their prior rows
    # (a change usually re-partitions only one corner of a component). The
    # merge pass rewrites the wiki entry for every cluster id we return here,
    # so returning the WHOLE pool would churn untouched entries (new mtime,
    # identical bytes) — diverging from a full run, which only rewrites what
    # actually changed. Return exactly the cliques that are genuinely new /
    # re-partitioned (a content-addressed id absent from the prior report) OR
    # whose membership is unchanged but contains a file whose body changed
    # (same path-derived id, new content). Everything else is left untouched.
    prior_ids = {str(row.get("cluster_id", "")) for row in prior_rows}
    changed_relpaths = {_relpath_for(p, indexed_roots) for p in changed_paths}
    recompile_ids = {
        c.cluster_id
        for c in new_partial
        if c.cluster_id not in prior_ids
        or any(mp in changed_relpaths for mp in c.member_paths)
    }

    log.info(
        "delta cluster pass: %d changed file(s), %d pooled member(s) → "
        "%d affected cluster(s) re-clustered, %d changed clique(s) to recompile; "
        "%d total cluster(s) in report",
        len(changed_paths),
        len(scope.pool),
        len(new_partial),
        len(recompile_ids),
        len(spliced),
    )
    _write_cluster_report_and_prune(
        spliced, output_path, store, resolved_config
    )
    return recompile_ids


def _delta_slug_collision(
    store: _storage.StorageFacade,
    config: dict[str, object] | None,
    affected_ids: set[str],
) -> bool:
    """F6 guard: does any affected cluster's slug collide run-globally?

    A full merge resolves topic-slug collisions run-globally — the first row (in
    report order) with a given base slug keeps it, later ones are suffixed. A
    delta merge only writes the affected subset, so if an affected entry's
    derived base slug also belongs to ANOTHER corpus cluster (affected or not),
    a subset merge could assign a different final slug than the whole-corpus
    merge would. Detecting that here lets :func:`run` fall back to a full
    whole-corpus compile (always correct) rather than risk a divergent slug.
    ``derive_topic_slug`` is pure over ``member_paths`` + ``cluster_id``, so this
    reads the (already spliced) report and needs no re-clustering.
    """
    output_path = resolve_cluster_output_path(
        store, config=config
    )
    rows = read_cluster_rows(output_path)
    slug_to_ids: dict[str, set[str]] = {}
    for row in rows:
        cid = str(row.get("cluster_id", ""))
        member_paths = [str(m) for m in row.get("member_paths", [])]
        slug = derive_topic_slug(member_paths, cid)
        slug_to_ids.setdefault(slug, set()).add(cid)
    for ids in slug_to_ids.values():
        if len(ids) > 1 and ids & affected_ids:
            return True
    return False


def _compile_auto_memory(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    dry_run: bool,
    client: Any,
    changed_paths: set[Path] | None,
    deadline: float | None = None,
    full_compile_due: bool = False,
    out_delta_taken: dict[str, bool] | None = None,
    out_merge_stats: dict | None = None,
    out_embedder_counts: dict[str, int] | None = None,
) -> list:
    """Cluster (C2) + merge (C3) the auto-memory corpus. Returns the entries.

    ``client`` decides the delta posture only: a ``None`` client is the
    deterministic path, a live one the live-client delta path (below). Issue
    athenaeum#1256 retired C4, so this pass no longer forwards a per-knob
    client, a token-usage accumulator, an API-call budget or a heartbeat to
    :func:`athenaeum.merge.merge_clusters_to_wiki` — that pass makes no LLM
    call and accepts none of them.

    Issue athenaeum#370 PR2: this is the single choke point for the delta-scoped compile,
    extracted from :func:`run` so the equivalence test can drive the EXACT
    orchestration on the deterministic ``client=None`` path (run's own
    pre-flight refuses a keyless ``api``-provider full pipeline, so the test
    cannot reach this logic through run()).

    Delta cadence contract (issue athenaeum#463, slice D of athenaeum#460, supersedes the
    original athenaeum#370 PR2 D5 fallback): the deterministic ``client is None`` path
    (session_end / ingest tier0, no LLM) is always delta-eligible
    (athenaeum#2461 — the ``librarian.delta.enabled`` off switch was removed).
    The nightly LLM run — a live client — is ALSO always delta-eligible
    (athenaeum#2461 removed ``librarian.delta.live_client`` too), gated only
    by ``not full_compile_due``. ``full_compile_due`` is ``True`` when the
    periodic whole-corpus
    reconciliation cadence (:func:`athenaeum.config.
    resolve_full_compile_every_days`, default every 7 days — see :func:`run`'s
    ``full_compile_due`` computation) is due, or when the caller forces it
    (``--full-compile`` / ``full_compile=True``). This periodic full compile is
    the corpus-consistency backstop for the live-client delta path: it is the
    ONLY mechanism that re-enters TTL-decayed (athenaeum#251) auto ``not_a_conflict``
    suppressions and reconciles any drift a scoped delta merge could not see
    (the cross-scope contradiction sweep, run-global slug resolution, etc.).
    Issue athenaeum#251 TTL expiry does NOT, by itself, force affected-cluster
    re-detection on an otherwise-eligible delta night — only the scheduled
    full-compile reconciliation does. All existing delta fallbacks (F6 slug
    collision, the D2 affected-cluster/member caps inside
    :func:`_run_cluster_pass`, the empty-delta no-op) are unchanged and still
    apply on the live-client delta path exactly as they do on the deterministic
    path — any uncertainty in the delta closure still falls back to a full
    whole-corpus compile. All new params default to the whole-corpus
    behaviour, so a call with ``changed_paths=None`` (or
    ``full_compile_due=False`` with no live client) is byte-identical to the
    pre-athenaeum#370 pipeline.

    ``out_delta_taken`` (issue athenaeum#463) is an optional mutable out-param
    (mirrors :func:`_raw_hash_snapshot`'s ``out_stats`` convention): when
    given, this function sets ``out_delta_taken["taken"]`` to whether the
    merge that just ran was ACTUALLY delta-scoped (``only_cluster_ids is not
    None`` at the merge call site) rather than whole-corpus. This is the one
    reliable signal for "whole-corpus ran" — it reflects every fallback
    (ineligible gate, D1-D3 inside :func:`_run_cluster_pass`, F6 slug
    collision) uniformly, unlike re-deriving it from the input arguments.
    ``run()`` uses it to decide whether to reset the full-compile cadence
    stamp. ``None`` (the default) skips the out-param write entirely.

    ``out_merge_stats`` (issue athenaeum#464, slice E of athenaeum#460) is threaded straight
    through as :func:`athenaeum.merge.merge_clusters_to_wiki`'s ``out_stats``
    out-param, so the caller gets the detector/resolver call-count breakdown
    (``haiku_calls``, ``resolve_calls``, ``chunks_run``,
    ``pairs_added_via_similarity``, ``entries_merged``,
    ``escalations_written``) without recomputing it. ``None`` (the default)
    skips the out-param write entirely.

    ``out_embedder_counts`` (issue athenaeum#1279) is threaded straight through to
    :func:`_run_cluster_pass` (see its own docstring) — a per-file
    ``{EMBEDDER_*: count}`` tally of this run's cluster-pass embedding
    resolution. On the F6 slug-collision fallback below, the dict is
    CLEARED before the whole-corpus re-run: that re-run supersedes the
    discarded delta attempt's clustering entirely, so counting both would
    double-count the same files. ``None`` (the default) skips it entirely.

    """
    knowledge_root = _root_arg(store, "knowledge_root")
    live_delta_enabled = not full_compile_due
    delta_eligible = (
        not dry_run
        and changed_paths is not None
        and (client is None or live_delta_enabled)
    )
    if changed_paths is not None and not delta_eligible and not dry_run:
        if client is not None and full_compile_due:
            log.info(
                "delta: periodic full-compile reconciliation due "
                "(librarian.full_compile_every_days) — whole-corpus compile"
            )

    only_cluster_ids = _run_cluster_pass(
        auto_memory_files,
        store,
        config=config,
        dry_run=dry_run,
        changed_paths=changed_paths if delta_eligible else None,
        out_embedder_counts=out_embedder_counts,
    )

    # F6: run-global slug-collision guard. If any affected entry's slug would
    # collide with another corpus entry, a subset merge could assign a different
    # final slug than the whole-corpus merge — fall back to a full compile, which
    # resolves the collision deterministically.
    if only_cluster_ids is not None and _delta_slug_collision(
        store, config, only_cluster_ids
    ):
        log.warning(
            "delta: affected slug collides run-globally (F6) — re-running "
            "whole-corpus cluster + merge"
        )
        if out_embedder_counts is not None:
            # Issue athenaeum#1279: the discarded delta attempt's tally must not
            # survive into the whole-corpus re-run's total — see this
            # function's own out_embedder_counts docstring above.
            out_embedder_counts.clear()
        _run_cluster_pass(
            auto_memory_files,
            store,
            config=config,
            dry_run=dry_run,
            out_embedder_counts=out_embedder_counts,
        )
        only_cluster_ids = None

    # Issue athenaeum#463: report whether this compile actually took the delta path
    # (reflects every fallback uniformly — see the ``out_delta_taken`` docstring
    # above) BEFORE the merge call, since ``only_cluster_ids`` is fully settled
    # here.
    if out_delta_taken is not None:
        out_delta_taken["taken"] = only_cluster_ids is not None

    # C3: merge clusters into canonical wiki/auto-*.md entries. Issue
    # athenaeum#1256 retired C4, so this pass makes no LLM call of its own and
    # takes no client, usage, call-budget or heartbeat argument any more.
    # When ``only_cluster_ids`` is set (delta path), only the affected entries
    # are merged + written; every unaffected wiki page is left untouched.
    from athenaeum.store_decisions import open_store_scope

    # The merged pages are gated by the open store (athenaeum#3861); a dry run writes
    # nothing, so it opens nothing.
    with contextlib.nullcontext() if dry_run else open_store_scope(knowledge_root, config):
        return merge_clusters_to_wiki(
            store,
            auto_memory_files=auto_memory_files,
            config=config,
            dry_run=dry_run,
            only_cluster_ids=only_cluster_ids,
            deadline=deadline,
            out_stats=out_merge_stats,
        )


def _run_retire(
    merged_entries: list,
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    dry_run: bool,
    projects_root: Path | None,
    live_session_guard: bool | None = None,
):
    """Run the move-then-retire pass (issue athenaeum#261) over the merged entries.

    Thin wrapper around :func:`athenaeum.retire.run_retire_pass` so the run
    loop stays readable. Lazy-imports ``retire`` to avoid a hard import cycle
    (retire imports merge, not librarian). A retire hiccup must never abort the
    nightly compile — the held raw simply stays in the queue for the next run —
    so the exception is caught, but it is logged at ERROR with the traceback
    (Quine C1) so a persistently-failing retire is visible to monitoring rather
    than buried in a WARNING. Returns the :class:`RetireReport` on success, or
    ``None`` when the pass raised.

    ``live_session_guard`` (issue athenaeum#1728) is the CLI ``--no-live-session-guard``
    / yaml ``librarian.live_session_guard`` override, threaded straight
    through to :func:`~athenaeum.retire.run_retire_pass` -- ``None`` resolves
    there via config (default on).
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    from athenaeum.retire import run_retire_pass
    from athenaeum.store_decisions import open_store_scope

    try:
        # The pass's deletes, index sweep and page writes are gated by the open store
        # (athenaeum#3859); its undo copies reuse that store rather than opening a second.
        with open_store_scope(knowledge_root, config):
            # The store this scope opened: facade_for returns the newest live store on
            # the root, so the pass reuses it rather than opening a second
            # (athenaeum#3919).
            return run_retire_pass(
                merged_entries,
                _storage.facade_for(knowledge_root, config),
                config=config,
                dry_run=dry_run,
                projects_root=projects_root,
                live_session_guard=live_session_guard,
            )
    except Exception:
        log.exception(
            "retire pass failed; leaving raw intake in place (nothing retired)"
        )
        return None


def _run_reresolve_pass(
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    client: LLMBackend | None,
    usage: TokenUsage | None = None,
) -> int:
    """Re-resolve open, proposal-less pending questions (issue athenaeum#188).

    Thin wrapper around :func:`athenaeum.tiers.reresolve_open_questions` so the
    nightly librarian self-heals transient cap-hit / offline escalations on a
    later, budgeted run. No-op (returns 0) when the pending file is absent or
    when ``client`` is ``None`` (offline → leave blocks raw, re-resolvable).
    Failures are swallowed: a re-resolve hiccup must never block the run.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    from athenaeum.tiers import reresolve_open_questions

    pending_path = knowledge_root / "wiki" / "_pending_questions.md"
    if not _path_exists(pending_path):
        return 0
    try:
        return reresolve_open_questions(
            pending_path, store=store, client=client, config=config, usage=usage
        )
    except Exception as exc:  # noqa: BLE001 — heal pass must not fail the run
        log.warning("reresolve pass failed (%s); leaving questions untouched", exc)
        return 0


def librarian_max_api_calls(config: dict[str, object] | None = None) -> int:
    """Resolve the run-level API call cap from env > config > default.

    Issue athenaeum#220. Environment override wins over the YAML setting so an
    operator can bump the cap on a single run without editing config.
    Negative or non-numeric values fall back to
    :data:`~athenaeum.config.DEFAULT_LIBRARIAN_MAX_API_CALLS`. Mirrors
    :func:`athenaeum.resolutions.resolve_max_per_run`.
    """
    return resolve_max_api_calls(config)


def librarian_max_files(config: dict[str, object] | None = None) -> int:
    """Resolve the per-run intake batch size from env > config > default.

    Issue athenaeum#232. Mirrors :func:`librarian_max_api_calls` (athenaeum#220): the
    environment override wins over the YAML setting so a cron deployment
    can tune the window on a single run without editing config or the
    crontab command line. Negative or non-numeric values fall back to
    :data:`DEFAULT_MAX_FILES`.
    """
    return resolve_max_files(config)


def librarian_max_runtime(config: dict[str, object] | None = None) -> int:
    """Resolve the run-level wall-clock deadline (seconds) from env > config > default.

    Issue athenaeum#396. Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_MAX_RUNTIME`` env override wins over the YAML
    ``librarian.max_runtime`` key so a cron deployment can tune the deadline
    on a single run without editing config. The ``--max-runtime`` CLI flag
    (resolved by the caller) wins over both. Non-numeric values fall back to
    :data:`DEFAULT_MAX_RUNTIME`. Unlike the budget resolvers a non-positive
    value is a VALID explicit choice — it disables the deadline entirely
    (the escape hatch for an operator who wants an unbounded run) — so it is
    returned verbatim rather than clamped to the default.
    """
    env = os.environ.get("ATHENAEUM_MAX_RUNTIME")
    if env is not None:
        try:
            return int(env)
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("max_runtime")
            # bool is an int subclass — `max_runtime: yes` in yaml must not
            # silently become a 1-second deadline.
            if isinstance(raw, int) and not isinstance(raw, bool):
                return raw
    return DEFAULT_MAX_RUNTIME


def session_end_outer_timeout(config: dict[str, object] | None = None) -> int:
    """Resolve the SessionEnd wrapper's OUTER kill timeout (issue athenaeum#896).

    Reads ``KNOWLEDGE_REBUILD_TIMEOUT`` — the SAME env var, with the SAME
    900s default, that a deployment's SessionEnd wrapper script (not shipped
    in this repository) reads for its own
    ``timeout --signal=TERM "$REBUILD_TIMEOUT"`` wrap. That shared env var —
    not a constant duplicated in two places — is the "single definition both
    the wrapper and the derivation read": set it once and both the external
    kill and :func:`session_end_max_runtime` below move together.

    ``config`` is accepted for signature parity with the other
    ``librarian_*``/``session_end_*`` resolvers but is currently unused — the
    outer timeout has no YAML key, only the env var the wrapper also reads.
    A non-numeric env value falls back to
    :data:`DEFAULT_SESSION_END_OUTER_TIMEOUT`.
    """
    del config  # unused — see docstring
    env = os.environ.get("KNOWLEDGE_REBUILD_TIMEOUT")
    if env is not None:
        try:
            return int(env)
        except (TypeError, ValueError):
            pass
    return DEFAULT_SESSION_END_OUTER_TIMEOUT


def session_end_runtime_margin(config: dict[str, object] | None = None) -> int:
    """Resolve the margin subtracted from the outer timeout (issue athenaeum#896).

    Precedence mirrors the other resolvers:
    ``ATHENAEUM_SESSION_END_RUNTIME_MARGIN`` (env) >
    ``librarian.session_end_runtime_margin`` (yaml) >
    :data:`DEFAULT_SESSION_END_RUNTIME_MARGIN`. A negative or non-numeric
    value is rejected (falls through to the next source) — unlike
    ``max_runtime`` itself, a negative margin has no valid meaning here.
    """
    env = os.environ.get("ATHENAEUM_SESSION_END_RUNTIME_MARGIN")
    if env is not None:
        try:
            value = int(env)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("session_end_runtime_margin")
            # bool is an int subclass — `session_end_runtime_margin: yes` in
            # yaml must not silently become a 1-second margin.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return DEFAULT_SESSION_END_RUNTIME_MARGIN


def session_end_max_runtime(config: dict[str, object] | None = None) -> int:
    """Derive SessionEnd's INNER ``max_runtime`` from the OUTER kill timeout.

    Issue athenaeum#896: before this, ``cmd_session_end`` passed no ``max_runtime``,
    so the inner deadline fell through to :data:`DEFAULT_MAX_RUNTIME` (3600s)
    — four times the wrapper's 900s outer default — so the graceful-stop
    path could never win the race against the wrapper's external
    ``timeout``. This mirrors the nightly path's existing
    outer-minus-margin shape applied to the SessionEnd
    wrapper's own outer value.

    ``inner = outer - margin``, clamped so the result is ALWAYS strictly
    positive and ALWAYS strictly less than ``outer`` for every ``outer >=
    2``: a flat subtraction alone could drive the candidate to zero or
    negative when the configured outer is small (or the margin is
    oversized), so the floor falls back to half of ``outer`` (rounded down,
    minimum 1s) rather than going non-positive, and a final clamp caps the
    result at ``outer - 1``.

    A resolved ``outer < 2`` — including ``<= 0``, meaning the wrapper's own
    ``timeout`` is DISABLED (coreutils ``timeout 0`` never kills) — has no
    external race to protect against and no meaningful margin to derive
    from (no strictly-positive integer is both ``> 0`` and ``< 1``): this
    falls back to :data:`DEFAULT_MAX_RUNTIME` rather than deriving a
    near-zero deadline from a pathological configuration. Callers that need
    the invariant to hold should not configure an outer timeout below 2s —
    a realistic wrapper deadline is always far larger.

    Out of scope (issue athenaeum#896): the nightly path computes its own inner
    runtime from ITS OWN outer scheduler value and margin — untouched here.
    """
    outer = session_end_outer_timeout(config)
    if outer < 2:
        return DEFAULT_MAX_RUNTIME
    margin = session_end_runtime_margin(config)
    candidate = outer - margin
    floor = max(1, outer // 2)
    inner = candidate if candidate >= floor else floor
    return min(inner, outer - 1)


def librarian_entity_runtime_share(config: dict[str, object] | None = None) -> float:
    """Resolve the entity phase's share of ``max_runtime`` from env > config > default.

    Issue athenaeum#440. Mirrors :func:`librarian_max_runtime` (athenaeum#396) in precedence, but
    the value is a FRACTION of the run deadline rather than a duration, so the
    reserve scales automatically when an operator retunes ``max_runtime``.

    Only ``0 < share < 1`` reserves anything. Any other resolved value —
    including a non-numeric string, a bool (``entity_runtime_share: yes``
    parses as ``True``, an int subclass, and must not become a 100% share), or
    an out-of-range number — disables the reserve and is returned as ``0.0``,
    restoring the pre-athenaeum#440 behaviour where the entity phase may consume the
    entire window. That is a valid explicit choice, not an error.

    In batch mode the share stops the applying of batch results between files;
    it does not bound how many files a batch claims, which are all submitted
    together (athenaeum#4159).
    """

    def _coerce(value: object) -> float | None:
        # bool is an int subclass — reject it before the numeric check.
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else 0.0

    env = os.environ.get("ATHENAEUM_ENTITY_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict) and "entity_runtime_share" in cfg:
            resolved = _coerce(cfg.get("entity_runtime_share"))
            if resolved is not None:
                return resolved
    return DEFAULT_ENTITY_RUNTIME_SHARE


def librarian_batch_mode(config: dict[str, object] | None = None) -> bool:
    """Resolve the Batch API opt-in from env > config > default off.

    Issue athenaeum#236. Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_BATCH_MODE`` env var wins over the yaml
    ``librarian.batch_mode`` key so a cron deployment can flip the mode on
    a single run; the CLI ``--batch-mode`` flag (resolved by the caller)
    wins over both. Unrecognized env values log a warning and fall through to the yaml key;
    non-bool yaml values fall through to the default (off).
    """
    return resolve_batch_mode(config)


#: The knobs the Batch API transport actually batches (issue athenaeum#1175).
#: Determined by reading ``batch.py``, not guessed: ``process_batch_run`` calls
#: ``execute_batch(..., knob=...)`` exactly twice — ``classify`` for the tier-2
#: batch and ``write`` for the tier-3 batch. Mirrors
#: :data:`athenaeum.batch_state.KNOBS`, which names the same two for the same
#: reason. Making a THIRD knob batchable is deliberately out of scope here;
#: the point of this tuple is that a config naming any other knob is a
#: mistake the operator gets told about rather than a silent no-op.
BATCHABLE_KNOBS = ("classify", "write")


def _librarian_batch_section(config: dict[str, object] | None) -> dict[str, object]:
    """The raw ``librarian.batch`` mapping, or ``{}``.

    Under the EXISTING ``librarian:`` parent — deliberately not a new
    ``llm.batch``. Batch is a property of how the librarian run is executed,
    not of the LLM routing layer, and putting it under ``llm.`` would separate
    it from ``librarian.batch_mode``, which it must fall back to.
    """
    if not isinstance(config, dict):
        return {}
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return {}
    section = cfg.get("batch")
    return section if isinstance(section, dict) else {}


def librarian_batch_knob(
    config: dict[str, object] | None, knob: str, *, default: bool
) -> bool:
    """Whether *knob* is batched this run (issue athenaeum#1175).

    Batch mode used to be GLOBAL — one flag for the whole run — but only two
    knobs are ever batched, and they shared it. The consequence: an operator
    could not batch the expensive ``write`` knob while keeping ``classify``
    synchronous. ``write`` is the overwhelming majority of spend and exactly
    where a 50% Batch API discount pays; ``classify`` is cheap and is the knob
    whose latency an operator most wants to keep interactive. It was both or
    neither.

    Resolution: an explicit ``librarian.batch.<knob>`` boolean wins; absent
    one, *default* — the run-level batch-mode value the caller already
    resolved from ``--batch-mode`` / ``ATHENAEUM_BATCH_MODE`` /
    ``librarian.batch_mode``. So a config that sets only ``batch_mode``
    behaves exactly as it did before this key existed.
    """
    raw = _librarian_batch_section(config).get(knob)
    return raw if isinstance(raw, bool) else default


def unbatchable_knobs_enabled(config: dict[str, object] | None) -> list[str]:
    """Knobs set ``librarian.batch.<knob>: true`` that CANNOT be batched.

    Returned so the caller can refuse the run loudly. Enabling batching for a
    knob no transport batches is a config ERROR, not a silent no-op: the
    operator has stated an intent the system will not honour, and finding that
    out from a spend report weeks later is the expensive way to learn it.

    A knob set to ``false`` is not reported. It states an accurate fact —
    that knob is not batched — and refusing it would break a config that
    merely spells out the status quo.
    """
    return sorted(
        knob
        for knob, value in _librarian_batch_section(config).items()
        if isinstance(knob, str) and knob not in BATCHABLE_KNOBS and value is True
    )


def librarian_run_type(
    config: dict[str, object] | None = None, *, default: str | None = None
) -> str:
    """Resolve the ``run_type`` ledger-attribution tag from env > default (athenaeum#1136).

    Shape mirrors :func:`librarian_batch_mode` (athenaeum#236) — the CLI
    ``--run-type`` flag (resolved by the caller, ``_cmd_run.cmd_run``) wins
    over the ``ATHENAEUM_RUN_TYPE`` env var read here — but with no yaml
    key: this declares WHICH INVOCATION this is ("a scheduled nightly" vs.
    "an interactive session"), not a static per-installation setting, so
    there is no meaningful yaml default to define. The env var exists
    because athenaeum ships no nightly cron wrapper of its own — the actual
    wrapper lives in a DIFFERENT repo (``code-workspace-config``, not this
    one; see docs/reference/configuration.md "Reasoning-tier triggers") — and setting
    an env var in that external cron/launchd invocation is far less
    invasive than threading a new CLI flag through it. A blank/whitespace-
    only env value falls through to the default. Default is
    :data:`athenaeum.spend.RUN_TYPE_LIBRARIAN` — UNCHANGED from every
    pre-athenaeum#1136 caller, so an operator who sets neither the flag nor
    the env var sees byte-identical ledger rows.

    *default* (issue athenaeum#3146) replaces that fallback for a caller that
    knows which kind of run it is but must still yield to an explicit env
    override — ``athenaeum ingest --if-triggered`` passes
    :data:`athenaeum.spend.RUN_TYPE_LIBRARIAN_TRIGGERED` when a trigger fired,
    so ``ATHENAEUM_RUN_TYPE`` keeps the same precedence it has everywhere else.
    """
    env = os.environ.get("ATHENAEUM_RUN_TYPE")
    if env is not None and env.strip():
        return env.strip()
    return default if default is not None else spend.RUN_TYPE_LIBRARIAN


def librarian_stuck_file_threshold(config: dict[str, object] | None = None) -> int:
    """Resolve the consecutive-failure threshold before a raw file is stuck (athenaeum#663).

    Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_STUCK_FILE_THRESHOLD`` env override wins over the yaml
    ``librarian.stuck_file_threshold`` key so a cron deployment can tune it on
    a single run. A file that has failed this many CONSECUTIVE runs on the same
    content is treated as stuck — skipped (so it stops burning the entity-phase
    budget every night) and surfaced as run state — rather than retried again.
    Must be ``>= 1`` (a threshold below 1 would quarantine a file on its very
    first transient failure, defeating the "N nights running" contract);
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_STUCK_FILE_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_STUCK_FILE_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("stuck_file_threshold")
            # bool is an int subclass — `stuck_file_threshold: yes` in yaml must
            # not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_STUCK_FILE_THRESHOLD


def librarian_stuck_file_backoff_base_seconds(
    config: dict[str, object] | None = None,
) -> int:
    """Resolve the base exponential-backoff window (seconds) between a raw
    file's consecutive failures, before it reaches
    :func:`librarian_stuck_file_threshold` (issue athenaeum#1185).

    Mirrors :func:`librarian_stuck_file_threshold` exactly: the
    ``ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS`` env override wins over the
    yaml ``librarian.stuck_file_backoff_base_seconds`` key. See
    :func:`_stuck_backoff_seconds` for how the base combines with a file's
    current failure count. Must be ``>= 0`` (``0`` disables backoff
    entirely -- every cadence tick is retry-eligible, the pre-athenaeum#1185
    behavior); non-numeric or bool values fall back to
    :data:`DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS`.
    """
    env = os.environ.get("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS")
    if env is not None:
        try:
            value = int(env)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("stuck_file_backoff_base_seconds")
            # bool is an int subclass — `stuck_file_backoff_base_seconds: yes`
            # in yaml must not silently become a base of 1 second.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS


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


def _stuck_backoff_window_open(
    entry: dict[str, Any], *, base_seconds: int, now: datetime
) -> bool:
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
    :func:`_record_stuck_failure` stamps on every failure — and compares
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
        window = _stuck_backoff_seconds(
            int(entry.get("failures", 0)), base_seconds=base_seconds
        )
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
    elapsed = (now - last_failed_at).total_seconds()
    # athenaeum#4222: no batch wait is longer than the cap, so a longer one means
    # the clock moved backwards: due now (as BatchHandle.backing_off).
    if "waits" in entry and window - elapsed > batch_state.BACKOFF_CAP_SECONDS:
        return None
    if elapsed >= window:
        return None
    try:
        return last_failed_at + timedelta(seconds=window)
    except OverflowError:  # doubled past the last date there is
        return datetime.max.replace(tzinfo=timezone.utc)


def librarian_quarantine_threshold(config: dict[str, object] | None = None) -> int:
    """Resolve the consecutive-bound-violation threshold before quarantine (athenaeum#898).

    Mirrors :func:`librarian_stuck_file_threshold` (athenaeum#663) exactly: the
    ``ATHENAEUM_QUARANTINE_THRESHOLD`` env override wins over the yaml
    ``librarian.quarantine_threshold`` key so a cron deployment can tune it on
    a single run. A file that has exceeded ANY of its per-file bounds (byte
    size, LLM-call count, wall-clock — see :mod:`athenaeum.quarantine`) this
    many CONSECUTIVE runs on the same content is quarantined — physically
    moved out of the discovery set — rather than retried again. Must be
    ``>= 1`` (a threshold below 1 would quarantine a file on its very first
    over-bound run, defeating the "N runs running" contract, issue athenaeum#898 AC 3);
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_QUARANTINE_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_QUARANTINE_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("quarantine_threshold")
            # bool is an int subclass — `quarantine_threshold: yes` in yaml must
            # not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_QUARANTINE_THRESHOLD


def librarian_zero_yield_alert_threshold(
    config: dict[str, object] | None = None
) -> int:
    """Resolve the consecutive-zero-yield count at which the ALERT fires (issue athenaeum#1177).

    Mirrors :func:`librarian_stuck_file_threshold` (athenaeum#663) exactly: the
    ``ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD`` env override wins over the yaml
    ``librarian.zero_yield_alert_threshold`` key so a cron deployment can
    tune it on a single run. Distinct from the existing per-trip WARNING
    (``ZERO_YIELD_PREFIX``, logged every single zero-yield run) — this is
    the escalation AC2 asks for: after N CONSECUTIVE zero-yield runs, a
    louder, separately-greppable line fires. Must be ``>= 1`` (a threshold
    below 1 could never distinguish "just tripped" from "escalated"),
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_ZERO_YIELD_ALERT_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("zero_yield_alert_threshold")
            # bool is an int subclass — `zero_yield_alert_threshold: yes` in
            # yaml must not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_ZERO_YIELD_ALERT_THRESHOLD


def librarian_push_failure_alert_threshold() -> int:
    """Resolve the consecutive-same-reason push-failure count at which the
    ALERT fires (issue athenaeum#1229 part 4).

    Env-override only (``ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD`` >
    :data:`DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD`) -- deliberately NOT
    threaded through ``config`` like :func:`librarian_zero_yield_alert_threshold`
    is. ``git_push`` (unlike the zero-yield predicate, which only ever runs
    from inside ``_run_finalize_phase`` with a ``RunContext`` on hand) is a
    small leaf helper called from several independent sites across a run
    (the phase-boundary deadline trip, the finalize-phase push, a future
    call site) and is also directly unit-tested with a bare bool-returning
    fake standing in for it
    (``tests/test_librarian_push.py::_patch_git_push``,
    ``tests/test_librarian_deadline.py::_spy_git_push``) -- threading
    ``config`` through it would widen its signature, and every one of those
    test doubles, for a value an operator can already tune per-host via env
    var without any of that churn. Non-numeric, non-positive, or bool
    values fall back to :data:`DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD`,
    mirroring :func:`librarian_zero_yield_alert_threshold`'s own validation.
    """
    env = os.environ.get("ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    return DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD


def _stuck_content_hash(raw: Any) -> str:
    """Stable short hash of a raw file's content (athenaeum#663 stuck-file ledger key).

    Issue athenaeum#1597: delegates to
    :func:`athenaeum.stuck_ledger.stuck_content_hash` — the shared leaf
    implementation both this module and ``status.py`` use, so the two never
    drift apart on what "held" means."""
    return stuck_ledger_mod.stuck_content_hash(raw)


def _load_stuck_ledger(
    store: _storage.StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the persistent stuck-file ledger (athenaeum#663). Missing/corrupt → empty.

    Issue athenaeum#1597: delegates to
    :func:`athenaeum.stuck_ledger.load_stuck_ledger`."""
    return stuck_ledger_mod.load_stuck_ledger(store, location)


def _write_stuck_ledger(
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
        stuck_ledger_mod.write_stuck_ledger(store, ledger, location)


def _load_never_ingest_holdouts(
    store: _storage.StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the never-ingest window-holdout ledger (issue athenaeum#2363). Missing/corrupt -> empty.

    Delegates to :func:`athenaeum.stuck_ledger.load_never_ingest_holdouts` —
    same shared-leaf rationale as :func:`_load_stuck_ledger`."""
    return stuck_ledger_mod.load_never_ingest_holdouts(store, location)


def _write_never_ingest_holdouts(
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


def _record_stuck_failure(
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    *,
    error: str,
    action: str | None,
    threshold: int,
    now: datetime | None = None,
    error_detail: str | None = None,
) -> dict[str, Any] | None:
    """Increment a raw file's consecutive-failure count in the ledger (athenaeum#663).

    Keyed by ``raw.ref`` + content hash: a content change (author re-edited the
    file) resets the count. Returns the entry when this failure is the one that
    CROSSES the threshold for the first time (so the caller surfaces it exactly
    once), else ``None``. The ``escalated`` flag makes the crossing idempotent
    across runs — a file that stays stuck is not re-surfaced as "newly stuck"
    every night, only skipped.

    *now* (issue athenaeum#1185) is the run's OWN clock — ``ctx.now`` when the
    caller has one, else real wall-clock — threaded through so the
    ``last_failed`` timestamp this stamps is comparable against the SAME
    clock :func:`_stuck_backoff_window_open` reads it back with later.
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
    key = raw.ref
    content_hash = _stuck_content_hash(raw)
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
    entry["failures"] = int(entry.get("failures", 0)) + 1
    entry.setdefault("first_failed", now_str)
    entry.pop("no_model", None)
    # athenaeum#4375: only an earlier version's entry may be released on load.
    if names_model_access_error(
        error.removeprefix(_BATCH_REQUEST_ERROR), error_detail or ""
    ):
        entry["counted_access_error"] = True
    else:
        entry.pop("counted_access_error", None)
    entry.pop("waits", None)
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


#: ``last_error`` prefix of a stuck-ledger entry a batch request error wrote.
_BATCH_REQUEST_ERROR = "BatchRequestError:"


def _record_request_errors(
    ctx: "RunContext",
    errors: dict[str, tuple[Any, str, str, str]],
    done_refs: Iterable[str],
) -> None:
    """Put the files a batch gave no answer for into the stuck ledger (athenaeum#4222).

    An error, an expiry or a cancellation makes the file wait, longer each time in
    a row. Only an error about the request itself counts toward setting it aside,
    and not one of a fault group (:meth:`~athenaeum.batch.BatchResults.fault_of`)
    unless every file of the group is already failing on its own request. What
    does not count is counted in ``faults``, for a person to look at. A refused key
    makes no file wait (athenaeum#4375). A file that compiled loses its entry.
    """
    from athenaeum.batch import is_about_the_request

    ledger_wiki = _wiki_res_or_none(ctx)
    if ctx.dry_run or ledger_wiki is None:
        return
    ledger = _load_stuck_ledger(*ledger_wiki)
    cleared = [ref for ref in done_refs if ledger.pop(ref, None) is not None]
    if not errors and not cleared:
        return
    threshold = librarian_stuck_file_threshold(ctx.config)
    earlier: dict[str, dict[str, Any]] = {}
    for ref, (raw, *_rest) in errors.items():
        entry = dict(ledger.get(ref) or {})  # a copy: the calls below mutate
        earlier[ref] = entry if entry.get("hash") == _stuck_content_hash(raw) else {}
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
        crossed = _record_stuck_failure(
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
            _surface_newly_stuck(ctx, raw, crossed)
    _write_stuck_ledger(
        ledger_wiki.store, ledger, config=ctx.config, location=ledger_wiki.location
    )


def request_error_waits(
    store: _storage.StorageFacade, raws: list[Any], config: dict[str, object]
) -> tuple[set[str], set[str]]:
    """``(waiting, due)`` refs of files a batch request errored (athenaeum#4222).

    *waiting* cannot be taken yet; *due* have finished their wait. A file set
    aside, or edited since, is in neither.
    """
    ledger = _load_stuck_ledger(store)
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
            or entry.get("hash") != _stuck_content_hash(raw)
        ):
            continue
        busy = _stuck_backoff_window_open(entry, base_seconds=base, now=now)
        (waiting if busy else due).add(raw.ref)
    return waiting, due


def _surface_newly_stuck(ctx: "RunContext", raw: Any, entry: dict[str, Any]) -> None:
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


def _quarantine_content_hash(raw: Any, *, bound: str) -> str:
    """Stable short "did this file change" fingerprint (athenaeum#898 quarantine-ledger key).

    ``bound`` selects the fingerprint strategy — the two bound categories
    have opposite constraints:

    - ``"bytes"``: deliberately does NOT read ``raw.content`` the way
      :func:`_stuck_content_hash` does. A file large enough to cross the
      byte bound is EXACTLY the file this fingerprint must never read in
      full — doing so would defeat the whole point of the bound (and,
      worse, every oversized file's content read would raise
      :class:`~athenaeum.models.RawFileTooLargeError` and fall back to
      hashing the empty string, collapsing every distinct oversized file
      onto the SAME ledger key). Fingerprints ``(size, mtime_ns)`` from a
      single ``stat()`` call instead: cheap, and still changes when the
      file is edited, even to a still-oversized replacement.
    - ``"llm_calls"`` / ``"wall_clock"``: uses the FULL content hash
      (mirrors :func:`_stuck_content_hash` exactly) — a file that violates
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
            st = _file_stamp(raw.path)
            payload = f"{st.size}:{st.mtime_ns}"
        except OSError:
            payload = ""
    else:
        try:
            payload = raw.content
        except Exception:  # noqa: BLE001 — an unreadable raw resets, not compounds
            payload = ""
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _load_quarantine_candidates(
    store: _storage.StorageFacade,
    *,
    location: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Load the persistent bound-violation ledger (athenaeum#898). Missing/corrupt → empty.

    Mirrors :func:`_load_stuck_ledger`: a corrupt ledger must never wedge a
    run — a parse error is treated as "no violations known", so at worst a
    genuinely-over-bound file gets one more run before it quarantines."""
    wiki_root = _root_arg(store, "wiki_root", location=location)
    path = wiki_root / QUARANTINE_CANDIDATE_MANIFEST_NAME
    if not _path_exists(path):
        return {}
    try:
        data = json.loads(_read_text(path))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {
        ref: entry
        for ref, entry in files.items()
        if isinstance(entry, dict) and isinstance(entry.get("violations"), int)
    }


def _write_quarantine_candidates(
    store: _storage.StorageFacade,
    ledger: dict[str, dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Persist the bound-violation ledger (athenaeum#898), or remove it when empty.

    Mirrors :func:`_write_stuck_ledger`: written beside the deferred/stuck
    manifests under wiki_root so it rides the run's git snapshot. An empty
    ledger removes the file so a recovered corpus leaves no stale record."""
    wiki_root = _root_arg(store, "wiki_root", location=location)
    path = wiki_root / QUARANTINE_CANDIDATE_MANIFEST_NAME
    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(wiki_root.parent, config):
        if not ledger:
            if _path_exists(path):
                _remove_path(path)
            return
        payload = {"updated": now_iso(), "files": ledger}
        _write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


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

    Mirrors :func:`_record_stuck_failure`'s contract exactly: keyed by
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
    content_hash = _quarantine_content_hash(raw, bound=bound)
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


def _quarantine_and_surface(
    ctx: "RunContext", raw: Any, entry: dict[str, Any], *, bound: str, detail: str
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
    ``_surface_newly_stuck`` shape, one step heavier (a physical move + a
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
    """
    try:
        wiki_res = _wiki_res(ctx)
        raw_res = _raw_res(ctx)
        record = _quarantine_file(
            raw,
            wiki_store=wiki_res.store,
            raw_store=raw_res.store,
            location=wiki_res.location,
            raw_location=raw_res.location,
            bound=bound,
            detail=detail,
            violations=int(entry.get("violations", 0)),
            attempts=[
                a for a in entry.get("history", []) if a.get("outcome") != "transient"
            ]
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


def _handle_bound_violation(
    ctx: "RunContext",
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
            wiki_res = _wiki_res(ctx)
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


def _sweep_pending_batch_leases() -> None:
    """Release every EXPIRED pending-batch lease (issue athenaeum#1143 AC7).

    Every clean (non-dry-run) exit path must call this — the full entity run,
    the empty-intake early return, and the merge-only / cluster-only early
    returns — so an expired lease cannot outlive the run that observed it and
    strand the raw files it was holding. Deliberately mirrors
    :func:`_clear_stale_deferred_manifest`'s call-site contract, and is paired
    with it at all four sites so the enumeration cannot drift.

    Only the LEASE is released; the handle itself is kept, because a batch
    whose results are still retrievable can still be collected. Live leases are
    left exactly as they are — an in-flight batch's refs must stay held across
    the run boundary, which is the whole point of the sidecar.
    """
    released = batch_state.release_expired_leases(batch_state.resolve_cache_dir())
    if released:
        log.info(
            "Released %d expired pending-batch lease(s) (%s) — their raw files "
            "are claimable again (issue athenaeum#1143)",
            len(released),
            ", ".join(released),
        )


def _apply_pending_batch_leases(ctx: "RunContext") -> None:
    """Drop leased raw files from this run's claim (issue athenaeum#1143 AC5/AC6).

    Runs immediately after :func:`athenaeum.intake.discover_raw_files`, never
    inside it: discovery stays pure filesystem enumeration (it still returns
    leased files) and run-state awareness lives here, in the claim loop, where
    the cohort is actually assembled.

    Expired leases are released FIRST (AC6), so an abandoned batch's refs
    become claimable again on this very pass rather than waiting a further
    run. On a ``--dry-run`` the release is skipped — a dry run writes no state
    (AC8) — but the filtering is identical either way, since
    :func:`athenaeum.batch_state.leased_refs` already ignores expired leases.
    """
    cache_dir = batch_state.resolve_cache_dir()
    if not ctx.dry_run:
        _sweep_pending_batch_leases()
    leased = batch_state.leased_refs(cache_dir)
    # athenaeum#4188: a batch only its reservation names holds its files too.
    leased |= getattr(ctx, "orphaned_refs", set())
    if not leased:
        return
    kept = [raw for raw in ctx.raw_files if raw.ref not in leased]
    skipped = len(ctx.raw_files) - len(kept)
    if skipped:
        log.info(
            "Skipping %d raw file(s) leased by an in-flight batch — they are "
            "collected, not re-submitted (issue athenaeum#1143)",
            skipped,
        )
    ctx.raw_files = kept


def _name_vector_cache(ctx: "RunContext") -> NameVectorCache:
    """The run's name embedding cache, stored in its cache dir (athenaeum#4190)."""
    directory = _resolve_cache_dir(ctx.cache_dir)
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
_NAME_MODEL_WAITS = 3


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


def _release_name_check_holds(ctx: "RunContext", ledger: dict[str, dict[str, Any]]) -> int:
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
    if not held or not _name_vector_cache(ctx).usable():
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


def _model_waits(ledger: dict[str, dict[str, Any]], raw: Any) -> int:
    """Runs the file at *raw*'s path has already waited for the embedding model.

    Counted by path, not content, so a file edited before every run still gets
    through.
    """
    count = ledger.get(raw.ref, {}).get("model_waits")
    return count if isinstance(count, int) else 0


def _clear_model_waits(ledger: dict[str, dict[str, Any]]) -> None:
    """The embedding model answered: no file is waiting for it any more."""
    for ref, entry in list(ledger.items()):
        if entry.pop("model_waits", None) and set(entry) <= {"hash", "failures", "escalated"}:
            if not entry.get("failures"):
                del ledger[ref]


def _record_uncompared(ctx: "RunContext", created: list[Any]) -> None:
    """Note pages created without a name comparison, for a later one (athenaeum#4190)."""
    for entity in created:
        ctx.uncompared_unsaved[entity.uid] = {"name": entity.name, "since": now_iso(ctx.now)}
    ctx.names_not_compared += len(created)
    _save_uncompared(ctx)


def _save_uncompared(ctx: "RunContext") -> None:
    """Write the noted pages down. A failed write keeps them for a later attempt."""
    if not ctx.uncompared_unsaved:
        return
    wiki = _wiki_res(ctx)
    try:
        waiting = stuck_ledger_mod.load_uncompared_names(wiki.store, wiki.location)
        waiting.update(ctx.uncompared_unsaved)
        written = stuck_ledger_mod.write_uncompared_names(wiki.store, waiting, wiki.location)
    except Exception:
        # The pages are already written: stopping here would compile their raw again.
        log.exception("could not note the pages created without a name comparison")
        return
    if written:
        ctx.uncompared_unsaved.clear()


def _queue_uncompared_pages(ctx: "RunContext") -> None:
    """Compare the pages left uncompared, once the embedding model answers."""
    if ctx.dry_run:
        return
    _save_uncompared(ctx)
    if ctx.deadline_exceeded():
        return
    wiki = _wiki_res(ctx)
    try:
        from athenaeum.name_collisions import queue_uncompared_names

        if not stuck_ledger_mod.load_uncompared_names(wiki.store, wiki.location):
            return
        names = _name_vector_cache(ctx)
        names.stop_at(run=ctx.run_deadline)
        cached = names.embedder(entity_resolution.embed_texts)

        def within_deadline(texts: list[str]) -> Any:
            try:
                return cached(texts)
            except NameCheckStopped as exc:
                # What was embedded is stored; a later run carries on.
                log.info("librarian: late duplicate-name check: %s", exc)
                return None

        counts = queue_uncompared_names(
            wiki.store,
            location=wiki.location,
            embedder=within_deadline,
            config=ctx.config,
            should_stop=ctx.deadline_exceeded,
        )
        log.info("librarian: late duplicate-name check %s", counts)
    except Exception:
        log.exception("late duplicate-name check failed; continuing run")


def _record_model_wait(ledger: dict[str, dict[str, Any]], raw: Any) -> None:
    """Count one wait. It is not a failure: it never makes a file stuck."""
    entry = ledger.get(raw.ref)
    waits = _model_waits(ledger, raw)
    content_hash = _stuck_content_hash(raw)
    if not entry or entry.get("hash") != content_hash:
        entry = ledger[raw.ref] = {"hash": content_hash, "failures": 0, "escalated": False}
    entry["model_waits"] = waits + 1


def _create_name_texts(index: Any, entity_types: "Sequence[str]") -> list[str]:
    """Every text the create-name check compares a new name of those types with.

    ``reference`` is one of them whether or not it is declared: a classification
    of an unknown type is filed as that (athenaeum#4190).
    """
    return [
        normalize_name(name)
        for entity_type in dict.fromkeys([*entity_types, "reference"])
        for _uid, name, _path in index.pages_of_type(entity_type)
    ]


def _hold_out_unworkable_raw(ctx: "RunContext") -> tuple[int, int, int]:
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
    never-ingest window-holdout ledger (`_load_never_ingest_holdouts`) is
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
    _wres = _wiki_res_or_none(ctx)
    if _wres is None:
        return (0, 0, 0)  # both ledgers read as empty
    ledger = _load_stuck_ledger(_wres.store, _wres.location)
    ni_ledger = _load_never_ingest_holdouts(_wres.store, _wres.location)
    if not ledger and not ni_ledger:
        return (0, 0, 0)
    # Issue athenaeum#1604: an entry whose raw file no longer exists on disk
    # (e.g. a `drive`-sourced import never re-materialized) can never be
    # retried -- it will never again appear in `ctx.raw_files` for any check
    # below to reach. Reaped HERE, at the one place this function already
    # loads the ledger unconditionally on every non-dry-run call -- including
    # the all-stuck case where `ctx.raw_files` empties out entirely and the
    # entity loop's OWN `_load_stuck_ledger` / `_write_stuck_ledger` pair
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
        _write_stuck_ledger(_wres.store, ledger, config=ctx.config, location=_wres.location)
    if _release_name_check_holds(ctx, ledger):
        _write_stuck_ledger(_wres.store, ledger, config=ctx.config, location=_wres.location)
    ni_ledger, n_ni_reaped = _reap_for_run(ni_ledger, ctx)
    if n_ni_reaped:
        log.info(
            "librarian-never-ingest-holdout-reap: dropped %d orphaned "
            "never-ingest holdout entr%s (raw file no longer on disk, "
            "issue athenaeum#1604)",
            n_ni_reaped,
            "y" if n_ni_reaped == 1 else "ies",
        )
        _write_never_ingest_holdouts(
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
        if entry is not None and entry.get("hash") == _stuck_content_hash(raw):
            failures = int(entry.get("failures", 0))
            if failures >= threshold:
                ctx.stuck_files.append(
                    {
                        "ref": raw.ref,
                        "failures": failures,
                        "action": entry.get("last_action"),
                        "error": entry.get("last_error"),
                        # Issue athenaeum#1653: same detail field _surface_newly_stuck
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
            if ni_entry is not None and ni_entry.get("hash") == _stuck_content_hash(raw):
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


def _log_only_held_files(ctx: "RunContext") -> bool:
    """Say how many files are on hold, and until when, on a run that found no other.

    athenaeum#4375. ``False``, with nothing logged, when no file is held.
    """
    waiting = len(ctx.backoff_skipped_files)
    stuck = len(ctx.stuck_files)
    refused = len(ctx.never_ingest_held_out_files)
    if not waiting + stuck + refused:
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
        parts.append(
            f"{stuck} failed too many times and will not be tried again until edited"
        )
    if refused:
        parts.append(f"{refused} matched a never-ingest rule and will not be compiled")
    log.info(
        "Nothing compiled: %d raw file(s) found, all on hold. %s.",
        waiting + stuck + refused,
        "; ".join(parts),
    )
    return True


def _clear_stale_deferred_manifest(
    store: _storage.StorageFacade,
    *,
    location: str | None = None,
    raw_folder: str | None = None,
) -> None:
    """Remove a stale deferred-work manifest left by a budget-tripped run.

    Every clean (non-dry-run) exit path must call this — the full entity
    run, the empty-intake early return, and the merge-only / cluster-only
    early returns — so a stale manifest cannot outlive the backlog it
    described. A run limited to *raw_folder* leaves it: the list is of the whole
    intake (athenaeum#3919).
    """
    if raw_folder is not None:
        return
    wiki_root = _root_arg(store, "wiki_root", location=location)
    stale = wiki_root / DEFERRED_MANIFEST_NAME
    if _path_exists(stale):
        _remove_path(stale)


def _spend_ceiling_keys() -> list[str]:
    """Config keys that raise the spend ceilings, from the resolvers' own constants."""
    from athenaeum import config as _cfg

    return [
        f"spend.{k}"
        for k in (
            _cfg.SPEND_KEY_MAX_USD_PER_RUN,
            _cfg.SPEND_KEY_MAX_USD_PER_DAY,
            _cfg.SPEND_KEY_MAX_TOKENS_PER_RUN,
            _cfg.SPEND_KEY_MAX_TOKENS_PER_DAY,
        )
    ]


def _write_deferred_manifest(
    store: _storage.StorageFacade,
    deferred_refs: list[str],
    *,
    api_calls: int,
    budget: int,
    beyond_window: int = 0,
    failed_refs: list[str] | None = None,
    reason: str = "budget",
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> Path:
    """Write the deferred-work manifest after a budget- or deadline-tripped run.

    Lists the raw files the run did NOT process so an operator (or the next
    run's health reporting) can see what was silently deferred. The deferred
    files stay on disk and are picked up automatically by the next run; this
    manifest is informational. Overwritten on every tripped run; the next
    clean run removes it.

    ``deferred_count`` is the TRUE backlog: the in-window refs listed below
    plus ``beyond_window`` files that discovery found but the ``max_files``
    window excluded from this run entirely (counted, not listed).
    ``failed_refs`` are files that errored this run (transient API overload
    or processing exception); they also stay on disk and are retried next
    run, but they are not "deferred by budget" so they get their own section.

    ``reason`` (issue athenaeum#396) selects the header wording: ``"budget"`` (the
    athenaeum#220 API-call-COUNT-budget trip), ``"deadline"`` (the wall-clock
    deadline trip), ``"entity-share"`` (issue athenaeum#440 — the entity phase
    yielded the rest of the window to the downstream C4 detector), or
    ``"spend-ceiling"`` (issue athenaeum#1135 — a metered-dollar or
    subscription-token :func:`athenaeum.spend.ceiling_tripped` breach,
    distinct from the plain call-count budget above). The rest of the
    manifest — the counts and the deferred-file list — is identical either
    way; only the explanatory header differs.
    """
    wiki_root = _root_arg(store, "wiki_root", location=location)
    path = wiki_root / DEFERRED_MANIFEST_NAME
    now = now_iso()
    total_deferred = len(deferred_refs) + beyond_window
    if reason == "deadline":
        header = [
            "# Deferred work — librarian run wall-clock deadline exceeded",
            "",
            "The last librarian run stopped early because the run-level",
            "wall-clock deadline (librarian.max_runtime, issue athenaeum#396) was",
            "exceeded. The raw files below were NOT processed this run; they",
            "remain on disk and the next run picks them up automatically. This",
            "file is overwritten on every tripped run and removed by the next",
            "clean run.",
        ]
    elif reason == "entity-share":
        header = [
            "# Deferred work — librarian entity phase yielded to the C4 detector",
            "",
            "The last librarian run stopped its ENTITY phase early because that",
            "phase had spent its share of the run window",
            "(librarian.entity_runtime_share, issue athenaeum#440). This is deliberate,",
            "not a failure: the remainder of the window is reserved for the",
            "auto-memory compile and the C4 contradiction detector downstream.",
            "The raw files below were NOT processed this run; they remain on",
            "disk and the next run picks them up automatically. This file is",
            "overwritten on every tripped run and removed by the next clean run.",
        ]
    elif reason == "spend-ceiling":
        header = [
            "# Deferred work — librarian run spend ceiling exhausted",
            "",
            "The last librarian run stopped early because a metered-dollar or",
            "subscription-token spend ceiling (" + ", ".join(_spend_ceiling_keys()) + ",",
            "issue athenaeum#378) was breached — distinct",
            "from the plain API-call-COUNT budget below. The raw files below",
            "were NOT processed this run; they remain on disk and the next run",
            "picks them up automatically. This file is overwritten on every",
            "tripped run and removed by the next clean run.",
        ]
    else:
        header = [
            "# Deferred work — librarian run budget exhausted",
            "",
            "The last librarian run stopped early because the run-level API call",
            "budget was exhausted. The raw files below were NOT processed this",
            "run; they remain on disk and the next run picks them up",
            "automatically. This file is overwritten on every budget-tripped run",
            "and removed by the next clean run.",
        ]
    lines = [
        *header,
        "",
        f"- run: {now}",
        f"- api_calls_used: {api_calls}",
        f"- api_call_budget: {budget}",
        f"- deferred_count: {total_deferred}",
    ]
    if beyond_window:
        lines += [
            f"- deferred_in_window: {len(deferred_refs)}",
            f"- deferred_beyond_window: {beyond_window}",
        ]
    lines += [
        "",
        "## Deferred raw files",
        "",
        *[f"- {ref}" for ref in deferred_refs],
    ]
    if beyond_window:
        lines.append(
            f"- plus {beyond_window} more beyond the max_files window "
            "(discovered but not listed; next runs pick them up)"
        )
    lines.append("")
    if failed_refs:
        lines += [
            "## Failed this run (retried next run)",
            "",
            *[f"- {ref}" for ref in failed_refs],
            "",
        ]
    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(wiki_root.parent, config):
        _write_text(path, "\n".join(lines))
    return path


# ---------------------------------------------------------------------------
# Issue athenaeum#464 (slice E of athenaeum#460) — permanent per-phase run summary.
#
# The athenaeum#440 nightly-cost profiling epic needs a durable, greppable record of
# where a run's wall-clock and LLM-call spend actually went. This is pure
# observability: `run()` times each phase it controls (wiki-dedup, the
# per-file entity loop, the auto-memory C2-C4 compile, retire, athenaeum#188
# reresolve) and snapshots `usage.api_calls` before/after each phase for a
# call-count delta; the auto-memory phase's detector/resolver/similarity-
# sweep breakdown comes from `merge_clusters_to_wiki`'s `out_stats` (threaded
# via `_compile_auto_memory`'s `out_merge_stats`), not from re-deriving it.
# The stable ``librarian-run-summary`` prefix lets a watchdog / log-scraper
# grep it out of a busy nightly log without parsing prose. No phase logic,
# ordering, or exit code is affected by any of this.
# ---------------------------------------------------------------------------


def _render_schema_fragment_attribution(
    state: "dict[str, tuple[str, bool]]",
) -> str:
    """Render ``schema_fragment_state`` as one comma-joined ``name:token`` value.

    ``token`` is ``default`` when the live fragment is byte-identical to the
    bundled default, else the first 8 hex chars of its sha256 — so an operator's
    edited copy is attributable to a specific byte-state from the run log alone
    (issue athenaeum#567). ``name`` drops the redundant ``.md`` suffix; every attributed
    fragment name is otherwise free of the space/``=``/``,``/``:`` separators the
    run-summary line uses, so it stays unambiguously greppable.
    """
    pairs = []
    for fname, (sha_hex, is_default) in state.items():
        label = fname[:-3] if fname.endswith(".md") else fname
        token = "default" if is_default else sha_hex[:8]
        pairs.append(f"{label}:{token}")
    return ",".join(pairs)


# Issue athenaeum#2132 (AC3): the phases a wall-clock deadline trip at or
# before the wiki-dedup boundary STARVES, in run order. A run that stopped
# early used to render only the phases that got a turn, so the absence of
# ``entity`` / ``auto-memory`` / ``retire`` / ``reresolve`` /
# ``audit-nightly-drain`` from ``run_summary.jsonl`` was the ONLY evidence
# that a night's raw intake never happened — and absence reads identically
# to "that phase is disabled" or "this summary schema predates it". Naming
# them with their own ``reason`` token makes a starved night a positive
# observation instead of something a reader has to notice is missing.
#
# Deliberately the same five phases the live 2026-10-25 incident run was
# missing. The conditionally-appended phases (``t1-screen``,
# ``transcript-receipts``) are NOT listed: they report only when they have
# something to report even on a healthy run, so a ``skipped-deadline`` row
# for them could not be told apart from their ordinary silence.
_DEADLINE_STARVED_PHASES: tuple[str, ...] = (
    "entity",
    "auto-memory",
    "retire",
    "reresolve",
    "audit-nightly-drain",
)

# ``REASON_SKIPPED_DEADLINE`` is imported from ``run_summary_log`` rather than
# defined here: the two streak readers that live there
# (``starved_sources_in_record`` / ``stalled_sources_in_record``) must
# recognise this exact token to tell a NAMED starved phase apart from one that
# ran and starved nobody, so the writer and the readers have to share one
# spelling (Seer review on PR athenaeum#2134).


def _erasure_refused_field(stats: dict) -> dict[str, int]:
    """The run-summary field naming compiled pages refused for erasure-class taint (athenaeum#3526).

    Present only when a page was refused, so a run that refused nothing keeps its summary
    line as it was.
    """
    refused = int(stats.get("erasure_refused", 0))
    return {"erasure_refused": refused} if refused else {}


def _render_run_summary(
    profile: "list[tuple[str, float, dict]]",
    *,
    schema_fragments: "dict[str, tuple[str, bool]] | None" = None,
    prompt_manifest_hash: "str | None" = None,
    relevance_policy_hash: "str | None" = None,
    zero_yield_consecutive: "int | None" = None,
    starved_streaks: "dict[str, int] | None" = None,
    stall_streaks: "dict[str, int] | None" = None,
    type_guidance: "dict[str, str] | None" = None,
    pre_deadline_secs: "float | None" = None,
) -> str:
    """Render the accumulated per-phase *profile* into ONE greppable line.

    ``profile`` is an ordered list of ``(phase_name, elapsed_seconds,
    fields)`` tuples — only phases that actually ran are included (an early
    deadline trip naturally omits phases that never got a turn). ``fields``
    is a flat ``dict[str, object]`` of the extra key=value tokens to render
    for that phase (call counts, work counts); order is preserved via normal
    dict iteration so the rendered line is stable given the same input.

    Format::

        librarian-run-summary total_secs=12.3 \
            schema_fragments=observation-filter:default,_entity-template:a1b2c3d4 \
            prompt_manifest=9f8e7d6c zero_yield=0 | wiki-dedup secs=0.1 reason=completed | \
            entity secs=4.2 calls=6 created=2 updated=1 escalated=0 files=3 reason=completed | \
            auto-memory secs=7.8 detector_haiku=4 resolver_opus=0 \
            sweep_pairs=0 clusters_merged=2 escalations=0 reason=completed | \
            retire secs=0.1 reason=completed | reresolve secs=0.05 calls=0 reason=completed

    Every phase's ``fields`` carries a ``reason`` token (issue athenaeum#1102 AC1) —
    ``"completed"`` for a phase that ran to normal completion, or a
    phase-specific yield/trip label (e.g. the entity phase's ``"entity-share"``
    / ``"deadline"`` / ``"budget"``, mirroring :func:`_write_deferred_manifest`'s
    ``reason=`` vocabulary) distinguishing "completed its work" from
    "exhausted its share of the window" — machine-readable per phase per run,
    not prose a consumer has to parse out of the WARNING text above it.

    ``total_secs`` sums the per-phase elapsed times (NOT independently timed)
    so it is always internally consistent with the phase breakdown.

    Attribution (issue athenaeum#567) rides the head segment, right after ``total_secs``:
    ``schema_fragments=`` attributes the operator-tunable fragment bytes and
    ``prompt_manifest=`` the shipped-prompt bytes this run used. Both are
    omitted when their argument is ``None`` (the pure formatting default), so
    the pre-athenaeum#567 head and the direct unit-test callers are byte-unchanged.
    ``relevance_policy=`` (athenaeum#2643) follows the same omit-on-``None`` rule. No
    phase logic, ordering, or exit code is affected.

    ``type_guidance=`` (athenaeum#2590) follows ``schema_fragments=``: one
    ``<type>:<sha8>`` pair per declared type with a per-type guidance or
    template file (see :func:`~athenaeum.type_guidance.type_guidance_state`), so an
    edit to one shows up in run attribution. Omitted when the mapping is
    ``None`` or empty, so a wiki with no such files keeps its line unchanged.

    ``zero_yield_consecutive`` (issue athenaeum#899) is the run's zero-yield counter:
    the CONSECUTIVE zero-yield run count as of this run, persisted by
    :mod:`athenaeum.zero_yield` — ``0`` when this run was NOT zero-yield
    (calls spent, files committed, or the deferral set made progress), and
    the running streak length when it was. Rendered only when its argument
    is not ``None`` (the finalize phase always passes a concrete value; the
    early deadline-trip exit paths that call :meth:`RunContext.emit_run_summary`
    before finalize runs never evaluate the predicate, so it stays omitted
    there — same "omit on ``None``" contract as the two attribution fields
    above).

    ``starved_streaks`` (issue athenaeum#1291 AC3) maps each source that got
    ZERO slots in this run's ``max_files`` window to how many consecutive runs
    that has now been true for, including this one. Only sources at or over
    :data:`~athenaeum.run_summary_log.STARVATION_STREAK_THRESHOLD` are
    rendered, as ``starved_sources=<name>:<runs>,...`` on the head segment:
    one run with no slots is ordinary windowing, K in a row is a stall, and
    naming it here is exactly what the pre-athenaeum#1291 ``beyond_window``
    COUNT could not do. Omitted entirely when nothing meets the threshold, so
    a healthy run's line is byte-unchanged. (This run's zero-slot sources,
    streak or no streak, are on the entity segment's own ``starved=`` token.)

    ``stall_streaks`` (issue athenaeum#1295) is the same shape and the same
    threshold-gated rendering as ``starved_streaks`` immediately above, but
    for the DIFFERENT channel: sources that received slots in the window yet
    processed zero files for K consecutive runs (a mid-window
    ``max_runtime``/``max_api_calls`` trip landing past their turn every
    time). Rendered as ``stalled_sources=<name>:<runs>,...`` — a distinct
    head token so the two channels are never conflated on the same line, one
    naming a scheduler-visibility gap and the other a per-run-budget gap.
    Omitted entirely when nothing meets the threshold. (This run's stalled
    sources, streak or no streak, are on the entity segment's own
    ``stalled=`` token.)
    """
    total_secs = sum(secs for _phase, secs, _fields in profile)
    head = f"{RUN_SUMMARY_PREFIX} total_secs={total_secs:.3f}"
    if schema_fragments is not None:
        head += (
            f" schema_fragments={_render_schema_fragment_attribution(schema_fragments)}"
        )
    if type_guidance:
        head += " type_guidance=" + ",".join(
            f"{name}:{sha[:8]}" for name, sha in sorted(type_guidance.items())
        )
    # Issue athenaeum#2643: the relevance-policy hash rides next to
    # ``schema_fragments=``; omitted when no policy file exists.
    if relevance_policy_hash is not None:
        head += f" relevance_policy={relevance_policy_hash}"
    # athenaeum#4159: work before the run deadline was armed; not in total_secs.
    if pre_deadline_secs is not None:
        head += f" pre_deadline_secs={pre_deadline_secs:.1f}"
    if prompt_manifest_hash is not None:
        head += f" prompt_manifest={prompt_manifest_hash}"
    if zero_yield_consecutive is not None:
        head += f" zero_yield={zero_yield_consecutive}"
    if starved_streaks:
        flagged = [
            f"{source}:{streak}"
            for source, streak in sorted(starved_streaks.items())
            if streak >= STARVATION_STREAK_THRESHOLD
        ]
        if flagged:
            head += f" starved_sources={','.join(flagged)}"
    if stall_streaks:
        stall_flagged = [
            f"{source}:{streak}"
            for source, streak in sorted(stall_streaks.items())
            if streak >= STALL_STREAK_THRESHOLD
        ]
        if stall_flagged:
            head += f" stalled_sources={','.join(stall_flagged)}"
    parts = [head]
    for phase, secs, fields in profile:
        tokens = " ".join(f"{k}={v}" for k, v in fields.items())
        segment = f"{phase} secs={secs:.3f}"
        if tokens:
            segment += f" {tokens}"
        parts.append(segment)
    return " | ".join(parts)


@dataclass
class RunContext:
    """Mutable state threaded through the ``run()`` phase functions (athenaeum#546).

    Carries exactly the locals that used to live in ``run()``'s own frame and
    cross a ``# ---`` section boundary — resolved config, paths, the shared
    ``TokenUsage``/client, deadline state, and the entity-phase accumulators.
    Phase functions receive this BY REFERENCE and mutate its fields in place
    (never snapshot-copy it) so a later phase always observes an earlier
    phase's mutations, exactly like the original locals-in-one-frame closures
    did. ``run()`` itself is now just the ordered sequence of phase calls;
    see each phase function's docstring for what it reads/writes.

    Two fields intentionally hold small mutable containers rather than plain
    values so nested/deferred closures (``_stop_on_deadline``,
    ``_install_interrupt_guard``) can flip them without ``nonlocal`` across a
    dataclass-method boundary: ``summary_emitted`` and ``run_profile`` are
    mutated via their own methods below.
    """

    # --- run() parameters, verbatim -------------------------------------
    raw_root: Path
    wiki_root: Path
    knowledge_root: Path
    dry_run: bool
    max_files: int | None
    max_api_calls: int | None
    max_runtime: int | None
    cluster_only: bool
    merge_only: bool
    strict_budget: bool
    batch_mode: bool | None
    retire: bool | None
    push_after_run: bool | None
    pull_before_run: bool | None
    projects_root: Path | None
    install_signal_handlers: bool
    changed_paths: set[Path] | None
    full_compile: bool
    now: datetime | None
    heartbeat: Callable[[], None] | None
    out_run_stats: dict[str, Any] | None

    # --- resolved at the top of the run ----------------------------------
    skip_entity_tiers: bool = False
    #: Issue athenaeum#900: the ENTITY-side changed set — absolute paths of raw
    #: intake this caller just wrote, used to seed the entity phase's selection
    #: ahead of the backlog. Deliberately SEPARATE from ``changed_paths``, which
    #: is the auto-memory delta and excludes entity raw BY CONSTRUCTION (an
    #: entity-only ingest yields an empty set there — the very gap athenaeum#900
    #: closes). Overloading one field would silently change auto-memory delta
    #: eligibility, which athenaeum#900 puts out of scope. ``None``/empty means
    #: "no caller scope" and discovery order is used unchanged.
    entity_changed_paths: set[Path] | None = None
    #: Issue athenaeum#3223: a TARGETED run compiles exactly the raw files named
    #: in ``entity_changed_paths`` and nothing else. The entity phase filters
    #: the intake down to them (instead of only moving them to the front), and
    #: every corpus-wide phase is skipped -- see ``run(targeted=...)``.
    targeted: bool = False
    #: Issue athenaeum#3399: the cache directory the caller resolved (``--cache-dir``),
    #: ``None`` for the default/env resolution. Only the wiki-dedup embedding cache
    #: reads it so far.
    cache_dir: Path | None = None
    #: Issue athenaeum#3223: one row per named raw file, ``{"ref", "outcome",
    #: "reason"}``, filled where the entity loop decides each file's fate (and
    #: where the window / hold-out drop a named file before the loop). Only
    #: filled on a targeted run; exported to ``out_run_stats["file_outcomes"]``.
    file_outcomes: list[dict[str, Any]] = field(default_factory=list)
    #: Issue athenaeum#712 — the caller's ALREADY-ACQUIRED
    #: :class:`athenaeum.storage.runlock.RunLock`, when the caller holds one (the CLI
    #: `athenaeum run` path always does for a non-dry-run; a `--dry-run` call,
    #: and every pre-athenaeum#712 test/caller, leaves this ``None``). Set after
    #: construction, same rationale as ``entity_changed_paths``
    #: above. Used ONLY by the finalize phase's
    #: verdict-ledger advisor, and only when
    #: ``librarian.verdict_ledger_enabled`` is also on — with either
    #: condition unmet, the run is byte-identical to before athenaeum#712.
    lock: Any = None
    #: Issue athenaeum#1728: move-then-retire live-session-guard opt-out. ``None``
    #: resolves via yaml ``librarian.live_session_guard`` (default on) inside
    #: :func:`athenaeum.retire.run_retire_pass` itself; an explicit
    #: ``True``/``False`` (the CLI ``--no-live-session-guard`` flag) wins.
    #: Given a default here (unlike ``retire`` above, which stays in the
    #: verbatim block) so existing ``RunContext(...)`` call sites across the
    #: test suite -- constructed before this field existed -- keep working
    #: without every one of them threading it explicitly.
    live_session_guard: bool | None = None
    #: Issue athenaeum#2736: True when the auto-memory intake this run drains was
    #: STAGED by ``athenaeum import-memory`` (a verbatim copy of a native
    #: memory file, with no originating session transcript of its own).
    #: Threaded to :func:`athenaeum.intake.discover_auto_memory_files` so those
    #: files do not count as origin-recovery failures. Default False: every
    #: other run is unchanged.
    staged_import: bool = False
    api_key: str | None = None
    config: dict[str, Any] | None = None
    #: Issue athenaeum#3486: the run's store content reader, opened on first use by
    #: :meth:`content_reader` (every raw file, page and schema read goes through it).
    _content_reader: ContentReader | None = field(default=None, init=False, repr=False)
    provider: str = "api"
    #: Issue athenaeum#3297: the providers the store being compiled may send its
    #: content to (the store's ``llm`` list), set by ``_run_preconditions``.
    #: ``None`` until then; a client built before that resolves the store's list
    #: itself (``store_allowed_providers``), so an unset value never means "any".
    allowed_providers: tuple[str, ...] | None = None
    head_at_start: str | None = None
    #: Issue athenaeum#2615: per-surface git pull/push bookkeeping (empty and
    #: inert for a deployment with no extra git-backed surfaces).
    surface_sync: SurfaceSyncState = field(default_factory=SurfaceSyncState)
    usage: TokenUsage = field(default_factory=TokenUsage)
    # Per-knob clients (issue athenaeum#841 — finishes the athenaeum#786 routing seam).
    # Replaces the single shared ``merge_client`` this pipeline used to build
    # from the run's GLOBAL provider for every knob it serves. Each is
    # resolved and constructed independently in ``_arm_run_deadline`` via one
    # shared :class:`~athenaeum.provider.LLMClientCache`, so a config with no
    # ``llm.providers.<knob>`` overrides still constructs exactly ONE client
    # (all five resolve to the same global provider -> same cache key ->
    # same object) — byte-identical to the pre-athenaeum#841 single-client
    # behavior (AC6). ``None`` on every field until ``_arm_run_deadline``
    # runs, and whenever the resolved provider has no usable client (``api``
    # with no key) — every consumer already degrades on ``client is None``.
    classify_client: Any = None
    write_client: Any = None
    resolve_client: Any = None
    reasoning_t1_client: Any = None
    reasoning_t2_client: Any = None
    # Issue athenaeum#841 AC2: each of the five knobs' ACTUALLY resolved
    # provider, keyed by knob name — set alongside the clients above. Lets
    # the end-of-run spend recording split the ledger by provider instead of
    # assuming the whole run was served by one (``spend.
    # record_spend_per_knob_provider``).
    knob_providers: dict[str, str] = field(default_factory=dict)
    #: Each knob's resolved MODEL id this run (mirrors ``knob_providers``) —
    #: threaded to the per-provider spend split so a knob's tokens are
    #: attributed to the model that actually served them, not guessed back
    #: out of the aggregate ``per_model`` breakdown.
    knob_models: dict[str, str] = field(default_factory=dict)
    run_deadline: float | None = None
    # Issue athenaeum#797: run-summary disposition counts from
    # ``_run_correction_phase`` (``None`` until that phase runs).
    corrections_summary: dict[str, Any] | None = None
    # Issue athenaeum#901: run-summary disposition counts from
    # ``_run_shape_rule_phase`` (``None`` until that phase runs).
    shape_rules_summary: dict[str, Any] | None = None
    # Issue athenaeum#836: run-summary counts from ``_run_intake_audit_phase``
    # (``None`` until that phase runs) -- how many raw-intake files neither
    # discovery path claimed this run, and how many pending decisions were
    # raised (vs. already open/resolved) for them.
    intake_audit_summary: dict[str, Any] | None = None
    # Issue athenaeum#1269: run-summary counts from ``_run_raw_retention_phase``
    # (``None`` until that phase runs) -- ``raw-oversize-file`` /
    # ``raw-oversize-source`` tallies and the offending paths/sources, from
    # the configurable per-file and per-source-tree size ceilings on
    # `raw/<source>/`. Detect-and-report only -- this phase never blocks
    # intake, moves a file, or writes an exempt row.
    raw_retention_summary: dict[str, Any] | None = None
    # Issue athenaeum#1063: run-summary counts from
    # ``_run_rule_proposal_phase`` (``None`` until that phase runs, including
    # when the config gate is off -- a disabled phase never touches this
    # field, distinguishing "didn't run" from "ran and saw nothing").
    rule_proposals_summary: dict[str, Any] | None = None
    # Issue athenaeum#1630: run-summary counts from
    # ``_run_audit_nightly_drain_phase`` (``None`` until that phase runs,
    # including when its config gate -- ``audit.nightly_max_pages`` unset,
    # see ``athenaeum.config.resolve_audit_nightly_max_pages`` -- is off,
    # mirroring ``rule_proposals_summary``'s "disabled phase never touches
    # this field" contract immediately above).
    audit_nightly_drain_summary: dict[str, Any] | None = None
    # Issue athenaeum#2547: run-summary counts from
    # ``_run_page_recompile_phase``
    # (:meth:`athenaeum.page_recompile_nightly.PageRecompileRunSummary.to_dict`).
    # ``None`` until that phase runs -- including when
    # ``librarian.page_recompile.mode`` is ``off``, the one gate that makes
    # this phase a no-op -- so "didn't run" stays distinguishable from "ran
    # and planned nothing", the same contract
    # ``rule_proposals_summary``/``audit_nightly_drain_summary`` document
    # above. Unlike those two, this phase is ON by default: a ``None`` here
    # on a normal nightly run means the mode was explicitly switched off.
    page_recompile_summary: dict[str, Any] | None = None
    # Issue athenaeum#2020: run-summary counts from
    # ``_run_signal_mining_phase`` (``None`` until that phase runs,
    # including when its config gate --
    # ``athenaeum.config.resolve_signal_mining_enabled`` -- is off, same
    # "disabled phase never touches this field" contract as
    # ``rule_proposals_summary``/``audit_nightly_drain_summary`` above).
    signal_mining_summary: dict[str, Any] | None = None
    # Issue athenaeum#2019: run-summary counts from
    # ``_run_tier_movement_proposals_phase`` (``None`` until that phase runs,
    # including when its gate -- the SAME ``resolve_signal_mining_enabled``
    # master key `signal_mining_summary` above shares -- is off, same
    # "disabled phase never touches this field" contract.
    tier_movement_proposals_summary: dict[str, Any] | None = None
    # Issue athenaeum#2018: run-summary counts from
    # ``_run_auto_apply_proposals_phase`` (``None`` until that phase runs,
    # including when its gate -- again the shared
    # ``resolve_signal_mining_enabled`` master key, this module's ONLY
    # gate -- is off, same "disabled phase never touches this field"
    # contract as its siblings above).
    auto_apply_proposals_summary: dict[str, Any] | None = None
    # Issue athenaeum#2219: run-summary counts from the SAME
    # ``_run_auto_apply_proposals_phase``'s attribution-threshold drafting
    # pass (``None`` until that phase runs; same gate, same "disabled phase
    # never touches this field" contract as ``auto_apply_proposals_summary``
    # above, which it sits beside rather than replaces -- two drafters, one
    # phase, one gate).
    attribution_threshold_proposals_summary: dict[str, Any] | None = None
    # Issue athenaeum#2212: run-summary counts from
    # ``_run_attribution_shadow_phase`` (``None`` until that phase runs,
    # including when its gate -- ``athenaeum.config.
    # resolve_attribution_escalate``, DEFAULT OFF -- is off, same "disabled
    # phase never touches this field" contract as its siblings above).
    attribution_shadow_summary: dict[str, Any] | None = None
    # Issue athenaeum#1679 (§3.10): comparator-domain (five-verdict
    # comparator, reached only via ``athenaeum.wiki_dedupe`` -- see that
    # module's own docstring) counts from ``_run_wiki_dedup_phase`` (``None``
    # until that phase runs). ``_run_merge_only_phase``/``_run_auto_memory_phase``
    # fold these into the pre-existing "detector_haiku"/"escalations"
    # run-summary counters alongside the C4 (``merge.py``) stats those
    # already carry -- additive dual-sourcing, not a rename: with the
    # comparator subsystem's default-off flag,
    # ``athenaeum.wiki_dedupe.propose_wiki_page_merges`` no-ops immediately
    # and this stays ``None`` (folded as zero), so every pre-athenaeum#1679
    # run summary is byte-for-byte unchanged. No "resolver_opus" analog: the
    # five-verdict comparator has no opus-resolution tier (that wiring is
    # out of scope, athenaeum#1679's own §3.6 carve-out), so this only ever
    # contributes to "gate2_calls" (folded into "detector_haiku") and
    # "escalations" (folded into "escalations").
    wiki_dedup_comparator_summary: dict[str, int] | None = None
    # Issue athenaeum#968: run-summary counts from the never-ingest gate applied
    # in ``_run_auto_memory_phase`` (``None`` until that phase runs) -- how
    # many auto-memory candidates were excluded this run because they
    # matched a manifest-declared ``never_ingest_classes`` entry. Empty/zero
    # when the manifest declares no classes (the dark-by-default case).
    never_ingest_summary: dict[str, Any] | None = None
    # Issue athenaeum#2690: auto-memory notes bridged to the owner page this run
    # (rendered in the auto-memory run-summary entry as ``owner_bridged``).
    owner_bridged: int = 0
    # Issue athenaeum#440: absolute monotonic instant after which the entity phase stops
    # CLAIMING new files, reserving the remainder of ``run_deadline`` for the
    # phases downstream of it (auto-memory C2/C3 and the C4 contradiction
    # detector). ``None`` when the run deadline is disabled or the share is
    # opted out of — in both cases the entity phase behaves exactly as it did
    # before athenaeum#440 and is bounded only by ``run_deadline``.
    entity_deadline: float | None = None

    # --- per-phase profiling / summary state ------------------------------
    run_profile: list[tuple[str, float, dict]] = field(default_factory=list)
    #: Issue athenaeum#3399: ``{phase: {"wall_s", "cpu_s"}}`` for every librarian
    #: phase :func:`_timed_phase` wrapped, in execution order. Exported through
    #: ``out_run_stats["phase_durations"]`` and the ingest JSON summary line.
    phase_durations: dict[str, dict[str, float]] = field(default_factory=dict)
    summary_emitted: bool = False
    # athenaeum#3178: the screening phase's report (``None`` until it ran).
    raw_screen: "raw_screening.RawScreenReport | None" = None

    # --- entity-phase accumulators (issue athenaeum#461: shared with auto-memory) --
    total_created: int = 0
    total_updated: int = 0
    total_escalated: int = 0
    total_skipped: int = 0
    total_degraded: int = 0
    total_truncated: int = 0
    #: Issue athenaeum#2609: raw files this run's entity loop consumed without
    #: creating or updating anything -- one :mod:`athenaeum.drops` ledger
    #: row each, when ``drop_log_enabled`` (below) is True. Rendered on the
    #: entity-phase run-summary segment as ``drops=<N>`` (or ``drops=disabled``
    #: when the off switch is set), regardless of value -- unlike the
    #: render-only-when-nonzero convention most other counters here follow,
    #: a drop count of 0 is itself the healthy signal this issue's AC asks
    #: the run summary to keep reporting, never silently omitted.
    total_drops: int = 0
    #: Issue athenaeum#2609: resolved once per run from
    #: ``athenaeum.config.resolve_drop_log`` (env > ``librarian.drop_log``
    #: yaml > True). ``None`` until the entity phase resolves it.
    drop_log_enabled: bool | None = None
    #: Issue athenaeum#2609: resolved once per run from
    #: ``athenaeum.config.resolve_drop_action`` -- ``"delete"`` (default) or
    #: ``"quarantine"``. ``None`` until the entity phase resolves it.
    drop_action: str | None = None
    #: Issue athenaeum#1196: NEW entity writes refused this run by the
    #: write-boundary type guard (``wiki_write_guard.guard_entity_write_type``)
    #: because their ``type`` was outside declared ∪ ``KNOWN_TYPES``. Folded
    #: in from ``ProcessingResult.type_rejected`` (sync path) and
    #: ``BatchRunResult``/``BatchCollectResult.type_rejected`` (batch path),
    #: mirroring the ``total_degraded``/``total_truncated`` accumulators.
    total_type_rejected: int = 0
    #: Issue athenaeum#1416: Tier-3 writes (create OR merge) refused this
    #: run by the write-boundary field-constraint guard
    #: (``field_constraints.guard_entity_field_constraints``) because the
    #: rendered page violated an operator-declared per-type field
    #: constraint. Folded in from ``ProcessingResult.field_constraint_rejected``,
    #: mirroring the ``total_type_rejected`` accumulator immediately above.
    total_field_constraint_rejected: int = 0
    #: Issue athenaeum#1948: correspondent addresses recorded on the excluded
    #: contacts surface this run, for person pages this run CREATED from a
    #: raw note naming the correspondent. Folded in from
    #: ``ProcessingResult.correspondent_contacts_recorded``, mirroring the
    #: ``total_field_constraint_rejected`` accumulator immediately above.
    total_correspondent_contacts: int = 0
    #: Issue athenaeum#1949: Tier-3 merge writes refused this run by the
    #: routing guard because they targeted a person page other than the raw
    #: note's own named correspondent, whose page received no write at all.
    #: Folded in from ``ProcessingResult.misrouted_updates_prevented``,
    #: mirroring the accumulator immediately above.
    total_misrouted_prevented: int = 0
    failed_files: list[str] = field(default_factory=list)
    deferred_refs: list[str] = field(default_factory=list)
    # athenaeum#4190: of ``deferred_refs``, the files a create-name check time
    # limit cut; the (stored, total) names of the last cut fill that kept
    # progress; why the name embedding cache could not be used.
    name_cut_refs: list[str] = field(default_factory=list)
    name_fill_progress: tuple[int, int] | None = None
    name_cache_unavailable: str | None = None
    #: athenaeum#4190: of ``deferred_refs``, the files held for the embedding model.
    name_model_refs: list[str] = field(default_factory=list)
    #: athenaeum#4190: pages this run created without a name comparison.
    names_not_compared: int = 0
    #: Such pages not yet written to the waiting list (a failed write).
    uncompared_unsaved: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Issue athenaeum#1144: refs whose Batch API submission was still running when
    # the run's wall-clock deadline arrived. Batch transport only. Distinct
    # from BOTH neighbours above: ``failed_files`` means "retry from scratch",
    # ``deferred_refs`` means "never submitted"; these are submitted, billed,
    # and collectable by a later run from the athenaeum#1143 handle. They are
    # therefore NOT drained this run (see ``files_processed_count``) and must
    # not read as wasted spend.
    in_flight_refs: list[str] = field(default_factory=list)
    # Issue athenaeum#1145: refs a PRIOR run submitted and this run collected and
    # consumed. They were never in this run's claim (their lease excluded
    # them), but they were drained by it, so ``files_processed_count`` counts
    # them — otherwise a collect-only run reads as having done nothing.
    collected_refs: list[str] = field(default_factory=list)
    # Issue athenaeum#1175: per-knob batch selection, resolved by
    # ``_resolve_run_config`` from ``librarian.batch.<knob>`` falling back to
    # the run-level ``batch_mode``. ``batch_mode`` itself becomes the OR of the
    # two — "is this a batch run at all" — so an operator who enables ONLY
    # ``librarian.batch.write`` gets a batch run without also setting the
    # global flag. Both default True so a RunContext built directly (tests,
    # in-process callers) behaves exactly as it did before per-knob selection.
    batch_classify: bool = True
    batch_write: bool = True
    #: athenaeum#4191: the excluded-record index the batch collect and submit share.
    batch_excluded_indexes: Any = None
    # Issue athenaeum#1146 AC7: every pending-batch reconciliation outcome this run
    # reached, counted by reason (``BatchCollectResult.reconciliation``). None
    # of them is silent: the map is rendered in the run summary and exported
    # as run state, so "3 kept in flight, 1 retired past retention, 2 refs
    # discarded as mutated" is readable without grepping the log.
    batch_reconciliation: dict[str, int] = field(default_factory=dict)
    beyond_window: int = 0
    processed_count: int = 0
    deadline_tripped: bool = False
    #: athenaeum#4159: batch results were still being applied when a deadline
    #: (run or entity share) stopped them between files.
    batch_deadline_tripped: bool = False
    #: athenaeum#4159: how many failed / in-flight refs the collect phase added.
    #: They are not in this run's window, so they are not subtracted from it.
    collect_failed: int = 0
    collect_in_flight: int = 0
    #: athenaeum#4222: refs waiting because a batch request errored.
    request_error_waiting: set[str] = field(default_factory=set)
    #: athenaeum#4192: collect pending batches and compile nothing else.
    poll_only: bool = False
    #: athenaeum#4189: batches this run did not poll because they are backing off.
    backed_off_batches: set[str] = field(default_factory=set)
    #: athenaeum#4188: files of a batch only its reservation record names.
    orphaned_refs: set[str] = field(default_factory=set)
    #: athenaeum#4189: ``id:attempts:reason`` per batch this run retired.
    retired_batches: list[str] = field(default_factory=list)
    #: athenaeum#4159: True while a delivered signal should commit partial work
    #: (the entity phase, including the pending-batch collect).
    interrupt_commit: bool = False
    #: athenaeum#4159: seconds spent before the run deadline started counting.
    pre_deadline_secs: float | None = None
    #: The instant the phases ahead of the entity tier must have stopped by, on
    #: a run with raw intake waiting (``None``: they keep only their own shares).
    pre_entity_deadline: float | None = None
    #: True on an ordinary run, where the wiki scans run after the compile
    #: phases and a deadline they meet ends the run through finalize. False on a
    #: ``merge_only`` / ``cluster_only`` run, which keeps them first.
    scans_after_compile: bool = False
    #: Run-summary history, read once, for the triggered-tick scan skip.
    _scan_history: "list[dict[str, Any]] | None" = field(default=None, init=False, repr=False)
    #: Fingerprint of the wiki as the next scan will read it; dropped whenever
    #: a scan runs, since a scan may write.
    _wiki_inputs: str | None = field(default=None, init=False, repr=False)
    #: True on a triggered tick: the entity loop does not start a file its
    #: window cannot hold (see :meth:`next_file_will_not_fit`).
    entity_pace_guard: bool = False
    #: ``(mean, max)`` seconds a file from recent ticks: sizes the file window only.
    _pace_seed: "tuple[float, float] | None" = field(default=None, init=False, repr=False)
    #: When the entity loop last stood at a file boundary, and what each file took.
    _file_boundary: float | None = field(default=None, init=False, repr=False)
    _file_secs: list[float] = field(default_factory=list, init=False, repr=False)
    # Issue athenaeum#440: the entity phase stopped on its OWN runtime share rather than
    # on the run deadline. Deliberately distinct from ``deadline_tripped``:
    # that flag skips the auto-memory block and exits EXIT_GRACEFUL_PARTIAL
    # (75, issue athenaeum#897), which is the exact starvation this reserve
    # exists to prevent. An entity-budget stop is a
    # athenaeum#220-style deferral — remaining intake is resumable, the run continues
    # into C2-C4, and it exits 0 unless a LATER phase trips the real deadline.
    entity_budget_tripped: bool = False
    # Issue athenaeum#1135: the entity loop's ``spend.ceiling_tripped()`` check (a
    # metered-dollar or subscription-token day/run ceiling, NOT the plain
    # ``max_api_calls`` count) fired. Kept distinct from the generic
    # ``manifest_reason == "budget"`` bucket below so a spend-ceiling refusal
    # is separately greppable from an ordinary call-count budget trip — the
    # two used to be folded into one indistinguishable "budget" label.
    spend_ceiling_tripped: bool = False
    # Issue athenaeum#1135: the entity phase's own exit-reason token, mirroring the
    # ``reason=`` field it writes into ``ctx.run_profile`` (see
    # ``_run_entity_tier_phase``) -- stored here (rather than only inline in
    # the profile dict) so the finalize phase's zero-progress-refusal
    # predicate can read it without re-deriving the same classification.
    # ``None`` when the entity phase never ran at all (``cluster_only`` /
    # ``merge_only``), distinguishing "no entity phase" from "entity phase
    # completed cleanly" (``"completed"``).
    entity_exit_reason: str | None = None
    # Issue athenaeum#1177: the exception CLASS name of the most recent
    # entity-phase per-file failure this run (e.g. ``"BadRequestError"``),
    # set alongside every ``ctx.failed_files.append(raw.ref)`` in the entity
    # loop's per-file except blocks. Read by ``_run_entity_tier_phase`` when
    # classifying a run where every attempted call failed -- AC3 asks that
    # such a run's ``reason`` name the error class, not read as a plain
    # ``"completed"``. ``None`` when no file has failed this run.
    entity_last_failure_class: str | None = None
    # Issue athenaeum#1135: CLI ``--allow-degraded`` escape hatch. When True, a
    # zero-progress refusal (see ``EXIT_LIBRARIAN_REFUSAL``) still logs the
    # ``librarian-run-degraded`` marker line but the run exits 0 instead of
    # ``EXIT_LIBRARIAN_REFUSAL`` -- the explicit opt-in for a deliberate
    # deterministic-phases-only / budget-starved run (AC3).
    allow_degraded: bool = False
    # Issue athenaeum#1136: which kind of caller this run declares itself as, for
    # spend-ledger attribution (``athenaeum spend --by-provider`` groups by
    # this value). ``None`` until ``_resolve_run_config`` resolves it (CLI
    # ``--run-type`` > ``ATHENAEUM_RUN_TYPE`` env > ``spend.RUN_TYPE_LIBRARIAN``
    # -- unchanged default, see ``librarian_run_type``); every write site
    # downstream reads the RESOLVED ``ctx.run_type``, never the raw
    # constructor argument, so it is never ``None`` by the time either
    # ledger-write site (the SIGTERM/SIGINT partial-commit path and the
    # normal end-of-run write) uses it.
    run_type: str | None = None
    raw_files: list[Any] = field(default_factory=list)
    # Issue athenaeum#663: raw files surfaced as STUCK this run — either they crossed the
    # consecutive-failure threshold this run, or they were already over it and
    # were skipped. Each entry is
    # ``{"ref", "failures", "action", "error"}``. Exported to
    # ``out_run_stats["stuck_files"]`` and counted in the entity run-profile so
    # a permanently-failing file is machine-detectable, not merely logged.
    stuck_files: list[dict[str, Any]] = field(default_factory=list)
    # Issue athenaeum#898: raw files QUARANTINED this run — moved out of the
    # discovery set after crossing the consecutive bound-violation threshold.
    # Each entry is the :func:`athenaeum.quarantine.quarantine_file` ledger
    # record. Exported to ``out_run_stats["quarantined_files"]``, mirroring
    # ``stuck_files`` — a materially heavier disposition than "stuck", so it
    # is a separate list, not folded into it.
    quarantined_files: list[dict[str, Any]] = field(default_factory=list)
    # Issue athenaeum#1185: raw refs skipped THIS run because they are still
    # within their exponential-backoff window (already failed at least once,
    # not yet stuck) — distinct from ``stuck_files`` (permanently skipped,
    # threshold crossed) and ``failed_files`` (attempted and failed THIS
    # run). Exported to ``out_run_stats["backoff_skipped_files"]``, same
    # convention as the two lists above.
    backoff_skipped_files: list[str] = field(default_factory=list)
    #: athenaeum#4375: when each of ``backoff_skipped_files`` may be tried again.
    held_until: list[str] = field(default_factory=list)
    # Issue athenaeum#2363 addendum: raw refs held OUT of this run's intake
    # window because they are a never-ingest match already recorded in the
    # window-holdout ledger (`_load_never_ingest_holdouts`) with a matching
    # content hash — distinct from ``stuck_files``/``backoff_skipped_files``
    # above: a never-ingest hold-out is never a failure, never counted
    # toward the athenaeum#663 threshold, and never subject to athenaeum#1185
    # backoff. Each entry is ``{"ref", "detail"}``. Exported to
    # ``out_run_stats["never_ingest_held_out_files"]``, same convention as
    # the lists above, so this hold-out is surfaced loudly rather than
    # silently swallowed.
    never_ingest_held_out_files: list[dict[str, Any]] = field(default_factory=list)
    # athenaeum#3316: ``source/filename`` refs of raw files set aside this run because
    # they declare an unaccepted format version. Exported to
    # ``out_run_stats["unsupported_format_files"]`` and counted in the entity
    # run-profile as ``unsupported_format=N``.
    unsupported_format_files: list[str] = field(default_factory=list)

    # --- auto-memory / retire handoff -------------------------------------
    merged_entries: list = field(default_factory=list)

    # --- finalize-phase handoff --------------------------------------------
    files_processed_count: int = 0
    #: Issue athenaeum#2736: auto-memory raw files this run actually drained
    #: (moved into a wiki page and retired). They live under the
    #: ``raw/auto-memory`` intake, NOT in ``raw_files`` (the entity-tier
    #: queue), so ``files_processed_count`` could never see them.
    auto_memory_drained_count: int = 0
    # Issue athenaeum#899: the zero-yield predicate's verdict for THIS run and the
    # persisted consecutive-zero-yield count as of this run (post-update).
    # Both stay ``None`` until ``_run_finalize_phase`` evaluates the
    # predicate — never on the early deadline-trip exit paths (their
    # ``emit_run_summary`` call happens BEFORE finalize runs, so the
    # zero-yield fields are correctly absent from that summary line, per the
    # issue's Plan: the predicate lives in the finalize path only).
    zero_yield_tripped: bool | None = None
    zero_yield_consecutive: int | None = None

    # Issue athenaeum#1283: the athenaeum#1135 zero-progress-refusal predicate's
    # verdict for THIS run, computed ONCE in ``_run_finalize_phase`` (as soon
    # as ``entity_exit_reason`` and ``files_processed_count`` are both final
    # — the same point ``zero_yield_tripped`` above is evaluated) and stored
    # here so every later consumer in the SAME run — the ``emit_run_summary``
    # ledger write, the ``librarian-run-degraded`` marker line, and the
    # ``EXIT_LIBRARIAN_REFUSAL`` exit-code check — reads this stored verdict
    # rather than each re-deriving it from ``_librarian_run_refusal_tripped``.
    # ``None`` (mirroring ``zero_yield_tripped``'s own ``None`` contract)
    # means "not yet evaluated" — true for the whole run until finalize
    # reaches that point, never coerced to ``False``, so a consumer can tell
    # "evaluated, not a refusal" from "never evaluated". This is the
    # persisted half of the athenaeum#1283 fix: athenaeum#1135 already computed this
    # verdict correctly at run time but never made it outlive the run —
    # ``status.py`` cannot read a value that was never durable, only ever a
    # log line. See ``run_summary_log.REFUSAL_FIELD`` for the durable form.
    librarian_refusal: bool | None = None

    # Issue athenaeum#2536: the oversized-page backlog block
    # (``status.build_page_recompile_backlog``) measured by the athenaeum#310
    # page-size guardrail near the end of ``run()`` — the SAME single wiki
    # walk, so surfacing the backlog in the run summary costs no extra read
    # (``status.scan_page_backlog`` produces the byte buckets that guardrail
    # warns on AND the chars-based candidate scan in one pass). Stashed here
    # rather than recomputed in ``emit_run_summary`` for exactly that
    # reason. ``None`` means "never measured on this run" — true of every
    # early-exit path that emits a summary before the guardrail runs
    # (``stop_on_deadline``, the cluster-only/merge-only exits) — and omits
    # the ledger key entirely rather than writing a falsely-healthy zero;
    # see ``run_summary_log.build_page_recompile_entry``.
    page_recompile_backlog: dict[str, Any] | None = None

    # Issue athenaeum#1184: cost/matches-per-file regression instrumentation.
    # ``total_matched`` sums ``ProcessingResult.matched`` (Tier-1 fan-out) across
    # every file the SYNCHRONOUS entity loop processed to completion.
    # ``total_files_acted`` counts files that produced at least one create OR
    # update — the "files that produced actions" denominator the issue calls
    # out by name, a STRICT SUBSET of ``files_processed_count`` (files the
    # loop DRAINED to a terminal outcome this run, whether or not they acted
    # — see ``files_processed_count``'s own comment above).
    # Both are best-effort over the synchronous path only: the batch-API
    # transport (``ctx.batch_mode``, off by default) reports only aggregate
    # created/updated counts with no per-file granularity, so a batch run
    # leaves both at 0 — documented, not silently wrong, in
    # ``run_summary_log.compute_run_economics``.
    total_matched: int = 0
    total_files_acted: int = 0

    # Issue athenaeum#1982: uid-bind accumulators, same best-effort
    # "synchronous path only" scope as ``total_matched`` above — sums
    # ``ProcessingResult.uid_bound``/``uid_bind_unresolved``/
    # ``uid_bind_mismatch`` across every file the synchronous entity loop
    # processed to completion. Rendered into the entity profile segment
    # (``uid_bound`` unconditionally, beside created/updated/escalated;
    # the other two only when non-zero, mirroring the degraded/truncated
    # convention), from which the durable athenaeum#1102 ledger carries
    # them forward like every other phase field.
    total_uid_bound: int = 0
    total_uid_bind_unresolved: int = 0
    total_uid_bind_mismatch: int = 0

    # Issue athenaeum#1291 AC3: sources that had pending intake this run and
    # received ZERO slots in the max_files window. Empty on every run where
    # the whole discovered set fit (and on merge-only/cluster-only runs, whose
    # entity phase never fills a window at all). Rendered into the entity
    # profile segment, from which the durable athenaeum#1102 ledger carries it
    # forward as the state `emit_run_summary` computes a consecutive-run
    # streak over.
    starved_sources: list[str] = field(default_factory=list)

    # Issue athenaeum#1295: per-source count of files this run actually
    # PROCESSED (deleted + committed via `raw.path.unlink()`, mirroring
    # `processed_count` itself) -- as opposed to `starved_sources` above,
    # which counts scheduled SLOTS. Accumulated alongside `processed_count`
    # in the entity loop's per-file success path; NOT incremented on
    # `dry_run` (dry-run never unlinks a file, so it would otherwise read
    # every source as processing zero files regardless of budget). Read
    # against `pending_by_source`/`selected_by_source` (both local to
    # `_run_entity_tier_phase`) once the loop ends to compute
    # `stalled_sources` below.
    processed_by_source: dict[str, int] = field(default_factory=dict)

    # Issue athenaeum#1295: sources that had pending intake AND a nonzero
    # slot count in this run's max_files window (so athenaeum#1291's
    # zero-slot `starved_sources` does not name them) but for which ZERO
    # files were actually processed -- the channel `round_robin_by_source`'s
    # interleaving softens (a mid-window budget trip has touched every
    # source) but cannot eliminate: a source whose slots consistently land
    # just past the point `max_runtime`/`max_api_calls` stops the loop gets
    # touched every run and advances on none of them. Deliberately a
    # SEPARATE field from `starved_sources` -- see `STALL_FIELD`'s module
    # docstring in run_summary_log.py for why the two must never be
    # conflated. Empty on every run where the whole discovered set was
    # processed within budget (and on merge-only/cluster-only/dry-run runs).
    # Rendered into the entity profile segment (`STALL_FIELD`), from which
    # the durable athenaeum#1102 ledger carries it forward as the state
    # `emit_run_summary` computes its own consecutive-run streak over.
    stalled_sources: list[str] = field(default_factory=list)

    # Issue athenaeum#1248: page-size-invariant log_demote moves. UNLIKE
    # total_matched (documented as synchronous-only above), this counter
    # covers BOTH transports: the synchronous entity loop (summed the same
    # way total_degraded/total_truncated are, below) AND the batch-API
    # transport's two independent merge-dispatch sites (assembly + the
    # sync_merges finalize fallback in athenaeum.batch), via
    # BatchRunResult.oversize_log_demoted / BatchCollectResult.oversize_log_demoted.
    # Issue athenaeum#2550 removed this field's two siblings,
    # total_oversize_suppressed and total_oversize_split.
    total_oversize_log_demoted: int = 0

    #: Issue athenaeum#1866: run-wide counts of tier-0 person-hint verdicts,
    #: keyed by the same closed vocabulary as
    #: ``ProcessingResult.person_hint_decisions`` (``not_asserted`` /
    #: ``merged`` / ``citation_only`` / ``subject_mismatch`` / ``dropped``).
    #: Summed the same way ``total_degraded``/``total_matched`` are, below —
    #: synchronous entity-loop only (the batch transport does not run the
    #: person-registry step at all — see athenaeum#1866's "out of scope").
    total_person_hint_verdicts: dict[str, int] = field(default_factory=dict)

    # Issue athenaeum#1627 (audit-on-touch): one counters accumulator shared
    # across every touch point this run makes (the entity/tier-3 phase, the
    # name-collision phase, ...) -- see
    # :class:`athenaeum.audit_on_touch.AuditOnTouchCounters`. The classify-
    # knob client is resolved lazily, at most once per run, the first time a
    # touch point actually needs one (mirrors `_run_wiki_dedup_phase`'s own
    # `_client` resolution: cheap when nothing this run ever touches an
    # existing page, and a provider misconfiguration degrades to "no audit
    # client" -- `skipped_unavailable` -- rather than aborting the run).
    audit_on_touch_counters: AuditOnTouchCounters = field(default_factory=AuditOnTouchCounters)
    audit_on_touch_client: Any = None
    audit_on_touch_client_resolved: bool = False
    audit_on_touch_model: str = ""
    #: athenaeum#3919: the run's store and the locations of its wiki and raw intake, so
    #: a phase hands a callee the store instead of the directory. :func:`run` always sets
    #: them. On a ``RunContext`` built without them, :func:`_wiki_res`, :func:`_raw_res`
    #: and :func:`_knowledge_store` raise ``TypeError``.
    knowledge_res: _storage.Resolved | None = None
    wiki_res: _storage.Resolved | None = None
    raw_res: _storage.Resolved | None = None
    #: The folder under the raw intake a run is limited to (see :func:`_raw_folder`).
    raw_folder: str | None = None

    def content_reader(self) -> ContentReader:
        """The reader of this run's store content, opened once (athenaeum#3486)."""
        if self._content_reader is None:
            self._content_reader = content_reader_for(self.knowledge_root, self.config)
        return self._content_reader

    def resolve_audit_on_touch_client(self) -> Any:
        """Lazily build (and cache) this run's audit-on-touch LLM client.

        Resolved at most once per run, against the ``classify`` knob --
        same knob :func:`athenaeum.audit.build_audit_report` (the
        ``athenaeum audit`` CLI) uses for the standalone pass this issue's
        inline hook shares a verdict shape with. A provider misconfiguration
        or any other resolution failure degrades to ``None`` (audit
        unavailable this run, every touch counts ``skipped_unavailable``)
        rather than raising -- mirrors `_run_wiki_dedup_phase`'s own
        Gate-2-unavailable degrade for the exact same knob.

        ``ctx.batch_mode`` (resolved by the time either touch point calls
        this -- see ``run()``'s ``ctx.batch_mode = ctx.batch_classify or
        ctx.batch_write`` assignment) short-circuits to ``None`` WITHOUT
        attempting ``build_llm_client`` at all: :func:`athenaeum.audit.audit_page`
        always makes a SYNCHRONOUS ``messages.create`` call, and a batch
        run's entire point is routing LLM traffic through the async Batch
        API instead -- audit-on-touch has no batch-transport path yet (a
        future issue's scope, not this one's), so it stays out of the way
        here rather than silently spending a synchronous call a batch run
        was configured specifically to avoid. Every touch this run still
        counts ``skipped_unavailable`` via the same degrade path.
        """
        if self.audit_on_touch_client_resolved:
            return self.audit_on_touch_client
        self.audit_on_touch_client_resolved = True
        if self.batch_mode:
            self.audit_on_touch_client = None
            return None
        try:
            from athenaeum.config import DEFAULT_CLASSIFY_MODEL, resolve_model
            from athenaeum.provider import build_llm_client

            self.audit_on_touch_model = resolve_model(
                "classify", "ATHENAEUM_CLASSIFY_MODEL", DEFAULT_CLASSIFY_MODEL, self.config
            )
            self.audit_on_touch_client = build_llm_client(
                self.config,
                aspect="compile",
                knob="classify",
                api_key=self.api_key,
                max_retries=3,
                # Issue athenaeum#3297: resolve the store's list here when this runs
                # before ``_run_preconditions`` set it, so the default is never "any".
                allowed_providers=(
                    self.allowed_providers
                    if self.allowed_providers is not None
                    else store_allowed_providers(self.config)
                ),
            )
        except Exception as exc:  # noqa: BLE001 - mirrors the wiki-dedup degrade
            log.warning(
                "audit-on-touch: no LLM client (%s); every touch this run "
                "counts skipped_unavailable and proceeds unaudited",
                exc,
            )
            self.audit_on_touch_client = None
        return self.audit_on_touch_client

    def build_audit_hook(self) -> "Callable[[str, Path, dict[str, Any], str], object]":
        """Build the ``tier3_derive_actions``/``process_batch_run``-shaped
        ``audit_hook`` closure for THIS run (issue athenaeum#1627) — the ONE
        place this closure is built, reused by both transports (the
        synchronous entity loop's :func:`process_one` call and the Batch API
        transport's :func:`athenaeum.batch.process_batch_run` call) so a
        tier-3 merge is re-audited before it rewrites a page regardless of
        which transport reaches it.

        A plain closure — not a direct import — deliberately: neither
        :mod:`athenaeum.tiers` nor :mod:`athenaeum.batch` may import
        :mod:`athenaeum.audit_on_touch` (that module imports
        :mod:`athenaeum.audit`, which imports :mod:`athenaeum.batch` at
        module scope, which imports :mod:`athenaeum.tiers` — a direct edge
        from either back to ``audit_on_touch`` would close that cycle; see
        ``tier3_derive_actions``'s own docstring). Resolves the audit
        client/model/freshness window ONCE per call to this method (the
        client itself is cached across calls via
        :meth:`resolve_audit_on_touch_client`) — cheap to call once per
        phase.
        """
        from athenaeum.config import resolve_audit_on_touch_freshness_hours

        client = self.resolve_audit_on_touch_client()
        model = self.audit_on_touch_model
        counters = self.audit_on_touch_counters
        freshness_hours = resolve_audit_on_touch_freshness_hours(self.config)
        run_now = self.now

        def _hook(uid: str, path: Path, meta: dict[str, Any], body: str) -> None:
            from athenaeum.audit_on_touch import audit_on_touch

            kwargs: dict[str, Any] = {"freshness_hours": freshness_hours}
            if run_now is not None:
                kwargs["now"] = lambda: run_now
            audit_on_touch(
                client,
                uid=uid,
                path=path,
                meta=meta,
                body=body,
                model=model,
                counters=counters,
                **kwargs,
            )

        return _hook

    def note_outcome(
        self, target: "RawFile | Path", outcome: str, reason: str | None = None
    ) -> None:
        """Record one named file's fate (athenaeum#3223); a no-op off a targeted run.

        ``path`` is POSIX and relative to the raw root, so the caller can match a
        row to the file it named; ``ref`` is the librarian's own short reference
        (``<source>/<name>``) for a discovered raw, and the path for any other.
        """
        if not self.targeted:
            return
        path = target.path if isinstance(target, RawFile) else target
        rel = _raw_target_ref_in(self, path)
        self.file_outcomes.append(
            {
                "ref": target.ref if isinstance(target, RawFile) else rel,
                "path": rel,
                "outcome": outcome,
                "reason": reason,
            }
        )

    def deadline_exceeded(self) -> bool:
        return self.run_deadline is not None and time.monotonic() >= self.run_deadline

    def note_deadline_stop(self, phase: str) -> None:
        """Record that the run deadline stopped *phase*.

        The run deadline covers the whole run: once it has passed, no later
        phase starts new work (each is gated on ``deadline_tripped``), finalize
        still commits and writes the summary, and the run exits
        ``EXIT_GRACEFUL_PARTIAL`` (75).
        """
        if not self.deadline_tripped:
            log.warning(
                "librarian: wall-clock deadline (%ss) reached at %s; no "
                "further phase starts new work (resumable)",
                self.max_runtime,
                phase,
            )
        self.deadline_tripped = True

    def deadline_watch(self, phase: str, *, total: int | None = None) -> DeadlineWatch:
        """A stop check on the run deadline for *phase*'s loop, logging progress each minute."""
        return DeadlineWatch(
            phase,
            self.run_deadline,
            total=total,
            interval_s=resolve_heartbeat_interval(self.config),
        )

    def note_batch_deadline_trip(self) -> None:
        """Classify a between-files batch stop (athenaeum#4159).

        Past the run deadline it is a deadline trip (exit 75). Otherwise only the
        entity share is spent: later phases still run.
        """
        self.batch_deadline_tripped = True
        if self.deadline_exceeded():
            self.deadline_tripped = True
        else:
            self.entity_budget_tripped = True

    def batch_file_counter(self) -> Callable[[RawFile, int, int, int], None]:
        """Count each file a batch apply finalizes, as it finishes (athenaeum#4159).

        Live so an interrupt reports the files already done. The C/U/E totals
        are reassigned from the apply's own result once it returns.
        """

        def _done(raw: RawFile, created: int, updated: int, escalated: int) -> None:
            self.processed_count += 1
            self.processed_by_source[raw.source] = (
                self.processed_by_source.get(raw.source, 0) + 1
            )
            self.total_created += created
            self.total_updated += updated
            self.total_escalated += escalated

        return _done

    def entity_budget_exceeded(self) -> bool:
        """True once the entity phase has spent its share of the run window (athenaeum#440)."""
        return (
            self.entity_deadline is not None
            and time.monotonic() >= self.entity_deadline
        )

    def next_file_will_not_fit(self) -> bool:
        """True when the entity window cannot hold one more file at this run's pace.

        Asked once at each file boundary of the entity loop. The window used to
        be checked only for having ended, so the last file started with a
        second to spare and ran its whole length past the deadline.

        The first file of a run always starts: a run that reached the entity
        tier with its window open compiles something, however slow the files
        of an earlier run were. After that a file is expected to take this
        run's mean plus half the gap to the slowest of its last five files: a
        typical file, with some allowance for an uneven run, not the worst
        file seen. Nothing from an earlier run enters the estimate, so one
        slow file cannot hold later ticks back. Off unless
        :attr:`entity_pace_guard` is set.
        """
        if not self.entity_pace_guard or self.entity_deadline is None:
            return False
        now = time.monotonic()
        if self._file_boundary is None:
            self._file_boundary = now
            return False
        self._file_secs.append(now - self._file_boundary)
        self._file_boundary = now
        mean = sum(self._file_secs) / len(self._file_secs)
        expected = mean + (max(self._file_secs[-5:]) - mean) / 2
        return now + expected > self.entity_deadline

    def tick_heartbeat(self) -> None:
        # Issue athenaeum#526 (H10): refresh the run lock's heartbeat at phase/file
        # boundaries so ``heartbeat_age_seconds`` reflects PROGRESS, not
        # merely the acquire time.
        if self.heartbeat is not None:
            self.heartbeat()

    def export_run_stats(self) -> None:
        if self.out_run_stats is not None:
            self.out_run_stats["phase_durations"] = {
                k: dict(v) for k, v in self.phase_durations.items()
            }
            self.out_run_stats["beyond_window"] = self.beyond_window
            self.out_run_stats["deferred_refs"] = list(self.deferred_refs)
            self.out_run_stats["failed_files"] = list(self.failed_files)
            # Issue athenaeum#1144: batch refs left running at the run deadline,
            # machine-detectable alongside the other run-state lists rather
            # than requiring a consumer to parse the run-summary line.
            self.out_run_stats["in_flight_refs"] = list(self.in_flight_refs)
            # Issue athenaeum#1145: refs collected from a prior run's batch.
            self.out_run_stats["collected_refs"] = list(self.collected_refs)
            # Issue athenaeum#1146 AC7: the reconciliation tally, machine-detectable
            # rather than only rendered into the run-summary line.
            self.out_run_stats["batch_reconciliation"] = dict(self.batch_reconciliation)
            # Issue athenaeum#663: stuck files (crossed the consecutive-failure threshold
            # or skipped because they already had) as machine-detectable state,
            # so a consumer can distinguish a permanent no-progress loop from a
            # one-off failure without parsing log text.
            self.out_run_stats["stuck_files"] = list(self.stuck_files)
            # Issue athenaeum#898: quarantined files (moved out of the discovery set
            # this run) as machine-detectable state, mirroring stuck_files above.
            self.out_run_stats["quarantined_files"] = list(self.quarantined_files)
            # Issue athenaeum#1185: refs skipped this run because they are still
            # within their exponential-backoff window, mirroring stuck_files/
            # quarantined_files above.
            self.out_run_stats["backoff_skipped_files"] = list(
                self.backoff_skipped_files
            )
            # Issue athenaeum#2363 addendum: never-ingest raws held out of this
            # run's intake window, mirroring stuck_files/backoff_skipped_files
            # above — never a failure, never counted toward the athenaeum#663
            # threshold, surfaced here so it is machine-detectable rather than
            # silently swallowed.
            self.out_run_stats["never_ingest_held_out_files"] = list(
                self.never_ingest_held_out_files
            )
            # athenaeum#3316: files set aside for an unaccepted format version,
            # named (left on disk; counted again on every run).
            self.out_run_stats["unsupported_format_files"] = list(
                self.unsupported_format_files
            )
            # Issue athenaeum#669: surface the entity-phase share yield (athenaeum#440) as
            # machine-detectable run state. A duration-based detector flags a capped run by
            # DURATION (`LIBRARIAN_CAP_DEADLINE`), which the athenaeum#440 yield made inert
            # — the entity phase now yields at its share and the run ends well
            # under the cap, so a athenaeum#440-shaped stall goes undetected. Emitting the
            # flag lets a consumer distinguish "entity yielded on purpose" from
            # "API budget exhausted" WITHOUT parsing WARNING text or the deferred
            # manifest header. The boolean alone can't judge whether the backlog
            # is growing, so the files-claimed / files-deferred counts ride
            # alongside it (this run's compiled count and the intake the yield
            # deferred). This is purely additive observability — the yield
            # BEHAVIOR from athenaeum#440 is unchanged.
            self.out_run_stats["entity_budget_tripped"] = self.entity_budget_tripped
            self.out_run_stats["entity_files_claimed"] = self.processed_count
            self.out_run_stats["entity_files_deferred"] = len(self.deferred_refs)
            # Issue athenaeum#899: the zero-yield alarm's verdict, machine-detectable
            # alongside the other run-state flags above rather than requiring a
            # consumer to parse the WARNING text or the run-summary line.
            # ``None`` (not yet evaluated — e.g. an early deadline-trip exit,
            # or dry-run) is exported as-is rather than coerced to ``False``,
            # so a consumer can tell "not zero-yield" from "not evaluated".
            self.out_run_stats["zero_yield"] = self.zero_yield_tripped
            # Issue athenaeum#1283: the athenaeum#1135 zero-progress-refusal verdict,
            # exported alongside ``zero_yield`` right above for the same
            # reason — machine-detectable without parsing the
            # ``librarian-run-degraded`` WARNING text. ``None`` (not yet
            # evaluated) is exported as-is, mirroring ``zero_yield`` again.
            self.out_run_stats["librarian_refusal"] = self.librarian_refusal
            # Issue athenaeum#1184: machine-detectable alongside the other run-state
            # flags above, rather than requiring a consumer to parse the
            # run-summary line for the fan-out/acted-files counts.
            self.out_run_stats["matched"] = self.total_matched
            self.out_run_stats["files_acted"] = self.total_files_acted
            # Issue athenaeum#1291 AC3: sources that got zero slots this run,
            # machine-detectable alongside the other run-state lists above
            # rather than only as a token in the run-summary line.
            self.out_run_stats["starved_sources"] = list(self.starved_sources)
            # Issue athenaeum#1295: sources that got slots but processed zero
            # files this run -- the AC1 signal, mirroring how
            # `starved_sources` is exported immediately above.
            self.out_run_stats["stalled_sources"] = list(self.stalled_sources)
            # Issue athenaeum#3223: the per-file fate of each file a targeted run
            # was asked to compile (absent on every other run, so their stats keep their shape).
            if self.targeted:
                self.out_run_stats["file_outcomes"] = [dict(o) for o in self.file_outcomes]

    def emit_run_summary(self) -> None:
        if self.summary_emitted:
            return
        self.summary_emitted = True
        # athenaeum#3293: the dropped files left alone, each named once a run.
        try:
            held = _knowledge_store(self).raw.held(self.config)
            if held:
                log.warning(
                    "librarian-held-drops count=%d files=%s -- left in place: access: "
                    "drops: names nobody for them",
                    len(held),
                    ",".join(held),
                )
                self.run_profile.append(
                    ("held-drops", 0.0, {"reason": "completed", "held_drops": len(held)})
                )
        except Exception as exc:  # noqa: BLE001 — a count must not fail a run
            log.warning("run-summary: held drops not counted: %s", type(exc).__name__)
        # Issue athenaeum#1620 (AC3): append the run-scoped T1-screened vs.
        # written-unscreened census as its own phase entry, BEFORE
        # `_render_run_summary` below — `run_profile` is exactly the shared
        # input both the prose line and the durable JSONL ledger record
        # (`run_summary_log.build_run_summary_ledger_record`) already
        # consume uniformly, so appending here is the only wiring this
        # needs; no change to either renderer. Wrapped like every other
        # observability block in this method: pure reporting, never allowed
        # to affect a run's outcome. Omitted entirely when the census is
        # all-zero (no merge-proposal writer ran this call at all — e.g. a
        # merge-only run over an empty cluster set, or a run that never
        # reached the entity/merge phases) — the same "omit, don't report a
        # hollow zero" convention `build_run_summary_ledger_record` already
        # uses for `economics`/`alerts`, and required here so a run with
        # genuinely nothing to report keeps an unchanged, empty run_profile
        # (several existing tests assert exactly that).
        try:
            _t1_census = get_t1_census()
            if _t1_census.screened or _t1_census.unscreened_by_reason:
                self.run_profile.append(("t1-screen", 0.0, _t1_census.as_profile_fields()))
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: t1 census skipped: %s", exc)
        # athenaeum#3168: one counter per discarding rule, rule names only
        # (never a value or a hash of one); omitted when nothing was discarded.
        try:
            _discards = discard_counts()
            if _discards:
                self.run_profile.append(("discard", 0.0, {"reason": "completed", **_discards}))
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: discard counters skipped: %s", exc)
        # athenaeum#3178: the raw-intake screening phase. Counts and paths only; with
        # the hold off, each raw file left unscreened (and so committed as it is) is
        # named. Omitted when no routing or discard rule is configured.
        try:
            if self.raw_screen is not None and self.raw_screen.active:
                self.run_profile.append(
                    ("raw-screen", 0.0, self.raw_screen.profile_fields())
                )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: raw screening report skipped: %s", exc)
        # athenaeum#3174: pages written per vault -- vault names and counts only,
        # never a title or body; omitted when no page went to a vault.
        try:
            _vault_pages = vault_page_counts()
            if _vault_pages:
                self.run_profile.append(
                    ("vault-pages", 0.0, {"reason": "completed", **_vault_pages})
                )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: vault page counts skipped: %s", exc)
        # athenaeum#4160: an unsealed or unwritable access decision log; omitted when sealed.
        try:
            from athenaeum.access import run_log_report

            _access_log = run_log_report(cache_dir=_resolve_cache_dir(self.cache_dir))
            if _access_log:
                self.run_profile.append(
                    ("access-log", 0.0, {"reason": "completed", **_access_log})
                )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: access log report skipped: %s", exc)
        # Issue athenaeum#2615: per-surface git pull/push outcomes (omitted
        # entirely when no extra git-backed surface took part, so a run with
        # no extra surfaces keeps an unchanged run_profile).
        try:
            if self.surface_sync.results:
                self.run_profile.append(
                    ("surface-sync", 0.0, self.surface_sync.as_profile_fields())
                )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: surface sync skipped: %s", exc)
        # Issue athenaeum#1627 (audit-on-touch): append the run-scoped
        # audited/skipped_fresh/skipped_unavailable/coordinates_filled/
        # coordinates_undeterminable counters as their own phase entry —
        # same "omit, don't report a hollow zero" convention as the
        # t1-screen block immediately above (a run that never touched an
        # existing page — e.g. merge-only over an empty cluster set, or a
        # run with the name-collision scan disabled and no tier-3 updates —
        # keeps an unchanged run_profile).
        try:
            if not self.audit_on_touch_counters.is_zero:
                self.run_profile.append(
                    ("audit_on_touch", 0.0, self.audit_on_touch_counters.as_profile_fields())
                )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: audit-on-touch counters skipped: %s", exc)
        # Issue athenaeum#567: attribute the operator-fragment + shipped-prompt bytes
        # this run used, on the same greppable line. Computing them touches
        # the wiki (fragment reads) and the prompt registry — neither may
        # ever change an exit code, so any failure degrades to omitting the
        # key, never raises.
        try:
            _frag_wiki = _wiki_res(self)
            frag_state: "dict[str, tuple[str, bool]] | None" = schema_fragment_state(
                _frag_wiki.store, location=_frag_wiki.location
            )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive; helper is hardened
            log.debug("run-summary: schema_fragment_state skipped: %s", exc)
            frag_state = None
        # Issue athenaeum#2590: per-type guidance attribution, same
        # never-raise posture as the fragment state above.
        try:
            type_guidance: "dict[str, str] | None" = type_guidance_state(_wiki_store(self))
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: type_guidance_state skipped: %s", exc)
            type_guidance = None
        try:
            from athenaeum.relevance_policy import policy_hash_token

            _hash_wiki = _wiki_res(self)
            relevance_hash: "str | None" = policy_hash_token(
                _hash_wiki.store, location=_hash_wiki.location
            )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: relevance policy hash skipped: %s", exc)
            relevance_hash = None
        try:
            from athenaeum.prompt_registry import prompt_manifest_hash

            manifest_hash: "str | None" = prompt_manifest_hash()
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: prompt_manifest_hash skipped: %s", exc)
            manifest_hash = None
        # Issue athenaeum#1291 AC3: how many CONSECUTIVE runs each of this
        # run's zero-slot sources has been starved, computed against the
        # durable athenaeum#1102 ledger BEFORE this run's own record is
        # appended below (so the run is never counted against itself — the
        # same ordering `build_economics_and_alerts` relies on). Wrapped like
        # the two blocks above: pure observability, never affects an outcome.
        starved_streaks: dict[str, int] = {}
        try:
            starved_streaks = read_starvation_streaks(self.starved_sources)
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: starvation streaks skipped: %s", exc)
        # Issue athenaeum#1295: the processing-stall channel's own streak,
        # computed the same way and against the same pre-append ledger read
        # as `starved_streaks` above -- a SEPARATE dict, from a SEPARATE
        # field, so the two channels are never merged into one count.
        stall_streaks: dict[str, int] = {}
        try:
            stall_streaks = read_stall_streaks(self.stalled_sources)
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: stall streaks skipped: %s", exc)
        log.info(
            "%s",
            _render_run_summary(
                self.run_profile,
                schema_fragments=frag_state,
                type_guidance=type_guidance,
                relevance_policy_hash=relevance_hash,
                prompt_manifest_hash=manifest_hash,
                zero_yield_consecutive=self.zero_yield_consecutive,
                starved_streaks=starved_streaks,
                stall_streaks=stall_streaks,
                pre_deadline_secs=self.pre_deadline_secs,
            ),
        )
        # Surfaced on the SAME log.warning channel the zero-yield / stuck-file
        # / economics-regression alarms already use, for the same reason: an
        # operator's existing nightly log sweep catches it with no new channel
        # to watch. This is the signal `beyond_window`'s bare count could not
        # give — it names the source AND says the exclusion is not transient.
        for source, streak in sorted(starved_streaks.items()):
            if streak >= STARVATION_STREAK_THRESHOLD:
                log.warning(
                    "%s source=%s consecutive_runs=%d (threshold %d) — pending "
                    "intake received zero slots in the max_files window on "
                    "every one of those runs; issue athenaeum#1291",
                    STARVATION_ALERT_PREFIX,
                    source,
                    streak,
                    STARVATION_STREAK_THRESHOLD,
                )
        # Issue athenaeum#1295: the processing-stall alarm, on the SAME
        # channel with a DISTINCT prefix (`STALL_ALERT_PREFIX`) so it is
        # separately greppable from the athenaeum#1291 WARNING immediately
        # above -- this one means "the scheduler gave it slots", the other
        # means "the scheduler didn't".
        for source, streak in sorted(stall_streaks.items()):
            if streak >= STALL_STREAK_THRESHOLD:
                log.warning(
                    "%s source=%s consecutive_runs=%d (threshold %d) — pending "
                    "intake received nonzero slots in the max_files window but "
                    "zero files were processed on every one of those runs "
                    "(a mid-window max_runtime/max_api_calls trip landed past "
                    "this source's turn); issue athenaeum#1295",
                    STALL_ALERT_PREFIX,
                    source,
                    streak,
                    STALL_STREAK_THRESHOLD,
                )
        # Issue athenaeum#1184: cost/matches-per-file regression economics,
        # computed from this run's counters and ratcheted against the
        # ledger's own trailing history BEFORE this run's record is
        # appended (see `build_economics_and_alerts`'s docstring). Wrapped
        # exactly like the two blocks above -- pure observability, must
        # never affect a run's outcome.
        economics = None
        econ_alerts: list = []
        try:
            economics, econ_alerts = build_economics_and_alerts(
                files_processed=self.files_processed_count,
                files_acted=self.total_files_acted,
                matched=self.total_matched,
                calls=self.usage.api_calls,
                merge_calls=self.usage.merge_calls,
                merge_echoed_chars=self.usage.merge_echoed_chars,
                cost_usd=self.usage.notional_cost_usd,
            )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: economics computation skipped: %s", exc)
        # Surfaced via the SAME log.warning channel the zero-yield / stuck-
        # file / quarantine alarms already use (ZERO_YIELD_PREFIX et al
        # above) — an operator's existing nightly log sweep catches this
        # without a new channel to watch.
        for alert in econ_alerts:
            log.warning(
                "%s metric=%s value=%.4f baseline=%.4f ratio=%.2fx "
                "(threshold %.1fx over %d prior run(s)) — issue athenaeum#1184",
                REGRESSION_ALERT_PREFIX,
                alert["metric"],
                alert["value"],
                alert["baseline"],
                alert["ratio"],
                alert["threshold_ratio"],
                alert["samples"],
            )

        # Issue athenaeum#1102 (AC2): a durable, machine-readable SIBLING of the
        # prose line above — one JSONL record per run, appended under the
        # cache dir (see `run_summary_log.default_run_summary_ledger_path`'s
        # docstring for why not `wiki_root`). `write_run_summary_record`
        # never raises on its own (mirrors `spend.record_spend`'s contract),
        # but wrapped anyway — same defensive posture as the two `try`
        # blocks above: this is pure observability and must never affect a
        # run's outcome.
        # Issue athenaeum#1283: the athenaeum#1135 zero-progress-refusal verdict,
        # already computed once in ``_run_finalize_phase`` and stored on
        # ``self.librarian_refusal`` (see that field's docstring) — threaded
        # into the SAME durable record the economics/alerts above populate,
        # rather than a second ledger or a new state file, so a later run
        # (and ``status.py``, between runs) can see "this run refused to do
        # any work on an exhausted budget" from the ledger alone.
        #
        # THREE states, not two — this is the load-bearing distinction a
        # first cut of this issue got wrong (the record collapsed "never
        # evaluated" and "evaluated, not a refusal" into the same omitted
        # key, which made ``refusal_in_record`` misread an unevaluated
        # record as a confirmed-clean one). ``self.librarian_refusal`` is
        # ``None`` whenever THIS ``emit_run_summary`` call happens before
        # ``_run_finalize_phase`` ever sets it — the real, non-hypothetical
        # case is :meth:`stop_on_deadline`, which calls ``emit_run_summary``
        # and returns ``EXIT_GRACEFUL_PARTIAL`` straight to ``run()``'s
        # caller for a deadline trip in a pre-entity phase, never reaching
        # ``_run_finalize_phase`` at all (see that method's own comment); the
        # ``cluster_only``/``merge_only`` early-exit paths share the same
        # property. Only ``None`` omits the ``refusal`` key entirely (the
        # honest "cannot speak" absence); both ``True`` and ``False`` write
        # a record — ``{"tripped": True, "reason": ..., "files": 0}`` or
        # ``{"tripped": False}`` — so the reader can tell "evaluated and
        # clean" from "never evaluated" instead of inferring the former from
        # mere key absence. See :func:`~athenaeum.run_summary_log.
        # refusal_in_record` for the reader side of this contract.
        refusal: "dict[str, Any] | None" = None
        if self.librarian_refusal is not None:
            refusal = (
                {"tripped": True, "reason": self.entity_exit_reason, "files": 0}
                if self.librarian_refusal
                else {"tripped": False}
            )
        try:
            write_run_summary_record(
                self.run_profile,
                economics=economics,
                alerts=econ_alerts,
                refusal=refusal,
                # Issue athenaeum#2536 AC6: the oversized-page backlog this
                # run measured (see `page_recompile_backlog`'s own comment
                # for why it is read, not recomputed, here). The builder
                # returns None for an unmeasured run, which omits the key.
                page_recompile=build_page_recompile_entry(
                    self.page_recompile_backlog
                ),
            )
        except Exception as exc:  # noqa: BLE001 — pragma: no cover - defensive
            log.debug("run-summary: durable ledger write skipped: %s", exc)

    def stop_on_deadline(self, phase: str) -> int:
        """Commit partial progress and return EXIT_GRACEFUL_PARTIAL (75) when
        the deadline trips in a pre-entity phase — mirrors the athenaeum#337
        interrupt-checkpoint path's partial-commit shape, but keeps its OWN
        distinct exit code (issue athenaeum#897): a greppable partial commit,
        exit 75, resumable — never 124, which is reserved for an external
        kill. The deferred intake / un-run phases are picked up by the next
        run.

        The run-lock's ``flock`` is dropped by the CLI caller's ``finally`` on
        return (:meth:`RunLock.release`). Note "released" means only that the
        kernel ``flock`` is dropped — the ``.athenaeum.lock`` FILE is left on
        disk by design (``release`` never unlinks it; see
        :meth:`RunLock.release` and athenaeum#763). A residual lockfile naming
        this now-exited PID after the run is the normal steady state and blocks
        nothing — mutual exclusion is the kernel ``flock``, not the file's
        contents. Do NOT read "the lock still exists on disk" as "release
        failed"."""
        log.warning(
            "librarian: wall-clock deadline (%ds) exceeded during %s — "
            "committing partial progress and stopping (resumable, issue athenaeum#396)",
            self.max_runtime,
            phase,
        )
        if not self.dry_run:
            open_history_store(self.config, self.knowledge_root).snapshot(
                f"librarian: partial run (deadline {self.max_runtime}s exceeded "
                f"during {phase})",
            )
            # Issue athenaeum#761: this is the phase-boundary / C4 deadline exit —
            # it returns to run()'s caller BEFORE _run_finalize_phase (and the
            # cluster_only / merge_only returns), which are the OTHER sites that
            # call _maybe_push_after_run. Every stop_on_deadline call site
            # (wiki-dedup boundary, merge_only catch, auto-memory catch,
            # post-compile boundary) routes through here, so pushing HERE — right
            # after the partial-progress commit — is what covers them all. Without
            # this, a run that trips the deadline at a phase boundary commits
            # locally and never pushes, defeating librarian.push_after_run and
            # stranding commits on one machine (26 commits over 3 days, 2026-08-02→05).
            # push_after_run is resolved to a concrete bool by _resolve_run_config,
            # which runs before any deadline check can fire; bool(None) → False is a
            # defensive floor for a RunContext constructed directly in a test.
            _maybe_push_after_run(
                _knowledge_store(self),
                config=self.config,
                push_after_run=bool(self.push_after_run),
                dry_run=self.dry_run,
                head_at_start=self.head_at_start,
                surface_sync=self.surface_sync,
            )
        # Issue athenaeum#2132 (AC3): and for whatever did NOT run. Every
        # phase in `_DEADLINE_STARVED_PHASES` that has no run-profile entry
        # yet was starved by this trip, so it is recorded as such rather
        # than merely omitted. Appended HERE, in the one method every
        # deadline-trip exit routes through (wiki-dedup boundary, merge_only
        # catch, auto-memory catch, post-compile boundary), so a trip at any
        # of them reports its own starved tail — the already-present check
        # is what keeps a late trip from re-reporting a phase that ran.
        _ran = {phase for phase, _secs, _fields in self.run_profile}
        for _starved in _DEADLINE_STARVED_PHASES:
            if _starved not in _ran:
                self.run_profile.append(
                    (_starved, 0.0, {"reason": REASON_SKIPPED_DEADLINE})
                )
        # Issue athenaeum#464: emit the per-phase summary for whatever ran BEFORE the
        # trip — the EXIT_GRACEFUL_PARTIAL exit paths are exactly the case the
        # athenaeum#440 profiling epic most needs visibility into (a run that
        # stopped early).
        self.emit_run_summary()
        return EXIT_GRACEFUL_PARTIAL


def _knob_model_getters() -> dict[str, Callable[[dict[str, Any] | None], str]]:
    """Map every :data:`athenaeum.prompt_registry.KNOBS` entry to its OWN
    getter (env > yaml > default precedence, unchanged) rather than
    hand-rolling a second resolution path (issue athenaeum#783 / athenaeum#1174).

    ``claim_kind.py`` and ``contradictions.py`` both resolve the same
    ``"classify"`` knob :func:`athenaeum.tiers._get_classify_model` does
    (same env var, same default), so they are not re-listed separately
    here; same for ``drain_advisor.py``'s ``"write"`` knob. Imports are
    function-local, matching this module's existing lazy-import convention
    for ``claim_kind``/``drain_advisor`` (avoids a module-level import
    cycle: several of these modules already import from
    ``athenaeum.librarian`` at the type-checking layer or import
    ``athenaeum.config``, which this function's caller lives in) — and,
    same reason ``prompt_registry`` itself is NOT imported at this module's
    top level (see ``_resolve_run_models`` below): ``prompt_registry``
    eagerly ``importlib.import_module``s every prompt-owning module,
    including ``claim_kind``, at ITS OWN import time, which would leak
    ``claim_kind``/``llm_schemas`` into the ~3s recall hot path
    (``athenaeum._cmd_query`` imports this module at module level; see
    ``tests/test_claim_kind_intake_wiring.py::TestAC6NoHotPathLazyImport``).

    Built as an explicit dict rather than an inline list so
    :func:`_resolve_run_models` can assert it covers EXACTLY
    ``prompt_registry.KNOBS`` — an eighth knob added to ``_META_ROWS``
    without a getter here fails loudly (a test, not a silent omission),
    instead of repeating the athenaeum#1174 defect this function's derivation
    exists to prevent.
    """
    from athenaeum.page_recompile_plan import (
        _get_page_recompile_model,
        _get_verify_model,
    )
    from athenaeum.pii_attribution import _get_attribution_model_for_preflight
    from athenaeum.query_topics import _get_topic_model
    from athenaeum.reasoning_tiers import get_t1_model, get_t2_model
    from athenaeum.resolutions import _get_model as _get_resolve_model
    from athenaeum.rule_proposals import _get_rule_proposals_model
    from athenaeum.tiers import _get_classify_model, _get_write_model
    from athenaeum.triage_researcher import _get_triage_model

    return {
        "classify": _get_classify_model,
        "write": _get_write_model,
        "topic": _get_topic_model,
        "resolve": _get_resolve_model,
        "reasoning_t1": get_t1_model,
        "reasoning_t2": get_t2_model,
        "rule_proposals": _get_rule_proposals_model,
        "attribution": _get_attribution_model_for_preflight,
        # athenaeum#2537: both knobs the page-recompile planner routes. The
        # ``page_recompile`` getter resolves the ``verify`` one internally
        # for its own default, so the pair cannot drift.
        "page_recompile": _get_page_recompile_model,
        "verify": _get_verify_model,
        "triage": _get_triage_model,
    }


def _resolve_run_models(config: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Resolve the model id each LLM-serving knob resolves to for THIS run
    (issue athenaeum#783's preflight input).

    DERIVED from :data:`athenaeum.prompt_registry.KNOBS` (issue athenaeum#1174) —
    the single source of truth for the routed-knob set — rather than a
    hand-maintained list of pairs, so a knob added to ``_META_ROWS`` (e.g.
    ``rule_proposals``) automatically appears here, and therefore
    automatically passes through :func:`athenaeum.config.preflight_model_rates`
    (the ``_run_preconditions`` call site below), with no second list to
    remember to update.

    ``prompt_registry`` is imported FUNCTION-LOCALLY, not at this module's
    top level: it eagerly imports every prompt-owning module (including
    ``claim_kind``) at ITS OWN import time, and this module is imported by
    the ~3s recall hot path (``athenaeum._cmd_query``) — see
    :func:`_knob_model_getters`'s docstring. This function is only ever
    called from ``_run_preconditions``, i.e. a real ``athenaeum run``, never
    from that hot path, so the deferred import costs nothing there.
    """
    from athenaeum import prompt_registry

    getters = _knob_model_getters()
    missing = [knob for knob in prompt_registry.KNOBS if knob not in getters]
    if missing:  # pragma: no cover - defensive; covered by test_knob_derivation
        raise AssertionError(
            f"_knob_model_getters() is missing a getter for: {sorted(missing)} "
            "-- add one alongside its prompt_registry._META_ROWS row (athenaeum#1174)"
        )
    return [(knob, getters[knob](config)) for knob in prompt_registry.KNOBS]


#: Knobs excluded from ``_LIBRARIAN_ROUTED_KNOBS`` despite being members of
#: ``prompt_registry.KNOBS`` (issue athenaeum#1174) — each resolves its OWN
#: provider/client independently rather than through the librarian
#: entity/merge pipeline's per-knob client cache (``_arm_run_deadline``,
#: issue athenaeum#841):
#:
#: * ``topic`` — :mod:`athenaeum.query_topics` resolves it independently
#:   (issue athenaeum#786), outside this pipeline.
#: * ``rule_proposals`` — a default-OFF phase
#:   (:func:`~athenaeum.config.resolve_rule_proposals_enabled`);
#:   ``_run_rule_proposal_phase`` builds its own client lazily, only when
#:   the phase is enabled, rather than unconditionally at
#:   ``_arm_run_deadline`` time for a phase most runs never use.
#: * ``attribution`` (issue athenaeum#2211) — the contact-attribution
#:   escalation judge (:func:`athenaeum.pii_attribution.
#:   judge_contact_attribution`) runs only on a ``suspect`` verdict (design
#:   ``docs/design/attribution-verification.md`` §6.1), called by a WRITER
#:   at escalation time (out of scope here; issue athenaeum#2212), never by
#:   this module's bulk entity/merge pipeline — mirroring ``rule_proposals``,
#:   not a routed knob every run serves.
#: * ``page_recompile`` / ``verify`` (issue athenaeum#2537) -- the
#:   page-recompile planner (``athenaeum recompile plan``) is an
#:   operator-invoked, shadow-only CLI pass that builds its own client for
#:   the one page it is asked about. It is not a phase of this module's
#:   bulk entity/merge pipeline at all, so folding either knob into the
#:   per-knob client cache would build two clients at startup for work no
#:   ``athenaeum run`` ever does. Same posture as ``rule_proposals``.
#:
#: * ``triage`` (athenaeum#4355) -- ``athenaeum triage run`` builds its own
#:   client, and only when the page reader is turned on.
#:
#: Naively setting ``_LIBRARIAN_ROUTED_KNOBS = prompt_registry.KNOBS`` would
#: silently fold them all into the client-cache pipeline — a behaviour
#: change none of these knobs' own issues asked for (in ``rule_proposals``'s
#: case, it would also mean building a real LLM client at startup for a
#: phase that is off by default).
_LIBRARIAN_INDEPENDENTLY_ROUTED_KNOBS = frozenset(
    {"topic", "rule_proposals", "attribution", "page_recompile", "verify", "triage"}
)

#: The knobs the librarian's entity/merge pipeline serves, each through its
#: OWN per-knob client (issue athenaeum#841 — see ``_arm_run_deadline``,
#: which resolves and constructs one client per entry here via a shared
#: :class:`~athenaeum.provider.LLMClientCache`). Conceptually
#: ``prompt_registry.KNOBS`` minus ``_LIBRARIAN_INDEPENDENTLY_ROUTED_KNOBS``
#: (issue athenaeum#1174), but kept as an EXPLICIT, hand-written literal
#: (unlike ``_resolve_run_models`` above) rather than computed from
#: ``prompt_registry.KNOBS`` at this module's top level: ``prompt_registry``
#: eagerly imports ``claim_kind``/every prompt-owning module at ITS OWN
#: import time (see ``_knob_model_getters``'s docstring), and doing that
#: computation here — at THIS module's import time, since this is a
#: module-level constant — would leak that cost into the ~3s recall hot
#: path (``athenaeum._cmd_query`` imports this module at module level).
#: ``tests/test_pricing_config.py::TestLibrarianRoutedKnobsDerivation``
#: asserts ``set(_LIBRARIAN_ROUTED_KNOBS) | _LIBRARIAN_INDEPENDENTLY_ROUTED_KNOBS
#: == set(prompt_registry.KNOBS)`` (with no overlap) at TEST time instead, so
#: an eleventh knob added to ``_META_ROWS`` without an explicit routing decision
#: here still fails loudly — just via a test, not a runtime import.
_LIBRARIAN_ROUTED_KNOBS = (
    "classify",
    "write",
    "resolve",
    "reasoning_t1",
    "reasoning_t2",
)

#: Stable, greppable prefix on the athenaeum#1738 no-LLM-client WARNING.
#: Mirrors ``ZERO_YIELD_PREFIX``/``ZERO_YIELD_ALERT_PREFIX``: the message
#: text is free to be reworded, log readers and tests key on this. It is
#: needed as a distinct marker because ``contradictions.detect_contradictions``
#: ALSO warns about a missing key -- once per cluster -- so "the warning
#: that names the whole RUN as degraded" cannot be identified by the
#: variable name alone.
#:
#: Note the deliberate lowercase: the bare token ``DEGRADED`` is already
#: this codebase's greppable marker for a BUDGET trip
#: (``Done (DEGRADED — budget exhausted)``, whose negative control in
#: ``tests/test_budget_deferred.py`` is "no message contains DEGRADED").
#: A missing credential and an exhausted budget are different conditions
#: and must stay separately greppable, so this warning never emits that
#: token.
DEGRADED_NO_API_KEY_PREFIX = "degraded-run-no-api-key"

#: Reader-facing name of the work each ``_LIBRARIAN_ROUTED_KNOBS`` entry
#: serves, used ONLY to name what a keyless run will NOT do in the
#: athenaeum#1738 degraded-dry-run warning below. Every knob in that tuple
#: resolves its client through ``ctx.api_key``, so on the ``api`` backend
#: with no key EVERY one of them is ``None``
#: (:func:`athenaeum.provider._construct_client` returns ``None`` rather
#: than raising) and its phase silently degrades to a deterministic
#: fallback. Kept as an explicit literal, keyed by knob, so a sixth routed
#: knob added above without a label fails loudly in
#: ``tests/test_librarian_run_phases.py`` instead of quietly dropping a
#: phase from the warning that exists to enumerate them.
_ROUTED_KNOB_PHASE_LABELS: dict[str, str] = {
    "classify": "tier-1 classification / contradiction detection",
    "write": "entity tier-2/3 create+merge",
    "resolve": "contradiction resolution",
    "reasoning_t1": "reasoning tier 1",
    "reasoning_t2": "reasoning tier 2",
}


def _degraded_phases_without_key() -> str:
    """The comma-joined phase labels the athenaeum#1738 warning names, in
    ``_LIBRARIAN_ROUTED_KNOBS`` order (not dict order) so the message reads
    in pipeline order and is stable to assert on."""
    return ", ".join(_ROUTED_KNOB_PHASE_LABELS[knob] for knob in _LIBRARIAN_ROUTED_KNOBS)


def _run_preconditions(ctx: RunContext) -> int | None:
    """Git/config preconditions gate: provider resolution + preflight, the
    ANTHROPIC_API_KEY/wiki-root existence checks and the store history-capability
    check (athenaeum#3219). Issue athenaeum#330/#545/#783 seam.

    Returns a nonzero exit code to short-circuit ``run()`` on failure, or
    ``None`` to continue. Mutates ``ctx.provider``.
    """
    # Issue athenaeum#330: resolve the active LLM provider (env ATHENAEUM_LLM_PROVIDER >
    # yaml llm.provider > api). A misconfigured value raises — surface it as a
    # clean run failure rather than a traceback.
    ctx.allowed_providers = store_allowed_providers(ctx.config)
    try:
        ctx.provider = resolve_provider(ctx.config)
        # Issue athenaeum#841: validate every per-knob override this pipeline
        # now actually routes through (see ``_arm_run_deadline``) at the SAME
        # preflight gate as the global provider — an unrecognized
        # ``llm.providers.<knob>`` value must fail as a clean run failure
        # here, not surface as a raw traceback later when
        # ``_arm_run_deadline`` constructs that knob's client. Resolution
        # here is otherwise thrown away (cheap: no client construction, no
        # I/O) — ``_arm_run_deadline`` re-resolves each knob when it builds
        # the actual client.
        for _knob in _LIBRARIAN_ROUTED_KNOBS:
            resolve_provider(ctx.config, knob=_knob, default=ctx.provider)
        # Issue athenaeum#1174: ``rule_proposals`` is independently routed
        # (excluded from ``_LIBRARIAN_ROUTED_KNOBS`` above — see
        # ``_LIBRARIAN_INDEPENDENTLY_ROUTED_KNOBS``) and previously had NO
        # preflight validation at all: a bad ``llm.providers.rule_proposals``
        # value surfaced as an uncaught ``ProviderConfigError`` traceback the
        # first time ``_run_rule_proposal_phase`` actually ran (only
        # reachable when the phase is enabled), instead of a clean startup
        # failure like every knob above. Validated here unconditionally
        # (even while the phase defaults off), for the same reason the loop
        # above validates before any client is built: cheap (no client
        # construction, no I/O) — and a bad value should fail at startup,
        # not the first night an operator flips the phase on.
        resolve_provider(ctx.config, knob="rule_proposals", default=ctx.provider)
        # Issue athenaeum#2212: ``attribution`` is independently routed for
        # the same reason, and from this issue onward this module builds its
        # client too (``_run_attribution_shadow_phase``). Validated here on
        # exactly the same terms as ``rule_proposals`` directly above: cheap,
        # unconditional even while the phase defaults off, and a bad
        # ``llm.providers.attribution`` value should fail at startup rather
        # than the first night an operator flips the phase on.
        resolve_provider(ctx.config, knob="attribution", default=ctx.provider)
    except ProviderConfigError as exc:
        log.error("%s", exc)
        return 1

    # Issue athenaeum#2220 (Seer PR review finding on PR athenaeum#2348): an
    # unrecognized ``librarian.attribution.mode``/``ATHENAEUM_ATTRIBUTION_MODE``
    # must fail HERE, at the same startup gate every other knob above
    # validates at, rather than the first time a per-file
    # ``build_attribution_context`` call resolves it deep inside the entity
    # loop. Resolution here is otherwise thrown away (cheap: no I/O, no
    # client) -- every real caller re-resolves it from ``ctx.config`` when it
    # actually needs the value, exactly like the provider checks above.
    from athenaeum.config import AttributionModeConfigError, resolve_attribution_mode

    try:
        resolve_attribution_mode(ctx.config)
    except AttributionModeConfigError as exc:
        log.error("%s", exc)
        return 1

    # Issue athenaeum#330: fail loudly at startup if the claude-cli binary is missing,
    # instead of silently deferring every file to an rc-0 no-op run.
    preflight_err = preflight_provider(ctx.provider)
    if preflight_err:
        log.error("%s", preflight_err)
        return 1

    # Issue athenaeum#783: install the operator's `athenaeum.yaml` `pricing:` section
    # (if set) as the ACTIVE per-MTok rate table for this process — REPLACES the
    # code-default table wholesale (see athenaeum.models.configure_model_rates for
    # why "replace, not overlay"), then fail LOUDLY at startup, naming the model
    # and the config key to set, if any model a knob will actually resolve to
    # this run has no price. Mirrors the preflight_provider pattern immediately
    # above rather than discovering the gap per-file at cost-calculation time,
    # which the athenaeum#777 Fable/Mythos incident showed silently under-reports
    # spend 6.67x.
    configure_model_rates(resolve_model_rates(ctx.config))
    pricing_err = preflight_model_rates(_resolve_run_models(ctx.config))
    if pricing_err:
        log.error("%s", pricing_err)
        return 1

    # The ANTHROPIC_API_KEY requirement applies ONLY to the ``api`` backend.
    # The ``claude-cli`` backend authenticates via the operator's ambient
    # Claude Code subscription login and needs no key (issue athenaeum#330).
    if ctx.provider == "api" and not ctx.api_key and not ctx.skip_entity_tiers:
        if not ctx.dry_run:
            log.error("ANTHROPIC_API_KEY not set (required unless dry_run=True)")
            return 1
        # Issue athenaeum#1738: the dry-run exemption STAYS -- a keyless dry run
        # must still be allowed, and must still run its non-LLM phases -- but
        # it must announce itself. Without this, every LLM-backed phase
        # degrades to its deterministic fallback and the run emits output
        # that reads as a DIAGNOSIS of the corpus: `retire` holds each
        # cluster with rationale ``llm-unavailable``, and the run summary
        # labels the auto-memory phase ``all-calls-failed`` -- a real
        # credits-exhausted incident signature -- for what is only an
        # unexported environment variable. One WARNING, emitted here in
        # ``_run_preconditions`` (before any phase runs, and exactly once per
        # run because this gate is), naming the variable and the phases the
        # reader must therefore discount.
        log.warning(
            "%s: ANTHROPIC_API_KEY not set — no LLM client is configured "
            "for this dry run, so %s will be SKIPPED. The deterministic "
            "fallbacks those phases degrade to are NOT findings about the "
            "corpus. Export the key, or set llm.provider to a backend that "
            "needs none, for a run whose LLM-backed output means anything.",
            DEGRADED_NO_API_KEY_PREFIX,
            _degraded_phases_without_key(),
        )

    if not _path_exists(ctx.wiki_root) and not ctx.skip_entity_tiers:
        log.error("Wiki root does not exist: %s", ctx.wiki_root)
        return 1

    # athenaeum#3919: a wiki folder no store location names fails the run here,
    # once, not every raw file it would have compiled.
    if not ctx.skip_entity_tiers:
        try:
            _compile_root(ctx)
        except (TypeError, StorageConfigError) as exc:
            log.error("%s", exc)
            return 1

    if not ctx.dry_run and not ctx.skip_entity_tiers:
        # Issue athenaeum#3219: decide from the store's DECLARED history
        # capability, not from a ``.git`` probe of our own. A store declared
        # ``storage.history: none`` (``athenaeum init --no-history``) has no
        # repository by choice, so the run proceeds without the pre-run
        # snapshot; a store that declares ``git`` but is not versioned is
        # missing its repository and is still refused.
        try:
            caps = open_history_store(ctx.config, ctx.knowledge_root).capabilities
        except StorageConfigError as exc:
            log.error("%s", exc)
            return 1
        if caps.declares_no_history:
            log.info(
                "storage.history is none at %s: no pre-run snapshot on this store. "
                "Every page or raw file this run replaces or removes is copied to the "
                "undo area first and can be restored within the undo window "
                "(librarian.undo_window_days); older changes cannot be recovered.",
                ctx.knowledge_root,
            )
        elif not caps.versioned:
            log.error(
                "No .git in %s — refusing to run without a writable git repo. "
                "The librarian's pre-processing snapshot is load-bearing for raw-file "
                "recovery. Either point knowledge_root at a real git repo, or pass "
                "dry_run=True to inspect without writing.",
                ctx.knowledge_root,
            )
            return 1
    return None


def _resolve_run_config(ctx: RunContext) -> int | None:
    """Resolve the several run-level config knobs, in the SAME order the
    original ``run()`` body resolved them (later resolutions — e.g. the
    batch-mode/provider capability check — depend on earlier ones, e.g.
    ``ctx.provider``). Issue athenaeum#220/#232/#396/#236/#261/#284/#399/#235 seam.

    Returns a nonzero exit code to short-circuit ``run()`` on failure
    (the batch-mode/provider incompatibility), or ``None`` to continue.
    """
    # Issue athenaeum#220: resolve the run-level API call budget (explicit arg >
    # env > yaml > default).
    if ctx.max_api_calls is None:
        ctx.max_api_calls = librarian_max_api_calls(ctx.config)

    # Issue athenaeum#232: resolve the per-run intake batch size the same way
    # (explicit arg > env > yaml > default).
    if ctx.max_files is None:
        ctx.max_files = librarian_max_files(ctx.config)

    # Issue athenaeum#396: resolve the run-level wall-clock deadline the same way
    # (explicit arg > env > yaml > default). A non-positive resolved value
    # disables the deadline (unbounded run — the explicit escape hatch).
    if ctx.max_runtime is None:
        ctx.max_runtime = librarian_max_runtime(ctx.config)

    # Issue athenaeum#236: resolve the Batch API opt-in the same way (explicit arg >
    # env > yaml > default off).
    #
    # Issue athenaeum#1175: then resolve it PER KNOB. Only two knobs are ever
    # batched and they used to share one flag, so an operator could not batch
    # the expensive ``write`` knob while keeping ``classify`` synchronous —
    # which is the one combination worth having, since ``write`` is nearly all
    # the spend and ``classify`` is the knob whose latency stays visible.
    #
    # ``--no-batch-mode`` remains a HARD off: its documented contract is
    # "forces the synchronous path even when env/yaml turn batch mode on", and
    # a yaml per-knob key must not be able to defeat an explicit CLI refusal.
    # Every other case treats the run-level value as the per-knob DEFAULT, so a
    # config that sets only ``batch_mode`` resolves byte-identically to before.
    _explicit_batch_mode = ctx.batch_mode
    if _explicit_batch_mode is False:
        ctx.batch_classify = False
        ctx.batch_write = False
    else:
        _batch_default = (
            _explicit_batch_mode
            if _explicit_batch_mode is not None
            else librarian_batch_mode(ctx.config)
        )
        ctx.batch_classify = librarian_batch_knob(
            ctx.config, "classify", default=_batch_default
        )
        ctx.batch_write = librarian_batch_knob(
            ctx.config, "write", default=_batch_default
        )
    # "Is this a batch run at all" is now the OR: enabling only
    # ``librarian.batch.write`` must be enough to reach the batch transport.
    ctx.batch_mode = ctx.batch_classify or ctx.batch_write

    # A knob no transport batches, set to ``true``, is a config ERROR rather
    # than a silent no-op — the operator has stated an intent the system will
    # not honour, and a spend report weeks later is the expensive way to find
    # that out.
    _unbatchable = unbatchable_knobs_enabled(ctx.config)
    if _unbatchable:
        log.error(
            "librarian.batch.%s: true — that knob is not batchable. Only %s "
            "are submitted through the Messages Batch API (see "
            "athenaeum.librarian.BATCHABLE_KNOBS); enabling batching for any "
            "other knob would be silently ignored, so it is refused instead. "
            "Remove the key, or set it to false.",
            ", librarian.batch.".join(_unbatchable),
            " and ".join(BATCHABLE_KNOBS),
        )
        return 1

    # Issue athenaeum#1136: resolve which kind of caller this run declares
    # itself as (explicit arg > env > default RUN_TYPE_LIBRARIAN — no yaml,
    # see librarian_run_type's docstring for why).
    if ctx.run_type is None:
        ctx.run_type = librarian_run_type(ctx.config)

    # Issue athenaeum#330/#573: batch mode is API-only — the Messages Batch API is an
    # Anthropic-endpoint feature with no ``claude`` CLI equivalent. This is now
    # a DECLARED capability (``supports_batches``) rather than an inline
    # provider-id test: reject the combination LOUDLY at startup rather than
    # silently falling back to the api backend or silently dropping the batch
    # request.
    #
    # Issue athenaeum#786 AC5 (still true post-athenaeum#841): checked PER KNOB, not just
    # the run's global ``ctx.provider`` — determined by reading ``batch.py``
    # rather than guessing: ``process_batch_run`` calls
    # ``execute_batch(..., knob=...)`` exactly twice, ``knob="classify"`` for
    # the tier-2 batch and ``knob="write"`` for the tier-3 batch (no other
    # knob is ever batched). Both are now genuinely per-knob-routed clients
    # (``ctx.classify_client`` / ``ctx.write_client``, see
    # ``_arm_run_deadline`` below) — this guard still has to reject a
    # ``claude-cli``-routed ``classify``/``write`` LOUDLY here, before either
    # client is even built, rather than let batch submission fail with an
    # opaque transport error. A config with no ``llm.providers.classify``/
    # ``.write`` key resolves both to ``ctx.provider`` and behaves
    # byte-identically to the pre-athenaeum#786 single-provider check (AC6).
    #
    # Issue athenaeum#1175: narrowed from batch-CAPABLE knobs to batch-ENABLED
    # ones. Rejecting a ``claude-cli``-routed knob that this run is not going
    # to batch refuses a legal and useful shape — subscription-path
    # classification alongside a discounted batched write:
    #
    #     llm:
    #       providers:
    #         classify: claude-cli
    #     librarian:
    #       batch:
    #         write: true
    #
    # The guard still fires for any knob that IS batched on an incompatible
    # provider, which is the failure it exists to catch.
    _batch_enabled = {
        "classify": ctx.batch_classify,
        "write": ctx.batch_write,
    }
    _batch_incompatible_knobs = [
        knob
        for knob in BATCHABLE_KNOBS
        if _batch_enabled[knob]
        and not capabilities_for_knob(
            ctx.config, knob, default=ctx.provider
        ).supports_batches
    ]
    if _batch_incompatible_knobs:
        log.error(
            "batch mode (ATHENAEUM_BATCH_MODE / librarian.batch_mode / "
            "--batch-mode) is incompatible with the claude-cli provider on "
            "knob(s) %s: the Messages Batch API is Anthropic-endpoint-only. "
            "Use provider=api (globally or via llm.providers.<knob>) for "
            "batch runs, or disable batch mode for the subscription backend.",
            ", ".join(_batch_incompatible_knobs),
        )
        return 1

    # Issue athenaeum#261/#259: resolve the move-then-retire opt-out (explicit arg >
    # yaml `librarian.retire` > default ON). When off, the retire pass is
    # skipped at both call sites below; the destructive `git rm` of raw
    # auto-memory never runs.
    if ctx.retire is None:
        ctx.retire = resolve_retire(ctx.config)
    if not ctx.retire:
        log.info(
            "retire pass disabled (librarian.retire / --no-retire) — raw "
            "auto-memory will not be moved or git-removed this run"
        )

    # Issue athenaeum#284: resolve the post-run push opt-in (explicit arg >
    # yaml `librarian.push_after_run` > default OFF). Default off so a
    # fresh install never side-effects an operator's git remote. The
    # actual push fires after the final commit, only when the run
    # produced at least one new commit and is not a dry-run.
    if ctx.push_after_run is None:
        ctx.push_after_run = resolve_push_after_run(ctx.config)

    # Issue athenaeum#399: resolve the pre-run pull opt-in the same way (explicit arg
    # > yaml `librarian.pull_before_run` > default OFF). Symmetric to the
    # push resolution above.
    if ctx.pull_before_run is None:
        ctx.pull_before_run = resolve_pull_before_run(ctx.config)

    # Issue athenaeum#235: a resolved budget of 0 is a valid defer-everything cap
    # (env/yaml zero — the CLI flag rejects it), but it is also the most
    # likely accidental misconfiguration: every LLM tier is skipped and the
    # whole intake is deferred. Flag it loudly at run start so an
    # unintended 0 is diagnosable immediately, not from the DEGRADED
    # summary at the end of the run.
    if ctx.max_api_calls == 0:
        log.warning(
            "API budget is 0 — all LLM tiers deferred this run; set "
            "ATHENAEUM_MAX_API_CALLS / librarian.max_api_calls to a "
            "positive value if unintended"
        )
    return None


def _rekey_content_records(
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

    stuck = _load_stuck_ledger(store, location)
    quarantine = _load_quarantine_candidates(store, location=location)
    holdouts = _load_never_ingest_holdouts(store, location)
    changed = {"stuck": False, "quarantine": False, "holdout": False}
    for rw in rewrites:
        old_hash = _stuck_content_hash(SimpleNamespace(content=rw.old_text))
        new_hash = _stuck_content_hash(SimpleNamespace(content=rw.new_text))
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
        _write_stuck_ledger(store, stuck, config=config, location=location)
    if changed["quarantine"]:
        _write_quarantine_candidates(store, quarantine, config=config, location=location)
    if changed["holdout"]:
        _write_never_ingest_holdouts(store, holdouts, config=config, location=location)


def _run_raw_screen_phase(ctx: RunContext) -> None:
    """Screen raw intake first in the run, and arm the hold (athenaeum#3178).

    Runs before the first commit of the run, the snapshot a sync takes before it
    integrates included. With no routing or discard rule configured it does
    nothing at all, so every commit is what it was. A dry run reads and writes
    nothing. A failure of the phase itself never stops the run: with the hold on,
    whatever it did not mark screened stays out of every commit.
    """
    config = ctx.config
    if ctx.dry_run:
        return
    raw_screening.register_raw_root(_knowledge_store(ctx), _raw_res(ctx))
    raw_screening.install_raw_hold(config, _knowledge_store(ctx))
    if not raw_screening.rules_configured(config):
        return
    raw_screening.emit_hold_messages(config, _knowledge_store(ctx))
    try:
        from athenaeum.store_decisions import open_store_scope

        # The screened rewrites and the vault records they route are gated by the open
        # store (athenaeum#3861).
        with open_store_scope(ctx.knowledge_root, config):
            report = raw_screening.screen_raw_intake(
                _knowledge_store(ctx), config, raw=_raw_res(ctx)
            )
        ctx.raw_screen = report
        _rekey_wiki = _wiki_res(ctx)
        _rekey_content_records(
            _rekey_wiki.store, report.rewritten, config=ctx.config, location=_rekey_wiki.location
        )
    except Exception as exc:  # noqa: BLE001 - the run goes on; the hold keeps values out
        log.warning("raw screening: the phase failed (%s)", type(exc).__name__)
        return
    if report.rewritten or report.unscreened:
        log.info(
            "raw screening: %d file(s) screened, %d rewritten, %d not screened%s",
            report.screened,
            len(report.rewritten),
            len(report.unscreened),
            " (held out of commits)" if report.hold_on else " (staged as they are)",
        )


def _run_git_vcs_io(ctx: RunContext) -> None:
    """Pre-run VCS I/O: optional ``git pull --ff-only``, then capture
    ``head_at_start``. Issue athenaeum#399/#284 seam.

    Must run AFTER config resolution (needs ``ctx.pull_before_run``) and
    BEFORE anything that could commit, so ``ctx.head_at_start`` reflects the
    post-pull state and the post-run push only pushes commits THIS run made.
    """
    # ``_resolve_run_config`` runs before this phase and always resolves the
    # opt-in to a concrete bool (athenaeum#546: narrows the ``bool | None`` field to
    # ``bool`` — a true post-resolution invariant, never fires for a valid run).
    assert ctx.pull_before_run is not None
    # athenaeum#3178: screen raw intake before anything can commit, the snapshot a
    # sync takes first included.
    _run_raw_screen_phase(ctx)
    # Issue athenaeum#399: pull before capturing HEAD so (a) the run starts from
    # origin's latest and (b) head_at_start reflects the post-pull state, so
    # the existing post-run push (issue athenaeum#284) only pushes commits THIS run
    # produced, not commits picked up by the pull.
    _maybe_pull_before_run(
        _knowledge_store(ctx),
        config=ctx.config,
        pull_before_run=ctx.pull_before_run,
        dry_run=ctx.dry_run,
        surface_sync=ctx.surface_sync,
    )

    # Issue athenaeum#284: capture HEAD at run-start (before ANY commit site fires)
    # so the post-run push can detect whether the run produced any commit
    # across FilesystemStore.snapshot (issue athenaeum#978 — formerly
    # librarian.git_snapshot), retire._commit_paths_if_staged, and the
    # merge-only / cluster-only early-return paths. Per-call-site tracking
    # would miss the commits inside the retire pass.
    ctx.head_at_start = _capture_head(ctx.knowledge_root) if not ctx.dry_run else None
    if not ctx.dry_run:
        _capture_surface_heads(
            _knowledge_store(ctx), config=ctx.config, surface_sync=ctx.surface_sync
        )


def _arm_pre_entity_limit(ctx: RunContext) -> None:
    """Hold the phases ahead of the entity tier to one joint limit.

    Compiling the backlog comes first: unless an ingest already found no new
    or changed raw file, the shape-rule and field-correction passes together may use at most
    ``librarian.pre_entity_runtime_share`` of ``max_runtime``, counted from the
    moment the deadline is armed, whatever their own ``runtime_share`` settings
    say. Each of those shares used to be counted from its own phase's start, so
    two generous shares (or one, after a slow scan) could spend the entity
    tier's whole window before it claimed a file. Shares that sum past the
    limit are not refused: they are held to it, in phase order, and the run
    says so once.

    The limit is also never more than half of the entity tier's own window, so
    a small ``entity_runtime_share`` (or a large ``intake_runtime_floor``)
    cannot leave the entity tier with nothing either.
    """
    ctx.pre_entity_deadline = None
    if (
        ctx.run_deadline is None
        or not ctx.max_runtime
        or ctx.skip_entity_tiers
        or ctx.targeted
        # An ingest that listed the raw intake and found nothing new or
        # changed has nothing to compile. Any other run is taken to have
        # intake waiting: looking would cost a second listing of the raw tree.
        or (ctx.entity_changed_paths is not None and not ctx.entity_changed_paths)
    ):
        return
    armed_at = ctx.run_deadline - ctx.max_runtime
    share = resolve_pre_entity_runtime_share(ctx.config)
    entity_window = (
        ctx.entity_deadline if ctx.entity_deadline is not None else ctx.run_deadline
    ) - armed_at
    limit = share * ctx.max_runtime
    if limit > entity_window / 2:
        log.warning(
            "librarian: pre_entity_runtime_share %.2f would leave the entity tier "
            "less than half of its %.0fs window (set by entity_runtime_share %.2f "
            "and intake_runtime_floor %.2f); the earlier phases are held to "
            "%.0fs instead",
            share,
            entity_window,
            librarian_entity_runtime_share(ctx.config),
            resolve_intake_runtime_floor(ctx.config),
            entity_window / 2,
        )
        limit = entity_window / 2
    ctx.pre_entity_deadline = armed_at + limit
    configured = {
        "shape_rules": resolve_shape_rules_runtime_share(ctx.config),
        "corrections": resolve_corrections_runtime_share(ctx.config),
    }
    if sum(configured.values()) * ctx.max_runtime > limit + 1e-9:
        log.warning(
            "librarian: the runtime shares ahead of the entity tier (%s) sum to "
            "%.2f of max_runtime, past the %.2f those phases may use together "
            "while raw intake is waiting; they are held to that limit so the "
            "entity tier keeps its window (librarian.pre_entity_runtime_share)",
            ", ".join(f"{name}={value:.2f}" for name, value in configured.items()),
            sum(configured.values()),
            limit / ctx.max_runtime,
        )


def _held_to_pre_entity(ctx: RunContext, deadline: float | None) -> float | None:
    """*deadline*, or the joint pre-entity limit when that is earlier."""
    if ctx.pre_entity_deadline is None:
        return deadline
    return ctx.pre_entity_deadline if deadline is None else min(deadline, ctx.pre_entity_deadline)


#: A tick's file window is never sized past this many times ``max_files``.
ENTITY_WINDOW_CEILING = 10


def _note_entity_pace(ctx: RunContext) -> None:
    """Record how fast this tick compiled, to size the next tick's file window."""
    if not ctx.entity_pace_guard or ctx.dry_run:
        return
    if ctx._file_boundary is not None and ctx.processed_count > len(ctx._file_secs):
        # The loop ran out of files: its last file ended with the phase.
        ctx._file_secs.append(time.monotonic() - ctx._file_boundary)
    if not ctx._file_secs:
        return
    ctx.run_profile.append(
        (
            ENTITY_PACE_PHASE,
            0.0,
            {
                "reason": "completed",
                SCAN_STORE_FIELD: _scan_store_id(ctx),
                "files": len(ctx._file_secs),
                "mean": round(sum(ctx._file_secs) / len(ctx._file_secs), 3),
                "max": round(max(ctx._file_secs), 3),
            },
        )
    )


def _reserve_entity_window(ctx: RunContext, start: float) -> None:
    """Give the entity tier its share of what is LEFT when it starts.

    ``entity_deadline`` is counted from the moment the run deadline was armed,
    so every second an earlier phase spent came out of the entity tier's share
    and none out of the reserve behind it. A run whose earlier phases took
    longer than that share reached the entity tier with its window already
    closed: it deferred every file and compiled nothing while most of the run
    was still ahead. The entity tier now always gets at least its share of the
    time remaining at its own start. The intake floor
    (``librarian.intake_runtime_floor``) still binds when it is set.
    """
    if ctx.entity_deadline is None or ctx.run_deadline is None or not ctx.max_runtime:
        return
    share = librarian_entity_runtime_share(ctx.config)
    if share <= 0.0:
        return
    reserved = start + share * max(0.0, ctx.run_deadline - start)
    floor = resolve_intake_runtime_floor(ctx.config)
    if ctx.run_type == spend.RUN_TYPE_LIBRARIAN_TRIGGERED:
        # A tick exists to compile. Its window runs to the deadline less what
        # will really run after it, so a tick whose scans are not due does
        # not stop at its share with most of an hour unspent.
        needed = _time_needed_after_entity(ctx)
        if needed is not None:
            reserved = max(reserved, ctx.run_deadline - needed)
    if floor > 0.0:
        reserved = min(reserved, ctx.run_deadline - floor * ctx.max_runtime)
    if reserved > ctx.entity_deadline:
        ctx.entity_deadline = reserved
    if ctx.run_type == spend.RUN_TYPE_LIBRARIAN_TRIGGERED and ctx.max_files:
        # ``max_files`` sizes one run's window, and a tick that drained it
        # stopped there with time left. Size the window from the time this
        # tick has, at the pace recent runs compiled: the deadline, the call
        # budget and the spend ceilings still bound the work.
        ctx.entity_pace_guard = True
        ctx._pace_seed = entity_pace(ctx._scan_history or [], store=_scan_store_id(ctx))
        # Batch mode assembles the whole window before any call is counted, so
        # its window stays as configured.
        if ctx._pace_seed is not None and ctx._pace_seed[0] > 0 and not ctx.batch_mode:
            pace = ctx._pace_seed[0]
            fits = min(
                int(max(0.0, ctx.entity_deadline - start) / pace),
                ENTITY_WINDOW_CEILING * ctx.max_files,
            )
            if fits > ctx.max_files:
                log.info(
                    "librarian: file window raised from %d to %d for this tick "
                    "(%.0fs of entity time at %.1fs a file)",
                    ctx.max_files,
                    fits,
                    ctx.entity_deadline - start,
                    pace,
                )
                ctx.max_files = fits


def _arm_run_deadline(ctx: RunContext) -> None:
    """Build the shared LLM client, initialize ``usage``, and arm the
    run-level wall-clock deadline. Issue athenaeum#330/#396 seam.

    Must run after config resolution (needs ``ctx.provider``,
    ``ctx.max_runtime``) and before any phase that spends budget or checks
    the deadline.
    """
    # ``_resolve_run_config`` runs before this phase and always resolves
    # ``max_runtime`` to a concrete int (athenaeum#546: narrows ``int | None`` to
    # ``int`` — a resolved ``<= 0`` still disables the deadline below, but the
    # value is never None post-resolution, so this assert never fires).
    assert ctx.max_runtime is not None
    # One run-level TokenUsage threaded through every phase (cluster, merge
    # incl. the C4 detector + resolver, athenaeum#188 reresolve, entity tiers) so
    # ``max_api_calls`` is a genuine run-level ceiling. Earlier phases
    # increment the counter; the entity-tier loop below is the enforcement
    # point that defers remaining intake when the budget is spent.
    ctx.usage = TokenUsage()
    ctx.usage.run_type = ctx.run_type or spend.RUN_TYPE_LIBRARIAN
    if ctx.provider == "claude-cli":
        # Subscription pays for the tokens (issue athenaeum#330): counts still
        # accumulate and appear in the run summary, but estimated_cost_usd
        # reports $0 instead of pricing them at API list rates.
        ctx.usage.subscription_covered = True

    # Build one client PER KNOB (issue athenaeum#841, finishing the athenaeum#786 routing
    # seam) instead of one shared client built from the run's global provider
    # for all five. Each of ``_LIBRARIAN_ROUTED_KNOBS`` is resolved
    # independently — ``llm.providers.<knob>`` / ``ATHENAEUM_<KNOB>_LLM_PROVIDER``
    # now genuinely changes which backend serves THAT knob's calls
    # (``classify`` via tier2_classify/the C4 detector/claim_kind stamping,
    # ``write`` via tier3_create/tier3_merge, ``resolve`` via reresolve,
    # ``reasoning_t1``/``reasoning_t2`` via the merge-phase reasoning-tier
    # screen). ``None`` for the api backend when the key is unset (every
    # consumer already degrades deterministically on ``client is None``);
    # for claude-cli it is the subscription CLI adapter. ``max_retries=3``
    # preserves the pre-athenaeum#330 api-backend construction byte-for-byte.
    #
    # Shared through ONE :class:`~athenaeum.provider.LLMClientCache` so
    # knobs that resolve to the SAME provider construct exactly ONE client,
    # not one each (AC3) — a config with no ``llm.providers.<knob>``
    # overrides resolves every knob to the same global provider, so all five
    # below land on the SAME cached client object: byte-identical to the
    # pre-athenaeum#841 single-``merge_client`` behavior (AC6).
    _client_cache = LLMClientCache()
    for _knob in _LIBRARIAN_ROUTED_KNOBS:
        _provider = resolve_provider(ctx.config, knob=_knob, default=ctx.provider)
        ctx.knob_providers[_knob] = _provider
        setattr(
            ctx,
            f"{_knob}_client",
            _client_cache.get_or_build(
                ctx.config,
                aspect="compile",
                knob=_knob,
                api_key=ctx.api_key,
                max_retries=3,
                allowed_providers=ctx.allowed_providers,
            ),
        )
    # Issue athenaeum#841 AC2: each knob's resolved MODEL id, threaded to the
    # end-of-run per-provider spend split so a mixed-provider run's ledger
    # rows attribute tokens to the model that actually served them.
    ctx.knob_models = {
        knob: model
        for knob, model in _resolve_run_models(ctx.config)
        if knob in _LIBRARIAN_ROUTED_KNOBS
    }

    # Issue athenaeum#396: arm the run-level wall-clock deadline. ``run_deadline`` is an
    # absolute :func:`time.monotonic` value (or ``None`` when disabled) covering
    # every phase below — the post-compile phases AND the entity loop — so a
    # phase that stops making progress (the athenaeum#396 incident wedged ~3.5h in a
    # post-checkpoint merge subprocess holding the run-lock) is bounded instead
    # of running until externally killed. Checked at file/cluster/phase
    # boundaries; the merge pass additionally checks it inside its per-cluster
    # loops (see ``deadline=`` below) since that is where the incident wedged.
    ctx.run_deadline = (
        (time.monotonic() + ctx.max_runtime) if ctx.max_runtime > 0 else None
    )

    # Issue athenaeum#440: carve the entity phase's share out of that same window, so the
    # phases AFTER it (auto-memory C2/C3, the C4 contradiction detector) have a
    # structural budget instead of whatever the entity loop happens to leave.
    # Derived from the run deadline here; ``_reserve_entity_window`` moves it
    # later when the entity phase starts, to that share of the time then left,
    # because an upstream phase that ran long used to eat the whole ENTITY
    # share and leave it nothing. ``None`` whenever the run deadline is
    # disabled or the share is opted out of.
    _entity_share = librarian_entity_runtime_share(ctx.config)
    _entity_deadline_from_share = (
        ctx.run_deadline - (1.0 - _entity_share) * ctx.max_runtime
        if ctx.run_deadline is not None and _entity_share > 0.0
        else None
    )
    # Issue athenaeum#1102: the intake-path floor is a SEPARATE, opt-in
    # guarantee, not a replacement for the athenaeum#440 share above — the share
    # caps what entity may take, the floor reserves a minimum for intake
    # regardless of what the share alone would have left it. Derived from
    # ``run_deadline`` exactly like the share (same "upstream phase time eats
    # the reserve, never the other way round" property). ``None`` whenever
    # the run deadline is disabled or the floor is unset/disabled
    # (:func:`~athenaeum.config.resolve_intake_runtime_floor`'s default).
    _intake_floor = resolve_intake_runtime_floor(ctx.config)
    _entity_deadline_from_floor = (
        ctx.run_deadline - _intake_floor * ctx.max_runtime
        if ctx.run_deadline is not None and _intake_floor > 0.0
        else None
    )
    # The entity phase must yield at whichever candidate is EARLIER — the
    # tighter of "entity has used its own permitted share" and "intake's
    # reserved floor is about to be encroached on". With the floor unset
    # (``_entity_deadline_from_floor is None``) this is byte-identical to the
    # pre-athenaeum#1102 single-candidate computation (AC4).
    _entity_deadline_candidates = [
        d
        for d in (_entity_deadline_from_share, _entity_deadline_from_floor)
        if d is not None
    ]
    ctx.entity_deadline = (
        min(_entity_deadline_candidates) if _entity_deadline_candidates else None
    )
    _arm_pre_entity_limit(ctx)

    # Issue athenaeum#530 (H2): surface truncation/deferral to callers (e.g. ingest())
    # so a max_files-truncated OR budget/deadline-deferred run — which still
    # exits 0 — is not mistaken for a fully-drained one. A run that left files
    # uncompiled must never stamp them as seen, or the next ingest takes the
    # false no-op fast path and those notes are silently never compiled and
    # never recallable. Issue athenaeum#895 moved that invariant from a whole-run gate
    # to a per-file stamp set, so ``ingest`` now reports these counts rather than
    # gating the whole stamp on them; the figures stay exported for the run
    # summary and for any consumer that needs the truncation shape. Defaults are
    # seeded here (before the merge-only / cluster-only early returns, which
    # cannot truncate) and overwritten with the true figures by
    # ``ctx.export_run_stats()`` once the entity phase has run.
    if ctx.out_run_stats is not None:
        ctx.out_run_stats.setdefault("beyond_window", 0)
        ctx.out_run_stats.setdefault("deferred_refs", [])
        ctx.out_run_stats.setdefault("failed_files", [])


def _run_shape_rule_phase(ctx: RunContext) -> None:
    """Shape-rule engine (issue athenaeum#901, `docs/design/field-corrections.md`).

    Runs in the SAME deterministic phase slot as, and immediately BEFORE,
    :func:`_run_correction_phase` — ordering is load-bearing: a rule that
    fires `emit` writes a correction batch into the ordinary `raw/<source>/`
    tree (:func:`athenaeum.rules.write_correction_batch`), and that batch
    must be visible to `_run_correction_phase`'s own fresh
    `find_correction_batches` walk of `raw_root` LATER IN THIS SAME RUN —
    never only "next run". Running after would defer every compiled batch
    by a full run for no reason; the deterministic slot exists precisely so
    neither phase waits on the (LLM-bearing) entity tiers.

    Carries its OWN runtime share
    (:func:`~athenaeum.config.resolve_shape_rules_runtime_share`, default
    5%) derived from ``ctx.run_deadline``, mirroring
    :func:`_run_correction_phase`'s own share exactly — a distinct budget
    so an overrun in one deterministic phase cannot starve the other.
    Checked at FILE boundaries only (never mid-file,
    `athenaeum.rules.run_shape_rule_phase`'s ``deadline_check``).

    Makes ZERO LLM calls — every write this phase performs (correction
    batch write, ledger append, raw-file git-retirement) is mechanical, same
    invariant `_run_correction_phase` asserts for itself.

    Issue athenaeum#1133: also resolves
    :func:`athenaeum.intake_audit.discover_unclaimed_shape_rule_candidates`
    and passes it as `unclaimed_candidates` -- files the intake audit
    (issue athenaeum#836) would otherwise only ever raise a pending
    decision about now also reach rule evaluation, so an operator-authored
    `match: {unclaimed: true, ...}` rule can dispose of them. With zero
    such rules loaded (the default), this is inert: `run_shape_rule_phase`
    returns before touching any candidate when `rules` is empty, and a
    loaded rule that does not opt into `unclaimed: true` never matches one
    of these candidates (`MatchSpec`'s hard partition) -- so AC3's
    byte-for-byte default behaviour holds regardless of how many unclaimed
    files exist.
    """
    from athenaeum.store_decisions import open_store_scope

    # The correction batch write, the disposition prune, the raw-file retirement and
    # the exempt-manifest and ledger appends are gated by the open store
    # (athenaeum#3862). Opened before the phase's runtime share starts, so opening the
    # store is not charged to it.
    with open_store_scope(ctx.knowledge_root, ctx.config):
        _shape_rules_share = resolve_shape_rules_runtime_share(ctx.config)
        shape_rules_deadline: float | None = None
        if (
            ctx.run_deadline is not None
            and _shape_rules_share > 0.0
            and ctx.max_runtime is not None
        ):
            shape_rules_deadline = time.monotonic() + _shape_rules_share * ctx.max_runtime
        shape_rules_deadline = _held_to_pre_entity(ctx, shape_rules_deadline)

        def _deadline_check() -> bool:
            return (
                shape_rules_deadline is not None
                and time.monotonic() >= shape_rules_deadline
            )

        _shape_knowledge = _knowledge_store(ctx)
        _unclaimed_raw = _raw_res(ctx)
        unclaimed_candidates = discover_unclaimed_shape_rule_candidates(
            _unclaimed_raw.store,
            _shape_knowledge,
            ctx.config,
            reader=ctx.content_reader(),
            store=_shape_knowledge,
            raw_location=_unclaimed_raw.location,
            raw_folder=_raw_folder(ctx),
        )
        _shape_rules_calls_before = ctx.usage.api_calls
        _shape_wiki = _wiki_res(ctx)
        _shape_raw = _raw_res(ctx)
        summary = run_shape_rule_phase(
            knowledge_store=_shape_knowledge,
            wiki_store=_shape_wiki.store,
            wiki_location=_shape_wiki.location,
            raw_store=_shape_raw.store,
            raw_location=_shape_raw.location,
            raw_folder=_raw_folder(ctx),
            config=ctx.config,
            deadline_check=_deadline_check,
            dry_run=ctx.dry_run,
            unclaimed_candidates=unclaimed_candidates,
            cache_dir=_resolve_cache_dir(ctx.cache_dir),
        )
    assert ctx.usage.api_calls == _shape_rules_calls_before, (
        "shape-rule phase must make zero LLM calls (issue athenaeum#901) -- "
        f"api_calls moved from {_shape_rules_calls_before} to {ctx.usage.api_calls}"
    )
    ctx.shape_rules_summary = summary
    if summary["rules_skipped_malformed"]:
        log.warning(
            "shape-rules: %d malformed rule(s) skipped this run -- see prior "
            "error log lines for each",
            summary["rules_skipped_malformed"],
        )
    if summary["files_matched"]:
        log.info(
            "shape-rules: %d rule(s) loaded, %d/%d candidate file(s) matched, "
            "dispositions=%s",
            summary["rules_loaded"],
            summary["files_matched"],
            summary["files_evaluated"],
            summary["dispositions"],
        )


def _run_intake_audit_phase(ctx: RunContext) -> None:
    """Unrecognised-raw-intake audit (issue athenaeum#836).

    Mechanical, LLM-free, and cheap (one ``raw_root`` walk plus at most a
    handful of pending-question writes — one per distinct unrecognised
    reason/sibling-group, never one per file) — runs unbudgeted in the same
    deterministic-phase family as the shape-rule and correction phases,
    right after shape-rules so a batch it just ``emit``/``rollup``-compiled
    into ``raw/<source>/`` is already visible to
    :func:`athenaeum.corrections.find_correction_batches` and therefore
    correctly excluded here as claimed, never mis-flagged as unrecognised.

    Finds every raw-intake file `athenaeum.intake.discover_raw_files` /
    `discover_auto_memory_files` would never even offer to the tiers —
    wrong extension, or (auto-memory only) a filename that misses the
    naming convention — and raises at most one pending decision per
    ``(reason, sibling-group)`` via
    :func:`athenaeum.answers.raise_pending_question`, deduplicated
    (:mod:`athenaeum.intake_audit`'s fingerprint mechanism) so a steady
    backlog is surfaced once, not re-raised every run.

    Delegates the find-plus-raise work to
    :func:`athenaeum.intake_audit.run_intake_audit` (issue athenaeum#2443);
    this wrapper's own job is threading ``ctx``'s fields through, keeping
    the ``ctx.intake_audit_summary`` assignment, and logging a non-zero
    REAL (non-dry-run) result -- a dry run never logs, matching every other
    deterministic phase's "compute and report counts, write and log
    nothing" dry-run contract.
    """
    from athenaeum.store_decisions import open_store_scope

    # The pending-decision writes are gated by the open store; a dry run writes nothing
    # and opens nothing (athenaeum#3646).
    with (
        contextlib.nullcontext()
        if ctx.dry_run
        else open_store_scope(ctx.knowledge_root, ctx.config)
    ):
        _audit_knowledge = _knowledge_store(ctx)
        _audit_raw = _raw_res(ctx)
        _audit_wiki = _wiki_res(ctx)
        summary = run_intake_audit(
            raw_store=_audit_raw.store,
            raw_location=_audit_raw.location,
            raw_folder=_raw_folder(ctx),
            wiki_store=_audit_wiki.store,
            wiki_location=_audit_wiki.location,
            knowledge_store=_audit_knowledge,
            config=ctx.config,
            dry_run=ctx.dry_run,
            now=ctx.now,
            store=_audit_knowledge,
        )
    ctx.intake_audit_summary = summary
    if not ctx.dry_run and summary["unclaimed_files"]:
        log.info(
            "intake-audit: %d unrecognised raw file(s) across %d group(s) -- "
            "raised %d new pending decision(s) (%d file(s)), %d group(s) "
            "already open/resolved",
            summary["unclaimed_files"],
            summary["groups"],
            summary["raised_groups"],
            summary["raised_files"],
            summary["already_open_groups"],
        )


def _run_raw_retention_phase(ctx: RunContext) -> None:
    """Configurable raw-intake size ceilings, per-file and per-source
    aggregate (issue athenaeum#1269).

    Mechanical, LLM-free, cheap (one filesystem walk of `raw_root`, skipped
    entirely when both thresholds are unset — see
    :func:`athenaeum.intake.check_raw_retention`) — runs in the same
    deterministic, unbudgeted phase family as `_run_intake_audit_phase`
    right before it. Ordering relative to the other deterministic phases is
    inert: this phase only ever reads and reports, it cannot affect what
    any other phase claims or writes, and nothing another phase does
    changes what it counts (grouped here purely because it is the same
    class of read-only audit pass over `raw_root` the intake audit is).

    DETECT AND REPORT ONLY, never act — the load-bearing constraint this
    issue's design settled: crossing either configured ceiling never
    blocks intake, moves a file, or writes an exempt row. It only tallies
    `raw-oversize-file` / `raw-oversize-source` and names the offending
    paths/sources in `ctx.raw_retention_summary`, mirroring
    `_run_intake_audit_phase`'s summary-dict convention. See
    `docs/design/shape-rules.md` §3.5 for the full rationale (size is a reported
    condition, never a shape-rule match predicate).
    """
    summary: dict[str, Any]
    try:
        _retention_raw = _raw_res(ctx)
    except TypeError:
        # A raw root the store seam refuses degrades like a missing raw tree: the
        # all-zero summary (athenaeum#1269), as before the store conversion.
        summary = {
            "raw-oversize-file": 0,
            "raw-oversize-source": 0,
            "oversize_files": [],
            "oversize_sources": [],
        }
    else:
        summary = check_raw_retention(
            _retention_raw.store,
            ctx.config,
            location=_retention_raw.location,
            raw_folder=_raw_folder(ctx),
        )
    ctx.raw_retention_summary = summary
    if summary["raw-oversize-file"] or summary["raw-oversize-source"]:
        log.warning(
            "raw-retention: %d oversize file(s) %s, %d oversize source(s) %s",
            summary["raw-oversize-file"],
            [f["path"] for f in summary["oversize_files"]],
            summary["raw-oversize-source"],
            [s["source"] for s in summary["oversize_sources"]],
        )


def _run_rule_proposal_phase(ctx: RunContext) -> None:
    """Rule-proposal detector wiring (issue athenaeum#1063), closing the
    athenaeum#905 (detector) / athenaeum#921 (applier) loop — see
    `athenaeum.rule_proposals`'s module docstring, "Wiring note".

    **Config-gated OFF by default**
    (:func:`~athenaeum.config.resolve_rule_proposals_enabled`,
    ``librarian.rule_proposals.enabled``, mirroring
    :func:`_run_shape_rule_phase`'s config-gate pattern). Unlike that
    deterministic, LLM-free phase, this one makes a REAL unattended
    model-drafting call, so it needs its own opt-in rather than running
    unconditionally: this wiring adds new recurring spend to the nightly
    run that an operator must consciously turn on. Off (the default), this
    function returns immediately — no client built, no disposition-ledger
    read, ``ctx.rule_proposals_summary`` stays ``None``.

    Called from `run()` immediately before the finalize phase — AFTER the
    auto-memory block (C1-C4 + retire + athenaeum#188 reresolve), and NOT
    reached at all by a `merge_only`/`cluster_only` run (both return before
    this call site, same as finalize) — rather than alongside
    shape-rules/corrections/intake-audit earlier in the run: this phase
    reads `_shape_rule_dispositions.jsonl`, the SAME ledger
    `_run_shape_rule_phase` writes to earlier in this run, and running last
    means THIS run's own newly-deferred rows are already visible to the
    detector's window/threshold count — the same "make this run's own
    writes visible to a later phase in this SAME run" rationale
    `_run_shape_rule_phase`'s docstring gives for its own ordering. Also
    skipped whenever ``ctx.deadline_tripped`` (mirrors the auto-memory
    block's own guard just above its call site) — a run that already blew
    its wall-clock budget must not open a brand-new LLM knob afterward.

    **Deadline participation** deliberately does NOT mirror
    `_run_shape_rule_phase`'s carved-out runtime SHARE. That share exists
    because shape-rules runs FIRST and must be protected from a later,
    possibly-overrunning phase starving it. This phase runs LAST, after the
    entity-tier and auto-memory phases have already spent whatever
    ``ctx.run_deadline`` allowed — carving out a FRESH share at this point
    would extend the run's total wall-clock time past ``max_runtime``,
    exactly what ``run_deadline`` (issue athenaeum#396) exists to bound.
    Instead this phase participates directly in the run's own
    ``ctx.run_deadline``: skipped entirely if already expired, and
    re-checked per-shape via ``deadline_check`` (mirrors
    `_run_shape_rule_phase`'s per-file check — see
    `run_rule_proposal_detection`'s docstring) so a run that trips the
    deadline partway through several qualifying shapes stops cleanly
    instead of overrunning.

    **Cadence**: no separate once-per-period stamp. The detector's own
    ``threshold`` (``librarian.rule_proposals.threshold``, default 50
    disposition rows within ``window_days``) IS the cadence control — a
    shape that has not crossed it yet costs zero LLM calls this run, and
    `run_rule_proposal_detection`'s own idempotency (a shape already
    carrying a pending or rejected proposal is skipped before any drafting
    call) prevents ever re-spending on a shape already handled.
    `_run_shape_rule_phase` has no once-per-period guard beyond its runtime
    share either, so there is nothing further to mirror here.

    **Spend-ledger accounting**: the drafting call's tokens are recorded
    into ``ctx.usage`` tagged ``knob="rule_proposals"`` — the exact
    mechanism the tier-2/3 call sites use (`athenaeum.tiers._record_usage`),
    NOT `_run_shape_rule_phase`'s pattern (that phase makes zero LLM calls
    and asserts so). The knob's resolved provider/model are recorded into
    ``ctx.knob_providers``/``ctx.knob_models`` (mirroring the five
    `_LIBRARIAN_ROUTED_KNOBS`, issue athenaeum#841) so
    ``spend.record_spend_per_knob_provider`` attributes this call's spend
    to its own knob/provider/model rather than falling back to the
    unmodeled default.
    """
    if not resolve_rule_proposals_enabled(ctx.config):
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.rule_proposals_summary = {"skipped_deadline_tripped": True}
        return

    _provider = resolve_provider(
        ctx.config, knob="rule_proposals", default=ctx.provider
    )
    ctx.knob_providers["rule_proposals"] = _provider
    ctx.knob_models["rule_proposals"] = _get_rule_proposals_model(ctx.config)
    client = build_llm_client(
        ctx.config,
        aspect="compile",
        knob="rule_proposals",
        api_key=ctx.api_key,
        # Each SDK retry multiplies the cost estimate the ceiling checks
        # (athenaeum#4352); ``with_retry`` still retries without them.
        max_retries=3 if resolve_rule_proposals_max_usd(ctx.config) is None else 0,
        allowed_providers=ctx.allowed_providers,
    )

    from athenaeum.store_decisions import open_store_scope

    # The proposal ledger append is gated by the open store (athenaeum#3863).
    with open_store_scope(ctx.knowledge_root, ctx.config):
        _rule_wiki = _wiki_res(ctx)
        _rule_raw = _raw_res(ctx)
        summary = run_rule_proposal_detection(
            store=_rule_wiki.store,
            location=_rule_wiki.location,
            raw_store=_rule_raw.store,
            raw_location=_rule_raw.location,
            config=ctx.config,
            client=client,
            now=ctx.now,
            dry_run=ctx.dry_run,
            deadline_check=ctx.deadline_exceeded,
            usage=ctx.usage,
        )
    ctx.rule_proposals_summary = summary
    if summary["skipped_spend_limit"]:
        ctx.run_profile.append(
            (
                "rule-proposals",
                0.0,
                {
                    "reason": "spend-limit",
                    "spend_limit": summary["spend_limit"],
                    "deferred": summary["skipped_spend_limit"],
                },
            )
        )
    if summary["proposed"] or summary["threshold_crossed"]:
        log.info(
            "rule-proposals: %d shape(s) crossed threshold, %d proposal(s) drafted "
            "this run (%d pending/suppressed, %d no-exemplar, %d invalid, %d "
            "no-client, %d deadline-deferred)",
            summary["threshold_crossed"],
            summary["proposed"],
            summary["skipped_pending"] + summary["skipped_suppressed"],
            summary["skipped_no_exemplars"],
            summary["skipped_draft_invalid"],
            summary["skipped_no_client"],
            summary["skipped_deadline"],
        )


def _run_audit_nightly_drain_phase(ctx: RunContext) -> None:
    """Bounded nightly stale-page re-audit drain (issue athenaeum#1630).

    Delegates entirely to :func:`athenaeum.audit_queue.run_nightly_drain` —
    the stale-page scan, the per-run page cap, the spend-share budget check,
    the Batch-transport re-audit call and the write-back all live there (see
    that module's docstring); this function is only the librarian wiring,
    modelled on :func:`_run_rule_proposal_phase`'s own shape immediately
    above (a REAL, opt-in, unattended LLM-spend phase run last, right
    before finalize).

    **Config-gated OFF by default**
    (:func:`~athenaeum.config.resolve_audit_nightly_max_pages`,
    ``audit.nightly_max_pages`` absent -> ``None``): with the key unset,
    ``run_nightly_drain`` returns ``None`` immediately -- no wiki scan, no
    client touched -- and this phase records ``{"reason": "disabled"}`` and
    leaves ``ctx.audit_nightly_drain_summary`` untouched (``None``),
    distinguishing "didn't run" from "ran and drained zero pages", the same
    contract ``rule_proposals_summary`` documents for itself.

    Reuses the SAME per-knob client/model ``_arm_run_deadline`` already
    resolved for ``"classify"`` (``ctx.classify_client`` /
    ``ctx.knob_models["classify"]``) -- the exact knob
    ``athenaeum audit``'s own CLI path resolves via
    ``resolve_model("classify", ...)`` -- rather than building a second
    client. Tokens land in ``ctx.usage`` (passed as ``run_usage``); per
    ``athenaeum.audit_queue``'s own docstring, this phase deliberately never
    writes a spend-ledger row itself -- the finalize phase's
    ``spend.record_spend_per_knob_provider`` call is the ONE ledger write
    for the whole run, covering this phase's tokens along with every other
    phase's.

    Called from ``run()`` immediately after ``_run_rule_proposal_phase`` --
    same deterministic-phase family (last, after entity/auto-memory have
    already spent whatever ``ctx.run_deadline`` allowed), same
    ``ctx.deadline_tripped`` guard as the auto-memory block above it: a run
    that already blew its wall-clock budget must not open a brand-new LLM
    knob afterward.
    """
    if ctx.deadline_tripped:
        ctx.run_profile.append(
            ("audit-nightly-drain", 0.0, {"reason": "deadline-tripped"})
        )
        return

    _start = time.monotonic()
    try:
        from athenaeum.audit_queue import run_nightly_drain
        from athenaeum.store_decisions import open_store_scope

        # The re-audit write-back is gated by the open store (athenaeum#3859).
        with open_store_scope(ctx.knowledge_root, ctx.config):
            _drain_wiki = _wiki_res(ctx)
            summary = run_nightly_drain(
                _drain_wiki.store,
                location=_drain_wiki.location,
                client=ctx.classify_client,
                model=ctx.knob_models.get("classify", ""),
                config=ctx.config,
                now=ctx.now,
                run_usage=ctx.usage,
            )
    except Exception:
        log.exception("audit nightly-drain phase failed; continuing run")
        ctx.run_profile.append(
            ("audit-nightly-drain", time.monotonic() - _start, {"reason": "failed"})
        )
        return

    if summary is None:
        ctx.run_profile.append(
            ("audit-nightly-drain", time.monotonic() - _start, {"reason": "disabled"})
        )
        return

    ctx.audit_nightly_drain_summary = summary.to_dict()
    ctx.run_profile.append(
        (
            "audit-nightly-drain",
            time.monotonic() - _start,
            {
                "reason": summary.reason,
                "reaudited": summary.reaudited,
                "skipped_budget": summary.skipped_budget,
                "stale_remaining": summary.stale_remaining,
            },
        )
    )
    if summary.reaudited or summary.skipped_budget:
        log.info(
            "audit-nightly-drain: %d page(s) re-audited, %d skipped for budget, "
            "%d stale page(s) remaining ($%.4f)",
            summary.reaudited,
            summary.skipped_budget,
            summary.stale_remaining,
            summary.cost_usd,
        )


def _run_page_recompile_phase(ctx: RunContext) -> None:
    """Nightly page-recompile pass (issue athenaeum#2547, slice S6, and
    issue athenaeum#2549, slice S8, of athenaeum#2525) -- the first thing in
    the nightly run that acts on an oversized page at all.

    Delegates entirely to
    :func:`athenaeum.page_recompile_nightly.run_nightly_page_recompile` --
    the candidate walk, the per-run budget, the mode handling, the
    suppression checks, the auto-apply decision and the queueing all live
    there (see that module's docstring); this function is only the
    librarian wiring, modelled on :func:`_run_rule_proposal_phase` directly
    above for client construction, knob attribution and deadline
    participation.

    **ON by default, unlike every other phase in this family.** The three
    phases above it are opt-in because each adds recurring unattended spend
    an operator must consciously accept. The operator ruling on
    athenaeum#2525 made the opposite call here, and gave the reason: nothing
    in the nightly run acted on an oversized page, so a pass that is off by
    default would have left the page-size invariant permanently unenforced.
    The gate is therefore ``librarian.page_recompile.mode: off``
    (:func:`~athenaeum.config.resolve_page_recompile_mode`) -- and on that
    value this function returns BEFORE building a client, so ``off`` really
    does cost nothing, not merely nothing visible (athenaeum#2547 AC2).
    The default mode is ``auto`` (athenaeum#2549): a structure-only plan
    that passes every validation is applied right here with no decision
    item at all; every other plan -- ``cross-page`` always, and anything
    else when ``auto_apply_class``/``never_auto_types`` says so -- is still
    drafted and raised as a ``page-recompile`` decision item, and no page
    outside the auto-applied class is ever written without an operator's
    answer.

    **Placement** (AC1): called from ``run()`` after the entity-tier and
    auto-memory phases and immediately before the finalize phase, beside the
    other late LLM-spend phases -- so it is NOT reached by a ``merge_only``
    or ``cluster_only`` run (both return above this call site, same as
    finalize), and it runs only after the phases that claim the shared
    deadline first have had it. Skipped whenever ``ctx.deadline_tripped``,
    mirroring the auto-memory block's own guard: a run that already blew its
    wall-clock budget must not open a brand-new LLM knob afterward.

    **Deadline participation carves NO share of its own** -- the operator
    ruling on athenaeum#2525 says so outright, and the reason is exactly the
    one :func:`_run_rule_proposal_phase`'s docstring gives for itself: a
    fresh share taken by a phase that runs LAST would extend the run's total
    wall-clock time past ``max_runtime``, which is the one thing
    ``run_deadline`` exists to bound. It participates in
    ``ctx.run_deadline`` directly instead: skipped entirely when already
    expired, and re-checked between pages via ``deadline_check`` so a run
    that trips the deadline partway through the backlog stops cleanly.

    **Heartbeat** (AC10): ``ctx.tick_heartbeat`` is passed through and called
    between pages, so a long pass refreshes the run lock's heartbeat and is
    never mistaken for wedged -- the same per-boundary tick the entity loop
    makes per file.

    **Spend-ledger accounting** (AC9): the phase's calls are recorded into
    ``ctx.usage`` by :func:`~athenaeum.page_recompile_plan.plan_page`, which
    tags each one with the knob that made it, so a page-recompile night is
    attributed correctly by ``athenaeum spend --by-knob`` and counts against
    the run's own ``max_api_calls`` ceiling. The knob's resolved
    provider/model are recorded into
    ``ctx.knob_providers``/``ctx.knob_models`` so
    ``spend.record_spend_per_knob_provider`` attributes this phase's spend to
    its own knob rather than the unmodeled default. As with every other
    phase, the finalize phase's single ledger write covers these tokens; this
    phase writes no spend row itself.
    """
    mode = resolve_page_recompile_mode(ctx.config)
    if mode == "off":
        ctx.run_profile.append(("page-recompile", 0.0, {"reason": "off"}))
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.run_profile.append(
            ("page-recompile", 0.0, {"reason": "deadline-tripped", "mode": mode})
        )
        return
    # athenaeum#4159: page recompile is maintenance, not intake. A triggered tick
    # runs it at most once per maintenance interval; the nightly run always does.
    # Interval only: an unchanged wiki still has its oversized-page backlog, so
    # the "nothing it reads has changed" skip does not apply to this phase.
    if _skip_maintenance_scan(ctx, "page-recompile", interval_only=True):
        return

    _start = time.monotonic()
    calls_before = ctx.usage.api_calls
    try:
        from athenaeum.page_recompile_nightly import (
            PAGE_RECOMPILE_KNOB,
            run_nightly_page_recompile,
        )
        from athenaeum.page_recompile_plan import _get_page_recompile_model

        _provider = resolve_provider(
            ctx.config, knob=PAGE_RECOMPILE_KNOB, default=ctx.provider
        )
        ctx.knob_providers[PAGE_RECOMPILE_KNOB] = _provider
        ctx.knob_models[PAGE_RECOMPILE_KNOB] = _get_page_recompile_model(ctx.config)
        client = build_llm_client(
            ctx.config,
            aspect="compile",
            knob=PAGE_RECOMPILE_KNOB,
            api_key=ctx.api_key,
            max_retries=3,
            allowed_providers=ctx.allowed_providers,
        )
        _wres = _wiki_res(ctx)
        summary = run_nightly_page_recompile(
            _wres.store,
            location=_wres.location,
            client=client,
            config=ctx.config,
            now=ctx.now.date() if ctx.now is not None else None,
            usage=ctx.usage,
            deadline_check=ctx.deadline_exceeded,
            heartbeat=ctx.tick_heartbeat,
            dry_run=ctx.dry_run,
        )
    except Exception:
        # A defect in this phase must never change a run's exit code; every
        # other late phase in this family is wrapped the same way
        # (`log.exception` re-raises nothing, so BLE001 does not fire on a
        # bare `except Exception:` that logs the traceback).
        log.exception("page-recompile phase failed; continuing run")
        # A pass that failed after spending still counts toward the interval.
        failed: dict[str, Any] = {"reason": "failed"}
        if ctx.usage.api_calls > calls_before:
            failed.update({SCAN_SPENT_FIELD: 1, **_scan_inputs(ctx, fingerprint=False)})
        ctx.run_profile.append(("page-recompile", time.monotonic() - _start, failed))
        return

    ctx.page_recompile_summary = summary.to_dict()
    fields = summary.as_profile_fields()
    # A pass that achieved nothing because no call answered, or because its
    # budget allowed none, is not the day's pass.
    nothing_done = not (summary.planned or summary.applied) and (
        (summary.invalid and summary.unreachable >= summary.invalid)
        or (not summary.invalid and summary.skipped_budget)
    )
    if not nothing_done and (
        fields.get("reason") != "deadline-tripped" or summary.api_calls
    ):
        # athenaeum#4159: a pass that ran, or spent before stopping, counts
        # toward the maintenance interval.
        fields.update({SCAN_SPENT_FIELD: 1, **_scan_inputs(ctx, fingerprint=False)})
    ctx.run_profile.append(("page-recompile", time.monotonic() - _start, fields))


def _run_signal_mining_phase(ctx: RunContext) -> None:
    """Self-tuning loop nightly wiring (issue athenaeum#2020, athenaeum#719
    Plan steps 7-8): mining -> dimension-proposal drafting, behind ONE
    master gate.

    **Config-gated OFF by default**
    (:func:`~athenaeum.config.resolve_signal_mining_enabled`,
    ``librarian.signal_mining.enabled``), mirroring
    `_run_rule_proposal_phase`'s own gate pattern exactly, per issue
    athenaeum#2020 AC4's own text. Off (the default), this function returns
    immediately -- no ledger read, no mining pass,
    ``ctx.signal_mining_summary`` stays ``None``.

    Unlike `_run_rule_proposal_phase`, this phase makes NO LLM call --
    :mod:`athenaeum.signal_mining`'s two detectors and
    :mod:`athenaeum.dimension_proposals`'s drafter are all fully
    deterministic (see their own module docstrings) -- so there is no
    client to build, no knob-provider/model to record, and no spend-ledger
    entry.

    **Dry-run** (:func:`~athenaeum.config.resolve_signal_mining_dry_run`,
    default True, OR'd with the run's own ``ctx.dry_run``): drafted
    proposals are computed and reported in the summary but never appended
    to ``_dimension_proposals.jsonl`` -- the exact mechanism
    :func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`'s
    own ``dry_run`` kwarg already provides; this phase is simply the first
    caller that reaches it from the nightly run.

    Mines BOTH signal sources (issue athenaeum#2017 AC2/AC3: "mined by the
    same shape-clustering machinery... feeding the same proposal drafter")
    -- :func:`athenaeum.signal_mining.mine_underdetermined_shapes` and
    :func:`athenaeum.signal_mining.mine_decision_shapes` -- and feeds every
    triggered shape from either into ONE
    :func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`
    call.

    Called from ``run()`` immediately after `_run_audit_nightly_drain_phase`
    -- same "opt-in, zero-cost-until-enabled phase runs LAST" position, and
    skipped under the identical ``ctx.deadline_tripped`` guard (a run that
    already blew its wall-clock budget must not open a brand-new phase).

    **Ratification and closure are deliberately NOT part of this phase.**
    Ratification (a human answering a drafted proposal,
    ``decision_answers._apply_dimension_proposal_answer``) and closure
    (ingesting that resolution as a claim,
    ``resolution_claims.ingest_resolution_claim``, already wired into
    ``decision_answers.apply_decision_answers``) both happen OUTSIDE the
    nightly run, at answer-apply time -- this phase gates only the
    automated, unattended half of the loop (mining + drafting). The
    convergence REPORT (:mod:`athenaeum.convergence`) is likewise never
    gated here: it is a free, read-only computation over ledgers that
    already exist, surfaced on demand via ``athenaeum convergence``
    regardless of this key -- an operator must be able to check the
    registry's history even while the automated loop stays off.
    """
    if not resolve_signal_mining_enabled(ctx.config):
        return
    # athenaeum#3647: dimension proposals have their own switch; signal mining
    # stays the master gate above.
    if not resolve_dimension_proposals_enabled(ctx.config):
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.signal_mining_summary = {"skipped_deadline_tripped": True}
        ctx.run_profile.append(("signal-mining", 0.0, {"reason": REASON_SKIPPED_DEADLINE}))
        return
    if _skip_maintenance_scan(ctx, "signal-mining"):
        ctx.signal_mining_summary = {"skipped": ctx.run_profile[-1][2]["reason"]}
        return

    # The run deadline covers this phase too: resolving one ledger entry can
    # walk the whole wiki, and this loop once ran 28 minutes past the deadline
    # without a log line.
    _start = time.monotonic()
    _stop = ctx.deadline_watch("signal-mining")
    _inputs = _scan_inputs(ctx)
    try:
        from athenaeum.dimension_proposals import run_dimension_proposal_drafting
        from athenaeum.signal_mining import (
            coord_origins_for_decision_shapes,
            load_mining_progress,
            mine_decision_shapes,
            mine_underdetermined_shapes,
            save_mining_progress,
        )
        from athenaeum.store_decisions import open_store_scope

        mining_store = _wiki_store(ctx)
        # A pass the deadline cut short keeps what it worked out, in the cache
        # directory, and the next run resumes from there: on a large store one
        # pass needs more time than a tick has left after the compile.
        _progress_dir = _resolve_cache_dir(ctx.cache_dir)
        _progress = (
            {} if ctx.dry_run else load_mining_progress(_progress_dir, store_id=_scan_store_id(ctx))
        )
        _resumed = len(_progress)
        verdict_shapes = mine_underdetermined_shapes(
            mining_store, config=ctx.config, now=ctx.now, should_stop=_stop, progress=_progress
        )
        _cut_short = _stop()
        if not ctx.dry_run and (_cut_short or _resumed):
            save_mining_progress(
                _progress_dir,
                store_id=_scan_store_id(ctx),
                progress=_progress if _cut_short else {},
            )
        if _cut_short:
            # Shapes counted over part of the ledger are not evidence: draft nothing.
            _stop.done()
            ctx.note_deadline_stop("signal-mining")
            ctx.signal_mining_summary = {"stopped_deadline": True}
            ctx.run_profile.append(
                (
                    "signal-mining",
                    time.monotonic() - _start,
                    {"reason": "deadline", "entries_done": len(_progress)},
                )
            )
            return
        decision_shapes = mine_decision_shapes(mining_store, config=ctx.config, now=ctx.now)
        shapes = verdict_shapes + decision_shapes
        # Decision-sourced shapes' `example_pairs` holds decision ids, not
        # comparator pair keys (see `coord_origins_for_decision_shapes`'s own
        # docstring, Sentry PRRT_kwDOSEs9CM6qiPZL) -- without this, every
        # decision-sourced proposal would draft with empty `coord_origins`,
        # making it unfindable by `mark_proposals_stale_for_decision` if the
        # backing resolution is later revoked (issue athenaeum#2017 AC5).
        coord_origins_by_pair = coord_origins_for_decision_shapes(decision_shapes)

        dry_run = (
            bool(ctx.dry_run)
            or resolve_signal_mining_dry_run(ctx.config)
            or resolve_dimension_proposals_dry_run(ctx.config)
        )
        # The proposal ledger append is gated by the open store (athenaeum#3863).
        proposals_wiki = _wiki_res(ctx)
        with open_store_scope(ctx.knowledge_root, ctx.config):
            summary = run_dimension_proposal_drafting(
                shapes,
                store=proposals_wiki.store,
                location=proposals_wiki.location,
                config=ctx.config,
                coord_origins_by_pair=coord_origins_by_pair,
                dry_run=dry_run,
                now=ctx.now,
            )
    except Exception:
        log.exception("signal-mining phase failed; continuing run")
        ctx.signal_mining_summary = {"skipped_failed": True}
        # Whatever went wrong, the next pass starts clean rather than from a
        # progress file that may be what broke this one.
        if not ctx.dry_run:
            try:
                from athenaeum.signal_mining import save_mining_progress as _clear

                _clear(_resolve_cache_dir(ctx.cache_dir), store_id=_scan_store_id(ctx), progress={})
            except Exception as exc:  # noqa: BLE001 — best effort
                log.debug("signal-mining progress not cleared: %s", exc)
        ctx.run_profile.append(("signal-mining", time.monotonic() - _start, {"reason": "failed"}))
        return

    _stop.done()
    ctx.run_profile.append(
        ("signal-mining", time.monotonic() - _start, {"reason": "completed", **_inputs})
    )
    ctx.signal_mining_summary = {
        "shapes_seen": summary.shapes_seen,
        "candidates_seen": summary.candidates_seen,
        "proposed": summary.proposed,
        "skipped_pending": summary.skipped_pending,
        "skipped_suppressed": summary.skipped_suppressed,
        "dry_run": dry_run,
        "drafted_ids": [d.id for d in summary.drafts],
    }
    if summary.proposed or summary.drafts:
        log.info(
            "signal-mining: %d shape(s) triggered, %d candidate(s), %d proposal(s) "
            "%s (%d pending, %d suppressed)",
            summary.shapes_seen,
            summary.candidates_seen,
            len(summary.drafts),
            "listed (dry-run)" if dry_run else "queued",
            summary.skipped_pending,
            summary.skipped_suppressed,
        )


def _withdraw_tier_movement_proposals(ctx: RunContext) -> None:
    """Mark pending tier-movement proposals withdrawn (athenaeum#4238)."""
    try:
        from athenaeum.store_decisions import open_store_scope
        from athenaeum.tier_movement_proposals import (
            withdraw_unanswerable_tier_movement_proposals,
        )

        with open_store_scope(ctx.knowledge_root, ctx.config):
            _wres = _wiki_res(ctx)
            count = withdraw_unanswerable_tier_movement_proposals(
                store=_wres.store, location=_wres.location, now=ctx.now
            )
    except Exception:
        log.exception("tier-movement proposals: withdrawal failed; continuing run")
        return
    if count:
        log.info("tier-movement proposals: withdrew %d that nothing can answer", count)


def _run_tier_movement_proposals_phase(ctx: RunContext) -> None:
    """Tier-movement advisory-review proposal drafting (issue athenaeum#2019,
    athenaeum#719 Plan step 6), threaded through the self-tuning loop's ONE
    master gate -- mirrors `_run_signal_mining_phase` immediately above.

    **Config-gated OFF by default**
    (:func:`~athenaeum.config.resolve_signal_mining_enabled`, the SAME
    master key `_run_signal_mining_phase` checks -- not a key of this
    phase's own). Off (the default), this function returns immediately --
    no usage-report read, no ledger touch,
    ``ctx.tier_movement_proposals_summary`` stays ``None``.

    :func:`athenaeum.tier_movement_proposals.run_tier_movement_proposal_drafting`
    carries its OWN second, independent gate
    (:func:`~athenaeum.config.resolve_tier_movement_proposals_enabled`,
    default OFF), which it checks internally and returns an empty summary
    when off -- this phase deliberately does NOT duplicate that check: the
    drafter owns its own gate, this phase only owns whether the drafter is
    invoked at all this run (the master key).

    **Dry-run** (``ctx.dry_run`` OR'd with
    :func:`~athenaeum.config.resolve_signal_mining_dry_run`, identical
    precedence to `_run_signal_mining_phase`): drafted proposals are
    computed and reported in the summary but never appended to
    ``_tier_movement_proposals.jsonl``.

    Deterministic -- no LLM, no client (see the drafter module's own
    docstring) -- so, like `_run_signal_mining_phase`, there is no
    knob-provider/model to record and no spend-ledger entry.

    Called from ``run()`` immediately after `_run_signal_mining_phase` --
    same position, same ``ctx.deadline_tripped`` guard.
    """
    # athenaeum#4238: before the gates below. Proposals already pending leave the
    # queue whether or not anything still drafts them.
    if not (ctx.dry_run or ctx.deadline_tripped or ctx.deadline_exceeded()):
        _withdraw_tier_movement_proposals(ctx)
    if not resolve_signal_mining_enabled(ctx.config):
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.tier_movement_proposals_summary = {"skipped_deadline_tripped": True}
        return
    if _skip_maintenance_scan(ctx, "tier-movement-proposals"):
        ctx.tier_movement_proposals_summary = {"skipped": ctx.run_profile[-1][2]["reason"]}
        return

    _start = time.monotonic()
    _inputs = _scan_inputs(ctx, phase="tier-movement-proposals")
    try:
        from athenaeum.store_decisions import open_store_scope
        from athenaeum.tier_movement_proposals import run_tier_movement_proposal_drafting

        dry_run = bool(ctx.dry_run) or resolve_signal_mining_dry_run(ctx.config)
        # The proposal ledger append is gated by the open store (athenaeum#3863).
        with open_store_scope(ctx.knowledge_root, ctx.config):
            _wres = _wiki_res(ctx)
            summary = run_tier_movement_proposal_drafting(
                store=_wres.store,
                location=_wres.location,
                config=ctx.config,
                dry_run=dry_run,
                now=ctx.now,
            )
    except Exception:
        log.exception("tier-movement-proposals phase failed; continuing run")
        ctx.tier_movement_proposals_summary = {"skipped_failed": True}
        return

    ctx.run_profile.append(
        (
            "tier-movement-proposals",
            time.monotonic() - _start,
            {"reason": "completed", **_inputs},
        )
    )
    ctx.tier_movement_proposals_summary = {
        "candidates_seen": summary.candidates_seen,
        "proposed": summary.proposed,
        "skipped_pending": summary.skipped_pending,
        "skipped_suppressed": summary.skipped_suppressed,
        "skipped_below_threshold": summary.skipped_below_threshold,
        "dry_run": dry_run,
        "drafted_ids": [d.id for d in summary.drafts],
    }
    if summary.proposed or summary.drafts:
        log.info(
            "tier-movement-proposals: %d candidate(s), %d proposal(s) "
            "%s (%d pending, %d suppressed, %d below threshold)",
            summary.candidates_seen,
            len(summary.drafts),
            "listed (dry-run)" if dry_run else "queued",
            summary.skipped_pending,
            summary.skipped_suppressed,
            summary.skipped_below_threshold,
        )


def _withdraw_old_auto_apply_proposals(ctx: RunContext) -> None:
    """Withdraw pending proposals drafted under the old evidence rule."""
    try:
        from athenaeum.auto_apply_proposals import withdraw_old_rule_proposals
        from athenaeum.store_decisions import open_store_scope

        proposals_wiki = _wiki_res(ctx)
        with open_store_scope(ctx.knowledge_root, ctx.config):
            withdraw_old_rule_proposals(
                proposals_wiki.store, location=proposals_wiki.location, now=ctx.now
            )
    except Exception:
        log.exception("auto-apply-proposals withdrawal failed; continuing run")


def _run_auto_apply_proposals_phase(ctx: RunContext) -> None:
    """Auto-apply-threshold widen proposal drafting (issue athenaeum#2018,
    athenaeum#719 Plan step 6), threaded through the self-tuning loop's ONE
    master gate -- mirrors `_run_tier_movement_proposals_phase` immediately
    above.

    **Config-gated OFF by default**
    (:func:`~athenaeum.config.resolve_signal_mining_enabled`, the master
    key) AND by its own switch
    (:func:`~athenaeum.config.resolve_auto_apply_proposals_enabled`,
    ``librarian.auto_apply_proposals.enabled``, athenaeum#3647). The drafters
    (:func:`athenaeum.auto_apply_proposals.run_auto_apply_proposal_detection`)
    check nothing before drafting, so this phase applies both gates directly
    rather than delegating to them.

    The *actions* list passed to the drafter is
    ``sorted(athenaeum.resolutions.DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION)``
    -- the canonical per-action vocabulary the auto-apply gate itself
    resolves thresholds for
    (:func:`~athenaeum.resolutions.resolve_auto_apply_threshold_for`) --
    rather than a hand-written list, so a newly-added resolver action is
    covered automatically the next time this phase runs, with no second
    edit required here.

    **Withdrawal ignores the switches** (athenaeum#4376): pending proposals
    drafted under the old evidence rule are withdrawn even with drafting off or
    the run's deadline passed; only a dry run (``ctx.dry_run``) skips it.

    **Ordering: must run AFTER `_run_audit_nightly_drain_phase`** (and, by
    virtue of this phase's call position in ``run()``, after
    `_run_signal_mining_phase`/`_run_tier_movement_proposals_phase` too):
    this rail reads the calibration ledger (via
    :func:`athenaeum.auto_apply_proposals.resolver_action_outcomes`), which the
    nightly drain's own audit sampling may have just written this same run.

    **Dry-run**: identical precedence to the two phases above (``ctx.dry_run``
    OR'd with :func:`~athenaeum.config.resolve_signal_mining_dry_run`).

    Deterministic -- no LLM, no client -- same as the two phases above.

    **A second drafter, same phase, same gate** (issue athenaeum#2219,
    design §8.3): right after the resolver-action widen pass above,
    :func:`athenaeum.auto_apply_proposals.run_attribution_threshold_proposal_detection`
    runs over :data:`athenaeum.pii_attribution.QUESTION_CLASSES` -- the
    seam's OWN question-class vocabulary, not a hand-written list, so a
    newly-added class is covered automatically the next time this phase
    runs, mirroring the resolver-action pass's own "no second edit required
    here" design intent. No new config knob and no new gate: it shares
    ``resolve_signal_mining_enabled`` and the SAME dry-run precedence, and
    runs at the SAME call position, which already satisfies the "must run
    AFTER `_run_audit_nightly_drain_phase`" ordering constraint this rail
    needs for the same reason the resolver-action one does (both read
    the calibration ledger, which the nightly
    drain's audit sampling may have just written this same run). A SEPARATE
    ``try``/``except`` so a failure in one drafter never suppresses the
    other's result. Safe to run unconditionally once the master key is on:
    a draft changes no threshold until a human approves it (issue
    athenaeum#2219 AC5).
    """
    # athenaeum#4376: before the gates below, so old-rule proposals leave the
    # queue whether or not anything still drafts them.
    if not ctx.dry_run:
        _withdraw_old_auto_apply_proposals(ctx)
    if not resolve_signal_mining_enabled(ctx.config):
        return
    # athenaeum#3647: this phase has its own switch on top of the master one.
    if not resolve_auto_apply_proposals_enabled(ctx.config):
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.auto_apply_proposals_summary = {"skipped_deadline_tripped": True}
        ctx.attribution_threshold_proposals_summary = {"skipped_deadline_tripped": True}
        return

    dry_run = bool(ctx.dry_run) or resolve_signal_mining_dry_run(ctx.config)

    try:
        from athenaeum.auto_apply_proposals import run_auto_apply_proposal_detection
        from athenaeum.resolutions import DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION
        from athenaeum.store_decisions import open_store_scope

        actions = sorted(DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION)
        # The proposal ledger append is gated by the open store (athenaeum#3863).
        proposals_wiki = _wiki_res(ctx)
        with open_store_scope(ctx.knowledge_root, ctx.config):
            summary = run_auto_apply_proposal_detection(
                actions,
                store=proposals_wiki.store,
                location=proposals_wiki.location,
                config=ctx.config,
                dry_run=dry_run,
                now=ctx.now,
            )
    except Exception:
        log.exception("auto-apply-proposals phase failed; continuing run")
        ctx.auto_apply_proposals_summary = {"skipped_failed": True}
    else:
        ctx.auto_apply_proposals_summary = {
            "actions_seen": summary.actions_seen,
            "not_warranted": summary.not_warranted,
            "proposed": summary.proposed,
            "skipped_pending": summary.skipped_pending,
            "skipped_suppressed": summary.skipped_suppressed,
            "dry_run": dry_run,
            "drafted_ids": [d.id for d in summary.drafts],
        }
        if summary.proposed or summary.drafts:
            log.info(
                "auto-apply-proposals: %d action(s), %d proposal(s) %s "
                "(%d not warranted, %d pending, %d suppressed)",
                summary.actions_seen,
                len(summary.drafts),
                "listed (dry-run)" if dry_run else "queued",
                summary.not_warranted,
                summary.skipped_pending,
                summary.skipped_suppressed,
            )

    try:
        from athenaeum.auto_apply_proposals import run_attribution_threshold_proposal_detection
        from athenaeum.pii_attribution import QUESTION_CLASSES
        from athenaeum.store_decisions import open_store_scope

        question_classes = sorted(QUESTION_CLASSES)
        # The proposal ledger append is gated by the open store (athenaeum#3863).
        proposals_wiki = _wiki_res(ctx)
        with open_store_scope(ctx.knowledge_root, ctx.config):
            attribution_summary = run_attribution_threshold_proposal_detection(
                question_classes,
                store=proposals_wiki.store,
                location=proposals_wiki.location,
                config=ctx.config,
                dry_run=dry_run,
                now=ctx.now,
            )
    except Exception:
        log.exception("attribution-threshold-proposals phase failed; continuing run")
        ctx.attribution_threshold_proposals_summary = {"skipped_failed": True}
        return

    ctx.attribution_threshold_proposals_summary = {
        "actions_seen": attribution_summary.actions_seen,
        "not_warranted": attribution_summary.not_warranted,
        "proposed": attribution_summary.proposed,
        "skipped_pending": attribution_summary.skipped_pending,
        "skipped_suppressed": attribution_summary.skipped_suppressed,
        # Issue athenaeum#2219 (Seer finding A / PR athenaeum#2269): a class
        # pinned by explicit `librarian.attribution.thresholds.<class>`
        # config, so no proposal was even drafted for it.
        "skipped_pinned_by_config": attribution_summary.skipped_pinned_by_config,
        "dry_run": dry_run,
        "drafted_ids": [d.id for d in attribution_summary.drafts],
    }
    if attribution_summary.proposed or attribution_summary.drafts:
        log.info(
            "attribution-threshold-proposals: %d class(es), %d proposal(s) %s "
            "(%d not warranted, %d pending, %d suppressed, %d pinned by config)",
            attribution_summary.actions_seen,
            len(attribution_summary.drafts),
            "listed (dry-run)" if dry_run else "queued",
            attribution_summary.not_warranted,
            attribution_summary.skipped_pending,
            attribution_summary.skipped_suppressed,
            attribution_summary.skipped_pinned_by_config,
        )


def _run_attribution_shadow_phase(ctx: RunContext) -> None:
    """Attribution escalation: shadow estimate AND real enforcement (issues
    athenaeum#2212, athenaeum#2220; design §9.1/§9.2).

    Two sweeps, back to back, over two disjoint populations of parked
    suspects:

    - :func:`athenaeum.pii_attribution.escalate_shadow_suspects` over
      SHADOW suspects (``shadow: true`` — not withheld by any writer,
      design §9.1's observe estimate). Passes ``apply=False``: it logs the
      placement it WOULD have made, with its calibrated probability, and
      **files nothing**.
    - :func:`athenaeum.pii_attribution.escalate_enforced_suspects` over
      NON-shadow :data:`~athenaeum.pii_attribution.DISPOSITION_SUSPECT`
      suspects — values a writer already WITHHELD from their target
      because :func:`athenaeum.pii_attribution.should_enforce_verdict` said
      so (design §9.1's enforce path: a per-writer decision made at write
      time, not a mode check made here). Passes ``apply=True``: an
      at-or-above-threshold answer actually FILES, through the same
      placement executor. A below-threshold or unsettled answer queues an
      :class:`~athenaeum.models.EscalationItem`, which this phase hands to
      :func:`athenaeum.tiers.tier4_escalate` — the handoff the shadow sweep
      deliberately skips (design §8.1 sends such an item to a human only
      "when the mode is enforce", and a withheld suspect existing at all
      is already that signal; D1-narrow's own non-shadow entries carry no
      question and are filtered out by disposition before either sweep,
      see :func:`athenaeum.pii_attribution.escalate_enforced_suspects`).

    **Why this site.** It is the one place in the pipeline where all four
    conditions hold:

    - It runs AFTER every writer. The design (§9.1) requires each writer's
      output to be unchanged in observe mode, and the only way to be
      structurally sure of that is to run after they have all finished. The
      two other candidate sites are both inside per-raw-file loops —
      ``process_one``'s own ``build_attribution_context`` call (athenaeum#2216)
      and ``batch._finalize``'s — so neither can see a suspect a LATER file's
      writer parks, and neither can bound the work per RUN.
    - It is once per run, so :func:`~athenaeum.config.
      resolve_attribution_max_escalations_per_run` is a real per-run cap
      rather than a per-file one multiplied by the file count.
    - A suspect parked by THIS run's own writers is already on disk by the
      time it reads the directory — the same "make this run's own writes
      visible to a later phase in this same run" ordering rationale
      :func:`_run_rule_proposal_phase` gives for its own placement.
    - ``ctx`` already holds the config, the ``TokenUsage``, the API key and
      the wiki/knowledge roots, so the phase needs no new plumbing.

    **Two guards, both needed.** The config gate
    (:func:`~athenaeum.config.resolve_attribution_escalate`) is DEFAULT OFF,
    for the reason :func:`_run_rule_proposal_phase`'s is: this adds a new
    unattended model call to the nightly run. And even enabled,
    ``escalate_shadow_suspects`` is a no-op without a client — a clientless
    escalation yields ``unclear`` for every suspect (design §6.3) and would
    flood the human queue on every run, which is the one way a default-on
    observe hook could do damage.

    **The shadow sweep's queue items are counted, not filed** — unchanged
    from athenaeum#2212: design §8.1 sends an item with no valid calibration
    to a human only when "the mode is ``enforce``", and a SHADOW suspect is
    exactly the population no writer withheld, so there is nothing for a
    human to settle yet. The ENFORCE sweep's queue items (below) are the
    ones actually handed to :func:`tier4_escalate`.

    Skipped whenever ``ctx.deadline_tripped`` or the deadline has expired,
    mirroring its opt-in siblings above: a run that already blew its
    wall-clock budget must not open a brand-new LLM knob afterward.
    """
    if not resolve_attribution_escalate(ctx.config):
        return
    if ctx.deadline_tripped or ctx.deadline_exceeded():
        ctx.attribution_shadow_summary = {"skipped_deadline_tripped": True}
        return

    _provider = resolve_provider(ctx.config, knob="attribution", default=ctx.provider)
    ctx.knob_providers["attribution"] = _provider
    ctx.knob_models["attribution"] = pii_attribution._get_attribution_model_for_preflight(
        ctx.config
    )
    client = build_llm_client(
        ctx.config,
        aspect="compile",
        knob="attribution",
        api_key=ctx.api_key,
        max_retries=3,
        allowed_providers=ctx.allowed_providers,
    )

    from athenaeum.store_decisions import open_store_scope

    try:
        # The memo and log appends, the judgements, the placements and the queued
        # questions are gated and screened by the open store; a dry run opens nothing,
        # as the intake audit's does (athenaeum#3646).
        with (
            contextlib.nullcontext()
            if ctx.dry_run
            else open_store_scope(ctx.knowledge_root, ctx.config)
        ):
            context = pii_attribution.build_attribution_context(
                _knowledge_store(ctx), ctx.config
            )
            cap = resolve_attribution_max_escalations_per_run(ctx.config)
            summary = pii_attribution.escalate_shadow_suspects(
                context,
                client=client,
                config=ctx.config,
                usage=ctx.usage,
                limit=cap,
            )
            enforce_summary = pii_attribution.escalate_enforced_suspects(
                context,
                client=client,
                config=ctx.config,
                usage=ctx.usage,
                limit=cap,
            )
            if enforce_summary.queue_items:
                # Issue athenaeum#2220 (handoff note on the issue, from
                # athenaeum#2212's shadow-only phase): the items already exist,
                # tested end-to-end through the real tier4_escalate
                # (tests/test_attribution_escalation.py::
                # TestRawValueNeverReachesPendingQuestions) -- this is the one
                # caller on this path that hands them over.
                tier4_escalate(
                    list(enforce_summary.queue_items),
                    ctx.wiki_root / "_pending_questions.md",
                    config=ctx.config,
                    projects_root=ctx.projects_root,
                    store=_knowledge_store(ctx),
                )
    except Exception:
        log.exception("attribution escalation phase failed; continuing run")
        ctx.attribution_shadow_summary = {"skipped_failed": True}
        return

    ctx.attribution_shadow_summary = {
        "considered": summary.considered,
        "escalated": summary.escalated,
        "proposed": summary.proposed,
        "would_queue": summary.queued,
        "memo_hits": summary.memo_hits,
        # Issue athenaeum#2212: these three plus `escalated` partition
        # `considered` exactly, so the row reconciles instead of leaving an
        # operator to infer a remainder. `skipped_over_cap` is now the
        # still-needs-escalating tail, which must drain across runs.
        "skipped_not_suspect": summary.skipped_not_suspect,
        "skipped_already_answered": summary.skipped_already_answered,
        "skipped_over_cap": summary.skipped_over_cap,
        # Issue athenaeum#2220: the enforce sweep's own counters, over the
        # disjoint withheld-suspect population. `enforced_filed` is the
        # subset of `enforced_escalated` that actually wrote (the rest
        # queued to tier4_escalate above).
        "enforced_considered": enforce_summary.considered,
        "enforced_escalated": enforce_summary.escalated,
        "enforced_filed": sum(
            1
            for p in enforce_summary.placements
            if p.outcome in (PLACEMENT_FILED, PLACEMENT_MERGE_PROPOSED)
        ),
        "enforced_queued": enforce_summary.queued,
        "enforced_skipped_already_answered": enforce_summary.skipped_already_answered,
        "enforced_skipped_over_cap": enforce_summary.skipped_over_cap,
    }
    if summary.escalated or summary.skipped_already_answered:
        log.info(
            "attribution shadow-escalation: %d/%d suspect(s) escalated, "
            "%d proposed placement(s) logged and NOTHING filed, %d would reach "
            "a human, %d already answered (no call), %d not a suspect, "
            "%d still to do and left for the next run (over cap)",
            summary.escalated,
            summary.considered,
            summary.proposed,
            summary.queued,
            summary.skipped_already_answered,
            summary.skipped_not_suspect,
            summary.skipped_over_cap,
        )
    if enforce_summary.escalated or enforce_summary.skipped_already_answered:
        log.info(
            "attribution enforce-escalation: %d/%d withheld suspect(s) "
            "escalated, %d filed for real, %d sent to the human queue, "
            "%d already answered (no call), %d still to do (over cap)",
            enforce_summary.escalated,
            enforce_summary.considered,
            ctx.attribution_shadow_summary["enforced_filed"],
            enforce_summary.queued,
            enforce_summary.skipped_already_answered,
            enforce_summary.skipped_over_cap,
        )


def _run_store_intake_phase(ctx: RunContext) -> None:
    """A store's raw intake on this install (intake routing S15, athenaeum#2625 §8.1).

    Hands each file under ``raw/_stores/<store_id>/`` to the per-store dispatcher
    (:func:`athenaeum.store_intake_dispatch.dispatch_store_intake`). Deterministic,
    LLM-free, and never fatal: discovery for classify skips that tree, so this is
    the only reader. A dry run reads and writes nothing.
    """
    if ctx.dry_run:
        return
    import importlib

    from athenaeum.store_decisions import open_store_scope
    from athenaeum.store_intake_dispatch import dispatch_store_intake

    try:
        # The retract handler (L4) sits on top of retire_pages, which imports this
        # module; it is loaded by name here rather than imported so the import
        # graph keeps no librarian -> raise_retract -> retire_pages -> librarian loop.
        importlib.import_module("athenaeum.raise_retract").register_retract_handler()
        # The decisions and archives it writes are gated by the open store (athenaeum#3864).
        with open_store_scope(ctx.knowledge_root, ctx.config):
            report = dispatch_store_intake(
                _knowledge_store(ctx),
                ctx.config,
                cache_dir=_resolve_cache_dir(None),
            )
    except Exception as exc:  # noqa: BLE001 - a store's intake never stops the run
        log.warning("store intake phase failed (%s)", type(exc).__name__)
        return
    out_run_stats = getattr(ctx, "out_run_stats", None)  # a partial context has none
    if out_run_stats is not None:
        # athenaeum#4159: what `ingest` may stamp; a deferred file stays waiting.
        out_run_stats["store_intake_settled"] = sorted(
            f"raw/{STORE_RAW_DIRNAME}/{name}" for name in report.settled
        )
    if report.files_read:
        log.info(
            "store intake: %d file(s) read, %d handled, %d misaddressed, %d nonconforming, "
            "%d deferred",
            report.files_read, report.handled, report.misaddressed, report.nonconforming,
            report.deferred,
        )


def _entity_page_type(entity_path: Path | None) -> str:
    """The ``type:`` of the page a correction resolved to; ``""`` when it cannot be read."""
    if entity_path is None:
        return ""
    try:
        meta, _ = parse_frontmatter(_read_text(entity_path))
    except (OSError, UnicodeDecodeError):
        return ""
    return str(meta.get("type") or "").strip()


def _with_do_not_email_line(text: str) -> str | None:
    """*text* with ``do_not_email: true`` in its front matter and every other byte kept.

    ``None`` when one line cannot say it: no front matter, or the key holds a value
    over several lines.
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip("\ufeff").rstrip() != "---":
        return None
    newline = lines[0][len(lines[0].rstrip("\r\n")) :] or "\n"
    mark = f"{pii.DO_NOT_EMAIL_FIELD}: true{newline}"
    for end in range(1, len(lines)):
        if lines[end].rstrip() == "---":
            break
    else:
        return None
    for i in range(1, end):
        if lines[i].startswith(f"{pii.DO_NOT_EMAIL_FIELD}:"):
            lines[i] = mark
            break
    else:
        lines.insert(end, mark)
    marked = "".join(lines)
    meta, _ = parse_frontmatter(marked.replace("\r\n", "\n"))
    # A block value can swallow the new line and read as some other text.
    return marked if meta and meta.get(pii.DO_NOT_EMAIL_FIELD) is True else None


def _mark_page_do_not_email(ctx: RunContext, page: Path, uid: str) -> None:
    """Copy the mark to *page*; a page that cannot take it is named and left."""
    try:
        text = _read_bytes(page).decode("utf-8")
        meta, _ = parse_frontmatter(text.replace("\r\n", "\n"))
        if meta and pii.do_not_email_state(None, meta).marked:
            return
        marked = _with_do_not_email_line(text) if meta else None
        if marked is None:
            raise ValueError("no front matter that one line can mark")
        validate_wiki_meta({**meta, pii.DO_NOT_EMAIL_FIELD: True}, config=ctx.config)
        require_writable_path(page, ctx.knowledge_root, ctx.config, op="do-not-email mark")
        if ctx.dry_run:
            log.info("do-not-email: would mark the page of uid %s", uid)
            return
        _write_page_text(page, marked)
        if pii.DO_NOT_EMAIL_FIELD in meta:  # not marked above, so it said no
            log.warning(
                "do-not-email: the page %s of uid %s said false; replaced, because the "
                "record is marked",
                page.name,
                uid,
            )
    except (_storage.AccessDenied, _storage.NoCallerError):
        raise
    except (ReadOnlySurfaceError, OSError, ValueError, RecursionError) as exc:
        log.warning(
            "do-not-email: the mark was not copied to the page %s of uid %s: %s",
            page.name,
            uid,
            type(exc).__name__,
        )
        return
    log.info("do-not-email: marked the page of uid %s", uid)


def _run_do_not_email_copy_phase(ctx: RunContext) -> None:
    """Put each record's do-not-email mark on the entity's own pages (athenaeum#4229).

    A served caller with no right to the records reads the mark from the page, so a
    mark only a record holds is copied there: one line, ``do_not_email: true``, and no
    reason, date or source. A page already marked is left as it is, so a second run
    changes nothing. A record with no page has no mark to show. The record keeps its
    mark, which the send guards read as before; taking a mark off is not copied.

    Only records and pages that changed since the last run are read. A file that cannot
    be read is named and passed over, only a refusal of the caller stops the phase, and
    what the deadline leaves is done by a later run.
    """
    wiki_at = _wiki_res(ctx)
    deadline = _held_to_pre_entity(ctx, ctx.run_deadline)
    stopped: list[bool] = []

    def stop() -> bool:
        if deadline is not None and time.monotonic() >= deadline:
            stopped.append(True)
        return bool(stopped)

    def skipped(path: Path, exc: Exception) -> None:
        log.warning(
            "do-not-email: %s could not be read and was passed over: %s",
            path.name,
            type(exc).__name__,
        )

    # Every class of page whose records can carry the mark: each excluded location once.
    roots = identity_resolution.excluded_record_roots(wiki_at.store, ctx.config)
    if not roots:
        return  # the records are the pages
    cache_dir = _resolve_cache_dir(None)
    uids: dict[str, None] = {}
    for root in roots:
        _, stats = contact_index_cache.load_with_stats(
            root,
            cache_dir,
            key_source=key_source_from_config(ctx.config, wiki_at.store, cache_dir=cache_dir),
            uid_only=True,
            stop=stop,
            skipped=skipped,
        )
        uids.update(dict.fromkeys(uid for uid, _record in stats.marked))
    if not uids:
        return

    found = entity_index_cache.page_records(
        wiki_at.store,
        cache_dir,
        resolve_locator_surfaces(ctx.knowledge_root, ctx.config),
        reader=ctx.content_reader(),
        location=wiki_at.location,
        stop=stop,
        skipped=skipped,
    )
    pages: dict[str, list[Path]] = {}
    for page, record in found:
        if record.uid in uids:
            pages.setdefault(record.uid, []).append(page)
    for uid in uids:
        for page in pages.get(uid, ()):
            if stop():
                break
            _mark_page_do_not_email(ctx, page, uid)
    if stopped:
        log.info("do-not-email: stopped at the deadline; a later run goes on")
        return
    try:
        listed = wiki_at.store.list("pages", location=wiki_at.location)
    except _storage.AccessDenied:
        raise
    except OSError as exc:  # a folder that cannot be opened: the marks are copied
        log.warning("do-not-email: unindexed pages were not looked for: %s", type(exc).__name__)
        return
    _report_unindexed_pages([str(item.meta.key.name) for item in listed], uids, pages)


def _report_unindexed_pages(
    keys: list[str], uids: dict[str, None], pages: dict[str, list[Path]]
) -> None:
    """Name the files that look like a marked entity's page and are not indexed."""
    known = {page.name for found in pages.values() for page in found}
    for key in keys:
        name = key.rsplit("/", 1)[-1]
        hidden = any(part.startswith(("_", ".")) for part in key.split("/"))
        if key in known or hidden or not name.endswith(".md"):
            continue
        for uid in uids:
            if name == f"{uid}.md" or name.startswith(f"{uid}-"):
                log.warning(
                    "do-not-email: %s is not marked: a page in a subfolder, without a "
                    "name or with broken front matter is not indexed",
                    key,
                )


def _run_correction_phase(ctx: RunContext) -> None:
    """Field-correction fast path (issue athenaeum#797, `docs/design/field-corrections.md`).

    Runs immediately after :func:`_arm_run_deadline` and BEFORE the entity
    tier phase (`docs/design/field-corrections.md` §10.1) — a corpus where the
    reasoning tiers routinely exhaust the wall-clock budget must not starve
    this deterministic, LLM-free path; ordering it first on its own small
    fixed share means an overrun degrades the (already-degrading) expensive
    path, never the cheap one.

    Carries its OWN runtime share (:func:`~athenaeum.config.resolve_corrections_runtime_share`,
    default 5%) derived from ``ctx.run_deadline`` exactly like
    :func:`librarian_entity_runtime_share` does for the entity phase, and is
    checked at BATCH boundaries only (never mid-batch,
    `athenaeum.corrections.run_correction_phase`'s ``deadline_check``).

    Makes ZERO LLM calls and consumes ZERO of ``ctx.usage.api_calls`` — the
    assertion below is not decorative: every write this phase performs
    (frontmatter merge, JSONL ledger append, `_pending_questions.md`
    escalation, git retirement) is mechanical. A future edit that
    accidentally threads a knob client (``ctx.classify_client`` / etc.) into
    this path would trip it immediately instead of silently eating into the
    entity phase's budget.
    """
    pending_path = ctx.wiki_root / "_pending_questions.md"
    max_escalations = resolve_corrections_max_escalations_per_run(ctx.config)
    if _path_exists(pending_path):
        # Issue athenaeum#1850: the parse now happens HERE, not inside
        # corrections.open_correction_ids — that function used to import
        # athenaeum.answers itself, but answers now imports corrections
        # (deferred, for the ratified-apply path), and the reverse edge
        # would reopen the {answers, corrections} cycle athenaeum#545/#640
        # dissolved. Deferred import, matching this module's existing
        # cross-SCC-module call convention.
        from athenaeum.answers import parse_pending_questions

        open_ids = open_correction_ids(parse_pending_questions(pending_path))
    else:
        open_ids = set()
    escalated_this_run: set[str] = set()
    # issue athenaeum#797 §10.2: flood-guard summary line -- named per (submitter,
    # field) so the operator has an actionable target when the cap trips.
    cap_hits: dict[tuple[str, str], int] = {}

    def _escalate_one(result: Any, outcome: Any) -> bool:
        # issue athenaeum#797 §7.2/§5.4: this callback also records
        # ``held-schema-proposal`` results (a schema-amendment proposal) on
        # `_pending_questions.md`, not just ``escalated`` conflicts -- both
        # are "the existing human-decision surface" the design doc names,
        # and share the same correction_id dedup + §10.2 rate cap below.
        if result.correction_id in open_ids:
            return True  # already open -- dedup (§8/§10.2), still "recorded"
        if len(escalated_this_run) >= max_escalations and max_escalations > 0:
            key = (outcome.submitter, str(result.field))
            cap_hits[key] = cap_hits.get(key, 0) + 1
            return False
        target_desc = (
            json.dumps(result.target, sort_keys=True) if result.target else "?"
        )
        is_schema_proposal = result.disposition == "held-schema-proposal"
        value_line = f"{result.value!r}"
        marker_id = result.correction_id
        # athenaeum#3180: a value the operator keeps in a vault is kept out of
        # this file. It goes on the target's vault record under a random
        # reference, BEFORE the block is written; the block carries the
        # reference, the entity uid in place of the target as submitted (which
        # may be an email handle) and the reference in place of the id computed
        # from the value. No vault rule: the block is exactly what it was.
        _pending_store = _knowledge_store(ctx)
        if result.entity_uid and result.field and result.op:
            try:
                vault_targets = pending_vault_targets(
                    _pending_store,
                    ctx.config,
                    result.entity_uid,
                    str(result.field),
                    _entity_page_type(result.entity_path),
                )
                if vault_targets is not None:
                    ref = find_open_pending_ref(
                        _pending_store,
                        ctx.config,
                        result.entity_uid,
                        field_name=str(result.field),
                        op=str(result.op),
                        value=result.value,
                        open_refs=open_ids,
                    )
                    if ref is not None:
                        return True  # already open under its reference (§8/§10.2)
                    ref = new_pending_ref()
                    store_pending_value(
                        _pending_store,
                        ctx.config,
                        result.entity_uid,
                        ref,
                        targets=vault_targets,
                        field_name=str(result.field),
                        op=str(result.op),
                        value=result.value,
                        source=result.source,
                        observed_at=result.observed_at,
                        schema_version=(getattr(outcome, "envelope", None) or {}).get(
                            "schema_version"
                        ),
                    )
                    value_line = f"vault:{ref}"
                    marker_id = ref
                    target_desc = json.dumps({"uid": result.entity_uid}, sort_keys=True)
            except (ValueError, OSError, StorageTargetError) as exc:
                log.warning(
                    "corrections: escalation for field=%s not recorded; its value has no "
                    "home to be kept in (%s)",
                    result.field,
                    type(exc).__name__,
                )
                return False
        stored_ref: tuple[str, tuple[str, ...]] | None = None
        if marker_id != result.correction_id:
            stored_ref = (marker_id, vault_targets or ())
        description_lines = [
            f"Target: {target_desc}",
            f"Field: {result.field}",
            f"Op: {result.op}",
            f"Value: {value_line}",
            f"Source: {result.source}",
            f"Reason: {result.reason}",
        ]
        if result.note:
            description_lines.append(f"Note: {result.note}")
        description_lines.append(render_correction_id_marker(marker_id))
        item = EscalationItem(
            raw_ref=f"{outcome.source}/{outcome.path.name}",
            entity_name=result.entity_name or "unknown",
            conflict_type=(
                "schema-amendment" if is_schema_proposal else "field-correction"
            ),
            description="\n".join(description_lines),
        )
        try:
            tier4_escalate(
                [item],
                pending_path,
                config=ctx.config,
                projects_root=ctx.projects_root,
                store=_knowledge_store(ctx),
            )
        except Exception:
            if stored_ref is not None:
                # The block was not written: take its value back off the record.
                try:
                    discard_pending_value(
                        _pending_store,
                        ctx.config,
                        result.entity_uid,
                        stored_ref[0],
                        targets=stored_ref[1],
                    )
                except Exception as exc:  # noqa: BLE001 — the original error is the one raised
                    log.warning(
                        "corrections: pending value not removed after a failed escalation (%s)",
                        type(exc).__name__,
                    )
            raise
        open_ids.add(marker_id)
        escalated_this_run.add(marker_id)
        return True

    from athenaeum.store_decisions import open_store_scope

    # The handoff, the parked-corrections update, the batch retirement, the exempt
    # manifest, the ledger appends and the escalation callback's writes are gated by the
    # open store (athenaeum#3862). Opened before the phase's runtime share starts, so
    # opening the store is not charged to it.
    with open_store_scope(ctx.knowledge_root, ctx.config):
        _corrections_share = resolve_corrections_runtime_share(ctx.config)
        corrections_deadline: float | None = None
        if (
            ctx.run_deadline is not None
            and _corrections_share > 0.0
            and ctx.max_runtime is not None
        ):
            corrections_deadline = time.monotonic() + _corrections_share * ctx.max_runtime
        corrections_deadline = _held_to_pre_entity(ctx, corrections_deadline)

        def _deadline_check() -> bool:
            return (
                corrections_deadline is not None
                and time.monotonic() >= corrections_deadline
            )

        _idx_wiki = _wiki_res(ctx)
        index = functools.partial(
            load_entity_index,
            _idx_wiki.store,
            reader=ctx.content_reader(),
            location=_idx_wiki.location,
        )
        _corrections_calls_before = ctx.usage.api_calls
        _corr_raw = _raw_res(ctx)
        _corr_wiki = _wiki_res(ctx)
        summary = run_correction_phase(
            raw_store=_corr_raw.store,
            raw_location=_corr_raw.location,
            raw_folder=_raw_folder(ctx),
            wiki_store=_corr_wiki.store,
            wiki_location=_corr_wiki.location,
            knowledge_store=_knowledge_store(ctx),
            index=index,
            config=ctx.config,
            escalate_one=_escalate_one,
            deadline_check=_deadline_check,
            dry_run=ctx.dry_run,
            cache_dir=_resolve_cache_dir(ctx.cache_dir),
        )
    assert ctx.usage.api_calls == _corrections_calls_before, (
        "field-correction phase must make zero LLM calls (issue athenaeum#797) — "
        f"api_calls moved from {_corrections_calls_before} to {ctx.usage.api_calls}"
    )
    ctx.corrections_summary = summary
    if cap_hits:
        (submitter, field_name), count = max(cap_hits.items(), key=lambda kv: kv[1])
        log.warning(
            "corrections: escalation rate cap (%d/run) hit — highest count "
            "submitter=%r field=%r (%d suppressed)",
            max_escalations,
            submitter,
            field_name,
            count,
        )
    if summary["batches_processed"] or summary["batches_carried_over"]:
        log.info(
            "corrections: %d batch(es) processed, %d carried over, " "dispositions=%s",
            summary["batches_processed"],
            summary["batches_carried_over"],
            summary["dispositions"],
        )
        _note_correction_backlog(ctx, summary)


def _note_correction_backlog(ctx: RunContext, summary: dict[str, Any]) -> None:
    """Record the correction backlog on the run summary, and warn when it keeps growing.

    Issue athenaeum#3995: a backlog that grew a little every night was silent. The
    counts go on a ``correction`` run-profile segment, which the durable
    run-summary ledger copies verbatim; the streak of runs whose carried-over count
    grew is read back from that ledger (before this run's record is appended), and
    a WARNING fires once it reaches
    :data:`~athenaeum.run_summary_log.CORRECTIONS_BACKLOG_GROWTH_THRESHOLD`.
    Observability only: nothing here changes what the phase did.
    """
    carried = int(summary.get("batches_carried_over") or 0)
    ctx.run_profile.append(
        (
            CORRECTIONS_PHASE,
            0.0,
            {
                "reason": "completed",
                CORRECTIONS_PROCESSED_FIELD: int(summary.get("batches_processed") or 0),
                CORRECTIONS_CARRIED_FIELD: carried,
            },
        )
    )
    streak = read_corrections_backlog_growth_streak(carried)
    if streak >= CORRECTIONS_BACKLOG_GROWTH_THRESHOLD:
        log.warning(
            "%s carried_over=%d consecutive_runs=%d (threshold %d) — the field-correction "
            "backlog grew on every one of those runs; raise "
            "librarian.corrections.runtime_share or run the librarian more often to drain it",
            CORRECTIONS_BACKLOG_ALERT_PREFIX,
            carried,
            streak,
            CORRECTIONS_BACKLOG_GROWTH_THRESHOLD,
        )


def _scan_store_id(ctx: RunContext) -> str:
    """A short, stable name for the store this run scans (its resolved root)."""
    return hashlib.sha256(str(_resolved(ctx.knowledge_root)).encode("utf-8")).hexdigest()[:12]


#: An unchanged store is still re-scanned once this many intervals have
#: passed, so no skip is ever indefinite (rulings that lapse with time, such as
#: a rejection cooldown, are not in any fingerprint).
SCAN_UNCHANGED_CEILING_INTERVALS = 7


def _wiki_inputs(ctx: RunContext) -> str:
    """A fingerprint of everything the maintenance scans read.

    Every file under the wiki, at any depth (pages, the queue files, the
    verdict and provenance ledgers, the proposal ledgers), by relative name,
    size and modification time, plus a digest of the run's configuration. A
    page written, added or removed changes it whether or not the change was
    committed, and so does a changed threshold or switch. Deliberately one
    superset for every scan: a scan re-run for a file it does not read costs a
    pass, and one skipped over a file it does read is a missed proposal.

    One directory walk and one stat per file; nothing is read. Taken once and
    kept until a phase that may write to the wiki has run.
    """
    if ctx._wiki_inputs is None:
        settings = json.dumps(ctx.config, sort_keys=True, default=str)
        digest = hashlib.sha256(settings.encode("utf-8"))
        digest.update(_storage_local.tree_stamp(ctx.wiki_root).encode("utf-8"))
        ctx._wiki_inputs = digest.hexdigest()[:16]
    return ctx._wiki_inputs


def _phase_inputs(ctx: RunContext, phase: str | None) -> str:
    """:func:`_wiki_inputs`, plus what *phase* alone reads outside the wiki.

    Tier-movement proposals read the push-metrics ledgers in the cache
    directory. They grow with every recall, so they are counted for that
    scan only: counted for all, no scan on a store in use would ever be
    found unchanged.
    """
    base = _wiki_inputs(ctx)
    if phase == "wiki-dedup":
        # athenaeum#4193: new screen rules reopen old rejects, so scan again.
        from athenaeum.reasoning_tiers import T1_SCREEN_VERSION

        return f"{base}-t1v{T1_SCREEN_VERSION}"
    if phase != "tier-movement-proposals":
        return base
    from athenaeum.push_metrics import PUSH_RECORDS_FILENAME, REFERENCE_RECORDS_FILENAME

    digest = hashlib.sha256(base.encode("utf-8"))
    for name in (PUSH_RECORDS_FILENAME, REFERENCE_RECORDS_FILENAME):
        try:
            found = _file_stamp(_resolve_cache_dir(ctx.cache_dir) / name)
            digest.update(f"{name}:{found.size}:{found.mtime_ns}".encode("utf-8"))
        except OSError:
            digest.update(f"{name}:absent".encode("utf-8"))
    return digest.hexdigest()[:16]


def _scan_inputs(
    ctx: RunContext, *, fingerprint: bool = True, phase: str | None = None
) -> dict[str, Any]:
    """What a maintenance scan's run-profile entry records about its pass.

    The store it ran over, so a later tick can tell this pass from one over
    another store that shares the cache directory, and the fingerprint of the
    wiki it read. A dry run records nothing: it wrote no proposal, so it is
    not a pass. Nor does a phase run outside an ordinary pipeline run
    (``merge_only`` / ``cluster_only``).

    Call it BEFORE the scan does its work: the fingerprint must be of what
    the scan read, not of what it then wrote. A phase skipped by interval
    only (page recompile) passes ``fingerprint=False`` and records the store
    alone.
    """
    if ctx.dry_run or not ctx.scans_after_compile:
        return {}
    fields = {SCAN_STORE_FIELD: _scan_store_id(ctx)}
    if not fingerprint:
        return fields
    try:
        fields[SCAN_INPUTS_FIELD] = _phase_inputs(ctx, phase)
    except Exception as exc:  # noqa: BLE001 — no fingerprint only means no unchanged-skip later
        log.debug("wiki fingerprint skipped: %s", exc)
    ctx._wiki_inputs = None
    return fields


def _scan_tick_skip(
    ctx: RunContext, phase: str, *, interval_only: bool = False
) -> dict[str, Any] | None:
    """The run-profile fields for skipping *phase* on this triggered tick, or ``None``.

    A scan that only writes proposals for the decision queue is skipped when it
    COMPLETED a pass over this store within
    ``librarian.maintenance_scan_interval_hours`` (``skipped-interval``), or,
    past that, when nothing it reads has changed since that pass
    (``skipped-unchanged``, by :func:`_wiki_inputs`). A pass that stopped
    early is not a completed pass. Never on the nightly ``run``, never on a
    dry run, and an interval of ``0`` turns both skips off. *interval_only*
    asks only the first question (the answer cannot change during the run).
    """
    if ctx.run_type != spend.RUN_TYPE_LIBRARIAN_TRIGGERED or ctx.dry_run:
        return None
    interval_hours = resolve_maintenance_scan_interval_hours(ctx.config)
    if interval_hours <= 0:
        return None
    if ctx._scan_history is None:
        ctx._scan_history = read_run_summary_history()
    last = last_phase_pass(ctx._scan_history, phase, store=_scan_store_id(ctx))
    if last is None:
        return None
    when, entry = last
    age_hours = 0.0
    if when is not None:
        now = ctx.now if ctx.now is not None else datetime.now(timezone.utc)
        age_hours = (now - when).total_seconds() / 3600.0
        if 0 <= age_hours < interval_hours:
            return {"reason": REASON_SKIPPED_INTERVAL, "last_ran_hours_ago": round(age_hours, 1)}
    if interval_only or not entry.get(SCAN_INPUTS_FIELD) or when is None:
        return None
    if age_hours >= SCAN_UNCHANGED_CEILING_INTERVALS * interval_hours or age_hours < 0:
        return None  # unchanged or not, it is time to look again
    try:
        unchanged = entry.get(SCAN_INPUTS_FIELD) == _phase_inputs(ctx, phase)
    except Exception as exc:  # noqa: BLE001 — cannot tell: run the scan
        log.debug("wiki fingerprint skipped: %s", exc)
        return None
    return {"reason": REASON_SKIPPED_UNCHANGED} if unchanged else None


def _skip_maintenance_scan(ctx: RunContext, phase: str, *, interval_only: bool = False) -> bool:
    """True (with a run-profile entry saying why) when *phase* must not run now.

    Either the run deadline has passed (no phase starts new work after it), or
    this is a triggered ``ingest`` tick with nothing new for the scan to do
    (:func:`_scan_tick_skip`). A tick fires every few minutes to compile a
    backlog; re-running every scan on every tick is what used to spend the tick.
    """
    if ctx.scans_after_compile and (ctx.deadline_tripped or ctx.deadline_exceeded()):
        ctx.note_deadline_stop(phase)
        ctx.run_profile.append((phase, 0.0, {"reason": REASON_SKIPPED_DEADLINE}))
        return True
    fields = _scan_tick_skip(ctx, phase, interval_only=interval_only)
    if fields is None:
        return False
    log.info("%s: not re-run on this triggered tick (%s)", phase, fields["reason"])
    ctx.run_profile.append((phase, 0.0, fields))
    return True


#: Run-profile names of the phases that follow the entity tier and are not
#: tick-skippable scans, for the entity tier's reserve.
_PHASES_AFTER_ENTITY = (
    "auto-memory",
    "retire",
    "reresolve",
    "audit-nightly-drain",
    "page-recompile",
)
#: The tick-skippable scans, with the share of ``max_runtime`` to reserve for
#: one that is due and has never been timed (or runs to a limit of its own).
_TICK_SCANS = (
    "name-collisions",
    "qualified-names",
    "wiki-dedup",
    "signal-mining",
    "tier-movement-proposals",
)


def _time_needed_after_entity(ctx: RunContext) -> float | None:
    """Seconds to keep back for what will really run after the entity tier.

    Finalize, the phases that always follow (as long as each took the last
    time it worked, with half again for safety), and each scan that is DUE on
    this tick: its last duration, or a tenth of the limit when it has never
    been timed. Wiki dedup is bounded by its own share and signal mining
    resumes, so neither is reserved more than that. ``None`` with no run
    history to go on: the entity tier then keeps its plain share.
    """
    if ctx._scan_history is None:
        ctx._scan_history = read_run_summary_history()
    history = ctx._scan_history
    if not history or not ctx.max_runtime:
        return None
    needed = max(60.0, 0.05 * ctx.max_runtime)
    for phase in _PHASES_AFTER_ENTITY:
        if (
            phase == "page-recompile"
            and _scan_tick_skip(ctx, phase, interval_only=True) is not None
        ):
            continue  # not due on this tick
        timed = last_phase_seconds(history, phase)
        # Never timed: keep a little back for it all the same.
        needed += 0.02 * ctx.max_runtime if timed is None else 1.5 * timed[0]
    mining_on = resolve_signal_mining_enabled(ctx.config)
    switched_off = {
        "signal-mining": not (mining_on and resolve_dimension_proposals_enabled(ctx.config)),
        "tier-movement-proposals": not mining_on,
    }
    for phase in _TICK_SCANS:
        if switched_off.get(phase) or _scan_tick_skip(ctx, phase, interval_only=True) is not None:
            continue
        limit = 0.1 * ctx.max_runtime
        if phase == "wiki-dedup":
            limit = (librarian_wiki_dedup_runtime_share(ctx.config) or 1.0) * ctx.max_runtime
        timed = last_phase_seconds(history, phase)
        if timed is None:
            seconds = limit
        else:
            # A pass that was cut short needs more than it was given.
            seconds = max(timed[0], limit) if timed[1] else timed[0]
        if phase in ("wiki-dedup", "signal-mining"):
            seconds = min(seconds, limit)  # bounded by its own share / resumable
        needed += seconds
    return needed


def _run_name_collision_phase(ctx: RunContext) -> None:
    """Issue athenaeum#1170 AC2: the nightly deterministic name-collision scan.

    Deliberately its OWN phase — modelled exactly on
    :func:`_run_wiki_dedup_phase` immediately below (same
    ``if ctx.wiki_root.is_dir()`` guard, same "log and swallow, never abort
    the run" posture, same finally-block profile append), but never folded
    into it, and called BEFORE it (see ``run()``): the wiki-dedup pass is
    expensive (vector/LLM-based) and, per its own module docstring, under
    repair, while this detector is deterministic, zero-cost (a glob + a
    dict grouping — no LLM, no vectors, no network), and independent by
    design — a wiki-dedup failure must never suppress this phase's metric,
    and this phase's own failure (swallowed below) must never suppress
    wiki-dedup's.

    Delegates entirely to :func:`athenaeum.name_collisions.resolve_name_collisions`,
    which always runs (athenaeum#2461 removed the scan's off switch — the
    scan itself is free, so there was no cost reason to keep one), gated
    only, for the auto-merge subset, by
    :func:`athenaeum.config.resolve_name_collision_automerge_enabled`
    (default OFF — see that resolver's docstring for why).

    ``ctx.dry_run`` is threaded straight through to
    :func:`~athenaeum.name_collisions.resolve_name_collisions`, which scans
    and reports accurate counts but writes nothing and merges nothing on
    that path — mirrors every other dry-run-aware phase in this module.

    Appends a ``"name-collisions"`` :attr:`RunContext.run_profile` entry
    carrying ``collisions``/``unambiguous``/``ambiguous``/``merged``/
    ``queued`` counts (or just ``reason`` when failed) — this flows
    automatically into both :func:`_render_run_summary` and
    :func:`athenaeum.run_summary_log.build_run_summary_ledger_record`
    (``record["phases"]["name-collisions"]``), same as every other phase's
    entry.
    """
    if not _path_is_dir(ctx.wiki_root):
        return
    # athenaeum#4190: not gated on changed pages; it waits on the model.
    _queue_uncompared_pages(ctx)
    if _skip_maintenance_scan(ctx, "name-collisions"):
        return
    _start = time.monotonic()
    _fields: dict[str, Any] = {"reason": "completed"}
    _stop = ctx.deadline_watch("name-collisions")
    _inputs = _scan_inputs(ctx)
    try:
        from athenaeum.config import resolve_name_collision_automerge_enabled
        from athenaeum.name_collisions import resolve_name_collisions

        auto_merge = resolve_name_collision_automerge_enabled(ctx.config)
        # Local capture (not `ctx.now` inline in the lambda below): mypy
        # cannot narrow a closed-over attribute access to non-Optional
        # even behind an `is not None` guard at the call site.
        _run_now = ctx.now
        _nc_wiki = _wiki_res(ctx)
        counts = resolve_name_collisions(
            _nc_wiki.store,
            location=_nc_wiki.location,
            auto_merge=auto_merge,
            dry_run=ctx.dry_run,
            # Issue athenaeum#2514 AC1: the scan needs the run's config to
            # resolve `librarian.rejected_merge_cooldown_days` — without it
            # this proposer would honour prior rulings on a DIFFERENT decay
            # schedule (the hard default) from the other two. Harmless for
            # the only other thing this parameter gates, the athenaeum#2364
            # content-comparator auto-apply: that path needs a comparator
            # verdict of `duplicate`, which Gate 2 can only reach with an
            # LLM client, and this call site passes none.
            config=ctx.config,
            # Issue athenaeum#1627: audit each page in a collision group
            # before its merge proposal is written. Dry-run never
            # reaches write_pending_merge (see resolve_name_collisions'
            # own docstring), so these are unused on that path.
            audit_client=ctx.resolve_audit_on_touch_client(),
            audit_model=ctx.audit_on_touch_model,
            audit_counters=ctx.audit_on_touch_counters,
            audit_freshness_hours=resolve_audit_on_touch_freshness_hours(ctx.config),
            audit_now=(lambda: _run_now) if _run_now is not None else None,
            should_stop=_stop,
        )
        _fields = {"reason": "deadline" if _stop.stopped else "completed", **counts}
        _fields.update(_inputs)
    except Exception:
        log.exception("name-collision scan failed; continuing run")
        # Issue athenaeum#1170 code review: a phase that crashed must not read
        # as "completed" in the run summary / durable ledger -- _fields was
        # still {"reason": "completed"} from initialization above, which
        # made a genuine failure indistinguishable from a clean run that
        # found zero collisions.
        _fields = {"reason": "failed"}
    finally:
        _stop.done()
        ctx.run_profile.append(("name-collisions", time.monotonic() - _start, _fields))


def _run_name_collision_automerge_phase(ctx: RunContext) -> None:
    """Fold exact and empty duplicate pages BEFORE the compile, when opted in.

    The name-collision scan proposes; with
    ``librarian.name_collision_automerge`` on it also enacts the folds it
    classifies ``unambiguous``. That part is not a proposal-only scan, and it
    must keep its place ahead of the entity tier: run after it, the compile
    can write new content into a duplicate first, which then no longer reads
    as an empty copy and is queued for a human instead of folded. So an
    opted-in run folds those duplicates here, inside the joint pre-entity
    limit, and leaves every ambiguous collision to the full scan that runs
    after the compile. Off (the default), this phase does nothing.
    """
    from athenaeum.config import resolve_name_collision_automerge_enabled

    if (
        ctx.dry_run
        or not _path_is_dir(ctx.wiki_root)
        or not resolve_name_collision_automerge_enabled(ctx.config)
    ):
        return
    _start = time.monotonic()
    _fields: dict[str, Any] = {"reason": "completed"}
    _stop = DeadlineWatch(
        "name-collision-automerge",
        _held_to_pre_entity(ctx, ctx.run_deadline),
        interval_s=resolve_heartbeat_interval(ctx.config),
    )
    try:
        from athenaeum.name_collisions import resolve_name_collisions

        _nc_wiki = _wiki_res(ctx)
        counts = resolve_name_collisions(
            _nc_wiki.store,
            location=_nc_wiki.location,
            auto_merge=True,
            dry_run=False,
            config=ctx.config,
            should_stop=_stop,
            only_unambiguous=True,
        )
        _fields = {
            "reason": "phase-limit" if _stop.stopped else "completed",
            "merged": counts.get("merged", 0),
            "unambiguous": counts.get("unambiguous", 0),
        }
    except Exception:
        log.exception("name-collision auto-merge failed; continuing run")
        _fields = {"reason": "failed"}
    finally:
        _stop.done()
        ctx.run_profile.append(
            ("name-collision-automerge", time.monotonic() - _start, _fields)
        )


def _run_qualified_name_phase(ctx: RunContext) -> None:
    """Issue athenaeum#1577: the ``name`` / ``name (qualifier)`` entity-split scan.

    Sibling of :func:`_run_name_collision_phase` above and modelled on it
    line for line — same ``wiki_root`` guard, same log-and-swallow posture,
    same finally-block profile append — for the same reason that phase is
    separate from :func:`_run_wiki_dedup_phase`: this detector is
    deterministic and free (a glob plus a regex), while wiki-dedup is
    expensive and under repair, and neither one's failure may suppress the
    other's metric.

    Held apart from the name-collision phase rather than folded into it
    because the two answer different questions and warrant different
    posture. An exact ``name:`` collision can be classified
    ``unambiguous`` and auto-folded under an operator flag; a parenthetical
    qualifier cannot be classified at all by string shape (see
    :mod:`athenaeum.name_structure`), so this phase only ever QUEUES.
    :func:`~athenaeum.name_structure.propose_qualified_name_merges` takes no
    ``auto_merge`` parameter — athenaeum#1577 AC2's invariant is enforced by
    the absence of the switch, not by its default.

    Appends a ``"qualified-names"`` :attr:`RunContext.run_profile` entry
    carrying ``splits``/``queued`` counts (or just ``reason`` when
    failed), which flows into the run summary and the durable
    ledger record like every other phase's entry.
    """
    if not _path_is_dir(ctx.wiki_root):
        return
    if _skip_maintenance_scan(ctx, "qualified-names"):
        return
    _start = time.monotonic()
    _fields: dict[str, Any] = {"reason": "completed"}
    _stop = ctx.deadline_watch("qualified-names")
    _inputs = _scan_inputs(ctx)
    try:
        from athenaeum.name_structure import propose_qualified_name_merges

        _qn_wiki = _wiki_res(ctx)
        counts = propose_qualified_name_merges(
            _qn_wiki.store,
            config=ctx.config,
            dry_run=ctx.dry_run,
            location=_qn_wiki.location,
            should_stop=_stop,
        )
        _fields = {"reason": "deadline" if _stop.stopped else "completed", **counts}
        _fields.update(_inputs)
    except Exception:
        log.exception("qualified-name scan failed; continuing run")
        _fields = {"reason": "failed"}
    finally:
        _stop.done()
        ctx.run_profile.append(("qualified-names", time.monotonic() - _start, _fields))


def librarian_wiki_dedup_runtime_share(config: dict[str, object] | None = None) -> float:
    """Resolve the wiki-dedup phase's share of ``max_runtime`` from env > config > default.

    Issue athenaeum#4135. Mirrors :func:`librarian_entity_runtime_share` exactly:
    only ``0 < share < 1`` sets a phase limit. A numeric value outside that
    range (``0``, ``1``, negative, above 1) returns ``0.0``, meaning the pass
    has no limit of its own and is bounded only by the run deadline. An
    unusable value (non-numeric string, a bool such as ``yes``, ``None``) is
    ignored and the next source applies, ending at the default.
    """

    def _coerce(value: object) -> float | None:
        # bool is an int subclass — reject it before the numeric check.
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else 0.0

    env = os.environ.get("ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict) and "wiki_dedup_runtime_share" in cfg:
            resolved = _coerce(cfg.get("wiki_dedup_runtime_share"))
            if resolved is not None:
                return resolved
    return DEFAULT_WIKI_DEDUP_RUNTIME_SHARE


def _run_wiki_dedup_phase(ctx: RunContext) -> int | None:
    """Issue athenaeum#290/athenaeum#715 wiki-page dedup pass, then the post-phase deadline check.

    Clusters compiled wiki/*.md concept/reference/principle pages against
    EACH OTHER (not against raw/auto-memory intake). Since issue athenaeum#715's
    cut-over, every candidate pair is decided and enacted by the five-verdict
    comparator subsystem — see :func:`athenaeum.wiki_dedupe.propose_wiki_page_merges`'s
    own docstring for exactly which modules that call reaches; this whole
    pass is always on (athenaeum#3367). This
    module itself only builds the LLM client and delegates everything else to
    ``athenaeum.wiki_dedupe`` — it does not import the comparator subsystem
    directly. Independent of the C1-C4 auto-memory
    pipeline, so it runs on every mode (full run, --cluster-only,
    --merge-only) whenever wiki/ exists — same cadence as the rest of the
    scheduled librarian pipeline. A failure here is logged and swallowed
    rather than aborting the run: this pass is diagnostic (it only writes
    human-reviewed evidence/queue items), not load-bearing for the rest of
    the pipeline.

    Issue athenaeum#4135: the pass has its own time limit,
    ``librarian_wiki_dedup_runtime_share`` of ``max_runtime`` counted from this
    phase's start, so a large pair backlog cannot spend the whole run deadline
    and starve the entity and auto-memory phases. The pass receives the
    earlier of that limit and the run deadline; when the phase limit is what
    stopped it, the run profile reports ``reason=phase-limit`` (and
    ``reason=deadline`` only when the run deadline did).

    Returns EXIT_GRACEFUL_PARTIAL (75, via ``ctx.stop_on_deadline``) to
    short-circuit ``run()`` when the deadline trips immediately after this
    phase, or ``None`` to continue.
    """
    if _path_is_dir(ctx.wiki_root) and not _skip_maintenance_scan(ctx, "wiki-dedup"):
        _wiki_dedup_start = time.monotonic()
        _dedup_inputs = _scan_inputs(ctx, phase="wiki-dedup")
        # Issue athenaeum#2132 (AC2): declared OUTSIDE the ``try`` so the
        # ``finally`` below can read whatever the pass published even when it
        # raised. Left EMPTY by a pass that never entered its pair loop
        # (no candidate pairs), which is what keeps an
        # ordinary run's rendered summary segment byte-unchanged.
        _wiki_dedup_stop: dict[str, Any] = {}
        # Issue athenaeum#4135: the phase's own limit, below the run deadline.
        _dedup_deadline = ctx.run_deadline
        _phase_limit_binds = False
        _dedup_share = librarian_wiki_dedup_runtime_share(ctx.config)
        if ctx.max_runtime is not None and ctx.max_runtime > 0 and _dedup_share > 0:
            _phase_limit = _wiki_dedup_start + _dedup_share * ctx.max_runtime
            if _dedup_deadline is None or _phase_limit < _dedup_deadline:
                _dedup_deadline = _phase_limit
                _phase_limit_binds = True
        try:
            from athenaeum.wiki_dedupe import propose_wiki_page_merges

            # With the provider misconfigured, `build_llm_client`
            # (via `resolve_provider`) raises `ProviderConfigError`. Catch it,
            # leave the client None, and let the pass run in Gate-1-only
            # degraded mode rather than aborting the WHOLE phase, including
            # the deterministic Gate 1 work that needs no LLM at all (the
            # CLI sibling `_cmd_curate._cmd_dedupe_wiki_pages` takes the same
            # posture).
            # `client=None` is a first-class degraded mode, not a no-op:
            # `comparator.compare_pages` runs `gate1_separator_relations`
            # first and returns DISTINCT on a disjoint dimension without ever
            # touching the client; only a pair Gate 1 cannot settle reaches
            # Gate 2, where `content_relation` returns UNAVAILABLE and the
            # pair reports no verdict rather than a fabricated one.
            _client = None
            _provider = None
            try:
                _provider = resolve_provider(
                    ctx.config, knob="classify", default=ctx.provider
                )
                ctx.knob_providers["classify"] = _provider
                _client = build_llm_client(
                    ctx.config,
                    aspect="compile",
                    knob="classify",
                    api_key=ctx.api_key,
                    max_retries=3,
                    allowed_providers=ctx.allowed_providers,
                )
            except ProviderConfigError as exc:
                log.warning(
                    "wiki-page dedup: LLM provider misconfigured (%s); "
                    "comparator Gate 2 unavailable — continuing in "
                    "Gate-1-only degraded mode",
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 - mirrors the CLI offline degrade
                log.warning(
                    "wiki-page dedup: no LLM client (%s); comparator "
                    "Gate 2 unavailable — continuing in Gate-1-only "
                    "degraded mode",
                    exc,
                )
            # Issue athenaeum#1679 (§3.10): snapshot ctx.usage.api_calls
            # before the call and diff after -- this phase is the only
            # thing touching the shared run-level TokenUsage between the two
            # reads, so the delta is exactly this pass's comparator Gate 2
            # LLM-call count. The returned list is one dict per DECIDED
            # pair (`pair`/`verdict`/`action`/`sources` -- see
            # `propose_wiki_page_merges`'s docstring); `action == "queued"`
            # is the comparator's own escalation write
            # (`verdict_effects._queue_contradiction`), the direct analog of
            # merge.py's `escalations_written`.
            _gate2_calls_before = ctx.usage.api_calls
            # Issue athenaeum#2132 (AC1): both run-level caps are passed IN so
            # the pair loop itself is bounded by them. The deadline check
            # below this phase stays exactly where it was — it is still what
            # stops the RUN — but it is no longer the only thing standing
            # between a large dedup backlog and the whole night's budget.
            # The verdict-effect and tier-log writes are gated by the open store
            # (athenaeum#3857); scoped, so the run's own git commits stay gated as before.
            from athenaeum.store_decisions import open_store_scope

            with open_store_scope(ctx.knowledge_root, ctx.config):
                _decided_pairs = propose_wiki_page_merges(
                    _knowledge_store(ctx),
                    config=ctx.config,
                    dry_run=ctx.dry_run,
                    client=_client,
                    usage=ctx.usage,
                    lock=ctx.lock,
                    max_api_calls=ctx.max_api_calls,
                    deadline=_dedup_deadline,
                    out_stop=_wiki_dedup_stop,
                    cache_dir=_resolve_cache_dir(ctx.cache_dir),
                    provider=_provider,
                )
            ctx.wiki_dedup_comparator_summary = {
                "gate2_calls": ctx.usage.api_calls - _gate2_calls_before,
                "escalations": sum(
                    1 for _row in _decided_pairs if _row.get("action") == "queued"
                ),
            }
        except Exception:
            log.exception("wiki-page dedup pass failed; continuing run")
            # A pass that raised did not complete: recorded as failed, with no
            # store or fingerprint, so no later tick takes it for a pass.
            _wiki_dedup_stop = {"reason": "failed"}
        finally:
            # Issue athenaeum#464: recorded even on the swallowed-exception path so the
            # summary still reflects the wall-clock this phase actually spent.
            # Issue athenaeum#1102 (AC1) said this phase had no yield/budget
            # concept of its own, so its reason-for-exit was always
            # "completed". Issue athenaeum#2132 gave it one: the pair loop is
            # now bounded by the run's own ``max_api_calls`` and
            # ``max_runtime``, and reports ``reason=budget`` /
            # ``reason=deadline`` plus ``pairs_examined`` /
            # ``pairs_remaining`` when either stopped it early. A pass that
            # never entered the loop publishes nothing and still renders the
            # bare ``reason=completed`` this phase has always rendered.
            # Issue athenaeum#4135: a ``deadline`` stop caused by the phase's
            # own limit (not the run deadline) renders as ``phase-limit``.
            _dedup_reason = _wiki_dedup_stop.get("reason", "completed")
            if _dedup_reason == "deadline" and _phase_limit_binds:
                _dedup_reason = "phase-limit"
            _fields: dict[str, Any] = {"reason": _dedup_reason}
            for _key in (
                "pairs_examined",
                "pairs_remaining",
                "conflicts_dropped",
                "pairs_waiting",
                "pairs_set_aside",
                "pairs_given_up",
            ):
                if _key in _wiki_dedup_stop:
                    _fields[_key] = _wiki_dedup_stop[_key]
            if _dedup_reason == "spend-ceiling":
                # athenaeum#4228: the marker other spend-ceiling refusals log.
                log.error("librarian-run-degraded reason=spend-ceiling phase=wiki-dedup")
            if _dedup_reason == "completed":
                # athenaeum#4193: with a screen still owed, leave out the
                # fingerprint, so the pass runs again after its interval.
                _fields.update(
                    _scan_inputs(ctx, fingerprint=False)
                    if _wiki_dedup_stop.get("t1_rescreen_pending")
                    else _dedup_inputs
                )
                if _fields.get("pairs_waiting"):
                    # athenaeum#4226: pairs still waiting, so an unchanged wiki
                    # must not skip the next pass.
                    _fields.pop(SCAN_INPUTS_FIELD, None)
            ctx.run_profile.append(
                (
                    "wiki-dedup",
                    time.monotonic() - _wiki_dedup_start,
                    _fields,
                )
            )

    # Issue athenaeum#396: deadline boundary check after the athenaeum#290 wiki-dedup pass. That
    # pass swallows its own exceptions (diagnostic, non-load-bearing), so a
    # deadline raised inside it would be lost — the between-phase check here is
    # how the deadline "covers" wiki-dedup: if it ran long, the run stops now
    # rather than starting the (heavier) merge + entity phases past the cap.
    ctx.tick_heartbeat()  # issue athenaeum#526: progress past the athenaeum#290 wiki-dedup phase
    if ctx.deadline_exceeded():
        if ctx.scans_after_compile:
            # The scan ran after the compile phases: finalize must still
            # run (spend ledger, deferred manifest, terminal commit), and it
            # exits 75 because the deadline is recorded here.
            ctx.note_deadline_stop("wiki-dedup")
            return None
        return ctx.stop_on_deadline("post-compile (after athenaeum#290 wiki-dedup)")
    return None


def _auto_memory_reason(merge_stats: dict) -> str:
    """The auto-memory (C1-C3) phase's ``reason`` classification (issue
    athenaeum#1177, AC3), mirroring ``_entity_exit_reason``'s "must not read as
    completed when everything failed" fix for this phase's own run-profile
    entry.

    Issue athenaeum#1256: this used to distinguish ``"completed"`` from
    ``"all-calls-failed"``/``"no-client-configured"`` by reading the C4
    contradiction-detector's ``haiku_calls``/``resolve_calls``/
    ``haiku_calls_succeeded``/``resolve_calls_succeeded``/
    ``llm_client_configured`` keys out of ``merge_stats`` — C4 is retired and
    :func:`athenaeum.merge.merge_clusters_to_wiki` no longer writes any of
    those keys, so that classification is unreachable and has been removed.
    The comparator lane (``_comparator_dual_source``) has no attempt/success
    counters of its own to classify against, so this phase is always a
    genuine completion once it returns. ``merge_stats`` is kept as a
    parameter (unused) so call sites need no change and a future phase-level
    failure signal has somewhere to plug back in.
    """
    del merge_stats  # issue athenaeum#1256: no longer classifies on anything
    return "completed"


def _comparator_dual_source(ctx: RunContext, key: str) -> int:
    """Issue athenaeum#1679 (§3.10): the comparator-domain contribution to the
    dual-sourced ``detector_haiku``/``escalations`` run-summary counters
    below -- ``0`` when ``_run_wiki_dedup_phase`` hasn't run or exited early
    (``wiki_dedup_comparator_summary`` still ``None``) or when the
    comparator subsystem is disabled (the default), matching that field's
    own "``None`` until that phase runs" contract.
    """
    return (ctx.wiki_dedup_comparator_summary or {}).get(key, 0)


def _run_merge_only_phase(ctx: RunContext) -> int:
    """The ``merge_only`` early-return path: C3 merge from a prior C2 cluster
    JSONL, retire, reresolve, push, and summary emit. Issue athenaeum#461 seam.

    Only called when ``ctx.merge_only`` is True; always returns (this phase
    IS the merge-only run and always ends the run with an int exit code).
    """
    # Resolved to concrete values by ``_resolve_run_config`` before any phase
    # runs (athenaeum#546: narrows the ``... | None`` fields — never fires for a valid
    # run).
    assert ctx.max_api_calls is not None
    assert ctx.push_after_run is not None
    from athenaeum.store_decisions import open_store_scope

    _merge_only_stats: dict = {}
    _merge_only_start = time.monotonic()
    try:
        # Issue athenaeum#1256: C4 is retired, so the C3 merge pass takes no
        # per-knob client, token-usage accumulator or API-call budget — it
        # makes no LLM call. The ``classify``/``resolve``/T1/T2 knobs on
        # ``ctx`` are still routed to the phases that do.
        # The merged pages are gated by the open store (athenaeum#3861); a dry run
        # writes nothing, so it opens nothing.
        with (
            contextlib.nullcontext()
            if ctx.dry_run
            else open_store_scope(ctx.knowledge_root, ctx.config)
        ):
            ctx.merged_entries = merge_clusters_to_wiki(
                _knowledge_store(ctx),
                config=ctx.config,
                dry_run=ctx.dry_run,
                deadline=ctx.run_deadline,  # issue athenaeum#396
                out_stats=_merge_only_stats,  # issue athenaeum#464
                projects_root=ctx.projects_root,  # issue athenaeum#1452
            )
    except RunDeadlineExceeded as exc:
        return ctx.stop_on_deadline(exc.phase)
    # Issue athenaeum#1102 (AC1): a ``RunDeadlineExceeded`` above returns before
    # this append is ever reached, so reaching here always means the phase
    # ran to completion OR every attempted call failed -- see athenaeum#1177's
    # ``_auto_memory_reason`` just below (issue athenaeum#1256: now always
    # "completed" — see that function's own docstring for why).
    ctx.run_profile.append(
        (
            "auto-memory",
            time.monotonic() - _merge_only_start,
            {
                # Issue athenaeum#1679 (§3.10): dual-sourced with the
                # comparator-domain wiki-dedup counts -- see
                # _comparator_dual_source's docstring.
                "detector_haiku": _comparator_dual_source(ctx, "gate2_calls"),
                # Issue athenaeum#1256: the C4 resolver/similarity-sweep sources
                # were retired and no comparator analog exists (see the
                # "No 'resolver_opus' analog" comment on
                # ``wiki_dedup_comparator_summary`` above) -- keep the key for
                # run-summary format stability, emit a literal 0.
                "resolver_opus": 0,
                "sweep_pairs": 0,
                "clusters_merged": _merge_only_stats.get("entries_merged", 0),
                **_erasure_refused_field(_merge_only_stats),
                "escalations": _comparator_dual_source(ctx, "escalations"),
                "reason": _auto_memory_reason(_merge_only_stats),
            },
        )
    )
    # Issue athenaeum#261 (slice B of athenaeum#259): move-then-retire. Non-contradictory
    # raw is moved into its wiki entry (origin-traced footnote) and git
    # rm'd; contradictory raw is held in the queue. No-op without .git.
    # Skipped entirely when retire is disabled (athenaeum#259 opt-out).
    if ctx.retire:
        _retire_start = time.monotonic()
        _retire_report = _run_retire(
            ctx.merged_entries,
            _knowledge_store(ctx),
            config=ctx.config,
            dry_run=ctx.dry_run,
            projects_root=ctx.projects_root,
            live_session_guard=ctx.live_session_guard,
        )
        if _retire_report is not None and not ctx.dry_run:
            ctx.auto_memory_drained_count += len(_retire_report.moved)
        # Issue athenaeum#682: surface MEMORY.md pointer pruning in the run-summary.
        # Issue athenaeum#1728: also surface how many holds were live-session-guard
        # holds specifically, distinct from the undifferentiated ``held`` count.
        ctx.run_profile.append(
            (
                "retire",
                time.monotonic() - _retire_start,
                {
                    "index_pruned": (
                        len(_retire_report.index_pruned) if _retire_report is not None else 0
                    ),
                    "held_live_session": (
                        len(_retire_report.held_live_session) if _retire_report is not None else 0
                    ),
                    "reason": "completed",  # issue athenaeum#1102 AC1
                },
            )
        )
    # Issue athenaeum#188: self-heal proposal-less open questions (a prior
    # budget-exhausted / offline run leaves raw blocks; re-resolve them
    # now that this run has budget). No-op on dry-run / offline.
    if not ctx.dry_run:
        _reresolve_start = time.monotonic()
        _reresolve_calls_before = ctx.usage.api_calls
        _run_reresolve_pass(
            _knowledge_store(ctx),
            config=ctx.config,
            client=ctx.resolve_client,
            usage=ctx.usage,
        )
        ctx.run_profile.append(
            (
                "reresolve",
                time.monotonic() - _reresolve_start,
                {
                    "calls": ctx.usage.api_calls - _reresolve_calls_before,
                    "reason": "completed",  # issue athenaeum#1102 AC1
                },
            )
        )
        # A merge-only run is a clean run from the manifest's
        # perspective: clear a stale deferred-work manifest left by a
        # prior budget-tripped run (v0.7.3 release-gate review).
        _w, _l = _wiki_res(ctx)
        _clear_stale_deferred_manifest(_w, location=_l, raw_folder=_raw_folder(ctx))
        _sweep_pending_batch_leases()
    _maybe_push_after_run(
        _knowledge_store(ctx),
        config=ctx.config,
        push_after_run=ctx.push_after_run,
        dry_run=ctx.dry_run,
        head_at_start=ctx.head_at_start,
        surface_sync=ctx.surface_sync,
    )
    ctx.emit_run_summary()
    return 0


def _prioritize_caller_scoped_raw(
    raw_files: list[RawFile], changed: set[Path] | None, *, targeted: bool = False
) -> tuple[list[RawFile], int]:
    """Move the caller's own new files to the front of *raw_files* (athenaeum#900).

    A SessionEnd compile is meant to be scoped to what that session just wrote,
    but the entity phase discovers the WHOLE raw tree and then truncates to
    ``max_files`` — so a session's own writes joined the back of a backlog that
    routinely exceeds the window and could wait days to compile.

    This is a STABLE PARTITION, not a sort: the caller's files keep their
    discovery order among themselves, and so does the backlog behind them. That
    leaves the backlog's own ordering (and its fair-share question) exactly as
    it was — athenaeum#900 scopes that to a separate slice — while guaranteeing
    the caller's files fall inside the window rather than beyond it.

    Returns ``(ordered_files, n_caller_scoped)``. ``None``/empty *changed*
    returns the input list unchanged with a count of 0, so the nightly run
    (which passes no caller scope) behaves exactly as before.

    Issue athenaeum#3223: with ``targeted=True`` this is a FILTER, not a
    partition -- every file the caller did not name is dropped, and an empty
    *changed* names nothing, so nothing is kept.
    """
    if not changed and not targeted:
        return raw_files, 0
    resolved: set[Path] = set()
    for p in changed or ():
        try:
            resolved.add(_resolved(p))
        except OSError:  # pragma: no cover - defensive (unresolvable path)
            continue

    def _is_callers(raw: RawFile) -> bool:
        try:
            return _resolved(raw.path) in resolved
        except OSError:  # pragma: no cover - defensive
            return raw.path in resolved

    callers = [r for r in raw_files if _is_callers(r)]
    if targeted:
        return callers, len(callers)
    if not callers:
        return raw_files, 0
    backlog = [r for r in raw_files if not _is_callers(r)]
    return callers + backlog, len(callers)


def _raw_target_ref(
    store: _storage.StorageFacade,
    path: Path,
    *,
    location: str | None = None,
) -> str:
    """The display ref for a named raw path: POSIX, relative to *raw_root* (athenaeum#3223).

    *store* at *location* names the raw directory; a directory the store refuses gives
    the bare path, as any other failure here does.
    """
    try:
        raw_root = _root_arg(store, "raw_root", location=location)
        return _resolved(path).relative_to(_resolved(raw_root)).as_posix()
    except (ValueError, OSError, TypeError):
        return str(path)


def _raw_target_ref_in(ctx: Any, path: Path) -> str:
    """:func:`_raw_target_ref` against the run's raw directory (athenaeum#3919).

    A raw directory that names no usable store gives the bare path, as the ref's own
    failures do.
    """
    try:
        raw = _raw_res(ctx)
    except (AttributeError, TypeError, ValueError):
        return str(path)
    return _raw_target_ref(raw.store, path, location=raw.location)


def _report_held_targeted(ctx: RunContext, named: list[RawFile]) -> None:
    """Report each named raw the lease / hold-out passes dropped as ``held`` (athenaeum#3223).

    ``_hold_out_unworkable_raw`` (stuck, backoff, never-ingest) and
    ``_apply_pending_batch_leases`` drop files from ``ctx.raw_files`` before the
    window fills. A targeted run names its files, so each one dropped here is
    reported with the reason instead of vanishing.
    """
    kept = {r.ref for r in ctx.raw_files}
    stuck = {str(row.get("ref")) for row in ctx.stuck_files}
    backoff = set(ctx.backoff_skipped_files)
    never_ingest = {str(row.get("ref")) for row in ctx.never_ingest_held_out_files}
    for raw in named:
        if raw.ref in kept:
            continue
        if raw.ref in stuck:
            reason = "stuck"
        elif raw.ref in backoff:
            reason = "backoff"
        elif raw.ref in never_ingest:
            reason = "never-ingest"
        else:
            reason = "batch-lease"
        ctx.note_outcome(raw, "held", reason)


def _note_processed_outcome(ctx: RunContext, raw: RawFile, result: Any) -> None:
    """Record the fate of one named raw ``process_one`` returned normally for (athenaeum#3223).

    Mirrors the entity loop's own decision (unlink, or keep on ``retain_raw``)
    without changing it. In a dry run nothing is consumed: a file that produced
    no Tier 0/1 result would go on to Tier 2/3, which ``process_one`` skips in a
    dry run, so it reports ``would-reach-tier2-3``.
    """
    created = [str(getattr(e, "filename", e)) for e in getattr(result, "created", [])]
    updated = [str(u) for u in getattr(result, "updated", [])]
    skipped = list(getattr(result, "skipped", []))
    # Order matters (Seer review on PR athenaeum#3311): a file a Tier 0/1 path
    # already decided -- retained, created, updated, or handled with no page
    # change -- reports that decision in a dry run too. Only a file none of
    # those paths claimed is one that would go on to Tier 2/3.
    if getattr(result, "retain_raw", False):
        reason = (
            "never-ingest"
            if getattr(result, "retain_raw_by_design", False)
            else "structured-upsert-refused"
        )
        ctx.note_outcome(raw, "retained", f"{reason}: {skipped[-1]}" if skipped else reason)
    elif created:
        ctx.note_outcome(raw, "created", ", ".join(created))
    elif updated:
        ctx.note_outcome(raw, "updated", ", ".join(updated))
    elif getattr(result, "handled_no_op", False):
        ctx.note_outcome(raw, "consumed", "handled with no page change")
    elif ctx.dry_run:
        ctx.note_outcome(raw, "would-reach-tier2-3", "dry run stops before Tier 2/3")
    else:
        ctx.note_outcome(raw, "dropped", skipped[-1] if skipped else None)


def _resolve_schema_lists(
    store: _storage.StorageFacade,
    reader: ContentReader,
    *,
    location: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """The corpus's ``(types, tags, access)`` vocabularies, with fallbacks.

    Extracted (issue athenaeum#1145) so the pending-batch collect phase and the
    entity phase's claim path resolve them from ONE place — a collect applies
    tier-2 classifications and must validate them against exactly the same
    vocabularies the submitting run used.
    """
    wiki_root = _root_arg(store, "wiki_root", location=location)
    schema_path = wiki_root / "_schema"
    valid_types = load_schema_list(reader, schema_path, "types.md") or sorted(KNOWN_TYPES)
    valid_tags = load_schema_list(reader, schema_path, "tags.md") or FALLBACK_TAGS
    valid_access = load_schema_list(reader, schema_path, "access-levels.md") or FALLBACK_ACCESS
    return valid_types, valid_tags, valid_access


def _reconcile_batch_spend(ctx: "RunContext") -> None:
    """Finish spend records an interrupted batch run left (athenaeum#4188).

    Before the run's first ceiling check, whether or not this run batches.
    """
    if ctx.dry_run:
        return
    from athenaeum.batch import orphaned_refs, reconcile_batch_spend

    try:
        reconcile_batch_spend(_wiki_res(ctx).store, config=ctx.config)
        ctx.orphaned_refs = orphaned_refs(_wiki_res(ctx).store)
    except Exception:  # bookkeeping must never stop a run
        log.exception("could not reconcile the batch spend records")


def _batch_excluded_indexes(ctx: "RunContext") -> Any:
    """The run's one ``athenaeum.batch.ExcludedIndexCache`` (athenaeum#4191)."""
    if ctx.batch_excluded_indexes is None:
        from athenaeum.batch import ExcludedIndexCache

        ctx.batch_excluded_indexes = ExcludedIndexCache()
    return ctx.batch_excluded_indexes


def _in_flight_handles(ctx: "RunContext") -> dict[str, object]:
    """The run-summary fields for batches this run could not finish."""
    fields: dict[str, object] = {}
    # athenaeum#4188: files of a batch whose handle could not be restored.
    if ctx.orphaned_refs:
        fields["orphan_held"] = len(ctx.orphaned_refs)
    if ctx.request_error_waiting:
        fields["request_error_waiting"] = len(ctx.request_error_waiting)
    ledger_wiki = _wiki_res_or_none(ctx)
    if ledger_wiki is not None:
        stalled = stuck_ledger_mod.request_errors_needing_a_person(
            _load_stuck_ledger(*ledger_wiki),
            resolve_batch_failure_report_after(ctx.config),
        )
        if stalled:
            fields["request_error_needs_person"] = len(stalled)
    handles = batch_state.load(batch_state.resolve_cache_dir()).values()
    held = ",".join(
        f"{h.batch_id}:{h.runs_in_flight}@{h.submitted_at}"
        for h in handles
        if h.runs_in_flight
    )
    if held and ctx.in_flight_refs:
        fields["in_flight_batches"] = held
    # athenaeum#4189: ``id:attempts:reason`` for each batch that keeps failing.
    after = resolve_batch_failure_report_after(ctx.config)
    failing = ",".join(
        f"{h.batch_id}:{h.failed_attempts}:{h.last_failure}"
        for h in handles
        if h.failed_attempts >= after
    )
    if failing:
        fields["failing_batches"] = failing
    if ctx.retired_batches:
        fields["retired_batches"] = ",".join(ctx.retired_batches)
    return fields


def _name_cache_fields(ctx: "RunContext") -> dict[str, str]:
    """The run-summary fields for a cut create-name check and an unusable cache."""
    fields: dict[str, str] = {}
    if ctx.name_fill_progress is not None:
        stored, total = ctx.name_fill_progress
        fields["names_stored"] = f"{stored}/{total}"
    if ctx.name_model_refs:
        fields["name_model_down"] = str(len(ctx.name_model_refs))
    if ctx.names_not_compared:
        fields["names_not_compared"] = str(ctx.names_not_compared)
    if blank_identity_pages():
        fields["pages_with_unusable_identity"] = str(blank_identity_pages())
    if ctx.name_cache_unavailable:
        fields["name_cache"] = f"unavailable:{ctx.name_cache_unavailable.split(':')[0]}"
    return fields


def _stopped_on_a_failed_poll(ctx: "RunContext") -> bool:
    """Nothing compiled, and a batch is still out after a failed or timed-out poll."""
    return (
        not ctx.dry_run
        and bool(ctx.in_flight_refs)
        and ctx.files_processed_count == 0
        and any(
            handle.poll_failed
            for handle in batch_state.load(batch_state.resolve_cache_dir()).values()
            # athenaeum#4192: a poll not made this run did not fail this run.
            if handle.batch_id not in ctx.backed_off_batches
        )
    )


def _run_pending_batch_collect_phase(ctx: "RunContext") -> None:
    """Collect prior runs' outstanding batches, BEFORE this run claims anything.

    Issue athenaeum#1145. Ordering is load-bearing, for three independent reasons
    (any one of which alone forces it) — see
    :func:`athenaeum.batch.collect_pending_batches`'s module comment: ceiling
    correctness, index freshness, and lease release. Running here, ahead of
    ``discover_raw_files`` / :func:`_apply_pending_batch_leases`, satisfies all
    three: a retired handle's refs are claimable on THIS pass, and a collected
    tier-3 create is on disk before the fresh ``EntityIndex`` below reads the
    wiki for the new cohort's ``tier1_programmatic_match``.

    A run whose ONLY work is this is a valid, successful run — its collected
    creations count toward ``files_processed_count``, so it neither looks idle
    nor trips the athenaeum#899 zero-yield alarm.

    Skipped entirely on ``--dry-run`` (AC8: a dry run collects nothing and
    retires nothing), when batch mode is off, and when there is no batch
    client to talk to.
    """
    if ctx.dry_run or not ctx.batch_mode or ctx.classify_client is None:
        return
    cache_dir = batch_state.resolve_cache_dir()
    if not batch_state.load(cache_dir):
        return

    from athenaeum.batch import collect_pending_batches
    from athenaeum.store_decisions import open_store_scope

    _wres = _wiki_res(ctx)
    valid_types, valid_tags, valid_access = _resolve_schema_lists(
        _wres.store, ctx.content_reader(), location=_wres.location
    )
    index = load_entity_index(
        _wres.store,
        resolve_locator_surfaces(ctx.knowledge_root, ctx.config),
        reader=ctx.content_reader(),
        location=_wres.location,
    )
    assert ctx.max_api_calls is not None
    # The collected batches' page writes and raw moves are gated by the open store
    # (athenaeum#3860).
    _collect_wiki = _wiki_res(ctx)
    _base = (ctx.total_created, ctx.total_updated, ctx.total_escalated)
    with (
        open_store_scope(ctx.knowledge_root, ctx.config) as _scope,
        _batch_knowledge_scope(ctx, _scope, _collect_wiki) as _collect_knowledge,
    ):
        outcome = collect_pending_batches(
            index,
            _collect_wiki.store,
            ctx.classify_client,
            valid_types,
            valid_tags,
            valid_access,
            usage=ctx.usage,
            config=ctx.config,
            max_api_calls=ctx.max_api_calls,
            provider=ctx.provider,
            write_client=ctx.write_client,
            batch_classify=ctx.batch_classify,
            batch_write=ctx.batch_write,
            # Issue athenaeum#2653: literal person-hint candidates need the registry
            # on the collect path too, or a resumed batch drops valid hint claims.
            person_registry=PersonRegistry(
                resolve_person_registry_root(ctx.knowledge_root, ctx.config)
            ),
            # Issue athenaeum#1144: a collect that pipelines into a new tier-3 batch
            # is bounded by the same wall-clock budget the submit path is.
            deadline=(
                ctx.entity_deadline if ctx.entity_deadline is not None else ctx.run_deadline
            ),
            cache_dir=cache_dir,
            location=_collect_wiki.location,
            knowledge_store=_collect_knowledge,
            excluded_indexes=_batch_excluded_indexes(ctx),
            on_file_done=ctx.batch_file_counter(),
        )

    ctx.total_created = _base[0] + outcome.created
    ctx.total_updated = _base[1] + outcome.updated
    ctx.total_escalated = _base[2] + outcome.escalated
    # The last file may finish past the deadline with no check left to flag it.
    if outcome.deadline_tripped or (
        outcome.collected_refs
        and (ctx.deadline_exceeded() or ctx.entity_budget_exceeded())
    ):
        ctx.note_batch_deadline_trip()
    ctx.total_skipped += outcome.skipped
    ctx.total_degraded += outcome.degraded
    ctx.total_truncated += outcome.truncated
    ctx.total_oversize_log_demoted += (
        outcome.oversize_log_demoted
    )  # issue athenaeum#1248
    ctx.total_type_rejected += outcome.type_rejected  # issue athenaeum#1196
    ctx.collected_refs = list(outcome.collected_refs)
    ctx.batch_reconciliation = dict(outcome.reconciliation)
    ctx.retired_batches = list(outcome.retired_failing)
    ctx.backed_off_batches = set(outcome.backed_off)
    _record_request_errors(ctx, outcome.request_errors, outcome.collected_refs)
    ctx.failed_files.extend(outcome.failed_refs)
    ctx.in_flight_refs.extend(outcome.in_flight_refs)
    ctx.collect_failed = len(outcome.failed_refs)
    ctx.collect_in_flight = len(outcome.in_flight_refs)
    if outcome.collected_refs or outcome.in_flight_refs or outcome.failed_refs:
        log.info(
            "Collected %d pending batch handle(s): %d file(s) applied, %d still "
            "in flight, %d failed; reconciliation %s (issues athenaeum#1145 / "
            "athenaeum#1146)",
            len(outcome.retired_handles),
            len(outcome.collected_refs),
            len(outcome.in_flight_refs),
            len(outcome.failed_refs),
            dict(sorted(outcome.reconciliation.items())) or "{}",
        )


def _run_entity_tier_phase(ctx: RunContext) -> None:
    """The ENTITY phase (C1 raw discovery, tier1-4 routing, INCLUDING the
    Batch API fan-out branch) — issue athenaeum#461/#337/#396/#378/#236 seam.

    Issue athenaeum#461: this phase runs AHEAD of the auto-memory block (C2 cluster /
    C3 merge / C4 detect) so it gets first claim on the shared
    ``max_runtime`` deadline and ``max_api_calls`` budget. Skipped entirely
    for ``cluster_only`` (``merge_only`` already returned before this phase
    is ever reached).

    Sets ``ctx.interrupt_commit`` so a signal arriving in this phase commits
    partial progress (see :func:`_install_interrupt_guard`). Mutates ``ctx`` accumulators
    (``total_created``/... /``processed_count``/``deadline_tripped``/
    ``raw_files``) that the finalize phase and (on a deadline trip) the
    caller's early-return both read.
    """
    # Resolved to concrete values by ``_resolve_run_config`` before this phase
    # runs (athenaeum#546: narrows the ``int | None`` budget fields — never fires for a
    # valid run).
    assert ctx.max_files is not None
    assert ctx.max_api_calls is not None
    _entity_phase_start = time.monotonic()  # issue athenaeum#464
    _reserve_entity_window(ctx, _entity_phase_start)
    _entity_phase_calls_before = ctx.usage.api_calls  # issue athenaeum#464
    # Issue athenaeum#1177: snapshot the ATTEMPTED counter too, mirroring
    # ``_entity_phase_calls_before`` above -- see the ``_entity_attempted``
    # diff below, used to tell "made no attempts" (idle) apart from "every
    # attempt failed" (the AC3 all-calls-failed classification).
    _entity_phase_attempted_before = ctx.usage.attempted_calls
    # Issue athenaeum#490 (slice A): snapshot output tokens too, so the entity segment
    # can render output-tokens-per-call — the one figure that makes the silent
    # full-page-echo fallback (a ~10x output-cost degrade) visible in the run
    # summary without a by-hand token-ratio calculation next time.
    _entity_phase_output_before = ctx.usage.output_tokens
    # Issue athenaeum#1322: window COMPOSITION counters, bound BEFORE the
    # `cluster_only` split (mirroring athenaeum#1295's `pending_by_source`
    # rationale) so the phase-profile epilogue -- which runs unconditionally --
    # can render "how this run's window was filled" on every path.
    total_intake = 0
    n_scoped = 0
    n_pinned = 0
    n_round_robin = 0
    n_stuck_held = 0
    n_backoff_held = 0
    n_never_ingest_held = 0
    if not ctx.cluster_only:
        # Issue athenaeum#1145: collect BEFORE claiming. A prior run's batch is
        # already paid for; applying it first books its cost into ``usage``
        # (so the ceiling check below is not blind to it), puts its creations
        # on disk (so this run's tier-1 pass can match them), and releases its
        # leases (so the claim below is computed against a current exclusion).
        # Issue athenaeum#3223: a targeted run skips the collect -- it writes OTHER
        # files' results, which the named files must not drag in.
        ctx.interrupt_commit = not ctx.dry_run
        # athenaeum#4192: a poll-only run claims only what its collect releases.
        _leased_before = (
            batch_state.leased_refs(batch_state.resolve_cache_dir())
            if ctx.poll_only
            else set()
        )
        if not ctx.targeted:
            _run_pending_batch_collect_phase(ctx)
        _raw_reader = ctx.content_reader()
        # athenaeum#3316: files declaring a format version this build does not
        # accept are excluded by discovery itself; their refs are kept for the
        # run summary.
        ctx.unsupported_format_files = []
        _unsupported = ctx.unsupported_format_files
        _rstore, _rloc = _raw_res(ctx)
        _where: dict[str, Any] = {"location": _rloc, "raw_folder": _raw_folder(ctx)}
        ctx.raw_files = discover_raw_files(
            _rstore, ctx.config, reader=_raw_reader, unsupported=_unsupported, **_where
        )
        _discovered_raw = list(ctx.raw_files)
        _apply_pending_batch_leases(ctx)  # athenaeum#1143: a leased raw file is NOT claimable
        if ctx.poll_only:
            # A batch retired just now leaves no handle to fire a later tick.
            ctx.raw_files = [r for r in ctx.raw_files if r.ref in _leased_before]
        if ctx.unsupported_format_files:
            log.warning(
                "librarian-unsupported-format count=%d files=%s -- left in place, "
                "not compiled; rewrite or remove them (athenaeum#3316)",
                len(ctx.unsupported_format_files),
                ",".join(ctx.unsupported_format_files),
            )
        _targeted_named: list[RawFile] = []
        if ctx.targeted:
            # Issue athenaeum#3223: narrow the intake to the named files. The
            # named set is taken from discovery BEFORE the lease / hold-out
            # passes, so a named file those passes drop can be reported as
            # ``held`` instead of vanishing. A named path discovery never yields
            # (auto-memory, an extra intake root, a non-intake file) is
            # reported ``not-entity-intake``.
            _targeted_named, _ = _prioritize_caller_scoped_raw(
                _discovered_raw, ctx.entity_changed_paths, targeted=True
            )
            ctx.raw_files, _ = _prioritize_caller_scoped_raw(
                ctx.raw_files, ctx.entity_changed_paths, targeted=True
            )
            _discovered = {_resolved(r.path) for r in _targeted_named}
            for _named in sorted(ctx.entity_changed_paths or ()):
                if _resolved(_named) in _discovered:
                    continue
                if _path_is_file(_named):
                    ctx.note_outcome(
                        _named,
                        "not-entity-intake",
                        "not entity raw intake (auto-memory or another intake "
                        "root compiles per cluster, not per file)",
                    )
                else:
                    ctx.note_outcome(_named, "not-found", None)
        # Issue athenaeum#1143: a raw file held by an in-flight batch's lease is
        # NOT claimable — re-claiming it would re-submit work already paid for.
        # The lease filter is applied right after discovery, above.
        # Issue athenaeum#1322: a stuck (athenaeum#663) or in-backoff
        # (athenaeum#1185) file is skipped inside the per-file loop below --
        # i.e. AFTER it has already won a `max_files` slot. Hold those files
        # out of the candidate set HERE so an unworkable file cannot consume
        # a slot a workable one needed. See `_hold_out_unworkable_raw`.
        # `considered` is the count BEFORE the hold-out, so a run whose whole
        # candidate set was unworkable reads `considered=N window=0
        # held_stuck=N` rather than a bare, unexplained `considered=0`.
        total_intake = len(ctx.raw_files)
        n_stuck_held, n_backoff_held, n_never_ingest_held = _hold_out_unworkable_raw(ctx)
        if ctx.targeted:
            _report_held_targeted(ctx, _targeted_named)
        # Issue athenaeum#1295: bound here (empty), OUTSIDE the `if
        # ctx.raw_files` / `else` split below, so the stalled-sources
        # computation further down — which runs UNCONDITIONALLY alongside
        # the rest of the phase-profile epilogue, exactly like
        # `_entity_calls`/`ctx.entity_exit_reason` do — never hits an
        # UnboundLocalError on the "no raw files this run" path. Overwritten
        # with the real per-source counts inside the `else` branch when
        # there IS intake to schedule.
        pending_by_source: Counter = Counter()
        selected_by_source: Counter = Counter()
        # athenaeum#4190: files beyond the window, to take when one in it has to
        # wait for the embedding model and so does no work.
        spare_raw: list[RawFile] = []
        if not ctx.raw_files:
            # An empty entity intake is no longer a whole-run early return
            # (issue athenaeum#461): auto-memory compiles independently of raw
            # entity intake and must still run below. Only clear the stale
            # deferred-work manifest here and skip the per-file machinery;
            # the manifest-clear also happens again (harmlessly) after a
            # clean auto-memory pass, but doing it here too preserves the
            # pre-athenaeum#461 "empty intake is a clean run" contract even if the
            # auto-memory block below is skipped for some reason.
            # Issue athenaeum#3223: the deferred manifest and the lease sweep
            # describe the WHOLE queue; a targeted run never touches them.
            if not ctx.dry_run and not ctx.targeted and not ctx.poll_only:
                _w, _l = _wiki_res(ctx)
                _clear_stale_deferred_manifest(_w, location=_l, raw_folder=_raw_folder(ctx))
                _sweep_pending_batch_leases()
            _under = "" if _raw_folder(ctx) is None else f" under raw/{_raw_folder(ctx)}"
            if not _log_only_held_files(ctx):
                log.info("No raw files to process%s. Nothing to do.", _under)
            # athenaeum#4159: commit what the collect phase applied.
            if ctx.collected_refs and not ctx.dry_run:
                _cwiki = _wiki_res(ctx)
                if ctx.total_created or ctx.total_updated:
                    rebuild_index(_cwiki.store, config=ctx.config, location=_cwiki.location)
                open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                    f"librarian: collected {len(ctx.collected_refs)} batch file(s) "
                    f"({ctx.total_created}C {ctx.total_updated}U {ctx.total_escalated}E)"
                )
            ctx.interrupt_commit = False
        else:
            n_candidates = len(ctx.raw_files)
            log.info("Found %d raw file(s) to process", n_candidates)

            # Issue athenaeum#900: seed the selection with the caller's own new
            # files BEFORE the max_files truncation below, so a session-scoped
            # compile compiles what that session just wrote instead of losing it
            # behind a backlog larger than the window. Remaining budget still
            # fills from the backlog, in its existing order.
            ctx.raw_files, n_scoped = _prioritize_caller_scoped_raw(
                ctx.raw_files, ctx.entity_changed_paths, targeted=ctx.targeted
            )
            if n_scoped:
                log.info(
                    "Caller-scoped compile: %d of %d raw file(s) named by the "
                    "caller compile ahead of the backlog",
                    n_scoped,
                    n_candidates,
                )

            # Issue athenaeum#1291: per-source pending counts, snapshotted
            # BEFORE the window is filled, so "had pending intake and got zero
            # slots" is answerable below against the full discovered set.
            pending_by_source = Counter(raw.source for raw in ctx.raw_files)
            _pre_window = list(ctx.raw_files)
            if n_candidates > ctx.max_files:
                log.info(
                    "Budget cap: processing %d of %d files this run",
                    ctx.max_files,
                    n_candidates,
                )
                # Issue athenaeum#1291: fill the window ROUND-ROBIN across
                # sources instead of head-truncating a list that discovery
                # grouped by source name. Head-truncation could only advance
                # past a source once that source's own backlog fell below the
                # cap, so a large, alphabetically-early, continuously-refilled
                # source starved every later source indefinitely.
                #
                # The athenaeum#900 caller-scoped prefix is NOT subject to the
                # round-robin: those files are pinned at the head by contract
                # (a session-scoped compile must compile what that session just
                # wrote), so fair scheduling applies to the REMAINING budget
                # only. `n_scoped` is clamped to the window because a caller
                # naming more files than `max_files` still gets exactly
                # `max_files` of them — the pre-athenaeum#1291 head-truncation
                # behaviour for that case, unchanged.
                #
                # Round-robin alone bounds the wait only while the window is
                # at least as wide as the number of sources; below that, a
                # FIXED turn order starves the same trailing sources every
                # run — sort-position starvation again, at a different
                # threshold. So the turn order ROTATES, aged by how long each
                # source has been waiting: `read_combined_starvation_priority`
                # returns the previous run's zero-slot sources (athenaeum#1291)
                # longest-streak-first, THEN (issue athenaeum#1295 Plan step
                # 3) any source that got slots but processed zero files,
                # longest-STALL-streak-first, appended after -- so a source
                # named only by the newer channel still ages ahead of plain
                # discovery order without disturbing the athenaeum#1291
                # channel's own rank or bound (see
                # `combined_starvation_priority`'s docstring). Read from the
                # athenaeum#1102 ledger the entity phase already writes
                # (fail-open to `[]`), so no new state file.
                # Issue athenaeum#1322: the caller-scoped prefix is pinned,
                # but it is NOT exempt from fair scheduling WITHIN itself.
                # Head-truncating it (`raw_files[:max_files]`) re-instated the
                # exact pre-athenaeum#1291 behaviour whenever a caller named
                # more files than the window: `discover_raw_files` groups by
                # source name, so the head-50 was one alphabetically-early
                # source and every later source starved indefinitely -- the
                # very failure athenaeum#1291 fixed, reachable through a
                # different door. `compile_changed` (athenaeum#900) derives
                # the caller scope from a raw-tree hash snapshot, and a file
                # that has never been compiled stays "new" forever, so on a
                # backlogged corpus "the caller's own new files" grows to mean
                # ESSENTIALLY THE WHOLE BACKLOG. Observed 2026-09-02:
                # "Caller-scoped compile: 5969 of 5970 raw file(s)", window
                # filled entirely from the two alphabetically-earliest
                # sources, 4,181 `relationship-stub` records never scheduled.
                #
                # Round-robining the pinned partition costs athenaeum#900
                # nothing in the case it was written for: a genuine
                # session-scoped compile names FEWER files than the window,
                # and `round_robin_by_source` short-circuits on
                # `len(files) <= limit` by returning its input verbatim. The
                # change bites only in the degenerate case, where the pin has
                # stopped meaning "this session's writes" anyway.
                _priority = read_combined_starvation_priority()
                pinned = round_robin_by_source(
                    ctx.raw_files[:n_scoped],
                    min(n_scoped, ctx.max_files),
                    priority_sources=_priority,
                )
                ctx.raw_files = pinned + round_robin_by_source(
                    ctx.raw_files[n_scoped:],
                    ctx.max_files - len(pinned),
                    priority_sources=_priority,
                )
                n_pinned = len(pinned)
                n_round_robin = len(ctx.raw_files) - n_pinned
            # Files discovery found but the max_files window excluded from
            # this run entirely. Counted into the deferred manifest on a
            # budget trip so the manifest reports the TRUE backlog, not just
            # the in-window remainder.
            ctx.beyond_window = n_candidates - len(ctx.raw_files)
            if not ctx.targeted and not ctx.poll_only:
                _taken = {r.ref for r in ctx.raw_files}
                spare_raw = [r for r in _pre_window if r.ref not in _taken]
            if ctx.targeted:
                # Issue athenaeum#3223: a named file the max_files window left out
                # is deferred, never dropped silently.
                _in_window = {r.ref for r in ctx.raw_files}
                for _r in _pre_window:
                    if _r.ref not in _in_window:
                        ctx.note_outcome(_r, "deferred", "window")
            # Issue athenaeum#1291 AC3: a source that HAD pending intake and
            # got zero slots this run. Recorded per run (and carried into the
            # durable athenaeum#1102 ledger via the entity profile segment
            # below) so `emit_run_summary` can turn it into a consecutive-run
            # streak — the thing `beyond_window`'s bare count could never say.
            selected_by_source = Counter(raw.source for raw in ctx.raw_files)
            ctx.starved_sources = sorted(
                source
                for source in pending_by_source
                if not selected_by_source.get(source)
            )
            if ctx.starved_sources:
                log.info(
                    "Intake window: %d source(s) received zero slots this run: %s",
                    len(ctx.starved_sources),
                    ", ".join(ctx.starved_sources),
                )

            _schema_wiki = _wiki_res(ctx)
            valid_types, valid_tags, valid_access = _resolve_schema_lists(
                _schema_wiki.store, ctx.content_reader(), location=_schema_wiki.location
            )

            # athenaeum#2617: the index also covers the indexed surfaces outside
            # wiki/, so a uid/name that lives there resolves (and a structured
            # upsert finds its target page there). No extra surface: wiki only.
            _index_wiki = _wiki_res(ctx)
            # The person registry takes its pages from this scan rather than
            # reading them all again (athenaeum#4190).
            page_records: list[tuple[Path, PageIndexRecord]] = []
            index = load_entity_index(
                _index_wiki.store,
                resolve_locator_surfaces(ctx.knowledge_root, ctx.config),
                reader=ctx.content_reader(),
                location=_index_wiki.location,
                observe=lambda path, record: page_records.append((path, record)),
            )
            log.info("Loaded %d wiki entries into index", len(index))
            # Page names are embedded once and kept across runs (athenaeum#4190).
            index.name_vectors = _name_vector_cache(ctx)

            # Issue athenaeum#1183: built once per run, mirroring `index` above —
            # threaded into `process_one` -> `tier0_passthrough`/
            # `tier0_handle_upsert` so a `type: person` raw is written to and
            # resolved against this registry instead of the general
            # wiki_root/index. Defaults to `ctx.wiki_root` itself (see
            # `resolve_person_registry_root`), so this is a no-op relocation
            # on a corpus that has not yet undergone athenaeum#1247's physical move.
            registry_root = resolve_person_registry_root(ctx.knowledge_root, ctx.config)
            # A registry folder the scan did not cover is read on its own.
            covered = registry_root == index.locator.wiki_root
            person_registry = PersonRegistry(
                registry_root, records=page_records if covered else None
            )
            del page_records
            log.info("Loaded %d person-registry entries", len(person_registry))

            # Issue athenaeum#841: two knob-routed clients, not one shared client —
            # ``classify_client`` serves tier2_classify (and, via
            # ``_stamp_unclassified_claim_kinds``/the C4 detector elsewhere
            # in this run, the rest of the ``classify`` knob's call sites);
            # ``write_client`` serves tier3_create/tier3_merge.
            classify_client = ctx.classify_client
            write_client = ctx.write_client

            if not ctx.dry_run:
                open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                    "librarian: pre-processing snapshot"
                )

            # Issue athenaeum#337: `interrupt_commit` stays set through the terminal
            # commit (see `_install_interrupt_guard`); the `finally` clears it.
            try:
                if ctx.batch_mode and ctx.dry_run:
                    log.info(
                        "Batch mode requested but --dry-run makes no API calls — "
                        "using the synchronous dry-run path"
                    )

                if ctx.batch_mode and not ctx.dry_run and classify_client is not None:
                    # Issue athenaeum#2363: loaded here (rather than only in the
                    # synchronous branch's own copy below) so the batch
                    # transport's assembly loop can refuse a never-ingest
                    # match too -- this function's own tier-0 replica never
                    # calls `process_one`, so without threading the manifest
                    # through, the gate process_one enforces simply would
                    # not exist on this transport.
                    never_ingest_manifest = load_authority_manifest(
                        resolve_authority_manifest_path(ctx.knowledge_root, ctx.config)
                    )
                    # Issue athenaeum#2644: the relevance policy, loaded once.
                    # An INVALID policy file raises (fail closed): a `never`
                    # rule that cannot be read must not silently stop being
                    # enforced. Nothing is deleted when it raises.
                    _policy_wiki = _wiki_res(ctx)
                    relevance_policy = load_relevance_policy(
                        _policy_wiki.store, location=_policy_wiki.location
                    )
                    # Issue athenaeum#236: phased fan-out via the Messages Batch API.
                    # The synchronous loop below is untouched when the flag
                    # is off.
                    from athenaeum.batch import BatchRunResult, process_batch_run
                    from athenaeum.store_decisions import open_store_scope

                    log.info(
                        "Batch mode: tier-2/tier-3 calls via the Messages Batch API"
                    )
                    # The batch run's page writes and raw moves are gated by the open
                    # store (athenaeum#3860).
                    _batch_wiki = _wiki_res(ctx)
                    _base = (ctx.total_created, ctx.total_updated, ctx.total_escalated)
                    _base_skipped = ctx.total_skipped
                    # athenaeum#4298: the same marks, over one index for the run
                    # (athenaeum#883), as the synchronous loop below builds it.
                    _tier0_marks = functools.partial(
                        tier0_marks,
                        index=index,
                        store=_batch_wiki.store,
                        valid_types=valid_types,
                        config=ctx.config,
                        person_registry=person_registry,
                        excluded_index=ExcludedRecordIndex(
                            _contacts_folder(ctx, Path(ctx.wiki_root).parent)
                        ),
                        location=_batch_wiki.location,
                    )
                    with (
                        open_store_scope(ctx.knowledge_root, ctx.config) as _scope,
                        _batch_knowledge_scope(ctx, _scope, _batch_wiki) as _batch_knowledge,
                    ):
                        # athenaeum#4159: the deadline already stopped the collect --
                        # claim (and pay for) nothing new.
                        outcome = BatchRunResult(
                            deferred_refs=[r.ref for r in ctx.raw_files]
                        ) if ctx.batch_deadline_tripped else process_batch_run(
                            ctx.raw_files,
                            index,
                            _batch_wiki.store,
                            classify_client,
                            valid_types,
                            valid_tags,
                            valid_access,
                            usage=ctx.usage,
                            config=ctx.config,
                            max_api_calls=ctx.max_api_calls,
                            provider=ctx.provider,
                            # Issue athenaeum#841: the tier-3 write batch routes to its own
                            # ``write`` knob client — ``None`` falls back to
                            # *client* (the ``classify`` client) unchanged.
                            write_client=write_client,
                            person_registry=person_registry,
                            # Issue athenaeum#1175: per-knob batch selection. A knob
                            # resolved OFF takes the synchronous path inside the
                            # batch transport, so the two can be mixed.
                            batch_classify=ctx.batch_classify,
                            batch_write=ctx.batch_write,
                            # Issue athenaeum#1144: the run's wall-clock deadline, so the
                            # batch poll stops at the earlier of batch-end or the
                            # remaining window instead of blocking on the module's
                            # 24h constant. Prefer the athenaeum#440 ENTITY share when it
                            # is armed — that is this phase's own budget and is
                            # always <= ``run_deadline`` — else the run deadline.
                            # ``None`` on both (deadline disabled) preserves
                            # today's unbounded-poll behaviour exactly.
                            deadline=(
                                ctx.entity_deadline
                                if ctx.entity_deadline is not None
                                else ctx.run_deadline
                            ),
                            # Issue athenaeum#1627: re-audit a merge's target page
                            # before it is rewritten — same hook, same closure,
                            # as the synchronous transport (process_one below).
                            audit_hook=ctx.build_audit_hook(),
                            # Issue athenaeum#2363: same never-ingest gate the
                            # synchronous transport's process_one call enforces
                            # below (`never_ingest_manifest=never_ingest_manifest`).
                            never_ingest_manifest=never_ingest_manifest,
                            relevance_policy=relevance_policy,
                            location=_batch_wiki.location,
                            knowledge_store=_batch_knowledge,
                            excluded_indexes=_batch_excluded_indexes(ctx),
                            on_file_done=ctx.batch_file_counter(),
                            tier0_marks=_tier0_marks,
                        )
                    # athenaeum#4159: added to what the collect phase applied.
                    ctx.total_created = _base[0] + outcome.created
                    ctx.total_updated = _base[1] + outcome.updated
                    ctx.total_escalated = _base[2] + outcome.escalated
                    ctx.total_skipped = _base_skipped + outcome.skipped
                    if outcome.deadline_tripped:
                        ctx.note_batch_deadline_trip()
                    ctx.total_degraded += outcome.degraded
                    ctx.total_truncated += outcome.truncated  # issue athenaeum#476
                    ctx.total_oversize_log_demoted += (
                        outcome.oversize_log_demoted
                    )  # issue athenaeum#1248
                    ctx.total_type_rejected += (
                        outcome.type_rejected
                    )  # issue athenaeum#1196
                    ctx.failed_files.extend(outcome.failed_refs)
                    ctx.deferred_refs = outcome.deferred_refs
                    # Issue athenaeum#1144 AC5.
                    ctx.in_flight_refs.extend(outcome.in_flight_refs)
                    # athenaeum#3178: raws the batch finished release their hold.
                    _unfinished = (
                        set(outcome.failed_refs)
                        | set(outcome.deferred_refs)
                        | set(outcome.in_flight_refs)
                    )
                    _record_request_errors(
                        ctx,
                        outcome.request_errors,
                        [r.ref for r in ctx.raw_files if r.ref not in _unfinished],
                    )
                    for _raw in ctx.raw_files:
                        if _raw.ref not in _unfinished:
                            raw_screening.mark_processed(
                                _knowledge_store(ctx), ctx.config, _raw.path
                            )
                else:
                    # Issue athenaeum#663: the persistent stuck-file ledger for this
                    # phase. A raw file that has failed the same content on
                    # ``stuck_threshold`` consecutive runs is a permanent
                    # no-progress loop — it is skipped below (so it stops
                    # consuming the entity budget every night) and surfaced as
                    # run state, rather than retried identically forever.
                    ledger_wiki = _wiki_res_or_none(ctx)
                    stuck_ledger = (
                        _load_stuck_ledger(*ledger_wiki) if ledger_wiki is not None else {}
                    )
                    # Issue athenaeum#2363 addendum: the window-scheduling
                    # sidecar ledger (never the stuck ledger above) a
                    # never-ingest refusal records into instead of
                    # `_record_stuck_failure` -- see the `retain_raw_by_design`
                    # branch below and `_hold_out_unworkable_raw`.
                    ni_holdout_ledger = (
                        _load_never_ingest_holdouts(*ledger_wiki) if ledger_wiki is not None else {}
                    )
                    stuck_threshold = librarian_stuck_file_threshold(ctx.config)
                    # Issue athenaeum#1185: exponential backoff BETWEEN a file's
                    # consecutive failures, before it crosses stuck_threshold
                    # above — see _stuck_backoff_seconds's docstring.
                    stuck_backoff_base_seconds = (
                        librarian_stuck_file_backoff_base_seconds(ctx.config)
                    )
                    # Issue athenaeum#898: the persistent bound-violation ledger (mirrors
                    # the stuck-file ledger's shape, tracked separately — see
                    # QUARANTINE_CANDIDATE_MANIFEST_NAME's module comment). A raw
                    # file that exceeds its per-file byte/LLM-call/wall-clock bound
                    # on ``quarantine_threshold`` consecutive runs is quarantined
                    # below: physically moved out of the discovery set.
                    quarantine_candidates = _load_quarantine_candidates(
                        _wiki_res(ctx).store, location=_wiki_res(ctx).location
                    )
                    quarantine_threshold = librarian_quarantine_threshold(ctx.config)
                    # Issue athenaeum#2075: the retry schedule for LLM-call /
                    # wall-clock trips (the byte bound keeps the plain
                    # threshold above).
                    quarantine_max_attempts = resolve_quarantine_max_attempts(ctx.config)
                    quarantine_retry_delays = resolve_quarantine_retry_delays_days(
                        ctx.config
                    )
                    # Issue athenaeum#800: the entity phase was the one dark zone left
                    # with ZERO heartbeat coverage — a nightly run that spent 85% of
                    # its window here (2,918s of 3,446s, run 631aaade) emitted no
                    # per-file progress at all, only aggregate `entity secs` + `calls`
                    # after the fact. Mirrors merge-detect/merge-write/wiki-dedupe/
                    # reresolve: one tick per raw file so per-file wall-clock is
                    # recoverable by differencing consecutive `elapsed=` values.
                    entity_heartbeat_interval = resolve_heartbeat_interval(ctx.config)
                    entity_heartbeat = PhaseHeartbeat(
                        "entity",
                        total=len(ctx.raw_files),
                        interval_s=entity_heartbeat_interval,
                    )
                    entity_heartbeat.start()
                    # Issue athenaeum#883: ONE index over the excluded/contacts surface
                    # for the whole batch, built HERE — above process_one — and
                    # threaded down through it to tier0_bounce_mark. Building it
                    # inside tier0_bounce_mark instead would rebuild the O(corpus)
                    # scan once per raw file and defeat the fix; building it here
                    # pays it once per run. It is also what keeps a second bounce
                    # note for the same address in one batch from resolving a stale
                    # `None` and minting a duplicate record (athenaeum#850) —
                    # `mark_bounced` registers each record it writes back onto it.
                    excluded_index = ExcludedRecordIndex(
                        _contacts_folder(ctx, _compile_root(ctx))
                    )
                    # Issue athenaeum#968: the never-ingest class gate, entity tier.
                    # Loaded ONCE per run (mirrors excluded_index above) and
                    # threaded down through process_one, which checks it at the
                    # COMPILE choke point for each raw file -- never at discovery.
                    # ctx.raw_files (this loop's own iterand, set by
                    # discover_raw_files above) is deliberately left untouched:
                    # backlog_price_sheet.py / ordinary_night_table.py (issue
                    # athenaeum#713, held pending an operator decision) both call
                    # discover_raw_files directly for their own backlog counts, and
                    # must keep seeing the exact same set/count this gate does not
                    # exist for them.
                    never_ingest_manifest = load_authority_manifest(
                        resolve_authority_manifest_path(ctx.knowledge_root, ctx.config)
                    )
                    # Issue athenaeum#2644: same once-per-run policy load as the
                    # batch branch above (fail closed on an invalid file).
                    _policy_wiki = _wiki_res(ctx)
                    relevance_policy = load_relevance_policy(
                        _policy_wiki.store, location=_policy_wiki.location
                    )
                    # Issue athenaeum#2609: resolve the drop-ledger off switch and
                    # the delete-vs-quarantine disposition ONCE per run (mirrors
                    # never_ingest_manifest immediately above) rather than
                    # per-file -- both are run-wide settings, not per-file state.
                    ctx.drop_log_enabled = resolve_drop_log(ctx.config)
                    ctx.drop_action = resolve_drop_action(ctx.config)
                    if not ctx.drop_log_enabled:
                        log.info(
                            "drop logging disabled (librarian.drop_log / "
                            "ATHENAEUM_DROP_LOG) -- no drop-ledger rows will be "
                            "written this run (issue athenaeum#2609)"
                        )
                    # athenaeum#3661: the drop ledger and quarantine live in the store.
                    _drops_store = _storage.facade_for(ctx.knowledge_root, ctx.config)
                    _names_prefilled = False
                    _name_model_down = False
                    #: Refs of the files being compiled without a name comparison.
                    _unchecked: set[str] = set()
                    _spare = iter(spare_raw)
                    # The list grows while files wait for the model (below).
                    for i, raw in enumerate(ctx.raw_files):
                        # Issue athenaeum#526 (H10): heartbeat at every per-file boundary
                        # so a long healthy entity phase keeps the lock's
                        # heartbeat fresh and is never mistaken for wedged.
                        ctx.tick_heartbeat()
                        # Issue athenaeum#663: a file already over the stuck threshold (on
                        # unchanged content) is a known permanent failure — skip
                        # it so it never consumes an LLM call again, and surface
                        # it LOUDLY. It stays on disk (a distinct category from
                        # "deferred" and "failed") for a human to fix or remove; a
                        # content edit resets its count via the hash-keyed ledger.
                        _stuck = stuck_ledger.get(raw.ref)
                        _raw_content_hash = _stuck_content_hash(raw)
                        if (
                            not ctx.dry_run
                            and _stuck is not None
                            and _stuck.get("hash") == _raw_content_hash
                            and int(_stuck.get("failures", 0)) >= stuck_threshold
                        ):
                            ctx.stuck_files.append(
                                {
                                    "ref": raw.ref,
                                    "failures": int(_stuck.get("failures", 0)),
                                    "action": _stuck.get("last_action"),
                                    "error": _stuck.get("last_error"),
                                    # Issue athenaeum#1653: same detail field the
                                    # other two stuck-surfacing sites attach.
                                    "error_detail": _stuck.get("last_error_detail"),
                                }
                            )
                            ctx.note_outcome(raw, "held", "stuck")
                            log.warning(
                                "%s: skipping %s — failed %d consecutive run(s) on "
                                "action %s (%s); stuck, needs a human (issue athenaeum#663)%s",
                                STUCK_FILE_PREFIX,
                                raw.ref,
                                int(_stuck.get("failures", 0)),
                                _stuck.get("last_action") or "unknown",
                                _stuck.get("last_error") or "unknown",
                                (
                                    f" detail={_stuck['last_error_detail']!r}"
                                    if _stuck.get("last_error_detail")
                                    else ""
                                ),
                            )
                            continue
                        # Issue athenaeum#1185: a file that has already failed at
                        # least once but has NOT yet crossed stuck_threshold is
                        # still within its exponential backoff window — skip it
                        # THIS run without spending an attempt or recording a
                        # new failure, so its (still-bounded) run at
                        # stuck_threshold is spaced out rather than consuming
                        # every single 30-minute cadence tick.
                        if (
                            not ctx.dry_run
                            and _stuck is not None
                            and _stuck.get("hash") == _raw_content_hash
                            and int(_stuck.get("failures", 0)) < stuck_threshold
                            and _stuck_backoff_window_open(
                                _stuck,
                                base_seconds=stuck_backoff_base_seconds,
                                now=(
                                    ctx.now
                                    if ctx.now is not None
                                    else datetime.now(timezone.utc)
                                ),
                            )
                        ):
                            ctx.backoff_skipped_files.append(raw.ref)
                            ctx.note_outcome(raw, "held", "backoff")
                            log.info(
                                "librarian-stuck-file-backoff: skipping %s this run — "
                                "%d consecutive failure(s), still within its backoff "
                                "window (issue athenaeum#1185)",
                                raw.ref,
                                int(_stuck.get("failures", 0)),
                            )
                            continue
                        # Issue athenaeum#2075: a file waiting out its quarantine
                        # retry delay (same content, ``retry_after`` still in the
                        # future) is skipped this run at no LLM cost, exactly like
                        # the athenaeum#1185 stuck-file backoff above.
                        _qc = quarantine_candidates.get(raw.ref)
                        _attempts_used = 0
                        if _qc is not None and _qc.get("history"):
                            if _qc.get("hash") == _quarantine_content_hash(
                                raw, bound="llm_calls"
                            ):
                                _attempts_used = int(_qc.get("violations", 0))
                                _retry_after = _qc.get("retry_after")
                                if (
                                    not ctx.dry_run
                                    and isinstance(_retry_after, str)
                                    and _retry_after
                                    > (
                                        ctx.now
                                        if ctx.now is not None
                                        else datetime.now(timezone.utc)
                                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                                ):
                                    ctx.backoff_skipped_files.append(raw.ref)
                                    ctx.held_until.append(_retry_after)
                                    ctx.note_outcome(raw, "held", "quarantine-retry")
                                    log.info(
                                        "librarian-quarantine-retry: skipping %s "
                                        "until %s - attempt %d of %d tripped its "
                                        "bound (issue athenaeum#2075)",
                                        raw.ref,
                                        _retry_after,
                                        _attempts_used,
                                        quarantine_max_attempts,
                                    )
                                    continue
                        _calls_before_file = ctx.usage.api_calls
                        try:
                            _raw_chars = len(raw.content)
                        except Exception:  # noqa: BLE001 - oversize/unreadable: byte bound owns it
                            _raw_chars = 0
                        raw_file_max_api_calls = effective_raw_file_llm_call_limit(
                            ctx.config,
                            source=raw.source,
                            chars=_raw_chars,
                            attempts=_attempts_used,
                        )
                        raw_file_max_runtime_seconds = effective_raw_file_runtime_limit(
                            ctx.config, attempts=_attempts_used
                        )
                        if not ctx.dry_run and ctx.usage.api_calls >= ctx.max_api_calls:
                            log.warning(
                                "API call budget exhausted (%d/%d) — stopping early",
                                ctx.usage.api_calls,
                                ctx.max_api_calls,
                            )
                            # Issue athenaeum#220: everything from here on is
                            # deferred to the next run — record it so the
                            # manifest + summary surface it.
                            ctx.deferred_refs += [r.ref for r in ctx.raw_files[i:]]
                            for _d in ctx.raw_files[i:]:
                                ctx.note_outcome(_d, "deferred", "budget")
                            break

                        # Issue athenaeum#396: wall-clock deadline check at the
                        # per-file boundary. Mirrors the budget-exhaustion
                        # path — defer the remaining intake and record it in
                        # the manifest — but marks the run as
                        # deadline-tripped so it exits EXIT_GRACEFUL_PARTIAL
                        # (75, issue athenaeum#897, resumable), not 0.
                        # Placed BEFORE the file's LLM work so a run
                        # already past the deadline does not start another
                        # (potentially slow) file.
                        if not ctx.dry_run and ctx.deadline_exceeded():
                            log.warning(
                                "librarian: wall-clock deadline (%ds) exceeded after "
                                "%d file(s) — deferring %d remaining file(s) and "
                                "stopping (resumable, issue athenaeum#396)",
                                ctx.max_runtime,
                                i,
                                len(ctx.raw_files) - i,
                            )
                            ctx.deferred_refs += [r.ref for r in ctx.raw_files[i:]]
                            for _d in ctx.raw_files[i:]:
                                ctx.note_outcome(_d, "deferred", "deadline")
                            ctx.deadline_tripped = True
                            break

                        # Issue athenaeum#440: the entity phase's OWN share of the run
                        # window is spent. Stop claiming new files and defer the
                        # rest, but do NOT set ``deadline_tripped`` -- the whole
                        # point of the reserve is that the run keeps going into
                        # the auto-memory / C4 block the entity phase has been
                        # starving. Placed AFTER the run-deadline check so a run
                        # that blew the real deadline still reports that (the
                        # more severe condition), never this.
                        if not ctx.dry_run and (
                            ctx.entity_budget_exceeded() or ctx.next_file_will_not_fit()
                        ):
                            # Issue athenaeum#800: name the resource that actually
                            # tripped (the entity phase's runtime SHARE, not the
                            # run-level API call budget) and give both numbers for
                            # the latter. A run (631aaade) tripped this at 28/1200
                            # calls — 2.3% of the call budget — while the message
                            # named only the runtime share, which read as call-budget
                            # exhaustion and misled the first pass of a diagnosis.
                            log.warning(
                                "librarian: entity phase runtime share exhausted "
                                "after %d file(s) (api_call_budget usage: %d/%d "
                                "calls, %.1f%%) - deferring %d remaining file(s) "
                                "and yielding the rest of the window to the "
                                "auto-memory / C4 phases (resumable, issue athenaeum#440)",
                                i,
                                ctx.usage.api_calls,
                                ctx.max_api_calls,
                                (
                                    100.0 * ctx.usage.api_calls / ctx.max_api_calls
                                    if ctx.max_api_calls
                                    else 0.0
                                ),
                                len(ctx.raw_files) - i,
                            )
                            ctx.deferred_refs += [r.ref for r in ctx.raw_files[i:]]
                            for _d in ctx.raw_files[i:]:
                                ctx.note_outcome(_d, "deferred", "entity-share")
                            ctx.entity_budget_tripped = True
                            break

                        # Issue athenaeum#378: the spend ceiling is the actual
                        # mitigation — a monitor reports after the fact,
                        # this STOPS the burn. Tokens bound the subscription
                        # path, dollars the API path. On breach we log
                        # loudly and defer the rest (never silently
                        # continue).
                        if not ctx.dry_run:
                            _ceiling = spend.ceiling_tripped(
                                ctx.usage,
                                provider=ctx.provider,
                                config=ctx.config,
                                # Issue athenaeum#1147: this run's SYNCHRONOUS
                                # accrual and its committed-but-unbilled batch
                                # commitments are the same budget. A run that
                                # spilled a large batch earlier must not then
                                # spend the rest of the day's allowance
                                # synchronously as if that batch were free.
                                store=_wiki_res(ctx).store,
                            )
                            if _ceiling is not None:
                                log.error(
                                    "Spend ceiling reached (%s) — stopping early",
                                    _ceiling,
                                )
                                ctx.deferred_refs += [r.ref for r in ctx.raw_files[i:]]
                                for _d in ctx.raw_files[i:]:
                                    ctx.note_outcome(_d, "deferred", "spend-ceiling")
                                # Issue athenaeum#1135: distinct from the generic
                                # ``max_api_calls`` count-budget trip above --
                                # see ``spend_ceiling_tripped``'s field
                                # docstring.
                                ctx.spend_ceiling_tripped = True
                                break

                        log.info("Processing: %s", raw.ref)
                        # Issue athenaeum#898: snapshot THIS file's starting cost and pass
                        # it (plus the resolved bounds) straight into process_one,
                        # which checks them itself — AFTER this file's LLM calls,
                        # BEFORE any of this file's writes (see
                        # RawFileOverBudgetError's docstring). dry_run never
                        # reaches that check (process_one returns earlier), so
                        # passing real bound values here is harmless either way.
                        _file_calls_before = ctx.usage.api_calls
                        _file_start = time.monotonic()
                        _failed_before = getattr(index.name_vectors, "failed", False)
                        try:
                            # A deadline cuts the name fill at the entity
                            # phase's own end (athenaeum#4190).
                            _fill_deadline = min(
                                (
                                    d
                                    for d in (ctx.run_deadline, ctx.entity_deadline)
                                    if d is not None
                                ),
                                default=None,
                            )

                            def _prefill_names(
                                run_deadline: float | None = _fill_deadline,
                                file_start: float = _file_start,
                                file_limit: float | None = raw_file_max_runtime_seconds,
                            ) -> None:
                                """Embed the page names before the run's first
                                classify call, so a cut fill does not pay for
                                classifying again; then arm this file's limit."""
                                nonlocal _names_prefilled, _name_model_down
                                names = index.name_vectors
                                filled = names.fill_seconds
                                if not _names_prefilled:
                                    _names_prefilled = True
                                    names.stop_at(run=run_deadline)
                                    answered = names.prefill(
                                        entity_resolution.embed_texts,
                                        _create_name_texts(index, valid_types),
                                    )
                                    # athenaeum#4190: a model that is down would
                                    # make every new name look new.
                                    _name_model_down = (
                                        answered is False and embedder_installed()
                                    )
                                    if answered:
                                        _clear_model_waits(stuck_ledger)
                                # A model that stopped answering during an
                                # earlier file is down too (athenaeum#4190).
                                if names.failed and embedder_installed():
                                    _name_model_down = True
                                if _name_model_down:
                                    _unchecked.add(raw.ref)
                                    if _model_waits(stuck_ledger, raw) < _NAME_MODEL_WAITS:
                                        raise NameModelUnavailable
                                    log.warning(
                                        "librarian: %s waited %d runs for the embedding "
                                        "model; compiling it without the duplicate-name "
                                        "comparison",
                                        raw.ref,
                                        _NAME_MODEL_WAITS,
                                    )
                                names.stop_at(
                                    run=run_deadline,
                                    file=None
                                    if file_limit is None
                                    else file_start + (names.fill_seconds - filled) + file_limit,
                                )

                            with _compile_store(ctx) as (compile_store, compile_location):
                                result = process_one(
                                    raw,
                                    index,
                                    compile_store,
                                    classify_client,
                                    valid_types,
                                    valid_tags,
                                    valid_access,
                                    dry_run=ctx.dry_run,
                                    usage=ctx.usage,
                                    config=ctx.config,
                                    excluded_index=excluded_index,
                                    max_api_calls_for_file=raw_file_max_api_calls,
                                    max_runtime_for_file=raw_file_max_runtime_seconds,
                                    calls_before_file=_file_calls_before,
                                    started_at_file=_file_start,
                                    before_classify=_prefill_names,
                                    # Issue athenaeum#841: tier3_derive_actions (the
                                    # ``write`` knob) gets its own client — ``None``
                                    # falls back to *client* (``classify``)
                                    # unchanged.
                                    write_client=write_client,
                                    never_ingest_manifest=never_ingest_manifest,
                                    relevance_policy=relevance_policy,
                                    person_registry=person_registry,
                                    # Issue athenaeum#1627: re-audit an `update`
                                    # action's target page before tier3_merge
                                    # rewrites it.
                                    audit_hook=ctx.build_audit_hook(),
                                    wiki_location=compile_location,
                                )
                        except RawFileTooLargeError as exc:
                            # Issue athenaeum#898: the per-file BYTE bound (checked by
                            # RawFile.content, raised before any bytes are read or
                            # any LLM call is spent). A distinct category from a
                            # processing FAILURE — this is a measured resource
                            # fact, not an exception from tier1-3 — so it is
                            # counted against the quarantine ledger, never the
                            # athenaeum#663 stuck-file ledger.
                            log.warning(
                                "%s ref=%s reason=bytes-over-bound: %s",
                                ENTITY_FILE_FAILURE_PREFIX,
                                raw.ref,
                                exc,
                            )
                            entity_heartbeat.tick(raw.ref, error=1)
                            ctx.note_outcome(raw, "failed", "bytes-over-bound")
                            if not ctx.dry_run:
                                _handle_bound_violation(
                                    ctx,
                                    quarantine_candidates,
                                    raw,
                                    bound="bytes",
                                    detail=str(exc),
                                    threshold=quarantine_threshold,
                                    max_attempts=quarantine_max_attempts,
                                    retry_delays_days=quarantine_retry_delays,
                                )
                            continue
                        except RawFileOverBudgetError as exc:
                            # Issue athenaeum#994 (was athenaeum#898): the per-file
                            # LLM-call / wall-clock bound, raised by
                            # tier3_derive_actions AFTER each action that
                            # completed before the bound tripped — process_one
                            # already wrote that partial progress durably
                            # (see RawFileOverBudgetError's and
                            # _apply_tier3_results's docstrings) before this
                            # exception reached us, so `exc.new_entities` /
                            # `exc.updated_uids` / `exc.escalations` are
                            # already on disk and must be folded into this
                            # run's totals. Only the NOT-YET-STARTED remainder
                            # of the file's actions was discarded. The raw
                            # file itself is untouched on disk either way
                            # (never unlinked on this path), so it is
                            # re-discovered next run — its already-written
                            # entities are then matched by Tier 1 instead of
                            # re-derived — and can accumulate a
                            # consecutive-violation count exactly like a
                            # processing failure would.
                            log.warning(
                                "%s ref=%s reason=%s-over-bound: %s "
                                "(partial progress landed: %d created, %d updated)",
                                ENTITY_FILE_FAILURE_PREFIX,
                                raw.ref,
                                exc.bound,
                                exc.detail,
                                len(exc.new_entities),
                                len(exc.updated_uids),
                            )
                            ctx.total_created += len(exc.new_entities)
                            ctx.total_updated += len(exc.updated_uids)
                            ctx.total_escalated += len(exc.escalations)
                            _partial_made_change = bool(
                                exc.new_entities or exc.updated_uids
                            )
                            # Issue athenaeum#1184: this file's partial progress landed
                            # (see the comment above on RawFileOverBudgetError)
                            # and counts toward "files acted on" the same as a
                            # normal completion. Its Tier-1 match count is NOT
                            # recoverable here (the exception carries only the
                            # actions already applied, not the match list) —
                            # a documented, best-effort gap in ``total_matched``
                            # for this rare over-budget path.
                            if _partial_made_change:
                                ctx.total_files_acted += 1
                            entity_heartbeat.tick(
                                raw.ref,
                                compiled=1 if _partial_made_change else 0,
                                error=1,
                            )
                            ctx.note_outcome(raw, "failed", f"{exc.bound}-over-bound")
                            if not ctx.dry_run:
                                _handle_bound_violation(
                                    ctx,
                                    quarantine_candidates,
                                    raw,
                                    bound=exc.bound,
                                    detail=exc.detail,
                                    threshold=quarantine_threshold,
                                    max_attempts=quarantine_max_attempts,
                                    retry_delays_days=quarantine_retry_delays,
                                    used=exc.used,
                                    limit=exc.limit,
                                )
                            continue
                        except NameModelUnavailable:
                            log.warning(
                                "librarian: embedding model unavailable; deferring %s "
                                "before any model call",
                                raw.ref,
                            )
                            entity_heartbeat.tick(raw.ref)
                            _record_model_wait(stuck_ledger, raw)
                            ctx.deferred_refs.append(raw.ref)
                            ctx.name_model_refs.append(raw.ref)
                            ctx.note_outcome(raw, "deferred", "name-model-unavailable")
                            # It cost no model call, so it does not use up a
                            # place: the next file beyond the window gets it, and
                            # a backlog uses up its waits together.
                            _next = next(_spare, None)
                            if _next is not None:
                                ctx.raw_files.append(_next)
                                ctx.beyond_window -= 1
                            continue
                        except NameCheckStopped as exc:
                            # athenaeum#4190: the check had no result, so nothing of
                            # this file is written. The names embedded so far are
                            # cached; a later attempt carries on from there.
                            log.warning("librarian: %s; deferring %s", exc, raw.ref)
                            entity_heartbeat.tick(raw.ref)
                            if exc.stored:
                                ctx.name_fill_progress = (exc.stored, exc.total)
                                log.warning(
                                    "librarian: names stored: %d of %d", exc.stored, exc.total
                                )
                            if exc.unavailable and not exc.stored and not ctx.dry_run:
                                # Nothing is kept, so the next attempt starts over:
                                # count it, so a file that never fits surfaces.
                                _crossed = _record_stuck_failure(
                                    stuck_ledger,
                                    raw,
                                    error="NameCheckStopped",
                                    action="name-check",
                                    threshold=stuck_threshold,
                                    now=ctx.now,
                                    error_detail=f"cache unavailable: {exc.unavailable}",
                                )
                                if _crossed is not None:
                                    _surface_newly_stuck(ctx, raw, _crossed)
                            if exc.bound == "run":
                                _why = "deadline" if ctx.deadline_exceeded() else "entity-share"
                                ctx.deferred_refs += [r.ref for r in ctx.raw_files[i:]]
                                for _d in ctx.raw_files[i:]:
                                    ctx.note_outcome(_d, "deferred", _why)
                                if _why == "deadline":
                                    ctx.deadline_tripped = True
                                else:
                                    ctx.entity_budget_tripped = True
                                break
                            ctx.deferred_refs.append(raw.ref)
                            ctx.name_cut_refs.append(raw.ref)
                            ctx.note_outcome(raw, "deferred", "name-check-time-limit")
                            continue
                        except TransientAPIError as exc:
                            # Issue athenaeum#193: the Anthropic API was overloaded
                            # (429/529) and the bounded retry was exhausted.
                            # Defer to the next run exactly like a
                            # malformed-file failure, but log it distinctly
                            # so health reporting can tell "API was
                            # overloaded" (transient) apart from "this file
                            # is broken".
                            log.error(
                                "Gave up after %d retries (transient API overload) %s: %s",
                                exc.attempts,
                                raw.ref,
                                type(exc.last_error).__name__,
                            )
                            # Issue athenaeum#800: a run (631aaade) recorded three
                            # failed files with no error text captured at any log
                            # level the operator's sweep captured — the trailing
                            # "Failed files" summary (below, end of run) names only
                            # the filename. This WARNING carries the file path AND
                            # the exception type/message at the point of failure.
                            log.warning(
                                "%s ref=%s reason=%s: %s",
                                ENTITY_FILE_FAILURE_PREFIX,
                                raw.ref,
                                type(exc.last_error).__name__,
                                exc.last_error,
                            )
                            entity_heartbeat.tick(raw.ref, error=1)
                            ctx.failed_files.append(raw.ref)
                            ctx.note_outcome(
                                raw,
                                "failed",
                                f"TransientAPIError:{type(exc.last_error).__name__}",
                            )
                            # Issue athenaeum#1177: named for the all-calls-failed exit
                            # reason below, mirroring the WARNING line's own
                            # exception-type naming just above.
                            ctx.entity_last_failure_class = type(
                                exc.last_error
                            ).__name__
                            # Issue athenaeum#663: a genuinely transient overload will NOT
                            # recur on the same file N nights running, so counting
                            # it toward "stuck" is safe — only a RELIABLY-failing
                            # file (e.g. a page large enough to time out every
                            # night; a timeout surfaces here as TransientAPIError,
                            # see provider.py) crosses the threshold.
                            if not ctx.dry_run:
                                _crossed = _record_stuck_failure(
                                    stuck_ledger,
                                    raw,
                                    error=f"TransientAPIError:{type(exc.last_error).__name__}",
                                    action=getattr(
                                        exc, "athenaeum_failing_action", None
                                    ),
                                    threshold=stuck_threshold,
                                    now=ctx.now,
                                    error_detail=stuck_ledger_mod.error_detail(exc),
                                )
                                if _crossed is not None:
                                    _surface_newly_stuck(ctx, raw, _crossed)
                            continue
                        except Exception as exc:
                            if isinstance(exc, ClaudeCliNotLoggedInError):
                                # Issue athenaeum#2763: a known config fault
                                # with a one-line fix — no traceback at the
                                # default level (it is still on DEBUG).
                                log.error(
                                    "Failed to process %s: %s", raw.ref, exc
                                )
                                log.debug(
                                    "traceback for %s", raw.ref, exc_info=True
                                )
                            else:
                                log.exception("Failed to process %s", raw.ref)
                            # Issue athenaeum#800: WARNING-level failure reason (file
                            # path + exception type/message), distinct from the
                            # ERROR-level traceback above and from the trailing
                            # "Failed files" filename-only summary — see the
                            # TransientAPIError branch above for the full rationale.
                            log.warning(
                                "%s ref=%s reason=%s: %s",
                                ENTITY_FILE_FAILURE_PREFIX,
                                raw.ref,
                                type(exc).__name__,
                                exc,
                            )
                            entity_heartbeat.tick(raw.ref, error=1)
                            if isinstance(exc, UnreadableClassificationError):
                                ctx.total_degraded += exc.degraded
                                ctx.total_truncated += exc.truncated
                            ctx.failed_files.append(raw.ref)
                            ctx.note_outcome(raw, "failed", type(exc).__name__)
                            # Issue athenaeum#1177: named for the all-calls-failed exit
                            # reason below, mirroring the WARNING line's own
                            # exception-type naming just above.
                            ctx.entity_last_failure_class = type(exc).__name__
                            # Issue athenaeum#663: same stuck-file accounting for a
                            # non-transient processing failure (malformed file, a
                            # persistently-failing action). The failing action is
                            # named via the annotation tier3_derive_actions set on
                            # the exception; ``None`` when the failure happened
                            # outside the tier-3 action loop.
                            if ctx.dry_run:
                                pass
                            elif (
                                is_model_access_error(exc)
                                and ctx.usage.api_calls == _calls_before_file
                            ):
                                # athenaeum#4375: no model could be asked (not logged
                                # in, no key, key refused), which says nothing about
                                # this file: no hold, no failure counted. A file one
                                # model did answer for is counted, or it would pay
                                # for that answer again on every run.
                                stuck_ledger_mod.record_model_access_failure(
                                    stuck_ledger,
                                    raw,
                                    error=type(exc).__name__,
                                    detail=stuck_ledger_mod.error_detail(exc),
                                    at=now_iso(ctx.now),
                                )
                            else:
                                _crossed = _record_stuck_failure(
                                    stuck_ledger,
                                    raw,
                                    error=type(exc).__name__,
                                    action=getattr(
                                        exc, "athenaeum_failing_action", None
                                    ),
                                    threshold=stuck_threshold,
                                    now=ctx.now,
                                    error_detail=stuck_ledger_mod.error_detail(exc),
                                )
                                if _crossed is not None:
                                    _surface_newly_stuck(ctx, raw, _crossed)
                            continue

                        # Issue athenaeum#898: reaching here means process_one returned
                        # normally — it already checked (and would have raised
                        # RawFileOverBudgetError, caught above, if this file
                        # were over its LLM-call/wall-clock bound) BEFORE
                        # writing anything. No post-hoc bound check is needed
                        # or possible here: the writes already happened, so
                        # "discarding" after the fact could no longer be true
                        # (a lesson from the pre-review shape of this code —
                        # see RawFileOverBudgetError's docstring).
                        ctx.total_created += len(result.created)
                        # The model may also have stopped during this file.
                        # A file that needed no check (a structured record) is
                        # not one of them, however long the model stays down.
                        if (
                            not ctx.dry_run
                            and result.created
                            and (
                                raw.ref in _unchecked
                                or (
                                    not _failed_before
                                    and getattr(index.name_vectors, "failed", False)
                                    and embedder_installed()
                                )
                            )
                        ):
                            _record_uncompared(ctx, result.created)
                        ctx.total_updated += len(result.updated)
                        ctx.total_escalated += len(result.escalated)
                        ctx.total_skipped += len(result.skipped)
                        # athenaeum#472: ``process_one`` is a widely-stubbed test seam;
                        # tolerate a double that predates the ``degraded`` field
                        # (the real ProcessingResult always carries it, default 0).
                        ctx.total_degraded += getattr(result, "degraded", 0)
                        ctx.total_truncated += getattr(
                            result, "truncated", 0
                        )  # athenaeum#476
                        ctx.total_type_rejected += getattr(
                            result, "type_rejected", 0
                        )  # issue athenaeum#1196
                        # Issue athenaeum#1416: same getattr-tolerance rationale as
                        # type_rejected above -- a stubbed-test double predating
                        # this issue has no `field_constraint_rejected` attribute.
                        ctx.total_field_constraint_rejected += getattr(
                            result, "field_constraint_rejected", 0
                        )
                        # Issue athenaeum#1948: same getattr-tolerance rationale
                        # as field_constraint_rejected above.
                        ctx.total_correspondent_contacts += getattr(
                            result, "correspondent_contacts_recorded", 0
                        )
                        # Issue athenaeum#1949: same getattr-tolerance rationale.
                        ctx.total_misrouted_prevented += getattr(
                            result, "misrouted_updates_prevented", 0
                        )
                        # Issue athenaeum#1184: fan-out (matches) and the "produced
                        # actions" denominator — ``getattr`` for the same
                        # stubbed-test-seam reason as ``degraded``/``truncated``
                        # above (a double predating this issue has no ``matched``
                        # attribute).
                        ctx.total_matched += getattr(result, "matched", 0)
                        # Issue athenaeum#1982: same getattr-tolerance rationale as
                        # degraded/truncated/matched above.
                        ctx.total_uid_bound += getattr(result, "uid_bound", 0)
                        ctx.total_uid_bind_unresolved += getattr(
                            result, "uid_bind_unresolved", 0
                        )
                        ctx.total_uid_bind_mismatch += getattr(
                            result, "uid_bind_mismatch", 0
                        )
                        # Issue athenaeum#1866: same getattr-tolerance rationale as
                        # degraded/truncated/matched above.
                        for _uid, _tier, _verdict in getattr(
                            result, "person_hint_decisions", []
                        ):
                            ctx.total_person_hint_verdicts[_verdict] = (
                                ctx.total_person_hint_verdicts.get(_verdict, 0) + 1
                            )
                        # Issue athenaeum#1248: same getattr-tolerance rationale as
                        # degraded/truncated/matched above.
                        ctx.total_oversize_log_demoted += getattr(
                            result, "oversize_log_demoted", 0
                        )
                        if result.created or result.updated:
                            ctx.total_files_acted += 1

                        # Issue athenaeum#800: tick the entity heartbeat for this file —
                        # `compiled` when it produced a create/update, `unchanged`
                        # otherwise (T1-only match, dry-run preview, or an all-skip
                        # classification). Mirrors merge-write's compiled=1-per-write.
                        _entity_made_change = bool(result.created or result.updated)
                        entity_heartbeat.tick(
                            raw.ref,
                            compiled=1 if _entity_made_change else 0,
                            unchanged=0 if _entity_made_change else 1,
                        )
                        if ctx.targeted:
                            _note_processed_outcome(ctx, raw, result)

                        if not ctx.dry_run and getattr(result, "retain_raw", False):
                            # Issue athenaeum#2360: a refused structured-upsert
                            # raw stays on disk, never deleted. Its refusals ride
                            # the existing stuck-file ledger (athenaeum#663):
                            # consecutive refusals of unchanged content back off
                            # (athenaeum#1185) and, at the stuck threshold, the
                            # raw is skipped and surfaced as stuck until its
                            # content changes or a human intervenes.
                            log.warning("  Retained (not deleted): %s", raw.path)
                            # Issue athenaeum#2363: a never-ingest refusal sets
                            # ``retain_raw_by_design`` -- it is re-evaluated
                            # and re-refused idempotently every run (see
                            # ``athenaeum.never_ingest``'s module docstring),
                            # so unlike the structured-upsert refusal above it
                            # is never "progress pending" and must NOT accrue
                            # toward the stuck-file threshold/backoff: every
                            # never-ingest file would otherwise inevitably
                            # cross it purely by being what it is.
                            if not getattr(result, "retain_raw_by_design", False):
                                _crossed = _record_stuck_failure(
                                    stuck_ledger,
                                    raw,
                                    error=result.skipped[-1]
                                    if result.skipped
                                    else "structured-upsert-refused",
                                    action="tier0_structured_upsert",
                                    threshold=stuck_threshold,
                                    now=ctx.now,
                                )
                                if _crossed is not None:
                                    _surface_newly_stuck(ctx, raw, _crossed)
                            else:
                                # Issue athenaeum#2363 addendum: a by-design
                                # retention (never-ingest) records into the
                                # SEPARATE window-holdout ledger instead --
                                # never the stuck ledger, so it can never
                                # accrue toward the threshold above. This is
                                # what lets `_hold_out_unworkable_raw` keep it
                                # out of NEXT run's `max_files` window without
                                # it ever being "stuck" (issue athenaeum#1322).
                                stuck_ledger_mod.record_never_ingest_holdout(
                                    ni_holdout_ledger,
                                    raw,
                                    detail=result.skipped[-1]
                                    if result.skipped
                                    else "never-ingest",
                                )
                                # Issue athenaeum#2609: a never-ingest refusal is
                                # the one drop cause this loop can name
                                # precisely -- record it even though the raw
                                # file itself is RETAINED (never-ingest's own
                                # contract), because the content still
                                # produced no page this run. Every re-run that
                                # re-refuses the same content writes another
                                # row -- see drops.py's module docstring for
                                # why that duplication is the honest record,
                                # not noise to suppress.
                                if ctx.drop_log_enabled:
                                    drops_mod.record_drop(
                                        _drops_store,
                                        raw_ref=raw.ref,
                                        content=raw.content,
                                        stage=drops_mod.DROP_STAGE_NEVER_INGEST,
                                        reason=result.skipped[-1]
                                        if result.skipped
                                        else None,
                                        run_id=run_id_var.get(),
                                        now=ctx.now,
                                    )
                                    ctx.total_drops += 1
                        elif not ctx.dry_run:
                            # Issue athenaeum#2609: this file created/updated
                            # nothing -- a drop, not a success -- reusing the
                            # SAME heartbeat predicate (`_entity_made_change`)
                            # computed above for the entity-heartbeat tick, so
                            # the two can never disagree about which files
                            # count as dropped.
                            #
                            # Seer review on PR athenaeum#2639: the ABSENCE of
                            # created/updated is not by itself proof of a drop
                            # -- a deterministic Tier-0 step (bounce-mark,
                            # handle-upsert/bounce-verdict/do-not-email no-op)
                            # can positively handle a file's content without
                            # growing either list (see
                            # ``ProcessingResult.handled_no_op``'s docstring).
                            # ``getattr`` for the same stubbed-test-double
                            # tolerance as the other ``ProcessingResult``
                            # reads in this loop (a double predating this
                            # field has no ``handled_no_op`` attribute).
                            _is_drop = not _entity_made_change and not getattr(
                                result, "handled_no_op", False
                            )
                            # Seer review on PR athenaeum#2639, Finding 2:
                            # the on-disk disposition MUST happen BEFORE the
                            # drop-ledger row is recorded, never after.
                            # ``quarantine_raw_file`` (a store write, then the
                            # raw file's removal) can raise (a screening
                            # refusal, permissions, a full disk). Recording
                            # the ledger row
                            # FIRST, as this used to, would durably claim a
                            # quarantine that never happened if that move
                            # then failed. Disposing first means a failure
                            # here propagates exactly like any other
                            # file-processing error (no row written, nothing
                            # lied about) instead of lying. ``raw.content``
                            # below is already cached in memory from
                            # ``process_one``'s own very first line
                            # (``parse_frontmatter(raw.content)``), so
                            # reading it after the file is moved/deleted
                            # never touches disk.
                            #
                            # athenaeum#3661: a DELETED drop is the reverse. The
                            # ledger now lives in the store, which can refuse a
                            # row (screening), and once the raw is unlinked the
                            # row is the only record it existed. So a dropped
                            # raw under ``drop_action: delete`` is unlinked only
                            # after its rows are written (below); a refused row
                            # leaves the raw in place for the next run.
                            _delete_after_rows = _is_drop and ctx.drop_log_enabled
                            if _is_drop and ctx.drop_action == "quarantine":
                                drops_mod.quarantine_raw_file(
                                    _drops_store, raw, cache_dir=ctx.cache_dir
                                )
                                log.info("  Quarantined (dropped): %s", raw.path)
                                _delete_after_rows = False
                            elif not _delete_after_rows:
                                _remove_raw_with_undo(
                                    _drops_store, raw.path, _resolve_cache_dir(ctx.cache_dir)
                                )
                                log.info("  Deleted: %s", raw.path)
                            # Issue athenaeum#2644: the covered items of a MIXED
                            # raw (the rest compiled, so ``_is_drop`` is False
                            # for the file) get one ledger row each, through
                            # the same recorder, so a never-rule drop is never
                            # silent. A WHOLE-raw drop takes the row below.
                            #
                            # Issue athenaeum#2647: when the whole raw ended up
                            # dropped (``_is_drop``) because the post-classify /
                            # Tier-3 relevance gates removed everything, the
                            # whole-raw row below carries their reason instead
                            # of N per-item rows, matching the batch transport.
                            _rel_whole = bool(
                                _is_drop
                                and not result.skipped
                                and getattr(result, "relevance_drops", [])
                            )
                            if ctx.drop_log_enabled and not _rel_whole:
                                for _rd in getattr(result, "relevance_drops", []):
                                    drops_mod.record_drop(
                                        _drops_store,
                                        raw_ref=raw.ref,
                                        content=_rd.excerpt,
                                        stage=drops_mod.DROP_STAGE_OTHER,
                                        reason=_rd.reason,
                                        run_id=run_id_var.get(),
                                        now=ctx.now,
                                    )
                                    ctx.total_drops += 1
                            if _is_drop and ctx.drop_log_enabled:
                                _drop_stage = (
                                    drops_mod.DROP_STAGE_OTHER
                                    if result.skipped
                                    else drops_mod.DROP_STAGE_CLASSIFY
                                )
                                _drop_reason = result.skipped[-1] if result.skipped else None
                                if _rel_whole:
                                    _drop_stage = drops_mod.DROP_STAGE_OTHER
                                    _drop_reason = result.relevance_drops[-1].reason
                                drops_mod.record_drop(
                                    _drops_store,
                                    raw_ref=raw.ref,
                                    content=raw.content,
                                    stage=_drop_stage,
                                    reason=_drop_reason,
                                    run_id=run_id_var.get(),
                                    now=ctx.now,
                                )
                                ctx.total_drops += 1
                            if _delete_after_rows:
                                _remove_raw_with_undo(
                                    _drops_store, raw.path, _resolve_cache_dir(ctx.cache_dir)
                                )
                                log.info("  Deleted: %s", raw.path)
                            ctx.processed_count += 1
                            # athenaeum#3178: a raw that could not be screened
                            # without being processed is released by it.
                            if not ctx.dry_run:
                                raw_screening.mark_processed(
                                    _knowledge_store(ctx), ctx.config, raw.path
                                )
                            # Issue athenaeum#1295: per-source twin of
                            # `processed_count` above, read back once the loop
                            # ends to compute `stalled_sources` (pending
                            # intake + nonzero slots + zero processed here).
                            ctx.processed_by_source[raw.source] = (
                                ctx.processed_by_source.get(raw.source, 0) + 1
                            )
                            # Issue athenaeum#663: this file made progress — drop any
                            # failure history so a future failure starts a fresh
                            # consecutive count rather than inheriting a stale one.
                            stuck_ledger.pop(raw.ref, None)
                            # Issue athenaeum#898: same reset for the bound-violation
                            # ledger — a run that completed within bounds clears
                            # any prior violation streak.
                            quarantine_candidates.pop(raw.ref, None)
                            # Issue athenaeum#2363 addendum: a never-ingest
                            # holdout entry from a PRIOR run whose content has
                            # since changed enough to no longer match (so it
                            # fell through `_hold_out_unworkable_raw`'s hash
                            # check and reached this normal-processing branch)
                            # is now stale -- drop it rather than leave it to
                            # wrongly gate a future identical edit.
                            ni_holdout_ledger.pop(raw.ref, None)

                    entity_heartbeat.done()  # issue athenaeum#800
                    ctx.name_cache_unavailable = index.name_vectors.unavailable
                    # Issue athenaeum#663: persist the updated stuck-file ledger (or remove
                    # it when empty). Durable cross-run state, committed with the
                    # run's git snapshot exactly like the deferred manifest.
                    if not ctx.dry_run:
                        _qwiki = _wiki_res(ctx)
                        _write_quarantine_candidates(
                            _qwiki.store,
                            quarantine_candidates,
                            config=ctx.config,
                            location=_qwiki.location,
                        )
                        if ledger_wiki is None:
                            ledger_wiki = _wiki_res(ctx)  # raises, as the write always did
                        _write_stuck_ledger(
                            ledger_wiki.store,
                            stuck_ledger,
                            config=ctx.config,
                            location=ledger_wiki.location,
                        )
                        # Issue athenaeum#2363 addendum: persist the
                        # window-holdout ledger alongside, same cross-run
                        # durability contract as the stuck ledger above.
                        _write_never_ingest_holdouts(
                            ledger_wiki.store,
                            ni_holdout_ledger,
                            config=ctx.config,
                            location=ledger_wiki.location,
                        )
                    # Issue athenaeum#2609: the pointer the run summary's
                    # `drops=N` token cannot itself carry (that line is a
                    # strict key=value grep target) -- named here once, after
                    # the loop, rather than per-drop, so a healthy run with no
                    # drops stays quiet.
                    if ctx.total_drops:
                        log.info(
                            "  %d file(s) dropped this run (created/updated "
                            "nothing) -- see 'athenaeum drops list' "
                            "(issue athenaeum#2609)",
                            ctx.total_drops,
                        )

                # Issue athenaeum#220: a budget-tripped run must be visibly DEGRADED,
                # not "Done" (not a crash — the deferred files are picked up by
                # the next run), but the summary line is machine-greppable and
                # a manifest records exactly what was deferred. Exit code is
                # 0 by default here (still true), UNLESS this run ALSO
                # committed zero files -- see EXIT_LIBRARIAN_REFUSAL and
                # ``_run_finalize_phase`` (issue athenaeum#1135). A clean run
                # clears any stale manifest left by a previous tripped run.
                if ctx.deferred_refs:
                    # Issue athenaeum#396: the entity loop defers remaining intake
                    # for either reason; label the manifest + summary with
                    # the actual trigger.
                    if ctx.deadline_tripped:
                        degraded_reason = "wall-clock deadline exceeded"
                        manifest_reason = "deadline"
                    elif ctx.entity_budget_tripped:
                        # Issue athenaeum#440: distinct from both siblings -- the run is
                        # still healthy and still executing; only the entity
                        # phase stopped, on purpose, to leave C4 a window.
                        degraded_reason = "entity phase runtime share exhausted"
                        manifest_reason = "entity-share"
                    elif ctx.spend_ceiling_tripped:
                        # Issue athenaeum#1135: a metered-dollar or subscription-token
                        # spend ceiling (``spend.ceiling_tripped``), distinct
                        # from the plain ``max_api_calls`` count budget below
                        # -- the two used to be folded into one generic
                        # "budget" label, which is exactly what made a
                        # spend-exhausted refusal indistinguishable from an
                        # ordinary call-count trip in the run summary.
                        degraded_reason = "spend ceiling exhausted"
                        manifest_reason = "spend-ceiling"
                    elif len(ctx.name_model_refs) == len(ctx.deferred_refs):
                        degraded_reason = "embedding model unavailable"
                        manifest_reason = "name-model"
                    elif len(ctx.name_cut_refs) == len(ctx.deferred_refs):
                        degraded_reason = "create-name check time limit"
                        manifest_reason = "name-check"
                    else:
                        degraded_reason = "budget exhausted"
                        manifest_reason = "budget"
                    # Issue athenaeum#3223: the deferred manifest records the WHOLE
                    # queue's remainder for the next nightly run. A targeted run
                    # sees only its named files, so writing it would overwrite
                    # the real backlog record; its deferrals ride
                    # ``file_outcomes`` instead.
                    manifest_path = (
                        None
                        if ctx.targeted or _raw_folder(ctx) is not None
                        else _write_deferred_manifest(
                            _wiki_res(ctx).store,
                            ctx.deferred_refs,
                            api_calls=ctx.usage.api_calls,
                            budget=ctx.max_api_calls,
                            beyond_window=ctx.beyond_window,
                            failed_refs=ctx.failed_files,
                            reason=manifest_reason,
                            config=ctx.config,
                            location=_wiki_res(ctx).location,
                        )
                    )
                    log.warning(
                        "Done (DEGRADED — %s): %d created, %d updated, "
                        "%d escalated, %d skipped, %d failed, %d deferred (manifest: %s)",
                        degraded_reason,
                        ctx.total_created,
                        ctx.total_updated,
                        ctx.total_escalated,
                        ctx.total_skipped,
                        len(ctx.failed_files),
                        len(ctx.deferred_refs) + ctx.beyond_window,
                        manifest_path,
                    )
                elif ctx.batch_deadline_tripped:
                    log.warning(
                        "Done (DEGRADED — %s): %d created, %d updated, %d failed, "
                        "%d file(s) with collected batch results held for the next run",
                        "wall-clock deadline exceeded"
                        if ctx.deadline_tripped
                        else "entity phase runtime share exhausted",
                        ctx.total_created,
                        ctx.total_updated,
                        len(ctx.failed_files),
                        len(ctx.in_flight_refs),
                    )
                else:
                    if not ctx.dry_run and not ctx.targeted:
                        _w, _l = _wiki_res(ctx)
                        _clear_stale_deferred_manifest(_w, location=_l, raw_folder=_raw_folder(ctx))
                        _sweep_pending_batch_leases()
                    log.info(
                        "Done: %d created, %d updated, %d escalated, %d skipped, %d failed",
                        ctx.total_created,
                        ctx.total_updated,
                        ctx.total_escalated,
                        ctx.total_skipped,
                        len(ctx.failed_files),
                    )
                # Issue athenaeum#461: the run-level "Token usage:" summary log and the
                # athenaeum#378 spend-ledger write are DELIBERATELY not here. The entity
                # phase now runs BEFORE the auto-memory (C2-C4) block, and the
                # shared ``usage`` keeps accruing the C4 detector/resolver spend
                # after this point — the exact spend the athenaeum#460 epic exists to
                # observe. Recording here would drop all of it. Both moved to
                # the finalize section below so they reflect the WHOLE run.
                if not ctx.dry_run and (ctx.total_created > 0 or ctx.total_updated > 0):
                    _rwiki = _wiki_res(ctx)
                    rebuild_index(_rwiki.store, config=ctx.config, location=_rwiki.location)

                if not ctx.dry_run:
                    _processed_n = max(
                        0,
                        len(ctx.raw_files)
                        - len(ctx.deferred_refs)
                        - (len(ctx.in_flight_refs) - ctx.collect_in_flight),
                    ) + len(ctx.collected_refs)
                    msg = (
                        f"librarian: processed {_processed_n} file(s) "
                        f"({ctx.total_created}C {ctx.total_updated}U "
                        f"{ctx.total_escalated}E {len(ctx.failed_files)}F "
                        # Issue athenaeum#1982 AC4: same addition, same
                        # rationale, as the partial-run snapshot above --
                        # both sites must carry it so an interrupted run is
                        # not the only one missing the count.
                        f"{ctx.total_uid_bound}B)"
                    )
                    open_history_store(ctx.config, ctx.knowledge_root).snapshot(msg)
            finally:
                ctx.interrupt_commit = False

        # Issue athenaeum#464: recorded once for the WHOLE entity phase (not per-file)
        # — matches the profile's phase granularity. Skipped entirely when
        # ``cluster_only`` (the phase never ran, so it is absent from the
        # summary rather than a misleading zero).
        _entity_calls = ctx.usage.api_calls - _entity_phase_calls_before
        # Issue athenaeum#1177: attempted count for the SAME phase window, used
        # below to distinguish "made no attempts" (idle) from "every
        # attempt failed" (AC3) — see ``_entity_phase_attempted_before``'s
        # comment.
        _entity_attempted = ctx.usage.attempted_calls - _entity_phase_attempted_before
        # athenaeum#490 (slice A): output tokens per entity call. A silent full-page-echo
        # fallback re-emits a whole 16-23KB page, so this figure spikes when the
        # fallback fires often — the entity-cost regression the WARNINGs above
        # now name is visible here in one number. Integer division; 0 when the
        # phase made no calls (avoids a divide-by-zero).
        _entity_out_tok_per_call = (
            (ctx.usage.output_tokens - _entity_phase_output_before) // _entity_calls
            if _entity_calls
            else 0
        )
        # Issue athenaeum#1102 (AC1): reason-for-exit, distinguishing a clean
        # completion from a share/floor/deadline/budget-driven yield —
        # machine-readable (not just the WARNING text above) so a later run
        # can tell "completed its work" apart from "exhausted its share of
        # the window" without parsing prose. Reuses the SAME classification
        # the deferred-manifest block above already computed
        # (``manifest_reason``) whenever there was anything to defer; the
        # conditional expression short-circuits to ``"completed"`` without
        # evaluating ``manifest_reason`` when ``ctx.deferred_refs`` is empty
        # (including the "no raw files at all" path, which never reaches the
        # block that assigns it) — so this is never an ``UnboundLocalError``.
        # Issue athenaeum#1144 AC8: a run that spilled a still-running batch to a
        # handle is NOT a healthy zero-compile run, and it is not an early
        # resource stop either — its work is submitted, billed, and waiting to
        # be collected. It gets its own reason, taking precedence over the
        # deferral classification so a mixed run (some files deferred, some in
        # flight) still reports the event that actually shaped it. Deliberately
        # OUTSIDE ``_LIBRARIAN_EARLY_STOP_REASONS``: the athenaeum#1135 zero-progress
        # refusal must not fire on a run whose progress is in flight.
        # Issue athenaeum#1177 (AC3): a run that ATTEMPTED work but landed zero
        # successful calls must not read as "completed" -- that label is
        # reserved for genuine completion (idle-with-nothing-to-do OR real
        # successes), never for "every attempted call errored". Checked
        # AFTER in_flight/deferred (both real, non-failure explanations for
        # zero completed calls) so this only classifies the residual case:
        # nothing deferred, nothing in flight, yet every attempt failed.
        # Names the failure's exception class (``ctx.entity_last_failure_class``,
        # set alongside ``ctx.failed_files`` in the per-file except blocks
        # above) so the reason itself answers "failed how", not just "failed".
        if ctx.batch_deadline_tripped and ctx.deadline_tripped:
            _entity_exit_reason = "deadline"  # athenaeum#4159
        elif ctx.in_flight_refs:
            _entity_exit_reason = "batch-in-flight"
        elif ctx.deferred_refs:
            _entity_exit_reason = manifest_reason
        elif _entity_attempted > 0 and _entity_calls == 0:
            _entity_exit_reason = (
                f"all-calls-failed:{ctx.entity_last_failure_class or 'unknown'}"
            )
        elif (
            ctx.processed_count == 0
            and _entity_attempted == 0
            and (ctx.stuck_files or ctx.backoff_skipped_files)
        ):
            # Issue athenaeum#1322: a pass that filled its window, skipped
            # every slot as stuck/in-backoff, and attempted nothing is NOT
            # "completed" -- that label made a six-hour zero-throughput stall
            # read as a healthy run in the durable ledger. Deliberately NOT in
            # `_LIBRARIAN_EARLY_STOP_REASONS`: this is not a RESOURCE stop, so
            # it must not flip the athenaeum#1135 zero-progress refusal's exit
            # code. It is a naming fix, and the `held_stuck=`/`stuck=` fields
            # beside it carry the magnitude.
            _entity_exit_reason = "all-slots-skipped"
            if ctx.raw_files:  # held inside the loop, so not reported above
                _log_only_held_files(ctx)
        else:
            _entity_exit_reason = "completed"
        # Issue athenaeum#1135: mirror onto ``ctx`` (not just the local var / the
        # run_profile dict) so the finalize phase's zero-progress-refusal
        # predicate can read it without re-deriving the same classification.
        ctx.entity_exit_reason = _entity_exit_reason
        # Issue athenaeum#1295: the processing-stall signal, computed now that
        # the per-file loop above has finished and `ctx.processed_by_source`
        # is final for this run. `pending_by_source` (before the window was
        # filled) and `selected_by_source` (the scheduled window, i.e. this
        # run's per-source SLOT counts) were both captured earlier in this
        # same function, mirroring how `starved_sources` reads them. Guarded
        # on `not ctx.dry_run`: a dry run never unlinks a file, so
        # `processed_by_source` would otherwise stay empty for every source
        # regardless of budget and every slotted source would misreport as
        # stalled.
        ctx.stalled_sources = (
            sorted(
                source
                for source in pending_by_source
                if selected_by_source.get(source)
                and not ctx.processed_by_source.get(source)
            )
            if not ctx.dry_run
            else []
        )
        if ctx.stalled_sources:
            log.info(
                "Intake window: %d source(s) received slots but processed "
                "zero files this run: %s",
                len(ctx.stalled_sources),
                ", ".join(ctx.stalled_sources),
            )
        ctx.run_profile.append(
            (
                "entity",
                time.monotonic() - _entity_phase_start,
                {
                    "calls": _entity_calls,
                    "created": ctx.total_created,
                    "updated": ctx.total_updated,
                    "escalated": ctx.total_escalated,
                    # Issue athenaeum#1982 AC4: uid-bound merges, counted
                    # separately from (and already also folded into)
                    # ``updated`` above — this is "how many of those updates
                    # skipped name resolution because the file named its own
                    # uid", not a replacement for the existing C/U/E/F
                    # counts. Rendered unconditionally, same as
                    # created/updated/escalated, so a healthy run with none
                    # still reads as `uid_bound=0` rather than an absent key.
                    "uid_bound": ctx.total_uid_bound,
                    "files": ctx.processed_count,
                    # Issue athenaeum#2609: rendered unconditionally (same
                    # convention as files/uid_bound above) -- a drop count of
                    # 0 is the healthy signal this issue's AC asks to keep
                    # reporting, never silently omitted the way degraded/
                    # truncated below are. The literal string "disabled"
                    # (never "0") when librarian.drop_log/ATHENAEUM_DROP_LOG
                    # turned drop logging off this run, so a reader cannot
                    # mistake "nobody was watching" for "nothing was dropped".
                    # See drops.py's module docstring for the stage vocabulary
                    # `athenaeum drops list` lets an operator inspect.
                    "drops": ctx.total_drops if ctx.drop_log_enabled else "disabled",
                    # Issue athenaeum#1184: fan-out — see RunContext.total_matched's
                    # docstring for scope (synchronous path only).
                    "matched": ctx.total_matched,
                    "reason": _entity_exit_reason,
                    "out_tok_per_call": _entity_out_tok_per_call,
                    # Issue athenaeum#1322: WINDOW COMPOSITION. `files=N` says
                    # how many raw files this pass drained; it never said how
                    # many it CONSIDERED, or how the window it drew from was
                    # filled. Without that, "capped", "deferred", "skipped"
                    # and "broken" are indistinguishable from the durable
                    # ledger -- which is exactly how a six-hour zero-throughput
                    # stall read as `files=0 ... reason=completed` on the
                    # reference deployment while a healthy 4,181-record source
                    # was never scheduled. Rendered unconditionally (unlike the
                    # `stuck=N`-style fields below), because "the window was
                    # not truncated" is itself the answer to "why did this pass
                    # stop" on a clean run.
                    "considered": total_intake,
                    "window": len(ctx.raw_files),
                    # How the window was filled: `pinned` is the athenaeum#900
                    # caller-scoped share, `rr` the athenaeum#1291 round-robin
                    # remainder. `caller_scoped` is the pre-truncation size of
                    # the caller's own claim -- when it dwarfs `window`, the
                    # caller has effectively named the whole backlog and the
                    # pin is no longer scoping anything (athenaeum#1322).
                    **({"caller_scoped": n_scoped} if n_scoped else {}),
                    **({"pinned": n_pinned} if n_pinned else {}),
                    **({"rr": n_round_robin} if n_round_robin else {}),
                    # athenaeum#1322: unworkable files held OUT of selection
                    # (rather than skipped after winning a slot). A SUBSET of
                    # `stuck=N`/`backoff=N` below, never an addition to them --
                    # those count every such file this run touched by EITHER
                    # route, so an operator summing the two would double-count.
                    # Post-fix the pairs are normally equal; they diverge only
                    # when a file crosses a threshold mid-run.
                    **({"held_stuck": n_stuck_held} if n_stuck_held else {}),
                    **({"held_backoff": n_backoff_held} if n_backoff_held else {}),
                    # Issue athenaeum#2363 addendum: never-ingest files held out
                    # of selection -- never a subset of stuck/backoff above,
                    # since a never-ingest hold-out is deliberately NOT a
                    # failure and never touches either of those ledgers.
                    **(
                        {"held_never_ingest": n_never_ingest_held}
                        if n_never_ingest_held
                        else {}
                    ),
                    # athenaeum#3316: files set aside because they declare a
                    # format version this build does not accept. Not a failure
                    # and not backlog; named in `out_run_stats` and the WARNING
                    # below. Rendered only when non-zero.
                    **render_unsupported_format_fields(ctx.unsupported_format_files),
                    # athenaeum#1291 AC3: sources with pending intake that got
                    # zero slots in this run's window, as one comma-joined
                    # token (the `reconciled` convention below). Rendered only
                    # when non-empty, so a run that starved nobody has an
                    # unchanged summary line — and, because the durable
                    # athenaeum#1102 ledger copies every phase field through,
                    # this IS the persisted state the consecutive-run streak
                    # in `emit_run_summary` is computed from. No second state
                    # file.
                    **(
                        {STARVATION_FIELD: ",".join(ctx.starved_sources)}
                        if ctx.starved_sources
                        else {}
                    ),
                    # athenaeum#1295: sources with pending intake and nonzero
                    # slots this run (distinct from STARVATION_FIELD, which
                    # is zero-slot sources) that nonetheless had zero files
                    # actually PROCESSED -- a mid-window max_runtime/
                    # max_api_calls trip stopped the loop before their slot
                    # was reached. Same "render only when non-empty" /
                    # "durable via the ledger's verbatim phase-field copy"
                    # convention as STARVATION_FIELD immediately above; never
                    # conflated with it -- see STALL_FIELD's module docstring
                    # in run_summary_log.py.
                    **(
                        {STALL_FIELD: ",".join(ctx.stalled_sources)}
                        if ctx.stalled_sources
                        else {}
                    ),
                    # athenaeum#1144 AC5: files whose batch is still running, left for
                    # a later run to collect. Rendered only when non-zero so a
                    # clean run's summary line is unchanged, matching the
                    # degraded/truncated/stuck convention below.
                    **(
                        {"in_flight": len(ctx.in_flight_refs)}
                        if ctx.in_flight_refs
                        else {}
                    ),
                    # athenaeum#4188: per batch, the runs it has been in flight
                    # and since when (``id:runs@submitted``).
                    **_in_flight_handles(ctx),
                    # athenaeum#4190: rendered only after a cut or a cache failure.
                    **_name_cache_fields(ctx),
                    # athenaeum#1145: files applied from a PRIOR run's batch. Rendered
                    # only when non-zero, matching the convention above.
                    **(
                        {"collected": len(ctx.collected_refs)}
                        if ctx.collected_refs
                        else {}
                    ),
                    # athenaeum#1146 AC7: every reconciliation outcome, as one
                    # comma-joined ``reason:count`` token. Rendered only when
                    # something was reconciled, so a run with no outstanding
                    # handles has an unchanged summary line — but no outcome is
                    # ever dropped when there was one.
                    **(
                        {
                            "reconciled": ",".join(
                                f"{reason}:{count}"
                                for reason, count in sorted(
                                    ctx.batch_reconciliation.items()
                                )
                            )
                        }
                        if ctx.batch_reconciliation
                        else {}
                    ),
                    # athenaeum#472: only render when non-zero so a clean run's summary
                    # line is unchanged, but an operator watching a drain sees
                    # "degraded=N" (files whose classification JSON dropped
                    # every entity) without grepping warnings.
                    **({"degraded": ctx.total_degraded} if ctx.total_degraded else {}),
                    # athenaeum#476: a truncation drop (max_tokens) is surfaced
                    # separately from a parse ``degraded`` so the two are
                    # never conflated in the summary either.
                    **(
                        {"truncated": ctx.total_truncated}
                        if ctx.total_truncated
                        else {}
                    ),
                    # issue athenaeum#1982 AC2: files whose declared ``uid:``
                    # matched no existing page this run -- the durable record
                    # of the fallback, mirroring degraded/truncated's
                    # render-only-when-non-zero convention.
                    **(
                        {"uid_bind_unresolved": ctx.total_uid_bind_unresolved}
                        if ctx.total_uid_bind_unresolved
                        else {}
                    ),
                    # issue athenaeum#1982 AC3: uid-bound merges (counted in
                    # ``uid_bound`` above) whose bound page's own ``name:``
                    # differed from the raw file's declared ``name:`` -- a
                    # counter only, never a refusal. Same convention.
                    **(
                        {"uid_bind_mismatch": ctx.total_uid_bind_mismatch}
                        if ctx.total_uid_bind_mismatch
                        else {}
                    ),
                    # athenaeum#1248: oversize pages the gate actually DEMOTED to
                    # a log this run. Only rendered when non-zero, mirroring
                    # the degraded/truncated convention above. Issue
                    # athenaeum#2550 removed this field's two siblings,
                    # ``oversize_suppressed`` (the retired "review escalates
                    # and counts" shape, dead since athenaeum#2078) and
                    # ``oversize_split`` (the retired reactive split
                    # disposition), from this summary.
                    **(
                        {"oversize_log_demoted": ctx.total_oversize_log_demoted}
                        if ctx.total_oversize_log_demoted
                        else {}
                    ),
                    # Issue athenaeum#1866: per-verdict counts for the tier-0
                    # person-hint pipeline, one comma-joined ``verdict:count``
                    # token — mirrors the ``reconciled=`` convention above.
                    # Rendered only when at least one hinted candidate was
                    # seen this run, so a run that never hits the
                    # person-registry consult has an unchanged summary line.
                    **(
                        {
                            "person_hints": ",".join(
                                f"{verdict}:{count}"
                                for verdict, count in sorted(
                                    ctx.total_person_hint_verdicts.items()
                                )
                            )
                        }
                        if ctx.total_person_hint_verdicts
                        else {}
                    ),
                    # athenaeum#1171: tier-3 create responses whose leading
                    # first-person planning preamble was stripped (substantive
                    # content survived) or rejected (the response was ENTIRELY
                    # preamble). Read directly off ``ctx.usage`` — the same
                    # shared TokenUsage instance accumulates these across both
                    # the synchronous and Batch API create paths (see
                    # ``tiers.tier3_entity_from_text``), so no separate
                    # ``ctx.total_*`` accumulator is needed. Rendered only when
                    # non-zero, matching the degraded/truncated convention.
                    **(
                        {"preamble_stripped": ctx.usage.preamble_stripped}
                        if ctx.usage.preamble_stripped
                        else {}
                    ),
                    **(
                        {"preamble_rejected": ctx.usage.preamble_rejected}
                        if ctx.usage.preamble_rejected
                        else {}
                    ),
                    # athenaeum#1463: Tier-3 merge decisions — a response that
                    # said "this observation adds no new claim" (body left
                    # otherwise unchanged, only the source citation added)
                    # vs. one that resulted in an actual body rewrite. Same
                    # ``ctx.usage``-direct convention as
                    # preamble_stripped/preamble_rejected immediately above:
                    # both counters accumulate across the synchronous AND
                    # Batch API merge paths (patch-mode and full-echo alike),
                    # so no separate ``ctx.total_*`` accumulator is needed.
                    # Rendered only when non-zero, matching the
                    # degraded/truncated convention.
                    **(
                        {"citation_only_merges": ctx.usage.citation_only_merges}
                        if ctx.usage.citation_only_merges
                        else {}
                    ),
                    **(
                        {"full_merges": ctx.usage.full_merges}
                        if ctx.usage.full_merges
                        else {}
                    ),
                    # athenaeum#2739: full-echo replies with no usable body.
                    **(
                        {"malformed_merges": ctx.usage.malformed_merges}
                        if ctx.usage.malformed_merges
                        else {}
                    ),
                    # athenaeum#4227: merge escalations queued without both quotes.
                    **(
                        {"unverified_escalations": ctx.usage.unverified_escalations}
                        if ctx.usage.unverified_escalations
                        else {}
                    ),
                    # athenaeum#1196: NEW entity writes the write-boundary type guard
                    # refused (type outside declared ∪ KNOWN_TYPES). Only
                    # rendered when non-zero, mirroring degraded/truncated —
                    # an operator sees "type_rejected=N" without grepping the
                    # guard's own WARNING lines or reading
                    # wiki_root/_type_rejected.jsonl directly.
                    **(
                        {"type_rejected": ctx.total_type_rejected}
                        if ctx.total_type_rejected
                        else {}
                    ),
                    # issue athenaeum#1416: Tier-3 writes (create or merge) the
                    # write-boundary field-constraint guard refused this run
                    # (a declared operator field constraint was violated).
                    # Only rendered when non-zero, mirroring type_rejected
                    # immediately above -- a deployment with no declared
                    # field-constraints.md never sees this key at all (the
                    # sync-path counter is always 0, so the batch-path
                    # counter this run summary does not separately track
                    # stays consistent with a clean run's summary shape).
                    **(
                        {
                            "field_constraint_rejected": (
                                ctx.total_field_constraint_rejected
                            )
                        }
                        if ctx.total_field_constraint_rejected
                        else {}
                    ),
                    # Issue athenaeum#1948: correspondent addresses recorded on
                    # the contacts surface this run. Only rendered when
                    # non-zero, mirroring field_constraint_rejected above --
                    # a run that compiled no conversation-summary note never
                    # sees this key, so a clean run's summary shape is
                    # unchanged.
                    **(
                        {"correspondent_contacts": ctx.total_correspondent_contacts}
                        if ctx.total_correspondent_contacts
                        else {}
                    ),
                    # Issue athenaeum#1949: misrouted merge writes refused this
                    # run. Only rendered when non-zero, so a clean run's
                    # summary shape is unchanged.
                    **(
                        {"misrouted_prevented": ctx.total_misrouted_prevented}
                        if ctx.total_misrouted_prevented
                        else {}
                    ),
                    # athenaeum#663: files skipped/surfaced as stuck this run. Only
                    # rendered when non-zero, so a clean run's summary line is
                    # unchanged, but a permanent no-progress loop shows "stuck=N".
                    **({"stuck": len(ctx.stuck_files)} if ctx.stuck_files else {}),
                    # athenaeum#898: files QUARANTINED this run (moved out of the
                    # discovery set after crossing the consecutive bound-violation
                    # threshold). Only rendered when non-zero, mirroring "stuck=N".
                    **(
                        {"quarantined": len(ctx.quarantined_files)}
                        if ctx.quarantined_files
                        else {}
                    ),
                    # athenaeum#1185: files skipped THIS run because they are still
                    # within their exponential backoff window (already failed at
                    # least once, not yet stuck). Only rendered when non-zero,
                    # mirroring "stuck=N"/"quarantined=N" above.
                    **(
                        {"backoff_skipped": len(ctx.backoff_skipped_files)}
                        if ctx.backoff_skipped_files
                        else {}
                    ),
                    # athenaeum#669: the entity phase yielded its window share (athenaeum#440).
                    # Rendered only when it happened, so a clean run's summary
                    # line is unchanged, but a consumer sees the yield alongside
                    # the existing degraded/truncated/stuck flags.
                    **(
                        {"entity_budget_tripped": True}
                        if ctx.entity_budget_tripped
                        else {}
                    ),
                },
            )
        )


def _stamp_unclassified_claim_kinds(
    auto_memory_files: list[AutoMemoryFile],
    client: Any,
    config: dict[str, object] | None,
    usage: TokenUsage | None,
    *,
    store: _storage.StorageFacade | None = None,
    location: str | None = None,
) -> None:
    """Stamp ``claim_kind:`` onto each not-yet-classified auto-memory file (athenaeum#742).

    Wires :func:`athenaeum.claim_kind.stamp_claim_kind` into the nightly
    intake path: the single natural point where the run already holds a live
    ``classify``-knob client (``ctx.classify_client``, issue athenaeum#841 — same
    client the C4 contradiction detector uses, since both serve the
    ``classify`` knob) AND iterates every raw auto-memory file exactly
    once per run. Called from :func:`_run_auto_memory_phase` right after C1
    discovery and BEFORE the C2 cluster pass, so a freshly-stamped
    ``claim_kind`` is visible to clustering, C3 merge, and (via
    :func:`athenaeum.resolutions._stance_attribution_verdict`) the C4
    resolver in the SAME run it was stamped.

    ``stamp_claim_kind`` is itself idempotent and fail-open (see
    ``claim_kind.py``): a file that already carries a valid ``claim_kind:``
    is skipped with NO LLM call (an author-supplied value is never
    overwritten), and a classification failure leaves the file unstamped
    rather than raising. This wrapper additionally short-circuits on
    ``am.claim_kind`` (already populated by :func:`discover_auto_memory_files`
    from the on-disk frontmatter) so an already-classified file costs not
    even a frontmatter re-read.

    On a successful stamp, updates ``am.claim_kind`` on the (mutable)
    in-memory :class:`AutoMemoryFile` record directly — cheaper than
    re-running discovery, and the in-memory record is what clustering/merge/
    resolution consume for the rest of this run.

    No-op when ``client`` is ``None`` (dry-run / keyless run) or the list is
    empty. Never raises: a per-file stamp failure is logged by
    ``stamp_claim_kind`` itself and simply leaves that file unclassified.
    ``getattr(am, "claim_kind"/"path", ...)`` (rather than direct attribute
    access) tolerates the ``SimpleNamespace(origin_scope=...)`` doubles
    several pre-existing budget/deadline tests substitute for
    ``discover_auto_memory_files`` — those tests exercise unrelated run-loop
    machinery and never intended to opt into claim_kind stamping; a bare
    double is treated the same as an already-classified/unpathed record
    (skipped, no call, no crash).
    """
    if client is None or not auto_memory_files:
        return
    # Lazy import (issue athenaeum#742 AC): keeps the claim_kind classifier — and the
    # athenaeum.llm_schemas / pydantic weight it pulls in via observe_claim_kind
    # — off every import path that does not reach this run-loop phase,
    # matching the deferred-import pattern already used for
    # athenaeum.batch.process_batch_run just above in this module. In
    # particular this must NEVER be imported at athenaeum.librarian module
    # scope, since librarian is reachable (indirectly) from CLI startup.
    from athenaeum.claim_kind import stamp_claim_kind
    from athenaeum.store_decisions import open_store_scope

    stamped = 0
    with contextlib.ExitStack() as scope:
        # The stamps are gated by the open store of the wiki's parent (athenaeum#3861).
        # With no wiki root there is no store to name and the pass runs as it did.
        if store is not None:
            try:
                # Inside the guard: a value the store-argument seam refuses is
                # reported like a store that cannot be opened (athenaeum#3917).
                wiki_root = _root_arg(store, "wiki_root", location=location)
                scope.enter_context(open_store_scope(wiki_root.parent, config))
            except Exception as exc:  # noqa: BLE001 - this pass never raises
                log.warning("claim_kind: the store could not be opened (%s); nothing stamped", exc)
                return
        for am in auto_memory_files:
            if getattr(am, "claim_kind", ""):
                continue
            path = getattr(am, "path", None)
            if path is None:
                continue
            try:
                kind = stamp_claim_kind(path, client, config=config, usage=usage)
            except (_storage.AccessDenied, _storage_local.LocalRefusal) as exc:
                log.warning("claim_kind: the store refused the stamp on %s (%s)", path, exc)
                continue
            if kind:
                am.claim_kind = kind
                stamped += 1
    if stamped:
        log.info(
            "claim_kind: stamped %d previously-unclassified auto-memory file(s)",
            stamped,
        )


def _stamp_unbucketed_auto_memory(
    auto_memory_files: list[AutoMemoryFile],
    client: Any,
    config: dict[str, object] | None,
    usage: TokenUsage | None,
    *,
    store: _storage.StorageFacade | None = None,
    location: str | None = None,
) -> None:
    """Stamp ``bucket:`` onto each not-yet-bucketed auto-memory file (athenaeum#1837).

    Structural mirror of :func:`_stamp_unclassified_claim_kinds` directly
    above, and deliberately a SECOND pass rather than a widened first one:
    :func:`athenaeum.claim_kind.stamp_claim_kind` short-circuits on a file that
    already carries ``claim_kind:``, and memory files written per the
    operator's conventions already carry it — so folding decay into that
    prompt would skip exactly the files that need buckets. Two prompts, two
    independent idempotence gates.

    Runs from :func:`_run_auto_memory_phase` right AFTER the claim_kind stamp
    and still before the C2 cluster pass, so a freshly-stamped ``bucket`` is
    visible to clustering and the C3 compile in the SAME run it was stamped —
    which is the whole point, since intake already reads ``bucket``
    (``intake.py``'s ``parse_bucket(meta_for_markers)``) and, before this
    function existed, nothing ever wrote it.

    ``stamp_decay_bucket`` is itself idempotent and fail-open (see
    ``decay_bucket.py``): a file that already carries a valid ``bucket:`` is
    skipped with NO LLM call (an author-supplied value is never overwritten),
    and a classification failure leaves the file unstamped rather than raising
    — and never falls back to ``durable``, because the stamp is permanent and
    ``durable`` is already indistinguishable from unset for the sweep. This
    wrapper additionally short-circuits on ``am.bucket`` (already populated by
    :func:`discover_auto_memory_files` from the on-disk frontmatter) so an
    already-bucketed file costs not even a frontmatter re-read.

    On a successful stamp, updates ``am.bucket`` on the (mutable) in-memory
    :class:`AutoMemoryFile` record directly — cheaper than re-running
    discovery, and the in-memory record is what the rest of this run consumes.

    No-op when ``client`` is ``None`` (dry-run / keyless run) or the list is
    empty. Never raises: a per-file stamp failure is logged by
    ``stamp_decay_bucket`` itself and simply leaves that file unbucketed.
    ``getattr(am, "bucket"/"path", ...)`` (rather than direct attribute
    access) tolerates the ``SimpleNamespace(origin_scope=...)`` doubles
    several pre-existing budget/deadline tests substitute for
    ``discover_auto_memory_files`` — those tests exercise unrelated run-loop
    machinery and never intended to opt into bucket stamping; a bare double is
    treated the same as an already-bucketed/unpathed record (skipped, no call,
    no crash).
    """
    if client is None or not auto_memory_files:
        return
    # Lazy import (issue athenaeum#1837 AC): keeps the decay_bucket classifier —
    # and the athenaeum.llm_schemas / pydantic weight it pulls in via
    # observe_decay_bucket — off every import path that does not reach this
    # run-loop phase, exactly as the claim_kind sibling above does. In
    # particular this must NEVER be imported at athenaeum.librarian module
    # scope, since librarian is reachable (indirectly) from CLI startup and
    # from the ~3s recall hot path.
    from athenaeum.decay_bucket import stamp_decay_bucket
    from athenaeum.store_decisions import open_store_scope

    stamped = 0
    with contextlib.ExitStack() as scope:
        # The stamps are gated by the open store of the wiki's parent (athenaeum#3861).
        # With no wiki root there is no store to name and the pass runs as it did.
        if store is not None:
            try:
                # Inside the guard: a value the store-argument seam refuses is
                # reported like a store that cannot be opened (athenaeum#3917).
                wiki_root = _root_arg(store, "wiki_root", location=location)
                scope.enter_context(open_store_scope(wiki_root.parent, config))
            except Exception as exc:  # noqa: BLE001 - this pass never raises
                log.warning(
                    "decay_bucket: the store could not be opened (%s); nothing stamped", exc
                )
                return
        for am in auto_memory_files:
            if getattr(am, "bucket", ""):
                continue
            path = getattr(am, "path", None)
            if path is None:
                continue
            try:
                bucket = stamp_decay_bucket(path, client, config=config, usage=usage)
            except (_storage.AccessDenied, _storage_local.LocalRefusal) as exc:
                log.warning("decay_bucket: the store refused the stamp on %s (%s)", path, exc)
                continue
            if bucket:
                am.bucket = bucket
                stamped += 1
    if stamped:
        log.info(
            "decay_bucket: stamped %d previously-unbucketed auto-memory file(s)",
            stamped,
        )


def _bridge_owner_memories(
    ctx: RunContext, auto_memory_files: list[AutoMemoryFile]
) -> int:
    """Run the athenaeum#2690 owner-note bridge; return notes bridged this run.

    Builds the entity index and person registry only when an owner is
    configured and the type list is non-empty, so a run without an owner pays
    nothing. Never raises: a failure is logged and the run continues.
    """
    if not resolve_owner_bridge_memory_types(ctx.config) or owner_uid_from_config(
        ctx.config
    ) is None:
        return 0
    try:
        # athenaeum#3919: the knowledge root's store, when the run's raw folder is its own.
        if _raw_folder(ctx) is not None or Path(ctx.raw_root) != Path(ctx.knowledge_root) / "raw":
            raise ValueError("the raw folder is not <knowledge root>/raw; no store names it")
        raw_store = _knowledge_store(ctx)
        _bridge_wiki = _wiki_res(ctx)
        return bridge_owner_memories(
            auto_memory_files,
            config=ctx.config,
            store=raw_store,
            index=load_entity_index(
                _bridge_wiki.store,
                resolve_locator_surfaces(ctx.knowledge_root, ctx.config),
                reader=ctx.content_reader(),
                location=_bridge_wiki.location,
            ),
            person_registry=PersonRegistry(
                resolve_person_registry_root(ctx.knowledge_root, ctx.config)
            ),
        )
    except Exception as exc:  # noqa: BLE001 — the bridge must not break the run
        log.warning("owner bridge failed (non-fatal): %s", exc)
        return 0


def _write_transcript_receipts(
    ctx: RunContext, auto_memory_files: list[AutoMemoryFile]
) -> None:
    """The athenaeum#753 transcript-receipt writer call, instrumented (athenaeum#2129).

    One-line delegation to
    :func:`athenaeum.transcript_receipts.write_receipts_for_files` (which
    owns the ``librarian.transcript_receipts_enabled`` flag check itself —
    see its docstring for why the check lives there and not here), plus the
    two things athenaeum#2129 adds:

    * ONE ``INFO`` line carrying the writer's counts on every run that
      reaches the writer with the flag ON — **including when every count is
      zero**. The pre-athenaeum#2129 call site logged only a non-zero
      processed count, so the 2026-10-24/25 nightlies that processed nothing
      with the flag on left no record at all, and "the writer found nothing"
      was indistinguishable from "the flag is off".
    * A ``"transcript-receipts"`` :attr:`RunContext.run_profile` entry
      carrying the same counts (plus ``reason``), which flows automatically
      into both :func:`_render_run_summary` and
      :func:`athenaeum.run_summary_log.build_run_summary_ledger_record`
      (``record["phases"]["transcript-receipts"]``), same as every other
      phase's entry — that is the durable readout athenaeum#2048 AC4 asks for.

    Three paths write NOTHING — no log line, no profile entry — leaving the
    run summary byte-identical to a pre-athenaeum#2129 one: ``ctx.dry_run``, no
    caller-held lock, and the flag off (``ReceiptsRunStats.flag_off``). The
    flag-off case is deliberately silent rather than reported as a disabled
    phase: this writer is an opt-in advisor that is off by default, so a
    ``{"reason": "disabled"}`` entry would appear in every default run's
    summary and ledger record.

    Best-effort, like every other observability block in this module: the
    pre-existing non-fatal ``WARNING`` stays, and a raising writer records
    ``reason: failed`` rather than reading as a clean zero.
    """
    if ctx.dry_run or ctx.lock is None:
        return
    _start = time.monotonic()
    try:
        from athenaeum.config import ReceiptSealerConfigError
        from athenaeum.receipt_sealers import select_sealer
        from athenaeum.transcript_receipts import write_receipts_for_files

        # issue athenaeum#2039: WHICH sealer is a config decision, resolved
        # here (the one call site) rather than inside the ledger module —
        # `transcript_receipts` owns the seam and deliberately not the
        # selection. The default resolves to `NoopSealer`, so this is
        # behaviour-neutral until `librarian.receipt_sealer` says otherwise,
        # and with `signing` set but no credential reachable the sealer
        # itself degrades to noop with one warning (never a blocked intake).
        #
        # A MISCONFIGURED sealer is the one case that writes no receipt at
        # all this run, and it gets its own reason rather than the generic
        # `failed` below (Seer review on PR athenaeum#2137): without that,
        # a typo in a security knob reads in the run summary exactly like a
        # transient writer error, and the operator has no reason to look at
        # their config. Not raising is deliberate — an advisor phase must
        # never break the run — but it must be unmistakable in the ledger.
        try:
            sealer = select_sealer(ctx.config)
        except ReceiptSealerConfigError as exc:
            log.error(
                "transcript-receipts: librarian.receipt_sealer / "
                "librarian.receipt_signing is invalid, so NO receipts were "
                "written this run: %s",
                exc,
            )
            ctx.run_profile.append(
                (
                    "transcript-receipts",
                    time.monotonic() - _start,
                    {"reason": "sealer-config-invalid"},
                )
            )
            return
        _receipts_res = _wiki_res(ctx)
        stats = write_receipts_for_files(
            _receipts_res.store,
            auto_memory_files,
            location=_receipts_res.location,
            config=ctx.config,
            projects_root=ctx.projects_root,
            lock=ctx.lock,
            sealer=sealer,
        )
        if stats.flag_off:
            return
        log.info(
            "transcript receipts: processed %d receipt(s) from %d auto-memory "
            "file(s) (%d with an origin session; skipped %d no_origin, "
            "%d transcript_missing, %d not_classified)",
            stats.receipts_processed,
            stats.files_seen,
            stats.files_with_origin,
            stats.skipped_no_origin,
            stats.skipped_transcript_missing,
            stats.skipped_not_classified,
        )
        _fields: dict[str, Any] = {"reason": "completed", **stats.as_profile_fields()}
    except Exception as exc:  # noqa: BLE001 — advisor must never break a run
        log.warning("transcript-receipts writer failed (non-fatal): %s", exc)
        _fields = {"reason": "failed"}
    ctx.run_profile.append(("transcript-receipts", time.monotonic() - _start, _fields))


def _run_auto_memory_phase(ctx: RunContext) -> int | None:
    """The auto-memory block: C1 discover + C2 cluster / C3 merge / C4
    detect, the post-compile deadline check, retire, and athenaeum#188 reresolve.
    Issue athenaeum#461/#463/#396/#261/#188 seam.

    Gated on ``not ctx.deadline_tripped`` by the caller — if the entity loop
    already tripped the wall-clock deadline, this phase must not run at all
    (mirrors the original inline ``if not deadline_tripped:`` guard).

    Returns a nonzero exit code (via ``ctx.stop_on_deadline`` on a
    mid-compile deadline trip) to short-circuit ``run()``, or ``None`` to
    continue. Mutates ``ctx.merged_entries`` for the caller's cluster_only
    early return check (cluster_only never reaches merged_entries use) and
    reads it isn't needed there — retire below is the only consumer.
    """
    # C1 + C2: auto-memory discovery followed by the C2 cluster pass.
    # Clustering must run BEFORE any tier routing so that downstream C3
    # merge has a fresh grouping to consume. Scope identity is preserved
    # on each record so the tier pipeline and the cluster pass both see
    # the same routing key.
    auto_memory_files = discover_auto_memory_files(
        _knowledge_store(ctx),
        config=ctx.config,
        projects_root=ctx.projects_root,  # issue athenaeum#1452
        lock=ctx.lock,  # issue athenaeum#2038: persist a recovered origin session
        staged_import=ctx.staged_import,  # issue athenaeum#2736
        reader=ctx.content_reader(),
    )
    if not auto_memory_files:
        if ctx.out_run_stats is not None and not ctx.dry_run:
            ctx.out_run_stats["auto_memory_compiled"] = {}
        return None

    # Issue athenaeum#968 part 2: the never-ingest class gate. A no-op (returns
    # every file unchanged) unless the authority manifest declares at least
    # one ``never_ingest_classes`` entry -- dark by default. A refused file
    # is excluded from THIS run's compilation and ledgered
    # (``_never_ingest_refusals.jsonl``); it is never deleted from disk (see
    # ``athenaeum.never_ingest``'s module docstring).
    manifest = load_authority_manifest(
        resolve_authority_manifest_path(ctx.knowledge_root, ctx.config)
    )
    auto_memory_files, never_ingest_refusals = filter_never_ingest(
        auto_memory_files,
        manifest,
        cache_dir=_resolve_cache_dir(None),
        dry_run=ctx.dry_run,
    )
    # Issue athenaeum#2644: the relevance-policy gate, beside the never-ingest
    # gate. Same deterministic decision as process_one/process_batch_run. A
    # covered file is excluded from THIS run's compilation and ledgered as a
    # drop; like never-ingest it is NEVER deleted (these files belong to the
    # host tool) and is simply re-evaluated next run. Invalid policy raises.
    _policy_wiki = _wiki_res(ctx)
    relevance_policy = load_relevance_policy(
        _policy_wiki.store, location=_policy_wiki.location
    )
    if relevance_policy.rules:
        auto_memory_files, _relevance_refused = filter_relevance_never(
            auto_memory_files, relevance_policy
        )
        # Issue athenaeum#3560: a ``never`` rule on a content class needs the
        # note classified; an auto-memory note never reaches the post-classify
        # gate, so ask for its class here. No-op without such a rule, and
        # without a classify client (dry-run / keyless).
        if not ctx.dry_run and ctx.classify_client is not None:
            auto_memory_files, _class_refused = gate_auto_memory_classes(
                auto_memory_files,
                relevance_policy,
                client=ctx.classify_client,
                usage=ctx.usage,
                config=ctx.config,
                cache_dir=_resolve_cache_dir(None),
            )
            _relevance_refused = [*_relevance_refused, *_class_refused]
        if _relevance_refused:
            log.info(
                "relevance-policy: dropped %d auto-memory file(s) this run",
                len(_relevance_refused),
            )
            if not ctx.dry_run and resolve_drop_log(ctx.config):
                for _am, _gate in _relevance_refused:
                    drops_mod.record_drop(
                        _storage.facade_for(ctx.knowledge_root, ctx.config),
                        raw_ref=f"auto-memory/{_am.origin_scope}/{_am.path.name}",
                        content="\n".join(d.excerpt for d in _gate.drops),
                        stage=drops_mod.DROP_STAGE_OTHER,
                        reason=_gate.reason,
                        run_id=run_id_var.get(),
                        now=ctx.now,
                    )
                    ctx.total_drops += 1
    ctx.never_ingest_summary = {
        "refused": len(never_ingest_refusals),
        "by_class": {
            slug: sum(1 for r in never_ingest_refusals if r.class_slug == slug)
            for slug in sorted({r.class_slug for r in never_ingest_refusals})
        },
    }
    if never_ingest_refusals:
        log.info(
            "never-ingest: refused %d auto-memory file(s) this run: %s",
            len(never_ingest_refusals),
            ctx.never_ingest_summary["by_class"],
        )
    if not auto_memory_files:
        if ctx.out_run_stats is not None and not ctx.dry_run:
            ctx.out_run_stats["auto_memory_compiled"] = {}
        return None

    # Issue athenaeum#753: durable transcript-receipt ledger. OFF by default
    # (``librarian.transcript_receipts_enabled``) — with the flag off, or
    # with no caller-held lock (e.g. ``--dry-run``), this block does not run
    # at all and the rest of this phase is byte-identical to before this
    # issue existed. Reuses the SAME lock the CLI caller already holds
    # around this whole run (mirrors the athenaeum#712 verdict-ledger
    # advisor's gating immediately above its own call sites) — never
    # acquires a second one. Writes one no-plaintext receipt per memory with
    # a resolvable origin session and a present transcript; a memory whose
    # transcript has already rolled off or that declares no origin at all
    # yields no receipt. Best-effort: never breaks a run.
    # Issue athenaeum#2129: counts are logged and summarised on EVERY run
    # that reaches the writer, including an all-zero one — see
    # ``_write_transcript_receipts``.
    _write_transcript_receipts(ctx, auto_memory_files)

    by_scope: dict[str, int] = {}
    for am in auto_memory_files:
        by_scope[am.origin_scope] = by_scope.get(am.origin_scope, 0) + 1
    log.info(
        "Discovered %d auto-memory file(s) across %d scope(s)",
        len(auto_memory_files),
        len(by_scope),
    )
    if ctx.dry_run:
        for scope, count in sorted(by_scope.items()):
            log.info("  [DRY RUN] auto-memory scope %s: %d file(s)", scope, count)
    else:
        # Issue athenaeum#742: stamp claim_kind on every not-yet-classified member
        # BEFORE clustering, so the freshly-stamped kind is visible to C2/C3
        # and to the C4 resolver's opinion-attribution short-circuit
        # (resolutions._stance_attribution_verdict) in this SAME run. No-op
        # (no LLM call, no write) when the run has no client (dry-run/keyless)
        # — mirrors every other LLM-bearing step in this phase, which is
        # already skipped above for dry-run.
        # The wiki is resolved here, so a wiki that names no usable store is reported as
        # each pass reported a store it could not open: these passes never raise.
        stamp_wiki: "_storage.Resolved | None" = None
        try:
            stamp_wiki = _wiki_res(ctx)
        except Exception as exc:  # noqa: BLE001 - the stamp passes never raise
            if ctx.classify_client is not None and auto_memory_files:
                for stamp_pass in ("claim_kind", "decay_bucket"):
                    log.warning(
                        "%s: the store could not be opened (%s); nothing stamped",
                        stamp_pass,
                        exc,
                    )
        if stamp_wiki is not None:
            _stamp_unclassified_claim_kinds(
                auto_memory_files,
                ctx.classify_client,
                ctx.config,
                ctx.usage,
                store=stamp_wiki.store,
                location=stamp_wiki.location,
            )
            # Issue athenaeum#1837: then stamp the decay ``bucket`` on every
            # not-yet-bucketed member, on the SAME classify-knob client. A second
            # pass rather than a widened first one, because stamp_claim_kind
            # skips files that already declare claim_kind: — which is most of
            # them — and those are exactly the files that need a bucket. Also
            # a no-op with no LLM call when the run has no client.
            _stamp_unbucketed_auto_memory(
                auto_memory_files,
                ctx.classify_client,
                ctx.config,
                ctx.usage,
                store=stamp_wiki.store,
                location=stamp_wiki.location,
            )
        # Issue athenaeum#2690: bridge author-typed owner notes (default
        # ``owner.bridge_memory_types: ["user"]``, ``feedback`` excluded since
        # those are standing assistant instructions that would flood the owner
        # page's Preferences) into the entity tier, once per content. Pure
        # deterministic code: NO model call here. The entity loop's tier-2/3
        # calls on the derived note run on a LATER run, inside ``max_api_calls``.
        # Non-dry only (this branch), inert without a resolvable owner.
        ctx.owner_bridged = _bridge_owner_memories(ctx, auto_memory_files)

    # Issue athenaeum#463 (slice D of athenaeum#460): the nightly run's own delta
    # baseline. A caller that already threads an explicit
    # ``changed_paths`` (ingest / session_end, issue athenaeum#370 PR2) is left
    # untouched — this only computes a baseline when the run wasn't
    # already given one, so every existing caller's behaviour is
    # unaffected. ``full_compile_due`` gates the live-client delta
    # path (see :func:`_compile_auto_memory`); ``run_changed_paths``
    # is threaded through instead of the raw ``changed_paths`` arg so
    # the manifest-stamp write below can tell whether THIS run
    # computed its own baseline.
    run_changed_paths = ctx.changed_paths
    full_compile_due = ctx.full_compile
    auto_memory_manifest_path = _resolve_cache_dir(None) / AUTO_MEMORY_MANIFEST_NAME
    full_compile_stamp_path = _resolve_cache_dir(None) / FULL_COMPILE_STAMP_NAME
    run_now = ctx.now if ctx.now is not None else datetime.now(timezone.utc)
    if not ctx.dry_run and not ctx.cluster_only and ctx.changed_paths is None:
        try:
            run_changed_paths = _auto_memory_changed_paths(
                auto_memory_files, _knowledge_store(ctx), auto_memory_manifest_path
            )
        except Exception as exc:  # noqa: BLE001 — stamp read must not break the run
            log.warning(
                "auto-memory delta baseline read failed (non-fatal, "
                "falling back to whole-corpus): %s",
                exc,
            )
            run_changed_paths = None
        if not full_compile_due:
            try:
                full_compile_every_days = resolve_full_compile_every_days(ctx.config)
                stamp = _load_full_compile_stamp(full_compile_stamp_path)
                if stamp is None:
                    full_compile_due = True
                else:
                    stamp_at = datetime.strptime(
                        stamp["at"], "%Y-%m-%dT%H:%M:%SZ"
                    ).replace(tzinfo=timezone.utc)
                    age_days = (run_now - stamp_at).total_seconds() / 86400.0
                    full_compile_due = age_days >= full_compile_every_days
            except Exception as exc:  # noqa: BLE001 — must not break the run
                log.warning(
                    "full-compile stamp read failed (non-fatal, forcing "
                    "whole-corpus reconciliation this run): %s",
                    exc,
                )
                full_compile_due = True

    # C2 + C3: cluster and merge. Issue athenaeum#370 PR2 threads the
    # optional ``changed_paths`` delta through this one call — see
    # :func:`_compile_auto_memory` for the delta-eligibility gate (issue
    # athenaeum#463 cadence contract), the cluster pass, the F6 slug-collision guard,
    # and the merge. Issue athenaeum#396: ``deadline`` is threaded into the merge
    # pass's per-cluster loops (the athenaeum#396 wedge site); a trip there raises
    # RunDeadlineExceeded, caught here.
    _delta_taken_out: dict[str, bool] = {}
    _merge_stats: dict = {}  # issue athenaeum#464
    _embedder_counts: dict[str, int] = {}  # issue athenaeum#1279
    _auto_memory_start = time.monotonic()  # issue athenaeum#464
    # athenaeum#4159: what `ingest` may stamp, hashed after the passes above
    # have rewritten frontmatter and before the retire pass removes files.
    compiled_snapshot = None
    if ctx.out_run_stats is not None and not ctx.dry_run:
        try:
            compiled_snapshot = _auto_memory_hash_snapshot(
                auto_memory_files, _knowledge_store(ctx)
            )
        except Exception as exc:  # noqa: BLE001 — stamp input must not break the run
            log.warning("auto-memory hash snapshot failed (non-fatal): %s", exc)
    try:
        ctx.merged_entries = _compile_auto_memory(
            auto_memory_files,
            _knowledge_store(ctx),
            config=ctx.config,
            dry_run=ctx.dry_run,
            # Issue athenaeum#1256: C4 is retired, so only the ``classify``
            # knob's client is still relevant here, and only to pick the delta
            # posture — the C3 merge itself makes no LLM call.
            client=ctx.classify_client,
            changed_paths=run_changed_paths,
            deadline=ctx.run_deadline,
            full_compile_due=full_compile_due,  # issue athenaeum#463
            out_delta_taken=_delta_taken_out,  # issue athenaeum#463
            out_merge_stats=_merge_stats,  # issue athenaeum#464
            out_embedder_counts=_embedder_counts,  # issue athenaeum#1279
        )
    except RunDeadlineExceeded as exc:
        # Issue athenaeum#464: record the auto-memory phase's partial elapsed
        # time (and whatever detector/resolver counts landed in
        # ``_merge_stats`` before the trip — usually none, since the
        # merge call raised, but this stays correct either way)
        # before the deadline-stop path emits the summary. The C2 cluster
        # pass (and therefore ``_embedder_counts``) always runs BEFORE the C3
        # merge, so a deadline trip here still reports real embedder counts,
        # not zeros (issue athenaeum#1279).
        ctx.run_profile.append(
            (
                "auto-memory",
                time.monotonic() - _auto_memory_start,
                {
                    # Issue athenaeum#1679 (§3.10): dual-sourced with the
                    # comparator-domain wiki-dedup counts -- see
                    # _comparator_dual_source's docstring.
                    "detector_haiku": _comparator_dual_source(ctx, "gate2_calls"),
                    # Issue athenaeum#1256: the C4 resolver/similarity-sweep sources
                    # were retired and no comparator analog exists (see the
                    # "No 'resolver_opus' analog" comment on
                    # ``wiki_dedup_comparator_summary`` above) -- keep the key for
                    # run-summary format stability, emit a literal 0.
                    "resolver_opus": 0,
                    "sweep_pairs": 0,
                    "clusters_merged": _merge_stats.get("entries_merged", 0),
                    **_erasure_refused_field(_merge_stats),
                    "escalations": _comparator_dual_source(ctx, "escalations"),
                    # Issue athenaeum#1279: per-file embedder provenance this run's
                    # C2 cluster pass resolved — see
                    # ``clusters.cluster_auto_memory_files``'s
                    # ``out_embedder_counts`` docstring. Always rendered
                    # (defaulting to 0), mirroring every other field above.
                    "embed_chromadb": _embedder_counts.get(
                        EMBEDDER_CHROMADB_DEFAULT, 0
                    ),
                    "embed_fallback": _embedder_counts.get(
                        EMBEDDER_FALLBACK_HASHING, 0
                    ),
                    "owner_bridged": ctx.owner_bridged,  # issue athenaeum#2690
                    "reason": "deadline",  # issue athenaeum#1102 AC1
                },
            )
        )
        return ctx.stop_on_deadline(exc.phase)
    if compiled_snapshot is not None and ctx.out_run_stats is not None:
        ctx.out_run_stats["auto_memory_compiled"] = compiled_snapshot
    ctx.run_profile.append(
        (
            "auto-memory",
            time.monotonic() - _auto_memory_start,
            {
                # Issue athenaeum#1679 (§3.10): dual-sourced with the
                # comparator-domain wiki-dedup counts -- see
                # _comparator_dual_source's docstring.
                "detector_haiku": _comparator_dual_source(ctx, "gate2_calls"),
                # Issue athenaeum#1256: the C4 resolver/similarity-sweep sources
                # were retired and no comparator analog exists (see the
                # "No 'resolver_opus' analog" comment on
                # ``wiki_dedup_comparator_summary`` above) -- keep the key for
                # run-summary format stability, emit a literal 0.
                "resolver_opus": 0,
                "sweep_pairs": 0,
                "clusters_merged": _merge_stats.get("entries_merged", 0),
                **_erasure_refused_field(_merge_stats),
                "escalations": _comparator_dual_source(ctx, "escalations"),
                # Issue athenaeum#1279: per-file embedder provenance this run's C2
                # cluster pass resolved — see the deadline-trip branch above
                # for the full rationale.
                "embed_chromadb": _embedder_counts.get(EMBEDDER_CHROMADB_DEFAULT, 0),
                "embed_fallback": _embedder_counts.get(EMBEDDER_FALLBACK_HASHING, 0),
                # Issue athenaeum#2690: owner-page bridge count, rendered every run.
                "owner_bridged": ctx.owner_bridged,
                # Issue athenaeum#1256: ``_auto_memory_reason`` is now always
                # "completed" -- see that function's own docstring.
                "reason": _auto_memory_reason(_merge_stats),
            },
        )
    )

    # Issue athenaeum#463: on a successful (no deadline trip, not dry_run)
    # auto-memory compile that computed its OWN delta baseline (i.e.
    # not an ingest/session_end call that threads its own
    # ``changed_paths``), refresh the auto-memory manifest stamp so
    # the next nightly run's delta baseline is fresh. When the compile
    # that just ran was ACTUALLY whole-corpus (``out_delta_taken`` —
    # covers every path: an ineligible gate, ``full_compile_due``, and
    # any mid-flight fallback such as D1-D3/F6 that made
    # ``_compile_auto_memory`` fall back internally even though the
    # gate looked delta-eligible), also reset the full-compile cadence
    # stamp. A delta compile must NOT reset the full-compile stamp —
    # only a real whole-corpus pass resets the cadence clock.
    # Best-effort: a write failure never breaks the run (mirrors the
    # ingest manifest's tolerance).
    if not ctx.dry_run and not ctx.cluster_only and ctx.changed_paths is None:
        try:
            current_snapshot = _auto_memory_hash_snapshot(
                auto_memory_files, _knowledge_store(ctx)
            )
            _write_auto_memory_manifest(auto_memory_manifest_path, current_snapshot)
        except Exception as exc:  # noqa: BLE001 — stamp write must not break the run
            log.warning("auto-memory delta baseline write failed (non-fatal): %s", exc)
        if not _delta_taken_out.get("taken", False):
            try:
                _write_full_compile_stamp(
                    full_compile_stamp_path,
                    run_now,
                    _capture_head(ctx.knowledge_root),
                )
            except Exception as exc:  # noqa: BLE001 — must not break the run
                log.warning("full-compile stamp write failed (non-fatal): %s", exc)

    # Issue athenaeum#396: deadline check at the post-compile phase boundary,
    # before the retire + reresolve passes (both can commit / make
    # LLM calls).
    ctx.tick_heartbeat()  # issue athenaeum#526: progress into the retire/reresolve phase
    if ctx.deadline_exceeded():
        return ctx.stop_on_deadline("post-compile (before retire/reresolve)")

    # Issue athenaeum#261 (slice B of athenaeum#259): move-then-retire lifecycle. Runs
    # after merge + C4 detection. Non-contradictory raw is moved
    # into its wiki entry (origin-traced footnote) and git rm'd;
    # contradictory raw is held for human confirmation. Skipped for
    # the cluster_only diagnostic mode, when retire is disabled
    # (athenaeum#259 opt-out), and a no-op without a git repo.
    if ctx.retire and not ctx.cluster_only:
        _retire_start = time.monotonic()  # issue athenaeum#464
        _retire_report = _run_retire(
            ctx.merged_entries,
            _knowledge_store(ctx),
            config=ctx.config,
            dry_run=ctx.dry_run,
            projects_root=ctx.projects_root,
            live_session_guard=ctx.live_session_guard,
        )
        if _retire_report is not None and not ctx.dry_run:
            ctx.auto_memory_drained_count += len(_retire_report.moved)
        ctx.run_profile.append(
            (
                "retire",
                time.monotonic() - _retire_start,
                # Issue athenaeum#682: surface MEMORY.md pointer pruning in the
                # run-summary so a pruning event is visible in the same
                # greppable line as every other phase result.
                # Issue athenaeum#1728: same treatment for live-session-guard holds.
                {
                    "index_pruned": (
                        len(_retire_report.index_pruned) if _retire_report is not None else 0
                    ),
                    "held_live_session": (
                        len(_retire_report.held_live_session) if _retire_report is not None else 0
                    ),
                    "reason": "completed",  # issue athenaeum#1102 AC1
                },
            )
        )

    # Issue athenaeum#188: re-resolve open, proposal-less pending questions
    # so a prior cap-hit / offline escalation self-heals on this
    # (budgeted) run.
    if not ctx.dry_run:
        _reresolve_start = time.monotonic()  # issue athenaeum#464
        _reresolve_calls_before = ctx.usage.api_calls
        _run_reresolve_pass(
            _knowledge_store(ctx),
            config=ctx.config,
            client=ctx.resolve_client,
            usage=ctx.usage,
        )
        ctx.run_profile.append(
            (
                "reresolve",
                time.monotonic() - _reresolve_start,
                {
                    "calls": ctx.usage.api_calls - _reresolve_calls_before,
                    "reason": "completed",  # issue athenaeum#1102 AC1
                },
            )
        )
    return None


# ---------------------------------------------------------------------------
# Issue athenaeum#899: the zero-yield alarm. athenaeum#669 (closed) emits entity-share
# yield as run state and the fleet-level cap exemption is bounded,
# but neither answers the plain question a run-level detector needs to: did
# THIS run spend calls and commit nothing? See :mod:`athenaeum.zero_yield` for
# the persisted cross-run state (consecutive count + previous-run deferred
# set) this predicate reads and updates.
# ---------------------------------------------------------------------------


def _zero_yield_tripped(ctx: "RunContext", previous_deferred_refs: "list[str]") -> bool:
    """Evaluate the zero-yield predicate at finalize (issue athenaeum#899 AC 1).

    True exactly when all three hold:

    1. The run spent at least one LLM call, OR ATTEMPTED at least one
       (``ctx.usage.api_calls > 0 or ctx.usage.attempted_calls > 0`` — a run
       with nothing to do that made zero calls is idle, not wasteful).
       ``attempted_calls`` (issue athenaeum#1177) is checked alongside
       ``api_calls`` deliberately, not in its place: some call sites (the
       entity phase's tier2/tier3 pipeline, via ``tiers._timed_llm_call``)
       only ever bumped ``api_calls`` on a SUCCESSFUL response, so a run
       where every entity-phase call raised (e.g. credits exhausted,
       ``BadRequestError``) reported ``api_calls == 0`` — indistinguishable
       from a genuinely idle run, which is exactly what let this predicate
       stay untripped (and ``zero_yield_state.json``'s ``consecutive`` stay
       at 0) through a four-day all-failing incident. ``attempted_calls``
       is bumped before dispatch regardless of outcome, so it stays > 0 for
       that run even though ``api_calls`` does not.
    2. The run committed zero files (``ctx.files_processed_count == 0`` — the
       same figure the athenaeum#470 spend-ledger write and backlog-drain advisor
       already use as "files actually drained this run").
    3. The run made no progress against the PREVIOUS run's deferred set: no
       ref that was deferred last run left the deferred set this run. An
       idle run (nothing to defer, before or after) trivially satisfies this
       third condition too, but condition 1 already excludes it — an idle
       run makes no LLM calls and attempts none.
    """
    if ctx.usage.api_calls <= 0 and ctx.usage.attempted_calls <= 0:
        return False
    if ctx.files_processed_count != 0:
        return False
    # Issue athenaeum#1144: a run that submitted a batch and spilled it to a handle
    # at the wall-clock deadline committed zero files, but its calls are not
    # wasted — they are running server-side and a later run collects them.
    # That is the opposite of the "spent calls, produced nothing, made no
    # progress on the backlog" condition athenaeum#899 alarms on, so it is excluded
    # here rather than left to fire a false alarm every spilled night.
    if ctx.in_flight_refs:
        return False
    # athenaeum#4190: names stored by a cut fill are progress a later run uses.
    if ctx.name_fill_progress is not None:
        return False
    previously_deferred = set(previous_deferred_refs)
    currently_deferred = set(ctx.deferred_refs)
    resolved_since_last_run = previously_deferred - currently_deferred
    return not resolved_since_last_run


# ---------------------------------------------------------------------------
# Issue athenaeum#1135: the zero-progress REFUSAL. A monitoring session reported
# a run as healthy 190s after it had exited having compiled NOTHING because
# its spend budget was already exhausted BEFORE the entity loop claimed its
# first file -- every deterministic phase still ran, the run still commits
# (an empty commit is a no-op git-side), and the run-summary line still reads
# ``calls=0 created=0 ... files=0 reason=budget``, but the exit code was 0,
# indistinguishable from success. ``athenaeum drain`` already refuses loudly
# on the analogous "made ZERO progress" condition (``drain.py``'s
# "stopping loudly to avoid a spin"); this brings the plain ``athenaeum run``
# entry path up to the same standard.
#
# Deliberately COMPLEMENTARY to, not merged with, the athenaeum#899 zero-yield alarm
# (``_zero_yield_tripped`` above): zero-yield requires ``api_calls > 0`` (a
# run that made zero calls is idle, not wasteful) -- exactly the gap this
# predicate fills, since a budget-already-exhausted run trips the ceiling
# check BEFORE spending a single call this run (``calls=0``). Neither
# predicate's logic feeds the other; a budget refusal never flips the
# zero-yield alarm and vice versa.
# ---------------------------------------------------------------------------

#: The entity phase's ``reason=`` vocabulary (mirrors ``manifest_reason`` in
#: ``_run_entity_tier_phase``) that means "stopped early for a resource
#: reason", as opposed to ``"completed"`` (normal completion -- including a
#: completion that still has a non-nil ``reason``, e.g. the athenaeum#440
#: entity-share yield, so this predicate is keyed on the ACTUAL early-stop
#: values, never merely "reason is not None"). ``None`` (entity phase never
#: ran -- ``cluster_only``/``merge_only``) is likewise excluded.
_LIBRARIAN_EARLY_STOP_REASONS = frozenset(
    {"deadline", "entity-share", "budget", "spend-ceiling"}
)


def _librarian_run_refusal_tripped(ctx: "RunContext") -> bool:
    """True when this run stopped early for a resource reason AND committed nothing.

    Both conditions must hold:

    1. ``ctx.entity_exit_reason`` names an early stop (see
       ``_LIBRARIAN_EARLY_STOP_REASONS``) -- NOT ``"completed"`` and NOT
       ``None`` (entity phase skipped entirely).
    2. ``ctx.files_processed_count == 0`` -- the SAME run-level "files
       actually drained this run" figure the athenaeum#899 zero-yield alarm reads
       (see ``_zero_yield_tripped``), not a re-derivation.
    """
    return (
        ctx.entity_exit_reason in _LIBRARIAN_EARLY_STOP_REASONS
        and ctx.files_processed_count == 0
        # athenaeum#4190: a fill cut with its progress stored is not a refusal.
        and ctx.name_fill_progress is None
    )


def _format_budget_window_spend(ctx: "RunContext") -> str | None:
    """Render today's spend against the configured per-day cap (issue athenaeum#1135 AC2).

    Reuses :func:`athenaeum.spend.spend_today` and the SAME provider-path
    branch :func:`athenaeum.spend.ceiling_tripped` uses to pick dollars
    (metered API) vs. tokens (subscription) -- never a blended figure.
    Returns ``None`` when no per-day ceiling is configured for the run's
    path, so the marker line simply omits the ``spend=`` token rather than
    rendering a meaningless ``None/None``.

    Best-effort: wrapped in a blanket ``except`` so a reporting failure can
    NEVER break or slow the run it measures -- the same contract every other
    spend-ledger read in this module already honors (see
    ``spend.ceiling_tripped``'s own headroom-warning try/except).
    """
    try:
        from athenaeum.config import (
            resolve_spend_max_tokens_per_day,
            resolve_spend_max_usd_per_day,
        )

        is_subscription = (
            spend.ledger_provider(ctx.provider) == spend.PROVIDER_CLAUDE_CLI
        )
        ledger_path = spend.resolve_ledger_path(ctx.config)
        today = spend.spend_today(ledger_path, config=ctx.config)
        if is_subscription:
            token_cap = resolve_spend_max_tokens_per_day(ctx.config)
            if token_cap is None:
                return None
            return f"{int(today['subscription_tokens']):,}/{int(token_cap):,} tokens"
        usd_cap = resolve_spend_max_usd_per_day(ctx.config)
        if usd_cap is None:
            return None
        return f"${today['api_usd']:.2f}/${usd_cap:.2f}"
    except Exception as exc:  # noqa: BLE001 — must never break or slow the run
        log.debug(
            "librarian-run-degraded: spend-window reporting skipped (%s): %s",
            type(exc).__name__,
            exc,
        )
        return None


def _maybe_run_nightly_anchor(ctx: "RunContext") -> None:
    """End-of-run witness anchoring and off-machine mirror (issue athenaeum#2040).

    The design's lock rule (``docs/design/witness-ledger.md``,
    "Anchoring") makes the NIGHTLY run the only path allowed to write
    anchor records into ``wiki/``: the hook and SessionEnd hold no run
    lock, so they record anchors only in the local witness ledger. This is
    that path. It runs here, at the end of finalize and immediately BEFORE
    :func:`_maybe_push_after_run`, and commits its own writes, so the
    mirrored records go out with THIS run's push rather than sitting
    uncommitted until the next run's ``git add -A`` happens to sweep them
    up — the whole point of the mirror is that the records leave the
    machine (issue athenaeum#2144, attack window (b): deleting the entire
    ledger is detectable only off-machine).

    Four gates, every one of them a reason to do nothing at all:

    - ``librarian.witness_ledger_enabled`` is off (the DEFAULT) — the
      epic's rollback rule.
    - ``--dry-run`` — a dry run writes nothing and must not spend a
      calendar round trip either.
    - no acquired run lock on ``ctx`` — a librarian invoked without one
      (``merge_only`` helper paths, tests) must not write to ``wiki/``.
      Checked here rather than left to
      :func:`athenaeum.receipt_sealers.require_lock`, so the skip is a
      logged non-event rather than a caught exception.
    - any exception — best-effort, exactly like the athenaeum#310
      page-size guardrail and the athenaeum#470 drain advisor below it: an
      anchoring hiccup must never change a run's exit code.
    """
    from athenaeum.config import resolve_witness_ledger_enabled

    if ctx.dry_run or not resolve_witness_ledger_enabled(ctx.config):
        return
    if not getattr(ctx.lock, "acquired", False):
        log.debug(
            "witness anchoring skipped: this run holds no run lock "
            "(issue athenaeum#2040)"
        )
        return
    try:
        from athenaeum.store_decisions import open_store_scope
        from athenaeum.witness_anchor import run_nightly_anchor
        from athenaeum.witness_attestation import resolve_default_witness_dir

        # The anchor and mirror writes are gated by the open store (athenaeum#3864).
        with open_store_scope(ctx.knowledge_root, ctx.config):
            report = run_nightly_anchor(
                resolve_default_witness_dir(),
                _wiki_store(ctx),
                config=ctx.config,
                lock=ctx.lock,
            )
        log.info(
            "witness anchoring: %d partition(s) anchored, %d imported, "
            "%d unchanged, %d proof(s) upgraded, %d record(s) mirrored "
            "off-machine (issue athenaeum#2040)",
            len(report.anchored),
            len(report.imported),
            len(report.unchanged),
            len(report.upgraded),
            report.mirrored,
        )
        if report.mirrored or report.anchored or report.imported:
            open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                "athenaeum: witness anchor records (issue athenaeum#2040)"
            )
    except Exception as exc:  # noqa: BLE001 — anchoring must never break a run
        log.warning("witness anchoring failed (non-fatal): %s", exc)


def _maybe_run_nightly_witness_readout(ctx: "RunContext") -> None:
    """End-of-run witness-attestation readout (issue athenaeum#2160).

    Calls the SAME summary ``athenaeum receipts attest-readout`` calls
    (:func:`athenaeum.witness_readout.build_readout`) and logs **one WARNING
    per incident CLASS with its count** — never one per incident. Operator
    ruling 10 made every provenance miss an incident rather than a rate, so
    a bad night can produce one incident per memory; a per-incident log
    would bury the nightly's own output. The per-incident detail stays
    available on demand through the CLI verb, which renders the same object.

    Shape copied from :func:`_maybe_run_nightly_anchor` immediately above,
    with one deliberate difference: this pass takes **no run lock** and
    needs none, because it only READS the receipt ledger and the witness
    index. So the lock gate that function applies is absent here, and the
    readout still runs on a lock-free librarian invocation.

    Three gates, each a reason to do nothing:

    - ``--dry-run`` — a dry run reports nothing.
    - ``librarian.witness_attestation_enabled`` is off (the DEFAULT). This is
      the honest flag of the two candidates. With attestation off,
      :func:`athenaeum.witness_attestation.attest` is never called and every
      ``user-stated`` receipt carries ``witness_miss="flag-off"``, which
      ruling 10 explicitly excludes from the incident set — so the readout's
      central product is definitionally empty and a nightly line would be
      pure noise. The other candidate,
      ``librarian.witness_ledger_enabled``, gates whether the LEDGER exists;
      gating on it would be wrong in a real configuration, because
      attestation-on with the ledger off produces ``ledger-absent`` misses,
      and that is exactly an incident an operator should be warned about
      rather than silenced.
    - any exception — best-effort, like the anchoring pass above: a readout
      must never change a run's exit code.
    """
    from athenaeum.config import resolve_witness_attestation_enabled

    if ctx.dry_run or not resolve_witness_attestation_enabled(ctx.config):
        return
    try:
        from athenaeum.witness_readout import build_readout

        _readout_wiki = _wiki_res(ctx)
        summary = build_readout(_readout_wiki.store, location=_readout_wiki.location)
        class_counts = summary.incident_class_counts()
        for incident_class, count in class_counts.items():
            log.warning(
                "witness readout: %d %s incident(s) (issue athenaeum#2160)",
                count,
                incident_class,
            )
        log.info(
            "witness readout: %d user-stated, %d witnessed, %d miss(es), "
            "%d incident(s) in %d class(es) (issue athenaeum#2160)",
            summary.user_stated_total,
            summary.witnessed_total,
            sum(summary.miss_counts.values()),
            len(summary.incidents),
            len(class_counts),
        )
    except Exception as exc:  # noqa: BLE001 — a readout must never break a run
        log.warning("witness readout failed (non-fatal): %s", exc)


def _run_access_archive(ctx: RunContext) -> None:
    """athenaeum#4171: archive the access ledgers past their bounds.

    An ordinary append leaves a large segment alone; this run has the time, unless
    its deadline is near, and then it defers and says so.
    """
    if ctx.dry_run:
        return
    try:
        from athenaeum.access import run_archive
        from athenaeum.storage import Bounds

        def seconds_left() -> float | None:
            if ctx.run_deadline is None:
                return None
            return ctx.run_deadline - time.monotonic()

        results = run_archive(
            cache_dir=_resolve_cache_dir(ctx.cache_dir),
            bounds=Bounds.from_config(ctx.config),
            seconds_left=seconds_left,
            progress=log.info,
        )
        for result in results:
            if result.refused or result.deferred:
                log.warning("%s", result.describe())
        applied = sum(r.bytes for r in results if r.applied)
        waiting = sum(1 for r in results if r.refused or r.deferred)
        if applied or waiting:
            ctx.run_profile.append(
                (
                    "access-archive",
                    0.0,
                    {"reason": "completed", "archived_bytes": applied, "waiting": waiting},
                )
            )
    except Exception as exc:  # noqa: BLE001 - maintenance never fails a run
        log.warning("access ledger archiving skipped: %s", type(exc).__name__)


def _archive_gone_merge_questions(ctx: RunContext) -> None:
    """Archive the merge questions with fewer than two pages left (athenaeum#4393).

    The one revalidation reason the run applies by itself; the rest are only
    reported. Counted in the run summary. Never breaks a run.
    """
    try:
        from athenaeum.gone_merges import archive_gone_merges

        started = time.monotonic()
        wiki = _wiki_res(ctx)
        archived = archive_gone_merges(
            ctx.wiki_root / "_pending_merges.md",
            raw=ctx.raw_root,
            store=wiki.store,
            location=wiki.location,
            config=ctx.config,
            cache_dir=ctx.cache_dir,
        )
        if archived:
            ctx.run_profile.append(
                (
                    "merge-retire",
                    time.monotonic() - started,
                    {"merge_proposals_archived": archived, "reason": "completed"},
                )
            )
            open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                "librarian: archive merge questions whose pages are gone"
            )
    except Exception as exc:  # noqa: BLE001 — a sweep must never break a run
        log.warning("gone-page merge sweep failed (non-fatal): %s", exc)


def _run_finalize_phase(ctx: RunContext) -> int:
    """Finalize: run-level spend summary + athenaeum#378 ledger write, the
    athenaeum#2040 witness-anchor step, post-run push, the athenaeum#310
    page-size guardrail, the athenaeum#481 pending-merge revalidation
    advisor, the summary emit, the athenaeum#470 backlog-drain advisory, and the
    terminal return-code selection. Issue athenaeum#461/#378/#284/#310/#481/#464/
    athenaeum#470/#396/#227/#2040 seam.

    This is the LAST phase; every remaining ``run()`` return code
    (EXIT_GRACEFUL_PARTIAL/75 for a deadline trip, 1 for failed files, 1 for
    ``strict_budget``, else 0) is decided here, in the same precedence order
    as the original inline code.
    """
    # Resolved to a concrete bool by ``_resolve_run_config`` before any phase
    # runs (athenaeum#546: narrows ``bool | None`` — never fires for a valid run).
    # A targeted run runs no wiki scan, so a failed note is retried here.
    _save_uncompared(ctx)
    assert ctx.push_after_run is not None
    step = phase_clock()
    # Issue athenaeum#461: run-level spend summary + athenaeum#378 ledger write, moved here from
    # the (now-earlier) entity phase so ``usage`` reflects BOTH phases — the
    # entity tiers AND the auto-memory C2-C4 detector/resolver spend that
    # accrues after the entity loop. Recording inside the entity phase (its
    # pre-athenaeum#461 home, when it ran LAST) would silently undercount every run by
    # the entire C4 cost, defeating the observability the athenaeum#460 epic needs.
    # Kept after the merge_only/cluster_only early returns, matching the
    # pre-athenaeum#461 placement (those paths never recorded run spend). Best-effort
    # (athenaeum#378): never breaks the run; skipped on dry-run (counters are zero).
    if ctx.usage.api_calls > 0:
        log.info(
            "Token usage: %d API calls, %d input + %d output = %d total"
            " (cache: %d written, %d read) (~$%.4f estimated)",
            ctx.usage.api_calls,
            ctx.usage.input_tokens,
            ctx.usage.output_tokens,
            ctx.usage.total_tokens,
            ctx.usage.cache_creation_input_tokens,
            ctx.usage.cache_read_input_tokens,
            ctx.usage.estimated_cost_usd,
        )
    # Issue athenaeum#470: files actually drained this run (removed from intake) — the
    # in-window count minus what was deferred (budget/deadline/ceiling trip) and
    # what failed (not consumed). Recorded on the ledger so the backlog-drain
    # advisor can read observed files-per-run throughput across runs.
    # Issue athenaeum#1144: in-flight refs are subtracted too. Their raw files were
    # NOT unlinked (the batch has not been collected yet), so counting them as
    # drained would over-report throughput to the athenaeum#470 backlog-drain advisor
    # and make the next run's re-discovery of the same files look like new
    # intake.
    ctx.files_processed_count = max(
        0,
        len(ctx.raw_files)
        - len(ctx.deferred_refs)
        - (len(ctx.failed_files) - ctx.collect_failed)
        - (len(ctx.in_flight_refs) - ctx.collect_in_flight),
    ) + len(ctx.collected_refs) + ctx.auto_memory_drained_count

    # Issue athenaeum#1283: evaluate the athenaeum#1135 zero-progress-refusal
    # predicate ONCE, here — ``entity_exit_reason`` and ``files_processed_count``
    # (just above) are both final at this point, the same point the athenaeum#899
    # zero-yield predicate is evaluated a few lines below — and store the
    # verdict on ``ctx`` so the ``emit_run_summary`` ledger write below, the
    # ``librarian-run-degraded`` marker line, and the ``EXIT_LIBRARIAN_REFUSAL``
    # exit-code check (both further down this function) all read this SAME
    # stored verdict rather than each calling ``_librarian_run_refusal_tripped``
    # again. Deliberately unconditional (not gated on ``ctx.dry_run`` the way
    # the zero-yield block below is) — ``_librarian_run_refusal_tripped`` reads
    # only ``entity_exit_reason``/``files_processed_count``, neither of which
    # depends on whether raw files were actually unlinked this run, so the
    # verdict is meaningful on a dry run too and this preserves the
    # pre-athenaeum#1283 behavior of the (formerly marker-line-only) call site,
    # which never checked ``dry_run`` either.
    ctx.librarian_refusal = _librarian_run_refusal_tripped(ctx)

    step = _log_step_done("finalize/spend-ledger", step)
    if not ctx.dry_run:
        # Issue athenaeum#568 (H1): do NOT discard record_spend's return. When this run
        # actually spent budget and the ledger is enabled, a False return means
        # the append FAILED (spend.record_spend logs the cause at WARNING) — the
        # cumulative drain ceiling (drain.run_drain) and the athenaeum#487 cross-repo
        # accounting contract both re-read this ledger, so an unrecorded run
        # makes them silently under-count. Surface it loudly at the run level.
        # Issue athenaeum#841 AC2: split by provider when this run's knobs
        # resolved to more than one (falls straight through to a single
        # record_spend row, byte-identical, when they didn't — see
        # record_spend_per_knob_provider's docstring).
        _ledger_written = spend.record_spend_per_knob_provider(
            ctx.usage,
            ctx.knob_providers,
            ctx.knob_models,
            run_type=ctx.run_type or spend.RUN_TYPE_LIBRARIAN,
            default_provider=ctx.provider,
            files_processed=ctx.files_processed_count,
        )
        if not _ledger_written and (
            ctx.usage.api_calls > 0 or ctx.usage.total_tokens > 0
        ):
            from athenaeum.config import resolve_spend_ledger_enabled

            if resolve_spend_ledger_enabled(ctx.config):
                log.warning(
                    "spend ledger did NOT record this librarian run despite "
                    "%d API call(s) / %d token(s) spent — cumulative spend "
                    "ceilings and the athenaeum#487 cross-repo accounting contract will "
                    "under-count this run (issue athenaeum#568)",
                    ctx.usage.api_calls,
                    ctx.usage.total_tokens,
                )

        # Issue athenaeum#899: the zero-yield alarm. Evaluated here — after
        # ``files_processed_count`` and ``deferred_refs`` are final for the
        # whole run, and gated on ``not ctx.dry_run`` exactly like the spend
        # recording above, because a dry-run never unlinks a processed raw
        # file (see the entity phase's ``if not ctx.dry_run: raw.path.unlink()``),
        # so ``files_processed_count`` would read misleadingly non-zero for a
        # dry-run that "would have" committed files — the predicate would
        # either never fire or fire on every dry-run depending on backlog
        # shape, neither of which is a meaningful signal. Persisted under the
        # CACHE dir, not ``wiki_root`` — see :mod:`athenaeum.zero_yield`'s
        # docstring for why: the entity phase's own ``git_snapshot`` commit
        # has already happened by the time finalize runs, so a write under
        # the knowledge repo here would leave an uncommitted straggler file
        # every run.
        _zy_cache_dir = _resolve_cache_dir(None)
        _zy_previous = zero_yield.load_state(_zy_cache_dir)
        ctx.zero_yield_tripped = _zero_yield_tripped(ctx, _zy_previous["deferred_refs"])
        ctx.zero_yield_consecutive = (
            _zy_previous["consecutive"] + 1 if ctx.zero_yield_tripped else 0
        )
        if not ctx.poll_only:  # athenaeum#4192: it claimed nothing to judge
            zero_yield.write_state(
                _zy_cache_dir,
                consecutive=ctx.zero_yield_consecutive,
                deferred_refs=list(ctx.deferred_refs),
            )
        if ctx.zero_yield_tripped:
            _zy_total_secs = sum(secs for _phase, secs, _fields in ctx.run_profile)
            # Issue athenaeum#1177: report ``attempted_calls`` when ``api_calls``
            # reads 0 -- exactly the shape an all-failing run now produces
            # (every call attempted, none succeeded). Reporting "0 LLM
            # call(s)" here would misrepresent a genuinely wasteful run as
            # having done nothing at all, the opposite of what this line
            # exists to make visible.
            _zy_calls_spent = (
                ctx.usage.api_calls
                if ctx.usage.api_calls > 0
                else ctx.usage.attempted_calls
            )
            log.warning(
                "%s: run spent %d LLM call(s) over %.1fs and committed %d "
                "file(s) — %d consecutive zero-yield run(s) (issue athenaeum#899)",
                ZERO_YIELD_PREFIX,
                _zy_calls_spent,
                _zy_total_secs,
                ctx.files_processed_count,
                ctx.zero_yield_consecutive,
            )
            # Issue athenaeum#1177 (AC2): the escalation, distinct from the
            # per-trip WARNING above (which fires every zero-yield run
            # regardless of streak length). ERROR level + its own
            # greppable prefix so a log-scraper / watchdog can alert on
            # THIS line specifically without threshold logic of its own.
            _zy_alert_threshold = librarian_zero_yield_alert_threshold(ctx.config)
            if ctx.zero_yield_consecutive >= _zy_alert_threshold:
                log.error(
                    "%s: %d consecutive zero-yield run(s) — at or past the "
                    "alert threshold of %d (librarian.zero_yield_alert_threshold "
                    "/ ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD, issue athenaeum#1177)",
                    ZERO_YIELD_ALERT_PREFIX,
                    ctx.zero_yield_consecutive,
                    _zy_alert_threshold,
                )

    step = _log_step_done("finalize/run-records", step)
    # athenaeum#4154: after this run's folds, retire the coordinate items and
    # comparator questions that now name a tombstone (the page state alone
    # settles each one). Before the notifier and the push, which both see it.
    try:
        from athenaeum.queue_tombstones import reopen_pairs, retire_tombstoned_items

        _swept_start = time.monotonic()
        if ctx.dry_run:
            _would = retire_tombstoned_items(_storage.dir_view(ctx.wiki_root)).counts()
            log.info(
                "dry run: would retire queue items for tombstoned pages: %s",
                ", ".join(f"{k}={v}" for k, v in _would.items()),
            )
        else:
            _reopen = None
            if ctx.lock is not None:
                _swept_wiki = _wiki_res(ctx)
                _reopen = functools.partial(
                    reopen_pairs,
                    _swept_wiki.store,
                    lock=ctx.lock,
                    location=_swept_wiki.location,
                )
            _swept = retire_tombstoned_items(
                _storage.dir_view(ctx.wiki_root), apply=True, before_rewrite=_reopen
            )
            if _swept.retired or _swept.trimmed:
                ctx.run_profile.append(
                    (
                        "queue-retire",
                        time.monotonic() - _swept_start,
                        {**_swept.counts(), "reason": "completed"},
                    )
                )
            if _swept.applied:
                if _reopen is None:
                    log.info(
                        "queue-retire: no run lock, so the retired pairs' verdicts "
                        "were not marked stale"
                    )
                open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                    "librarian: retire queue items for tombstoned pages"
                )
    except Exception as exc:  # noqa: BLE001 — a sweep must never break a run
        log.warning("tombstoned queue-item sweep failed (non-fatal): %s", exc)

    step = _log_step_done("finalize/tombstone-sweep", step)
    # Issue athenaeum#2533: optional decision-queue push (per-user command
    # notifier; off unless the user's notify config opts in). After every
    # phase that can change the queue; never raises, skipped on dry-run.
    if not ctx.dry_run:
        from athenaeum.decision_notify import maybe_notify

        try:
            _notify_res = _wiki_res(ctx)
        except TypeError as exc:  # the notifier never breaks the tick (athenaeum#3919)
            log.warning("decision notify: skipped after unexpected error: %s", exc)
        else:
            maybe_notify(_notify_res.store, ctx.config, location=_notify_res.location)

    step = _log_step_done("finalize/decision-notify", step)
    # Everything a run writes is committed by that run. The wiki scans and the
    # phases after them run after the entity phase's own commit, so their queue
    # and ledger writes are committed here, before the push, whether or not
    # anything was compiled.
    if not ctx.dry_run:
        open_history_store(ctx.config, ctx.knowledge_root).snapshot(
            "librarian: queue and ledger writes from the phases after the compile"
        )

    step = _log_step_done("finalize/snapshot", step)
    # Issue athenaeum#2040: witness anchoring + off-machine mirror, BEFORE the
    # push so this run's own records are what gets pushed.
    _maybe_run_nightly_anchor(ctx)

    _maybe_push_after_run(
        _knowledge_store(ctx),
        config=ctx.config,
        push_after_run=ctx.push_after_run,
        dry_run=ctx.dry_run,
        head_at_start=ctx.head_at_start,
        surface_sync=ctx.surface_sync,
    )

    step = _log_step_done("finalize/anchor-and-push", step)
    # Issue athenaeum#2160: the witness-attestation readout. AFTER the
    # anchoring pass whose coverage it reports, so its numbers describe the
    # state this run leaves behind -- and after the push rather than between
    # the two, because athenaeum#2040's own guard
    # (tests/test_receipt_anchoring.py::TestLibrarianCallSite::
    # test_the_call_site_is_before_the_push) requires the anchor call and the
    # push to stay ADJACENT. Nothing is lost by sitting here: this pass only
    # READS, takes no lock, and the push does not change the local witness
    # ledger or the receipt ledger it reads.
    _maybe_run_nightly_witness_readout(ctx)

    step = _log_step_done("finalize/witness-readout", step)
    # Issue athenaeum#310: warn-only page-size guardrail. Log a WARNING for each wiki
    # entity page over the flag threshold so a nightly run surfaces pages that
    # want splitting into linked sub-entities. Never fatal, never mutating —
    # any failure here degrades to a single non-fatal note. The split-proposal
    # workflow is explicitly out of scope (issue athenaeum#310, moscow:could).
    #
    # Issue athenaeum#2536: the SAME walk now also produces the chars-based
    # page-recompile candidate scan, stashed on `ctx` for the run summary
    # (`RunContext.page_recompile_backlog`). One wiki read serves both the
    # byte-based WARNING below and the backlog entry — `scan_page_backlog`
    # exists precisely so neither surface pays for a second traversal.
    try:
        from athenaeum.config import (
            resolve_oversize_hard_ceiling_chars,
            resolve_page_flag_bytes,
            resolve_page_size_threshold_chars,
            resolve_page_warn_bytes,
        )
        from athenaeum.status import build_page_recompile_backlog, scan_page_backlog

        _pw_bytes = resolve_page_warn_bytes(ctx.config)
        _pf_bytes = resolve_page_flag_bytes(ctx.config)
        _threshold_chars = resolve_page_size_threshold_chars(ctx.config)
        _ceiling_chars = resolve_oversize_hard_ceiling_chars(ctx.config)
        _page_res = _wiki_res(ctx)
        _page_walk = scan_page_backlog(
            _page_res.store,
            location=_page_res.location,
            warn_bytes=_pw_bytes,
            flag_bytes=_pf_bytes,
            threshold_chars=_threshold_chars,
            ceiling_chars=_ceiling_chars,
        )
        _pages_flag = _page_walk.pages_flag
        ctx.page_recompile_backlog = build_page_recompile_backlog(
            _page_walk.recompile,
            threshold_chars=_threshold_chars,
            ceiling_chars=_ceiling_chars,
        )
        # Issue athenaeum#490 (slice A) / athenaeum#310: aggregate into ONE health-signal count
        # line rather than one WARNING per page — a corpus with ~35 oversized
        # pages previously buried the rest of the nightly log under 35 near-
        # identical lines. The count leads (the greppable health signal); the
        # per-page names/sizes trail on the same line so a purge stays
        # auditable. Emitted only when at least one page is over the flag.
        if _pages_flag:
            log.warning(
                "oversized wiki pages: %d over flag %d bytes — consider "
                "splitting into linked sub-entities: %s",
                len(_pages_flag),
                _pf_bytes,
                ", ".join(
                    f"{_name} ({_size}B)"
                    for _name, _size in sorted(
                        _pages_flag, key=lambda p: p[1], reverse=True
                    )
                ),
            )
    except Exception as exc:  # noqa: BLE001 — guardrail must never break a run
        log.warning("page-size guardrail check failed (non-fatal): %s", exc)

    step = _log_step_done("finalize/page-size-scan", step)
    # Issue athenaeum#481: pending-merge revalidation advisor. athenaeum#480 stopped NEW
    # degenerate over-cluster proposals from being written; this surfaces
    # entries queued BEFORE the athenaeum#400/#421 gate tightened that the pipeline
    # would never propose today. Runs in DRY-RUN here (never mutates the queue
    # unprompted) so a withdrawn-and-regrown queue's junk is visible from the
    # first night, and names the one-command ``athenaeum decisions revalidate
    # --apply`` remedy. Best-effort: never breaks a run.
    if not ctx.dry_run:
        _archive_gone_merge_questions(ctx)
        try:
            from athenaeum.pending_merges import revalidate_pending_merges

            _merges_path = ctx.wiki_root / "_pending_merges.md"
            _reval_wiki = _wiki_res(ctx)
            _reval = revalidate_pending_merges(
                _merges_path,
                store=_reval_wiki.store,
                location=_reval_wiki.location,
                config=ctx.config,
                apply=False,
            )
            if _reval.retired:
                log.warning(
                    "pending-merge queue: %d unresolved proposal(s) the current "
                    "suppression gate would retire (queued before the gate "
                    "tightened) — run `athenaeum decisions revalidate --apply` to "
                    "archive them",
                    len(_reval.retired),
                )
        except Exception as exc:  # noqa: BLE001 — advisor must never break a run
            log.warning(
                "pending-merge revalidation advisor failed (non-fatal): %s", exc
            )

    step = _log_step_done("finalize/merge-revalidation", step)
    # Issue athenaeum#712: verdict-ledger night bookkeeping. OFF by default
    # (librarian.verdict_ledger_enabled) — with the flag off, or with no
    # caller-held lock (e.g. --dry-run), this block does not run at all and
    # the finalize phase is byte-identical to before this issue: no new file
    # under wiki/_verdicts/, no exit-code change. With the flag on, this
    # materializes the ledger directory + epoch registry (a well-formed,
    # queryable — if still comparator-empty — ledger; the five-verdict
    # comparator that populates it with real content is a separate, future
    # child of athenaeum#709) and advances the per-branch duty-cycle counters
    # one night. Reuses the SAME lock the CLI caller already holds around
    # this whole run (mod:`athenaeum.verdicts`'s single-appender contract) —
    # never acquires a second one. Best-effort: never breaks a run.
    if not ctx.dry_run and ctx.lock is not None:
        try:
            from athenaeum.config import resolve_verdict_ledger_enabled
            from athenaeum.store_decisions import open_store_scope
            from athenaeum.verdicts import ensure_ledger_initialized, note_run_night

            if resolve_verdict_ledger_enabled(ctx.config):
                # The ledger directory and epoch registry writes are gated by the open
                # store (athenaeum#3859), scoped to this block so the sync's own commits
                # stay gated as before.
                with open_store_scope(ctx.knowledge_root, ctx.config):
                    _wiki = _wiki_res(ctx)
                    ensure_ledger_initialized(_wiki.store, lock=ctx.lock, location=_wiki.location)
                    _duty = note_run_night(_wiki.store, lock=ctx.lock, location=_wiki.location)
                if _duty:
                    log.info("verdict ledger duty cycle: %s", _duty)
        except Exception as exc:  # noqa: BLE001 — advisor must never break a run
            log.warning("verdict-ledger finalize advisor failed (non-fatal): %s", exc)

    step = _log_step_done("finalize/verdict-ledger", step)
    # Issue athenaeum#464: normal finalize path — every return below this point
    # (the entity-loop deadline_tripped EXIT_GRACEFUL_PARTIAL/75, the
    # failed-files 1, the strict-budget 1, and the clean 0) shares this one
    # emit. `_emit_run_summary`
    # is idempotent (`_summary_emitted` guard), so this is safe even though
    # `_stop_on_deadline` above already emits on its own early-return paths —
    # those paths `return` before reaching here, so in practice this only ever
    # fires once per run.
    # athenaeum#4171: last before the summary (which reports it), so a signal
    # during a long archive costs neither the spend record nor the push.
    _run_access_archive(ctx)
    step = _log_step_done("finalize/access-archive", step)
    ctx.emit_run_summary()

    step = _log_step_done("finalize/summary", step)
    # Issue athenaeum#470: backlog-drain ETA advisor. At the end of any real run that
    # leaves raw intake undrained, project time-to-drain from OBSERVED
    # throughput (the athenaeum#378 ledger — including THIS run's record just written
    # above) and WARN when it exceeds ``librarian.drain_warn_days``, naming the
    # one-command ``athenaeum drain`` remedy. Uses the TRUE remaining backlog
    # (live intake count), so it also catches a run that cleanly processed its
    # ``max_files`` window but left files beyond it — the silent-backlog-growth
    # case the DEGRADED summary never surfaced. Best-effort: never breaks a run.
    if not ctx.dry_run and not ctx.cluster_only:
        try:
            from athenaeum.config import resolve_drain_warn_days
            from athenaeum.drain_advisor import build_advisory

            _advisory_raw = _raw_res(ctx)
            _advisory = build_advisory(
                backlog=len(
                    discover_raw_files(
                        _advisory_raw.store,
                        ctx.config,
                        reader=ctx.content_reader(),
                        location=_advisory_raw.location,
                        raw_folder=_raw_folder(ctx),
                    )
                ),
                ledger_records=spend.read_ledger(
                    spend.resolve_ledger_path(ctx.config)
                ),
                warn_days=resolve_drain_warn_days(ctx.config),
                this_run_files=ctx.files_processed_count,
                config=ctx.config,
            )
            if _advisory is not None:
                log.warning("%s", _advisory.line)
        except Exception as exc:  # noqa: BLE001 — advisor must never break a run
            log.debug("backlog-drain advisor skipped (%s): %s", type(exc).__name__, exc)

    step = _log_step_done("finalize/backlog-advisory", step)
    # Issue athenaeum#396: the entity loop hit the wall-clock deadline and deferred the
    # remaining intake. The partial progress is committed (terminal commit
    # above) and the deferred files are picked up by the next run — exit
    # EXIT_GRACEFUL_PARTIAL (75, issue athenaeum#897) so the trip is a distinct,
    # resumable non-zero signal rather than a silent success, and distinct from
    # EXIT_EXTERNAL_KILL (124), which is reserved for a delivered external
    # kill signal (`_install_interrupt_guard` above), never athenaeum's own
    # deadline check. Takes precedence over the failed-files / strict-budget
    # codes below: a deadline trip is the more actionable signal.
    # Issue athenaeum#530 (H2): export the final truncation/deferral figures before ANY
    # of the entity-phase exit paths so a caller (ingest) can tell a fully
    # drained run from a partial one regardless of exit code.
    ctx.export_run_stats()

    # Issue athenaeum#1135: evaluate + LOG the zero-progress refusal BEFORE any of
    # the return statements below, so the ``librarian-run-degraded`` marker
    # line fires unconditionally whenever the predicate holds -- regardless
    # of which return path (deadline / failed-files / strict-budget /
    # refusal / clean) this call ends up taking, and regardless of
    # ``allow_degraded``. The exit code is the opt-out (AC3); the log line
    # never is.
    # NAME COLLISION WARNING: this is a DISTINCT log line/prefix
    # (``librarian-run-degraded``) from ``_render_run_summary``'s own
    # ``degraded=N`` token (entity-count of degraded CLASSIFICATIONS, an
    # unrelated per-file parse-quality metric — see that field's own comment
    # a few hundred lines up). Deliberately never reused or overloaded; a
    # cron wrapper greps the FULL ``librarian-run-degraded`` token, not the
    # substring ``degraded``.
    # Issue athenaeum#1283: read the verdict ``_run_finalize_phase`` already
    # stored on ``ctx`` (right after ``files_processed_count`` became final,
    # well above this point and before ``emit_run_summary`` — see
    # ``ctx.librarian_refusal``'s docstring) rather than calling
    # ``_librarian_run_refusal_tripped`` a second time. Single verdict site.
    _librarian_refusal = ctx.librarian_refusal
    if _librarian_refusal:
        _spend_window = _format_budget_window_spend(ctx)
        # A refusal for want of TIME says what used the run: naming only the
        # entity tier's own share hides the phases that spent it beforehand.
        _phase_secs = (
            ",".join(
                f"{_name}:{_secs['wall_s']:.0f}s"
                for _name, _secs in ctx.phase_durations.items()
                if _secs.get("wall_s", 0.0) >= 1.0
            )
            if ctx.entity_exit_reason in ("entity-share", "deadline")
            else ""
        )
        log.error(
            "librarian-run-degraded reason=%s files=0%s%s",
            ctx.entity_exit_reason,
            f" spend={_spend_window}" if _spend_window else "",
            f" phase_secs={_phase_secs}" if _phase_secs else "",
        )

    # A run that compiled nothing because a resource refused it (the call
    # budget, a spend ceiling, the entity tier's share) is a refusal even when a
    # LATER phase then met the deadline: that mark must not turn exit 3 into a
    # "partial progress" 75. The entity loop's own deadline trip keeps 75.
    if (
        _librarian_refusal
        and not ctx.allow_degraded
        and ctx.entity_exit_reason != "deadline"
    ):
        return EXIT_LIBRARIAN_REFUSAL

    if ctx.deadline_tripped:
        log.warning(
            "librarian: run stopped at the wall-clock deadline — exiting %d "
            "(EXIT_GRACEFUL_PARTIAL, partial progress committed, remaining "
            "intake resumable next run)",
            EXIT_GRACEFUL_PARTIAL,
        )
        return EXIT_GRACEFUL_PARTIAL

    if ctx.failed_files:
        log.warning(
            "Failed files (will retry next run): %s", ", ".join(ctx.failed_files)
        )
        return 1

    # athenaeum#4190: a cut name check left files for a later run, with progress.
    if ctx.name_fill_progress is not None:
        log.warning(
            "librarian: name check cut, names stored: %d of %d; exiting %d",
            *ctx.name_fill_progress,
            EXIT_GRACEFUL_PARTIAL,
        )
        return EXIT_GRACEFUL_PARTIAL

    # athenaeum#4188: the work is left for a later run, so this is a graceful
    # partial, not success. Failed files (above) still exit 1.
    if _stopped_on_a_failed_poll(ctx):
        log.warning(
            "librarian: compiled nothing — %d file(s) are in a batch whose poll "
            "failed or timed out (batch-in-flight); exiting %d",
            len(ctx.in_flight_refs),
            EXIT_GRACEFUL_PARTIAL,
        )
        return EXIT_GRACEFUL_PARTIAL

    # Issue athenaeum#227: opt-in strict mode for exit-code-based alerting. The
    # default stays 0 (a trip is not a crash — the next run picks the
    # deferred files up), but operators who alert on exit codes can ask
    # for a nonzero exit when the budget tripped. Broader than the
    # athenaeum#1135 refusal below (fires on ANY deferral, not just a
    # zero-files one) and checked first, so a run with both flags set gets
    # this code's nonzero exit either way.
    if ctx.deferred_refs and ctx.strict_budget:
        log.warning("strict_budget: budget-tripped run — exiting nonzero")
        return 1

    # Issue athenaeum#1135: the DEFAULT-ON nonzero exit (unlike strict_budget
    # above, no flag is needed to opt IN) for the narrower zero-progress
    # refusal -- distinguishable "compiled nothing" from a genuine success
    # by exit code, per AC1. ``--allow-degraded`` (``ctx.allow_degraded``)
    # is the opt-OUT, for a deliberate deterministic-phases-only /
    # budget-starved run (AC3); the marker line above already fired either
    # way.
    if _librarian_refusal and not ctx.allow_degraded:
        return EXIT_LIBRARIAN_REFUSAL

    return 0


_T = TypeVar("_T")


def phase_clock() -> tuple[float, float]:
    """A ``(wall, cpu)`` start mark for :func:`log_phase_done`."""
    return time.monotonic(), time.process_time()


def log_phase_done(name: str, start: tuple[float, float]) -> tuple[float, float]:
    """Log the ``phase <name> done`` line and return ``(wall, cpu)`` seconds."""
    wall = time.monotonic() - start[0]
    cpu = time.process_time() - start[1]
    log.info("phase %s done: wall=%.1fs cpu=%.1fs", name, wall, cpu)
    return wall, cpu


def _log_step_done(name: str, start: tuple[float, float]) -> tuple[float, float]:
    """Log how long one step took and return the mark the next one starts at."""
    log.info(
        "step %s done: wall=%.1fs cpu=%.1fs",
        name,
        time.monotonic() - start[0],
        time.process_time() - start[1],
    )
    return phase_clock()


def _log_slow_step(name: str, start: tuple[float, float]) -> None:
    """Name a per-file step only when it took long, as the first one does."""
    if time.monotonic() - start[0] >= 1.0:
        _log_step_done(name, start)


def _install_interrupt_guard(ctx: RunContext) -> None:
    """Handle SIGTERM/SIGINT for the rest of the run (athenaeum#337, athenaeum#4159).

    A wall-clock ``timeout`` sends SIGTERM. The handler emits the run summary
    with ``reason=interrupted`` and exits :data:`EXIT_EXTERNAL_KILL` (124, not 75:
    the stop was requested from outside). While ``ctx.interrupt_commit`` is set
    (the entity phase and its batch collect) it records the spend before the
    summary and commits the partial progress after it. :func:`run` restores the
    previous handlers.
    """
    previous: list[tuple[int, Any]] = []

    def _on_signal(signum: int, _frame: Any) -> None:
        log.warning(
            "librarian: interrupted by signal %d after %d file(s) — %s "
            "(issue athenaeum#337)",
            signum,
            ctx.processed_count,
            "committing partial progress" if ctx.interrupt_commit else "stopping",
        )
        # Restore first so a second signal during the commit can't recurse.
        for _s, _prev in previous:
            signal.signal(_s, _prev)
        if ctx.interrupt_commit:
            # Issue athenaeum#483: the terminal record_spend is skipped on this
            # path. Issue athenaeum#841 AC2: split by provider.
            spend.record_spend_per_knob_provider(
                ctx.usage,
                ctx.knob_providers,
                ctx.knob_models,
                run_type=ctx.run_type or spend.RUN_TYPE_LIBRARIAN,
                default_provider=ctx.provider,
                files_processed=ctx.processed_count,
            )
            ctx.run_profile.append(
                (
                    "entity",
                    0.0,
                    {
                        "files": ctx.processed_count,
                        "created": ctx.total_created,
                        "updated": ctx.total_updated,
                        "reason": "interrupted",
                    },
                )
            )
        ctx.run_profile.append(
            ("interrupted", 0.0, {"reason": "interrupted", "signal": signum})
        )
        ctx.emit_run_summary()
        # athenaeum#4159: the summary is written first -- it is quick, and the
        # snapshot of a large store can outlast the grace before a hard kill.
        if ctx.interrupt_commit:
            open_history_store(ctx.config, ctx.knowledge_root).snapshot(
                f"librarian: partial run (interrupted after {ctx.processed_count} "
                f"file(s), {ctx.total_created}C {ctx.total_updated}U "
                f"{ctx.total_escalated}E {len(ctx.failed_files)}F "
                # athenaeum#1982 AC4: ``B`` is the uid-bound merge count.
                f"{ctx.total_uid_bound}B)",
            )
        sys.exit(EXIT_EXTERNAL_KILL)

    try:
        for _sig in (signal.SIGTERM, signal.SIGINT):
            previous.append((_sig, signal.signal(_sig, _on_signal)))
    except ValueError:
        # Not the main thread: skip the guard rather than fail the run.
        log.debug("librarian: interrupt-commit guard skipped (not main thread)")


#: The phases that run after the compile phases (entity tier, auto-memory) on
#: an ordinary run, by their ``_timed_phase`` name.
_POST_COMPILE_PHASES = frozenset(
    {
        "name_collision",
        "qualified_name",
        "wiki_dedup",
        "rule_proposal",
        "audit_nightly_drain",
        "page_recompile",
        "signal_mining",
        "tier_movement_proposals",
        "auto_apply_proposals",
        "attribution_shadow",
    }
)


#: The scans, by ``_timed_phase`` name. Each drops the wiki fingerprint itself
#: when it runs (and keeps it when it is skipped); every other phase may write
#: to the wiki, so the fingerprint is dropped after it.
_FINGERPRINT_KEEPING_PHASES = frozenset(
    {"name_collision", "qualified_name", "wiki_dedup", "signal_mining", "tier_movement_proposals"}
)


def _timed_phase(ctx: RunContext, name: str, fn: Callable[[RunContext], _T]) -> _T:
    """Run ``fn(ctx)`` and record its wall-clock and CPU seconds (athenaeum#3399).

    One INFO line when the phase ends (``phase <name> done: wall=..s cpu=..s``)
    and an entry in :attr:`RunContext.phase_durations`. CPU is the process-wide
    ``time.process_time`` delta, so threads (tokenizers, ONNX) count: a phase
    whose cpu is several times its wall is spending on multiple cores. Recorded
    in a ``finally`` so a phase that raises or returns an early exit code is
    still attributed, and mirrored into ``out_run_stats["phase_durations"]``
    each time a phase ends so every exit path carries what was measured so
    far. Never changes what ``fn`` returns or raises.
    """
    start = phase_clock()
    try:
        return fn(ctx)
    finally:
        # The run deadline is for the whole run: a phase after the compile
        # phases that ends past it marks the run stopped there, so every later
        # phase's own gate holds and the run exits 75 through finalize.
        if (
            name in _POST_COMPILE_PHASES
            and ctx.scans_after_compile
            and not ctx.deadline_tripped
            and ctx.deadline_exceeded()
        ):
            ctx.note_deadline_stop(name)
        if name not in _FINGERPRINT_KEEPING_PHASES:
            ctx._wiki_inputs = None  # the phase may have written to the wiki
        wall, cpu = log_phase_done(name, start)
        ctx.phase_durations[name] = {"wall_s": round(wall, 3), "cpu_s": round(cpu, 3)}
        # Exported as each phase ends, not only in finalize, so a run stopped
        # by the deadline (or any early exit) still hands its caller the
        # timings measured so far.
        if ctx.out_run_stats is not None:
            ctx.out_run_stats["phase_durations"] = {
                k: dict(v) for k, v in ctx.phase_durations.items()
            }


def _acting_as_librarian(fn: Callable[..., int]) -> Callable[..., int]:
    """Run *fn* as ``Caller.system("librarian")`` (athenaeum#3272).

    The nightly compile reads and rewrites every vault, so its caller is a system
    caller the authorizer treats as the install's owner: every storage call the run
    makes, and its audit row, names ``system:librarian``. The wrap is the run's own,
    so a CLI ``system:cli`` caller set around it is replaced for the run's duration.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> int:
        with _storage.acting_as(_storage.Caller.system("librarian")):
            return fn(*args, **kwargs)

    return wrapper


@_acting_as_librarian
def run(
    store: _storage.StorageFacade,
    *,
    raw_location: str | None = None,
    raw_folder: str | None = None,
    wiki_location: str | None = None,
    dry_run: bool = False,
    max_files: int | None = None,
    max_api_calls: int | None = None,
    max_runtime: int | None = None,
    cluster_only: bool = False,
    merge_only: bool = False,
    strict_budget: bool = False,
    batch_mode: bool | None = None,
    retire: bool | None = None,
    live_session_guard: bool | None = None,
    push_after_run: bool | None = None,
    pull_before_run: bool | None = None,
    projects_root: Path | None = None,
    install_signal_handlers: bool = False,
    changed_paths: set[Path] | None = None,
    entity_changed_paths: set[Path] | None = None,
    full_compile: bool = False,
    now: datetime | None = None,
    heartbeat: Callable[[], None] | None = None,
    out_run_stats: dict[str, Any] | None = None,
    lock: Any = None,
    allow_degraded: bool = False,
    run_type: str | None = None,
    staged_import: bool = False,
    targeted: bool = False,
    cache_dir: Path | None = None,
    poll_only: bool = False,
    provider_override: str | None = None,
    spend_max_usd_per_run_override: float | None = None,
    spend_drain_budget: bool = False,
    started_monotonic: float | None = None,
    startup_clock: tuple[float, float] | None = None,
) -> int:
    """Run the librarian pipeline. Returns 0 on success, 1 on error,
    EXIT_GRACEFUL_PARTIAL (75) on its own internal deadline trip (issue
    athenaeum#897), EXIT_LIBRARIAN_REFUSAL (3) on a zero-progress DEGRADED
    refusal (issue athenaeum#1135; full exit-code contract: docs/reference/exit-codes.md).

    When ``cluster_only`` is True, only the C2 auto-memory discovery +
    clustering pass runs; the entity tier pipeline is skipped entirely.
    This is the clustering-focused entrypoint for operators validating
    the C2 output before shipping C3.

    When ``merge_only`` is True, only the C3 merge pass runs: it reads
    the canonical cluster JSONL from a previous C2 run and writes
    ``wiki/auto-<topic-slug>.md`` entries. Neither discovery, clustering,
    nor the entity tier pipeline runs. Useful for iterating on the merge
    output without re-embedding or re-clustering.

    ``max_api_calls`` is the run-level API call budget (issue athenaeum#220). When
    ``None`` (the default) it resolves via env ``ATHENAEUM_MAX_API_CALLS`` >
    yaml ``librarian.max_api_calls`` > :data:`~athenaeum.config.DEFAULT_LIBRARIAN_MAX_API_CALLS`. An
    explicit value (e.g. from the CLI flag) wins over all three.

    ``max_runtime`` is the run-level wall-clock deadline in seconds (issue
    athenaeum#396). When ``None`` (the default) it resolves via env
    ``ATHENAEUM_MAX_RUNTIME`` > yaml ``librarian.max_runtime`` >
    :data:`DEFAULT_MAX_RUNTIME`; an explicit value (e.g. from the CLI
    ``--max-runtime`` flag) wins. It bounds the WHOLE run — the post-compile
    phases (C4 contradiction detector, athenaeum#290 wiki-dedup, C3 merge/resolver)
    AND the per-file entity loop — checked at file/cluster/phase boundaries.
    On trip the run commits partial progress, releases the lock (via the CLI
    caller's ``finally``), and exits ``EXIT_GRACEFUL_PARTIAL`` (75, issue
    athenaeum#897 — distinct from ``EXIT_EXTERNAL_KILL``/124, which coreutils
    ``timeout`` uses and which is reserved for a delivered external kill
    signal, never this internal check) — resumable: the deferred intake
    and any un-run phases are picked up by the next run. A resolved value of
    ``<= 0`` disables the deadline entirely (unbounded run, the escape hatch).

    ``strict_budget`` (issue athenaeum#227) makes a budget-tripped (DEGRADED) run
    return 1 instead of the default 0, for exit-code-based alerting (e.g.
    the CLI ``--strict-budget`` flag). All other DEGRADED-path behavior —
    warning summary, deferred-work manifest, git snapshot — is unchanged.
    Broader than ``allow_degraded`` below (fires on ANY deferral, not just a
    zero-files one) and takes precedence when both are set (checked first).

    ``allow_degraded`` (issue athenaeum#1135) is the escape hatch for the
    DEFAULT-ON ``EXIT_LIBRARIAN_REFUSAL`` (3) exit: when the run stopped
    early for a resource reason (budget / spend-ceiling / entity-share /
    deadline-adjacent) AND committed ZERO files, ``run()`` returns 3 instead
    of the pre-athenaeum#1135 0 — UNLESS ``allow_degraded=True`` (e.g. the CLI
    ``--allow-degraded`` flag), in which case it returns 0 as before. Either
    way, the ``librarian-run-degraded`` marker line is still logged at
    ERROR — this flag controls only the exit code, never the log line. The
    escape hatch is for a DELIBERATE deterministic-phases-only /
    budget-starved run where a caller already knows nothing will compile and
    does not want that treated as a failure.

    ``run_type`` (issue athenaeum#1136) declares which kind of caller this run
    is, for spend-ledger attribution: ``athenaeum spend --by-provider``
    groups ledger rows by this value, so an operator can tell a scheduled
    nightly compile's burn apart from an interactive session's. When
    ``None`` (the default) it resolves via env ``ATHENAEUM_RUN_TYPE`` >
    :data:`athenaeum.spend.RUN_TYPE_LIBRARIAN` (see
    :func:`librarian_run_type`); an explicit value (e.g. the CLI
    ``--run-type`` flag) wins over the env var. The resolved value is
    written to BOTH ledger-write sites — the normal end-of-run record and
    the SIGTERM/SIGINT partial-commit record — so an interrupted nightly
    still attributes correctly. Default stays
    :data:`~athenaeum.spend.RUN_TYPE_LIBRARIAN`, byte-identical to every
    pre-athenaeum#1136 caller.

    ``batch_mode`` (issue athenaeum#236) routes the entity-tier LLM calls through
    the Anthropic Messages Batch API (50% token discount, latency-tolerant)
    instead of the synchronous per-file loop. When ``None`` (the default)
    it resolves via env ``ATHENAEUM_BATCH_MODE`` > yaml
    ``librarian.batch_mode`` > off; an explicit value (e.g. from the CLI
    ``--batch-mode`` flag) wins over both. Off keeps the synchronous path
    untouched; dry-run always uses the synchronous (call-free) path. See
    :mod:`athenaeum.batch` for phase layout and budget semantics.

    ``retire`` (issue athenaeum#261) opts out of the move-then-retire pass. DEFAULT
    ON (owner-confirmed): when ``None`` it resolves via yaml
    ``librarian.retire`` (default on); an explicit ``False`` (e.g. from the
    CLI ``--no-retire`` flag) wins. When off, the retire pass is skipped
    entirely — non-contradictory raw auto-memory is neither moved into the
    wiki nor ``git rm``'d, so the raw stays in the intake queue.

    ``push_after_run`` (issue athenaeum#284) opts INTO a post-run ``git push`` that
    closes the move-then-retire recovery gap on multi-machine setups. DEFAULT
    OFF: when ``None`` it resolves via yaml ``librarian.push_after_run``
    (default off); an explicit ``True`` (e.g. from the CLI ``--push`` flag)
    wins. When on AND the run produced at least one new commit AND it is not
    a ``--dry-run``, the librarian invokes ``git push`` (remote/branch from
    ``librarian.push_remote`` / ``librarian.push_branch``, defaulting to
    ``origin`` and the current branch's upstream). A push failure is logged
    as a non-fatal warning — commits remain locally and the next run retries
    (``git push`` is idempotent). Athenaeum performs no credential handling;
    the operator's ambient git auth (credential helper / SSH) is used.

    ``pull_before_run`` (issue athenaeum#399) opts INTO a pre-run ``git pull
    --ff-only --autostash`` that starts the run from origin's latest instead
    of a possibly-stale local checkout. DEFAULT OFF: when ``None`` it
    resolves via yaml ``librarian.pull_before_run`` (default off); an
    explicit ``True`` (e.g. from the CLI ``--pull`` flag) wins. When on AND
    it is not a ``--dry-run``, the librarian invokes ``git pull`` (remote/
    branch from the SAME ``librarian.push_remote`` / ``librarian.push_branch``
    resolvers the push uses, defaulting to ``origin`` and the current
    branch's upstream) immediately before capturing ``head_at_start``, so
    the post-run push only pushes commits this run produced. A pull failure
    — including a diverged history ``--ff-only`` refuses to fast-forward —
    is logged as a non-fatal warning and the run proceeds against the local
    tree; ``--autostash`` protects the librarian's routine dirty-tree
    starting state. Athenaeum performs no credential handling; the
    operator's ambient git auth is used.

    ``full_compile`` (issue athenaeum#463, slice D of athenaeum#460, CLI ``--full-compile``)
    forces a whole-corpus auto-memory compile regardless of the delta gate or
    the ``librarian.full_compile_every_days`` cadence — the manual escape
    hatch for an operator who wants an immediate full reconciliation. DEFAULT
    ``False``. Only meaningful for a real (non-``cluster_only``/``merge_only``,
    non-dry-run) compile; see the ``full_compile_due`` computation ahead of
    the auto-memory block for the full cadence contract (also driven by the
    ``FULL_COMPILE_STAMP_NAME`` cache-dir stamp and
    :func:`athenaeum.config.resolve_full_compile_every_days`, default 7 days).

    ``now`` (issue athenaeum#463) is an optional injected "run start" timestamp for
    the full-compile cadence check, mirroring
    :func:`athenaeum.merge.merge_clusters_to_wiki`'s ``now=`` parameter.
    Defaults to ``datetime.now(timezone.utc)`` (frozen once here); tests pass
    a fixed value so no wall-clock leaks into cadence assertions.

    ``lock`` (issue athenaeum#712) is the caller's already-acquired
    :class:`athenaeum.storage.runlock.RunLock`, when the caller holds one — the CLI
    ``athenaeum run`` path passes it (see ``_cmd_run.py``); every other
    caller, and a ``--dry-run`` invocation, leaves it ``None``. Used ONLY by
    the finalize phase's verdict-ledger advisor (single-appender reuse of
    this SAME lock, per :mod:`athenaeum.verdicts`'s module docstring), and
    only when ``librarian.verdict_ledger_enabled`` is also on. With either
    condition unmet the run touches nothing under ``wiki/_verdicts/`` — byte-
    identical to before athenaeum#712.

    ``targeted`` (issue athenaeum#3223, the engine of ``athenaeum ingest
    --raw``) compiles exactly the raw files named in ``entity_changed_paths``
    and nothing else. The entity phase FILTERS the intake to those files
    (``_prioritize_caller_scoped_raw`` stops being a stable partition), the
    per-file path (``process_one`` and the unlink-or-``retain_raw`` decision)
    is unchanged, and ``batch_mode`` is forced off so a named file is compiled
    rather than leased. Skipped, because each reads or writes beyond the named
    files: the intake audit and raw-retention audits, shape rules, field
    corrections, store intake, name-collision, qualified-name and wiki-dedup,
    the pending-batch collect and the deferred-manifest rewrite, the
    auto-memory block (C2/C3/C4, retire, reresolve), and every late phase
    (rule proposals, audit drain, page recompile, signal mining, tier
    movement, auto-apply, attribution shadow). Kept: preconditions and config
    resolution (budgets, spend ceiling), the git VCS I/O phase (which arms the
    raw-screen phase and its hold), the run deadline, the entity phase's own
    index rebuild and commit, and the finalize phase. Each named file's fate
    lands in ``out_run_stats["file_outcomes"]``.

    ``poll_only`` (athenaeum#4192) collects the pending batches and compiles
    nothing else: no raw file is claimed and no corpus-wide phase runs.

    ``provider_override`` and ``spend_max_usd_per_run_override`` (issue
    athenaeum#3379) are the caller's explicit settings for THIS run only; each beats
    configuration and the environment. ``provider_override`` replaces the global
    provider chain (env ``ATHENAEUM_LLM_PROVIDER`` > yaml ``llm.provider``; a
    per-step provider setting still outranks it) and
    ``spend_max_usd_per_run_override`` replaces the per-run dollar limit chain.
    ``spend_drain_budget`` says the per-run override is ``athenaeum drain``'s own
    per-window budget, so a stop it causes is worded that way. All three default
    to ``None`` / ``False``, which leaves resolution exactly as it was, and none
    of them touches ``os.environ``.

    *store* is the open store of the knowledge root (athenaeum#3919): open it with
    :func:`athenaeum.storage.facade_for`. The run reads its settings, its raw intake
    and its wiki through it. *raw_location* and *wiki_location* name other locations
    of the store (``None``: the default one). A folder is refused with
    :class:`TypeError`, and everything after *store* is keyword-only.

    *raw_folder* names a folder inside the raw intake, relative to it, and limits
    entity intake, shape rules, the intake audit, corrections and the retention check
    to the files under it (auto-memory, ``raw/_stores`` and rule proposals cover all
    of it); their refs and ledger keys are those of a run over all of the intake. Raw
    screening and the stuck-ledger reap still cover all of it.
    """
    if not isinstance(store, _storage.StorageFacade):
        raise TypeError(
            f"store must be an open StorageFacade, not {type(store).__name__}: open the "
            "knowledge root with athenaeum.storage.facade_for and name another surface "
            "with wiki_location (athenaeum#3919)"
        )
    raw_base = _root_arg(store, "raw_root", location=raw_location)
    if raw_location not in _DEFAULT_LOCATIONS:
        # Only a location that holds raw intake: a surface's pages are not intake.
        _storage.location_of(store, raw_base, "raw")
    if raw_folder is not None:
        if _storage_local.subfolder_of(raw_base / raw_folder, raw_base) is None:
            raise ValueError(f"raw_folder {raw_folder!r} is not a folder inside raw/")
    # athenaeum#4159: the interrupt guard installed inside the pipeline is
    # removed here, on every exit path.
    saved_handlers = (
        [(s, signal.getsignal(s)) for s in (signal.SIGTERM, signal.SIGINT)]
        if install_signal_handlers
        else []
    )
    with run_overrides.applied(
        run_overrides.RunOverrides(
            provider=provider_override,
            spend_max_usd_per_run=spend_max_usd_per_run_override,
            spend_drain_budget=spend_drain_budget,
        )
    ), _restoring_signals(saved_handlers):
        return _run_pipeline(
            store,
            raw_location=raw_location,
            wiki_location=wiki_location,
            dry_run=dry_run,
            max_files=max_files,
            max_api_calls=max_api_calls,
            max_runtime=max_runtime,
            cluster_only=cluster_only,
            merge_only=merge_only,
            strict_budget=strict_budget,
            batch_mode=batch_mode,
            retire=retire,
            live_session_guard=live_session_guard,
            push_after_run=push_after_run,
            pull_before_run=pull_before_run,
            projects_root=projects_root,
            install_signal_handlers=install_signal_handlers,
            changed_paths=changed_paths,
            entity_changed_paths=entity_changed_paths,
            full_compile=full_compile,
            now=now,
            heartbeat=heartbeat,
            out_run_stats=out_run_stats,
            lock=lock,
            allow_degraded=allow_degraded,
            run_type=run_type,
            staged_import=staged_import,
            targeted=targeted,
            cache_dir=cache_dir,
            poll_only=poll_only,
            started_monotonic=started_monotonic,
            startup_clock=startup_clock,
            raw_folder=raw_folder,
        )



@contextlib.contextmanager
def _restoring_signals(saved: Sequence[tuple[int, Any]]) -> Iterator[None]:
    try:
        yield
    finally:
        for signum, handler in saved:
            if handler is None:
                continue
            try:
                signal.signal(signum, handler)
            except ValueError:  # not the main thread: nothing was installed
                pass


def _run_wiki_scans(ctx: RunContext) -> int | None:
    """The three proposal-only wiki scans, in their fixed order.

    athenaeum#1170 name collisions (deterministic), athenaeum#1577 qualified
    names (deterministic), then the athenaeum#290 wiki-page dedup pass, whose
    return is an exit code when a ``merge_only`` / ``cluster_only`` run must
    stop at the deadline right after it.
    """
    _timed_phase(ctx, "name_collision", _run_name_collision_phase)
    _timed_phase(ctx, "qualified_name", _run_qualified_name_phase)
    return _timed_phase(ctx, "wiki_dedup", _run_wiki_dedup_phase)


def _run_pipeline(
    store: _storage.StorageFacade,
    *,
    raw_location: str | None = None,
    wiki_location: str | None = None,
    dry_run: bool = False,
    max_files: int | None = None,
    max_api_calls: int | None = None,
    max_runtime: int | None = None,
    cluster_only: bool = False,
    merge_only: bool = False,
    strict_budget: bool = False,
    batch_mode: bool | None = None,
    retire: bool | None = None,
    live_session_guard: bool | None = None,
    push_after_run: bool | None = None,
    pull_before_run: bool | None = None,
    projects_root: Path | None = None,
    install_signal_handlers: bool = False,
    changed_paths: set[Path] | None = None,
    entity_changed_paths: set[Path] | None = None,
    full_compile: bool = False,
    now: datetime | None = None,
    heartbeat: Callable[[], None] | None = None,
    out_run_stats: dict[str, Any] | None = None,
    lock: Any = None,
    allow_degraded: bool = False,
    run_type: str | None = None,
    staged_import: bool = False,
    targeted: bool = False,
    cache_dir: Path | None = None,
    poll_only: bool = False,
    started_monotonic: float | None = None,
    startup_clock: tuple[float, float] | None = None,
    raw_folder: str | None = None,
) -> int:
    """The body of :func:`run`: the ordered phases, with run-scoped overrides already held."""
    if started_monotonic is None:
        started_monotonic = time.monotonic()
    startup = startup_clock or phase_clock()
    # athenaeum#3919: the run's one store, and the locations of its wiki and raw
    # intake. The folders below are what those locations are, for the path-based code.
    knowledge_res = _storage.Resolved(store, None)
    raw_res = _storage.Resolved(store, raw_location or _storage.DEFAULT_ADAPTER_NAME)
    wiki_res = _storage.Resolved(store, wiki_location or _storage.DEFAULT_ADAPTER_NAME)
    knowledge_root = _root_arg(store, "knowledge_root")
    raw_root = _root_arg(store, "raw_root", location=raw_res.location)
    wiki_root = _root_arg(store, "wiki_root", location=wiki_res.location)
    # Issue athenaeum#540 (M25): stamp a fresh per-run correlation id so every log line
    # this run emits carries the same id (via the logconf run-id filter) — even
    # in a long-lived process that performs several runs — making a run's lines
    # attributable and untangleable from an overlapping run's.
    from athenaeum.logconf import new_run_id

    new_run_id()
    # Issue athenaeum#1620: reset the T1-screened/unscreened census at the top of
    # every run, same reasoning as `new_run_id()` immediately above — a
    # long-lived process performing several runs must not let one run's
    # counts bleed into the next. Covers the merge-only early-return path
    # too (`_run_merge_only_phase` is dispatched later in this same call),
    # since this reset happens before that dispatch.
    reset_t1_census()
    # athenaeum#3168: the per-rule discard counters are run-scoped, same reasoning.
    reset_discard_counts()
    reset_blank_identity_pages()
    reset_vault_page_counts()

    # Issue athenaeum#546: run() is now the ORDERED SEQUENCE of named phase calls over
    # one shared, mutable RunContext (see the class docstring above) — a
    # future phase reorder (issue athenaeum#461-style) is a code change here, not an
    # inline comment. Every phase function mutates `ctx` in place; nothing is
    # snapshot-copied, so a later phase always observes an earlier phase's
    # mutations exactly as the original single-frame locals did.
    if targeted:
        # Issue athenaeum#3223: a leased (batch) file is not compiled this run.
        batch_mode = False
    ctx = RunContext(
        raw_root=raw_root,
        wiki_root=wiki_root,
        knowledge_root=knowledge_root,
        dry_run=dry_run,
        max_files=max_files,
        max_api_calls=max_api_calls,
        max_runtime=max_runtime,
        cluster_only=cluster_only,
        merge_only=merge_only,
        strict_budget=strict_budget,
        batch_mode=batch_mode,
        retire=retire,
        live_session_guard=live_session_guard,
        staged_import=staged_import,
        push_after_run=push_after_run,
        pull_before_run=pull_before_run,
        projects_root=projects_root,
        install_signal_handlers=install_signal_handlers,
        changed_paths=changed_paths,
        full_compile=full_compile,
        now=now,
        heartbeat=heartbeat,
        out_run_stats=out_run_stats,
    )
    ctx.skip_entity_tiers = cluster_only or merge_only
    ctx.scans_after_compile = not ctx.skip_entity_tiers
    # Issue athenaeum#900: the caller's own new raw files, seeded ahead of the
    # backlog by the entity phase. Set after construction (rather than as a
    # constructor arg) to keep the positional field order of this long
    # dataclass untouched.
    ctx.entity_changed_paths = entity_changed_paths
    ctx.targeted = targeted
    ctx.poll_only = poll_only
    #: A targeted run and a batch poll both leave the corpus-wide phases alone.
    narrow = targeted or poll_only
    ctx.cache_dir = cache_dir
    # athenaeum#3919: same "set after construction" rationale.
    ctx.knowledge_res = knowledge_res
    ctx.wiki_res = wiki_res
    ctx.raw_res = raw_res
    ctx.raw_folder = raw_folder
    # Issue athenaeum#1135: same "set after construction" rationale as
    # ``entity_changed_paths`` above.
    ctx.allow_degraded = allow_degraded
    # Issue athenaeum#1136: same rationale; resolved (CLI arg > env > default)
    # by ``_resolve_run_config`` below, alongside batch_mode/max_runtime/etc.
    ctx.run_type = run_type
    ctx.lock = lock
    ctx.api_key = os.environ.get("ANTHROPIC_API_KEY")
    ctx.config = load_config(knowledge_root)

    # athenaeum#3168: with value routing on, a class with no storage.routes rule
    # is refused at load, before anything is compiled.
    try:
        refuse_unrouted_value_classes(ctx.config)
    except SensitivityRoutingError as exc:
        log.error("sensitivity routing: %s", exc)
        return 1

    # athenaeum#3170: undeclared vault data is refused at load, before anything
    # is compiled or any correction is processed. The message prints the rules.
    from athenaeum.vault_declaration import refuse_if_undeclared

    if refuse_if_undeclared(ctx.config, store) is not None:
        return 1

    # athenaeum#3178: a non-boolean librarian.hold_unscreened_raw is a configuration error.
    try:
        resolve_hold_unscreened_raw(ctx.config)
    except StorageConfigError as exc:
        log.error("%s", exc)
        return 1

    # Issue athenaeum#2933 / athenaeum#2988: resolve the owner's declared store
    # rights once, at run start, for every configured surface. They are logged
    # and held for the write guard (access S3); any failure is swallowed so a
    # broken declaration cannot stop a run (the guard holds it as reader only).
    try:
        from athenaeum.config import resolve_owner_asserter
        from athenaeum.storage import available_adapters, gathered_surface_mounts
        from athenaeum.store_rights import record_run_start_rights

        record_run_start_rights(
            (
                wiki_root,
                knowledge_root,
                *(
                    a.resolve_root(knowledge_root)
                    for a in available_adapters(ctx.config).values()
                ),
            ),
            resolve_owner_asserter(ctx.config),
        )
        # Issue athenaeum#2989 (access S4): a declared store this install cannot
        # read is not mounted. Report it per store in the run summary and the log.
        from athenaeum.store_rights import run_start_mounts

        for _name, _state in run_start_mounts(
            gathered_surface_mounts(knowledge_root, ctx.config),
            resolve_owner_asserter(ctx.config),
        ).items():
            if _state.refusal:
                ctx.surface_sync.record((_name,), "mount", "skipped", _state.refusal)
    except Exception:
        log.warning("store rights: run-start resolution failed", exc_info=True)

    # Phase: git precondition + config resolution (provider, budgets,
    # retire/push/pull opt-ins) — any failure here is a clean run failure.
    log_phase_done("startup", startup)

    _rc = _timed_phase(ctx, "preconditions", _run_preconditions)
    if _rc is not None:
        return _rc
    config_clock = phase_clock()
    _rc = _resolve_run_config(ctx)
    log_phase_done("run_config", config_clock)
    if _rc is not None:
        return _rc

    # Phase: pre-run git VCS I/O (optional pull, HEAD capture).
    _timed_phase(ctx, "git_vcs_io", _run_git_vcs_io)

    # Phase: build the shared LLM client, seed `usage`, arm the run-level
    # wall-clock deadline.
    _arm_run_deadline(ctx)
    ctx.pre_deadline_secs = time.monotonic() - started_monotonic
    if install_signal_handlers and not dry_run:
        _install_interrupt_guard(ctx)
    _reconcile_batch_spend(ctx)  # athenaeum#4188: before any ceiling check

    # Phase: shape-rule engine (issue athenaeum#901) -- deterministic, LLM-free,
    # own runtime share. Ordered BEFORE the field-correction phase (next):
    # a rule's `emit` disposition compiles a foreign record into a
    # correction batch written into raw/<source>/, and that batch must be
    # visible to the correction phase's OWN fresh raw_root walk later in
    # THIS SAME RUN -- see `_run_shape_rule_phase`'s docstring.
    if not narrow:
        _timed_phase(ctx, "shape_rule", _run_shape_rule_phase)

    # Phase: unrecognised-raw-intake audit (issue athenaeum#836) -- deterministic,
    # LLM-free, unbudgeted (see `_run_intake_audit_phase`'s docstring for
    # why). Ordered right after shape-rules so a batch that phase just
    # compiled is already visible to this phase's correction-batch
    # exclusion check, and before the correction/entity/auto-memory phases
    # since none of them can affect which raw files are UNRECOGNISED (they
    # only ever act on files those phases' OWN discovery already claims).
    if not narrow:
        _timed_phase(ctx, "intake_audit", _run_intake_audit_phase)

    # Phase: configurable raw-intake size ceilings, per-file and per-source
    # aggregate (issue athenaeum#1269) -- deterministic, LLM-free, unbudgeted,
    # same read-only-audit-of-raw_root family as intake-audit above and
    # ordered right after it for that reason alone; detect-and-report only,
    # never blocks intake, moves a file, or writes an exempt row (see
    # `_run_raw_retention_phase`'s docstring).
    if not narrow:
        _timed_phase(ctx, "raw_retention", _run_raw_retention_phase)

    # Phase: field-correction fast path (issue athenaeum#797) -- deterministic,
    # LLM-free, own runtime share. Ordered here (after the deadline is armed,
    # before the entity tier phase) per docs/design/field-corrections.md §10.1 so an
    # entity-phase overrun never starves this cheap path.
    if not narrow:
        _timed_phase(ctx, "correction", _run_correction_phase)

    # Phase: a store's raw intake on this install (athenaeum#3000) -- deterministic,
    # LLM-free; the discovery that feeds classify skips raw/_stores/.
    if not narrow:
        _timed_phase(ctx, "store_intake", _run_store_intake_phase)

    # Phase: athenaeum#4229 -- a record's do-not-email mark onto the entity's page.
    if not narrow:
        _timed_phase(ctx, "do_not_email_copy", _run_do_not_email_copy_phase)

    # Phase: OS signal handling is installed/removed INSIDE the entity-tier
    # phase below (`_run_entity_tier_phase`), not as its own standalone
    # phase — its install/removal timing relative to deadline arming (just
    # above) and the tier loop (which it wraps) is load-bearing and MUST NOT
    # shift; see that function's docstring.

    # Phase: athenaeum#1170 nightly name-collision scan — a fully independent
    # sibling of the wiki-dedup pass immediately below, called BEFORE it
    # (deterministic/zero-cost, never folded into the expensive vector/LLM
    # dedup pass; see _run_name_collision_phase's docstring).
    #
    # Compiling the backlog comes first. On an ordinary run these three scans
    # (name collisions, qualified names, wiki dedup) run AFTER the entity tier
    # and auto-memory, further down: each reads the compiled wiki and writes
    # proposals for the decision queue (folding a pair itself only where an
    # operator opted in), so nothing the compile phases do this run depends
    # on them, and ahead of the entity tier they spent its window before it
    # claimed a file. A ``merge_only`` / ``cluster_only`` run has no entity
    # tier and keeps them here.
    if not ctx.scans_after_compile and not narrow:
        _rc = _run_wiki_scans(ctx)
        if _rc is not None:
            return _rc

    if merge_only:
        # merge_only short-circuits the rest of the pipeline entirely.
        return _timed_phase(ctx, "merge_only", _run_merge_only_phase)

    # Issue athenaeum#461: shared state hoisted above BOTH the entity phase and the
    # auto-memory block. Safe defaults so the finalize return-code logic
    # (deadline_tripped / failed_files / deferred_refs) is well-defined even
    # on cluster_only (which skips the entity phase entirely) and on an
    # empty raw intake (which falls through to auto-memory instead of
    # returning early). `RunContext` field defaults already cover these; no
    # explicit reset needed here.

    # Phase: the ENTITY tier loop (tier1-4 routing INCLUDING the Batch API
    # fan-out branch), ahead of auto-memory so it claims the shared deadline
    # / budget first (issue athenaeum#461).
    if ctx.scans_after_compile and not narrow:
        _timed_phase(ctx, "name_collision_automerge", _run_name_collision_automerge_phase)
    _timed_phase(ctx, "entity_tier", _run_entity_tier_phase)
    _note_entity_pace(ctx)

    # Phase: auto-memory block (C1 discover + C2 cluster / C3 merge / C4
    # detect, retire, athenaeum#188 reresolve) — skipped entirely if the entity loop
    # already tripped the wall-clock deadline.
    if not ctx.deadline_tripped and not narrow:
        _rc = _timed_phase(ctx, "auto_memory", _run_auto_memory_phase)
        if _rc is not None:
            return _rc

    if narrow:
        # Issue athenaeum#3223: nothing after the entity loop touches files the
        # caller did not name; go straight to finalize (spend ledger, exit codes).
        return _timed_phase(ctx, "finalize", _run_finalize_phase)

    # Phases: the proposal-only wiki scans, after the compile phases (see the
    # note at their old position above). Each is skipped once the run deadline
    # has passed, and on a triggered tick when it has nothing new to do.
    if ctx.scans_after_compile:
        _run_wiki_scans(ctx)

    if cluster_only:
        # Same contract as the merge-only early return above: a clean
        # cluster-only run must not preserve a stale deferred manifest.
        if not dry_run:
            _w, _l = wiki_res.store, wiki_res.location
            _clear_stale_deferred_manifest(_w, location=_l, raw_folder=raw_folder)
            _sweep_pending_batch_leases()
        # Resolved to a concrete bool by ``_resolve_run_config`` above (athenaeum#546:
        # narrows ``bool | None`` — never fires for a valid run).
        assert ctx.push_after_run is not None
        _maybe_push_after_run(
            _knowledge_store(ctx),
            config=ctx.config,
            push_after_run=ctx.push_after_run,
            dry_run=dry_run,
            head_at_start=ctx.head_at_start,
            surface_sync=ctx.surface_sync,
        )
        ctx.emit_run_summary()  # issue athenaeum#464
        return 0

    # Phase: rule-proposal detector wiring (issue athenaeum#1063) — config-gated
    # OFF by default, so a no-op for every run until an operator opts in. Runs
    # here (after auto-memory, immediately before finalize; NOT reached by
    # merge_only or cluster_only, which both already returned above) rather
    # than alongside the deterministic shape-rules/corrections/intake-audit
    # phases earlier in the run — see `_run_rule_proposal_phase`'s docstring
    # for the full ordering + deadline rationale.
    _timed_phase(ctx, "rule_proposal", _run_rule_proposal_phase)

    # Phase: bounded nightly stale-page re-audit drain (issue athenaeum#1630) —
    # config-gated OFF by default (`audit.nightly_max_pages` unset), same
    # "no-op until an operator opts in" contract as rule-proposals directly
    # above, and run right after it for the identical reason: both are
    # opt-in, unattended LLM-spend phases that must run LAST, after
    # entity/auto-memory have already spent whatever `ctx.run_deadline`
    # allowed — see `_run_audit_nightly_drain_phase`'s own docstring.
    _timed_phase(ctx, "audit_nightly_drain", _run_audit_nightly_drain_phase)

    # Phase: the nightly page-recompile pass (issue athenaeum#2547, and
    # issue athenaeum#2549 for the auto-apply its default mode now does) —
    # the ONE phase in this late family that is ON by default, because until
    # it landed nothing in the nightly run acted on an oversized page at all
    # (operator ruling on athenaeum#2525). Its off switch is
    # `librarian.page_recompile.mode: off`; its default mode (`auto`)
    # applies a validated structure-only plan with no decision item, and
    # still writes no page outside that class without an operator's answer.
    # Runs here, after entity/auto-memory and immediately before finalize,
    # and is not reached by a merge_only/cluster_only run — see
    # `_run_page_recompile_phase`'s own docstring for the full ordering,
    # deadline and no-reserved-share rationale.
    _timed_phase(ctx, "page_recompile", _run_page_recompile_phase)

    # Phase: self-tuning loop mining + dimension-proposal drafting (issue
    # athenaeum#2020) — config-gated OFF by default
    # (`librarian.signal_mining.enabled`), same "no-op until an operator
    # opts in" contract as rule-proposals/audit-nightly-drain directly
    # above, and run right after them for the identical reason: all three
    # are opt-in phases that must run LAST, after entity/auto-memory have
    # already spent whatever `ctx.run_deadline` allowed — see
    # `_run_signal_mining_phase`'s own docstring.
    _timed_phase(ctx, "signal_mining", _run_signal_mining_phase)

    # Phase: sibling self-tuning-loop drafters (issues athenaeum#2019 /
    # athenaeum#2018, plus athenaeum#2219's attribution-threshold drafter
    # inside `_run_auto_apply_proposals_phase` itself -- same gate, same
    # call position, no second phase) -- same master key as
    # `_run_signal_mining_phase` directly above, run right after it for the
    # identical reason (both opt-in, zero-cost-until-enabled, LAST in the
    # run).
    _timed_phase(ctx, "tier_movement_proposals", _run_tier_movement_proposals_phase)
    _timed_phase(ctx, "auto_apply_proposals", _run_auto_apply_proposals_phase)

    # Phase: shadow attribution escalation (issue athenaeum#2212) — DEFAULT
    # OFF (`librarian.attribution.escalate`), same opt-in contract as the
    # three phases directly above, and LAST for the same reason plus one of
    # its own: it must run after EVERY writer, because design
    # `attribution-verification.md` §9.1 requires observe mode to leave each
    # writer's output unchanged, and it reads the suspects THIS run's writers
    # just parked. See `_run_attribution_shadow_phase`'s own docstring.
    _timed_phase(ctx, "attribution_shadow", _run_attribution_shadow_phase)

    # Phase: finalize (spend summary + ledger, post-run push, page-size
    # guardrail, pending-merge revalidation advisor, summary emit, drain
    # advisory, terminal return-code selection).
    return _timed_phase(ctx, "finalize", _run_finalize_phase)


# ---------------------------------------------------------------------------
# On-demand ingest (issue athenaeum#349) — manual/escape-hatch compile of new/changed
# raw intake, with a content-hash stamp manifest so an incremental run is a
# fast no-op when nothing has changed since the last successful ingest. The
# SessionEnd path (issue athenaeum#350) reuses `ingest()` directly.
# ---------------------------------------------------------------------------

#: Stamp-manifest filename recording the raw-intake content hashes seen by the
#: last successful ingest. Lives in the cache dir alongside the athenaeum#348 index
#: manifests (kept out of the knowledge git repo). Shape mirrors the search
#: manifests: ``{"version": 1, "hashes": {relpath: sha256}}``.
INGEST_MANIFEST_NAME = "ingest-manifest.json"


@dataclass
class IngestResult:
    """Summary of an :func:`ingest` invocation (issue athenaeum#349).

    ``new_or_changed`` is the count of raw files added/changed versus the
    last ingest stamp (scoped to ``session`` when given); compile intake only --
    ``raw/answers/`` and ``librarian.non_intake_sources`` are not counted (issue
    athenaeum#3399). ``compiled`` is the
    number of raw files actually consumed (compiled into the wiki and removed
    from the intake queue) this run. ``noop`` is True when an incremental run
    found nothing new and skipped the compile entirely. ``exit_code``
    propagates the underlying compile's exit status.
    """

    mode: str
    new_or_changed: int
    compiled: int
    noop: bool
    exit_code: int
    duration_ms: int
    session: str | None = None
    #: Issue athenaeum#3223: one ``{"ref", "outcome", "reason"}`` row per file a
    #: ``--raw`` ingest was asked to compile. ``None`` on every other ingest, so
    #: their summary is byte-identical to before.
    file_outcomes: list[dict[str, Any]] | None = None
    #: Issue athenaeum#4159: ``{owner: count}`` of counted files still waiting
    #: after this call, and ``{reason: count}`` of files left out of the count
    #: because no phase will compile them. Omitted from the summary when empty.
    waiting: dict[str, int] | None = None
    set_aside: dict[str, int] | None = None
    #: Issue athenaeum#3399: ``{phase: {"wall_s", "cpu_s"}}`` for each librarian
    #: phase the compile ran. ``None`` when no compile ran (a no-op or a
    #: dry-run preview), so those summaries stay byte-identical to before.
    phase_durations: dict[str, dict[str, float]] | None = None
    #: athenaeum#4192: a raw file left the queue or was compiled in place. A run
    #: with this unset did nothing (nothing new, a batch still in flight, a
    #: failed poll), whatever its exit code. Not part of the summary.
    did_work: bool = False
    #: athenaeum#4192: waiting files the next tick could take now (not leased to
    #: a batch, orphan-held, stuck, refused or backing off). Not in the summary.
    #: athenaeum#4192: only collected pending batches.
    poll_only: bool = False
    takeable: int = 0

    def summary(self) -> dict[str, object]:
        """One-line JSON-serializable summary (counts + duration)."""
        data: dict[str, object] = {
            "command": "ingest",
            "mode": self.mode,
            "new_or_changed": self.new_or_changed,
            "compiled": self.compiled,
            "noop": self.noop,
            "duration_ms": self.duration_ms,
            "exit_code": self.exit_code,
        }
        if self.session is not None:
            data["session"] = self.session
        if self.file_outcomes is not None:
            data["files"] = [dict(o) for o in self.file_outcomes]
        if self.waiting:
            data["waiting"] = dict(self.waiting)
        if self.set_aside:
            data["set_aside"] = dict(self.set_aside)
        if self.phase_durations is not None:
            data["phase_durations"] = {k: dict(v) for k, v in self.phase_durations.items()}
        return data


class RawTargetError(ValueError):
    """A ``--raw`` target that must be refused, e.g. one outside the raw root (athenaeum#3223)."""


_GLOB_META = frozenset("*?[")


def _glob_raw_names(
    store: _storage.StorageFacade,
    prefix: str,
    rest: Sequence[str],
    *,
    location: str | None = None,
) -> list[str]:
    """Names under the raw directory that glob *rest* matches below the directory *prefix*.

    *store* at *location* names the raw directory (athenaeum#3917).

    ``*`` and ``?`` stay inside one path segment and ``**`` spans directories, as in
    ``glob``; a hidden segment matches only a pattern segment that starts with a dot.
    The names come from the storage listing, so a symlink leading out of the directory is
    not listed (a target that names such a link literally is checked by its caller).
    """
    if not rest:
        return []
    pattern = "/".join(rest)
    start = "" if prefix in ("", ".") else prefix.rstrip("/") + "/"
    wants_hidden = any(seg.startswith(".") for seg in rest)
    deep = "**" in rest or len(rest) > 1
    found: list[str] = []
    try:
        root = _root_arg(store, "raw_root", location=location)
    except TypeError:  # a path the seam refuses lists nothing, as a storage refusal does
        return []
    try:
        listed = _storage.dir_view(root).files.list(start, recursive=deep)
    except _STORAGE_REFUSALS:
        return []
    for meta in listed:
        name = meta.key.name
        relative = name[len(start) :]
        if not PurePosixPath(relative).full_match(pattern, case_sensitive=True):
            continue
        if not wants_hidden and any(seg.startswith(".") for seg in relative.split("/")):
            continue
        found.append(name)
    return sorted(found)


def resolve_raw_targets(
    store: _storage.StorageFacade = _MISSING,
    targets: Sequence[str] = _MISSING,
    *,
    location: str | None = None,
) -> tuple[list[Path], list[str]]:
    """Resolve ``--raw`` paths and globs against *raw_root* (athenaeum#3223).

    A relative target is taken relative to *raw_root*; an absolute one must
    already lie inside it. Returns ``(files, unmatched)``: the sorted, de-duplicated
    resolved files, and the targets that matched no file (reported ``not-found``
    by the caller, never dropped silently). Only files count -- a target that
    matches just a directory matches nothing.

    Raises :class:`RawTargetError` for a target that reaches outside *raw_root*:
    an absolute path elsewhere, a ``..`` segment that climbs out, a ``..`` after a
    glob character (which cannot be checked before expansion), or a match whose
    real path (symlinks followed) lies outside.
    """
    _require("resolve_raw_targets", targets=targets)
    raw_root = _root_arg(store, "raw_root", location=location)
    root = _resolved(raw_root)
    files: set[Path] = set()
    unmatched: list[str] = []
    for target in targets:
        if not target or not target.strip():
            raise RawTargetError("empty --raw target")
        parts = Path(target).parts
        literal: list[str] = []
        past_meta = False
        for part in parts:
            if past_meta or _GLOB_META & set(part):
                past_meta = True
                if part == "..":
                    raise RawTargetError(
                        f"--raw target {target!r} has '..' after a glob; name the "
                        "directory explicitly so it can be checked against the raw root"
                    )
                continue
            literal.append(part)
        base = Path(*literal) if literal else Path()
        anchored = base if base.is_absolute() else root / base
        # An absolute path may reach the raw root through a symlink, so an
        # absolute base is compared by its real path (Seer review on PR
        # athenaeum#3311); a relative one is lexically normalised first, so a
        # ``..`` that climbs out is refused even when it would land back inside.
        checked = (
            _resolved(anchored) if base.is_absolute() else Path(os.path.normpath(anchored))
        )
        try:
            checked.relative_to(root)
        except ValueError:
            raise RawTargetError(
                f"--raw target {target!r} is outside the raw root ({root}); only "
                "files under the raw root can be compiled on demand"
            ) from None
        # A file whose literal name holds a glob character (``notes[1].md``)
        # names itself; it is not a pattern (Seer review on PR athenaeum#3311).
        literal_hit = Path(target) if Path(target).is_absolute() else root / target
        hits = (
            [str(literal_hit)]
            if _path_is_file(literal_hit)
            else [
                str(root / name)
                for name in _glob_raw_names(
                    store,
                    checked.relative_to(root).as_posix(),
                    parts[len(literal) :],
                    location=location,
                )
            ]
        )
        matched: list[Path] = []
        for hit in hits:
            real = _resolved(Path(hit))
            try:
                real.relative_to(root)
            except ValueError:
                raise RawTargetError(
                    f"--raw target {target!r} resolves to {hit!r}, outside the "
                    f"raw root ({root})"
                ) from None
            if _path_is_file(real):
                matched.append(real)
        if matched:
            files.update(matched)
        else:
            unmatched.append(target)
    return sorted(files), unmatched


#: Keywords ``ingest`` and ``session_end`` once took, or that only ``run`` takes;
#: their ``**run_kwargs`` would otherwise swallow them (athenaeum#3919).
_ROOT_ARGUMENTS = (
    "raw_store",
    "wiki_store",
    "raw_root",
    "wiki_root",
    "knowledge_root",
    "raw_folder",
    "raw_location",
)


def _refuse_root_arguments(function: str, run_kwargs: dict[str, Any]) -> None:
    """Raise ``TypeError`` for a root keyword, or one :func:`run` does not take, in *run_kwargs*."""
    named = [name for name in _ROOT_ARGUMENTS if name in run_kwargs]
    if named:
        raise TypeError(
            f"{function}() got an unexpected keyword argument {named[0]!r}: pass the "
            "open store and name a wiki location with wiki_location "
            "(athenaeum#3919)"
        )
    # A keyword run() does not take is refused here, at entry, so a misspelling
    # fails a dry run too: a dry run (or a no-op incremental pass) may never
    # call run() at all.
    params = inspect.signature(run).parameters
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        unknown = sorted(name for name in run_kwargs if name not in params)
        if unknown:
            raise TypeError(f"{function}() got an unexpected keyword argument {unknown[0]!r}")



def _ingest_raw_targets(
    store: _storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    targets: Sequence[str],
    manifest_path: Path,
    dry_run: bool,
    run_kwargs: dict[str, Any],
) -> IngestResult:
    """The ``--raw`` branch of :func:`ingest` (issue athenaeum#3223).

    Compiles only the named raw files through :func:`run` in targeted mode. It
    deliberately bypasses the two early returns of the incremental path: the
    incremental no-op gate (the named files are compiled whether or not the stamp
    has seen them) and the manifest-only dry-run preview (so ``dry_run`` calls
    ``run(dry_run=True)`` and each file gets a real outcome). Nothing is hashed
    beyond the named files.

    The stamp rule is :func:`ingest`'s own: a file that left the intake queue is
    stamped, merged into the existing stamp; a retained, deferred, failed or held
    file stays on disk and stays unstamped. A dry run and a nonzero compile never
    stamp.
    """
    _wiki_at, _wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    raw_at = _storage.Resolved(store, _storage.DEFAULT_ADAPTER_NAME)
    start = time.monotonic()
    files, unmatched = resolve_raw_targets(raw_at.store, targets, location=raw_at.location)
    outcomes: list[dict[str, Any]] = [
        {
            "ref": t,
            "path": t,
            "outcome": "not-found",
            "reason": "matched no file under the raw root",
        }
        for t in unmatched
    ]
    run_kwargs.pop("changed_paths", None)
    run_kwargs.pop("entity_changed_paths", None)
    run_kwargs.pop("targeted", None)
    exit_code = 0
    before: dict[str, str] = {}
    if files:
        for fpath in files:
            try:
                rel = fpath.relative_to(_resolved(knowledge_root)).as_posix()
                before[rel] = hashlib.sha256(_read_bytes(fpath)).hexdigest()
            except (ValueError, OSError):
                continue
        run_stats: dict[str, Any] = {}
        exit_code = run(
            store,
            wiki_location=wiki_location,
            dry_run=dry_run,
            entity_changed_paths=set(files),
            targeted=True,
            out_run_stats=run_stats,
            **run_kwargs,
        )
        outcomes.extend(run_stats.get("file_outcomes") or [])
    known = {str(o.get("path")) for o in outcomes}
    for fpath in files:
        ref = _raw_target_ref(raw_at.store, fpath, location=raw_at.location)
        if ref not in known:
            # The run ended before reaching the file (a refusal or an early
            # return): say so rather than leave it silent.
            outcomes.append(
                {
                    "ref": ref,
                    "path": ref,
                    "outcome": "deferred",
                    "reason": "run ended before this file",
                }
            )
    processed = [rel for rel in before if not _path_exists(_resolved(knowledge_root) / rel)]
    if exit_code == 0 and not dry_run and processed:
        stamp = dict(_load_ingest_manifest(manifest_path) or {})
        stamp_stats = dict(_load_ingest_manifest_stats(manifest_path))
        for rel in processed:
            stamp[rel] = before[rel]
        stamp_stats = {k: v for k, v in stamp_stats.items() if k in stamp}
        _write_ingest_manifest(
            manifest_path,
            stamp,
            stats=stamp_stats,
            set_aside={
                k: v
                for k, v in _load_reported_set_aside(manifest_path).items()
                if k not in processed
            },
            excluded={
                k: v for k, v in _load_excluded(manifest_path).items() if k not in processed
            },
        )
    return IngestResult(
        mode="targeted",
        new_or_changed=len(files),
        compiled=len(processed),
        noop=False,
        exit_code=exit_code,
        duration_ms=int((time.monotonic() - start) * 1000),
        file_outcomes=outcomes,
    )


def _resolve_cache_dir(cache_dir: Path | None) -> Path:
    """Resolve the athenaeum cache dir (arg > env > ``~/.cache/athenaeum``).

    Thin wrapper over :func:`athenaeum.config.resolve_cache_dir` (issue athenaeum#521):
    the canonical resolver lives in ``config`` so every site agrees.
    """
    return _resolve_cache_dir_config(cache_dir)


#: Issue athenaeum#3399: raw source directories that are not compile intake (see
#: :func:`_raw_hash_snapshot`). Mirrors ``intake.discover_raw_files``'s hardcoded skip.
_RAW_SNAPSHOT_SKIP_SOURCES: frozenset[str] = frozenset({"answers"})


def _raw_hash_snapshot(
    raw_store: _storage.StorageFacade,
    store: _storage.StorageFacade,
    *,
    session: str | None = None,
    prior_stats: dict[str, tuple[int, int, str]] | None = None,
    out_stats: dict[str, tuple[int, int]] | None = None,
    skip_sources: Collection[str] = _RAW_SNAPSHOT_SKIP_SOURCES,
    raw_location: str | None = None,
) -> dict[str, str]:
    """Map ``relpath -> sha256`` for every raw intake ``*.md`` under *raw_root*.

    Issue athenaeum#3399: files under a ``raw/<source>/`` directory named in
    *skip_sources* are not listed. The default skips ``answers`` -- decision-answer
    records that ``discover_raw_files`` never feeds to a compile and that
    ``apply_decision_answers`` consumes in place and never deletes, so they could
    never be stamped and made ``new_or_changed`` a permanent ~4,400. ``ingest``
    also passes the operator's ``librarian.non_intake_sources``.

    Keys are POSIX paths relative to *knowledge_root* so the stamp manifest is
    stable regardless of the absolute checkout location. ``.gitkeep`` and
    per-scope ``MEMORY.md`` index files are skipped — they are not intake.
    When *session* is given, only files whose frontmatter ``originSessionId``
    matches are included (the per-session incremental gate athenaeum#350 needs).
    Unreadable files are skipped.

    Issue athenaeum#370 stat pre-filter: ``prior_stats`` maps ``relpath ->
    (mtime_ns, size, hash)`` from the last ingest manifest. When a file's
    ``(mtime_ns, size)`` matches AND no ``session`` filter is active, the stored
    hash is reused without reading the body. A ``session`` filter still reads
    every file (it must parse ``originSessionId``) but reuses those bytes for the
    hash. ``out_stats``, when provided, collects ``relpath -> (mtime_ns, size)``
    for every included file so the caller can persist it for the next run.
    """
    raw_root = _root_arg(raw_store, "raw_root", location=raw_location)
    knowledge_root = _root_arg(store, "knowledge_root")
    snapshot: dict[str, str] = {}
    if not _path_exists(raw_root):
        return snapshot
    raw_view = _storage.dir_view(raw_root)
    for fpath in sorted(
        raw_root / _listed.key.name
        for _listed in raw_view.files.list("", pattern="*.md")
        if _listed.key.name.endswith(".md")
    ):
        if fpath.name == ".gitkeep" or fpath.name in _AUTO_MEMORY_SKIP_NAMES:
            continue
        if skip_sources:
            _parts = fpath.relative_to(raw_root).parts
            if len(_parts) > 1 and _parts[0] in skip_sources:
                continue
        try:
            st = _file_stamp(fpath)
        except OSError:
            continue
        mtime_ns, size = st.mtime_ns, st.size
        try:
            rel = fpath.relative_to(knowledge_root).as_posix()
        except ValueError:
            rel = str(fpath)
        prior = prior_stats.get(rel) if prior_stats else None
        if (
            session is None
            and prior is not None
            and prior[0] == mtime_ns
            and prior[1] == size
        ):
            # Content unchanged since last stamp — reuse the stored hash.
            snapshot[rel] = prior[2]
            if out_stats is not None:
                out_stats[rel] = (mtime_ns, size)
            continue
        try:
            data = _read_bytes(fpath)
        except OSError:
            continue
        if session is not None:
            meta, _ = parse_frontmatter(data.decode("utf-8", errors="replace"))
            if str((meta or {}).get("originSessionId") or "") != session:
                continue
        snapshot[rel] = hashlib.sha256(data).hexdigest()
        if out_stats is not None:
            out_stats[rel] = (mtime_ns, size)
    return snapshot


def _load_ingest_manifest(path: Path) -> dict[str, str] | None:
    """Load the ingest stamp's ``relpath -> hash`` map.

    Returns ``None`` when the manifest is absent/unreadable/malformed (no
    prior successful ingest — the incremental gate must NOT no-op), or the
    ``{relpath: hash}`` map (possibly empty) when a stamp exists.
    """
    data = _read_state(path)
    if data is None:
        return None
    if not isinstance(data, dict):
        return None
    hashes = data.get("hashes")
    if isinstance(hashes, dict):
        return {str(k): str(v) for k, v in hashes.items()}
    return {}


def _load_ingest_manifest_stats(path: Path) -> dict[str, tuple[int, int]]:
    """Load the ingest stamp's ``relpath -> (mtime_ns, size)`` stat map (athenaeum#370).

    Absent (a v1 manifest with no ``stats``) or malformed => ``{}``, which
    forces a one-time full read+hash of every raw file and upgrades the manifest
    to v2 on the next stamp. Rows that do not parse are skipped, never crashing.
    """
    data = _read_state(path)
    if data is None:
        return {}
    if not isinstance(data, dict):
        return {}
    stats = data.get("stats")
    if not isinstance(stats, dict):
        return {}
    out: dict[str, tuple[int, int]] = {}
    for k, v in stats.items():
        try:
            out[str(k)] = (int(v[0]), int(v[1]))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _state_for(path: Path) -> _storage_local.State:
    """The state kind behind the cache-dir stamp at *path* (named ``<cache_dir>/<name>``).

    The name is looked up through this module's own filename constants at call time, so a
    stamp is always the registered kind of the constant that names it.
    """
    kinds = {
        INGEST_MANIFEST_NAME: "ingest_manifest",
        AUTO_MEMORY_MANIFEST_NAME: "auto_memory_manifest",
        FULL_COMPILE_STAMP_NAME: "full_compile_stamp",
        REASONING_TRIGGER_STAMP_NAME: "reasoning_trigger_stamp",
        ANSWER_PASS_STAMP_NAME: "answer_pass_stamp",
        "spend-limit-notice.json": "spend_limit_notice",
    }
    return _storage_local.state(kinds[Path(path).name], cache_dir=Path(path).parent)


def _read_state(path: Path) -> Any | None:
    """The JSON value of the stamp at *path*; ``None`` when absent, unreadable or malformed."""
    try:
        found = _state_for(path).get()
    except (OSError, ValueError, KeyError, _storage_local.LocalRefusal):
        return None
    return None if found is None else found.value


def _write_state(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace the stamp at *path* with *payload* (insertion-ordered JSON)."""
    _state_for(path).put(payload, expect=_storage.ANY, sort_keys=False)


def _write_ingest_manifest(
    path: Path,
    hashes: dict[str, str],
    stats: dict[str, tuple[int, int]] | None = None,
    set_aside: dict[str, str] | None = None,
    excluded: dict[str, str] | None = None,
) -> None:
    """Atomically write the ingest stamp manifest (temp file + rename).

    ``stats`` (issue athenaeum#370) persists per-file ``(mtime_ns, size)`` so the next
    run's stat pre-filter can skip re-reading unchanged raw files. Bumped to
    ``version: 2`` when stats are written; ``hashes`` stays present for readers.
    """
    version = 2 if stats is not None else 1
    payload: dict[str, Any] = {"version": version, "hashes": hashes}
    if stats is not None:
        payload["stats"] = {k: [v[0], v[1]] for k, v in stats.items()}
    if set_aside:
        payload["set_aside"] = set_aside  # athenaeum#4159: already reported
    if excluded:
        payload["excluded"] = excluded  # athenaeum#4159: content and policy digests
    _write_state(path, payload)


# ---------------------------------------------------------------------------
# Live-client delta cadence (issue athenaeum#463, slice D of athenaeum#460). Two more cache-dir
# stamps, siblings of ``ingest-manifest.json`` (same "outside the knowledge git
# repo" rationale): a content-hash snapshot of the auto-memory intake (the
# delta baseline for computing ``changed_paths`` on the nightly run, which —
# unlike ingest/session_end — never received an explicit caller-supplied
# delta), and a "last successful whole-corpus auto-memory compile" stamp that
# drives the periodic full-compile reconciliation cadence.
# ---------------------------------------------------------------------------

#: Content-hash stamp over the auto-memory intake files, keyed by path relative
#: to ``knowledge_root`` (mirrors :data:`INGEST_MANIFEST_NAME`'s shape:
#: ``{"version": 1, "hashes": {relpath: sha256}}``). Used by
#: :func:`_auto_memory_changed_paths` to compute the nightly run's delta
#: baseline.
AUTO_MEMORY_MANIFEST_NAME = "auto-memory-manifest.json"

#: Stamp recording the LAST successful whole-corpus (non-delta) auto-memory
#: compile: ``{"at": <ISO-8601 UTC timestamp>, "head": <knowledge_root HEAD
#: sha or null>}``. ``at`` drives the :func:`athenaeum.config.
#: resolve_full_compile_every_days` cadence; ``head`` is audit-only.
FULL_COMPILE_STAMP_NAME = "full-compile-stamp.json"


def _auto_memory_hash_snapshot(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
) -> dict[str, str]:
    """Map ``relpath -> sha256`` for the given auto-memory intake files.

    Keys are POSIX paths relative to *knowledge_root*, mirroring
    :func:`_raw_hash_snapshot`'s shape so the two stamp families stay
    consistent. Takes the already-discovered/filtered
    :class:`AutoMemoryFile` list (issue athenaeum#278 ephemeral drop already applied)
    rather than re-walking the filesystem, so the hashed set is exactly what
    this run considers auto-memory intake. Unreadable files are skipped
    (best-effort, mirrors the ingest snapshot's tolerance).
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    snapshot: dict[str, str] = {}
    for am in auto_memory_files:
        try:
            data = _read_bytes(am.path)
        except OSError:
            continue
        try:
            rel = am.path.relative_to(knowledge_root).as_posix()
        except ValueError:
            rel = str(am.path)
        snapshot[rel] = hashlib.sha256(data).hexdigest()
    return snapshot


def _load_auto_memory_manifest(path: Path) -> dict[str, str] | None:
    """Load the auto-memory stamp's ``relpath -> hash`` map.

    Returns ``None`` when the manifest is absent/unreadable/malformed (no
    prior successful stamp — the delta baseline is unknown), or the
    ``{relpath: hash}`` map (possibly empty) when a stamp exists. Mirrors
    :func:`_load_ingest_manifest`.
    """
    data = _read_state(path)
    if data is None:
        return None
    if not isinstance(data, dict):
        return None
    hashes = data.get("hashes")
    if isinstance(hashes, dict):
        return {str(k): str(v) for k, v in hashes.items()}
    return {}


def _write_auto_memory_manifest(path: Path, hashes: dict[str, str]) -> None:
    """Atomically write the auto-memory stamp manifest (temp file + rename).

    Mirrors :func:`_write_ingest_manifest`.
    """
    payload: dict[str, Any] = {"version": 1, "hashes": hashes}
    _write_state(path, payload)


def _auto_memory_changed_paths(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
    manifest_path: Path,
) -> set[Path] | None:
    """Compute the nightly run's auto-memory delta baseline (issue athenaeum#463).

    Compares the current auto-memory intake hash snapshot against the loaded
    :data:`AUTO_MEMORY_MANIFEST_NAME` stamp. ``changed = added ∪
    (hash-differs)``. Deletion-only deltas count too: a file present in the
    prior manifest but absent from the current snapshot is included (by its
    prior, now-nonexistent absolute path) so its former cluster is still
    considered "touched" and recompiles — a member removal must recompile
    that cluster, not be silently ignored because the file itself is gone.

    Returns ``None`` when no prior manifest exists (unknown baseline — the
    caller's gate must fall back to whole-corpus; this run establishes the
    baseline via :func:`_write_auto_memory_manifest`). Returns a (possibly
    empty) absolute-path ``set[Path]`` otherwise — an empty set is a valid
    delta ("nothing changed"), distinct from ``None``.
    """
    knowledge_root = _root_arg(store, "knowledge_root")
    stored = _load_auto_memory_manifest(manifest_path)
    if stored is None:
        return None
    current = _auto_memory_hash_snapshot(auto_memory_files, store)
    changed: set[Path] = set()
    for rel, h in current.items():
        prior_h = stored.get(rel)
        if prior_h is None or prior_h != h:
            changed.add(_resolved(knowledge_root / rel))
    for rel in stored:
        if rel not in current:
            changed.add(_resolved(knowledge_root / rel))
    return changed


def _load_full_compile_stamp(path: Path) -> dict[str, Any] | None:
    """Load the last-whole-corpus-compile stamp (issue athenaeum#463).

    Returns ``None`` when absent/unreadable/malformed/missing ``at`` — treated
    by the caller as "never full-compiled" (a full compile is due). ``head``
    defaults to ``None`` when absent (pre-existing / hand-edited stamp).
    """
    data = _read_state(path)
    if data is None:
        return None
    if not isinstance(data, dict):
        return None
    at = data.get("at")
    if not isinstance(at, str) or not at:
        return None
    head = data.get("head")
    return {"at": at, "head": head if isinstance(head, str) else None}


def _write_full_compile_stamp(path: Path, at: datetime, head: str | None) -> None:
    """Atomically write the last-whole-corpus-compile stamp (issue athenaeum#463).

    ``at`` is stored as an ISO-8601 UTC timestamp (``%Y-%m-%dT%H:%M:%SZ``,
    matching the deferred-manifest convention at :func:`_write_deferred_manifest`
    et al.); ``head`` is the knowledge_root git HEAD sha (or ``None``) for
    audit purposes only — the cadence itself is timestamp-driven.
    """
    payload: dict[str, Any] = {
        "at": now_iso(at),
        "head": head,
    }
    _write_state(path, payload)


# ---------------------------------------------------------------------------
# Reasoning-tier trigger cadence state (issue athenaeum#909). A cache-dir
# stamp, sibling of ``full-compile-stamp.json`` (same "outside the
# knowledge git repo" rationale, same tolerant-reader/atomic-write shape) —
# but answering a DIFFERENT question than that stamp does:
#
# - ``REASONING_TRIGGER_STAMP_NAME`` records when a TRIGGERED reasoning run
#   (``athenaeum ingest --if-triggered``, see :mod:`athenaeum._cmd_index`)
#   last COMPLETED. It is the ``since_last_run`` baseline
#   :func:`athenaeum.reasoning_triggers.evaluate_triggers` needs for its
#   elapsed-interval and nightly-backstop checks — an on-demand or
#   backlog-depth-triggered run advances it exactly like an interval/backstop
#   one; every trigger reason marks the same "reasoning ran" clock.
# ---------------------------------------------------------------------------

#: Stamp recording the last COMPLETED triggered-reasoning run:
#: ``{"at": <ISO-8601 UTC timestamp>}``. Read by the ``--if-triggered`` CLI
#: path to compute ``evaluate_triggers``'s ``since_last_run``.
REASONING_TRIGGER_STAMP_NAME = "reasoning-trigger-stamp.json"

#: athenaeum#4242: the answers the last completed pass had seen.
ANSWER_PASS_STAMP_NAME = "answer-pass-stamp.json"


def _load_timestamp_stamp(path: Path) -> datetime | None:
    """Load a ``{"at": <ISO-8601 UTC timestamp>}`` stamp's ``at`` as a
    timezone-aware :class:`datetime` (issue athenaeum#909).

    Shared tolerant reader for :data:`REASONING_TRIGGER_STAMP_NAME` — a
    single-field sibling of :func:`_load_full_compile_stamp`'s richer
    ``{"at", "head"}`` shape. Returns ``None`` when
    absent/unreadable/malformed/missing ``at``/an unparsable ``at`` —
    treated by every caller as "never recorded".
    """
    data = _read_state(path)
    if data is None:
        return None
    if not isinstance(data, dict):
        return None
    at = data.get("at")
    if not isinstance(at, str) or not at:
        return None
    try:
        return datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _write_timestamp_stamp(path: Path, at: datetime) -> None:
    """Atomically write a ``{"at": <ISO-8601 UTC timestamp>}`` stamp (issue
    athenaeum#909). Shared writer for :data:`REASONING_TRIGGER_STAMP_NAME` —
    mirrors :func:`_write_full_compile_stamp`'s atomic-write shape minus the
    audit-only ``head`` field that stamp carries.
    """
    payload: dict[str, Any] = {
        "at": now_iso(at)
    }
    _write_state(path, payload)


def _load_reported_set_aside(path: Path) -> dict[str, str]:
    """``rel -> reason`` for set-aside files the stamp has already reported."""
    data = _read_state(path)
    rows = data.get("set_aside") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in rows.items()} if isinstance(rows, dict) else {}


def _load_excluded(path: Path) -> dict[str, str]:
    """``rel -> content:policy`` for files the current policy left out."""
    data = _read_state(path)
    rows = data.get("excluded") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in rows.items()} if isinstance(rows, dict) else {}


#: Names one ``ingest-set-aside`` log line prints before it only counts.
_SET_ASIDE_LOG_NAMES = 10


def _policy_digest(
    config: dict[str, object], authority_manifest: bytes, relevance_token: str | None
) -> str:
    """Changes when anything that can exclude an auto-memory file does
    (athenaeum#4159): the config, the never-ingest classes or the relevance policy."""
    try:
        rendered = json.dumps(config, sort_keys=True, default=str)
    except (TypeError, ValueError):  # mixed-type keys cannot be sorted
        rendered = repr(config)
    parts = (
        rendered,
        repr(sorted(resolve_ephemeral_scopes(config))),
        repr(sorted(resolve_operational_markers(config))),
        hashlib.sha256(authority_manifest).hexdigest(),
        relevance_token or "",
    )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _report_set_aside(set_aside: dict[str, str], reported: dict[str, str]) -> None:
    """Log each newly set-aside raw file once, grouped by reason (athenaeum#4159)."""
    new: dict[str, list[str]] = {}
    for rel, reason in sorted(set_aside.items()):
        if reported.get(rel) != reason:
            new.setdefault(reason, []).append(rel)
    for reason, rels in new.items():
        names = ",".join(rels[:_SET_ASIDE_LOG_NAMES])
        if len(rels) > _SET_ASIDE_LOG_NAMES:
            names += f" (+{len(rels) - _SET_ASIDE_LOG_NAMES} more)"
        log.warning(
            "ingest-set-aside reason=%s count=%d files=%s -- not compiled as things "
            "stand and not counted as waiting; every name is in the ingest stamp "
            "manifest under set_aside (athenaeum#4159)",
            reason,
            len(rels),
            names,
        )


def _classify_ingest_backlog(
    raw_at: "_storage.Resolved",
    store: _storage.StorageFacade,
    *,
    wiki_at: "_storage.Resolved",
    config: dict[str, object],
    reader: ContentReader,
    extra_roots: Sequence[Path],
    files: dict[str, tuple[Path, tuple[str, ...]]],
) -> tuple[dict[str, str], dict[str, str], list[Path]]:
    """``(rel -> owner, rel -> set-aside reason, pending *.jsonl paths)``.

    Fails open: if the classification cannot be made, every file in *rels*
    stays counted and owned by the entity tier.
    """
    try:
        raws = discover_raw_files(
            raw_at.store,
            config,
            reader=reader,
            location=raw_at.location,
        )
        held = held_raw_refs(
            wiki_at.store,
            raws,
            stuck_threshold=librarian_stuck_file_threshold(config),
            location=wiki_at.location,
        )
        pending, set_aside = classify_waiting(
            files,
            claimable={_resolved(r.path): r.ref for r in raws},
            held=held,
            extra_roots=extra_roots,
            exempt_refs=load_exempt(store),
        )
        # The hash snapshot lists ``*.md`` only; a ``*.jsonl`` record the
        # entity tier will claim must keep the run from reading as a no-op.
        jsonl = [
            r.path for r in raws if r.path.suffix.lower() == ".jsonl" and r.ref not in held
        ]
    except (_storage.AccessDenied, _storage_local.LocalRefusal, _storage.BackendKeyError):
        raise
    except (OSError, ValueError, TypeError) as exc:
        log.warning("ingest: could not classify waiting files (%s)", exc)
        return {rel: OWNER_ENTITY for rel in files}, {}, []
    return pending, set_aside, jsonl


def _split_raws_by_takeable(
    raw_at: "_storage.Resolved",
    wiki_at: "_storage.Resolved",
    *,
    config: dict[str, object],
    reader: ContentReader,
) -> tuple[set[Path], set[Path]]:
    """``(takeable, held)`` raw files on disk, as the next tick sees them (athenaeum#4192).

    Held files are leased to a batch, orphan-held, stuck, refused or backing
    off. When that cannot be read, none are held, so the triggers stay overdue.
    """
    from athenaeum.batch import orphaned_refs

    raws: list[RawFile] = []
    try:
        raws = discover_raw_files(
            raw_at.store, config, reader=reader, location=raw_at.location
        )
        busy = batch_state.leased_refs(batch_state.resolve_cache_dir())
        busy |= orphaned_refs(wiki_at.store)
        busy |= set(
            held_raw_refs(
                wiki_at.store,
                raws,
                stuck_threshold=librarian_stuck_file_threshold(config),
                location=wiki_at.location,
            )
        )
        ledger = _load_stuck_ledger(wiki_at.store, wiki_at.location)
        base = librarian_stuck_file_backoff_base_seconds(config)
        now = datetime.now(timezone.utc)
        for raw in raws:
            entry = ledger.get(raw.ref)
            if (
                entry is not None
                and entry.get("hash") == _stuck_content_hash(raw)
                and _stuck_backoff_window_open(entry, base_seconds=base, now=now)
            ):
                busy.add(raw.ref)
        held = {_resolved(r.path) for r in raws if r.ref in busy}
        return {_resolved(r.path) for r in raws} - held, held
    except (OSError, ValueError, TypeError) as exc:
        log.warning("ingest: could not tell which waiting files are held (%s)", exc)
        return {_resolved(r.path) for r in raws}, set()


def _merge_set_aside(
    reported: dict[str, str],
    set_aside: dict[str, str],
    *,
    present: Collection[str],
    classified: Collection[str],
) -> dict[str, str]:
    """The set-aside rows to keep: this call's, plus earlier rows for files that
    are still on disk and that this call did not look at (athenaeum#4159)."""
    kept = {k: v for k, v in reported.items() if k in present and k not in classified}
    return {**kept, **set_aside}


def ingest(
    store: _storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    incremental: bool = True,
    session: str | None = None,
    cache_dir: Path | None = None,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    raw_targets: Sequence[str] | None = None,
    poll_due: bool = False,
    before_compile: Callable[[], object] | None = None,
    **run_kwargs: Any,
) -> IngestResult:
    """Compile new/changed raw intake into the wiki on demand (issue athenaeum#349).

    The on-demand counterpart to the nightly :func:`run`: an agent (or the
    operator, via ``athenaeum ingest``) forces freshly-``remember``ed raw
    files through the librarian compile step so the knowledge becomes
    recallable *now*, decoupled from the nightly cadence. Issue athenaeum#350's
    SessionEnd hook reuses this exact function — it is the single reusable
    incremental-ingest engine; the CLI is a thin wrapper.

    ``incremental`` (default) diffs the current raw-intake set against a
    content-hash stamp manifest (``<cache_dir>/ingest-manifest.json``,
    mirroring the athenaeum#348 index manifest). When a prior stamp exists and nothing
    is new or changed, it returns a fast no-op WITHOUT invoking the heavy
    compile. ``incremental=False`` (``--full``) always recompiles. ``session``
    scopes the new/changed detection to one ``originSessionId``.

    ``tier0_passthrough`` structured raw compiles with no LLM cost — the
    underlying :func:`run` routes pre-structured intake (uid/type/name) through
    Tier 0, which never calls the model.

    The compile itself delegates to :func:`run` (extra keyword arguments are
    forwarded verbatim, e.g. ``install_signal_handlers=True`` from the CLI).
    On a nonzero compile the stamp manifest is left UNTOUCHED so the next run
    retries; a ``dry_run`` never stamps.

    ``poll_due`` (athenaeum#4192) says a due batch is the only reason to run:
    :func:`run` then only collects the pending batches.

    ``before_compile`` (athenaeum#4410) is called once :func:`run` is about to be:
    never by a no-op or a dry run, nor by a targeted compile, whose caller knows.

    Issue athenaeum#895: the stamp advances PER FILE. A clean run records a content
    hash for exactly the raw files it drained from the intake queue (compiled or
    retired), merged into the existing stamp; a file that was discovered but not
    compiled — beyond the ``max_files`` window, deferred, failed, stuck — is
    never stamped and stays discoverable for the next run. A truncated run
    therefore makes real, durable progress instead of leaving the stamp frozen
    behind a steady backlog.

    *store* is the open store of the knowledge root and *wiki_location* a location
    of it to compile into, ``None`` for the default one (athenaeum#3919). Raw
    intake is the store's own. A path raises :class:`TypeError`.

    Issue athenaeum#3223: ``raw_targets`` (paths or globs, resolved against
    the raw directory) switches to a targeted compile of exactly those files -- see
    :func:`_ingest_raw_targets`. It bypasses the incremental no-op gate and the
    manifest-only dry-run preview, so ``dry_run=True`` runs the compile in
    no-write mode and returns a per-file outcome for each named file.
    ``incremental`` and ``session`` do not apply to it.
    """
    _refuse_root_arguments("ingest", run_kwargs)
    wiki_at, _wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    raw_at = _storage.Resolved(store, _storage.DEFAULT_ADAPTER_NAME)
    raw_root = _root_arg(store, "raw_root")
    start = time.monotonic()
    if config is None:
        config = load_config(knowledge_root)
    manifest_path = _resolve_cache_dir(cache_dir) / INGEST_MANIFEST_NAME
    if raw_targets is not None:
        return _ingest_raw_targets(
            store,
            wiki_location=wiki_location,
            targets=raw_targets,
            manifest_path=manifest_path,
            dry_run=dry_run,
            run_kwargs=run_kwargs,
        )
    mode = "incremental" if incremental else "full"

    stored = _load_ingest_manifest(manifest_path)
    stored_stats = _load_ingest_manifest_stats(manifest_path)
    # Issue athenaeum#370: reuse the stored hash for raw files whose (mtime_ns, size) are
    # unchanged since the last stamp, skipping the read+hash. Only names present
    # in BOTH the stat map and the hash map are eligible (a v1 manifest has no
    # stats → empty prior → every file is read once, then upgraded to v2).
    raw_prior: dict[str, tuple[int, int, str]] = {
        rel: (stored_stats[rel][0], stored_stats[rel][1], stored[rel])
        for rel in stored_stats
        if stored is not None and rel in stored
    }

    # Snapshot the raw intake BEFORE compiling (keyed relpath -> hash). The
    # session-scoped view drives the new/changed gate; the unscoped view drives
    # both the stamp we persist and the consumed-file (``compiled``) count.
    # ``before_all_stats`` collects the unscoped (mtime_ns, size) for the stamp.
    before_all_stats: dict[str, tuple[int, int]] = {}
    # Issue athenaeum#3399: only compile intake is counted. ``raw/answers/`` and
    # the operator's ``non_intake_sources`` are never compiled or drained, so
    # leaving them in made ``new_or_changed`` unable to reach zero.
    skip_sources = _RAW_SNAPSHOT_SKIP_SOURCES | frozenset(_resolve_non_intake_sources(config))
    before = _raw_hash_snapshot(
        raw_at.store,
        store,
        raw_location=raw_at.location,
        session=session,
        prior_stats=raw_prior,
        out_stats=(before_all_stats if session is None else None),
        skip_sources=skip_sources,
    )
    before_all = (
        before
        if session is None
        else _raw_hash_snapshot(
            raw_at.store,
            store,
            raw_location=raw_at.location,
            prior_stats=raw_prior,
            out_stats=before_all_stats,
            skip_sources=skip_sources,
        )
    )

    baseline = stored or {}
    added = [k for k in before if k not in baseline]
    changed = [k for k, h in before.items() if k in baseline and baseline[k] != h]
    # athenaeum#4159: a file no phase will compile is not waiting work.
    raw_base = _resolved(raw_root)
    located: dict[str, tuple[Path, tuple[str, ...]]] = {}
    for rel in (*added, *changed):
        path = _resolved(knowledge_root / rel)
        inside = path.is_relative_to(raw_base)
        located[rel] = (path, path.relative_to(raw_base).parts if inside else ())
    pending, found_aside, jsonl = _classify_ingest_backlog(
        raw_at,
        store,
        wiki_at=wiki_at,
        config=config,
        reader=content_reader_for(knowledge_root, config),
        extra_roots=resolve_extra_intake_roots(knowledge_root, config=config),
        files=located,
    )
    reported = _load_reported_set_aside(manifest_path)
    reported_excluded = _load_excluded(manifest_path)
    # A file the policy left out stays out until it or the policy changes.
    authority = resolve_authority_manifest_path(knowledge_root, config)
    policy = _policy_digest(
        config,
        _read_bytes(authority) if authority is not None and _path_is_file(authority) else b"",
        policy_hash_token(wiki_at.store, location=wiki_at.location),
    )
    excluded: dict[str, str] = {}
    for rel, owner in list(pending.items()):
        key = f"{before[rel]}:{policy}"
        if owner == OWNER_AUTO_MEMORY and reported_excluded.get(rel) == key:
            del pending[rel]
            found_aside[rel] = POLICY_EXCLUDED
            excluded[rel] = key
    set_aside = _merge_set_aside(
        reported, found_aside, present=before_all, classified=located
    )
    excluded = _merge_set_aside(
        reported_excluded, excluded, present=before_all, classified=located
    )
    jsonl_paths = list(jsonl)
    added = [k for k in added if k in pending]
    changed = [k for k in changed if k in pending]
    new_or_changed = len(added) + len(changed) + (len(jsonl) if session is None else 0)

    def _counts(values: Iterable[str]) -> dict[str, int] | None:
        return dict(sorted(Counter(values).items())) or None

    # Issue athenaeum#370: a dry-run is a pure manifest-diff PREVIEW — report the delta
    # counts WITHOUT invoking the heavy compile (no clustering, no merge, no
    # chromadb/ONNX). ``noop`` preserves its meaning (nothing new/changed) and a
    # dry-run never stamps. Returning here also keeps ``run()`` off the dry-run
    # path entirely (the cluster/merge guards below are defense-in-depth).
    if dry_run:
        return IngestResult(
            mode=mode,
            new_or_changed=new_or_changed,
            compiled=0,
            noop=new_or_changed == 0,
            exit_code=0,
            duration_ms=int((time.monotonic() - start) * 1000),
            session=session,
            waiting=_counts(
                [*pending.values(), *([OWNER_ENTITY] * len(jsonl if session is None else []))]
            ),
            set_aside=_counts(set_aside.values()),
        )

    # Incremental fast no-op: a prior stamp exists and nothing is new/changed.
    # Never invoke the compile — and leave the stamp untouched. Rewriting it
    # here would let a session-scoped no-op absorb OTHER sessions' still-pending
    # files as "seen" (they were never compiled). The stamp only grows when a
    # real compile runs and actually processes every pending file.
    nothing_new = incremental and stored is not None and new_or_changed == 0
    # athenaeum#4192: a tick whose only reason is a due batch just collects it;
    # new files wait for a trigger of their own.
    poll_only = poll_due
    if stored is not None and nothing_new and not poll_only:
        if set_aside != reported or excluded != reported_excluded:
            _write_ingest_manifest(
                manifest_path,
                stored,
                stats=stored_stats,
                set_aside=set_aside,
                excluded=excluded,
            )
            _report_set_aside(set_aside, reported)
        others = 0
        if session is not None:
            others = len(
                _split_raws_by_takeable(
                    raw_at,
                    wiki_at,
                    config=config,
                    reader=content_reader_for(knowledge_root, config),
                )[0]
            )
        return IngestResult(
            takeable=others,
            mode=mode,
            new_or_changed=0,
            compiled=0,
            noop=True,
            exit_code=0,
            duration_ms=int((time.monotonic() - start) * 1000),
            session=session,
            set_aside=_counts(set_aside.values()),
        )

    # Issue athenaeum#370 PR2: thread the auto-memory delta into ``run`` so the cluster +
    # merge passes scope to only the changed files' affected clusters. Map the
    # new/changed relpaths that live under an auto-memory intake root to absolute
    # paths; entity raw (``raw/<ts>-<uuid>.md``) is excluded, so an entity-only
    # ingest yields an EMPTY set — a valid delta ("no auto-memory changed") that
    # leaves the auto-memory wiki untouched instead of recompiling it. ``run``
    # itself vetoes delta under LLM contradiction mode (D5) and falls back to a
    # full compile when the delta is not viable (D1-D3/F6), so this is always a
    # safe optimisation hint. Only passed when a real compile runs (below), never
    # via the dry-run / no-op early returns above.
    indexed_roots = resolve_extra_intake_roots(knowledge_root, config=config)
    auto_changed: set[Path] = set()
    # Issue athenaeum#900: the ENTITY-side counterpart. ``auto_changed`` above is
    # auto-memory-only by construction, so an entity-only ingest yields an empty
    # set and the entity phase learned nothing about what this session wrote —
    # its own new files then joined the back of a backlog that routinely exceeds
    # ``max_files``. This set carries EVERY new/changed raw path; the entity
    # phase intersects it against its own discovery, so auto-memory paths in it
    # simply never match and no exclusion logic is duplicated here.
    entity_changed: set[Path] = set()
    for rel in (*added, *changed):
        abspath = _resolved(knowledge_root / rel)
        entity_changed.add(abspath)
        for root in indexed_roots:
            try:
                abspath.relative_to(_resolved(root))
            except ValueError:
                continue
            auto_changed.add(abspath)
            break
    run_kwargs.pop("changed_paths", None)
    run_kwargs.pop("entity_changed_paths", None)

    # Issue athenaeum#530 (H2): capture whether the compile left any raw file
    # uncompiled — files beyond the max_files window, or budget/deadline
    # deferrals — so the stamp below is not written for a partial run.
    run_stats: dict[str, Any] = {}
    if before_compile is not None:
        before_compile()
    exit_code = run(
        store,
        wiki_location=wiki_location,
        dry_run=dry_run,
        changed_paths=auto_changed,
        entity_changed_paths=entity_changed,
        out_run_stats=run_stats,
        cache_dir=cache_dir,
        poll_only=poll_only,
        **run_kwargs,
    )

    after_all = _raw_hash_snapshot(
        raw_at.store, store, raw_location=raw_at.location, skip_sources=skip_sources
    )
    # Issue athenaeum#895: the per-file drained set. A raw file that was present before
    # the compile and is gone after it is one this run actually PROCESSED — the
    # entity loop unlinks each file it compiles, and the move-then-retire pass
    # (athenaeum#261) ``git rm``s each atom it retires. Everything still on disk was
    # NOT processed: beyond the ``max_files`` window, deferred by a
    # budget/deadline trip, failed, or skipped as stuck (athenaeum#663).
    #
    # "Left the intake queue" is deliberately the signal, rather than any
    # phase-level report of what a run believed it compiled: it is the observable
    # ground truth, and it can only ever UNDER-approximate the processed set. A
    # file this misses stays on disk, stays discoverable, and is retried next run
    # — the athenaeum#530 invariant (never stamp a file that was not compiled) can
    # therefore not be violated by a mis-report upstream.
    processed = set(before_all) - set(after_all)
    compiled = len(processed)

    # Stamp per file, on a clean non-dry run: every file this run drained is now
    # "seen", merged into the existing stamp so previously-consumed files stay
    # recorded (harmless, and it keeps a re-run with no new intake a fast no-op).
    # Files that appeared mid-run are absent from ``before_all``, so they
    # correctly surface as ``added`` next run.
    #
    # Issue athenaeum#530 (H2) established the invariant this enforces: a
    # ``max_files``-truncated run still exits 0, but ``before_all`` includes the
    # ``beyond_window`` remainder that was NEVER compiled — stamping it would
    # make the next ingest take the no-op fast path and silently drop those notes
    # forever. athenaeum#530 expressed that per RUN (stamp nothing unless the whole
    # backlog drained), which never advances the stamp while a steady backlog
    # sits above ``max_files``: every run rediscovers the same head and the
    # SessionEnd change-gate re-triggers on work that was already compiled.
    # athenaeum#895 keeps the invariant and moves it to where it belongs — per FILE.
    # A truncated run stamps exactly its compiled subset; the remainder stays
    # unstamped and is picked up next run. A failed compile (nonzero) still
    # leaves the stamp entirely untouched.
    beyond_window = int(run_stats.get("beyond_window", 0) or 0)
    run_deferred = run_stats.get("deferred_refs") or []
    # athenaeum#4159: stamp what a non-entity phase of this run handled and left
    # on disk -- auto-memory once its compile finished, a store's intake once
    # its dispatch ran. A phase that did not get there reports nothing.
    am_compiled = run_stats.get("auto_memory_compiled")
    if am_compiled is not None:
        # A symlinked knowledge root: the phase may have keyed a file by the
        # resolved path, which is this same stamp key once made relative.
        real_root = _resolved(knowledge_root)
        am_compiled = {
            Path(k).relative_to(real_root).as_posix()
            if Path(k).is_absolute() and Path(k).is_relative_to(real_root)
            else k: v
            for k, v in am_compiled.items()
        }
    store_settled = set(run_stats.get("store_intake_settled") or ())
    extra_roots = [_resolved(r) for r in indexed_roots]
    handled: dict[str, str] = {}
    aside: dict[str, str] = {}
    for rel, owner in pending.items():
        if rel in processed:
            continue
        if owner == OWNER_AUTO_MEMORY and am_compiled is not None:
            if rel in am_compiled:
                handled[rel] = am_compiled[rel]
            elif never_claimable_auto_memory(located[rel][0], extra_roots):
                handled[rel] = before_all[rel]  # stamped, and said so
                aside[rel] = NOT_AUTO_MEMORY
            else:
                # Left out by current config or policy: never stamped.
                aside[rel] = POLICY_EXCLUDED
                excluded[rel] = f"{after_all.get(rel, before_all[rel])}:{policy}"
        elif owner == OWNER_STORE_INTAKE and rel in store_settled:
            handled[rel] = before_all[rel]
    # Only a run that got somewhere records, so only it reports.
    recorded = not dry_run and exit_code in (0, EXIT_GRACEFUL_PARTIAL)
    if recorded:
        set_aside = {**set_aside, **aside}
    else:
        new_or_changed += sum(1 for r in found_aside if reported.get(r) != found_aside[r])
        set_aside = {k: v for k, v in reported.items() if k in before_all}
    # One file, one place: what this run set aside is not also new or changed.
    new_or_changed -= sum(1 for r in aside if r in added or r in changed) if recorded else 0
    still = [
        o for r, o in pending.items() if r not in processed and r not in handled and r not in aside
    ]
    remaining = len(still)
    if session is None:
        still += [OWNER_ENTITY for p in jsonl_paths if _path_exists(p)]
    waiting = _counts(still)
    takeable = len(still)
    if recorded and (still or session is not None):
        on_disk, held_paths = _split_raws_by_takeable(
            raw_at,
            wiki_at,
            config=config,
            reader=content_reader_for(knowledge_root, config),
        )
        if session is None:
            left = [
                located[r][0]
                for r in pending
                if r not in processed and r not in handled and r not in aside
            ]
            left += [_resolved(p) for p in jsonl_paths if _path_exists(p)]
            takeable = sum(1 for path in left if path not in held_paths)
        else:
            # A session's own delta says nothing of other sessions' files.
            takeable = len(on_disk)
    if recorded and exit_code == EXIT_GRACEFUL_PARTIAL:
        _write_ingest_manifest(
            manifest_path,
            {**(stored or {}), **handled},
            stats=dict(stored_stats),
            set_aside=set_aside,
            excluded=excluded,
        )
    if exit_code == 0 and not dry_run:
        stamp = dict(stored or {})
        stamp_stats = dict(stored_stats)
        for rel in processed:
            stamp[rel] = before_all[rel]
            if rel in before_all_stats:
                stamp_stats[rel] = before_all_stats[rel]
        for rel, digest in handled.items():
            stamp[rel] = digest
            if rel in before_all_stats:
                stamp_stats[rel] = before_all_stats[rel]
        # A stat row without a matching hash row is inert for the athenaeum#370
        # pre-filter (which requires both); drop it rather than persist it.
        stamp_stats = {k: v for k, v in stamp_stats.items() if k in stamp}
        # Nothing drained and a stamp already exists → the stamp is unchanged;
        # skip the rewrite. With no stamp at all, write even an empty one so the
        # "a prior successful ingest exists" signal is recorded exactly as before.
        if (
            processed
            or handled
            or stored is None
            or set_aside != reported
            or excluded != reported_excluded
        ):
            _write_ingest_manifest(
                manifest_path,
                stamp,
                stats=stamp_stats,
                set_aside=set_aside,
                excluded=excluded,
            )
        if remaining:
            log.info(
                "ingest: stamped %d compiled file(s); %d file(s) left uncompiled "
                "(beyond_window=%d, deferred=%d) and stay unstamped so the next "
                "ingest picks up the remainder (issue athenaeum#895)",
                len(processed),
                remaining,
                beyond_window,
                len(run_deferred),
            )

    if recorded:
        _report_set_aside(set_aside, reported)
    return IngestResult(
        mode=mode,
        new_or_changed=new_or_changed,
        compiled=compiled,
        noop=False,
        exit_code=exit_code,
        duration_ms=int((time.monotonic() - start) * 1000),
        session=session,
        phase_durations=run_stats.get("phase_durations"),
        waiting=waiting,
        set_aside=_counts(set_aside.values()),
        did_work=bool(processed or handled.keys() - aside.keys()),
        takeable=takeable,
        poll_only=poll_only,
    )


def reindex(
    store: _storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    cache_dir: Path | None = None,
    config: dict[str, object] | None = None,
    backend: str | None = None,
    incremental: bool = True,
) -> tuple[str, int]:
    """Rebuild the search index; return ``(backend_name, pages_indexed)``.

    The reusable core the ``reindex`` CLI and the SessionEnd composition
    (:func:`session_end`, issue athenaeum#350) share, so both apply the *same* backend
    resolution, extra-intake roots, and index globs. ``incremental`` (default,
    issue athenaeum#348) applies only the add/change/delete hash-diff delta — a fast
    no-op when the wiki has not changed since the last build. Issue
    athenaeum#2592: a ``vector`` backend that is not installed no longer
    raises ``ImportError`` to the caller -- it degrades to ``fts5`` with one
    logged warning (the same promise the generated ``athenaeum.yaml``
    comment and ``VectorBackend.query`` already make for the query side),
    and the returned ``backend_name`` reflects the backend actually used.

    *store* is the open store of the knowledge root and *wiki_location* one of its
    locations to index as the wiki, ``None`` for the default one (athenaeum#3919). A
    path raises :class:`TypeError`.
    """
    wiki_at, wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    from athenaeum.config import (
        resolve_embedding_model,
        resolve_index_globs,
        resolve_reindex_full_rehash_max_age_days,
    )
    from athenaeum.search import build_fts5_index, build_vector_index

    if config is None:
        config = load_config(knowledge_root)
    resolved_cache = _resolve_cache_dir(cache_dir)
    _storage_local.ensure_cache_root(resolved_cache)
    # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`
    # (yaml > shipped default) — the old inline `fts5` fallback fired for
    # every library caller that hand-built a config dict.
    backend_name = backend or resolve_search_backend(config)
    # Issue athenaeum#2621: refresh read-only mounts first; a failed pull is
    # logged and the last good copy is indexed.
    pull_read_only_surfaces(store, config)
    indexed_roots = resolve_indexed_surfaces(knowledge_root, config)
    include_globs, exclude_globs = resolve_index_globs(config)
    full_rehash_max_age_days = resolve_reindex_full_rehash_max_age_days(
        knowledge_root, config
    )

    # Issue athenaeum#3320: this function owns the full rebuild that
    # ``session_end`` refuses to run under its deadline. Track the attempt in
    # the marker so a killed or failing rebuild is counted (and surfaced by
    # ``athenaeum doctor``) instead of silently restarting every night.
    with full_rebuild_tracking(
        resolved_cache, config=config, backend=backend, incremental=incremental
    ) as force_full:
        build_incremental = incremental and not force_full
        if backend_name == "vector":
            try:
                pages = build_vector_index(
                    wiki_at.store,
                    resolved_cache,
                    location=wiki_at.location,
                    indexed_roots=indexed_roots,
                    incremental=build_incremental,
                    include_globs=include_globs,
                    exclude_globs=exclude_globs,
                    embedding_model=resolve_embedding_model(config),
                    full_rehash_max_age_days=full_rehash_max_age_days,
                    config=config,
                )
            except ImportError as exc:
                # Issue athenaeum#2592: the shipped `athenaeum.yaml` comment
                # promises "a default install without [chromadb] degrades to
                # fts5 at query time with one logged warning, no traceback"
                # (config.py's `_DEFAULTS["search_backend"]` docstring, same
                # promise restated in the generated yaml's `search_backend`
                # comment block). `VectorBackend.query` already honors that at
                # QUERY time (search.py) -- this is the SAME promise applied to
                # the BUILD side, so `session_end` (the only caller of this
                # function) succeeds on a chromadb-less install instead of
                # raising, and actually produces the fts5 index the query-time
                # fallback needs to find something to answer from.
                log.warning(
                    'search_backend="vector" is configured but chromadb is not '
                    "installed (%s); falling back to the fts5 backend for this "
                    "reindex -- install the vector extra (pip install "
                    "athenaeum[vector]) for semantic search.",
                    exc,
                )
                backend_name = "fts5"
                pages = build_fts5_index(
                    wiki_at.store,
                    resolved_cache,
                    location=wiki_at.location,
                    indexed_roots=indexed_roots,
                    incremental=build_incremental,
                    include_globs=include_globs,
                    exclude_globs=exclude_globs,
                    full_rehash_max_age_days=full_rehash_max_age_days,
                    config=config,
                )
        else:
            pages = build_fts5_index(
                wiki_at.store,
                resolved_cache,
                location=wiki_at.location,
                indexed_roots=indexed_roots,
                incremental=build_incremental,
                include_globs=include_globs,
                exclude_globs=exclude_globs,
                full_rehash_max_age_days=full_rehash_max_age_days,
                config=config,
            )

        # Issue athenaeum#984 (AC1 Wiring): keep the off-corpus index shard current on
        # the SAME cadence as the main corpus index, so a caller never has to
        # remember a second reindex step. A strict no-op when off_corpus.enabled
        # is unset (the default) — this is the "nightly librarian run
        # behaviourally unchanged at defaults" guarantee the Wiring AC requires;
        # see athenaeum.off_corpus.build_off_corpus_index's docstring.
        from athenaeum import off_corpus

        off_corpus.build_off_corpus_index(
            config,
            store,
            resolved_cache,
            incremental=build_incremental,
        )

    return backend_name, pages


@contextlib.contextmanager
def full_rebuild_tracking(
    resolved_cache: Path,
    *,
    config: dict[str, object],
    backend: str | None,
    incremental: bool,
) -> Iterator[bool]:
    """Track a build that may be the full rebuild a session end deferred.

    Issue athenaeum#3320. Wraps every build that runs with no session-end
    deadline: :func:`reindex` (the nightly ``athenaeum run`` path) and the
    ``athenaeum reindex`` command. On entry, if the build is a full rebuild
    of an existing index (a marker is pending, or the index turns out not to
    be reusable), the attempt is recorded in
    :mod:`athenaeum.index_rebuild_marker`. If the body raises, the failure is
    recorded and the error re-raised. If it completes, the marker is cleared,
    because a completed build always leaves a reusable index. An attempt that
    is killed outright records nothing here; the next attempt counts it.

    Yields ``force_full``: True when an earlier attempt never finished, in
    which case the caller must build with ``incremental=False`` (see
    :func:`_start_tracked_full_rebuild`).

    Marker I/O never raises out of this manager: the marker is advisory, and
    must neither block a rebuild nor mask the build's own error.
    """
    from athenaeum import index_rebuild_marker

    tracked, force_full = _start_tracked_full_rebuild(
        resolved_cache, config=config, backend=backend, incremental=incremental
    )
    try:
        yield force_full
    except Exception as exc:
        if tracked:
            try:
                index_rebuild_marker.record_attempt_failed(
                    resolved_cache, f"{type(exc).__name__}: {exc}"
                )
            except Exception:  # never mask the build's own error
                log.warning("reindex: could not record the failed attempt", exc_info=True)
        raise
    try:
        if index_rebuild_marker.clear(resolved_cache):
            log.info("reindex: full rebuild complete; cleared the rebuild-required marker")
    except OSError:
        log.warning("reindex: could not clear the rebuild-required marker", exc_info=True)


def _start_tracked_full_rebuild(
    resolved_cache: Path,
    *,
    config: dict[str, object],
    backend: str | None,
    incremental: bool,
) -> tuple[bool, bool]:
    """Record a full-rebuild attempt in the marker, if this build is one.

    A build is tracked when a marker already says a full rebuild is owed, or
    when an incremental build is about to discover the index is not reusable
    and rebuild it from scratch anyway. Returns ``(tracked, force_full)``.
    Never raises: the marker is advisory and must not stop a rebuild.

    ``force_full`` is True when an earlier attempt never finished. A killed
    rebuild can leave a partial index under a manifest that still reads as
    reusable: the vector build recreates its collection dir before it
    re-embeds, and writes the manifest last. An incremental diff against that
    manifest finds nothing to do and would leave the index partial, so the
    build must run full.
    """
    from athenaeum import index_rebuild_marker

    try:
        existing = index_rebuild_marker.read_marker(resolved_cache)
        found = (
            _full_rebuild_blocker(resolved_cache, config=config, backend=backend)
            if incremental
            else None
        )
        if existing is None and found is None:
            return False, False
        force_full = (
            incremental
            and existing is not None
            and existing.attempt_started_at is not None
        )
        backend_name, reason = found if found is not None else ("", "")
        if not reason and not incremental:
            reason = "full reindex requested"
        marker = index_rebuild_marker.record_attempt_started(
            resolved_cache, reason=reason, backend=backend_name
        )
    except Exception:  # tracking must never block the rebuild
        log.warning("reindex: could not record the full-rebuild attempt", exc_info=True)
        return False, False
    log.info(
        "reindex: running the full rebuild (%s); attempt %d%s",
        marker.reason,
        marker.attempts,
        " (forced full: the previous attempt did not finish)" if force_full else "",
    )
    return True, force_full


def _index_reuse_state(
    cache_dir: Path | None,
    *,
    config: dict[str, object],
    backend: str | None,
) -> tuple[Path, str, dict[str, Any] | None, str | None]:
    """Resolve the index :func:`reindex` would build and whether it is reusable.

    Returns ``(resolved_cache, backend_name, stored_manifest, blocker)``.
    ``blocker`` is the backend's own ``incremental_reuse_blocker`` answer:
    ``None`` when the on-disk index can be updated incrementally, otherwise
    the reason the build will rebuild it from scratch. Cheap by contract: no
    chromadb, no embedding model, one manifest read and a ``stat``.

    Shared by :func:`_reindex_would_change` (the staleness preview),
    :func:`session_end` (which refuses to run a full rebuild under its
    deadline, issue athenaeum#3320) and :func:`reindex` (which tracks the
    full rebuild it owns), so all three agree about what "not reusable" means.
    """
    import importlib.util

    from athenaeum.config import resolve_embedding_model
    from athenaeum.search import (
        _FTS5_MANIFEST,
        _VECTOR_MANIFEST,
        _load_manifest,
        get_backend,
    )

    resolved_cache = _resolve_cache_dir(cache_dir)
    # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`
    # (yaml > shipped default) — the old inline `fts5` fallback fired for
    # every library caller that hand-built a config dict.
    backend_name = backend or resolve_search_backend(config)
    # Issue athenaeum#2592: `reindex()` degrades a configured `vector`
    # backend to `fts5` when chromadb is not installed (the same promise
    # the generated `athenaeum.yaml`'s `search_backend` comment makes), and
    # the manifest it writes afterward is the `fts5` one -- never the
    # `vector` one, which never exists on that install. This preview MUST
    # mirror that same fallback decision before picking which manifest to
    # diff against, or it always diffs against a vector manifest that will
    # never exist, always reports "changed", and `session_end` never takes
    # the athenaeum#1456 idle fast path on a chromadb-free install: a
    # silent, permanent "reindex on every tick" regression, not a crash,
    # so no pre-existing test caught it (measured: three consecutive
    # `session_end` calls against an unchanged corpus all redid the full
    # reindex instead of short-circuiting).
    #
    # `importlib.util.find_spec` -- not `import chromadb` -- answers
    # "would `VectorBackend._get_chromadb()` succeed" without this cheap
    # preview paying the one cost its own docstring promises it never
    # pays: it must not itself import chromadb or load an embedding model.
    # `find_spec` only resolves the module's location; it does not execute
    # chromadb's `__init__.py` (which is where the real cost -- and the
    # real `ImportError` -- would come from).
    if backend_name == "vector" and importlib.util.find_spec("chromadb") is None:
        backend_name = "fts5"
    manifest_name = _VECTOR_MANIFEST if backend_name == "vector" else _FTS5_MANIFEST
    manifest_path = resolved_cache / manifest_name
    stored = _load_manifest(manifest_path)
    # MUST mirror what ``reindex`` -> ``build_*_index`` constructs, or the
    # embedding-model blocker compares against the wrong model.
    #
    # Note the ``"fts5"`` literal in the else branch — NOT ``backend_name``.
    # ``reindex`` is ``if backend_name == "vector": build_vector_index(...)
    # else: build_fts5_index(...)``, so EVERY non-``vector`` name (including
    # ``keyword``, and any typo) builds an FTS5 index. Asking
    # ``get_backend(backend_name)`` here would hand back ``KeywordBackend``
    # under ``search_backend: keyword``, whose blocker is unconditionally
    # ``None`` because *it* persists nothing — true of that class, false of
    # what ``reindex`` actually built. athenaeum#1459 would then survive
    # verbatim under that config. This mirrors ``manifest_name`` above, which
    # already resolves the same two-way split correctly.
    backend_obj = (
        get_backend("vector", embedding_model=resolve_embedding_model(config))
        if backend_name == "vector"
        else get_backend("fts5")
    )
    blocker = backend_obj.incremental_reuse_blocker(resolved_cache, stored)
    return resolved_cache, backend_name, stored, blocker


def _full_rebuild_blocker(
    cache_dir: Path | None,
    *,
    config: dict[str, object],
    backend: str | None,
) -> tuple[str, str] | None:
    """``(backend_name, reason)`` when an EXISTING index needs a full rebuild.

    ``None`` when the index is reusable, and also when there is no index
    manifest at all: a first build is not a rebuild of an index recall is
    already serving from, and :func:`session_end` keeps building it
    (issue athenaeum#3320 scopes the deferral to an index that exists).
    """
    _cache, backend_name, stored, blocker = _index_reuse_state(
        cache_dir, config=config, backend=backend
    )
    if blocker is None or stored is None:
        return None
    return backend_name, blocker


def _reindex_would_change(
    store: _storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    cache_dir: Path | None,
    config: dict[str, object],
    backend: str | None,
) -> int | None:
    """Cheap dry-run preview of how many pages a reindex would touch (athenaeum#370).

    Diffs the current wiki against the vector/fts5 index manifest — the SAME
    ``added + changed + removed`` delta :func:`reindex` would apply — but WITHOUT
    opening chromadb or loading any embedding model. The scan reuses the athenaeum#370
    stat pre-filter, so it re-hashes only changed files. Returns the delta count,
    or ``None`` when it cannot be computed cheaply (no wiki dir).

    Issue athenaeum#1459: a hash diff alone is a strict SUBSET of what the build
    treats as invalidating, so an index could be genuinely unusable — deleted
    outright, embedded under a superseded model, carrying a rolled metadata
    schema — while the manifest still matched the corpus and this returned 0
    forever. The build's own answer to "is this index usable as-is?" is now
    consulted first (``incremental_reuse_blocker``, shared with
    :meth:`~athenaeum.search.FTS5Backend.build_index` so the two cannot drift
    apart again); a blocker discards the manifest for the diff, which reports
    the whole corpus as pending — exactly what the full rebuild that follows
    will touch. Constructing the backend costs nothing: neither
    ``__init__`` opens a client or loads a model, and the blockers are a
    ``stat`` plus, on fts5, one ``PRAGMA user_version`` read.

    Issue athenaeum#1472: the stat pre-filter above is not a sound change
    oracle — an edit that preserves BOTH ``mtime`` and ``size`` leaves the
    stored hash in place. Both builds correct for that with athenaeum#373's
    periodic full re-hash; this preview honours the SAME interval (one shared
    :func:`~athenaeum.search._full_rehash_due`, so they cannot drift) by
    previewing a due re-hash as a full rebuild. The reindex that follows does
    the re-hash and stamps ``last_full_rehash_at``, which is what clears the
    condition and keeps the gate from wedging open.

    Degenerate case, accepted rather than engineered around: an unusable index
    over an EMPTY corpus reports 0, and the athenaeum#1456 gate
    (``bool(count)``) therefore skips the rebuild. There is nothing to index,
    so the only loss is that the empty index file is recreated one tick later
    than it could have been.

    Issue athenaeum#2592: mirrors :func:`reindex`'s own chromadb-missing
    fallback (``vector`` → ``fts5``) via ``importlib.util.find_spec`` before
    picking which manifest to diff against — without this, a chromadb-free
    install diffs forever against a ``vector`` manifest that is never
    written (``reindex`` writes ``fts5``'s instead), always reports a
    pending change, and the athenaeum#1456 idle fast path never fires.

    *store* and *wiki_location* are :func:`reindex`'s.
    """
    wiki_at, wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    from athenaeum.config import (
        resolve_index_globs,
        resolve_reindex_full_rehash_max_age_days,
    )
    from athenaeum.search import (
        _compute_delta,
        _full_rehash_due,
        _manifest_hashes,
        _scan_indexed_records,
        _scan_prior,
    )

    if not _path_is_dir(wiki_root):
        return None
    resolved_cache, backend_name, stored, blocker = _index_reuse_state(
        cache_dir, config=config, backend=backend
    )
    indexed_roots = resolve_indexed_surfaces(knowledge_root, config)
    include_globs, exclude_globs = resolve_index_globs(config)
    if blocker is not None and stored is not None:
        # The build will refuse to reuse this index (athenaeum#1459) and rebuild it
        # from scratch, so preview it the way the build will see it: with no
        # usable manifest, which counts every current page as pending.
        log.info(
            "session-end: index at %s is not reusable (%s) — previewing a full "
            "rebuild (issue athenaeum#1459)",
            resolved_cache,
            blocker,
        )
        stored = None
    # Issue athenaeum#1472: the athenaeum#373 full-re-hash backstop. The scan
    # below reuses the athenaeum#370 stat pre-filter, so a content edit that
    # preserved BOTH ``mtime`` and ``size`` is neither re-read nor re-hashed
    # and reads as "nothing to do". Both builds correct for that periodically
    # by re-hashing every file once the backstop interval has elapsed; the
    # preview inherited the pre-filter without the correction, so on the idle
    # path such an edit was never detected at all — permanently, because
    # nothing else opens the gate for it.
    #
    # Previewing it the ``athenaeum#1459`` way (discard the manifest, so every
    # current page reads as pending) is what makes this SELF-LIMITING: the
    # reindex it triggers performs the full re-hash AND stamps a fresh
    # ``last_full_rehash_at``, which clears the condition for the next tick.
    # Re-hashing here instead (``prior=None`` with the manifest kept) would
    # not: this function performs no writes, so a zero delta would leave the
    # stamp untouched and every later tick would re-hash the whole corpus
    # forever — the athenaeum#1458 every-tick shape.
    #
    # ``<= 0`` ("always re-hash") is deliberately NOT a preview trigger, for
    # exactly that invariant: no rebuild can ever clear a condition that is
    # true the instant after it is stamped, so honouring it here would wedge
    # the gate open on every tick. The build still honours it on every build
    # it actually runs, which is what the setting asks for.
    max_age_days = resolve_reindex_full_rehash_max_age_days(knowledge_root, config)
    if (
        stored is not None
        and max_age_days > 0
        and _full_rehash_due(stored, max_age_days)
    ):
        log.info(
            "session-end: index at %s has not had a full re-hash in %s days — "
            "previewing a re-hash of the whole corpus so a stat-preserving "
            "edit is finally caught (issue athenaeum#1472)",
            resolved_cache,
            max_age_days,
        )
        stored = None
    prior = _scan_prior(stored) if stored is not None else None
    current_hashes = {
        name: h
        for name, _p, h, _t, _m, _s in _scan_indexed_records(
            wiki_at.store,
            indexed_roots,
            wiki_location=wiki_at.location,
            include_globs=include_globs,
            exclude_globs=exclude_globs,
            prior=prior,
            # MUST match what ``reindex`` -> ``build_*_index`` passes, or the
            # preview and the build disagree about which pages count. ``config``
            # gates the athenaeum#532 ``is_embedded`` filter inside
            # ``_scan_indexed_records``: without it the build drops pages whose
            # entity class routes to an ``embedded: false`` surface and writes a
            # manifest without them, while this scan counts them — so they read
            # as ``added`` in every diff, forever. Harmless while this was a
            # dry-run-only preview (a cosmetic count); load-bearing since
            # athenaeum#1456 made the diff GATE the reindex, where a permanent
            # non-zero delta means every idle tick rebuilds the whole index.
            config=config,
        )
    }
    stored_hashes = _manifest_hashes(stored)
    added, changed, removed = _compute_delta(current_hashes, stored_hashes)
    return len(added) + len(changed) + len(removed)


@dataclass
class SessionEndResult:
    """Summary of a :func:`session_end` invocation (issue athenaeum#350).

    Wraps the underlying :class:`IngestResult` and records whether the reindex
    step ran and how many pages it touched. ``exit_code`` propagates the ingest
    compile's status — the SessionEnd path never indexes a half-compiled wiki.

    Issue athenaeum#1456: the reindex is gated on *index staleness*, not on
    compile activity alone. A compile that ran always reindexes; a no-op
    compile reindexes when — and only when — the index manifest disagrees with
    the corpus scan.
    """

    ingest: IngestResult
    reindexed: bool
    reindex_pages: int
    backend: str
    duration_ms: int
    session: str | None = None
    # Issue athenaeum#370: on a dry-run, a cheap manifest hash-diff of how many pages a
    # real reindex WOULD touch — computed WITHOUT opening chromadb or loading a
    # model. ``None`` when it could not be computed cheaply (no wiki dir).
    #
    # Issue athenaeum#1456: also populated on a NON-dry-run whose ingest was a
    # no-op, where the same diff is what decides whether to reindex at all. It
    # stays ``None`` on the compile-ran path, which reindexes unconditionally
    # and never pays for the diff.
    dry_run: bool = False
    reindex_would_change: int | None = None
    # Issue athenaeum#1422: the post-merge push-telemetry liveness assertion
    # (`push_metrics.check_sidecar_liveness`), read-only and best-effort —
    # folded into THIS result (never a separate script) so it rides the same
    # automatic invocations `session_end` already gets: the cwc SessionEnd
    # hook after every interactive session, and the nightly-after-librarian
    # path. Both run on the operator's own host, where the ledger actually
    # lives — unlike a GitHub Actions runner, which starts fresh with no
    # ledger and would read INCONCLUSIVE forever. Typed as `object | None`
    # (rather than importing `push_metrics.LivenessResult` at module level)
    # to avoid a new import edge from this L4 module into L3 `push_metrics`
    # at class-definition time; the value is always a `LivenessResult` in
    # practice. Never affects `exit_code` — a telemetry read must never fail
    # an otherwise-successful SessionEnd (same non-destructive discipline as
    # every other push_metrics call site in this function).
    liveness: object | None = None
    # Issue athenaeum#3320: the reason the index needs a FULL rebuild, when
    # this session end found one owed and skipped the reindex instead of
    # running it under the session-end deadline. ``None`` otherwise.
    full_rebuild_deferred: str | None = None

    @property
    def exit_code(self) -> int:
        return self.ingest.exit_code

    def summary(self) -> dict[str, object]:
        """One-line JSON-serializable summary (nests the ingest summary)."""
        data: dict[str, object] = {
            "command": "session-end",
            "mode": self.ingest.mode,
            "ingest": self.ingest.summary(),
            "reindexed": self.reindexed,
            "reindex_pages": self.reindex_pages,
            "backend": self.backend,
            "duration_ms": self.duration_ms,
            "exit_code": self.exit_code,
        }
        if self.dry_run or self.reindex_would_change is not None:
            # Cheap preview: how many pages a reindex would touch. ``null`` here
            # means it could not be computed without chromadb (never loaded one).
            data["reindex_would_change"] = self.reindex_would_change
            if self.reindex_would_change is None:
                data["reindex_would_change_note"] = (
                    "not computed (no index manifest / wiki); " "chromadb not opened"
                )
        if self.full_rebuild_deferred is not None:
            data["full_rebuild_required"] = {
                "reason": self.full_rebuild_deferred,
                "deferred": True,
                "owner": "nightly `athenaeum run`, or `athenaeum reindex`",
            }
        if self.session is not None:
            data["session"] = self.session
        if self.liveness is not None:
            # `object | None` above; always a `LivenessResult` when set.
            data["push_telemetry_liveness"] = self.liveness.to_dict()  # type: ignore[attr-defined]
        return data


def session_end(
    store: _storage.StorageFacade,
    *,
    wiki_location: str | None = None,
    session: str | None = None,
    incremental: bool = True,
    cache_dir: Path | None = None,
    config: dict[str, object] | None = None,
    backend: str | None = None,
    dry_run: bool = False,
    **run_kwargs: Any,
) -> SessionEndResult:
    """Change-gated SessionEnd compile-then-index composition (issue athenaeum#350).

    The single command the cwc SessionEnd hook and the nightly-after-librarian
    path invoke so a memory ``remember``ed by one agent becomes recallable by
    every other agent after that session ends — closing the ~24h gap where a
    fact sat in ``raw/`` unseen until the next nightly librarian run.

    Two steps, both change-gated so an idle SessionEnd is cheap:

    1. **Incremental** :func:`ingest` of this session's new/changed raw intake.
       Internally a fast no-op (zero LLM) when nothing is new; ``tier0``
       structured entries compile with no model cost.
    2. **Then** :func:`reindex` — when the compile actually ran (``ingest`` was
       not a no-op), or when the index MANIFEST disagrees with the corpus scan
       even though nothing new was compiled (issue athenaeum#1456). A failed
       compile takes the manifest-disagreement arm only, so raw intake is still
       indexed and ``recall`` can return it as ``[uncompiled]`` (issue
       athenaeum#3042); the failure's exit code is unchanged. A ``dry_run``
       never touches the index.

    **Never a full rebuild** (issue athenaeum#3320). When the existing index
    cannot be reused — a deleted index file whose manifest survived, a changed
    ``embedding_model``, a rolled metadata-schema version — the reindex that
    would follow re-embeds the whole corpus, which on a large wiki cannot
    finish inside the SessionEnd deadline. So neither arm runs it: the
    session end records the :mod:`athenaeum.index_rebuild_marker` marker,
    skips the reindex, and reports ``full_rebuild_required`` in its summary.
    The full rebuild belongs to :func:`reindex` run with no session deadline
    (the nightly ``athenaeum run``, or ``athenaeum reindex``), which clears
    the marker when it completes. A first build (no index manifest at all)
    still happens here, and ``incremental=False`` still forces a full rebuild.

    The staleness arm exists because ingest and the index keep **separate**
    manifests. A raw file ingest has already recorded is ``new_or_changed: 0``
    forever after, so gating the reindex on compile activity alone meant a page
    that missed its indexing window was never reconsidered by any later tick —
    the index drifted below the corpus and stayed there, silently
    (athenaeum#1456). The staleness check is :func:`_reindex_would_change`, one
    stat-prefiltered corpus walk against the index manifest: no embedding model
    is loaded and chromadb is never opened, so an already-current index stays
    cheap and idle SessionEnds still do not reindex.

    ``session`` scopes the new/changed detection to one ``originSessionId``
    (the SessionEnd use-case). ``incremental=False`` forces a full recompile +
    full reindex (an operator escape hatch). Extra keyword arguments forward to
    :func:`run` (e.g. ``install_signal_handlers``). Single-flight locking is the
    caller's responsibility — the CLI wrapper holds the run lock across both
    steps.

    *store* is the open store of the knowledge root and *wiki_location* a location
    of it to compile into, ``None`` for the default one (athenaeum#3919). Raw
    intake is the store's own. A path raises :class:`TypeError`.
    """
    _refuse_root_arguments("session_end", run_kwargs)
    wiki_at, _wiki_root, knowledge_root = _compile_wiki(store, wiki_location)
    start = time.monotonic()
    if config is None:
        config = load_config(knowledge_root)

    ingest_result = ingest(
        store,
        wiki_location=wiki_location,
        incremental=incremental,
        session=session,
        cache_dir=cache_dir,
        config=config,
        dry_run=dry_run,
        **run_kwargs,
    )

    # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`
    # (yaml > shipped default) — the old inline `fts5` fallback fired for
    # every library caller that hand-built a config dict.
    backend_name = backend or resolve_search_backend(config)
    reindexed = False
    reindex_pages = 0
    reindex_would_change: int | None = None

    # Change-gate the index step. Never on a dry-run, never on a failed compile
    # (no indexing a half-compiled wiki). Otherwise two arms:
    #
    #   compile ran   → reindex unconditionally (the wiki just changed); no diff
    #                   is computed, so this path costs exactly what it did.
    #   compile no-op → issue athenaeum#1456: consult the INDEX, not the ingest
    #                   stamp. `_reindex_would_change` is a stat-prefiltered
    #                   manifest hash-diff — no chromadb, no embedding model —
    #                   and we reindex only if it reports pending work. A
    #                   genuinely current index still short-circuits to no
    #                   reindex, so idle ticks stay cheap.
    #
    # Issue athenaeum#3042: a FAILED compile (a missing credential, say) no
    # longer skips the index outright. The index would otherwise stay older
    # than raw intake, and a `remember`'d note stayed invisible to `recall`.
    # A failed compile takes the staleness arm only (never the unconditional
    # "compile ran" arm), so what gets indexed is the corpus as it stands, raw
    # intake included, and only when the index actually disagrees with it. The
    # run's exit code and message are untouched.
    compile_failed = ingest_result.exit_code != 0
    compile_ran = not ingest_result.noop and not compile_failed
    gate_open = not dry_run
    # Issue athenaeum#3320: never run a FULL rebuild under the session-end
    # deadline. When the existing index cannot be reused (a metadata-schema
    # roll, an embedding-model swap, a missing index file), the rebuild that
    # follows re-embeds the whole corpus, and on a large wiki that cannot
    # finish before the SessionEnd wrapper kills it. Every later close then
    # started it again from scratch. Instead: record the marker, skip the
    # reindex (recall keeps serving from the index it has), and return. The
    # nightly `athenaeum run` or an explicit `athenaeum reindex` owns the
    # rebuild and clears the marker. Both compile arms are covered: a
    # compile that ran would otherwise reindex unconditionally, straight
    # into the same full rebuild. `incremental=False` is the operator's
    # explicit full-rebuild escape hatch and is left alone.
    full_rebuild_deferred: str | None = None
    if gate_open and incremental:
        full_rebuild_deferred = _defer_full_rebuild_if_required(
            cache_dir, config=config, backend=backend
        )
        if full_rebuild_deferred is not None:
            gate_open = False
    should_reindex = gate_open and compile_ran
    if gate_open and not compile_ran:
        reindex_would_change = _reindex_would_change(
            store,
            wiki_location=wiki_location,
            cache_dir=cache_dir,
            config=config,
            backend=backend,
        )
        # ``None`` means the diff could not be computed cheaply (no wiki dir) —
        # treat that as "nothing known to be stale" rather than reindexing blind.
        should_reindex = bool(reindex_would_change)

    if should_reindex:
        # Issue athenaeum#370: announce the planned work BEFORE the (potentially minutes-
        # long) reindex so the run does not look like a silent hang. Issue
        # athenaeum#1456: say WHICH arm opened the gate, so rebuild.log makes
        # the reason for a reindex legible (compile-driven vs. staleness-driven).
        if compile_ran:
            log.info(
                "session-end: %d new/changed raw (compiled %d); reindexing wiki "
                "(%s backend)…",
                ingest_result.new_or_changed,
                ingest_result.compiled,
                backend_name,
            )
        else:
            log.info(
                "session-end: ingest no-op but index is stale — %d page(s) "
                "pending; reindexing wiki (%s backend)…",
                reindex_would_change,
                backend_name,
            )
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            backend_name, reindex_pages = reindex(
                store,
                wiki_location=wiki_location,
                cache_dir=cache_dir,
                config=config,
                backend=backend,
                incremental=incremental,
            )
            log.info("session-end: reindex complete — %d page(s) indexed", reindex_pages)
            reindexed = True
        except Exception:
            if not compile_failed:
                raise
            # The compile already failed and owns the exit code and message; a
            # reindex problem on top must not replace them.
            log.warning(
                "session-end: reindex after a failed compile also failed",
                exc_info=True,
            )
    elif dry_run:
        # Issue athenaeum#370: cheap dry-run preview — count how many pages a reindex
        # WOULD touch via a manifest hash-diff (the SAME delta reindex applies)
        # WITHOUT opening chromadb or loading any embedding model.
        reindex_would_change = _reindex_would_change(
            store,
            wiki_location=wiki_location,
            cache_dir=cache_dir,
            config=config,
            backend=backend,
        )

    # Issue athenaeum#711: reference determination — mark which of THIS session's
    # pushed ids were actually referenced afterward, so precision
    # (referenced / pushed) accrues per session. Scoped to `session` (the
    # same originating-session id `session_end` already takes for its
    # incremental-ingest scoping) and skipped on a dry-run (no durable writes
    # on a preview). Best-effort: `run_reference_determination` swallows its
    # own failures and must never break session_end.
    if session and not dry_run:
        from athenaeum import push_metrics

        # Keep the wiki's location: a surface wiki's page texts are its own,
        # not the default wiki's (athenaeum#3919).
        push_metrics.run_reference_determination(
            session,
            cache_dir=cache_dir,
            config=config,
            store=wiki_at.store,
            location=wiki_at.location,
        )

    # Issue athenaeum#1728: stamp the live-session-guard marker for this session's
    # scope. Read by the move-then-retire pass (`athenaeum.retire`) via
    # `athenaeum.live_session_guard.is_live`: a marker newer than a candidate
    # memory file releases the retire hold regardless of transcript age,
    # because the session that owned it has now positively closed. Same
    # best-effort contract as reference determination above -- scoped to
    # `session`, skipped on a dry-run (no durable writes on a preview), and
    # never allowed to break session_end.
    if session and not dry_run:
        from athenaeum.config import resolve_cache_dir
        from athenaeum.live_session_guard import record_session_end
        from athenaeum.transcript_verify import default_projects_root

        try:
            record_session_end(
                session,
                cache_dir=resolve_cache_dir(cache_dir),
                projects_root=default_projects_root(),
            )
        except Exception:  # must never break session_end
            log.warning(
                "session-end: failed to record live-session-guard marker for session %s",
                session,
                exc_info=True,
            )

    # Issue athenaeum#1422: post-merge sidecar-liveness assertion. Read-only
    # (never mutates the ledger, never raises), so unlike the reference
    # determination above it runs unconditionally — on a dry-run too — at
    # negligible cost (one JSONL read). This is the chosen automatic path:
    # `session_end` is invoked by the cwc SessionEnd hook after every
    # interactive session AND by the nightly-after-librarian path (see this
    # function's own docstring), both on the operator's host where the
    # ledger lives, so the assertion actually gets exercised against real
    # data on every run instead of reading INCONCLUSIVE forever on a fresh
    # CI runner. Folded into `SessionEndResult.summary()` rather than a
    # bare log line so it is visible in the SAME JSON line
    # `cmd_session_end` already prints on every invocation.
    from athenaeum import push_metrics

    liveness = push_metrics.check_sidecar_liveness(
        cache_dir=cache_dir,
        store=store,
    )
    # athenaeum#1592: STALE is warned exactly like FAIL — a ledger that has
    # stopped advancing is the same "fail loud" case as one whose recent
    # rows are untagged, just a different diagnosis. This is the automatic
    # surface AC5 (of the parent issue athenaeum#1422) already established:
    # every interactive session's SessionEnd hook, and the nightly-after-
    # librarian path, both on the operator's own host where the ledger
    # lives — see this function's docstring.
    if liveness.outcome in (push_metrics.LIVENESS_FAIL, push_metrics.LIVENESS_STALE):
        log.warning("session-end: %s", liveness.message)
    else:
        log.debug("session-end: %s", liveness.message)

    return SessionEndResult(
        ingest=ingest_result,
        reindexed=reindexed,
        reindex_pages=reindex_pages,
        backend=backend_name,
        duration_ms=int((time.monotonic() - start) * 1000),
        session=session,
        dry_run=dry_run,
        reindex_would_change=reindex_would_change,
        liveness=liveness,
        full_rebuild_deferred=full_rebuild_deferred,
    )


def _defer_full_rebuild_if_required(
    cache_dir: Path | None,
    *,
    config: dict[str, object],
    backend: str | None,
) -> str | None:
    """Record the rebuild marker and return the reason if one is required.

    Returns ``None`` when the index can be updated incrementally (or there is
    no index yet). In that case a marker left over from an earlier deferral
    is stale, because something already rebuilt the index, so it is cleared.
    Marker I/O failures are logged, never raised: the deferral itself (not
    running the rebuild) is what keeps the session end fast.
    """
    from athenaeum import index_rebuild_marker

    resolved_cache, backend_name, stored, blocker = _index_reuse_state(
        cache_dir, config=config, backend=backend
    )
    if stored is None:
        return None
    if blocker is None:
        # A marker whose last attempt never finished: the rebuild was killed
        # part-way, and the manifest it left can read as reusable over a
        # partial index. It is still owed, so keep deferring it.
        pending = index_rebuild_marker.read_marker(resolved_cache)
        if pending is not None and pending.attempt_started_at is not None:
            blocker = (
                "an earlier full rebuild did not finish "
                f"(started {pending.attempt_started_at}); the index may be incomplete"
            )
    if blocker is None:
        try:
            if index_rebuild_marker.clear(resolved_cache):
                log.info(
                    "session-end: index at %s is reusable again; cleared the "
                    "rebuild-required marker",
                    resolved_cache,
                )
        except OSError:
            log.warning("session-end: could not clear a stale rebuild marker", exc_info=True)
        return None
    summary = f"{blocker}"
    try:
        marker = index_rebuild_marker.record_deferred(
            resolved_cache, reason=blocker, backend=backend_name
        )
        summary = index_rebuild_marker.describe(marker)
    except OSError:
        log.warning("session-end: could not record the rebuild marker", exc_info=True)
    log.warning(
        "session-end: index at %s is not reusable (%s); a full rebuild is "
        "required and session end does not run one (issue athenaeum#3320). "
        "Skipping the reindex: recall keeps using the existing index until "
        "the nightly `athenaeum run` or `athenaeum reindex` rebuilds it. %s",
        resolved_cache,
        blocker,
        summary,
    )
    return blocker
