# SPDX-License-Identifier: Apache-2.0
"""``calibration_summary`` answers over MCP: the tool hands its reader a store, not a path."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest


def test_the_tool_answers_with_the_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    (tmp_path / "athenaeum.yaml").write_text(
        "librarian:\n  reasoning_tier_auditing_enabled: true\n", encoding="utf-8"
    )
    (tmp_path / "wiki" / "_calibration.jsonl").write_text(
        json.dumps({"kind": "audit", "tier": "T1", "id": "a1"}) + "\n", encoding="utf-8"
    )
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    server = create_server(
        store=tmp_path / "raw", wiki_store=tmp_path / "wiki", cache_dir=tmp_path / "cache"
    )

    result = asyncio.run(server.call_tool("calibration_summary", {}))

    summary = json.loads(result.content[0].text)
    assert summary["T1"]["sampled"] == 1
    assert summary["T2"]["sampled"] == 0
