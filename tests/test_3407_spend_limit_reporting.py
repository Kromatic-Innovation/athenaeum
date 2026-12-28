"""Spending-limit reporting faults (issue athenaeum#3407).

A typo in a limit is a ``doctor`` warning, the deferred-work manifest names the
real keys, ``status --json`` carries the limits as fields, and the drain stop
note counts in-flight batch reservations the way the limit check does.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, librarian, spend, spend_settings
from athenaeum.status import status


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
        "ATHENAEUM_SPEND_LEDGER_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "spend.jsonl"))


class TestDoctorWarnsOnUnusableValue:
    def test_letter_o_typo_warns_naming_key_and_value(self) -> None:
        result = doctor.check_spend_limits({"spend": {"max_usd_per_run": "1O"}})
        assert result.status == "warn"
        assert "spend.max_usd_per_run" in result.detail
        assert "'1O'" in result.detail

    def test_day_key_is_named_too(self) -> None:
        result = doctor.check_spend_limits({"spend": {"max_usd_per_day": "twenty"}})
        assert result.status == "warn"
        assert "spend.max_usd_per_day" in result.detail

    @pytest.mark.parametrize("raw", [0, -5, True, float("inf")])
    def test_non_positive_or_non_numeric_warns(self, raw) -> None:
        result = doctor.check_spend_limits({"spend": {"max_usd_per_run": raw}})
        assert result.status == "warn"

    @pytest.mark.parametrize("raw", [None, 5, 5.5, "5", "none", "NULL", " null "])
    def test_usable_values_stay_ok(self, raw) -> None:
        assert doctor.check_spend_limits({"spend": {"max_usd_per_run": raw}}).status == "ok"

    def test_absent_keys_stay_ok(self) -> None:
        assert doctor.check_spend_limits({}).status == "ok"


class TestManifestHeaderKeys:
    def test_header_names_the_resolvers_keys(self, tmp_path: Path, open_test_store) -> None:
        res = open_test_store.for_directory(tmp_path / "wiki")
        path = librarian._write_deferred_manifest(
            res.store, [], api_calls=0, budget=0, reason="spend-ceiling", location=res.location
        )
        text = path.read_text(encoding="utf-8")
        flat = " ".join(text.split())
        for key in (
            spend_settings.SPEND_KEY_MAX_USD_PER_RUN,
            spend_settings.SPEND_KEY_MAX_USD_PER_DAY,
            spend_settings.SPEND_KEY_MAX_TOKENS_PER_RUN,
            spend_settings.SPEND_KEY_MAX_TOKENS_PER_DAY,
        ):
            assert f"spend.{key}" in flat
        assert "librarian.spend_max" not in text
        assert spend_settings.SPEND_KEY_MAX_USD_PER_RUN == "max_usd_per_run"
        assert spend_settings.SPEND_KEY_MAX_USD_PER_DAY == "max_usd_per_day"
        # The resolvers keep the literal key (a generic parity test reads it
        # from their source), so pin the constants to the keys they read.
        assert spend_settings.resolve_spend_max_usd_per_run(
            {"spend": {spend_settings.SPEND_KEY_MAX_USD_PER_RUN: 7}}
        ) == 7
        assert spend_settings.resolve_spend_max_usd_per_day(
            {"spend": {spend_settings.SPEND_KEY_MAX_USD_PER_DAY: 7}}
        ) == 7
        assert spend_settings.resolve_spend_max_tokens_per_run(
            {"spend": {spend_settings.SPEND_KEY_MAX_TOKENS_PER_RUN: 7}}
        ) == 7
        assert spend_settings.resolve_spend_max_tokens_per_day(
            {"spend": {spend_settings.SPEND_KEY_MAX_TOKENS_PER_DAY: 7}}
        ) == 7


class TestStatusFields:
    def test_default_limits(self, tmp_path: Path) -> None:
        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        fields = json.loads(json.dumps(status(_store(tmp_path))))["spend_limit_fields"]
        assert fields["per_run"] == {"amount": 10.0, "source": "default", "is_default": True}
        assert fields["per_day"] == {"amount": 20.0, "source": "default", "is_default": True}

    def test_env_and_disabled_limits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "3")
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "none")
        fields = cfg_fields({})
        assert fields["per_run"] == {"amount": 3.0, "source": "environment", "is_default": False}
        assert fields["per_day"] == {"amount": None, "source": "none", "is_default": False}


def cfg_fields(config: dict) -> dict:
    from athenaeum.status import _spend_limit_fields

    return _spend_limit_fields(config)


class TestDrainStopNoteCountsReservations:
    def test_in_flight_reservations_alone_trigger_the_note(self, tmp_path: Path) -> None:
        from athenaeum.drain import per_day_limit_stop_note

        # The knowledge root sits beside, not around, the machine-local cache and ledger.
        (tmp_path / "kr" / "wiki").mkdir(parents=True)
        store = _store(tmp_path / "kr")
        ledger = tmp_path / "ledger.jsonl"
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        ledger.write_text(
            f'{{"ts": "{ts}", "provider": "anthropic", "estimated_cost_usd": 5.0}}\n',
            encoding="utf-8",
        )
        assert per_day_limit_stop_note({}, ledger, store) is None
        spend.record_reservation(
            store,
            batch_id="b1",
            knob="k",
            est_input_tokens=1,
            est_output_tokens=1,
            est_usd=16.0,
            cache_dir=None,
        )
        note = per_day_limit_stop_note({}, ledger, store)
        assert note is not None
        assert "per-day dollar limit stopped it" in note
        assert "$21.00 spent today" in note
        assert "$16.00 committed in flight" in note
        # Without the store the reservation is invisible (the old behaviour).
        assert per_day_limit_stop_note({}, ledger) is None
