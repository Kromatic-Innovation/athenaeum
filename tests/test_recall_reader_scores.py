# SPDX-License-Identifier: Apache-2.0
"""``recall`` scores and orders pages from the pages the caller may read.

A caller who may read every location is answered with SQLite's own ``bm25()``. A caller
who may read some is answered with the same formula over those pages, so the answer is
the one a store with only those pages gives.
"""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import search
from athenaeum.search import DegradedIndexError, FTS5Backend
from tests.test_mcp_oauth_resource_server import _FakeIssuer
from tests.test_tools_by_location import (
    MAIN_READER,
    OWNER,
    Store,
    _fresh_locations,  # noqa: F401 - an autouse fixture
    _page,
    issuer,  # noqa: F401 - a fixture
)

QUERIES = {
    "one word": "lantern",
    "a word most pages have": "harbor",
    "several words": "lantern harbor tide",
    "a prefix, which recall reads as a word": "lant* harb*",
    "a phrase": "tide_table",
    "a phrase of one repeated word": "tide_tide",
    "a phrase beside its words": "tide_table table harbor",
    "repeated words": "lantern lantern tide",
    "another form of the word": "lanterns harbors",
    "an accent": "café tide",
    "no match": "zeppelin",
    "one of two words matches": "zeppelin tide",
    "no letters": "___ lantern",
}


def _main_pages(world: Store) -> None:
    for n in range(12):
        body = " ".join(
            ["harbor"] * (n % 4)
            + ["lantern"] * (n % 3)
            + ["tide table"] * (n % 5)
            + ["tide tide tide"] * (n % 2)
            + ["plain words about the weather"] * (n * n)
        )
        extra: dict[str, Any] = {"tags": ["harbor", "café"]} if n % 3 else {}
        if n % 4 == 0:
            extra["aliases"] = [f"Lantern Keeper {n}", "Tide Table"]
        _page(world.wiki, f"dddd{n:04d}", f"Harbor Person {n}", body, "person", **extra)


def _with_side_pages(count: int) -> Any:
    """The main pages, and *count* pages in the second location."""

    def fill(world: Store) -> None:
        _main_pages(world)
        world.side_page.unlink()
        for n in range(count):
            body = "lantern tide " * (n + 1) + "zeppelin " * 30
            _page(world.side, f"cccc{n:04d}", f"Lantern Entry {n}", body, "journal")

    return fill


@pytest.fixture
def every_page(tmp_path: Path, issuer: _FakeIssuer) -> Store:  # noqa: F811
    return Store(tmp_path, issuer, _with_side_pages(9))


@pytest.mark.parametrize("metadata_only", [False, True])
@pytest.mark.parametrize("types", [None, "person"])
def test_scores_over_every_page_are_those_of_sqlite(
    every_page: Store, metadata_only: bool, types: str | None
) -> None:
    engine, found = FTS5Backend(), 0
    for shape, query in QUERIES.items():
        for n in (3, 100):
            options: dict[str, Any] = {
                "n": n,
                "metadata_only": metadata_only,
                "type_filter": types,
                "exclude": {"dddd0005-harbor-person-5.md"},
            }
            want = engine.query(query, every_page.cache, **options)
            got = engine.query(query, every_page.cache, readable=lambda _: True, **options)
            assert [hit[:2] for hit in got] == [hit[:2] for hit in want], shape
            assert [hit[2] for hit in got] == pytest.approx(
                [hit[2] for hit in want], abs=1e-6, rel=0
            ), shape
            found += len(want)
    assert found > 50


@pytest.mark.parametrize("hidden", [0, 1, 3, 45])
def test_a_reader_is_answered_as_from_a_store_of_the_pages_they_may_read(
    tmp_path: Path,
    issuer: _FakeIssuer,  # noqa: F811
    hidden: int,
) -> None:
    both = Store(tmp_path / "both", issuer, _with_side_pages(hidden))
    alone = Store(tmp_path / "alone", issuer, _with_side_pages(0))
    for shape, query in QUERIES.items():
        got = both.ask(MAIN_READER, "recall", query=query, top_k=10)
        # The owner of a store without other pages: the scores are SQLite's.
        want = alone.ask(OWNER, "recall", query=query, top_k=10)
        assert got == want, shape
    assert "(score" in both.ask(MAIN_READER, "recall", query="lantern")


