# SPDX-License-Identifier: Apache-2.0
"""A store stands for the path the MCP server and memory adapter modules used to take
(athenaeum#3902, plan athenaeum#3275): the converted functions give the same result for a
store from the ``store`` fixture as for one no path lookup finds."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

from athenaeum._cmd_recovery_yield import discover_auto_pages
from athenaeum.claude_code_lifecycle import _config_lines, drift_report, sidecar_context
from athenaeum.memory_class_backfill import build_backfill_report, discover_wiki_pages
from tests.store_support import unopened_store, wiki_store


def _wiki(root: Path) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(exist_ok=True)
    (wiki / "auto-one.md").write_text("---\ntype: auto-memory\n---\nbody\n", encoding="utf-8")
    (wiki / "plain.md").write_text("---\ntype: note\n---\nbody\n", encoding="utf-8")
    return wiki


def test_discover_auto_pages_reads_any_store_of_the_root(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    by_unopened = discover_auto_pages(unopened_store(tmp_path))
    assert discover_auto_pages(store) == by_unopened == [wiki / "auto-one.md"]


def test_discover_wiki_pages_reads_any_store_of_the_root(store: Any, tmp_path: Path) -> None:
    _wiki(tmp_path)
    assert discover_wiki_pages(store) == discover_wiki_pages(
        unopened_store(tmp_path)
    )
    assert {p.name for p in discover_wiki_pages(store)} == {"auto-one.md", "plain.md"}


def test_build_backfill_report_reads_any_store_of_the_root(store: Any, tmp_path: Path) -> None:
    _wiki(tmp_path)
    from_store = build_backfill_report(store).to_dict()
    from_unopened = build_backfill_report(unopened_store(tmp_path)).to_dict()
    assert from_store == from_unopened
    assert from_store["scanned"] == 2


def test_drift_report_and_config_lines_reads_any_store_of_the_root(
    store: Any, tmp_path: Path, open_test_store: Any
) -> None:
    missing = tmp_path / "absent"
    assert drift_report(store) == drift_report(unopened_store(tmp_path))
    assert drift_report(open_test_store(missing)) == ""
    assert _config_lines(store) == _config_lines(unopened_store(tmp_path))


def test_sidecar_context_reads_any_store_of_the_root(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    (wiki / "a.md").write_text('---\nname: "Widget Works"\ntags: [widgetworks]\n---\nbody\n')
    from_unopened = sidecar_context("/projects/widgetworks", unopened_store(tmp_path))
    assert "Widget Works" in from_unopened
    assert sidecar_context("/projects/widgetworks", store) == from_unopened


def test_remember_write_files_under_the_stores_raw_folder(store: Any, tmp_path: Path) -> None:
    from athenaeum.remember import remember_write

    raw = tmp_path / "raw"
    reply = remember_write(store, "A fact about widgets.", "s", sources="user:x")
    assert reply.startswith(f"Saved to {raw / 's'}")
    (note,) = (raw / "s").glob("*.md")
    assert "A fact about widgets." in note.read_text()


@pytest.mark.parametrize(
    ("module", "function"),
    [("remember", "remember_write"), ("mcp_server", "create_server")],
)
def test_the_server_entry_points_refuse_a_folder(
    tmp_path: Path, module: str, function: str
) -> None:
    """athenaeum#3919: they take the store; a folder or nothing raises."""
    entry_point = getattr(importlib.import_module(f"athenaeum.{module}"), function)
    raw = tmp_path / "raw"
    raw.mkdir()
    args = () if function == "create_server" else ("A fact about widgets.",)
    for value in (None, raw, str(raw)):
        with pytest.raises(TypeError, match=f"{function}\\(\\) takes a StorageFacade"):
            entry_point(value, *args)
    assert not any(raw.iterdir())


