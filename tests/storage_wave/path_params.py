# SPDX-License-Identifier: Apache-2.0
"""The census of store-path parameters (athenaeum#3898, plan athenaeum#3275).

A *store-path parameter* is a parameter of a function outside
``src/athenaeum/storage/`` that either is named ``knowledge_root``, ``wiki_root``
or ``raw_root``, or is passed by the function, or by a closure inside it that does not
shadow the name, into one of the seam calls ``ref_for_path``, ``dir_view``, ``wiki_view``,
``facade_for`` or ``content_reader_for``.
The census is an AST scan, so it is deterministic and reads no file but the
sources. ``tests/storage_wave/path_params_baseline.csv`` is its committed
snapshot; ``test_path_params.py`` ratchets against it, so the baseline only
shrinks as the families convert their signatures to a store.

Regenerate the baseline (after a conversion, or after sibling pull requests merge)::

    python -m tests.storage_wave.path_params --write

A parameter annotated with a ``Legacy*Root`` alias (``storage.LegacyWikiRoot`` and its
siblings, athenaeum#3940) is the transitional keyword a converted function keeps for
callers that have not converted yet. It is not a store-path parameter, so the census
above ignores it; a second census, *the legacy census*, counts those parameters and the
``legacy_path(...)`` calls (the reverse-path escape) outside ``storage/``, per module.
``tests/storage_wave/legacy_seam_baseline.csv`` is its snapshot (it starts empty), so the
retirement issue has a measured target::

    python -m tests.storage_wave.path_params --write-legacy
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
LEGACY_BASELINE = Path(__file__).resolve().parent / "legacy_seam_baseline.csv"
HEADER = ("module", "function", "parameter")
LEGACY_HEADER = ("module", "function", "item", "count")

#: Parameter names that are store paths by name alone.
PATH_PARAM_NAMES = frozenset({"knowledge_root", "wiki_root", "raw_root"})
#: Calls that take a store path: a parameter passed into one counts.
SEAM_CALLS = frozenset(
    {"ref_for_path", "dir_view", "wiki_view", "facade_for", "content_reader_for"}
)

#: The annotation aliases that mark a transitional legacy keyword, and the call that
#: is the reverse-path escape (athenaeum#3940).
LEGACY_ALIASES = frozenset({"LegacyKnowledgeRoot", "LegacyWikiRoot", "LegacyRawRoot"})
LEGACY_CALL = "legacy_path"

Entry = tuple[str, str, str]
LegacyEntry = tuple[str, str, str, int]

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


_SCOPES = (*_FUNCTIONS, ast.Lambda)


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[str]:
    a = node.args
    names = [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)]
    names += [x.arg for x in (a.vararg, a.kwarg) if x is not None]
    return names


def _is_legacy_annotation(annotation: ast.expr | None) -> bool:
    """Whether *annotation* names a ``Legacy*Root`` alias (quoted or not)."""
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id in LEGACY_ALIASES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in LEGACY_ALIASES:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if any(alias in node.value for alias in LEGACY_ALIASES):
                return True
    return False


def _legacy_parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    a = node.args
    return [
        x.arg
        for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
        if x is not None and _is_legacy_annotation(x.annotation)
    ]


def _local_names(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> set[str]:
    """Names a nested function or lambda binds itself: its parameters and local bindings.

    A name declared ``nonlocal`` or ``global`` is not local. Deeper scopes are not
    entered (they bind their own names); only the name a nested def or class binds is.
    """
    local = set(_parameters(node))
    declared: set[str] = set()
    stack: list[ast.AST] = [node.body] if isinstance(node, ast.Lambda) else list(node.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Nonlocal, ast.Global)):
            declared.update(n.names)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            local.add(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            local.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            local.update((a.asname or a.name).split(".")[0] for a in n.names)
        if isinstance(n, (*_FUNCTIONS, ast.ClassDef)):
            local.add(n.name)
            continue
        if isinstance(n, ast.Lambda):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return local - declared


def _seam_hits(func: ast.FunctionDef | ast.AsyncFunctionDef, params: set[str]) -> set[str]:
    """The *params* passed into a seam call, in the function or in a closure over it.

    A name used in a nested function or lambda resolves to the outer parameter unless
    that nested scope shadows it with a parameter or a local binding.
    """
    hits: set[str] = set()
    stack: list[tuple[ast.AST, frozenset[str]]] = [(n, frozenset(params)) for n in func.body]
    while stack:
        node, live = stack.pop()
        if not live:
            continue
        if isinstance(node, ast.Call) and _call_name(node) in SEAM_CALLS:
            hits.update(n for n in _passed_names(node) if n in live)
        if isinstance(node, _SCOPES):
            # Decorators and defaults run in the enclosing scope; the body in its own.
            outer = [*getattr(node, "decorator_list", []), *node.args.defaults]
            outer += [d for d in node.args.kw_defaults if d is not None]
            stack.extend((n, live) for n in outer)
            inner = live - _local_names(node)
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            stack.extend((n, inner) for n in body)
        else:
            stack.extend((n, live) for n in ast.iter_child_nodes(node))
    return hits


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
                legacy = set(_legacy_parameters(child))
                params = [p for p in _parameters(child) if p not in legacy]
                hit = {p for p in params if p in PATH_PARAM_NAMES}
                hit |= _seam_hits(child, set(params))
                entries.update((module, qualified, p) for p in hit)
                visit(child, f"{qualified}.")
            else:
                visit(child, prefix)

    visit(ast.parse(source), "")
    return entries


def scan_legacy_source(source: str, module: str) -> dict[tuple[str, str, str], int]:
    """The legacy-census counts of one module's source: ``(module, function, item) -> n``.

    ``item`` is ``param:<name>`` for a legacy-marker parameter, or ``legacy_path`` for
    the calls of the reverse-path escape made directly in that function (a call outside
    any function is counted under ``<module>``).
    """
    counts: dict[tuple[str, str, str], int] = {}

    def add(function: str, item: str) -> None:
        key = (module, function, item)
        counts[key] = counts.get(key, 0) + 1

    def visit(body: ast.AST, prefix: str, function: str) -> None:
        for child in ast.iter_child_nodes(body):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.", function)
            elif isinstance(child, _FUNCTIONS):
                qualified = f"{prefix}{child.name}"
                for name in _legacy_parameters(child):
                    add(qualified, f"param:{name}")
                visit(child, f"{qualified}.", qualified)
            else:
                if isinstance(child, ast.Call) and _call_name(child) == LEGACY_CALL:
                    add(function, LEGACY_CALL)
                visit(child, prefix, function)

    visit(ast.parse(source), "", "<module>")
    return counts


def legacy_census(src: Path = SRC) -> list[LegacyEntry]:
    """Every legacy-marker parameter and ``legacy_path`` call in *src* outside ``storage/``."""
    found: dict[tuple[str, str, str], int] = {}
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(src).parts[0] == "storage":
            continue
        found.update(scan_legacy_source(path.read_text(encoding="utf-8"), _module_name(path, src)))
    return sorted((*key, n) for key, n in found.items())


def legacy_per_module(entries: list[LegacyEntry]) -> dict[str, int]:
    """The legacy census totalled per module: what the retirement issue has left to remove."""
    totals: dict[str, int] = {}
    for module, _function, _item, n in entries:
        totals[module] = totals.get(module, 0) + n
    return dict(sorted(totals.items()))


def render_legacy(entries: list[LegacyEntry]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(LEGACY_HEADER)
    writer.writerows(sorted(entries))
    return buffer.getvalue()


def read_legacy_baseline(path: Path = LEGACY_BASELINE) -> list[LegacyEntry]:
    """The legacy baseline's rows, in file order."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert tuple(rows[0]) == LEGACY_HEADER, f"{path} must start with {','.join(LEGACY_HEADER)}"
    return [(r[0], r[1], r[2], int(r[3])) for r in rows[1:]]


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
    parser.add_argument(
        "--write-legacy", action="store_true", help="regenerate the legacy census baseline CSV"
    )
    args = parser.parse_args(argv)
    if args.write_legacy:
        legacy = legacy_census()
        LEGACY_BASELINE.write_text(render_legacy(legacy), encoding="utf-8")
        print(f"wrote {LEGACY_BASELINE.relative_to(REPO)}: {len(legacy)} entries")
        return 0
    entries = census()
    if args.write:
        BASELINE.write_text(render(entries), encoding="utf-8")
        print(f"wrote {BASELINE.relative_to(REPO)}: {len(entries)} entries")
    else:
        print(f"{len(entries)} entries (use --write to regenerate the baseline)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
