"""An expired ``bucket: daily`` page stays indexed, refresh after refresh."""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from athenaeum import models
from athenaeum.search import (
    FTS5Backend,
    VectorBackend,
    _index_until,
    _is_recall_inactive,
)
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


@pytest.mark.parametrize("until", [PAST, SOON])
def test_an_index_that_recorded_a_daily_page_s_date_never_drops_it(
    store: Path, until: str
) -> None:
    """The stat record a version 3 manifest carries for a daily page has its date."""
    cache = store / "cache"
    FTS5Backend().build_index(facade_for(store / "kb"), cache)
    path = cache / "fts5-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["version"] = 3
    manifest["stats"]["daily-past.md"][1] = until
    path.write_text(json.dumps(manifest), encoding="utf-8")

    counts = [FTS5Backend().build_index(facade_for(store / "kb"), cache) for _ in range(3)]

    assert counts == [3, 3, 3]
    stats = json.loads(path.read_text(encoding="utf-8"))["stats"]
    assert stats["daily-past.md"][1] == ""
    assert stats["weekly-open.md"][1] == SOON


def test_an_unchanged_weekly_page_leaves_once_its_date_passes(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = store / "cache"
    FTS5Backend().build_index(facade_for(store / "kb"), cache)

    class Later(date):
        @classmethod
        def today(cls) -> date:
            return date.fromisoformat(SOON) + timedelta(days=1)

    monkeypatch.setattr(models, "date", Later)

    assert FTS5Backend().build_index(facade_for(store / "kb"), cache) == 2
    assert _names(cache, "fts5-manifest.json") == {"daily-past.md", "daily-open.md"}


@pytest.mark.parametrize("bucket", ["daily", "Daily", "daily ", ["daily"], 1, None, "weekly"])
def test_a_date_is_recorded_exactly_when_it_can_expire_the_page(bucket: Any) -> None:
    meta = {"bucket": bucket, "valid_until": PAST}
    assert bool(_index_until(meta)) is _is_recall_inactive(meta)


def test_a_page_that_stops_being_daily_leaves_the_index(store: Path) -> None:
    cache = store / "cache"
    FTS5Backend().build_index(facade_for(store / "kb"), cache)
    _page(store / "kb" / "wiki", "daily-past", "weekly", PAST)
    os.utime(store / "kb" / "wiki" / "daily-past.md", (1, 1))

    assert FTS5Backend().build_index(facade_for(store / "kb"), cache) == 2
