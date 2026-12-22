"""Default per-run and per-day API dollar limits (issue athenaeum#3372).

Pins: the shipped defaults, how an absent key / explicit null / zero-or-negative
value / the word ``none`` each resolve, that explicit settings keep their
meaning, the per-day default skipping when the spend ledger is off, the stop
message and one-line notice, ``doctor`` / ``status`` output, and the ``init``
template.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from athenaeum import doctor, spend
from athenaeum.config import (
    DEFAULT_SPEND_MAX_USD_PER_DAY,
    DEFAULT_SPEND_MAX_USD_PER_RUN,
    resolve_spend_max_usd_per_day,
    resolve_spend_max_usd_per_run,
    spend_usd_per_day_limit,
    spend_usd_per_run_limit,
    write_default_config,
)
from athenaeum.models import TokenUsage
from athenaeum.status import format_status, status
from athenaeum.storage import load_config

_ENV = ("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "ATHENAEUM_SPEND_MAX_USD_PER_DAY")


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (*_ENV, "ATHENAEUM_SPEND_LEDGER_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    # Pin the metered provider: the init template writes claude-cli on a host
    # that has the Claude CLI, where the dollar limits do not apply.
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "spend.jsonl"))
    monkeypatch.setattr(spend, "_default_notice_emitted", False)


def _usage(million_input_tokens: float) -> TokenUsage:
    """Opus-class input only: about $5 per million input tokens."""
    u = TokenUsage()
    u.add(int(million_input_tokens * 1_000_000), 0, 0, 0, model="claude-opus-4")
    return u


class TestResolution:
    def test_shipped_values(self) -> None:
        assert DEFAULT_SPEND_MAX_USD_PER_RUN == 10.0
        assert DEFAULT_SPEND_MAX_USD_PER_DAY == 20.0

    @pytest.mark.parametrize("config", [None, {}, {"spend": None}, {"spend": {}}])
    def test_absent_key_takes_the_default(self, config) -> None:
        assert resolve_spend_max_usd_per_run(config) == 10.0
        assert resolve_spend_max_usd_per_day(config) == 20.0
        assert spend_usd_per_run_limit(config).is_default
        assert spend_usd_per_day_limit(config).is_default

    def test_explicit_null_disables(self) -> None:
        config = {"spend": {"max_usd_per_run": None, "max_usd_per_day": None}}
        assert resolve_spend_max_usd_per_run(config) is None
        assert resolve_spend_max_usd_per_day(config) is None
        assert not spend_usd_per_run_limit(config).is_default

    def test_null_survives_load_config(self, tmp_path: Path) -> None:
        """The loader keeps a null distinct from an absent key."""
        (tmp_path / "athenaeum.yaml").write_text(
            "spend:\n  max_usd_per_run: null\n", encoding="utf-8"
        )
        config = load_config(tmp_path)
        assert resolve_spend_max_usd_per_run(config) is None
        assert resolve_spend_max_usd_per_day(config) == 20.0

    def test_null_is_per_key(self) -> None:
        config = {"spend": {"max_usd_per_run": None}}
        assert resolve_spend_max_usd_per_run(config) is None
        assert resolve_spend_max_usd_per_day(config) == 20.0

    @pytest.mark.parametrize(
        "word", ["none", "None", " NONE ", "null", "NULL", " Null "]
    )
    def test_env_none_disables_and_beats_yaml(
        self, monkeypatch: pytest.MonkeyPatch, word: str
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", word)
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", word)
        config = {"spend": {"max_usd_per_run": 3, "max_usd_per_day": 4}}
        assert resolve_spend_max_usd_per_run(config) is None
        assert resolve_spend_max_usd_per_day(config) is None

    def test_explicit_values_keep_their_meaning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = {"spend": {"max_usd_per_run": 3, "max_usd_per_day": 4.5}}
        assert resolve_spend_max_usd_per_run(config) == 3.0
        assert resolve_spend_max_usd_per_day(config) == 4.5
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "7.5")
        assert resolve_spend_max_usd_per_run(config) == 7.5

    @pytest.mark.parametrize("value", [0, -1, -0.5, True, "abc"])
    def test_explicit_yaml_unusable_value_still_means_no_limit(self, value) -> None:
        """Before the default existed these resolved to None; they still do."""
        config = {"spend": {"max_usd_per_run": value, "max_usd_per_day": value}}
        assert resolve_spend_max_usd_per_run(config) is None
        assert resolve_spend_max_usd_per_day(config) is None

    @pytest.mark.parametrize("value", ["0", "-3", "0.0"])
    def test_env_zero_or_below_is_read_as_unset(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """Zero or below in the env falls through exactly as it always did."""
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", value)
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", value)
        assert resolve_spend_max_usd_per_run({"spend": {"max_usd_per_run": 6}}) == 6.0
        assert resolve_spend_max_usd_per_day({"spend": {"max_usd_per_day": 8}}) == 8.0
        assert resolve_spend_max_usd_per_run({"spend": {"max_usd_per_run": None}}) is None
        # Unset in yaml too: the default, as for any unset value.
        assert resolve_spend_max_usd_per_run({}) == 10.0

    def test_ledger_off_skips_only_the_per_day_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = {"spend": {"ledger_enabled": False}}
        assert resolve_spend_max_usd_per_run(config) == 10.0
        assert resolve_spend_max_usd_per_day(config) is None
        assert spend_usd_per_day_limit(config).source == "skipped"
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER_ENABLED", "0")
        assert resolve_spend_max_usd_per_day({}) is None

    def test_ledger_off_keeps_an_explicit_per_day_value(self) -> None:
        config = {"spend": {"ledger_enabled": False, "max_usd_per_day": 5}}
        assert resolve_spend_max_usd_per_day(config) == 5.0


class TestStopAndNotice:
    def test_default_per_run_limit_stops_a_run_with_the_message(self) -> None:
        reason = spend.ceiling_tripped(_usage(5), provider="api", config={})
        assert reason is not None
        assert reason.startswith("per-run API dollar ceiling reached")
        assert "$25.00/$10.00" in reason  # amount spent / the limit
        assert "default limit" in reason
        assert "spend.max_usd_per_run" in reason
        assert "ATHENAEUM_SPEND_MAX_USD_PER_RUN" in reason

    def test_under_the_default_does_not_stop(self) -> None:
        assert spend.ceiling_tripped(_usage(0.2), provider="api", config={}) is None

    def test_explicit_limit_message_names_the_key_but_does_not_claim_default(
        self,
    ) -> None:
        config = {"spend": {"max_usd_per_run": 1}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None
        assert "default limit" not in reason
        assert "spend.max_usd_per_run" in reason
        assert "ATHENAEUM_SPEND_MAX_USD_PER_RUN" in reason
        assert "null" in reason

    def test_explicit_per_day_limit_message_names_its_key(self) -> None:
        config = {"spend": {"max_usd_per_run": None, "max_usd_per_day": 3}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None and reason.startswith("per-day")
        assert "default limit" not in reason
        assert "spend.max_usd_per_day" in reason
        assert "ATHENAEUM_SPEND_MAX_USD_PER_DAY" in reason

    def test_fresh_init_config_trip_names_the_key_and_how_to_raise_it(
        self, tmp_path: Path
    ) -> None:
        """The template writes the keys, so the source is 'config', yet the
        message must still tell a new user how to raise the limit."""
        write_default_config(tmp_path)
        reason = spend.ceiling_tripped(
            _usage(5), provider="api", config=load_config(tmp_path)
        )
        assert reason is not None
        assert "$25.00/$10.00" in reason
        assert "spend.max_usd_per_run" in reason
        assert "ATHENAEUM_SPEND_MAX_USD_PER_RUN" in reason
        assert "no limit" in reason

    def test_notice_says_the_per_day_default_was_skipped_when_ledger_off(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = {"spend": {"ledger_enabled": False}}
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            spend.ceiling_tripped(_usage(0.1), provider="api", config=config)
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "$10.00 per run" in text
        assert "per-day default of $20.00 was skipped" in text
        assert "spend ledger is off" in text
        assert "still enforced" in text

    def test_notice_when_only_the_per_day_default_was_skipped(self) -> None:
        config = {"spend": {"ledger_enabled": False, "max_usd_per_run": 5}}
        line = spend.default_spend_limit_notice(
            spend_usd_per_run_limit(config), spend_usd_per_day_limit(config)
        )
        assert line is not None and "skipped" in line and "per run" not in line

    def test_null_disables_the_stop(self) -> None:
        config = {"spend": {"max_usd_per_run": None, "max_usd_per_day": None}}
        assert spend.ceiling_tripped(_usage(5), provider="api", config=config) is None

    def test_env_none_disables_the_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "none")
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "none")
        assert spend.ceiling_tripped(_usage(5), provider="api", config={}) is None

    def test_default_per_day_limit_stops_and_says_so(self) -> None:
        config = {"spend": {"max_usd_per_run": None}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None
        assert reason.startswith("per-day API dollar ceiling reached")
        assert "spend.max_usd_per_day" in reason

    def test_ledger_off_per_run_default_still_stops(self) -> None:
        config = {"spend": {"ledger_enabled": False}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None and reason.startswith("per-run")

    def test_notice_logged_once_per_process(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            for _ in range(3):
                spend.ceiling_tripped(_usage(0.1), provider="api", config={})
        notices = [r for r in caplog.records if "Default spending limits" in r.message]
        assert len(notices) == 1
        text = notices[0].getMessage()
        assert "$10.00 per run" in text and "$20.00 per day" in text
        assert "null" in text and "none" in text

    def test_no_notice_when_nothing_is_a_default(self, caplog: pytest.LogCaptureFixture) -> None:
        config = {"spend": {"max_usd_per_run": 50, "max_usd_per_day": 90}}
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            spend.ceiling_tripped(_usage(0.1), provider="api", config=config)
        assert not [r for r in caplog.records if "Default spending" in r.message]

    def test_notice_omits_the_skipped_per_day_default(self) -> None:
        run_limit = spend_usd_per_run_limit({"spend": {"ledger_enabled": False}})
        day_limit = spend_usd_per_day_limit({"spend": {"ledger_enabled": False}})
        line = spend.default_spend_limit_notice(run_limit, day_limit)
        assert line is not None and "per run" in line and "per day" not in line


class TestBacktestIsolation:
    def test_single_knob_replay_is_not_polluted_by_the_other_default(self) -> None:
        configs = spend._knob_configs({"max_usd_per_run": 1.0}, None)
        cfg = configs["max_usd_per_run"]
        assert resolve_spend_max_usd_per_run(cfg) == 1.0
        assert resolve_spend_max_usd_per_day(cfg) is None


class TestDoctorAndStatus:
    def test_doctor_names_both_limits_as_defaults_on_a_fresh_config(self) -> None:
        result = doctor.check_spend_limits({})
        assert result.status == "ok"
        assert "per-run: $10.00 (default)" in result.detail
        assert "per-day: $20.00 (default)" in result.detail

    def test_doctor_says_the_per_day_default_was_skipped(self) -> None:
        result = doctor.check_spend_limits({"spend": {"ledger_enabled": False}})
        assert "per-day: no limit (default skipped: the spend ledger is off)" in result.detail

    def test_doctor_marks_an_explicit_limit_and_a_disabled_one(self) -> None:
        result = doctor.check_spend_limits(
            {"spend": {"max_usd_per_run": 4, "max_usd_per_day": None}}
        )
        assert "per-run: $4.00 (set in athenaeum.yaml)" in result.detail
        assert "per-day: no limit (set explicitly)" in result.detail

    def test_doctor_marks_a_fresh_init_config_as_defaults(self, tmp_path: Path) -> None:
        write_default_config(tmp_path)
        result = doctor.check_spend_limits(load_config(tmp_path))
        assert "per-run: $10.00 (default value" in result.detail
        assert "per-day: $20.00 (default value" in result.detail

    def test_status_shows_the_limits(self, tmp_path: Path, store) -> None:
        (tmp_path / "wiki").mkdir(exist_ok=True)
        (tmp_path / "raw").mkdir(exist_ok=True)
        out = format_status(status(store))
        assert "Spend limit, per run: $10.00 (default)" in out
        assert "Spend limit, per day: $20.00 (default)" in out


class TestInitTemplate:
    def test_template_carries_both_keys_with_the_default_values(self, tmp_path: Path) -> None:
        path = write_default_config(tmp_path)
        text = path.read_text(encoding="utf-8")
        assert yaml.safe_load(text)["spend"] == {
            "max_usd_per_run": DEFAULT_SPEND_MAX_USD_PER_RUN,
            "max_usd_per_day": DEFAULT_SPEND_MAX_USD_PER_DAY,
        }
        assert "null" in text and "none" in text  # the how-to-disable comment


class TestLedgerTolerance:
    def test_non_utf8_ledger_does_not_crash_the_check(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        ledger = tmp_path / "spend.jsonl"
        good = (
            '{"ts": "2026-01-01T00:00:00Z", "provider": "anthropic", '
            '"estimated_cost_usd": 1.0}\n'
        )
        ledger.write_bytes(
            good.encode() + b"\xff\xfe not utf8 \x80\n" + good.encode()
        )
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            records = spend.read_ledger(ledger)
            reason = spend.ceiling_tripped(
                _usage(0.1), provider="api", config={}, ledger_path=ledger
            )
        assert len(records) == 2  # the readable lines survive
        assert reason is None
        assert any("not valid UTF-8" in r.getMessage() for r in caplog.records)


def _ledger_with_spend_today(path: Path, usd: float) -> Path:
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    path.write_text(
        f'{{"ts": "{ts}", "provider": "anthropic", "estimated_cost_usd": {usd}}}\n',
        encoding="utf-8",
    )
    return path


class TestDrain:
    def test_warns_when_max_usd_exceeds_the_per_day_default(self) -> None:
        from athenaeum.drain import per_day_limit_warning

        text = per_day_limit_warning(50.0, {})
        assert text is not None
        assert "$20.00 (the shipped default)" in text
        assert "ATHENAEUM_SPEND_MAX_USD_PER_DAY" in text
        assert "spend.max_usd_per_day" in text

    def test_warning_says_when_the_limit_was_set(self) -> None:
        from athenaeum.drain import per_day_limit_warning

        text = per_day_limit_warning(50.0, {"spend": {"max_usd_per_day": 30}})
        assert text is not None and "$30.00 (set by you)" in text

    @pytest.mark.parametrize(
        "config",
        [
            {"spend": {"max_usd_per_day": None}},
            {"spend": {"ledger_enabled": False}},
            {"spend": {"max_usd_per_day": 100}},
        ],
    )
    def test_no_warning_without_a_binding_per_day_limit(self, config) -> None:
        from athenaeum.drain import per_day_limit_warning

        assert per_day_limit_warning(50.0, config) is None

    def test_no_warning_when_max_usd_is_within_the_limit(self) -> None:
        from athenaeum.drain import per_day_limit_warning

        assert per_day_limit_warning(15.0, {}) is None

    def test_stop_note_names_the_limit_once_it_is_reached(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.drain import per_day_limit_stop_note

        ledger = tmp_path / "ledger.jsonl"
        assert per_day_limit_stop_note({}, ledger) is None
        _ledger_with_spend_today(ledger, 21.5)
        note = per_day_limit_stop_note({}, ledger)
        assert note is not None
        assert "per-day dollar limit stopped it" in note
        assert "$21.50" in note and "$20.00 (the shipped default)" in note

    def test_zero_progress_exit_message_names_the_per_day_limit(
        self, open_test_store, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from athenaeum import drain

        ledger = _ledger_with_spend_today(tmp_path / "ledger.jsonl", 25.0)
        # A knowledge root of its own: the cache directory (``tmp_path``) may not share a
        # directory with the store the stop note looks the in-flight reservations up in.
        kr = tmp_path / "knowledge"
        with caplog.at_level(logging.ERROR, logger="athenaeum.drain"):
            ks = open_test_store(kr)
            rc = drain.run_drain(
                store=ks,
                raw_store=ks,
                wiki_store=ks,
                max_usd=1000.0,
                max_files=None,
                config={},
                ledger_path=ledger,
                backlog_fn=lambda _root: 5,
                run_fn=lambda **_kw: 0,
            )
        assert rc == 1
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "ZERO progress" in text
        assert "per-day dollar limit stopped it" in text

    def test_zero_progress_exit_keeps_the_old_hint_without_a_binding_limit(
        self, open_test_store, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from athenaeum import drain

        with caplog.at_level(logging.ERROR, logger="athenaeum.drain"):
            ks = open_test_store(tmp_path / "knowledge")
            rc = drain.run_drain(
                store=ks,
                raw_store=ks,
                wiki_store=ks,
                max_usd=1000.0,
                max_files=None,
                config={},
                ledger_path=tmp_path / "ledger.jsonl",
                backlog_fn=lambda _root: 5,
                run_fn=lambda **_kw: 0,
            )
        assert rc == 1
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "Inspect wiki/_deferred_work.md" in text
        assert "per-day" not in text


class TestProviderQualifier:
    def test_non_metered_global_provider_keeps_the_value_and_adds_a_qualifier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER")
        config = {"llm": {"provider": "claude-cli"}}
        detail = doctor.check_spend_limits(config).detail
        qualifier = (
            "applies to metered API calls, which this configuration makes only "
            "for per-step overrides and drain"
        )
        assert f"per-run: $10.00 (default; {qualifier})" in detail
        assert f"per-day: $20.00 (default; {qualifier})" in detail
        assert "not applicable" not in detail
        (tmp_path / "athenaeum.yaml").write_text(
            "llm:\n  provider: claude-cli\n", encoding="utf-8"
        )
        (tmp_path / "wiki").mkdir(exist_ok=True)
        (tmp_path / "raw").mkdir(exist_ok=True)
        out = format_status(status(store))
        assert f"Spend limit, per run: $10.00 (default; {qualifier})" in out
        assert "not applicable" not in out

    def test_per_step_override_to_the_metered_api_is_still_enforced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Why the display must not say the limit does not apply."""
        monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER")
        config = {"llm": {"provider": "claude-cli", "providers": {"audit": "api"}}}
        assert "not applicable" not in doctor.check_spend_limits(config).detail
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None and reason.startswith("per-run")

    def test_metered_provider_still_shows_the_limits(self) -> None:
        result = doctor.check_spend_limits({"llm": {"provider": "api"}})
        assert "per-run: $10.00 (default)" in result.detail


