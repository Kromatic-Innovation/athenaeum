# SPDX-License-Identifier: Apache-2.0
"""``athenaeum decisions unfold`` takes back all of an "A supersedes B" answer.

The answer retires a page, lifts the contested flag from both and records a ruling. Unfold
used to undo only the first of the three. Invented pages; the queue, the answer files and
the commands are the real thing.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import supersession_undo
from athenaeum.cli import main
from athenaeum.comparator import (
    COEXIST_SEPARATOR,
    HUMAN_RULING_VERSION,
    CompareOutcome,
    ledger_outcome,
    page_from_path,
    record_comparison,
)
from athenaeum.decision_answers import write_decision_answer
from athenaeum.storage.runlock import RunLock
from athenaeum.supersession import read_supersession_records
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import lookup_pair
from tests.conftest import init_git_repo
from tests.coordinate_undo_support import (
    PAIR,
    conflicting_client,
    edit,
    meta_of,
    open_questions,
    two_pages,
    write_page,
)

#: Everything a comparison looks at first is the same, so what the pages say decides.
SAME = {
    "subject": "launch",
    "memory_class": "decision",
    "valid_from": "2026-01-01",
    "claimed_scope": "launch",
}
FLAG = {"status", "contradictions_detected"}


def compare(store: Any, tmp_path: Path, a: Path, b: Path, config: Any = None) -> dict[str, Any]:
    """What a pass over the wiki does with a pair: compare, then act on the verdict."""
    page_a, page_b = page_from_path(a), page_from_path(b)
    with RunLock(tmp_path) as lock:
        result = record_comparison(store, page_a, page_b, client=conflicting_client(), lock=lock)
        if result["ok"] and not result["skipped"]:
            apply_verdict_effect(
                page_a, page_b, result["outcome"], store=store, path_a=a, path_b=b, config=config
            )
    return result


def ingest(tmp_path: Path) -> None:
    assert main(["ingest-answers", "--path", str(tmp_path)]) == 0


def rule(store: Any, tmp_path: Path, verdict: str = "A supersedes B") -> str:
    """Answer the one open question; returns its id."""
    (question,) = open_questions(store)
    write_decision_answer(store, decision_id=question.id, decision_type="question", verdict=verdict)
    ingest(tmp_path)
    return str(question.id)


def ruled(store: Any, tmp_path: Path) -> tuple[Path, Path, list[str], str]:
    """Two pages, a question about them, and "A supersedes B" applied: the pages, their text
    from before the answer, and the question."""
    a, b = two_pages(store, SAME, SAME)
    compare(store, tmp_path, a, b)
    before = texts(a, b)
    return a, b, before, rule(store, tmp_path)


def a_moment_later() -> None:
    """An answer counts for a question that was opened again only from the next second on."""
    time.sleep(1.1)


def unfold(tmp_path: Path, page: str = "page-b", *extra: str) -> int:
    return main(["decisions", "unfold", page, "--path", str(tmp_path), "--apply", *extra])


def report_of(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code = unfold(tmp_path, "page-b", "--json")
    return code, json.loads(capsys.readouterr().out)


def reasons(report: dict[str, Any]) -> dict[str, str]:
    return {k.get("page") or "question": k["reason"] for k in report["kept"]}


def texts(*paths: Path) -> list[str]:
    return [p.read_text("utf-8") for p in paths]


def stale(store: Any) -> bool:
    entry = lookup_pair(store, PAIR)
    assert entry is not None
    return entry.stale


def test_every_page_is_as_it_was_and_the_ruling_does_not_stand(store: Any, tmp_path: Path) -> None:
    a, b, before, question = ruled(store, tmp_path)
    assert meta_of(b)["superseded_by"] == "page-a" and not FLAG & {*meta_of(a), *meta_of(b)}
    assert not stale(store) and open_questions(store) == []
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before
    assert stale(store) and [q.id for q in open_questions(store)] == [question]


# -- What is decided again ------------------------------------------------------------------


def test_the_old_answer_is_not_applied_again_and_nobody_is_asked_twice(
    store: Any, tmp_path: Path
) -> None:
    a, b, before, question = ruled(store, tmp_path)
    assert unfold(tmp_path) == 0
    ingest(tmp_path)
    assert texts(a, b) == before
    assert compare(store, tmp_path, a, b)["skipped"] != "fresh"
    ingest(tmp_path)
    assert [q.id for q in open_questions(store)] == [question]
    assert texts(a, b) == before


def test_the_open_question_can_be_answered_and_undone_again(store: Any, tmp_path: Path) -> None:
    a, b, before, _question = ruled(store, tmp_path)
    assert unfold(tmp_path) == 0
    a_moment_later()
    rule(store, tmp_path)
    assert "superseded_by" in meta_of(b)
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before
    a_moment_later()
    rule(store, tmp_path, "no conflict")
    # The pair is settled now, so there is nothing to take back any more.
    settled = texts(a, b)
    assert not FLAG & {*meta_of(a), *meta_of(b)}
    assert unfold(tmp_path) == 2
    assert texts(a, b) == settled and open_questions(store) == [] and not stale(store)


def test_a_question_that_is_asked_anew_does_not_take_the_old_answer(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without its block in the archive the question cannot be opened again. The next pass
    asks on the same day in the same words, and gets an id of its own."""
    a, b, _before, question = ruled(store, tmp_path)
    (store.directory("wiki") / "_pending_questions_archive.md").unlink()
    code, report = report_of(tmp_path, capsys)
    assert code == 1 and "not found in the archive" in reasons(report)["question"]
    # A flag without a question could never be lifted.
    assert not FLAG & {*meta_of(a), *meta_of(b)}
    compare(store, tmp_path, a, b)
    (again,) = open_questions(store)
    assert again.id != question and question in again.description
    ingest(tmp_path)
    assert "superseded_by" not in meta_of(b)
    rule(store, tmp_path)
    assert meta_of(b)["superseded_by"] == "page-a"


