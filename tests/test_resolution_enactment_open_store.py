# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3856: the shared resolution-enactment writers run under an open store.

One test per entry point that reaches the group's writers: ``ingest-answers`` (a
contradiction verdict enacted on its source members; an approved rule proposal;
an approved relevance-policy edit), ``decisions answer`` (an approved rule
proposal, an approved relevance-policy edit, a queued recompile plan), ``recompile
apply`` (with a stale journal to roll back), ``recompile undo`` and the MCP
``set_capture_rule`` tool. Each drives the real entry point on a
fresh knowledge root inside ``record_unbound_writes``, asserts the write happened,
and asserts no write site of the group's modules took the unbound branch.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import facade_for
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


@contextlib.contextmanager
def _store_over(root: Path):
    """A short-lived store over *root* for set-up and read-back (athenaeum#3919)."""
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


def _settle(root: Path) -> None:
    """Drop the stores that set-up code opened, and prove none is left on *root*.

    A live store on the root would make the entry point look bound without it opening
    one, so the entry point must be the only thing that does. Clearing what
    ``facade_for`` retained and collecting is not enough when a caller still holds a
    store (a server held in a local, say), so this asserts the registry is empty.
    """
    facade_mod._RETAINED.clear()
    gc.collect()
    live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
    assert not live, f"set-up left {len(live)} live store(s) on {root}"


def _shown(wiki: Path, decision_type: str, decision_id: str) -> str:
    from athenaeum.decision_answers import current_fingerprints

    with _store_over(wiki.parent) as kstore:  # closed again: set-up leaves no store behind
        return min(current_fingerprints(kstore, decision_type, decision_id), default="")


def _write_answer(root: Path, **kwargs: Any) -> None:
    """Record a decision answer under a store that is closed again before this returns."""
    from athenaeum.decision_answers import write_decision_answer

    with _store_over(root) as kstore:
        write_decision_answer(kstore, **kwargs)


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
    _settle(tmp_path)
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
    _settle(tmp_path)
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
    from athenaeum.rules import load_rules

    item_id = _seed_proposal(tmp_path)
    shown = _shown(tmp_path / "wiki", "proposed-rule", item_id)
    _write_answer(
        tmp_path,
        decision_id=item_id,
        decision_type="proposed-rule",
        shown_fingerprint=shown,
        verdict="approve",
    )
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    with _store_over(tmp_path) as kstore:
        rules, errors = load_rules(kstore)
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
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    with _store_over(tmp_path) as kstore:
        rules, _ = load_rules(kstore)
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


def _seed_relevance_edit(kb: Path) -> str:
    """File a pending relevance-policy edit without a server, so no store outlives set-up."""
    from athenaeum.relevance_policy_edit import file_rule_edit_proposal

    with _store_over(kb) as kstore:  # closed before `_settle` proves none is left
        record, _created = file_rule_edit_proposal(kstore, "always", tag="personal/travel")
    return str(record["id"])


def _assert_edit_applied(kb: Path) -> None:
    from athenaeum.relevance_policy_edit import read_audit
    from athenaeum.relevance_policy_file import load_relevance_policy

    with _store_over(kb) as kstore:
        assert load_relevance_policy(kstore).resolve(tags=["personal/travel"]) == "always"
        assert len(read_audit(kstore)) == 1  # _append_record: append


def test_ingest_answers_approves_a_relevance_edit_bound(tmp_path: Path) -> None:
    kb = _policy_kb(tmp_path)
    proposal_id = _seed_relevance_edit(kb)
    shown = _shown(kb / "wiki", "relevance-policy-edit", proposal_id)
    _write_answer(
        kb,
        decision_id=proposal_id,
        decision_type="relevance-policy-edit",
        shown_fingerprint=shown,
        verdict="approve",
    )
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(kb)]) == 0
    _assert_edit_applied(kb)
    _assert_bound(writes)


def test_decisions_answer_approves_a_relevance_edit_bound(tmp_path: Path) -> None:
    kb = _policy_kb(tmp_path)
    proposal_id = _seed_relevance_edit(kb)
    argv = [
        "decisions", "answer", "--path", str(kb), "--id", proposal_id,
        "--type", "relevance-policy-edit", "--answer", json.dumps({"verdict": "approve"}),
        "--shown-fingerprint", _shown(kb / "wiki", "relevance-policy-edit", proposal_id),
        "--json",
    ]  # fmt: skip
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    _assert_edit_applied(kb)
    _assert_bound(writes)


# --- MCP: set_capture_rule (stdio applies the edit) -----------------------------------


def test_mcp_set_capture_rule_applies_bound(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server
    from athenaeum.relevance_policy_edit import read_audit
    from athenaeum.relevance_policy_file import load_relevance_policy

    kb = _policy_kb(tmp_path)
    # The server holds its store for its lifetime: it IS the entry point's store here.
    server = create_server(facade_for(kb))
    with record_unbound_writes() as writes:
        out = _call_tool(server, "set_capture_rule", verdict="always", tag="personal/travel")
    assert out["ok"] and out["mode"] == "applied"
    with _store_over(kb) as kstore:
        assert load_relevance_policy(kstore).resolve(tags=["personal/travel"]) == "always"
        assert len(read_audit(kstore)) == 1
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
    _settle(knowledge)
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
    _settle(wiki.parent)
    with record_unbound_writes() as writes:
        assert main(["recompile", "undo", plan_id, "--path", str(wiki.parent)]) == 0
    assert len(list(wiki.glob("*.md"))) == 1  # the created sub-page was deleted
    assert (wiki / "page0001.md").read_bytes() == before["page0001.md"]
    _assert_bound(writes)


def test_decisions_answer_applies_a_queued_recompile_plan_bound(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from athenaeum.page_recompile_apply import JOURNAL_FILENAME
    from athenaeum.page_recompile_plan import find_plan_record
    from athenaeum.page_recompile_queue import queue_plan_for_approval
    from tests.test_page_recompile_undo import _simple_plan

    knowledge, wiki = _recompile_kb(tmp_path)
    plan_id = _simple_plan(wiki)
    with _store_over(knowledge) as wiki_store:  # closed again: set-up leaves no store behind
        record = find_plan_record(plan_id, wiki_store)
        assert record is not None
        plan = record["plan"]
        queue_plan_for_approval(
            wiki_store,
            plan_id=plan_id,
            plan=SimpleNamespace(uid=plan["uid"], content_hash=plan["content_hash"], scope=None),  # type: ignore[arg-type]
            outline={},
        )
    del wiki_store
    (wiki / JOURNAL_FILENAME).write_text("not json\n", encoding="utf-8")
    argv = [
        "decisions", "answer", "--path", str(knowledge), "--id", plan_id,
        "--type", "page-recompile", "--answer", json.dumps({"verdict": "approve"}),
        "--shown-fingerprint", _shown(wiki, "page-recompile", plan_id), "--json",
    ]  # fmt: skip
    _settle(knowledge)
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    assert len(list(wiki.glob("*.md"))) == 2  # the parent and its new sub-page
    assert not (wiki / JOURNAL_FILENAME).exists()
    _assert_bound(writes)
