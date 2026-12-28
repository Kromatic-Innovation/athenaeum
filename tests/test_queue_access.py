# SPDX-License-Identifier: Apache-2.0
"""Which items a :class:`~athenaeum.queue_access.QueueReader` shows a caller of one location."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, storage
from athenaeum.answers import PendingQuestion, parse_block
from athenaeum.pending_merges import PendingMerge
from athenaeum.queue_access import QueueReader
from athenaeum.request_context import acting_as
from athenaeum.storage import local
from tests.test_access_serve_policy import MAIN, make_knowledge
from tests.test_tools_by_location import _config, _page


class Pages:
    """A store with two pages in the main location and one in the second."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = make_knowledge(tmp_path, None)
        self.wiki, self.side = self.root / "wiki", self.root / "side"
        self.jane = _page(self.wiki, "aaaa0001", "Jane Doe", "x", "person")
        self.john = _page(self.wiki, "aaaa0002", "John Roe", "x", "person")
        self.diary = _page(self.side, "bbbb0001", "Heron Diary", "x", "journal")
        self.store = storage.facade_for(self.root, _config())

    def reader(self, *readable: str) -> QueueReader:
        """What a caller who may read *readable* (the main location) is shown."""
        reader = QueueReader(self.store)
        reader.may_read = lambda name: (  # type: ignore[method-assign]
            name in (readable or (MAIN,)) if name else reader.reads_everything
        )
        return reader

    def question(self, *fields: str, source: str = "notes/a.md", text: str = "t") -> bool:
        return self.reader().shows_question(self.block(*fields, source=source, text=text))

    def block(self, *fields: str, source: str = "notes/a.md", text: str = "t") -> PendingQuestion:
        lines = [f'## [2026-01-02] Entity: "Jane Doe" (from {source})', "- [ ] which?", ""]
        parsed = parse_block("\n".join([*lines, f"**Description**: {text}", *fields]) + "\n")
        assert parsed is not None
        return parsed

    def merge(self, *sources: Any, draft: str = "d", rationale: str = "r") -> bool:
        return self.reader().shows_merge(_merge(*sources, draft=draft, rationale=rationale))


def _merge(*sources: Any, draft: str = "d", rationale: str = "r") -> PendingMerge:
    return PendingMerge(
        id="abc123",
        merge_target_name="t",
        created_at="2026-01-02",
        sources=[str(s) for s in sources],
        rationale=rationale,
        draft_merged_body=draft,
        confidence=0.9,
        resolved=False,
        decision="",
        raw_block="",
    )


@pytest.fixture
def pages(tmp_path: Path) -> Iterator[Pages]:
    local._reset_store_locations()
    with acting_as(access.context.cli()):
        yield Pages(tmp_path)
    local._reset_store_locations()


def _compiled(path: Path | str) -> str:
    return f"**Compiled page**: {path}"


def test_a_question_goes_with_the_page_it_was_raised_over(pages: Pages) -> None:
    assert pages.question(_compiled(pages.jane))
    assert pages.question(_compiled(pages.jane.name))
    assert not pages.question(_compiled(pages.diary))
    assert not pages.question(_compiled(f"../side/{pages.diary.name}"))
    assert not pages.question()


@pytest.mark.parametrize("name", ["aaaa0001-jane-doe.md", "aaaa0001-someone-else.md"])
def test_a_page_that_moved_is_where_it_is_now_too(pages: Pages, name: str) -> None:
    pages.jane.rename(pages.side / name)
    stamp = f"**Page location**: {MAIN}"
    assert not pages.question(_compiled(pages.jane))
    assert not pages.question(stamp, _compiled(pages.jane.name))
    assert not pages.merge(pages.john, pages.jane)
    assert not pages.reader().shows_audit({"sources": [str(pages.jane)]})
    assert not pages.reader().shows_audit({"uids": ["aaaa0001"]})
    assert not pages.question(source=f"comparator:{pages.john.stem}+{pages.jane.stem}")


