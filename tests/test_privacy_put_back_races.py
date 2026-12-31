# SPDX-License-Identifier: Apache-2.0
"""Two processes at the private records at the same time (athenaeum#4001).

Every person, organisation and address here is invented."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import privacy_questions
from athenaeum.privacy_questions import WHAT_HAPPENED, open_counts
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import (
    BACK,
    BUSY,
    NO_VALUE,
    Cards,
    ConflictError,
    PointedTo,
    carry_put_back,
    load_config,
    stored_key,
    txn,
)
from tests.privacy_support import MAPPED, Model, compile_store, opened, page, seed, text_of
from tests.test_privacy_put_back import FERN, asked_about, cards_of
from tests.test_privacy_questions import EMAIL, PAGE, UID, answer, moss, questions

POINTER = re.compile(r"\[sensitive:[^:\]]+:([0-9a-f]+)[^\]]*\]")
VALUES = [f"d{n}@mossreed.example.com" for n in range(5)]
OAK = "dddd0001-oak.md"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    return seed(tmp_path / "k", MAPPED)


def five(root: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Moss with five withheld values, and the question about them."""
    moss(root, " or ".join(VALUES))
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    return asked


def still_open(root: Path) -> list[Any]:
    return [q for q in questions(root) if not q.answered]


def pointed_to(root: Path) -> set[str]:
    texts = [p.read_text(encoding="utf-8") for p in (root / "wiki").glob("[a-f]*.md")]
    return {found for text in texts for found in POINTER.findall(text)}


def the_cards(store: Any, root: Path) -> Cards:
    config = load_config(root)
    rule = next(iter(active_rules(config)))
    return Cards(store, config, rule, stored_key(store, config), field=None)


# --- two real processes ---


def ready(go: str) -> None:
    """In a process of :func:`together`: go on when the others are here too."""
    print("ready", flush=True)
    while not Path(go).exists():
        time.sleep(0.001)


def one_answer(go: str, root: str, name: str, verdict: str) -> None:
    asked = next(q for q in questions(Path(root)) if name in q.question)
    ready(go)
    done = answer(Path(root), asked, verdict)
    print(done.applied, done.message)


def many_statuses(go: str, root: str, record_id: str, pages: str) -> None:
    with opened(Path(root)) as store:
        cards = the_cards(store, Path(root))
        ready(go)
        for ref in pages.split():
            cards.advance(record_id, ref, "matched")
    print("done")


def together(tmp_path: Path, what: Callable[..., None], *args: tuple[str, ...]) -> list[str]:
    """What *what* prints, called in one process for each of *args* at the same time."""
    go = tmp_path / "go"
    code = f"import sys; from {what.__module__} import {what.__name__} as f; f(*sys.argv[1:])"
    running = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(go), *each],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            text=True,
        )
        for each in args
    ]
    for one in running:
        assert one.stdout is not None and one.stdout.readline() == "ready\n"
    go.touch()
    said = [one.communicate()[0].strip() for one in running]
    assert [one.returncode for one in running] == [0] * len(running)
    return said


