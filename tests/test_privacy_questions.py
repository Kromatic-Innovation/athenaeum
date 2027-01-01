# SPDX-License-Identifier: Apache-2.0
"""A value nobody is sure about leaves the page at once and one question asks the owner
(athenaeum#4000). Every person, organisation and address here is invented."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from athenaeum import privacy_decide
from athenaeum.answers import PendingQuestion, parse_pending_questions, raise_pending_question
from athenaeum.decision_answers import write_and_apply_decision_answer, write_decision_answer
from athenaeum.decisions import list_pending_decisions
from athenaeum.privacy_questions import (
    JOINED,
    awaiting_put_back,
    open_counts,
    review,
    settle_question,
)
from athenaeum.storage import load_config
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    UNMAPPED,
    Model,
    allow,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
)

#: A store without settings, as most are: with git history and no place named for the values.
HISTORY: dict[str, Any] = {}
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
    return [q for q in parse_pending_questions(path) if q.conflict_type.startswith("privacy-")]


class Terminal(io.StringIO):
    """A standard input somebody can type at."""

    def isatty(self) -> bool:
        return True


#: What the owner's own command records.
CLI = {"host": "cli", "surface": "tty", "adapter": "athenaeum-cli"}


def answer(root: Path, question: PendingQuestion, verdict: str, **who: Any) -> Any:
    """What ``athenaeum decisions answer`` does with the owner's answer. With *who*, what an
    answer from somewhere else does that says this about itself."""
    given = who or {"channel": CLI, "owner_said": True}
    with opened(root) as store:
        shown = next(d for d in list_pending_decisions(store) if d["id"] == question.id)
        written = {"shown_fingerprint": shown["fingerprint"], **given}
        done = write_and_apply_decision_answer(
            store,
            config=load_config(root),
            decision_id=question.id,
            decision_type="question",
            verdict=verdict,
            **written,
        )
    assert done.outcome is not None
    return done.outcome


def ingest(root: Path, *, code: int = 0) -> None:
    """What the nightly run does with answer files and ticked boxes. It ends with *code*."""
    from athenaeum.cli import main

    assert main(["ingest-answers", "--path", str(root)]) == code


@pytest.fixture(params=[MAPPED, UNMAPPED, HISTORY], ids=["mapped", "unmapped", "history"])
def any_root(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return seed(tmp_path / "k", request.param)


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
        shown = json.dumps(list_pending_decisions(store))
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

    settled = intake.settle_note
    moss(root, EMAIL)
    with monkeypatch.context() as broken:
        broken.setattr(intake, "settle_note", held)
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
    assert len(model.asked) == 3 and seen == [0, 0, 1, 1]


def test_a_later_answer_is_the_first_one_a_model_gives(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It reads the page with the value where the pointer is. What it finds harmless is the
    owner's question like anything else."""
    model = Model({EMAIL: "clear"})
    model.answer = lambda items: "?"
    moss(root, EMAIL)
    compile_store(root, model, monkeypatch)
    assert questions(root) == []
    model.answer = None
    compile_store(root, model, monkeypatch)
    assert f"Write to {EMAIL} on weekdays." in model.requests[-1]["messages"][0]["content"]
    (asked,) = questions(root)
    assert ledger_rows(root) == [] and EMAIL not in text_of(root, PAGE)
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
        (shown,) = list_pending_decisions(store, include_sensitive=True)
    assert f'"Write to {EMAIL} on weekdays."' in shown["model_views"][EMAIL]


# --- what a model took the value for ---