def test_a_page_with_a_copy_elsewhere_is_in_both_places(pages: Pages) -> None:
    (pages.side / pages.jane.name).write_text(pages.jane.read_text())
    assert not pages.question(_compiled(pages.jane))
    assert not pages.reader().shows_page("aaaa0001")
    # Also when only the uid is the same.
    (pages.side / "aaaa0002-another-name.md").write_text(pages.john.read_text())
    assert not pages.question(_compiled(pages.john))


def test_a_page_that_is_nowhere_cannot_be_placed(pages: Pages) -> None:
    pages.jane.unlink()
    assert not pages.question(f"**Page location**: {MAIN}", _compiled(pages.jane))
    assert not pages.merge(pages.john, pages.jane)
    assert pages.reader(MAIN, "side").shows_question(pages.block(_compiled(pages.jane)))


def test_a_page_moved_into_the_callers_location_needs_both(pages: Pages) -> None:
    old = pages.diary
    old.rename(pages.wiki / old.name)
    assert not pages.question(_compiled(f"../side/{old.name}"))
    assert pages.question(_compiled(old.name))


def test_a_merge_needs_every_source(pages: Pages) -> None:
    assert pages.merge(pages.jane, pages.john)
    assert pages.merge(pages.jane.name, pages.john)
    assert pages.merge(pages.jane.name.upper().replace(".MD", ".md"), pages.john)
    note = pages.root / "raw" / "notes" / "gone.md"
    assert pages.merge(pages.jane, note)
    assert not pages.merge()
    for source in (
        pages.diary,
        pages.diary.name,
        f"side/{pages.diary.name}",
        f"../side/{pages.diary.name}",
        f"other/side/{pages.diary.name}",
        f"side/{pages.diary.name}".upper(),
        "nowhere.md",
    ):
        assert not pages.merge(pages.jane, source), source


def test_text_that_spells_a_refused_folder_holds_an_item_back(pages: Pages) -> None:
    assert not pages.question(_compiled(pages.jane), text=f"see {pages.side}/x")
    assert not pages.merge(pages.jane, draft=f"see {pages.side}/x")
    assert not pages.merge(pages.jane, rationale=f"see {pages.side}/x")
    assert pages.question(_compiled(pages.jane), text=f"see {pages.wiki}/x")


def test_the_stamped_location_is_one_of_the_places(pages: Pages) -> None:
    assert pages.question(f"**Page location**: {MAIN}")
    assert not pages.question("**Page location**: side")
    assert not pages.question(f"**Page location**: {MAIN}, side")
    assert not pages.question("**Page location**: nowhere")
    assert not pages.question(f"**Page location**: {MAIN}, nowhere")
    assert not pages.question("**Page location**: side", _compiled(pages.jane))


def test_a_compared_pair_needs_both_pages(pages: Pages) -> None:
    jane, john, diary = pages.jane.stem, pages.john.stem, pages.diary.stem
    assert pages.question(source=f"comparator:{jane}+{john}")
    assert not pages.question(source=f"comparator:{jane}+{diary}")
    assert not pages.question(source=f"comparator:{jane}+gone")
    assert pages.question(f"**Pages as asked**: {jane}=aa {john}=bb")
    assert not pages.question(f"**Pages as asked**: {jane}=aa {diary}=bb")


def test_a_batch_of_pairs_needs_every_page(pages: Pages) -> None:
    jane, john, diary = pages.jane.stem, pages.john.stem, pages.diary.stem
    kind = "**Decision kind**: coordinate"
    assert pages.question(kind, text=f'[{{"pair": "{jane}+{john}"}}]')
    assert not pages.question(kind, text=f'"pair": "{jane}+{john}" "pair": "{jane}+{diary}"')


def test_the_text_of_a_question_never_places_it(pages: Pages) -> None:
    jane, john, diary = pages.jane.stem, pages.john.stem, pages.diary.stem
    (pages.wiki / "_pending_merges.md").write_text("")
    reader = pages.reader()
    reader._merges = {"abc123": [_merge(pages.jane)], "def456": [_merge(pages.diary)]}
    page = _compiled(pages.jane)
    for text in ("(proposal abc123)", f'"pair": "{jane}+{john}"'):
        assert not reader.shows_question(pages.block(text=text)), text
        assert reader.shows_question(pages.block(page, text=text)), text
    for text in ("(proposal def456)", "(proposal 999999)", f'"pair": "{jane}+{diary}"'):
        assert not reader.shows_question(pages.block(page, text=text)), text


