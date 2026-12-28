# SPDX-License-Identifier: Apache-2.0
"""A page asked for by its exact name or a former name (alias) comes first.

Every person here is invented. The vector backend is a stub that returns a
fixed order: the point is what recall does with a ranking that buries the
page, not what any embedder ranks.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from athenaeum import search
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.recall_overflow import unmatched_name_terms
from athenaeum.recall_service import recall_search
from athenaeum.search import FTS5Backend, promote_exact_name_hits, reciprocal_rank_fusion

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

_FORMER = "Rosalind Varga"
_CURRENT = "Rosalind Ettinger"
_TARGET = "target.md"
_OTHER = "other.md"
_NO_PAGE_LINE = "No page shown above mentions"


def _page(wiki: Path, filename: str, frontmatter: str, body: str = "A short note.") -> None:
    (wiki / filename).write_text(f"---\n{frontmatter}---\n\n{body}\n", encoding="utf-8")


@pytest.fixture()
def cache(tmp_path: Path, store: StorageFacade) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _page(
        wiki, _TARGET, f"name: {_CURRENT}\ntype: person\naliases:\n  - R. Ettinger\n  - {_FORMER}\n"
    )
    _page(wiki, _OTHER, "name: Quentin Abara\ntype: person\n")
    _page(wiki, "cousin.md", "name: Rosalind Imre\ntype: person\n", "Knows the Varga family.")
    # Outside the knowledge root, as every machine-local index must be.
    built = tmp_path.with_name(tmp_path.name + "-cache")
    FTS5Backend().build_index(store, built)
    return built


@pytest.fixture()
def buried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vector backend that never returns the target page."""

    def query(self: object, query: str, cache_dir: Path, **kwargs: object) -> list:
        return [(_OTHER, "Quentin Abara", 0.4), ("cousin.md", "Rosalind Imre", 0.5)]

    monkeypatch.setattr(search.VectorBackend, "query", query)


def _first_path(text: str) -> str:
    return text.split("**Path:** ", 1)[1].split("\n", 1)[0]


def _recall(store: StorageFacade, cache: Path, query: str, **kwargs: object) -> str:
    return recall_search(store, query, search_backend="vector", cache_dir=cache, **kwargs)


def test_fusion_alone_puts_a_vector_only_first_hit_above_the_alias_page() -> None:
    """Why ranking alone cannot do this: a single-list rank 1 is guarded."""
    vector = [(_OTHER, "o", 0.1), (_TARGET, "t", 0.2)]
    keyword = [(_TARGET, "t", -9.0)]
    fused = reciprocal_rank_fusion(vector, keyword, n=5, guard_rank=1)
    assert [hit[0] for hit in fused] == [_OTHER, _TARGET]


@pytest.mark.parametrize("query", [_FORMER, _FORMER.lower(), _CURRENT])
def test_exact_name_or_alias_comes_first(
    store: StorageFacade, cache: Path, buried: None, query: str
) -> None:
    text = _recall(store, cache, query)
    assert _TARGET in _first_path(text)
    assert _NO_PAGE_LINE not in text


def test_the_hit_names_the_alias_that_matched(
    store: StorageFacade, cache: Path, buried: None
) -> None:
    text = _recall(store, cache, _FORMER)
    assert f"**Matched alias:** {_FORMER}\n" in text
    assert "Matched alias" not in _recall(store, cache, _CURRENT)


def test_a_name_on_no_page_still_gets_the_line(
    store: StorageFacade, cache: Path, buried: None
) -> None:
    assert _NO_PAGE_LINE in _recall(store, cache, "Leopold Strand")


def test_a_topic_query_keeps_the_ranked_order(
    store: StorageFacade, cache: Path, buried: None
) -> None:
    assert _OTHER in _first_path(_recall(store, cache, "who knows the family"))


def test_a_first_name_alone_is_left_to_ranking(cache: Path) -> None:
    hits = [(_OTHER, "o", 1.0)]
    assert promote_exact_name_hits(hits, "Rosalind", cache, lambda f: None, limit=5) == hits


@pytest.mark.parametrize(
    "extra",
    [
        {"embedded": False},
        {"type": "note"},
        {"access": "confidential"},
        {"name": "Someone Else", "aliases": []},
    ],
)
def test_fresh_frontmatter_decides_not_the_index(cache: Path, extra: dict) -> None:
    """Tombstoned, filtered by type, confidential, or renamed since the index was built."""
    fm = {"name": _CURRENT, "type": "person", "aliases": [_FORMER], **extra}
    hits = [(_OTHER, "o", 1.0)]
    out = promote_exact_name_hits(hits, _FORMER, cache, lambda f: fm, limit=5, types=("person",))
    assert out == hits


