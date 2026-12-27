# SPDX-License-Identifier: Apache-2.0
"""Athenaeum configuration resolution layer — L2.

Contract: this module is THE resolution layer for every operator-facing
knob in athenaeum (~50 ``resolve_*`` functions and counting) — not just
"sidecar behavior" as an early version of this docstring undersold it.
Every knob, without exception, resolves through the SAME precedence rule:
**env var > ``athenaeum.yaml`` > code default.** ``athenaeum.storage.load_config``
reads ``athenaeum.yaml`` from the knowledge directory root and :func:`parse_config`
merges it over the defaults; each ``resolve_*``
function then layers the env override and the default on top of whatever
``load_config`` returned (or on ``None``, for callers that skip disk
entirely). Missing config, missing keys, and a missing file all fall back
to sensible defaults rather than raising — the small set of deliberate
fail-loud exceptions is documented below.

FACTORING RULE (durable — enforce on every new knob): **a new knob is not
done until it is added here as a ``resolve_*`` function AND documented in
``docs/reference/configuration.md``.** This module is the only place precedence is
implemented; do not hand-roll env/yaml lookups in another module, and do
not let a knob land without its docs entry — the resolver function and the
docs page are two halves of one change.

Layering (L2): sits above L1 (models/schemas/provenance/registry/
authority/storage) and L0 primitives, and below L3 (search/pii/
fingerprint/...) and everything above. May import L0/L1 freely. It must
NOT import L3+ at all. ``resolve_screening`` lives in
:mod:`athenaeum.storage_settings` together with the validation constants and
exception type it uses (``_ACCESS_RANK``, ``VALID_MEDICAL_ACTIONS``,
``ScreeningConfigError``), which :mod:`athenaeum.screening` imports from there
(athenaeum#3342), so neither this module nor any settings module imports
:mod:`athenaeum.screening`.

Malformed-env-value policy (issue athenaeum#519/#528)
--------------------------------------------
Every numeric env override (``ATHENAEUM_*``) is read through
:func:`_env_number`, which enforces ONE policy for a value that fails to
parse: **log a WARNING naming the variable, then fall back** to yaml/default.
This replaces four incompatible hand-rolled behaviours that used to depend on
which knob you mistyped — silent fall-through, silent return-default, a silent
hard-zero, and a hard crash — so the same typo now produces the same,
predictable, *visible* outcome everywhere.

The one deliberate exception is a small, enumerated set of **fail-loud** knobs
that raise :class:`ValueError` on a bad value BY DESIGN, because silently
falling back would hide an operator error with a safety cost:
``ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD`` (and its per-action siblings, in
:mod:`athenaeum.resolutions`) and ``ATHENAEUM_SCREEN_MEDICAL``. These are the
documented exceptions to the WARN-and-fall-back rule, not accidental
divergence. Separately, out-of-*range* validation (e.g. a ``[0.0, 1.0]``
bound, or a ``> 0`` guardrail) is a per-knob concern layered on top of the
shared parse and is unaffected by this policy.
"""

from __future__ import annotations

