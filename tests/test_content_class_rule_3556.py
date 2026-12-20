# SPDX-License-Identifier: Apache-2.0
"""Content-class capture rules and the short-name dismiss verdict (athenaeum#3556)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.decision_framing import DISMISS_VERDICT, response_schema_for_item
from athenaeum.drops import iter_drops
from athenaeum.models import ClassifiedEntity
from athenaeum.relevance_classify import build_escalation_request, gate_classified_entities
from athenaeum.relevance_policy import (
    POLICY_FILENAME,
    RelevancePolicyError,
    gate_raw_content,
    load_relevance_policy,
    parse_relevance_policy,
    policy_category_descriptions,
    render_policy,
)
from athenaeum.relevance_policy_edit import apply_rule_edit
from athenaeum.storage import facade_for
from athenaeum.tiers import _parse_relevance_category, render_relevance_category_section
from tests import test_relevance_classify as trc
from tests.test_decision_answers import _write_short_name_escalated_block
from tests.test_relevance_classify import _close_stores, _store_at  # noqa: F401  (autouse fixture)
from tests.test_relevance_gate import _seed


def _kstore(directory: Path) -> Any:
    """The store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    from athenaeum.storage import as_store

    return as_store(directory.parent)
TYPES = {"person", "company"}
TAGS = {"active", "personal", "personal/travel"}

CLASS_TABLE = (
    "| Class | Description |\n|---|---|\n"
    "| agent-governance | Registry rulings and skill-behaviour rules for agents. |\n"
)
RULES = (
    "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
    "| never | | class:agent-governance | |\n"
)
POLICY = CLASS_TABLE + "\n" + RULES


def _parse(text: str):
    return parse_relevance_policy(text, TYPES, TAGS)


# --- parsing, validation, read-back -----------------------------------------------


def test_class_rule_parses_and_reads_back() -> None:
    policy = _parse(POLICY)
    assert [c.name for c in policy.classes] == ["agent-governance"]
    data = policy.to_dict()
    assert data["classes"] == [
        {
            "name": "agent-governance",
            "description": "Registry rulings and skill-behaviour rules for agents.",
            "line": 3,
        }
    ]
    assert data["rules"][0]["class"] == "agent-governance"  # type: ignore[index]
    assert data["rules"][0]["tag"] == "class:agent-governance"  # type: ignore[index]
    assert "class:agent-governance - Registry rulings" in render_policy(policy)


def test_class_table_may_follow_the_rules_table() -> None:
    policy = _parse(RULES + "\n" + CLASS_TABLE)
    assert policy.resolve(tags=["class:agent-governance"]) == "never"


@pytest.mark.parametrize(
    "text, fragment",
    [
        (RULES, "unknown class 'agent-governance'"),
        (CLASS_TABLE + CLASS_TABLE.split("\n", 2)[2] + "\n" + RULES, "declared twice"),
        ("| Class | Description |\n|---|---|\n| Bad Name | x |\n\n" + RULES, "class name"),
        (
            "| Class | Description |\n|---|---|\n| agent-governance | |\n\n" + RULES,
            "needs a description",
        ),
    ],
)
def test_invalid_class_declarations_are_refused(text: str, fragment: str) -> None:
    with pytest.raises(RelevancePolicyError, match=fragment):
        _parse(text)


def test_route_rule_cannot_name_a_class() -> None:
    text = (
        CLASS_TABLE
        + "\n| Verdict | Type | Tag | Subject | Store |\n|---|---|---|---|---|\n"
        + "| route | | class:agent-governance | | personal |\n"
    )
    with pytest.raises(RelevancePolicyError, match="route rule cannot name a class"):
        _parse(text)


def test_policy_without_classes_is_unchanged() -> None:
    plain = "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | | personal | |\n"
    policy = _parse(plain)
    assert policy.classes == ()
    # Hash payload is the pre-existing bare rule list.
    import hashlib

    expected = hashlib.sha256(b'[["never",null,"personal",null]]').hexdigest()
    assert policy.canonical_hash() == expected
    assert render_policy(policy).count("Content classes") == 0
    section = render_relevance_category_section(policy)
    assert "\n- personal\n" in section and "- personal -" not in section


# --- enforcement at intake --------------------------------------------------------


def test_declared_class_frontmatter_is_dropped_deterministically() -> None:
    policy = _parse(POLICY)
    gov = "---\ntype: company\nclass: agent-governance\n---\nrepo foo belongs to family bar\n"
    res = gate_raw_content(policy, gov)
    assert res.fully_dropped
    assert "never tag=class:agent-governance" in res.reason
    other = "---\ntype: company\nclass: something-else\n---\nfine\n"
    assert not gate_raw_content(policy, other).drops
    plain = "---\ntype: company\ntags: [active]\n---\nfine\n"
    assert not gate_raw_content(policy, plain).drops


