# SPDX-License-Identifier: Apache-2.0
"""A block YAML cannot read gives its type only when one plain line says it, and nothing else
could (athenaeum#4576). In every other case the file counts as private, as before. Everything
here is invented.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import raw_screening, storage
from athenaeum.doctor import check_held_notes, check_raw_values_in_history
from athenaeum.storage import load_config
from tests.privacy_support import opened, page
from tests.test_page_rules import git
from tests.test_routed_type_pages import NEW, WHOLE, cache, store_with

__all__ = ["cache"]

#: Not YAML: the value has ``: `` in it, or starts with a backtick.
COLON = "description: Kettle: how it boils"
TICK = "description: `kettle` boils"


def block(*lines: str, end: str = "---\n\nText.\n") -> str:
    return "---\n" + "\n".join(lines) + "\n" + end


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    return store_with(tmp_path, WHOLE)


def _private(root: Path, text: str, name: str = "raw/sessions/a.md") -> bool:
    return storage.gives_private_type(load_config(root), name, text)


PLAIN = {
    "colon": block("name: Tea", COLON, "type: concept"),
    "backtick": block("name: Tea", TICK, "type: concept"),
    "type-first": block("type: concept", COLON),
    "comment-line": block("# a remark", COLON, "type: concept"),
    "blank-lines": block(COLON, "", "type: concept", "", "name: Tea"),
    "fields-inside": block(COLON, "metadata:", "  session: one", "type: concept"),
    "text-block": block(COLON, "summary: |", "  Some lines.", "  More.", "type: concept"),
    "closed-quotes": block(COLON, 'name: "Tea"', "tags: [a, b]", "type: concept"),
    "windows": block(COLON, "type: concept").replace("\n", "\r\n"),
    "hyphen": block(COLON, "type: auto-memory"),
}


@pytest.mark.parametrize("how", PLAIN)
def test_one_plain_line_decides(root: Path, how: str) -> None:
    text = PLAIN[how]
    assert storage.raw_file_types("sessions/a.md", text)[1] is True
    assert not _private(root, text)


@pytest.mark.parametrize("how", PLAIN)
def test_one_plain_line_decides_for_a_private_type_too(root: Path, how: str) -> None:
    said = PLAIN[how].replace("concept", "person").replace("auto-memory", "person")
    assert _private(root, said)


#: Each hides ``person``, or leaves a doubt about the type. All stay private.
ATTACKS = {
    "no-type": block(COLON),
    "no-value": block(COLON, "type:"),
    "null": block(COLON, "type: null"),
    "tilde": block(COLON, "type: ~"),
    "yes": block(COLON, "type: yes"),
    "number": block(COLON, "type: 12"),
    "quoted": block(COLON, 'type: "concept"'),
    "quoted-single": block(COLON, "type: 'concept'"),
    "quote-left-open": block(COLON, 'type: "concept'),
    "two-words": block(COLON, "type: concept person"),
    "list": block(COLON, "type: [concept, person]"),
    "list-below": block(COLON, "type:", "- person"),
    "map": block(COLON, "type: {person: true}"),
    "comma": block(COLON, "type: concept, person"),
    "comment-behind": block(COLON, "type: concept # person"),
    "comment-close-by": block(COLON, "type: concept#person"),
    "anchor": block(COLON, "type: &a concept"),
    "alias": block("kind: &a person", COLON, "type: *a"),
    "tag": block(COLON, "type: !!str concept"),
    "text-block-value": block(COLON, "type: |", "  person"),
    "folded-value": block(COLON, "type: >-", "  person"),
    "value-goes-on": block(COLON, "type: concept", "  person"),
    "value-goes-on-after-a-blank": block(COLON, "type: concept", "", "  person"),
    "value-goes-on-after-a-tab": block(COLON, "type: concept", "\tperson"),
    "twice": block(COLON, "type: concept", "type: person"),
    "twice-other-first": block("type: person", COLON, "type: concept"),
    "twice-the-same": block(COLON, "type: concept", "type: concept"),
    "other-case": block(COLON, "type: concept", "TYPE: person"),
    "full-width": block(COLON, "type: concept", "\uff54\uff59\uff50\uff45: person"),
    "invisible": block(COLON, "type: concept", "ty\u200bpe: person"),
    "quoted-key": block(COLON, "type: concept", '"type": person'),
    "quoted-key-only": block(COLON, '"type": concept'),
    "escaped-key": block(COLON, "type: concept", '"\\x74ype": person'),
    "explicit-key": block(COLON, "type: concept", "? type", ": person"),
    "explicit-key-inside": block(
        COLON, "type: concept", "metadata:", "  ? type # a remark", "  : person"
    ),
    "comment-before-the-colon": block(
        COLON, "type: concept", "metadata:", "  {type # a remark", "  : person}"
    ),
    "comments-before-the-colon": block(
        COLON, "type: concept", "metadata:", "  ? type", "  # one", "  # two", "  : person"
    ),
    "space-before-colon": block(COLON, "type: concept", "type : person"),
    "entity-type": block(COLON, "type: concept", "entity_type: person"),
    "in-metadata": block(COLON, "type: concept", "metadata:", "  type: person"),
    "in-metadata-only": block(COLON, "metadata:", "  type: concept"),
    "in-braces": block(COLON, "type: concept", "metadata: {type: person}"),
    "merged": block("base: &b {type: person}", COLON, "<<: *b", "type: concept"),
    "indented": block(COLON, " type: concept"),
    "all-indented": block("  " + COLON, "  type: concept"),
    "in-a-text-block": block("type: person", "summary: |", "  type: concept", COLON),
    "only-in-a-text-block": block(COLON, "summary: |", "  type: concept"),
    "in-an-open-quote": block('name: "Tea', "type: concept", 'more: x"', COLON),
    "in-an-open-single-quote": block("name: 'Tea", "type: concept", "more: x'", COLON),
    "in-an-open-list": block("tags: [a,", "type: concept", "more: x]", COLON),
    "in-an-open-map": block("tags: {a: 1,", "type: concept", "more: x}", COLON),
    "in-a-tagged-map": block("tags: !!map {a: 1,", "type: concept", "more: x}", COLON),
    "in-an-anchored-map": block("tags: &t {a: 1,", "type: concept", "more: x}", COLON),
    "a-lone-quote": block('name: "', "type: concept", COLON),
    "a-line-of-text": block(COLON, "type: concept", "person"),
    "a-list-item": block(COLON, "type: concept", "- person"),
    "a-document-end": block(COLON, "type: concept", "...", "kind: person"),
    "a-directive": block("%YAML 1.1", COLON, "type: concept"),
    "other-line-end": block(COLON, "type: concept\u2028kind: person"),
    "old-mac-line-end": block(COLON, "type: concept\rkind: person"),
    "next-line-sign": block(COLON, "summary: x\x85kind: y", "type: concept"),
    "tab-before-value": block(COLON, "type:\tconcept"),
    "no-space": block(COLON, "type:concept"),
    "never-closed": "---\n" + COLON + "\ntype: concept\n\nText.\n",
    "closed-by-more-than-a-line": block(COLON, "type: concept", end="--- person\n---\n\nText.\n"),
    "a-second-block": block(COLON, "type: concept", end="---\n" + block("type: person")),
    "a-second-block-with-no-type": block(COLON, "type: concept", end="---\n" + block("name: Kit")),
    "a-second-broken-block": block(
        COLON, "type: concept", end="---\n" + block("type: person", TICK)
    ),
    "a-second-block-from-the-end-of-the-first": block(
        COLON, "type: concept", end=block("type: person")
    ),
    "a-second-untyped-block-from-the-end": block(
        COLON, "type: concept", end=block("name: Kit")
    ),
    "a-second-broken-block-from-the-end": block(
        COLON, "type: concept", end=block("type: person", TICK)
    ),
    "a-second-block-below-a-heading": block(
        COLON, "type: concept", end="---\n# Kit\n" + block("type: person")
    ),
    "space-in-the-quotes": block(COLON, "type: concept", "metadata:", '  "type ": person'),
    "tab-in-the-quotes": block(COLON, "type: concept", "metadata:", '  "type\t": person'),
    "wide-space-in-the-quotes": block(
        COLON, "type: concept", "metadata:", "  'type\u00a0': person"
    ),
    "line-end-in-the-quotes": block(
        COLON, "type: concept", "metadata:", '  ? "type', '    "', "  : person"
    ),
    "key-by-alias": block(COLON, "type: concept", "metadata:", "  kind: &k type", "  *k : person"),
    "key-by-alias-in-braces": block(
        COLON, "type: concept", "metadata: {a: &k type, *k : person}"
    ),
    "value-by-alias-elsewhere": block("who: &w person", COLON, "type: concept"),
    "json": '{"type": "person", "text": "x",,}\n',
}


@pytest.mark.parametrize("how", ATTACKS)
def test_whatever_leaves_a_doubt_stays_private(root: Path, how: str) -> None:
    assert _private(root, ATTACKS[how])


@pytest.mark.parametrize("how", ATTACKS)
def test_a_page_that_leaves_a_doubt_is_found(root: Path, how: str) -> None:
    (root / "wiki" / NEW).write_text(ATTACKS[how], encoding="utf-8", newline="")
    with opened(root) as store:
        assert storage.private_type_in_wiki(store, load_config(root)) == NEW


def test_the_start_of_a_memory_files_name_still_counts(root: Path) -> None:
    text = PLAIN["colon"]
    assert not _private(root, text, "raw/auto-memory/scope/concept_tea.md")
    assert _private(root, text, "raw/auto-memory/scope/person_tea.md")


def test_a_first_block_that_can_be_read_still_counts(root: Path) -> None:
    second = block(COLON, "type: concept")
    assert _private(root, "---\ntype: person\nname: Kit\n---\n" + second)
    assert not _private(root, "---\ntype: auto-memory\nname: Kit\n---\n" + second)


def test_a_block_behind_the_part_that_is_read_first_counts(root: Path) -> None:
    """Of a page only the start is read, unless what was read leaves a doubt."""
    first = block(COLON, "filler: " + "x" * 8100, "type: concept", end="---\n")
    assert len(first) < 1 << 13
    text = first + "\n" * ((1 << 13) - len(first)) + block("type: person")
    (root / "wiki" / NEW).write_text(text, encoding="utf-8")
    with opened(root) as store:
        assert storage.private_type_in_wiki(store, load_config(root)) == NEW


def test_a_note_whose_type_is_plain_is_committed_and_shown_again(root: Path) -> None:
    """What one such page cost before: every new note with a type waited for its compile."""
    (root / "wiki" / "tea.md").write_text(PLAIN["colon"], encoding="utf-8")
    with opened(root) as store:
        assert raw_screening._private_types_in_wiki(store, load_config(root)) is False
    (root / "wiki" / "pot.md").write_text(ATTACKS["twice"], encoding="utf-8")
    with opened(root) as store:
        assert raw_screening._private_types_in_wiki(store, load_config(root)) is True


# -- what doctor says --------------------------------------------------------------------------


def _held(root: Path) -> Any:
    with opened(root) as store:
        return check_held_notes(store, load_config(root), root / "wiki")


def test_doctor_names_every_page_that_cannot_be_read_and_what_to_correct(root: Path) -> None:
    names = [f"tea-{n}.md" for n in range(8)]
    for name in names:
        (root / "wiki" / name).write_text(block(COLON), encoding="utf-8")
    told = _held(root)
    assert "the frontmatter of 8 page(s) cannot be read, so each may be" in told.detail
    assert all(f"wiki/{name}" in told.detail for name in names)
    assert "correct the frontmatter" in told.fix
    assert "needs quotes" in told.fix
    assert "move those pages" not in told.fix


def test_doctor_still_says_to_move_a_page_of_the_type(root: Path) -> None:
    (root / "wiki" / NEW).write_text(page("n1", "person", "Kit"), encoding="utf-8")
    told = _held(root)
    assert f"1 page(s) are of a type that is kept in a private place: wiki/{NEW}" in told.detail
    assert "move those pages" in told.fix
    assert "correct the frontmatter" not in told.fix


def test_doctor_names_the_memories_left_out_of_the_compile(root: Path) -> None:
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    broken = block("name: tea", COLON, "metadata:", "  type: feedback")
    (folder / "tea.md").write_text(broken, encoding="utf-8")
    (folder / "pot.md").write_text(block("name: pot", TICK, "type: feedback"), encoding="utf-8")
    (folder / "feedback_cup.md").write_text(broken, encoding="utf-8")
    (folder / "fine.md").write_text(block("name: x", "type: feedback"), encoding="utf-8")
    told = _held(root)
    assert "3 auto-memory file(s) are not compiled" in told.detail
    assert all(f"scope/{name}.md" in told.detail for name in ("tea", "pot", "feedback_cup"))
    assert "fine.md" not in told.detail
    assert "correct the frontmatter" in told.fix


def test_a_memory_corrected_as_told_is_compiled(root: Path) -> None:
    """A ``type:`` outside ``metadata:`` does not make a file a memory, so doctor says what
    does."""
    from athenaeum.intake import discover_auto_memory_files

    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    (folder / "tea.md").write_text(block("name: tea", COLON, "type: feedback"), encoding="utf-8")

    def compiled() -> list[str]:
        with opened(root) as store:
            found = discover_auto_memory_files(
                store, load_config(root), reader=store.content_reader()
            )
        return [each.path.name for each in found]

    assert compiled() == []
    told = _held(root)
    assert "scope/tea.md" in told.detail
    assert "`metadata:` in it has `type: feedback`" in told.fix
    quoted = 'description: "Kettle: how it boils"'
    right = block("name: tea", quoted, "metadata:", "  type: feedback")
    (folder / "tea.md").write_text(right, encoding="utf-8")
    assert compiled() == ["tea.md"]


def test_a_memory_that_is_compiled_all_the_same_is_named_apart(root: Path) -> None:
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    (folder / "feedback_cup.md").write_text(PLAIN["colon"], encoding="utf-8")
    told = _held(root)
    assert "1 other auto-memory file(s) cannot be read: scope/feedback_cup.md" in told.detail
    assert "are not compiled" not in told.detail
    assert "correct the frontmatter" in told.fix


def test_a_page_whose_type_is_plain_is_named_apart(root: Path) -> None:
    (root / "wiki" / "tea.md").write_text(PLAIN["colon"], encoding="utf-8")
    with opened(root) as store:
        raw_screening.screen_raw_intake(store, load_config(root))
    told = _held(root)  # also after a run has looked at the pages
    assert "1 page(s) cannot be read, though their type is known: wiki/tea.md" in told.detail
    assert "committed only once" not in told.detail
    assert "correct the frontmatter" in told.fix


def test_a_broken_page_of_the_type_is_to_be_moved_and_corrected(root: Path) -> None:
    (root / "wiki" / NEW).write_text(block("type: person", COLON), encoding="utf-8")
    told = _held(root)
    assert f"kept in a private place: wiki/{NEW}" in told.detail
    assert f"though their type is known: wiki/{NEW}" in told.detail
    assert "move those pages" in told.fix
    assert "correct the frontmatter" in told.fix


def test_files_in_quarantine_are_named_with_the_id_that_releases_them(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import quarantine

    folder = root / "wiki" / "_quarantine" / "sessions"
    folder.mkdir(parents=True)
    (folder / "old.md").write_text(block(COLON), encoding="utf-8")
    (folder / "plain.md").write_text(PLAIN["colon"], encoding="utf-8")
    record = {"id": "q-1", "quarantine_path": "_quarantine/sessions/old.md"}
    monkeypatch.setattr(quarantine, "list_pending_quarantine", lambda *args, **more: [record])
    told = _held(root)
    assert "2 file(s) in wiki/_quarantine/ cannot be read" in told.detail
    assert "wiki/_quarantine/sessions/old.md (id q-1)" in told.detail
    assert "wiki/_quarantine/sessions/plain.md (no id)" in told.detail
    assert "athenaeum quarantine release --id <id> --apply" in told.fix


def test_a_row_names_twenty_files_and_the_flag_names_all(
    root: Path, tmp_path: Path, capsys: Any
) -> None:
    from athenaeum.cli import main

    for n in range(25):
        (root / "wiki" / f"tea-{n:02}.md").write_text(block(COLON), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    args = ["doctor", "--path", str(root), "--home", str(home)]
    main(args)
    told = capsys.readouterr().out
    assert "wiki/tea-19.md and 5 more (`athenaeum doctor --all-names`)" in told
    assert "tea-20.md" not in told
    main([*args, "--all-names"])
    assert "wiki/tea-24.md" in capsys.readouterr().out


def test_doctor_tells_committed_files_that_cannot_be_read_apart(root: Path) -> None:
    folder = root / "raw" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "typed.md").write_text(page("k", "person", "Kit"), encoding="utf-8")
    (folder / "broken.md").write_text(block(COLON), encoding="utf-8")
    (folder / "plain.md").write_text(PLAIN["colon"], encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "notes")
    with opened(root) as store:
        told = check_raw_values_in_history(load_config(root), store)
    typed, broken = told.detail.split("; the frontmatter of ")
    assert typed.startswith("1 committed raw file(s) give a type kept in a private place")
    assert "raw/sessions/typed.md" in typed
    assert broken.startswith("1 committed raw file(s) cannot be read")
    assert "raw/sessions/broken.md" in broken
    assert "plain.md" not in told.detail
    assert "correct the frontmatter" in told.fix
