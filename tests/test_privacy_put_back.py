# SPDX-License-Identifier: Apache-2.0
"""A value the owner calls not private goes back where its pointer stands (athenaeum#4001).
Every person, organisation and address here is invented."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import privacy_questions
from athenaeum.cli import main
from athenaeum.privacy_questions import awaiting_put_back, open_counts, put_back
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import (
    BACK,
    Cards,
    append_clears,
    load_config,
    read_clears,
    restore_value,
    stored_key,
    txn,
)
from athenaeum.storage.backends import files as files_backend
from tests.privacy_support import (
    COMPANY_PAGE,
    MAPPED,
    PERSON_PAGE,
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
from tests.test_privacy_questions import (
    EMAIL,
    HISTORY,
    NUMBER,
    PAGE,
    STREET,
    TRANSPORTS,
    UID,
    UNMAPPED,
    VALUES,
    Terminal,
    answer,
    merged,
    moss,
    questions,
    with_field,
)

pytestmark = pytest.mark.usefixtures("no_wait")
FERN = "bbbb0002-fern.md"


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return seed(tmp_path / "k", MAPPED)


def cards_of(root: Path) -> list[Path]:
    return sorted(root.rglob("sensitivity/contact-details/*.md"))


def copies(root: Path, value: str) -> set[str]:
    """The objects with *value*: not the notes it came from, nor what an undo is made from."""
    return {
        name
        for name in files_holding(root, value)
        if not name.startswith(("raw/", ".git/")) and "/.athenaeum" not in f"/{name}"
    }


def asked_about(root: Path, monkeypatch: pytest.MonkeyPatch, value: str = EMAIL) -> Any:
    """A page with a pointer to *value*, and its question."""
    moss(root, value)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    return asked


# --- the value goes back, once, and the card goes ---


@TRANSPORTS
@VALUES
def test_a_value_goes_back_exactly_where_its_pointer_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: str
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    moss(root, value)
    model = Model({})
    compile_store(root, model, monkeypatch, batch=batch)
    withheld = text_of(root, PAGE)
    pointer = withheld[withheld.index("[sensitive:") : withheld.index("resolve]") + 8]
    (asked,) = questions(root)
    done = answer(root, asked, "not private")
    assert done.applied and "back on the page" in done.message and value not in done.message
    assert text_of(root, PAGE) == withheld.replace(pointer, value)
    assert copies(root, value) == {f"wiki/{PAGE}"} and cards_of(root) == []
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
    # The same note again: the value stays, and nobody is asked.
    moss(root, value, 1)
    compile_store(root, model, monkeypatch, batch=batch)
    assert value in text_of(root, PAGE) and "[sensitive:" not in text_of(root, PAGE)
    assert len(model.asked) == 1 and not [q for q in questions(root) if not q.answered]


@pytest.mark.parametrize("config", [UNMAPPED, HISTORY], ids=["unmapped", "history"])
def test_it_works_in_a_store_without_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", config)
    asked = asked_about(root, monkeypatch)
    assert answer(root, asked, "not private").applied
    assert copies(root, EMAIL) == {f"wiki/{PAGE}"}


@TRANSPORTS
def test_a_value_a_merge_brought_goes_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = merged(EMAIL, "Ada Quill")
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert text_of(root, PERSON_PAGE).count(EMAIL) == 1 and cards_of(root) == []


def test_an_address_withheld_by_an_earlier_version_comes_back(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card of athenaeum#3999 has one state for all its pages and no question."""
    asked_about(root, monkeypatch, STREET)
    (card,) = cards_of(root)
    text = card.read_text(encoding="utf-8")
    kept = [line for line in text.splitlines() if not line.startswith(("on:", f"  {UID}: "))]
    card.write_text("\n".join(kept) + "\n", encoding="utf-8")
    assert "state: unsure" in text and "asked:" not in card.read_text(encoding="utf-8")
    (root / "wiki" / "_pending_questions.md").unlink()
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert STREET in text_of(root, PAGE) and copies(root, STREET) == {f"wiki/{PAGE}"}


# --- a later note after the record is gone ---


@TRANSPORTS
@pytest.mark.parametrize("config", [MAPPED, UNMAPPED, HISTORY], ids=["mapped", "un", "history"])
@pytest.mark.parametrize("says", ["clear", "match", "unsure"])
def test_a_later_note_with_the_same_value_for_another_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    says: str,
    batch: bool,
) -> None:
    root = seed(tmp_path / "k", config)
    asked = asked_about(root, monkeypatch)
    assert answer(root, asked, "not private").applied and cards_of(root) == []
    caplog.clear()
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    model = Model({EMAIL: says} if says != "unsure" else {})
    for _ in range(2):
        assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert "cannot be used" not in caplog.text and "was not written" not in caplog.text
    assert EMAIL not in text_of(root, FERN) and EMAIL in text_of(root, PAGE)
    assert len(cards_of(root)) == 1
    assert len([q for q in questions(root) if not q.answered]) == int(says != "match")


