# SPDX-License-Identifier: Apache-2.0
"""A challenge also takes back what verdicts made of the answered values (athenaeum#4359).

A comparison that runs between the answer and its challenge reads the answered values and
may write a relation, a question or a flag because of them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import coordinate_record, storage
from athenaeum.cli import main
from athenaeum.comparator import (
    COEXIST_SEPARATOR,
    HUMAN_RULING_VERSION,
    CompareOutcome,
    compare_pages,
    ledger_outcome,
    page_from_path,
    record_comparison,
)
from athenaeum.coordinate_record import DERIVED_KIND, WRITE_KIND
from athenaeum.coordinate_undo import challenge_answer
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.erasure import ERASURE_KEY_FILENAME
from athenaeum.models import stamp_tombstone
from athenaeum.storage import local
from athenaeum.storage.runlock import RunLock
from athenaeum.verdict_effects import apply_verdict_effect, queue_coordinate_batch
from athenaeum.verdicts import lookup_pair, make_pair_key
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
#: Everything but the scope is known, so the scope alone decides what a verdict is.
FULL = {"subject": "launch", "memory_class": "decision", "valid_from": "2026-01-01"}


def _pass(store: Any, a: Path, b: Path, lock: Any, relation: str = "conflicting") -> dict[str, Any]:
    """What a pass over the wiki does with a pair: compare, then act on the verdict."""
    page_a, page_b = page_from_path(a), page_from_path(b)
    client = conflicting_client(relation)
    result = record_comparison(store, page_a, page_b, client=client, lock=lock)
    if result["ok"] and not result["skipped"]:
        apply_verdict_effect(
            page_a, page_b, result["outcome"], store=store, path_a=a, path_b=b, config=None
        )
    return result


def _truth(a: Path, b: Path, relation: str = "conflicting") -> str | None:
    pages = page_from_path(a), page_from_path(b)
    return compare_pages(*pages, client=conflicting_client(relation)).verdict


def _third(store: Any, value: str, **meta: Any) -> Path:
    path: Path = store.directory("wiki") / "page-c.md"
    write_page(path, "The launch is on May 2.\n", uid="c" * 16, claimed_scope=value, **meta)
    return path


def _challenge(store: Any, lock: Any, answer_id: str) -> dict[str, Any]:
    values: dict[str, Any] = challenge_answer(store, answer_id, lock=lock)["values"]
    return values


def _cli(tmp_path: Path, answer_id: str) -> int:
    return main(["decisions", "challenge-coordinate", answer_id, "--path", str(tmp_path)])


# -- relations --------------------------------------------------------------------------


def test_a_relation_written_on_the_answered_values_goes_with_them(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, FULL, FULL)
    truth = _truth(a, b)
    before = [meta_of(a), meta_of(b)]
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        assert _pass(store, a, b, lock)["verdict"] == "specialization"
        assert meta_of(b)["refines"] == [ID_A]
        values = _challenge(store, lock, answer_id)
        assert [meta_of(a), meta_of(b)] == before
        assert (values["status"], values["kept"]) == ("taken-back", [])
        assert {"page": ID_B, "fields": ["refines"], "of": ID_A} in values["removed"]
        assert _pass(store, a, b, lock)["verdict"] == truth != "distinct"
        assert len(open_questions(store)) == 1


def test_a_verdict_on_another_pair_that_read_the_value_is_reopened(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, FULL, FULL)
    c = _third(store, "launch", **FULL)
    pair = make_pair_key(ID_A, "page-c")
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        assert _pass(store, a, c, lock)["verdict"] == "specialization"
        assert meta_of(a)["refines"] == ["page-c"]
        result = challenge_answer(store, answer_id, lock=lock)
        assert "refines" not in meta_of(a)
        assert pair in result["pairs"] and result["values"]["status"] == "taken-back"
        again = _pass(store, a, c, lock)
    assert again["skipped"] != "fresh"
    assert again["verdict"] == _truth(a, c)


def test_a_verdict_that_did_not_read_the_value_stays(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, FULL, {**FULL, "claimed_scope": "launch/zeta"})
    c = _third(store, "launch/eta", **FULL)
    with RunLock(tmp_path) as lock:
        assert _pass(store, b, c, lock)["verdict"] == "distinct"
        answer_id = answer(store, lock, {"scope": {ID_A: "launch/alpha"}})
        assert challenge_answer(store, answer_id, lock=lock)["pairs"] == [PAIR]
        entry = lookup_pair(store, make_pair_key(ID_B, "page-c"))
    assert entry is not None and not entry.stale


def test_a_relation_from_before_the_answer_or_by_hand_stays(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, FULL, {**FULL, "refines": ["page-z"]})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        _pass(store, a, b, lock)
        assert meta_of(b)["refines"] == ["page-z", ID_A]
        _challenge(store, lock, answer_id)
    assert meta_of(b)["refines"] == ["page-z"]


def test_a_relation_that_somebody_gave_a_source_is_named_and_left(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, FULL, FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        _pass(store, a, b, lock)
        edit(b, field_sources={"refines": "user:sam"})
        values = _challenge(store, lock, answer_id)
        assert values["status"] == "partial"
        (kept,) = values["kept"]
        assert (kept["page"], kept["fields"], kept["of"]) == (ID_B, ["refines"], ID_A)
        edit(b, refines=None)  # settled by hand
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"


def test_a_pair_that_a_person_has_ruled_on_is_not_reopened(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, FULL, FULL)
    c = _third(store, "launch", **FULL)
    pair = make_pair_key(ID_A, "page-c")
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        _pass(store, a, c, lock)
        ledger_outcome(
            store,
            page_from_path(a),
            page_from_path(c),
            CompareOutcome(
                verdict="distinct",
                separator=[COEXIST_SEPARATOR],
                comparator_version=HUMAN_RULING_VERSION,
            ),
            lock=lock,
            decided_by="human:q1",
        )
        result = challenge_answer(store, answer_id, lock=lock)
        assert pair not in result["pairs"]
        entry = lookup_pair(store, pair)
    assert entry is not None and not entry.stale and entry.decided_by == "human:q1"
    assert meta_of(a)["refines"] == ["page-c"]


@pytest.mark.parametrize("written", ["Page A", "Page-A", ID_A])
def test_a_relation_a_person_wrote_in_other_words_is_not_the_engines(
    store: Any, tmp_path: Path, written: str
) -> None:
    """The engine adds nothing next to it, so there is nothing of the engine's to remove."""
    a, b = two_pages(store, FULL, {**FULL, "refines": [written]})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        page_a, page_b = page_from_path(a), page_from_path(b)
        outcome = CompareOutcome(
            verdict="specialization", specific_side="b", comparator_version="v1.gate2"
        )
        ledger_outcome(store, page_a, page_b, outcome, lock=lock)
        apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=a, path_b=b, config=None)
        assert [r for r in rows(store) if r["kind"] == DERIVED_KIND] == []
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"
    assert meta_of(b)["refines"] == [written]


