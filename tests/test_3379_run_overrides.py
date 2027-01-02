# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#3379: explicit per-run overrides beat config and environment.

The drain passes ``provider_override`` / ``spend_max_usd_per_run_override`` to
``librarian.run`` instead of writing ``os.environ``. These tests prove each
override reaches its read site, outranks both the environment and yaml, leaves a
caller that passes none on today's precedence, and is gone when the run ends.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from athenaeum import librarian, provider, run_overrides
from athenaeum.spend_settings import (
    SPEND_SOURCE_ENV,
    SPEND_SOURCE_RUN,
    resolve_spend_max_usd_per_run,
    spend_usd_per_run_limit,
)
from athenaeum.storage import facade_for
from tests.environ_support import changed_names, child_environ

_PROVIDER_ENV = "ATHENAEUM_LLM_PROVIDER"
_RUN_ENV = "ATHENAEUM_SPEND_MAX_USD_PER_RUN"


class TestProviderOverride:
    def test_beats_env_and_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_PROVIDER_ENV, "claude-cli")
        cfg = {"llm": {"provider": "claude-cli"}}
        with run_overrides.applied(run_overrides.RunOverrides(provider="api")):
            assert provider.resolve_provider(cfg) == "api"
            assert provider.resolve_provider(cfg, knob="write") == "api"

    def test_no_override_keeps_env_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_PROVIDER_ENV, "claude-cli")
        assert provider.resolve_provider({"llm": {"provider": "api"}}) == "claude-cli"

    def test_per_step_yaml_still_outranks_it(self) -> None:
        cfg = {"llm": {"providers": {"write": "claude-cli"}}}
        with run_overrides.applied(run_overrides.RunOverrides(provider="api")):
            assert provider.resolve_provider(cfg, knob="write") == "claude-cli"
            assert provider.resolve_provider(cfg, knob="classify") == "api"

    def test_bad_value_is_loud(self) -> None:
        with run_overrides.applied(run_overrides.RunOverrides(provider="nope")):
            with pytest.raises(provider.ProviderConfigError, match="run override"):
                provider.resolve_provider({})


class TestSpendOverride:
    def test_beats_env_and_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_RUN_ENV, "1")
        cfg = {"spend": {"max_usd_per_run": 2}}
        with run_overrides.applied(run_overrides.RunOverrides(spend_max_usd_per_run=7.5)):
            assert resolve_spend_max_usd_per_run(cfg) == 7.5
            assert spend_usd_per_run_limit(cfg).source == SPEND_SOURCE_RUN

    def test_no_override_keeps_env_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_RUN_ENV, "1")
        limit = spend_usd_per_run_limit({"spend": {"max_usd_per_run": 2}})
        assert (limit.value, limit.source) == (1.0, SPEND_SOURCE_ENV)

    def test_per_day_limit_is_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "3")
        with run_overrides.applied(run_overrides.RunOverrides(spend_max_usd_per_run=7.5)):
            from athenaeum.spend_settings import resolve_spend_max_usd_per_day

            assert resolve_spend_max_usd_per_day({}) == 3.0


class TestScope:
    def test_restored_on_exit_and_on_error_and_nested(self) -> None:
        assert run_overrides.active() is None
        outer = run_overrides.RunOverrides(provider="api")
        with run_overrides.applied(outer):
            with pytest.raises(RuntimeError):
                with run_overrides.applied(run_overrides.RunOverrides(provider="claude-cli")):
                    raise RuntimeError("boom")
            assert run_overrides.active() is outer
        assert run_overrides.active() is None

    def test_empty_overrides_hold_nothing(self) -> None:
        with run_overrides.applied(run_overrides.RunOverrides()):
            assert run_overrides.active() is None


class TestRunHoldsTheOverrides:
    def test_run_threads_overrides_to_the_pipeline_and_leaves_env_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_PROVIDER_ENV, "claude-cli")
        seen: list[object] = []

        def fake_pipeline(*args: object, **kw: object) -> int:
            held = run_overrides.active()
            assert held is not None
            seen.append(
                (
                    held.provider,
                    held.spend_max_usd_per_run,
                    held.spend_drain_budget,
                    kw["max_runtime"],
                )
            )
            return 0

        monkeypatch.setattr(librarian, "_run_pipeline", fake_pipeline)
        before = child_environ(os.environ)
        rc = librarian.run(
            facade_for(tmp_path),
            max_runtime=0,
            provider_override="api",
            spend_max_usd_per_run_override=4.25,
            spend_drain_budget=True,
        )
        assert rc == 0
        assert seen == [("api", 4.25, True, 0)]
        assert run_overrides.active() is None
        changed = changed_names(before, os.environ)
        assert changed == []

    def test_run_without_overrides_holds_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[object] = []
        monkeypatch.setattr(
            librarian, "_run_pipeline", lambda *_a, **_kw: seen.append(run_overrides.active()) or 0
        )
        assert librarian.run(facade_for(tmp_path)) == 0
        assert seen == [None]
