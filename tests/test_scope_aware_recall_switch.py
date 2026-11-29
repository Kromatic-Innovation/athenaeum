# SPDX-License-Identifier: Apache-2.0
"""The ``librarian.scope_aware_recall_enabled`` switch, both values (athenaeum#3396).

``tests/test_scope_resolution.py`` covers the resolver and a few env-driven
recall cases. This module names the switch itself and pins, on one fixture
corpus with pages in two scopes plus one unscoped page:

1. switch off: a recall that passes a scope returns exactly what a recall
   without one returns;
2. switch on: pages whose scope does not contain the query scope are excluded,
   and a universal page yields to a more specific in-scope one;
3. no scope passed: unchanged whichever way the switch is set;
4. an unknown scope: documented behaviour is "no page's scope contains it", so
   every scoped page drops and only universal pages remain.

It also pins the resolution order of the switch (env > yaml > default off).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.config import resolve_scope_aware_recall_enabled
from athenaeum.mcp_server import recall_search

_ENV = "ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED"
_ON = {"librarian": {"scope_aware_recall_enabled": True}}
_OFF = {"librarian": {"scope_aware_recall_enabled": False}}

_ACME = "Acme widget rule"
_BETA = "Beta widget rule"
_UNIVERSAL = "Universal widget rule"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)


def _wiki(tmp_path: Path, *, universal: bool = True) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "acme.md").write_text(
        f"---\nname: {_ACME}\nclaimed_scope: acme\n---\n\nwidget rule for the acme org\n"
    )
    (wiki / "beta.md").write_text(
        f"---\nname: {_BETA}\nclaimed_scope: beta\n---\n\nwidget rule for the beta org\n"
    )
    if universal:
        (wiki / "universal.md").write_text(
            f"---\nname: {_UNIVERSAL}\n---\n\nwidget rule that applies everywhere\n"
        )
    return wiki


def _recall(wiki: Path, config: dict | None, scope: str | None) -> str:
    return recall_search(wiki, "widget rule", top_k=10, config=config, claimed_scope=scope)


class TestSwitchResolution:
    def test_default_is_off(self) -> None:
        assert resolve_scope_aware_recall_enabled(None) is False
        assert resolve_scope_aware_recall_enabled({}) is False

    def test_yaml_values(self) -> None:
        assert resolve_scope_aware_recall_enabled(_ON) is True
        assert resolve_scope_aware_recall_enabled(_OFF) is False

    def test_env_beats_yaml_both_ways(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(_ENV, "off")
        assert resolve_scope_aware_recall_enabled(_ON) is False
        monkeypatch.setenv(_ENV, "YES")
        assert resolve_scope_aware_recall_enabled(_OFF) is True


class TestSwitchOff:
    @pytest.mark.parametrize("config", [None, {}, _OFF], ids=["none", "empty", "yaml-false"])
    def test_scoped_equals_unscoped(self, tmp_path: Path, config: dict | None) -> None:
        wiki = _wiki(tmp_path)
        unscoped = _recall(wiki, config, None)
        for scope in ("acme", "beta", "nowhere"):
            assert _recall(wiki, config, scope) == unscoped
        for name in (_ACME, _BETA, _UNIVERSAL):
            assert name in unscoped

    def test_env_off_overrides_yaml_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_ENV, "0")
        wiki = _wiki(tmp_path)
        assert _recall(wiki, _ON, "acme") == _recall(wiki, _ON, None)


class TestSwitchOn:
    def test_out_of_scope_excluded_and_general_yields_to_specific(self, tmp_path: Path) -> None:
        # Beta is out of scope (excluded). The unscoped page is universal, so
        # it is in scope, but the acme page is strictly more specific and
        # resolve_most_specific keeps only minimal elements.
        wiki = _wiki(tmp_path)
        result = _recall(wiki, _ON, "acme")
        assert _ACME in result
        assert _BETA not in result
        assert _UNIVERSAL not in result
        assert "Found 1 matching pages" in result

    def test_other_scope_selects_other_page(self, tmp_path: Path) -> None:
        wiki = _wiki(tmp_path)
        result = _recall(wiki, _ON, "beta")
        assert _BETA in result
        assert _ACME not in result

    def test_env_on_overrides_yaml_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_ENV, "true")
        wiki = _wiki(tmp_path)
        result = _recall(wiki, _OFF, "acme")
        assert _BETA not in result
        assert _ACME in result

    def test_child_scope_query_keeps_ancestor_claim(self, tmp_path: Path) -> None:
        # A claim whose scope CONTAINS the query scope applies; the query
        # "acme/eng" sits inside "acme", so the acme page is in scope.
        wiki = _wiki(tmp_path)
        result = _recall(wiki, _ON, "acme/eng")
        assert _ACME in result
        assert _BETA not in result


class TestNoScope:
    def test_switch_value_does_not_change_unscoped_recall(self, tmp_path: Path) -> None:
        wiki = _wiki(tmp_path)
        off = _recall(wiki, _OFF, None)
        on = _recall(wiki, _ON, None)
        assert on == off
        for name in (_ACME, _BETA, _UNIVERSAL):
            assert name in on


class TestUnknownScope:
    def test_switch_on_drops_every_scoped_page_keeps_universal(self, tmp_path: Path) -> None:
        wiki = _wiki(tmp_path)
        result = _recall(wiki, _ON, "nowhere")
        assert _UNIVERSAL in result
        assert _ACME not in result
        assert _BETA not in result

    def test_switch_on_without_universal_page_is_the_no_match_message(
        self, tmp_path: Path
    ) -> None:
        wiki = _wiki(tmp_path, universal=False)
        result = _recall(wiki, _ON, "nowhere")
        assert result.startswith("No wiki pages matched query")

    def test_switch_off_unknown_scope_is_ignored(self, tmp_path: Path) -> None:
        wiki = _wiki(tmp_path, universal=False)
        result = _recall(wiki, _OFF, "nowhere")
        assert _ACME in result
        assert _BETA in result