import errno
import importlib.util
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from athenaeum.attribution_settings import (  # noqa: F401
    _ATTRIBUTION_VALID_MODES,
    DEFAULT_ATTRIBUTION_ACCURACY_FLOOR,
    DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN,
    DEFAULT_ATTRIBUTION_MODE,
    AttributionModeConfigError,
    resolve_attribution_accuracy_floor,
    resolve_attribution_context_labels,
    resolve_attribution_context_window_chars,
    resolve_attribution_escalate,
    resolve_attribution_max_escalations_per_run,
    resolve_attribution_mode,
    resolve_attribution_thresholds,
    resolve_operator_mailer_domains,
    resolve_relay_domains,
    resolve_relay_local_prefixes,
)
from athenaeum.audit_settings import (  # noqa: F401
    DEFAULT_AUDIT_DATE_FILL,
    DEFAULT_AUDIT_MAX_PER_CLUSTER,
    DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE,
    DEFAULT_AUDIT_STALE_AFTER_DAYS,
    DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS,
    DEFAULT_DECAY_DAILY_HORIZON_DAYS,
    DEFAULT_DECAY_WEEKLY_HORIZON_DAYS,
    _resolve_decay_horizon_knob,
    resolve_audit_date_fill,
    resolve_audit_max_per_cluster,
    resolve_audit_nightly_max_pages,
    resolve_audit_nightly_spend_share,
    resolve_audit_on_touch_freshness_hours,
    resolve_audit_sample_rate_agent_triage,
    resolve_audit_sample_rate_attribution,
    resolve_audit_sample_rate_t1_rejects,
    resolve_audit_sample_rate_t2_approvals,
    resolve_audit_stale_after_days,
    resolve_audit_transitory_horizon_days,
    resolve_decay_horizon_days,
    resolve_default_acceptance_audit_sample_rate,
    resolve_reasoning_tier_any_screen_enabled,
    resolve_reasoning_tier_auditing_enabled,
    resolve_reasoning_tier_t2_auto_apply_enabled,
)
from athenaeum.config_core import (  # noqa: F401
    _DEFAULTS,
    _NEVER_EXPIRING_REMOVED_CONFIG_KEYS,
    _REFUSING_REMOVED_CONFIG_KEYS,
    _REMOVED_ACCESS_ENV_VARS,
    _REMOVED_ACCESS_YAML_KEYS,
    _REMOVED_CONFIG_KEY_RELEASES,
    _REMOVED_CONFIG_KEYS,
    _REMOVED_CONFIG_VALUES,
    _REMOVED_ENV_VARS,
    _T,
    ACCESS_MIGRATION_GUIDE,
    DEFAULT_CACHE_DIR,
    DEFAULT_KNOWLEDGE_ROOT,
    KNOWN_CONFIG_SECTIONS,
    StorageConfigError,
    _env_number,
    _find_top_level_block,
    _load_config_from_disk,
    _resolve_optional_positive_number,
    _resolve_positive_int_knob,
    _resolve_sample_rate,
    _structured_upsert_str_list,
    find_refusing_removed_config_keys,
    find_removed_config_keys,
    find_removed_config_values,
    find_removed_env_vars,
    find_unknown_config_keys,
    format_removed_access_refusal,
    format_removed_env_notice,
    format_removed_key_notice,
    parse_config,
    removed_access_settings,
    removed_config_keys_in_file,
    resolve_cache_dir,
)
from athenaeum.corrections_settings import (  # noqa: F401
    _resolve_corrections_int,
    _resolve_nested_rate,
    resolve_auto_apply_proposals_enabled,
    resolve_auto_apply_proposals_evidence_days,
    resolve_auto_apply_proposals_max_overturn_rate,
    resolve_auto_apply_proposals_min_reviewed,
    resolve_auto_apply_proposals_widen_step,
    resolve_corrections_fields,
    resolve_corrections_max_batch_bytes,
    resolve_corrections_max_escalations_per_run,
    resolve_corrections_max_records_per_batch,
    resolve_corrections_max_records_per_run,
    resolve_corrections_retry_days,
    resolve_corrections_runtime_share,
    resolve_corrections_schema_slots,
    resolve_dimension_proposals_dry_run,
    resolve_dimension_proposals_enabled,
    resolve_rule_proposals_enabled,
    resolve_rule_proposals_exemplar_count,
    resolve_rule_proposals_max_usd,
    resolve_rule_proposals_max_usd_since,
    resolve_rule_proposals_threshold,
    resolve_rule_proposals_window_days,
    resolve_shape_rules_dispositions_retention_days,
    resolve_shape_rules_log_no_match,
    resolve_shape_rules_max_records_per_run,
    resolve_shape_rules_runtime_share,
    resolve_signal_mining_dry_run,
    resolve_signal_mining_enabled,
    resolve_signal_mining_threshold,
    resolve_signal_mining_window_days,
    resolve_tier_movement_proposals_enabled,
    resolve_tier_movement_pushed_min,
    resolve_tier_movement_referenced_max,
    resolve_tier_movement_window_days,
)
from athenaeum.decision_settings import (  # noqa: F401
    _DEFAULT_DECISIONS_SURFACE_CAPS,
    resolve_decisions_budget_decision_minutes_p50_max,
    resolve_decisions_budget_decision_minutes_p95_max,
    resolve_decisions_budget_item_age_p95_days_max,
    resolve_decisions_budget_items_per_day_max,
    resolve_decisions_budget_window_days,
    resolve_decisions_digest_batch_size,
    resolve_decisions_max_item_context_tokens,
    resolve_decisions_max_sources_per_merge,
    resolve_decisions_notify,
    resolve_decisions_page_limit,
    resolve_decisions_surface_caps,
)
from athenaeum.env_flags import env_bool  # noqa: F401
from athenaeum.intake_settings import (  # noqa: F401
    _DEFAULT_EPHEMERAL_SCOPES,
    VALID_DROP_ACTIONS,
    effective_raw_file_llm_call_limit,
    effective_raw_file_runtime_limit,
    resolve_drop_action,
    resolve_drop_log,
    resolve_ephemeral_scopes,
    resolve_intake_runtime_floor,
    resolve_non_intake_sources,
    resolve_operational_markers,
    resolve_preserved_log_adapter,
    resolve_preserved_log_dir,
    resolve_quarantine_bound_relax_factor,
    resolve_quarantine_max_attempts,
    resolve_quarantine_retry_delays_days,
    resolve_raw_file_llm_calls_chunk_chars,
    resolve_raw_file_llm_calls_per_chunk,
    resolve_raw_file_max_api_calls,
    resolve_raw_file_max_api_calls_by_source,
    resolve_raw_file_max_bytes,
    resolve_raw_file_max_runtime_seconds,
    resolve_raw_retention_max_file_bytes,
    resolve_raw_retention_max_source_bytes,
)
from athenaeum.merge_settings import (  # noqa: F401
    DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE,
    STRUCTURED_UPSERT_PROTECTED_KEYS,
    STRUCTURED_UPSERT_PROVENANCE_KEYS,
    resolve_auto_supersession_enabled,
    resolve_google_contact_keys,
    resolve_max_merge_sources,
    resolve_merge_body_preview_chars,
    resolve_min_cluster_cohesion,
    resolve_min_cluster_cohesion_scopes,
    resolve_min_merge_confidence,
    resolve_name_collision_automerge_enabled,
    resolve_name_similarity_threshold,
    resolve_rejected_merge_cooldown_days,
    resolve_reversible_verdict_auto_apply_enabled,
    resolve_source_trust_edges,
    resolve_source_trust_enabled,
    resolve_standing_state_claim_kinds,
    resolve_strong_identifier_keys,
    resolve_structured_upsert,
    resolve_supersession_asserter_weekly_max,
    resolve_supersession_claim_window_max,
    resolve_supersession_self_revision_window_days,
    resolve_verdict_ledger_enabled,
    resolve_wiki_dedupe_min_body_chars,
    resolve_wiki_dedupe_min_confidence,
)
from athenaeum.models import default_model_rates
from athenaeum.owner_settings import (  # noqa: F401
    OWNER_BRIDGE_MEMORY_TYPES,
    owner_addresses,
    resolve_owner,
    resolve_owner_asserter,
    resolve_owner_bridge_memory_types,
    write_owner_config,
)
from athenaeum.page_settings import (  # noqa: F401
    DEFAULT_OVERSIZE_HARD_CEILING_CHARS,
    DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS,
    DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN,
    DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN,
    DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN,
    DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS,
    DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN,
    DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS,
    DEFAULT_PAGE_RECOMPILE_MODE,
    DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES,
    DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN,
    DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION,
    DEFAULT_PAGE_SIZE_THRESHOLD_CHARS,
    PAGE_RECOMPILE_AUTO_APPLY_CLASSES,
    PAGE_RECOMPILE_MODES,
    _page_recompile_budget_value,
    resolve_oversize_hard_ceiling_chars,
    resolve_page_flag_bytes,
    resolve_page_recompile_auto_apply_class,
    resolve_page_recompile_max_api_calls_per_run,
    resolve_page_recompile_max_auto_applies_per_run,
    resolve_page_recompile_max_input_chars_per_run,
    resolve_page_recompile_max_open_items,
    resolve_page_recompile_max_pages_per_run,
    resolve_page_recompile_min_parent_chars,
    resolve_page_recompile_mode,
    resolve_page_recompile_never_auto_types,
    resolve_page_recompile_opening_max_pages_per_run,
    resolve_page_recompile_rejoin_fraction,
    resolve_page_size_threshold_chars,
    resolve_page_type_field_groups,
    resolve_page_warn_bytes,
    resolve_shared_content_page_type,
    resolve_unmarked_sentence_max_ratio,
)
from athenaeum.recall_settings import (  # noqa: F401
    _RECALL_FLOOR_ENV,
    PUSH_CONTEXT_CARRYOVER_DEFAULT,
    PUSH_EXCERPT_CHARS_DEFAULT,
    PUSH_EXCERPT_CHARS_MAX,
    RECALL_CAP_CEILING_DEFAULT,
    RECALL_HYBRID_FTS5_WEIGHT_DEFAULT,
    RECALL_HYBRID_GUARD_RANK_DEFAULT,
    RECALL_HYBRID_K_DEFAULT,
    resolve_person_registry_root,
    resolve_push_context_carryover,
    resolve_push_excerpt_chars,
    resolve_push_metrics_enabled,
    resolve_push_record_query_terms,
    resolve_push_token_budget,
    resolve_recall_cap_ceiling,
    resolve_recall_hybrid,
    resolve_recall_hybrid_fts5_weight,
    resolve_recall_hybrid_guard_rank,
    resolve_recall_hybrid_k,
    resolve_recall_relevance_floor,
    resolve_recall_sub_pages_cap,
    resolve_search_backend,
)
from athenaeum.receipt_settings import (  # noqa: F401
    DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE,
    DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS,
    DEFAULT_RECEIPT_SIGNING_OP_REFERENCE,
    DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF,
    RECEIPT_ANCHOR_ADAPTERS,
    RECEIPT_SEALERS,
    RECEIPT_SIGNING_KEY_PROVIDERS,
    WITNESS_KEY_STRENGTHS,
    ReceiptAnchorConfigError,
    ReceiptSealerConfigError,
    resolve_receipt_anchor_adapters,
    resolve_receipt_anchor_ots_block_source,
    resolve_receipt_anchor_ots_calendars,
    resolve_receipt_anchor_timeout_seconds,
    resolve_receipt_sealer,
    resolve_receipt_signing_key_provider,
    resolve_receipt_signing_op_reference,
    resolve_receipt_signing_public_key_openssh,
    resolve_receipt_signing_public_key_ref,
    resolve_transcript_receipts_enabled,
    resolve_witness_attestation_enabled,
    resolve_witness_keys,
    resolve_witness_ledger_enabled,
    resolve_writer_registry_path,
)
from athenaeum.run_settings import (  # noqa: F401
    DEFAULT_BATCH_LEASE_SECONDS,
    DEFAULT_LIBRARIAN_MAX_API_CALLS,
    DEFAULT_LIBRARIAN_MAX_FILES,
    DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS,
    _resolve_librarian_budget,
    resolve_batch_failure_report_after,
    resolve_batch_lease_seconds,
    resolve_batch_mode,
    resolve_delta_max_affected_clusters,
    resolve_delta_max_affected_members,
    resolve_drain_warn_days,
    resolve_full_compile_every_days,
    resolve_heartbeat_interval,
    resolve_live_session_guard_enabled,
    resolve_live_session_guard_quiet_window_seconds,
    resolve_lock_break_stale_after,
    resolve_lock_heartbeat_interval,
    resolve_lock_timeout,
    resolve_lock_warn_stale_after,
    resolve_maintenance_scan_interval_hours,
    resolve_max_api_calls,
    resolve_max_files,
    resolve_pre_entity_runtime_share,
    resolve_pull_before_run,
    resolve_push_after_run,
    resolve_push_branch,
    resolve_push_remote,
    resolve_quiesce_max_hours,
    resolve_reasoning_trigger_backlog_bytes,
    resolve_reasoning_trigger_backlog_files,
    resolve_reasoning_trigger_interval_hours,
    resolve_reasoning_trigger_nightly_backstop_hours,
    resolve_retire,
)
from athenaeum.serve_settings import (  # noqa: F401
    DEFAULT_SERVE_HOST,
    DEFAULT_SERVE_PORT,
    DEFAULT_SERVE_TRANSPORT,
    SERVE_TRANSPORTS,
    _normalize_audience_roles,
    resolve_serve_audit_log,
    resolve_serve_auth_allowed_clients,
    resolve_serve_auth_allowed_identities,
    resolve_serve_auth_clock_leeway,
    resolve_serve_auth_issuer,
    resolve_serve_auth_jwks_refetch_interval,
    resolve_serve_auth_jwks_uri,
    resolve_serve_auth_max_token_lifetime,
    resolve_serve_auth_resource,
    resolve_serve_auth_scopes,
    resolve_serve_host,
    resolve_serve_port,
    resolve_serve_profile,
    resolve_serve_sensitive_reads,
    resolve_serve_tools,
    resolve_serve_transport,
)
from athenaeum.spend_settings import (  # noqa: F401
    _SPEND_ACCOUNT_RE,
    _SPEND_NO_LIMIT_WORDS,
    _SPEND_SHIPPED_DEFAULTS,
    DEFAULT_CLASSIFY_MODEL,
    DEFAULT_REASONING_T2_MODEL,
    DEFAULT_SPEND_MAX_USD_PER_DAY,
    DEFAULT_SPEND_MAX_USD_PER_RUN,
    DEFAULT_SPEND_WARNING_THRESHOLD_PCT,
    DEFAULT_VERIFY_MODEL,
    SPEND_KEY_MAX_TOKENS_PER_DAY,
    SPEND_KEY_MAX_TOKENS_PER_RUN,
    SPEND_KEY_MAX_USD_PER_DAY,
    SPEND_KEY_MAX_USD_PER_RUN,
    SPEND_NON_METERED_QUALIFIER,
    SPEND_SOURCE_CONFIG,
    SPEND_SOURCE_DEFAULT,
    SPEND_SOURCE_ENV,
    SPEND_SOURCE_NONE,
    SPEND_SOURCE_RUN,
    SPEND_SOURCE_SKIPPED,
    SpendLimit,
    _resolve_spend_usd_limit,
    _system_local_timezone,
    check_spend_per_day_needs_ledger,
    format_spend_limit,
    get_classify_model,
    invalid_spend_usd_limit_values,
    preflight_model_rates,
    resolve_model,
    resolve_model_rates,
    resolve_spend_account,
    resolve_spend_accounting_timezone,
    resolve_spend_ledger_enabled,
    resolve_spend_ledger_path,
    resolve_spend_max_pct_per_day,
    resolve_spend_max_tokens_per_day,
    resolve_spend_max_tokens_per_run,
    resolve_spend_max_usd_per_day,
    resolve_spend_max_usd_per_run,
    resolve_spend_warning_threshold_pct,
    resolve_spend_weekly_token_limit,
    spend_limit_fields,
    spend_per_day_ledger_message,
    spend_per_day_limits_without_ledger,
    spend_usd_per_day_limit,
    spend_usd_per_run_limit,
)
from athenaeum.storage import local
from athenaeum.storage_settings import (  # noqa: F401
    _KEY_SOURCE_OPTIONS,
    _OP_REF_SCHEME,
    _PII_HAZARD_CLASSIFIER_VALID_MODES,
    ALL_PAGE_TYPES,
    CONTACT_DETAILS_CLASS,
    CONTACT_DETAILS_PROTECT_RULE,
    DEFAULT_CONTACT_RULE_FIELDS,
    DEFAULT_KEY_SOURCE_TYPE,
    HISTORY_VALUES,
    IMPLEMENTED_KEY_SOURCE_TYPES,
    PREVIOUS_READ_MAPPING,
    REDACTION_LEDGER_LOCATIONS,
    SCOPE_ANY,
    SCOPE_WRITTEN,
    VALID_SENSITIVITY_ROUTING_ACTIONS,
    ErasureKeySourceSpec,
    PiiHazardClassifierConfigError,
    SensitivityRoutingConfigError,
    class_shorthand_rules,
    default_field_rules,
    erasure_key_source_ref,
    resolve_contact_details,
    resolve_erasure_key_source,
    resolve_hold_unscreened_raw,
    resolve_off_corpus_adapter_name,
    resolve_off_corpus_enabled,
    resolve_pii_hazard_classifier_interpreter,
    resolve_pii_hazard_classifier_mode,
    resolve_pii_hazard_classifier_timeout_secs,
    resolve_pii_hazard_classifier_weights_path,
    resolve_pii_scan_exclude,
    resolve_redaction_ledger_location,
    resolve_retention_pack_overrides,
    resolve_retention_pack_selection,
    resolve_screening,
    resolve_sensitivity_classes,
    resolve_sensitivity_routing,
    resolve_storage_adapters,
    resolve_storage_config_with_adapter,
    resolve_storage_git_hooks_and_signing,
    resolve_storage_history,
    resolve_storage_intake_roots,
    resolve_storage_mapping,
    resolve_storage_routes,
    write_storage_intake_roots,
)