def test_a_relation_that_a_standing_verdict_also_rests_on_stays(store: Any, tmp_path: Path) -> None:
    """Two answers, one relation: it goes with the last of them."""
    a, b = two_pages(store, FULL, FULL)
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, scope("launch", "launch/eu"))
        _pass(store, a, b, lock)
        second = answer(store, lock, scope("launch", "launch/us"))
        # The engine reaches the same verdict again, on the second answer's values.
        page_a, page_b = page_from_path(a), page_from_path(b)
        outcome = CompareOutcome(
            verdict="specialization", specific_side="b", comparator_version="v1.gate2"
        )
        ledger_outcome(store, page_a, page_b, outcome, lock=lock)
        apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=a, path_b=b, config=None)
        _challenge(store, lock, first)
        assert meta_of(b)["refines"] == [ID_A]
        assert _challenge(store, lock, second)["status"] == "taken-back"
    assert not {"refines", "claimed_scope"} & set(meta_of(b))


def test_a_relation_added_by_hand_after_a_challenge_is_not_taken_back_later(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store, FULL, FULL)
    c = _third(store, "launch/alpha", **FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        _pass(store, a, b, lock)
        _pass(store, a, c, lock)
        edit(c, field_sources={"refines": "user:sam"})  # keeps the challenge open
        assert _challenge(store, lock, answer_id)["status"] == "partial"
        assert "refines" not in meta_of(b)
        edit(b, refines=[ID_A])
        edit(c, field_sources=None)
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"
    assert "refines" not in meta_of(c)
    assert meta_of(b)["refines"] == [ID_A]


def test_a_relation_on_a_page_that_is_away_is_not_forgotten(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, FULL, FULL)
    c = _third(store, "launch/alpha/x", **FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        _pass(store, a, c, lock)
        assert meta_of(c)["refines"] == [ID_A]
        aside = c.rename(c.with_suffix(".aside"))
        assert _challenge(store, lock, answer_id)["status"] == "partial"
        aside.rename(c)
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"
    assert "refines" not in meta_of(c)


# -- questions and flags ----------------------------------------------------------------


@pytest.mark.parametrize("relation", ["conflicting", "equivalent"])
def test_a_question_raised_on_the_answered_values_is_withdrawn(
    store: Any, tmp_path: Path, relation: str
) -> None:
    a, b = two_pages(store, FULL, FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch/eu", "launch/eu"))
        _pass(store, a, b, lock, relation)
        (raised,) = open_questions(store)
        assert raised.decision_kind != "coordinate"
        assert ("contradictions_detected" in meta_of(a)) == (relation == "conflicting")
        values = _challenge(store, lock, answer_id)
        assert values["withdrawn"] == [{"question": raised.id, "pair": PAIR}]
        assert values["status"] == "taken-back" and open_questions(store) == []
        for path in (a, b):
            assert not {"contradictions_detected", "status"} & set(meta_of(path))
        _pass(store, a, b, lock, relation)
        assert len(open_questions(store)) == 1


def test_a_question_with_an_answer_on_its_way_is_kept_and_named(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, FULL, FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch/eu", "launch/eu"))
        _pass(store, a, b, lock)
        (raised,) = open_questions(store)
        write_decision_answer(
            store, decision_id=raised.id, decision_type="question", verdict="no conflict"
        )
        values = _challenge(store, lock, answer_id)
        assert values["status"] == "partial" and values["withdrawn"] == []
        assert values["kept"][0]["question"] == raised.id
        assert [q.id for q in open_questions(store)] == [raised.id]


@pytest.mark.parametrize("how", ["folded", "superseded"])
def test_a_page_retired_on_the_answered_values_is_named_with_its_undo(
    store: Any, tmp_path: Path, how: str
) -> None:
    a, b = two_pages(store, FULL, FULL)
    c = _third(store, "launch/alpha", **FULL)
    relation = "equivalent" if how == "folded" else "conflicting"
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        _pass(store, a, c, lock, relation)
        if how == "folded":
            write_page(c, "", **stamp_tombstone(meta_of(c), ID_A))
        else:
            edit(c, superseded_by=ID_A)
        values = _challenge(store, lock, answer_id)
    assert values["status"] == "partial"
    (kept,) = [k for k in values["kept"] if k.get("page") == "page-c"]
    assert how in kept["reason"] and "decisions unfold" in kept["reason"]


def _member(one: str, two: str) -> dict[str, Any]:
    sides = {"a": {"id": one, "title": one}, "b": {"id": two, "title": two}}
    request = {"question": "?", "dimensions": ["scope"], "sides": sides}
    return {"pair_key": make_pair_key(one, two), "request": request}


def test_a_pair_in_an_open_batch_is_taken_out_and_asked_about_once(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store)
    _third(store, "q w")
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        members = [_member(ID_A, ID_B), _member(ID_A, "page-c")]
        queue_coordinate_batch(members, store=store, config=None)
        (batch,) = open_questions(store)
        values = _challenge(store, lock, answer_id)
        assert values["withdrawn"] == [{"question": batch.id, "pair": PAIR}]
        (left,) = open_questions(store)
        # The rest of the batch keeps its id and is still asked.
        assert left.id == batch.id and f"- {PAIR}: " not in left.description
        _pass(store, a, b, lock)
    asked = [q.description.count(f"- {PAIR}: ") for q in open_questions(store)]
    assert sorted(asked) == [0, 1]


def test_a_batch_with_an_answer_on_its_way_is_kept_and_not_asked_twice(
    store: Any, tmp_path: Path
) -> None:
    a, b = two_pages(store)
    _third(store, "q w")
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        members = [_member(ID_A, ID_B), _member(ID_A, "page-c")]
        queue_coordinate_batch(members, store=store, config=None)
        (batch,) = open_questions(store)
        give(store, batch.id, APART)
        values = _challenge(store, lock, answer_id)
        assert values["status"] == "partial" and values["kept"][0]["question"] == batch.id
        _pass(store, a, b, lock)
        assert [q.id for q in open_questions(store)] == [batch.id]
        # A batch that is only partly about the pair is asked for the rest of it.
        queue_coordinate_batch(
            [_member(ID_A, ID_B), _member(ID_B, "page-c")], store=store, config=None
        )
    asked = [q.description.count(f"- {PAIR}: ") for q in open_questions(store)]
    assert sorted(asked) == [0, 1]


def test_a_coordinate_question_raised_on_the_answered_value_is_withdrawn(
    store: Any, tmp_path: Path
) -> None:
    """The answer made the scope prose, so another pair had to be asked about."""
    a, b = two_pages(store, {**FULL, "claimed_scope": "launch/alpha"}, FULL)
    c = _third(store, "launch/beta", **FULL)
    assert _truth(a, c) == "distinct"
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("the spring launch", "launch/beta"))
        assert _pass(store, a, c, lock)["verdict"] == "underdetermined"
        (raised,) = open_questions(store)
        values = _challenge(store, lock, answer_id)
        pair = make_pair_key(ID_A, "page-c")
        assert values["withdrawn"] == [{"question": raised.id, "pair": pair}]
        assert _pass(store, a, c, lock)["verdict"] == "distinct"
    assert open_questions(store) == []


def _answer_pair(store: Any, lock: Any, one: str, two: str, dimensions: dict[str, Any]) -> str:
    before = {q.id for q in open_questions(store)}
    queue_coordinate_batch([_member(one, two)], store=store, config=None)
    (asked,) = [q.id for q in open_questions(store) if q.id not in before]
    verdict = {"answers": [{"pair": make_pair_key(one, two), "dimensions": dimensions}]}
    write_decision_answer(
        store,
        decision_id=asked,
        decision_type="coordinate",
        verdict=json.dumps(verdict),
        answerer={"id": "user:alex", "kind": "human"},
    )
    outcomes = {o.decision_id: o for o in apply_decision_answers(store, lock=lock).outcomes}
    assert outcomes[asked].applied, outcomes[asked]
    return asked


def test_an_answer_about_another_pair_stands(store: Any, tmp_path: Path) -> None:
    """Its row also holds the challenged value, but it was not decided on it."""
    base = {"memory_class": "decision", "valid_from": "2026-01-01"}
    a, b = two_pages(store, base, base)
    c = store.directory("wiki") / "page-c.md"
    write_page(c, "The launch is on May 2.\n", uid="c" * 16, **base)
    pair = make_pair_key(ID_A, "page-c")
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        _answer_pair(store, lock, ID_A, "page-c", {"subject": {ID_A: "one", "page-c": "two"}})
        assert pair not in challenge_answer(store, first, lock=lock)["pairs"]
        assert _pass(store, a, c, lock)["skipped"] == "fresh"
    assert open_questions(store) == []


@pytest.mark.parametrize("why", ["its value is gone", "it did not decide"])
def test_an_answer_about_another_pair_that_does_not_carry_the_verdict_is_reopened(
    store: Any, tmp_path: Path, why: str
) -> None:
    base = {"memory_class": "decision", "valid_from": "2026-01-01"}
    a, b = two_pages(store, base, base)
    c = _third(store, "launch/zeta", **base)
    other = "two" if why == "its value is gone" else "one"
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        _answer_pair(store, lock, ID_A, "page-c", {"subject": {ID_A: "one", "page-c": other}})
        if why == "its value is gone":
            edit(c, subject="three")
        pairs = challenge_answer(store, first, lock=lock)["pairs"]
    assert make_pair_key(ID_A, "page-c") in pairs


def _refined_then_answered(store: Any, lock: Any, other: str) -> tuple[Path, Path, str]:
    """A refines C because of the first answer; then a person answers the subject of A and C."""
    a, _b = two_pages(store, FULL, FULL)
    c = _third(store, "launch", **FULL)
    first = answer(store, lock, APART)
    assert _pass(store, a, c, lock)["verdict"] == "specialization"
    assert meta_of(a)["refines"] == ["page-c"]
    _answer_pair(store, lock, ID_A, "page-c", {"subject": {ID_A: "one", "page-c": other}})
    return a, c, first


def test_an_answer_that_separates_a_pair_outlives_the_relation_it_replaced(
    store: Any, tmp_path: Path
) -> None:
    """The `refines:` goes, but the person is not asked about the pair again (athenaeum#4448)."""
    pair = make_pair_key(ID_A, "page-c")
    with RunLock(tmp_path) as lock:
        a, c, first = _refined_then_answered(store, lock, "two")
        result = challenge_answer(store, first, lock=lock)
        assert "refines" not in meta_of(a)
        assert {"page": ID_A, "fields": ["refines"], "of": "page-c"} in result["values"]["removed"]
        assert result["values"]["status"] == "taken-back"
        assert pair not in result["pairs"]
        entry = lookup_pair(store, pair)
        assert entry is not None and not entry.stale and entry.verdict == "distinct"
        assert _pass(store, a, c, lock)["skipped"] == "fresh"
    assert open_questions(store) == []


@pytest.mark.parametrize("why", ["its value is gone", "it did not decide"])
def test_a_pair_whose_answer_does_not_separate_it_is_reopened_with_its_relation(
    store: Any, tmp_path: Path, why: str
) -> None:
    pair = make_pair_key(ID_A, "page-c")
    with RunLock(tmp_path) as lock:
        other = "two" if why == "its value is gone" else "one"
        a, c, first = _refined_then_answered(store, lock, other)
        if why == "its value is gone":
            edit(c, subject="one")
        assert pair in challenge_answer(store, first, lock=lock)["pairs"]
        assert "refines" not in meta_of(a)
        entry = lookup_pair(store, pair)
        assert entry is not None and entry.stale
        assert _pass(store, a, c, lock)["skipped"] != "fresh"


def test_the_file_of_the_challenged_answer_does_not_count_as_an_answer_on_its_way(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted after its page writes, then compared: its own question is still open."""
    a, b = two_pages(store, FULL, FULL)

    def stop(*_args: Any, **_kwargs: Any) -> int:
        raise KeyboardInterrupt

    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        give(store, decision_id, APART)
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr("athenaeum.verdicts.mark_pairs_stale", stop)
            apply_decision_answers(store, lock=lock)
        assert _pass(store, a, b, lock)["verdict"] == "distinct"
        values = _challenge(store, lock, decision_id)
        assert values["status"] == "taken-back"
        assert values["withdrawn"] == [{"question": decision_id, "pair": PAIR}]


# -- relations nobody recorded ------------------------------------------------------------


def _forget(store: Any, *kinds: str) -> None:
    kept = [json.dumps(r) for r in rows(store) if r["kind"] not in kinds]
    path = store.directory("wiki") / "_resolution_claims.jsonl"
    path.write_text("".join(line + "\n" for line in kept), encoding="utf-8")


@pytest.mark.parametrize("kinds", [(DERIVED_KIND,), (DERIVED_KIND, WRITE_KIND)])
def test_a_relation_without_a_record_is_named(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str], kinds: tuple[str, ...]
) -> None:
    a, b = two_pages(store, FULL, FULL)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, scope("launch", "launch/eu"))
        _pass(store, a, b, lock)
    _forget(store, *kinds)
    assert _cli(tmp_path, answer_id) == 1
    assert f"page-b: refines ({ID_A}): NOT restored" in capsys.readouterr().out
    assert meta_of(b)["refines"] == [ID_A]
    if WRITE_KIND not in kinds:
        edit(b, field_sources={"refines": "user:sam"})  # somebody says that it is right
        assert _cli(tmp_path, answer_id) == 0


def test_an_answer_waiting_for_a_follow_up_is_still_applied(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(
        store, {"claimed_scope": "the spring launch"}, {"claimed_scope": "the autumn launch"}
    )
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, {"subject": {ID_A: "launch", ID_B: "launch"}})
        (follow_up,) = open_questions(store)
        give(store, follow_up.id, APART)
        assert _challenge(store, lock, first)["kept"][-1]["question"] == follow_up.id
        _pass(store, a, b, lock)
        outcomes = {o.decision_id: o for o in apply_decision_answers(store, lock=lock).outcomes}
    assert outcomes[follow_up.id].applied, outcomes[follow_up.id]
    assert meta_of(a)["claimed_scope"] == "launch/alpha"


# -- a challenge that is not finished ---------------------------------------------------


def test_a_missing_key_does_not_use_the_challenge_up(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = two_pages(store, {"claimed_scope": "old/path"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
    key = local.cache_root(None) / ERASURE_KEY_FILENAME
    held = key.read_bytes()
    key.unlink()
    assert _cli(tmp_path, answer_id) == 1
    assert "not complete" in capsys.readouterr().out
    count = len(rows(store))
    assert _cli(tmp_path, answer_id) == 1
    assert len(rows(store)) == count  # the same result is not recorded twice
    key.write_bytes(held)
    key.chmod(0o600)
    assert _cli(tmp_path, answer_id) == 0
    assert meta_of(a)["claimed_scope"] == "old/path" and "claimed_scope" not in meta_of(b)


def test_a_record_made_with_another_key_is_not_followed(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        (local.cache_root(None) / ERASURE_KEY_FILENAME).write_bytes(b"ab" * 32)
        values = _challenge(store, lock, answer_id)
    assert values["status"] == "partial"
    assert all("key" in item["reason"] for item in values["kept"])
    assert meta_of(a)["claimed_scope"] == "launch/alpha"


@pytest.mark.parametrize("why", ["missing", "wider"])
def test_a_page_that_could_not_be_done_is_done_by_a_later_run(
    store: Any, tmp_path: Path, why: str
) -> None:
    a, b = two_pages(store, {"claimed_scope": "old/path", "access": "internal"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        aside = a.with_suffix(".aside")
        if why == "missing":
            a.rename(aside)
        else:
            edit(a, access="open")
        result = challenge_answer(store, answer_id, lock=lock)
        assert (result["ok"], result["values"]["status"]) == (False, "partial")
        assert [item["page"] for item in result["values"]["kept"]] == [ID_A]
        edit(b, claimed_scope="launch/beta")  # done already: a person's own now
        if why == "missing":
            aside.rename(a)
        else:
            edit(a, access="internal")
        assert _challenge(store, lock, answer_id)["status"] == "taken-back"
        assert _challenge(store, lock, answer_id)["status"] == "already-challenged"
    assert meta_of(a)["claimed_scope"] == "old/path"
    assert meta_of(b)["claimed_scope"] == "launch/beta"


def test_a_copy_that_does_not_match_the_record_is_not_used(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_pages(store, {"claimed_scope": "old/path"})
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        copy = storage.read_undo(next(r["undo_id"] for r in rows(store) if r.get("undo_id")))
        monkeypatch.setattr(storage, "read_undo", lambda _id: copy.replace(b"old/", b"new/"))
        values = _challenge(store, lock, answer_id)
    assert values["status"] == "partial" and meta_of(a)["claimed_scope"] == "launch/alpha"


# -- the record -------------------------------------------------------------------------


def test_equal_values_on_two_pages_do_not_look_equal_in_the_record(
    store: Any, tmp_path: Path
) -> None:
    two_pages(store, {"claimed_scope": "same/value"}, {"claimed_scope": "same/value"})
    with RunLock(tmp_path) as lock:
        answer(store, lock, scope("launch/eu", "launch/eu"))
        answer(store, lock, scope("launch/eu", "launch/eu"))
    writes = [r for r in rows(store) if r["kind"] == WRITE_KIND]
    assert len(writes) == 4
    for name in ("before", "after", "coord"):
        values = [r[name] for r in writes]
        assert len(set(values)) == len(values), name


def test_the_page_is_copied_once_for_an_answer(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, {"claimed_scope": "old/path"})
    with RunLock(tmp_path) as lock:
        answer(store, lock, APART)
    assert len(storage.find_undo_for_path(store, a)) == 1


def test_a_uid_added_after_the_answer_is_the_same_page(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store)
    edit(a, uid=None)
    with RunLock(tmp_path) as lock:
        first = answer(store, lock, APART)
        edit(a, uid="d" * 16)
        second = answer(store, lock, scope("launch/gamma", "launch/delta"))
        _challenge(store, lock, first)
        assert _challenge(store, lock, second)["status"] == "taken-back"
    assert "claimed_scope" not in meta_of(a)


def test_a_page_without_a_uid_does_not_get_a_replaced_value_back(
    store: Any, tmp_path: Path
) -> None:
    """Nothing says whether it was redacted under another name in the meantime."""
    a, b = two_pages(store, {"claimed_scope": "old/path"})
    edit(a, uid=None)
    with RunLock(tmp_path) as lock:
        answer_id = answer(store, lock, APART)
        values = _challenge(store, lock, answer_id)
    assert values["status"] == "partial" and "uid" in values["kept"][0]["reason"]
    assert meta_of(a)["claimed_scope"] == "launch/alpha"
    assert UID_A not in a.read_text(encoding="utf-8")


def test_challenging_a_dismissal_says_that_it_wrote_nothing(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = two_pages(store)
    with RunLock(tmp_path) as lock:
        decision_id = ask(store, a, b)
        write_decision_answer(
            store, decision_id=decision_id, decision_type="coordinate", verdict="dismiss"
        )
        assert apply_decision_answers(store, lock=lock).applied == 1
    assert _cli(tmp_path, decision_id) == 0
    out = capsys.readouterr().out
    assert "dismissal" in out and "not restored" not in out


def test_the_undo_operation_covers_the_record_and_the_write(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is made inside the operation, so the recorded copy is the only one."""
    from athenaeum.storage import undo

    inside: list[bool] = []
    real = coordinate_record.record_answer_writes

    def spy(*args: Any, **kwargs: Any) -> None:
        inside.append(undo._OPERATION.get() is not None)
        real(*args, **kwargs)

    monkeypatch.setattr(coordinate_record, "record_answer_writes", spy)
    two_pages(store)
    with RunLock(tmp_path) as lock:
        answer(store, lock, APART)
    assert inside == [True]
