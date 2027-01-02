# SPDX-License-Identifier: Apache-2.0
"""``athenaeum privacy withhold`` takes an answer ``not private`` back (athenaeum#4584).
Every person, organisation and address here is invented."""

from __future__ import annotations

import dataclasses
import io
import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, privacy_questions, privacy_withhold
from athenaeum.cli import main
from athenaeum.privacy_questions import awaiting_put_back, open_counts, put_back
from athenaeum.storage import load_config, read_clears
from athenaeum.storage.backends import files as files_backend
from tests.privacy_support import (
    MAPPED,
    Model,
    compile_store,
    ledger_rows,
    opened,
    seed,
    text_of,
)
from tests.test_privacy_put_back import FERN, asked_about, cards_of, copies, no_wait  # noqa: F401
from tests.test_privacy_questions import (
    EMAIL,
    NUMBER,
    PAGE,
    TRANSPORTS,
    UID,
    VALUES,
    Terminal,
    answer,
    merged,
    moss,
    questions,
    with_field,
)

pytestmark = pytest.mark.usefixtures("no_wait")
POINTER = "[sensitive:"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return seed(tmp_path / "k", MAPPED)


def cleared(root: Path, monkeypatch: pytest.MonkeyPatch, value: str = EMAIL, **run: Any) -> None:
    """A page with *value* on it because the owner answered ``not private``."""
    moss(root, value)
    compile_store(root, Model({}), monkeypatch, **run)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert value in text_of(root, PAGE)


def withhold(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *typed: str,
    page: str = UID,
    more: tuple[str, ...] = (),
) -> tuple[int, str]:
    """The command at a terminal where *typed* are the lines typed."""
    monkeypatch.setattr("sys.stdin", Terminal("".join(f"{line}\n" for line in typed)))
    capsys.readouterr()
    code = main(["privacy", "withhold", page, "--path", str(root), *more])
    said = capsys.readouterr()
    return code, said.out + said.err


def later_note_asks_nobody(
    root: Path, monkeypatch: pytest.MonkeyPatch, value: str, batch: bool
) -> None:
    moss(root, value, 1)
    model = merged(value, "Moss")
    compile_store(root, model, monkeypatch, batch=batch)
    text = text_of(root, PAGE)
    assert "Reach them at [sensitive:" in text and value not in text
    assert not [q for q in questions(root) if not q.answered]


def outcomes(root: Path) -> list[tuple[str, str, str]]:
    return [(row["page"], row["outcome"], row["by"]) for row in ledger_rows(root)]


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for folder in ("wiki", "sensitivity")
        for p in sorted((root / folder).rglob("*"))
        if p.is_file() and p.suffix in (".md", ".jsonl")
    }


def kept_off(root: Path) -> None:
    assert copies(root, EMAIL) == {str(p.relative_to(root)) for p in cards_of(root)}
    assert len(cards_of(root)) == 1


# --- the value leaves, a row is added, and later notes ask nobody ---


