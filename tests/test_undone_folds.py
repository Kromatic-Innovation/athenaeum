# SPDX-License-Identifier: Apache-2.0
"""An undone merge takes its ruling and its answer back with it (athenaeum#4462).

``decisions unfold`` used to restore the pages only. Invented pages; the queues, the answer
files, the ledgers and the commands are the real thing. What the model says about a pair is
given: two pages are always "duplicate".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import unfold as unfold_module
from athenaeum.auto_apply import AUTO_FOLD_EXECUTED_ACTION, enact_verdict_effect
from athenaeum.cli import main
from athenaeum.comparator import CompareOutcome, ledger_outcome, page_from_path
from athenaeum.decision_answers import write_decision_answer
from athenaeum.merge_provenance import default_merge_provenance_path, read_merge_provenance
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import is_tombstone
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.storage.runlock import RunLock
from athenaeum.undone_folds import ERROR_UNDONE_BEFORE, page_ref, undone_between, was_undone
from athenaeum.verdicts import lookup_pair, make_pair_key
from tests.coordinate_undo_support import meta_of, open_questions, write_page

AUTO = {"librarian": {"reversible_verdict_auto_apply_enabled": True}}
DUPLICATE = CompareOutcome(verdict="duplicate", comparator_version="v1.gate2")


@pytest.fixture
def pages(store: Any) -> dict[str, Path]:
    wiki = store.directory("wiki")
    found = {name: wiki / f"{name}.md" for name in ("alpha", "beta", "gamma")}
    for name, path in found.items():
        # The earlier page is kept, so beta and gamma go into alpha.
        day = "abg".index(name[0]) + 1
        write_page(path, f"What {name} says.\n", uid=name * 3, recorded_at=f"2026-01-0{day}")
    write_page(wiki / "links.md", "See [[beta]].\n", uid="links")
    return found


def run_cli(tmp_path: Path, *words: str) -> int:
    return main([*words, "--path", str(tmp_path)])


def ingest(tmp_path: Path) -> None:
    assert run_cli(tmp_path, "ingest-answers") == 0


def unfold(tmp_path: Path, page: str = "beta", *extra: str) -> int:
    return run_cli(tmp_path, "decisions", "unfold", page, "--apply", *extra)


def propose(tmp_path: Path, *sources: str, apply: bool = True) -> int:
    named = [word for source in sources or ("beta",) for word in ("--source", source)]
    flags = ["--apply"] if apply else []
    return run_cli(tmp_path, "decisions", "propose-fold", "--into", "alpha", *named, *flags)


def proposals(store: Any, *, is_open: bool = True) -> list[Any]:
    path = store.directory("wiki") / "_pending_merges.md"
    found = parse_pending_merges(path) if path.exists() else []
    return [pm for pm in found if pm.resolved is not is_open]


def approve(store: Any, tmp_path: Path, decision_id: str, kind: str = "merge") -> None:
    write_decision_answer(
        store,
        decision_id=decision_id,
        decision_type=kind,
        verdict="approve",
        answerer={"id": "robin", "kind": "human"},
    )
    ingest(tmp_path)


def folded(path: Path) -> bool:
    return is_tombstone(meta_of(path))


def engine(store: Any, tmp_path: Path, a: Path, b: Path, config: Any = None) -> str:
    """What a pass over the wiki does with a pair: nothing while a ruling stands, else rule
    and act on it."""
    pair = make_pair_key(a.stem, b.stem)
    page_a, page_b = page_from_path(a), page_from_path(b)
    standing = lookup_pair(store, pair)
    if standing is not None and not standing.stale:
        return "fresh"
    with RunLock(tmp_path) as lock:
        ledger_outcome(store, page_a, page_b, DUPLICATE, lock=lock)
        effect = enact_verdict_effect(
            page_a, page_b, DUPLICATE, store=store, path_a=a, path_b=b, config=config
        )
    return str(effect.details.get("auto_apply_blocked_reason") or effect.action)


def by_question(store: Any, tmp_path: Path, pages: dict[str, Path]) -> str:
    """beta folded into alpha by an approved fold question; returns the question's id."""
    engine(store, tmp_path, pages["alpha"], pages["beta"])
    (question,) = open_questions(store)
    approve(store, tmp_path, question.id, "question")
    assert folded(pages["beta"])
    return str(question.id)


def by_proposal(store: Any, tmp_path: Path, pages: dict[str, Path], *sources: str) -> str:
    """*sources* folded into alpha by an approved proposal; returns the merge's id."""
    assert propose(tmp_path, *sources) == 0
    (merge,) = proposals(store)
    approve(store, tmp_path, merge.id)
    assert all(folded(pages[name]) for name in sources or ("beta",))
    return str(merge.id)