def test_explicit_remember_still_beats_a_class_rule() -> None:
    policy = _parse(POLICY)
    gov = "---\ntype: company\nclass: agent-governance\nexplicit_remember: true\n---\nkeep\n"
    res = gate_raw_content(policy, gov)
    assert not res.drops and len(res.overrides) == 1


def test_existing_type_tag_subject_rules_unchanged_beside_a_class() -> None:
    text = POLICY + "| never | | personal | |\n| always | | personal/travel | |\n"
    policy = _parse(text)
    assert policy.resolve(tags=["personal"]) == "never"
    assert policy.resolve(tags=["personal/travel"]) == "always"
    assert policy.resolve(tags=["active"]) is None


def test_classifier_is_offered_the_class_and_its_description() -> None:
    policy = _parse(POLICY)
    section = render_relevance_category_section(policy)
    assert "- class:agent-governance - Registry rulings and skill-behaviour rules" in section
    assert policy_category_descriptions(policy) == {
        "class:agent-governance": "Registry rulings and skill-behaviour rules for agents."
    }
    req = build_escalation_request(
        ClassifiedEntity(name="x", entity_type="company", tags=[], access="internal",
                         observations="o", is_new=True),
        ["class:agent-governance"],
        None,
        policy_category_descriptions(policy),
    )
    assert "class:agent-governance - Registry rulings" in req["messages"][0]["content"]


def test_parse_accepts_a_class_category() -> None:
    cat, conf = _parse_relevance_category(
        {"category": "class:agent-governance", "confidence": "high"}, ["active"]
    )
    assert (cat, conf) == ("class:agent-governance", "high")


def test_confident_class_category_drops_the_fact_and_records_it() -> None:
    policy = _parse(POLICY)
    gov = ClassifiedEntity(
        name="Registry ruling", entity_type="company", tags=[], access="internal", is_new=True,
        observations="repo foo is in family bar", category="class:agent-governance",
        category_confidence="high",
    )
    keep = ClassifiedEntity(
        name="Acme", entity_type="company", tags=[], access="internal", is_new=True,
        observations="a company", category=None, category_confidence="high",
    )
    out = gate_classified_entities(
        [gov, keep], policy, raw_ref="r", raw_content="x", client=None
    )
    assert [c.name for c in out.kept] == ["Acme"]
    assert out.drops[0].reason.startswith("relevance-policy: never tag=class:agent-governance")


@pytest.mark.parametrize("batch", [False, True], ids=["sync", "batch"])
def test_pipeline_drops_a_classified_class_fact_into_the_drop_ledger(
    tmp_path, monkeypatch, batch
) -> None:
    root = _seed(tmp_path, POLICY)
    monkeypatch.setitem(trc.CLASSIFY, "WidgetGov", ("class:agent-governance", "high"))
    raw = trc._raw(root, 1, "Note about WidgetGov.\n")
    responder = trc._Responder()
    trc._run(root, monkeypatch, responder, batch=batch)
    assert not raw.exists() and trc._pages(root) == []
    assert responder.escalations == []
    rows = iter_drops(facade_for(root))
    assert [r.reason for r in rows] == [
        "relevance-policy: never tag=class:agent-governance (rule 1, line 7)"
    ]


# --- writer and MCP ---------------------------------------------------------------


def _kb(tmp_path: Path, policy: str) -> Path:
    wiki = tmp_path / "wiki"
    (wiki / "_schema").mkdir(parents=True)
    (wiki / "_schema" / "tags.md").write_text("| Tag |\n|---|\n| active |\n| personal |\n")
    (wiki / "_schema" / "types.md").write_text("| Type |\n|---|\n| person |\n")
    (wiki / "_schema" / POLICY_FILENAME).write_text(policy)
    (tmp_path / "raw").mkdir()
    return tmp_path


def test_set_capture_rule_appends_after_the_rules_not_into_a_trailing_class_table(
    tmp_path: Path,
) -> None:
    kb = _kb(tmp_path, RULES.replace("class:agent-governance", "personal") + "\n" + CLASS_TABLE)
    apply_rule_edit(_store_at(kb), "never", tag="class:agent-governance", transport="stdio")
    policy = load_relevance_policy(_store_at(kb))
    assert [r.tag for r in policy.rules] == ["personal", "class:agent-governance"]
    assert [c.name for c in policy.classes] == ["agent-governance"]


def test_set_capture_rule_refuses_an_undeclared_class(tmp_path: Path) -> None:
    kb = _kb(tmp_path, RULES.replace("class:agent-governance", "personal"))
    with pytest.raises(RelevancePolicyError, match="unknown class"):
        apply_rule_edit(_store_at(kb), "never", tag="class:nope", transport="stdio")


