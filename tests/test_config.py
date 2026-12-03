"""Tests for the athenaeum config module."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from athenaeum.config import (
    owner_addresses,
    resolve_audience,
    resolve_audit_on_touch_freshness_hours,
    resolve_extra_intake_roots,
    resolve_max_merge_sources,
    resolve_min_cluster_cohesion,
    resolve_min_cluster_cohesion_scopes,
    resolve_min_merge_confidence,
    resolve_operator_mailer_domains,
    resolve_owner,
    resolve_page_flag_bytes,
    resolve_page_warn_bytes,
    resolve_person_registry_root,
    resolve_push_after_run,
    resolve_push_branch,
    resolve_push_remote,
    resolve_push_token_budget,
    resolve_reasoning_tier_any_screen_enabled,
    resolve_reasoning_tier_auditing_enabled,
    resolve_reasoning_tier_t2_auto_apply_enabled,
    resolve_reindex_full_rehash_max_age_days,
    resolve_relay_domains,
    resolve_relay_local_prefixes,
    resolve_retire,
    resolve_reversible_verdict_auto_apply_enabled,
    resolve_wiki_dedupe_min_body_chars,
    write_default_config,
)
from athenaeum.storage import load_config


class TestResolvePageWarnBytes:
    def test_default(self) -> None:
        assert resolve_page_warn_bytes(None) == 8192
        assert resolve_page_warn_bytes({}) == 8192
        assert resolve_page_warn_bytes({"librarian": {}}) == 8192

    def test_yaml_value_wins(self) -> None:
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": 4096}}) == 4096

    def test_quoted_yaml_coerced(self) -> None:
        assert (
            resolve_page_warn_bytes({"librarian": {"page_warn_bytes": "4096"}}) == 4096
        )

    def test_bool_and_bad_and_nonpositive_fall_through(self) -> None:
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": True}}) == 8192
        assert (
            resolve_page_warn_bytes({"librarian": {"page_warn_bytes": "abc"}}) == 8192
        )
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": 0}}) == 8192
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": -5}}) == 8192

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_WARN_BYTES", "1234")
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": 4096}}) == 1234

    def test_bad_env_falls_through_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_WARN_BYTES", "notint")
        assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": 4096}}) == 4096

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "page_warn_bytes" not in _DEFAULTS.get("librarian", {})


class TestResolvePageFlagBytes:
    def test_default(self) -> None:
        assert resolve_page_flag_bytes(None) == 16384
        assert resolve_page_flag_bytes({}) == 16384
        assert resolve_page_flag_bytes({"librarian": {}}) == 16384

    def test_yaml_value_wins(self) -> None:
        assert (
            resolve_page_flag_bytes({"librarian": {"page_flag_bytes": 30000}}) == 30000
        )

    def test_bool_and_bad_and_nonpositive_fall_through(self) -> None:
        assert (
            resolve_page_flag_bytes({"librarian": {"page_flag_bytes": True}}) == 16384
        )
        assert (
            resolve_page_flag_bytes({"librarian": {"page_flag_bytes": "abc"}}) == 16384
        )
        assert resolve_page_flag_bytes({"librarian": {"page_flag_bytes": 0}}) == 16384

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_FLAG_BYTES", "9999")
        assert (
            resolve_page_flag_bytes({"librarian": {"page_flag_bytes": 30000}}) == 9999
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "page_flag_bytes" not in _DEFAULTS.get("librarian", {})


class TestResolveRawFileMaxBytes:
    """Issue athenaeum#898: the per-raw-file byte bound resolver."""

    def test_default(self) -> None:
        from athenaeum.config import resolve_raw_file_max_bytes

        assert resolve_raw_file_max_bytes(None) == 5 * 1024 * 1024
        assert resolve_raw_file_max_bytes({}) == 5 * 1024 * 1024
        assert resolve_raw_file_max_bytes({"librarian": {}}) == 5 * 1024 * 1024

    def test_yaml_value_wins(self) -> None:
        from athenaeum.config import resolve_raw_file_max_bytes

        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": 1000}})
            == 1000
        )

    def test_bool_and_bad_and_nonpositive_fall_through(self) -> None:
        from athenaeum.config import resolve_raw_file_max_bytes

        default = 5 * 1024 * 1024
        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": True}})
            == default
        )
        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": "abc"}})
            == default
        )
        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": 0}})
            == default
        )
        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": -5}})
            == default
        )

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum.config import resolve_raw_file_max_bytes

        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_BYTES", "2048")
        assert (
            resolve_raw_file_max_bytes({"librarian": {"raw_file_max_bytes": 1000}})
            == 2048
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "raw_file_max_bytes" not in _DEFAULTS.get("librarian", {})


class TestResolveRawFileMaxApiCalls:
    """Issue athenaeum#898, recalibrated athenaeum#994: the per-raw-file
    LLM-call bound resolver."""

    def test_default(self) -> None:
        from athenaeum.config import resolve_raw_file_max_api_calls

        assert resolve_raw_file_max_api_calls(None) == 60
        assert resolve_raw_file_max_api_calls({}) == 60
        assert resolve_raw_file_max_api_calls({"librarian": {}}) == 60

    def test_yaml_value_wins(self) -> None:
        from athenaeum.config import resolve_raw_file_max_api_calls

        assert (
            resolve_raw_file_max_api_calls(
                {"librarian": {"raw_file_max_api_calls": 3}}
            )
            == 3
        )

    def test_bool_and_bad_and_nonpositive_fall_through(self) -> None:
        from athenaeum.config import resolve_raw_file_max_api_calls

        assert (
            resolve_raw_file_max_api_calls(
                {"librarian": {"raw_file_max_api_calls": True}}
            )
            == 60
        )
        assert (
            resolve_raw_file_max_api_calls(
                {"librarian": {"raw_file_max_api_calls": "abc"}}
            )
            == 60
        )
        assert (
            resolve_raw_file_max_api_calls({"librarian": {"raw_file_max_api_calls": 0}})
            == 60
        )

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum.config import resolve_raw_file_max_api_calls

        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_API_CALLS", "20")
        assert (
            resolve_raw_file_max_api_calls(
                {"librarian": {"raw_file_max_api_calls": 3}}
            )
            == 20
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "raw_file_max_api_calls" not in _DEFAULTS.get("librarian", {})


class TestResolveRawFileMaxRuntimeSeconds:
    """Issue athenaeum#898, recalibrated athenaeum#994: the per-raw-file
    wall-clock bound resolver."""

    def test_default(self) -> None:
        from athenaeum.config import resolve_raw_file_max_runtime_seconds

        assert resolve_raw_file_max_runtime_seconds(None) == 900
        assert resolve_raw_file_max_runtime_seconds({}) == 900
        assert resolve_raw_file_max_runtime_seconds({"librarian": {}}) == 900

    def test_yaml_value_wins(self) -> None:
        from athenaeum.config import resolve_raw_file_max_runtime_seconds

        assert (
            resolve_raw_file_max_runtime_seconds(
                {"librarian": {"raw_file_max_runtime_seconds": 60}}
            )
            == 60
        )

    def test_bool_and_bad_and_nonpositive_fall_through(self) -> None:
        from athenaeum.config import resolve_raw_file_max_runtime_seconds

        assert (
            resolve_raw_file_max_runtime_seconds(
                {"librarian": {"raw_file_max_runtime_seconds": True}}
            )
            == 900
        )
        assert (
            resolve_raw_file_max_runtime_seconds(
                {"librarian": {"raw_file_max_runtime_seconds": "abc"}}
            )
            == 900
        )
        assert (
            resolve_raw_file_max_runtime_seconds(
                {"librarian": {"raw_file_max_runtime_seconds": 0}}
            )
            == 900
        )

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum.config import resolve_raw_file_max_runtime_seconds

        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS", "30")
        assert (
            resolve_raw_file_max_runtime_seconds(
                {"librarian": {"raw_file_max_runtime_seconds": 60}}
            )
            == 30
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "raw_file_max_runtime_seconds" not in _DEFAULTS.get("librarian", {})


class TestResolveAudience:
    """Serve-time read-scope resolution, CLI > env > yaml > None (issue athenaeum#312)."""

    def test_default_is_none_owner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_AUDIENCE", raising=False)
        assert resolve_audience(None) is None
        assert resolve_audience({}) is None
        assert resolve_audience({"serve": {}}) is None

    def test_yaml_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_AUDIENCE", raising=False)
        assert resolve_audience(
            {"serve": {"audience": ["Operations", "voltaire"]}}
        ) == {
            "operations",
            "voltaire",
        }

    def test_yaml_comma_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_AUDIENCE", raising=False)
        assert resolve_audience({"serve": {"audience": "ops, voltaire"}}) == {
            "ops",
            "voltaire",
        }

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIENCE", "marketing")
        assert resolve_audience({"serve": {"audience": ["operations"]}}) == {
            "marketing"
        }

    def test_cli_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIENCE", "marketing")
        assert resolve_audience({}, "operations,voltaire") == {
            "operations",
            "voltaire",
        }

    def test_empty_value_is_owner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # An explicitly empty pin at any tier resolves to owner (full access).
        monkeypatch.setenv("ATHENAEUM_AUDIENCE", "  ")
        assert resolve_audience({"serve": {"audience": ["operations"]}}) is None
        monkeypatch.delenv("ATHENAEUM_AUDIENCE", raising=False)
        assert resolve_audience({}, "") is None
        assert resolve_audience({"serve": {"audience": []}}) is None

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "serve" not in _DEFAULTS


class TestResolveMinClusterCohesion:
    def test_default_off(self) -> None:
        # Default 0.0 (off): unset config / missing key never suppresses.
        assert resolve_min_cluster_cohesion(None) == 0.0
        assert resolve_min_cluster_cohesion({}) == 0.0
        assert resolve_min_cluster_cohesion({"librarian": {}}) == 0.0

    def test_yaml_value_wins(self) -> None:
        assert resolve_min_cluster_cohesion(
            {"librarian": {"min_cluster_cohesion": 0.47}}
        ) == pytest.approx(0.47)

    def test_bool_falls_through_to_off(self) -> None:
        # bool is an int subclass; `min_cluster_cohesion: true` must not become 1.0.
        cfg = {"librarian": {"min_cluster_cohesion": True}}
        assert resolve_min_cluster_cohesion(cfg) == 0.0

    def test_non_numeric_and_negative_fall_through(self) -> None:
        assert (
            resolve_min_cluster_cohesion({"librarian": {"min_cluster_cohesion": "x"}})
            == 0.0
        )
        assert (
            resolve_min_cluster_cohesion({"librarian": {"min_cluster_cohesion": -0.5}})
            == 0.0
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "min_cluster_cohesion" not in _DEFAULTS.get("librarian", {})


class TestResolveMinClusterCohesionScopes:
    def test_default_is_four(self) -> None:
        assert resolve_min_cluster_cohesion_scopes(None) == 4
        assert resolve_min_cluster_cohesion_scopes({"librarian": {}}) == 4

    def test_yaml_value_wins(self) -> None:
        assert (
            resolve_min_cluster_cohesion_scopes(
                {"librarian": {"min_cluster_cohesion_scopes": 6}}
            )
            == 6
        )

    def test_below_two_and_bool_fall_through(self) -> None:
        assert (
            resolve_min_cluster_cohesion_scopes(
                {"librarian": {"min_cluster_cohesion_scopes": 1}}
            )
            == 4
        )
        assert (
            resolve_min_cluster_cohesion_scopes(
                {"librarian": {"min_cluster_cohesion_scopes": True}}
            )
            == 4
        )
        assert (
            resolve_min_cluster_cohesion_scopes(
                {"librarian": {"min_cluster_cohesion_scopes": "x"}}
            )
            == 4
        )


class TestResolveWikiDedupeMinBodyChars:
    """Issue athenaeum#1252: eligibility floor for the wiki-dedupe pass.
    Mirrors ``TestResolveMinClusterCohesion``'s coercion contract."""

    def test_default_off(self) -> None:
        assert resolve_wiki_dedupe_min_body_chars(None) == 0
        assert resolve_wiki_dedupe_min_body_chars({}) == 0
        assert resolve_wiki_dedupe_min_body_chars({"librarian": {}}) == 0

    def test_yaml_value_wins(self) -> None:
        assert (
            resolve_wiki_dedupe_min_body_chars(
                {"librarian": {"wiki_dedupe_min_body_chars": 300}}
            )
            == 300
        )

    def test_bool_falls_through_to_off(self) -> None:
        # bool is an int subclass; `wiki_dedupe_min_body_chars: true` must
        # not silently become a floor of 1.
        cfg = {"librarian": {"wiki_dedupe_min_body_chars": True}}
        assert resolve_wiki_dedupe_min_body_chars(cfg) == 0

    def test_non_numeric_and_non_positive_fall_through(self) -> None:
        assert (
            resolve_wiki_dedupe_min_body_chars(
                {"librarian": {"wiki_dedupe_min_body_chars": "x"}}
            )
            == 0
        )
        assert (
            resolve_wiki_dedupe_min_body_chars(
                {"librarian": {"wiki_dedupe_min_body_chars": 0}}
            )
            == 0
        )
        assert (
            resolve_wiki_dedupe_min_body_chars(
                {"librarian": {"wiki_dedupe_min_body_chars": -50}}
            )
            == 0
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "wiki_dedupe_min_body_chars" not in _DEFAULTS.get("librarian", {})


class TestResolveReindexFullRehashMaxAgeDays:
    ROOT = Path("/nonexistent-knowledge-root")

    def test_default_is_seven(self) -> None:
        assert resolve_reindex_full_rehash_max_age_days(self.ROOT, {}) == 7.0
        assert (
            resolve_reindex_full_rehash_max_age_days(self.ROOT, {"librarian": {}})
            == 7.0
        )
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT, {"librarian": {"reindex": {}}}
            )
            == 7.0
        )

    def test_yaml_value_wins(self) -> None:
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT, {"librarian": {"reindex": {"full_rehash_max_age_days": 14}}}
            )
            == 14.0
        )

    def test_zero_and_negative_pass_through(self) -> None:
        # 0 / negative = always re-hash; returned as-is (not clamped to default).
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT, {"librarian": {"reindex": {"full_rehash_max_age_days": 0}}}
            )
            == 0.0
        )
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT, {"librarian": {"reindex": {"full_rehash_max_age_days": -1}}}
            )
            == -1.0
        )

    def test_bool_and_non_numeric_fall_through(self) -> None:
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT,
                {"librarian": {"reindex": {"full_rehash_max_age_days": True}}},
            )
            == 7.0
        )
        assert (
            resolve_reindex_full_rehash_max_age_days(
                self.ROOT, {"librarian": {"reindex": {"full_rehash_max_age_days": "x"}}}
            )
            == 7.0
        )


