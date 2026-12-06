# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#3739: the push ledger records, as a yes/no flag only,
whether an MCP ``recall`` call passed a ``claimed_scope``.

Pins:

- a recall with a scope writes ``claimed_scope_passed: true``; one without
  writes ``false``; the counter-example ``claimed_scope=""`` writes ``false``;
- the scope value itself never reaches the ledger;
- hook and sidecar rows carry no key, and a row written before the field
  existed is counted as unknown, never as false;
- recall output is unchanged by the instrumentation, with the scope-aware
  switch on or off, and a failing ledger write never fails recall;
- ``athenaeum push-metrics scope-passed`` reports the counts and share.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import push_metrics
from athenaeum.mcp_server import recall_search

_SCOPE_ENV = "ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED"
_ON = {"librarian": {"scope_aware_recall_enabled": True}}
_OFF = {"librarian": {"scope_aware_recall_enabled": False}}
_SCOPE = "zz-orchard-coop"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_SCOPE_ENV, raising=False)
    monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-scope-3739")


@pytest.fixture()
def wiki(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "orchard.md").write_text(
        f"---\nname: Orchard widget rule\nclaimed_scope: {_SCOPE}\n---\n\n"
        "widget rule for the orchard coop\n"
    )
    (root / "general.md").write_text(
        "---\nname: General widget rule\n---\n\nwidget rule that applies everywhere\n"
    )
    return root


@pytest.fixture()
def cache(tmp_path: Path) -> Path:
    path = tmp_path / "cache"
    path.mkdir()
    return path


def _recall(wiki: Path, cache: Path, scope: str | None, config: dict | None = None) -> str:
    return recall_search(
        wiki, "widget rule", top_k=10, cache_dir=cache, config=config, claimed_scope=scope
    )


def _rows(cache: Path) -> list[dict[str, Any]]:
    return push_metrics.read_push_records(cache)


class TestMcpRecallWritesTheFlag:
    def test_recall_with_scope_writes_true(self, wiki: Path, cache: Path) -> None:
        _recall(wiki, cache, _SCOPE)
        (row,) = _rows(cache)
        assert row["claimed_scope_passed"] is True
        assert "source" not in row

    def test_recall_without_scope_writes_false(self, wiki: Path, cache: Path) -> None:
        _recall(wiki, cache, None)
        (row,) = _rows(cache)
        assert row["claimed_scope_passed"] is False

    def test_empty_string_scope_writes_false_not_true(self, wiki: Path, cache: Path) -> None:
        # The counter-example: "" is not None, but it names no scope.
        _recall(wiki, cache, "")
        (row,) = _rows(cache)
        assert row["claimed_scope_passed"] is False

    def test_whitespace_only_scope_writes_false(self, wiki: Path, cache: Path) -> None:
        _recall(wiki, cache, "   ")
        (row,) = _rows(cache)
        assert row["claimed_scope_passed"] is False

    @pytest.mark.parametrize("config", [None, _ON], ids=["switch-off", "switch-on"])
    def test_scope_value_is_never_written(
        self, wiki: Path, cache: Path, config: dict | None
    ) -> None:
        _recall(wiki, cache, _SCOPE, config)
        raw = push_metrics.push_records_path(cache).read_text()
        assert _SCOPE not in raw
        (row,) = _rows(cache)
        assert row["claimed_scope_passed"] is True


class TestOtherWritersOmitTheKey:
    def test_hook_row_has_no_key(self, cache: Path) -> None:
        assert push_metrics.record_hook_push("sess-hook", ["abc12345"], cache_dir=cache)
        (row,) = _rows(cache)
        assert row["source"] == push_metrics.SOURCE_HOOK
        assert "claimed_scope_passed" not in row

    def test_sidecar_row_has_no_key(self, cache: Path) -> None:
        from athenaeum.context import build_context_for_turn

        conn = sqlite3.connect(cache / "wiki-index.db")
        conn.execute(
            "CREATE VIRTUAL TABLE wiki USING fts5(filename, name, tags, aliases, "
            "description, audience UNINDEXED, type UNINDEXED, "
            'tokenize="porter unicode61")'
        )
        conn.execute(
            "INSERT INTO wiki VALUES ('aaaa1111-zebrafish.md', 'Zebrafish Migration', "
            "'zebrafish', '', 'zebrafish notes', '|__access_open__|', 'reference')"
        )
        conn.commit()
        conn.close()
        build_context_for_turn(
            "summarise the zebrafish migration notes",
            "sess-sidecar",
            cache_dir=cache,
            search_backend="fts5",
        )
        rows = _rows(cache)
        assert rows, "the sidecar push should have written a row"
        for row in rows:
            assert row.get("source") == "sidecar"
            assert "claimed_scope_passed" not in row

    def test_default_record_omits_key(self) -> None:
        record = push_metrics.build_push_record(
            session_id="s", query="q", backend="keyword", hits=[("a.md", {}, 5)]
        )
        assert "claimed_scope_passed" not in record.to_dict()

    def test_tail_shape_carries_key_only_when_present(self) -> None:
        base = {"session_id": "s", "ts": "2026-12-01T00:00:00Z", "items": []}
        assert "claimed_scope_passed" not in push_metrics._shape_tail_push_record(base)
        shaped = push_metrics._shape_tail_push_record({**base, "claimed_scope_passed": False})
        assert shaped["claimed_scope_passed"] is False


