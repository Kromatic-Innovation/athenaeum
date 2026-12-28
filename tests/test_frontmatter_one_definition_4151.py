# SPDX-License-Identifier: Apache-2.0
"""Every reader and writer agrees on where frontmatter ends (athenaeum#4151)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from athenaeum import (
    intake,
    memory_class_backfill,
    page_description,
    page_recompile,
    schema_migrate,
    subject_population,
)
from athenaeum.access import source
from athenaeum.access.context import cli as cli_context
from athenaeum.cli import main as cli_main
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.storage import Ref, RunLock, facade_for
from tests.conftest import init_git_repo


def _shapes(*lines: str) -> dict[str, str]:
    head = "\n".join(["---", *lines, "---"])
    return {
        "newline": head + "\n",
        "no-newline": head,
        "trailing-spaces": head + "   ",
        "crlf": head.replace("\n", "\r\n"),
    }


SHAPES = list(_shapes("a: 1"))


def test_the_package_has_one_frontmatter_pattern() -> None:
    src = Path(source.__file__).resolve().parents[1]
    copies = [
        str(p.relative_to(src))
        for p in src.rglob("*.py")
        if re.search(r"---\\s\*\\r\?\\n", p.read_text(encoding="utf-8"))
    ]
    assert copies == ["models.py"]


# -- the access label: a trust boundary -----------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("other", [[], ["name: x"]], ids=["label-only", "with-keys"])
def test_strip_label_removes_exactly_what_read_label_reads(shape: str, other: list[str]) -> None:
    text = _shapes(*other, "athenaeum_source: {v: 1, submitter: caller}")[shape]
    assert source.read_label(text) == {"v": 1, "submitter": "caller"}

    clean, had = source.strip_label(text)

    assert had
    assert source.read_label(clean) is None
    assert parse_frontmatter(clean)[0] == ({"name": "x"} if other else {})


@pytest.mark.parametrize("shape", SHAPES)
def test_a_rewrite_of_a_legacy_item_cannot_add_a_caller_label(shape: str) -> None:
    stored = _shapes("name: x")[shape].encode()
    data = _shapes("name: x", "athenaeum_source: {submitter: caller}")[shape].encode()

    out = source.stamper(None, None).carry(cli_context(), Ref("raw", "s/a.md"), data, stored)

    assert b"athenaeum_source" not in out
    assert parse_frontmatter(out.decode())[0] == {"name": "x"}


@pytest.mark.parametrize("shape", SHAPES)
def test_a_label_goes_inside_the_block_never_on_top_of_it(shape: str) -> None:
    out = source._insert_markdown(_shapes("name: x")[shape], {"v": 1})

    meta, body = parse_frontmatter(out)
    assert meta == {"name": "x", "athenaeum_source": {"v": 1}}
    assert body == ""


# -- modules that used to skip a page ending at its closing delimiter -----------

PAGE = "---\nuid: aa11\ntype: person\nname: Ada Example\n---"


def _same_after_newline(insert) -> None:  # type: ignore[no-untyped-def]
    without, with_newline = insert(PAGE), insert(PAGE + "\n")
    assert without is not None
    assert without + "\n" == with_newline
    assert parse_frontmatter(without)[0]["uid"] == "aa11"


def test_schema_migrate_handles_a_page_that_ends_the_file() -> None:
    _same_after_newline(lambda t: schema_migrate.insert_schema_fields(t, 2, {}))


def test_memory_class_backfill_handles_a_page_that_ends_the_file() -> None:
    _same_after_newline(lambda t: memory_class_backfill.insert_memory_class(t, "semantic"))
    found = [
        memory_class_backfill._classify_page(Path("a.md"), t, include_retired=False)[0]
        for t in (PAGE, PAGE + "\n")
    ]
    assert found[0] == found[1]


def test_page_description_handles_a_page_that_ends_the_file() -> None:
    _same_after_newline(lambda t: page_description.insert_description(t, "A person."))
    found = [
        page_description._triage_page(Path("a.md"), t, include_retired=False)[0]
        for t in (PAGE, PAGE + "\n")
    ]
    assert found[0] == found[1]


def test_subject_population_handles_a_page_that_ends_the_file() -> None:
    _same_after_newline(lambda t: subject_population.insert_subject(t, "ada-example"))


def test_page_recompile_handles_a_page_that_ends_the_file() -> None:
    for text in ("---\nname: [unclosed\n---", "---\nname: [unclosed\n---\n"):
        assert page_recompile._frontmatter_block_is_malformed(text)


def test_intake_handles_a_page_that_ends_the_file(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "seed.md").write_text("seed\n", encoding="utf-8")
    init_git_repo(root)
    declared = []
    written = []
    for name, end in (("a.md", ""), ("b.md", "\n")):
        path = root / "wiki" / name
        path.write_text(f"---\nintake_format: 2\n---{end}", encoding="utf-8")
        declared.append(intake._declared_prose_format(path))
        with RunLock(root) as lock:
            assert intake.persist_recovered_origin_session_id(path, "s-1", lock=lock)
        written.append(path.read_text(encoding="utf-8").rstrip("\n"))
    assert declared == [(True, 2), (True, 2)]
    assert written[0] == written[1]


# -- propose-fold -----------------------------------------------------------------

CANONICAL = "---\nuid: aa11\nname: Ada Example\ntype: person\naccess: private\n---"


def _propose(tmp_path: Path, draft: str) -> tuple[int, Path]:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "ada-example.md").write_text(CANONICAL, encoding="utf-8")
    (wiki / "ada-a.md").write_text(
        "---\nuid: bb22\nname: Ada A\ntype: person\n---\n", encoding="utf-8"
    )
    init_git_repo(root)
    draft_file = tmp_path / "draft.md"
    draft_file.write_text(draft, encoding="utf-8")
    argv = ["decisions", "propose-fold", "--path", str(root), "--into", "ada-example"]
    argv += ["--source", "ada-a", "--draft-file", str(draft_file), "--apply"]
    return cli_main(argv), wiki


def test_a_body_only_draft_keeps_the_frontmatter_of_a_page_that_ends_the_file(
    tmp_path: Path,
) -> None:
    rc, wiki = _propose(tmp_path, "Merged prose.\n")
    assert rc == 0
    merges = wiki / "_pending_merges.md"
    store = facade_for(wiki.parent)
    assert resolve_merge(merges, parse_pending_merges(merges)[0].id, "approve", store=store)["ok"]

    meta, body = parse_frontmatter((wiki / "ada-example.md").read_text(encoding="utf-8"))

    assert (meta["uid"], meta["name"], meta["type"], meta["access"]) == (
        "aa11",
        "Ada Example",
        "person",
        "private",
    )
    assert body == "Merged prose.\n"


@pytest.mark.parametrize("uid", ["uid: zz99\n", ""], ids=["other-uid", "no-uid"])
def test_a_full_page_draft_that_ends_the_file_still_needs_the_canonical_uid(
    tmp_path: Path, uid: str
) -> None:
    rc, wiki = _propose(tmp_path, f"---\n{uid}name: Ada Example\n---")

    assert rc != 0
    assert not (wiki / "_pending_merges.md").exists()