class TestResolveRetire:
    def test_default_on(self) -> None:
        # Default ON (owner-confirmed): unset config / missing key stays on.
        assert resolve_retire(None) is True
        assert resolve_retire({}) is True
        assert resolve_retire({"librarian": {}}) is True

    def test_yaml_false_disables(self) -> None:
        assert resolve_retire({"librarian": {"retire": False}}) is False

    def test_yaml_true_enables(self) -> None:
        assert resolve_retire({"librarian": {"retire": True}}) is True

    def test_non_bool_falls_through_to_default(self) -> None:
        # A non-bool (e.g. yaml string) must not silently disable retire.
        assert resolve_retire({"librarian": {"retire": "no"}}) is True

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "librarian" not in _DEFAULTS


class TestResolvePushAfterRun:
    def test_default_off(self) -> None:
        # Default OFF: a fresh install must never push without explicit opt-in.
        assert resolve_push_after_run(None) is False
        assert resolve_push_after_run({}) is False
        assert resolve_push_after_run({"librarian": {}}) is False

    def test_yaml_true_enables(self) -> None:
        assert resolve_push_after_run({"librarian": {"push_after_run": True}}) is True

    def test_yaml_false_explicit(self) -> None:
        assert resolve_push_after_run({"librarian": {"push_after_run": False}}) is False

    def test_non_bool_falls_through_to_off(self) -> None:
        # A non-bool (e.g. yaml string) must not silently enable push.
        assert resolve_push_after_run({"librarian": {"push_after_run": "yes"}}) is False

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "librarian" not in _DEFAULTS


