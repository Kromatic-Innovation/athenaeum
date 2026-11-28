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
    load_config,
    resolve_spend_max_usd_per_day,
    resolve_spend_max_usd_per_run,
    spend_usd_per_day_limit,
    spend_usd_per_run_limit,
    write_default_config,
)
from athenaeum.models import TokenUsage
from athenaeum.status import format_status, status

_ENV = ("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "ATHENAEUM_SPEND_MAX_USD_PER_DAY")


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (*_ENV, "ATHENAEUM_SPEND_LEDGER_ENABLED"):
        monkeypatch.delenv(var, raising=False)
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

    @pytest.mark.parametrize("word", ["none", "None", " NONE "])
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

    def test_explicit_limit_message_does_not_claim_default(self) -> None:
        config = {"spend": {"max_usd_per_run": 1}}
        reason = spend.ceiling_tripped(_usage(5), provider="api", config=config)
        assert reason is not None and "default" not in reason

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

    def test_status_shows_the_limits(self, tmp_path: Path) -> None:
        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        out = format_status(status(tmp_path))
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
