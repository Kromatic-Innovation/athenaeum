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

from athenaeum import comparator_answers, corrections, storage
from athenaeum.answer_ingest import _CorrectionPass
from athenaeum.answers import (
    answer_body,
    answer_predates_reopening,
    held_reason,
    parse_pending_questions,
    resolve_by_id,
)
from athenaeum.comparator import CompareOutcome, asked_fingerprint, page_from_path
from athenaeum.decision_answers import check_pending_conflicts, write_decision_answer
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions, list_pending_decisions_page
from athenaeum.storage import content_reader_for
from athenaeum.verdicts import iter_live_entries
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
    _make_legacy,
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


def _asked_once(kb: Path) -> None:
    """Mark the question as already asked again, so an unknown answer is held.

    athenaeum#4242 asks once more before holding; these tests are about the hold.
    """
    mark = "**Superseded answer**: x -- not applied: not one of the accepted words\n"
    _edit(_pending(kb), "**Conflict type**", mark + "**Conflict type**")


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
    pq = SimpleNamespace(
        reopened_at="2026-01-02T00:00:00Z", refused_answers=("old.md",), conflict_type="principled"
    )
    assert answer_predates_reopening(pq, name, resolved_at) is refused


# --- who answered -------------------------------------------------------------


def test_a_persons_rewrite_of_an_agents_held_answer_is_the_persons(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    _asked_once(kb)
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


@pytest.mark.parametrize("kind", ["agent", "human", "unknown"])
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
    assert ("an unidentified answerer answered" in records) is (kind == "unknown")


@pytest.mark.parametrize("kind", ["agent", "human", "unknown"])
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
    assert ("unidentified answerer's answer" in written) is (kind == "unknown")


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


def test_a_fold_that_renames_a_file_name_link_does_not_hold_the_answer(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file is ``k2-new-thing``; the rewritten link is the other page's name."""
    x = _write(kb, "k1-old-thing", "Text.")
    y = _write(kb, "k2-new-thing", "Text.")
    _edit(x, "name: k1-old-thing", "uid: k1\nname: Old Thing")
    _edit(y, "name: k2-new-thing", "uid: k2\nname: New Thing")
    c = _write(kb, "ccc", "See [[k2-new-thing]].")
    d = _write(kb, "ddd", "D.")
    _git(kb)
    _raise(kb, x, y, CompareOutcome(verdict="duplicate"))
    _raise(kb, c, d, CompareOutcome(verdict="specialization", separator=["scope"]))
    for q in parse_pending_questions(_pending(kb)):
        answer = "approve" if "k1-old" in q.source else "A"
        assert resolve_by_id(_pending(kb), q.id, answer)["ok"]

    _ingest(kb, capsys)

    assert "status: folded" in y.read_text(encoding="utf-8")
    assert "[[old-thing]]" in c.read_text(encoding="utf-8")  # renamed by the fold
    assert _meta(c)["refines"] == ["ddd"]
    assert parse_pending_questions(_pending(kb)) == []


@pytest.mark.parametrize(
    ("other", "other_name", "extra", "applied"),
    [
        ("acme", "Acme", "", False),  # another page owns the new link by file and name
        ("ohio", "Acme", "", False),  # or by name alone
        ("ohio", "Ohio", "aliases:\n- Acme\n", False),  # or by an alias
        (None, "", "", True),  # only the page the old link named answers to it
        ("ohio", "Acme", "status: retired\n", True),  # a retired namesake does not count
        ("ohio", "Acme", "status: folded\nfolded_into: alpha\n", True),  # nor a folded one
    ],
)
def test_a_link_changed_to_a_shared_name_is_not_taken_for_a_fold(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    other: str | None,
    other_name: str,
    extra: str,
    applied: bool,
) -> None:
    alpha = _write(kb, "alpha", "The Texas one.")
    _edit(alpha, "name: alpha", "name: Acme")
    if other:
        page = _write(kb, other, "In Ohio.")
        _edit(page, f"name: {other}", f"{extra}name: {other_name}")
    c, d = _write(kb, "ccc", "Works at [[alpha]]."), _write(kb, "ddd", "D.")
    _git(kb)
    _raise(kb, c, d, CompareOutcome(verdict="specialization", separator=["scope"]))
    _edit(c, "[[alpha]]", "[[acme]]")
    assert resolve_by_id(_pending(kb), _only(kb).id, "A")["ok"]

    _ingest(kb, capsys)

    assert _meta(c).get("refines") == (["ddd"] if applied else None)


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
    _asked_once(kb)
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

    facade = storage.facade_for(kb)
    page = list_pending_decisions_page(facade)

    [item] = page["items"]
    assert item["type"] == "merge" and item["answerable"] is True
    assert item["state"] == "held"
    assert item["hold_reason"].startswith("fold_drops_values")
    assert "Next:" in item["hold_reason"]
    assert (page["pending"], page["held"]) == (0, 1)
    digest = queue_digest(facade)
    assert (digest["held_total"], digest["pending_total"]) == (1, 0)
    assert digest["actionable_now"] == []
    assert list_pending_decisions(facade) == []


@pytest.mark.parametrize(("stale", "left"), [(False, 0), (True, 1)])
def test_a_held_folds_proposal_still_takes_a_checked_answer(
    kb: Path, capsys: pytest.CaptureFixture[str], stale: bool, left: int
) -> None:
    a, b = _pair(kb)
    _edit(a, "---\nname:", "---\nwebsite: one.example\nname:")
    _edit(b, "---\nname:", "---\nwebsite: two.example\nname:")
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    _git(kb)
    assert resolve_by_id(_pending(kb), _only(kb).id, "approve")["ok"]
    _ingest(kb, capsys)
    [item] = list_pending_decisions_page(storage.facade_for(kb))["items"]

    write_decision_answer(
        storage.facade_for(kb), decision_id=item["id"],
        decision_type="merge",
        verdict="reject",
        shown_fingerprint="sha256:" + "0" * 64 if stale else "",
    )
    # The held answer's own proposal was rejected: closed, and not reported as a fold.
    assert ", 0 fold(s) applied" in _ingest(kb, capsys)

    assert len(list_pending_decisions_page(storage.facade_for(kb))["items"]) == left


@pytest.mark.parametrize("kind", ["agent", "human", "unknown"])
def test_an_enacting_verdict_on_a_source_names_who_ratified_it(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    rationales: list[str] = []
    monkeypatch.setattr(
        "athenaeum.resolutions.enact_resolution",
        lambda proposal, paths, **who: rationales.append(proposal.rationale),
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
    assert rationale.startswith("human-ratified") is (kind == "human")
    assert rationale.startswith("answered by an unidentified") is (kind == "unknown")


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


# --- paths nothing else reached ------------------------------------------------


def test_a_direction_answer_about_a_since_retired_page_is_held(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    _file_answer(kb, _only(kb).id, "A")
    _edit(b, "---\nname:", "---\nstatus: retired\nname:")
    pages = [a.read_bytes(), b.read_bytes()]

    _ingest(kb, capsys)

    assert "**Write-back**: held" in _only(kb).raw_block
    assert [a.read_bytes(), b.read_bytes()] == pages


@pytest.mark.parametrize(("box", "reason"), [("x", "page missing"), (" ", None)])
def test_only_an_answered_block_is_held(tmp_path: Path, box: str, reason: str | None) -> None:
    pending = tmp_path / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Thing" (from notes/a.md)\n'
        f"- [{box}] Which is right?\n\n"
        "A\n\n"
        "**Write-back**: held \u2014 page missing\n",
        encoding="utf-8",
    )
    [pq] = parse_pending_questions(pending)

    assert held_reason(pq) == reason


def test_dropping_the_shared_index_drops_its_pointer_listing(kb: Path) -> None:
    wiki = _pending(kb).parent
    store = storage.facade_for(kb)
    shared = _CorrectionPass()
    shared.bind(store, None, None, content_reader_for(store.directory(), None))
    index = shared.index()
    with shared.pointer_maps():
        assert corrections._pointer_pages("later", index=index, origin=wiki) == []
        added = _write(kb, "later", "Added after the listing.")

        shared.invalidate()

        assert corrections._pointer_pages("later", index=index, origin=wiki) == [added]


# --- what a page may hold without stopping the pass ----------------------------


@pytest.mark.parametrize(
    "extra",
    ["2024: revenue up", "yes: 1", "nest:\n  2024: x\n  name: y"],
    ids=["year", "boolean", "nested"],
)
def test_any_frontmatter_key_can_be_fingerprinted(kb: Path, extra: str) -> None:
    page = _write(kb, "xold", "Some text.")
    _edit(page, "---\nname:", f"---\n{extra}\nname:")
    before = asked_fingerprint(page_from_path(page))
    _edit(page, "Some text.", "Some   text.")

    # Spacing does not count, so this is not the whole-text fallback.
    assert asked_fingerprint(page_from_path(page)) == before


def test_a_page_that_cannot_be_fingerprinted_costs_only_itself(kb: Path) -> None:
    page = _write(kb, "xold", "Text.")
    _edit(page, "---\nname:", "---\nloop: &a\n  self: *a\nname:")

    assert asked_fingerprint(page_from_path(page))


def test_a_number_key_and_its_text_differ(kb: Path) -> None:
    number, text = _write(kb, "xold", "Text."), _write(kb, "ynew", "Text.")
    _edit(number, "---\nname:", "---\n1: a\nname:")
    _edit(text, "---\nname:", '---\n"1": a\nname:')
    _edit(text, "name: ynew", "name: xold")

    assert asked_fingerprint(page_from_path(number)) != asked_fingerprint(page_from_path(text))


@pytest.mark.parametrize(
    ("added", "asks_again"),
    [
        ("status: archived", True),
        ("status: draft", True),
        ("superseded_by: other", True),
        ("valid_until: 2020-01-01", True),
        ("status: contradiction-flagged", False),
        ("needs_split: true", False),
        ("retraction_cascade: [a]", False),
        ("sources: [a]", False),
        ("access: confidential", False),
        ("supersedes: other", False),
        ("field_sources:\n  name: a", False),
        ("related: [a]", False),
        ("tags: []", False),
        ('note: ""', False),
        ("last_audited: 2026-01-01", False),
        ("audit_version: 3", False),
        ("merged_from: [a]", False),
    ],
)
def test_which_keys_a_question_is_about(kb: Path, added: str, asks_again: bool) -> None:
    page = _write(kb, "xold", "Text.")
    before = asked_fingerprint(page_from_path(page))
    _edit(page, "---\nname:", f"---\n{added}\nname:")

    assert (asked_fingerprint(page_from_path(page)) != before) is asks_again


# --- the whole answer, and who gave it -----------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        "no conflict\n---",
        "no conflict\n\n---\n\nReason: checked.",
        "no conflict\n## Reason\nchecked",
        "no conflict\n**Reopened**: 2099-01-01T00:00:00Z\n**Pages as asked**: a=b",
        "no conflict\n**Answered by**: agent:other (answer 000000000000)",
        "no conflict\n```\nunclosed",
        "no conflict\n```\n---\n```",
        "no conflict\n\\---",
    ],
)
def test_an_answer_keeps_its_whole_text_and_its_author(kb: Path, answer: str) -> None:
    _pending(kb).write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Thing" (from notes/a.md)\n'
        "- [ ] Which is right?\n\n"
        "**Conflict type**: principled\n\n"
        "---\n\n"
        '## [2026-01-02] Entity: "Other" (from notes/b.md)\n'
        "- [ ] And this?\n",
        encoding="utf-8",
    )
    [first, _] = parse_pending_questions(_pending(kb))
    assert resolve_by_id(_pending(kb), first.id, answer, agent="bot")["ok"]

    got, other = parse_pending_questions(_pending(kb))

    assert answer_body(got) == answer
    assert got.answered_by_agent == "bot"
    assert (got.reopened_at, got.pages_as_asked) == ("", "")
    assert other.answered is False


@pytest.mark.parametrize(
    ("answerer", "who"),
    [
        ({"id": "sam", "kind": "unknown"}, "unknown"),
        ({"id": "sam"}, "unknown"),
        (None, "human"),
    ],
)
def test_the_ledger_names_only_a_known_person_as_one(
    kb: Path, capsys: pytest.CaptureFixture[str], answerer: dict | None, who: str
) -> None:
    _direction(kb)
    path = write_decision_answer(
        storage.facade_for(kb),
        decision_id=_only(kb).id,
        decision_type="question",
        verdict="A",
        answerer={"id": "sam", "kind": "unknown"} if answerer else None,
    )
    if answerer and "kind" not in answerer:
        _edit(path, "  kind: unknown\n", "")

    _ingest(kb, capsys)

    [entry] = [
        e for _, e in iter_live_entries(storage.facade_for(kb)) if e.decided_by.split(":")[0] == who
    ]
    assert entry.basis.comparator_version == ("human" if who == "human" else "agent")


# --- an open question first given its pages ------------------------------------


def test_an_answer_older_than_the_first_stamp_is_refused_once(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _b = _direction(kb)
    decision_id = _only(kb).id
    _make_legacy(kb)
    _ingest(kb, capsys)
    before = a.read_bytes()
    _at(monkeypatch, "2020-01-01T00:00:00Z")
    _file_answer(kb, decision_id, "A")

    outputs = [_ingest(kb, capsys) for _ in range(3)]

    assert a.read_bytes() == before
    assert _only(kb).answered is False
    assert sum(out.count("superseded") for out in outputs[1:]) == 0


def test_a_second_reopening_keeps_the_names_refused_at_the_first(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _b = _direction(kb)
    decision_id = _only(kb).id
    _file_answer(kb, decision_id, "A")
    _append(a, "First change.")
    _ingest(kb, capsys)
    first = _only(kb).refused_answers
    # Unreadable for now, as a file half synced would be.
    (kb / "raw" / "answers" / first[0]).write_text("", encoding="utf-8")
    _at(monkeypatch, LATER)
    _file_answer(kb, decision_id, "A")
    _append(a, "Second change.")
    _ingest(kb, capsys)

    assert len(first) == 1
    assert set(first) < set(_only(kb).refused_answers)


# --- links a fold renamed ------------------------------------------------------


@pytest.mark.parametrize(
    ("folds", "leads"),
    [
        ({"k1-old": "k2-new"}, True),
        ({"k1-old": "new"}, False),
        ({"k1-old": "mid", "mid": "k1-old"}, False),
        ({"k1-old": "mid", "mid": "k2-new"}, True),
    ],
    ids=["direct", "elsewhere", "cycle", "chain"],
)
def test_only_folds_lead_from_one_link_to_another(
    kb: Path, folds: dict[str, str], leads: bool
) -> None:
    for old, new in folds.items():
        page = _write(kb, old, "Text.")
        _edit(page, "---\nname:", f"---\nstatus: folded\nfolded_into: {new}\nname:")

    assert comparator_answers._folded_to("k1-old", "k2-new", _pending(kb), None) is leads


def test_a_retired_page_is_not_a_fold_step(kb: Path) -> None:
    page = _write(kb, "k1-old", "Text.")
    _edit(page, "---\nname:", "---\nstatus: retired\nfolded_into: k2-new\nname:")

    assert comparator_answers._folded_to("k1-old", "k2-new", _pending(kb), None) is False


# --- the note written at a hold ------------------------------------------------


def _notes(kb: Path) -> list[Path]:
    """The answer notes, without the decision-answer files beside them."""
    return [p for p in (kb / "raw" / "answers").glob("*.md") if "-question-" not in p.name]


@pytest.mark.parametrize("still_held", [False, True])
def test_a_corrected_answer_updates_the_note_written_at_the_hold(
    kb: Path, capsys: pytest.CaptureFixture[str], still_held: bool
) -> None:
    _direction(kb)
    _asked_once(kb)
    _file_answer(kb, _only(kb).id, "maybe")
    _ingest(kb, capsys)
    [note] = _notes(kb)
    _edit(_pending(kb), "\nmaybe\n", "\nperhaps\n" if still_held else "\nA\n")

    _ingest(kb, capsys)

    body = note.read_text(encoding="utf-8").split("---\n", 2)[2].strip()
    assert body == ("perhaps" if still_held else "A")
    assert _notes(kb) == [note]


def test_a_correction_is_noted_again_when_the_first_note_is_gone(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    _asked_once(kb)
    _file_answer(kb, _only(kb).id, "maybe")
    _ingest(kb, capsys)
    [note] = _notes(kb)
    note.unlink()
    _edit(_pending(kb), "\nmaybe\n", "\nA\n")

    _ingest(kb, capsys)

    [again] = _notes(kb)
    assert again.read_text(encoding="utf-8").split("---\n", 2)[2].strip() == "A"


def test_a_correction_to_a_block_held_before_the_noted_line_is_noted(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    _asked_once(kb)
    _file_answer(kb, _only(kb).id, "maybe")
    _ingest(kb, capsys)
    [note] = _notes(kb)
    note.unlink()
    pending = _pending(kb)
    lines = pending.read_text(encoding="utf-8").split("\n")
    pending.write_text(
        "\n".join(line for line in lines if not line.startswith("**Noted**:")), encoding="utf-8"
    )
    _edit(pending, "\nmaybe\n", "\nA\n")

    _ingest(kb, capsys)

    [again] = _notes(kb)
    assert again.read_text(encoding="utf-8").split("---\n", 2)[2].strip() == "A"


def test_a_held_block_is_not_rewritten_when_only_the_date_moves(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _direction(kb)
    _file_answer(kb, _only(kb).id, "maybe")
    _ingest(kb, capsys)
    held = _pending(kb).read_bytes()
    for module in ("answers", "answer_ingest"):
        monkeypatch.setattr(f"athenaeum.{module}.now_iso", lambda *_: LATER)

    _ingest(kb, capsys)

    assert _pending(kb).read_bytes() == held
