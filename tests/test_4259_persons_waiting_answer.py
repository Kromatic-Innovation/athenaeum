# SPDX-License-Identifier: Apache-2.0
"""An agent's answer never goes over a person's waiting answer on a question (athenaeum#4259)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum import storage
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.decision_answers import (
    _given_since,
    apply_decision_answers,
    write_and_apply_decision_answer,
    write_decision_answer,
)
from athenaeum.decision_framing import WIDEN_CANDIDATES_LABEL, widen_candidates
from athenaeum.triage import _answer_waiting
from tests.test_comparator_question_answers import (  # noqa: F401
    _direction,
    _meta,
    _pending,
    kb,
)

PERSON = {"id": "sam", "kind": "human"}


def _open_id(kb: Path) -> str:
    [pq] = [q for q in parse_pending_questions(_pending(kb)) if not q.answered]
    return pq.id


def _answer_file(
    kb: Path,
    verdict: str,
    who: dict[str, str] | None,
    *,
    at: datetime,
    stamp: str,
    extra: str = "",
) -> Path:
    path = kb / "raw" / "answers" / f"{stamp}-question-{_open_id(kb)}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    answerer = f"answerer: {{id: {who['id']}, kind: {who['kind']}}}\n" if who else ""
    path.write_text(
        f"---\ndecision_id: {_open_id(kb)}\ndecision_type: question\nverdict: {verdict}\n"
        f"resolved_at: '{at:%Y-%m-%dT%H:%M:%SZ}'\n{answerer}{extra}---\n",
        encoding="utf-8",
    )
    return path


def _now(minutes: int = 0) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def _answered(kb: Path) -> str:
    """The answer the question carries, or ``""`` while it is open."""
    [pq] = parse_pending_questions(_pending(kb))
    return " ".join(pq.answer_lines).strip() if pq.answered else ""


# (how the person's file stands, whether it protects the question)
ROWS = {
    "fresh": ("", True),
    "older than the question": ("old", False),
    "stale fingerprint": ("stale", False),
}


def _persons_file(kb: Path, row: str) -> Path:
    kind = ROWS[row][0]
    return _answer_file(
        kb,
        "A",
        PERSON,
        at=datetime(2000, 1, 1, tzinfo=timezone.utc) if kind == "old" else _now(),
        stamp="20260101T000000Z",
        extra="shown_fingerprint: 'sha256:" + "0" * 64 + "'\n" if kind == "stale" else "",
    )


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("who", ["agent", "unknown"])
def test_the_immediate_route(kb: Path, row: str, who: str) -> None:
    _direction(kb)
    person = _persons_file(kb, row)

    result = write_and_apply_decision_answer(
        storage.facade_for(kb),
        decision_id=_open_id(kb),
        decision_type="question",
        verdict="B",
        answerer={"id": "bot", "kind": who},
    )

    protected = ROWS[row][1]
    assert (result.error_code == "person_answer_waiting") is protected
    assert (person.name in result.message) is protected
    assert _answered(kb) == ("" if protected else "B")


@pytest.mark.parametrize("row", ROWS)
def test_the_deferred_route(kb: Path, row: str) -> None:
    _direction(kb)
    _persons_file(kb, row)
    _answer_file(kb, "B", {"id": "bot", "kind": "agent"}, at=_now(1), stamp="20260101T000001Z")

    report = apply_decision_answers(storage.facade_for(kb))

    protected = ROWS[row][1]
    codes = [o.error_code for o in report.outcomes]
    assert ("person_answer_waiting" in codes) is protected
    assert _answered(kb) == ("A" if protected else "B")


def test_a_persons_file_refused_in_the_pass_lets_the_agents_apply(
    kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    _direction(kb)
    person = _persons_file(kb, "fresh")
    _answer_file(kb, "B", {"id": "bot", "kind": "agent"}, at=_now(1), stamp="20260101T000001Z")
    real = decision_answers._apply_question_answer

    def refuse_the_person(pending: Path, answer: object, **kwargs: object) -> object:
        if answer.path == person:  # type: ignore[attr-defined]
            return decision_answers.DecisionAnswerOutcome(
                path=person,
                decision_id=answer.decision_id,  # type: ignore[attr-defined]
                decision_type="question",
                applied=False,
                error_code="invalid_decision",
                message="refused",
            )
        return real(pending, answer, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(decision_answers, "_apply_question_answer", refuse_the_person)

    report = apply_decision_answers(storage.facade_for(kb))

    assert [o.applied for o in report.outcomes] == [False, True]
    assert _answered(kb) == "B"


def test_the_persons_answer_is_applied_by_the_next_pass(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _direction(kb)
    write_decision_answer(
        storage.facade_for(kb),
        decision_id=_open_id(kb),
        decision_type="question",
        verdict="A",
        answerer=PERSON,
    )
    write_and_apply_decision_answer(
        storage.facade_for(kb),
        decision_id=_open_id(kb),
        decision_type="question",
        verdict="B",
        answerer={"id": "bot", "kind": "agent"},
    )

    assert main(["ingest-answers", "--path", str(kb)]) == 0

    assert _meta(a).get("refines") == ["alpha-page"]
    assert not _meta(b).get("refines")


AGENT = {"id": "bot", "kind": "agent"}
STALE = "shown_fingerprint: 'sha256:" + "0" * 64 + "'\n"


def _pass(kb: Path) -> list[str | None]:
    return [o.error_code for o in apply_decision_answers(storage.facade_for(kb)).outcomes]


@pytest.mark.parametrize("order", ["the agent's is newer", "the agent's is older"])
def test_an_agents_refused_file_does_not_supersede_the_persons(kb: Path, order: str) -> None:
    _direction(kb)
    stamps = ("20260101T000001Z", "20260101T000002Z")
    mine, theirs = stamps if order == "the agent's is newer" else stamps[::-1]
    _answer_file(kb, "A", PERSON, at=_now(), stamp=mine)
    _answer_file(kb, "B", AGENT, at=_now(1), stamp=theirs, extra=STALE)

    codes = _pass(kb)

    assert _answered(kb) == "A"
    assert "superseded" not in codes


def test_a_persons_newest_file_is_the_only_one_that_protects(kb: Path) -> None:
    _direction(kb)
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000002Z", extra=STALE)
    _answer_file(kb, "B", AGENT, at=_now(), stamp="20260101T000003Z")

    codes = _pass(kb)

    assert _answered(kb) == "B"
    assert "person_answer_waiting" not in codes


def test_an_older_persons_file_does_not_protect_on_the_immediate_route(kb: Path) -> None:
    _direction(kb)
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000002Z", extra=STALE)

    result = write_and_apply_decision_answer(
        storage.facade_for(kb),
        decision_id=_open_id(kb),
        decision_type="question",
        verdict="B",
        answerer=AGENT,
    )

    assert result.error_code is None
    assert _answered(kb) == "B"


@pytest.mark.parametrize("case", ["before a reopening", "a wrongly shaped answer"])
def test_a_file_that_cannot_apply_protects_nothing(kb: Path, case: str) -> None:
    _direction(kb)
    verdict, at = "A", _now()
    if case == "before a reopening":
        path = _pending(kb)
        text = path.read_text(encoding="utf-8")
        reopened = f"**Reopened**: {_now(5):%Y-%m-%dT%H:%M:%SZ}\n**Conflict type**"
        path.write_text(text.replace("**Conflict type**", reopened, 1), encoding="utf-8")
        [pq] = parse_pending_questions(path)
        assert pq.reopened_at
    else:
        verdict = "' '"
    _answer_file(kb, verdict, PERSON, at=at, stamp="20260101T000001Z")
    _answer_file(kb, "B", AGENT, at=_now(10), stamp="20260101T000002Z")

    assert "person_answer_waiting" not in _pass(kb)
    assert _answered(kb) == "B"


def test_an_answer_outside_the_offered_values_protects_nothing(kb: Path) -> None:
    _direction(kb)
    path = _pending(kb)
    text = path.read_text(encoding="utf-8")
    offered = f'{WIDEN_CANDIDATES_LABEL} ["B", "C"]'
    end = text.index("\n", text.index('Answer with "'))
    path.write_text(f"{text[:end]}\n{offered}{text[end:]}", encoding="utf-8")
    [pq] = parse_pending_questions(path)
    assert widen_candidates(pq.description) == ["B", "C"]
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "B", AGENT, at=_now(1), stamp="20260101T000002Z")

    assert "person_answer_waiting" not in _pass(kb)


def test_a_person_whose_recorded_actor_is_refused_protects_nothing(
    kb: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    _direction(kb)
    person = _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "B", AGENT, at=_now(1), stamp="20260101T000002Z")
    real = decision_answers._recorded_actor_refusal

    def refuse(store: object, path: Path, *args: object, **kwargs: object) -> object:
        if path != person:
            return real(store, path, *args, **kwargs)  # type: ignore[arg-type]
        return decision_answers.DecisionAnswerOutcome(
            path=path,
            decision_id=None,
            decision_type="question",
            applied=False,
            error_code="forbidden",
            message="refused",
        )

    monkeypatch.setattr(decision_answers, "_recorded_actor_refusal", refuse)

    assert "person_answer_waiting" not in _pass(kb)
    assert _answered(kb) == "B"


@pytest.mark.parametrize(
    ("resolved_at", "raised", "counts"),
    [
        # East of UTC the local date is already tomorrow when the question is raised.
        ("2026-12-19T23:05:00Z", "2026-12-20", True),
        ("2026-12-18T23:05:00Z", "2026-12-20", False),
        ("2026-12-20 10:00:00+00:00", "2026-12-20T09:00:00Z", True),
        ("2026-12-20T08:00:00Z", "2026-12-20T09:00:00Z", False),
        ("", "2026-12-20", True),  # the time in the file name
        ("", "2027-02-01", False),
    ],
)
def test_when_a_persons_answer_was_given(resolved_at: str, raised: str, counts: bool) -> None:
    given = SimpleNamespace(
        resolved_at=resolved_at, path=Path("20261220T100000Z-question-abc.md")
    )
    assert _given_since(given, raised) is counts  # type: ignore[arg-type]


def test_a_persons_older_waiting_answer_still_stops_the_triage_lane(kb: Path) -> None:
    _direction(kb)
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "B", AGENT, at=_now(1), stamp="20260101T000002Z", extra=STALE)

    blocked, error = _answer_waiting(storage.facade_for(kb), _open_id(kb), "question", None)

    assert (blocked, error) == (True, None)


def test_a_pass_out_of_time_leaves_the_agents_answer_waiting(kb: Path) -> None:
    _direction(kb)
    _answer_file(kb, "A", PERSON, at=_now(), stamp="20260101T000001Z")
    _answer_file(kb, "B", AGENT, at=_now(1), stamp="20260101T000002Z")
    asked = iter([False])

    report = apply_decision_answers(
        storage.facade_for(kb), should_stop=lambda: next(asked, True)
    )

    assert report.stopped
    assert _answered(kb) == ""
