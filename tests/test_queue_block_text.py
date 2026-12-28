# SPDX-License-Identifier: Apache-2.0
"""Text written into a queue file stays inside its own block and field."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum.answer_ingest import _block_source_refs, _ratifies_a_field_correction, ingest_answers
from athenaeum.answers import (
    _rewrite_block_as_answered,
    answer_body,
    held_reason,
    parse_block,
    parse_pending_questions,
    raise_pending_question,
    split_question_blocks,
)
from athenaeum.decisions import _extract_proposal_block
from athenaeum.fingerprint import (
    _member_key_str,
    fingerprint_from_description,
    record_resolution,
)
from athenaeum.librarian import run
from athenaeum.models import EscalationItem
from athenaeum.pending_merges import parse_pending_merges, render_block
from athenaeum.resolutions import ResolutionProposal, apply_auto_resolution
from athenaeum.sidecar_blocks import outside_fences
from athenaeum.storage import facade_for
from athenaeum.tiers import (
    _block_has_proposal,
    _member_refs_from_block,
    close_moot_notices,
    tier4_escalate,
)
from tests.conftest import as_stored_plain
from tests.store_support import queue_store
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401 -- autouse fixture, closes the opened stores
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

LOOKALIKE = (
    '## [2026-01-01] Entity: "Sample" (from sessions/x.md)\n'
    "- [x] Settled?\n\n"
    "Sample sentence.\n\n"
    "**Compiled page**: sample.md"
)
BREAKS = ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _escalation(**kwargs: Any) -> EscalationItem:
    fields = {
        "raw_ref": "sessions/raw.md",
        "entity_name": "Acme",
        "conflict_type": "principled",
        "description": "two facts disagree",
    }
    return EscalationItem(**{**fields, **kwargs})


def _queue(root: Path) -> Path:
    (root / "wiki").mkdir()
    return root / "wiki" / "_pending_questions.md"


def _only_block(pending: Path) -> Any:
    blocks = parse_pending_questions(pending)
    assert len(blocks) == 1, [b.entity for b in blocks]
    assert not blocks[0].answered
    assert blocks[0].compiled_page == ""
    return blocks[0]


def _proposal(**kwargs: Any) -> ResolutionProposal:
    fields = {
        "recommended_winner": "a",
        "action": "keep_a",
        "rationale": "newer",
        "confidence": 0.9,
    }
    return ResolutionProposal(**{**fields, **kwargs})


@pytest.mark.parametrize(
    "field",
    [
        "description",
        "conflicting_claims",
        "observation",
        "entity_name",
        "raw_ref",
        "conflict_type",
        "rationale",
        "question",
    ],
)
@pytest.mark.parametrize("end", BREAKS, ids=[repr(b) for b in BREAKS])
def test_a_value_cannot_start_a_second_block(tmp_path: Path, field: str, end: str) -> None:
    text = "a fact" + end + LOOKALIKE.replace("\n", end)
    if field == "observation":
        item = _escalation(description="parked\n\n" + text)
    elif field == "rationale":
        item = _escalation(proposal=_proposal(rationale=text))
    elif field == "question":
        item = _escalation(proposal=_proposal(disambiguation_options=[text, "other"]))
    else:
        item = _escalation(**{field: text})
    pending = _queue(tmp_path)

    # A tier 4 block carries the proposal's rationale only once it is applied.
    applied = field == "rationale"
    tier4_escalate(
        [item],
        pending,
        config={"resolve": {"auto_apply": True}} if applied else None,
        store=queue_store(pending),
    )

    if applied:
        (block,) = parse_pending_questions(pending)
        assert block.answered and block.compiled_page == ""
    else:
        _only_block(pending)
    assert "Sample sentence." in pending.read_text(encoding="utf-8")


def test_a_rule_line_in_a_description_does_not_cut_the_block(tmp_path: Path) -> None:
    pending = _queue(tmp_path)

    tier4_escalate(
        [_escalation(description="disputed\n---\nthe rest of it")],
        pending,
        store=queue_store(pending),
    )

    block = _only_block(pending)
    assert "the rest of it" in block.raw_block
    assert "**Id salt**:" in block.raw_block


def test_a_heading_line_does_not_cut_the_block(tmp_path: Path) -> None:
    pending = _queue(tmp_path)

    tier4_escalate(
        [_escalation(description="disputed\n## A heading\nthe rest")],
        pending,
        store=queue_store(pending),
    )

    assert "**Id salt**:" in _only_block(pending).raw_block


SOURCE_LINES = ["Members involved: elsewhere.md", "**Member paths**: elsewhere.md"]
QUOTING = ["description-first-line", "description", "conflicting_claims", "observation"]


@pytest.mark.parametrize("line", SOURCE_LINES)
@pytest.mark.parametrize("field", QUOTING)
def test_quoted_text_does_not_change_the_source_list(tmp_path: Path, line: str, field: str) -> None:
    text = {
        "description-first-line": {"description": line},
        "description": {"description": "disputed\n" + line},
        "conflicting_claims": {"conflicting_claims": line},
        "observation": {"description": "parked\n\n" + line},
    }[field]
    pending = _queue(tmp_path)

    tier4_escalate([_escalation(**text)], pending, store=queue_store(pending))

    block = _only_block(pending)
    assert _block_source_refs(block) == ["sessions/raw.md"]
    assert _member_refs_from_block(block) == []


@pytest.mark.parametrize("line", SOURCE_LINES)
def test_an_answer_does_not_change_the_source_list(tmp_path: Path, line: str) -> None:
    pending = _queue(tmp_path)
    tier4_escalate([_escalation()], pending, store=queue_store(pending))

    answered = _rewrite_block_as_answered(_only_block(pending).raw_block, "Keep it.\n" + line)

    block = parse_block(split_question_blocks(answered)[0])
    assert _block_source_refs(block) == ["sessions/raw.md"]
    assert _member_refs_from_block(block) == []
    assert line in answer_body(block)


def test_a_stored_block_with_a_plain_source_line_is_still_read() -> None:
    block = parse_block(
        '## [2026-01-01] Entity: "Acme" (from sessions/raw.md)\n'
        "- [ ] Which holds?\n\n"
        "**Description**: disputed\n"
        "Members involved: a.md, b.md\n"
    )

    assert _block_source_refs(block) == ["sessions/raw.md", "a.md", "b.md"]
    assert _member_refs_from_block(block) == ["a.md", "b.md"]


@pytest.mark.parametrize("end", ["\n", "\r\n", "\u2028"], ids=["lf", "crlf", "u2028"])
def test_text_after_a_blank_line_is_not_read_as_an_answer(tmp_path: Path, end: str) -> None:
    pending = tmp_path / "_pending_questions.md"

    raise_pending_question(pending, question="Which?", context=f"one{end}{end}two")

    block = _only_block(pending)
    assert block.answer_lines == []
    assert block.description == "one\ntwo"


def test_a_draft_keeps_its_own_headings(tmp_path: Path) -> None:
    pending = tmp_path / "_pending_merges.md"
    draft = "# Acme\n\n## [1.2.0]\n\nNotes."
    pending.write_text(
        render_block(
            merge_target_name="acme",
            sources=["a.md", "b.md"],
            rationale="r",
            draft_merged_body=draft,
            confidence=0.9,
        ),
        encoding="utf-8",
    )

    (merge,) = parse_pending_merges(pending)

    assert merge.draft_merged_body.strip() == draft


def test_a_raised_question_keeps_its_context_in_one_block(tmp_path: Path) -> None:
    pending = tmp_path / "_pending_questions.md"

    result = raise_pending_question(
        pending, question="Which?\n" + LOOKALIKE, context="ctx\n" + LOOKALIKE
    )

    assert result["ok"]
    _only_block(pending)


def test_an_answer_cannot_start_a_second_block(tmp_path: Path) -> None:
    pending = _queue(tmp_path)
    tier4_escalate([_escalation()], pending, store=queue_store(pending))
    raw = _only_block(pending).raw_block

    answer = "Keep it.\n---\n## A heading\n" + LOOKALIKE
    answered = _rewrite_block_as_answered(raw, answer)

    blocks = split_question_blocks(answered)
    assert len(blocks) == 1
    assert "Sample sentence." in blocks[0]
    assert parse_block(blocks[0]).compiled_page == ""


def test_an_auto_answer_cannot_start_a_second_block(tmp_path: Path) -> None:
    pending = _queue(tmp_path)
    tier4_escalate([_escalation()], pending, store=queue_store(pending))
    raw = _only_block(pending).raw_block
    proposal = ResolutionProposal(
        recommended_winner="a",
        action="not_a_conflict",  # type: ignore[arg-type]
        rationale="fine\n---\n" + LOOKALIKE,
        confidence=1.0,
    )

    blocks = split_question_blocks(apply_auto_resolution(raw, proposal, model="m"))

    assert len(blocks) == 1
    assert parse_block(blocks[0]).compiled_page == ""


@pytest.mark.parametrize("field", ["rationale", "draft_merged_body", "merge_target_name"])
def test_a_merge_proposal_stays_one_block(tmp_path: Path, field: str) -> None:
    lookalike = '## [2026-01-01] Merge: "other"\n- [x] Approve this merge? Sources: a.md'
    values = {
        "merge_target_name": "acme",
        "sources": ["a.md", "b.md"],
        "rationale": "same subject",
        "draft_merged_body": "# Acme",
        "confidence": 0.9,
    }
    values[field] = f"text\n---\n{lookalike}"
    pending = tmp_path / "_pending_merges.md"
    pending.write_text("# Pending Merges\n\n" + render_block(**values) + "\n", encoding="utf-8")

    (merge,) = parse_pending_merges(pending)

    assert not merge.resolved
    assert merge.sources == ["a.md", "b.md"]


QUOTED_HEADER = '## [2026-01-01] Entity: "Other" (from sessions/x.md)\n- [x] Settled?'


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("where", ["note", "model-text", "description"])
def test_a_compile_keeps_lookalike_text_in_one_open_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, where: str
) -> None:
    note = "Acme Corp conflicting update.\n" + (QUOTED_HEADER + "\n" if where == "note" else "")
    root = _seed_root(tmp_path, "root", [note], with_acme=True)
    reply = {
        "note": "ESCALATE: disputed",
        "model-text": f"ESCALATE: disputed\n---\n{QUOTED_HEADER}",
        "description": f"ESCALATE: disputed\n{QUOTED_HEADER}",
    }[where]

    def responder(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return reply
        return _scripted_responder(params)

    client = _FakeClient(responder, allow_sync=not batch)
    _clean_env(monkeypatch)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    _patch_uids(monkeypatch)
    store = _store_over(root)
    assert run(store, batch_mode=batch) == 0
    pending = root / "wiki" / "_pending_questions.md"

    blocks = parse_pending_questions(pending)
    assert [(b.entity, b.answered) for b in blocks] == [("acme corp", False)]


@pytest.mark.parametrize("quoted", ["waived", "held \u2014 quoted reason", ""])
def test_a_quoted_write_back_stamp_does_not_handle_an_answer(tmp_path: Path, quoted: str) -> None:
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()
    stamp = f"**Write-back**: {quoted}" if quoted else "plain words"
    tier4_escalate([_escalation(conflicting_claims=stamp)], pending, store=queue_store(pending))
    answered = _rewrite_block_as_answered(_only_block(pending).raw_block, "Keep it.")
    pending.write_text("# Pending Questions\n\n" + answered, encoding="utf-8")
    assert held_reason(parse_pending_questions(pending)[0]) is None
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    ingest_answers(pending, _store_over(tmp_path))

    (block,) = parse_pending_questions(pending)
    assert "no source ref resolved" in (held_reason(block) or "")


def test_bold_text_in_a_description_stays_in_it(tmp_path: Path) -> None:
    pending = _queue(tmp_path)

    tier4_escalate(
        [_escalation(description="one\n**bold** words\nthree")], pending, store=queue_store(pending)
    )

    block = _only_block(pending)
    assert block.answer_lines == []
    assert block.description.endswith("three")


@pytest.mark.parametrize("field", ["conflicting_claims", "observation"])
def test_quoted_text_is_not_shown_as_a_recommendation(tmp_path: Path, field: str) -> None:
    text = "**Proposed resolution**: keep_b\n**Rationale**: sample"
    if field == "observation":
        item = _escalation(description="parked\n\n" + text)
    else:
        item = _escalation(conflicting_claims=text)
    pending = _queue(tmp_path)

    tier4_escalate([item], pending, store=queue_store(pending))

    assert _extract_proposal_block(_only_block(pending).raw_block) == ""


def _held_store(tmp_path: Path, answer: str) -> tuple[Path, Path, Any]:
    root = tmp_path / "knowledge"
    for name in ("wiki", "raw"):
        (root / name).mkdir(parents=True)
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Sample" (from sessions/gone.md)\n'
        "- [x] Which is right?\n\n**Conflict type**: factual\n"
        f"**Description**: Two notes disagree.\n\n{answer}\n",
        encoding="utf-8",
    )
    return root, pending, facade_for(root, {})


def test_a_fence_that_never_closes_does_not_hide_the_engines_own_line(
    tmp_path: Path,
) -> None:
    root, pending, store = _held_store(tmp_path, "the first one\n\n```\nan unfinished block")

    for _ in range(4):
        ingest_answers(pending, store)

    assert pending.read_text(encoding="utf-8").count("**Write-back**: held") == 1
    notes = root / "raw" / "answers"
    assert len(list(notes.glob("*.md"))) == 1

    pending.write_text(
        pending.read_text(encoding="utf-8").replace(
            "**Write-back**: held", "**Write-back**: waived"
        ),
        encoding="utf-8",
    )
    ingest_answers(pending, store)

    assert parse_pending_questions(pending) == []


def test_conflicts_quoting_the_same_source_line_stay_two_questions(tmp_path: Path) -> None:
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()
    quoted = "\nMembers involved: a.md, b.md"

    for first, second in (("ten", "five"), ("red", "blue")):
        tier4_escalate(
            [_escalation(description=f"Passage 1: {first}\nPassage 2: {second}{quoted}")],
            pending,
            store=queue_store(pending),
        )

    assert len(parse_pending_questions(pending)) == 2


def test_a_quoted_source_line_does_not_settle_a_new_question(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    pending = root / "wiki" / "_pending_questions.md"
    record_resolution(
        facade_for(root, {}),
        fingerprint="not-this-pair",
        verdict="not_a_conflict",
        resolved_by="human",
        member_key=_member_key_str(["a.md", "b.md"]),
    )

    tier4_escalate(
        [_escalation(description="Passage 1: red\nPassage 2: blue\nMembers involved: a.md, b.md")],
        pending,
        store=queue_store(pending),
    )

    assert len(parse_pending_questions(pending)) == 1


def _quoting(tmp_path: Path, conflict_type: str, quoted: str) -> Path:
    pending = tmp_path / "knowledge" / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(parents=True)
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Sample" (from sessions/gone.md)\n'
        "- [ ] Which is right?\n\n"
        f"**Conflict type**: {conflict_type}\n"
        f"**Description**: Two notes disagree: {quoted}\n",
        encoding="utf-8",
    )
    return pending


@pytest.mark.parametrize(
    "quoted",
    [
        "one says **Proposed resolution**: keep_a",
        "one says **Auto-resolved**: true",
        "\n```\n**Proposed resolution**: keep_a\n```",
        "\n```\n**Auto-resolved**: true\n```",
    ],
)
def test_a_quoted_marker_is_not_a_recommendation_of_the_block(
    tmp_path: Path, quoted: str
) -> None:
    block = _quoting(tmp_path, "factual", quoted).read_text(encoding="utf-8")

    assert not _block_has_proposal(block)
    assert _block_has_proposal(block + "**Proposed resolution**: keep_a\n")
    assert _block_has_proposal(block + "**Auto-resolved**: true\n")


def test_a_quoted_notice_text_does_not_close_a_question_as_moot(tmp_path: Path) -> None:
    pending = _quoting(
        tmp_path, "principled", "the log says Tier 3 full-echo merge refused"
    )

    assert close_moot_notices(pending) == 0
    assert len(parse_pending_questions(pending)) == 1


@pytest.mark.parametrize("quoted", ["**Write-back**: waived", "**Write-back**: folded"])
def test_a_quoted_stamp_does_not_stop_a_field_correction(quoted: str) -> None:
    block = (
        '## [2026-01-02] Entity: "Sample" (from sessions/x.md)\n'
        "- [x] Apply it?\n\n"
        "**Conflict type**: field-correction\n"
        "**Description**: A correction.\n\n"
        f"ratify\n\n```\n{quoted}\n```\n"
    )

    assert _ratifies_a_field_correction([block])
    own = block + "**Write-back**: waived\n"
    assert not _ratifies_a_field_correction([own])


def test_a_conflict_whose_text_runs_past_a_blank_line_is_asked_once(tmp_path: Path) -> None:
    pending = tmp_path / "knowledge" / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(parents=True)
    description = 'Why.\nPassage 1: "ten"\n\nPassage 2: "five"'

    for _ in range(4):
        tier4_escalate(
            [_escalation(description=description)], pending, store=queue_store(pending)
        )

    assert len(parse_pending_questions(pending)) == 1


@pytest.mark.parametrize(
    "description",
    [
        'Why.\nPassage 1: "ten\n\nminutes"\nPassage 2: "five"',
        'Why.\nPassage 1: "ten"\n\nPassage 2: "five"',
        'Why.\n\nPassage 1: "ten"\nPassage 2: "five"',
    ],
    ids=["inside-a-passage", "between", "after-the-reason"],
)
@pytest.mark.parametrize("recorded_by", ["older", "this"])
def test_a_settled_pair_stays_settled_past_a_blank_line(
    recorded_by: str, description: str, tmp_path: Path
) -> None:
    root = tmp_path / "knowledge"
    pending = root / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(parents=True)
    item = _escalation(description=description, conflict_type="factual")
    if recorded_by == "older":
        fingerprint = fingerprint_from_description(description, "factual")
    else:
        tier4_escalate([item], pending, store=queue_store(pending))
        (block,) = parse_pending_questions(pending)
        fingerprint = block.fingerprint
        pending.write_text("# Pending Questions\n", encoding="utf-8")
    assert fingerprint
    record_resolution(
        facade_for(root, {}),
        fingerprint=fingerprint,
        verdict="not_a_conflict",
        resolved_by="human",
    )

    tier4_escalate([item], pending, store=queue_store(pending))

    assert parse_pending_questions(pending) == []


def test_two_texts_that_differ_after_a_blank_line_are_two_questions(tmp_path: Path) -> None:
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()

    for tail in ("the first page", "the second page"):
        tier4_escalate(
            [_escalation(description=f"Why it was parked.\n\n{tail}")],
            pending,
            store=queue_store(pending),
        )

    assert len(parse_pending_questions(pending)) == 2


def test_an_older_block_that_names_members_is_not_asked_again(tmp_path: Path) -> None:
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()
    description = "Passage 1: ten\nPassage 2: five\nMembers involved: a.md, b.md"
    tier4_escalate(
        [_escalation(description=description)], pending, store=queue_store(pending)
    )
    as_stored_plain(pending)

    tier4_escalate(
        [_escalation(description=description)], pending, store=queue_store(pending)
    )

    assert len(parse_pending_questions(pending)) == 1


def test_a_write_back_line_without_its_note_does_not_count_after_an_open_fence() -> None:
    text = "- [x] q\n```\nquoted\n**Write-back**: waived\nmore"
    noted = "- [x] q\n```\nquoted\n**Write-back**: waived\n**Noted**: 1a2b"

    assert "waived" not in outside_fences(text)
    assert "waived" in outside_fences(noted)


def test_a_third_passage_is_not_hidden_by_a_settled_pair(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    pending = root / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(parents=True)
    pair = 'Passage 1: "ten"\nPassage 2: "five"'
    record_resolution(
        facade_for(root, {}),
        fingerprint=fingerprint_from_description(pair, "factual"),
        verdict="not_a_conflict",
        resolved_by="human",
    )

    tier4_escalate(
        [_escalation(description=pair + '\nPassage 3: "seven"', conflict_type="factual")],
        pending,
        store=queue_store(pending),
    )

    assert len(parse_pending_questions(pending)) == 1
