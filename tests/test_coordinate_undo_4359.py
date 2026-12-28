# SPDX-License-Identifier: Apache-2.0
"""``decisions challenge-coordinate`` takes back the values an answer wrote (athenaeum#4359)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import coordinate_undo, decision_answers, storage
from athenaeum.cli import main
from athenaeum.comparator import (
    VERDICT_DISTINCT,
    VERDICT_UNDERDETERMINED,
    compare_pages,
    page_from_path,
    record_comparison,
)
from athenaeum.coordinate_record import WRITE_KIND
from athenaeum.coordinate_undo import challenge_answer
from athenaeum.decision_answers import apply_decision_answers
from athenaeum.erasure import ErasureKeyError, purge_erasure_key
from athenaeum.models import stamp_tombstone
from athenaeum.resolution_claims import list_active_resolution_claims
from athenaeum.storage.runlock import RunLock
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import challenge_coordinate_answer, iter_live_entries
from tests.coordinate_undo_support import (
    ID_A,
    ID_B,
    PAIR,
    UID_A,
    answer,
    ask,
    conflicting_client,
    edit,
    give,
    meta_of,
    open_questions,
    rows,
    scope,
    two_pages,
    write_page,
)

APART = scope("launch/alpha", "launch/beta")


def _compare(store: Any, a: Path, b: Path, lock: Any) -> dict[str, Any]:
    """What a pass over the wiki does with the pair: compare, then act on the verdict."""
    page_a, page_b = page_from_path(a), page_from_path(b)
    result = record_comparison(store, page_a, page_b, client=conflicting_client(), lock=lock)
    if result["ok"] and not result["skipped"]:
        apply_verdict_effect(
            page_a, page_b, result["outcome"], store=store, path_a=a, path_b=b, config=None
        )
    return result


def _challenge(store: Any, lock: Any, answer_id: str) -> dict[str, Any]:
    result = challenge_answer(store, answer_id, lock=lock)
    values: dict[str, Any] = result["values"]
    return values


def _reasons(values: dict[str, Any]) -> dict[str, str]:
    return {item["page"]: item["reason"] for item in values["kept"]}


# -- the cause --------------------------------------------------------------------------


def test_marking_the_verdict_stale_alone_leaves_the_answer_in_charge(
    store: Any, tmp_path: Path
) -> None:
    """The cause: the ledger step leaves the values, and the next comparison reads them."""
    a, b = two_pages(store)
    unanswered = compare_pages(page_from_path(a), page_from_path(b), client=conflicting_client())
    assert unanswered.verdict == VERDICT_UNDERDETERMINED
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        assert challenge_coordinate_answer(store, answer_id, lock=lock)["marked_stale"] == 1
        again = _compare(store, a, b, lock)
    assert (again["verdict"], again["skipped"]) == (VERDICT_DISTINCT, None)
    assert again["outcome"].separator == ["scope"]


@pytest.mark.parametrize(
    "answerer", [{"id": "user:alex", "kind": "human"}, {"id": "agent:triage", "kind": "agent"}]
)
def test_a_challenged_answer_no_longer_decides_the_pair(
    store: Any, tmp_path: Path, answerer: dict[str, str]
) -> None:
    a, b = two_pages(store)
    before = [a.read_bytes(), b.read_bytes()]
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART, answerer=answerer)
        assert meta_of(a)["claimed_scope"] == "launch/alpha"
        result = challenge_answer(store, answer_id, lock=lock)
        assert [a.read_bytes(), b.read_bytes()] == before
        assert result["marked_stale"] == 1 and result["pairs"] == [PAIR]
        assert result["values"] == {
            "status": "taken-back",
            "left": 0,
            "restored": [],
            "removed": [
                {"page": ID_A, "fields": ["claimed_scope"]},
                {"page": ID_B, "fields": ["claimed_scope"]},
            ],
            "unchanged": [],
            "withdrawn": [],
            "kept": [],
        }
        again = _compare(store, a, b, lock)
        assert again["verdict"] == VERDICT_UNDERDETERMINED
        (asked,) = open_questions(store)
        # Fresh now: a further pass neither compares nor asks.
        assert _compare(store, a, b, lock)["skipped"] == "fresh"
        assert [q.id for q in open_questions(store)] == [asked.id]
    assert asked.id != answer_id


def test_the_old_answer_file_is_not_applied_to_the_question_asked_again(
    store: Any, tmp_path: Path
) -> None:
    """Same pair, same day, and the answered block already archived: the file stays on disk."""
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        (store.directory("wiki") / "_pending_questions.md").write_text(
            "# Pending Questions\n", encoding="utf-8"
        )  # what the archive step leaves
        _challenge(store, lock, first)
        _compare(store, a, b, lock)
        (asked,) = open_questions(store)
        report = apply_decision_answers(store, lock=lock)
        assert report.applied == 0
        assert [q.id for q in open_questions(store)] == [asked.id]
        assert "claimed_scope" not in meta_of(a)
        # A new answer to it works, and can be challenged in turn.
        give(store, asked.id, APART)
        assert apply_decision_answers(store, lock=lock).applied == 1
        assert _challenge(store, lock, asked.id)["status"] == "taken-back"
    assert "claimed_scope" not in meta_of(a)


def test_answer_archive_challenge_and_compare_through_the_real_pass(
    store: Any, tmp_path: Path
) -> None:
    """``ingest-answers`` applies the answer and archives the block; the challenge comes later."""
    a, b = two_pages(store)
    first = ask(store, a, b)
    give(store, first, APART)
    ingest = ["ingest-answers", "--path", str(tmp_path)]
    assert main(ingest) == 0
    assert meta_of(a)["claimed_scope"] == "launch/alpha"
    assert open_questions(store) == []
    assert (tmp_path / "wiki" / "_pending_questions_archive.md").exists()
    assert main(["decisions", "challenge-coordinate", first, "--path", str(tmp_path)]) == 0
    with RunLock(tmp_path) as lock:
        assert _compare(store, a, b, lock)["verdict"] == VERDICT_UNDERDETERMINED
    (asked,) = open_questions(store)
    assert main(ingest) == 0
    assert [q.id for q in open_questions(store)] == [asked.id]
    assert "claimed_scope" not in meta_of(a) and "claimed_scope" not in meta_of(b)


def test_a_scope_that_the_model_filled_in_is_taken_back_too(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(
        store, {"claimed_scope": "the spring launch"}, {"claimed_scope": "the autumn launch"}
    )
    judge = MagicMock()
    text = json.dumps({"scope_sameness": "same", "rationale": "test"})
    judge.messages.create.return_value = MagicMock(content=[MagicMock(text=text)])
    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        give(store, decision_id, {"subject": {ID_A: "launch", ID_B: "launch"}})
        assert apply_decision_answers(store, lock=lock, client=judge).applied == 1
        assert meta_of(b)["claimed_scope"] == "the spring launch"
        _challenge(store, lock, decision_id)
    assert meta_of(a)["claimed_scope"] == "the spring launch"
    assert meta_of(b)["claimed_scope"] == "the autumn launch"
    assert "subject" not in meta_of(a) and "subject" not in meta_of(b)


# -- the record -------------------------------------------------------------------------


def test_the_record_names_answer_page_and_field_and_holds_no_value(
    store: Any, tmp_path: Path
) -> None:
    two_pages(store, a={"claimed_scope": "private/marker-earlier"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        writes = [r for r in rows(store) if r["kind"] == WRITE_KIND]
        assert [(r["page"], r["uid"][:1], r["fields"], r["absent"]) for r in writes] == [
            (ID_A, "a", ["claimed_scope"], []),
            (ID_B, "b", ["claimed_scope"], ["claimed_scope"]),
        ]
        assert {r["decision_id"] for r in writes} == {answer_id}
        assert writes[0]["undo_id"] and not writes[1]["undo_id"]
        result = challenge_answer(store, answer_id, lock=lock)
    for line in (json.dumps(writes), json.dumps(result)):
        assert "marker-earlier" not in line and "launch/alpha" not in line
    for path in store.directory("wiki").glob("_*.*"):
        assert "marker-earlier" not in path.read_text(encoding="utf-8"), path.name


def test_an_answer_that_cannot_be_recorded_writes_nothing(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "old/path"})
    before = [a.read_bytes(), b.read_bytes()]

    def refuse(*_args: Any, **_kwargs: Any) -> str:
        raise storage.UndoError("no room")

    with RunLock(tmp_path) as lock:
        give(store, ask(store, a, b), APART)
        monkeypatch.setattr(storage, "put_undo_for_path", refuse)
        (outcome,) = apply_decision_answers(store, lock=lock).outcomes
        assert outcome.error_code == "undo_record_failed"
        assert [a.read_bytes(), b.read_bytes()] == before
        assert len(open_questions(store)) == 1
        monkeypatch.undo()


# -- putting back -----------------------------------------------------------------------


def test_an_earlier_value_and_its_source_come_back(store: Any, tmp_path: Path) -> None:
    sources = {"claimed_scope": "user:alex", "name": "user:sam"}
    a, b = two_pages(store, a={"claimed_scope": "old/path", "field_sources": sources})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        edit(a, note="written later")  # another field: it must survive
        values = _challenge(store, lock, answer_id)
    assert values["restored"] == [{"page": ID_A, "fields": ["claimed_scope"]}]
    assert values["removed"] == [{"page": ID_B, "fields": ["claimed_scope"]}]
    meta = meta_of(a)
    assert (meta["claimed_scope"], meta["field_sources"]) == ("old/path", sources)
    assert meta["note"] == "written later"


@pytest.mark.parametrize(
    "change",
    [
        {"claimed_scope": "person/choice"},
        # The same value, which somebody has since given a source of its own.
        {"field_sources": {"claimed_scope": "user:sam"}},
    ],
)
def test_a_field_changed_since_is_left_and_named_and_the_rest_is_undone(
    store: Any, tmp_path: Path, change: dict[str, Any]
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(
            store, lock, {**APART, "memory-class": {ID_A: "decision", ID_B: "decision"}}
        )
        edit(a, **change)
        held = meta_of(a)["claimed_scope"]
        values = _challenge(store, lock, answer_id)
    assert values["kept"] == [
        {"page": ID_A, "fields": ["claimed_scope"], "reason": "changed since the answer"}
    ]
    assert meta_of(a)["claimed_scope"] == held
    assert "memory_class" not in meta_of(a)
    assert not {"claimed_scope", "memory_class"} & set(meta_of(b))


def test_a_page_that_changes_during_the_challenge_is_read_again(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store)
    real, raced = coordinate_undo._walk_back, []

    def race(*args: Any) -> Any:
        if not raced:
            raced.append(True)
            edit(a, claimed_scope="person/choice")
        return real(*args)

    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        monkeypatch.setattr(coordinate_undo, "_walk_back", race)
        values = _challenge(store, lock, answer_id)
    assert _reasons(values) == {ID_A: "changed since the answer"}
    assert meta_of(a)["claimed_scope"] == "person/choice"


# -- pages that moved -------------------------------------------------------------------


def test_a_renamed_page_is_found_by_its_uid(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        moved = a.rename(a.with_name("launch-plan.md"))
        write_page(a, "Another page took the name.\n", uid="c" * 16, claimed_scope="launch/alpha")
        values = _challenge(store, lock, answer_id)
    assert {"page": ID_A, "fields": ["claimed_scope"], "now": "launch-plan"} in values["removed"]
    assert "claimed_scope" not in meta_of(moved)
    assert meta_of(a)["claimed_scope"] == "launch/alpha"


def test_a_folded_a_removed_and_a_doubled_page_are_skipped_and_named(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        write_page(a, "", **stamp_tombstone(meta_of(a), "launch"))
        folded = a.read_bytes()
        b.unlink()
        values = _challenge(store, lock, answer_id)
        assert _reasons(values) == {
            ID_A: "the page has been folded into another page",
            ID_B: "the page was not found (removed or retired)",
        }
        assert a.read_bytes() == folded

        a.unlink()
        two_pages(store)
        second = answer(store, lock, APART)
        text = a.read_text(encoding="utf-8")
        a.unlink()
        for name in ("one.md", "two.md"):
            a.with_name(name).write_text(text, encoding="utf-8")
        assert _reasons(_challenge(store, lock, second)) == {ID_A: "several pages carry its uid"}


# -- more than one answer or challenge --------------------------------------------------


def test_a_second_challenge_changes_nothing_and_says_so(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        _challenge(store, lock, answer_id)
        edit(a, claimed_scope="launch/alpha")  # a person's own, and the answer's value again
        before = [a.read_bytes(), b.read_bytes(), len(rows(store))]
        result = challenge_answer(store, answer_id, lock=lock)
        assert [a.read_bytes(), b.read_bytes(), len(rows(store))] == before
    assert result["marked_stale"] == 0
    assert result["values"]["status"] == "already-challenged"


@pytest.mark.parametrize("newest_first", [True, False])
def test_two_answers_to_one_field_are_taken_back_in_any_order(
    store: Any, tmp_path: Path, newest_first: bool
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "old/path"})
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        second = answer(store, lock, scope("launch/gamma", "launch/delta"))
        if newest_first:
            _challenge(store, lock, second)
            assert meta_of(a)["claimed_scope"] == "launch/alpha"
            _challenge(store, lock, first)
        else:
            values = _challenge(store, lock, first)
            assert _reasons(values)[ID_A] == "a later answer wrote it"
            assert meta_of(a)["claimed_scope"] == "launch/gamma"
            _challenge(store, lock, second)
    assert meta_of(a)["claimed_scope"] == "old/path"
    assert "claimed_scope" not in meta_of(b)


def test_a_value_that_another_answer_confirmed_stays(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        second = answer(store, lock, APART)
        assert set(_reasons(_challenge(store, lock, first)).values()) == {"a later answer wrote it"}
        assert meta_of(a)["claimed_scope"] == "launch/alpha"
        _challenge(store, lock, second)
    assert "claimed_scope" not in meta_of(a) and "claimed_scope" not in meta_of(b)


def test_a_value_set_by_hand_after_a_challenge_is_what_a_later_undo_returns_to(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        _challenge(store, lock, answer(store, lock, APART))
        edit(a, claimed_scope="launch/alpha")
        _challenge(store, lock, answer(store, lock, scope("launch/gamma", "launch/delta")))
    assert meta_of(a)["claimed_scope"] == "launch/alpha"


# -- interruptions ----------------------------------------------------------------------


@pytest.mark.parametrize("out_of_order", [False, True])
def test_a_challenge_that_stopped_between_two_pages_is_finished_by_a_rerun(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, out_of_order: bool
) -> None:
    a, b = two_pages(store, b={"claimed_scope": "old/path"})
    real, calls = coordinate_undo._undo_page, []

    def stop(*args: Any) -> Any:
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        if out_of_order:
            first, answer_id = answer_id, answer(store, lock, scope("launch/c", "launch/d"))
            _challenge(store, lock, first)
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(coordinate_undo, "_undo_page", stop)
            challenge_answer(store, answer_id, lock=lock)
        assert "claimed_scope" not in meta_of(a) and meta_of(b)["claimed_scope"] != "old/path"
        result = challenge_answer(store, answer_id, lock=lock)
    assert result["values"]["unchanged"] == [{"page": ID_A, "fields": ["claimed_scope"]}]
    assert result["values"]["restored"] == [{"page": ID_B, "fields": ["claimed_scope"]}]
    assert result["marked_stale"] == 1 and result["values"]["kept"] == []


def test_an_answer_that_stopped_between_two_pages_and_ran_again_is_undone_whole(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "old/path"})
    real = decision_answers._write_text

    def stop(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == b:
            raise KeyboardInterrupt
        return real(path, *args, **kwargs)

    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        give(store, decision_id, APART)
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(decision_answers, "_write_text", stop)
            apply_decision_answers(store, lock=lock)
        assert meta_of(a)["claimed_scope"] == "launch/alpha"
        assert apply_decision_answers(store, lock=lock).applied == 1
        _challenge(store, lock, decision_id)
    assert meta_of(a)["claimed_scope"] == "old/path"
    assert "claimed_scope" not in meta_of(b)


def test_a_challenged_answer_that_never_finished_is_not_applied_again(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted after its page writes, its question is still open and its file on disk."""
    a, b = two_pages(store)

    def stop(*_args: Any, **_kwargs: Any) -> int:
        raise KeyboardInterrupt

    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        give(store, decision_id, APART)
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr("athenaeum.verdicts.mark_pairs_stale", stop)
            apply_decision_answers(store, lock=lock)
        assert _challenge(store, lock, decision_id)["status"] == "taken-back"
        (outcome,) = apply_decision_answers(store, lock=lock).outcomes
        assert outcome.error_code == "answer_challenged"
        assert "claimed_scope" not in meta_of(a)
        # The item is still open, and a new answer to it is applied.
        give(store, decision_id, scope("launch/gamma", "launch/delta"))
        assert apply_decision_answers(store, lock=lock).applied == 1
    assert meta_of(a)["claimed_scope"] == "launch/gamma"


