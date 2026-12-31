# SPDX-License-Identifier: Apache-2.0
"""Text between two ``---`` lines that is no set of fields is the note's text (athenaeum#4543)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import (
    _cmd_dimensions,
    embedding,
    intake,
    memory_class_backfill,
    models,
    page_description,
    registry,
    repair,
    schema_migrate,
    status,
    subject_population,
)
from athenaeum.access.source import strip_label, verify_label
from athenaeum.librarian import run
from athenaeum.models import parse_frontmatter, parse_frontmatter_selective
from athenaeum.storage import RunLock, facade_for
from tests.test_access_local_drops import _adopted, _policy, _put, _store
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _scripted_responder,
    _seed_root,
    _store_over,
)

_TEXT_BLOCKS = [
    "Just a sentence between two lines",
    "- one\n- two",
    "42",
    "0",
    "false",
    "[]",
    "2026-06-01",
]


def _note(block: str, rest: str = "Mossreed Bakery moved to the harbour.\n") -> str:
    return f"---\n{block}\n---\n\n{rest}"


@pytest.fixture(params=["c-loader", "pure-loader"])
def _loaders(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param == "pure-loader":
        monkeypatch.setattr(models, "_C_SAFE_LOADER", None)


@pytest.mark.usefixtures("_loaders")
@pytest.mark.parametrize("block", _TEXT_BLOCKS)
def test_a_block_that_is_no_set_of_fields_stays_in_the_body(block: str) -> None:
    text = _note(block)

    assert parse_frontmatter(text) == ({}, text)
    assert parse_frontmatter_selective(text, ["name"]) == ({}, text)


@pytest.mark.usefixtures("_loaders")
@pytest.mark.parametrize("block", ["", "# only a comment", "null", "{}"])
def test_an_empty_block_is_still_taken_off(block: str) -> None:
    text = _note(block)

    for meta, body in (parse_frontmatter(text), parse_frontmatter_selective(text, ["name"])):
        assert meta == {}
        assert body.strip() == "Mossreed Bakery moved to the harbour."


@pytest.mark.usefixtures("_loaders")
def test_a_sentence_with_a_colon_is_still_a_field() -> None:
    text = _note("Note: call Bo")

    assert parse_frontmatter(text)[0] == {"Note": "call Bo"}
    assert parse_frontmatter_selective(text, ["Note"])[0] == {"Note": "call Bo"}


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("block", ["Just a sentence between two lines", "- one\n- two", "42"])
def test_the_note_is_compiled_and_a_page_like_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: str, batch: bool
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    root = _seed_root(tmp_path, "kb", [_note(block, "A fact about Widget1.\n")])
    odd = root / "wiki" / "odd-page.md"
    odd.write_text(_note(block), encoding="utf-8")
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return _scripted_responder(params)

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)

    assert run(_store_over(root), batch_mode=batch) == 0

    assert not list((root / "raw").rglob("*.md"))
    assert any(block in request for request in asked)  # the model was shown the text
    assert odd.read_text(encoding="utf-8") == _note(block)


@pytest.mark.parametrize(
    "block, stamped",
    [
        ("Just a sentence between two lines", False),
        ("- one\n- two", False),
        ("42", False),
        ("Mail: Bo\nand a line that breaks the YAML: [", False),
        ("name: a note", True),
    ],
)
def test_no_session_key_is_written_into_text(tmp_path: Path, block: str, stamped: bool) -> None:
    note = tmp_path / "raw" / "auto-memory" / "scope" / "feedback_a.md"
    note.parent.mkdir(parents=True)
    note.write_bytes(_note(block).encode("utf-8"))

    with RunLock(tmp_path) as lock:
        wrote = intake.persist_recovered_origin_session_id(note, "0123-abcd", lock=lock)

    expected = _note(f"{block}\noriginSessionId: 0123-abcd") if stamped else _note(block)
    assert wrote is stamped
    assert note.read_bytes() == expected.encode("utf-8")


# -- code that leaves such a page out or alone ----------------------------------------

_LIST = "- one\n- two"


def test_a_page_with_such_a_block_is_left_out_of_the_counts(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "good.md").write_text(_note("uid: aaaa0001\nname: Good page"), encoding="utf-8")
    (wiki / "odd.md").write_text(_note(_LIST), encoding="utf-8")
    (wiki / "bare.md").write_text("No block at all.\n", encoding="utf-8")

    assert status.scan_corpus(facade_for(tmp_path), {}).skipped == 1

    assert registry._page_front_matter(_note(_LIST))[0] is None
    assert registry._page_front_matter(_note("[]"))[0] == {}


def test_dimensions_refuses_such_a_page(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    page = tmp_path / "odd.md"
    page.write_text(_note(_LIST), encoding="utf-8")

    assert _cmd_dimensions._read_meta(page) is None
    assert "no parseable frontmatter" in capsys.readouterr().err


@pytest.mark.parametrize("block", ["Just a sentence", _LIST, "42", "Mail: Bo\nbroken: ["])
def test_no_key_is_inserted_into_such_a_block(block: str) -> None:
    text = _note(block)

    assert memory_class_backfill.insert_memory_class(text, "episodic") is None
    assert page_description.insert_description(text, "A bakery.") is None
    assert subject_population.insert_subject(text, "s1") is None
    assert schema_migrate.insert_schema_fields(text, 2, {}) is None


# -- a value YAML cannot build --------------------------------------------------------

_UNBUILDABLE = [
    ("2026-13-45", "2026-13-45"),
    ("!!bool x", "x"),
    ("!!timestamp x", "x"),
    ("!!int ''", ""),
    ("9" * 5000, "9" * 5000),
]


@pytest.mark.usefixtures("_loaders")
@pytest.mark.parametrize(
    "value, text_read", _UNBUILDABLE, ids=["date", "bool", "stamp", "int", "long"]
)
def test_a_value_yaml_cannot_build_stays_text(value: str, text_read: str) -> None:
    text = _note(f"name: A note\ndue: {value}\nrank: 3")
    expected = {"name": "A note", "due": text_read, "rank": 3}

    meta, body = parse_frontmatter(text)
    assert meta == expected
    assert body.strip() == "Mossreed Bakery moved to the harbour."
    assert parse_frontmatter_selective(text, ["name", "due", "rank"])[0] == expected
    assert parse_frontmatter_selective(text, ["name"])[0] == {"name": "A note"}
    assert not models.has_unreadable_frontmatter(text)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    "value", [v for v, _ in _UNBUILDABLE], ids=["date", "bool", "stamp", "int", "long"]
)
def test_one_such_note_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, batch: bool
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    root = _seed_root(
        tmp_path,
        "kb",
        [
            "A fact about Widget1.\n",
            _note(f"due: {value}", "A fact about Widget2.\n"),
            "A fact about Widget3.\n",
        ],
    )
    client = _FakeClient(_scripted_responder)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)

    assert run(_store_over(root), batch_mode=batch) == 0

    assert not list((root / "raw").rglob("*.md"))
    pages = " ".join(p.read_text(encoding="utf-8") for p in (root / "wiki").glob("*.md"))
    assert "Widget1" in pages and "Widget3" in pages


def test_a_repair_writes_no_flag_into_such_a_block(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    cites = " ".join(f"[^{n}]" for n in range(20))
    cites += "".join(f"\n\n[^{n}]: {repair.BOARD_SOURCE_MARKER}{n}" for n in range(20))
    page = wiki / "odd.md"
    page.write_text(_note(_LIST, f"Retold. {cites}\n"), encoding="utf-8")

    report = repair.find_board_retellings(
        facade_for(tmp_path), min_sources=1, flag_for_recompile=True, apply=True
    )

    assert report.flagged == 0
    assert page.read_text(encoding="utf-8") == _note(_LIST, f"Retold. {cites}\n")


@pytest.mark.parametrize("block", ["Just a sentence", "- a\n- b", "42"])
def test_the_label_of_a_dropped_file_can_be_read(tmp_path: Path, block: str) -> None:
    root = _store(tmp_path, _policy("owner"))
    text = f"---\n{block}\n---\n\nA fact.\n"
    dropped = _put(root, "raw/notes/a.md", text)

    label = _adopted(root, "raw/notes/a.md")

    written = dropped.read_text(encoding="utf-8")
    assert label["submitter"] == "owner"
    assert strip_label(written) == (text, True)
    assert verify_label(written)
