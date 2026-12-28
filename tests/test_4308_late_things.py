# SPDX-License-Identifier: Apache-2.0
"""A new thing first named late in a long note gets a page or a question (athenaeum#4308)."""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import embedding, tiers
from athenaeum.config import resolve_classify_note_chars
from athenaeum.librarian import run
from athenaeum.models import EntityAction
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_THING = "The Thornhollow programme opens a second workshop in May."
_EARLY = "The Marrowgate programme closed its books."
_LINE = "Item {}: nothing settled on this one yet, so it moves to the next call."
_BOTH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


def note_with(at: int, thing: str = _THING, *, start: str = _EARLY, length: int = 0) -> str:
    """An invented note whose *thing* starts at the first paragraph past *at*."""
    text = f"Call notes. {start}\n\n"
    n = 0
    while len(text) < at:
        n += 1
        text += _LINE.format(n) + "\n\n"
    text += thing + "\n\n"
    while len(text) < length:
        n += 1
        text += _LINE.format(n) + "\n\n"
    return text


def respond(params: dict[str, Any]) -> str:
    """Names every ``<Name> programme`` it is shown, and writes what it is asked for."""
    content = params["messages"][0]["content"]
    if "## Existing page content" in content:
        return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
    if "## Entity to create" in content:
        name = re.search(r"^Name: (.+)$", content, re.MULTILINE)
        assert name is not None
        said = content.split("<user_document>")[1].split("</user_document>")[0]
        return f"# {name[1]}\n\n{said.strip()}"
    if "## Valid entity types" not in content:
        return "[]"
    shown = document(content)
    return json.dumps(
        [
            {
                "name": f"{m[2]} Programme",
                "entity_type": "concept",
                "tags": [],
                "access": "internal",
                "observations": m[0],
            }
            for m in re.finditer(r"(The (\w+) programme [^.]*\.)", shown)
        ]
    )


def document(content: str) -> str:
    return content.split("<user_document>\n")[1].split("\n</user_document>")[0]


class Outcome:
    def __init__(self, root: Path, requests: list[dict[str, Any]]) -> None:
        self.root = root
        self.requests = requests
        self.classified = [
            document(r["messages"][0]["content"])
            for r in requests
            if "## Valid entity types" in r["messages"][0]["content"]
        ]
        self.pages = "\n".join(
            p.read_text() for p in (root / "wiki").glob("*.md") if not p.name.startswith("_")
        )
        asked = root / "wiki" / "_pending_questions.md"
        self.asked = asked.read_text() if asked.exists() else ""


def compile_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    note: str,
    batch: bool,
    read: int | None = None,
    *,
    answer: Any = respond,
    config: str = "",
    pages: dict[str, str] | None = None,
    schema: dict[str, str] | None = None,
) -> Outcome:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    root = _seed_root(tmp_path, "kb", [note])
    if read is not None:
        config += f"librarian:\n  classify_note_chars: {read}\n"
    if config:
        (root / "athenaeum.yaml").write_text(config)
    for name, text in (schema or {}).items():
        (root / "wiki" / "_schema").mkdir(exist_ok=True)
        (root / "wiki" / "_schema" / name).write_text(text)
    for name, text in (pages or {}).items():
        (root / "wiki" / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "seed"], cwd=root, check=True)
    requests: list[dict[str, Any]] = []

    def answered(params: dict[str, Any]) -> str:
        requests.append(params)
        return answer(params)

    client = _FakeClient(answered)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    assert run(_store_over(root), batch_mode=batch) == 0
    return Outcome(root, requests)


@_BOTH
def test_a_new_thing_at_character_eight_thousand_gets_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(8000)
    assert note.index(_THING) >= 8000

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000)

    assert _THING in out.pages
    assert len(out.classified) == 1 and out.asked == ""


@_BOTH
def test_a_new_thing_past_the_limit_is_in_the_one_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000)

    assert len(out.classified) == 1 and len(out.classified[0]) <= 12000
    assert _THING not in out.classified[0] and _THING not in out.pages
    assert out.asked.count(_THING) == 1
    assert len(re.findall(r"(?m)^## ", out.asked)) == 1


@_BOTH
def test_every_character_is_either_read_or_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000)

    lines = [line for line in note_with(16000).splitlines() if line.strip()]
    for line in lines:
        assert (line in out.classified[0]) != (line in out.asked), line


@_BOTH
@pytest.mark.parametrize("read", [None, 4000, 100])
def test_the_default_sends_and_asks_what_it_did_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, read: int | None
) -> None:
    note = note_with(8000)

    out = compile_note(tmp_path, monkeypatch, note, batch, read)

    assert out.classified == [note[:4000]]
    assert out.asked == "" and _THING not in out.pages


