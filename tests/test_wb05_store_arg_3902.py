# SPDX-License-Identifier: Apache-2.0
"""A store stands for the path the MCP server and memory adapter modules used to take
(athenaeum#3902, plan athenaeum#3275): the converted functions give the same result for a
store from the ``store`` fixture as for the path form."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.auto_memory_prune import discover_auto_pages
from athenaeum.claude_code_lifecycle import _config_lines, drift_report, sidecar_context
from athenaeum.memory_class_backfill import build_backfill_report, discover_wiki_pages


def _wiki(root: Path) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(exist_ok=True)
    (wiki / "auto-one.md").write_text("---\ntype: auto-memory\n---\nbody\n", encoding="utf-8")
    (wiki / "plain.md").write_text("---\ntype: note\n---\nbody\n", encoding="utf-8")
    return wiki


def test_discover_auto_pages_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    assert discover_auto_pages(store) == discover_auto_pages(wiki) == [wiki / "auto-one.md"]
    assert discover_auto_pages(wiki_root=wiki) == [wiki / "auto-one.md"]


def test_discover_wiki_pages_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    assert discover_wiki_pages(store) == discover_wiki_pages(wiki)
    assert {p.name for p in discover_wiki_pages(store)} == {"auto-one.md", "plain.md"}


def test_build_backfill_report_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    from_store = build_backfill_report(store).to_dict()
    from_path = build_backfill_report(wiki).to_dict()
    assert from_store == from_path
    assert from_store["scanned"] == 2


def test_drift_report_and_config_lines_store_match_path(store: Any, tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    assert drift_report(store) == drift_report(tmp_path)
    assert drift_report(missing) == ""
    assert _config_lines(store) == _config_lines(tmp_path)


def test_sidecar_context_store_matches_path(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    (wiki / "a.md").write_text('---\nname: "Widget Works"\ntags: [widgetworks]\n---\nbody\n')
    from_path = sidecar_context("/projects/widgetworks", wiki)
    assert "Widget Works" in from_path
    assert sidecar_context("/projects/widgetworks", store) == from_path
    assert sidecar_context("/projects/widgetworks", wiki_root=wiki) == from_path


def test_remember_write_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum.mcp_server import remember_write

    raw = tmp_path / "raw"
    raw.mkdir()
    reply = remember_write(store, "A fact about widgets.", "s", sources="user:x")
    assert reply.startswith("Saved to ")
    (written,) = (raw / "s").glob("*.md")
    assert "A fact about widgets." in written.read_text()


def test_recall_search_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum.mcp_server import recall_search

    wiki = _wiki(tmp_path)
    (wiki / "widgets.md").write_text(
        "---\nname: Widgets\ntype: note\n---\nAll about sprockets.\n", encoding="utf-8"
    )
    by_path = recall_search(wiki, "sprockets")
    by_store = recall_search(store, "sprockets")
    assert "Widgets" in by_path
    assert by_store == by_path


def test_corpus_relative_saved_reply_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum.mcp_server import _corpus_relative_saved_reply

    raw = tmp_path / "raw"
    (raw / "s").mkdir(parents=True)
    result = f"Saved to {raw / 's' / 'n.md'}"
    assert _corpus_relative_saved_reply(result, store) == _corpus_relative_saved_reply(
        result, raw
    )
    assert _corpus_relative_saved_reply(result, store) == "Saved to raw/s/n.md"


def test_staged_path_store_matches_path(store: Any, tmp_path: Path) -> None:
    from athenaeum._cmd_import_memory import _staged_path
    from athenaeum.memory_discovery import MemoryFile, ProjectMemory

    file = MemoryFile(path=tmp_path / "src" / "n.md", size_bytes=1, mtime=1.0)
    project = ProjectMemory(scope="proj", memory_dir=tmp_path / "src", files=(file,))
    assert _staged_path(store, project, file) == _staged_path(tmp_path, project, file)
    assert _staged_path(store, project, file) == tmp_path / "raw" / "auto-memory" / "proj" / "n.md"