def test_a_confirmation_is_placed_as_any_question_is(pages: Pages) -> None:
    kind = "**Decision kind**: confirmation"
    assert not pages.question(kind)
    assert pages.reader(MAIN, "side").shows_question(pages.block(kind))


def test_a_question_filed_from_a_page_goes_with_it(pages: Pages) -> None:
    assert pages.question(source=str(pages.jane))
    assert not pages.question(source=str(pages.diary))
    # A note is not a page: what was asked about it is not placed by it.
    assert not pages.question(source=str(pages.root / "raw" / "notes" / "a.md"))


def test_a_page_is_known_by_its_name_its_uid_and_its_slug(pages: Pages) -> None:
    reader = pages.reader()
    for name in ("aaaa0001", "aaaa0001-jane-doe", "jane-doe", "doe"):
        assert reader.shows_page(name), name
    for name in ("bbbb0001", "heron-diary", "aaaa", "", "jane", "aaaa0001-jane-do"):
        assert not reader.shows_page(name), name
    # An id is slugged, and cut to 60 characters.
    _page(pages.wiki, "cccc0001", "Mixed_Case " + "long " * 20, "x", "person")
    assert pages.reader().shows_page(("cccc0001-mixed-case-" + "long-" * 20)[:60])


def test_an_audit_needs_every_page_it_names(pages: Pages) -> None:
    reader = pages.reader()
    reader._merges = {"abc123": [_merge(pages.jane)], "def456": [_merge(pages.diary)]}
    assert reader.shows_audit({"sources": [str(pages.jane)], "uids": ["aaaa0002"]})
    assert not reader.shows_audit({"sources": [str(pages.jane)], "uids": ["bbbb0001"]})
    assert not reader.shows_audit({"sources": [str(pages.diary)], "uids": ["aaaa0002"]})
    assert not reader.shows_audit({"sources": [str(pages.diary)], "proposal_id": "abc123"})
    assert reader.shows_audit({"proposal_id": "abc123"})
    assert not reader.shows_audit({"proposal_id": "def456"})
    assert not reader.shows_audit({"proposal_id": "999999"})


def test_two_items_with_one_id_are_both_decided(pages: Pages) -> None:
    reader = pages.reader()
    good, bad = pages.block(_compiled(pages.jane)), pages.block(_compiled(pages.diary))
    reader._questions = {"q": [good, bad], "ok": [good]}
    assert reader.shows({"type": "question", "id": "ok"})
    assert not reader.shows({"type": "question", "id": "q"})


def test_nothing_is_placed_when_a_location_cannot_be_listed(
    pages: Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    def names(store: Any, location: str) -> list[str]:
        if location == "side":
            raise OSError("cannot list")
        return [pages.jane.name]

    monkeypatch.setattr(storage, "page_file_names", names)
    assert not pages.question(_compiled(pages.jane))
    assert not pages.reader().shows_page("aaaa0001")


def test_the_pages_are_listed_once_for_a_whole_listing(
    pages: Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed: list[str] = []
    real = storage.page_file_names
    monkeypatch.setattr(
        storage, "page_file_names", lambda s, name: [*real(s, name), *[listed.append(name)][:0]]
    )
    reader = pages.reader()
    for _ in range(20):
        assert reader.shows_question(pages.block(_compiled(pages.jane)))
        assert reader.shows_page("aaaa0002")
    assert sorted(listed) == sorted([MAIN, "side"])


def test_a_refusal_stands_unless_the_owner_could_never_be_granted_it(pages: Pages) -> None:
    class Refusing:
        def read_refusal(self, name: str) -> str | None:
            return "no" if name == "side" else None

    def may(owner: bool, covered: Any) -> bool:
        reader = QueueReader(pages.store, owner=owner, covered=covered)
        reader._store = Refusing()  # type: ignore[assignment]
        assert reader.may_read(MAIN)
        return reader.may_read("side")

    assert may(True, lambda name: False)
    assert not may(True, lambda name: True)
    assert not may(True, None)
    assert not may(False, lambda name: False)
