"""athenaeum#3878: an exception class must not be imported inside the ``try`` that catches it.

If that import raises, the name is never bound, the ``except`` clause's own lookup raises
``UnboundLocalError``, and the real failure is lost.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest

from athenaeum import mcp_server, sensitivity_routing
from athenaeum.init import init_knowledge_dir
from athenaeum.mcp_server import remember_write


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


SRC = Path(mcp_server.__file__).resolve().parent


def _bound_names(stmts: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    names.add((alias.asname or alias.name).split(".")[0])
    return names


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return set()
    return {n.id for n in ast.walk(handler.type) if isinstance(n, ast.Name)}


def find_self_masking_imports(source: str) -> list[tuple[int, str]]:
    """Return ``(line, name)`` for each name imported in a ``try`` body and caught by it."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.Try, ast.TryStar)):
            continue
        imported = _bound_names(node.body)
        for handler in node.handlers:
            for name in sorted(imported & _handler_names(handler)):
                hits.append((handler.lineno, name))
    return hits


def test_no_exception_imported_inside_the_try_that_catches_it() -> None:
    offenders = [
        f"{path.relative_to(SRC)}:{line} {name}"
        for path in sorted(SRC.rglob("*.py"))
        for line, name in find_self_masking_imports(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_guard_flags_the_synthetic_pattern() -> None:
    snippet = (
        "def f():\n"
        "    try:\n"
        "        from pkg.mod import Boom, run\n"
        "        run()\n"
        "    except Boom as exc:\n"
        "        return str(exc)\n"
    )
    assert find_self_masking_imports(snippet) == [(5, "Boom")]


def test_guard_ignores_an_import_before_the_try() -> None:
    snippet = (
        "def f():\n"
        "    from pkg.mod import Boom, run\n"
        "    try:\n"
        "        run()\n"
        "    except Boom as exc:\n"
        "        return str(exc)\n"
    )
    assert find_self_masking_imports(snippet) == []


def _remember(kb: Path) -> str:
    return remember_write(
        _store(kb),
        "plain note about nothing sensitive",
        "sessions",
        sources="user-stated:test",
        config=None,
    )


def test_routing_import_failure_is_named_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "knowledge"
    init_knowledge_dir(kb)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setitem(sys.modules, "athenaeum.storage.value_routing", None)
    result = _remember(kb)
    assert result.startswith("Error: value routing unavailable")
    assert "value_routing" in result
    assert "UnboundLocalError" not in result and "cannot access local variable" not in result
    assert not list((kb / "raw").rglob("*.md"))


def test_routing_error_keeps_its_own_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = tmp_path / "knowledge"
    init_knowledge_dir(kb)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    def _boom(*args: Any, **kwargs: Any) -> str:
        raise sensitivity_routing.SensitivityRoutingError("vault is down")

    from athenaeum.storage import value_routing

    monkeypatch.setattr(value_routing, "screen_note_for_intake", _boom)
    result = _remember(kb)
    assert result == "Error: value routing failed, nothing was written: vault is down"
    assert not list((kb / "raw").rglob("*.md"))