@TRANSPORTS
@VALUES
def test_a_value_is_taken_off_and_a_later_note_asks_nobody(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    value: str,
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    cleared(root, monkeypatch, value, batch=batch)
    before = ledger_rows(root)
    caplog.set_level(logging.DEBUG)
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "1 value(s) taken off" in said
    assert value not in said and value not in caplog.text
    assert "history of the store" in said and "undo copies" in said
    assert "other computers" in said and "whoever has read" in said
    assert value not in text_of(root, PAGE) and POINTER in text_of(root, PAGE)
    (card,) = cards_of(root)
    assert value in card.read_text()
    rows = ledger_rows(root)
    assert rows[: len(before)] == before  # added, never removed
    assert {(r["outcome"], r["by"]) for r in rows[len(before) :]} == {("revoked", "operator")}
    later_note_asks_nobody(root, monkeypatch, value, batch)
    assert all(value not in q.description for q in questions(root))


def test_every_occurrence_in_body_and_frontmatter_gets_a_pointer(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    path = root / "wiki" / PAGE
    text = path.read_text().replace("\n---\n", f"\ndoor_line: {EMAIL}\n---\n", 1)
    path.write_text(f"{text}\nAgain: {EMAIL}.\n")
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0, said
    assert EMAIL not in path.read_text() and path.read_text().count(POINTER) == 3
    assert "door_line:" in path.read_text()


def test_a_value_among_other_words_of_a_field_leaves_too(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    path = root / "wiki" / PAGE
    line = f"door_line: mail {EMAIL} before noon"
    path.write_text(path.read_text().replace("\n---\n", f"\n{line}\n---\n", 1))
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and EMAIL not in said, said
    assert EMAIL not in path.read_text() and POINTER in path.read_text().partition("door_line:")[2]
    assert any("before noon" in card.read_text() for card in cards_of(root))  # kept whole


@TRANSPORTS
def test_a_value_that_was_a_whole_field_is_taken_off(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], batch: bool
) -> None:
    line = f"ring {NUMBER} at the back"
    with_field(root, line)
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied and line in text_of(root, PAGE)
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "field door_line" in said and "on the page" in said
    assert NUMBER not in text_of(root, PAGE) and NUMBER not in said


def test_the_name_of_a_page_is_said_to_be_left(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    path = root / "wiki" / PAGE
    path.write_text(path.read_text().replace("name: Moss", f"name: Moss {EMAIL}"))
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "still in the name of a page" in said and EMAIL not in said


def test_the_value_is_shown_only_when_asked_for(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    code, said = withhold(root, monkeypatch, capsys, "")
    assert code == 0 and "email, rule contact-details: on the page" in said
    assert EMAIL not in said and "Nothing was chosen" in said
    code, said = withhold(root, monkeypatch, capsys, "", more=("--include-sensitive",))
    assert code == 0 and EMAIL in said


@pytest.mark.parametrize("typed", [("",), ("1", "y"), ("1", ""), ("1",), ()])
def test_anything_but_a_number_and_yes_changes_nothing(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: tuple[str, ...],
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    assert withhold(root, monkeypatch, capsys, *typed)[0] == 0
    assert snapshot(root) == before


def test_a_number_that_is_not_listed_changes_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    assert withhold(root, monkeypatch, capsys, "2", "yes")[0] == 1
    assert snapshot(root) == before


# --- who may ---


def test_it_needs_a_terminal(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    monkeypatch.setattr("sys.stdin", io.StringIO("1\nyes\n"))
    capsys.readouterr()
    assert main(["privacy", "withhold", UID, "--path", str(root)]) == 1
    said = capsys.readouterr()
    assert "terminal" in said.err and said.out == "" and snapshot(root) == before


def test_it_does_not_run_while_compiling_is_switched_off(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    withhold(root, monkeypatch, capsys, "1", "yes")
    assert snapshot(root) == before


def test_an_agent_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    with opened(root) as store:
        agent = access.context.stdio("some-agent")
        assert privacy_withhold.why_not_allowed(store, load_config(root), agent)
        owner = access.context.cli()
        assert privacy_withhold.why_not_allowed(store, load_config(root), owner) == ""
    monkeypatch.setattr(access.context, "cli", lambda: access.context.stdio("some-agent"))
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 1 and "Let onto" not in said and snapshot(root) == before


def test_without_the_approve_right_nothing_is_listed(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    before = snapshot(root)
    real = access.acts.authorize

    def refuse(name: str, *args: Any, **kwargs: Any) -> Any:
        if name != "privacy withhold":
            return real(name, *args, **kwargs)
        assert access.acts.required_right(name) is access.vocab.Right.APPROVE
        return dataclasses.replace(real(name, *args, **kwargs), allowed=False)

    monkeypatch.setattr(access.acts, "authorize", refuse)
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 1 and "not permitted" in said and "Let onto" not in said
    assert snapshot(root) == before


def test_no_server_offers_it() -> None:
    assert access.acts.ACTS["privacy withhold"].surface == "cli"
    source = Path(privacy_withhold.__file__).parent
    users = {
        path.name
        for path in source.rglob("*.py")
        if "privacy_withhold import" in path.read_text(encoding="utf-8")
    }
    assert users == {"_cmd_privacy.py"}


# --- by hand, waiting, carried, listed ---


def test_a_value_already_taken_out_by_hand(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    path = root / "wiki" / PAGE
    path.write_text(path.read_text().replace(EMAIL, "the desk"))
    text = path.read_text()
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "not on the page now" in said and "nothing to take off" in said
    assert path.read_text() == text
    assert outcomes(root)[-1] == (UID, "revoked", "operator")
    later_note_asks_nobody(root, monkeypatch, EMAIL, False)


@pytest.mark.parametrize("how", ["pointer gone", "page gone"])
def test_an_answer_that_waits_is_taken_back(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    asked = asked_about(root, monkeypatch)
    path = root / "wiki" / PAGE
    with_pointer = path.read_text()
    if how == "page gone":
        path.unlink()
    else:
        path.write_text(with_pointer[: with_pointer.index(POINTER)])
    if not answer(root, asked, "not private").applied:
        # A question about a page that is away is put right first, and answered again.
        (asked,) = questions(root)
        assert answer(root, asked, "not private").applied
    with opened(root) as store:
        assert open_counts(store, load_config(root))["put_back"] == 1
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "waits to be carried out" in said and EMAIL not in said, said
    path.write_text(with_pointer)
    with opened(root) as store:
        assert list(awaiting_put_back(store, load_config(root))) == []
        assert put_back(store, load_config(root)) == {}
    assert EMAIL not in path.read_text()


def carried_to_fern(root: Path) -> None:
    """The rows a merge leaves: the answer is on Moss and was carried to Fern."""
    (root / "wiki" / FERN).write_text(
        f"---\nuid: bbbb0002\ntype: company\nname: Fern\n---\n\nAt {EMAIL}.\n"
    )
    with opened(root) as store:
        from athenaeum.storage import carry_clears

        assert carry_clears(store, [UID], "bbbb0002") == 1


@pytest.mark.parametrize("named", [UID, "bbbb0002"], ids=["to", "from"])
@pytest.mark.parametrize("too", ["y", "n"])
def test_each_page_the_answer_was_carried_between_is_decided_about(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    named: str,
    too: str,
) -> None:
    cleared(root, monkeypatch)
    carried_to_fern(root)
    other, pages = ("bbbb0002", (PAGE, FERN)) if named == UID else (UID, (FERN, PAGE))
    code, said = withhold(root, monkeypatch, capsys, "1", too, "yes", page=named)
    assert code == 0 and f"carried to or from {other}" in said and EMAIL not in said, said
    chosen, asked_page = pages
    assert EMAIL not in text_of(root, chosen)
    assert (EMAIL in text_of(root, asked_page)) is (too == "n")
    revoked = {page for page, outcome, _ in outcomes(root) if outcome == "revoked"}
    assert revoked == ({named} if too == "n" else {named, other})


def test_a_value_the_allowlist_alone_lets_stay_is_said(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    desk = "desk@example.com"
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        f"- value: {desk}\n  reason: a public desk\n- value: {EMAIL}\n  reason: also\n"
    )
    path = root / "wiki" / PAGE
    path.write_text(path.read_text() + f"\nDesk: {desk}\n")
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0 and "1 value(s) on this page stay because wiki/_pii-allowlist.yml" in said
    assert "your answer here outranks" in said and desk not in said
    assert EMAIL not in path.read_text() and desk in path.read_text()


def test_a_page_without_a_uid_is_never_called_by_its_file_name(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleared(root, monkeypatch)
    (root / "wiki" / "moss-desk.md").write_text("---\ntype: company\nname: Desk\n---\n\nHi.\n")
    code, said = withhold(root, monkeypatch, capsys, page="moss-desk.md")
    assert code == 0 and "moss-desk" not in said
    assert withhold(root, monkeypatch, capsys, page="nobody")[0] == 1


# --- a stop at each step is finished by doing it again ---


class Stop(BaseException):
    """The process is gone."""


@pytest.mark.parametrize("step", ["ledger", "statuses", "record", "page", "after page"])
def test_a_stop_is_finished_by_running_it_again(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    cleared(root, monkeypatch)

    def stop(*args: Any, **kwargs: Any) -> Any:
        raise Stop

    real_put = files_backend.FilesBackend.put

    def put(self: Any, key: Any, data: bytes, **kwargs: Any) -> str:
        is_page = key.name.endswith(PAGE) and "sensitivity" not in key.name
        if is_page and step == "page":
            raise Stop
        version = real_put(self, key, data, **kwargs)
        if (is_page and step == "after page") or (step == "record" and EMAIL.encode() in data):
            raise Stop
        return version

    with monkeypatch.context() as patch:
        if step == "ledger":  # after the rows, before anything else
            patch.setattr(privacy_questions, "every_cards", _stop_after_rows(patch))
        elif step == "statuses":
            patch.setattr(privacy_questions, "_take_off", stop)
        else:
            patch.setattr(files_backend.FilesBackend, "put", put)
        with pytest.raises(Stop):
            withhold(root, patch, capsys, "1", "yes")
    assert outcomes(root)[-1] == (UID, "revoked", "operator")
    assert copies(root, EMAIL), "the value is never in no place"
    code, said = withhold(root, monkeypatch, capsys, "1", "yes")
    assert code == 0, said
    assert EMAIL not in text_of(root, PAGE) and POINTER in text_of(root, PAGE)
    kept_off(root)
    assert [o for _, o, _ in outcomes(root)].count("revoked") == 1


def _stop_after_rows(patch: pytest.MonkeyPatch) -> Any:
    real_append, real_cards = privacy_questions.append_clears, privacy_questions.every_cards

    def append(*args: Any, **kwargs: Any) -> None:
        real_append(*args, **kwargs)
        patch.setattr(privacy_questions, "every_cards", _gone)

    patch.setattr(privacy_questions, "append_clears", append)
    return real_cards


def _gone(*args: Any, **kwargs: Any) -> Any:
    raise Stop


def test_a_run_between_a_stop_and_the_second_try_puts_nothing_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = asked_about(root, monkeypatch)
    path = root / "wiki" / PAGE
    with_pointer = path.read_text()
    path.write_text(with_pointer[: with_pointer.index(POINTER)])
    assert answer(root, asked, "not private").applied
    with monkeypatch.context() as patch:
        patch.setattr(privacy_questions, "every_cards", _stop_after_rows(patch))
        with pytest.raises(Stop):
            withhold(root, patch, capsys, "1", "yes")
    path.write_text(with_pointer)
    with opened(root) as store:
        put_back(store, load_config(root))
        assert list(awaiting_put_back(store, load_config(root))) == []
        assert read_clears(store)
    assert EMAIL not in path.read_text()
