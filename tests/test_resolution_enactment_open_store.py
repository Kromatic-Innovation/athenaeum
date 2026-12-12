# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3856: the shared resolution-enactment writers run under an open store.

One test per entry point that reaches the group's writers: ``ingest-answers`` (a
contradiction verdict enacted on its source members; an approved rule proposal;
an approved relevance-policy edit), ``decisions answer`` (an approved rule
proposal), ``recompile apply`` (with a stale journal to roll back), ``recompile
undo`` and the MCP ``set_capture_rule`` tool. Each drives the real entry point on a
fresh knowledge root inside ``record_unbound_writes``, asserts the write happened,
and asserts no write site of the group's modules took the unbound branch.
"""

from __future__ import annotations

import asyncio
import gc
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.storage import facade as facade_mod
from tests import unbound_writes
from tests.unbound_writes import record_unbound_writes

_GROUP = (
    "resolutions.py",
    "rule_proposals.py",
    "page_recompile_apply.py",
    "page_recompile_undo.py",
    "relevance_policy_edit.py",
    "store_links.py",
)


@pytest.fixture(autouse=True)
def _watch_append(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorder watches put/delete/erase; this group also appends."""
    monkeypatch.setattr(unbound_writes, "WRITE_OPS", unbound_writes.WRITE_OPS | {"append"})


def _assert_bound(writes: Any) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def _settle() -> None:
    """Drop the stores that set-up code opened and ``facade_for`` retained.

    A live store on the root would make the entry point look bound without it opening
    one, so the entry point must be the only thing that does.
    """
    facade_mod._RETAINED.clear()
    gc.collect()


def _shown(wiki: Path, decision_type: str, decision_id: str) -> str:
    from athenaeum.decision_answers import current_fingerprints

    return min(current_fingerprints(wiki, decision_type, decision_id), default="")


# --- ingest-answers: resolutions.enact_resolution -------------------------------------


def test_ingest_answers_enacts_a_verdict_bound(tmp_path: Path) -> None:
    from tests.test_answers import _two_member_block, _write_source

    wiki, raw = tmp_path / "wiki", tmp_path / "raw"
    wiki.mkdir()
    a_rel, b_rel = "auto-memory/scope/reference_a.md", "auto-memory/scope/reference_b.md"
    _write_source(raw / a_rel, "Acme is Series A.\n")
    _write_source(raw / b_rel, "Acme is Series B.\n", name="Acme B")
    block = _two_member_block(a_rel=a_rel, b_rel=b_rel, answer="correct_a\nSide a is right.")
    (wiki / "_pending_questions.md").write_text("# Pending Questions\n\n" + block, "utf-8")
    _settle()
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    assert (raw / a_rel).exists() and not (raw / b_rel).exists()  # enact_resolution: delete
    _assert_bound(writes)


def test_ingest_answers_marks_member_frontmatter_bound(tmp_path: Path) -> None:
    from tests.test_answers import _two_member_block, _write_source

    wiki, raw = tmp_path / "wiki", tmp_path / "raw"
    wiki.mkdir()
    a_rel, b_rel = "auto-memory/scope/reference_a.md", "auto-memory/scope/reference_b.md"
    _write_source(raw / a_rel, "Acme is Series A.\n")
    _write_source(raw / b_rel, "Acme is Series B.\n", name="Acme B")
    block = _two_member_block(a_rel=a_rel, b_rel=b_rel, answer="keep_a\nKeep the A snapshot.")
    (wiki / "_pending_questions.md").write_text("# Pending Questions\n\n" + block, "utf-8")
    _settle()
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    assert "superseded_by: Acme Corp" in (raw / b_rel).read_text(encoding="utf-8")
    _assert_bound(writes)


# --- rule proposals: approve_rule_proposal --------------------------------------------


def _seed_proposal(tmp_path: Path) -> str:
    from tests.test_decision_answers import _seed_rule_proposal

    (tmp_path / "raw").mkdir(exist_ok=True)
    (tmp_path / "wiki").mkdir(exist_ok=True)
    return _seed_rule_proposal(tmp_path / "wiki")


def test_ingest_answers_approves_a_rule_proposal_bound(tmp_path: Path) -> None:
    from athenaeum.decision_answers import write_decision_answer
    from athenaeum.rules import load_rules

    item_id = _seed_proposal(tmp_path)
    write_decision_answer(
        tmp_path / "raw",
        decision_id=item_id,
        decision_type="proposed-rule",
        shown_fingerprint=_shown(tmp_path / "wiki", "proposed-rule", item_id),
        verdict="approve",
    )
    _settle()
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    rules, errors = load_rules(tmp_path)
    assert errors == [] and len(rules) == 1  # approve_rule_proposal: put
    _assert_bound(writes)