class TestResolveReasoningTierAuditingEnabled:
    """Issue athenaeum#779: the reasoning-tier T1 screen ships OFF by default.

    **Re-read as T1-ONLY as of issue athenaeum#1200** — this key used to also
    arm T2's unreviewed auto-apply; it no longer does (see
    ``TestResolveReasoningTierT2AutoApplyEnabled`` below for T2's own,
    separate, still-off-by-default opt-in)."""

    def test_default_off(self) -> None:
        assert resolve_reasoning_tier_auditing_enabled(None) is False
        assert resolve_reasoning_tier_auditing_enabled({}) is False
        assert resolve_reasoning_tier_auditing_enabled({"librarian": {}}) is False

    def test_env_true_enables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "true")
        assert resolve_reasoning_tier_auditing_enabled(None) is True

    def test_env_false_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "false")
        cfg = {"librarian": {"reasoning_tier_auditing_enabled": True}}
        assert resolve_reasoning_tier_auditing_enabled(cfg) is False

    def test_yaml_true_enables(self) -> None:
        assert (
            resolve_reasoning_tier_auditing_enabled(
                {"librarian": {"reasoning_tier_auditing_enabled": True}}
            )
            is True
        )

    def test_non_bool_yaml_falls_through_to_off(self) -> None:
        # A non-bool (e.g. yaml string) must not silently enable auto-apply.
        assert (
            resolve_reasoning_tier_auditing_enabled(
                {"librarian": {"reasoning_tier_auditing_enabled": "yes"}}
            )
            is False
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "librarian" not in _DEFAULTS


class TestResolveReasoningTierT2AutoApplyEnabled:
    """Issue athenaeum#1200: T2's unreviewed-auto-apply opt-in, split out of
    the combined T1/T2 flag. Defaults OFF, and — critically — OFF regardless
    of the T1 key's value (AC3): T1 being on must never imply T2 auto-apply
    authority."""

    def test_default_off(self) -> None:
        assert resolve_reasoning_tier_t2_auto_apply_enabled(None) is False
        assert resolve_reasoning_tier_t2_auto_apply_enabled({}) is False
        assert resolve_reasoning_tier_t2_auto_apply_enabled({"librarian": {}}) is False

    def test_off_even_when_t1_key_is_on(self) -> None:
        """AC3, the load-bearing assertion for the whole split: an existing
        config's ``reasoning_tier_auditing_enabled: true`` must NOT also
        arm T2 — T2 needs its own, separate, explicit key."""
        cfg = {"librarian": {"reasoning_tier_auditing_enabled": True}}
        assert resolve_reasoning_tier_t2_auto_apply_enabled(cfg) is False

    def test_env_true_enables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED", "true")
        assert resolve_reasoning_tier_t2_auto_apply_enabled(None) is True

    def test_env_false_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED", "false")
        cfg = {"librarian": {"reasoning_tier_t2_auto_apply_enabled": True}}
        assert resolve_reasoning_tier_t2_auto_apply_enabled(cfg) is False

    def test_yaml_true_enables(self) -> None:
        assert (
            resolve_reasoning_tier_t2_auto_apply_enabled(
                {"librarian": {"reasoning_tier_t2_auto_apply_enabled": True}}
            )
            is True
        )

    def test_non_bool_yaml_falls_through_to_off(self) -> None:
        assert (
            resolve_reasoning_tier_t2_auto_apply_enabled(
                {"librarian": {"reasoning_tier_t2_auto_apply_enabled": "yes"}}
            )
            is False
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "librarian" not in _DEFAULTS

    def test_one_line_revert_restores_pre_1200_combined_behavior(self) -> None:
        """AC5: revert to the exact pre-athenaeum#1200 combined behavior is a
        single documented config edit — setting BOTH keys true, on top of
        the existing key an operator's live config already has."""
        cfg = {
            "librarian": {
                "reasoning_tier_auditing_enabled": True,
                "reasoning_tier_t2_auto_apply_enabled": True,
            }
        }
        assert resolve_reasoning_tier_auditing_enabled(cfg) is True
        assert resolve_reasoning_tier_t2_auto_apply_enabled(cfg) is True


class TestResolveReversibleVerdictAutoApplyEnabled:
    """Issue athenaeum#716: the five-verdict comparator's reversible-operation
    auto-apply opt-in. Default OFF, same precedence shape as
    :func:`resolve_reasoning_tier_t2_auto_apply_enabled`."""

    def test_default_off(self) -> None:
        assert resolve_reversible_verdict_auto_apply_enabled(None) is False
        assert resolve_reversible_verdict_auto_apply_enabled({}) is False
        assert resolve_reversible_verdict_auto_apply_enabled({"librarian": {}}) is False

    def test_env_true_enables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED", "true")
        assert resolve_reversible_verdict_auto_apply_enabled(None) is True

    def test_env_false_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED", "false")
        cfg = {"librarian": {"reversible_verdict_auto_apply_enabled": True}}
        assert resolve_reversible_verdict_auto_apply_enabled(cfg) is False

    def test_yaml_true_enables(self) -> None:
        assert (
            resolve_reversible_verdict_auto_apply_enabled(
                {"librarian": {"reversible_verdict_auto_apply_enabled": True}}
            )
            is True
        )

    def test_non_bool_yaml_falls_through_to_off(self) -> None:
        assert (
            resolve_reversible_verdict_auto_apply_enabled(
                {"librarian": {"reversible_verdict_auto_apply_enabled": "yes"}}
            )
            is False
        )

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "librarian" not in _DEFAULTS


class TestResolveReasoningTierAnyScreenEnabled:
    """Issue athenaeum#1200: the calibration display surface must not read
    "not enabled" while a screen is actively producing decisions — it checks
    EITHER flag, not just T1's."""

    def test_both_off(self) -> None:
        assert resolve_reasoning_tier_any_screen_enabled(None) is False
        assert resolve_reasoning_tier_any_screen_enabled({}) is False

    def test_t1_only(self) -> None:
        cfg = {"librarian": {"reasoning_tier_auditing_enabled": True}}
        assert resolve_reasoning_tier_any_screen_enabled(cfg) is True

    def test_t2_only(self) -> None:
        cfg = {"librarian": {"reasoning_tier_t2_auto_apply_enabled": True}}
        assert resolve_reasoning_tier_any_screen_enabled(cfg) is True

    def test_both_on(self) -> None:
        cfg = {
            "librarian": {
                "reasoning_tier_auditing_enabled": True,
                "reasoning_tier_t2_auto_apply_enabled": True,
            }
        }
        assert resolve_reasoning_tier_any_screen_enabled(cfg) is True


class TestResolvePushRemote:
    def test_default_is_origin(self) -> None:
        assert resolve_push_remote(None) == "origin"
        assert resolve_push_remote({}) == "origin"
        assert resolve_push_remote({"librarian": {}}) == "origin"

    def test_yaml_value_wins(self) -> None:
        assert resolve_push_remote({"librarian": {"push_remote": "backup"}}) == "backup"

    def test_blank_and_non_string_fall_through(self) -> None:
        assert resolve_push_remote({"librarian": {"push_remote": ""}}) == "origin"
        assert resolve_push_remote({"librarian": {"push_remote": "   "}}) == "origin"
        assert resolve_push_remote({"librarian": {"push_remote": 42}}) == "origin"


class TestResolvePushBranch:
    def test_default_is_none(self) -> None:
        # ``None`` means "let `git push` use the configured upstream for the
        # current branch" — the conventional nightly setup.
        assert resolve_push_branch(None) is None
        assert resolve_push_branch({}) is None
        assert resolve_push_branch({"librarian": {}}) is None

    def test_yaml_value_wins(self) -> None:
        assert (
            resolve_push_branch({"librarian": {"push_branch": "develop"}}) == "develop"
        )

    def test_blank_and_non_string_fall_through(self) -> None:
        assert resolve_push_branch({"librarian": {"push_branch": ""}}) is None
        assert resolve_push_branch({"librarian": {"push_branch": 1}}) is None


class TestResolveOwner:
    def test_none_config_is_inert(self) -> None:
        assert resolve_owner(None) is None

    def test_missing_owner_block_is_inert(self) -> None:
        assert resolve_owner({"search_backend": "fts5"}) is None

    def test_empty_owner_block_is_inert(self) -> None:
        assert resolve_owner({"owner": {}}) is None
        assert resolve_owner({"owner": {"uid": "", "aliases": []}}) is None

    def test_non_dict_owner_is_inert(self) -> None:
        assert resolve_owner({"owner": "a545c038"}) is None

    def test_full_owner_block(self) -> None:
        owner = resolve_owner(
            {
                "owner": {
                    "uid": "a545c038",
                    "google_contact": "people/c765728850212863135",
                    "aliases": ["user_tristan", "Tristan Kromer"],
                }
            }
        )
        assert owner == {
            "uid": "a545c038",
            "google_contact": "people/c765728850212863135",
            "aliases": ["user_tristan", "Tristan Kromer"],
            "emails": [],
        }

    def test_partial_owner_uid_only(self) -> None:
        assert resolve_owner({"owner": {"uid": "a545c038"}}) == {
            "uid": "a545c038",
            "google_contact": "",
            "aliases": [],
            "emails": [],
        }

    def test_owner_emails_cleaned_and_lowercased(self) -> None:
        # The owner's own addresses (issue athenaeum#1739). Not a match signal —
        # an exclusion list the person merge reads, so matching must be
        # case-insensitive at the source.
        owner = resolve_owner(
            {"owner": {"uid": "a545c038", "emails": ["  Owner@Example.COM ", "", None]}}
        )
        assert owner is not None
        assert owner["emails"] == ["owner@example.com"]

    def test_owner_emails_alone_is_enough_to_configure_an_owner(self) -> None:
        owner = resolve_owner({"owner": {"emails": ["owner@example.com"]}})
        assert owner is not None
        assert owner["emails"] == ["owner@example.com"]

    def test_non_list_owner_emails_is_ignored(self) -> None:
        owner = resolve_owner({"owner": {"uid": "a545c038", "emails": "nope"}})
        assert owner is not None
        assert owner["emails"] == []

    def test_aliases_coerced_and_blanks_dropped(self) -> None:
        owner = resolve_owner({"owner": {"aliases": ["  user_x  ", "", None, 7]}})
        assert owner is not None
        assert owner["aliases"] == ["user_x", "7"]

    def test_template_documents_owner(self) -> None:
        from athenaeum.config import _DEFAULT_CONFIG_CONTENT

        assert "owner:" in _DEFAULT_CONFIG_CONTENT
        assert "google_contact" in _DEFAULT_CONFIG_CONTENT
        assert "emails:" in _DEFAULT_CONFIG_CONTENT

    def test_owner_not_seeded_in_defaults(self) -> None:
        from athenaeum.config import _DEFAULTS

        assert "owner" not in _DEFAULTS
        # Unset owner stays inert through the full load path.
        assert resolve_owner(load_config(Path("/nonexistent-knowledge-root"))) is None


class TestOwnerAddresses:
    """Issue athenaeum#2210: lifted from ``dedupe._owner_addresses`` so the L3
    attribution seam can share one definition with the L4 merge guard
    without ``pii_attribution`` importing ``dedupe``."""

    def test_none_owner_is_empty(self) -> None:
        assert owner_addresses(None) == set()
        assert owner_addresses({}) == set()

    def test_emails_are_lowercased(self) -> None:
        owner = resolve_owner({"owner": {"emails": ["  Owner@Example.COM "]}})
        assert owner_addresses(owner) == {"owner@example.com"}

    def test_address_shaped_alias_is_included(self) -> None:
        owner = resolve_owner(
            {"owner": {"aliases": ["Tristan Kromer", "tristan@example.com"]}}
        )
        assert owner_addresses(owner) == {"tristan@example.com"}

    def test_non_address_alias_is_excluded(self) -> None:
        owner = resolve_owner({"owner": {"aliases": ["user_tristan"]}})
        assert owner_addresses(owner) == set()


class TestResolveAttributionStringSets:
    """Issue athenaeum#2210: the three ``librarian.attribution.*`` knobs the
    attribution seam layers onto its own built-in sets."""

    def test_default_empty(self) -> None:
        assert resolve_relay_local_prefixes(None) == frozenset()
        assert resolve_operator_mailer_domains(None) == frozenset()
        assert resolve_relay_domains({}) == frozenset()

    def test_relay_local_prefixes_lowercased_and_stripped(self) -> None:
        config = {
            "librarian": {"attribution": {"relay_local_prefixes": ["  Campaign-  ", ""]}}
        }
        assert resolve_relay_local_prefixes(config) == {"campaign-"}

    def test_operator_mailer_domains(self) -> None:
        config = {
            "librarian": {
                "attribution": {"operator_mailer_domains": ["Mailer.Example.ORG"]}
            }
        }
        assert resolve_operator_mailer_domains(config) == {"mailer.example.org"}

    def test_relay_domains(self) -> None:
        config = {"librarian": {"attribution": {"relay_domains": ["relay.example.com"]}}}
        assert resolve_relay_domains(config) == {"relay.example.com"}

    def test_non_list_value_is_ignored(self) -> None:
        config = {"librarian": {"attribution": {"relay_domains": "not-a-list"}}}
        assert resolve_relay_domains(config) == frozenset()


class TestLoadConfig:
    def test_defaults_when_no_file(self, tmp_path: Path) -> None:
        """Issue athenaeum#1825: ``vector`` is the shipped default."""
        cfg = load_config(tmp_path)
        assert cfg["auto_recall"] is True
        assert cfg["search_backend"] == "vector"
        assert cfg["vector"]["provider"] == "chromadb"

    def test_reads_yaml(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text(
            "auto_recall: false\nsearch_backend: vector\n"
        )
        cfg = load_config(tmp_path)
        assert cfg["auto_recall"] is False
        assert cfg["search_backend"] == "vector"

    def test_fts5_opt_out_via_yaml(self, tmp_path: Path) -> None:
        """Issue athenaeum#1825: ``fts5`` is the opt-out from the shipped
        ``vector`` default."""
        (tmp_path / "athenaeum.yaml").write_text("search_backend: fts5\n")
        cfg = load_config(tmp_path)
        assert cfg["search_backend"] == "fts5"

    def test_partial_override(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("search_backend: vector\n")
        cfg = load_config(tmp_path)
        assert cfg["auto_recall"] is True  # default preserved
        assert cfg["search_backend"] == "vector"

    def test_removed_merge_worthiness_gate_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#1582: ``librarian.merge_worthiness_gate_enabled`` (the
        athenaeum#1172 pre-check) no longer resolves to anything — nothing
        reads it — but a stale ``athenaeum.yaml`` left over from before its
        removal must not silently look ignored. ``load_config`` still merges
        the key through (it is not stripped), and logs a WARNING naming it,
        so an operator relying on it discovers it is inert instead of
        wondering why the gate never fires."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  merge_worthiness_gate_enabled: true\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["merge_worthiness_gate_enabled"] is True
        assert any(
            "merge_worthiness_gate_enabled" in r.message and "athenaeum#1582" in r.message
            for r in caplog.records
        ), caplog.text

    @pytest.mark.parametrize("value", ["true", "false"])
    def test_removed_comparator_enabled_key_notices_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, value: str
    ) -> None:
        """athenaeum#3367: page de-duplication is always on. A config that
        still sets the old key, to either value, loads and gets ONE notice."""
        (tmp_path / "athenaeum.yaml").write_text(
            f"librarian:\n  comparator_enabled: {value}\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert "comparator_enabled" in cfg["librarian"]
        notices = [r for r in caplog.records if "librarian.comparator_enabled" in r.message]
        assert len(notices) == 1, caplog.text
        assert "athenaeum#3367" in notices[0].message

    @pytest.mark.parametrize("value", ["1", "0", ""])
    def test_removed_comparator_env_var_notices_once(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
    ) -> None:
        """The removed-keys table covers the config file; a removed
        environment variable gets the same one-line notice (athenaeum#3367)."""
        monkeypatch.setenv("ATHENAEUM_COMPARATOR_ENABLED", value)
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        notices = [r for r in caplog.records if "ATHENAEUM_COMPARATOR_ENABLED" in r.message]
        assert len(notices) == 1, caplog.text
        assert "no longer has any effect" in notices[0].message

    def test_no_removed_env_var_no_notice(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_COMPARATOR_ENABLED", raising=False)
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        assert not [r for r in caplog.records if "ATHENAEUM_COMPARATOR_ENABLED" in r.message]

    def test_removed_deprecated_cli_surfaces_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2457: ``librarian.deprecated_cli_surfaces_enabled`` only
        ever toggled the stderr deprecation warning on ``athenaeum merges`` /
        ``athenaeum questions``. Both surfaces were removed in 0.24.0, so the
        key is inert — but a stale ``athenaeum.yaml`` carrying it must get the
        same loud, specific WARNING every other removed librarian key gets
        instead of quietly doing nothing."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  deprecated_cli_surfaces_enabled: false\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["deprecated_cli_surfaces_enabled"] is False
        assert any(
            "deprecated_cli_surfaces_enabled" in r.message and "athenaeum#2457" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_relatedness_writer_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2461: ``librarian.relatedness_writer`` is removed; a
        stale ``athenaeum.yaml`` carrying it loads fine and gets the same
        loud, specific WARNING every other removed librarian key gets."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  relatedness_writer: false\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["relatedness_writer"] is False
        assert any(
            "relatedness_writer" in r.message and "athenaeum#2461" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_name_collision_scan_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2461: ``librarian.name_collision_scan`` is removed."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  name_collision_scan: false\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["name_collision_scan"] is False
        assert any(
            "name_collision_scan" in r.message and "athenaeum#2461" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_qualified_name_scan_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2461: ``librarian.qualified_name_scan`` is removed."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  qualified_name_scan: false\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["qualified_name_scan"] is False
        assert any(
            "qualified_name_scan" in r.message and "athenaeum#2461" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_nested_delta_enabled_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2461: ``librarian.delta.enabled`` is a NESTED removed
        key (under ``librarian.delta``, which still carries live siblings
        like ``max_affected_clusters``) — the warning must still fire, and
        the warning message must name the full dotted path."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  delta:\n    enabled: false\n    max_affected_clusters: 3\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["delta"]["enabled"] is False
        assert cfg["librarian"]["delta"]["max_affected_clusters"] == 3
        assert any(
            "delta.enabled" in r.message and "athenaeum#2461" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_nested_delta_live_client_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2461: ``librarian.delta.live_client`` is a NESTED
        removed key, same shape as ``librarian.delta.enabled`` above."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  delta:\n    live_client: false\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["delta"]["live_client"] is False
        assert any(
            "delta.live_client" in r.message and "athenaeum#2461" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_nested_page_split_proposals_heterogeneity_threshold_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2465: ``librarian.page_split_proposals.
        heterogeneity_threshold`` is a NESTED removed key, same shape as
        ``librarian.delta.enabled`` above -- a stale yaml block setting it
        must load without error and get the standard removed-key notice."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  page_split_proposals:\n    heterogeneity_threshold: 7\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["librarian"]["page_split_proposals"]["heterogeneity_threshold"] == 7
        assert any(
            "page_split_proposals.heterogeneity_threshold" in r.message
            and "athenaeum#2465" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_resolve_model_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2463: ``resolve.model`` (the pre-athenaeum#232 legacy key) lives
        under the top-level ``resolve:`` section, not ``librarian:`` -- this
        is the generalized (non-librarian) removed-key case. A stale config
        setting it loads fine and gets the same loud, specific WARNING."""
        (tmp_path / "athenaeum.yaml").write_text(
            "resolve:\n  model: claude-haiku-test\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["resolve"]["model"] == "claude-haiku-test"
        assert any(
            "resolve.model" in r.message and "athenaeum#2463" in r.message
            for r in caplog.records
        ), caplog.text

    def test_removed_contradiction_resolved_similarity_threshold_key_warns_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#2463: ``contradiction.resolved_similarity_threshold`` lives
        under ``contradiction:``, the other non-librarian removed-key case."""
        (tmp_path / "athenaeum.yaml").write_text(
            "contradiction:\n  resolved_similarity_threshold: 0.9\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
        assert cfg["contradiction"]["resolved_similarity_threshold"] == 0.9
        assert any(
            "resolved_similarity_threshold" in r.message and "athenaeum#2463" in r.message
            for r in caplog.records
        ), caplog.text

    def test_no_warning_for_live_delta_sibling_key(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A ``librarian.delta`` sibling key that was never removed (for
        example ``max_affected_clusters``) must not trip the nested-key
        warning just because it shares the ``delta`` section."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  delta:\n    max_affected_clusters: 3\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        assert not [
            r
            for r in caplog.records
            if "delta.enabled" in r.message or "delta.live_client" in r.message
        ]

    def test_no_warning_when_removed_key_absent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "athenaeum.yaml").write_text("librarian:\n  max_files: 5\n")
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        assert not [
            r for r in caplog.records if "merge_worthiness_gate_enabled" in r.message
        ]

    def test_oversize_page_action_split_prints_removed_value_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#3377: ``librarian.oversize_page_action`` is still read,
        but its ``split`` VALUE is removed. A stale ``athenaeum.yaml``
        setting it loads (the raw value passes through) and gets one
        specific WARNING per load, naming that it is read as ``review``."""
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  oversize_page_action: split\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            cfg = load_config(tmp_path)
            cfg2 = load_config(tmp_path)
        assert cfg["librarian"]["oversize_page_action"] == "split"
        assert cfg2["librarian"]["oversize_page_action"] == "split"
        matches = [
            r
            for r in caplog.records
            if "oversize_page_action" in r.message and "athenaeum#3377" in r.message
        ]
        assert len(matches) == 2, caplog.text
        assert "'review'" in matches[0].message
        assert "librarian.page_recompile.mode" in matches[0].message

    @pytest.mark.parametrize(
        ("yaml_text", "key"),
        [
            (
                "librarian:\n  section_scoped_merge_enabled: false\n",
                "librarian.section_scoped_merge_enabled",
            ),
            (
                "librarian:\n  page_recompile:\n    merge_near_duplicates: false\n",
                "librarian.page_recompile.merge_near_duplicates",
            ),
        ],
    )
    def test_removed_switches_load_and_print_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, yaml_text: str, key: str
    ) -> None:
        """athenaeum#3377: the two retired on/off switches load and warn."""
        (tmp_path / "athenaeum.yaml").write_text(yaml_text)
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        matches = [r for r in caplog.records if key in r.message and "athenaeum#3377" in r.message]
        assert len(matches) == 1, caplog.text

    def test_oversize_page_action_review_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "athenaeum.yaml").write_text(
            "librarian:\n  oversize_page_action: review\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        assert not [r for r in caplog.records if "oversize_page_action" in r.message]

    def test_oversize_page_action_absent_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "athenaeum.yaml").write_text("librarian:\n  max_files: 5\n")
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            load_config(tmp_path)
        assert not [r for r in caplog.records if "oversize_page_action" in r.message]

    def test_vector_nested_merge(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("vector:\n  provider: faiss\n")
        cfg = load_config(tmp_path)
        assert cfg["vector"]["provider"] == "faiss"
        assert cfg["vector"]["collection"] == "wiki"  # default preserved

    def test_invalid_yaml_falls_back(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("{{invalid yaml")
        cfg = load_config(tmp_path)
        assert cfg["auto_recall"] is True  # defaults

    def test_empty_file_falls_back(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("")
        cfg = load_config(tmp_path)
        assert cfg["auto_recall"] is True

    def test_mutating_returned_config_does_not_leak(self, tmp_path: Path) -> None:
        """A shallow seed copy aliased _DEFAULTS' nested values: mutating
        ``recall.extra_intake_roots`` on one returned config corrupted every
        subsequent load_config() process-wide. The seed must be a deep copy.
        """
        cfg = load_config(tmp_path)
        cfg["recall"]["extra_intake_roots"].append("raw/mutated")
        cfg["vector"]["provider"] = "mutated"

        fresh = load_config(tmp_path)
        assert fresh["recall"]["extra_intake_roots"] == [
            "raw/auto-memory",
            "raw/claude-session",
            "raw/remote-session",
        ]
        assert fresh["vector"]["provider"] == "chromadb"


class TestDefaultsDoNotShadowCodeDefaults:
    """Regression tests for issue athenaeum#231.

    ``_DEFAULTS`` used to seed concrete values for keys whose real
    defaults live next to their consumer code (``contradiction.*``,
    ``librarian.cluster_threshold`` / ``cluster_output``). Because
    ``load_config()`` always merged those seeds in, every resolver saw
    them as "user-set" and its own code default became unreachable —
    which is how the athenaeum#187 resolver-cap raise (50 -> 250) was silently
    reverted to 50 through the config path.
    """

    def test_resolver_cap_default_reaches_187_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """THE athenaeum#231 bug: a plain load_config() must yield the athenaeum#187 cap."""
        monkeypatch.delenv("ATHENAEUM_RESOLVE_MAX_PER_RUN", raising=False)
        from athenaeum.resolutions import (
            DEFAULT_RESOLVE_MAX_PER_RUN,
            resolve_max_per_run,
        )

        cfg = load_config(tmp_path)
        assert DEFAULT_RESOLVE_MAX_PER_RUN == 250
        assert resolve_max_per_run(cfg) == DEFAULT_RESOLVE_MAX_PER_RUN

    def test_resolved_similarity_threshold_key_removed(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2463: ``contradiction.resolved_similarity_threshold`` has no
        override surface left at all -- ``_DEFAULT_RESOLVED_SIMILARITY_THRESHOLD``
        is the only value Tier-4 suppression ever sees now."""
        from athenaeum.fingerprint import _DEFAULT_RESOLVED_SIMILARITY_THRESHOLD

        cfg = load_config(tmp_path)
        assert "resolved_similarity_threshold" not in (cfg.get("contradiction") or {})
        assert _DEFAULT_RESOLVED_SIMILARITY_THRESHOLD == pytest.approx(0.83)

    def test_cluster_output_code_default_reachable(self, tmp_path: Path) -> None:
        from athenaeum.clusters import (
            DEFAULT_CLUSTER_OUTPUT,
            resolve_cluster_output_path,
        )

        cfg = load_config(tmp_path)
        assert "cluster_output" not in (cfg.get("librarian") or {})
        assert (
            resolve_cluster_output_path(tmp_path, config=cfg)
            == tmp_path / DEFAULT_CLUSTER_OUTPUT
        )

    def test_cluster_threshold_code_default_reachable(self, tmp_path: Path) -> None:
        from athenaeum.clusters import (
            DEFAULT_CLUSTER_THRESHOLD,
            resolve_cluster_threshold,
        )

        cfg = load_config(tmp_path)
        assert "cluster_threshold" not in (cfg.get("librarian") or {})
        assert resolve_cluster_threshold(tmp_path, config=cfg) == pytest.approx(
            DEFAULT_CLUSTER_THRESHOLD
        )

    def test_user_yaml_still_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit yaml values must survive load_config and beat code defaults."""
        monkeypatch.delenv("ATHENAEUM_RESOLVE_MAX_PER_RUN", raising=False)
        from athenaeum.clusters import resolve_cluster_threshold
        from athenaeum.resolutions import resolve_max_per_run

        (tmp_path / "athenaeum.yaml").write_text(
            "contradiction:\n"
            "  resolve_max_per_run: 7\n"
            "librarian:\n"
            "  cluster_threshold: 0.75\n"
        )
        cfg = load_config(tmp_path)
        assert resolve_max_per_run(cfg) == 7
        assert resolve_cluster_threshold(tmp_path, config=cfg) == pytest.approx(0.75)

    def test_unknown_top_level_sections_pass_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sections absent from _DEFAULTS (e.g. ``resolve:``) must not be dropped."""
        monkeypatch.delenv("ATHENAEUM_RESOLVE_MODEL", raising=False)
        from athenaeum.resolutions import DEFAULT_RESOLVE_MODEL, _get_model

        (tmp_path / "athenaeum.yaml").write_text(
            "resolve:\n  model: claude-haiku-test\n"
        )
        cfg = load_config(tmp_path)
        # load_config still passes the unknown section through unchanged...
        assert cfg["resolve"]["model"] == "claude-haiku-test"
        # ...but athenaeum#2463 removed the legacy ``resolve.model`` fallback, so
        # the resolver no longer reads it: it falls through to the code default.
        assert _get_model(cfg) == DEFAULT_RESOLVE_MODEL

    def test_template_advertises_187_cap(self) -> None:
        from athenaeum.config import _DEFAULT_CONFIG_CONTENT

        assert "resolve_max_per_run: 250" in _DEFAULT_CONFIG_CONTENT
        assert "resolve_max_per_run: 50" not in _DEFAULT_CONFIG_CONTENT

    def test_template_drops_removed_legacy_resolve_model_key(self) -> None:
        """athenaeum#2463: the template no longer advertises the removed
        ``resolve.model`` legacy key or its explanatory comment block --
        ``models.resolve`` (seeded above, in the live models block) is the
        only key _get_model reads now.
        """
        from athenaeum.config import _DEFAULT_CONFIG_CONTENT

        assert "resolve_model:" not in _DEFAULT_CONFIG_CONTENT
        assert "# resolve:\n#   model: claude-opus-5" not in _DEFAULT_CONFIG_CONTENT
        assert "LEGACY key" not in _DEFAULT_CONFIG_CONTENT
        assert "resolved_similarity_threshold" not in _DEFAULT_CONFIG_CONTENT


class TestNonDictSectionsDegradeGracefully:
    """A truthy scalar/list section value (``contradiction: oops``) must
    degrade to code defaults, not crash the resolver functions.
    """

    @pytest.mark.parametrize(
        "bad_value", ["oops", ["a", "b"], 3, 1.5], ids=["str", "list", "int", "float"]
    )
    def test_scalar_or_list_sections_fall_back_to_code_defaults(
        self, bad_value: object, tmp_path: Path
    ) -> None:
        from athenaeum.clusters import (
            DEFAULT_CLUSTER_OUTPUT,
            DEFAULT_CLUSTER_THRESHOLD,
            resolve_cluster_output_path,
            resolve_cluster_threshold,
        )

        cfg = {"contradiction": bad_value, "librarian": bad_value}
        assert resolve_cluster_threshold(tmp_path, config=cfg) == pytest.approx(
            DEFAULT_CLUSTER_THRESHOLD
        )
        assert (
            resolve_cluster_output_path(tmp_path, config=cfg)
            == tmp_path / DEFAULT_CLUSTER_OUTPUT
        )


class TestRecallExtraIntakeRootsDefault:
    """The default config advertises ``raw/auto-memory``,
    ``raw/claude-session`` and ``raw/remote-session`` as extra roots so
    agent-written memories and ``remember``-saved notes (issue
    athenaeum#2313 for the stdio subdirectory, athenaeum#2385 for the
    host-neutral one a ``--transport http`` server writes to) participate
    in recall without ceremony.
    """

    def test_default_includes_auto_memory(self, tmp_path: Path) -> None:
        cfg = load_config(tmp_path)
        assert cfg["recall"]["extra_intake_roots"] == [
            "raw/auto-memory",
            "raw/claude-session",
            "raw/remote-session",
        ]

    def test_user_override_replaces_list(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("recall:\n  extra_intake_roots: []\n")
        cfg = load_config(tmp_path)
        assert cfg["recall"]["extra_intake_roots"] == []


class TestResolveExtraIntakeRoots:
    def test_resolves_relative_path(self, tmp_path: Path) -> None:
        (tmp_path / "raw" / "auto-memory").mkdir(parents=True)
        resolved = resolve_extra_intake_roots(tmp_path)
        assert len(resolved) == 1
        assert resolved[0].name == "auto-memory"
        assert resolved[0].is_absolute()

    def test_drops_missing_roots(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Missing intake roots must not blow up index build, but they
        should emit a WARNING so operators notice a typo'd or unmounted
        path rather than silently losing recall coverage.

        All three default entries (``raw/auto-memory``,
        ``raw/claude-session`` and ``raw/remote-session``, issues
        athenaeum#2313 and athenaeum#2385) are missing here, so one warning
        fires per entry.
        """
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            resolved = resolve_extra_intake_roots(tmp_path)
        assert resolved == []
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING
            and "extra_intake_root not found" in r.getMessage()
        ]
        assert len(warnings) == 3
        messages = " ".join(w.getMessage() for w in warnings)
        assert "raw/auto-memory" in messages
        assert "raw/claude-session" in messages
        assert "raw/remote-session" in messages

    def test_accepts_absolute_path(self, tmp_path: Path) -> None:
        extra = tmp_path / "extra"
        extra.mkdir()
        (tmp_path / "athenaeum.yaml").write_text(
            f"recall:\n  extra_intake_roots:\n    - {extra}\n"
        )
        resolved = resolve_extra_intake_roots(tmp_path)
        assert resolved == [extra.resolve()]

    def test_empty_list_returns_empty(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "athenaeum.yaml").write_text("recall:\n  extra_intake_roots: []\n")
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            resolved = resolve_extra_intake_roots(tmp_path)
        assert resolved == []
        # Empty list must stay silent — no dropped paths to warn about.
        assert not [
            r for r in caplog.records if "extra_intake_root not found" in r.getMessage()
        ]

    def test_non_list_returns_empty(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Malformed config (scalar instead of list) degrades gracefully."""
        (tmp_path / "athenaeum.yaml").write_text(
            "recall:\n  extra_intake_roots: raw/auto-memory\n"
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            resolved = resolve_extra_intake_roots(tmp_path)
        assert resolved == []
        # Non-list config is a distinct failure mode (malformed yaml),
        # not per-root warnings — stay silent here too.
        assert not [
            r for r in caplog.records if "extra_intake_root not found" in r.getMessage()
        ]


class TestResolvePersonRegistryRoot:
    def test_empty_config_default_unchanged(self, tmp_path: Path) -> None:
        """athenaeum#2446: the migration comment above this resolver was
        rewritten (the closed athenaeum#1247 relocation it narrated is no
        longer pending), but the default itself must not move — an empty
        config still resolves the person-registry root to
        ``<knowledge_root>/wiki``, the same directory
        :class:`athenaeum.models.EntityIndex` scans.
        """
        resolved = resolve_person_registry_root(tmp_path, None)
        assert resolved == tmp_path / "wiki"

    def test_yaml_override_still_wins(self, tmp_path: Path) -> None:
        override = tmp_path / "people"
        config = {"person_registry": {"root": "people"}}
        resolved = resolve_person_registry_root(tmp_path, config)
        assert resolved == override


class TestWriteDefaultConfig:
    def test_creates_file(self, tmp_path: Path) -> None:
        path = write_default_config(tmp_path)
        assert path.exists()
        content = path.read_text()
        assert "auto_recall" in content
        assert "search_backend" in content

    def test_idempotent(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_text("custom: true\n")
        write_default_config(tmp_path)
        assert "custom: true" in (tmp_path / "athenaeum.yaml").read_text()


class TestMinMergeConfidenceEnvAuthoritative:
    """Issue athenaeum#524 (M1): a parsed env value is authoritative over yaml.

    ``ATHENAEUM_MIN_MERGE_CONFIDENCE=0`` disables the floor even when yaml sets
    a non-zero one — previously the ``> 0.0`` guard dropped the env override and
    silently fell through to yaml, so an emergency override did nothing.
    """

    def test_env_zero_overrides_nonzero_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_MIN_MERGE_CONFIDENCE", "0")
        cfg = {"librarian": {"min_merge_confidence": 0.7}}
        assert resolve_min_merge_confidence(cfg) == 0.0

    def test_env_positive_wins_over_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_MIN_MERGE_CONFIDENCE", "0.9")
        cfg = {"librarian": {"min_merge_confidence": 0.7}}
        assert resolve_min_merge_confidence(cfg) == 0.9

    def test_env_negative_clamps_to_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_MIN_MERGE_CONFIDENCE", "-3")
        cfg = {"librarian": {"min_merge_confidence": 0.7}}
        assert resolve_min_merge_confidence(cfg) == 0.0

    def test_unset_env_falls_through_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_MIN_MERGE_CONFIDENCE", raising=False)
        cfg = {"librarian": {"min_merge_confidence": 0.7}}
        assert resolve_min_merge_confidence(cfg) == 0.7


class TestMalformedNumericEnvWarns:
    """Issue athenaeum#524 (M2): a malformed numeric env value logs a WARNING naming the
    variable and falls back to yaml/default — instead of silently swallowing
    the typo. Exercises the shared :func:`_env_number` policy across several
    numeric knobs (float, int, disable-semantics, and byte-guardrail)."""

    def test_malformed_min_merge_confidence_warns_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_MIN_MERGE_CONFIDENCE", "0.85x")
        cfg = {"librarian": {"min_merge_confidence": 0.7}}
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            assert resolve_min_merge_confidence(cfg) == 0.7
        assert any(
            "ATHENAEUM_MIN_MERGE_CONFIDENCE" in r.message and "malformed" in r.message
            for r in caplog.records
        ), caplog.text

    def test_malformed_max_merge_sources_warns_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_MAX_MERGE_SOURCES", "notanint")
        cfg = {"librarian": {"max_merge_sources": 9}}
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            assert resolve_max_merge_sources(cfg) == 9
        assert any(
            "ATHENAEUM_MAX_MERGE_SOURCES" in r.message for r in caplog.records
        ), caplog.text

    def test_malformed_byte_guardrail_warns_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The byte guardrail keeps its deliberate `> 0` rejection but now warns
        # on a malformed value like every other numeric knob.
        monkeypatch.setenv("ATHENAEUM_PAGE_WARN_BYTES", "notint")
        with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
            assert resolve_page_warn_bytes({"librarian": {"page_warn_bytes": 4096}}) == 4096
        assert any(
            "ATHENAEUM_PAGE_WARN_BYTES" in r.message for r in caplog.records
        ), caplog.text


class TestResolvePushTokenBudget:
    """Issue athenaeum#718's push-token budget. Moved here from the deleted
    `tests/test_memory_tiers.py` (issue athenaeum#1514) — the budget is a
    push-selection knob, not a tier one, and it outlived the tier
    vocabulary that shipped alongside it.
    """

    def test_default(self) -> None:
        assert resolve_push_token_budget(None) == 1200

    def test_yaml(self) -> None:
        assert resolve_push_token_budget({"push_budget": {"tokens_per_turn": 500}}) == 500

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PUSH_TOKEN_BUDGET", "42")
        assert resolve_push_token_budget({"push_budget": {"tokens_per_turn": 500}}) == 42

    def test_non_positive_yaml_falls_through(self) -> None:
        assert resolve_push_token_budget({"push_budget": {"tokens_per_turn": -5}}) == 1200

    def test_bool_yaml_falls_through(self) -> None:
        assert resolve_push_token_budget({"push_budget": {"tokens_per_turn": True}}) == 1200


class TestResolveAuditOnTouchFreshnessHours:
    """Issue athenaeum#1627: the audit-on-touch freshness window is
    configurable, env > yaml > the issue's suggested 24h default."""

    def test_default(self) -> None:
        assert resolve_audit_on_touch_freshness_hours(None) == 24.0

    def test_yaml(self) -> None:
        config = {"librarian": {"audit_on_touch_freshness_hours": 6}}
        assert resolve_audit_on_touch_freshness_hours(config) == 6.0

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS", "1.5")
        config = {"librarian": {"audit_on_touch_freshness_hours": 6}}
        assert resolve_audit_on_touch_freshness_hours(config) == 1.5

    def test_non_positive_yaml_falls_through(self) -> None:
        config = {"librarian": {"audit_on_touch_freshness_hours": -1}}
        assert resolve_audit_on_touch_freshness_hours(config) == 24.0

    def test_bool_yaml_falls_through(self) -> None:
        config = {"librarian": {"audit_on_touch_freshness_hours": True}}
        assert resolve_audit_on_touch_freshness_hours(config) == 24.0

    def test_non_positive_env_falls_through_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS", "-5")
        config = {"librarian": {"audit_on_touch_freshness_hours": 6}}
        assert resolve_audit_on_touch_freshness_hours(config) == 6.0



# ---------------------------------------------------------------------------
# write_dimensions_config / retire_operator_dimension / restore_operator_dimension
# (issue athenaeum#2016)
# ---------------------------------------------------------------------------


class TestWriteDimensionsConfig:
    def test_appends_when_no_live_block(self, tmp_path: Path) -> None:
        from athenaeum.config import write_dimensions_config

        (tmp_path / "athenaeum.yaml").write_text(
            "auto_recall: true\n# dimensions:\n#   - name: engagement\nowner:\n  uid: abc\n",
            encoding="utf-8",
        )
        write_dimensions_config(
            tmp_path,
            [
                {
                    "name": "jurisdiction",
                    "kind": "hierarchy",
                    "null_means": "unknown",
                    "separates": True,
                    "applies_to": {},
                    "state": "backfill",
                    "origin": "proposed:abc",
                }
            ],
        )
        text = (tmp_path / "athenaeum.yaml").read_text(encoding="utf-8")
        assert "owner:\n  uid: abc" in text
        assert "name: jurisdiction" in text
        cfg = load_config(tmp_path)
        assert cfg["dimensions"][0]["name"] == "jurisdiction"

    def test_replaces_a_live_block_in_place(self, tmp_path: Path) -> None:
        from athenaeum.config import write_dimensions_config

        (tmp_path / "athenaeum.yaml").write_text(
            "auto_recall: true\n"
            "dimensions:\n"
            "  - name: engagement\n"
            "    kind: identity\n"
            "    null_means: unknown\n"
            "    separates: true\n"
            "    applies_to: {}\n"
            "    state: backfill\n"
            "    origin: operator\n"
            "owner:\n  uid: abc\n",
            encoding="utf-8",
        )
        write_dimensions_config(
            tmp_path,
            [
                {
                    "name": "engagement",
                    "kind": "identity",
                    "null_means": "unknown",
                    "separates": True,
                    "applies_to": {},
                    "state": "backfill",
                    "origin": "operator",
                },
                {
                    "name": "jurisdiction",
                    "kind": "hierarchy",
                    "null_means": "unknown",
                    "separates": True,
                    "applies_to": {},
                    "state": "backfill",
                    "origin": "proposed:abc",
                },
            ],
        )
        cfg = load_config(tmp_path)
        names = [d["name"] for d in cfg["dimensions"]]
        assert names == ["engagement", "jurisdiction"]
        assert "owner:\n  uid: abc" in (tmp_path / "athenaeum.yaml").read_text(encoding="utf-8")

    def test_preserves_a_comment_paragraph_after_the_block(self, tmp_path: Path) -> None:
        """Regression: the line-span scan must not swallow a comment
        paragraph sitting between the dimensions: block and the next
        top-level key — it is not part of the block."""
        from athenaeum.config import write_dimensions_config

        (tmp_path / "athenaeum.yaml").write_text(
            "auto_recall: true\n"
            "dimensions:\n"
            "  - name: engagement\n"
            "    kind: identity\n"
            "    null_means: unknown\n"
            "    separates: true\n"
            "    applies_to: {}\n"
            "    state: backfill\n"
            "    origin: operator\n"
            "\n"
            "# This paragraph documents the next section.\n"
            "# It must survive byte for byte.\n"
            "owner:\n  uid: abc\n",
            encoding="utf-8",
        )
        write_dimensions_config(
            tmp_path,
            [
                {
                    "name": "engagement",
                    "kind": "identity",
                    "null_means": "unknown",
                    "separates": True,
                    "applies_to": {},
                    "state": "backfill",
                    "origin": "operator",
                }
            ],
        )
        text = (tmp_path / "athenaeum.yaml").read_text(encoding="utf-8")
        assert "# This paragraph documents the next section." in text
        assert "# It must survive byte for byte." in text
        assert "owner:\n  uid: abc" in text

    def test_validates_before_writing(self, tmp_path: Path) -> None:
        from athenaeum.config import write_dimensions_config
        from athenaeum.dimensions import DimensionRegistryError

        (tmp_path / "athenaeum.yaml").write_text("auto_recall: true\n", encoding="utf-8")
        with pytest.raises(DimensionRegistryError):
            write_dimensions_config(tmp_path, [{"name": "scope", "kind": "hierarchy"}])
        # Nothing was written.
        assert "dimensions:" not in (tmp_path / "athenaeum.yaml").read_text(encoding="utf-8")


class TestRetireAndRestoreOperatorDimension:
    def _seeded_root(self, tmp_path: Path, *, state: str = "enforced") -> tuple[Path, Path]:
        knowledge_root = tmp_path
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir()
        (knowledge_root / "athenaeum.yaml").write_text(
            "dimensions:\n"
            "- name: engagement\n"
            "  kind: identity\n"
            "  null_means: unknown\n"
            "  separates: true\n"
            "  applies_to: {}\n"
            f"  state: {state}\n"
            "  origin: operator\n",
            encoding="utf-8",
        )
        return knowledge_root, wiki_root

    def test_retire_writes_state_back_and_renulls_coordinates(self, tmp_path: Path) -> None:
        from athenaeum.config import retire_operator_dimension

        knowledge_root, wiki_root = self._seeded_root(tmp_path)
        page = wiki_root / "a.md"
        page.write_text("---\nengagement: high\n---\nbody\n", encoding="utf-8")

        result = retire_operator_dimension(knowledge_root, wiki_root, "engagement")
        assert result["state"] == "retired"
        assert str(page) in result["pages_renulled"]
        assert "engagement: null" in page.read_text(encoding="utf-8")
        assert load_config(knowledge_root)["dimensions"][0]["state"] == "retired"

    def test_retire_invokes_on_retire_callback_for_stale_marking(self, tmp_path: Path) -> None:
        from athenaeum.config import retire_operator_dimension

        knowledge_root, wiki_root = self._seeded_root(tmp_path)
        calls = []

        def on_retire(dim: object) -> int:
            calls.append(dim)
            return 5

        result = retire_operator_dimension(
            knowledge_root, wiki_root, "engagement", on_retire=on_retire
        )
        assert len(calls) == 1
        assert result["stale_marked"] == 5

    def test_retire_refuses_an_unknown_dimension(self, tmp_path: Path) -> None:
        from athenaeum.config import retire_operator_dimension
        from athenaeum.dimensions import DimensionRegistryError

        knowledge_root, wiki_root = self._seeded_root(tmp_path)
        with pytest.raises(DimensionRegistryError):
            retire_operator_dimension(knowledge_root, wiki_root, "nonexistent")

    def test_retire_then_restore_round_trips_through_yaml_without_resurrecting(
        self, tmp_path: Path
    ) -> None:
        """AC: un-retiring restores the dimension at backfill, never
        resurrects nulled coordinates — verified through the real
        athenaeum.yaml round trip, not just the pure transition."""
        from athenaeum.config import restore_operator_dimension, retire_operator_dimension

        knowledge_root, wiki_root = self._seeded_root(tmp_path)
        page = wiki_root / "a.md"
        page.write_text("---\nengagement: high\n---\nbody\n", encoding="utf-8")

        retire_operator_dimension(knowledge_root, wiki_root, "engagement")
        assert "engagement: null" in page.read_text(encoding="utf-8")

        result = restore_operator_dimension(knowledge_root, "engagement")
        assert result["state"] == "backfill"
        assert load_config(knowledge_root)["dimensions"][0]["state"] == "backfill"
        # The page's coordinate is still null — restoring the registry entry
        # never resurrects it.
        assert "engagement: null" in page.read_text(encoding="utf-8")

    def test_restore_refuses_an_unknown_dimension(self, tmp_path: Path) -> None:
        from athenaeum.config import restore_operator_dimension
        from athenaeum.dimensions import DimensionRegistryError

        knowledge_root, _wiki_root = self._seeded_root(tmp_path)
        with pytest.raises(DimensionRegistryError):
            restore_operator_dimension(knowledge_root, "nonexistent")