def test_the_merge_and_dedupe_readers_take_a_store(
    store: Any, tmp_path: Path, content_reader: Any
) -> None:
    from athenaeum.pending_merges import (
        classify_write_kind,
        find_identity_pages,
        resolve_target_page,
    )
    from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

    wiki = _wiki(tmp_path)
    (wiki / "widgets.md").write_text("---\ntype: note\n---\nbody\n", encoding="utf-8")
    assert find_identity_pages("Widgets", store) == [wiki / "widgets.md"]
    assert resolve_target_page("Widgets", store) == wiki / "widgets.md"
    assert classify_write_kind("Widgets", store) == "fold-into-existing"
    assert classify_write_kind("Nope", store) == "create-merged"
    # ``note`` is not a dedupe-candidate type, so the reader finds nothing here.
    assert discover_wiki_dedupe_candidates(store, reader=content_reader) == []


def test_recall_search_reads_the_store(store: Any, tmp_path: Path) -> None:
    from athenaeum.recall_service import recall_search

    wiki = _wiki(tmp_path)
    (wiki / "widgets.md").write_text(
        "---\nname: Widgets\ntype: note\n---\nAll about sprockets.\n", encoding="utf-8"
    )
    assert wiki_store(wiki) is store
    assert "Widgets" in recall_search(store, "sprockets")


@pytest.mark.parametrize("as_text", [False, True])
def test_recall_search_and_entity_read_refuse_a_path(
    store: Any, tmp_path: Path, as_text: bool
) -> None:
    """athenaeum#3919: the two entry points take the store; a folder (even the one a live
    store owns) is refused with a ``TypeError`` that names the replacement."""
    from athenaeum.recall_service import entity_read, recall_search

    wiki = _wiki(tmp_path)
    wiki_arg: Any = str(wiki) if as_text else wiki
    root_arg: Any = str(tmp_path) if as_text else tmp_path
    with pytest.raises(TypeError, match=r"recall_search\(\) takes a StorageFacade.*facade_for"):
        recall_search(wiki_arg, "sprockets")
    with pytest.raises(TypeError, match=r"entity_read\(\) takes a StorageFacade.*facade_for"):
        entity_read(root_arg, "0000", page_class="entity")


def test_corpus_relative_saved_reply_reads_any_store_of_the_root(
    store: Any, tmp_path: Path
) -> None:
    from athenaeum.mcp_server import _corpus_relative_saved_reply

    raw = tmp_path / "raw"
    (raw / "s").mkdir(parents=True)
    result = f"Saved to {raw / 's' / 'n.md'}"
    assert _corpus_relative_saved_reply(result, store) == _corpus_relative_saved_reply(
        result, unopened_store(tmp_path)
    )
    assert _corpus_relative_saved_reply(result, store) == "Saved to raw/s/n.md"


def test_staged_path_reads_any_store_of_the_root(store: Any, tmp_path: Path) -> None:
    from athenaeum._cmd_import_memory import _staged_path
    from athenaeum.memory_discovery import MemoryFile, ProjectMemory

    file = MemoryFile(path=tmp_path / "src" / "n.md", size_bytes=1, mtime=1.0)
    project = ProjectMemory(scope="proj", memory_dir=tmp_path / "src", files=(file,))
    assert _staged_path(store, project, file) == tmp_path / "raw" / "auto-memory" / "proj" / "n.md"


@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize(
    "function",
    ["discover_raw_files", "EntityIndex", "build_fts5_index", "build_vector_index"],
)
def test_the_exported_readers_and_index_builders_refuse_a_folder(
    tmp_path: Path, content_reader: Any, function: str, as_text: bool
) -> None:
    """athenaeum#4339: the call itself raises, and writes nothing."""
    import athenaeum
    from athenaeum import search, storage

    folder: Any = str(tmp_path) if as_text else tmp_path
    cache = tmp_path / "cache"
    calls: dict[str, Any] = {
        "discover_raw_files": lambda: athenaeum.discover_raw_files(folder, reader=content_reader),
        "EntityIndex": lambda: athenaeum.EntityIndex(
            folder, storage.PageLocator(_wiki(tmp_path), reader=content_reader)
        ),
        "build_fts5_index": lambda: search.build_fts5_index(folder, cache),
        "build_vector_index": lambda: search.build_vector_index(folder, cache),
    }
    message = rf"{function}\(\) takes an open StorageFacade.*athenaeum\.storage\.facade_for"
    with pytest.raises(TypeError, match=message):
        calls[function]()
    assert not cache.exists()
