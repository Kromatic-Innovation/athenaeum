# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3855: the shared decision-queue ledger writers run under an open store.

Group G08 of the unbound-view inventory
(``docs/measurements/unbound-view-writes-2026-12-11.md``) is the decision-queue
ledgers: the pending-questions and pending-merges files, the migrated queue, the
stored presentations, the budget, resolution, provenance, rename, claim and verdict
ledgers. Each test below drives one entry point that reaches them (a ``decisions``
subcommand, ``ingest-merges``, ``ingest-answers``, ``entity rename``, ``triage
run``, ``status`` and the MCP ``resolve_question``, ``resolve_merge``,
``review_audit_item``, ``raise_decision`` and ``list_pending_decisions`` tools) on a
fresh knowledge root inside ``record_unbound_writes``, asserts the write happened,
and asserts no write site in the group's modules took the unbound branch.

Two kinds of check keep those assertions able to fail. The negative controls hide
the owning store from every view (the recorder then sees the same run write the
named rows unbound), and the ``*_opens_the_store_itself`` tests show the CLI handler
opens the store of the knowledge root itself rather than relying on a read that
happened to open one first.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.storage import facade as facade_mod
from tests.store_support import scratch_store
from tests.test_decision_answers import _seed_audit_item, _write_merge, _write_question_block
from tests.test_decisions_cli import _RAISE_ARGV
from tests.unbound_writes import UnboundWrites, record_unbound_writes, refusal_off

#: The modules of the group's write sites.
_GROUP = (
    "answer_ingest.py",
    "answers.py",
    "decision_budget.py",
    "decision_presentations.py",
    "decisions.py",
    "entity_rename.py",
    "fingerprint.py",
    "merge_provenance.py",
    "merge_resolution.py",
    "pending_merges.py",
    "resolution_claims.py",
    "verdicts.py",
)

_PENDING_MERGE = (
    "# Pending Merges\n\n"
    '## [2026-05-29] Merge: "acme-corp"\n'
    "- [ ] Approve this merge? Sources: a.md, b.md\n\n"
    "**Rationale**: dup pages\n"
    "**Sources**:\n- a.md\n- b.md\n"
    "**Confidence**: 0.90\n"
    "**Draft**:\n```markdown\nMerged body.\n```\n\n"
)


def _settle() -> None:
    """Drop every store opened so far, so only the entry point can open one."""
    with facade_mod._RETAINED_LOCK:
        facade_mod._RETAINED.clear()
    gc.collect()


@pytest.fixture(autouse=True)
def _fresh_stores() -> Iterator[None]:
    _settle()
    yield
    _settle()


def _assert_bound(writes: UnboundWrites) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def _kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    return root