def test_aliases_stored_off_the_page_are_not_used(
    store: StorageFacade, cache: Path, buried: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(search, "route_for", lambda *a, **k: type("R", (), {"targets": ("x",)})())
    text = _recall(store, cache, _FORMER)
    assert "Matched alias" not in text
    assert _TARGET not in _first_path(text)


def test_cli_recall_puts_the_alias_page_first(
    tmp_path: Path,
    cache: Path,
    buried: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["recall", _FORMER, "--path", str(tmp_path), "--cache-dir", str(cache)]
    assert main([*args, "--backend", "vector", "--top-k", "2"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split("\t")[1] == _TARGET
    assert len(lines) == 2


def _built(tmp_path: Path, store: StorageFacade, pages: dict[str, str]) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    for filename, frontmatter in pages.items():
        _page(wiki, filename, frontmatter)
    built = tmp_path.with_name(tmp_path.name + "-cache")
    FTS5Backend().build_index(store, built)
    return built


def _promoted(cache: Path, tmp_path: Path, query: str, hits: list, **kwargs: object) -> list:
    def read(filename: str) -> dict:
        return parse_frontmatter((tmp_path / "wiki" / filename).read_text(encoding="utf-8"))[0]

    out = promote_exact_name_hits(hits, query, cache, read, limit=9, **kwargs)
    return [hit[0] for hit in out]


def test_a_name_comes_before_an_alias(tmp_path: Path, store: StorageFacade) -> None:
    cache = _built(
        tmp_path,
        store,
        {
            "a-alias.md": f"name: Someone Else\naliases:\n  - {_FORMER}\n",
            "b-name.md": f"name: {_FORMER}\n",
        },
    )
    hits = [("a-alias.md", "a", 1.0)]
    assert _promoted(cache, tmp_path, _FORMER, hits) == ["b-name.md", "a-alias.md"]


def test_pages_sharing_a_name_keep_their_ranked_order(
    tmp_path: Path, store: StorageFacade
) -> None:
    names = ("a.md", "b.md", "c.md")
    cache = _built(tmp_path, store, {n: f"name: {_FORMER}\n" for n in names})
    hits = [("c.md", "c", 1.0), ("b.md", "b", 2.0)]
    assert _promoted(cache, tmp_path, _FORMER, hits) == ["c.md", "b.md", "a.md"]


def test_a_class_that_is_not_recallable_is_not_promoted(
    tmp_path: Path, store: StorageFacade
) -> None:
    cache = _built(tmp_path, store, {"a.md": f"name: {_FORMER}\ntype: person\n"})
    config = {"storage": {"mapping": {"person": "excluded"}}}
    assert _promoted(cache, tmp_path, _FORMER, [], config=config) == []
    assert _promoted(cache, tmp_path, _FORMER, []) == ["a.md"]


@pytest.mark.parametrize(("page_form", "query_form"), [("NFD", "NFC"), ("NFC", "NFD")])
def test_names_are_compared_after_nfc(
    tmp_path: Path, store: StorageFacade, page_form: str, query_form: str
) -> None:
    name = "Zoë Brontë"
    cache = _built(
        tmp_path, store, {"a.md": f"name: {unicodedata.normalize(page_form, name)}\n"}
    )
    query = unicodedata.normalize(query_form, name)
    assert _promoted(cache, tmp_path, query, []) == ["a.md"]
    assert unmatched_name_terms(query, unicodedata.normalize(page_form, name)) == []


@pytest.mark.parametrize(
    ("alias", "access"),
    [
        ("Rosalind Varga rv@example.org", "internal"),
        ("Rosalind Varga +1 415 555 0142", "internal"),
        (_FORMER, "confidential"),
    ],
)
def test_an_alias_not_spelled_out_still_counts_as_found(
    tmp_path: Path, store: StorageFacade, alias: str, access: str
) -> None:
    cache = _built(
        tmp_path,
        store,
        {"a.md": f"name: {_CURRENT}\naccess: {access}\naliases:\n  - {alias}\n"},
    )
    text = recall_search(store, _FORMER, search_backend="fts5", cache_dir=cache)
    assert "a.md" in text
    assert "Matched alias" not in text
    assert _NO_PAGE_LINE not in text
