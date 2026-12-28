# SPDX-License-Identifier: Apache-2.0
"""A contradiction answer is not written to a dead page (athenaeum#4164 lane).

The same rule a field correction follows (athenaeum#4196): a fold is followed to
the surviving page, a superseded or retired page is held with a reason.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import answer_ingest
from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
from athenaeum.answers import parse_pending_questions
from athenaeum.storage import facade_for


def _page(uid: str, name: str, extra: str = "") -> str:
    return f"---\nuid: {uid}\ntype: concept\nname: {name}\n{extra}---\nBody of {name}.\n"


_FOLDED = "status: folded\nfolded_into: u2\n"


def _setup(root: Path, dead: str) -> tuple[Path, Path]:
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (root / "raw").mkdir()
    old, new = wiki / "u1-old.md", wiki / "u2-new.md"
    old.write_text(_page("u1", "Old", dead), encoding="utf-8")
    new.write_text(_page("u2", "New"), encoding="utf-8")
    return old, new


def _run(root: Path, *, ref: str, answer: str, compiled: Path | None = None) -> str:
    extra = f"**Compiled page**: {compiled}\n" if compiled else ""
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        f'## [2026-04-20] Entity: "Old" (from {ref})\n'
        "- [x] Which is right?\n"
        "**Conflict type**: principled\n"
        "**Description**: Conflicting info.\n"
        f"{extra}\n{answer}\n",
        encoding="utf-8",
    )
    ingest_answers(pending, facade_for(root), report=IngestAnswersReport())
    blocks = parse_pending_questions(pending)
    return blocks[0].raw_block if blocks else ""


@pytest.mark.parametrize("compiled", [False, True], ids=["source", "compiled_page"])
@pytest.mark.parametrize(
    "answer",
    ["The second statement is right.", "archive", "not_a_conflict: both hold"],
    ids=["free_text", "historical", "annotate"],
)
def test_nothing_is_written_to_a_folded_page(
    tmp_path: Path, compiled: bool, answer: str
) -> None:
    old, new = _setup(tmp_path, _FOLDED)
    before_old, before_new = old.read_bytes(), new.read_bytes()

    block = _run(tmp_path, ref=str(old), answer=answer, compiled=old if compiled else None)

    assert old.read_bytes() == before_old
    if answer == "archive" and not compiled:
        # Retiring the survivor is not what was answered.
        assert "**Write-back**: held" in block
        assert new.read_bytes() == before_new
    else:
        assert block == ""
        assert new.read_bytes() != before_new


@pytest.mark.parametrize("answer", ["forget_a", "keep_b", "supersede", "deprecate_both"])
def test_an_enacting_answer_about_a_folded_page_is_held(tmp_path: Path, answer: str) -> None:
    old, new = _setup(tmp_path, _FOLDED)
    before = old.read_bytes(), new.read_bytes()

    block = _run(tmp_path, ref=str(old), answer=answer)

    assert (old.read_bytes(), new.read_bytes()) == before
    assert "**Write-back**: held" in block and "u1-old.md is folded" in block


@pytest.mark.parametrize("compiled", [False, True], ids=["source", "compiled_page"])
@pytest.mark.parametrize(
    ("dead", "word"),
    [("superseded_by: u2\n", "superseded"), ("status: retired\n", "retired")],
)
def test_a_superseded_or_retired_page_is_held(
    tmp_path: Path, dead: str, word: str, compiled: bool
) -> None:
    old, new = _setup(tmp_path, dead)
    before = old.read_bytes(), new.read_bytes()

    block = _run(
        tmp_path,
        ref=str(old),
        answer="The second statement is right.",
        compiled=old if compiled else None,
    )

    assert (old.read_bytes(), new.read_bytes()) == before
    assert "**Write-back**: held" in block and word in block


def test_a_raw_memory_that_is_superseded_is_still_annotated(tmp_path: Path) -> None:
    _setup(tmp_path, "")
    note = tmp_path / "raw" / "note.md"
    note.write_text("---\nname: note\nsuperseded_by: other\n---\nA claim.\n", encoding="utf-8")
    before = note.read_bytes()

    block = _run(tmp_path, ref="note.md", answer="The second statement is right.")

    assert block == ""
    assert note.read_bytes() != before


def test_a_dead_page_outside_the_stores_wiki_is_held_without_building_its_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's one index belongs to the wiki its corrections are for."""
    _setup(tmp_path, _FOLDED)
    second = tmp_path / "second"
    second.mkdir()
    old, new = second / "u1-old.md", second / "u2-new.md"
    old.write_text(_page("u1", "Old", _FOLDED), encoding="utf-8")
    new.write_text(_page("u2", "New"), encoding="utf-8")
    before = old.read_bytes(), new.read_bytes()
    built: list[bool] = []
    monkeypatch.setattr(answer_ingest._CorrectionPass, "index", lambda self: built.append(True))
    pending = second / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        f'## [2026-04-20] Entity: "Old" (from {old})\n'
        "- [x] Which is right?\n**Conflict type**: principled\n"
        "**Description**: Conflicting info.\n\nThe second statement is right.\n",
        encoding="utf-8",
    )

    ingest_answers(pending, facade_for(tmp_path))

    assert not built
    assert (old.read_bytes(), new.read_bytes()) == before
    # Such a folder is not the store's at all, so its pages are not its files.
    assert "is not a file a question may change" in pending.read_text(encoding="utf-8")



@pytest.mark.parametrize(
    "dead",
    [_FOLDED, "superseded_by: u2\n", "status: retired\n"],
    ids=["folded", "superseded", "retired"],
)
def test_a_dead_page_of_a_second_wiki_named_by_this_wikis_question_is_held(
    tmp_path: Path, dead: str
) -> None:
    """athenaeum#4044: the page is outside the pending file's wiki, and still dead."""
    _setup(tmp_path, "")
    second = tmp_path / "second"
    second.mkdir()
    page = second / "u1-old.md"
    page.write_text(_page("u1", "Old", dead), encoding="utf-8")
    before = page.read_bytes()

    block = _run(tmp_path, ref=str(page), answer="The second statement is right.")

    assert page.read_bytes() == before
    assert "**Write-back**: held" in block
    assert "u1-old.md is" in block
