# SPDX-License-Identifier: Apache-2.0
"""The ingest, session-end and reindex functions take a store, never a path (athenaeum#3919)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import librarian
from athenaeum.storage import facade_for, location_of


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    return root


_OLD_KEYWORDS = ["raw_store", "wiki_store", "knowledge_root", "raw_folder", "raw_location"]


def test_reindex_takes_a_store_not_a_path(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(TypeError, match="StorageFacade"):
        librarian.reindex(root, cache_dir=tmp_path / "cache", config={})
    with pytest.raises(TypeError, match="StorageFacade"):
        librarian._reindex_would_change(
            root, cache_dir=tmp_path / "cache", config={}, backend="fts5"
        )


def test_reindex_refuses_a_second_positional_argument(tmp_path: Path) -> None:
    store = facade_for(_root(tmp_path))
    with pytest.raises(TypeError, match="positional"):
        librarian.reindex(store, store)
    with pytest.raises(TypeError, match="positional"):
        librarian._reindex_would_change(
            store, store, cache_dir=tmp_path / "cache", config={}, backend="fts5"
        )


@pytest.mark.parametrize("name", _OLD_KEYWORDS)
def test_session_end_refuses_an_old_root_keyword(tmp_path: Path, name: str) -> None:
    store = facade_for(_root(tmp_path))
    with pytest.raises(TypeError, match=name):
        librarian.session_end(store, config={}, dry_run=True, **{name: store})


def test_session_end_takes_a_store_not_a_path(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(TypeError, match="StorageFacade"):
        librarian.session_end(root, config={})
    with pytest.raises(TypeError, match="positional"):
        librarian.session_end(facade_for(root), facade_for(root))


def test_ingest_takes_a_store_not_a_path(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(TypeError, match="StorageFacade"):
        librarian.ingest(root, config={}, cache_dir=tmp_path / "cache")
    store = facade_for(root)
    with pytest.raises(TypeError, match="positional"):
        librarian.ingest(store, store, store)


@pytest.mark.parametrize("name", _OLD_KEYWORDS)
def test_ingest_refuses_an_old_root_keyword_on_a_dry_run(tmp_path: Path, name: str) -> None:
    # A dry run returns before ``run``, which is what would have rejected the keyword.
    store = facade_for(_root(tmp_path))
    with pytest.raises(TypeError, match=name):
        librarian.ingest(
            store, config={}, cache_dir=tmp_path / "cache", dry_run=True, **{name: store}
        )


def test_ingest_hands_run_the_named_wiki_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    (root / "shared").mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    shared:\n"
        "      backing_store: markdown\n      surface_root: shared\n",
        encoding="utf-8",
    )
    (root / "raw" / "sessions").mkdir()
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text("notes\n")
    store = facade_for(root)
    seen: dict[str, object] = {}
    monkeypatch.setattr(librarian, "run", lambda **kwargs: seen.update(kwargs) or 0)

    librarian.ingest(
        store,
        wiki_location=location_of(store, root / "shared", "wiki"),
        cache_dir=tmp_path / "cache",
    )

    assert seen["store"] is store
    assert seen["raw_store"] is store
    assert Path(str(seen["wiki_store"])).samefile(root / "shared")