_RUN_ENV = "ATHENAEUM_SPEND_MAX_USD_PER_RUN"
_DAY_ENV = "ATHENAEUM_SPEND_MAX_USD_PER_DAY"


class TestHintFollowsTheSource:
    def test_env_sourced_per_run_limit_names_the_variable_not_the_yaml_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_RUN_ENV, "1")
        config = {"spend": {"max_usd_per_run": 50}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None
        assert "$25.00/$1.00" in reason
        assert f"comes from {_RUN_ENV}" in reason
        assert "overrides `spend.max_usd_per_run`" in reason
        assert "raise it with `spend.max_usd_per_run`" not in reason

    def test_env_sourced_per_day_limit_names_the_variable_not_the_yaml_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_DAY_ENV, "1")
        config = {"spend": {"max_usd_per_run": None, "max_usd_per_day": 50}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None and reason.startswith("per-day")
        assert f"comes from {_DAY_ENV}" in reason
        assert "overrides `spend.max_usd_per_day`" in reason
        assert "raise it with `spend.max_usd_per_day`" not in reason

    def test_config_sourced_limit_names_the_yaml_key_first(self) -> None:
        config = {"spend": {"max_usd_per_run": 1}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None
        assert "raise it with `spend.max_usd_per_run` in athenaeum.yaml" in reason
        assert _RUN_ENV in reason and "comes from" not in reason

    def test_drain_budget_stop_says_it_is_the_drains_budget(self) -> None:
        from athenaeum import run_overrides

        with run_overrides.applied(
            run_overrides.RunOverrides(
                spend_max_usd_per_run=1.5, spend_drain_budget=True
            )
        ):
            reason = spend.ceiling_tripped(_usage(5), provider="api", config={})
        assert reason is not None
        assert "drain's own budget" in reason
        assert "--max-usd" in reason
        assert "spend.max_usd_per_run" not in reason

    def test_a_caller_override_that_is_not_the_drain_is_named_as_the_callers(
        self,
    ) -> None:
        from athenaeum import run_overrides

        with run_overrides.applied(
            run_overrides.RunOverrides(spend_max_usd_per_run=1.5)
        ):
            reason = spend.ceiling_tripped(_usage(5), provider="api", config={})
        assert reason is not None
        assert "passed to this run by its caller" in reason
        assert "drain's own budget" not in reason

    def test_drain_marks_its_windows_without_touching_the_environment(
        self, open_test_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        from athenaeum import drain

        monkeypatch.delenv(_RUN_ENV, raising=False)
        before = dict(os.environ)
        seen: list[tuple[object, object]] = []
        backlog = iter([5, 5, 0, 0])

        def run_fn(**kw: object) -> int:
            seen.append(
                (kw.get("spend_drain_budget"), kw.get("spend_max_usd_per_run_override"))
            )
            return 0

        ks = open_test_store(tmp_path / "knowledge")
        drain.run_drain(
            store=ks,
            raw_store=ks,
            wiki_store=ks,
            max_usd=7.0,
            max_files=None,
            config={},
            ledger_path=tmp_path / "ledger.jsonl",
            backlog_fn=lambda _root: next(backlog),
            run_fn=run_fn,
        )
        assert seen and seen[0][0] is True and seen[0][1] is not None
        assert dict(os.environ) == before


class TestWarnOncePerLedger:
    def test_undecodable_ledger_warns_once_per_process_per_path(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(spend, "_undecodable_ledgers_warned", set())
        ledger = tmp_path / "spend.jsonl"
        ledger.write_bytes(b"\xff\xfe\n")
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            for _ in range(200):
                spend.ceiling_tripped(
                    _usage(0.1), provider="api", config={}, ledger_path=ledger
                )
        warnings = [r for r in caplog.records if "not valid UTF-8" in r.getMessage()]
        assert len(warnings) == 1
        other = tmp_path / "other.jsonl"
        other.write_bytes(b"\xff\n")
        with caplog.at_level(logging.WARNING, logger="athenaeum.spend"):
            spend.read_ledger(other)
        warnings = [r for r in caplog.records if "not valid UTF-8" in r.getMessage()]
        assert len(warnings) == 2


class TestNonFiniteValues:
    @pytest.mark.parametrize("word", ["inf", "Infinity", "1e999", "-inf", "nan"])
    def test_env_non_finite_is_malformed_and_falls_through(
        self, monkeypatch: pytest.MonkeyPatch, word: str
    ) -> None:
        monkeypatch.setenv(_RUN_ENV, word)
        monkeypatch.setenv(_DAY_ENV, word)
        assert resolve_spend_max_usd_per_run({}) == 10.0
        assert resolve_spend_max_usd_per_day({}) == 20.0
        config = {"spend": {"max_usd_per_run": 6, "max_usd_per_day": 8}}
        assert resolve_spend_max_usd_per_run(config) == 6.0
        assert resolve_spend_max_usd_per_day(config) == 8.0
        assert spend_usd_per_run_limit({}).is_default

    @pytest.mark.parametrize("text", [".inf", "-.inf", ".nan", "1e999"])
    def test_yaml_non_finite_falls_to_the_default_not_to_no_limit(
        self, tmp_path: Path, text: str
    ) -> None:
        (tmp_path / "athenaeum.yaml").write_text(
            f"spend:\n  max_usd_per_run: {text}\n  max_usd_per_day: {text}\n",
            encoding="utf-8",
        )
        config = load_config(tmp_path)
        assert resolve_spend_max_usd_per_run(config) == 10.0
        assert resolve_spend_max_usd_per_day(config) == 20.0

    def test_documented_spellings_still_disable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_RUN_ENV, "null")
        assert resolve_spend_max_usd_per_run({}) is None
        assert resolve_spend_max_usd_per_day({"spend": {"max_usd_per_day": None}}) is None


class TestDrainStopNoteGuard:
    def test_garbage_ledger_cost_does_not_make_run_drain_raise(
        self, open_test_store, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from datetime import datetime, timezone

        from athenaeum import drain

        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        ledger = tmp_path / "ledger.jsonl"
        ledger.write_text(
            f'{{"ts": "{ts}", "provider": "anthropic", "estimated_cost_usd": "abc"}}\n',
            encoding="utf-8",
        )
        with caplog.at_level(logging.ERROR, logger="athenaeum.drain"):
            ks = open_test_store(tmp_path / "knowledge")
            rc = drain.run_drain(
                store=ks,
                raw_store=ks,
                wiki_store=ks,
                max_usd=1000.0,
                max_files=None,
                config={},
                ledger_path=ledger,
                backlog_fn=lambda _root: 5,
                run_fn=lambda **_kw: 0,
            )
        assert rc == 1
        assert "Inspect wiki/_deferred_work.md" in " ".join(
            r.getMessage() for r in caplog.records
        )
