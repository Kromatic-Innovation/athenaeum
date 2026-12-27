# SPDX-License-Identifier: Apache-2.0
"""Four tool descriptions, checked against the behaviour they describe (athenaeum#4368)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii
from athenaeum.decision_answers import preflight_merge
from athenaeum.merge_drop_guard import ACCEPT_LOSS_VERDICT
from athenaeum.storage import facade_for
from tests.store_support import scratch_store

pytest.importorskip("fastmcp")

from athenaeum.mcp_server import create_server

_MERGE_DECISIONS = ("approve", "reject", "attach-as-subpage", ACCEPT_LOSS_VERDICT)


def _root(tmp_path: Path) -> Path:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    return tmp_path


def _tools(server: Any) -> dict[str, Any]:
    async def _run() -> list[Any]:
        return await server.list_tools()

    return {t.name: t for t in asyncio.run(_run())}


def _text(tool: Any, param: str | None = None) -> str:
    """The served text of *tool* (or one parameter), with line breaks folded."""
    if param is None:
        return " ".join(tool.description.split())
    return " ".join(tool.parameters["properties"][param]["description"].split())


@pytest.mark.parametrize("name", ["resolve_merge", "review_audit_item", "resolve_question"])
def test_summary_line_agrees_with_the_apply_default(tmp_path: Path, name: str) -> None:
    tool = _tools(create_server(facade_for(_root(tmp_path))))[name]
    assert tool.parameters["properties"]["apply"]["default"] == "immediate"
    summary = tool.description.splitlines()[0]
    assert "at once by default" in summary
    assert "deferred apply" not in tool.description


def test_resolve_merge_names_every_accepted_decision(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool = _tools(create_server(facade_for(root)))["resolve_merge"]
    merges = root / "wiki" / "_pending_merges.md"
    for decision in _MERGE_DECISIONS:
        # Past the decision check: the only complaint left is the missing queue.
        assert preflight_merge(merges, "x", decision)[1] == "file_missing"
        assert f'"{decision}"' in _text(tool, "decision")
    assert preflight_merge(merges, "x", "already-merged")[1] == "invalid_decision"
    assert "athenaeum decisions unfold PAGE --apply" in _text(tool)
    assert "Not restored:" in _text(tool)


@pytest.mark.parametrize(
    ("sent", "overturned"), [("approve", False), ("confirm", True), ("Approve", True)]
)
def test_only_the_items_own_verdict_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: str, overturned: bool
) -> None:
    from athenaeum.calibration import read_calibration_ledger, sample_tier_decision

    monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
    root = _root(tmp_path)
    with scratch_store(root) as store:
        item = sample_tier_decision(
            store,
            tier="T2",
            verdict="approve",
            proposal_id="p1",
            reason="calibration check",
            config={"librarian": {"audit_sample_rate_t2_approvals": 1.0}},
        )
    assert item is not None
    server = create_server(facade_for(root))
    tool = _tools(server)["review_audit_item"]
    assert "``payload.verdict``" in _text(tool, "human_verdict")
    assert "they count as overturn" in _text(tool, "human_verdict")

    result = asyncio.run(server.get_tool("review_audit_item")).fn(item["id"], sent)

    assert result["applied"] is True
    ledger = read_calibration_ledger(facade_for(root))
    reviews = [r for r in ledger if r.get("kind") == "review"]
    assert [r["overturned"] for r in reviews] == [overturned]


@pytest.mark.parametrize(
    ("kind", "closes"), [(None, True), ("human", True), ("agent", False), ("unknown", False)]
)
def test_only_a_persons_answer_closes_an_audit_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str | None, closes: bool
) -> None:
    from athenaeum.calibration import read_calibration_ledger, sample_tier_decision

    monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
    root = _root(tmp_path)
    with scratch_store(root) as store:
        item = sample_tier_decision(
            store,
            tier="T2",
            verdict="approve",
            proposal_id="p1",
            reason="calibration check",
            config={"librarian": {"audit_sample_rate_t2_approvals": 1.0}},
        )
    assert item is not None
    server = create_server(facade_for(root))
    text = _text(_tools(server)["review_audit_item"], "answerer")
    assert "is only a recommendation: the item stays open for a person" in text
    assert "Left out, the answer counts as a person's" in text

    answerer = None if kind is None else {"id": "someone", "kind": kind}
    result = asyncio.run(server.get_tool("review_audit_item")).fn(
        item["id"], "approve", answerer=answerer
    )

    assert result["ok"] is True
    ledger = read_calibration_ledger(facade_for(root))
    assert any(r.get("kind") == "review" for r in ledger) is closes


@pytest.mark.parametrize(("backend", "found"), [("fts5", True), ("keyword", False)])
def test_remembered_note_before_compile(tmp_path: Path, backend: str, found: bool) -> None:
    (tmp_path / "k").mkdir()
    root = _root(tmp_path / "k")
    server = create_server(facade_for(root), search_backend=backend, cache_dir=tmp_path / "cache")
    tools = _tools(server)
    assert "before the next compile, marked ``[uncompiled]``" in _text(tools["remember"])
    assert "With the ``keyword`` backend" in _text(tools["remember"])

    asyncio.run(server.get_tool("remember")).fn("The zorblat calibrator is in bay four.")
    answer = asyncio.run(server.get_tool("recall")).fn("zorblat calibrator")

    assert ("[uncompiled]" in answer) is found


@pytest.mark.parametrize(
    ("query", "reads_records"),
    [("widget calibration", False), ("alex@example.com", True)],
)
def test_recall_without_include_sensitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str, reads_records: bool
) -> None:
    root = _root(tmp_path)
    (root / "wiki" / "alex.md").write_text(
        "---\nuid: alex\nname: Alex Widget\ntype: person\n---\n\n"
        "Alex Widget works on widget calibration.\n",
        encoding="utf-8",
    )
    config = {
        "storage": {
            "mapping": {"pii": "excluded"},
            "routes": [{"page_type": "person", "fields": ["emails"], "to": ["excluded"]}],
        }
    }
    records = pii.contacts_surface_root(facade_for(root), config)
    records.mkdir(parents=True)
    (records / "alex.md").write_text(
        "---\nuid: alex\npii: true\nemails:\n  - alex@example.com\n---\n", encoding="utf-8"
    )
    reads: list[str] = []
    for name in ("iter_contact_records", "read_bounce_record"):
        real = getattr(pii, name)

        def spy(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            reads.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(pii, name, spy)
    server = create_server(facade_for(root), config=config)
    text = _text(_tools(server)["recall"], "include_sensitive")
    assert "an ordinary search reads no sensitive storage" in text
    assert "The flag costs no money." in text

    answer = asyncio.run(server.get_tool("recall")).fn(query)

    assert "Alex Widget" in answer
    assert bool(reads) is reads_records
    if not reads_records:
        # The control: the same query with the flag on does read the record.
        asyncio.run(server.get_tool("recall")).fn(query, include_sensitive=True)
        assert reads
