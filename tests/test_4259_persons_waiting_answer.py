# SPDX-License-Identifier: Apache-2.0
"""An agent's answer never goes over a person's waiting answer on a question (athenaeum#4259)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.decision_answers import (
    apply_decision_answers,
    write_and_apply_decision_answer,
    write_decision_answer,
)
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
