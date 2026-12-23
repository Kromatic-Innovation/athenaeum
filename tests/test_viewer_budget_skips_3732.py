# SPDX-License-Identifier: Apache-2.0
"""Hook budget skips are recorded per turn and exposed by the viewer
(issue athenaeum#3732): adapter timeout -> ledger row -> tail contract ->
``athenaeum viewer --json`` ``skips``."""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest

from athenaeum import _cmd_viewer, push_metrics
from athenaeum import context as context_mod
from athenaeum.push_metrics import PushRecord, tail_records


def _skip_rows(cache_dir: Path) -> list[dict]:
    return [
        r
        for r in push_metrics.read_skip_records(cache_dir)
        if r.get("skip_reason") == "budget"
    ]


def test_budget_skip_row_is_content_free(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    timer = context_mod.HookStepTimer()
    assert context_mod.record_budget_skip("s1", "user-prompt", timer, 2, cache_dir=cache_dir)
    (row,) = _skip_rows(cache_dir)
    assert row["pushed_count"] == 0
    assert row["items"] == []
    assert row["query_hash"] == ""
    assert row["skipped"]["step"] == "user-prompt"
    assert row["skipped"]["budget_ms"] == 2000
    assert isinstance(row["skipped"]["elapsed_ms"], int)


def test_budget_skip_not_written_without_session_or_when_recall_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    assert not context_mod.record_budget_skip("", "user-prompt", None, 1, cache_dir=cache_dir)
    monkeypatch.setattr(context_mod, "_recall_disabled", lambda _c: True)
    assert not context_mod.record_budget_skip("s1", "user-prompt", None, 1, cache_dir=cache_dir)
    assert _skip_rows(cache_dir) == []


def test_tail_passes_budget_skip_but_not_other_skips(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    context_mod.record_budget_skip("s1", "user-prompt", None, 3, cache_dir=cache_dir)
    context_mod.record_declared_skip("s1", cache_dir=cache_dir)
    recs = list(tail_records(cache_dir=cache_dir, session_id="s1"))
    assert [r["record_type"] for r in recs] == ["skip"]
    assert recs[0]["step"] == "user-prompt"
    assert recs[0]["budget_ms"] == 3000
    assert recs[0]["elapsed_ms"] == 0
    # Other readers still see a budget skip as a skip, never a push.
    assert push_metrics.read_push_records(cache_dir) == []


def test_skip_row_does_not_displace_last_turn(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    push_metrics.record_hook_push("s1", ["pg1"], cache_dir=cache_dir)
    context_mod.record_budget_skip("s1", "user-prompt", None, 1, cache_dir=cache_dir)
    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=cache_dir
    )
    assert payload["last_turn"]["present"] is True
    assert [p["id"] for p in payload["pushed_unbidden"]] == ["pg1"]
    assert len(payload["skips"]) == 1


def test_viewer_skips_empty_when_none(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    push_metrics.record_hook_push("s1", ["pg1"], cache_dir=cache_dir)
    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=cache_dir
    )
    assert payload["skips"] == []
    assert payload["schema_version"] == 1


def test_skipped_turn_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The adapter's timeout path writes the row; the tail passes it through;
    the viewer exposes it."""
    import athenaeum.claude_code_adapter as adapter

    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
    # The hook opens the configured knowledge root's store (athenaeum#3919).
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(tmp_path / "knowledge"))
    monkeypatch.setenv("ATHENAEUM_HOOK_BUDGET_SECONDS", "1")
    monkeypatch.setattr(context_mod, "build_context_for_turn", lambda *a, **k: time.sleep(5))
    payload_in = json.dumps(
        {"prompt": "a prompt long enough to pass the length gate", "session_id": "sess-skip"}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload_in))
    assert adapter.main() == 0

    (row,) = _skip_rows(cache_dir)
    assert row["session_id"] == "sess-skip"
    assert row["skipped"]["step"] == "user-prompt"
    assert row["skipped"]["budget_ms"] == 1000
    assert row["skipped"]["elapsed_ms"] >= 900
    assert "long enough" not in json.dumps(row)

    payload = _cmd_viewer.build_viewer_data(
        session_id="sess-skip", path=tmp_path / "knowledge", cache_dir=cache_dir
    )
    (skip,) = payload["skips"]
    assert skip["step"] == "user-prompt"
    assert skip["budget_ms"] == 1000
    assert skip["elapsed_ms"] >= 900
    assert skip["ts"] == row["ts"]
    assert payload["schema_version"] == 1


def test_pushrecord_skipped_roundtrip() -> None:
    rec = PushRecord(
        session_id="s",
        ts="2026-01-01T00:00:00Z",
        query_hash="",
        backend="",
        skip_reason="budget",
        skipped={"step": "x", "elapsed_ms": 1, "budget_ms": 2},
    )
    assert rec.to_dict()["skipped"] == {"step": "x", "elapsed_ms": 1, "budget_ms": 2}
    assert "skipped" not in PushRecord(
        session_id="s", ts="t", query_hash="", backend=""
    ).to_dict()