# -- The ruling -------------------------------------------------------------------------------


def test_the_duplicate_ruling_does_not_stand(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    by_question(store, tmp_path, pages)
    pair = make_pair_key("alpha", "beta")
    assert not lookup_pair(store, pair).stale
    assert unfold(tmp_path) == 0
    ruling = lookup_pair(store, pair)
    assert ruling.stale and "undone" in ruling.stale_reason


def test_a_later_ruling_stands(store: Any, tmp_path: Path, pages: dict[str, Path]) -> None:
    by_question(store, tmp_path, pages)
    page_a, page_b = (page_from_path(pages[n]) for n in ("alpha", "beta"))
    with RunLock(tmp_path) as lock:
        ledger_outcome(store, page_a, page_b, CompareOutcome(verdict="distinct"), lock=lock)
    assert unfold(tmp_path) == 0
    ruling = lookup_pair(store, make_pair_key("alpha", "beta"))
    assert (ruling.verdict, ruling.stale) == ("distinct", False)


def test_every_pair_of_a_merge_of_three_is_open_again(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    pairs = [("alpha", "beta"), ("alpha", "gamma"), ("beta", "gamma")]
    with RunLock(tmp_path) as lock:
        for a, b in pairs:
            sides = (page_from_path(pages[a]), page_from_path(pages[b]))
            ledger_outcome(store, *sides, DUPLICATE, lock=lock)
    by_proposal(store, tmp_path, pages, "beta", "gamma")

    def stale() -> list[bool]:
        return [lookup_pair(store, make_pair_key(*pair)).stale for pair in pairs]

    assert unfold(tmp_path, "beta") == 0
    assert stale() == [True, False, True]
    assert unfold(tmp_path, "gamma") == 0
    assert stale() == [True, True, True]


# -- The proposal and the answer --------------------------------------------------------------


@pytest.mark.parametrize("archived", [False, True])
def test_the_same_fold_can_be_proposed_and_the_old_answer_is_not_applied(
    store: Any, tmp_path: Path, pages: dict[str, Path], archived: bool
) -> None:
    first = by_proposal(store, tmp_path, pages)
    if archived:
        assert run_cli(tmp_path, "ingest-merges") == 0
        assert proposals(store, is_open=False) == []
    assert unfold(tmp_path) == 0
    assert propose(tmp_path) == 0
    (again,) = proposals(store)
    assert again.id != first and again.undone_before == first
    ingest(tmp_path)
    ingest(tmp_path)
    assert [pm.id for pm in proposals(store)] == [again.id] and not folded(pages["beta"])
    # Proposed twice, it is still one proposal; and its own answer works.
    assert propose(tmp_path) == 0 and len(proposals(store)) == 1
    approve(store, tmp_path, again.id)
    assert folded(pages["beta"])
    # Undone twice, it gets a third id.
    assert unfold(tmp_path) == 0 and propose(tmp_path) == 0
    (third,) = proposals(store)
    assert third.undone_before == again.id and third.id not in (first, again.id)


@pytest.mark.parametrize("apply", [False, True])
def test_a_fold_that_was_answered_already_is_refused_with_the_reason(
    store: Any,
    tmp_path: Path,
    pages: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    apply: bool,
) -> None:
    assert propose(tmp_path) == 0
    (merge,) = proposals(store)
    path = store.directory("wiki") / "_pending_merges.md"
    path.write_text(path.read_text("utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
    before = path.read_bytes()
    capsys.readouterr()
    assert propose(tmp_path, apply=apply) == 2
    said = capsys.readouterr().err
    assert "nothing queued" in said and merge.id in said
    assert path.read_bytes() == before


def test_the_pair_is_asked_again_and_the_old_answer_is_not_applied(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    first = by_question(store, tmp_path, pages)
    (record,) = read_merge_provenance(store.directory("wiki"))
    assert unfold(tmp_path) == 0
    engine(store, tmp_path, pages["alpha"], pages["beta"])
    (question,) = open_questions(store)
    assert question.id != first and record["merge_id"] in question.description
    capsys.readouterr()
    ingest(tmp_path)
    assert ", 0 fold(s) applied" in capsys.readouterr().out
    assert not folded(pages["beta"]) and [q.id for q in open_questions(store)] == [question.id]
    # Its own answer is applied, and counted.
    approve(store, tmp_path, question.id, "question")
    assert folded(pages["beta"])
    assert ", 1 fold(s) applied" in capsys.readouterr().out


def test_a_question_from_before_the_undo_folds_nothing(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    engine(store, tmp_path, pages["alpha"], pages["beta"])
    (question,) = open_questions(store)
    questions = store.directory("wiki") / "_pending_questions.md"
    asked = questions.read_bytes()
    by_proposal(store, tmp_path, pages)
    assert unfold(tmp_path) == 0
    questions.write_bytes(asked)
    capsys.readouterr()
    approve(store, tmp_path, question.id, "question")
    assert ", 0 fold(s) applied" in capsys.readouterr().out
    assert not folded(pages["beta"]) and proposals(store) == []


def test_an_answer_that_meets_an_answered_proposal_is_not_reported_as_a_fold(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert propose(tmp_path) == 0
    path = store.directory("wiki") / "_pending_merges.md"
    path.write_text(path.read_text("utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
    engine(store, tmp_path, pages["alpha"], pages["beta"])
    (question,) = open_questions(store)
    capsys.readouterr()
    approve(store, tmp_path, question.id, "question")
    assert ", 0 fold(s) applied" in capsys.readouterr().out and not folded(pages["beta"])
    # Held, not lost: it is applied once the old proposal is out of the way.
    assert run_cli(tmp_path, "ingest-merges") == 0
    ingest(tmp_path)
    assert folded(pages["beta"])


# -- No automatic refold ----------------------------------------------------------------------


def test_the_engine_does_not_fold_the_pages_again(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    a, b = pages["alpha"], pages["beta"]
    assert engine(store, tmp_path, a, b, AUTO) == AUTO_FOLD_EXECUTED_ACTION
    assert unfold(tmp_path) == 0
    assert engine(store, tmp_path, a, b, AUTO) == ERROR_UNDONE_BEFORE
    assert not folded(a) and not folded(b) and len(open_questions(store)) == 1
    # Another pair of the same pages is not concerned.
    assert engine(store, tmp_path, a, pages["gamma"], AUTO) == AUTO_FOLD_EXECUTED_ACTION


@pytest.mark.parametrize("how", [{"auto_applied": True}, {"by_person": False}])
def test_only_a_person_can_approve_the_merge_again(
    store: Any, tmp_path: Path, pages: dict[str, Path], how: dict[str, bool]
) -> None:
    merge = by_proposal(store, tmp_path, pages)
    assert unfold(tmp_path) == 0 and propose(tmp_path) == 0
    (again,) = proposals(store)
    path = store.directory("wiki") / "_pending_merges.md"
    refused = resolve_merge(path, again.id, "approve", store=store, **how)
    assert refused["error_code"] == ERROR_UNDONE_BEFORE and merge in refused["message"]
    assert not folded(pages["beta"]) and len(proposals(store)) == 1
    assert resolve_merge(path, again.id, "approve", store=store)["ok"]


def test_an_agents_answer_to_the_new_question_is_held(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    by_question(store, tmp_path, pages)
    assert unfold(tmp_path) == 0
    engine(store, tmp_path, pages["alpha"], pages["beta"])
    (question,) = open_questions(store)
    write_decision_answer(
        store,
        decision_id=question.id,
        decision_type="question",
        verdict="approve",
        answerer={"id": "invented-agent", "kind": "agent"},
    )
    ingest(tmp_path)
    assert not folded(pages["beta"])
    assert "undone before" in (store.directory("wiki") / "_pending_questions.md").read_text("utf-8")


def test_a_page_brings_along_what_was_folded_into_it_since(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    by_proposal(store, tmp_path, pages)
    assert unfold(tmp_path) == 0
    # beta goes into gamma. A fold of gamma into alpha would make beta and alpha one again.
    named = ["--into", "gamma", "--source", "beta", "--apply"]
    assert run_cli(tmp_path, "decisions", "propose-fold", *named) == 0
    (merge,) = proposals(store)
    approve(store, tmp_path, merge.id)
    assert folded(pages["beta"])
    a, c = pages["alpha"], pages["gamma"]
    assert engine(store, tmp_path, a, c, AUTO) == ERROR_UNDONE_BEFORE


def test_a_page_with_a_new_file_name_is_recognized(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    by_proposal(store, tmp_path, pages)
    assert unfold(tmp_path) == 0
    renamed = pages["beta"].rename(pages["beta"].with_name("beta-project.md"))
    assert engine(store, tmp_path, pages["alpha"], renamed, AUTO) == ERROR_UNDONE_BEFORE


# -- An interruption at any step --------------------------------------------------------------


STEPS = [
    "check_restorable",
    "mark_pairs_stale",
    "restore_page",
    "_rewrite_links_back",
    "_release_canonical",
    "_record_unfold_outcome",
]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("step", STEPS)
def test_a_stopped_unfold_never_leaves_a_live_page_with_its_old_decision(
    store: Any,
    tmp_path: Path,
    pages: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
    when: str,
) -> None:
    question = by_question(store, tmp_path, pages)
    real = getattr(unfold_module, step)

    def stop(*args: Any, **kwargs: Any) -> Any:
        if when == "after":
            real(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(unfold_module, step, stop)
        with pytest.raises(KeyboardInterrupt):
            unfold(tmp_path)
    if folded(pages["beta"]):
        assert unfold(tmp_path) == 0  # it goes on
    assert not folded(pages["beta"])
    a, b = pages["alpha"], pages["beta"]
    assert engine(store, tmp_path, a, b, AUTO) == ERROR_UNDONE_BEFORE
    (asked,) = open_questions(store)
    assert asked.id != question
    capsys.readouterr()
    ingest(tmp_path)
    assert ", 0 fold(s) applied" in capsys.readouterr().out and not folded(b)
    assert propose(tmp_path) == 0 and len(proposals(store)) == 1


def test_a_body_that_aged_out_changes_nothing(
    store: Any, tmp_path: Path, pages: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    by_question(store, tmp_path, pages)

    def gone(*_args: Any, **_kwargs: Any) -> bytes:
        from athenaeum.storage import UndoError

        raise UndoError("no such entry")

    monkeypatch.setattr("athenaeum.fold_bodies.read_undo", gone)
    assert unfold(tmp_path) == 2
    assert folded(pages["beta"])
    assert not lookup_pair(store, make_pair_key("alpha", "beta")).stale


# -- The exit code ----------------------------------------------------------------------------


def test_a_queued_unfold_is_not_a_success(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    by_proposal(store, tmp_path, pages)
    pages["alpha"].write_text(pages["alpha"].read_text("utf-8") + "Edited since.\n", "utf-8")
    capsys.readouterr()
    assert unfold(tmp_path, "beta", "--json") == 1
    said = json.loads(capsys.readouterr().out)
    assert (said["ok"], said["action"]) == (False, "queued")
    assert "still folded" in said["error"]
    # Nothing was undone, so the ruling and the answer stand.
    assert folded(pages["beta"])
    assert not was_undone(store.directory("wiki"), said["details"]["merge_id"])


def test_a_link_that_two_folds_share_is_named(
    store: Any, tmp_path: Path, pages: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    shared = store.directory("wiki") / "shared.md"
    write_page(shared, "See [[beta]] and [[gamma]].\n", uid="shared")
    by_proposal(store, tmp_path, pages, "beta", "gamma")
    capsys.readouterr()
    assert unfold(tmp_path) == 1
    assert "shared.md" in capsys.readouterr().err
    assert not folded(pages["beta"])


def test_unfold_waits_for_a_running_pass(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    by_proposal(store, tmp_path, pages)
    with RunLock(tmp_path):
        assert unfold(tmp_path) not in (0, 1, 2)
    assert folded(pages["beta"])


# -- Reading it from the ledger ---------------------------------------------------------------


def test_what_counts_as_undone(store: Any, tmp_path: Path, pages: dict[str, Path]) -> None:
    wiki = store.directory("wiki")
    ref = {name: page_ref(path.stem, meta_of(path)) for name, path in pages.items()}
    assert undone_between(wiki, ref.values()) == []
    merge = by_proposal(store, tmp_path, pages, "beta", "gamma")
    assert undone_between(wiki, ref.values()) == [] and not was_undone(wiki, merge)
    assert unfold(tmp_path) == 0
    assert was_undone(wiki, merge) and not was_undone(wiki, "another")
    assert undone_between(wiki, [ref["alpha"], ref["beta"]]) == [merge]
    assert undone_between(wiki, [ref["beta"], ref["gamma"]]) == [merge]
    assert undone_between(wiki, [ref["alpha"], ref["gamma"]]) == []  # still one page
    # Another page under the old name is another page.
    assert undone_between(wiki, [ref["alpha"], page_ref("beta", {"uid": "new"})]) == []


def test_a_page_that_leads_nowhere_does_not_count(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    merge = by_proposal(store, tmp_path, pages)
    pages["alpha"].rename(pages["alpha"].with_name("moved.md"))
    assert folded(pages["beta"]) and not was_undone(store.directory("wiki"), merge)


def test_a_record_from_before_uids_were_kept_is_read_by_file_name(
    store: Any, tmp_path: Path, pages: dict[str, Path]
) -> None:
    merge = by_proposal(store, tmp_path, pages)
    ledger = default_merge_provenance_path(store.directory("wiki"))
    record = json.loads(ledger.read_text("utf-8"))
    assert {entry["page"] for entry in record.pop("page_uids")} == {"alpha", "beta"}
    # As a store that was moved has it, too.
    record["folded_sources"] = ["/somewhere/else/wiki/beta.md"]
    record["links_rewritten"] = []
    ledger.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert unfold(tmp_path) == 0 and was_undone(store.directory("wiki"), merge)
