# SPDX-License-Identifier: Apache-2.0
"""Text between two ``---`` lines that is no set of fields is the note's text (athenaeum#4543)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import embedding, models
from athenaeum.librarian import run
from athenaeum.models import parse_frontmatter, parse_frontmatter_selective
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