def test_an_automatic_supersession_is_not_made_again(store: Any, tmp_path: Path) -> None:
    def dated(day: int) -> dict[str, Any]:
        return {
            **SAME,
            "asserter": {"type": "person", "iss": "https://accounts.example.com", "sub": "sam"},
            "claim_kind": "fact",
            "observed_at": date(2026, 5, day),
            "recorded_at": datetime(2026, 5, day, tzinfo=timezone.utc),
        }

    a, b = two_pages(store, dated(2), dated(1))
    on = {"librarian": {"auto_supersession_enabled": True}}
    before = texts(a, b)
    compare(store, tmp_path, a, b, on)
    assert meta_of(b).get("superseded_by") == "page-a", "the engine did not decide it"
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before
    assert compare(store, tmp_path, a, b, on)["verdict"] == "contradiction"
    assert "superseded_by" not in meta_of(b)
    (question,) = open_questions(store)
    assert "Blocked by: not_taken_back" in question.description


# -- What somebody changed since -------------------------------------------------------------


def test_later_edits_stay(store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    edit(a, status="draft", note="mine")
    edit(b, note="mine too")
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and reasons(report) == {"page-a": "changed since the answer"}
    assert meta_of(a)["status"] == "draft" and meta_of(a)["note"] == "mine"
    assert meta_of(b)["note"] == "mine too" and meta_of(b)["status"] == "contradiction-flagged"


def test_a_passage_that_was_redacted_since_does_not_come_back(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    a.write_text(a.read_text("utf-8").replace("on Jan 1", "on [redacted]"), "utf-8")
    code, report = report_of(tmp_path, capsys)
    why = "the pages do not hold its passages any more"
    assert code == 0 and reasons(report) == {"question": why, "page-a": why, "page-b": why}
    queue = store.directory("wiki") / "_pending_questions.md"
    assert open_questions(store) == [] and "Jan 1" not in "".join(texts(a, b, queue))
    assert not FLAG & {*meta_of(a), *meta_of(b)} and stale(store)
    assert "superseded_by" not in meta_of(b)


@pytest.mark.parametrize(
    ("change", "why"),
    [({"pii": True}, "private data"), ({"name": "Another name"}, "does not hold|do not hold")],
)
def test_a_page_that_is_private_or_named_otherwise_now_is_not_asked_about(
    store: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    why: str,
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    edit(a, **change)
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and any(w in reasons(report)["question"] for w in why.split("|"))
    assert open_questions(store) == [] and "superseded_by" not in meta_of(b)


def test_a_later_ruling_stands(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    with RunLock(tmp_path) as lock:
        ledger_outcome(
            store,
            page_from_path(a),
            page_from_path(b),
            CompareOutcome(
                verdict="distinct",
                separator=[COEXIST_SEPARATOR],
                comparator_version=HUMAN_RULING_VERSION,
            ),
            lock=lock,
            authority_basis="human:0123456789ab",
            decided_by="human:0123456789ab",
        )
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and report["marked_stale"] == 0 and not stale(store)
    assert set(reasons(report).values()) == {"a later ruling decided the pair"}
    assert open_questions(store) == [] and "superseded_by" not in meta_of(b)


@pytest.mark.parametrize("redacted", [False, True])
def test_the_supersession_that_this_one_replaced_comes_back(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str], redacted: bool
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    first = meta_of(b)
    c = store.directory("wiki") / "page-c.md"
    write_page(c, "The launch is on Jan 1.\n", uid="c" * 16, **SAME)
    compare(store, tmp_path, b, c)
    rule(store, tmp_path, "B supersedes A")
    assert meta_of(b)["superseded_by"] == "page-c"
    if redacted:
        a.write_text(a.read_text("utf-8").replace("on Jan 1", "on [redacted]"), "utf-8")
        del first["superseded_claim"]
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and bool(report["kept"]) == redacted
    assert {k: v for k, v in meta_of(b).items() if k not in FLAG} == first
    assert unfold(tmp_path) == 0
    assert "superseded_by" not in meta_of(b) and "superseded_by" not in meta_of(c)


@pytest.mark.parametrize("how", ["page away", "interrupted"])
def test_going_on_does_not_undo_the_supersession_that_came_back(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """After the first run the page has the earlier mark again. A second run finishes the
    one that was begun and leaves the earlier one, its question and its ruling alone."""
    _a, b, _before, first = ruled(store, tmp_path)
    c = store.directory("wiki") / "page-c.md"
    write_page(c, "The launch is on Jan 1.\n", uid="c" * 16, **SAME)
    compare(store, tmp_path, b, c)
    second = rule(store, tmp_path, "B supersedes A")
    if how == "page away":
        aside = c.rename(c.with_suffix(".aside"))
        assert unfold(tmp_path) == 1
        aside.rename(c)
    else:

        def stop(*_args: Any, **_kwargs: Any) -> Any:
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(supersession_undo, "asked_again", stop)
            with pytest.raises(KeyboardInterrupt):
                unfold(tmp_path)
    assert meta_of(b)["superseded_by"] == "page-a"
    assert unfold(tmp_path) == 0
    assert meta_of(b)["superseded_by"] == "page-a" and not stale(store)
    assert [q.id for q in open_questions(store)] == [second] != [first]
    assert unfold(tmp_path) == 0  # and now the earlier one, by its own command
    assert "superseded_by" not in meta_of(b) and stale(store)


def test_a_mark_that_the_ledger_does_not_know_comes_back(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = two_pages(store, SAME, {**SAME, "superseded_by": "by-hand"})
    compare(store, tmp_path, a, b)
    before = texts(a, b)
    rule(store, tmp_path)
    assert meta_of(b)["superseded_by"] == "page-a"
    code, report = report_of(tmp_path, capsys)
    assert (code, report["kept"]) == (0, [])
    assert texts(a, b) == before


def test_the_text_of_a_mark_that_the_ledger_does_not_know_is_named_as_lost(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mark = {"superseded_by": "by-hand", "superseded_claim": ["red kite"]}
    a, b = two_pages(store, SAME, {**SAME, **mark})
    compare(store, tmp_path, a, b)
    rule(store, tmp_path)
    for _again in range(2):
        code, report = report_of(tmp_path, capsys)
        assert code == 1 and "not in the ledger" in reasons(report)["page-b"]
        assert meta_of(b)["superseded_by"] == "by-hand" and "superseded_claim" not in meta_of(b)
    assert "kite" not in json.dumps(read_supersession_records(store))


def test_a_mark_that_somebody_removed_does_not_come_back(store: Any, tmp_path: Path) -> None:
    _a, b, _before, _question = ruled(store, tmp_path)
    edit(b, superseded_by=None, superseded_claim=None, superseded_at=None)
    c = store.directory("wiki") / "page-c.md"
    write_page(c, "The launch is on Jan 1.\n", uid="c" * 16, **SAME)
    compare(store, tmp_path, b, c)
    rule(store, tmp_path, "B supersedes A")
    assert meta_of(b)["superseded_by"] == "page-c"
    assert unfold(tmp_path) == 0
    assert "superseded_by" not in meta_of(b)


# -- What is left, and going on --------------------------------------------------------------


def test_a_page_that_is_away_is_named_and_done_later(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, before, question = ruled(store, tmp_path)
    aside = a.rename(a.with_suffix(".aside"))
    code, report = report_of(tmp_path, capsys)
    assert (code, report["status"], report["ok"]) == (1, "partial", False)
    assert "not found" in reasons(report)["page-a"]
    rows = read_supersession_records(store)
    assert report_of(tmp_path, capsys)[0] == 1
    assert read_supersession_records(store) == rows  # it says the same, so nothing is added
    aside.rename(a)
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before and [q.id for q in open_questions(store)] == [question]
    assert unfold(tmp_path) == 2


def test_a_question_that_was_opened_and_answered_is_not_opened_by_a_second_run(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    ledger = store.directory("wiki") / "_supersessions.jsonl"
    row = json.loads(ledger.read_text("utf-8"))
    row["lifted"]["page-a"][1]["value"] = None  # leaves something to do
    ledger.write_text(json.dumps(row) + "\n", "utf-8")
    assert unfold(tmp_path) == 1
    a_moment_later()
    rule(store, tmp_path, "moot")
    now = texts(a, b)
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and "opened again before" in reasons(report)["question"]
    assert open_questions(store) == [] and texts(a, b) == now


@pytest.mark.parametrize(
    "step", ["asked_again", "_set_fields", "append_supersession_record", "mark_pairs_stale"]
)
def test_an_interrupted_run_can_be_run_again(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    a, b, before, question = ruled(store, tmp_path)

    def stop(*_args: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(supersession_undo, step, stop)
        with pytest.raises(KeyboardInterrupt):
            unfold(tmp_path)
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before and [q.id for q in open_questions(store)] == [question]
    assert stale(store)
    assert unfold(tmp_path) == 2


def as_recorded_before(store: Any) -> None:
    """The ledger row as earlier versions wrote it."""
    ledger = store.directory("wiki") / "_supersessions.jsonl"
    row = json.loads(ledger.read_text("utf-8"))
    for name in ("uids", "replaced", "question", "lifted"):
        del row[name]
    ledger.write_text(json.dumps(row) + "\n", "utf-8")


def test_an_old_answer_whose_question_stays_closed_can_be_finished(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    as_recorded_before(store)
    a.write_text(a.read_text("utf-8").replace("on Jan 1", "on [redacted]"), "utf-8")
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and not any("by hand" in why for why in reasons(report).values())
    assert not FLAG & {*meta_of(a), *meta_of(b)}
    assert unfold(tmp_path) == 2


def test_an_old_answer_whose_question_was_answered_anew_can_be_finished(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    as_recorded_before(store)
    assert unfold(tmp_path) == 1
    a_moment_later()
    rule(store, tmp_path, "no conflict")
    now = texts(a, b)
    code, report = report_of(tmp_path, capsys)
    assert code == 0 and not any("by hand" in why for why in reasons(report).values())
    assert texts(a, b) == now and not stale(store)


def test_an_answer_from_before_this_was_recorded_is_named(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _a, b, _before, question = ruled(store, tmp_path)
    as_recorded_before(store)
    code, report = report_of(tmp_path, capsys)
    assert code == 1 and set(reasons(report)) == {"page-a", "page-b"}
    assert report["question"] == question and [q.id for q in open_questions(store)] == [question]
    assert "superseded_by" not in meta_of(b) and stale(store)
    for path in (_a, b):  # set by hand, as the reason says
        edit(path, status="contradiction-flagged", contradictions_detected=True)
    assert unfold(tmp_path) == 0


def test_an_answer_that_is_not_archived_yet_stops_it_before_any_change(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    wiki = store.directory("wiki")
    (wiki / "_pending_questions.md").write_text(
        (wiki / "_pending_questions_archive.md").read_text("utf-8"), "utf-8"
    )
    now = texts(a, b)
    code, report = report_of(tmp_path, capsys)
    assert code == 1 and "not applied yet" in report["error"]
    assert texts(a, b) == now


def test_a_dry_run_and_a_held_lock_change_nothing(store: Any, tmp_path: Path) -> None:
    a, b, _before, _question = ruled(store, tmp_path)
    now = texts(a, b)
    assert main(["decisions", "unfold", "page-b", "--path", str(tmp_path)]) == 0
    with RunLock(tmp_path):
        assert unfold(tmp_path, "page-b", "--wait", "0") == 75
    assert texts(a, b) == now


def test_the_ledger_holds_no_other_value_of_a_page(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, {**SAME, "note": "red kite"}, SAME)
    compare(store, tmp_path, a, b)
    edit(a, contradictions_detected="blue heron")
    rule(store, tmp_path)
    (row,) = read_supersession_records(store)
    assert set(row["lifted"]) == {"page-a", "page-b"}
    assert [f["field"] for f in row["lifted"]["page-b"]] == ["status", "contradictions_detected"]
    assert "kite" not in json.dumps(row) and "heron" not in json.dumps(row)


# -- The same check for a fold ----------------------------------------------------------------


def test_undoing_an_approved_fold_restores_the_pages_and_their_flags(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, SAME, SAME)
    other = store.directory("wiki") / "other.md"
    write_page(other, "See [[page-b]].\n", uid="d" * 16)
    for path in (a, b):
        edit(path, status="contradiction-flagged", contradictions_detected=True)
    init_git_repo(tmp_path)
    page_a, page_b = page_from_path(a), page_from_path(b)
    outcome = CompareOutcome(verdict="duplicate", comparator_version="v1.gate2")
    apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=a, path_b=b, config=None)
    before = texts(a, b, other)
    rule(store, tmp_path, "approve")
    assert "folded" in {meta_of(a).get("status"), meta_of(b).get("status")}
    gone = a if meta_of(a).get("status") == "folded" else b
    assert unfold(tmp_path, gone.stem) == 0
    assert texts(a, b, other) == before
