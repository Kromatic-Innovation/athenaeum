# SPDX-License-Identifier: Apache-2.0
"""A store stands for the path the MCP server and memory adapter modules used to take
(athenaeum#3902, plan athenaeum#3275): the converted functions give the same result for a
store from the ``store`` fixture as for the path form."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.auto_memory_prune import discover_auto_pages
from athenaeum.claude_code_lifecycle import _config_lines, drift_report, sidecar_context
from athenaeum.memory_class_backfill import build_backfill_report, discover_wiki_pages
from athenaeum.storage import as_store, resolve_store_arg
from tests.store_support import wiki_store


def _wiki(root: Path) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(exist_ok=True)
    (wiki / "auto-one.md").write_text("---\ntype: auto-memory\n---\nbody\n", encoding="utf-8")
    (wiki / "plain.md").write_text("---\ntype: note\n---\nbody\n", encoding="utf-8")
    return wiki


def test_discover_auto_pages_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    by_path = discover_auto_pages(resolve_store_arg(wiki, "wiki_root").store)
    assert discover_auto_pages(store) == by_path == [wiki / "auto-one.md"]


def test_discover_wiki_pages_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    assert discover_wiki_pages(store) == discover_wiki_pages(
        resolve_store_arg(wiki, "wiki_root").store
    )
    assert {p.name for p in discover_wiki_pages(store)} == {"auto-one.md", "plain.md"}


def test_build_backfill_report_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    from_store = build_backfill_report(store).to_dict()
    from_path = build_backfill_report(resolve_store_arg(wiki, "wiki_root").store).to_dict()
    assert from_store == from_path
    assert from_store["scanned"] == 2


def test_drift_report_and_config_lines_store_match_path(
    store: Any, tmp_path: Path, open_test_store: Any
) -> None:
    missing = tmp_path / "absent"
    assert drift_report(store) == drift_report(as_store(tmp_path))
    assert drift_report(open_test_store(missing)) == ""
    assert _config_lines(store) == _config_lines(as_store(tmp_path))


def test_sidecar_context_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    (wiki / "a.md").write_text('---\nname: "Widget Works"\ntags: [widgetworks]\n---\nbody\n')
    from_path = sidecar_context("/projects/widgetworks", resolve_store_arg(wiki, "wiki_root").store)
    assert "Widget Works" in from_path
    assert sidecar_context("/projects/widgetworks", store) == from_path


def test_remember_write_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum.mcp_server import remember_write

    raw = tmp_path / "raw"
    raw.mkdir()
    from_store = remember_write(store, "A fact about widgets.", "s", sources="user:x")
    from_path = remember_write(raw, "A fact about widgets.", "t", sources="user:x")
    assert from_store.startswith(f"Saved to {raw / 's'}")
    assert from_path.startswith(f"Saved to {raw / 't'}")
    (a,), (b,) = ((raw / d).glob("*.md") for d in "st")
    assert a.read_text().split("---")[-1] == b.read_text().split("---")[-1]
    assert "A fact about widgets." in a.read_text()


def test_remember_write_has_no_legacy_raw_keyword(tmp_path: Path) -> None:
    """athenaeum#3919: the raw folder goes in the store slot; ``raw_root=`` is gone."""
    from athenaeum.mcp_server import remember_write

    raw = tmp_path / "raw"
    raw.mkdir()
    with pytest.raises(TypeError, match="a store is required"):
        remember_write(None, "A fact about widgets.", "u", sources="user:x")
    with pytest.raises(TypeError, match="raw_root"):
        remember_write(  # type: ignore[call-arg]
            None, "A fact about widgets.", "u", sources="user:x", raw_root=raw
        )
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
    from athenaeum.mcp_server import recall_search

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
    from athenaeum.mcp_server import entity_read, recall_search

    wiki = _wiki(tmp_path)
    wiki_arg: Any = str(wiki) if as_text else wiki
    root_arg: Any = str(tmp_path) if as_text else tmp_path
    with pytest.raises(TypeError, match=r"recall_search\(\) takes a StorageFacade.*facade_for"):
        recall_search(wiki_arg, "sprockets")
    with pytest.raises(TypeError, match=r"entity_read\(\) takes a StorageFacade.*facade_for"):
        entity_read(root_arg, "0000", page_class="entity")


def test_corpus_relative_saved_reply_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum.mcp_server import _corpus_relative_saved_reply

    raw = tmp_path / "raw"
    (raw / "s").mkdir(parents=True)
    result = f"Saved to {raw / 's' / 'n.md'}"
    assert _corpus_relative_saved_reply(result, store) == _corpus_relative_saved_reply(
        result, resolve_store_arg(raw, "raw_root").store
    )
    assert _corpus_relative_saved_reply(result, store) == "Saved to raw/s/n.md"


def test_staged_path_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum._cmd_import_memory import _staged_path
    from athenaeum.memory_discovery import MemoryFile, ProjectMemory

    file = MemoryFile(path=tmp_path / "src" / "n.md", size_bytes=1, mtime=1.0)
    project = ProjectMemory(scope="proj", memory_dir=tmp_path / "src", files=(file,))
    assert _staged_path(store, project, file) == tmp_path / "raw" / "auto-memory" / "proj" / "n.md"
