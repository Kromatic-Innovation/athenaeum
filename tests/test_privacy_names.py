# SPDX-License-Identifier: Apache-2.0
"""A flagged value nobody cleared is in no name of a page (athenaeum#4000).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.answers import PendingQuestion, parse_pending_questions
from athenaeum.privacy_decide import UndecidedText, public_name, with_cut_values
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage import load_config
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    MAPPED,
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
)
from tests.test_privacy_questions import TRANSPORTS, answer

PHONE = "+1 415 555 0134"
STREET = "12 Harbour Road, Springfield, IL 62704"
EMAIL = "desk@mossreed.example.com"
UID = "bbbb0001"
VALUES = pytest.mark.parametrize("value", [PHONE, STREET], ids=["phone", "street"])


class Naming(Model):
    """Names a new page after every note, by *name*, and writes *body* on it."""

    def __init__(self, name: str, body: str, verdicts: dict[str, str] | None = None) -> None:
        super().__init__(verdicts or {})
        self.name, self.body, self.heading = name, body, ""

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if "## Entity to create" in said:
            self.heading = said
            return f"# {self.name}\n\n{self.body}\n"
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" not in said:
            found = {
                "name": self.name, "entity_type": "company", "tags": [], "access": "internal",
                "observations": self.body,
            }  # fmt: skip
            return json.dumps([found])
        return super().respond(params)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return seed(tmp_path / "k", UNMAPPED, pages={})


def pages(root: Path) -> list[Path]:
    return sorted(p for p in (root / "wiki").glob("*.md") if not p.name.startswith("_"))


def public(root: Path, value: str) -> set[str]:
    """The files under ``wiki/`` that have *value*, in their text or in their name."""
    digits = "".join(c if c.isalnum() else "-" for c in value.lower()).strip("-")
    named = {f"wiki/{p.name}" for p in (root / "wiki").rglob("*") if digits in p.name}
    return named | {f for f in files_holding(root, value) if f.startswith("wiki/")}


def questions(root: Path) -> list[PendingQuestion]:
    path = root / "wiki" / "_pending_questions.md"
    found = parse_pending_questions(path) if path.exists() else []
    return [q for q in found if not q.answered]


@TRANSPORTS
@VALUES
@pytest.mark.parametrize("lead", ["", "Home of Ann: "], ids=["bare", "with-words"])
def test_a_new_page_is_not_named_after_a_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: str, lead: str
) -> None:
    model = Naming(lead + value, f"Ann lives at or answers {value}.")
    note(root, 0, "Ann told us.\n")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    (made,) = pages(root)
    text = made.read_text(encoding="utf-8")
    assert public(root, value) == set() and ledger_rows(root) == []
    assert ("name: Home of Ann\n" in text) if lead else ("name: Unnamed company " in text)
    assert "# Home of Ann: [sensitive:" in text if lead else "# [sensitive:" in text
    (asked,) = questions(root)
    # Only its text gets the value back.
    assert answer(root, asked, "not private").applied
    assert public(root, value) <= {f"wiki/{made.name}"} and "name: Home of Ann:" not in text


@TRANSPORTS
@pytest.mark.parametrize("lead", ["", "Home of Ann: "], ids=["bare", "with-words"])
def test_two_notes_about_one_thing_meet_on_one_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, lead: str
) -> None:
    model = Naming(lead + PHONE, f"Ann answers {PHONE}.")
    for number in range(3):
        note(root, number, f"Ann told us, {number}.\n")
        compile_store(root, model, monkeypatch, batch=batch)
        assert len(pages(root)) == 1
    assert public(root, PHONE) == set()


def test_two_things_do_not_meet_on_a_neutral_name(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number, value in enumerate([PHONE, "+1 212 555 0155"]):
        note(root, number, f"A number, {number}.\n")
        compile_store(root, Naming(f"Phone: {value}", f"Somebody answers {value}."), monkeypatch)
    assert len(pages(root)) == 2


@TRANSPORTS
def test_a_value_that_was_only_in_the_name_is_kept_and_asked_about(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Naming(f"Home of Ann: {PHONE}", "She prints by hand.")
    respond = model.respond

    def without(params: dict[str, Any]) -> str:
        said = respond(params)
        return "# Home of Ann\n\nShe prints by hand.\n" if said.startswith("# ") else said

    model.client = type(model.client)(without)
    note(root, 0, "Ann told us.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    (made,) = pages(root)
    assert "Its name had this in it: [sensitive:" in made.read_text(encoding="utf-8")
    assert len(questions(root)) == 1 and len(files_holding(root, PHONE)) == 1


@TRANSPORTS
def test_an_allowed_value_may_be_in_a_name(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    allow(root, PHONE)
    note(root, 0, "The desk told us.\n")
    compile_store(root, Naming(f"Desk {PHONE}", f"It answers {PHONE}."), monkeypatch, batch=batch)
    (made,) = pages(root)
    assert f"name: Desk {PHONE}" in made.read_text(encoding="utf-8") and questions(root) == []


@TRANSPORTS
def test_a_page_that_exists_keeps_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    name = f"Home of Ann: {PHONE}"
    old = {f"{UID}-home-of-ann.md": page(UID, "company", "x").replace("x", f'"{name}"')}
    root = seed(tmp_path / "k", UNMAPPED, pages=old)
    note(root, 0, "Ann told us.\n")
    model = Naming(name, f"She answers {PHONE}.")
    model.merge = {name: f"She answers {PHONE} on weekdays."}
    compile_store(root, model, monkeypatch, batch=batch)
    (made,) = pages(root)
    assert f'name: "{name}"' in made.read_text(encoding="utf-8").replace("'", '"')
    assert f"She answers {PHONE}" not in made.read_text(encoding="utf-8")


@TRANSPORTS
@VALUES
def test_a_note_taken_in_as_it_is_loses_the_value_in_its_name(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, value: str
) -> None:
    name = f"Home of Ann, {value}"
    text = page(UID, "company", json.dumps(name), "She prints by hand.")
    text = text.replace("type: company\n", f"type: company\naliases: [{json.dumps(name)}]\n")
    note(root, 0, text)
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    (made,) = pages(root)
    assert made.name == f"{UID}-home-of-ann.md" and public(root, value) == set()
    assert "name: Home of Ann\n" in made.read_text(encoding="utf-8")
    # The same note again changes nothing.
    note(root, 1, text)
    compile_store(root, Model({}), monkeypatch, batch=batch)
    assert pages(root) == [made] and public(root, value) == set()


def test_the_summary_of_a_page_has_no_value_nobody_cleared(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, "Pine told us.\n")
    compile_store(root, Naming("Pine Press", f"Its owner lives at {STREET}."), monkeypatch)
    (made,) = pages(root)
    text = made.read_text(encoding="utf-8")
    assert STREET not in text and "description: Its owner lives" in text


def test_a_rename_does_not_bring_a_value_into_a_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    root = seed(tmp_path / "k", MAPPED, pages={f"{UID}-ann.md": page(UID, "person", "Ann Reed")})
    command = ["entity", "rename", "--uid", UID, "--path", str(root)]
    command += ["--name", f"Ann Reed {PHONE}, printer"]
    if main([*command, "--apply", "--reslug"]) != 0:
        pytest.fail(capsys.readouterr().err)
    out = capsys.readouterr().out
    assert "1 value(s)" in out and "allowlist" in out
    assert public(root, PHONE) == set()
    assert any("name: Ann Reed, printer" in p.read_text(encoding="utf-8") for p in pages(root))


@pytest.mark.parametrize(
    ("name", "left"),
    [
        (f"Home of Ann: {PHONE}", "Home of Ann"),
        (f"Home of Ann ({PHONE})", "Home of Ann"),
        (f"{PHONE} - Ann Reed", "Ann Reed"),
        (f"Ann Reed at {STREET}", "Ann Reed"),
        (f"Ann Reed, {EMAIL}, printer", "Ann Reed, printer"),
        ("Ann Reed", "Ann Reed"),
    ],
)
def test_what_is_left_of_a_name(root: Path, name: str, left: str) -> None:
    with opened(root) as store:
        named = public_name(name, store=store, config=load_config(root), page_type="person")
    assert named.name == left and bool(named.cut) == (name != left)


@pytest.mark.parametrize("lead", ["", "Address: "])
def test_a_neutral_name_is_the_same_each_time_and_does_not_tell_the_value(
    root: Path, lead: str
) -> None:
    def named(value: str) -> str:
        with opened(root) as store:
            config = load_config(root)
            return public_name(lead + value, store=store, config=config, page_type="company").name

    first = named(PHONE)
    assert first == named(PHONE) == named("+1 (415) 555-0134") != named(STREET)
    assert first.startswith("Address " if lead else "Unnamed company ")
    assert "555" not in first or len(first.split()[-1]) == 8


def test_a_failing_detector_gives_no_name(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import sensitivity

    recognizer = sensitivity.available_recognizers(None)["phone"]

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no")

    monkeypatch.setattr(type(recognizer), "detect", broken)
    with opened(root) as store, pytest.raises(UndecidedText):
        public_name("Ann Reed", store=store, config=load_config(root), page_type="person")


def test_cut_values_are_added_only_when_the_text_has_them_not() -> None:
    assert with_cut_values(f"Call {PHONE}.\n", (PHONE,)) == f"Call {PHONE}.\n"
    assert with_cut_values("Call her.\n", (PHONE, "")).count(PHONE) == 1
    assert not POINTER_RE.search(with_cut_values("Call her.\n", (PHONE,)))