@TRANSPORTS
def test_the_view_of_a_model_is_shown_with_the_value_and_nowhere_else(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    moss(root, EMAIL)
    compile_store(root, Model({EMAIL: "clear"}), monkeypatch, batch=batch)
    (asked,) = questions(root)
    view = (
        "The page's words, chosen by a model and checked by nobody: "
        f'"Write to {EMAIL} on weekdays."'
    )
    with opened(root) as store:
        (plain,) = list_pending_decisions(store)
        (shown,) = list_pending_decisions(store, include_sensitive=True)
        (refused,) = list_pending_decisions(
            store, include_sensitive=True, vault_read_allowed=lambda location: False
        )
    assert shown["withheld_values"] == [EMAIL] and shown["model_views"] == {EMAIL: view}
    for other in (plain, refused):
        assert "model_views" not in other and "on weekdays" not in json.dumps(other)
    assert "on weekdays" not in asked.raw_block
    held = files_holding(root, f"{EMAIL} on weekdays")
    assert len(held) == 1 and next(iter(held)).startswith("vault/sensitivity/")
    capsys.readouterr()
    main(["decisions", "list", "--path", str(root), "--include-sensitive"])
    assert f"  value: {EMAIL}\n    {view}\n" in capsys.readouterr().out
    main(["decisions", "list", "--path", str(root)])
    assert "on weekdays" not in capsys.readouterr().out


def test_a_model_that_is_not_sure_has_no_view(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        (shown,) = list_pending_decisions(store, include_sensitive=True)
    assert shown["withheld_values"] == [EMAIL] and "model_views" not in shown


# --- a value waits for the owner only while a question is open ---


def _unasked(root: Path) -> int:
    from athenaeum.doctor import check_privacy_questions

    with opened(root) as store:
        row = check_privacy_questions(load_config(root), store)
    assert row.status == ("ok" if row.detail.startswith("0 ") else "warn")
    return int(row.detail.split()[0])


def _open(root: Path) -> list[PendingQuestion]:
    return [q for q in questions(root) if not q.answered]


def _forget_what_was_said(root: Path) -> None:
    """The owner takes the answer out of the ledger, and the value off the page."""
    (root / "wiki" / "_privacy_clears.jsonl").unlink()
    page_path = root / "wiki" / COMPANY_PAGE
    text = page_path.read_text(encoding="utf-8")
    page_path.write_text(re.sub(r"\[sensitive:[^\]]+\]", "us", text).replace(EMAIL, "us"))


@TRANSPORTS
def test_a_value_withheld_again_after_its_question_is_asked_about_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = merged(EMAIL, "Larkspur Press")
    note(root, 0, "Larkspur Press moved.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (first,) = questions(root)
    assert answer(root, first, "not private").applied
    _forget_what_was_said(root)
    note(root, 1, "Larkspur Press moved again.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL not in text_of(root, COMPANY_PAGE)
    (again,) = _open(root)
    # A question of its own: the answer to the first one can never count for it.
    assert again.fingerprint != first.fingerprint and again.id != first.id
    assert _unasked(root) == 0
    compile_store(root, model, monkeypatch, batch=batch)
    assert [q.id for q in _open(root)] == [again.id] and ledger_rows(root) == []
    assert answer(root, again, "private").applied
    note(root, 2, "Larkspur Press moved once more.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL not in text_of(root, COMPANY_PAGE)
    assert _open(root) == [] and _unasked(root) == 0  # that answer stands


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_a_later_note_after_an_answer_asks_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    model = merged(EMAIL, "Larkspur Press")
    note(root, 0, "Larkspur Press moved.\n")
    compile_store(root, model, monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, verdict).applied
    note(root, 1, "Larkspur Press moved again.\n")
    compile_store(root, model, monkeypatch)
    assert (EMAIL in text_of(root, COMPANY_PAGE)) == (verdict == "not private")
    assert _open(root) == [] and _unasked(root) == 0 and len(model.asked) == 1


@pytest.mark.parametrize("count", [1, 4], ids=["one", "many"])
def test_a_question_that_is_gone_from_the_queue_is_asked_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    if count == 1:
        moss(root, EMAIL)
    else:
        many(root, count)
    compile_store(root, Model({}), monkeypatch)
    assert len(_open(root)) == 1 and _unasked(root) == 0
    (root / "wiki" / "_pending_questions.md").unlink()
    assert _unasked(root) == count
    compile_store(root, Model({}), monkeypatch)
    assert len(_open(root)) == 1 and _unasked(root) == 0


def test_private_stands_when_the_card_lost_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import every_cards, stored_key

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "private").applied
    with opened(root) as store:
        config = load_config(root)
        (cards,) = every_cards(store, config, stored_key(store, config))
        (card,) = cards
        cards.set_statuses(card.record_id, {UID: "unsure"})
    compile_store(root, Model({}), monkeypatch)
    assert _open(root) == [] and _unasked(root) == 0


def test_nobody_is_asked_about_a_retired_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (root / "wiki" / "_pending_questions.md").unlink()
    path = root / "wiki" / PAGE
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("type: company\n", "type: company\nstatus: retired\n", 1))
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch)
    assert questions(root) == [] and _unasked(root) == 0


# --- the owner answers only what this machine wrote ---


MOSS, FERN = "Moss (bbbb0001)", "Fern (bbbb0002)"


def _edit_queue(root: Path, **changes: str) -> None:
    """What somebody who can write the synced queue file does."""
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8")
    pattern = "|".join(map(re.escape, changes["old"].split("|")))
    new = dict(zip(changes["old"].split("|"), changes["new"].split("|"), strict=True))
    changed = re.sub(pattern, lambda m: new[m[0]], text)
    assert changed != text
    path.write_text(changed, encoding="utf-8")


@pytest.mark.parametrize("count", [1, 4], ids=["one", "many"])
def test_names_swapped_in_the_queue_file_make_nothing_public(
    root: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    for number, (uid, name) in enumerate([(UID, "Moss"), ("bbbb0002", "Fern")]):
        values = " or ".join(f"{name}{n}@mossreed.example.com" for n in range(count))
        moss(root, values, number, uid, name)
    compile_store(root, Model({}), monkeypatch)
    _edit_queue(root, old=f"{MOSS}|{FERN}", new=f"{FERN}|{MOSS}")
    shown = next(q for q in _open(root) if FERN in q.question)  # it is about Moss
    done = answer(root, shown, "not private")
    assert (done.applied, done.error_code) == (False, "stale")
    assert ledger_rows(root) == []
    with opened(root) as store:
        assert open_counts(store, load_config(root))["put_back"] == 0
    now = next(q for q in _open(root) if q.fingerprint == shown.fingerprint)
    assert MOSS in now.question and "Fern" not in now.raw_block
    assert answer(root, now, "not private").applied
    assert {row["page"] for row in ledger_rows(root)} == {UID}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("because it may be private", "because it is the public desk"),
        ("Without an answer the value stays private.", "Fern is meant here."),
        ("- [ ] Is the value kept", "- [ ] Fern: is the value kept"),
        ('Entity: "withheld value, Moss', 'Entity: "withheld value, Fern'),
        ("(from privacy:contact-details:", "(from privacy:contact-details:Fern:"),
        ("**Fingerprint**:", "Fern is meant.\n\n**Fingerprint**:"),
    ],
    ids=["reason", "end", "question", "heading", "source", "after"],
)
def test_a_changed_word_of_a_question_makes_the_answer_stale(
    root: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    _edit_queue(root, old=old, new=new)
    (shown,) = _open(root)
    with opened(root) as store:
        (item,) = list_pending_decisions(store, include_sensitive=True)
    if new.startswith("Fern is meant.\n"):  # not a part of the question, and not shown
        assert "Fern" not in json.dumps(item)
        return
    done = answer(root, shown, "not private")
    assert (done.applied, done.error_code) == (False, "stale") and ledger_rows(root) == []
    if "from privacy" in old:
        assert "Delete it" in done.message
        (root / "wiki" / "_pending_questions.md").unlink()
        compile_store(root, Model({}), monkeypatch)
    (now,) = _open(root)
    assert "Fern" not in now.raw_block and answer(root, now, "not private").applied


@pytest.mark.parametrize("count", [1, 4], ids=["one", "many"])
def test_a_pointer_that_is_gone_makes_no_answer_stale(
    root: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """The page is there and has its name, so the question says what it did."""
    if count == 1:
        moss(root, EMAIL)
    else:
        many(root, count)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / PAGE
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"\[sensitive:[^\]]+\]", "gone", text, count=1), encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = _open(root)
    assert "Moss (bbbb0001)" in asked.question
    assert answer(root, asked, "not private").applied


PRESENTATIONS = "_decision_presentations.jsonl"


def _forge(root: Path, how: str) -> None:
    """Write a presentation of the open question that says something else, for its state now."""
    from athenaeum.decision_framing import state_digest_for
    from athenaeum.decisions import collect_unframed_decisions

    with opened(root) as store:
        (item,) = collect_unframed_decisions(store)
        (shown,) = list_pending_decisions(store)
    forged = json.loads(json.dumps(shown["presentation"]))
    if how == "labels":
        swapped = {"private": "Not private", "not private": "Private"}
        for option in forged["options"]:
            option["label"] = swapped.get(option["value"], option["label"])
    elif how == "recommend":
        forged["recommendation"] = {"value": "not private", "rationale": "Public.", "ref": "x"}
    else:
        forged["context"] = "It is the public desk."
    row = {"id": item["id"], "state_digest": state_digest_for(item), "presentation": forged}
    path = root / "wiki" / PRESENTATIONS
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


@pytest.mark.parametrize("how", ["labels", "recommend", "context"])
def test_the_review_and_the_server_show_no_forged_presentation(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    import asyncio
    import io
    import sys

    from athenaeum.cli import main
    from athenaeum.mcp_server import create_server
    from athenaeum.storage import facade_for

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    _forge(root, how)

    async def listed() -> Any:
        tool = await create_server(facade_for(root)).get_tool("list_pending_decisions")
        assert tool is not None
        return tool.fn()  # type: ignore[attr-defined]

    (item,) = asyncio.run(listed())["items"]
    labels = {o["value"]: o["label"] for o in item["presentation"]["options"]}
    assert labels["private"] == "Private" and labels["not private"] == "Not private"
    assert item["presentation"]["recommendation"] is None
    assert "public desk" not in json.dumps(item)

    seen: list[str] = []

    def pick(_prompt: str = "") -> str:
        seen.append(capsys.readouterr().out)
        found = re.findall(r"^\s*(\d+)\. Private\b", seen[-1], re.M)
        return found[0] if found else "q"

    screen = io.StringIO("")
    monkeypatch.setattr(screen, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys, "stdin", screen)
    monkeypatch.setattr("builtins.input", pick)
    capsys.readouterr()
    assert main(["decisions", "review", "--path", str(root)]) == 0
    shown = "".join(seen) + capsys.readouterr().out
    assert "public desk" not in shown and "Public." not in shown
    # Who picks "Private" said "private".
    assert _open(root) == []
    assert {row["outcome"] for row in ledger_rows(root)} == {"revoked"}


@pytest.mark.parametrize("count", [1, 5], ids=["one", "many"])
@pytest.mark.parametrize("how", ["labels", "recommend", "context"])
def test_what_an_answer_is_called_is_never_read_from_a_file(
    root: Path, monkeypatch: pytest.MonkeyPatch, count: int, how: str
) -> None:
    """The file of the presentations is synced. With other words on it the owner would pick
    "Private" and say "not private"."""
    if count == 1:
        moss(root, EMAIL)
    else:
        many(root, count)
    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        (before,) = list_pending_decisions(store)
    path = root / "wiki" / PRESENTATIONS
    assert not path.exists()  # nothing of it is stored
    _forge(root, how)
    with opened(root) as store:
        (after,) = list_pending_decisions(store)
        assert {o["value"]: o["label"] for o in after["presentation"]["options"]} == {
            o["value"]: o["label"] for o in before["presentation"]["options"]
        }
        assert after["presentation"]["recommendation"] is None
        assert "public desk" not in json.dumps(after)
        assert after["fingerprint"] == before["fingerprint"]
    (asked,) = _open(root)
    assert answer(root, asked, "not private").applied  # what was shown is what is compared


def test_a_question_without_its_fingerprint_line_settles_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"\*\*Fingerprint\*\*:.*\n", "", text), encoding="utf-8")
    (asked,) = questions(root)
    for verdict in ("private", "not private"):
        done = answer(root, asked, verdict)
        assert (done.applied, done.error_code) == (False, "stale")
        assert "Delete it" in done.message
    path.unlink()
    compile_store(root, Model({}), monkeypatch)
    assert len(_open(root)) == 1


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_a_time_in_the_future_does_not_block_the_answer(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    later = "**Reopened**: 2999-01-01T00:00:00Z\n"
    _edit_queue(root, old="**Fingerprint**:", new=f"{later}**Fingerprint**:")
    (asked,) = _open(root)
    assert answer(root, asked, verdict).applied


def test_the_date_of_a_question_is_a_date(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"## \[[^\]]+\]", "## [Fern is meant]", text), encoding="utf-8")
    with opened(root) as store:
        assert "Fern" not in json.dumps(list_pending_decisions(store))


def test_a_page_whose_title_looks_like_a_note_of_an_id_can_be_answered(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL, name="Moss (its id was abc123 before)")
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch)
    (asked,) = _open(root)
    assert answer(root, asked, "not private").applied


