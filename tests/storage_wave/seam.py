# SPDX-License-Identifier: Apache-2.0
"""Seam-pinned tests (athenaeum#3602): count the storage facade, never spy on the stdlib.

Four storage-wave test PRs had to be redone because they spied on ``Path.read_text``,
``shutil.move`` or ``atomic_write_text`` to prove a module went through storage. A spy on
the stdlib breaks when the implementation changes how it reaches the disk; a count of
facade calls does not. Two parts:

* :func:`facade_io_counts`, a fixture (registered in ``tests/conftest.py``) that counts the
  reads and writes made through ``StorageFacade``;
* :func:`seam_monkeypatches`, the scan behind ``test_seam_monkeypatch_lint.py``, which
  rejects a monkeypatch of ``pathlib.Path``, ``shutil`` or ``builtins.open`` outside
  ``tests/storage/``. Offenders that predate the lint are in
  ``seam_monkeypatch_allowlist.txt``, which only shrinks.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
ALLOWLIST = HERE / "seam_monkeypatch_allowlist.txt"

#: ``StorageFacade`` methods that read, and that write. ``meta`` calls ``stat``, and a
#: ``Space`` method calls the facade, so each operation is counted once, at the facade.
READS = ("read", "read_many", "stat", "list")
WRITES = ("put", "append", "delete", "move", "erase", "ensure_dir", "remove_empty_dir")


@dataclass
class FacadeCounts:
    """What was done through the facade: ``counts['put']``, ``reads``, ``writes``."""

    counts: Counter[str] = field(default_factory=Counter)

    @property
    def reads(self) -> int:
        return sum(self.counts[name] for name in READS)

    @property
    def writes(self) -> int:
        return sum(self.counts[name] for name in WRITES)


def _wrap(counts: FacadeCounts, name: str, original: Any) -> Any:
    def call(*args: Any, **kwargs: Any) -> Any:
        counts.counts[name] += 1
        return original(*args, **kwargs)

    call.__name__ = name
    return call


@pytest.fixture
def facade_io_counts(monkeypatch: pytest.MonkeyPatch) -> Iterator[FacadeCounts]:
    """Count reads and writes through ``StorageFacade``; use ``.reads`` / ``.writes``."""
    from athenaeum.storage.facade import StorageFacade

    counts = FacadeCounts()
    for name in (*READS, *WRITES):
        monkeypatch.setattr(StorageFacade, name, _wrap(counts, name, getattr(StorageFacade, name)))
    yield counts


# -- the lint ------------------------------------------------------------------------------

_PATCHERS = frozenset({"setattr", "patch", "object"})


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _target(call: ast.Call) -> str | None:
    """The dotted name a ``setattr``/``patch``/``patch.object`` call replaces, if readable."""
    func = call.func
    if not isinstance(func, (ast.Attribute, ast.Name)):
        return None
    name = func.attr if isinstance(func, ast.Attribute) else func.id
    if name not in _PATCHERS or not call.args:
        return None
    receiver = _dotted(func.value) if isinstance(func, ast.Attribute) else ""
    if name == "object" and not (receiver or "").endswith("patch"):
        return None
    if name == "setattr" and not isinstance(func, ast.Attribute):
        return None  # the builtin, not monkeypatch
    first = call.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value  # patch("a.b") or monkeypatch.setattr("a.b", value)
    base = _dotted(first)
    second = call.args[1] if len(call.args) > 1 else None
    if base and isinstance(second, ast.Constant) and isinstance(second.value, str):
        return f"{base}.{second.value}"
    if base and second is not None and base.rsplit(".", 1)[-1] in _DYNAMIC_RECEIVERS:
        # setattr(Path, name, ...) with a computed name: it can replace any I/O method.
        return f"{base}.{DYNAMIC}"
    return base


#: What :func:`_target` puts in place of an attribute name it cannot read.
DYNAMIC = "<dynamic>"
_DYNAMIC_RECEIVERS = frozenset({"Path", "PosixPath", "WindowsPath", "PurePath", "builtins"})


def _is_seam_target(dotted: str) -> bool:
    parts = dotted.split(".")
    if parts[-2:] == ["builtins", DYNAMIC]:
        return True
    if "shutil" in parts[:-1] or (parts and parts[-1] == "shutil"):
        return True
    for i, part in enumerate(parts):
        if part in ("Path", "PosixPath", "WindowsPath", "PurePath") and i < len(parts) - 1:
            return True
    return parts[-2:] == ["builtins", "open"]


class _Scan(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.hits: list[str] = []

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        target = _target(node)
        if target and _is_seam_target(target):
            self.hits.append(f"{'.'.join(self.scope) or '<module>'}::{target}")
        self.generic_visit(node)


def seam_monkeypatches(source: str) -> list[str]:
    """``qualname::target`` for each monkeypatch of Path I/O, ``shutil`` or ``builtins.open``."""
    scan = _Scan()
    scan.visit(ast.parse(source))
    return sorted(set(scan.hits))


def offenders(tests_dir: Path = TESTS) -> set[str]:
    """``tests/file.py::qualname::target`` for every offender outside ``tests/storage/``."""
    found: set[str] = set()
    for path in sorted(tests_dir.rglob("*.py")):
        rel = path.relative_to(tests_dir.parent).as_posix()
        if rel.startswith("tests/storage/") or rel == "tests/storage_wave/seam.py":
            continue
        try:
            hits = seam_monkeypatches(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        found.update(f"{rel}::{hit}" for hit in hits)
    return found


def read_allowlist(path: Path = ALLOWLIST) -> set[str]:
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}
