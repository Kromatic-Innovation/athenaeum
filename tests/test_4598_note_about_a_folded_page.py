# SPDX-License-Identifier: Apache-2.0
"""An update of a folded page goes to the page it was folded into (athenaeum#4598), batch
and live."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.models import EntityIndex
from athenaeum.name_mentions import Namesakes
from athenaeum.storage import content_reader_for
from tests.store_support import scratch_store, wiki_index
from tests.test_4573_two_updates_of_one_page import (  # noqa: F401 - fixtures used by name
    BOATS,
    NORTH,
    Corpus,
    _open_stores,
    corpus,
)

AFTER, BEFORE = "zold9999", "aaaa0000"


def _fold(corpus: Corpus, uid: str, into: str, name: str = "Old Firm") -> Path:  # noqa: F811
    """A page that was folded *into* another; its file name has *uid* unless that is ``""``."""
    slug = name.lower().replace(" ", "-")
    page = corpus.root / "wiki" / (f"{uid}-{slug}.md" if uid else f"{slug}.md")
    page.write_text(
        f"---\n{f'uid: {uid}' if uid else 'source: test'}\ntype: company\nname: {name}\n"
        f"status: folded\nfolded_into: {into}\nembedded: false\n---\n\nOld text.\n"
    )
    return page


def _questions(corpus: Corpus) -> str:  # noqa: F811
    path = corpus.root / "wiki" / "_pending_questions.md"
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("returned", [True, False], ids=["from the classifier", "from the note"])
@pytest.mark.parametrize("alias", [True, False], ids=["alias", "no alias"])
@pytest.mark.parametrize("uid", [AFTER, BEFORE, ""], ids=["after", "before", "no uid"])
def test_the_text_goes_to_the_page_it_was_folded_into(
    corpus: Corpus, uid: str, alias: bool, returned: bool  # noqa: F811
) -> None:
    if alias:
        text = corpus.page.read_text().replace("aliases:\n", "aliases:\n- Old Firm\n")
        corpus.page.write_text(text)
    folded = _fold(corpus, uid, "acme1234-acme-corp")
    before = folded.read_bytes()
    corpus.note("The old one paints boats.\n" if returned else "Old Firm paints boats.\n")
    corpus.found = [("Old Firm", BOATS)] if returned else []
    assert corpus.run() == 0
    assert corpus.count(BOATS) == 1
    assert folded.read_bytes() == before
    assert not corpus.notes()
    assert BOATS not in _questions(corpus)


def test_a_note_with_the_uid_of_the_folded_page(corpus: Corpus) -> None:  # noqa: F811
    folded = _fold(corpus, AFTER, "acme1234-acme-corp")
    before = folded.read_bytes()
    corpus.note(f"---\nuid: {AFTER}\n---\nOld Firm paints boats.\n")
    assert corpus.run() == 0
    assert corpus.count(BOATS) == 1
    assert folded.read_bytes() == before


def test_the_last_of_several_folds_gets_the_text(corpus: Corpus) -> None:  # noqa: F811
    pages = [
        _fold(corpus, AFTER, "bbbb0000-middle-firm"),
        _fold(corpus, "bbbb0000", "acme1234-acme-corp", "Middle Firm"),
    ]
    before = [page.read_bytes() for page in pages]
    corpus.note("Old Firm paints boats.\n")
    assert corpus.run() == 0
    assert corpus.count(BOATS) == 1
    assert [page.read_bytes() for page in pages] == before


def test_both_names_in_one_note_are_two_updates_of_one_page(corpus: Corpus) -> None:  # noqa: F811
    _fold(corpus, AFTER, "acme1234-acme-corp")
    corpus.found = [("Acme Corp", NORTH), ("Old Firm", BOATS)]
    assert corpus.run() == 0
    assert [corpus.count(NORTH), corpus.count(BOATS)] == [1, 1]


ADDRESS = "info@old-firm.example.com"


@pytest.mark.parametrize("by", ["uid", "address"])
def test_a_request_not_to_email_marks_the_page_it_was_folded_into(
    corpus: Corpus, by: str  # noqa: F811
) -> None:
    folded = _fold(corpus, AFTER, "acme1234-acme-corp")
    folded.write_text(folded.read_text().replace("status:", f"aliases:\n- {ADDRESS}\nstatus:"))
    before = folded.read_bytes()
    uid = f"---\nuid: {AFTER}\n---\n" if by == "uid" else ""
    corpus.note(f"{uid}Do not email {ADDRESS}.\n")
    assert corpus.run() == 0
    assert corpus.count("do_not_email: true") == 1
    assert folded.read_bytes() == before


def test_source_handles_go_to_the_page_it_was_folded_into(corpus: Corpus) -> None:  # noqa: F811
    folded = _fold(corpus, AFTER, "acme1234-acme-corp")
    before = folded.read_bytes()
    corpus.note("---\ntype: company\nname: Old Firm\nlinkedin_url: linkedin.com/company/x\n---\n")
    assert corpus.run() == 0
    assert corpus.count("linkedin.com/company/x") >= 1
    assert folded.read_bytes() == before


@pytest.mark.parametrize("into", ["gone0000-gone", "", "zold9999-old-firm", "bbbb0000-other"])
def test_a_fold_that_ends_at_no_page_asks(corpus: Corpus, into: str) -> None:  # noqa: F811
    """A page that is gone, no page, the page itself, and two that name each other."""
    pages = [_fold(corpus, AFTER, into), _fold(corpus, "bbbb0000", "zold9999-old-firm", "Other")]
    before = [page.read_bytes() for page in pages]
    corpus.note("Old Firm paints boats.\n")
    assert corpus.run() == 0
    assert "Old Firm paints boats." in _questions(corpus)
    assert [page.read_bytes() for page in pages] == before
    assert corpus.count(BOATS) == 0
    assert not corpus.merges


def _index(tmp_path: Path, pages: dict[str, str]) -> Any:
    wiki = tmp_path / "k" / "wiki"
    wiki.mkdir(parents=True)
    for name, head in pages.items():
        (wiki / f"{name}.md").write_text(f"---\n{head}\n---\n\nText.\n")
    return wiki_index(wiki, reader=content_reader_for(wiki.parent))


FOLDED = "uid: z1\nname: Old\nstatus: folded\nfolded_into: {}"


def _target(index: EntityIndex) -> str | None:
    page = index.page_for_update("z1")
    return None if page is None else page.stem


@pytest.mark.parametrize("into", ["a1-acme", "acme", "Acme", "a1"])
def test_what_a_fold_can_say(tmp_path: Path, into: str) -> None:
    index = _index(tmp_path, {"a1-acme": "uid: a1\nname: Acme", "z1-old": FOLDED.format(into)})
    assert _target(index) == "a1-acme"
    assert index.uid_for_update("z1") == "a1"


def test_two_pages_that_a_short_name_can_mean_are_none(tmp_path: Path) -> None:
    pages = {"a1-acme": "uid: a1\nname: A", "b1-acme": "uid: b1\nname: B"}
    index = _index(tmp_path, pages | {"z1-old": FOLDED.format("acme")})
    assert _target(index) is None
    assert index.uid_for_update("z1") == "z1"


def test_a_generated_page_gets_no_text_of_a_folded_one(tmp_path: Path) -> None:
    pages = {"auto-acme": "type: auto-memory\nname: A", "z1-old": FOLDED.format("auto-acme")}
    assert _target(_index(tmp_path, pages)) is None


def test_a_page_that_is_not_folded_keeps_its_name(tmp_path: Path) -> None:
    pages = {"a1-acme": "uid: a1\nname: Acme", "b1-old": "uid: b1\nname: Old"}
    index = _index(tmp_path, pages | {"z1-old": FOLDED.format("a1-acme")})
    found = index.lookup("old")
    assert found is not None and found.uid == "b1"


def test_the_folded_name_of_a_person_is_no_other_person(tmp_path: Path) -> None:
    person = "type: person\n"
    index = _index(
        tmp_path,
        {
            "a1-ada": f"{person}uid: a1\nname: Ada",
            "z1-ada-quill": person + FOLDED.format("a1-ada").replace("Old", "Ada Quill"),
        },
    )
    assert Namesakes("Ada Quill met Ada Lark.", index).of("z1") == ("Ada Lark",)


def test_a_cached_index_follows_folds_too(tmp_path: Path) -> None:
    from athenaeum.entity_index_cache import load_entity_index as cached

    _index(tmp_path, {"a1-acme": "uid: a1\nname: Acme", "z1-old": FOLDED.format("a1-acme")})
    root = tmp_path / "k"
    with scratch_store(root) as store:
        for _ in range(2):
            found = cached(store, tmp_path / "cache", reader=content_reader_for(root))
            assert _target(found) == "a1-acme"


def _folded_page(wiki: Path, name: str, *, more: str = "", merged: str = "", body: str) -> None:
    source = f"field_sources:\n  body: claude:tier3-merge:m:{merged}\n" if merged else ""
    (wiki / f"{name}.md").write_text(
        f"---\nuid: {name[:2]}\nname: {name}\nstatus: folded\nfolded_into: a1-acme\n"
        f"{more}{source}---\n\n{body}\n"
    )


def test_doctor_names_folded_pages_with_text_of_later_notes(tmp_path: Path) -> None:
    from athenaeum.doctor import check_folded_page_text
    from athenaeum.merge_provenance import record_merge_provenance

    wiki = tmp_path / "k" / "wiki"
    wiki.mkdir(parents=True)
    undo = "fold_body_undo: u1\n"
    _folded_page(wiki, "b1-stub", more=undo, body="")
    _folded_page(wiki, "c1-stub-with-text", more=undo, body=BOATS)
    _folded_page(wiki, "d1-before", merged="2026-03-01", body="Old.")
    _folded_page(wiki, "e1-after", merged="2026-03-09", body=BOATS)
    _folded_page(wiki, "f1-same-day", merged="2026-03-05", body="Old.")
    _folded_page(wiki, "g1-no-record", merged="2026-03-09", body="Old.")
    _folded_page(wiki, "h1-by-hand", body="Old.")
    (wiki / "a1-acme.md").write_text("---\nuid: a1\nname: Acme\n---\n\nIt folded.\n")
    record_merge_provenance(
        wiki,
        merge_id="m1",
        write_kind="fold-into-existing",
        canonical_slug="a1-acme",
        source_paths=[],
        ts=datetime(2026, 3, 5, tzinfo=timezone.utc),
        folded_sources=[f"wiki/{n}.md" for n in ("d1-before", "e1-after", "f1-same-day")],
    )
    with scratch_store(tmp_path / "k") as store:
        result = check_folded_page_text(store)
    assert result.status == "warn"
    assert result.detail == (
        "2 folded page(s) with text added after the fold, 2 where that cannot be told: "
        "c1-stub-with-text.md, e1-after.md, f1-same-day.md, g1-no-record.md"
    )
    assert "folded_into" in result.fix


def test_doctor_has_nothing_to_say_without_such_pages(tmp_path: Path) -> None:
    from athenaeum.doctor import check_folded_page_text

    with scratch_store(tmp_path / "k") as store:
        assert check_folded_page_text(store).status == "ok"
