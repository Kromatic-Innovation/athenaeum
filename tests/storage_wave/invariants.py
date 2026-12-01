# SPDX-License-Identifier: Apache-2.0
"""The review findings of the storage wave, as code (athenaeum#3602).

Shared by ``test_invariants.py`` and ``scripts/lane_preflight.py`` so the test and the
preflight cannot disagree about what a swallowed storage refusal is.

``except OSError`` around a storage call swallows ``AccessDenied``, which is a
``PermissionError``. A handler is flagged when all of these hold:

* it catches ``OSError``, ``IOError``, ``EnvironmentError`` or ``PermissionError``;
* the ``try`` body uses a name imported from ``athenaeum.storage`` (the facade, a
  ``Space``, the local face): a call that can raise a refusal;
* the handler names none of ``AccessDenied``, ``LocalRefusal`` and ``BackendKeyError``
  (naming one in the tuple is a deliberate best-effort fallback, not an accident), does
  not itself ``raise``, and no earlier handler of the same ``try`` names one of them and
  re-raises.

The fix is an earlier ``except (AccessDenied, LocalRefusal, BackendKeyError): raise``.
"""

from __future__ import annotations

import ast
import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

REFUSALS = frozenset({"AccessDenied", "LocalRefusal", "BackendKeyError"})
OS_ERRORS = frozenset({"OSError", "IOError", "EnvironmentError", "PermissionError"})
OSERROR_ALLOWLIST = HERE / "oserror_swallow_allowlist.txt"
KIND_MODES = HERE / "kind_write_modes.csv"


def _handler_names(node: ast.expr | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Tuple):
        return set().union(*(_handler_names(e) for e in node.elts)) if node.elts else set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    return set()


def _storage_names(tree: ast.AST) -> set[str]:
    """Local names bound by an import from ``athenaeum.storage`` (or the package itself)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        parts = module.split(".")
        if "storage" in parts:
            names.update(a.asname or a.name for a in node.names)
        elif module in ("", "athenaeum"):
            names.update(a.asname or a.name for a in node.names if a.name == "storage")
    return names


def _raises(handler: ast.ExceptHandler) -> bool:
    return any(isinstance(n, ast.Raise) for n in ast.walk(handler))


class _Finder(ast.NodeVisitor):
    def __init__(self, storage: set[str]) -> None:
        self.storage = storage
        self.scope: list[str] = []
        self.found: list[tuple[str, int]] = []

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def visit_Try(self, node: ast.Try) -> None:
        uses_storage = any(
            isinstance(n, ast.Name) and n.id in self.storage for b in node.body for n in ast.walk(b)
        )
        guarded = False
        for handler in node.handlers:
            names = _handler_names(handler.type)
            if names & REFUSALS and _raises(handler) and not names & OS_ERRORS:
                guarded = True
            if (
                names & OS_ERRORS
                and uses_storage
                and not names & REFUSALS
                and not guarded
                and not _raises(handler)
            ):
                self.found.append((".".join(self.scope) or "<module>", handler.lineno))
        self.generic_visit(node)

    visit_TryStar = visit_Try  # type: ignore[assignment]


def swallowing_handlers(source: str) -> list[str]:
    """Allowlist keys (``qualname:ordinal``) of each swallowing handler in *source*."""
    tree = ast.parse(source)
    finder = _Finder(_storage_names(tree))
    finder.visit(tree)
    seen: dict[str, int] = {}
    keys = []
    for qualname, _line in sorted(finder.found, key=lambda f: f[1]):
        seen[qualname] = seen.get(qualname, 0) + 1
        keys.append(f"{qualname}:{seen[qualname]}")
    return keys


def read_allowlist(path: Path = OSERROR_ALLOWLIST) -> set[str]:
    """``module::qualname:ordinal`` lines; ``#`` comments and blanks are ignored."""
    if not path.is_file():
        return set()
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def done_modules(done_dir: Path = HERE / "done") -> list[str]:
    names: list[str] = []
    for path in sorted(done_dir.glob("*.txt")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                names.append(line)
    return names


def swallow_keys(modules: dict[str, Path], names: list[str]) -> set[str]:
    """Every ``module::qualname:ordinal`` the done modules *names* produce."""
    keys: set[str] = set()
    for name in names:
        path = modules.get(name)
        if path is None:
            continue
        keys.update(f"{name}::{k}" for k in swallowing_handlers(path.read_text(encoding="utf-8")))
    return keys


def read_kind_modes(path: Path = KIND_MODES) -> dict[str, tuple[str, str]]:
    """``kind -> (mode, source)`` from ``kind_write_modes.csv``."""
    with path.open(encoding="utf-8", newline="") as handle:
        return {row["kind"]: (row["mode"], row["source"]) for row in csv.DictReader(handle)}
