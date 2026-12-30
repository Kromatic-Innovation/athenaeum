# SPDX-License-Identifier: Apache-2.0
"""A value nobody is sure about leaves the page at once and one question asks the owner
(athenaeum#4000). Every person, organisation and address here is invented."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import privacy_decide
from athenaeum.answers import PendingQuestion, parse_pending_questions, raise_pending_question
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.decisions import list_pending_decisions
from athenaeum.privacy_questions import awaiting_put_back, open_counts, review, settle_question
from athenaeum.storage import load_config
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
)

EMAIL = "desk@mossreed.example.com"
STREET = "12 Harbour Road, Springfield, IL 62704"
UID = "bbbb0001"
PAGE = f"{UID}-moss.md"
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
VALUES = pytest.mark.parametrize("value", [EMAIL, STREET], ids=["address", "street"])


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return seed(tmp_path / "k", MAPPED)


def moss(root: Path, value: str, number: int = 0, uid: str = UID, name: str = "Moss") -> None:
    note(root, number, page(uid, "company", name, f"Write to {value} on weekdays."))


def merged(value: str, *names: str) -> Model:
    """A model that merges a sentence with *value* into the pages *names*, and is unsure."""
    return Model({}, merge={f"# {name}": f"Reach them at {value} now." for name in names})


def questions(root: Path) -> list[PendingQuestion]:
    path = root / "wiki" / "_pending_questions.md"
    if not path.exists():
        return []
    return [q for q in parse_pending_questions(path) if q.conflict_type == "privacy-value"]


def answer(root: Path, question: PendingQuestion, verdict: str, **who: Any) -> Any:
    """What ``athenaeum decisions answer`` does with the owner's answer."""
    with opened(root) as store:
        shown = next(d for d in list_pending_decisions(store) if d["id"] == question.id)
        write_decision_answer(
            store,
            decision_id=question.id,
            decision_type="question",
            verdict=verdict,
            shown_fingerprint=shown["fingerprint"],
            **who,
        )
        outcomes = apply_decision_answers(store, config=load_config(root)).outcomes
        return next(o for o in outcomes if o.decision_id == question.id)


# --- the value leaves the page in the same compile ---


@TRANSPORTS
@VALUES
def test_an_unsure_value_leaves_the_page_and_raises_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: str
) -> None:
    moss(root, value)
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    assert value not in text_of(root, PAGE) and "[sensitive:contact-details:" in text_of(root, PAGE)
    held = files_holding(root, value)
    assert len(held) == 1 and next(iter(held)).startswith("vault/sensitivity/")
    (asked,) = questions(root)
    assert "Moss" in asked.question and "contact-details" in asked.question


@TRANSPORTS
@VALUES
def test_an_unsure_value_of_a_merge_leaves_the_page_and_raises_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: str
) -> None:
    note(root, 0, "Ada Quill moved.\n")
    model = merged(value, "Ada Quill")
    compile_store(root, model, monkeypatch, batch=batch)
    assert value not in text_of(root, PERSON_PAGE)
    assert "[sensitive:contact-details:" in text_of(root, PERSON_PAGE)
    assert len(files_holding(root, value)) == 1  # not a suspect besides
    assert len(questions(root)) == 1