logger = logging.getLogger(__name__)


def resolve_reindex_full_rehash_max_age_days(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> float:
    """Resolve the periodic full-re-hash backstop age in days (athenaeum#373, default 7).

    The athenaeum#370 stat pre-filter reuses a stored content hash whenever a file's
    ``(mtime_ns, size)`` match the manifest, so a content edit that preserved
    BOTH would slip past until a full re-hash. On an INCREMENTAL build, when the
    manifest has not recorded a full re-hash within this many days, the search
    backend re-reads and re-hashes EVERY file for one build (still applying the
    change delta incrementally — no full re-embed / FTS5 rebuild). Read from
    ``librarian.reindex.full_rehash_max_age_days``.

    ``0`` or negative => always re-hash; a very large value => effectively never.
    ``bool`` (an ``int`` subclass) and non-numeric values fall through to the
    default so ``full_rehash_max_age_days: yes`` cannot read as ``1``.
    """
    default = 7.0
    if config is None:
        config = _load_config_from_disk(knowledge_dir)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            reindex_cfg = cfg.get("reindex")
            if isinstance(reindex_cfg, dict):
                raw = reindex_cfg.get("full_rehash_max_age_days")
                if not isinstance(raw, bool) and isinstance(raw, (int, float)):
                    return float(raw)
    return default


def resolve_undo_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the one undo window, in days (issue athenaeum#3617).

    Every Athenaeum undo area reads this single setting; entries in the shared undo
    area (:mod:`athenaeum.storage.undo`) older than it are purged by the nightly run.
    See ``docs/design/undo-window.md``.

    Precedence: ``ATHENAEUM_UNDO_WINDOW_DAYS`` env > yaml
    ``librarian.undo_window_days`` > ``7``. See :func:`_resolve_positive_int_knob`
    for the coercion contract (``bool`` / non-int / ``<= 0`` values fall through to
    the default).
    """
    return _resolve_positive_int_knob(
        config,
        "undo_window_days",
        "ATHENAEUM_UNDO_WINDOW_DAYS",
        7,
    )


# Issue athenaeum#2204: the SHARED foreground time budget (whole seconds) for
# every shipped Claude Code hook that still does synchronous work in its own
# critical path -- today that is `session-start-recall.sh`'s cheap residual
# foreground steps (config read, FTS5 build, stopword/overflow-template
# caching) and the packaged `athenaeum-claude-hook` adapter's single
# `build_context_for_turn` call. ONE shared default, not a per-hook table:
# the formerly-slow, formerly-foreground work each hook used to do in its own
# critical path -- the `op read` credential fetch and the vector index
# rebuild -- is now a detached background job behind a lock (see
# `session-start-recall.sh`'s "Background build" section), so the foreground
# work remaining in EITHER hook is uniformly cheap and a single number serves
# both without per-hook tuning. 10s leaves real headroom under the shipped
# `settings-snippet.json` SessionStart timeout (60, matching this script's
# own header recommendation -- AC5) and the UserPromptSubmit timeout (see
# that file) -- the budget exists to bound the *residual* foreground work,
# not to schedule the slow work itself.
HOOK_BUDGET_SECONDS_DEFAULT = 10


def resolve_hook_budget_seconds(config: dict[str, Any] | None) -> int:
    """Resolve the shared foreground time budget for a shipped Claude Code
    hook, in whole seconds (issue athenaeum#2204).

    Precedence: ``ATHENAEUM_HOOK_BUDGET_SECONDS`` env >
    :data:`HOOK_BUDGET_SECONDS_DEFAULT`. Env-only -- no yaml key (see
    ``resolve_hook_budget_seconds`` in ``scripts/gen_config_reference.py``'s
    ``_YAML_PATH_DECLARED``, ``None`` = genuinely no yaml key) -- because the
    value must be readable from a bare shell hook with no guaranteed
    python/yaml-parse path (``session-start-recall.sh`` already falls back to
    a yaml-less bash parser when the python config read fails), the same
    reasoning :func:`resolve_reasoning_tier_any_screen_enabled` documents for
    its own env-only knob. A malformed or non-positive env value WARNs (see
    :func:`_env_number`) and falls back to the default.

    ``session-start-recall.sh`` mirrors this exact precedence in bash (its
    own ``HOOK_BUDGET_SECONDS`` local, with the identical fallback literal)
    so the shell hook never needs a python call just to learn its own
    budget; ``tests/test_hook_budget_2204.py`` pins the two literals equal.
    The packaged ``athenaeum-claude-hook`` adapter
    (:mod:`athenaeum.claude_code_adapter`) calls this resolver directly
    (it already imports :mod:`athenaeum.config`) -- one variable, one
    resolver, read by both paths, per this issue's explicit ruling that two
    independently-tuned budgets would be a second thing to keep in sync.
    """
    value = _env_number("ATHENAEUM_HOOK_BUDGET_SECONDS", int)
    if value is not None and value > 0:
        return value
    return HOOK_BUDGET_SECONDS_DEFAULT


def resolve_dimensions(config: dict[str, Any] | None) -> Any:
    """Resolve the ``dimensions:`` config block into a validated registry (athenaeum#714).

    Returns a :class:`athenaeum.dimensions.DimensionRegistry` — always
    non-empty: the six kernel dimensions (recorded-time, observed-time,
    valid-time, scope, subject, memory-class) are builtin and present
    regardless of config. ``dimensions:`` in ``athenaeum.yaml`` is a list of
    ADDITIONAL, deployment-declared dimensions (``engagement``, ``repo``,
    ``maturity``, ...) layered on top; a fresh install with no ``dimensions:``
    key gets the kernel-only registry, and ``athenaeum run`` behaves
    unchanged either way (nothing in the librarian pipeline consults a
    deployment dimension's ``applies_to`` unless one is declared).

    No env var: ``dimensions:`` is a structural block (a list of typed
    entries), not a scalar knob — there is no single value an env override
    could sensibly replace. Raises
    :class:`athenaeum.dimensions.DimensionRegistryError` on a malformed
    entry (unknown ``kind``/``null_means``/``state``, non-kebab-case name,
    duplicate name, an ``enum`` kind missing ``values``, or a name colliding
    with a kernel dimension) — a mis-declared dimension is a real config
    error, not something to silently drop, matching ``resolve_screening``'s
    fail-loud posture for a structural (not scalar) knob.
    """
    from athenaeum.dimensions import DimensionRegistryError, build_registry

    raw = config.get("dimensions") if isinstance(config, dict) else None
    try:
        return build_registry(raw)
    except DimensionRegistryError:
        raise


def render_dimensions_yaml_block(dimensions_config: list[dict[str, Any]]) -> str:
    """Render *dimensions_config* (a list of raw ``dimensions:`` entries) as
    the top-level YAML block athenaeum.yaml carries under the ``dimensions:``
    key — a trailing newline, no leading blank line.

    Deep-copied via ``yaml.safe_dump``'s own serialization (never a shared
    mutable default), so a caller mutating the input list after this call
    cannot retroactively change what was rendered.
    """
    if not dimensions_config:
        return "dimensions: []\n"
    body = yaml.safe_dump(
        {"dimensions": dimensions_config},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return body


def write_dimensions_config(knowledge_dir: Path, dimensions_config: list[dict[str, Any]]) -> Path:
    """Write *dimensions_config* back into ``<knowledge_dir>/athenaeum.yaml``'s
    top-level ``dimensions:`` key (issue athenaeum#2016), surgically — every
    OTHER key and every comment elsewhere in the file is left byte-identical.

    There is no existing "rewrite one key of athenaeum.yaml" helper in this
    codebase to reuse: ``_cmd_authority.py`` / ``_cmd_memory_class.py`` (the
    two config-adjacent ``_cmd_*.py`` commands with an ``--apply`` write
    path) mutate WIKI PAGE frontmatter, never ``athenaeum.yaml`` itself, and
    ``rule_proposals.approve_rule_proposal`` writes a SEPARATE file under
    ``rules/``, not back into the config. A ``yaml.safe_load`` ->
    ``yaml.safe_dump`` round trip of the WHOLE file was considered and
    REJECTED: this repo has no comment-preserving YAML writer dependency
    (only ``pyyaml``, not ``ruamel.yaml`` — see ``pyproject.toml``), and
    ``athenaeum init``'s own ``_DEFAULT_CONFIG_CONTENT`` is heavily commented;
    a whole-file round trip would silently strip every comment in the
    operator's config on the very first dimension ratification. This
    function instead edits ONLY the ``dimensions:`` block's own line span
    (:func:`_find_top_level_block`), appending a new block at EOF when the
    key is absent or only present in commented-out example form.

    Validates *dimensions_config* via :func:`athenaeum.dimensions.build_registry`
    BEFORE writing anything — a malformed entry fails loudly here, never
    reaching disk (propagates :class:`athenaeum.dimensions.DimensionRegistryError`).
    """
    from athenaeum.dimensions import build_registry

    build_registry(dimensions_config)  # fail loud before any write

    config_path = Path(knowledge_dir) / "athenaeum.yaml"
    text = local.read_config(knowledge_dir) or ""
    lines = text.splitlines(keepends=True)
    block = render_dimensions_yaml_block(dimensions_config)

    span = _find_top_level_block(lines, "dimensions")
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        new_text = "".join(lines)
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n" if new_text.endswith("\n") else "\n\n"
        new_text += block
    else:
        start, end = span
        new_text = "".join(lines[:start]) + block + "".join(lines[end:])

    local.write_config(knowledge_dir, new_text)
    return config_path


def _find_dimension_entry_index(entries: list[Any], dimension_name: str) -> int | None:
    """Index of the ``dimensions:`` list entry named *dimension_name*, or
    ``None``. Used by :func:`restore_operator_dimension`.
    """
    for i, entry in enumerate(entries):
        if isinstance(entry, dict) and entry.get("name") == dimension_name:
            return i
    return None


def restore_operator_dimension(knowledge_dir: Path, dimension_name: str) -> dict[str, Any]:
    """Reverse a retirement end to end (issue athenaeum#2016): ``RETIRED`` ->
    ``BACKFILL`` on the registry entry, written back to ``athenaeum.yaml``.

    Never touches a page's coordinate — un-retiring restores the REGISTRY
    entry only; nulled coordinates are never resurrected (see
    :func:`athenaeum.dimensions.restore_dimension`'s own docstring). Raises
    :class:`athenaeum.dimensions.DimensionRegistryError` for an unknown
    dimension name.
    """
    from athenaeum.dimensions import (
        DimensionRegistryError,
        parse_dimension_entry,
        restore_dimension,
    )

    cfg = _load_config_from_disk(knowledge_dir)
    entries = list(cfg.get("dimensions") or [])
    idx = _find_dimension_entry_index(entries, dimension_name)
    if idx is None:
        raise DimensionRegistryError(
            f"dimension {dimension_name!r} is not declared in athenaeum.yaml's dimensions: list"
        )

    dim = parse_dimension_entry(entries[idx])
    restored = restore_dimension(dim)

    new_entry = dict(entries[idx])
    new_entry["state"] = restored.state
    entries[idx] = new_entry
    write_dimensions_config(knowledge_dir, entries)

    return {"name": dimension_name, "state": restored.state}


_DEFAULT_CONFIG_CONTENT = """\
# Athenaeum sidecar configuration
# See https://github.com/Kromatic-Innovation/athenaeum for docs.

# Toggle per-turn auto-recall (UserPromptSubmit hook).
# When false, the hook exits immediately — recall is only via explicit MCP tool calls.
auto_recall: true

# Search backend for recall queries: "vector" (hybrid semantic + FTS5, the
# default) or "fts5" (keyword only, the opt-out).
# vector: Chromadb with local embeddings, fused with FTS5 via reciprocal-rank
#   fusion (recall.hybrid, default on). Requires: pip install athenaeum[vector]
#   -- a default install without it degrades to fts5 (both for recall
#   queries and for `reindex`/`session-end`) with one logged warning, no
#   traceback.
# fts5: SQLite FTS5 with BM25 ranking and porter stemming. No extra
#   dependencies. Set search_backend: fts5 to opt out of vector.
search_backend: vector

# Vector backend settings (used when search_backend: vector, or as the
# fallback-warning message's install hint when chromadb is missing)
# vector:
#   provider: chromadb
#   collection: wiki

# Reads are decided by the `access:` policy block (see
# docs/guides/access-migration.md). The old `serve.audience` pin is gone;
# `athenaeum access migrate` turns an existing one into a policy.

# Intake screening at remember() time (issue athenaeum#320). The write-side complement
# to athenaeum#312's read-time scoping: classifies sensitive raw intake and stamps a
# read-time `access:` label BEFORE the append-only write, so recall never
# surfaces regulated content to a restricted caller. UNSET / empty = no
# screening (existing installs unchanged). This first slice screens `medical`
# only. Action values: `label_restrict` (store but stamp `access:`, default
# `personal`), `off` (skip). `drop` is reserved for future pure-secret
# categories and is rejected as a config error here (medical is label-first,
# never dropped). Per-category action precedence:
# ATHENAEUM_SCREEN_MEDICAL env > this file > default (off).
# screening:
#   medical:
#     action: label_restrict   # label_restrict | off   (default: off)
#     access: personal         # access level stamped when action=label_restrict

# Dimension registry (issue athenaeum#714). Athenaeum ships the six KERNEL
# dimensions (recorded-time, observed-time, valid-time, scope, subject,
# memory-class) unconditionally — they need no config. `dimensions:` here
# declares ADDITIONAL, deployment-specific axes on top; UNSET = kernel-only
# (existing installs unchanged). See docs/reference/configuration.md's "Dimension
# registry" section for the full field reference.
# dimensions:
#   - name: engagement          # kebab-case, unique; must not collide with a
#                                # kernel dimension name
#     kind: identity             # interval | hierarchy | enum | identity
#     null_means: unknown        # universal | unknown
#     separates: true            # separator (may yield DISTINCT) vs sequencer
#     applies_to:                # selector bounding which claims carry this
#       memory_class: [entity]   # axis; {} / omitted = applies to every claim
#     state: backfill            # backfill | enforced | retired
#     origin: operator           # builtin | operator | proposed:<id>
#     since: 2026-08-01

# Workspace owner identity (issue athenaeum#263). Designates the single canonical
# person this knowledge base belongs to so the librarian keeps the owner a
# singleton instead of fragmenting across commit-authorship / footnote
# fragments and a parallel ``user_*`` alias family. ENTIRELY OPTIONAL — when
# unset, every owner-aware behavior (person auto-bind, owner dedup join keys,
# ``user_*`` reference routing) is inert. Set no personal identity in source;
# only the operator's athenaeum.yaml carries it.
#   uid: canonical owner person UID. Owner fragments auto-bind (merge) into
#     this page rather than persisting standalone.
#   google_contact: owner Google contact id; two person pages sharing it are
#     treated as duplicates.
#   aliases: optional name/handle aliases (display names, git author emails,
#     ``user_*`` handles). Pages whose name/handle/process-context author
#     matches an alias auto-bind to the owner. The ``user_*`` namespace is
#     always treated as an owner alias when an owner is configured. Name
#     aliases must be FULL names (>=2 tokens) — a single-token alias is
#     ignored for name matching so it cannot absorb every same-named stranger.
#   emails: optional list of the owner's OWN mailbox addresses. NOT a match
#     signal — it is an exclusion list. The person merge refuses to union one
#     of these onto a page that is not the owner's, so a contaminated import
#     fragment cannot attribute the operator's mailbox to an unrelated
#     contact (issue athenaeum#1739).
#   bridge_memory_types: auto-memory ``memory_type`` values whose notes are
#     also routed to the owner's page (default ["user"]; [] disables). A
#     routed note is bridged into the entity tier once per content and only
#     the owner's page can be edited from it. Needs ``uid``.
# owner:
#   uid: <owner-person-uid>
#   google_contact: people/<google-contact-id>
#   aliases:
#     - <your_user_handle>
#     - <Your Name>
#   emails:
#     - <you@example.com>

# Person dedup join keys (issue athenaeum#269). `dedupe persons` always compares the
# generic ``google_contact`` field. Operators whose contacts carry the
# same Google contact id under additional namespace-specific field names
# can list those EXTRA field names here: --find then compares each with the same
# field on other pages, and the merge keeps them.
# Unset = dedup on ``google_contact`` only. Keep no personal contact
# namespace literal in source; only the operator's athenaeum.yaml carries it.
# dedupe:
#   google_contact_keys:
#     - google_contact_<namespace>

# Recall configuration.
# extra_intake_roots: additional directories (resolved relative to the
# knowledge root, or absolute) that the index build will scan recursively alongside
# wiki/. Intended for agent-written raw memory trees. An absolute entry must be an
# existing directory, or loading this file fails; it is read through the store, read
# only. Set to [] to
# disable and restrict recall to the compiled wiki only.
# recall:
#   extra_intake_roots:
#     - raw/auto-memory

# Librarian pipeline configuration.
# cluster_threshold: cosine cutoff for auto-memory clustering (C2,
#   issue athenaeum#196). Higher = tighter clusters; 0.55 is tuned against the
#   near-duplicate clustering fixture.
# cluster_output: canonical JSONL output path (relative to knowledge
#   root). Each run also writes a timestamped sibling and atomically
#   replaces this path.
# rotation_retention: number of timestamped cluster-report rotations to
#   keep; older ones are pruned after each run (issue athenaeum#311). Rotations are
#   debugging artifacts, not recovery-critical (recovery is git-based).
#   Precedence: ATHENAEUM_ROTATION_RETENTION env, then this key, then 30.
#   0 (or negative) disables pruning (keep all).
# max_files: per-run intake batch size — stop after processing this many
#   raw files (issue athenaeum#232). Precedence: --max-files CLI flag, then
#   ATHENAEUM_MAX_FILES env, then this key, then 50.
# batch_mode: submit tier-2/tier-3 LLM calls via the Anthropic Messages
#   Batch API at a 50% token discount (issue athenaeum#236). Latency-tolerant:
#   most batches finish within an hour, 24h worst case — intended for the
#   nightly run. Precedence: --batch-mode CLI flag, then
#   ATHENAEUM_BATCH_MODE env, then this key, then off.
# batch: PER-KNOB batch selection (issue athenaeum#1175), under this
#   `librarian:` parent — deliberately NOT a new `llm.batch`, because batch
#   is a property of how the librarian RUN is executed, not of the LLM
#   routing layer, and it must fall back to `librarian.batch_mode`.
#     librarian:
#       batch:
#         classify: false
#         write: true
#   Only `classify` and `write` are ever batched. An absent knob key falls
#   back to the resolved `batch_mode`, so a config that sets only
#   `batch_mode` is unchanged. A knob set here turns the run into a batch run
#   even when `batch_mode` is off — but `--no-batch-mode` remains a hard off
#   that no yaml key can defeat. Setting a NON-batchable knob to true is a
#   config error (the run refuses), not a silent no-op.
# retire: move-then-retire of raw auto-memory (issue athenaeum#261). DEFAULT ON.
#   When on, `athenaeum run` MOVES non-contradictory raw/auto-memory facts
#   into their wiki entry and `git rm`s the raw (recovery is git-only).
#   Set false to disable; the --no-retire CLI flag overrides to off. See
#   README "Data lifecycle & upgrade impact".
# ephemeral_scopes: glob patterns (matched against the auto-memory scope
#   DIRECTORY NAME) for inherently-throwaway operational scopes whose
#   intake must NEVER become a durable wiki/auto-*.md page (issue athenaeum#278).
#   A raw file in a matching scope -- or one carrying an explicit
#   `ephemeral: true` frontmatter flag -- is dropped before clustering.
#   Setting this key REPLACES the built-in defaults
#   (*hestia-routine*, *var-folders*, *private-tmp*, *-cctest-*); an empty
#   list disables scope-based dropping. Same set drives `athenaeum
#   auto-memory prune`.
# operational_markers: optional lower-cased content substrings for
#   operational families (issue athenaeum#278). CONSERVATIVE: the classifier drops
#   an intake on markers ONLY when >= 2 distinct markers are present, so a
#   single incidental word never clobbers a legit note. DEFAULT-EMPTY.
#   Markers are SUBSTRING-matched: avoid <=3-char markers (e.g. "ci" would
#   match "decision"/"specific") -- prefer distinctive multi-word phrases.
# min_cluster_cohesion: cohesion floor that suppresses low-cohesion
#   cross-scope OVER-CLUSTERS (issue athenaeum#278). A cluster whose
#   cluster_centroid_score (mean intra-cluster cosine) is strictly below
#   this value AND which spans >= min_cluster_cohesion_scopes distinct
#   origin scopes is NOT materialized into wiki/auto-*.md; its raw members
#   stay in place (not retired) for a coherent cluster to absorb later.
#   DEFAULT 0.0 (OFF) -- the ~0.47 gap that separates over-clusters
#   (<=0.46) from coherent pages (>=0.5) is corpus-specific, so a baked-in
#   floor could mis-suppress on a different corpus. Recommended opt-in for
#   the reference corpus: 0.47.
# min_cluster_cohesion_scopes: minimum distinct origin_scopes a cluster
#   must span for the cohesion floor to apply (issue athenaeum#278). DEFAULT 4 --
#   observed over-clusters span 8-17 scopes, legitimate pages 1-3, so 4
#   sits in the clean margin and a low-cohesion single-/few-scope cluster
#   is never suppressed.
# max_merge_sources: merge-PROPOSAL fan-in cap (athenaeum#400, tightened athenaeum#421).
#   A propose_merge folding more than this many sources is suppressed before
#   it reaches wiki/_pending_merges.md (a merge proposal is a pairwise /
#   small-group refinement, not a mega-fold). DEFAULT 5 (active); env
#   ATHENAEUM_MAX_MERGE_SOURCES > this key > default; 0/negative disables.
# min_merge_confidence: optional merge-PROPOSAL resolver-confidence floor
#   (athenaeum#400). DEFAULT 0.0 (OFF); opt-in. env ATHENAEUM_MIN_MERGE_CONFIDENCE >
#   this key > default.
# wiki_dedupe_min_confidence: pair-cosine floor for wiki-dedupe `duplicate`
#   proposals (athenaeum#2080). DEFAULT 0.75. A duplicate verdict whose pair
#   cosine is below it is archived (`below_confidence_floor` in the dedupe
#   attribution snapshot) instead of queued. 0 disables. env
#   ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE > this key > default.
# page_warn_bytes: DEPRECATED (athenaeum#2536). Soft byte threshold for the
#   oversized-page bucketing the nightly run logs (athenaeum#310). Warn-only --
#   nothing is blocked or modified. `athenaeum status` no longer reports it
#   (athenaeum#3378). Precedence: ATHENAEUM_PAGE_WARN_BYTES env, then this
#   key, then 8192. Superseded by page_size_threshold_chars, which the split
#   machinery itself acts on; read the page-recompile backlog block in
#   `athenaeum status` instead.
# page_flag_bytes: DEPRECATED (athenaeum#2536). Louder byte threshold above
#   which a page is logged as a non-fatal WARNING during `athenaeum run`
#   (athenaeum#310) and reported by `athenaeum correct-notes`. Still warn-only
#   (the tier-3 merge body cap is separate and unchanged). Precedence:
#   ATHENAEUM_PAGE_FLAG_BYTES env, then this key, then 16384. Superseded by
#   oversize_hard_ceiling_chars; see page_warn_bytes.
# drain_warn_days: backlog-drain ETA threshold in days (issue athenaeum#470). At the
#   end of any run that leaves raw intake undrained (and in `athenaeum
#   status`), the advisor projects time-to-drain from OBSERVED throughput
#   (the athenaeum#378 spend ledger) and emits a WARNING naming the `athenaeum drain`
#   remedy only when the projection EXCEEDS this many days; below it stays
#   silent. Precedence: this key, then 3. bool/non-positive fall through.
# name_collision_automerge: auto-merge the UNAMBIGUOUS subset of collisions
#   the nightly name-collision scan finds (issue athenaeum#1170). DEFAULT FALSE, deliberately --
#   issue athenaeum#1170 was split from the one-time destructive repair sweep
#   over collisions ALREADY PRESENT in the operator's live corpus (issue
#   athenaeum#1246, ~operator-gated and blocked by this issue); shipping
#   auto-merge on by default would make the very next nightly run perform
#   that unattended sweep, defeating the split. An operator who sets this
#   true gets auto-merge of the unambiguous subset only -- an ambiguous
#   collision always queues for human review regardless -- and every
#   auto-merge is reversible via git by construction. See
#   resolve_name_collision_automerge_enabled. bool values only; anything
#   else falls through to false.
# librarian:
#   cluster_threshold: 0.55
#   cluster_output: raw/_librarian-clusters.jsonl
#   rotation_retention: 30
#   max_files: 50
#   batch_mode: false
#   batch:
#     classify: false
#     write: false
#   retire: true
#   live_session_guard: true
#   live_session_guard_quiet_window_seconds: 1800
#   ephemeral_scopes:
#     - "*hestia-routine*"
#     - "*var-folders*"
#     - "*private-tmp*"
#     - "*-cctest-*"
#   operational_markers: []
#   min_cluster_cohesion: 0.0
#   min_cluster_cohesion_scopes: 4
#   max_merge_sources: 5
#   min_merge_confidence: 0.0
#   unmarked_sentence_max_ratio: 0.5
#   page_warn_bytes: 8192
#   page_flag_bytes: 16384
#   drain_warn_days: 3
#   name_collision_automerge: false

# LLM provider selection (issue athenaeum#330). Chooses the backend the librarian
# compile path (tiers, contradiction detector, resolver) talks to.
#   api (default): the Anthropic SDK. Requires ANTHROPIC_API_KEY; params
#     (incl. prompt caching and the Batch API) pass through unchanged.
#   claude-cli: the operator's ambient Claude Code SUBSCRIPTION login, via
#     `claude -p --system-prompt ... --output-format json`. No API key and no
#     credential handling (same ambient-auth stance as the git-push path).
#     cache_control is stripped; batch mode is NOT supported (loud error);
#     token counts are recorded but estimated_cost_usd reports $0
#     (subscription-covered). Precedence: env ATHENAEUM_LLM_PROVIDER > this
#     key > api. See docs/reference/configuration.md "LLM provider selection".
# llm:
#   provider: api

# Model selection (issue athenaeum#232). Per knob: env var wins over the yaml key,
# which wins over the built-in default. Values are free-form model id
# strings passed to the Anthropic SDK.
# classify: Tier-2 classifier + C4 contradiction detector
#   (env: ATHENAEUM_CLASSIFY_MODEL).
# write: Tier-3 writer (env: ATHENAEUM_WRITE_MODEL).
# topic: recall query-topic extraction (env: ATHENAEUM_TOPIC_MODEL).
# resolve: contradiction resolver (env: ATHENAEUM_RESOLVE_MODEL).
# models:
#   classify: claude-haiku-4-5-20251001
#   write: claude-sonnet-5
#   topic: claude-haiku-4-5-20251001
#   resolve: claude-opus-5

# Per-MTok pricing table (issue athenaeum#783). UNLIKE the sections above, this
# block is ACTIVE (not commented out): athenaeum.yaml is the authoritative
# source for model pricing, and an unpriced model a run resolves to is a
# LOUD startup failure (exits non-zero, naming the model and this key) rather
# than a silent fall-through to the blended average — so a fresh install must
# ship priced correctly out of the box. Seeded here from the current
# athenaeum.models._MODEL_RATES_USD_PER_MTOK table (edit that constant, not
# this file, when a vendor price changes — this block is regenerated by
# write_default_config() from that single update site, never hand-copied).
# Each entry is ``<model-id-prefix>: [input_usd_per_mtok, output_usd_per_mtok]``,
# matched by LONGEST prefix so a dated id (e.g. claude-haiku-4-5-20251001)
# resolves to the right family. Schema contract: ONE rate per prefix, no mode
# dimension — a time-boxed promo rate or a per-request-mode rate (e.g.
# Opus 5 "fast" mode) cannot be expressed here by design; both are out of
# scope for athenaeum#783. Malformed entries (wrong arity, non-numeric, negative) warn
# and are ignored, same as every other yaml knob.
{{PRICING_YAML_BLOCK}}

# API spending limits (issue athenaeum#3372). A run stops when its estimated
# cost reaches max_usd_per_run, or when today's total reaches max_usd_per_day
# (the per-day limit needs the spend ledger, which is on by default). These
# are the shipped defaults; raise them if a first large import needs more.
# Set a key to null for no limit (ATHENAEUM_SPEND_MAX_USD_PER_RUN / _PER_DAY
# accept the word none or null in the environment).
spend:
  max_usd_per_run: 10.0
  max_usd_per_day: 20.0

# Opus-backed resolver caps (issue athenaeum#126).
# resolve_max_per_run: cap on resolver calls per ingest. Surplus contradictions
#   are escalated without a proposal (degraded mode). Default raised from
#   50 to 250 in issue athenaeum#187. Env override: ATHENAEUM_RESOLVE_MAX_PER_RUN.
# contradiction:
#   resolve_max_per_run: 250  # raised from 50 in athenaeum#187

# Contradiction resolver (issue athenaeum#126). See docs/design/auto-resolve.md for the
# full knob set (auto_apply, auto_apply_threshold, full_body_token_cap). The
# model used to propose a winner once Haiku flags a contradiction reads
# ``models.resolve`` (see the model block above); env override:
# ATHENAEUM_RESOLVE_MODEL.

# Pluggable storage-surface layer (issue athenaeum#429). Maps each entity class (the
# wiki frontmatter `type`) onto a STORAGE ADAPTER — a backing store + a corpus
# policy (embedded / recallable / merge_eligible). UNSET = every class uses the
# built-in `wiki-markdown-embedded` surface (the flat wiki/, full corpus
# participation) — byte-identical to pre-athenaeum#429 behavior. Two adapters ship built
# in and need no definition here: `wiki-markdown-embedded` (default) and
# `excluded` (a surface OUTSIDE wiki/, no embed/recall/merge — what athenaeum#427's PII
# surface consumes). Adding a surface is config + a mapping, no core change.
# NOTE: this is a STORAGE-surface adapter, NOT the source→raw-intake adapter of
# docs/extending/adapter-contract.md — different concept, opposite ends of the pipeline.
#
#   adapters:                      # custom adapters (built-ins are implicit)
#     contacts-excluded:
#       backing_store: markdown    # required
#       surface_root: contacts     # required; relative to knowledge root,
#                                  #   or absolute. Keep OUTSIDE wiki/ to be
#                                  #   excluded by construction.
#       corpus_policy:             # each key FAILS CLOSED (omitted => false)
#         embedded: false
#         recallable: false
#         merge_eligible: false
#   mapping:                       # entity `type` -> adapter name
#     pii: excluded                # route the pii class to the built-in surface
#   # routes: nothing is routed unless a rule says so. One rule per page type
#   # (or per page type + fields, or per sensitivity class); `to` is ONE location.
#   # A field rule's target must be a location marked `sensitive: true`.
#   #   routes:
#   #     - page_type: person            # fields omitted = the whole page type
#   #       to: [shared-notes]
#   #     - page_type: person
#   #       fields: [email, phone]       # these fields only, kept in a vault
#   #       to: [contacts-vault]
#   #     - sensitivity_class: secret    # where free-text values of this class go
#   #       to: [contacts-vault]
# storage:
#   history: git                   # git (default) | none: plain files, no repository
#                                  #   (`athenaeum init --no-history`); no restore point,
#                                  #   no undo, no history-based commands
#   git:
#     hooks_and_signing: false     # false (default): athenaeum's own git commands run with
#                                  #   hooks and commit/tag signing off; true: your own git
#                                  #   hooks and signing configuration applies
#   intake_roots:                  # outside folders a symlink under raw/ may lead to. Read
#     - link: raw/auto-memory/my-project   # only. Every other symlinked folder is refused.
#       target: /path/to/project/memory    # The first `athenaeum run` records the links it
#                                  #   finds, once; after that only listed ones are read
#                                  #   (`athenaeum doctor` names any that are not listed).
#   mapping:
#     pii: excluded

# Authority manifest (issue athenaeum#426). Maps authoritative LIVE sources (skill
# files, code paths, config) to the topics/slugs they own, so a memory that
# merely duplicates content a live source already owns can be detected and
# converted to a one-line pointer stub instead of persisting a full copy.
# Precedence: ATHENAEUM_AUTHORITY_MANIFEST env > this key > default
# `<knowledge_root>/authority-manifest.yaml`. See docs/extending/authority-manifest.md
# and `athenaeum authority --help`.
# librarian:
#   authority_manifest_path: authority-manifest.yaml
"""


def _render_pricing_yaml_block() -> str:
    """Render the code-default rate table as an active ``pricing:`` yaml
    block (issue athenaeum#783), for :func:`write_default_config`.

    Generated from :func:`athenaeum.models.default_model_rates` — the SAME
    literal a maintainer edits when a vendor price changes — never a
    hand-copied second list, so ``_DEFAULT_CONFIG_CONTENT``'s static
    surrounding prose stays the only thing anyone edits by hand.
    """
    lines = ["pricing:"]
    for prefix, (input_rate, output_rate) in default_model_rates().items():
        lines.append(f"  {prefix}: [{input_rate}, {output_rate}]")
    return "\n".join(lines)


def default_llm_provider_for_new_config() -> str:
    """One-time decision for a BRAND-NEW ``athenaeum.yaml`` (issue athenaeum#2367):
    which ``llm.provider`` a freshly-created config should select.

    Called ONLY by :func:`write_default_config`, at the moment a knowledge
    root is first scaffolded. An EXISTING config is never consulted by this
    function and never rewritten by its caller (``write_default_config``'s
    own ``config_path.exists()`` guard, unchanged) — every subsequent read
    of ``llm.provider`` goes through :func:`athenaeum.provider.resolve_provider`
    as always, which this function does not touch or duplicate.

    Deliberately NOT named ``resolve_*``: it reads no yaml key (there is no
    config file yet to read), so it would read as a dead-literal resolver to
    ``tests/test_config_resolver_parity_generic.py``'s generic enumeration —
    this is a one-time default-content DECISION, not a knob resolution.

    ``ANTHROPIC_API_KEY`` set -> ``"api"`` (today's default, unchanged — the
    2026-11-05 athenaeum#2307 ruling only changes the KEYLESS case). Unset AND
    a usable ``claude`` binary is already on ``PATH`` -> ``"claude-cli"``, so
    a brand-new user's first ``remember``/``recall`` works with zero setup.
    Neither a key nor a usable binary -> ``"api"`` (unchanged); ``athenaeum
    init`` and ``athenaeum doctor`` name the missing credential and its fix
    instead of this function raising or guessing (athenaeum#2367 AC5).

    The binary-presence check below DUPLICATES
    :func:`athenaeum.provider.preflight_provider`'s ``"claude-cli"`` branch
    byte-for-byte on purpose, rather than importing and calling it: this is
    an L2 module, and :mod:`athenaeum.provider` (L3) transitively imports
    :mod:`athenaeum.outbound_pii` -> :mod:`athenaeum.sensitivity` ->
    :mod:`athenaeum.config` (module scope, pre-existing) — so a
    ``config -> provider`` edge, even function-local/deferred, closes a real
    import cycle (proven: it broke
    ``tests/test_import_graph_acyclic.py::test_no_import_scc_outside_allowed_baseline``
    during review). ``local.which`` (``shutil.which`` / ``os.path.exists``)
    is a plain lookup either copy makes directly, so both read the SAME live state —
    there is no drift risk the way a cached/memoized value would carry one.
    """
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "api"
    binary = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
    if local.which(binary) is not None:
        return "claude-cli"
    return "api"


def write_default_config(knowledge_dir: Path, *, history: str = "git") -> Path:
    """Write the default config file if it doesn't exist. Returns the path.

    ``history="none"`` (``athenaeum init --no-history``, athenaeum#3160) also
    writes an active ``storage.history: none`` block into the file it creates.
    An existing file is never touched, except the minimal marker a store opening writes
    (:data:`athenaeum.storage.local.STORE_MARKER_CONFIG`), which is replaced.
    """
    config_path = knowledge_dir / "athenaeum.yaml"
    if not local.probe(knowledge_dir).is_dir:
        # ``write_config`` creates missing parents; this function never has
        # (it used ``Path.write_text``), so a missing root still fails loudly.
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(config_path))
    # The marker a store opening writes (athenaeum#3646) sets nothing: it is replaced.
    if not local.probe(config_path).exists or local.is_config_marker(knowledge_dir):
        content = _DEFAULT_CONFIG_CONTENT.replace(
            "{{PRICING_YAML_BLOCK}}", _render_pricing_yaml_block()
        )
        if default_llm_provider_for_new_config() == "claude-cli":
            # Flip the shipped-commented-out example into an ACTIVE selection
            # (issue athenaeum#2367) -- the surrounding prose block (explaining
            # both values) stays exactly as written just above this literal.
            content = content.replace(
                "# llm:\n#   provider: api",
                "llm:\n  provider: claude-cli",
            )
        if importlib.util.find_spec("chromadb") is None:
            # athenaeum#3431: no `vector` extra, so write the backend that
            # works rather than one whose first `session-end` logs a fallback
            # warning. The yaml default (and an existing file) stay `vector`.
            content = content.replace(
                "\nsearch_backend: vector\n",
                "\n# Written as fts5 because the `vector` extra (chromadb) was not installed\n"
                "# when this file was created. After `pip install athenaeum[vector]`,\n"
                "# change it to `vector` for semantic search.\n"
                "search_backend: fts5\n",
                1,
            )
        if history == "none":
            content = content.rstrip("\n") + "\n\nstorage:\n  history: none\n"
        local.write_config(knowledge_dir, content)
    return config_path


def _resolve_extra_intake_entries(config: dict[str, Any] | None) -> list[str]:
    """``recall.extra_intake_roots`` as a list of its non-blank strings."""
    recall_cfg = (config or {}).get("recall") or {}
    entries = recall_cfg.get("extra_intake_roots") or []
    if not isinstance(entries, list):
        return []
    return [item for item in entries if isinstance(item, str) and item.strip()]


def extra_intake_entries(config: dict[str, Any] | None) -> list[str]:
    """The ``recall.extra_intake_roots`` entries as written, blank ones left out.

    :func:`resolve_extra_intake_roots` returns where they lead; this returns what
    the configuration calls them, which is what ``access: drops:`` goes by.
    """
    return _resolve_extra_intake_entries(config)


def resolve_extra_intake_roots(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
    *,
    include_missing: bool = False,
) -> list[Path]:
    """Resolve configured extra intake roots to absolute :class:`Path` values.

    Values under ``recall.extra_intake_roots`` that are relative are
    resolved against ``knowledge_dir``; absolute paths are passed through.
    Missing relative directories are dropped (with a warning) — a half-initialized
    knowledge base (no ``raw/auto-memory`` yet) should not break index
    rebuild. An absolute entry that is missing or is not a directory is an error
    when the configuration is loaded (:class:`StorageConfigError` naming the path),
    because each one is declared as an intake root the store reads, read only
    (no step is needed for a configuration that already names one). Returns an
    empty list when no extras are configured.

    With *include_missing* every declared folder is returned, there now or not,
    which is what asking whether a file is really gone needs (athenaeum#4242).
    """
    if config is None:
        config = _load_config_from_disk(knowledge_dir)

    resolved: list[Path] = []
    for item in _resolve_extra_intake_entries(config):
        candidate = Path(item)
        if not candidate.is_absolute():
            candidate = knowledge_dir / candidate
        candidate = candidate.expanduser()
        if include_missing:
            resolved.append(candidate)
            continue
        found = local.probe(candidate)
        if found.is_dir:
            resolved.append(found.resolved)
        else:
            logger.warning("extra_intake_root not found: %s", candidate)
    return resolved


def check_extra_intake_roots(config: dict[str, Any] | None) -> None:
    """Refuse a configured absolute ``recall.extra_intake_roots`` entry that is no directory.

    Each absolute entry (``~`` expanded) is declared as an intake root the store reads
    (athenaeum#3544), and a root that is missing or is not a directory cannot be. Raises
    :class:`StorageConfigError` naming the path, so a typo or an unmounted folder stops
    at configuration load instead of reading as an empty intake. A relative entry is
    unchanged: it stays under the knowledge directory, where a missing one only warns
    (:func:`resolve_extra_intake_roots`).
    """
    recall_cfg = config.get("recall") if isinstance(config, dict) else None
    entries = recall_cfg.get("extra_intake_roots") if isinstance(recall_cfg, dict) else None
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, str) or not item.strip():
            continue
        expanded = os.path.expanduser(item.strip())
        if os.path.isabs(expanded) and not local.probe(expanded).is_dir:
            raise StorageConfigError(
                f"recall.extra_intake_roots: {expanded} cannot be declared as an intake "
                "root: it does not exist or is not a directory"
            )


def _resolve_glob_list(config: dict[str, Any] | None, key: str) -> list[str] | None:
    """Read a ``recall.<key>`` list of glob strings (issue athenaeum#348).

    Returns ``None`` when unset (the default — index everything) so callers
    can pass it straight through to the search backend, which treats ``None``
    as "no scoping". Non-string / blank entries are dropped.
    """
    if not isinstance(config, dict):
        return None
    recall_cfg = config.get("recall") or {}
    raw = recall_cfg.get(key)
    if not isinstance(raw, list):
        return None
    globs = [g for g in raw if isinstance(g, str) and g.strip()]
    return globs or None


def resolve_index_globs(
    config: dict[str, Any] | None,
) -> tuple[list[str] | None, list[str] | None]:
    """Resolve ``(include_globs, exclude_globs)`` for corpus scoping (issue athenaeum#348).

    COULD-tier footprint/relevance knob. Default (unset) returns
    ``(None, None)`` — index everything — because the Apollo contact wikis
    are legitimate name-recall targets and must stay indexed by default.
    """
    return (
        _resolve_glob_list(config, "include_globs"),
        _resolve_glob_list(config, "exclude_globs"),
    )


def resolve_embedding_model(config: dict[str, Any] | None) -> str | None:
    """Resolve the configured vector embedding model (issue athenaeum#315 seam).

    Returns ``None`` when unset so the VectorBackend uses its documented
    default (``all-MiniLM-L6-v2``) unchanged.
    """
    if not isinstance(config, dict):
        return None
    vector_cfg = config.get("vector") or {}
    if not isinstance(vector_cfg, dict):
        return None
    model = vector_cfg.get("embedding_model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def resolve_authority_manifest_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the authority manifest path (issue athenaeum#426).

    The authority manifest maps authoritative LIVE sources (skill files, code
    paths, config) to the topics/slugs they own, so the librarian can detect a
    memory that merely duplicates content a live source already owns. Mirrors
    the module's standard precedence (env > yaml > default), matching
    :func:`resolve_spend_ledger_path`'s "explicit path override" shape:

    - ``ATHENAEUM_AUTHORITY_MANIFEST`` env — explicit path (highest).
    - ``librarian.authority_manifest_path`` yaml — relative values are
      resolved against ``knowledge_dir``; absolute values pass through.
    - default: ``<knowledge_dir>/authority-manifest.yaml`` — a sibling of
      ``athenaeum.yaml`` at the knowledge root, following the same "config
      lives at the root of the knowledge tree" convention.

    Does not check for existence — callers (:func:`athenaeum.authority.
    load_authority_manifest`) handle a missing file as "no manifest configured"
    (empty, not an error). No seed in ``_DEFAULTS`` (issue athenaeum#231) so this code
    default stays reachable.
    """
    env = os.environ.get("ATHENAEUM_AUTHORITY_MANIFEST")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("authority_manifest_path")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    return knowledge_dir / "authority-manifest.yaml"


def resolve_principals_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the principals registry path (issue athenaeum#3286).

    ``principals.yaml`` names the people, services and installations an install
    knows (:mod:`athenaeum.access.principals`). It labels and links; it never
    confers a right. Precedence, highest first:

    - ``ATHENAEUM_PRINCIPALS`` env -- explicit path.
    - ``access.principals`` yaml -- relative values resolve against
      ``knowledge_dir``; absolute values pass through.
    - the legacy writer-registry location (``ATHENAEUM_WRITER_REGISTRY`` env, or
      ``librarian.writer_registry_path`` yaml), when set: the old key is read as a
      fallback, and the loader upgrades a version-1 file in memory.
    - default: ``<knowledge_dir>/principals.yaml``, or the legacy
      ``<knowledge_dir>/writer-registry.yaml`` when only that file exists.

    Does not check the explicit forms for existence: a missing file is an empty
    registry. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_PRINCIPALS")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        section = config.get("access")
        if isinstance(section, dict):
            raw = section.get("principals")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    legacy_env = os.environ.get("ATHENAEUM_WRITER_REGISTRY")
    legacy_configured = (
        isinstance(config, dict)
        and isinstance(config.get("librarian"), dict)
        and isinstance(config["librarian"].get("writer_registry_path"), str)
        and bool(config["librarian"]["writer_registry_path"].strip())
    )
    if (legacy_env is not None and legacy_env.strip()) or legacy_configured:
        return resolve_writer_registry_path(knowledge_dir, config)

    default = knowledge_dir / "principals.yaml"
    legacy_default = knowledge_dir / "writer-registry.yaml"
    if not local.probe(default).exists and local.probe(legacy_default).exists:
        return legacy_default
    return default


def parse_config_env(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines of a ``config.env`` into a plain dict.

    Blank lines, ``#`` comments and lines without ``=`` are skipped; keys and
    values are stripped. Pure string parsing: it reads no file and touches no
    environment (athenaeum#3385; the one parser behind the doctor and schedule
    readers, which differ only in how they treat an unreadable file).
    """
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


# ---------------------------------------------------------------------------
# Resolvers for keys that used to be read outside this module. Each keeps the
# default and the behaviour of the read it replaces; the reading module calls
# the resolver (or re-exports the constant) instead of walking the mapping.
# ---------------------------------------------------------------------------

#: Auto-memory clustering cosine cutoff (``librarian.cluster_threshold``).
DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD = 0.55
#: Longest all-lowercase single token a create escalates instead of minting.
#: Inclusive of 7 so ``develop``, the longest named example, escalates.
DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS = 7


def resolve_auto_recall(config: dict[str, Any] | None) -> bool:
    """Resolve the top-level ``auto_recall`` switch -- per-turn recall on or off.

    The session-start hook caches this value as
    ``AUTO_RECALL`` in its cached settings file, which the per-turn hook reads (the hook-shell
    ``AUTO_RECALL`` variable overrides it for one session; see the environment
    reference). Accepts a yaml boolean or any of the on/off spellings
    (``1``/``true``/``yes``/``on``, ``0``/``false``/``no``/``off``, any case).
    An empty value reads as off and an unset or unrecognised one as on, which is
    how the per-turn hook reads the cached value.

    Precedence: yaml ``auto_recall`` > code default (on).
    """
    raw = config.get("auto_recall", True) if isinstance(config, dict) else True
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return True


def resolve_llm_provider(config: dict[str, Any] | None) -> str:
    """Resolve ``llm.provider`` -- which backend serves the LLM calls.

    Returns the configured name as written (surrounding whitespace removed),
    ``"api"`` when it is unset or blank. The caller lower-cases it and checks it
    against the set of known providers, so an unknown name is refused there
    rather than silently replaced. A per-knob choice made under the ``providers`` mapping
    is a separate setting and is resolved by the provider layer.

    Precedence: environment variable ``ATHENAEUM_LLM_PROVIDER`` > yaml
    ``llm.provider`` > code default (``"api"``).
    """
    raw = os.environ.get("ATHENAEUM_LLM_PROVIDER")
    if raw is None or not raw.strip():
        raw = None
        llm_cfg = config.get("llm") if isinstance(config, dict) else None
        if isinstance(llm_cfg, dict):
            candidate = llm_cfg.get("provider")
            if isinstance(candidate, str) and candidate.strip():
                raw = candidate
    if raw is None or not raw.strip():
        return "api"
    return raw.strip()


def resolve_cluster_threshold(config: dict[str, Any] | None = None) -> float:
    """Resolve ``librarian.cluster_threshold`` -- the auto-memory clustering cutoff.

    Two auto-memory files whose embeddings have at least this cosine similarity
    can land in the same cluster. A value that is not a number falls back to the
    default.

    Precedence: yaml ``librarian.cluster_threshold`` > code default (``0.55``).
    """
    librarian_cfg = config.get("librarian") if isinstance(config, dict) else None
    if not isinstance(librarian_cfg, dict):
        librarian_cfg = {}
    value = librarian_cfg.get("cluster_threshold")
    try:
        if value is None:
            return DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD
        return float(value)
    except (TypeError, ValueError):
        return DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD


def resolve_type_gate_allowed_types(config: dict[str, Any] | None = None) -> set[str] | None:
    """Resolve ``librarian.type_gate_allowed_types`` -- page types the exact-match tier may match.

    Unset, malformed or an empty list means no type gate: the exact-match tier
    matches every type. No allow-list ships by default, because the types a
    narrowing would keep or drop are only worth choosing after measuring a
    corpus. A non-empty list narrows matching to those types, plus every
    untyped key.

    Precedence: yaml ``librarian.type_gate_allowed_types`` > code default (no gate).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("type_gate_allowed_types")
            if isinstance(raw, list):
                allowed = {v.strip() for v in raw if isinstance(v, str) and v.strip()}
                if allowed:
                    return allowed
    return None


def resolve_type_gate_excluded_keys(config: dict[str, Any] | None = None) -> set[str] | None:
    """Resolve ``librarian.type_gate_excluded_keys`` -- index keys the exact-match tier never uses.

    An explicit set of index keys, matched case-insensitively, always dropped
    from exact matching whatever their page type. Unset or empty means no key is
    excluded.

    Precedence: yaml ``librarian.type_gate_excluded_keys`` > code default (none excluded).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("type_gate_excluded_keys")
            if isinstance(raw, list):
                excluded = {v.strip().lower() for v in raw if isinstance(v, str) and v.strip()}
                if excluded:
                    return excluded
    return None


def resolve_create_name_escalate_max_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.create_name_escalate_max_chars`` -- the short-name escalation length.

    A create whose name is one all-lowercase token of at most this many
    characters is escalated for review instead of minted as a new page. Must be
    at least 1; non-numeric, non-positive, missing and boolean values fall back
    to the default.

    Precedence: yaml ``librarian.create_name_escalate_max_chars`` > code default (``7``).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("create_name_escalate_max_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS


def _resolve_access_ledgers(config: dict[str, Any] | None) -> dict[str, Any]:
    block = (config or {}).get("access_ledgers")
    return block if isinstance(block, dict) else {}


def _resolve_access_ledger_number(
    config: dict[str, Any] | None, key: str, default: float, floor: float
) -> float:
    # read here, not through the helper above: the resolver parity check follows
    # one level of ``_resolve*`` helpers to find the section a key is read from
    block = (config or {}).get("access_ledgers")
    value = block.get(key, default) if isinstance(block, dict) else default
    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
    return value if valid and (value == 0 or value >= floor) else default


def resolve_access_declared(config: dict[str, Any] | None = None) -> bool:
    """Whether the configuration declares an access policy.

    Reads ``access``: present (with any value) or absent.
    """
    return (config or {}).get("access") is not None


def resolve_access_own_reads(config: dict[str, Any] | None = None) -> str:
    """How the engine's own granted reads are recorded in the access ledgers.

    Reads ``access_ledgers.own_reads``: ``counts`` (summary rows with a count per
    location and operation, written at intervals and at the end of a run) or
    ``rows`` (a row where a count would be: one for each scan and one for each
    record returned, not one for each record looked at). Under an ``access:`` block
    only the local owner's
    own reads are counted, and a store that sets ``audit_reads: true`` keeps its
    rows (:meth:`athenaeum.access.authorization.AccessAuthorizer.summarises_own_read`).
    Any other value means ``counts``.
    """
    return "rows" if _resolve_access_ledgers(config).get("own_reads") == "rows" else "counts"


def resolve_access_drops(config: dict[str, Any] | None = None) -> tuple[bool, object]:
    """Who the dropped files under ``raw/`` belong to, as ``access.drops`` says it.

    ``(whether there is an access block, the value)``. With no block there is one
    owner and nothing to ask. The value is ``owner``, or a mapping of intake folder
    (or ``default``) to ``owner``, ``person:<id>`` or ``service:<id>``; ``None`` when
    the block does not say, and then, with more than one principal, a dropped file is
    held. Returned as written: the access policy validates it.
    """
    block = (config or {}).get("access")
    return bool(block), block.get("drops") if isinstance(block, dict) else None


def resolve_access_max_bytes(config: dict[str, Any] | None = None) -> int:
    """The most live bytes each access ledger keeps before its oldest segment leaves.

    Reads ``access_ledgers.max_bytes``. ``0`` switches the size bound off; a value
    that is not a number, or is under 1048576 (1 MiB), keeps the default.
    """
    return int(_resolve_access_ledger_number(config, "max_bytes", 256 * 1024 * 1024, 1024 * 1024))


def resolve_access_max_age_days(config: dict[str, Any] | None = None) -> float:
    """The age past which a segment of an access ledger leaves it.

    Reads ``access_ledgers.max_age_days``. ``0`` switches the age bound off; a
    value that is not a number, or is under one day, keeps the default.
    """
    return _resolve_access_ledger_number(config, "max_age_days", 90.0, 1)


def resolve_access_at_limit(config: dict[str, Any] | None = None) -> str:
    """What happens to the oldest segment of an access ledger at a bound.

    Reads ``access_ledgers.at_limit``: ``archive`` (compress and move it to the
    archive) or ``drop`` (delete it). Any other value means ``archive``.
    """
    return "drop" if _resolve_access_ledgers(config).get("at_limit") == "drop" else "archive"
