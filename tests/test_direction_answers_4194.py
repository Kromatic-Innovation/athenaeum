# SPDX-License-Identifier: Apache-2.0
"""Direction answers are bound to the pages asked about, and an agent's answer
is recorded as the agent's (athenaeum#4194)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter


from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.answers import PendingQuestion, parse_pending_questions, resolve_by_id
from athenaeum.comparator import (
    CompareOutcome,
    asked_fingerprint,
    ledger_outcome,
    page_from_path,
)
from athenaeum.content_hashing import content_hash
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.dimensions import Relation
from athenaeum.storage import RunLock
from athenaeum.triage import _verdict_text_for_submission
from athenaeum.verdict_effects import queue_coordinate_batch
from tests.test_comparator_question_answers import (
    _answer,
    _archive,
    _direction,
    _ingest,
    _meta,
    _pending,
    _principled,
    _recompare,
    _verdict,
    kb,  # noqa: F401 - fixture
)


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + f"\n{text}\n", encoding="utf-8")


LATER = "2099-01-01T00:00:00Z"


def _asked_anew(kb: Path, answer: str = "") -> PendingQuestion:
    """The question is open again, with nothing written and nothing archived."""
    pq = _only(kb)
    assert (pq.answered, pq.answer_lines, _archive(kb)) == (False, [], "")
    assert "**Superseded answer**:" in pq.raw_block and pq.reopened_at
    assert answer in pq.raw_block
    return pq


def _held(kb: Path) -> str:
    [pq] = parse_pending_questions(_pending(kb))
    [line] = [ln for ln in pq.raw_block.splitlines() if ln.startswith("**Write-back**: held")]
    return line


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("answer", ["A", "B", "no conflict"])
def test_an_edit_to_either_page_asks_a_direction_question_again(
    kb: Path, capsys: pytest.CaptureFixture[str], side: int, answer: str
) -> None:
    pages = _direction(kb)
    _append(pages[side], "A new line, added after the question was raised.")
    before = [p.read_bytes() for p in pages]
    _answer(kb, answer)

    _ingest(kb, capsys)

    assert [p.read_bytes() for p in pages] == before
    _asked_anew(kb, answer)
    assert _verdict(kb) is None


def test_a_direction_answer_about_unchanged_pages_is_applied(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    _answer(kb, "A")

    _ingest(kb, capsys)

    assert _meta(a)["refines"] == ["alpha-page"]
    assert parse_pending_questions(_pending(kb)) == []


def test_the_engines_own_edits_do_not_hold_a_direction_answer(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    text = a.read_text(encoding="utf-8")
    a.write_text(
        text.replace("---\n", "---\ncontradictions_detected: true\n", 1), encoding="utf-8"
    )
    _answer(kb, "A")

    _ingest(kb, capsys)

    assert _meta(a)["refines"] == ["alpha-page"]


def test_a_confirm_question_without_a_path_is_bound_too(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.verdict_effects import apply_verdict_effect
    from tests.test_comparator_question_answers import _pair

    a, b = _pair(kb)
    apply_verdict_effect(
        page_from_path(a),
        page_from_path(b),
        CompareOutcome(verdict="specialization", specific_side="a", separator=["scope"]),
        store=storage.facade_for(kb),
    )
    _append(b, "Changed.")
    _answer(kb, "yes")

    _ingest(kb, capsys)

    assert "refines" not in _meta(a)
    _asked_anew(kb)


def _ledger(kb: Path, a: Path, b: Path, *, legacy: bool = True) -> None:
    """What the comparison that raises a question records first.

    A question with no page state was queued before athenaeum#4194, so its row
    is older than athenaeum#4226 too and stores a hash of each whole file.
    *legacy* False keeps the row as written today: a hash of each body.
    """
    with RunLock(kb) as lock:
        ledger_outcome(
            storage.facade_for(kb),
            page_from_path(a),
            page_from_path(b),
            CompareOutcome(verdict="specialization", separator=["scope"]),
            lock=lock,
        )
    if not legacy:
        return
    whole = [content_hash(page_from_path(path).text) for path in (a, b)]
    (month,) = (kb / "wiki" / "_verdicts").glob("*.jsonl")
    rows = [json.loads(line) for line in month.read_text("utf-8").splitlines()]
    rows[-1]["basis"]["content_hashes"] = whole
    month.write_text("".join(json.dumps(row) + "\n" for row in rows), "utf-8")


def _make_legacy(kb: Path) -> None:
    """Remove the line a question queued before athenaeum#4194 does not have."""
    pending = _pending(kb)
    text = pending.read_text(encoding="utf-8")
    stripped = re.sub(r"^\*\*Pages as asked\*\*:.*\n", "", text, flags=re.MULTILINE)
    assert stripped != text
    pending.write_text(stripped, encoding="utf-8")


