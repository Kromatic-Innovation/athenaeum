# SPDX-License-Identifier: Apache-2.0
"""The byte-dependent writers list is bound to the source (athenaeum#3522).

``byte_dependent_writers.txt`` records, for every writer that depends on stored bytes
equalling the bytes it gave, what it needs before athenaeum#3225 turns screening on.
Membership only: each listed symbol is defined at the top level of its module (or is
a method of a top-level class, written ``Class.method``), and each resolution is one
of the three the file names. Read by parsing, never by importing.
"""

from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIST = HERE / "byte_dependent_writers.txt"
SRC = HERE.parents[1] / "src"
RESOLUTIONS = frozenset({"no-change", "use-stored-version", "treatment-corrected"})
OUTCOMES = frozenset({"would_rewrite", "would_refuse"})

_WRITER = re.compile(r"^writer (?P<module>[\w.]+):(?P<symbol>[\w.]+)$")
_GROUP = re.compile(r"^group (?P<namespace>\w*):(?P<artifact>\S+) (?P<outcome>\w+)$")


def entries() -> list[tuple[str, str, str]]:
    """``(head, resolution, basis)`` per line that is not a comment or blank."""
    out = []
    for line in LIST.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        head, resolution, basis = (part.strip() for part in line.split("|", 2))
        out.append((head, resolution, basis))
    return out


@cache
def defined(module: str) -> frozenset[str]:
    path = SRC.joinpath(*module.split(".")).with_suffix(".py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        if isinstance(node, ast.ClassDef):
            names.update(
                f"{node.name}.{item.name}"
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
    return frozenset(names)


def test_every_line_parses_and_names_a_known_resolution() -> None:
    found = entries()
    assert found, "the list is empty"
    for head, resolution, basis in found:
        assert _WRITER.match(head) or _GROUP.match(head), head
        assert resolution in RESOLUTIONS, (head, resolution)
        assert basis, f"{head}: no basis recorded"
        match = _GROUP.match(head)
        if match:
            assert match["outcome"] in OUTCOMES, head


def test_every_listed_writer_exists() -> None:
    missing = []
    for head, _resolution, _basis in entries():
        match = _WRITER.match(head)
        if match and match["symbol"] not in defined(match["module"]):
            missing.append(head)
    assert not missing, f"listed but not defined in the source: {missing}"


def test_the_writers_the_issue_named_are_all_listed() -> None:
    """The writers athenaeum#3522 named, read on develop at 8191e5ed, each have a row."""
    modules = {m["module"] for h, _r, _b in entries() if (m := _WRITER.match(h))}
    for module in (
        "athenaeum.page_recompile_apply",
        "athenaeum.page_recompile_undo",
        "athenaeum.raise_acceptance",
        "athenaeum.raise_acceptance_ledger",
        "athenaeum.raise_supersede",
        "athenaeum.sync_integrate",
    ):
        assert module in modules, module
