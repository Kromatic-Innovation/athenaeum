# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#3538 -- generic section headings and plural roles are not entities."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.generic_headings import (
    is_generic_heading_name,
    is_plural_role_name,
    normalize_heading_name,
)
from athenaeum.models import ClassifiedEntity, RawFile
from athenaeum.page_recompile import find_recompile_candidates
from athenaeum.page_recompile_generic import (
    find_generic_heading_pages,
    flag_generic_heading_pages,
)
from athenaeum.storage import load_entity_index
from athenaeum.tiers import (
    CreateNameRejectedError,
    gate_create_name_classifications,
    tier1_programmatic_match,
    validate_create_name,
)


def _c(name: str, *, is_new: bool = True, entity_type: str = "concept") -> ClassifiedEntity:
    return ClassifiedEntity(
        name=name,
        entity_type=entity_type,
        tags=[],
        access="internal",
        is_new=is_new,
        existing_uid=None if is_new else "uid-x",
        observations="obs",
    )


# AC5: matching rule -- exact normalized full name.
@pytest.mark.parametrize(
    "name", ["Open Questions", "open-questions", "  The Open Questions: ", "SUMMARY", "Next Steps"]
)
def test_generic_headings_match(name: str) -> None:
    assert is_generic_heading_name(name)


@pytest.mark.parametrize(
    "name",
    ["Workshop", "Workshop Labs", "Notes App", "Summary Statistics Inc", "Open Questions Inc"],
)
def test_names_containing_a_heading_word_do_not_match(name: str) -> None:
    assert not is_generic_heading_name(name)


def test_list_is_configurable() -> None:
    cfg = {
        "librarian": {
            "generic_heading_names": ["Hot Takes"],
            "generic_heading_allowlist": ["Notes"],
        }
    }
    assert is_generic_heading_name("hot takes", cfg)
    assert not is_generic_heading_name("Notes", cfg)
    assert is_generic_heading_name("Summary", cfg)


def test_normalize_drops_article_and_punctuation() -> None:
    assert normalize_heading_name("The Key_Takeaways!") == "key takeaways"


# AC1: create path.
def test_validate_create_name_rejects_heading() -> None:
    with pytest.raises(CreateNameRejectedError):
        validate_create_name("Open Questions", None, entity_type="reference")


def test_gate_drops_heading_and_keeps_real_entities() -> None:
    out = gate_create_name_classifications(
        [
            _c("Open Questions"),
            _c("Ada Lovelace", entity_type="person"),
            _c("Notes", entity_type="product"),
        ],
        "raw.md",
        config={"librarian": {"generic_heading_allowlist": ["Notes"]}},
    )
    assert out.rejected == ("Open Questions",)
    assert [k.name for k in out.kept] == ["Ada Lovelace", "Notes"]
    assert out.escalations == ()


# AC5 counter-example through the gate.
def test_gate_keeps_named_thing_containing_heading_word() -> None:
    out = gate_create_name_classifications(
        [_c("Workshop", entity_type="company"), _c("Notes App", entity_type="product")], "raw.md"
    )
    assert out.rejected == ()
    assert [k.name for k in out.kept] == ["Workshop", "Notes App"]


# AC2: matching an existing page by name.
def test_gate_drops_match_to_existing_heading_page() -> None:
    out = gate_create_name_classifications([_c("Open Questions", is_new=False)], "raw.md")
    assert out.rejected == ("Open Questions",)
    assert out.kept == []


def test_tier1_skips_generic_heading_page(tmp_path: Path, content_reader) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    idx = load_entity_index(wiki, reader=content_reader)
    idx._by_name["open questions"] = ("uid-1", wiki / "a.md")
    idx._by_name["ada lovelace"] = ("uid-2", wiki / "b.md")
    p = tmp_path / "raw" / "note.md"
    p.parent.mkdir()
    content = "Open Questions about Ada Lovelace and Ada Lovelace again."
    p.write_text(content, encoding="utf-8")
    raw = RawFile(path=p, source="raw", timestamp="", uuid8="", reader=content_reader)
    names = {n for n, _, _ in tier1_programmatic_match(raw, idx)}
    assert "ada lovelace" in names
    assert "open questions" not in names


# AC4: plural roles are not people.
@pytest.mark.parametrize(
    "name",
    [
        "Acme co-Presidents",
        "the team",
        "Founders",
        "Acme Directors",
        "Acme leadership team",
        "Leadership",
    ],
)
def test_plural_roles_detected(name: str) -> None:
    assert is_plural_role_name(name)


@pytest.mark.parametrize(
    "name",
    ["Ada Lovelace", "Jane President", "Acme Team Lead", "Jane Board", "Bob Team", "Sam Staff"],
)
def test_individuals_are_not_plural_roles(name: str) -> None:
    assert not is_plural_role_name(name)


def test_plural_role_not_minted_as_person_but_ok_as_other_type() -> None:
    out = gate_create_name_classifications(
        [
            _c("Acme co-Presidents", entity_type="person"),
            _c("Acme Partners", entity_type="company"),
        ],
        "raw.md",
    )
    assert out.rejected == ("Acme co-Presidents",)
    assert [k.name for k in out.kept] == ["Acme Partners"]


# AC3: repair mechanism.
def _page(wiki: Path, fname: str, name: str, uid: str) -> None:
    (wiki / fname).write_text(
        f"---\nname: {name}\nuid: {uid}\ntype: reference\n---\n\n# {name}\n\nbody\n",
        encoding="utf-8",
    )


def test_repair_scan_is_dry_run_then_flags_for_recompile(
    tmp_path: Path, open_test_store
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _page(wiki, "bdb94bb3-open-questions.md", "Open Questions", "bdb94bb3")
    _page(wiki, "11111111-workshop.md", "Workshop", "11111111")
    found = find_generic_heading_pages(str(wiki))
    assert [p.uid for p in found] == ["bdb94bb3"]
    assert "needs_split" not in (wiki / "bdb94bb3-open-questions.md").read_text()
    store = open_test_store.for_directory(wiki).store
    assert find_recompile_candidates(store).candidates == ()

    assert flag_generic_heading_pages(found) == 1
    assert "needs_split: true" in (wiki / "bdb94bb3-open-questions.md").read_text()
    assert [c.uid for c in find_recompile_candidates(store).candidates] == ["bdb94bb3"]
    assert "needs_split" not in (wiki / "11111111-workshop.md").read_text()
    # idempotent
    assert flag_generic_heading_pages(find_generic_heading_pages(str(wiki))) == 0


def test_cli_generic_headings_dry_run_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    (tmp_path / "wiki").mkdir()
    _page(tmp_path / "wiki", "a-open-questions.md", "Open Questions", "aaaa1111")
    assert main(["recompile", "generic-headings", "--path", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["flagged"] == 0 and len(data["pages"]) == 1
    assert "needs_split" not in (tmp_path / "wiki" / "a-open-questions.md").read_text()
    assert (
        main(["recompile", "generic-headings", "--path", str(tmp_path), "--apply", "--json"]) == 0
    )
    assert json.loads(capsys.readouterr().out)["flagged"] == 1
    assert "needs_split: true" in (tmp_path / "wiki" / "a-open-questions.md").read_text()