def test_relevance_policy_tool_reads_the_class_rule_back(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    kb = _kb(tmp_path, POLICY)
    server = create_server(_store_at(kb))

    async def _run():
        return (await server.get_tool("relevance_policy")).fn()

    out = asyncio.run(_run())
    assert out["rules"][0]["class"] == "agent-governance"
    assert out["classes"][0]["name"] == "agent-governance"


# --- short-name notice dismissal --------------------------------------------------


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    wiki, raw = tmp_path / "wiki", tmp_path / "raw"
    wiki.mkdir()
    raw.mkdir()
    return wiki, raw


def test_dismiss_verdict_constant() -> None:
    assert DISMISS_VERDICT == "dismiss"


def test_schema_advertises_dismiss_for_a_short_name_notice() -> None:
    schema = response_schema_for_item(
        {"type": "question", "payload": {"conflict_type": "short_name_escalated"}}
    )
    assert "dismiss" in schema["properties"]["verdict"]["description"]


def test_dismiss_archives_the_parked_observation_without_attaching(
    roots: tuple[Path, Path], store
) -> None:
    from athenaeum.answers import ingest_answers

    wiki, raw = roots
    pending = wiki / "_pending_questions.md"
    qid = _write_short_name_escalated_block(pending, observation="repo foo is in family bar.")
    page = wiki / "page0001.md"
    page.write_text("---\nuid: page0001\ntype: company\nname: Acme\n---\nBody.\n")
    before = page.read_text()

    write_decision_answer(
        store,
        decision_id=qid,
        decision_type="question",
        verdict="dismiss",
        note="agent governance",
        answerer={"kind": "human", "id": "operator"},
    )
    report = apply_decision_answers(store)

    assert report.applied == 1
    outcome = report.outcomes[0]
    assert outcome.applied and outcome.error_code is None
    assert page.read_text() == before  # nothing attached anywhere
    text = pending.read_text()
    assert "- [x]" in text and "dismissed (out of scope)" in text and "agent governance" in text
    assert ingest_answers(pending, _kstore(raw), client=None, config=None) == 1
    archive = (wiki / "_pending_questions_archive.md").read_text()
    assert "repo foo is in family bar." in archive
    assert "short_name_escalated" not in pending.read_text()
    # Recorded with its answerer, like any other answer: it rides on the answer file.
    answer_files = [f for f in raw.rglob("*") if f.is_file()]
    assert any("operator" in f.read_text() for f in answer_files)


def test_an_echoed_class_description_still_matches_the_rule() -> None:
    from athenaeum.relevance_classify import parse_escalation_response

    echoed = "class:agent-governance - Registry rulings and skill-behaviour rules for agents."
    assert _parse_relevance_category({"category": echoed, "confidence": "high"}, ["active"]) == (
        "class:agent-governance",
        "high",
    )
    assert parse_escalation_response(
        json.dumps({"category": echoed, "confidence": "high"}), ["class:agent-governance"]
    ) == ("class:agent-governance", True)


def test_an_undeclared_class_category_behaves_like_an_unknown_tag() -> None:
    """``class:nope`` is reset to ``None`` at the gate, so it decides exactly as an
    unknown tag always did: confident -> kept; not confident -> escalated."""
    import athenaeum.relevance_classify as rc

    assert _parse_relevance_category(
        {"category": "class:nope", "confidence": "high"}, ["active"]
    ) == ("class:nope", "high")
    for policy in (
        _parse("| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | | personal | |\n"),
        _parse(POLICY),
    ):
        calls: list[str] = []

        def _fake(*a, _calls=calls, **k):
            _calls.append("x")
            return None, False

        def _gate(confidence: str):
            ent = ClassifiedEntity(
                name="X", entity_type="company", tags=[], access="internal", is_new=True,
                observations="o", category="class:nope", category_confidence=confidence,
            )
            return gate_classified_entities(
                [ent], policy, raw_ref="r", raw_content="x", client=None
            )

        orig = rc.escalate_category
        rc.escalate_category = _fake  # type: ignore[assignment]
        try:
            sure = _gate("high")
            unsure = _gate("low")
        finally:
            rc.escalate_category = orig
        assert [c.name for c in sure.kept] == ["X"] and not sure.drops
        assert len(calls) == 1 and unsure.drops
        assert unsure.drops[0].reason.startswith("relevance-unsure")


def test_a_class_table_directly_above_the_rules_header_parses() -> None:
    adjacent = CLASS_TABLE + RULES
    assert _parse(adjacent).resolve(tags=["class:agent-governance"]) == "never"
