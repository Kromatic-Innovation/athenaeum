# SPDX-License-Identifier: Apache-2.0
"""Every pipeline phase does its work on a store that is not git (athenaeum#3221).

The other tests here assert what a phase must not touch, on a store with nothing in it.
A phase that stops at its first line passes them. Here each phase is given something to
do, and the test asserts it was done: on the in-memory backend, on plain files without
history, and on plain files beside a vault kept in memory.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from athenaeum.request_context import acting_as
from athenaeum.storage import close_facade, open_facade
from tests.storage_wave.support import files_no_git_config, memory_config
from tests.storage_wave.support import test_caller as caller

EXTRA: dict[str, Any] = {
    "recall": {"extra_intake_roots": ["raw/auto-memory"]},
    "librarian": {
        "live_session_guard": False,
        "corrections": {"fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}}},
    },
}
VAULT = {
    "backend": "memory",
    "surface_root": "contacts",
    "sensitive": True,
    "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
}
RAW_NAME = "sessions/20260101T000000Z-aaaa0001.md"
RAW_PAGE = (
    b"---\nuid: p-0001\ntype: person\nname: Alice Example\n"
    b"tags: [active]\naccess: internal\n---\n\nNotes about Alice Example.\n"
)
SCOPE = "auto-memory/-proj-home"
MEMORY = (
    b"---\nname: Tea order\ntype: feedback\noriginSessionId: sess-1\noriginTurn: 3\n"
    b"sources:\n  - session: sess-1\n    turn: 3\n---\nThe team drinks green tea.\n"
)


def _config(kind: str) -> dict[str, Any]:
    config = {**(memory_config() if kind == "memory" else files_no_git_config()), **EXTRA}
    if kind == "memory-vault":
        config["storage"] = {**config["storage"], "adapters": {"contacts": VAULT}}
    return config


@pytest.fixture(params=["memory", "files", "memory-vault"])
def store(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    import anthropic

    client = MagicMock()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
    config = _config(request.param)
    root = tmp_path / "knowledge"
    if request.param != "memory":
        (root / "wiki").mkdir(parents=True)
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with acting_as(caller()):
        opened = open_facade(config, root, create=True)
        yield opened
        close_facade(opened)
    client.messages.create.assert_not_called()
    assert root.exists() == (request.param != "memory")


def _pages(store: Any) -> dict[str, str]:
    return {m.meta.key.name: store.pages.read(m.meta.key.name).decode() for m in store.pages.list()}


def _raws(store: Any) -> list[str]:
    return [m.meta.key.name for m in store.raw.list()]


def _run(store: Any, tmp_path: Path, **options: Any) -> int:
    from athenaeum import librarian

    return librarian.run(store, cache_dir=tmp_path / "cache", **options)


def test_intake_stores_what_remember_was_given(store: Any) -> None:
    from athenaeum.remember import remember_write

    remember_write(store, "Riley prefers terse status updates.", "session-1")
    assert any(b"Riley prefers terse" in store.raw.read(name) for name in _raws(store))


def test_run_compiles_a_raw_file_into_a_page(store: Any, tmp_path: Path) -> None:
    store.raw.put(RAW_NAME, RAW_PAGE)
    assert _run(store, tmp_path) == 0
    (page,) = [text for name, text in _pages(store).items() if name.startswith("p-0001-")]
    assert "Notes about Alice Example." in page
    assert RAW_NAME not in _raws(store)


def test_a_second_run_keeps_what_the_first_compiled(store: Any, tmp_path: Path) -> None:
    store.raw.put(RAW_NAME, RAW_PAGE)
    assert _run(store, tmp_path) == 0
    first = _pages(store)
    assert _run(store, tmp_path) == 0
    assert _pages(store) == first


def test_run_applies_a_corrections_batch(store: Any, tmp_path: Path) -> None:
    store.pages.put("p.md", b"---\nuid: person-a\ntype: person\nname: A\n---\n\n# A\n\nBody.\n")
    batch = "graph-writer/20260806T030000Z-1a2b3c4d.jsonl"
    rows = [
        {
            "record": "batch",
            "schema_version": 1,
            "submitter": "graph-writer",
            "batch_id": "20260806T030000Z-1a2b3c4d",
            "created_at": "2026-08-06T03:00:00Z",
        },
        {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "add",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:graph-writer",
            "observed_at": "2026-08-06T03:00:00Z",
        },
    ]
    store.raw.put(batch, "".join(json.dumps(row) + "\n" for row in rows).encode())
    assert _run(store, tmp_path) == 0
    assert "company-b" in _pages(store)["p.md"]
    assert batch not in _raws(store)


def test_retire_moves_a_raw_memory_into_the_wiki(store: Any, tmp_path: Path) -> None:
    from athenaeum.merge import merge_clusters_to_wiki
    from athenaeum.retire import run_retire_pass
    from athenaeum.storage import restore_undo

    name = f"{SCOPE}/feedback_tea.md"
    store.raw.put(name, MEMORY)
    cluster = {
        "cluster_id": "home-0001",
        "member_paths": ["-proj-home/feedback_tea.md"],
        "centroid_score": 1.0,
        "rationale": "singleton",
    }
    store.raw.put("_librarian-clusters.jsonl", (json.dumps(cluster) + "\n").encode())
    entries = merge_clusters_to_wiki(store)
    assert entries, "the merge must have compiled the cluster"
    cache = tmp_path / "cache"
    report = run_retire_pass(entries, store, config=None, cache_dir=cache)
    assert len(report.moved) == 1 and not report.committed
    assert name not in _raws(store)
    assert "green tea" in _pages(store)[entries[0].filename]
    (undo,) = [e for e in (cache / "undo").glob("*.undo") if e.read_bytes().endswith(MEMORY)]
    restore_undo(store, undo.stem, cache_dir=cache)
    assert store.raw.read(name) == MEMORY


def test_an_approved_merge_folds_two_pages(store: Any, tmp_path: Path) -> None:
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import list_pending_merges, write_pending_merge

    for uid, fact in (("riley-a", "Likes tea."), ("riley-b", "Plays chess.")):
        page = f"---\nuid: {uid}\ntype: person\nname: Riley\n---\n\n{fact}\n"
        store.pages.put(f"{uid}.md", page.encode())
    queue = store.directory("wiki") / "_pending_merges.md"
    write_pending_merge(
        queue,
        store=store,
        merge_target_name="riley",
        sources=["riley-a.md", "riley-b.md"],
        rationale="same person",
        draft_merged_body="Likes tea. Plays chess.",
        confidence=0.9,
    )
    (pending,) = list_pending_merges(queue)
    result = resolve_merge(
        queue, pending["id"], "approve", store=store, cache_dir=tmp_path / "cache"
    )
    assert result["ok"], result
    assert any("Likes tea. Plays chess." in text for text in _pages(store).values())
    assert not list_pending_merges(queue)


def test_recall_finds_a_page(store: Any, tmp_path: Path) -> None:
    from athenaeum.recall_service import recall_search

    store.pages.put(
        "alice.md", b"---\nuid: p-1\ntype: person\nname: Alice\n---\n\nAlice keeps bees.\n"
    )
    found = recall_search(store, "bees", cache_dir=tmp_path / "cache")
    assert "Alice" in found and "bees" in found


@pytest.mark.parametrize("backend", ["fts5", "keyword"])
def test_recall_finds_a_page_through_a_built_index(
    store: Any, tmp_path: Path, backend: str
) -> None:
    from athenaeum.librarian import reindex
    from athenaeum.recall_service import recall_search

    cache = tmp_path / "cache"
    store.pages.put(
        "alice.md", b"---\nuid: p-1\ntype: person\nname: Alice\n---\n\nAlice keeps bees.\n"
    )
    assert reindex(store=store, cache_dir=cache, backend=backend)[1] == 1
    assert "bees" in recall_search(store, "bees", search_backend=backend, cache_dir=cache)
    store.pages.put(
        "alice.md", b"---\nuid: p-1\ntype: person\nname: Alice\n---\n\nAlice keeps goats.\n"
    )
    store.pages.put(
        "bob.md", b"---\nuid: p-2\ntype: person\nname: Bob\n---\n\nBob plays chess.\n"
    )
    reindex(store=store, cache_dir=cache, backend=backend)
    assert "goats" in recall_search(store, "goats", search_backend=backend, cache_dir=cache)
    assert "chess" in recall_search(store, "chess", search_backend=backend, cache_dir=cache)
