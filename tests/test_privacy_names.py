# SPDX-License-Identifier: Apache-2.0
"""A flagged value nobody cleared is in no name of a page (athenaeum#4000).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import page_names
from athenaeum.answers import PendingQuestion, parse_pending_questions
from athenaeum.page_names import name_mark, public_name, was_shortened, with_cut_values
from athenaeum.privacy_decide import UndecidedText
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage import load_config
from athenaeum.storage import place as storage_place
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
    without_ids,
)
from tests.test_privacy_questions import TRANSPORTS, answer

PHONE = "+1 415 555 0134"
STREET = "12 Harbour Road, Springfield, IL 62704"
OTHER = "+1 212 555 0155"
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
    uid = made.name.split("-")[0]
    name = f"{'Home of Ann' if lead else 'Unnamed company'} ({name_mark(uid)})"
    assert f"name: {name}\n" in text and made.name.endswith(f"-{name_mark(uid)}.md")
    assert "# Home of Ann: [sensitive:" in text if lead else "# [sensitive:" in text
    (asked,) = questions(root)
    # Its text gets the value back, its name does not.
    assert answer(root, asked, "not private").applied
    assert public(root, value) == {f"wiki/{made.name}"}
    assert f"name: {name}\n" in made.read_text(encoding="utf-8")


@TRANSPORTS
@pytest.mark.parametrize("together", [False, True], ids=["two-runs", "one-run"])
@pytest.mark.parametrize(
    "names",
    [
        (f"Ann Reed {PHONE}", f"Ann Reed {OTHER}"),
        (f"Office at {STREET} in Oslo", "Office at 40 Oak Road in Oslo"),
        (f"Phone number: {PHONE}", f"Phone number: {OTHER}"),
        (PHONE, OTHER),
        (PHONE, PHONE),  # nobody can check a guess
        (f"Ann Reed {PHONE}", "Ann Reed"),
        ("Ann Reed", f"Ann Reed {PHONE}"),
    ],
    ids=["same-words", "street", "generic", "bare", "equal", "then-plain", "plain-first"],
)
def test_two_things_never_meet_because_of_the_cut(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    names: tuple[str, str],
    together: bool,
) -> None:
    class Two(Naming):
        def respond(self, params: dict[str, Any]) -> str:
            said = params["messages"][0]["content"]
            if "told us the second" in said or "Fact number 1" in said:
                self.name, self.body = names[1], "Fact number 1."
            else:
                self.name, self.body = names[0], "Fact number 0."
            return super().respond(params)

    model = Two("", "")
    note(root, 0, "Ann told us the first.\n")
    if not together:
        compile_store(root, model, monkeypatch, batch=batch)
    note(root, 1, "Ann told us the second.\n")
    compile_store(root, model, monkeypatch, batch=batch)
    texts = [p.read_text(encoding="utf-8") for p in pages(root)]
    assert len(texts) == 2, [p.name for p in pages(root)]
    assert not any("number 0" in t and "number 1" in t for t in texts)
    marks = {t.partition("name: ")[2].partition("\n")[0] for t in texts}
    assert len(marks) == 2


@TRANSPORTS
def test_a_note_that_is_tried_again_makes_no_second_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Its first try wrote the page and then failed."""
    from athenaeum.page_names import repeatable_id

    name = f"Ann Reed {PHONE}"
    for _ in range(3):
        note(root, 0, "Ann told us.\n")  # the same file is there again
        compile_store(root, Naming(name, "A chef."), monkeypatch, batch=batch)
        assert len(pages(root)) == 1
    (made,) = pages(root)
    ref = "sessions/20240410T120000Z-aabbccd0.md"
    with opened(root) as store:
        assert made.name.startswith(repeatable_id(store, load_config(root), ref, name, 0))


@TRANSPORTS
@pytest.mark.parametrize(
    "names",
    [(f"Ann Reed {PHONE}", f"Ann Reed {OTHER}"), (PHONE, OTHER, "12 Harbour Road")],
    ids=["one-name", "no-name"],
)
def test_another_note_in_the_same_file_joins_nobody(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, names: tuple[str, ...]
) -> None:
    """An inbox file that is emptied and filled again."""
    for number, name in enumerate(names):
        note(root, 0, f"They told us, {number}.\n")
        compile_store(root, Naming(name, f"Fact {number}."), monkeypatch, batch=batch)
    texts = [p.read_text(encoding="utf-8") for p in pages(root)]
    assert len(texts) == len(names)
    assert all(sum(f"Fact {n}" in t for t in texts) == 1 for n in range(len(names)))