def test_an_open_follow_up_goes_with_the_answer_that_raised_it(store: Any, tmp_path: Path) -> None:
    """A same-subject answer with no model to judge the scope queues a scope item at once."""
    a, b = two_pages(
        store, {"claimed_scope": "the spring launch"}, {"claimed_scope": "the autumn launch"}
    )
    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        give(store, decision_id, {"subject": {ID_A: "launch", ID_B: "launch"}})
        assert apply_decision_answers(store, lock=lock).applied == 1
        (follow_up,) = open_questions(store)
        _challenge(store, lock, decision_id)
        assert _compare(store, a, b, lock)["verdict"] == VERDICT_UNDERDETERMINED
        (asked,) = open_questions(store)
        assert asked.id != follow_up.id and decision_id in asked.description
        # It can still be answered, and that answer may raise a follow-up of its own.
        give(store, asked.id, {"subject": {ID_A: "launch", ID_B: "launch"}})
        outcomes = {o.decision_id: o for o in apply_decision_answers(store, lock=lock).outcomes}
        assert outcomes[asked.id].applied, outcomes[asked.id]
        (last,) = open_questions(store)
        assert last.id != asked.id


def test_a_pair_that_a_later_answer_decided_stays_decided(store: Any, tmp_path: Path) -> None:
    """The second answer keeps the pages apart by itself, whatever the first one said."""
    a, b = two_pages(
        store, {"claimed_scope": "the spring launch"}, {"claimed_scope": "the autumn launch"}
    )
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, {"subject": {ID_A: "launch", ID_B: "launch"}})
        second = answer(store, lock, APART)
        assert challenge_answer(store, first, lock=lock)["marked_stale"] == 0
        assert "subject" not in meta_of(a)
        assert _compare(store, a, b, lock)["skipped"] == "fresh"
        assert challenge_answer(store, second, lock=lock)["marked_stale"] == 1


