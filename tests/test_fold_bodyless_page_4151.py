# SPDX-License-Identifier: Apache-2.0
"""Folding a page that has no body keeps the surviving page readable (athenaeum#4151)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from athenaeum import merge_resolution, storage
from athenaeum._cmd_repair import add_repair_subparser
from athenaeum.merge_provenance import read_merge_provenance
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import (
    has_unreadable_frontmatter,
    parse_frontmatter,
    parse_frontmatter_selective,
)
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.unfold import UNFOLD_DIRECT, UNFOLD_QUEUED, unfold_page
from tests.conftest import init_git_repo

CANONICAL = "---\nuid: aa11\ntype: person\nname: Ada Example\nrole: analyst\n---\n"
SRC_A = "---\nuid: bb22\ntype: person\nname: Ada A Example\n---\n"
SRC_B = "---\nuid: cc33\ntype: person\nname: Ada B Example\n---\n"
DRAFT = CANONICAL.rstrip("\n")


@pytest.fixture(autouse=True)
def _owner() -> Any:
    with acting_as(RequestContext.system("cli")):
        yield


def _setup(tmp_path: Path, *, canonical: str = CANONICAL) -> tuple[Any, Path]:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "ada-example.md").write_text(canonical, encoding="utf-8")
    (wiki / "src-a.md").write_text(SRC_A, encoding="utf-8")
    (wiki / "src-b.md").write_text(SRC_B, encoding="utf-8")
    init_git_repo(root)
    return storage.facade_for(root), wiki


def _approve(store: Any, wiki: Path, draft: str) -> dict[str, Any]:
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Ada Example",
        sources=[str(wiki / "src-a.md"), str(wiki / "src-b.md")],
        rationale="same person",
        draft_merged_body=draft,
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    pm_id = parse_pending_merges(merges)[0].id
    return resolve_merge(merges, pm_id, "approve", store=store)


def _aliases(wiki: Path) -> list[str]:
    return parse_frontmatter((wiki / "ada-example.md").read_text("utf-8"))[0]["aliases"]


def _give_alias(page: Path, alias: str) -> None:
    text = page.read_text(encoding="utf-8")
    page.write_text(text.replace("---\n", f"---\naliases:\n- {alias}\n", 1), encoding="utf-8")


def _delimiters(text: str) -> int:
    return sum(1 for line in text.splitlines() if line == "---")


@pytest.mark.parametrize(
    ("canonical", "draft"),
    [
        (CANONICAL, DRAFT),
        (CANONICAL, DRAFT + "\n"),
        (CANONICAL + "Prose about Ada.\n", CANONICAL + "Prose about Ada."),
    ],
    ids=["no-line-break", "one-line-break", "with-body"],
)
def test_fold_keeps_one_readable_frontmatter_block(
    tmp_path: Path, canonical: str, draft: str
) -> None:
    store, wiki = _setup(tmp_path, canonical=canonical)

    result = _approve(store, wiki, draft)

    assert result["ok"], result
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert {"uid", "type", "name", "role", "aliases"} <= set(meta)
    assert meta["uid"] == "aa11"
    assert _delimiters(text) == 2
    assert not body.lstrip().startswith("---")
    assert text.endswith("\n")


BROKEN = "---\nuid: aa11\nname: [unclosed\n---\n"


def test_the_rejection_stamp_is_not_stacked_on_an_unreadable_page(tmp_path: Path) -> None:
    _store, wiki = _setup(tmp_path, canonical=BROKEN)
    page = wiki / "ada-example.md"

    assert not merge_resolution._add_merge_rejection_declaration(page, "Other", wiki)
    assert page.read_text(encoding="utf-8") == BROKEN


def test_a_page_stored_unreadable_refuses_the_fold_and_puts_the_canonical_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    real = merge_resolution.write_text
    armed = [True]

    def stores_other_bytes(path: Path, text: str, **kwargs: Any) -> str:
        if Path(path) == canonical and armed.pop() if armed else False:
            text = BROKEN
        return real(path, text, **kwargs)

    monkeypatch.setattr(merge_resolution, "write_text", stores_other_bytes)

    result = _approve(store, wiki, DRAFT)

    assert not result["ok"] and result["error_code"] == "fold_unreadable_frontmatter", result
    assert canonical.read_text(encoding="utf-8") == CANONICAL
    assert (wiki / "src-a.md").read_text(encoding="utf-8") == SRC_A
    assert not read_merge_provenance(wiki)


def test_an_edit_right_after_step_one_is_not_overwritten_by_the_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    real = merge_resolution.write_text
    armed = [True]

    def someone_edits_after(path: Path, text: str, **kwargs: Any) -> str:
        version = real(path, text, **kwargs)
        if Path(path) == canonical and armed:
            armed.pop()
            canonical.write_text(BROKEN, encoding="utf-8")
        return version

    monkeypatch.setattr(merge_resolution, "write_text", someone_edits_after)

    result = _approve(store, wiki, DRAFT)

    assert not result["ok"] and "left as it is" in result["message"], result
    assert canonical.read_text(encoding="utf-8") == BROKEN


@pytest.mark.parametrize("alias", ["\u6771\u4eac", "Tokyo"], ids=["non-latin", "latin"])
def test_an_alias_the_page_already_had_survives_unfolding_a_source_that_shares_it(
    tmp_path: Path, alias: str
) -> None:
    canonical_text = CANONICAL.replace("---\n", f"---\naliases:\n- {alias}\n", 1)
    store, wiki = _setup(tmp_path, canonical=canonical_text)
    _give_alias(wiki / "src-a.md", alias)
    assert _approve(store, wiki, canonical_text)["ok"]
    assert read_merge_provenance(wiki)[-1]["aliases_added"] == ["src-a", "src-b"]

    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_DIRECT

    assert _aliases(wiki) == [alias, "src-b"]


def test_two_non_latin_aliases_are_both_carried(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    _give_alias(wiki / "src-a.md", "\u6771\u4eac")
    _give_alias(wiki / "src-b.md", "\u5927\u962a")
    assert _approve(store, wiki, DRAFT)["ok"]

    assert _aliases(wiki) == ["src-a", "src-b", "\u6771\u4eac", "\u5927\u962a"]


def test_a_name_a_still_folded_source_also_carries_stays(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    _give_alias(wiki / "src-a.md", "Shared")
    _give_alias(wiki / "src-b.md", "Shared")
    assert _approve(store, wiki, DRAFT)["ok"]

    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_DIRECT

    assert _aliases(wiki) == ["src-b", "Shared"]


def test_a_formatting_edit_between_two_unfolds_queues_the_second(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]
    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_DIRECT
    edited = canonical.read_text(encoding="utf-8").replace("role: analyst", "role:   'analyst'")
    canonical.write_text(edited, encoding="utf-8")

    assert unfold_page(wiki / "src-b.md", store=store).action == UNFOLD_QUEUED
    assert canonical.read_text(encoding="utf-8") == edited


def test_a_source_with_a_single_alias_string_carries_it_and_takes_it_back(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    page = wiki / "src-a.md"
    page.write_text(SRC_A.replace("---\n", "---\naliases: solo-name\n", 1), encoding="utf-8")
    assert _approve(store, wiki, DRAFT)["ok"]
    assert _aliases(wiki) == ["src-a", "src-b", "solo-name"]

    unfold_page(page, store=store)

    assert _aliases(wiki) == ["src-b"]
    assert parse_frontmatter(page.read_text(encoding="utf-8"))[0]["aliases"] == "solo-name"


def test_a_surviving_pages_single_alias_string_is_kept(tmp_path: Path) -> None:
    canonical_text = CANONICAL.replace("---\n", "---\naliases: own-solo\n", 1)
    store, wiki = _setup(tmp_path, canonical=canonical_text)
    assert _approve(store, wiki, DRAFT)["ok"]  # the draft omits aliases
    assert _aliases(wiki) == ["own-solo", "src-a", "src-b"]

    unfold_page(wiki / "src-a.md", store=store)
    assert _aliases(wiki) == ["own-solo", "src-b"]
    unfold_page(wiki / "src-b.md", store=store)

    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == canonical_text


def test_a_source_made_unreadable_mid_fold_is_not_tombstoned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, wiki = _setup(tmp_path)
    real = merge_resolution.rewrite_inbound_wikilinks

    def edit_then_rewrite(*args: Any, **kwargs: Any) -> Any:
        (wiki / "src-a.md").write_text(BROKEN, encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(merge_resolution, "rewrite_inbound_wikilinks", edit_then_rewrite)

    result = _approve(store, wiki, DRAFT)

    assert result["ok"], result
    assert (wiki / "src-a.md").read_text(encoding="utf-8") == BROKEN
    assert result["folded_sources"] == [str(wiki / "src-b.md")]


@pytest.mark.parametrize(
    "edit",
    [("role: analyst", "role:   'analyst'"), ("\n---\n", "\n---\n\n")],
    ids=["quoting", "blank-line"],
)
@pytest.mark.parametrize("after_first", [True, False], ids=["between", "before"])
def test_a_formatting_edit_is_never_overwritten(
    tmp_path: Path, edit: tuple[str, str], after_first: bool
) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]
    if after_first:
        unfold_page(wiki / "src-a.md", store=store)
    text = canonical.read_text(encoding="utf-8")
    head, sep, tail = text.rpartition(edit[0])
    assert sep
    canonical.write_text(head + edit[1] + tail, encoding="utf-8")

    if not after_first:
        unfold_page(wiki / "src-a.md", store=store)
    unfold_page(wiki / "src-b.md", store=store)

    assert edit[1] in canonical.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "draft",
    [
        "---\nuid: aa11\nname: [unclosed\n---\n",
        "---\nuid: aa11\nname: never closed\n",
        "---\naliases:\n- x\n---\n---\nuid: aa11\n---\n",
    ],
    ids=["bad-yaml", "unterminated", "already-stacked"],
)
def test_fold_refuses_an_unreadable_draft_and_writes_nothing(tmp_path: Path, draft: str) -> None:
    store, wiki = _setup(tmp_path)
    before = {p.name: p.read_bytes() for p in wiki.glob("[!_]*.md")}

    result = _approve(store, wiki, draft)

    assert not result["ok"]
    assert result["error_code"] == "fold_unreadable_frontmatter", result
    assert {p.name: p.read_bytes() for p in wiki.glob("[!_]*.md")} == before


def _fold_one(store: Any, wiki: Path, source: str, target: str, name: str) -> None:
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name=name,
        sources=[str(wiki / f"{source}.md")],
        rationale="same person",
        draft_merged_body=(wiki / f"{target}.md").read_text(encoding="utf-8"),
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    pending = [pm for pm in parse_pending_merges(merges) if pm.merge_target_name == name]
    result = resolve_merge(merges, pending[-1].id, "approve", store=store)
    assert result["ok"], result


def test_a_source_pages_own_aliases_travel_with_it_and_come_back(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    (wiki / "src-b.md").write_text(
        "---\naliases:\n- Ada Example\nuid: cc33\ntype: person\nname: Src B\n---\n",
        encoding="utf-8",
    )
    _fold_one(store, wiki, "src-a", "src-b", "Src B")

    _fold_one(store, wiki, "src-b", "ada-example", "Ada Example")

    meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert sorted(meta["aliases"]) == ["src-a", "src-b"]  # never its own name

    assert unfold_page(wiki / "src-b.md", store=store).action == UNFOLD_DIRECT

    assert canonical.read_text(encoding="utf-8") == CANONICAL


def test_unfolding_one_source_takes_back_only_its_aliases(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    for name, alias in (("src-a", "Ay"), ("src-b", "Bee")):
        page = wiki / f"{name}.md"
        text = page.read_text(encoding="utf-8")
        page.write_text(
            text.replace("---\n", f"---\naliases:\n- {alias}\n", 1), encoding="utf-8"
        )
    assert _approve(store, wiki, DRAFT)["ok"]
    meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert meta["aliases"] == ["src-a", "src-b", "Ay", "Bee"]

    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_DIRECT

    meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert meta["aliases"] == ["src-b", "Bee"]
    assert unfold_page(wiki / "src-b.md", store=store).action == UNFOLD_DIRECT
    assert canonical.read_text(encoding="utf-8") == CANONICAL


def test_unfolding_two_sources_one_at_a_time_restores_the_surviving_page(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]

    first = unfold_page(wiki / "src-a.md", store=store)

    assert first.action == UNFOLD_DIRECT, first
    meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert meta["aliases"] == ["src-b"]
    assert meta["uid"] == "aa11"

    second = unfold_page(wiki / "src-b.md", store=store)

    assert second.action == UNFOLD_DIRECT, second
    assert canonical.read_text(encoding="utf-8") == CANONICAL
    for name, text in (("src-a.md", SRC_A), ("src-b.md", SRC_B)):
        assert parse_frontmatter((wiki / name).read_text("utf-8"))[0] == parse_frontmatter(text)[0]


def test_the_last_of_two_unfolds_restores_the_pre_image_not_just_the_aliases(
    tmp_path: Path,
) -> None:
    store, wiki = _setup(tmp_path)
    assert _approve(store, wiki, CANONICAL + "Merged prose.\n")["ok"]

    unfold_page(wiki / "src-a.md", store=store)
    second = unfold_page(wiki / "src-b.md", store=store)

    assert second.details["canonical"] == "restored"
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == CANONICAL


def test_an_edit_between_two_unfolds_queues_the_second_and_keeps_the_edit(
    tmp_path: Path,
) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]
    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_DIRECT
    edited = canonical.read_text(encoding="utf-8") + "A later note.\n"
    canonical.write_text(edited, encoding="utf-8")

    second = unfold_page(wiki / "src-b.md", store=store)

    assert second.action == UNFOLD_QUEUED, second
    assert canonical.read_text(encoding="utf-8") == edited


def test_an_alias_added_by_hand_is_not_mistaken_for_an_untouched_page(tmp_path: Path) -> None:
    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]
    edited = canonical.read_text(encoding="utf-8").replace("- src-a\n", "- src-a\n- by-hand\n")
    canonical.write_text(edited, encoding="utf-8")

    assert unfold_page(wiki / "src-a.md", store=store).action == UNFOLD_QUEUED
    assert canonical.read_text(encoding="utf-8") == edited


def test_last_unfold_without_a_pre_image_still_drops_the_aliases(tmp_path: Path) -> None:
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.merge_provenance import read_merge_provenance

    store, wiki = _setup(tmp_path)
    canonical = wiki / "ada-example.md"
    assert _approve(store, wiki, DRAFT)["ok"]
    record = read_merge_provenance(wiki)[-1]
    (resolve_cache_dir(None) / "undo" / f"{record['canonical_pre_fold_undo']}.undo").unlink()

    unfold_page(wiki / "src-a.md", store=store)
    unfold_page(wiki / "src-b.md", store=store)

    meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert "aliases" not in meta
    assert meta["uid"] == "aa11"


@pytest.mark.parametrize("text", ["---\nuid: aa11\n---", "---\r\nuid: aa11\r\n---  "])
def test_frontmatter_that_ends_the_file_parses(text: str) -> None:
    assert parse_frontmatter(text) == ({"uid": "aa11"}, "")
    assert parse_frontmatter_selective(text, ["uid"]) == ({"uid": "aa11"}, "")


def test_a_block_pushed_down_by_blank_lines_is_read() -> None:
    text = "\n\n---\nuid: aa11\n---\n"
    assert not has_unreadable_frontmatter(text)
    assert parse_frontmatter(text) == ({"uid": "aa11"}, "")
    assert has_unreadable_frontmatter("\n\n---\nuid: [aa11\n---\n")


def test_a_closing_line_with_more_text_is_still_not_a_delimiter() -> None:
    text = "---\nuid: aa11\n---x"
    assert parse_frontmatter(text) == ({}, text)


STACKED = (
    "---\naliases:\n- src-a\n- src-b\nmerge_rejected_with:\n- other\n---\n"
    "---\nuid: aa11\ntype: person\nname: Ada Example\naliases:\n- ada\n---"
)


def _repair(wiki: Path, *extra: str) -> int:
    parser = argparse.ArgumentParser()
    add_repair_subparser(parser.add_subparsers())
    args = parser.parse_args(
        [
            "repair",
            "--stacked-frontmatter",
            "--knowledge-root",
            str(wiki.parent),
            "--wiki-root",
            str(wiki),
            *extra,
        ]
    )
    return args.func(args)


def test_repair_stacked_frontmatter_is_a_dry_run_by_default_then_merges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _store, wiki = _setup(tmp_path, canonical=STACKED)
    page = wiki / "ada-example.md"

    assert _repair(wiki) == 2
    assert page.read_text(encoding="utf-8") == STACKED
    assert "ada-example.md" in capsys.readouterr().out

    assert _repair(wiki, "--apply") == 0
    text = page.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta == {
        "uid": "aa11",
        "type": "person",
        "name": "Ada Example",
        "aliases": ["ada", "src-a", "src-b"],
        "merge_rejected_with": ["other"],
    }
    assert body == ""
    assert _delimiters(text) == 2
    assert (wiki / "src-a.md").read_text(encoding="utf-8") == SRC_A
    assert _repair(wiki) == 0


def test_repair_reports_and_leaves_a_stack_it_does_not_recognise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "---\nuid: zz\nname: Outer\n---\n---\nuid: aa11\nname: Inner\n---\n"
    _store, wiki = _setup(tmp_path, canonical=other)

    assert _repair(wiki) == 2
    assert _repair(wiki, "--apply") == 1

    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == other
    assert "ada-example.md" in capsys.readouterr().err


@pytest.mark.parametrize(
    "page",
    [
        "---\naliases:\n- x\n---\n---\nNote: not a page\n---\n",
        "---\ntags:\n- a\n---\n---\nuid: aa11\n---\n",
    ],
    ids=["inner-has-no-identity", "outer-has-another-key"],
)
def test_repair_leaves_a_shape_a_fold_never_wrote(tmp_path: Path, page: str) -> None:
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 1
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == page


def test_repair_writes_lf(tmp_path: Path) -> None:
    _store, wiki = _setup(tmp_path)
    page = wiki / "ada-example.md"
    page.write_bytes(STACKED.replace("\n", "\r\n").encode() + b"\r\nBody.\r\n")

    assert _repair(wiki, "--apply") == 0
    assert b"\r" not in page.read_bytes()


# athenaeum#4198: stacks a lossless merge exists for, and why a page is refused.


def _block(text: str) -> str:
    return "---\n" + text + "---\n"


@pytest.mark.parametrize(
    "lower",
    ["", "uid: aa11\nname: Ada Example\ntype: person\n"],
    ids=["lower-without-identity", "lower-with-identity"],
)
def test_repair_merges_blocks_with_equal_shared_keys(tmp_path: Path, lower: str) -> None:
    page = (
        _block(
            "subject: ada\nmemory_class: fact\nvalid_from: 2026-01-02\n"
            "aliases:\n- ada\n- a-one\n"
        )
        + _block(lower + "subject: ada\naliases:\n- a-two\n- ada\nsources:\n- s1\n")
        + "\nBody.\n"
    )
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta.pop("aliases") == ["a-two", "ada", "a-one"]
    assert meta.pop("subject") == "ada"
    assert meta.pop("memory_class") == "fact"
    assert str(meta.pop("valid_from")) == "2026-01-02"
    assert meta.pop("sources") == ["s1"]
    assert meta == parse_frontmatter(_block(lower))[0]
    assert body == "Body.\n"
    assert _delimiters(text) == 2


@pytest.mark.parametrize(
    "upper", ["aliases:\n- src-a\n", "aliases: src-a\n"], ids=["list", "scalar"]
)
@pytest.mark.parametrize("own", ["ada", "2024"], ids=["word", "digits"])
def test_repair_keeps_a_single_value_aliases(tmp_path: Path, upper: str, own: str) -> None:
    page = _block(upper) + _block(f"uid: aa11\nname: Ada Example\naliases: {own}\n")
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    meta, _ = parse_frontmatter((wiki / "ada-example.md").read_text(encoding="utf-8"))
    assert meta["aliases"] == [own, "src-a"]


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (
            _block("subject: ada\naliases:\n- x\n") + _block("uid: aa11\nsubject: bea\n"),
            "differing values for shared key 'subject'",
        ),
        (
            _block("aliases:\n- x\nsubject: 1\n") + _block("uid: aa11\nsubject: true\n"),
            "differing values for shared key 'subject'",
        ),
        (
            _block("aliases:\n- x\ntags:\n- a\n") + _block("uid: aa11\ntags: a\n"),
            "differing values for shared key 'tags'",
        ),
        (
            _block("aliases:\n  k: v\n") + _block("uid: aa11\naliases:\n- a\n"),
            "'aliases' holds a value that is not a name",
        ),
        (
            _block("tags:\n- a\n") + _block("uid: aa11\n"),
            "not one a fold stacked",
        ),
        (
            _block("- a\n") + _block("uid: aa11\n"),
            "not a readable mapping",
        ),
    ],
    ids=["scalar", "number-vs-bool", "list-vs-scalar", "alias-map", "unrelated", "not-a-map"],
)
def test_repair_names_why_it_refuses_a_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], page: str, reason: str
) -> None:
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 1
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == page
    line = next(x for x in capsys.readouterr().err.splitlines() if "ada-example.md" in x)
    assert reason in line


def test_repair_reports_every_unresolved_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = _block("tags:\n- a\n") + _block("uid: aa11\n")
    _store, wiki = _setup(tmp_path)
    for n in range(25):
        (wiki / f"refused-{n:02d}.md").write_text(refused, encoding="utf-8")

    assert _repair(wiki) == 2
    lines = [x for x in capsys.readouterr().err.splitlines() if "not one a fold stacked" in x]
    assert len(lines) == 25


@pytest.mark.parametrize(
    "rest",
    ["\nBody.\n", "\n\n\nBody.\n", "Body.\n", "\n", ""],
    ids=["one-blank-line", "three-blank-lines", "none", "blank-only", "ends-at-delimiter"],
)
def test_repair_keeps_the_body_exactly(tmp_path: Path, rest: str) -> None:
    page = _block("aliases:\n- x\n") + _block("uid: aa11\nname: Ada Example\n") + rest
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    assert _delimiters(text) == 2
    assert text.split("\n---\n", 1)[1] == rest


# athenaeum#4198: a page's own block is never folded into what follows it.

PAGE = "uid: aa11\ntype: note\nname: Ada Example\ntags:\n- a\n"


@pytest.mark.parametrize(
    "page",
    [
        _block(PAGE) + "\n" + _block("type: note\ntags:\n- b\n") + "Body.\n",
        _block(PAGE) + "\n" + _block("tags:\n- b\n") + "Body.\n",
        _block(PAGE) + "\n" + _block("type: note\n") + "Body.\n",
        _block(PAGE) + "\n" + _block("Some prose: between two rules\n") + "Body.\n",
        _block("subject: ada\n") + "\n" + _block("subject: ada\n") + "Body.\n",
        _block("subject: ada\naliases:\n- x\n") + "\n" + _block("subject: ada\n"),
        _block("subject: ada\naliases:\n- x\n") + "\n" + _block("type: note\n"),
    ],
    ids=[
        "example-in-body",
        "body-block-shares-only-tags",
        "body-block-of-only-type",
        "prose-between-rules",
        "no-identity-above-an-example",
        "names-but-no-identity-above-an-example",
        "names-but-no-identity-above-a-type-example",
    ],
)
def test_repair_leaves_a_healthy_page_alone(tmp_path: Path, page: str) -> None:
    _store, wiki = _setup(tmp_path, canonical=page)

    _repair(wiki, "--apply")

    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == page


@pytest.mark.parametrize(
    "lower",
    [PAGE, "subject: ada\naliases:\n- ada\n"],
    ids=["lower-with-identity", "lower-with-names-only"],
)
def test_repair_merges_the_fold_block_and_keeps_an_example_in_the_body(
    tmp_path: Path, lower: str
) -> None:
    example = "\n" + _block("type: person\ntags:\n- b\n") + "Body.\n"
    page = _block("aliases:\n- x\n") + "\n" + _block(lower) + example
    _store, wiki = _setup(tmp_path, canonical=page)

    # The example still reads as a stacked block, so the page is not counted as merged.
    assert _repair(wiki, "--apply") == 1
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    assert text.split("\n---\n", 1)[1] == example
    meta, _ = parse_frontmatter(text)
    assert "x" in meta["aliases"]
    assert meta.get("type") != "person"


@pytest.mark.parametrize(
    ("upper", "lower", "reason"),
    [
        (
            "aliases:\n- x\nsubject: a\nsubject: b\n",
            "uid: aa11\nsubject: b\n",
            "repeats the key 'subject'",
        ),
        ("aliases:\n- x\n", "uid: aa11\nmeta:\n  k: 1\n  k: 2\n", "repeats the key 'k'"),
        ("aliases:\n- x\n", "uid: aa11\ncode: 01234\n", "'code'"),
        ("aliases:\n- x\n", "uid: aa11\nat: 12:30\n", "'at'"),
        ("aliases:\n- x\n", "uid: aa11\nversion: 1.10\n", "'version'"),
        ("aliases:\n- x\n", "uid: 0012\n", "'uid'"),
        ("aliases:\n- 007\n", "uid: aa11\n", "'aliases'"),
        ("aliases:\n- x\n", "uid: aa11\nseen: 2026-01-02T10:00:00Z\n", "'seen'"),
        ("aliases:\n- x\nflags:\n- 1\n", "uid: aa11\nflags: true\n", "'flags'"),
    ],
    ids=[
        "duplicate-key",
        "duplicate-nested-key",
        "leading-zero",
        "sexagesimal",
        "trailing-zero",
        "octal-uid",
        "octal-alias",
        "timestamp",
        "strict-types",
    ],
)
def test_repair_refuses_rather_than_change_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], upper: str, lower: str, reason: str
) -> None:
    page = _block(upper) + _block(lower)
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 1
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == page
    assert reason in capsys.readouterr().err


def test_repair_unions_other_lists_in_order_without_repeats(tmp_path: Path) -> None:
    page = _block("aliases:\n- x\nsources:\n- s3\n- s1\n") + _block(
        "uid: aa11\nsources:\n- s1\n- s2\n"
    )
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    meta, _ = parse_frontmatter((wiki / "ada-example.md").read_text(encoding="utf-8"))
    assert meta["sources"] == ["s1", "s2", "s3"]


def test_repair_merges_three_stacked_blocks(tmp_path: Path) -> None:
    page = (
        _block("merge_rejected_with:\n- m2\n")
        + _block("aliases:\n- b\nmerge_rejected_with: m1\n")
        + _block("uid: aa11\nname: Ada Example\naliases:\n- a\n")
        + "Body.\n"
    )
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta["aliases"] == ["a", "b"]
    assert meta["merge_rejected_with"] == ["m2", "m1"]
    assert body == "Body.\n"
    assert _delimiters(text) == 2


def test_repair_never_leaves_a_page_a_second_run_would_merge_further(tmp_path: Path) -> None:
    page = (
        _block("aliases:\n- x\nsubject: ada\nmemory_class: m\n")
        + _block("subject: ada\naliases:\n- ada\n")
        + "\n"
        + _block("type: person\nmemory_class: m\n")
        + "Body.\n"
    )
    _store, wiki = _setup(tmp_path, canonical=page)

    _repair(wiki, "--apply")
    first = (wiki / "ada-example.md").read_text(encoding="utf-8")
    _repair(wiki, "--apply")

    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == first
    assert first.endswith(_block("type: person\nmemory_class: m\n") + "Body.\n")


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ("uid: aa11\n|type: person\n", "the top block names a page itself"),
        ("subject: ada\n|uid: aa11\n", "the top block holds no names"),
        ("aliases:\n- x\n|note: n\n", "the block below is neither a page nor a fold's block"),
        ("aliases:\n- x\nsubject: a\n|uid: aa11\n", "share no key"),
    ],
    ids=["top-is-a-page", "top-has-no-names", "below-is-not-a-block", "no-shared-key"],
)
def test_repair_names_why_it_left_a_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], page: str, reason: str
) -> None:
    upper, lower = page.split("|")
    text = _block(upper) + _block(lower)
    _store, wiki = _setup(tmp_path, canonical=text)

    _repair(wiki, "--apply")

    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == text
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    ("upper", "reason"),
    [
        ("aliases:\n- x\nbase: &b\n  k: 1\nmore:\n  <<: *b\n", "YAML this repair cannot rewrite"),
        ("aliases:\n- x\nloop: &a\n- *a\n", "YAML this repair cannot rewrite"),
        ("aliases:\n- x\nk: !!pairs\n- a: 1\n", "would not read back the same"),
    ],
    ids=["merge-key", "recursive-anchor", "pairs"],
)
def test_repair_reports_a_page_it_cannot_rewrite_and_goes_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], upper: str, reason: str
) -> None:
    bad = _block(upper + "subject: ada\n") + _block("uid: aa11\nsubject: ada\n")
    _store, wiki = _setup(tmp_path, canonical=bad)
    later = wiki / "zed-example.md"
    later.write_text(_block("aliases:\n- z\n") + _block("uid: bb22\n"), encoding="utf-8")

    assert _repair(wiki, "--apply") == 1
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == bad
    assert later.read_text(encoding="utf-8").count("---\n") == 2
    assert reason in capsys.readouterr().err


def test_repair_reports_a_page_still_stacked_as_partly_merged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    below = _block("uid: aa11\n") + "Body.\n"
    page = _block("aliases:\n- x\n") + _block("aliases:\n- y\nnote: n\n") + below
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 1
    text = (wiki / "ada-example.md").read_text(encoding="utf-8")
    assert text.endswith(below)
    assert parse_frontmatter(text)[0]["aliases"] == ["y", "x"]
    output = capsys.readouterr()
    assert "merged: 0" in output.out
    assert "partly merged" in output.err


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ("note: a\n", "note: b\n", "'note'"),
        ("flags:\n  a: 1\n", "flags:\n  a: true\n", "'flags'"),
    ],
    ids=["upper-blocks-disagree", "nested-type"],
)
def test_repair_refuses_when_two_upper_blocks_disagree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], first: str, second: str, reason: str
) -> None:
    page = (
        _block("aliases:\n- x\n" + first)
        + _block("aliases:\n- y\n" + second)
        + _block("uid: aa11\naliases:\n- z\n")
    )
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 1
    assert (wiki / "ada-example.md").read_text(encoding="utf-8") == page
    assert reason in capsys.readouterr().err


def test_repair_keeps_a_date_alias_as_text(tmp_path: Path) -> None:
    page = _block("aliases:\n- 2026-01-02\n") + _block("uid: aa11\naliases: 2026-03-04\n")
    _store, wiki = _setup(tmp_path, canonical=page)

    assert _repair(wiki, "--apply") == 0
    meta, _ = parse_frontmatter((wiki / "ada-example.md").read_text(encoding="utf-8"))
    assert meta["aliases"] == ["2026-03-04", "2026-01-02"]