@pytest.mark.parametrize("hidden", [0, 1, 3, 45])
def test_the_word_list_of_a_hybrid_search_is_scored_the_same_way(
    tmp_path: Path,
    issuer: _FakeIssuer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    hidden: int,
) -> None:
    pytest.importorskip("chromadb")
    lists: list[Any] = []
    fuse = search.reciprocal_rank_fusion

    def recorded(primary: Any, secondary: Any, **options: Any) -> Any:
        lists.append(secondary)
        return fuse(primary, secondary, **options)

    monkeypatch.setattr(search, "reciprocal_rank_fusion", recorded)
    both = Store(tmp_path / "both", issuer, _with_side_pages(hidden), backend="vector")
    alone = Store(tmp_path / "alone", issuer, _with_side_pages(0), backend="vector")
    for query in ("lantern harbor tide", "tide_table"):
        both.ask(MAIN_READER, "recall", query=query)
        alone.ask(OWNER, "recall", query=query)
        got, want = lists[-2:]
        assert want
        assert [hit[:2] for hit in got] == [hit[:2] for hit in want]
        assert [hit[2] for hit in got] == pytest.approx([hit[2] for hit in want], abs=1e-6, rel=0)
    assert len(lists) == 4


def test_who_may_read_every_page_is_answered_by_sqlite(
    every_page: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_args: Any, **_options: Any) -> Any:
        raise AssertionError("scored outside SQLite")

    monkeypatch.setattr(FTS5Backend, "_query_readable", never)
    assert "(score" in every_page.ask(OWNER, "recall", query="lantern")


