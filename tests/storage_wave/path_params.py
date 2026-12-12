# SPDX-License-Identifier: Apache-2.0
"""The census of store-path parameters (athenaeum#3898, plan athenaeum#3275).

A *store-path parameter* is a parameter of a function outside
``src/athenaeum/storage/`` that either is named ``knowledge_root``, ``wiki_root``
or ``raw_root``, or is passed by the function into one of the seam calls
``ref_for_path``, ``dir_view``, ``wiki_view``, ``facade_for`` or ``content_reader_for``.
The census is an AST scan, so it is deterministic and reads no file but the
sources. ``tests/storage_wave/path_params_baseline.csv`` is its committed
snapshot; ``test_path_params.py`` ratchets against it, so the baseline only
shrinks as the families convert their signatures to a store.

Regenerate the baseline (after a conversion, or after sibling pull requests merge)::

    python -m tests.storage_wave.path_params --write
"""

from __future__ import annotations

import argparse
import ast
import csv
import io
import sys
from collections.abc import Iterator
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "athenaeum"
BASELINE = Path(__file__).resolve().parent / "path_params_baseline.csv"
HEADER = ("module", "function", "parameter")

#: Parameter names that are store paths by name alone.
PATH_PARAM_NAMES = frozenset({"knowledge_root", "wiki_root", "raw_root"})
#: Calls that take a store path: a parameter passed into one counts.
SEAM_CALLS = frozenset(
    {"ref_for_path", "dir_view", "wiki_view", "facade_for", "content_reader_for"}
)

Entry = tuple[str, str, str]

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    a = node.args
    names = [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)]
    names += [x.arg for x in (a.vararg, a.kwarg) if x is not None]
    return names


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Every node of a function body, not descending into nested functions or classes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if not isinstance(child, (*_FUNCTIONS, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(child))


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _passed_names(call: ast.Call) -> Iterator[str]:
    for arg in (*call.args, *(k.value for k in call.keywords)):
        if isinstance(arg, ast.Starred):
            arg = arg.value
        if isinstance(arg, ast.Name):
            yield arg.id


def scan_source(source: str, module: str) -> set[Entry]:
    """The census entries of one module's source text."""
    entries: set[Entry] = set()

    def visit(body: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(body):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, _FUNCTIONS):
                qualified = f"{prefix}{child.name}"
                params = _parameters(child)
                hit = {p for p in params if p in PATH_PARAM_NAMES}
                for node in _own_nodes(child):
                    if isinstance(node, ast.Call) and _call_name(node) in SEAM_CALLS:
                        hit.update(n for n in _passed_names(node) if n in params)
                entries.update((module, qualified, p) for p in hit)
                visit(child, f"{qualified}.")
            else:
                visit(child, prefix)

    visit(ast.parse(source), "")
    return entries


def census(src: Path = SRC) -> set[Entry]:
    """Every store-path parameter in *src* outside its ``storage/`` package."""
    found: set[Entry] = set()
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(src).parts[0] == "storage":
            continue
        found |= scan_source(path.read_text(encoding="utf-8"), _module_name(path, src))
    return found


def render(entries: set[Entry]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(sorted(entries))
    return buffer.getvalue()


def read_baseline(path: Path = BASELINE) -> list[Entry]:
    """The baseline's rows, in file order."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert tuple(rows[0]) == HEADER, f"{path} must start with {','.join(HEADER)}"
    return [(r[0], r[1], r[2]) for r in rows[1:]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true", help="regenerate the baseline CSV")
    args = parser.parse_args(argv)
    entries = census()
    if args.write:
        BASELINE.write_text(render(entries), encoding="utf-8")
        print(f"wrote {BASELINE.relative_to(REPO)}: {len(entries)} entries")
    else:
        print(f"{len(entries)} entries (use --write to regenerate the baseline)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