@pytest.fixture
def ownerless(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: every view resolves to no owning store.

    Several entry points open a store on their own for a read before they write, so
    stubbing the handler's opener alone would prove nothing; this hides the owner from
    the views instead, which is exactly the unbound branch the recorder watches.
    """
    from athenaeum.storage import wiki_dir

    original = wiki_dir.DirView._access

    def _ownerless(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _ownerless)


def _sites(writes: UnboundWrites) -> set[tuple[str, str] | None]:
    return {w.site for w in writes.writes}


# --- CLI scenarios ---------------------------------------------------------------------
#
# Each returns the argv to run and the inventory rows (write sites) the run reaches.


def _raise_confirmation(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    argv = ["decisions", "raise-confirmation", "--path", str(root), *_RAISE_ARGV]
    return argv, {("answers.py", "write_text")}


def _migrate(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    return ["decisions", "migrate", "--path", str(root)], {
        ("decisions.py", "migrate_legacy_queues")
    }


def _list(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    rows = {
        ("decisions.py", "migrate_legacy_queues"),
        ("decision_presentations.py", "save_presentations"),
    }
    return ["decisions", "list", "--path", str(root), "--json"], rows


def _budget(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    rows = {("decision_budget.py", "record_overflow_shapes")}
    return ["decisions", "budget", "--path", str(root), "--json"], rows


def _revoke_merge_rejection(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    from tests.test_revoke_merge_rejection_cli import _write

    _write(root / "wiki" / "a.md", name="A", rejected_with=["B"])
    _write(root / "wiki" / "b.md", name="B", rejected_with=["A"])
    argv = [
        "decisions", "revoke-merge-rejection", "--path", str(root), "--apply",
        "--a", "a", "--b", "b",
    ]  # fmt: skip
    return argv, {("pending_merges.py", "write_text")}


def _decisions_answer(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    qid = _write_question_block(root / "wiki" / "_pending_questions.md")
    argv = [
        "decisions", "answer", "--path", str(root), "--id", qid, "--type", "question",
        "--answer", json.dumps({"verdict": "Series B."}), "--json",
    ]  # fmt: skip
    rows = {
        ("answers.py", "write_text"),
        ("decision_budget.py", "record_decision_answered"),
    }
    return argv, rows


def _ingest_merges(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    resolved = _PENDING_MERGE.replace("- [ ] Approve", "- [x] Approve") + (
        "**Decision**: approve\n"
    )
    (root / "wiki" / "_pending_merges.md").write_text(resolved, encoding="utf-8")
    return ["ingest-merges", "--path", str(root)], {("pending_merges.py", "write_text")}


def _ingest_answers(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    """An escalated conflict answered by hand: archived, and its resolution recorded."""
    from athenaeum.tiers import tier4_escalate
    from tests.test_fingerprint_cache import CLAIM_A, CLAIM_B, _desc, _item

    pending = root / "wiki" / "_pending_questions.md"
    # Seeding, not the run under test: the negative control hides every store owner.
    with refusal_off(), scratch_store(root) as opened:
        tier4_escalate([_item("Acme", _desc(CLAIM_A, CLAIM_B))], pending, store=opened)
    (root / "raw" / "wiki").mkdir(parents=True)
    (root / "raw" / "wiki" / "x.md").write_text("Acme notes.\n", encoding="utf-8")
    text = pending.read_text(encoding="utf-8").replace("- [ ]", "- [x]", 1)
    pending.write_text(text + "\ncorrect_a Boston is right.\n", encoding="utf-8")
    rows = {("answers.py", "write_text"), ("fingerprint.py", "record_resolution")}
    return ["ingest-answers", "--path", str(root)], rows


def _entity_rename(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "1a2b3c4d-old-name.md").write_text(
        "---\nuid: 1a2b3c4d\nname: Old Name\ntype: concept\n---\nbody\n", encoding="utf-8"
    )
    argv = [
        "entity", "rename", "--uid", "1a2b3c4d", "--name", "New Name", "--apply",
        "--path", str(root), "--cache-dir", str(root.parent / "cache"), "--backend", "fts5",
    ]  # fmt: skip
    return argv, {("entity_rename.py", "record_rename_provenance")}


def _triage_run(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    rows = {
        ("decisions.py", "migrate_legacy_queues"),
        ("decision_presentations.py", "save_presentations"),
    }
    return ["triage", "run", "--path", str(root)], rows


def _status(root: Path) -> tuple[list[str], set[tuple[str, str]]]:
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    rows = {
        ("decisions.py", "migrate_legacy_queues"),
        ("decision_presentations.py", "save_presentations"),
    }
    return ["status", "--path", str(root)], rows


_SCENARIOS = {
    "decisions-raise-confirmation": _raise_confirmation,
    "decisions-migrate": _migrate,
    "decisions-list": _list,
    "decisions-budget": _budget,
    "decisions-revoke-merge-rejection": _revoke_merge_rejection,
    "decisions-answer": _decisions_answer,
    "ingest-merges": _ingest_merges,
    "ingest-answers": _ingest_answers,
    "entity-rename": _entity_rename,
    "triage-run": _triage_run,
    "status": _status,
}


@pytest.fixture
def budget_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any pending item breaches the item-age bound, so ``budget`` records a shape."""
    from athenaeum import decision_settings

    monkeypatch.setattr(
        decision_settings, "resolve_decisions_budget_item_age_p95_days_max", lambda _c: -1
    )


def _run(argv: list[str]) -> int:
    return main(argv)


@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_entry_point_writes_the_group_rows_bound(
    name: str, tmp_path: Path, budget_breach: None
) -> None:
    root = _kb(tmp_path)
    argv, _rows = _SCENARIOS[name](root)
    _settle()
    with record_unbound_writes() as writes:
        rc = _run(argv)
    assert rc in (0, 2), rc  # ``triage run`` reports 0; a dry-run-shaped exit is 2
    _assert_bound(writes)


@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_negative_control_the_run_reaches_the_rows_unbound(
    name: str, tmp_path: Path, budget_breach: None, ownerless: None
) -> None:
    """With no owner visible, the same run is seen writing each named row unbound."""
    root = _kb(tmp_path)
    argv, rows = _SCENARIOS[name](root)
    with refusal_off(), record_unbound_writes() as writes:
        _run(argv)
    missing = rows - _sites(writes)
    assert not missing, f"{name} never reached {sorted(missing)}:\n{writes.describe()}"


def test_the_decision_rows_land_where_the_scenarios_expect(
    tmp_path: Path, budget_breach: None
) -> None:
    """Spot-check that the bound runs really wrote (a run that writes nothing is bound)."""
    root = _kb(tmp_path / "a")
    assert _run(_raise_confirmation(root)[0]) == 0
    assert "confirm" in (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")

    root = _kb(tmp_path / "b")
    assert _run(_ingest_merges(root)[0]) == 0
    assert "- [x]" not in (root / "wiki" / "_pending_merges.md").read_text(encoding="utf-8")

    root = _kb(tmp_path / "c")
    assert _run(_revoke_merge_rejection(root)[0]) == 0
    assert "merge_rejected_with" not in (root / "wiki" / "a.md").read_text(encoding="utf-8")

    root = _kb(tmp_path / "d")
    assert _run(_entity_rename(root)[0]) == 0
    assert list((root / "wiki").glob("_rename_provenance*.jsonl"))


# --- the CLI handlers open the store themselves -----------------------------------------


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("athenaeum._cmd_decisions", "decisions-raise-confirmation"),
        ("athenaeum._cmd_decisions", "decisions-revoke-merge-rejection"),
        ("athenaeum._cmd_decisions", "decisions-migrate"),
        ("athenaeum._cmd_pending", "ingest-merges"),
        ("athenaeum._cmd_triage", "triage-run"),
        ("athenaeum._cmd_query", "entity-rename"),
    ],
)
def test_the_handler_opens_the_store_itself(
    module: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler calls ``facade_for`` on the knowledge root before it runs the writer."""
    import importlib

    from athenaeum import storage

    root = _kb(tmp_path)
    argv, _ = _SCENARIOS[name](root)
    opened: list[Path] = []
    real = storage.facade_for

    def _spy(knowledge_root: Any, config: Any = None) -> Any:
        opened.append(Path(knowledge_root))
        return real(knowledge_root, config)

    target = importlib.import_module(module)
    if hasattr(target, "facade_for"):
        monkeypatch.setattr(target, "facade_for", _spy)
    monkeypatch.setattr(storage, "facade_for", _spy)  # a handler's local import
    _run(argv)
    assert root.resolve() in {p.resolve() for p in opened}, opened


# --- MCP tools ------------------------------------------------------------------------
#
# The server holds one store on its knowledge root for its lifetime, so it IS the
# entry point's store here; the tests pin that the group's rows reach it.


def _server(root: Path) -> Any:
    pytest.importorskip("fastmcp")
    from athenaeum import storage
    from athenaeum.mcp_server import create_server

    return create_server(storage.facade_for(root))


def _call_tool(server: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    async def _run_tool() -> Any:
        return (await server.get_tool(name)).fn(*args, **kwargs)

    return asyncio.run(_run_tool())


def test_mcp_resolve_question_bound(tmp_path: Path) -> None:
    root = _kb(tmp_path)
    qid = _write_question_block(root / "wiki" / "_pending_questions.md")
    _settle()
    server = _server(root)
    with record_unbound_writes() as writes:
        result = _call_tool(server, "resolve_question", qid, "Series B.")
    assert result["ok"] is True and result["applied"] is True
    assert "- [x]" in (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    _assert_bound(writes)


def test_mcp_resolve_merge_bound(tmp_path: Path) -> None:
    root = _kb(tmp_path)
    wiki = root / "wiki"
    mid = _write_merge(
        wiki / "_pending_merges.md",
        target="bound-topic",
        src_a=wiki / "feedback_a.md",
        src_b=wiki / "feedback_b.md",
    )
    _settle()
    server = _server(root)
    with record_unbound_writes() as writes:
        result = _call_tool(server, "resolve_merge", mid, "approve")
    assert result["applied"] is True
    assert (wiki / "bound-topic.md").exists()
    _assert_bound(writes)


def test_mcp_review_audit_item_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
    root = _kb(tmp_path)
    audit_id = _seed_audit_item(root / "wiki", pid="bound-proposal")
    _settle()
    server = _server(root)
    with record_unbound_writes() as writes:
        result = _call_tool(server, "review_audit_item", audit_id, "approve")
    assert result["ok"] is True
    from athenaeum.calibration import read_calibration_ledger

    with scratch_store(root) as store:
        assert [r for r in read_calibration_ledger(store) if r.get("kind") == "review"]
    _assert_bound(writes)


def test_mcp_raise_decision_and_list_bound(tmp_path: Path) -> None:
    root = _kb(tmp_path)
    (root / "wiki" / "_pending_merges.md").write_text(_PENDING_MERGE, encoding="utf-8")
    _settle()
    server = _server(root)
    with record_unbound_writes() as writes:
        raised = _call_tool(
            server, "raise_decision", "Is Acme Series B?", "A raw note says so.", "Acme Corp"
        )
        listed = _call_tool(server, "list_pending_decisions")
    assert raised["ok"] is True
    assert listed
    _assert_bound(writes)


def test_mcp_negative_control_reaches_the_rows_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownerless: None
) -> None:
    """With no owner visible, the same MCP calls are seen writing the rows unbound."""
    monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
    root = _kb(tmp_path)
    wiki = root / "wiki"
    qid = _write_question_block(wiki / "_pending_questions.md")
    # The seeding store is a real one, so with every owner hidden its own ledger write
    # would be refused as unbound; seed with the refusal off, outside the recorder.
    with refusal_off():
        audit_id = _seed_audit_item(wiki, pid="unbound-proposal")
    server = _server(root)
    with refusal_off(), record_unbound_writes() as writes:
        _call_tool(server, "resolve_question", qid, "Series B.")
        _call_tool(server, "review_audit_item", audit_id, "approve")
        _call_tool(server, "list_pending_decisions")
    sites = _sites(writes)
    for row in (
        ("answers.py", "write_text"),
        ("decision_budget.py", "record_decision_answered"),
        ("decisions.py", "migrate_legacy_queues"),
    ):
        assert row in sites, f"{row} not reached:\n{writes.describe()}"