def test_a_ticked_box_waits_for_the_run_that_reads_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody is asked twice meanwhile, and in the end the answer stands."""
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    _edit_queue(root, old="- [ ] Is the value", new="- [x] Is the value")
    _edit_queue(root, old="**Fingerprint**:", new="private\n\n**Fingerprint**:")
    compile_store(root, Model({}), monkeypatch)
    assert len(questions(root)) == 1 and _open(root) == []
    from athenaeum.doctor import check_privacy_questions

    with opened(root) as store:
        row = check_privacy_questions(load_config(root), store)
    assert "1 with an answer in the queue file" in row.detail and row.status == "ok"
    ingest(root)
    compile_store(root, Model({}), monkeypatch)
    assert _open(root) == [] and _unasked(root) == 0 and EMAIL not in text_of(root, PAGE)
    assert [row["outcome"] for row in ledger_rows(root)] == ["revoked"]


@pytest.mark.parametrize("answered", [True, False], ids=["unsure", "no-answer-yet"])
def test_an_entry_in_the_allowlist_does_not_silence_a_value_that_is_off_its_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    """The entry counts for what a note brings. The pointer stays, so the question does too."""
    model = Model({})
    if not answered:
        model.answer = lambda items: "?"
    moss(root, EMAIL)
    compile_store(root, model, monkeypatch)
    model.answer = None
    allow(root, EMAIL)
    for _ in range(2):
        compile_store(root, model, monkeypatch)
    assert EMAIL not in text_of(root, PAGE) and _unasked(root) == 0
    (asked,) = _open(root)
    assert answer(root, asked, "not private").applied
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, model, monkeypatch)
    assert EMAIL in text_of(root, "bbbb0002-fern.md") and _open(root) == []


def test_a_note_added_to_a_question_is_not_shown(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    added = "**Superseded answer**: Fern is meant -- not one of the accepted words\n"
    _edit_queue(root, old="**Fingerprint**:", new=f"{added}**Fingerprint**:")
    with opened(root) as store:
        assert "Fern" not in json.dumps(list_pending_decisions(store, include_sensitive=True))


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
def test_not_private_is_recorded_and_puts_the_value_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = merged(EMAIL, "Ada Quill")
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (asked,) = questions(root)
    done = answer(root, asked, "not private")
    assert done.applied and EMAIL in text_of(root, PERSON_PAGE)  # test_privacy_put_back.py
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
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


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_a_store_without_settings_works_the_same(
    any_root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    root = any_root
    moss(root, EMAIL)
    with_field(root, NUMBER, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    asked = {("Moss" if "Moss" in q.question else "Fern"): q for q in questions(root)}
    # With no private location named, a rule would have the values committed: none is offered.
    mapped = "storage" in load_config(root) and (root / "vault").exists()
    assert asked["Fern"].conflict_type == ("privacy-rule" if mapped else "privacy-value")
    assert answer(root, asked["Moss"], verdict).applied
    back = verdict == "not private"
    assert (EMAIL in text_of(root, PAGE)) is back
    assert [r["outcome"] for r in ledger_rows(root)] == [
        "clear" if verdict == "not private" else "revoked"
    ]
    places = {f.split("/")[0] for f in files_holding(root, EMAIL) if ".git/" not in f}
    assert places == {"wiki" if back else "vault" if mapped else "excluded"}


def test_a_field_named_like_a_rule_is_offered_no_rule(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A written rule replaces the shipped one of that name, and with it its detectors."""
    from athenaeum import privacy_questions

    with_field(root, NUMBER, field="contact-details")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert asked.conflict_type == "privacy-value"
    forged = replace(asked, source=f"{asked.source}:contact-details")
    with opened(root) as store:
        rule = privacy_questions._new_rule(store, forged)
    assert "there is a rule named contact-details already" in rule.why_not and not rule.text
    assert not (root / "privacy-rules").exists()


