# SPDX-License-Identifier: Apache-2.0
"""No page of an unconfirmed settled answer is folded or superseded without a person
(athenaeum#4361). Every path that does either is run once held, once confirmed."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import athenaeum.supersession as supersession
from athenaeum import cli
from athenaeum.answers import parse_pending_questions
from athenaeum.auto_apply import enact_verdict_effect
from athenaeum.calibration import record_audit_review, sample_triage_decision
from athenaeum.comparator import CompareOutcome, page_from_path
from athenaeum.decision_answers import write_decision_answer
from athenaeum.name_collisions import resolve_name_collisions
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.resolutions import ResolutionProposal, enact_resolution
from athenaeum.storage import RunLock
from athenaeum.supersession import SupersessionDecision
from athenaeum.triage_settled import Settled, append_reversed, append_settled, held_by
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import append_verdict, build_verdict_entry
from tests.conftest import init_git_repo
from tests.test_auto_apply import _basis
from tests.test_triage_agreement import isolated, live, root  # noqa: F401
from tests.test_triage_evidence import (
    ALPHA,
    BETA,
    KEYS,
    effect,
    fold,
    fold_merge,
    item_of,
    path_of,
    write,
)

# ruff: noqa: F811 - the fixtures are those of test_triage_agreement

ANSWER = Settled("settled-1", "coordinate", "apart", "high", "reader:1", {KEYS["alpha"]: "h"})
RATE = {"librarian": {"audit_sample_rate_agent_triage": 1.0}}
AGENT = {"id": "invented-agent", "kind": "agent"}


def sample(live: Any, answer: Settled = ANSWER, **changes: str) -> str:
    fields = {
        "item_kind": answer.kind,
        "answer_class": answer.answer_class,
        "confidence": answer.confidence,
        "researcher_version": answer.researcher_version,
        **changes,
    }
    record = sample_triage_decision(
        live, proposal_id=answer.id, verdict="v", reason="r", config=RATE, **fields
    )
    assert record is not None
    return str(record["id"])


def two(root: Path, name_b: str = "beta") -> tuple[Path, Path]:
    paths = write(root, "alpha"), write(root, "beta")
    if name_b != "beta":
        text = paths[1].read_text("utf-8").replace("name: beta", f"name: {name_b}")
        paths[1].write_text(text, "utf-8")
    init_git_repo(root / "wiki")
    return paths


def retired(root: Path) -> bool:
    found = [p.read_text("utf-8") for p in (root / "wiki").glob("[!_]*.md")]
    return any("folded_into:" in t or "superseded_by:" in t for t in found)


# -- The paths ----


def auto_fold(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = two(root)
    entry = build_verdict_entry(ALPHA, BETA, "duplicate", basis=_basis(), decided_by="comparator")
    with RunLock(root) as lock:
        append_verdict(live, entry, lock=lock)
    effect = enact_verdict_effect(
        page_from_path(a),
        page_from_path(b),
        CompareOutcome(verdict="duplicate", widened_coords={}),
        store=live,
        path_a=a,
        path_b=b,
        config={"librarian": {"reversible_verdict_auto_apply_enabled": True}},
    )
    assert effect.action in ("fold-proposal", "fold-auto-applied")
    if effect.action == "fold-proposal":  # it waits for a person, as a question
        assert item_of(live)["payload"]["conflict_type"] == "duplicate"


def name_collision(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, copy = two(root, "alpha")
    copy.write_text(copy.read_text("utf-8").replace("Invented note about beta.", ""), "utf-8")
    resolve_name_collisions(live, auto_merge=True, dry_run=False)
    [proposal] = parse_pending_merges(root / "wiki" / "_pending_merges.md")
    assert proposal.resolved is retired(root)


def auto_supersession(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = two(root)
    decision = SupersessionDecision(
        action=supersession.SUPERSESSION_APPLIED,
        winner_id=BETA,
        loser_id=ALPHA,
        located_passages=["Invented note"],
        conditions={},
        blocked_by=[],
        reason="newer wins",
    )
    monkeypatch.setattr(supersession, "decide_supersession", lambda *a, **k: decision)
    effect = apply_verdict_effect(
        page_from_path(a),
        page_from_path(b),
        CompareOutcome(verdict="contradiction", conflicting_passages=["Invented note"]),
        store=live,
        path_a=a,
        path_b=b,
        config={"librarian": {"auto_supersession_enabled": True}},
    )
    assert effect.action == ("superseded" if retired(root) else "queued")


def _answered(
    root: Path,
    live: Any,
    raise_it: Any,
    verdict: str,
    answerer: dict[str, str] | None,
    **record: Any,
) -> None:
    two(root)
    raise_it(root, live)
    kind = "merge" if raise_it is fold_merge else "question"
    item = item_of(live, kind)
    write_decision_answer(
        live,
        decision_id=item["id"],
        decision_type=kind,
        verdict=verdict,
        answerer=answerer,
        **record,
    )
    cli.main(["ingest-answers", "--path", str(root)])
    if kind == "question":  # not carried out means that it stays in the queue
        queue = root / "wiki" / "_pending_questions.md"
        waits = item["id"] in {q.id for q in parse_pending_questions(queue)}
        assert waits is not retired(root)


def conflict(root: Path, live: Any) -> None:
    notes = [f"Invented note about {name}." for name in ("alpha", "beta")]
    effect(root, live, verdict="contradiction", conflicting_passages=notes)


def agents_merge(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, fold_merge, "approve", AGENT)


def agents_fold(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, fold, "approve", AGENT)


def agents_supersession(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, conflict, "A supersedes B", AGENT)


def resolver(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = ResolutionProposal(
        recommended_winner="b", action="keep_b", rationale="r", confidence=1.0
    )
    enact_resolution(proposal, list(two(root)))


#: What the MCP server records when the caller names nobody.
TOOL = {"host": "unknown", "surface": "mcp", "adapter": "athenaeum-mcp"}


def tools_merge(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, fold_merge, "approve", None, channel=TOOL, actor="unattributed")


def tools_fold(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, fold, "approve", None, channel=TOOL)


def tools_supersession(root: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _answered(root, live, conflict, "A supersedes B", None, channel=TOOL)


PATHS = [
    tools_merge,
    tools_fold,
    tools_supersession,
    auto_fold,
    name_collision,
    auto_supersession,
    agents_merge,
    agents_fold,
    agents_supersession,
    resolver,
]


@pytest.mark.parametrize("path", PATHS)
def test_a_held_page_is_neither_folded_nor_superseded(
    root: Path, live: Any, monkeypatch: pytest.MonkeyPatch, path: Callable[..., None]
) -> None:
    """Alpha was settled together with another page: a fold with any third page counts."""
    append_settled(live, ANSWER)
    sample(live)  # sampled, not reviewed
    path(root, live, monkeypatch)
    assert not retired(root)


@pytest.mark.parametrize("path", PATHS)
def test_once_a_person_has_confirmed_the_answer_it_goes_on_as_before(
    root: Path, live: Any, monkeypatch: pytest.MonkeyPatch, path: Callable[..., None]
) -> None:
    append_settled(live, ANSWER)
    record_audit_review(live, audit_id=sample(live), human_verdict="confirm")
    path(root, live, monkeypatch)
    assert retired(root)


@pytest.mark.parametrize(
    ("raise_it", "verdict"),
    [(fold_merge, "approve"), (fold, "approve"), (conflict, "A supersedes B")],
)
def test_a_person_may_always_do_it(root: Path, live: Any, raise_it: Any, verdict: str) -> None:
    append_settled(live, ANSWER)
    _answered(root, live, raise_it, verdict, None)
    assert retired(root)


# -- What lifts the hold ----


def test_only_a_confirmation_of_this_very_answer_lifts_the_hold(root: Path, live: Any) -> None:
    pages = [write(root, "alpha"), write(root, "beta")]
    assert held_by(pages) == ""
    append_settled(live, ANSWER)
    assert held_by(pages) == held_by(pages[:1]) == "settled-1"
    assert held_by(pages[1:]) == held_by([]) == held_by([None]) == ""
    # The built-in researcher answered this item before: another answer, with no confidence.
    record_audit_review(live, audit_id=sample(live, confidence=""), human_verdict="confirm")
    assert held_by(pages) == "settled-1"


@pytest.mark.parametrize("named", [False, True])
def test_a_confirmation_through_a_tool_has_to_name_a_person(
    root: Path, live: Any, named: bool
) -> None:
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    write_decision_answer(
        live,
        decision_id=sample(live),
        decision_type="audit",
        verdict="confirm",
        channel=TOOL,
        answerer={"id": "robin", "kind": "human"} if named else None,
    )
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert held_by([page]) == ("" if named else "settled-1")


@pytest.mark.parametrize("word", ["overturn", "both"])
def test_an_overturned_answer_stays_held(root: Path, live: Any, word: str) -> None:
    pages = [write(root, "alpha")]
    append_settled(live, ANSWER)
    audit_id = sample(live)
    record_audit_review(live, audit_id=audit_id, human_verdict="overturn")
    if word == "both":
        ledger = root / "wiki" / "_calibration.jsonl"
        line = ledger.read_text("utf-8").splitlines()[-1]
        later = line.replace('"overturned":true', '"overturned":false')
        later = later.replace('"human_verdict":"overturn"', '"human_verdict":"confirm"')
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(later + "\n")
    assert held_by(pages) == "settled-1"


def test_a_renamed_page_stays_held_and_a_reversal_frees_it(root: Path, live: Any) -> None:
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    renamed = page.rename(page.with_name("another-name.md"))
    assert held_by([renamed]) == "settled-1"
    append_reversed(live, "settled-1")
    assert held_by([renamed]) == ""


@pytest.mark.parametrize("ledger", ["_triage_settled.jsonl", "_calibration.jsonl"])
def test_what_cannot_be_read_holds(root: Path, live: Any, ledger: str) -> None:
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    record_audit_review(live, audit_id=sample(live), human_verdict="confirm")
    assert held_by([page]) == ""
    with (root / "wiki" / ledger).open("a", encoding="utf-8") as handle:
        handle.write('{"id": \n')
    assert "cannot be read" in held_by([page])


def test_without_settled_answers_no_ledger_is_read(root: Path, live: Any) -> None:
    page = write(root, "alpha")
    (root / "wiki" / "_calibration.jsonl").write_text("not a record\n", "utf-8")
    assert held_by([page, path_of(root, "beta")]) == ""


# -- A held answer to a question about two notes ----


def _which_is_right(
    root: Path, live: Any, verdict: str, answerer: dict[str, str] | None
) -> tuple[Path, Path, str]:
    a, b = two(root)
    queue = root / "wiki" / "_pending_questions.md"
    queue.write_text(
        f'# Pending Questions\n\n## [2026-01-02] Entity: "alpha" (from {a})\n'
        "- [ ] Which one is right?\n\n**Conflict type**: factual\n"
        f"**Description**: the two differ\n\n**Member paths**: {b}\n",
        "utf-8",
    )
    [question] = parse_pending_questions(queue)
    write_decision_answer(
        live,
        decision_id=question.id,
        decision_type="question",
        verdict=verdict,
        answerer=answerer,
    )
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    return a, b, question.id


def _marked(*pages: Path) -> bool:
    found = [p.read_text("utf-8") for p in pages if p.exists()]
    marks = ("superseded_by:", "deprecated:")
    return len(found) < len(pages) or any(mark in text for text in found for mark in marks)


@pytest.mark.parametrize("verdict", ["keep_b", "archive", "forget_a"])
def test_a_held_verdict_waits_in_the_queue_and_is_named(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str], verdict: str
) -> None:
    append_settled(live, ANSWER)
    a, b, question_id = _which_is_right(root, live, verdict, AGENT)
    queue = root / "wiki" / "_pending_questions.md"
    for again in (False, True):
        if again:
            assert cli.main(["ingest-answers", "--path", str(root)]) == 0
        said = capsys.readouterr().out
        assert "1 held" in said and f"held {question_id}: " in said and "settled-1" in said
        assert not _marked(a, b)
        assert question_id in {q.id for q in parse_pending_questions(queue)}
    # Nothing is lost: it is carried out once a person has confirmed the settled answer.
    record_audit_review(live, audit_id=sample(live), human_verdict="confirm")
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert _marked(a, b)
    assert question_id not in {q.id for q in parse_pending_questions(queue)}


@pytest.mark.parametrize("verdict", ["keep_b", "archive"])
def test_a_persons_verdict_is_carried_out_on_a_held_page(
    root: Path, live: Any, verdict: str
) -> None:
    append_settled(live, ANSWER)
    a, b, _ = _which_is_right(root, live, verdict, None)
    assert _marked(a, b)


def test_a_fold_into_a_held_page_waits_although_no_source_is_held(root: Path, live: Any) -> None:
    target = Settled(
        "settled-1", "coordinate", "apart", "high", "reader:1", {KEYS["canonical"]: "h"}
    )
    append_settled(live, target)
    agents_merge(root, live, pytest.MonkeyPatch())
    assert not retired(root)
