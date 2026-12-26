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
    monkeypatch.setattr(
        librarian, "run", lambda given, **kwargs: seen.update(kwargs, store=given) or 0
    )

    librarian.ingest(
        store,
        wiki_location=location_of(store, root / "shared", "wiki"),
        cache_dir=tmp_path / "cache",
    )

    assert seen["store"] is store
    assert seen["wiki_location"] == location_of(store, root / "shared", "wiki")
    assert "raw_location" not in seen and "raw_folder" not in seen


@pytest.mark.parametrize("function", ["ingest", "session_end"])
def test_a_misspelled_keyword_is_refused_on_a_dry_run(tmp_path: Path, function: str) -> None:
    # A dry run may never reach ``run``, so the keyword is checked at entry.
    store = facade_for(_root(tmp_path))
    with pytest.raises(TypeError, match="wiki_locaton"):
        getattr(librarian, function)(
            store, config={}, cache_dir=tmp_path / "cache", dry_run=True, wiki_locaton="x"
        )


def _surface_root(tmp_path: Path) -> Path:
    root = _root(tmp_path)
    (root / "shared").mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    shared:\n"
        "      backing_store: markdown\n      surface_root: shared\n",
        encoding="utf-8",
    )
    return root


def test_ingest_raw_targets_hands_run_the_named_wiki_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _surface_root(tmp_path)
    (root / "raw" / "sessions").mkdir()
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text("notes\n")
    store = facade_for(root)
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        librarian, "run", lambda given, **kwargs: seen.update(kwargs, store=given) or 0
    )

    librarian.ingest(
        store,
        wiki_location=location_of(store, root / "shared", "wiki"),
        cache_dir=tmp_path / "cache",
        raw_targets=["sessions/20240410T120000Z-aabbccdd.md"],
    )

    assert seen["targeted"] is True
    assert seen["store"] is store
    assert seen["wiki_location"] == location_of(store, root / "shared", "wiki")


def test_reindex_indexes_the_named_wiki_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _surface_root(tmp_path)
    store = facade_for(root)
    location = location_of(store, root / "shared", "wiki")
    seen: dict[str, object] = {}

    def _build(given: object, cache_dir: object, **kwargs: object) -> int:
        seen.update(kwargs, store=given)
        return 0

    monkeypatch.setattr("athenaeum.search.build_fts5_index", _build)

    librarian.reindex(
        store, wiki_location=location, cache_dir=tmp_path / "cache", config={}, backend="fts5"
    )

    assert seen["store"] is store
    assert seen["location"] == location


def test_the_staleness_check_scans_the_named_wiki_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _surface_root(tmp_path)
    store = facade_for(root)
    location = location_of(store, root / "shared", "wiki")
    seen: dict[str, object] = {}

    def _scan(given: object, roots: object, **kwargs: object) -> list[object]:
        seen.update(kwargs, store=given)
        return []

    monkeypatch.setattr("athenaeum.search._scan_indexed_records", _scan)

    librarian._reindex_would_change(
        store, wiki_location=location, cache_dir=tmp_path / "cache", config={}, backend="fts5"
    )

    assert seen["store"] is store
    assert seen["wiki_location"] == location


@pytest.mark.parametrize("compile_ran", [True, False])
def test_session_end_hands_the_named_wiki_surface_to_each_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compile_ran: bool
) -> None:
    from types import SimpleNamespace

    root = _surface_root(tmp_path)
    store = facade_for(root)
    location = location_of(store, root / "shared", "wiki")
    calls: list[tuple[str, object, object]] = []

    def _ingest(given: object, **kwargs: object) -> object:
        calls.append(("ingest", given, kwargs["wiki_location"]))
        return SimpleNamespace(
            exit_code=0, noop=not compile_ran, new_or_changed=1, compiled=1
        )

    def _would_change(given: object, **kwargs: object) -> int:
        calls.append(("would_change", given, kwargs["wiki_location"]))
        return 1

    def _reindex(given: object, **kwargs: object) -> tuple[str, int]:
        calls.append(("reindex", given, kwargs["wiki_location"]))
        return "fts5", 1

    monkeypatch.setattr(librarian, "ingest", _ingest)
    monkeypatch.setattr(librarian, "_reindex_would_change", _would_change)
    monkeypatch.setattr(librarian, "reindex", _reindex)
    monkeypatch.setattr(librarian, "_defer_full_rebuild_if_required", lambda *a, **k: None)

    librarian.session_end(
        store, wiki_location=location, cache_dir=tmp_path / "cache", config={}
    )

    expected = ["ingest", "reindex"] if compile_ran else ["ingest", "would_change", "reindex"]
    assert [name for name, _, _ in calls] == expected
    assert all(given is store and loc == location for _, given, loc in calls)