@_BOTH
def test_a_note_of_four_thousand_characters_is_the_same_at_any_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(3000)[:4000].ljust(4000, ".")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    before = compile_note(tmp_path / "a", monkeypatch, note, batch)
    after = compile_note(tmp_path / "b", monkeypatch, note, batch, 12000)

    assert before.requests == after.requests and before.classified == [note]
    assert before.asked == after.asked == ""
    assert sorted(p.name.split("-", 1)[-1] for p in (before.root / "wiki").glob("*.md")) == sorted(
        p.name.split("-", 1)[-1] for p in (after.root / "wiki").glob("*.md")
    )


@_BOTH
def test_a_junk_note_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    log = note_with(20000, "Build step done.", start="Build log.")

    out = compile_note(tmp_path, monkeypatch, log, batch, 12000)

    assert len(out.classified) == 1 and out.asked == ""


_DISCARD = {"config": "storage:\n  routes:\n    - page_type: concept\n      to: []\n"}
_NEVER = {
    "schema": {
        "relevance-policy.md": "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        "| never | concept | | |\n"
    }
}


@_BOTH
@pytest.mark.parametrize("dropped", [_DISCARD, _NEVER], ids=["discarded-type", "low-relevance"])
def test_a_note_whose_things_are_all_dropped_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, dropped: dict[str, Any]
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000, **dropped)

    assert len(out.classified) == 1
    assert "Marrowgate" not in out.pages and out.asked == ""


@_BOTH
def test_an_owner_only_note_raises_no_question_about_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    monkeypatch.setattr("athenaeum.compile_file.is_owner_only_raw", lambda _meta: True)
    monkeypatch.setattr("athenaeum.batch.is_owner_only_raw", lambda _meta: True)

    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000)

    assert out.asked == ""


@_BOTH
def test_a_person_read_in_the_first_call_costs_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    person = (
        "---\nuid: zq000001\ntype: person\nname: Quillon Vastrade\naccess: internal\n---\n\n"
        "# Quillon Vastrade\n\nOriginal body line.\n"
    )
    note = note_with(8000, "Quillon Vastrade starts as treasurer in May.")
    pages = {"zq000001-quillon-vastrade.md": person}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    default = compile_note(tmp_path / "a", monkeypatch, note, batch, pages=pages)
    wide = compile_note(tmp_path / "b", monkeypatch, note, batch, 12000, pages=pages)

    assert len(default.classified) == 2 and len(wide.classified) == 1


@_BOTH
def test_a_thing_named_without_a_fact_gets_the_passage_that_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(8000, "The Thornhollow Programme opens a second workshop.")

    def named(params: dict[str, Any]) -> str:
        if "## Valid entity types" not in params["messages"][0]["content"]:
            return respond(params)
        item = {"name": "Thornhollow Programme", "entity_type": "concept", "tags": []}
        return json.dumps([{**item, "access": "internal", "observations": ""}])

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000, answer=named)

    assert "opens a second workshop" in out.pages


def _config(value: Any) -> dict[str, Any]:
    return {"librarian": {"classify_note_chars": value}}


@pytest.mark.parametrize(
    ("value", "chars"),
    [
        (12000, 12000),
        (4000, 4000),
        (0, 4000),
        (-1, 4000),
        (99999, 20000),
        (True, 4000),
        ("12000", 4000),
        (None, 4000),
    ],
)
def test_the_setting_is_held_between_its_limits(value: Any, chars: int) -> None:
    assert resolve_classify_note_chars(_config(value)) == chars


def test_the_setting_defaults_without_a_config() -> None:
    assert resolve_classify_note_chars(None) == resolve_classify_note_chars({}) == 4000


@pytest.mark.parametrize(
    "note",
    [note_with(16000), "x" * 30000, "word " * 6000, "Cafe\u0301 " * 4000],
    ids=["paragraphs", "one-run", "one-paragraph", "decomposed"],
)
def test_what_is_read_and_what_is_left_make_up_the_note(note: str) -> None:
    config = _config(12000)
    end = tiers.classify_read_end(note, config)

    assert 11000 <= end <= 12000
    left = "".join(tiers.unread_passages(note, config))
    assert left == unicodedata.normalize("NFC", note[end:])


def test_a_passage_asked_about_for_a_page_is_not_asked_about_twice() -> None:
    action = EntityAction(
        kind="update",
        name="Marrowgate",
        entity_type="",
        tags=[],
        access="",
        existing_uid="u",
        observations="said",
    )

    (question,) = tiers.left_out_escalations(
        [action],
        {"Marrowgate": [(9, "Marrowgate again.")]},
        "s/n.md",
        unread=["Marrowgate again.", "New."],
    )

    assert question.description.count("Marrowgate again.") == 1
    assert "New." in question.description