class TestRecallBehaviourUnchanged:
    @pytest.mark.parametrize("config", [None, _OFF, _ON], ids=["none", "off", "on"])
    @pytest.mark.parametrize("scope", [None, "", _SCOPE], ids=["none", "empty", "scoped"])
    def test_output_matches_with_instrumentation_off(
        self,
        wiki: Path,
        cache: Path,
        monkeypatch: pytest.MonkeyPatch,
        config: dict | None,
        scope: str | None,
    ) -> None:
        with_ledger = _recall(wiki, cache, scope, config)
        monkeypatch.setenv("ATHENAEUM_PUSH_METRICS_ENABLED", "0")
        without_ledger = _recall(wiki, cache, scope, config)
        assert with_ledger == without_ledger

    def test_switch_on_still_narrows(self, wiki: Path, cache: Path) -> None:
        out = _recall(wiki, cache, _SCOPE, _ON)
        assert "Orchard widget rule" in out

    def test_ledger_failure_never_fails_recall(
        self, wiki: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expected = _recall(wiki, cache, _SCOPE)

        def _boom(*_a: object, **_k: object) -> push_metrics.PushRecord:
            raise RuntimeError("ledger down")

        monkeypatch.setattr(push_metrics, "build_push_record", _boom)
        assert _recall(wiki, cache, _SCOPE) == expected


class TestClaimedScopeWasPassed:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, False), ("", False), ("  ", False), (_SCOPE, True), (3, False)],
    )
    def test_values(self, value: object, expected: bool) -> None:
        assert push_metrics.claimed_scope_was_passed(value) is expected


def _row(ts: str, **extra: Any) -> dict[str, Any]:
    return {"v": 1, "session_id": "s", "ts": ts, "items": [{"id": "x"}], **extra}


class TestSummary:
    def test_counts_true_false_unknown_and_excludes_other_writers(self) -> None:
        rows = [
            _row("2026-12-01T00:00:00Z", claimed_scope_passed=True),
            _row("2026-12-01T00:00:01Z", claimed_scope_passed=False),
            _row("2026-12-01T00:00:02Z", claimed_scope_passed=False),
            _row("2026-12-01T00:00:03Z"),  # written before the field: unknown
            _row("2026-12-01T00:00:04Z", source="hook"),
            _row("2026-12-01T00:00:05Z", source="sidecar"),
            _row("2026-12-01T00:00:06Z", skip_reason="budget"),
        ]
        summary = push_metrics.summarize_claimed_scope_passed(rows)
        assert summary.to_dict() == {
            "since": None,
            "recall_rows": 4,
            "claimed_scope_passed_true": 1,
            "claimed_scope_passed_false": 2,
            "claimed_scope_passed_unknown": 1,
            "share_passed": pytest.approx(1 / 3),
        }

    def test_unknown_rows_are_not_read_as_false(self) -> None:
        summary = push_metrics.summarize_claimed_scope_passed(
            [_row("2026-12-01T00:00:00Z"), _row("2026-12-01T00:00:01Z")]
        )
        assert summary.not_passed == 0
        assert summary.unknown == 2
        assert summary.share_passed is None

    def test_since_window(self) -> None:
        rows = [
            _row("2026-11-01T00:00:00Z", claimed_scope_passed=True),
            _row("2026-12-02T00:00:00Z", claimed_scope_passed=False),
            _row("not-a-time", claimed_scope_passed=True),
        ]
        since = datetime(2026, 12, 1, tzinfo=timezone.utc)
        summary = push_metrics.summarize_claimed_scope_passed(rows, since=since)
        assert (summary.recall_rows, summary.passed, summary.not_passed) == (1, 0, 1)


class TestCli:
    def _write(self, cache: Path, rows: list[dict[str, Any]]) -> None:
        path = push_metrics.push_records_path(cache)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_json(self, cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from athenaeum.cli import main

        self._write(
            cache,
            [
                _row("2026-12-01T00:00:00Z", claimed_scope_passed=True),
                _row("2026-12-01T00:00:01Z", claimed_scope_passed=False),
                _row("2026-12-01T00:00:02Z"),
                _row("2026-12-01T00:00:03Z", source="hook"),
            ],
        )
        rc = main(["push-metrics", "scope-passed", "--cache-dir", str(cache), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {
            "since": None,
            "recall_rows": 3,
            "claimed_scope_passed_true": 1,
            "claimed_scope_passed_false": 1,
            "claimed_scope_passed_unknown": 1,
            "share_passed": 0.5,
        }

    def test_text_and_empty_ledger(
        self, cache: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import main

        rc = main(["push-metrics", "scope-passed", "--cache-dir", str(cache), "--since", "7d"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "mcp recall rows: 0" in out
        assert "share passed (of known rows): n/a" in out
