# SPDX-License-Identifier: Apache-2.0
"""Scope-aware recall and its usage counter are removed (athenaeum#3742).

What has to keep working after the removal:

1. a configuration that still sets ``librarian.scope_aware_recall_enabled``
   loads (its removed-key notice expired in 0.36.0, two minors after 0.34.0,
   CONTRIBUTING.md "Removed-key notices expire"), and the environment that
   still sets its override gets a removed-variable notice;
2. ``recall`` returns every matching page whatever ``claimed_scope`` the pages
   carry, the same with the default configuration as with a stale config or
   environment that turns the old switch on; and ``recall_search`` no longer
   accepts a ``claimed_scope`` argument;
3. a push-ledger row written while the counter existed, carrying
   ``claimed_scope_passed``, is still read without error and still passes the
   key through ``tail``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from athenaeum import push_metrics
from athenaeum.config_core import (
    find_removed_config_keys,
    find_removed_env_vars,
    find_unknown_config_keys,
    parse_config,
)
from athenaeum.doctor import check_removed_config_keys
from athenaeum.recall_service import recall_search

_ENV = "ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED"

_ACME = "Acme widget rule"
_BETA = "Beta widget rule"
_UNIVERSAL = "Universal widget rule"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)


class TestStaleConfigStillLoads:
    def test_yaml_setting_the_key_still_loads(self, tmp_path: Path) -> None:
        text = "librarian:\n  scope_aware_recall_enabled: true\n"
        config = parse_config(text, tmp_path)
        assert config["librarian"]["scope_aware_recall_enabled"] is True
        assert find_removed_config_keys(config) == []

    def test_yaml_setting_the_key_loads_silently(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # ``librarian`` is a known section, so the top-level unknown-key check
        # stays quiet too: no surface warns about the expired key any more.
        text = "librarian:\n  scope_aware_recall_enabled: true\n"
        with caplog.at_level(logging.DEBUG, logger="athenaeum"):
            config = parse_config(text, tmp_path)
        assert find_unknown_config_keys(config) == []
        assert "scope_aware_recall_enabled" not in caplog.text
        result = check_removed_config_keys(config)
        assert result.status == "ok", result.detail

    def test_env_override_is_reported_as_removed(self) -> None:
        names = [name for name, _ in find_removed_env_vars({_ENV: "true"})]
        assert names == [_ENV]


def _wiki(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "acme.md").write_text(
        f"---\nname: {_ACME}\nclaimed_scope: acme\n---\n\nwidget rule for the acme org\n"
    )
    (wiki / "beta.md").write_text(
        f"---\nname: {_BETA}\nclaimed_scope: beta\n---\n\nwidget rule for the beta org\n"
    )
    (wiki / "universal.md").write_text(
        f"---\nname: {_UNIVERSAL}\n---\n\nwidget rule that applies everywhere\n"
    )
    return wiki


class TestRecallIsNotScopeFiltered:
    def test_default_config_returns_every_scoped_page(self, tmp_path: Path, store) -> None:
        _wiki(tmp_path)
        result = recall_search(store, "widget rule", top_k=10, config=None)
        for name in (_ACME, _BETA, _UNIVERSAL):
            assert name in result
        assert "Found 3 matching pages" in result

    def test_stale_switch_does_not_change_results(
        self, tmp_path: Path, store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wiki(tmp_path)
        default = recall_search(store, "widget rule", top_k=10, config=None)
        stale = {"librarian": {"scope_aware_recall_enabled": True}}
        assert recall_search(store, "widget rule", top_k=10, config=stale) == default
        monkeypatch.setenv(_ENV, "true")
        assert recall_search(store, "widget rule", top_k=10, config=None) == default

    def test_claimed_scope_argument_is_gone(self, tmp_path: Path, store) -> None:
        _wiki(tmp_path)
        with pytest.raises(TypeError):
            recall_search(  # type: ignore[call-arg]
                store, "widget rule", top_k=10, claimed_scope="acme"
            )


class TestOldLedgerRowsStillRead:
    def _ledger(self, tmp_path: Path) -> Path:
        cache = tmp_path / "cache"
        path = push_metrics.push_records_path(cache)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {
                "v": push_metrics.SCHEMA_VERSION,
                "session_id": "s-old",
                "ts": "2026-12-05T10:00:00+00:00",
                "query_hash": "abc123",
                "backend": "fts5",
                "items": [],
                "pushed_count": 0,
                "token_cost": 0,
                "token_cost_estimated": True,
                "claimed_scope_passed": False,
            },
            {
                "v": push_metrics.SCHEMA_VERSION,
                "session_id": "s-new",
                "ts": "2026-12-07T10:00:00+00:00",
                "query_hash": "def456",
                "backend": "fts5",
                "items": [],
                "pushed_count": 0,
                "token_cost": 0,
                "token_cost_estimated": True,
            },
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return cache

    def test_rows_carrying_the_field_are_read(self, tmp_path: Path) -> None:
        rows = push_metrics.read_push_records(self._ledger(tmp_path))
        assert [r["session_id"] for r in rows] == ["s-old", "s-new"]
        assert rows[0]["claimed_scope_passed"] is False

    def test_tail_passes_the_field_through_only_when_present(self, tmp_path: Path) -> None:
        shaped = [
            r
            for r in push_metrics.tail_records(cache_dir=self._ledger(tmp_path))
            if r["record_type"] == "push"
        ]
        assert [r["session_id"] for r in shaped] == ["s-old", "s-new"]
        assert shaped[0]["claimed_scope_passed"] is False
        assert "claimed_scope_passed" not in shaped[1]

    def test_new_records_never_write_the_field(self) -> None:
        record = push_metrics.build_push_record(
            session_id="s", query="q", backend="fts5", hits=[]
        )
        assert "claimed_scope_passed" not in record.to_dict()
