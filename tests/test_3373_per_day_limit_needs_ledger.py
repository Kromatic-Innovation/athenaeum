"""A per-day spending limit set while the spend ledger is off is refused at load (athenaeum#3373).

Pins: each per-day key set explicitly (yaml, and environment) with the ledger off
fails ``load_config`` with a message naming both keys; the ledger off with no
per-day key loads; the ledger on is unchanged; a default or a ``null`` per-day
limit is not refused; ``doctor`` reports the refusal as a failure and the
skipped default as a notice.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import doctor
from athenaeum.config_core import StorageConfigError
from athenaeum.spend_settings import spend_usd_per_day_limit
from athenaeum.storage import facade_for, load_config

_ENV = (
    "ATHENAEUM_SPEND_LEDGER_ENABLED",
    "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
    "ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY",
    "ATHENAEUM_SPEND_MAX_PCT_PER_DAY",
    "ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT",
)

#: One case per per-day key: the ``spend`` block that sets it, and the key the
#: message must name.
PER_DAY_CASES = [
    pytest.param({"max_usd_per_day": 5.0}, "spend.max_usd_per_day", id="usd"),
    pytest.param({"max_tokens_per_day": 100000}, "spend.max_tokens_per_day", id="tokens"),
    pytest.param(
        {"max_pct_per_day": 25, "weekly_token_limit": 1000000},
        "spend.max_pct_per_day",
        id="pct-of-weekly",
    ),
]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _ENV:
        monkeypatch.delenv(var, raising=False)


def _write(root: Path, spend: dict[str, Any]) -> Path:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump({"spend": spend}), encoding="utf-8")
    return root


class TestExplicitPerDayLimitWithLedgerOff:
    @pytest.mark.parametrize(("limit", "key"), PER_DAY_CASES)
    def test_load_fails_naming_both_keys(self, tmp_path: Path, limit: dict, key: str) -> None:
        _write(tmp_path, {**limit, "ledger_enabled": False})
        with pytest.raises(StorageConfigError) as excinfo:
            load_config(tmp_path)
        message = str(excinfo.value)
        assert key in message
        assert "spend.ledger_enabled" in message

    @pytest.mark.parametrize(("limit", "key"), PER_DAY_CASES)
    def test_load_fails_when_the_ledger_is_off_by_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: dict, key: str
    ) -> None:
        _write(tmp_path, limit)
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER_ENABLED", "false")
        with pytest.raises(StorageConfigError, match=key.replace(".", r"\.")):
            load_config(tmp_path)

    @pytest.mark.parametrize(
        ("var", "value", "key"),
        [
            ("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "5", "spend.max_usd_per_day"),
            ("ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY", "100000", "spend.max_tokens_per_day"),
        ],
    )
    def test_a_per_day_environment_limit_counts_as_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str, value: str, key: str
    ) -> None:
        _write(tmp_path, {"ledger_enabled": False})
        monkeypatch.setenv(var, value)
        with pytest.raises(StorageConfigError, match=key.replace(".", r"\.")):
            load_config(tmp_path)


class TestOtherConfigurationsLoad:
    def test_ledger_off_and_no_per_day_key_loads(self, tmp_path: Path) -> None:
        _write(tmp_path, {"ledger_enabled": False})
        config = load_config(tmp_path)
        assert config["spend"]["ledger_enabled"] is False
        # The per-day DEFAULT is skipped, not refused.
        assert spend_usd_per_day_limit(config).value is None

    def test_per_run_limits_do_not_need_the_ledger(self, tmp_path: Path) -> None:
        _write(tmp_path, {"ledger_enabled": False, "max_usd_per_run": 3, "max_tokens_per_run": 9})
        load_config(tmp_path)

    @pytest.mark.parametrize("raw", [None, 0, "none"])
    def test_a_per_day_key_that_sets_no_limit_loads(self, tmp_path: Path, raw: Any) -> None:
        _write(tmp_path, {"ledger_enabled": False, "max_usd_per_day": raw})
        load_config(tmp_path)

    @pytest.mark.parametrize("only", [{"max_pct_per_day": 25}, {"weekly_token_limit": 7}])
    def test_half_of_the_weekly_pair_limits_nothing_so_loads(
        self, tmp_path: Path, only: dict
    ) -> None:
        _write(tmp_path, {"ledger_enabled": False, **only})
        load_config(tmp_path)

    @pytest.mark.parametrize(("limit", "key"), PER_DAY_CASES)
    def test_ledger_on_is_unchanged(self, tmp_path: Path, limit: dict, key: str) -> None:
        _write(tmp_path, {**limit, "ledger_enabled": True})
        assert load_config(tmp_path)["spend"] == {**limit, "ledger_enabled": True}

    @pytest.mark.parametrize(("limit", "key"), PER_DAY_CASES)
    def test_ledger_default_on_is_unchanged(self, tmp_path: Path, limit: dict, key: str) -> None:
        _write(tmp_path, limit)
        load_config(tmp_path)

    def test_no_config_file_loads(self, tmp_path: Path) -> None:
        load_config(tmp_path)


class TestDoctor:
    @pytest.mark.parametrize(("limit", "key"), PER_DAY_CASES)
    def test_explicit_limit_with_ledger_off_is_an_error(
        self, tmp_path: Path, limit: dict, key: str
    ) -> None:
        _write(tmp_path, {**limit, "ledger_enabled": False})
        config = load_config(tmp_path, enforce_spend_ledger=False)
        result = doctor.check_spend_limits(config)
        assert result.status == "fail"
        assert key in result.detail and "spend.ledger_enabled" in result.detail
        assert result.fix

    def test_default_only_with_ledger_off_is_a_skipped_notice(self, tmp_path: Path) -> None:
        _write(tmp_path, {"ledger_enabled": False})
        result = doctor.check_spend_limits(load_config(tmp_path))
        assert result.status == "ok"
        assert "default skipped: the spend ledger is off" in result.detail

    @pytest.mark.usefixtures("cron_host")
    def test_run_checks_reports_instead_of_stopping(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        _write(tmp_path, {"max_usd_per_day": 5, "ledger_enabled": False})
        results = doctor.run_checks(
            facade_for(tmp_path, {}),
            # Machine-local folders (the cache, the home holding the scheduler's timer
            # files) may not sit inside a store location, so they are beside the root.
            cache_dir=tmp_path_factory.mktemp("doctor-cache"),
            claude_config_dir=tmp_path_factory.mktemp("doctor-claude"),
            fetch=lambda: None,
            home=tmp_path_factory.mktemp("doctor-home"),
        )
        by_name = {r.name: r for r in results}
        assert by_name["spend_limits"].status == "fail"