def test_a_key_that_cannot_be_read_now_stops_the_challenge(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A locked keychain is not a lost key: nothing is written, so it can be run again."""
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
    before = [a.read_bytes(), b.read_bytes(), rows(store)]

    def locked(self: Any) -> bytes:
        raise ErasureKeyError("locked")

    argv = ["decisions", "challenge-coordinate", answer_id, "--path", str(tmp_path)]
    with monkeypatch.context() as patch:
        patch.setattr("athenaeum.erasure.LocalFileKeySource.load", locked)
        assert main(argv) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert [a.read_bytes(), b.read_bytes(), rows(store)] == before
    assert main(argv) == 0
    assert "claimed_scope" not in meta_of(a)


def test_a_page_that_stays_busy_can_be_challenged_again(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        with monkeypatch.context() as patch:
            patch.setattr(coordinate_undo, "_ATTEMPTS", 0)
            values = _challenge(store, lock, answer_id)
        assert values["status"] == "partial" and len(values["kept"]) == 2
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"
    assert "claimed_scope" not in meta_of(a)


def test_a_proposal_drafted_from_the_answer_is_marked_stale(store: Any, tmp_path: Path) -> None:
    two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
    with pytest.MonkeyPatch.context() as patch:
        marked: list[str] = []
        patch.setattr(
            "athenaeum.dimension_proposals.mark_proposals_stale_for_decision",
            lambda _store, decision_id, **_kw: marked.append(decision_id),
        )
        assert main(["decisions", "challenge-coordinate", answer_id, "--path", str(tmp_path)]) == 0
    assert marked == [answer_id]


# -- what cannot be undone --------------------------------------------------------------


def test_after_the_undo_window_added_values_go_and_replaced_ones_are_named(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "old/path"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        storage.purge_undo(window_days=1, now=4_000_000_000.0)
        values = _challenge(store, lock, answer_id)
    assert _reasons(values) == {ID_A: "the copy of the earlier value is no longer in the undo area"}
    assert meta_of(a)["claimed_scope"] == "launch/alpha"
    assert "claimed_scope" not in meta_of(b)


def test_without_the_key_of_the_record_nothing_is_guessed(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        assert purge_erasure_key()
        values = _challenge(store, lock, answer_id)
    assert all("key" in reason for reason in _reasons(values).values())
    assert meta_of(a)["claimed_scope"] == "launch/alpha"


@pytest.mark.parametrize(
    ("then", "now"),
    [
        ({"access": "personal"}, {"access": "internal"}),
        ({"access": "internal"}, {"access": "open"}),
        ({"audience": ["ops"]}, {"audience": ["ops", "sales"]}),
        ({"pii": True}, {"pii": None}),
        ({"embedded": False}, {"embedded": None}),
    ],
)
def test_an_earlier_value_is_not_put_on_a_page_that_more_people_read_now(
    store: Any, tmp_path: Path, then: dict[str, Any], now: dict[str, Any]
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "private/marker", **then})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        edit(a, **now)
        values = _challenge(store, lock, answer_id)
    assert _reasons(values) == {
        ID_A: "more people may read the page now than when it held the earlier value"
    }
    assert "private/marker" not in a.read_text(encoding="utf-8")


def test_an_earlier_value_returns_to_a_page_that_fewer_people_read_now(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "old/path", "access": "open"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        edit(a, access="confidential")
        _challenge(store, lock, answer_id)
    assert meta_of(a)["claimed_scope"] == "old/path"


def _forget_the_record(store: Any) -> None:
    """Leave the ledger as an earlier version would have."""
    kept = [json.dumps(r) for r in rows(store) if r["kind"] != WRITE_KIND]
    path = store.directory("wiki") / "_resolution_claims.jsonl"
    path.write_text("".join(line + "\n" for line in kept), encoding="utf-8")


def test_an_answer_from_before_the_record_only_marks_its_verdicts_and_says_so(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
    _forget_the_record(store)
    argv = ["decisions", "challenge-coordinate", answer_id, "--path", str(tmp_path)]
    assert main(argv) == 1
    out = capsys.readouterr().out
    assert "were not restored" in out and "1 verdict(s) stale-marked" in out
    assert meta_of(a)["claimed_scope"] == "launch/alpha"
    assert all(e.stale for _, e in iter_live_entries(store) if e.pair == PAIR)
    count = len(rows(store))
    assert main(argv) == 1  # still true, and nothing to add to the record
    assert "were not restored" in capsys.readouterr().out
    assert len(rows(store)) == count


# -- the command ------------------------------------------------------------------------


def test_the_command_names_each_page_and_field_and_never_a_value(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = two_pages(store, a={"claimed_scope": "private/marker"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
    edit(b, claimed_scope="person/choice")
    assert main(["decisions", "challenge-coordinate", answer_id, "--path", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "page-a: claimed_scope: earlier value restored" in out
    assert "page-b: claimed_scope: NOT restored: changed since the answer" in out
    for value in ("private/marker", "person/choice", "launch/"):
        assert value not in out
    assert meta_of(a)["claimed_scope"] == "private/marker"


def test_an_unknown_id_records_nothing(store: Any, tmp_path: Path) -> None:
    two_pages(store)
    with RunLock(tmp_path) as lock:
        assert _challenge(store, lock, "no-such-answer")["status"] == "unknown"
    assert not (tmp_path / "wiki" / "_resolution_claims.jsonl").exists()


def test_a_challenged_answer_is_no_longer_an_active_claim(store: Any, tmp_path: Path) -> None:
    two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        assert [c["decision_id"] for c in list_active_resolution_claims(store)] == [answer_id]
        _challenge(store, lock, answer_id)
    assert list_active_resolution_claims(store) == []


def test_a_page_without_a_uid_is_known_by_its_name(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    edit(a, uid=None)
    edit(b, uid=None)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        a.rename(a.with_name("elsewhere.md"))
        values = _challenge(store, lock, answer_id)
    assert _reasons(values) == {ID_A: "the page was not found (removed or retired)"}
    assert "claimed_scope" not in meta_of(b)
    assert UID_A not in b.read_text(encoding="utf-8")
