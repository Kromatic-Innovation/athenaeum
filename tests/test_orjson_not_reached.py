"""SECURITY.md says athenaeum does not reach the vulnerable ``orjson`` code
(athenaeum#4350). ``orjson`` arrives with ``chromadb`` through the ``[vector]``
extra, and only chromadb's HTTP server and clients call it. These tests keep
that true: nothing under ``src/athenaeum`` imports it, and the vector index
athenaeum builds, searches, refreshes and prunes never calls it.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.search import VectorBackend

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"


def find_orjson_imports(root: Path) -> list[str]:
    """Return ``path:line`` for each import of ``orjson`` under *root*."""
    hits: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            if any(name.split(".")[0] == "orjson" for name in names):
                hits.append(f"{path.relative_to(root)}:{node.lineno}")
    return hits


def test_src_never_imports_orjson() -> None:
    assert SRC.is_dir()
    assert find_orjson_imports(SRC) == []


@pytest.mark.parametrize(
    "line", ["import orjson", "import orjson as json", "from orjson import loads"]
)
def test_scanner_flags_an_orjson_import(tmp_path: Path, line: str) -> None:
    """Negative control: an import added to the tree must be caught."""
    (tmp_path / "clean.py").write_text("import json  # not orjson\n", encoding="utf-8")
    assert find_orjson_imports(tmp_path) == []
    (tmp_path / "bad.py").write_text(f"def f():\n    {line}\n", encoding="utf-8")
    assert find_orjson_imports(tmp_path) == ["bad.py:2"]


@pytest.fixture
def orjson_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every ``orjson.loads`` / ``orjson.dumps`` call made in the test."""
    pytest.importorskip("chromadb")
    orjson = pytest.importorskip("orjson")
    calls: list[str] = []

    def counted(name: str) -> Any:
        real = getattr(orjson, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return real(*args, **kwargs)

        return call

    for name in ("loads", "dumps"):
        monkeypatch.setattr(orjson, name, counted(name))
    # The counter must count, or the assertions below would prove nothing.
    assert orjson.loads(orjson.dumps({"a": 1})) == {"a": 1}
    assert calls == ["dumps", "loads"]
    calls.clear()
    return calls


def _page(wiki: Path, name: str, body: str) -> None:
    front = json.dumps(name)
    (wiki / f"{name}.md").write_text(f"---\nname: {front}\n---\n\n{body}\n", encoding="utf-8")


def test_vector_index_lifecycle_never_calls_orjson(
    tmp_path: Path, open_test_store: Any, orjson_calls: list[str]
) -> None:
    root = tmp_path / "store"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    cache = tmp_path / "cache"
    _page(wiki, "harbour-crane", "The crane lifts containers from ships.")
    _page(wiki, "night-ferry", "The ferry sails after midnight.")
    backend = VectorBackend()

    def indexed() -> set[str]:
        return {hit[0] for hit in backend.query("crane ferry lighthouse", cache, n=10)}

    # Build and search.
    assert backend.build_index(open_test_store(root), cache) == 2
    assert indexed() == {"harbour-crane.md", "night-ferry.md"}

    # Refresh: one page changed, one added, one deleted.
    _page(wiki, "harbour-crane", "The crane was replaced last spring.")
    _page(wiki, "old-lighthouse", "The lighthouse is now a museum.")
    (wiki / "night-ferry.md").unlink()
    assert backend.build_index(open_test_store(root), cache) == 2
    assert indexed() == {"harbour-crane.md", "old-lighthouse.md"}

    # Remove one page by id, then the whole surface.
    backend.purge_ids(["old-lighthouse.md"], cache)
    assert indexed() == {"harbour-crane.md"}
    assert backend.remove_surface(cache, "wiki") == 1
    assert indexed() == set()

    assert orjson_calls == []
