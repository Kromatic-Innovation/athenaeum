# SPDX-License-Identifier: Apache-2.0
"""``athenaeum.config`` keeps offering every name that moved into
``config_core`` and the per-area ``*_settings.py`` modules (athenaeum#3335).

Importers keep writing ``from athenaeum.config import resolve_recall_hybrid``;
the settings modules never import ``config``, so there is no cycle. This file
pins the names ``config`` offers from those modules:

* a pinned name missing from ``config`` (or no longer the SAME object the
  settings module defines) fails, so a move cannot drop an old import address;
* a name a settings module defines and ``config`` offers, but that is not
  pinned here, fails, so every move is a deliberate, reviewed pin edit;
* a settings module that is not in the pin fails, so a new area cannot be
  added without pinning what it offers.

Modules are discovered by glob (``config_core.py`` and ``*_settings.py``), not
a hand-kept list; only the NAMES each one offers are pinned.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from athenaeum import config

_PKG = Path(config.__file__).resolve().parent

PINNED: dict[str, tuple[str, ...]] = {
    # ``logger`` is the one logger both modules share: ``config_core`` names it
    # ``athenaeum.config`` so records and ``caplog`` filters keep that address.
    "attribution_settings": (
        "AttributionModeConfigError",
        "DEFAULT_ATTRIBUTION_ACCURACY_FLOOR",
        "DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN",
        "DEFAULT_ATTRIBUTION_MODE",
        "_ATTRIBUTION_VALID_MODES",
        "resolve_attribution_accuracy_floor",
        "resolve_attribution_context_labels",
        "resolve_attribution_context_window_chars",
        "resolve_attribution_escalate",
        "resolve_attribution_max_escalations_per_run",
        "resolve_attribution_mode",
        "resolve_attribution_thresholds",
        "resolve_operator_mailer_domains",
        "resolve_relay_domains",
        "resolve_relay_local_prefixes",
    ),
    "audit_settings": (
        "DEFAULT_AUDIT_DATE_FILL",
        "DEFAULT_AUDIT_MAX_PER_CLUSTER",
        "DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE",
        "DEFAULT_AUDIT_STALE_AFTER_DAYS",
        "DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS",
        "DEFAULT_DECAY_DAILY_HORIZON_DAYS",
        "DEFAULT_DECAY_WEEKLY_HORIZON_DAYS",
        "_resolve_decay_horizon_knob",
        "resolve_audit_date_fill",
        "resolve_audit_max_per_cluster",
        "resolve_audit_nightly_max_pages",
        "resolve_audit_nightly_spend_share",
        "resolve_audit_on_touch_freshness_hours",
        "resolve_audit_sample_rate_agent_triage",
        "resolve_audit_sample_rate_attribution",
        "resolve_audit_sample_rate_t1_rejects",
        "resolve_audit_sample_rate_t2_approvals",
        "resolve_audit_stale_after_days",
        "resolve_audit_transitory_horizon_days",
        "resolve_decay_horizon_days",
        "resolve_default_acceptance_audit_sample_rate",
        "resolve_reasoning_tier_any_screen_enabled",
        "resolve_reasoning_tier_auditing_enabled",
        "resolve_reasoning_tier_t2_auto_apply_enabled",
    ),
    "config_core": (
        "ACCESS_MIGRATION_GUIDE",
        "DEFAULT_CACHE_DIR",
        "DEFAULT_KNOWLEDGE_ROOT",
        "KNOWN_CONFIG_SECTIONS",
        "StorageConfigError",
        "_DEFAULTS",
        "_NEVER_EXPIRING_REMOVED_CONFIG_KEYS",
        "_REFUSING_REMOVED_CONFIG_KEYS",
        "_REMOVED_ACCESS_ENV_VARS",
        "_REMOVED_ACCESS_YAML_KEYS",
        "_REMOVED_CONFIG_KEYS",
        "_REMOVED_CONFIG_KEY_RELEASES",
        "_REMOVED_CONFIG_VALUES",
        "_REMOVED_ENV_VARS",
        "_T",
        "_env_number",
        "_find_top_level_block",
        "_load_config_from_disk",
        "_resolve_optional_positive_number",
        "_resolve_positive_int_knob",
        "_resolve_sample_rate",
        "_structured_upsert_str_list",
        "find_refusing_removed_config_keys",
        "find_removed_config_keys",
        "find_removed_config_values",
        "find_removed_env_vars",
        "find_unknown_config_keys",
        "format_removed_access_refusal",
        "format_removed_env_notice",
        "format_removed_key_notice",
        "logger",
        "parse_config",
        "removed_access_settings",
        "removed_config_keys_in_file",
        "resolve_cache_dir",
    ),
    "corrections_settings": (
        "_resolve_corrections_int",
        "_resolve_nested_rate",
        "resolve_auto_apply_proposals_disagreement_trigger",
        "resolve_auto_apply_proposals_enabled",
        "resolve_auto_apply_proposals_widen_step",
        "resolve_corrections_fields",
        "resolve_corrections_max_batch_bytes",
        "resolve_corrections_max_escalations_per_run",
        "resolve_corrections_max_records_per_batch",
        "resolve_corrections_max_records_per_run",
        "resolve_corrections_retry_days",
        "resolve_corrections_runtime_share",
        "resolve_corrections_schema_slots",
        "resolve_dimension_proposals_dry_run",
        "resolve_dimension_proposals_enabled",
        "resolve_rule_proposals_enabled",
        "resolve_rule_proposals_exemplar_count",
        "resolve_rule_proposals_threshold",
        "resolve_rule_proposals_window_days",
        "resolve_shape_rules_dispositions_retention_days",
        "resolve_shape_rules_log_no_match",
        "resolve_shape_rules_max_records_per_run",
        "resolve_shape_rules_runtime_share",
        "resolve_signal_mining_dry_run",
        "resolve_signal_mining_enabled",
        "resolve_signal_mining_threshold",
        "resolve_signal_mining_window_days",
        "resolve_tier_movement_proposals_enabled",
        "resolve_tier_movement_pushed_min",
        "resolve_tier_movement_referenced_max",
        "resolve_tier_movement_window_days",
    ),
    "decision_settings": (
        "_DEFAULT_DECISIONS_SURFACE_CAPS",
        "resolve_decisions_budget_decision_minutes_p50_max",
        "resolve_decisions_budget_decision_minutes_p95_max",
        "resolve_decisions_budget_item_age_p95_days_max",
        "resolve_decisions_budget_items_per_day_max",
        "resolve_decisions_budget_window_days",
        "resolve_decisions_digest_batch_size",
        "resolve_decisions_max_item_context_tokens",
        "resolve_decisions_max_sources_per_merge",
        "resolve_decisions_notify",
        "resolve_decisions_page_limit",
        "resolve_decisions_surface_caps",
    ),
    "intake_settings": (
        "VALID_DROP_ACTIONS",
        "_DEFAULT_EPHEMERAL_SCOPES",
        "effective_raw_file_llm_call_limit",
        "effective_raw_file_runtime_limit",
        "resolve_drop_action",
        "resolve_drop_log",
        "resolve_ephemeral_scopes",
        "resolve_intake_runtime_floor",
        "resolve_non_intake_sources",
        "resolve_operational_markers",
        "resolve_preserved_log_adapter",
        "resolve_preserved_log_dir",
        "resolve_quarantine_bound_relax_factor",
        "resolve_quarantine_max_attempts",
        "resolve_quarantine_retry_delays_days",
        "resolve_raw_file_llm_calls_chunk_chars",
        "resolve_raw_file_llm_calls_per_chunk",
        "resolve_raw_file_max_api_calls",
        "resolve_raw_file_max_api_calls_by_source",
        "resolve_raw_file_max_bytes",
        "resolve_raw_file_max_runtime_seconds",
        "resolve_raw_retention_max_file_bytes",
        "resolve_raw_retention_max_source_bytes",
    ),
    "merge_settings": (
        "DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE",
        "STRUCTURED_UPSERT_PROTECTED_KEYS",
        "STRUCTURED_UPSERT_PROVENANCE_KEYS",
        "resolve_auto_supersession_enabled",
        "resolve_google_contact_keys",
        "resolve_max_merge_sources",
        "resolve_merge_body_preview_chars",
        "resolve_min_cluster_cohesion",
        "resolve_min_cluster_cohesion_scopes",
        "resolve_min_merge_confidence",
        "resolve_name_collision_automerge_enabled",
        "resolve_name_similarity_threshold",
        "resolve_rejected_merge_cooldown_days",
        "resolve_reversible_verdict_auto_apply_enabled",
        "resolve_source_trust_edges",
        "resolve_source_trust_enabled",
        "resolve_standing_state_claim_kinds",
        "resolve_strong_identifier_keys",
        "resolve_structured_upsert",
        "resolve_supersession_asserter_weekly_max",
        "resolve_supersession_claim_window_max",
        "resolve_supersession_self_revision_window_days",
        "resolve_verdict_ledger_enabled",
        "resolve_wiki_dedupe_min_body_chars",
        "resolve_wiki_dedupe_min_confidence",
    ),
    "owner_settings": (
        "OWNER_BRIDGE_MEMORY_TYPES",
        "owner_addresses",
        "resolve_owner",
        "resolve_owner_asserter",
        "resolve_owner_bridge_memory_types",
        "write_owner_config",
    ),
    "page_settings": (
        "DEFAULT_OVERSIZE_HARD_CEILING_CHARS",
        "DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS",
        "DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN",
        "DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN",
        "DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN",
        "DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS",
        "DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN",
        "DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS",
        "DEFAULT_PAGE_RECOMPILE_MODE",
        "DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES",
        "DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN",
        "DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION",
        "DEFAULT_PAGE_SIZE_THRESHOLD_CHARS",
        "PAGE_RECOMPILE_AUTO_APPLY_CLASSES",
        "PAGE_RECOMPILE_MODES",
        "_page_recompile_budget_value",
        "resolve_oversize_hard_ceiling_chars",
        "resolve_page_flag_bytes",
        "resolve_page_recompile_auto_apply_class",
        "resolve_page_recompile_max_api_calls_per_run",
        "resolve_page_recompile_max_auto_applies_per_run",
        "resolve_page_recompile_max_input_chars_per_run",
        "resolve_page_recompile_max_open_items",
        "resolve_page_recompile_max_pages_per_run",
        "resolve_page_recompile_min_parent_chars",
        "resolve_page_recompile_mode",
        "resolve_page_recompile_never_auto_types",
        "resolve_page_recompile_opening_max_pages_per_run",
        "resolve_page_recompile_rejoin_fraction",
        "resolve_page_size_threshold_chars",
        "resolve_page_type_field_groups",
        "resolve_page_warn_bytes",
        "resolve_shared_content_page_type",
        "resolve_unmarked_sentence_max_ratio",
    ),
    "recall_settings": (
        "PUSH_CONTEXT_CARRYOVER_DEFAULT",
        "PUSH_EXCERPT_CHARS_DEFAULT",
        "PUSH_EXCERPT_CHARS_MAX",
        "RECALL_CAP_CEILING_DEFAULT",
        "RECALL_HYBRID_FTS5_WEIGHT_DEFAULT",
        "RECALL_HYBRID_GUARD_RANK_DEFAULT",
        "RECALL_HYBRID_K_DEFAULT",
        "_RECALL_FLOOR_ENV",
        "resolve_person_registry_root",
        "resolve_push_context_carryover",
        "resolve_push_excerpt_chars",
        "resolve_push_metrics_enabled",
        "resolve_push_record_query_terms",
        "resolve_push_token_budget",
        "resolve_recall_cap_ceiling",
        "resolve_recall_hybrid",
        "resolve_recall_hybrid_fts5_weight",
        "resolve_recall_hybrid_guard_rank",
        "resolve_recall_hybrid_k",
        "resolve_recall_relevance_floor",
        "resolve_recall_sub_pages_cap",
        "resolve_search_backend",
    ),
    "receipt_settings": (
        "DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE",
        "DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS",
        "DEFAULT_RECEIPT_SIGNING_OP_REFERENCE",
        "DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF",
        "RECEIPT_ANCHOR_ADAPTERS",
        "RECEIPT_SEALERS",
        "RECEIPT_SIGNING_KEY_PROVIDERS",
        "ReceiptAnchorConfigError",
        "ReceiptSealerConfigError",
        "WITNESS_KEY_STRENGTHS",
        "resolve_receipt_anchor_adapters",
        "resolve_receipt_anchor_ots_block_source",
        "resolve_receipt_anchor_ots_calendars",
        "resolve_receipt_anchor_timeout_seconds",
        "resolve_receipt_sealer",
        "resolve_receipt_signing_key_provider",
        "resolve_receipt_signing_op_reference",
        "resolve_receipt_signing_public_key_openssh",
        "resolve_receipt_signing_public_key_ref",
        "resolve_transcript_receipts_enabled",
        "resolve_witness_attestation_enabled",
        "resolve_witness_keys",
        "resolve_witness_ledger_enabled",
        "resolve_writer_registry_path",
    ),
    "run_settings": (
        "DEFAULT_BATCH_LEASE_SECONDS",
        "DEFAULT_LIBRARIAN_MAX_API_CALLS",
        "DEFAULT_LIBRARIAN_MAX_FILES",
        "DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS",
        "_resolve_librarian_budget",
        "resolve_batch_lease_seconds",
        "resolve_batch_mode",
        "resolve_delta_max_affected_clusters",
        "resolve_delta_max_affected_members",
        "resolve_drain_warn_days",
        "resolve_full_compile_every_days",
        "resolve_heartbeat_interval",
        "resolve_live_session_guard_enabled",
        "resolve_live_session_guard_quiet_window_seconds",
        "resolve_lock_break_stale_after",
        "resolve_lock_heartbeat_interval",
        "resolve_lock_timeout",
        "resolve_lock_warn_stale_after",
        "resolve_max_api_calls",
        "resolve_max_files",
        "resolve_pull_before_run",
        "resolve_push_after_run",
        "resolve_push_branch",
        "resolve_push_remote",
        "resolve_quiesce_max_hours",
        "resolve_reasoning_trigger_backlog_bytes",
        "resolve_reasoning_trigger_backlog_files",
        "resolve_reasoning_trigger_interval_hours",
        "resolve_reasoning_trigger_nightly_backstop_hours",
        "resolve_retire",
    ),
    "serve_settings": (
        "DEFAULT_SERVE_HOST",
        "DEFAULT_SERVE_PORT",
        "DEFAULT_SERVE_TRANSPORT",
        "SERVE_TRANSPORTS",
        "_normalize_audience_roles",
        "resolve_serve_audit_log",
        "resolve_serve_auth_allowed_clients",
        "resolve_serve_auth_allowed_identities",
        "resolve_serve_auth_clock_leeway",
        "resolve_serve_auth_issuer",
        "resolve_serve_auth_jwks_refetch_interval",
        "resolve_serve_auth_jwks_uri",
        "resolve_serve_auth_max_token_lifetime",
        "resolve_serve_auth_resource",
        "resolve_serve_auth_scopes",
        "resolve_serve_host",
        "resolve_serve_port",
        "resolve_serve_profile",
        "resolve_serve_sensitive_reads",
        "resolve_serve_tools",
        "resolve_serve_transport",
    ),
    "spend_settings": (
        "DEFAULT_CLASSIFY_MODEL",
        "DEFAULT_REASONING_T2_MODEL",
        "DEFAULT_SPEND_MAX_USD_PER_DAY",
        "DEFAULT_SPEND_MAX_USD_PER_RUN",
        "DEFAULT_SPEND_WARNING_THRESHOLD_PCT",
        "DEFAULT_VERIFY_MODEL",
        "SPEND_KEY_MAX_TOKENS_PER_DAY",
        "SPEND_KEY_MAX_TOKENS_PER_RUN",
        "SPEND_KEY_MAX_USD_PER_DAY",
        "SPEND_KEY_MAX_USD_PER_RUN",
        "SPEND_NON_METERED_QUALIFIER",
        "SPEND_SOURCE_CONFIG",
        "SPEND_SOURCE_DEFAULT",
        "SPEND_SOURCE_ENV",
        "SPEND_SOURCE_NONE",
        "SPEND_SOURCE_RUN",
        "SPEND_SOURCE_SKIPPED",
        "SpendLimit",
        "_SPEND_ACCOUNT_RE",
        "_SPEND_NO_LIMIT_WORDS",
        "_SPEND_SHIPPED_DEFAULTS",
        "_resolve_spend_usd_limit",
        "_system_local_timezone",
        "check_spend_per_day_needs_ledger",
        "format_spend_limit",
        "get_classify_model",
        "invalid_spend_usd_limit_values",
        "preflight_model_rates",
        "resolve_model",
        "resolve_model_rates",
        "resolve_spend_account",
        "resolve_spend_accounting_timezone",
        "resolve_spend_ledger_enabled",
        "resolve_spend_ledger_path",
        "resolve_spend_max_pct_per_day",
        "resolve_spend_max_tokens_per_day",
        "resolve_spend_max_tokens_per_run",
        "resolve_spend_max_usd_per_day",
        "resolve_spend_max_usd_per_run",
        "resolve_spend_warning_threshold_pct",
        "resolve_spend_weekly_token_limit",
        "spend_limit_fields",
        "spend_per_day_ledger_message",
        "spend_per_day_limits_without_ledger",
        "spend_usd_per_day_limit",
        "spend_usd_per_run_limit",
    ),
}


def _discovered_modules() -> list[str]:
    return sorted(["config_core", *(p.stem for p in _PKG.glob("*_settings.py"))])


def _defined_names(module_name: str) -> set[str]:
    """Names a module defines at top level (functions, classes, assignments)."""
    tree = ast.parse((_PKG / f"{module_name}.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_pin_covers_exactly_the_discovered_modules() -> None:
    assert sorted(PINNED) == _discovered_modules()


@pytest.mark.parametrize("module_name", sorted(PINNED))
def test_every_pinned_name_is_offered_by_config(module_name: str) -> None:
    module = importlib.import_module(f"athenaeum.{module_name}")
    for name in PINNED[module_name]:
        assert hasattr(module, name), f"{module_name} no longer defines {name}"
        assert hasattr(config, name), f"athenaeum.config no longer offers {name}"
        assert getattr(config, name) is getattr(module, name), (
            f"athenaeum.config.{name} is not the object {module_name} defines"
        )


@pytest.mark.parametrize("module_name", sorted(PINNED))
def test_config_offers_no_unpinned_name_from_the_module(module_name: str) -> None:
    module = importlib.import_module(f"athenaeum.{module_name}")
    offered = {
        name
        for name in _defined_names(module_name)
        if hasattr(config, name) and getattr(config, name) is getattr(module, name)
    }
    unpinned = sorted(offered - set(PINNED[module_name]))
    assert not unpinned, f"config offers names from {module_name} that are not pinned: {unpinned}"


def test_pins_have_no_duplicates() -> None:
    every = [name for names in PINNED.values() for name in names]
    assert len(every) == len(set(every)), "a name is pinned under two modules"
