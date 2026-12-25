"""Clusters outside the wiki with the same file names keep their own verdicts (athenaeum#3919)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from athenaeum import storage
from athenaeum.cluster_comparator import (
    _member_id,
    run_cluster_comparator,
)
from athenaeum.models import AutoMemoryFile
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import content_reader_for
from athenaeum.storage.runlock import RunLock


def _client() -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = json.dumps(
        {
            "content_relation": "equivalent",
            "conflicting_passages": [],
            "predicate_a": "a",
            "predicate_b": "a",
            "rationale": "r",
        }
    )
    response = MagicMock()
    response.content = [block]
    response.stop_reason = "end_turn"
    response.usage.input_tokens = response.usage.output_tokens = 1
    response.usage.cache_creation_input_tokens = 0
    response.usage.cache_read_input_tokens = 0
    client = MagicMock()
    client.messages.create.return_value = response
    return client


def _member(root: Path, scope: str, name: str) -> AutoMemoryFile:
    path = root / "raw" / "auto-memory" / scope / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {scope}\n---\n{scope} {name} says so.\n", encoding="utf-8")
    return AutoMemoryFile(
        path=path, origin_scope=scope, memory_type="user", reader=content_reader_for(root)
    )


def test_same_file_names_in_two_scopes_are_compared_separately(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n", encoding="utf-8")
    client = _client()
    results = {}
    with acting_as(RequestContext.system("cli")):
        store = storage.facade_for(root)
        lock = RunLock(root)
        lock.acquire()
        try:
            for scope in ("alpha", "beta"):
                members = [_member(root, scope, n) for n in ("user_tea.md", "user_coffee.md")]
                results[scope] = run_cluster_comparator(members, client, store=store, lock=lock)
        finally:
            lock.release()

    assert not results["beta"].memoised, results["beta"]
    assert client.messages.create.call_count == 2
    ids = {scope: {r.outcomes[0][0], r.outcomes[0][1]} for scope, r in results.items()}
    assert not ids["alpha"] & ids["beta"], ids
    assert all(i.startswith("raw:alpha") for i in ids["alpha"]), ids


def test_a_member_inside_the_wiki_keeps_its_bare_id(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    path = wiki / "user_tea.md"
    path.write_text("---\nname: tea\n---\n", encoding="utf-8")
    member = AutoMemoryFile(
        path=path, origin_scope="alpha", memory_type="user", reader=content_reader_for(tmp_path)
    )

    assert _member_id(member, wiki) == "user-tea"


def test_a_wiki_page_and_a_raw_memory_of_one_scope_have_two_ids(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    (wiki / "alpha").mkdir(parents=True)
    page = wiki / "alpha" / "user_tea.md"
    page.write_text("---\nname: tea\n---\n", encoding="utf-8")
    compiled = AutoMemoryFile(
        path=page, origin_scope="alpha", memory_type="user", reader=content_reader_for(tmp_path)
    )
    raw = _member(tmp_path, "alpha", "user_tea.md")

    assert _member_id(compiled, wiki) == "alpha-user-tea"
    assert _member_id(raw, wiki) == "raw:alpha-user-tea"
