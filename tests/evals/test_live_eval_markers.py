# SPDX-License-Identifier: Apache-2.0
"""A live eval file with no marker is never selected by ``pytest -m eval``.

It also runs in the default suite, where each test skips for want of a model,
so nothing fails and nothing is measured (athenaeum#4227). Offline.
"""

from __future__ import annotations

import ast
from pathlib import Path

#: Markers that a paid run selects; both are left out of the default suite.
_LIVE_MARKERS = {"eval", "calibration"}
_LIVE_CALLS = {"build_live_client", "live_ready"}
#: Tests the client builder itself, against a faked environment.
_NOT_LIVE = {"test_cli_tool_passthrough_driver.py"}


def _takes_a_live_client(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _LIVE_CALLS
        for node in ast.walk(tree)
    )


def _module_markers(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        ):
            found |= {n.attr for n in ast.walk(node.value) if isinstance(n, ast.Attribute)}
    return found


def unmarked(sources: dict[str, str]) -> list[str]:
    """The names of the files that take a live client and carry no live marker."""
    missing = []
    for name, source in sorted(sources.items()):
        tree = ast.parse(source)
        if name in _NOT_LIVE or not _takes_a_live_client(tree):
            continue
        if not _module_markers(tree) & _LIVE_MARKERS:
            missing.append(name)
    return missing


def eval_files(folder: Path) -> set[str]:
    """The files of *folder* that take a live client and carry the ``eval`` marker."""
    trees = {path.name: ast.parse(path.read_text("utf-8")) for path in folder.glob("test_*.py")}
    return {
        name
        for name, tree in trees.items()
        if name not in _NOT_LIVE and _takes_a_live_client(tree) and "eval" in _module_markers(tree)
    }


def test_every_live_eval_file_carries_a_marker() -> None:
    files = Path(__file__).parent.glob("test_*.py")

    assert unmarked({path.name: path.read_text("utf-8") for path in files}) == []


def test_an_unmarked_live_file_is_named() -> None:
    live = "def client():\n    return build_live_client()\n"
    documented = '"""Marker: ``pytest.mark.eval``."""\n' + live
    marked = "pytestmark = pytest.mark.eval\n" + live

    assert unmarked({"a.py": documented, "b.py": marked}) == ["a.py"]