@pytest.mark.parametrize("lost", ["missing", "damaged"])
def test_a_record_that_is_lost_still_holds_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """Nobody knows what it said, so the value is kept off another page as any other is."""
    asked = asked_about(root, monkeypatch)
    moss(root, STREET, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    assert answer(root, asked, "not private").applied
    (card,) = cards_of(root)
    if lost == "missing":
        card.unlink()
    else:
        card.write_text("---\n", encoding="utf-8")
    moss(root, STREET, 2, "bbbb0003", "Bryn")
    compile_store(root, Model({STREET: "clear"}), monkeypatch)
    bryn = root / "wiki" / "bbbb0003-bryn.md"
    assert bryn.exists() and STREET not in bryn.read_text(encoding="utf-8")


def test_a_record_that_came_back_counts_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As from a backup: the file is there, whatever the index says."""
    asked = asked_about(root, monkeypatch)
    (card,) = cards_of(root)
    text = card.read_text(encoding="utf-8")
    assert answer(root, asked, "not private").applied and cards_of(root) == []
    card.write_text(text, encoding="utf-8")
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, Model({EMAIL: "match"}), monkeypatch)
    assert cards_of(root) == [card] and card.stem in text_of(root, FERN)


# --- a frontmatter field ---


@pytest.mark.parametrize(
    "value",
    [NUMBER, ["ext. 4", NUMBER], 4155550134, {"desk": {"line": NUMBER}, "hours": [9, True]}],
    ids=["text", "list", "number", "nested"],
)
def test_a_field_goes_back_as_it_was(
    root: Path, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    from athenaeum.models import parse_frontmatter

    with_field(root, value)
    compile_store(root, Model({}), monkeypatch)
    before, body = parse_frontmatter(text_of(root, PAGE))
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    after, same = parse_frontmatter(text_of(root, PAGE))
    assert after == {**before, "door_line": value} and same == body and cards_of(root) == []


def test_the_items_of_a_list_go_back_among_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.models import parse_frontmatter

    upsert = {"company": {"sections": ["Notes"], "union_keys": ["door_line"]}}
    there = page(UID, "company", "Moss").replace("---\n\n", "door_line:\n- ext. 1\n---\n\n", 1)
    config = {**MAPPED, "librarian": {"structured_upsert": upsert}}
    root = seed(tmp_path / "u", config, pages={PAGE: there})
    with_field(root, ["ext. 4", NUMBER], body="## Notes\n\n- A line.")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert parse_frontmatter(text_of(root, PAGE))[0]["door_line"] == ["ext. 1", "ext. 4", NUMBER]


@pytest.mark.parametrize("place", ["body", "longer-field"])
def test_a_field_whose_pointer_was_moved_into_text_goes_back_there(
    root: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    from athenaeum.models import parse_frontmatter, render_frontmatter

    with_field(root, NUMBER)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    path = root / "wiki" / PAGE
    meta, body = parse_frontmatter(text_of(root, PAGE))
    words = "Ring twice at the side door in the yard behind the press, and ask for the line "
    text = words + meta.pop("door_line")
    moved = {"body": (meta, f"{body}\n{text}\n"), "longer-field": ({**meta, "note": text}, body)}
    path.write_text(render_frontmatter(moved[place][0]) + moved[place][1], encoding="utf-8")
    assert "is back on the page" in answer(root, asked, "not private").message
    meta, body = parse_frontmatter(text_of(root, PAGE))
    assert words + NUMBER in {"body": body, "longer-field": meta.get("note")}[place]
    assert cards_of(root) == []


def test_a_value_in_a_folded_field_is_seen_when_the_page_was_saved_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page is written, then saved with another line before it is read again."""
    from athenaeum.models import parse_frontmatter

    text = f"The yard gate is the one behind the press, on the left, at {STREET}"
    with_field(root, text, field="site_note")
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    real, left = restore_value.is_back, [1]

    def saved_first(*args: Any, **kwargs: Any) -> bool:
        if left:
            left.pop()
            _edited(root)
        return real(*args, **kwargs)

    monkeypatch.setattr(restore_value, "is_back", saved_first)
    assert "is back on the page" in answer(root, asked, "not private").message and left == []
    assert STREET not in text_of(root, PAGE).partition("# Moss")[0]  # folded over two lines
    assert parse_frontmatter(text_of(root, PAGE))[0]["site_note"] == text
    assert cards_of(root) == []


# --- several pages ---


def test_the_same_value_stays_withheld_on_another_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    first, second = sorted(questions(root), key=lambda q: "Fern" in q.question)
    (card,) = cards_of(root)  # stored once, and both pages read it
    assert card.stem in text_of(root, PAGE) and card.stem in text_of(root, FERN)
    assert answer(root, first, "not private").applied
    assert EMAIL in text_of(root, PAGE) and EMAIL not in text_of(root, FERN)
    assert cards_of(root) == [card] and card.stem in text_of(root, FERN)
    assert answer(root, second, "not private").applied
    assert EMAIL in text_of(root, FERN) and cards_of(root) == []


def test_a_card_stays_while_other_text_has_its_pointer(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page nobody asked about, or a question whose text may go to a page later."""
    asked = asked_about(root, monkeypatch)
    pointer = text_of(root, PAGE).partition("Write to ")[2].partition(" on week")[0]
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(f"# Pending merges\n\n{pointer}\n", encoding="utf-8")
    assert answer(root, asked, "not private").applied
    assert EMAIL in text_of(root, PAGE) and len(cards_of(root)) == 1


def test_a_contact_record_that_has_the_value_is_left_as_it_is(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is somebody's own entry; the owner spoke about the other page only."""
    model = merged(EMAIL, "Ada Quill")
    model.verdicts[EMAIL] = "match"
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, model, monkeypatch)
    records = {f: (root / f).read_bytes() for f in copies(root, EMAIL)}
    assert len(records) == 1 and "sensitivity" not in next(iter(records))
    moss(root, EMAIL, 1)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert EMAIL in text_of(root, PAGE) and EMAIL not in text_of(root, PERSON_PAGE)
    assert {f: (root / f).read_bytes() for f in records} == records
    assert len(cards_of(root)) == 1


# --- what happened to the page meanwhile ---


def _renamed(root: Path) -> str:
    (root / "wiki" / PAGE).rename(root / "wiki" / f"{UID}-moss-and-sons.md")
    return f"{UID}-moss-and-sons.md"


def _edited(root: Path) -> str:
    path = root / "wiki" / PAGE
    path.write_text(path.read_text(encoding="utf-8") + "\nA new line.\n", encoding="utf-8")
    return PAGE


@pytest.mark.parametrize("change", [_renamed, _edited])
def test_a_changed_page_gets_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], str]
) -> None:
    asked = asked_about(root, monkeypatch)
    name = change(root)
    before = text_of(root, name)
    assert answer(root, asked, "not private").applied
    assert EMAIL in text_of(root, name) and cards_of(root) == []
    assert len(text_of(root, name).splitlines()) == len(before.splitlines())