def test_decisions_answer_approves_a_rule_proposal_bound(tmp_path: Path) -> None:
    from athenaeum.rules import load_rules

    item_id = _seed_proposal(tmp_path)
    argv = [
        "decisions", "answer", "--path", str(tmp_path), "--id", item_id,
        "--type", "proposed-rule", "--answer", json.dumps({"verdict": "approve"}), "--json",
        "--shown-fingerprint", _shown(tmp_path / "wiki", "proposed-rule", item_id),
    ]  # fmt: skip
    _settle()
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    rules, _ = load_rules(tmp_path)
    assert len(rules) == 1
    _assert_bound(writes)


# --- relevance-policy edits: apply_rule_edit + _append_record -------------------------


_TAGS = "| Tag | Use |\n|---|---|\n| personal | x |\n| personal/travel | x |\n"
_TYPES = "| Type | D |\n|---|---|\n| person | x |\n"


def _policy_kb(tmp_path: Path) -> Path:
    schema = tmp_path / "wiki" / "_schema"
    schema.mkdir(parents=True)
    (schema / "tags.md").write_text(_TAGS)
    (schema / "types.md").write_text(_TYPES)
    (tmp_path / "raw").mkdir()
    return tmp_path


def _call_tool(server: Any, name: str, **kwargs: Any) -> Any:
    async def _run() -> Any:
        return (await server.get_tool(name)).fn(**kwargs)

    return asyncio.run(_run())


def test_ingest_answers_approves_a_relevance_edit_bound(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.decision_answers import write_decision_answer
    from athenaeum.mcp_server import create_server
    from athenaeum.relevance_policy import load_relevance_policy
    from athenaeum.relevance_policy_edit import read_audit

    kb = _policy_kb(tmp_path)
    server = create_server(raw_root=kb / "raw", wiki_root=kb / "wiki", transport="http")
    out = _call_tool(server, "set_capture_rule", verdict="always", tag="personal/travel")
    assert out["mode"] == "proposed"
    write_decision_answer(
        kb / "raw",
        decision_id=out["proposal_id"],
        decision_type="relevance-policy-edit",
        shown_fingerprint=_shown(kb / "wiki", "relevance-policy-edit", out["proposal_id"]),
        verdict="approve",
        wiki_root=kb / "wiki",
    )
    _settle()
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(kb)]) == 0
    assert load_relevance_policy(kb / "wiki").resolve(tags=["personal/travel"]) == "always"
    assert len(read_audit(kb / "wiki")) == 1  # _append_record: append
    _assert_bound(writes)


# --- MCP: set_capture_rule (stdio applies the edit) -----------------------------------


def test_mcp_set_capture_rule_applies_bound(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server
    from athenaeum.relevance_policy import load_relevance_policy
    from athenaeum.relevance_policy_edit import read_audit

    kb = _policy_kb(tmp_path)
    server = create_server(raw_root=kb / "raw", wiki_root=kb / "wiki")
    _settle()
    with record_unbound_writes() as writes:
        out = _call_tool(server, "set_capture_rule", verdict="always", tag="personal/travel")
    assert out["ok"] and out["mode"] == "applied"
    assert load_relevance_policy(kb / "wiki").resolve(tags=["personal/travel"]) == "always"
    assert len(read_audit(kb / "wiki")) == 1
    _assert_bound(writes)


# --- recompile apply / undo: page_recompile_apply, page_recompile_undo ----------------


def _recompile_kb(tmp_path: Path) -> tuple[Path, Path]:
    from tests.test_page_recompile_undo import (
        _BODY,
        _commit_all,
        _init_git_repo,
        _write_page,
    )

    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    _init_git_repo(knowledge)
    _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
    _commit_all(knowledge, "seed")
    return knowledge, wiki


def test_recompile_apply_writes_bound(tmp_path: Path) -> None:
    from athenaeum.page_recompile_apply import JOURNAL_FILENAME
    from tests.test_page_recompile_undo import _simple_plan

    knowledge, wiki = _recompile_kb(tmp_path)
    plan_id = _simple_plan(wiki)
    # A journal left behind by a killed apply: the next apply rolls it back.
    (wiki / JOURNAL_FILENAME).write_text("not json\n", encoding="utf-8")
    _settle()
    with record_unbound_writes() as writes:
        argv = ["recompile", "apply", "--plan", plan_id, "--path", str(knowledge)]
        assert main(argv) == 0
    assert len(list(wiki.glob("*.md"))) == 2  # the parent and its new sub-page
    assert not (wiki / JOURNAL_FILENAME).exists()  # _write_journal / _remove_journal ran
    _assert_bound(writes)


def test_recompile_undo_writes_bound(tmp_path: Path) -> None:
    from tests.test_page_recompile_undo import _BODY, _applied

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    plan_id, before, _sha = _applied(wiki, body=_BODY)
    _settle()
    with record_unbound_writes() as writes:
        assert main(["recompile", "undo", plan_id, "--path", str(wiki.parent)]) == 0
    assert len(list(wiki.glob("*.md"))) == 1  # the created sub-page was deleted
    assert (wiki / "page0001.md").read_bytes() == before["page0001.md"]
    _assert_bound(writes)
