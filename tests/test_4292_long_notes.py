# SPDX-License-Identifier: Apache-2.0
"""A fact far down a long note reaches the page it names (athenaeum#4292)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import search, tiers
from athenaeum.librarian import run
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_FACT = "Zenith Widget moved its roadmap review to Thursdays."
_FILLER = "\n\n".join(f"Paragraph {i} about other things entirely. " * 4 for i in range(60))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _merge_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: str, batch: bool
) -> tuple[list[str], Path]:
    root = _seed_root(tmp_path, "kb", [note])
    (root / "wiki" / "zen.md").write_text(
        "---\nuid: zen00001\ntype: company\nname: Zenith Widget\naccess: internal\n---\n\n"
        "Original body line.\n"
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        if "## Existing page content" in content:
            asked.append(content)
            return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    return asked, root


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_fact_at_character_five_thousand_reaches_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Zenith Widget weekly notes.\n\n" + _FILLER + "\n\n" + _FACT + "\n"
    assert note.index(_FACT) > 5000 and len(note) > tiers.NOTE_EXCERPT_CHARS

    asked, _root = _merge_requests(tmp_path, monkeypatch, note, batch)

    assert len(asked) == 1
    assert _FACT in asked[0]
    assert len(asked[0]) < tiers.NOTE_EXCERPT_CHARS + 3000


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_passages_that_do_not_fit_are_put_in_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    mentions = "\n\n".join(f"Zenith Widget item {i}. " + "detail " * 60 for i in range(40))

    _asked, root = _merge_requests(tmp_path, monkeypatch, mentions + "\n", batch)

    question = (root / "wiki" / "_pending_questions.md").read_text()
    assert "Zenith Widget item 39." in question
    assert "writes nothing to a page" in question


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_short_note_is_sent_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Zenith Widget note. " + "x" * 1900 + " the end.\n"

    asked, root = _merge_requests(tmp_path, monkeypatch, note, batch)

    assert note.strip() in asked[0]
    assert not (root / "wiki" / "_pending_questions.md").exists()


def test_an_excerpt_keeps_the_start_and_the_neighbours_of_a_passage() -> None:
    blocks = ["Start of the note.", *[f"filler {i} " * 40 for i in range(30)]]
    blocks[20] = "Zenith Widget is here."
    content = "\n\n".join(blocks)

    excerpt, left = tiers.note_excerpt(content, "zenith widget")

    assert excerpt.startswith("Start of the note.")
    assert blocks[19].strip() in excerpt and blocks[21].strip() in excerpt
    assert blocks[5].strip() not in excerpt
    assert left == ""
    assert tiers.note_excerpt("short note", "x") == ("short note", "")