@pytest.mark.parametrize(
    ("verdict", "told", "left"),
    [("not private", WHAT_HAPPENED[BACK], 0), ("private", "the value stays off the page", 5)],
)
def test_two_answers_at_once_about_the_same_values(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, told: str, left: int
) -> None:
    five(root, monkeypatch)
    moss(root, " or ".join(VALUES), 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    said = together(
        tmp_path, one_answer, (str(root), "Moss", "not private"), (str(root), "Fern", verdict)
    )
    assert said == [f"True {WHAT_HAPPENED[BACK]}", f"True {told}"]
    assert [text_of(root, PAGE).count(value) for value in VALUES] == [1] * 5
    assert [value in text_of(root, FERN) for value in VALUES] == [not left] * 5
    assert pointed_to(root) - {card.stem for card in cards_of(root)} == set()
    compile_store(root, Model({}), monkeypatch)
    assert (len(cards_of(root)), len(pointed_to(root))) == (left, left)
    assert still_open(root) == []


def test_two_processes_that_write_one_record_lose_nothing(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_about(root, monkeypatch)
    (card,) = cards_of(root)
    pages = [" ".join(f"{at}{n:04d}" for n in range(20)) for at in ("aaaa", "cccc")]
    said = together(tmp_path, many_statuses, *((str(root), card.stem, each) for each in pages))
    assert said == ["done", "done"]
    with opened(root) as store:
        found = the_cards(store, root).card(card.stem)
    assert found is not None and set(found.pages) == {UID, *" ".join(pages).split()}


# --- one write between the read and the write of another process ---


def at_the_first_write(
    monkeypatch: pytest.MonkeyPatch, meanwhile: Callable[[], object]
) -> list[int]:
    """*meanwhile* runs once, after a card was read and before it is written."""
    real, left = Cards._change, [1]

    def change(self: Cards, *args: Any) -> bool:
        if left:
            left.pop()
            meanwhile()
        return real(self, *args)

    monkeypatch.setattr(Cards, "_change", change)
    return left


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_what_a_run_says_about_another_page_stays_on_the_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    asked = asked_about(root, monkeypatch)

    def run() -> None:
        moss(root, EMAIL, 1, "bbbb0002", "Fern")
        compile_store(root, Model({}), monkeypatch)

    left = at_the_first_write(monkeypatch, run)
    assert answer(root, asked, verdict).applied and left == []
    assert (EMAIL in text_of(root, PAGE)) is (verdict == "not private")
    assert EMAIL not in text_of(root, FERN) and len(cards_of(root)) == 1
    (fern,) = still_open(root)
    assert "Fern" in fern.question and answer(root, fern, "not private").applied
    assert EMAIL in text_of(root, FERN) and still_open(root) == []


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_what_the_owner_says_stays_when_a_run_writes_the_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    asked = asked_about(root, monkeypatch)
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    left = at_the_first_write(monkeypatch, lambda: answer(root, asked, verdict))
    compile_store(root, Model({}), monkeypatch)
    assert left == []
    compile_store(root, Model({}), monkeypatch)
    assert (EMAIL in text_of(root, PAGE)) is (verdict == "not private")
    assert EMAIL not in text_of(root, FERN) and len(cards_of(root)) == 1
    (fern,) = still_open(root)
    assert "Fern" in fern.question


def test_a_record_others_keep_writing_gets_no_twin(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_about(root, monkeypatch)
    monkeypatch.setattr(Cards, "_change", lambda self, *args: False)
    with opened(root) as store, pytest.raises(ConflictError):
        the_cards(store, root).put(EMAIL, page="bbbb0002", rule_field="emails", state="unsure")
    assert len(cards_of(root)) == 1


def test_a_merge_says_what_the_owner_said_when_a_run_writes_the_record(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_about(root, monkeypatch)
    (card,) = cards_of(root)
    real, left = Cards.carry, [1]
    with opened(root) as store:
        cards = the_cards(store, root)
        cards.set_statuses(card.stem, {UID: "put-back-said"})

        def carry(self: Cards, *args: Any) -> bool:
            done = real(self, *args)
            if left and done:
                left.pop()
                cards.advance(card.stem, "bbbb0003", "matched")
            return done

        monkeypatch.setattr(Cards, "carry", carry)
        assert carry_put_back(store, [UID], "bbbb0002", text_of(root, PAGE)) == 1
        found = cards.card(card.stem)
    assert found is not None and found.statuses == {
        UID: "put-back-said",
        "bbbb0002": "put-back-said",
        "bbbb0003": "matched",
    }


# --- a page that gets a pointer while an answer is carried out ---


def after(
    monkeypatch: pytest.MonkeyPatch, count: int, meanwhile: Callable[[list[str]], object]
) -> None:
    """*meanwhile* runs when *count* values are back, with the ids of their records."""
    real = privacy_questions.put_value_back
    back: list[str] = []

    def put(store: Any, cards: Any, record_id: str, **where: Any) -> str:
        outcome = real(store, cards, record_id, **where)
        back.append(record_id)
        if len(back) == count:
            meanwhile(back)
        return outcome

    monkeypatch.setattr(privacy_questions, "put_value_back", put)


@pytest.mark.parametrize("which", ["back-already", "not-yet"])
def test_a_page_that_gets_a_pointer_meanwhile_keeps_its_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """As a merge or a sync writes it: the page alone, and nothing on the card."""
    asked = five(root, monkeypatch)
    pointers = {m[1]: m[0] for m in POINTER.finditer(" ".join(text_of(root, PAGE).split()))}
    chosen: list[str] = []

    def copied(back: list[str]) -> None:
        chosen.append(back[0] if which == "back-already" else min(pointers.keys() - back))
        text = page("dddd0001", "company", "Oak", f"Ask {pointers[chosen[0]]}.")
        (root / "wiki" / OAK).write_text(text, encoding="utf-8")

    after(monkeypatch, 2, copied)
    assert answer(root, asked, "not private").message == WHAT_HAPPENED[BACK]
    assert [text_of(root, PAGE).count(value) for value in VALUES] == [1] * 5
    assert [card.stem for card in cards_of(root)] == chosen
    compile_store(root, Model({}), monkeypatch)
    (oak,) = still_open(root)
    assert "Oak" in oak.question and answer(root, oak, "not private").applied
    assert pointed_to(root) == set() and cards_of(root) == []


def test_a_page_written_while_the_pages_are_read_keeps_its_record(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    (card,) = cards_of(root)
    (pointer,) = [m[0] for m in POINTER.finditer(" ".join(text_of(root, PAGE).split()))]
    real, left = PointedTo._read, [1]

    def read(self: Any, at: Any) -> Any:
        found = real(self, at)
        if left:
            left.pop()
            text = page("dddd0001", "company", "Oak", f"Ask {pointer}.")
            (root / "wiki" / OAK).write_text(text, encoding="utf-8")
        return found

    monkeypatch.setattr(PointedTo, "_read", read)
    assert answer(root, asked, "not private").message == WHAT_HAPPENED[BACK]
    assert left == [] and pointed_to(root) == {card.stem} and cards_of(root) == [card]


def test_a_store_that_keeps_changing_keeps_its_records_until_the_next_run(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    real, count = PointedTo._listed, [0]

    def listed(self: Any) -> Any:
        count[0] += 1
        text = page("dddd0001", "company", "Oak", "word " * count[0])
        (root / "wiki" / OAK).write_text(text, encoding="utf-8")
        return real(self)

    with monkeypatch.context() as busy:
        busy.setattr(PointedTo, "_listed", listed)
        assert answer(root, asked, "not private").message == WHAT_HAPPENED[BACK]
    assert EMAIL in text_of(root, PAGE) and len(cards_of(root)) == 1
    compile_store(root, Model({}), monkeypatch)
    assert cards_of(root) == [] and still_open(root) == []


# --- something fails in the middle: each value is named as it is ---


@pytest.mark.parametrize("error", [OSError(28, "full"), ValueError("odd")], ids=["io", "odd"])
def test_a_value_that_fails_is_named_and_the_others_go_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    asked = five(root, monkeypatch)
    bad, real = cards_of(root)[2].stem, Cards.let_go

    def failing(self: Cards, step: Any, record_id: str, *args: Any, **kwargs: Any) -> None:
        if record_id == bad:
            raise error
        real(self, step, record_id, *args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(Cards, "let_go", failing)
        done = answer(root, asked, "not private")
    assert done.applied and done.message == (
        f"4 of 5 values: {WHAT_HAPPENED[BACK]}; 1 of 5 values: {WHAT_HAPPENED[BUSY]}"
    )
    assert pointed_to(root) == {bad} and [card.stem for card in cards_of(root)] == [bad]
    assert still_open(root) == []
    compile_store(root, Model({}), monkeypatch)
    assert pointed_to(root) == set() and cards_of(root) == []


def test_a_record_that_gets_unreadable_is_named(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = five(root, monkeypatch)
    kept: list[tuple[Path, str]] = []

    def damaged(back: list[str]) -> None:
        card = next(c for c in cards_of(root) if c.stem not in back)
        kept.append((card, card.read_text(encoding="utf-8")))
        card.write_text("broken", encoding="utf-8")

    after(monkeypatch, 1, damaged)
    done = answer(root, asked, "not private")
    assert done.message == (
        f"4 of 5 values: {WHAT_HAPPENED[BACK]}; 1 of 5 values: {WHAT_HAPPENED[NO_VALUE]}"
    )
    ((card, text),) = kept
    assert pointed_to(root) == {card.stem} and cards_of(root) == [card]
    card.write_text(text, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    assert pointed_to(root) == set() and cards_of(root) == []


def test_values_another_process_put_back_are_named_as_back(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = five(root, monkeypatch)
    after(monkeypatch, 1, lambda back: compile_store(root, Model({}), monkeypatch))
    assert answer(root, asked, "not private").message == WHAT_HAPPENED[BACK]
    assert [text_of(root, PAGE).count(value) for value in VALUES] == [1] * 5
    assert cards_of(root) == []


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("at", ["before", "journaled", "step:0", "step:1", "step:2"])
def test_a_kill_while_records_are_removed_leaves_none_for_good(
    root: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    asked = five(root, monkeypatch)
    remove, commit = Cards.remove, txn.Transaction.commit

    def killed(label: str) -> None:
        if label == at:
            raise _Killed

    def commit_killed(step: txn.Transaction) -> txn.Result:
        step._on_step = killed
        return commit(step)

    def remove_killed(self: Cards, record_ids: list[str]) -> None:
        killed("before")
        with monkeypatch.context() as inner:
            inner.setattr(txn.Transaction, "commit", commit_killed)
            remove(self, record_ids)

    with monkeypatch.context() as patched:
        patched.setattr(Cards, "remove", remove_killed)
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    assert [text_of(root, PAGE).count(value) for value in VALUES] == [1] * 5
    compile_store(root, Model({}), monkeypatch)
    assert cards_of(root) == []
    (again,) = still_open(root)  # nobody could say that it was answered
    assert answer(root, again, "not private").applied and still_open(root) == []
    with opened(root) as store:
        assert set(open_counts(store, load_config(root)).values()) == {0}
        assert the_cards(store, root).any()  # the index says that they were there


def test_private_after_a_kill_counts_for_the_value_of_the_question(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer `not private` was carried out, and nobody could write that it was. Another
    value the owner let stay on the page stays."""
    other = "info@mossreed.example.com"
    moss(root, f"{EMAIL} or {other}")
    compile_store(root, Model({}), monkeypatch)
    first, second = questions(root)
    assert answer(root, first, "not private").applied

    def killed(self: Cards, record_ids: list[str]) -> None:
        raise _Killed

    with monkeypatch.context() as patched:
        patched.setattr(Cards, "remove", killed)
        with pytest.raises(_Killed):
            answer(root, second, "not private")
    compile_store(root, Model({}), monkeypatch)
    before = text_of(root, PAGE)
    assert EMAIL in before and other in before and cards_of(root) == []
    (again,) = still_open(root)
    done = answer(root, again, "private")
    assert done.applied and f"`athenaeum privacy settle {UID}` takes it off now" in done.message
    assert text_of(root, PAGE) == before and still_open(root) == []

    def no_model(**params: Any) -> Any:
        raise AssertionError("a person has decided")

    from types import SimpleNamespace

    from athenaeum import provider
    from athenaeum.cli import main

    client = SimpleNamespace(messages=SimpleNamespace(create=no_model))
    monkeypatch.setattr(provider, "build_llm_client", lambda *args, **kwargs: client)
    assert main(["privacy", "settle", UID, "--path", str(root)]) == 0
    now = text_of(root, PAGE)
    assert (EMAIL in now) + (other in now) == 1 and len(pointed_to(root)) == 1


def test_private_after_a_kill_about_several_values_claims_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = five(root, monkeypatch)

    def killed(self: Cards, record_ids: list[str]) -> None:
        raise _Killed

    with monkeypatch.context() as patched:
        patched.setattr(Cards, "remove", killed)
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    (again,) = still_open(root)
    done = answer(root, again, "private")
    assert done.applied and privacy_questions.STANDS_THERE in done.message
    assert VALUES[0] in text_of(root, PAGE) and still_open(root) == []


def test_private_after_a_kill_when_the_value_is_not_there_any_more(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)

    def killed(self: Cards, record_ids: list[str]) -> None:
        raise _Killed

    with monkeypatch.context() as patched:
        patched.setattr(Cards, "remove", killed)
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    path = root / "wiki" / PAGE
    path.write_text(text_of(root, PAGE).replace(EMAIL, "gone"), encoding="utf-8")
    (again,) = still_open(root)
    assert answer(root, again, "private").message == "it was settled before"


def test_a_value_taken_out_by_hand_is_told_once_and_goes_back_with_its_pointer(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    asked = asked_about(root, monkeypatch)
    before = text_of(root, PAGE)
    path = root / "wiki" / PAGE
    path.write_text(page(UID, "company", "Moss", "Nothing here."), encoding="utf-8")
    assert "pointer is on no page" in answer(root, asked, "not private").message
    told = []
    for _ in range(3):
        caplog.clear()
        compile_store(root, Model({}), monkeypatch)
        told.append(caplog.text.count("somebody took it out"))
    assert told == [1, 0, 0] and EMAIL not in caplog.text and len(cards_of(root)) == 1
    with opened(root) as store:
        assert set(open_counts(store, load_config(root)).values()) == {0}
    path.write_text(before, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL in text_of(root, PAGE) and cards_of(root) == []


def test_a_value_cut_out_and_pasted_on_another_page_later_gets_its_question(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    body = text_of(root, PAGE).partition("Write to")[2]
    path = root / "wiki" / PAGE
    path.write_text(page(UID, "company", "Moss", "Nothing here."), encoding="utf-8")
    assert answer(root, asked, "not private").applied
    compile_store(root, Model({}), monkeypatch)
    assert still_open(root) == []
    text = page("bbbb0002", "company", "Fern", f"Write to{body}")
    (root / "wiki" / FERN).write_text(text, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    (fern,) = still_open(root)
    assert "Fern" in fern.question and answer(root, fern, "not private").applied
    assert EMAIL in text_of(root, FERN) and cards_of(root) == []


def test_a_pointer_that_was_cut_short_is_told_once(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    asked = asked_about(root, monkeypatch)
    (pointer,) = [m[0] for m in POINTER.finditer(" ".join(text_of(root, PAGE).split()))]
    text = page("dddd0001", "company", "Oak", f"Ask {pointer[:75]}")
    (root / "wiki" / OAK).write_text(text, encoding="utf-8")
    assert answer(root, asked, "not private").message == WHAT_HAPPENED[BACK]
    assert caplog.text.count("cut short") == 1 and len(cards_of(root)) == 1
    caplog.clear()
    compile_store(root, Model({}), monkeypatch)
    assert "cut short" not in caplog.text and still_open(root) == []
    with opened(root) as store:
        assert set(open_counts(store, load_config(root)).values()) == {0}


def test_a_record_damaged_between_reading_and_writing_is_as_one_that_cannot_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_about(root, monkeypatch)
    (card,) = cards_of(root)
    left = at_the_first_write(monkeypatch, lambda: card.write_bytes(b"---\nrecord_id: \xff\n"))
    with opened(root) as store:
        assert the_cards(store, root).advance(card.stem, "bbbb0002", "matched") is False
    assert left == [] and card.read_bytes() == b"---\nrecord_id: \xff\n"
