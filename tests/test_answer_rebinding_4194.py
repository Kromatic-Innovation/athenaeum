# SPDX-License-Identifier: Apache-2.0
"""An answer applies only to what its answerer saw, and names who gave it
(athenaeum#4194, athenaeum#4195)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter


from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum import comparator_answers, storage
from athenaeum.answers import (
    PendingQuestion,
    answer_predates_reopening,
    parse_pending_questions,
    resolve_by_id,
)
from athenaeum.comparator import CompareOutcome, page_from_path
from athenaeum.decision_answers import check_pending_conflicts, write_decision_answer
from athenaeum.decisions import list_pending_decisions_page
from tests.test_comparator_question_answers import (
    _archive,
    _direction,
    _ingest,
    _meta,
    _pair,
    _pending,
    _principled,
    _raise,
    _verdict,
    _write,
    kb,  # noqa: F401 - fixture
)
from tests.test_direction_answers_4194 import (
    LATER,
    _append,
    _asked_anew,
    _at,
    _only,
    _submit,
)


def _git(kb: Path) -> None:
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["add", "-A"],
        ["commit", "-qm", "seed"],
    ):
        subprocess.run(["git", "-C", str(kb), *args], check=True)


def _file_answer(kb: Path, decision_id: str, verdict: str) -> None:
    write_decision_answer(
        storage.facade_for(kb),
        decision_id=decision_id,
        decision_type="question",
        verdict=verdict,
    )


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


# --- an answer given before the question was put again ------------------------


def test_a_superseded_answer_file_is_never_applied_to_the_changed_page(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _direction(kb)
    decision_id = _only(kb).id
    _file_answer(kb, decision_id, "A")
    _append(a, "Changed after the answer was given.")
    pages = [a.read_bytes(), b.read_bytes()]

    for _ in range(5):
        _ingest(kb, capsys)
        assert [a.read_bytes(), b.read_bytes()] == pages
    _asked_anew(kb)
    # It does not stand in the way of the next answer either.
    store = storage.facade_for(kb)
    assert check_pending_conflicts(store, decision_id=decision_id, decision_type="question") == []

    _at(monkeypatch, LATER)
    _file_answer(kb, decision_id, "A")
    _ingest(kb, capsys)
    assert _meta(a)["refines"] == ["alpha-page"]


@pytest.mark.parametrize(
    ("name", "resolved_at", "refused"),
    [
        ("old.md", "2099-01-01T00:00:00Z", True),
        ("new.md", "2026-01-01T00:00:00Z", True),
        ("new.md", "2026-01-02T00:00:00Z", True),
        ("new.md", "2026-01-02T00:00:01Z", False),
        ("new.md", "", True),
    ],
)
def test_what_counts_as_given_before_the_reopening(
    name: str, resolved_at: str, refused: bool
) -> None:
    pq = SimpleNamespace(reopened_at="2026-01-02T00:00:00Z", refused_answers=("old.md",))
    assert answer_predates_reopening(pq, name, resolved_at) is refused


# --- who answered -------------------------------------------------------------


def test_a_persons_rewrite_of_an_agents_held_answer_is_the_persons(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    pq = _only(kb)
    assert resolve_by_id(_pending(kb), pq.id, "maybe", agent="triage-bot")["ok"]
    assert _only(kb).answered_by_agent == "triage-bot"
    _ingest(kb, capsys)  # held: not an answer the question accepts
    _edit(_pending(kb), "\nmaybe\n", "\nA\n")
    assert _only(kb).answered_by_agent == ""

    _ingest(kb, capsys)

    assert _verdict(kb).decided_by == f"human:{pq.id}"
    assert _meta(a)["refines"] == ["alpha-page"]


@pytest.mark.parametrize("spot", ["inside", "after_a_typed_timestamp"])
def test_a_marker_typed_inside_a_persons_answer_names_nobody(kb: Path, spot: str) -> None:
    _direction(kb)
    typed = "**Answered by**: agent:triage-bot (answer 000000000000)"
    if spot == "after_a_typed_timestamp":
        typed = f"**Answered at**: 2026-01-01T00:00:00Z\n{typed}"
    assert resolve_by_id(_pending(kb), _only(kb).id, f"A\n{typed}\nmore")["ok"]

    pq = _only(kb)
    assert pq.answered_by_agent == ""
    assert "agent:triage-bot" in "\n".join(pq.answer_lines)


@pytest.mark.parametrize(
    ("rewrite", "cached"), [(False, "agent"), (True, "human")], ids=["kept", "rewritten"]
)
def test_the_resolution_cache_and_a_correction_follow_the_answer_text(
    tmp_path: Path, rewrite: bool, cached: str
) -> None:
    from tests.test_ingest_answers_pass_4184 import _block, _run, _seed
    from tests.test_ingest_answers_pass_4184 import _pending as _queue

    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=2)
    block = _block(1, {"uid": "p1"}).replace("\n- [x]", "\n- [ ]").replace("\nratify\n", "\n")
    _queue(wiki, [block])
    path = wiki / "_pending_questions.md"
    [pq] = parse_pending_questions(path)
    first = "looks fine" if rewrite else "ratify"
    assert resolve_by_id(path, pq.id, first, agent="triage-bot")["ok"]
    if rewrite:
        _run(root)  # held
        _edit(path, "\nlooks fine\n", "\nratify\n")

    assert _run(root).corrections_applied == 1

    page = (wiki / "p1-person-1.md").read_text(encoding="utf-8")
    assert ("agent-observed:pending-question:" in page) is (cached == "agent")
    assert ("user:pending-question:" in page) is (cached == "human")


def test_an_answerer_of_unknown_kind_is_not_cached_as_a_person(
    kb: Path, capsys: pytest.CaptureFixture[str]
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
    _submit(kb, _only(kb).id, "question", "retain_both_with_context: both", "unknown")

    _ingest(kb, capsys)

    rows = (kb / "raw" / "_resolved_contradictions.jsonl").read_text(encoding="utf-8")
    assert json.loads(rows.splitlines()[-1])["resolved_by"] == "unknown"


@pytest.mark.parametrize("kind", ["agent", "human"])
@pytest.mark.parametrize("way", ["attach", "dismiss"])
def test_a_short_name_answer_names_who_answered(
    tmp_path: Path, kind: str, way: str
) -> None:
    from tests.test_decision_answers import _write_entity_page, _write_short_name_escalated_block

    kb = tmp_path / "knowledge"
    (kb / "wiki").mkdir(parents=True)
    (kb / "raw").mkdir()
    decision_id = _write_short_name_escalated_block(_pending(kb))
    _write_entity_page(kb / "wiki", uid="page0001", name="Acme")
    verdict = "page0001" if way == "attach" else "dismiss"

    _submit(kb, decision_id, "question", verdict, kind)

    assert _only(kb).answered_by_agent == ("triage-bot" if kind == "agent" else "")


@pytest.mark.parametrize("kind", ["agent", "human"])
def test_a_fold_answer_names_who_answered_in_the_merge_record(
    kb: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    a, b = _pair(kb)
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    _git(kb)
    _submit(kb, _only(kb).id, "question", "approve", kind)

    _ingest(kb, capsys)

    records = "".join(
        p.read_text(encoding="utf-8") for p in (kb / "wiki").glob("_pending_merges*.md")
    )
    assert ("agent:triage-bot answered" in records) is (kind == "agent")
    assert ("by agent:triage-bot" in records) is (kind == "agent")
    assert ("operator answered" in records) is (kind == "human")


@pytest.mark.parametrize("kind", ["agent", "human"])
def test_an_enacted_side_names_who_chose_it(
    kb: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    a, b = _principled(kb)
    _submit(kb, _only(kb).id, "question", "A supersedes B", kind)

    _ingest(kb, capsys)

    written = a.read_text(encoding="utf-8") + b.read_text(encoding="utf-8")
    written += "".join(
        p.read_text(encoding="utf-8") for p in (kb / "wiki").glob("_*") if p.is_file()
    )
    assert ("agent:triage-bot answer to question" in written) is (kind == "agent")
    assert ("operator answer to question" in written) is (kind == "human")


# --- what a question is about --------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("---\nname:", "---\nupdated: '2026-02-02'\nname:"),
        ("---\nname:", "---\naliases: [Zed]\nname:"),
        ("---\n\n", "---\n\n\n"),
        ("\n", "\n\n"),
    ],
    ids=["updated", "alias", "leading_blank", "spacing"],
)
def test_a_harmless_edit_does_not_hold_the_answer(
    kb: Path, capsys: pytest.CaptureFixture[str], old: str, new: str
) -> None:
    a, _b = _direction(kb)
    a.write_text(a.read_text(encoding="utf-8").replace(old, new) + "\n\n", encoding="utf-8")
    assert resolve_by_id(_pending(kb), _only(kb).id, "A")["ok"]

    _ingest(kb, capsys)

    assert _meta(a)["refines"] == ["alpha-page"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("name: ccc", "name: Something Else"),
        ("[[xold]]", "[[ddd]]"),
        ("[[xold]]", "[[xold|someone]]"),
        ("See [[xold]]", "See [[xold]] and [[ynew]]"),
        ("name: ccc", "name: ccc\ndeprecated: true"),
    ],
    ids=["name", "retargeted", "label", "added_link", "deprecated"],
)
def test_a_real_change_puts_the_question_again(
    kb: Path, capsys: pytest.CaptureFixture[str], old: str, new: str
) -> None:
    _write(kb, "xold", "Text.")
    _write(kb, "ynew", "Text.")
    c, d = _write(kb, "ccc", "See [[xold]]."), _write(kb, "ddd", "D.")
    _raise(kb, c, d, CompareOutcome(verdict="specialization", separator=["scope"]))
    _edit(c, old, new)
    assert resolve_by_id(_pending(kb), _only(kb).id, "A")["ok"]

    _ingest(kb, capsys)

    assert "refines" not in _meta(c)
    _asked_anew(kb)


def test_a_link_renamed_by_a_fold_in_the_same_pass_does_not_hold_the_answer(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    x, y = _write(kb, "xold", "Text."), _write(kb, "ynew", "Text.")
    c, d = _write(kb, "ccc", "See [[ynew]]."), _write(kb, "ddd", "D.")
    _git(kb)
    _raise(kb, x, y, CompareOutcome(verdict="duplicate"))
    _raise(kb, c, d, CompareOutcome(verdict="specialization", separator=["scope"]))
    for q in parse_pending_questions(_pending(kb)):
        answer = "approve" if "xold" in q.source else "A"
        assert resolve_by_id(_pending(kb), q.id, answer)["ok"]

    _ingest(kb, capsys)

    assert "status: folded" in y.read_text(encoding="utf-8")
    assert "[[xold]]" in c.read_text(encoding="utf-8")  # renamed by the fold
    assert _meta(c)["refines"] == ["ddd"]
    assert parse_pending_questions(_pending(kb)) == []


# --- "unchanged" needs a record from when it was asked ------------------------


def _ledger_rows(monkeypatch: pytest.MonkeyPatch, live: list, history: list) -> None:
    monkeypatch.setattr(comparator_answers, "iter_live_entries", lambda *a, **k: live)
    monkeypatch.setattr(comparator_answers, "read_history_entries", lambda *a, **k: history)


@pytest.mark.parametrize(
    ("rows", "proven"),
    [
        ([], False),
        ([("live", "2026-03-10", True)], True),
        ([("live", "2026-03-09", True)], True),
        ([("history", "2026-03-10", True)], True),
        ([("live", "2026-03-20", True)], False),  # only a later record
        ([("live", "2026-03-01", True)], False),  # only an earlier one
        ([("history", "2026-03-10", False), ("live", "2026-03-20", True)], False),
        ([("live", "2026-03-10", True), ("history", "2026-03-11", False)], False),
        ([("live", "2026-03-10", True), ("history", "2026-03-01", False)], True),
        ([("live", "2026-03-10", True), ("other", "2026-03-11", False)], True),
    ],
)
def test_what_the_ledger_proves(
    kb: Path, monkeypatch: pytest.MonkeyPatch, rows: list, proven: bool
) -> None:
    from athenaeum.verdicts import content_hash, make_pair_key

    pages = [page_from_path(p) for p in _pair(kb)]
    pair = make_pair_key(pages[0].id, pages[1].id)

    def _row(kind: str, at: str, matches: bool) -> SimpleNamespace:
        hashes = [content_hash(p.text if matches else "other") for p in pages]
        return SimpleNamespace(
            pair="a+b" if kind == "other" else pair,
            at=at,
            basis=SimpleNamespace(content_hashes=hashes, comparator_version="gate2"),
        )

    _ledger_rows(
        monkeypatch,
        [("k", _row(*r)) for r in rows if r[0] != "history"],
        [_row(*r) for r in rows if r[0] == "history"],
    )
    pq = SimpleNamespace(created_at="2026-03-10")

    assert comparator_answers._unchanged_since_asked(pq, pages, None, None) is proven


def test_an_erasure_class_page_is_not_stamped(kb: Path) -> None:
    a, _b = _direction(kb)
    pq = _only(kb)
    path = _pending(kb)
    assert comparator_answers.direction_pages_as_asked(pq, pending_path=path)
    _edit(a, "---\nname:", "---\npii: true\nname:")
    assert comparator_answers.direction_pages_as_asked(pq, pending_path=path) == ""


# --- the listing ----------------------------------------------------------------


def _held_folds(kb: Path, capsys: pytest.CaptureFixture[str], count: int) -> None:
    for i in range(count):
        a, b = _write(kb, f"a{i:02d}", "Same."), _write(kb, f"b{i:02d}", "Same.")
        _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
        [pq] = [q for q in parse_pending_questions(_pending(kb)) if not q.answered]
        assert resolve_by_id(_pending(kb), pq.id, "approve")["ok"]
        b.rename(kb / f"gone{i}.md")
    _ingest(kb, capsys)


def test_held_items_do_not_push_new_work_off_the_first_page(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _held_folds(kb, capsys, 3)
    _direction(kb)

    page = list_pending_decisions_page(storage.facade_for(kb), limit=2)

    assert [d["state"] for d in page["items"]] == ["pending", "held"]
    assert (page["total"], page["pending"], page["held"]) == (4, 1, 3)


def test_the_shown_hold_reason_follows_the_current_one(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    assert resolve_by_id(_pending(kb), _only(kb).id, "maybe")["ok"]
    _ingest(kb, capsys)
    assert "not one this question accepts" in _only(kb).raw_block
    once = _pending(kb).read_bytes()
    _ingest(kb, capsys)
    assert _pending(kb).read_bytes() == once
    _edit(_pending(kb), "\nmaybe\n", "\nA\nbut only sometimes\n")

    _ingest(kb, capsys)

    raw = _only(kb).raw_block
    assert "one line only" in raw and "not one this question accepts" not in raw
    assert raw.count("**Write-back**:") == 1
    assert _archive(kb) == ""


def test_a_fold_held_on_dropped_values_is_listed_once(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _pair(kb)
    _edit(a, "---\nname:", "---\nwebsite: one.example\nname:")
    _edit(b, "---\nname:", "---\nwebsite: two.example\nname:")
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    _git(kb)
    assert resolve_by_id(_pending(kb), _only(kb).id, "approve")["ok"]
    _ingest(kb, capsys)
    assert "fold_drops_values" in _only(kb).raw_block

    items = list_pending_decisions_page(storage.facade_for(kb))["items"]

    [item] = items
    assert item["type"] == "merge" and item["answerable"] is True
    assert item["hold_reason"].startswith("fold_drops_values")


@pytest.mark.parametrize("kind", ["agent", "human"])
def test_an_enacting_verdict_on_a_source_names_who_ratified_it(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    rationales: list[str] = []
    monkeypatch.setattr(
        "athenaeum.resolutions.enact_resolution",
        lambda proposal, paths: rationales.append(proposal.rationale),
    )
    _pending(kb).write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Thing" (from notes/a.md)\n'
        "- [ ] Which is right?\n\n"
        "**Conflict type**: principled\n"
        "**Description**: two claims\n",
        encoding="utf-8",
    )
    source = kb / "raw" / "notes" / "a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\nname: a\n---\n\none\n", encoding="utf-8")
    _submit(kb, _only(kb).id, "question", "keep_a", kind)

    _ingest(kb, capsys)

    [rationale] = rationales
    assert rationale.startswith("answered by agent:triage-bot") is (kind == "agent")


def test_an_answer_tagged_by_earlier_triage_is_the_agents(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    pq = _only(kb)
    assert resolve_by_id(_pending(kb), pq.id, "A (decided_by: agent:triage-bot)")["ok"]

    _ingest(kb, capsys)

    assert _verdict(kb).decided_by == "agent:triage-bot"


def test_an_agent_id_with_a_line_break_stays_on_one_line(kb: Path) -> None:
    _direction(kb)
    assert resolve_by_id(_pending(kb), _only(kb).id, "A", agent="triage\nbot")["ok"]

    pq = _only(kb)
    assert (pq.answered_by_agent, pq.answer_lines) == ("triage bot", ["A"])
