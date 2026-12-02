# SPDX-License-Identifier: Apache-2.0
"""Layering assertions for ``athenaeum.storage.filestore`` (issue athenaeum#976).

Design note §6.4, closing paragraph: "S1's acceptance should assert the
layering explicitly, since a store abstraction is exactly the kind of module
that attracts upward imports." This pins two things mechanically rather
than by review alone:

* ``athenaeum.storage.filestore`` stays import-light — no heavy third-party
  dependency (pydantic, anthropic, chromadb, fastmcp, numpy) and no upward
  import of a higher-layer module (``search``, ``librarian``, ``mcp_server``, ...).
* The ``athenaeum.storage.filestore`` <-> ``athenaeum.storage.routing`` edge is
  ONE-DIRECTIONAL (the storage resolver imports the file store, never the
  reverse — see the file store's module docstring for why the design note's own
  stated module split for ``resolve_store_for_class`` had to be adjusted:
  the reverse edge is exactly what
  ``tests/test_import_graph_acyclic.py``'s zero-tolerance SCC guard, pinned
  to an empty baseline since issue athenaeum#640, rejects — including a
  call-time-deferred import, since that guard counts function-local edges
  too). This file's own mini cycle check below is a second, focused proof
  of the same invariant these two modules must not regress, independent of
  the repo-wide guard.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

# The package directory is found through the package so no path names a file that
# moved (the package ``__init__`` holds no code; ``routing`` holds the resolver).
_STORAGE_DIR = Path(importlib.import_module("athenaeum.storage").__file__).parent
_FILESTORE = _STORAGE_DIR / "filestore.py"
_STORAGE_ROUTING = _STORAGE_DIR / "routing.py"

# Modules athenaeum.storage.filestore may import from, beyond the standard library.
# The git backend imports nothing from the file store.
_ALLOWED_ATHENAEUM_IMPORTS = {
    "athenaeum.storage.backends.gitexec",
    "athenaeum.storage.paths",
    "athenaeum.models",
    "athenaeum.storage.backends.git",
}

# Third-party packages that would drag heavy deps into the seam.
_FORBIDDEN_THIRD_PARTY = {"pydantic", "anthropic", "chromadb", "fastmcp", "numpy"}

# Higher-layer athenaeum modules that must never be imported from the seam.
_FORBIDDEN_ATHENAEUM_MODULES = {
    "athenaeum.search",
    "athenaeum.librarian",
    "athenaeum.mcp_server",
    "athenaeum.quarantine",
    "athenaeum.pii",
    "athenaeum.corrections",
}


def _all_imports(path: Path) -> set[str]:
    """Every ``athenaeum.X`` module name imported anywhere in *path*'s AST —
    top-level AND function-local — matching how
    ``tests/test_import_graph_acyclic.py`` builds its graph, so this file's
    narrower check agrees with the repo-wide guard about what counts as an
    edge."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "athenaeum":
                    names.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] == "athenaeum":
                names.add(node.module)
    return names


def test_store_module_import_light() -> None:
    imports = _all_imports(_FILESTORE)

    athenaeum_imports = {name for name in imports if name.split(".")[0] == "athenaeum"}
    unexpected = athenaeum_imports - _ALLOWED_ATHENAEUM_IMPORTS
    assert not unexpected, (
        f"athenaeum.storage.filestore imports {unexpected} — only "
        f"{_ALLOWED_ATHENAEUM_IMPORTS} are allowed"
    )

    top_level_packages = {name.split(".")[0] for name in imports}
    forbidden_hit = top_level_packages & _FORBIDDEN_THIRD_PARTY
    assert not forbidden_hit, (
        f"athenaeum.storage.filestore imports heavy third-party package(s) {forbidden_hit} — "
        "the seam must stay import-light"
    )

    forbidden_hit_athenaeum = athenaeum_imports & _FORBIDDEN_ATHENAEUM_MODULES
    assert not forbidden_hit_athenaeum, (
        f"athenaeum.storage.filestore imports higher-layer module(s) {forbidden_hit_athenaeum} — "
        "this is exactly the upward-import failure mode §6.4 warns about"
    )


def test_store_never_imports_storage_not_even_deferred() -> None:
    """The file store must have NO edge to the storage package root or its routing
    layer — top-level or function-local. This is the load-bearing half of the
    one-directional shape: it is what lets the storage resolver safely import the
    file store."""
    imports = _all_imports(_FILESTORE)
    assert "athenaeum.storage" not in imports
    assert "athenaeum.storage.routing" not in imports


def test_storage_imports_store_at_module_level() -> None:
    """The other half: the storage resolver DOES import the file store, at module
    level (real, not deferred) — this is what makes ``resolve_store_for_class``
    a genuine function in the storage resolver rather than a call-time-deferred
    wrapper (which the repo's import-graph guard would treat identically to
    a module-level import anyway)."""
    tree = ast.parse(_STORAGE_ROUTING.read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "athenaeum.storage.filestore":
            top_level_imports.add(node.module)
    assert "athenaeum.storage.filestore" in top_level_imports


def test_store_and_storage_form_no_scc() -> None:
    """A minimal, self-contained cycle check over just these two modules (rather
    than depending on ``tests/test_import_graph_acyclic.py``'s internals) —
    belt-and-suspenders for the specific edge this slice adds."""
    store_imports = _all_imports(_FILESTORE) & {"athenaeum.storage.routing"}
    routing_imports = _all_imports(_STORAGE_ROUTING) & {"athenaeum.storage.filestore"}
    # A 2-node cycle exists iff each imports the other.
    cycle = bool(store_imports) and bool(routing_imports)
    assert not cycle, "athenaeum.storage.filestore <-> routing form a 2-node import cycle"


def test_store_and_storage_modules_import_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt-and-suspenders: actually re-import both modules fresh and confirm no
    circular-import error surfaces at runtime, not just in the AST checks above."""
    # Restore the original module objects afterwards (athenaeum#3404): a fresh
    # ``athenaeum.storage`` left in ``sys.modules`` would carry its own copy of
    # the run counters, while every test module that already imported from the
    # original keeps writing to (and reading) the old one.
    import athenaeum

    for name in ("athenaeum.storage.filestore", "athenaeum.storage"):
        # the import below also rebinds the attribute on the package; undo both
        owner = importlib.import_module(name.rpartition(".")[0] or "athenaeum")
        monkeypatch.setattr(owner, name.rpartition(".")[2], sys.modules[name], raising=False)
        monkeypatch.delitem(sys.modules, name, raising=False)
    # the package resolves its names from ``routing``; re-import that fresh too
    monkeypatch.delitem(sys.modules, "athenaeum.storage.routing", raising=False)
    store_module = importlib.import_module("athenaeum.storage.filestore")
    storage_module = importlib.import_module("athenaeum.storage")
    assert athenaeum is not None
    assert hasattr(store_module, "FilesystemStore")
    assert hasattr(storage_module, "resolve_store_for_class")
    assert not hasattr(store_module, "resolve_store_for_class")