@TRANSPORTS
def test_two_of_one_name_in_a_note_stay_apart_in_any_order(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    class Pair(Naming):
        def respond(self, params: dict[str, Any]) -> str:
            said = params["messages"][0]["content"]
            if "## Entity to create" in said:
                return f"# Ann\n\n{'A chef' if 'A chef' in said else 'A judge'}.\n"
            found = super().respond(params)
            if not found.startswith('[{"name"'):
                return found
            one = json.loads(found)[0]
            both = [("A chef.", PHONE), ("A judge.", OTHER)]
            return json.dumps([
                {**one, "name": f"Ann Reed {number}", "observations": text}
                for text, number in (both if self.name == "first" else reversed(both))
            ])  # fmt: skip

    for order in ("first", "second"):
        note(root, 0, "Of two Anns.\n")
        compile_store(root, Pair(order, ""), monkeypatch, batch=batch)
        texts = [p.read_text(encoding="utf-8") for p in pages(root)]
        assert len(texts) == 2
        assert not any("A chef" in t and "A judge" in t for t in texts)


def test_nobody_writes_a_note_under_the_reference_of_another(root: Path) -> None:
    """The uid of a shortened name comes from the reference of the note. Who could write under
    a given one again could check a guess of the name with it."""
    from athenaeum.remember import remember_write

    made: list[str] = []
    with opened(root) as store:
        for source in ("desk", "desk", "desk/20240410T120000Z-aabbccd0.md", "../raw/sessions"):
            before = {p for p in (root / "raw").rglob("*") if p.is_file()}
            remember_write(store, "The same text.", source)
            made += [str(p) for p in {p for p in (root / "raw").rglob("*") if p.is_file()} - before]
    assert len(made) == len(set(made)) >= 2
    assert all(re.search(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.md$", name) for name in made)
    assert not (root / "raw" / "desk" / "20240410T120000Z-aabbccd0.md").is_file()


def test_the_model_cannot_join_another_name_to_a_shortened_one(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import tiers
    from athenaeum.entity_resolution import Match

    note(root, 0, "Ann told us.\n")
    compile_store(root, Naming(f"Ann Reed {PHONE}", "A chef in Oslo."), monkeypatch)
    monkeypatch.setattr(
        tiers, "resolve_same_subject", lambda name, found, **kw: Match(found[0].uid, 1.0, "x")
    )
    note(root, 1, "Another told us.\n")
    compile_store(root, Naming("Ann Reed", "A judge in Lima."), monkeypatch)
    assert len(pages(root)) == 2


@TRANSPORTS
def test_a_note_with_the_full_new_name_reaches_its_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 0, "Ann told us.\n")
    compile_store(root, Naming(f"Ann Reed {PHONE}", "A chef."), monkeypatch, batch=batch)
    (made,) = pages(root)
    name = made.read_text(encoding="utf-8").partition("name: ")[2].partition("\n")[0]
    note(root, 1, f"{name} is on holiday.\n")
    compile_store(root, Naming(name, "On holiday."), monkeypatch, batch=batch)
    assert pages(root) == [made]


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
    assert "Taken out of its name or a link: [sensitive:" in made.read_text(encoding="utf-8")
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
    assert made.name == f"{UID}-home-of-ann-{name_mark(UID)}.md" and public(root, value) == set()
    assert f"name: Home of Ann ({name_mark(UID)})\n" in made.read_text(encoding="utf-8")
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


def _rename(root: Path, capsys: pytest.CaptureFixture[str], name: str, *more: str) -> str:
    from athenaeum.cli import main

    command = ["entity", "rename", "--uid", UID, "--path", str(root), "--name", name, "--apply"]
    if main([*command, *more]) != 0:
        pytest.fail(capsys.readouterr().err)
    return capsys.readouterr().out


def test_a_rename_does_not_bring_a_value_into_a_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={f"{UID}-ann.md": page(UID, "person", "Ann Reed")})
    out = _rename(root, capsys, f"Ann Reed {PHONE}, printer", "--reslug")
    assert "1 value(s)" in out and "allowlist" in out
    assert public(root, PHONE) == set()
    assert any("name: Ann Reed, printer (" in p.read_text(encoding="utf-8") for p in pages(root))


@pytest.mark.parametrize("drop", [False, True])
def test_a_rename_away_from_a_value_says_what_stays(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], drop: bool
) -> None:
    old = page(UID, "company", f"Home of Ann {PHONE}")
    root = seed(tmp_path / "k", UNMAPPED, pages={f"{UID}-home-of-ann-1-415-555-0134.md": old})
    more = ["--drop-old-name", "--reslug"] if drop else []
    out = _rename(root, capsys, "Ann House", *more)
    assert ("--drop-old-name --reslug" in out) != drop
    (made,) = pages(root)
    text = made.read_text(encoding="utf-8")
    assert (PHONE in text) != drop and ("0134" in made.name) != drop
    assert ("# Ann House" in text) == drop
    log = (root / "wiki" / "_rename_provenance.jsonl").read_text(encoding="utf-8")
    assert "0134" not in log and "Home of Ann" in log and UID in log


def test_an_old_page_gets_another_file_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = page(UID, "company", f"Home of Ann {PHONE}")
    root = seed(tmp_path / "k", UNMAPPED, pages={f"{UID}-home-of-ann-1-415-555-0134.md": old})
    out = _rename(root, capsys, "Ann House", "--reslug")
    assert "--drop-old-name" in out
    (made,) = pages(root)
    assert "0134" not in made.name and PHONE in made.read_text(encoding="utf-8")


def test_a_rename_names_the_pages_that_still_link_by_the_old_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = page(UID, "company", f"Home of Ann {PHONE}")
    file = f"{UID}-home-of-ann-1-415-555-0134"
    by_file = page("cccc0001", "company", "Fern", f"See [[{file}]].")
    by_name = page("cccc0002", "company", "Moss", f"See [[Home of Ann {PHONE}]].")
    made = {f"{file}.md": old, "cccc0001-fern.md": by_file, "cccc0002-moss.md": by_name}
    root = seed(tmp_path / "k", UNMAPPED, pages=made)
    out = _rename(root, capsys, "Ann House", "--drop-old-name", "--reslug")
    assert "1 page(s) still link" in out and "cccc0002-moss.md" in out
    assert "cccc0001-fern.md" not in out.split("still link")[1]


@pytest.mark.parametrize("kind", ["create-merged", "fold-into-existing"])
def test_an_approved_merge_brings_no_value_into_a_name(root: Path, kind: str) -> None:
    from tests.test_privacy_hold_paths import _approve

    wiki, given = root / "wiki", f"Home of Ann {PHONE}"
    names = {"aaaa0001-topic.md": "Topic", "aaaa0002-topic-variant.md": "Topic Variant"}
    for file, name in names.items():
        (wiki / file).write_text(page(file[:8], "concept", name), encoding="utf-8")
    draft = page("aaaa0001", "concept", given, "Plain.").replace(f"# {given}\n\n", "")
    target = "Topic" if kind.startswith("fold") else given
    done = _approve(root, kind, [wiki / n for n in reversed(names)], target, draft)
    assert done["ok"], done
    assert public(root, PHONE) == {"wiki/_pending_merges.md"}  # the proposal
    shown = [p.read_text(encoding="utf-8") for p in pages(root)]
    if kind.startswith("fold"):
        assert any("name: Topic\n" in t and "Plain." in t for t in shown)
    else:
        assert any(f"name: Home of Ann ({name_mark('aaaa0001')})" in t for t in shown)
        assert done["name_shortened"].endswith(name_mark("aaaa0001"))


OLD_NAME = f"Ann Reed {PHONE}"


def _old(root: Path, uid: str, kind: str, name: str, slug: str, more: str = "") -> Path:
    path = root / "wiki" / f"{uid}-{slug}.md"
    text = page(uid, kind, name, "Plain.").replace("\n---\n", f"\n{more}---\n", 1)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("into", ["old", "plain"])
def test_a_page_with_an_old_name_is_folded_whole(root: Path, into: str) -> None:
    from tests.test_privacy_hold_paths import _approve

    old = _old(root, "aaaa0001", "concept", OLD_NAME, "ann-reed-1-415-555-0134")
    plain = _old(root, "aaaa0002", "concept", "Topic", "topic")
    target, source = (old, plain) if into == "old" else (plain, old)
    name = OLD_NAME if into == "old" else "Topic"
    draft = f"---\nuid: {target.name[:8]}\ntype: concept\nname: {name}\n---\n\nBoth.\n"
    done = _approve(root, "fold-into-existing", [source, target], name, draft)
    assert done["ok"], done
    text = target.read_text(encoding="utf-8")
    assert "Both." in text and source.stem in text
    assert "folded" in source.read_text(encoding="utf-8")


@pytest.mark.parametrize("where", ["name", "body"])
def test_a_fold_that_is_held_changes_nothing(root: Path, where: str) -> None:
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import parse_pending_merges
    from athenaeum.storage import facade_for
    from tests.test_privacy_hold_paths import _approve

    files = [
        _old(root, "aaaa0001", "concept", "Variant", "variant"),
        _old(root, "aaaa0002", "concept", "Topic", "topic"),
    ]
    before = [f.read_bytes() for f in files]
    more = f"aliases: ['Desk {OTHER}']\n" if where == "name" else ""
    said = OTHER if where == "body" else "Both"
    draft = f"---\nuid: aaaa0002\ntype: concept\nname: Topic\n{more}---\n\n{said}.\n"
    done = _approve(root, "fold-into-existing", files, "Topic", draft)
    assert (done["ok"], done["error_code"]) == (False, "held_for_privacy")
    queue = root / "wiki" / "_pending_merges.md"
    again = resolve_merge(
        queue, parse_pending_merges(queue)[0].id, "approve", store=facade_for(root)
    )
    assert again["error_code"] == "held_for_privacy"
    assert [f.read_bytes() for f in files] == before


def test_duplicates_of_which_one_has_an_old_name_are_merged(root: Path) -> None:
    import dataclasses

    from athenaeum.dedupe import find_duplicate_persons, merge_duplicate_persons

    link = "linkedin_url: https://www.linkedin.com/in/ann-reed\n"
    _old(root, "bbbb0001", "person", "Ann Reed", "ann-reed", link)
    old = _old(root, "bbbb0002", "person", OLD_NAME, "ann-reed-1-415-555-0134", link)
    old.write_text(old.read_text(encoding="utf-8").replace(f"# {OLD_NAME}\n", "# Ann\n"), "utf-8")
    (root / "wiki" / "bbbb0001-ann-reed.md").write_text(
        page("bbbb0001", "person", "Ann Reed", "A long text about her work. " * 5).replace(
            "\n---\n", f"\n{link}---\n", 1
        ),
        encoding="utf-8",
    )
    with opened(root) as store:
        pairs = [
            dataclasses.replace(p, confidence="HIGH", approved=True)
            for p in find_duplicate_persons(store)
        ]
        assert [p.canonical_uid for p in pairs] == ["bbbb0001"]
        report = merge_duplicate_persons(pairs, apply=True, store=store)
    assert (report.merged, report.errors) == (1, [])
    (left,) = pages(root)
    assert left.name == "bbbb0001-ann-reed.md"
    assert f"- {OLD_NAME}" in left.read_text(encoding="utf-8")  # an alias


def test_an_old_page_comes_back_from_its_undo_copy(root: Path) -> None:
    from athenaeum.storage import Ref, restore_undo
    from athenaeum.storage.undo import put_undo

    old = _old(root, "aaaa0001", "concept", OLD_NAME, "ann-reed-1-415-555-0134")
    old.write_text(old.read_text(encoding="utf-8").replace(f"# {OLD_NAME}\n", ""), "utf-8")
    kept = old.read_bytes()
    with opened(root) as store:
        entry = put_undo(store, Ref("pages", old.name))
        assert entry is not None
        old.unlink()
        restore_undo(store, entry)
    assert old.read_bytes() == kept


def test_an_undo_copy_with_a_value_says_what_to_do(root: Path) -> None:
    from athenaeum.fold_bodies import restore_page
    from athenaeum.storage import HeldPublicWrite, Ref
    from athenaeum.storage.undo import put_undo

    path = root / "wiki" / "aaaa0001-ann.md"
    path.write_text(page("aaaa0001", "concept", "Ann", f"Call {PHONE}."), encoding="utf-8")
    kept = path.read_bytes()
    with opened(root) as store:
        entry = put_undo(store, Ref("pages", path.name))
        assert entry is not None
        path.unlink()
        with pytest.raises(HeldPublicWrite) as caught:
            restore_page(store, entry, None)
        said = str(caught.value)
        assert "_pii-allowlist.yml" in said and "restore again" in said and PHONE not in said
        assert not path.exists()
    allow(root, PHONE)  # as it says
    with opened(root) as store:
        restore_page(store, entry, None)
    assert path.read_bytes() == kept


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("Müllerstraße 5", "Möllerstraße 5", False),
        ("улица Мира 5", "улица Лесная 5", False),
        ("Müllerstraße 5", "MU\u0308LLERSTRASSE 5", True),
        ("+1 (415) 555-0134", "1-415-555-0134", True),
        ("12 Harbour Road, Springfield", "12-harbour-road-springfield", True),
    ],
)
def test_what_is_one_value_in_a_name(one: str, other: str, same: bool) -> None:
    from athenaeum.storage.hold_net import _in_a_name

    assert (_in_a_name(one) == _in_a_name(other)) is same