def test_an_answer_waits_while_the_private_place_cannot_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    (root / "vault").rename(root.parent / "away")
    assert not answer(root, asked, "not private").applied and ledger_rows(root) == []
    # Opening the store made an empty one.
    assert not [p for p in (root / "vault").rglob("*.md")]
    (root / "vault").rename(root.parent / "empty")
    (root.parent / "away").rename(root / "vault")
    with opened(root) as store:
        assert settle_question(store, load_config(root), asked, "not private")[0] == "applied"


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_only_an_answer_that_keeps_it_private_is_taken_from_the_file(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """The file is synced, so nobody can tell who ticked the box."""
    from athenaeum.answer_ingest import ingest_answers

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8").replace("- [ ] Is the value", "- [x] Is the value")
    path.write_text(f"{text}\n{verdict}\n", encoding="utf-8")
    with opened(root) as store:
        ingest_answers(path, store=store, config=load_config(root))
    assert not list((root / "raw").rglob("*.md"))
    if verdict == "not private":
        assert ledger_rows(root) == [] and "decisions answer" in path.read_text(encoding="utf-8")
        return
    assert questions(root) == [] and ledger_rows(root)[0]["outcome"] == "revoked"


@pytest.mark.parametrize("forged", ["record", "fingerprint", "after reject"])
@pytest.mark.parametrize("verdict", ["not private", "approve"])
def test_no_edit_of_the_file_gives_an_answer_that_makes_something_public(
    root: Path, monkeypatch: pytest.MonkeyPatch, forged: str, verdict: str
) -> None:
    """Whatever the block says about itself, as when a synced copy of it was changed."""
    from athenaeum.answer_ingest import ingest_answers

    with_field(root, NUMBER)
    moss(root, STREET, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    asked = {q.conflict_type: q for q in questions(root)}
    rule, value = asked["privacy-rule"], asked["privacy-value"]
    path = root / "wiki" / "_pending_questions.md"
    before = path.read_text(encoding="utf-8")
    if forged == "after reject":
        # The other one is settled, and its record is what this one names now.
        assert answer(root, rule, "reject").applied
    else:
        assert answer(root, value, "private").applied
    rows, text = ledger_rows(root), before
    ids = [q.source.split(":")[2] for q in (rule, value)]
    if forged == "record":
        text = text.replace(ids[0], ids[1])
    elif forged == "fingerprint":
        text = text.replace(rule.fingerprint, "0" * 16)
    text = text.replace("- [ ] Is the frontmatter", "- [x] Is the frontmatter")
    head, line, rest = text.partition("- [x] Is the frontmatter")
    body, mark, tail = rest.partition("\n---")
    path.write_text(f"{head}{line}{body}\n\n{verdict}\n{mark}{tail}", encoding="utf-8")
    assert any(q.answered for q in questions(root))
    with opened(root) as store:
        ingest_answers(path, store=store, config=load_config(root))
        counts = open_counts(store, load_config(root))
    assert ledger_rows(root) == rows and not (root / "privacy-rules").exists()
    assert counts["put_back"] == 0 and NUMBER not in text_of(root, PAGE)


def test_an_unsure_address_is_found_and_a_parked_suspect_still_works(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first has a record and a question, and is no suspect; the second is as before."""
    from athenaeum import pii_attribution as attribution
    from athenaeum.cli import main

    old = "introducer@example.org"
    with opened(root) as store:
        context = attribution.build_attribution_context(store, load_config(root))
        verdict = attribution.AttributionVerdict(
            disposition=attribution.DISPOSITION_SUSPECT,
            checks=(
                attribution.CheckEvidence(
                    check_id=attribution.CHECK_D2_HELD_ELSEWHERE, uids=(COMPANY_UID,)
                ),
            ),
            candidates=(COMPANY_UID,),
            value_key=attribution.value_key_for(context, old),
        )
        attribution.park_suspect(
            context,
            old,
            verdict,
            target_uid=PERSON_UID,
            target_name="Ada Quill",
            writer=attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/sessions/note.md",
            shadow=True,
        )
        suspect = attribution.suspect_id_for(verdict.value_key, PERSON_UID)
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        context = attribution.build_attribution_context(store, load_config(root))
        assert len(list(attribution.iter_parked_suspects(context.private_root))) == 1
    assert len(questions(root)) == 1
    capsys.readouterr()
    read = ["entity", "--uid", UID, "--class", "company", "--path", str(root)]
    assert main(read) == 0 and EMAIL not in capsys.readouterr().out
    assert main([*read, "--include-sensitive"]) == 0 and EMAIL in capsys.readouterr().out
    assert main(["privacy", "holds", "--path", str(root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["withheld"]["asked"] == 1
    assert main(["attribution", "show", suspect, "--path", str(root)]) == 0
    assert old in capsys.readouterr().out
    assert main(["attribution", "place", suspect, "--path", str(root), "--as", "own"]) == 0


@pytest.mark.parametrize("verdict", ["not private", "approve"])
def test_a_refused_file_answer_can_be_given_with_the_command_it_names(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """The whole way: the box is ticked, the question opens again, the command works."""
    import shlex

    from athenaeum.answer_ingest import ingest_answers
    from athenaeum.cli import main

    if verdict == "approve":
        with_field(root, NUMBER)
    else:
        moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    path = root / "wiki" / "_pending_questions.md"
    text = path.read_text(encoding="utf-8").replace("- [ ] Is the", "- [x] Is the")
    path.write_text(f"{text}\n{verdict}\n", encoding="utf-8")
    with opened(root) as store:
        ingest_answers(path, store=store, config=load_config(root))
    (again,) = questions(root)
    assert again.id == asked.id and not again.answered and ledger_rows(root) == []
    # As if a minute had passed: an answer of the same second counts as given before.
    now = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"(Reopened\*\*: )20\d\d", r"\g<1>2020", now), encoding="utf-8")
    lines = path.read_text(encoding="utf-8").splitlines()
    (line,) = (n for n in lines if "in a terminal with:" in n)
    command = shlex.split(line.partition("in a terminal with: ")[2])
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert command[0] == "athenaeum" and main(command[1:]) == 1
    monkeypatch.setattr("sys.stdin", Terminal())
    assert main(command[1:]) == 0
    assert [q for q in questions(root) if not q.answered] == []
    assert ledger_rows(root)[-1]["outcome"] == ("clear" if verdict != "approve" else "revoked")
    assert (root / "privacy-rules").exists() is (verdict == "approve")


@pytest.mark.parametrize("text", [JOINED, "withdrawn: gone"])
def test_no_text_in_the_file_silences_a_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    from athenaeum.answer_ingest import ingest_answers

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    path = root / "wiki" / "_pending_questions.md"
    ticked = path.read_text(encoding="utf-8").replace("- [ ] Is the", "- [x] Is the")
    path.write_text(f"{ticked}\n{text}\n", encoding="utf-8")
    with opened(root) as store:
        ingest_answers(path, store=store, config=load_config(root))
    assert [q.answered for q in questions(root)] == [False]


@pytest.mark.parametrize(
    "who",
    [
        {"answerer": {"kind": "human", "id": "Ada Quill"}},
        {
            "answerer": {"kind": "human", "id": "Ada Quill"},
            "channel": {"host": "a", "adapter": "athenaeum-mcp"},
        },
        {"channel": {"host": "a-host", "surface": "question-ui", "adapter": "athenaeum-mcp"}},
        {"channel": CLI},
        {"acted_by": {"id": "agent:x", "kind": "agent", "proof": "local-account"}},
        {"acted_by": {"id": "ada", "kind": "person", "proof": "key-signed"}, "channel": CLI},
    ],
    ids=["named", "mcp-named", "mcp", "says-cli", "agent", "says-proven"],
)
@pytest.mark.parametrize("verdict", ["not private", "approve"])
def test_only_the_owners_own_command_makes_something_public(
    root: Path, monkeypatch: pytest.MonkeyPatch, who: dict[str, Any], verdict: str
) -> None:
    """What an answer says about who gave it is a claim, and no later run believes it."""
    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    done = answer(root, asked, verdict, **who)
    assert not done.applied
    if done.error_code != "not_a_person":
        assert done.error_code == "owner_only" and "in a terminal" in done.message
        assert "athenaeum decisions" not in done.message
    for _ in range(2):
        ingest(root)
        compile_store(root, Model({}), monkeypatch)
    assert ledger_rows(root) == [] and not (root / "privacy-rules").exists()
    assert [q.answered for q in questions(root)] == [False]
    assert answer(root, asked, verdict).applied


@pytest.mark.parametrize("verdict", ["not private", "approve"])
def test_an_answer_file_that_was_found_makes_nothing_public(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    with opened(root) as store:
        (shown,) = list_pending_decisions(store)
        write_decision_answer(
            store,
            decision_id=asked.id,
            decision_type="question",
            verdict=verdict,
            shown_fingerprint=shown["fingerprint"],
            channel=CLI,
        )
    ingest(root)
    assert ledger_rows(root) == [] and not (root / "privacy-rules").exists()
    assert [q.answered for q in questions(root)] == [False]


def test_only_a_proven_person_the_server_identified_counts() -> None:
    from athenaeum.decision_answers import proven_person

    assert proven_person({"id": "ada", "kind": "person", "proof": "token-verified"})
    for kind, proof in (
        ("agent", "key-signed"), ("person", "declared"), ("person", "none"), ("person", "?"),
    ):  # fmt: skip
        assert not proven_person({"id": "ada", "kind": kind, "proof": proof})
    assert not proven_person(None) and not proven_person({})


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_an_answer_refused_for_want_of_a_right_is_not_tried_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """The next run has more rights than the caller had. ``private`` publishes nothing and
    waits for it."""
    from athenaeum import privacy_questions
    from athenaeum.storage import AccessDenied

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)

    def refuse(*_: Any, **__: Any) -> None:
        raise AccessDenied("read refused", location="vault", reason="no-grant")

    with monkeypatch.context() as patch:
        patch.setattr(privacy_questions, "_settle", refuse)
        done = answer(root, asked, verdict)
    ingest(root)
    if verdict == "private":
        assert done.error_code == "held" and "ingest-answers" in done.message
        assert [row["outcome"] for row in ledger_rows(root)] == ["revoked"]
        return
    assert done.error_code == "act_not_permitted" and "Ask the owner" in done.message
    assert ledger_rows(root) == [] and [q.answered for q in questions(root)] == [False]


def test_a_ledger_row_copied_to_another_page_answers_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger is synced, and a row can be copied without a key."""
    moss(root, EMAIL)
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    about = {("Moss" if "Moss" in q.question else "Fern"): q for q in questions(root)}
    assert answer(root, about["Moss"], "not private").applied
    (row,) = ledger_rows(root)
    ledger = root / "wiki" / "_privacy_clears.jsonl"
    copied = json.dumps({**row, "page": "bbbb0002"}) + "\n"
    ledger.write_text(ledger.read_text(encoding="utf-8") + copied, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    (left,) = [q for q in questions(root) if not q.answered]
    assert "Fern" in left.question and EMAIL not in text_of(root, "bbbb0002-fern.md")
    with opened(root) as store:
        waiting = [one.page for one in awaiting_put_back(store, load_config(root))]
    assert "bbbb0002" not in waiting


@pytest.mark.parametrize("count", [1, 5], ids=["one", "group"])
def test_an_answer_that_was_stopped_halfway_is_given_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    from athenaeum.storage import Cards

    class Killed(BaseException):
        pass

    def killed(*_: Any, **__: Any) -> None:
        raise Killed

    many(root, count)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    with monkeypatch.context() as patch:
        patch.setattr(Cards, "advance", killed)
        with pytest.raises(Killed):
            answer(root, asked, "not private")
    compile_store(root, Model({}), monkeypatch)
    assert [q.answered for q in questions(root)] == [False]
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
        assert open_counts(store, load_config(root))["asked"] == count
    assert answer(root, asked, "not private").applied
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
        assert open_counts(store, load_config(root))["asked"] == 0
    assert "[sensitive:" not in text_of(root, PAGE)


def test_current_is_for_these_questions_and_says_what_is_answered(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    values = many(root, 4)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    path = root / "wiki" / "_pending_questions.md"
    other = raise_pending_question(path, "Is it?", "context")["decision_id"]
    base = ["decisions", "answer", "--type", "question", "--path", str(root), "--json"]
    base += ["--shown-fingerprint", "current", "--include-sensitive", "--answer"]
    capsys.readouterr()
    assert main([*base, '{"verdict": "yes"}', "--id", str(other)]) == 1
    assert "only for a question about a withheld" in capsys.readouterr().err
    assert main([*base, '{"verdict": "private"}', "--id", asked.id]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["applied"] and "values now: 4" in out.err
    assert all(value in out.err and value not in out.out for value in values)


def test_approve_writes_nothing_when_the_records_cannot_be_used(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    (root / "vault").rename(tmp_path / "away")
    assert not answer(root, asked, "approve").applied
    assert not (root / "privacy-rules").exists() and ledger_rows(root) == []
    # Opening the store made an empty one.
    assert not [p for p in (root / "vault").rglob("*.md")]
    (root / "vault").rename(tmp_path / "empty")
    (tmp_path / "away").rename(root / "vault")
    assert answer(root, asked, "approve").applied and (root / "privacy-rules").exists()


@pytest.mark.parametrize("verdict", ["approve", "not private", "private"])
def test_nothing_is_recorded_when_the_card_cannot_be_written(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from athenaeum.storage import cards

    with_field(root, NUMBER)
    if verdict == "private":
        moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    asked = questions(root)[0]

    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError("read only")

    with monkeypatch.context() as patch:
        patch.setattr(cards, "put_record", refuse)
        assert not answer(root, asked, verdict).applied
    assert ledger_rows(root) == [] and not (root / "privacy-rules").exists()
    assert answer(root, asked, verdict).applied


# --- many values on one page ---


def many(root: Path, count: int) -> list[str]:
    values = [f"desk{n}@mossreed.example.com" for n in range(count)]
    note(root, 0, page(UID, "company", "Moss", "\n".join(f"- {v}" for v in values)))
    return values


@TRANSPORTS
def test_more_than_three_values_of_a_page_are_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    values = [f"desk{n}@mossreed.example.com" for n in range(5)]
    note(root, 0, "Larkspur Press moved.\n")
    there = Model({}, merge={"# Larkspur Press": f"Ask {', '.join(values)}."})
    compile_store(root, there, monkeypatch, batch=batch)
    (asked,) = questions(root)
    assert "5 values." in asked.description and "Larkspur Press" in asked.question
    assert not any(v in asked.raw_block for v in values)
    with opened(root) as store:
        (plain,) = list_pending_decisions(store)
        (shown,) = list_pending_decisions(store, include_sensitive=True)
    assert "withheld_values" not in plain and sorted(shown["withheld_values"]) == values
    assert plain["summary"].endswith(" 5 values.")
    # What leaves the same page later belongs to it, and the question says so.
    note(root, 1, "Larkspur Press moved again.\n")
    more = "Or desk5@mossreed.example.com and desk6@mossreed.example.com."
    compile_store(root, Model({}, merge={"# Larkspur Press": more}), monkeypatch, batch=batch)
    assert text_of(root, COMPANY_PAGE).count("[sensitive:") == 7
    (now,) = questions(root)
    assert now.id == asked.id and "7 values." in now.description
    # An answer to what it said before covers nothing.
    old = {"channel": CLI, "owner_said": True, "shown_fingerprint": plain["fingerprint"]}
    late = answer(root, asked, "not private", **old)
    assert late.error_code == "stale" and ledger_rows(root) == []
    before = (root / "wiki" / "_pending_questions.md").read_bytes()
    compile_store(root, Model({}), monkeypatch)
    assert (root / "wiki" / "_pending_questions.md").read_bytes() == before
    assert answer(root, asked, "private").applied
    rows = ledger_rows(root)
    assert len(rows) == 7 and {r["outcome"] for r in rows} == {"revoked"}


def test_not_private_covers_only_what_the_question_showed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when a value joined and the text of the question could not say so."""
    from athenaeum.storage import every_cards, stored_key

    many(root, 4)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    moss(root, STREET, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    status = f"asked:{asked.fingerprint}"
    with opened(root) as store:
        config = load_config(root)
        key = stored_key(store, config)
        assert key is not None
        ((cards, late),) = (
            (cards, card)
            for cards in every_cards(store, config, key)
            for card in cards
            if "bbbb0002" in card.statuses
        )
        cards.set_statuses(late.record_id, {"bbbb0002": status})
        (shown,) = (d for d in list_pending_decisions(store) if d["id"] == asked.id)
    assert " 4 values." in shown["summary"]
    done = answer(root, asked, "not private")
    assert done.error_code == "stale" and ledger_rows(root) == []
    now = next(q for q in questions(root) if q.fingerprint == asked.fingerprint)
    assert "5 values." in now.description


def test_a_group_names_the_page_its_text_was_merged_into(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many(root, 4)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    old, other = root / "wiki" / PAGE, root / "wiki" / COMPANY_PAGE
    moved = [n for n in old.read_text(encoding="utf-8").splitlines() if n.startswith("- [")]
    old.unlink()
    other.write_text(other.read_text(encoding="utf-8") + "\n" + "\n".join(moved) + "\n")
    compile_store(root, Model({}), monkeypatch)
    (now,) = questions(root)
    assert "Larkspur Press" in now.question and "Moss" not in now.question
    assert "Moss" in asked.question and now.id != asked.id
    from athenaeum.decision_answers import preflight_question

    _, code, message = preflight_question(root / "wiki" / "_pending_questions.md", asked.id)
    assert code == "id_not_found" and f"it is {now.id} now" in message


def test_up_to_three_values_are_a_question_each(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many(root, 3)
    compile_store(root, Model({}), monkeypatch)
    assert [q.conflict_type for q in questions(root)] == ["privacy-value"] * 3


def test_one_by_one_opens_the_single_questions(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many(root, 4)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    done = answer(root, asked, "one by one")
    assert done.applied and ledger_rows(root) == []
    single = [q for q in questions(root) if not q.answered]
    assert [q.conflict_type for q in single] == ["privacy-value"] * 4
    assert answer(root, single[0], "not private").applied
    compile_store(root, Model({}), monkeypatch)
    assert len([q for q in questions(root) if not q.answered]) == 3


def test_all_of_a_group_may_be_not_private(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    values = many(root, 4)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
    text = text_of(root, PAGE)
    assert all(f"- {value}" in text for value in values) and "[sensitive:" not in text


@pytest.mark.parametrize("carried", [True, False], ids=["with-the-answer", "without"])
def test_a_value_that_may_go_back_follows_its_pointer(
    root: Path, monkeypatch: pytest.MonkeyPatch, carried: bool
) -> None:
    """A merge takes the answer along. Text moved by hand is a question on its new page."""
    from athenaeum import privacy_questions
    from athenaeum.storage import carry_clears, carry_put_back
    from athenaeum.storage.restore_value import BUSY

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    with monkeypatch.context() as busy:  # the page cannot be written now
        busy.setattr(privacy_questions, "put_value_back", lambda *a, **k: BUSY)
        assert answer(root, asked, "not private").applied
    old, other = root / "wiki" / PAGE, root / "wiki" / COMPANY_PAGE
    text = old.read_text(encoding="utf-8").partition("Write to")[2]
    old.unlink()
    with opened(root) as store:
        (waits,) = awaiting_put_back(store, load_config(root))
    assert waits.page == UID and not waits.pointer
    other.write_text(other.read_text(encoding="utf-8") + "\nWrite to" + text)
    if carried:
        with opened(root) as store:
            carry_clears(store, [UID], COMPANY_UID)
            carry_put_back(store, [UID], COMPANY_UID, text_of(root, COMPANY_PAGE))
    compile_store(root, Model({}), monkeypatch)
    assert (EMAIL in text_of(root, COMPANY_PAGE)) is carried
    assert len([q for q in questions(root) if not q.answered]) == (0 if carried else 1)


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
    (now,) = questions(root)  # it names the page the value is on now, and has a new id
    assert "Larkspur Press" in now.question and "Moss" not in now.question
    assert f"(its id was {asked.id} before)" in now.description
    assert now.fingerprint == asked.fingerprint
    assert answer(root, now, "private").applied
    assert ledger_rows(root)[-1]["page"] == COMPANY_UID


@pytest.mark.parametrize("how", ["moved", "copied"])
def test_an_answer_counts_only_for_the_page_the_question_named(
    root: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The pointer is somewhere else by the time the owner answers."""
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    old, company = root / "wiki" / PAGE, root / "wiki" / COMPANY_PAGE
    text = old.read_text(encoding="utf-8")
    company.write_text(
        company.read_text(encoding="utf-8") + "\nWrite to" + text.partition("Write to")[2]
    )
    if how == "moved":
        old.unlink()
        done = answer(root, asked, "not private")
        assert done.error_code == "stale" and ledger_rows(root) == []
        assert EMAIL not in text_of(root, COMPANY_PAGE)
        (now,) = questions(root)
        assert "Larkspur Press" in now.question and "Moss" not in now.question
        assert not now.answered and now.fingerprint == asked.fingerprint
        assert answer(root, now, "not private").applied
    else:  # the page it named still has it, so that is what the answer is about
        assert answer(root, asked, "not private").applied
    page = COMPANY_UID if how == "moved" else UID
    assert {(r["page"], r["outcome"]) for r in ledger_rows(root)} == {(page, "clear")}
    with opened(root) as store:
        assert {b.page for b in awaiting_put_back(store, load_config(root))} == set()  # it is back


def test_private_counts_wherever_the_value_is_now(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    old, company = root / "wiki" / PAGE, root / "wiki" / COMPANY_PAGE
    text = old.read_text(encoding="utf-8").partition("Write to")[2]
    old.unlink()
    company.write_text(company.read_text(encoding="utf-8") + "\nWrite to" + text)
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


# --- a whole frontmatter field ---

NUMBER = "+1 415 555 0134"


def with_field(
    root: Path,
    value: Any,
    number: int = 0,
    uid: str = UID,
    name: str = "Moss",
    field: str = "door_line",
    body: str = "They print by hand.",
) -> None:
    text = page(uid, "company", name, body)
    line = f"{field}: {json.dumps(value)}\n---\n"
    note(root, number, text.replace("---\n\n", line + "\n", 1))


@TRANSPORTS
@pytest.mark.parametrize("value", [NUMBER, ["ext. 4", NUMBER]], ids=["text", "list"])
def test_what_nobody_is_sure_about_leaves_a_field_with_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: Any
) -> None:
    with_field(root, value)
    model = Model({})
    compile_store(root, model, monkeypatch, batch=batch)
    text = text_of(root, PAGE)
    assert NUMBER not in text and ("ext. 4" in text) is isinstance(value, list)
    lead = "door_line:\n- ext. 4\n- '" if isinstance(value, list) else "door_line: '"
    assert f"{lead}[sensitive:contact-details:" in text
    assert "door_line: " in model.requests[0]["messages"][0]["content"]
    (asked,) = questions(root)
    assert asked.conflict_type == "privacy-rule" and "`door_line`" in asked.question
    assert len(files_holding(root, NUMBER)) == 1 and NUMBER not in asked.raw_block


@TRANSPORTS
def test_one_item_of_tags_or_aliases_leaves_the_others_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from athenaeum.models import parse_frontmatter

    with_field(root, ["Moss Co", NUMBER], field="aliases")
    compile_store(root, Model({}), monkeypatch, batch=batch)
    names = parse_frontmatter(text_of(root, PAGE))[0]["aliases"]
    assert names[0] == "Moss Co" and names[1].startswith("[sensitive:") and len(names) == 2


@TRANSPORTS
def test_values_inside_a_field_are_looked_at_one_by_one(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from athenaeum.models import parse_frontmatter

    with_field(root, {"desk": NUMBER, "hours": ["9 to 5", {"late": EMAIL}]}, field="reach")
    compile_store(root, Model({}), monkeypatch, batch=batch)
    text = text_of(root, PAGE)
    kept = parse_frontmatter(text)[0]["reach"]
    assert NUMBER not in text and EMAIL not in text and kept["hours"][0] == "9 to 5"
    assert kept["desk"].startswith("[sensitive:")
    assert kept["hours"][1]["late"].startswith("[sensitive:")
    asked = questions(root)
    assert len(asked) == 2 and "field reach.desk" in " ".join(q.question for q in asked)


def test_the_owner_can_read_a_withheld_field_with_the_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """As its pointer and the question say."""
    from athenaeum.cli import main

    with_field(root, ["ext. 4", NUMBER])
    compile_store(root, Model({}), monkeypatch)
    for flags, there in (([], False), (["--include-sensitive"], True)):
        capsys.readouterr()
        asked = ["entity", "--class", "company", "--uid", UID, "--path", str(root), *flags]
        assert main(asked) == 0
        fields = json.loads(capsys.readouterr().out)["frontmatter"]
        assert (NUMBER in fields["door_line"][1]) is there and fields["door_line"][0] == "ext. 4"


@pytest.mark.parametrize("name", ["door_4155550134", "n4155550134", "desk_mossreed_example_com"])
def test_a_field_name_that_tells_the_value_is_not_shown(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    value = EMAIL if name.startswith("desk") else "Call 4155550134"
    with_field(root, value, field=name)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert asked.conflict_type == "privacy-value" and name not in asked.raw_block
    assert "a frontmatter field" in asked.question


def test_a_question_says_when_the_name_of_a_field_still_shows_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_field(root, {NUMBER: NUMBER}, field="reach")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert "The name of the frontmatter field has the value in it too" in asked.description
    assert NUMBER not in asked.raw_block and NUMBER in text_of(root, PAGE)


@pytest.mark.parametrize("field", ["external_ids", "raised_from", "hubspot_id"])
def test_an_id_of_an_adapter_is_no_number_to_call(
    root: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    value = {"crm": "4155550134"} if field == "external_ids" else "4155550134"
    with_field(root, value, field=field)
    compile_store(root, Model({}), monkeypatch)
    assert questions(root) == [] and "4155550134" in text_of(root, PAGE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hubspot_id", NUMBER),
        ("external_ids", {"home": "(415) 555-0134"}),
        ("raised_from", "jane@home.example.com"),
        ("slack_channels", [STREET]),
        ("hubspot_id", "415-555-0134"),
        ("external_ids", {"crm": "415.555.0134"}),
    ],
)
def test_the_name_of_an_id_field_does_not_let_a_value_stay(
    root: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    with_field(root, value, field=field)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert "[sensitive:" in text_of(root, PAGE) and asked.conflict_type == "privacy-value"
    (inner,) = value.values() if isinstance(value, dict) else [value]
    assert (inner[0] if isinstance(inner, list) else inner) not in text_of(root, PAGE)


@TRANSPORTS
def test_an_allowed_value_in_a_field_stays_as_it_is(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    allow(root, NUMBER)
    with_field(root, ["ext. 4", NUMBER])
    model = Model({})
    compile_store(root, model, monkeypatch, batch=batch)
    assert "- ext. 4\n- +1 415 555 0134" in text_of(root, PAGE)
    assert questions(root) == [] and model.asked == []


def test_approve_adds_a_rule_that_keeps_the_field_private(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.privacy_rules import active_rules
    from athenaeum.storage.local import settings_record

    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    before = (root / "athenaeum.yaml").read_bytes()
    (asked,) = questions(root)
    done = answer(root, asked, "approve")
    assert done.applied and "added privacy-rules/door-line.yaml" in done.message
    rule = next(r for r in active_rules(load_config(root)) if r.name == "door-line")
    assert (rule.field, rule.location, rule.detectors) == ("door_line", "vault", ())
    assert (root / "athenaeum.yaml").read_bytes() == before
    assert "rule:door-line" in (settings_record(root) or ())  # it cannot get lost unseen
    # Any value of the field is private now, and nobody is asked.
    model = Model({})
    with_field(root, "the blue door", 1, "bbbb0002", "Fern")
    compile_store(root, model, monkeypatch)
    assert "the blue door" not in text_of(root, "bbbb0002-fern.md") and model.asked == []


@pytest.mark.parametrize("verdict", ["reject", "not private"])
def test_any_other_answer_changes_no_setting(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    before = load_config(root)
    (asked,) = questions(root)
    assert answer(root, asked, verdict).applied
    assert load_config(root) == before and not (root / "privacy-rules").exists()
    outcome = "clear" if verdict == "not private" else "revoked"
    assert ledger_rows(root)[-1]["outcome"] == outcome
    # The rule is not offered a second time; the value of another page is asked about.
    with_field(root, NUMBER, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    assert [q.conflict_type for q in questions(root) if not q.answered] == ["privacy-value"]


@pytest.mark.parametrize("who", [{"answerer": {"kind": "agent", "id": "helper"}}, {}])
def test_a_rule_needs_a_person_and_settings_it_fits(
    root: Path, monkeypatch: pytest.MonkeyPatch, who: dict[str, Any]
) -> None:
    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    folder = root / "privacy-rules"
    if not who:
        folder.mkdir()
        rule = {
            "name": "other",
            "description": "x",
            "to": {"field": "other_notes", "in": "excluded"},
        }
        (folder / "other.yaml").write_text(json.dumps(rule))
    assert not answer(root, asked, "approve", **who).applied
    assert not (folder / "door-line.yaml").exists()
    assert ledger_rows(root) == [] and not questions(root)[0].answered
    load_config(root)


def test_a_rule_needs_the_right_to_manage_policy(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.access import acts

    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    seen = []

    def refused(name: str, actor: Any, **options: Any) -> Any:
        seen.append(acts.required_right(name, options["decision_type"]))
        return acts.ActVerdict(False, "no-grant", "not-permitted")

    monkeypatch.setattr(acts, "authorize_recorded", refused)
    with opened(root) as store:
        state, _ = settle_question(store, load_config(root), asked, "approve")
    assert state == "refused" and seen == [acts.Right.MANAGE_POLICY]
    assert not (root / "privacy-rules").exists()


@TRANSPORTS
@pytest.mark.parametrize("how", ["set_keys", "union_keys"])
def test_a_field_of_a_structured_update_leaves_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, how: str
) -> None:
    upsert = {"company": {"sections": ["Notes"], how: ["door_line"]}}
    config = {**MAPPED, "librarian": {"structured_upsert": upsert}}
    there = page(UID, "company", "Moss")
    if how == "union_keys":
        there = there.replace("---\n\n", "door_line:\n- ext. 4\n---\n\n", 1)
    root = seed(tmp_path / "u", config, pages={PAGE: there})
    with_field(root, NUMBER if how == "set_keys" else [NUMBER], body="## Notes\n\n- A new line.")
    compile_store(root, Model({}), monkeypatch, batch=batch)
    text = text_of(root, PAGE)
    assert "A new line" in text and NUMBER not in text and "[sensitive:" in text
    assert ("ext. 4" in text) is (how == "union_keys") and len(questions(root)) == 1


def test_a_field_waits_for_a_model_and_is_asked_about_with_its_name(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_field(root, NUMBER)
    model = Model({NUMBER: "match"})
    model.answer = lambda items: "?"
    compile_store(root, model, monkeypatch)
    model.answer = None
    compile_store(root, model, monkeypatch)
    assert f"door_line: {NUMBER}" in model.requests[-1]["messages"][0]["content"]
    assert questions(root) == [] and NUMBER not in text_of(root, PAGE)


def test_the_command_a_question_gives_answers_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.cli import main

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    text = " ".join(asked.raw_block.split())
    command = re.search(r"type this at a terminal: `(athenaeum decisions answer [^`]+)`", text)
    assert command
    given = command[1].replace("<id>", asked.id).replace("...", "not private")
    monkeypatch.setattr(sys, "stdin", Terminal())

    assert main([*shlex.split(given)[1:], "--path", str(root)]) == 0

    assert EMAIL in text_of(root, PAGE)
