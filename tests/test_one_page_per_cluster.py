# SPDX-License-Identifier: Apache-2.0
"""A cluster has one memory page, and no lookup of it writes over another (athenaeum#4582)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from athenaeum import merge as merge_mod
from athenaeum.models import parse_frontmatter
from athenaeum.page_text import member_refs, member_sections
from tests.privacy_support import Model, compile_store, seed
from tests.test_librarian_auto_memory import _write_am

_SCOPE = "-home-code"
BLUE = "feedback_kettle_shed_blue.md"
DOOR = "feedback_kettle_door_shelf.md"
PHONE = "feedback_kettle_shed_blue_4155550134.md"
PHONE_TOO = "feedback_kettle_shed_blue_4155550187.md"
OLD = "auto-blue-kettle-shed.md"


CONFIG = {
    "recall": {"extra_intake_roots": ["raw/auto-memory"]},
    "storage": {"history": "none"},
}


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    return seed(tmp_path / "k", CONFIG, pages={})


def _note(root: Path, name: str, text: str = "", title: str = "") -> None:
    folder = root / "raw" / "auto-memory" / _SCOPE
    folder.mkdir(parents=True, exist_ok=True)
    head = f"---\nname: {title or name[:-3]}\ntype: feedback\n---\n\n"
    (folder / name).write_text(f"{head}{text or f'A note from {name[:-3]}.'}\n", encoding="utf-8")


def _note_plain(root: Path, name: str, part: str) -> None:
    """A note whose title and text do not say its own file name."""
    _note(root, name, f"The kettle note, {part} part.", title="Kettle")


@pytest.fixture
def compile_(root: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """The merge step alone, over *clusters* of file names with the ids their members give."""

    def compile_(*clusters: list[str]) -> None:
        rows = [
            {
                "cluster_id": "home-"
                + hashlib.sha1("\n".join(sorted(c)).encode()).hexdigest()[:8],
                "member_paths": [f"{_SCOPE}/{name}" for name in c],
                "centroid_score": 0.95,
            }
            for c in clusters
        ]
        (root / "raw" / "_librarian-clusters.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        assert compile_store(root, Model({}), monkeypatch, retire=False, merge_only=True) == 0

    return compile_


def _pages(root: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in (root / "wiki").glob("auto-*.md")}


def _refs(page: str) -> set[str]:
    return {ref.rpartition("/")[2] for ref in member_refs(parse_frontmatter(page)[1])}


def test_a_memory_that_joins_keeps_the_page_name(root: Path, compile_) -> None:
    for name in (BLUE, DOOR):
        _note(root, name)
    compile_([BLUE])
    assert list(_pages(root)) == [OLD]

    compile_([BLUE, DOOR])
    compile_([BLUE, DOOR])

    pages = _pages(root)
    assert list(pages) == [OLD]
    assert _refs(pages[OLD]) == {BLUE, DOOR}
    meta, body = parse_frontmatter(pages[OLD])
    assert meta["name"] == "blue-kettle-shed"
    assert "Kept from" not in body


def test_memories_with_flagged_file_names_keep_the_page_name(root: Path, compile_) -> None:
    for name, part in ((BLUE, "blue"), (PHONE, "first"), (PHONE_TOO, "second")):
        _note_plain(root, name, part)
    compile_([BLUE, PHONE])
    (first,) = _pages(root)

    compile_([BLUE, PHONE, PHONE_TOO])

    pages = _pages(root)
    assert list(pages) == [first]
    assert "4155550" not in first + pages[first]
    assert "The kettle note, second part." in pages[first]


@pytest.mark.parametrize("other_name", [DOOR, PHONE], ids=["plain", "flagged"])
def test_the_page_of_another_cluster_with_the_same_words_is_left(
    root: Path, compile_, other_name: str
) -> None:
    _note(root, other_name, "The other kettle is red.", title="Kettle")
    compile_([other_name])
    (theirs,) = _pages(root).items()
    mine = theirs[0].removeprefix("auto-").replace("-", "_")  # the same words
    _note(root, mine, "Mine.", title="Kettle")

    compile_([mine], [other_name])

    pages = _pages(root)
    assert "The other kettle is red." in pages[theirs[0]]
    assert "Mine." not in pages[theirs[0]]
    assert any("Mine." in text for text in pages.values())


def test_a_page_of_memories_that_are_gone_is_not_written_over(root: Path, compile_) -> None:
    _note(root, BLUE, "The kettle was blue.")
    compile_([BLUE])
    before = _pages(root)[OLD]
    (root / "raw" / "auto-memory" / _SCOPE / BLUE).unlink()
    _note(root, "project_blue_kettle_shed.md", "A new shed.")

    compile_(["project_blue_kettle_shed.md"])

    pages = _pages(root)
    assert pages[OLD] == before
    assert len(pages) == 2


def test_a_page_with_a_member_of_another_cluster_is_not_taken(root: Path, compile_) -> None:
    for name in (BLUE, DOOR, "feedback_kettle_door_lid.md"):
        _note(root, name)
    compile_([BLUE, DOOR])
    (first,) = _pages(root)
    before = _pages(root)[first]

    # DOOR moved on: the old page is neither cluster's own.
    compile_([BLUE, "feedback_kettle_door_lid.md"], [DOOR])

    pages = _pages(root)
    assert pages[first] == before
    assert len(pages) == 3


def test_of_two_old_pages_the_one_that_holds_both_is_used(root: Path, compile_) -> None:
    third = "feedback_kettle_door_lid.md"
    for name in (BLUE, DOOR, third):
        _note(root, name)
    compile_([BLUE])
    first = _pages(root)[OLD]
    (root / "wiki" / OLD).unlink()
    compile_([BLUE, DOOR])  # as a run before this change left it
    (second,) = _pages(root)
    (root / "wiki" / OLD).write_text(first, encoding="utf-8")

    compile_([BLUE, DOOR, third])

    pages = _pages(root)
    assert set(pages) == {OLD, second}
    assert pages[OLD] == first
    assert _refs(pages[second]) == {BLUE, DOOR, third}


def test_of_two_old_pages_with_different_members_neither_is_used(root: Path, compile_) -> None:
    third = "feedback_kettle_door_lid.md"
    for name in (BLUE, DOOR, third):
        _note(root, name)
    compile_([BLUE], [DOOR])
    before = _pages(root)

    compile_([BLUE, DOOR, third])

    pages = _pages(root)
    assert {name: pages[name] for name in before} == before
    assert len(pages) == 3


@pytest.mark.parametrize("joins", [DOOR, PHONE], ids=["plain", "flagged"])
def test_text_the_owner_added_stays_when_a_memory_joins(root: Path, compile_, joins: str) -> None:
    third = "feedback_kettle_door_lid.md"
    _note(root, BLUE)
    _note_plain(root, joins, "joined")
    _note_plain(root, third, "last")
    compile_([BLUE])
    added = "Owner: check the lid.\n\n```text\nlid: tin\n\nspout: brass\n```"
    page = root / "wiki" / OLD
    page.write_text(page.read_text(encoding="utf-8") + f"\n{added}\n", encoding="utf-8")

    for cluster in ([BLUE, joins], [BLUE, joins], [BLUE, joins, third]):
        compile_(cluster)
        (text,) = _pages(root).values()
        assert text.count(added) == 1
        assert text.count("A note from feedback_kettle_shed_blue.") == 1
        assert added not in "".join(member_sections(parse_frontmatter(text)[1])[1:])


@pytest.mark.parametrize("gone", [DOOR, PHONE], ids=["plain", "flagged"])
@pytest.mark.parametrize("edited", [False, True], ids=["not edited", "edited"])
def test_the_text_of_a_memory_that_is_gone_goes(
    root: Path, compile_, gone: str, edited: bool
) -> None:
    third = "feedback_kettle_door_lid.md"
    for name, part in ((BLUE, "blue"), (gone, "secret"), (third, "last")):
        _note_plain(root, name, part)
    compile_([BLUE, gone])
    ((name, text),) = _pages(root).items()
    assert "secret part" in text
    if edited:
        head, mark, rest = text.partition("## From `")
        (root / "wiki" / name).write_text(f"{head}Owner: a lid.\n\n{mark}{rest}", "utf-8")
    (root / "raw" / "auto-memory" / _SCOPE / gone).unlink()

    compile_([BLUE, third])

    (text,) = (page for page in _pages(root).values() if third in _refs(page))
    assert "last part" in text and "secret part" not in text
    assert ("Owner: a lid." in text) == edited


def test_what_a_memory_no_longer_says_goes_from_a_page_nobody_edited(root: Path, compile_) -> None:
    _note(root, BLUE, "The kettle is blue.\n\nThe safe is behind it.")
    _note(root, DOOR)
    compile_([BLUE])
    _note(root, BLUE, "The kettle is blue.")

    compile_([BLUE, DOOR])

    (text,) = _pages(root).values()
    assert "The kettle is blue." in text and "safe" not in text
    assert "Kept from" not in text


def test_a_memory_heading_in_a_code_block_is_text() -> None:
    def page(quoted: str) -> str:
        return f"## From `s/a.md`\n\nSee:\n\n~~~~\n~~~\n## From `{quoted}`\n~~~~\n\nDone.\n"

    assert merge_mod._edited_sections(page("x/a.md"), page("x/b.md")) == {"## From `s/a.md`"}
    assert member_refs(page("x/a.md")) == ["s/a.md"]


def test_a_code_block_left_open_takes_in_no_other_memory() -> None:
    body = merge_mod.synthesize_body(
        [("s", "a.md", "Run:\n\n```\nls"), ("s", "b.md", "```\npwd\n```")]
    )
    assert member_refs(body) == ["s/a.md", "s/b.md"]
    # A page written before has no closing line: its headings still count.
    old = "## From `s/a.md`\n\n```\nls\n\n## From `s/b.md`\n\nText.\n"
    assert member_refs(old) == ["s/a.md", "s/b.md"]


def test_a_run_that_keeps_the_raw_files_keeps_one_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = root / "raw" / "auto-memory" / _SCOPE
    shared = "The kettle in the shed is blue and stays on the second shelf by the door."

    for turn, name in enumerate((BLUE, DOOR)):
        _write_am(folder, name, name=name[:-3], session="s-1", turn=turn, body=shared)
        assert compile_store(root, Model({}), monkeypatch, retire=False) == 0
        assert list(_pages(root)) == [OLD]

    assert len(_refs(_pages(root)[OLD])) == 1  # the two say the same
    assert "feedback_kettle_door_shelf" in parse_frontmatter(_pages(root)[OLD])[0]["aliases"]