@pytest.mark.parametrize("where", ["child", "standalone"])
def test_a_split_brings_no_value_into_a_name(
    root: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """The name of the new page comes from the model that planned the split."""
    from athenaeum import page_recompile_apply
    from athenaeum.page_recompile_apply import write_apply
    from athenaeum.storage import facade_for
    from tests.test_page_recompile_undo import _BODY, _record_plan, _unit_ids, _write_page

    wiki, ids = root / "wiki", _unit_ids(_BODY)
    _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
    _record_plan(
        wiki,
        uid="page0001",
        body=_BODY,
        assignments=[
            {"unit": ids[0], "disposition": "parent"},
            {"unit": ids[1], "disposition": f"{where}:g1"},
            {"unit": ids[2], "disposition": "parent"},
        ],
        groups=[{"key": "g1", "name": f"Desk {PHONE}", "description": "It", "confidence": 0.9}],
    )
    # As if the owner had approved it.
    monkeypatch.setattr(
        page_recompile_apply, "_cross_page_approval_refusal", lambda *args, **kwargs: None
    )
    done = write_apply(facade_for(root), uid="page0001", client=None, config=None)
    assert done.ok, done
    (made,) = [p for p in pages(root) if p.name != "page0001.md"]
    uid = made.name.split("-")[0]
    lead = "Acme (Desk" if where == "child" else "Desk"
    assert f"name: {lead} ({name_mark(uid)})" in made.read_text(encoding="utf-8")
    assert not [f for f in public(root, PHONE) if not f.startswith("wiki/_")]


def _memories(tmp_path: Path, file: str, name: str, body: str = "Print by hand.") -> Path:
    from tests.test_librarian_auto_memory import _write_am

    config = {**UNMAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    _write_am(scope, file, name=name, session="s-1", turn=1, body=body)
    return root


@pytest.mark.parametrize("file", ["feedback_ann_415-555-0134.md", "feedback_ann_4155550134.md"])
def test_a_memory_page_is_not_named_after_a_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    root = _memories(tmp_path, file, f"Ann {PHONE}")
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    meta = made.read_text(encoding="utf-8").split("sources:")[0]
    assert "0134" not in made.name and PHONE not in meta and "415" not in made.name
    assert re.search(r"-[0-9a-f]{8}\.md$", made.name)
    # The raw file goes one day, so the value is in the private records.
    assert [f for f in files_holding(root, PHONE) if f.split("/")[0] not in ("raw", "wiki")]


def test_a_memory_page_gives_no_guess_a_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The id of a cluster is a plain hash of the paths of its notes."""
    import hashlib

    path = "-home-code/feedback_ann_4155550134.md"
    root = _memories(tmp_path, path.split("/")[1], "ann")
    compile_store(root, Model({}), monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    text = made.read_text(encoding="utf-8")
    plain = f"home-code-{hashlib.sha1(path.encode()).hexdigest()[:8]}"
    assert plain not in text and name_mark(plain) not in text + made.name
    assert "## From `-home-code`\n" in text and "feedback_ann" not in text
    for file in [p for p in (root / "wiki").rglob("*") if p.is_file()]:
        assert name_mark(plain) not in file.read_text(encoding="utf-8")


def test_other_memory_pages_keep_the_id_of_their_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    root = _memories(tmp_path, "feedback_ann.md", "ann")
    compile_store(root, Model({}), monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    digest = hashlib.sha1(b"-home-code/feedback_ann.md").hexdigest()[:8]
    text = made.read_text(encoding="utf-8")
    assert f"cluster_id: home-code-{digest}" in text and "feedback_ann.md`" in text


def test_a_memory_page_that_exists_keeps_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _memories(tmp_path, "feedback_ann_4155550134.md", "ann")
    old = root / "wiki" / "auto-4155550134-ann.md"
    old.write_text("---\nname: 4155550134-ann\ntype: auto-memory\n---\n\nOld.\n", "utf-8")
    compile_store(root, Model({}), monkeypatch, retire=False)
    assert list((root / "wiki").glob("auto-*.md")) == [old]
    assert "by hand" in old.read_text(encoding="utf-8")


def test_a_memory_whose_name_cannot_be_checked_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import merge

    def fails(*_args: Any, **_kwargs: Any) -> Any:
        raise UndecidedText("no")

    root = _memories(tmp_path, "feedback_ann_4155550134.md", "ann")
    monkeypatch.setattr(merge, "public_name", fails)
    compile_store(root, Model({}), monkeypatch, retire=False)
    assert not list((root / "wiki").glob("auto-*.md"))
    monkeypatch.undo()
    compile_store(root, Model({}), monkeypatch, retire=False)
    assert len(list((root / "wiki").glob("auto-*.md"))) == 1


def test_a_link_brings_no_value_in(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = root / "wiki" / "cccc0001-press-1-212-555-0155.md"
    old.write_text(page("cccc0001", "company", "Press"), encoding="utf-8")
    links = [
        "[[home-of-ann-1-415-555-0134]]",
        "[[moss-303-555-0142]]",
        "[[oak-1-206-555-0177]]",
        "[[elm-40-oak-road-springfield-il-62704]]",
        "[[cccc0001-press-1-212-555-0155]]",
        "[[fern-press]]",
    ]
    head = f"uid: {UID}\ntype: company\nname: 'Home of Ann: {PHONE}'\nrelated: {json.dumps(links)}"
    note(root, 0, f"---\n{head}\n---\n\n# Home\n\nSee {links[0]}.\n")
    assert compile_store(root, Model({}), monkeypatch) == 0
    (made,) = [p for p in pages(root) if p != old]
    text = made.read_text(encoding="utf-8")
    left = without_ids(text)
    assert all(part not in left for part in ("0134", "0142", "0177", "oak-road", "Oak Road"))
    assert links[4] in text and links[5] in text and "[[home-of-ann]]" in text
    # What was in a link of another page is not lost.
    assert len(files_holding(root, "303-555-0142")) == 1


def test_the_owner_is_told_that_a_name_was_shortened(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main
    from athenaeum.doctor import check_privacy_questions

    note(root, 0, "Told.\n")
    compile_store(root, Naming("24 Hour Street Fair", "A yearly fair."), monkeypatch)
    (made,) = pages(root)
    uid = made.name.split("-")[0]
    name, how = f"Fair ({name_mark(uid)})", f"entity rename --uid {uid}"
    (asked,) = questions(root)
    assert f'shortened to "{name}"' in asked.description and how in asked.description
    done = answer(root, asked, "not private")
    assert done.applied and how in done.message
    with opened(root) as store:
        assert "1 page(s) got a shortened name" in check_privacy_questions(
            load_config(root), store
        ).detail
    capsys.readouterr()
    main(["privacy", "holds", "--path", str(root)])
    assert f"{name}  uid={uid}" in capsys.readouterr().out
    # Renamed by hand, with the value on the allowlist: nobody is told any more.
    allow(root, "24 Hour Street")
    main(["entity", "rename", "--uid", uid, "--path", str(root), "--name", "24 Hour Street Fair",
          "--apply"])  # fmt: skip
    capsys.readouterr()
    main(["privacy", "holds", "--path", str(root)])
    assert name not in capsys.readouterr().out
    assert "name: 24 Hour Street Fair" in made.read_text(encoding="utf-8")


def test_the_run_summary_counts_shortened_names(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.page_names import shortened_names

    note(root, 0, "Told.\n")
    compile_store(root, Naming("24 Hour Street Fair", "A fair."), monkeypatch)
    assert shortened_names() == 1
    compile_store(root, Naming("Fern", "A press."), monkeypatch)
    assert shortened_names() == 0


@pytest.mark.parametrize(
    ("name", "left"),
    [
        (f"Home of Ann: {PHONE}", "Home of Ann"),
        (f"Home of Ann ({PHONE})", "Home of Ann"),
        (f"{PHONE} - Ann Reed", "Ann Reed"),
        (f"Ann Reed at {STREET}", "Ann Reed"),
        (f"Ann Reed, {EMAIL}, printer", "Ann Reed, printer"),
        (f"Office at {STREET} in Oslo", "Office in Oslo"),
        ("5 Points Way of Working", "Working"),
        (PHONE, "Unnamed person"),
        (f"at {PHONE}", "Unnamed person"),
        ("Ann Reed", ""),
    ],
)
def test_what_is_left_of_a_name(root: Path, name: str, left: str) -> None:
    with opened(root) as store:
        named = public_name(
            name, page_id=UID, store=store, config=load_config(root), page_type="person"
        )
    assert named.name == (f"{left} ({name_mark(UID)})" if left else name)
    assert bool(named.count) == bool(left) == was_shortened(named.name, UID)


def test_a_mark_comes_from_the_page_and_never_looks_like_a_number(root: Path) -> None:
    from athenaeum.privacy_decide import awake_rules, flagged_spans

    config = load_config(root)
    marks = [name_mark(f"{n:016x}") for n in range(3000)]
    assert len(set(marks)) == len(marks)
    for mark in marks[:300]:
        assert not flagged_spans(awake_rules(config), f"Ann 415 ({mark})", None, config).spans


def test_a_failing_detector_gives_no_name(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import sensitivity

    recognizer = sensitivity.available_recognizers(None)["phone"]

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no")

    monkeypatch.setattr(type(recognizer), "detect", broken)
    with opened(root) as store, pytest.raises(UndecidedText):
        public_name(
            "Ann Reed", page_id=UID, store=store, config=load_config(root), page_type="person"
        )


def test_cut_values_are_added_only_when_the_text_has_them_not(root: Path) -> None:
    def added(body: str, *cut: str) -> str:
        return with_cut_values(body, cut, config=load_config(root), page_type=None)

    assert added(f"Call {PHONE}.\n", PHONE) == f"Call {PHONE}.\n"
    assert added("Call her.\n", PHONE).count(PHONE) == 1
    # A part of a longer value is another value.
    longer = f"1{STREET}"
    assert added(f"At {longer}.\n", STREET) != f"At {longer}.\n"


def test_a_part_of_a_cleared_value_does_not_stay_in_the_summary(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow(root, f"1{STREET}")
    model = Naming("Pine Press", f"The shop is at 1{STREET}.")
    respond = model.respond

    def with_summary(params: dict[str, Any]) -> str:
        said = respond(params)
        return f"Description: Its owner lives at {STREET}.\n\n{said}" if said[:2] == "# " else said

    model.client = type(model.client)(with_summary)
    note(root, 0, "Pine told us.\n")
    compile_store(root, model, monkeypatch)
    (made,) = pages(root)
    text = made.read_text(encoding="utf-8")
    assert "description: Its owner lives" in text and f"1{STREET}" in text
    assert STREET not in text.replace(f"1{STREET}", "")


def test_a_merge_leaves_links_to_pages_you_have(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "aaaa0003-call-1-415-555-0199"
    links = f"See [[{other}]] and [the desk]({other}.md)."
    wiki = root / "wiki"
    (wiki / f"{other}.md").write_text(page("aaaa0003", "company", "Calling Desk"), encoding="utf-8")
    pine = wiki / f"{UID}-pine-press.md"
    pine.write_text(page(UID, "company", "Pine Press", links), encoding="utf-8")
    note(root, 0, "Pine Press moved.\n")

    compile_store(root, Model({}, merge={"# Pine Press": "They moved."}), monkeypatch)

    text = pine.read_text(encoding="utf-8")
    assert "They moved." in text and links in text


def test_a_rename_that_drops_the_old_name_leaves_the_index_without_it(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "aaaa0003-call-1-415-555-0199"
    wiki = root / "wiki"
    (wiki / f"{other}.md").write_text(
        page(UID, "company", "Call +1 415 555 0199"), encoding="utf-8"
    )
    (wiki / "aaaa0001-ada.md").write_text(
        page("aaaa0001", "person", "Ada", f"See [the desk]({other}.md)."), encoding="utf-8"
    )

    (wiki / "_index.md").write_text(f"- [Call +1 415 555 0199]({other}.md)\n", encoding="utf-8")

    said = _rename(root, capsys, "Calling Co", "--reslug", "--drop-old-name")

    index = (wiki / "_index.md").read_text(encoding="utf-8")
    assert "Calling Co" in index and "555" not in index
    assert "aaaa0001-ada.md" in said


def test_an_allowlist_entry_that_cannot_be_used_is_named_by_line_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from athenaeum.cli import main

    (root / "wiki" / "_pii-allowlist.yml").write_text(
        "- value: desk@moss.example.com\n  reason: the desk\n- value: hello@moss.example.com\n",
        encoding="utf-8",
    )
    note(root, 0, page(UID, "company", "Moss", "Write hello@moss.example.com."))

    compile_store(root, Model({}), monkeypatch)
    main(["doctor", "--path", str(root)])
    said = capsys.readouterr().out

    warned = [r.getMessage() for r in caplog.records if "_pii-allowlist" in r.getMessage()]
    assert warned and "line 3" in warned[0] and "hello@" not in "".join(warned)
    (row,) = [x for x in said.splitlines() if "_pii-allowlist" in x]
    assert "line 3" in row and "hello@" not in row


@pytest.mark.parametrize("uid", ["ann@moss.example.com", PHONE], ids=["address", "number"])
def test_a_uid_that_is_flagged_names_no_file(
    root: Path, monkeypatch: pytest.MonkeyPatch, uid: str
) -> None:
    note(root, 0, page(json.dumps(uid), "company", "Moss", "Ordinary."))

    compile_store(root, Model({}), monkeypatch)

    (made,) = pages(root)
    text = made.read_text(encoding="utf-8")
    assert uid not in made.name + text and "name: Moss" in text
    # The same note again makes no second page.
    note(root, 1, page(json.dumps(uid), "company", "Moss", "Ordinary."))
    compile_store(root, Model({}), monkeypatch)
    assert pages(root) == [made]


@TRANSPORTS
def test_a_command_stays_on_the_page_it_is_written_on(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    said = "Run ssh deploy@host.example.com and clone git@host.example.com:team/x.git"
    note(root, 0, "Pine told us.\n")

    compile_store(root, Naming("Pine Press", said), monkeypatch, batch=batch)

    (made,) = pages(root)
    assert said in made.read_text(encoding="utf-8")


@TRANSPORTS
@pytest.mark.parametrize(
    "said", ["", PHONE, "1-415-555-0134"], ids=["link", "and-prose", "and-as-the-link-writes-it"]
)
@pytest.mark.parametrize("new", [True, False], ids=["new-page", "merge"])
def test_a_link_a_model_writes_to_a_page_you_have_stays(
    root: Path, monkeypatch: pytest.MonkeyPatch, new: bool, said: str, batch: bool
) -> None:
    other = "aaaa0003-call-1-415-555-0134"  # the number of PHONE, as a file name writes it
    wiki = root / "wiki"
    (wiki / f"{other}.md").write_text(page("aaaa0003", "company", "Calling Desk"), encoding="utf-8")
    body = f"See [[{other}]] and [the desk]({other}.md)."
    body += f" Call {said} today." if said else ""
    if new:
        note(root, 0, "Pine told us.\n")
        model: Model = Naming("Pine Press", body)
    else:
        pine = wiki / f"{UID}-pine-press.md"
        pine.write_text(page(UID, "company", "Pine Press"), encoding="utf-8")
        note(root, 0, "Pine Press moved.\n")
        model = Model({}, merge={"# Pine Press": body})

    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    (made,) = [p for p in pages(root) if not p.name.startswith("aaaa0003")]
    text = made.read_text(encoding="utf-8")
    assert f"[[{other}]]" in text and f"]({other}.md)" in text
    assert not said or f"Call {said}" not in text


@TRANSPORTS
@pytest.mark.parametrize("uid", ["4155550134", "415555013412345"], ids=["ten", "fifteen"])
def test_a_uid_of_digits_alone_stays(
    root: Path, monkeypatch: pytest.MonkeyPatch, uid: str, batch: bool
) -> None:
    note(root, 0, page(json.dumps(uid), "company", "Moss", "Ordinary."))

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    (made,) = pages(root)
    assert made.name == f"{uid}-moss.md"
    assert f"uid: '{uid}'" in made.read_text(encoding="utf-8")


def test_a_rename_that_keeps_the_old_name_says_that_markdown_links_stay(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    (root / "wiki" / f"{UID}-moss.md").write_text(page(UID, "company", "Moss"), encoding="utf-8")

    renamed = ["entity", "rename", "--uid", UID, "--name", "Lichen", "--reslug", "--apply"]
    assert main([*renamed, "--path", str(root)]) == 0

    assert "markdown links to the old file stay" in capsys.readouterr().out


@TRANSPORTS
@pytest.mark.parametrize("uid", ["ann@moss.example.com", PHONE], ids=["address", "number"])
@pytest.mark.parametrize("page_type", ["person", "company"])
def test_a_later_note_with_a_flagged_uid_means_the_page_made_for_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, uid: str, page_type: str, batch: bool
) -> None:
    """As a plain uid: live by the uid, under another name too; batch by the name."""
    note(root, 0, page(json.dumps(uid), page_type, "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (made,) = pages(root)
    name = "Moss Works" if batch else "Lichen Trading"
    note(root, 1, page(json.dumps(uid), page_type, name, "Second."))

    model = Model({}, merge={"# Moss Works": "SECONDX."})
    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    assert pages(root) == [made]
    if not batch:  # a batch run binds no note by uid, flagged or plain
        assert "SECONDX" in made.read_text(encoding="utf-8")
    assert uid not in made.read_text(encoding="utf-8")


def test_a_page_uid_is_looked_up_as_it_was_made(root: Path) -> None:
    from athenaeum.page_names import page_uid, repeatable_id
    from athenaeum.storage import facade_for

    store, config = facade_for(root), load_config(root)
    said = "ann@moss.example.com"
    made = repeatable_id(store, config, "uid", said)

    def looked(*pages: str) -> str:
        return page_uid(said, pages.__contains__, store=store, config=config)

    assert looked(made) == made
    assert looked(said, made) == said  # the uid as it is said comes first
    assert looked() == said


@TRANSPORTS
def test_an_opt_out_note_reaches_the_page_made_for_its_flagged_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    upsert = {"company": {"sections": ["Notes"], "set_keys": ["do_not_email"]}}
    root = seed(tmp_path / "up", {"librarian": {"structured_upsert": upsert}}, pages={})
    uid = json.dumps("ann@moss.example.com")
    note(root, 0, page(uid, "company", "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (made,) = pages(root)
    note(
        root, 1,
        f"---\nuid: {uid}\ntype: company\nname: Moss Works\ndo_not_email: true\n---\n",
    )

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    assert pages(root) == [made]
    assert "do_not_email: true" in made.read_text(encoding="utf-8")
    assert "ann@" not in made.read_text(encoding="utf-8")


SAID_UID = "ann@moss.example.com"


def _made_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, page_type: str, batch: bool = False
) -> Path:
    note(root, 0, page(json.dumps(SAID_UID), page_type, "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (made,) = pages(root)
    return made


@TRANSPORTS
@pytest.mark.parametrize("page_type", ["person", "company"])
def test_an_opt_out_statement_with_a_flagged_uid_marks_its_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, page_type: str, batch: bool
) -> None:
    made = _made_page(root, monkeypatch, page_type, batch)
    said = "desk@moss.example.com asked to opt out."
    note(root, 1, page(json.dumps(SAID_UID), page_type, "Moss Works", said))

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    assert pages(root) == [made]
    assert "do_not_email: true" in made.read_text(encoding="utf-8")


@TRANSPORTS
def test_a_flagged_uid_whose_page_went_private_starts_no_public_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from tests.test_page_rules import LABEL_RULE, config, move

    root = seed(tmp_path / "vault-kb", config(LABEL_RULE), pages={})
    made = _made_page(root, monkeypatch, "person", batch)
    text = made.read_text(encoding="utf-8")
    made.write_text(text.replace("type: person\n", "type: person\naccess: personal\n"), "utf-8")
    move(root)
    assert pages(root) == []
    note(root, 1, page(json.dumps(SAID_UID), "person", "Moss Works", "zzlater."))

    compile_store(root, Model({}), monkeypatch, batch=batch)

    assert pages(root) == []


def _desk_codes(
    monkeypatch: pytest.MonkeyPatch, pattern: str = r"zz-[a-z]+-desk"
) -> dict[str, Any]:
    """A value rule of the operator's own, so that it can be removed."""
    from tests.test_privacy_decide import _register, _rule

    _register(monkeypatch, "desk-code", pattern)
    return _rule("desk", ["desk-code"])


#: What is flagged today, whether the private store is there and the name, each with each: the
#: one function that places a new page reads all three. Each such case is sent one way, so
#: that every one of those values is sent both ways.
_TODAY = ["flagged", "listed before", "listed after", "rule removed", "digits alone"]
_TODAY.append("like our own")
_FLAGGED_TODAY = [
    pytest.param(
        today, store_is, name, bool((a + b + c) % 2),
        id=f"{said}-{store_is}-{today}-{'batch' if (a + b + c) % 2 else 'live'}",
    )
    for a, today in enumerate(_TODAY)
    for b, store_is in enumerate(("there", "away"))
    for c, (said, name) in enumerate((("same", "Moss Works"), ("other", "Lichen Trading")))
]  # fmt: skip


@pytest.mark.parametrize(("today", "store_is", "name", "batch"), _FLAGGED_TODAY)
def test_a_note_for_a_private_page_starts_no_public_page_whatever_is_flagged_today(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today: str,
    store_is: str,
    name: str,
    batch: bool,
) -> None:
    from tests.test_page_rules import LABEL_RULE, VAULT_ADAPTER, config, move

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    disk = tmp_path / "disk"
    disk.mkdir()
    vault = {"vault": {**VAULT_ADAPTER["vault"], "surface_root": str(disk)}}
    rules = [LABEL_RULE]
    uid = SAID_UID
    if today == "rule removed":
        rules.append(_desk_codes(monkeypatch))
        uid = "zz-moss-desk"
    elif today == "like our own":  # flagged, and in the form athenaeum gives a uid
        rules.append(_desk_codes(monkeypatch, r"a1b2c3d4"))
        uid = "a1b2c3d4"
    elif today == "digits alone":
        uid = "4155550134"  # a phone number: never replaced, so the page keeps it
    cfg = config(*rules, adapters=vault, history="none")
    root = seed(tmp_path / "vault-kb", cfg, pages={})
    allowed = root / "wiki" / "_pii-allowlist.yml"
    entry = f"- value: {uid}\n  reason: the desk\n"
    if today == "listed before":
        allowed.write_text(entry, encoding="utf-8")
    note(root, 0, page(json.dumps(uid), "person", "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (made,) = pages(root)
    assert made.name.startswith(uid) == (today in ("listed before", "digits alone"))
    text = made.read_text(encoding="utf-8")
    made.write_text(text.replace("type: person\n", "type: person\naccess: personal\n"), "utf-8")
    move(root)
    assert pages(root) == []
    if today == "listed after":
        allowed.write_text(entry, encoding="utf-8")
    elif today == "rule removed":
        cfg = config(LABEL_RULE, adapters=vault, history="none")
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    if store_is == "away":
        disk.rename(tmp_path / "unplugged")
    later = page(json.dumps(uid), "person", name, "zzlater.")
    note(root, 1, later.replace("type: person\n", "type: person\naccess: internal\n"))

    for _ in range(2):
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    assert pages(root) == []
    assert [p for p in (root / "raw").rglob("*.md") if "zzlater" in p.read_text("utf-8")]


@TRANSPORTS
@pytest.mark.parametrize("today", ["listed after", "rule removed"])
def test_with_the_key_in_the_private_store_and_that_store_away_the_note_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: str, batch: bool
) -> None:
    from tests.test_page_rules import LABEL_RULE, VAULT_ADAPTER, config, move

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    disk = tmp_path / "disk"
    disk.mkdir()
    vault = {"vault": {**VAULT_ADAPTER["vault"], "surface_root": str(disk)}}
    stored = {**MAPPED["storage"], "adapters": vault}
    rules = [LABEL_RULE]
    uid = SAID_UID
    if today == "rule removed":
        rules.append(_desk_codes(monkeypatch))
        uid = "zz-moss-desk"
    root = seed(tmp_path / "vault-kb", config(*rules, **stored), pages={})
    note(root, 0, page(json.dumps(uid), "person", "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (made,) = pages(root)
    assert (disk / "_attribution" / "_key").is_file()
    text = made.read_text(encoding="utf-8")
    made.write_text(text.replace("type: person\n", "type: person\naccess: personal\n"), "utf-8")
    move(root)
    assert pages(root) == []
    if today == "listed after":
        entry = f"- value: {uid}\n  reason: the desk\n"
        (root / "wiki" / "_pii-allowlist.yml").write_text(entry, encoding="utf-8")
    else:
        changed = config(LABEL_RULE, **stored)
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(changed), encoding="utf-8")
    disk.rename(tmp_path / "unplugged")
    later = page(json.dumps(uid), "person", "Lichen Trading", "zzlater.")
    note(root, 1, later.replace("type: person\n", "type: person\naccess: internal\n"))

    compile_store(root, Model({}), monkeypatch, batch=batch)

    assert pages(root) == []
    assert [p for p in (root / "raw").rglob("*.md") if "zzlater" in p.read_text("utf-8")]


@pytest.mark.parametrize(
    "case", ["inside", "through-a-link", "cannot-be-opened", "link-loop", "outside"]
)
def test_whether_the_key_is_in_an_away_store_is_told_by_the_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    vault = tmp_path / "vault"
    (vault / "keys").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "link").symlink_to(vault)
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    place = {"through-a-link": tmp_path / "link" / "keys", "outside": tmp_path / "elsewhere"}
    root = tmp_path / "loop" if case == "link-loop" else vault
    adapter = SimpleNamespace(resolve_root=lambda home: root)
    monkeypatch.setattr(storage_place, "_knowledge_path", lambda store: tmp_path)
    monkeypatch.setattr(
        storage_place,
        "chosen_private_root",
        lambda config, home: place.get(case, vault / "keys"),
    )
    monkeypatch.setattr(storage_place, "_away", lambda store, config: {"vault": {}})
    monkeypatch.setattr(storage_place, "available_adapters", lambda config: {"vault": adapter})
    if case == "cannot-be-opened":
        vault.chmod(0)
    try:
        assert storage_place.key_store_is_away(None, {}) is (case != "outside")  # type: ignore[arg-type]
    finally:
        vault.chmod(0o755)


@TRANSPORTS
def test_an_uid_with_no_page_anywhere_makes_its_page_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from tests.test_page_rules import LABEL_RULE, config, move

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = seed(tmp_path / "vault-kb", config(LABEL_RULE), pages={})
    _made_page(root, monkeypatch, "person", batch).unlink()  # the store has its key
    move(root)
    note(root, 1, page("crm-moss-7", "person", "Lichen Trading", "Second."))

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    assert [p.name for p in pages(root)] == ["crm-moss-7-lichen-trading.md"]
    assert not list((root / "raw").rglob("*.md"))


@TRANSPORTS
@pytest.mark.parametrize("named", [True, False], ids=["named", "no-name"])
def test_a_flagged_uid_note_is_kept_when_the_key_cannot_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch, named: bool, batch: bool
) -> None:
    from athenaeum import storage

    made = _made_page(root, monkeypatch, "company", batch)
    before = made.read_bytes()
    text = page(json.dumps(SAID_UID), "company", "Moss Works", "Second.")
    note(root, 1, text if named else text.replace("name: Moss Works\n", ""))

    def refuses(*_args: Any, **_kwargs: Any) -> Any:
        raise storage.AttributionKeyError(root / "key", "it cannot be read")

    def no_key(*_args: Any, **_kwargs: Any) -> Any:
        raise UndecidedText("no")

    with monkeypatch.context() as patch:
        patch.setattr(page_names, "stored_key_of", refuses)
        patch.setattr(page_names, "repeatable_id", no_key)
        compile_store(root, Model({}), patch, batch=batch)

    assert pages(root) == [made] and made.read_bytes() == before
    assert len(list((root / "raw").rglob("*.md"))) == 1


@TRANSPORTS
@pytest.mark.parametrize("private", [True, False], ids=["private-place", "none"])
def test_with_a_key_that_cannot_be_read_a_note_waits_where_a_page_could_be_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private: bool, batch: bool
) -> None:
    from athenaeum import storage
    from tests.test_page_rules import LABEL_RULE, config

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    cfg = config(*([LABEL_RULE] if private else []))
    root = seed(tmp_path / "vault-kb", cfg, pages={})
    note(root, 0, page("crm-moss-7", "person", "Moss Works", "First."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    note(root, 1, page("crm-fern-8", "person", "Fern Press", "Second."))

    def refuses(*_args: Any) -> Any:
        raise storage.AttributionKeyError(root / "key", "it cannot be read")

    with monkeypatch.context() as patch:
        patch.setattr(page_names, "stored_key_of", refuses)
        compile_store(root, Model({}), patch, batch=batch)

    assert len(pages(root)) == (1 if private else 2)
    assert len(list((root / "raw").rglob("*.md"))) == (1 if private else 0)


@TRANSPORTS
@pytest.mark.parametrize("name", ["Moss Works", "Lichen Trading"], ids=["same", "other"])
@pytest.mark.parametrize("page_type", ["person", "company"])
def test_an_address_listed_after_its_page_was_made_starts_no_second_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, page_type: str, name: str, batch: bool
) -> None:
    made = _made_page(root, monkeypatch, page_type, batch)
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        f"- value: {SAID_UID}\n  reason: the desk\n", encoding="utf-8"
    )
    note(root, 1, page(json.dumps(SAID_UID), page_type, name, "Second."))

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    assert pages(root) == [made]


@pytest.mark.parametrize("listed", [False, True], ids=["flagged", "listed"])
@pytest.mark.parametrize("key", ["there", "broken"])
def test_an_approved_merge_with_the_flagged_uid_of_a_private_page_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: bool, key: str
) -> None:
    from athenaeum.merge_resolution import _private_page_refusal
    from athenaeum.pending_merges import PendingMerge
    from athenaeum.storage import attribution_key, place
    from tests.privacy_support import opened
    from tests.test_page_rules import LABEL_RULE, config, move

    root = seed(tmp_path / "vault-kb", config(LABEL_RULE), pages={})
    made = _made_page(root, monkeypatch, "person")
    text = made.read_text(encoding="utf-8")
    made.write_text(text.replace("type: person\n", "type: person\naccess: personal\n"), "utf-8")
    move(root)
    if listed:
        allow(root, SAID_UID)

    def broken(*_args: Any) -> bytes:
        raise attribution_key.AttributionKeyError(tmp_path, "what it holds is not a key")

    if key == "broken":
        monkeypatch.setattr(place, "stored_attribution_key", broken)

    def refusal(uid: str) -> dict[str, Any] | None:
        merge = PendingMerge.__new__(PendingMerge)
        draft = page(json.dumps(uid), "person", "Moss Works", "Merged.")
        object.__setattr__(merge, "draft_merged_body", draft)
        with opened(root) as store:
            return _private_page_refusal(store, merge, None)

    refused = refusal(SAID_UID)
    assert refused is not None and refused["error_code"] == "private_page"
    assert SAID_UID not in json.dumps(refused)
    assert refusal("aabb0011") is None  # a page of its own is merged as before