def _only(kb: Path) -> PendingQuestion:
    [pq] = parse_pending_questions(_pending(kb))
    return pq


def _asked(a: Path, b: Path) -> str:
    pages = sorted((page_from_path(a), page_from_path(b)), key=lambda p: p.id)
    return " ".join(f"{p.id}={asked_fingerprint(p)}" for p in pages)


@pytest.mark.parametrize("changed_first", [False, True], ids=["unchanged", "changed"])
def test_an_open_question_with_no_page_state_is_stamped_on_the_next_pass(
    kb: Path, capsys: pytest.CaptureFixture[str], changed_first: bool
) -> None:
    a, b = _direction(kb)
    before = _only(kb)
    _make_legacy(kb)
    if changed_first:  # between the question and the stamp
        _append(a, "Changed before the next pass.")

    _ingest(kb, capsys)

    stamped = _only(kb)
    assert stamped.pages_as_asked == _asked(a, b)
    assert (stamped.id, stamped.answered, stamped.answer_lines) == (before.id, False, [])
    once = _pending(kb).read_bytes()
    _ingest(kb, capsys)
    assert _pending(kb).read_bytes() == once

    # Answered from here on, it is about the pages as they read at the stamp.
    _answer(kb, "A")
    _ingest(kb, capsys)
    assert _meta(a)["refines"] == ["alpha-page"]


