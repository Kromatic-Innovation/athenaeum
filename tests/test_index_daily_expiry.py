"""An expired ``bucket: daily`` page stays indexed, refresh after refresh."""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from athenaeum.search import FTS5Backend, VectorBackend
from athenaeum.storage import facade_for

PAST = (date.today() - timedelta(days=2)).isoformat()
SOON = (date.today() + timedelta(days=3650)).isoformat()


def _page(wiki: Path, name: str, bucket: str, until: str) -> None:
    (wiki / f"{name}.md").write_text(
        f"---\nname: {name}\nbucket: {bucket}\nvalid_until: '{until}'\n---\n\nNote {name}.\n",
        encoding="utf-8",
    )


@pytest.fixture
def store(tmp_path: Path) -> Path:
    wiki = tmp_path / "kb" / "wiki"
    wiki.mkdir(parents=True)
    _page(wiki, "daily-past", "daily", PAST)
    _page(wiki, "daily-open", "daily", SOON)
    _page(wiki, "weekly-past", "weekly", PAST)
    _page(wiki, "weekly-open", "weekly", SOON)
    return tmp_path


def _names(cache: Path, manifest: str) -> set[str]:
    return set(json.loads((cache / manifest).read_text(encoding="utf-8"))["hashes"])


KEPT = {"daily-past.md", "daily-open.md", "weekly-open.md"}


def test_every_refresh_indexes_the_same_pages(store: Path) -> None:
    cache = store / "cache"
    for _ in range(4):
        assert FTS5Backend().build_index(facade_for(store / "kb"), cache) == 3
        assert _names(cache, "fts5-manifest.json") == KEPT


def test_every_vector_refresh_indexes_the_same_pages(store: Path) -> None:
    pytest.importorskip("chromadb")
    cache = store / "cache"
    for _ in range(4):
        assert VectorBackend().build_index(facade_for(store / "kb"), cache) == 3
        assert _names(cache, "vector-manifest.json") == KEPT


def test_an_index_that_recorded_the_date_settles(store: Path) -> None:
    """The stat record an earlier version wrote carries the daily page's date."""
    cache = store / "cache"
    FTS5Backend().build_index(facade_for(store / "kb"), cache)
    path = cache / "fts5-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["stats"]["daily-past.md"][1] = PAST
    path.write_text(json.dumps(manifest), encoding="utf-8")

    counts = [FTS5Backend().build_index(facade_for(store / "kb"), cache) for _ in range(4)]

    assert counts[1:] == [3, 3, 3]
    assert _names(cache, "fts5-manifest.json") == KEPT


def test_a_page_that_stops_being_daily_leaves_the_index(store: Path) -> None:
    cache = store / "cache"
    FTS5Backend().build_index(facade_for(store / "kb"), cache)
    _page(store / "kb" / "wiki", "daily-past", "weekly", PAST)
    os.utime(store / "kb" / "wiki" / "daily-past.md", (1, 1))

    assert FTS5Backend().build_index(facade_for(store / "kb"), cache) == 2