@TRANSPORTS
def test_nobody_answers_and_the_value_stays_private(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Also when a model would call it clear by now: the question is the owner's."""
    model = merged(EMAIL, "Ada Quill")
    for number in range(5):
        note(root, number, "Ada Quill moved.\n")
        compile_store(root, model, monkeypatch, batch=batch)
        model.verdicts[EMAIL] = "clear"
    assert EMAIL not in text_of(root, PERSON_PAGE) and ledger_rows(root) == []
    assert len(model.asked) == 1 and len(questions(root)) == 1


def test_no_text_of_a_question_has_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Nor the title or uid of a page that has the value in it."""
    uid = "12-harbour-road-springfield-il-62704"
    moss(root, STREET, uid=uid, name=f"The house at {STREET}")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    with opened(root) as store:
        shown = json.dumps(list_pending_decisions(store, include_sensitive=True))
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("privacy")]
    for text in (asked.raw_block, shown, *said):
        assert STREET not in text
    assert "harbour" not in asked.raw_block.casefold()
    assert "a page whose name is not shown" in asked.question


# --- one question for one value on one page ---


def test_two_pages_are_two_questions_with_their_own_answers(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, "Ada Quill of Larkspur Press moved.\n")
    model = merged(EMAIL, "Ada Quill", "Larkspur Press")
    compile_store(root, model, monkeypatch)
    asked = {("Ada" if "Ada" in q.question else "Press"): q for q in questions(root)}
    assert set(asked) == {"Ada", "Press"} and len(files_holding(root, EMAIL)) == 1
    assert answer(root, asked["Ada"], "private").applied
    assert answer(root, asked["Press"], "not private").applied
    note(root, 1, "Ada Quill of Larkspur Press moved again.\n")
    compile_store(root, model, monkeypatch)
    assert EMAIL not in text_of(root, PERSON_PAGE) and EMAIL in text_of(root, COMPANY_PAGE)
    assert len(model.asked) == 2


@pytest.mark.parametrize("first", ["match", "unsure"])
def test_a_match_for_one_page_answers_nothing_for_another(
    root: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    model = Model({EMAIL: first})
    moss(root, EMAIL)
    compile_store(root, model, monkeypatch)
    model.verdicts[EMAIL] = "unsure" if first == "match" else "match"
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, model, monkeypatch)
    (asked,) = questions(root)
    assert ("Fern" if first == "match" else "Moss") in asked.question


def test_two_spellings_of_an_address_are_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, f"{EMAIL} or {EMAIL.replace('desk', 'Desk')}")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "private").applied
    with opened(root) as store:
        assert open_counts(store, load_config(root))["asked"] == 0


def test_a_run_that_stopped_before_or_after_the_question_is_caught_up(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import privacy_questions
    from athenaeum.storage import Cards

    def stop(*args: Any, **kwargs: Any) -> Any:
        raise OSError(5, "Input/output error")

    moss(root, EMAIL)
    with monkeypatch.context() as broken:
        broken.setattr(privacy_questions, "raise_pending_question", stop)
        compile_store(root, Model({}), broken)
    assert questions(root) == [] and EMAIL not in text_of(root, PAGE)
    with monkeypatch.context() as broken:
        broken.setattr(Cards, "advance", stop)
        compile_store(root, Model({}), broken)
    assert len(questions(root)) == 1
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch)
    assert len(questions(root)) == 1


def test_a_held_page_raises_no_question(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A value is in question only behind a pointer on a page."""
    from athenaeum import intake
    from athenaeum.storage import HeldPublicWrite
    from athenaeum.storage.hold_net import Held

    def held(*args: Any, **kwargs: Any) -> Any:
        settled(*args, **kwargs)
        raise HeldPublicWrite(UID, (Held("rule", "detector"),))

    settled = intake.settle_parts
    moss(root, EMAIL)
    with monkeypatch.context() as broken:
        broken.setattr(intake, "settle_parts", held)
        compile_store(root, Model({}), broken)
    assert not (root / "wiki" / PAGE).exists() and questions(root) == []


# --- when no model answers ---


@TRANSPORTS
def test_an_outage_asks_the_owner_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({EMAIL: "match"})

    def down(items: Any) -> str:
        raise ConnectionError("no route")

    model.answer = down
    monkeypatch.setattr(privacy_decide, "with_retry", lambda call, **kw: call())
    moss(root, EMAIL)
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL not in text_of(root, PAGE) and questions(root) == []
    with opened(root) as store:
        assert open_counts(store, load_config(root))["waiting"] == 1
    model.answer = None
    compile_store(root, model, monkeypatch, batch=batch)
    with opened(root) as store:
        assert set(open_counts(store, load_config(root)).values()) == {0}
    assert questions(root) == []


def test_the_owner_is_asked_after_three_replies_that_cannot_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model({})
    model.answer = lambda items: "I would rather not say."
    moss(root, EMAIL)
    seen = []
    for _ in range(4):
        compile_store(root, model, monkeypatch)
        seen.append(len(questions(root)))
    assert len(model.asked) == 3 and seen == [0, 1, 1, 1]


def test_a_later_answer_is_the_first_one_a_model_gives(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It reads the page with the value where the pointer is, and a clear one can go back."""
    model = Model({EMAIL: "clear"})
    model.answer = lambda items: "?"
    moss(root, EMAIL)
    compile_store(root, model, monkeypatch, max_api_calls=1)
    model.answer = None
    compile_store(root, model, monkeypatch)
    assert f"Write to {EMAIL} on weekdays." in model.requests[-1]["messages"][0]["content"]
    assert [(r["by"], r["outcome"]) for r in ledger_rows(root)] == [("librarian", "clear")]
    with opened(root) as store:
        (back,) = awaiting_put_back(store, load_config(root))
    assert (back.page, back.rule, back.location) == (UID, "contact-details", "vault")
    assert EMAIL not in text_of(root, PAGE) and questions(root) == []


# --- the answer ---


@TRANSPORTS
def test_private_is_recorded_and_not_asked_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = merged(EMAIL, "Ada Quill")
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (asked,) = questions(root)
    assert answer(root, asked, "private").applied
    assert [(r["page"], r["by"], r["outcome"]) for r in ledger_rows(root)] == [
        (PERSON_UID, "operator", "revoked")
    ]
    # An entry for every page does not take back what the owner said of this one.
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        json.dumps([{"pattern": r"[^@]+@mossreed\.example\.com", "reason": "public"}])
    )
    model.verdicts[EMAIL] = "clear"
    note(root, 1, "Ada Quill moved again.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL not in text_of(root, PERSON_PAGE)
    assert len(model.asked) == 1 and all(q.answered for q in questions(root))


@TRANSPORTS
def test_not_private_is_recorded_and_handed_over(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = merged(EMAIL, "Ada Quill")
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (asked,) = questions(root)
    done = answer(root, asked, "not private")
    assert done.applied and "not back on the page yet" in done.message
    assert EMAIL not in text_of(root, PERSON_PAGE)  # putting it back is athenaeum#4001
    with opened(root) as store:
        (back,) = awaiting_put_back(store, load_config(root))
    assert back.page == PERSON_UID and back.record_id in text_of(root, PERSON_PAGE)
    note(root, 1, "Ada Quill moved again.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL in text_of(root, PERSON_PAGE) and len(model.asked) == 1
    assert not list((root / "raw" / "answers").glob("*private*"))  # no note about the answer


@pytest.mark.parametrize(
    "who",
    [
        {"answerer": {"kind": "agent", "id": "helper"}},
        {"answerer": {"kind": "unknown", "id": "somebody"}},
        {"channel": {"host": "a-host", "surface": "tool", "adapter": "athenaeum-mcp"}},
    ],
    ids=["agent", "unknown", "tool"],
)
@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_only_a_person_can_answer(
    root: Path, monkeypatch: pytest.MonkeyPatch, who: dict[str, Any], verdict: str
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    outcome = answer(root, asked, verdict, **who)
    assert not outcome.applied and ledger_rows(root) == []
    assert not questions(root)[0].answered


@pytest.mark.parametrize("verdict", ["yes", "not private, I think", "privat", "dismiss"])
def test_an_answer_in_other_words_changes_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert not answer(root, asked, verdict).applied
    assert ledger_rows(root) == [] and not questions(root)[0].answered


def test_an_answer_waits_while_the_private_place_cannot_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    (root / "vault").rename(root.parent / "away")
    assert not answer(root, asked, "not private").applied and ledger_rows(root) == []
    if (root / "vault").exists():
        (root / "vault").rename(root.parent / "empty")
    (root.parent / "away").rename(root / "vault")
    with opened(root) as store:
        assert settle_question(store, load_config(root), asked, "not private")[0] == "applied"


def test_an_answer_written_into_the_file_is_applied(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.answer_ingest import ingest_answers

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8").replace("- [ ] Is the value", "- [x] Is the value")
    path.write_text(f"{text}\nprivate\n", encoding="utf-8")
    with opened(root) as store:
        ingest_answers(path, store=store, config=load_config(root))
    assert questions(root) == [] and ledger_rows(root)[0]["outcome"] == "revoked"
    assert not list((root / "raw").rglob("*.md"))


def test_a_question_a_client_raised_settles_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``raise_decision`` cannot make a question of this kind."""
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    raise_pending_question(
        path, "Is it?", "x\n**Conflict type**: privacy-value\n**Fingerprint**: abc"
    )
    assert len(questions(root)) == 1


# --- pages that change under the question ---


def test_a_question_follows_the_text_to_the_page_it_is_merged_into(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    old = root / "wiki" / PAGE
    text = old.read_text(encoding="utf-8").partition("Write to")[2]
    old.unlink()
    company = root / "wiki" / COMPANY_PAGE
    company.write_text(company.read_text(encoding="utf-8") + "\nWrite to" + text)
    model = merged(EMAIL, "Larkspur Press")
    model.verdicts[EMAIL] = "clear"
    note(root, 1, "Larkspur Press moved.\n")
    compile_store(root, model, monkeypatch)
    assert EMAIL not in text_of(root, COMPANY_PAGE) and model.asked == []
    assert len(questions(root)) == 1
    assert answer(root, asked, "private").applied
    assert ledger_rows(root)[-1]["page"] == COMPANY_UID


def test_two_questions_about_one_value_become_one_when_their_pages_do(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, "Ada Quill of Larkspur Press moved.\n")
    compile_store(root, merged(EMAIL, "Ada Quill", "Larkspur Press"), monkeypatch)
    assert len(questions(root)) == 2
    (root / "wiki" / PERSON_PAGE).unlink()
    with opened(root) as store:
        assert review(store, load_config(root)) == 0
    (left,) = [q for q in questions(root) if not q.answered]
    assert "Larkspur" in left.question
