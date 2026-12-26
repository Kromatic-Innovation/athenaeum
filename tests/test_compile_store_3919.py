# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3919: the per-file compile takes a store and a location, never a folder."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.cli import main
from athenaeum.librarian import _apply_tier3_results, _compile_store, process_one, run
from athenaeum.models import EscalationItem, ProcessingResult, RawFile
from athenaeum.storage import StorageFacade, facade_for, location_of
from tests.store_support import wiki_index


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    return root


def _raw(root: Path) -> RawFile:
    return RawFile(
        path=root / "raw.md", source="sessions", timestamp="", uuid8="", reader=MagicMock()
    )


def test_process_one_refuses_a_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = _raw(root)
    with pytest.raises(TypeError, match=r"store must be an open StorageFacade"):
        process_one(
            raw,
            object(),  # type: ignore[arg-type]  # never reached
            root / "wiki",  # type: ignore[arg-type]
            None,
            [],
            [],
            [],
        )


def test_tier3_results_refuse_a_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = _raw(root)
    with pytest.raises(TypeError, match=r"store must be an open StorageFacade"):
        _apply_tier3_results(
            ProcessingResult(raw_file=raw),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[],
            store=root / "wiki",  # type: ignore[arg-type]
            index=object(),  # type: ignore[arg-type]  # never reached
            config=None,
        )


def test_entity_loop_compiles_the_default_wiki_of_the_run_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    ctx = SimpleNamespace(wiki_root=root / "wiki", knowledge_root=root, config=None)
    with _compile_store(ctx) as (store, location):
        assert isinstance(store, StorageFacade)
        assert store.directory().resolve() == root.resolve()
        assert location == location_of(store, root / "wiki", "wiki")


def test_entity_loop_refuses_a_wiki_that_is_no_location(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "other").mkdir()
    ctx = SimpleNamespace(wiki_root=root / "other", knowledge_root=root, config=None)
    with pytest.raises(TypeError, match=r"is not the wiki/ folder"):
        with _compile_store(ctx):
            pass


def test_tier3_escalations_go_to_the_named_surface_only(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config: dict[str, Any] = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "shared"}},
        }
    }
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(config, root, create=True)
    try:
        surface = root / "shared"
        surface.mkdir(exist_ok=True)
        raw = _raw(root)
        item = EscalationItem("sessions/a.md", "Acme", "ambiguous", "Which one?")
        index = wiki_index(root / "wiki", reader=store.content_reader())
        _apply_tier3_results(
            ProcessingResult(raw_file=raw),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[item],
            store=store,
            wiki_location=location_of(store, surface, "wiki"),
            index=index,
            config=config,
        )
        assert "Which one?" in (surface / "_pending_questions.md").read_text("utf-8")
        assert not (root / "wiki" / "_pending_questions.md").exists()
    finally:
        storage.close_facade(store)


def test_run_fails_once_for_a_wiki_that_is_no_location(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("A note.\n", encoding="utf-8")
    (root / "other").mkdir()
    code = main(
        ["run", "--knowledge-root", str(root), "--wiki-root", str(root / "other"), "--dry-run"]
    )
    assert code == 1
    assert not list(root.rglob("*stuck*"))


def test_tier3_results_read_config_at_the_knowledge_root_for_a_nested_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    surface = root / "kb" / "shared"
    surface.mkdir(parents=True)
    config: dict[str, Any] = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "kb/shared"}},
        }
    }
    from athenaeum import librarian, storage
    from athenaeum.request_context import RequestContext

    loaded: list[Path] = []
    original = librarian.load_config

    def _load(folder: Path) -> dict[str, Any]:
        loaded.append(Path(folder))
        return original(folder)

    monkeypatch.setattr(librarian, "load_config", _load)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(config, root, create=True)
    try:
        _apply_tier3_results(
            ProcessingResult(raw_file=_raw(root)),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[EscalationItem("sessions/a.md", "Acme", "ambiguous", "Which one?")],
            store=store,
            wiki_location=location_of(store, surface, "wiki"),
            index=wiki_index(root / "wiki", reader=store.content_reader()),
            config=None,
        )
        assert loaded and set(loaded) == {store.directory()}
        assert "Which one?" in (surface / "_pending_questions.md").read_text("utf-8")
    finally:
        storage.close_facade(store)


@pytest.mark.parametrize("surface_root", ["kb/shared", "../elsewhere"])
def test_run_refuses_a_surface_not_directly_under_the_root_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface_root: str
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _root(tmp_path)
    surface = root / surface_root
    surface.mkdir(parents=True)
    note = root / "raw" / "sessions" / "20261201T000000Z-aaaa1111.md"
    note.parent.mkdir(parents=True)
    note.write_text("Met with Alice.\n", encoding="utf-8")
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n    shared:\n"
        f"      backing_store: markdown\n      surface_root: {surface_root}\n",
        encoding="utf-8",
    )
    compiled: list[str] = []
    monkeypatch.setattr(
        "athenaeum.librarian.process_one", lambda raw, *a, **k: compiled.append(raw.ref)
    )
    stats: dict = {}
    store = facade_for(root)
    code = run(store, wiki_location="shared", out_run_stats=stats)
    assert code == 1
    assert compiled == []
    assert stats.get("stuck_files", []) == []
    assert not list(root.rglob("*stuck*"))