@pytest.mark.parametrize("gone", ["page", "pointer"])
def test_a_value_with_no_place_to_go_stays_in_its_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    asked = asked_about(root, monkeypatch)
    path = root / "wiki" / PAGE
    before = path.read_text(encoding="utf-8")
    if gone == "page":
        path.unlink()
    else:
        path.write_text(page(UID, "company", "Moss"), encoding="utf-8")
    done = answer(root, asked, "not private")
    if gone == "page":  # its name was in the question and nobody can check it now
        assert done.error_code == "stale"
        done = answer(root, questions(root)[0], "not private")
    assert done.applied and "pointer is on no page" in done.message
    assert len(cards_of(root)) == 1 and copies(root, EMAIL) == {
        str(cards_of(root)[0].relative_to(root))
    }
    # The page comes back, as from an undo: so does the value.
    path.write_text(before, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL in text_of(root, PAGE) and cards_of(root) == []


def test_a_value_somebody_wrote_there_already_only_lets_the_record_go(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    text = page(UID, "company", "Moss", f"Reach them at {EMAIL}.")
    (root / "wiki" / PAGE).write_text(text, encoding="utf-8")
    assert answer(root, asked, "not private").applied
    assert text_of(root, PAGE) == text and cards_of(root) == []


@pytest.mark.parametrize(
    ("value", "other"),
    [
        (EMAIL, f"front{EMAIL}"),
        (EMAIL, f"{EMAIL}.au"),
        (EMAIL, f"front-{EMAIL}"),
        (STREET, f"1{STREET}"),
        (STREET, f"{STREET}s"),
    ],
)
def test_another_value_that_has_this_one_in_it_is_not_this_one(
    root: Path, monkeypatch: pytest.MonkeyPatch, value: str, other: str
) -> None:
    asked = asked_about(root, monkeypatch, value)
    text = page(UID, "company", "Moss", f"Reach them at {other}.")
    (root / "wiki" / PAGE).write_text(text, encoding="utf-8")
    done = answer(root, asked, "not private")
    assert done.applied and "back on the page" not in done.message
    assert text_of(root, PAGE) == text and len(cards_of(root)) == 1


@pytest.mark.parametrize(
    ("text", "there"),
    [
        ("Call +1 415 555 0134 77 now.", False),
        ("Call 22 415 555 0134 now.", False),
        ("Call 415 555 0134-12 now.", False),
        ("Call 415 555 0134, or 415 555 0199.", True),
        ("1. 415 555 0134", True),
        ("Since 2024: (415 555 0134).", True),
    ],
)
def test_a_number_is_there_only_as_a_whole(
    root: Path, monkeypatch: pytest.MonkeyPatch, text: str, there: bool
) -> None:
    asked = asked_about(root, monkeypatch, "415 555 0134")
    (root / "wiki" / PAGE).write_text(page(UID, "company", "Moss", text), encoding="utf-8")
    done = answer(root, asked, "not private")
    assert done.applied and ("back on the page" in done.message) is there
    assert len(cards_of(root)) == int(not there)


def test_a_record_that_cannot_be_read_once_is_read_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    real, armed, failed = Cards.value_of, [False], [0]

    def flaky(self: Cards, record_id: str) -> str | None:
        if armed[0] and not failed[0]:
            failed[0] += 1
            raise OSError(5, "Input/output error")
        return real(self, record_id)

    put = privacy_questions.put_value_back

    def arming(*args: Any, **kwargs: Any) -> str:
        armed[0] = True
        return put(*args, **kwargs)

    monkeypatch.setattr(Cards, "value_of", flaky)
    monkeypatch.setattr(privacy_questions, "put_value_back", arming)
    assert "is back on the page" in answer(root, asked, "not private").message
    assert failed == [1] and EMAIL in text_of(root, PAGE) and cards_of(root) == []


def _answered_but_busy(root: Path, monkeypatch: pytest.MonkeyPatch, value: str = EMAIL) -> None:
    """The owner said it, and the value could not go back yet."""
    asked = asked_about(root, monkeypatch, value)
    with monkeypatch.context() as busy:
        busy.setattr(privacy_questions, "put_value_back", lambda *a, **k: restore_value.BUSY)
        assert answer(root, asked, "not private").applied


def _moved_by_hand(root: Path, name: str = COMPANY_PAGE) -> None:
    old = root / "wiki" / PAGE
    text = old.read_text(encoding="utf-8").partition("Write to")[2]
    old.unlink()
    other = root / "wiki" / name
    other.write_text(other.read_text(encoding="utf-8") + "\nWrite to" + text)


@pytest.mark.parametrize("row", [True, False], ids=["with-a-synced-row", "without"])
def test_a_pointer_moved_by_hand_is_a_question_on_its_new_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, row: bool
) -> None:
    """A row in the clears ledger that says so of the new page changes nothing."""
    from athenaeum.storage.clears import carry_clears

    _answered_but_busy(root, monkeypatch)
    _moved_by_hand(root)
    if row:
        with opened(root) as store:
            assert carry_clears(store, [UID], "aaaa0002") == 1
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL not in text_of(root, COMPANY_PAGE) and len(cards_of(root)) == 1
    (asked,) = [q for q in questions(root) if not q.answered]
    assert "Larkspur Press" in asked.question
    assert answer(root, asked, "not private").applied
    assert EMAIL in text_of(root, COMPANY_PAGE) and cards_of(root) == []


def test_an_answer_for_a_page_that_is_gone_is_not_for_another_one(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    text = text_of(root, PAGE).partition("Write to")[2]
    (root / "wiki" / PAGE).unlink()
    assert answer(root, asked, "not private").error_code == "stale"
    (asked,) = questions(root)  # without the page's name, which nobody can check now
    assert "no page any more" in answer(root, asked, "not private").message
    row = ledger_rows(root)[-1]
    company = root / "wiki" / COMPANY_PAGE
    company.write_text(company.read_text(encoding="utf-8") + "\nWrite to" + text)
    ledger = root / "wiki" / "_privacy_clears.jsonl"
    synced = json.dumps({**row, "page": "aaaa0002"}) + "\n"
    ledger.write_text(ledger.read_text(encoding="utf-8") + synced, encoding="utf-8")
    with opened(root) as store:
        assert BACK not in put_back(store, load_config(root)).values()
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL not in text_of(root, COMPANY_PAGE)
    assert len([q for q in questions(root) if not q.answered]) == 1


@pytest.mark.parametrize("private_on_the_other", [False, True])
def test_a_merge_takes_what_the_owner_said_along(
    root: Path, monkeypatch: pytest.MonkeyPatch, private_on_the_other: bool
) -> None:
    """The merge says so on the private record itself (its callers are in
    ``test_privacy_clears_carry``). What was private on either page stays private."""
    from athenaeum.storage import carry_clears, carry_put_back

    if private_on_the_other:
        moss(root, EMAIL, 1, "bbbb0002", "Fern")
    else:
        (root / "wiki" / FERN).write_text(page("bbbb0002", "company", "Fern"), encoding="utf-8")
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    by_page = {("Fern" if "Fern" in q.question else "Moss"): q for q in questions(root)}
    if private_on_the_other:
        assert answer(root, by_page["Fern"], "private").applied
    with monkeypatch.context() as busy:
        busy.setattr(privacy_questions, "put_value_back", lambda *a, **k: restore_value.BUSY)
        assert answer(root, by_page["Moss"], "not private").applied
    with opened(root) as store:
        carry_clears(store, [UID], "bbbb0002")
        _moved_by_hand(root, FERN)
        told = carry_put_back(store, [UID], "bbbb0002", text_of(root, FERN))
        assert told == int(not private_on_the_other)
    compile_store(root, Model({}), monkeypatch)
    assert (EMAIL in text_of(root, FERN)) is not private_on_the_other
    assert (cards_of(root) == []) is not private_on_the_other
    assert [q for q in questions(root) if not q.answered] == []


# --- a process that is killed, a page that changes, a write that fails ---


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("shared", [False, True], ids=["one-page", "two-pages"])
@pytest.mark.parametrize("at", ["journaled", "step:0", "step:1"])
def test_a_kill_leaves_one_copy_after_the_store_is_opened_again(
    root: Path, monkeypatch: pytest.MonkeyPatch, at: str, shared: bool
) -> None:
    asked = asked_about(root, monkeypatch)
    if shared:
        moss(root, EMAIL, 1, "bbbb0002", "Fern")
        compile_store(root, Model({}), monkeypatch)
    real = privacy_questions.put_value_back

    def killed(label: str) -> None:
        if label == at:
            raise _Killed

    with monkeypatch.context() as patched:
        patched.setattr(
            privacy_questions, "put_value_back", lambda *a, **k: real(*a, **k, on_step=killed)
        )
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    with opened(root) as store:
        store.lease(txn.TXN_LEASE).release()  # as whoever writes next
        (root / "wiki" / "_index.md").exists()
    pages = [text_of(root, PAGE)] + ([text_of(root, FERN)] if shared else [])
    assert EMAIL in pages[0] and all(EMAIL not in text for text in pages[1:])
    assert len(cards_of(root)) == 1  # it goes in a step of its own
    compile_store(root, Model({}), monkeypatch)  # nothing is done a second time
    assert text_of(root, PAGE).count(EMAIL) == 1 and len(cards_of(root)) == int(shared)
    with opened(root) as store:
        assert open_counts(store, load_config(root))["put_back"] == 0


def _deleted(root: Path) -> str:
    (root / "wiki" / PAGE).unlink()
    return PAGE


def _put_back_with(monkeypatch: pytest.MonkeyPatch, on_step: Callable[[str], None]) -> None:
    real = privacy_questions.put_value_back
    monkeypatch.setattr(
        privacy_questions, "put_value_back", lambda *a, **k: real(*a, **k, on_step=on_step)
    )


@pytest.mark.parametrize("change", [_edited, _renamed, _deleted])
@pytest.mark.parametrize("at", ["journaled", "step:0", "step:1"])
def test_a_page_that_changes_before_an_unfinished_write_is_replayed_loses_nothing(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    at: str,
    change: Callable[[Path], str],
) -> None:
    """The replay leaves a changed page alone, so it must leave the record alone as well."""
    asked = asked_about(root, monkeypatch)

    def killed(label: str) -> None:
        if label == at:
            raise _Killed

    with monkeypatch.context() as patched:
        _put_back_with(patched, killed)
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    name = change(root)
    with opened(root) as store:
        store.lease(txn.TXN_LEASE).release()
    assert copies(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    if change is not _deleted:
        assert text_of(root, name).count(EMAIL) == 1 and cards_of(root) == []
        assert "[sensitive:" not in text_of(root, name)
        assert ("A new line." in text_of(root, name)) is (change is _edited)
    else:  # after the last step it was back on the page, and went with it
        left = int(at != "step:1")
        assert (len(cards_of(root)), len(copies(root, EMAIL))) == (left, left)


def test_a_shared_record_keeps_what_it_says_when_its_page_changed_before_a_replay(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    moss(root, EMAIL, 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)

    def killed(label: str) -> None:
        raise _Killed

    with monkeypatch.context() as patched:
        _put_back_with(patched, killed)
        with pytest.raises(_Killed):
            answer(root, asked, "not private")
    _edited(root)
    with opened(root) as store:
        store.lease(txn.TXN_LEASE).release()
        assert open_counts(store, load_config(root))["put_back"] == 1
    assert EMAIL not in text_of(root, PAGE)
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL in text_of(root, PAGE) and "A new line." in text_of(root, PAGE)
    assert EMAIL not in text_of(root, FERN) and len(cards_of(root)) == 1


@pytest.mark.parametrize("change", [_edited, _renamed, _deleted])
def test_a_page_saved_in_an_editor_while_the_value_goes_back_loses_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], str]
) -> None:
    asked = asked_about(root, monkeypatch)
    names: list[str] = []

    def saved(label: str) -> None:
        if label == "journaled" and not names:
            names.append(change(root))

    with monkeypatch.context() as patched:
        _put_back_with(patched, saved)
        done = answer(root, asked, "not private")
    assert done.applied and len(copies(root, EMAIL)) == 1
    on_page = change is not _deleted and EMAIL in text_of(root, names[0])
    assert ("is back on the page" in done.message) is on_page
    compile_store(root, Model({}), monkeypatch)
    assert len(copies(root, EMAIL)) == 1 and (cards_of(root) == []) is (change is not _deleted)


def test_back_is_said_only_when_the_page_has_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record went while the first try failed, and the value is not on the page."""
    asked = asked_about(root, monkeypatch)

    def gone(*args: Any, **kwargs: Any) -> Any:
        for card in cards_of(root):
            card.unlink()
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(txn.Transaction, "commit", gone)
    done = answer(root, asked, "not private")
    assert done.applied and "back on the page" not in done.message


def test_a_page_that_changes_at_the_last_moment_loses_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)
    real, left = Cards.let_go, [1]

    def edited_first(*args: Any, **kwargs: Any) -> None:
        if left[0]:
            left[0] -= 1
            _edited(root)
        real(*args, **kwargs)

    monkeypatch.setattr(Cards, "let_go", edited_first)
    assert "back on the page" in answer(root, asked, "not private").message
    assert "A new line." in text_of(root, PAGE) and EMAIL in text_of(root, PAGE)
    assert cards_of(root) == []


def test_what_could_not_be_written_goes_back_in_the_next_run(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    asked = asked_about(root, monkeypatch)

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(txn.Transaction, "commit", failing)
        done = answer(root, asked, "not private")
    assert done.applied and "the next run" in done.message
    assert EMAIL not in text_of(root, PAGE) and len(cards_of(root)) == 1
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL in text_of(root, PAGE) and cards_of(root) == []
    assert EMAIL not in caplog.text


# --- only a person's word ---


def _waiting(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[list[dict[str, Any]], str]:
    """The answers that wait, as ``privacy holds`` lists them, and its text."""
    capsys.readouterr()
    assert main(["privacy", "holds", "--json", "--path", str(root)]) == 0
    listed = json.loads(capsys.readouterr().out)["answers_waiting"]
    assert main(["privacy", "holds", "--path", str(root)]) == 0
    text = capsys.readouterr().out
    assert EMAIL not in text and EMAIL not in json.dumps(listed)
    return listed, text


def test_holds_lists_each_answer_that_waits(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _waiting(root, capsys)[0] == []
    _answered_but_busy(root, monkeypatch)
    row = {"page": UID, "rule": "contact-details", "values": 1, "pointer": True}
    listed, text = _waiting(root, capsys)
    assert listed == [row] and "the next run puts it back" in text
    path = root / "wiki" / PAGE
    path.rename(root / "away.md")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    listed, text = _waiting(root, capsys)
    assert listed == [row | {"pointer": False}] and "the page is gone" in text
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    compile_store(root, Model({}), monkeypatch)
    assert len(_waiting(root, capsys)[0]) == 1 and len(cards_of(root)) == 1
    (root / "away.md").rename(path)
    compile_store(root, Model({}), monkeypatch)
    assert _waiting(root, capsys)[0] == [] and EMAIL in text_of(root, PAGE)


def test_an_answer_the_ledger_has_not_any_more_is_asked_for_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither back nor asked about would hide the value for good."""
    _answered_but_busy(root, monkeypatch)
    (root / "wiki" / "_privacy_clears.jsonl").unlink()
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL not in text_of(root, PAGE)
    (asked,) = [q for q in questions(root) if not q.answered]
    assert answer(root, asked, "not private").applied and EMAIL in text_of(root, PAGE)


def test_one_answer_reads_the_pages_once(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = [f"d{n}@mossreed.example.com" for n in range(10)]
    moss(root, " or ".join(values))
    moss(root, values[0], 1, "bbbb0002", "Fern")
    compile_store(root, Model({}), monkeypatch)
    asked = next(q for q in questions(root) if "Moss" in q.question)
    real, reads = restore_value.PointedTo._read, []

    def counted(self: Any, at: Any) -> Any:
        reads.append(at)
        return real(self, at)

    monkeypatch.setattr(restore_value.PointedTo, "_read", counted)
    # A file written just now is listed by its content, an older one by its stat, and one
    # that gets older while it is read looks changed and is read again. All by content here,
    # so that only a page that really changed is read twice, however slow the machine is.
    monkeypatch.setattr(files_backend, "RACY_WINDOW_NS", 10**18)
    assert answer(root, asked, "not private").applied
    assert all(value in text_of(root, PAGE) for value in values)
    assert reads and len(set(reads)) == len(reads)
    (left,) = cards_of(root)  # that of the value the other page still points to
    assert left.stem in text_of(root, FERN)


def test_a_value_withheld_elsewhere_while_the_pages_are_read_keeps_its_record(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process puts it on the card first, and then writes its page."""
    asked = asked_about(root, monkeypatch)
    real, left = restore_value.PointedTo.by_card, [1]

    def withheld_after(self: Any) -> Any:
        found = real(self)
        left.pop()
        with opened(root) as store:
            config = load_config(root)
            rule = next(iter(active_rules(config)))
            cards = Cards(store, config, rule, stored_key(store, config), field=None)
            cards.put(EMAIL, page="bbbb0002", rule_field="emails", state="unsure")
        return found

    monkeypatch.setattr(restore_value.PointedTo, "by_card", withheld_after)
    assert "back on the page" in answer(root, asked, "not private").message
    assert left == [] and EMAIL in text_of(root, PAGE)
    (card,) = cards_of(root)
    text = card.read_text(encoding="utf-8")
    assert "bbbb0002" in text and UID not in text and EMAIL in text


@pytest.mark.parametrize("reverse", [False, True])
def test_a_value_with_a_pointer_in_it_and_that_pointers_value_go_back_together(
    root: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    """No record is left behind, whichever goes first."""
    _answered_but_busy(root, monkeypatch)
    text = text_of(root, PAGE)
    pointer = text.partition("Write to ")[2].partition(" on week")[0]
    said = "put-back-said"
    with opened(root) as store:
        config = load_config(root)
        rule = next(iter(active_rules(config)))
        cards = Cards(store, config, rule, stored_key(store, config), field=None)
        whole = cards.put(
            f"Write to {pointer}", page=UID, rule_field="contact_details", state="unsure"
        )
        cards.set_statuses(whole.record_id, {UID: said})
        path = root / "wiki" / PAGE
        path.write_text(text.replace(f"Write to {pointer}", whole.pointer), encoding="utf-8")
        (row,) = read_clears(store)
        key = stored_key(store, config).of(f"Write to {pointer}")
        append_clears(store, [dataclasses.replace(row, key=key)])
        if reverse:
            real = Cards.with_open_ones
            monkeypatch.setattr(Cards, "with_open_ones", lambda self: list(real(self))[::-1])
        for _ in range(2):
            put_back(store, config)
    assert f"Write to {EMAIL} on" in text_of(root, PAGE) and cards_of(root) == []


def test_a_question_that_stayed_open_after_the_value_went_back_can_be_closed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As after a kill between the two: the record is gone, and the answer is given again."""
    from athenaeum.privacy_questions import settle_question

    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    for _ in range(2):
        with opened(root) as store:
            done = settle_question(store, load_config(root), asked, "not private")
        assert done[0] == "applied" and EMAIL in text_of(root, PAGE)


def test_a_ledger_row_alone_puts_nothing_back(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A synced row, copied from the page the owner answered for: for a page with a question,
    and for one whose value still waits for a model."""
    moss(root, EMAIL)
    moss(root, EMAIL, 1, "bbbb0003", "Bryn")
    compile_store(root, Model({}), monkeypatch)
    asked = next(q for q in questions(root) if "Moss" in q.question)
    moss(root, EMAIL, 2, "bbbb0002", "Fern")
    model = Model({EMAIL: "clear"})
    model.answer = lambda items: "?"
    compile_store(root, model, monkeypatch)
    before = {name: text_of(root, name) for name in ("bbbb0002-fern.md", "bbbb0003-bryn.md")}
    assert answer(root, asked, "not private").applied and EMAIL in text_of(root, PAGE)
    row = next(r for r in ledger_rows(root) if r["by"] == "operator")
    ledger = root / "wiki" / "_privacy_clears.jsonl"
    copies = "".join(json.dumps({**row, "page": f"bbbb000{n}"}) + "\n" for n in (2, 3))
    ledger.write_text(ledger.read_text(encoding="utf-8") + copies, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    for name, text in before.items():
        assert EMAIL not in text and text_of(root, name) == text
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
    still = sorted("Bryn" in q.question for q in questions(root) if not q.answered)
    assert still == [False, True]


def test_a_value_the_owner_took_back_does_not_go_back(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage.clears import (
        BY_OPERATOR,
        OUTCOME_REVOKED,
        Clear,
        append_clears,
        rule_revision,
    )

    asked = asked_about(root, monkeypatch)
    with monkeypatch.context() as busy:
        busy.setattr(privacy_questions, "put_value_back", lambda *a, **k: restore_value.BUSY)
        assert answer(root, asked, "not private").applied
    with opened(root) as store:
        config = load_config(root)
        rule = next(iter(active_rules(config)))
        key = stored_key(store, config).of(EMAIL)
        rev = rule_revision(rule)
        row = Clear(UID, rule.name, rev, key, by=BY_OPERATOR, outcome=OUTCOME_REVOKED)
        append_clears(store, [row])
        assert put_back(store, config) == {}
    assert EMAIL not in text_of(root, PAGE)


def test_text_that_holds_another_pointer_goes_back_with_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The value of a card can have a pointer to another card in it."""
    asked = asked_about(root, monkeypatch)
    text = text_of(root, PAGE)
    pointer = text.partition("Write to ")[2].partition(" on week")[0]
    with opened(root) as store:
        config = load_config(root)
        rule = next(iter(active_rules(config)))
        cards = Cards(store, config, rule, stored_key(store, config), field=None)
        whole = cards.put(
            f"Write to {pointer}", page=UID, rule_field="contact_details", state="matched"
        )
    (root / "wiki" / PAGE).write_text(
        text.replace(f"Write to {pointer}", whole.pointer), encoding="utf-8"
    )
    done = answer(root, asked, "not private")
    assert done.applied and EMAIL not in text_of(root, PAGE)
    assert len(cards_of(root)) == 2  # its place is inside other withheld text


# --- a page that is private as a whole (athenaeum#4486) ---


def _private(root: Path, name: str) -> Path:
    """A rule keeps the page *name* in the private store, and it moves there."""
    import yaml

    from athenaeum.storage_move import move_ruled_pages

    path = root / "wiki" / name
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("type: company\n", "type: company\naccess: personal\n", 1), encoding="utf-8"
    )
    kept = {"name": "kept", "select": {"label": "personal"}, "to": {"store": "vault"}}
    settings = {**MAPPED, "privacy": {"rules": [kept]}}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    with opened(root) as store:
        report = move_ruled_pages(load_config(root), store)
    assert len(report.moved) == 1 and not path.exists()
    return root / "vault" / "whole-pages" / name


def test_a_private_page_keeps_the_record_its_pointer_leads_to(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moss(root, EMAIL)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    (card,) = cards_of(root)
    pointer = text_of(root, PAGE).partition("Write to ")[2].partition(" on week")[0]
    # A copy of the text on a page nobody was asked about, which is private by now.
    text = page("bbbb0002", "company", "Fern", f"Ask {pointer} too.")
    (root / "wiki" / FERN).write_text(text, encoding="utf-8")
    fern = _private(root, FERN)
    assert answer(root, asked, "not private").applied
    assert EMAIL in text_of(root, PAGE)
    assert pointer in fern.read_text(encoding="utf-8") and cards_of(root) == [card]


def test_nothing_is_put_back_on_a_page_that_became_private(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = asked_about(root, monkeypatch)

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(txn.Transaction, "commit", failing)
        assert "the next run" in answer(root, asked, "not private").message
    moss_page = _private(root, PAGE)
    before = moss_page.read_bytes()
    compile_store(root, Model({}), monkeypatch)
    assert moss_page.read_bytes() == before and len(cards_of(root)) == 1
    assert not (root / "wiki" / PAGE).exists()
    # Back in the wiki, the next run does what the owner said.
    (root / "athenaeum.yaml").write_text(json.dumps(MAPPED), encoding="utf-8")
    moss_page.rename(root / "wiki" / PAGE)
    compile_store(root, Model({}), monkeypatch)
    assert EMAIL in text_of(root, PAGE) and cards_of(root) == []


@pytest.mark.parametrize("verdict", ["private", "not private"])
def test_the_command_says_that_it_reads_every_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], verdict: str
) -> None:
    asked = asked_about(root, monkeypatch)
    command = ["decisions", "answer", "--type", "question", "--path", str(root), "--json"]
    command += ["--shown-fingerprint", "current", "--include-sensitive", "--id", asked.id]
    monkeypatch.setattr("sys.stdin", Terminal())
    capsys.readouterr()
    assert main([*command, "--answer", json.dumps({"verdict": verdict})]) == 0
    out = capsys.readouterr()
    assert ("Reading every page" in out.err) == (verdict == "not private")
    assert json.loads(out.out)["applied"]