def test_without_the_numbers_to_score_with_a_reader_gets_an_error(
    every_page: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = every_page.ask(OWNER, "recall", query="lantern")
    with sqlite3.connect(every_page.cache / "wiki-index.db") as conn:
        for sizes in ("wiki_docsize", "wiki_shown_docsize"):  # the second for a remote reader
            conn.execute(f"DELETE FROM {sizes} WHERE id = (SELECT max(id) FROM {sizes})")
            conn.execute(f"UPDATE {sizes} SET sz = NULL")
    with pytest.raises(DegradedIndexError):
        FTS5Backend().query("lantern", every_page.cache, readable=lambda _: True)
    answer = every_page.ask(MAIN_READER, "recall", query="lantern")
    assert "recall index unavailable" in answer
    assert "score" not in answer
    assert "(score" in before


@pytest.mark.parametrize("hidden", [0, 1, 3, 70])
def test_pages_looked_up_by_name_are_those_of_a_store_of_the_readable_pages(
    tmp_path: Path,
    issuer: _FakeIssuer,  # noqa: F811
    hidden: int,
) -> None:
    def fill(count: int) -> Any:
        def pages(world: Store) -> None:
            world.side_page.unlink()
            for n in range(60):
                # Short pages with the phrase once, long ones with it more than once.
                aliases = ["Tide Table"] + [f"Tide Table {i}" for i in range(n % 4)]
                body = "plain words " * (n * 7 % 60)
                _page(world.wiki, f"dddd{n:04d}", f"Keeper {n}", body, "person", aliases=aliases)
            _page(world.wiki, "eeee0001", "Tide Table", "By name.", "person")
            for n in range(count):
                body = "other words " * 400
                _page(world.side, f"cccc{n:04d}", "Tide Table", body, "journal")

        return pages

    both = Store(tmp_path / "both", issuer, fill(hidden))
    alone = Store(tmp_path / "alone", issuer, fill(0))
    for query in ("Tide Table", "tide tables", "Keeper 7", 'a "quoted" name'):
        got = search._exact_name_candidates(
            query, both.cache, lambda name: not name.startswith("side/")
        )
        assert got == search._exact_name_candidates(query, alone.cache), query
    assert len(search._exact_name_candidates("Tide Table", alone.cache)) >= 50
    got = both.ask(MAIN_READER, "recall", query="Tide Table", top_k=60)
    assert got == alone.ask(OWNER, "recall", query="Tide Table", top_k=60)


def test_a_name_lookup_that_cannot_be_ordered_finds_nothing(every_page: Store) -> None:
    with sqlite3.connect(every_page.cache / "wiki-index.db") as conn:
        conn.execute("UPDATE wiki_docsize SET sz = NULL")
    assert search._exact_name_candidates("Tide Table", every_page.cache, lambda _: True) == []


# The search that answers here is the one the tests above ask with 0, 1, 3 and 45 hidden
# pages: this one is about passing it the pages the reader may read, for each setting.
@pytest.mark.parametrize(("hidden", "hybrid"), [(45, True), (3, False)])
def test_a_vector_search_without_chromadb_is_answered_the_same_way(
    tmp_path: Path,
    issuer: _FakeIssuer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    hybrid: bool,
    hidden: int,
) -> None:
    def missing(_self: Any) -> Any:
        raise ImportError("no chromadb")

    monkeypatch.setattr(search.VectorBackend, "_get_chromadb", missing)
    both = Store(tmp_path / "both", issuer, _with_side_pages(hidden))
    alone = Store(tmp_path / "alone", issuer, _with_side_pages(0))
    for store in (both, alone):  # indexed as fts5, which needs no chromadb
        store.config.update(search_backend="vector", recall={"hybrid": hybrid})
        (store.knowledge / "athenaeum.yaml").write_text(yaml.safe_dump(store.config))
        store._serve()
    for shape, query in QUERIES.items():
        got = both.ask(MAIN_READER, "recall", query=query, top_k=10)
        assert got == alone.ask(OWNER, "recall", query=query, top_k=10), shape
    assert "(score" in both.ask(MAIN_READER, "recall", query="lantern")


def test_every_engine_takes_the_pages_the_caller_may_read() -> None:
    for name, engine in {"protocol": search.SearchBackend, **search._BACKENDS}.items():
        parameter = inspect.signature(engine.query).parameters.get("readable")
        assert parameter is not None and parameter.default is None, name


def test_an_engine_that_does_not_take_them_does_not_answer_a_reader(
    every_page: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = FTS5Backend.query

    def older(self: Any, text: str, cache_dir: Path, **options: Any) -> Any:
        if "readable" in options:
            raise TypeError("unexpected keyword argument 'readable'")
        return query(self, text, cache_dir, **options)

    monkeypatch.setattr(FTS5Backend, "query", older)
    assert "(score" in every_page.ask(OWNER, "recall", query="lantern")
    failed, text = every_page.call(MAIN_READER, "recall", query="lantern")
    assert failed and "score" not in text


class _Collection:
    """A chromadb collection that ranks *rows*, ``(file name, distance)``, as given."""

    def __init__(self, rows: list[tuple[str, float]]) -> None:
        self.rows = rows

    def get_collection(self, _name: str) -> _Collection:
        return self

    def count(self) -> int:
        return len(self.rows)

    def query(self, *, n_results: int, **_options: Any) -> dict[str, Any]:
        rows = self.rows[:n_results]
        return {
            "ids": [[name for name, _ in rows]],
            "metadatas": [[{"name": name} for name, _ in rows]],
            "distances": [[distance for _, distance in rows]],
        }


def test_whether_a_vector_index_ranks_is_judged_on_the_readable_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(rows: list[tuple[str, float]], readable: Any = None) -> Any:
        monkeypatch.setattr(search, "_open_client", lambda *_: _Collection(rows))
        return search.VectorBackend().query("q", tmp_path, n=3, readable=readable)

    monkeypatch.setattr(search.VectorBackend, "_get_chromadb", lambda _self: None)
    monkeypatch.setattr(search.VectorBackend, "_refresh_on_reindex", lambda *_: None)
    monkeypatch.setattr(search, "_vector_dir_present", lambda _: True)

    def mine(name: str) -> bool:
        return not name.startswith("side/")

    others = [(f"side/{n}.md", 0.5) for n in range(20)]
    ranked = [(f"{n}.md", 0.6 + n / 10) for n in range(4)]
    assert ask(others + ranked, mine) == ask(ranked)
    with pytest.raises(DegradedIndexError):
        ask(others + ranked)  # who may read all: the first three are level
    level = [(f"{n}.md", 0.7) for n in range(4)]
    for rows in (level, [("side/a.md", 0.1), *level]):
        with pytest.raises(DegradedIndexError):
            ask(rows, mine)