def test_a_stamped_question_is_put_again_after_a_later_edit(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, _b = _direction(kb)
    _make_legacy(kb)
    _ingest(kb, capsys)
    _append(a, "Changed after the stamp.")
    _answer(kb, "A")

    _ingest(kb, capsys)

    assert "refines" not in _meta(a)
    _asked_anew(kb)


@pytest.mark.parametrize("answer", ["A", "no conflict"])
def test_an_answered_question_with_no_page_state_is_applied_when_the_ledger_proves_it(
    kb: Path, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    a, b = _direction(kb)
    _ledger(kb, a, b)
    _make_legacy(kb)
    _answer(kb, answer)

    _ingest(kb, capsys)

    assert parse_pending_questions(_pending(kb)) == []
    assert ("refines" in _meta(a)) is (answer == "A")


@pytest.mark.parametrize(
    "unproven",
    ["page_changed", "no_ledger_entry", "held_already", "agent_answer", "body_hash_row"],
)
def test_an_unprovable_answer_is_superseded_and_the_question_put_again(
    kb: Path, capsys: pytest.CaptureFixture[str], unproven: str
) -> None:
    a, b = _direction(kb)
    if unproven != "no_ledger_entry":
        # A hash of each body does not show the frontmatter is as it was asked.
        _ledger(kb, a, b, legacy=unproven != "body_hash_row")
    before = _only(kb)
    _make_legacy(kb)
    if unproven not in ("no_ledger_entry", "body_hash_row"):
        _append(b, "Changed after the question was raised.")
    if unproven == "agent_answer":
        assert resolve_by_id(_pending(kb), before.id, "A", agent="triage-bot")["ok"]
    else:
        _answer(kb, "A")
    if unproven == "held_already":
        _append(_pending(kb), "**Write-back**: held \u2014 an earlier reason as of then")
    pages = [a.read_bytes(), b.read_bytes()]

    _ingest(kb, capsys)

    again = _only(kb)
    assert [a.read_bytes(), b.read_bytes()] == pages
    assert (again.id, again.answered, again.answer_lines) == (before.id, False, [])
    assert again.pages_as_asked == _asked(a, b)
    assert again.answered_by_agent == ""
    assert "**Superseded answer**: A -- not applied" in again.raw_block
    assert "**Write-back**" not in again.raw_block
    assert _archive(kb) == ""

    _answer(kb, "A")
    _ingest(kb, capsys)
    assert _meta(a)["refines"] == ["alpha-page"]


def test_a_question_put_again_takes_an_answer_from_the_decision_queue(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _direction(kb)
    _make_legacy(kb)
    _answer(kb, "A")
    _ingest(kb, capsys)
    decision_id = _only(kb).id

    _at(monkeypatch, LATER)
    _submit(kb, decision_id, "question", "A", "human")
    _ingest(kb, capsys)

    assert _meta(a)["refines"] == ["alpha-page"]


def _at(monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    """Date the next decision answers *when*."""
    monkeypatch.setattr("athenaeum.decision_answers.now_iso", lambda *_: when)


def _submit(kb: Path, decision_id: str, decision_type: str, verdict: str, kind: str) -> None:
    store = storage.facade_for(kb)
    write_decision_answer(
        store,
        decision_id=decision_id,
        decision_type=decision_type,
        verdict=verdict,
        answerer={"id": "triage-bot" if kind == "agent" else "sam", "kind": kind},
    )
    with RunLock(kb) as lock:
        report = apply_decision_answers(store, lock=lock)
    assert report.applied == 1, [o.message for o in report.outcomes]


@pytest.mark.parametrize("kind", ["agent", "human"])
@pytest.mark.parametrize(
    ("raise_question", "answer"),
    [(_direction, "A"), (_principled, "A supersedes B"), (_principled, "no conflict")],
)
def test_the_verdict_ledger_names_who_answered(
    kb: Path, capsys: pytest.CaptureFixture[str], kind: str, raise_question, answer: str
) -> None:
    raise_question(kb)
    [pq] = parse_pending_questions(_pending(kb))
    _submit(kb, pq.id, "question", answer, kind)

    _ingest(kb, capsys)

    entry = _verdict(kb)
    if kind == "agent":
        assert entry.decided_by == "agent:triage-bot"
        assert entry.basis.authority_basis == f"agent-answer:{pq.id}"
        assert entry.basis.comparator_version == "agent"
        assert "**Answered by**: agent:triage-bot" in _archive(kb)
    else:
        assert entry.decided_by == f"human:{pq.id}"
        assert entry.basis.authority_basis == f"human:{pq.id}"
        assert entry.basis.comparator_version == "human"
        assert "**Answered by**" not in _archive(kb)


def test_an_agent_ruling_lapses_when_a_page_changes_and_holds_while_unchanged(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _principled(kb)
    [pq] = parse_pending_questions(_pending(kb))
    _submit(kb, pq.id, "question", "no conflict", "agent")
    _ingest(kb, capsys)

    assert _recompare(kb, a, b)["skipped"] == "fresh"
    _append(a, "Changed.")
    assert _recompare(kb, a, b)["skipped"] != "fresh"


@pytest.mark.parametrize("kind", ["agent", "human"])
def test_the_resolution_cache_names_who_answered(
    kb: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    pending = _pending(kb)
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Thing" (from notes/a.md)\n'
        "- [ ] Which is right?\n\n"
        "**Conflict type**: principled\n"
        "**Description**: two claims\n"
        "Passage 1: one\n"
        "Passage 2: two\n"
        "**Fingerprint**: abc123\n",
        encoding="utf-8",
    )
    source = kb / "raw" / "notes" / "a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\nname: a\n---\n\none\n", encoding="utf-8")
    [pq] = parse_pending_questions(pending)
    _submit(kb, pq.id, "question", "retain_both_with_context: both", kind)

    _ingest(kb, capsys)

    rows = (kb / "raw" / "_resolved_contradictions.jsonl").read_text(encoding="utf-8")
    assert json.loads(rows.splitlines()[-1])["resolved_by"] == kind
    notes = [p.read_text(encoding="utf-8") for p in (kb / "raw" / "answers").glob("*.md")]
    assert any("answered_by: agent:triage-bot" in n for n in notes) is (kind == "agent")


@pytest.mark.parametrize(
    "subjects",
    [("project-x", "project-y"), ("project-x", "project-x")],
    ids=["different", "same-raises-scope"],
)
@pytest.mark.parametrize("kind", ["agent", "human"])
def test_a_coordinate_answer_names_who_answered(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    subjects: tuple[str, str],
) -> None:
    if subjects[0] == subjects[1]:  # leaves scope unknown, ledgered in the same pass
        monkeypatch.setattr(
            "athenaeum.comparator.gate1_separator_relations",
            lambda *a, **k: {"scope": Relation.UNKNOWN},
        )
    for name, body in (("one-page", "Alpha."), ("two-page", "Beta.")):
        (kb / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\n---\n\n{body}\n", encoding="utf-8"
        )
    queue_coordinate_batch(
        [
            {
                "pair_key": "one-page+two-page",
                "conflict_type": "ambiguous",
                "request": {
                    "question": "Do these differ by subject?",
                    "dimensions": ["subject"],
                    "sides": {
                        "a": {"id": "one-page", "title": "one"},
                        "b": {"id": "two-page", "title": "two"},
                    },
                },
            }
        ],
        store=storage.facade_for(kb),
        config={},
    )
    [pq] = parse_pending_questions(_pending(kb))
    dimensions = {"subject": {"one-page": subjects[0], "two-page": subjects[1]}}
    verdict = json.dumps({"answers": [{"pair": "one-page+two-page", "dimensions": dimensions}]})
    _submit(kb, pq.id, "coordinate", verdict, kind)

    from athenaeum.verdicts import lookup_pair, make_pair_key

    entry = lookup_pair(storage.facade_for(kb), make_pair_key("one-page", "two-page"))
    assert entry is not None
    if kind == "agent":
        assert entry.decided_by == "agent:triage-bot"
        assert entry.basis.authority_basis == f"agent-batch:{pq.id}"
    else:
        assert not entry.decided_by.startswith("agent:")
        assert entry.basis.authority_basis == f"human-batch:{pq.id}"
    [block] = [q for q in parse_pending_questions(_pending(kb)) if q.id == pq.id]
    assert block.answered_by_agent == ("triage-bot" if kind == "agent" else "")


def test_triage_submits_a_comparator_answer_verbatim() -> None:
    from athenaeum.triage import TriageResolution

    item = {"type": "question", "payload": {"source": "comparator:a+b"}}
    resolution = TriageResolution(verdict="A", ref="x")
    assert _verdict_text_for_submission(item, resolution, "agent:x") == "A"


@pytest.mark.parametrize("kind", ["agent", "human", "unknown"])
def test_a_ratified_correction_is_attributed_to_who_ratified_it(
    tmp_path: Path, kind: str
) -> None:
    from tests.test_ingest_answers_pass_4184 import _block, _pending, _run, _seed

    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=2)
    block = _block(1, {"uid": "p1"})
    if kind != "human":
        block = block.replace("\n- [x]", "\n- [ ]").replace("\nratify\n", "\n")
        _pending(wiki, [block])
        path = wiki / "_pending_questions.md"
        [pq] = parse_pending_questions(path)
        who = {"agent": "triage-bot"} if kind == "agent" else {}
        assert resolve_by_id(path, pq.id, "ratify", unidentified=kind == "unknown", **who)["ok"]
    else:
        _pending(wiki, [block])

    assert _run(root).corrections_applied == 1

    page = (wiki / "p1-person-1.md").read_text(encoding="utf-8")
    # athenaeum#4044: an unknown answerer may be a person who gave no kind, so the
    # value keeps the protected `user` type with a marker saying who is not known.
    assert ("agent-observed:pending-question:" in page) is (kind == "agent")
    assert (":agent:triage-bot" in page) is (kind == "agent")
    assert ("user:pending-question:" in page) is (kind != "agent")
    assert (":answerer-unknown" in page) is (kind == "unknown")
