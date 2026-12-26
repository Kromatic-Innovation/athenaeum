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

A third census, *the folder census* (athenaeum#3919), counts the calls of
``StorageFacade.directory`` outside ``storage/`` per function: the permanent, narrow
way a converted function still reaches a file path. Its snapshot is
``tests/storage_wave/store_directory_baseline.csv``, and it may only shrink::

    python -m tests.storage_wave.path_params --write-directory

While athenaeum#3919's waves move functions off the seam, the ratchet is *relaxed* (``STRICT``
is false), so no wave edits a baseline by hand:

- the path and legacy censuses may only shrink: a row must be in the baseline (a legacy
  row's count may fall, never rise), and a removed row passes;
- the folder census may grow, but only in a function already in one of the three
  baselines, so a ``legacy_path`` call may become a ``directory`` call. A function new to
  every baseline fails.

A fourth census, *the transition census* (athenaeum#3919), counts what is left of the
transitional store-argument seam outside ``storage/``, per function: each parameter
annotated ``StoreArg`` (a store or a path) as ``param:<name>``, and the calls of
``as_store`` and ``resolve_store_arg``. ``StoreArg`` and ``resolve_store_arg`` are
deleted and ``as_store`` refuses a path, so the census is zero and its snapshot,
``tests/storage_wave/transition_seam_baseline.csv``, stays empty: a function outside
``storage/`` takes a ``StorageFacade`` and needs no conversion call.

The path, legacy and transition censuses are all empty, and the tests assert that their
baselines are too. ``STRICT`` is set, so each census must match its baseline exactly. A
new store-path parameter, legacy keyword or transitional call fails; a new
``directory`` call is a visible edit to the folder baseline.
"""

from __future__ import annotations

import argparse
import ast
import csv
import io
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "athenaeum"
BASELINE = Path(__file__).resolve().parent / "path_params_baseline.csv"
LEGACY_BASELINE = Path(__file__).resolve().parent / "legacy_seam_baseline.csv"
DIRECTORY_BASELINE = Path(__file__).resolve().parent / "store_directory_baseline.csv"
TRANSITION_BASELINE = Path(__file__).resolve().parent / "transition_seam_baseline.csv"
HEADER = ("module", "function", "parameter")
LEGACY_HEADER = ("module", "function", "item", "count")
DIRECTORY_HEADER = ("module", "function", "count")

#: Whether each census must equal its baseline exactly. False while athenaeum#3919's
#: waves ran (see the module docstring); set once the path and legacy censuses reached
#: zero, so each baseline is now an exact record and a new row is a visible edit to it.
STRICT = True

#: Parameter names that are store paths by name alone.
PATH_PARAM_NAMES = frozenset({"knowledge_root", "wiki_root", "raw_root"})
#: Calls that take a store path: a parameter passed into one counts.
SEAM_CALLS = frozenset(
    {"ref_for_path", "dir_view", "wiki_view", "facade_for", "content_reader_for"}
)
#: The argument of each seam call that is the path: ``(position, keyword)``. Only that
#: argument counts; ``facade_for(root, config)`` passes ``config`` too (athenaeum#3919).
SEAM_PATH_ARG: dict[str, tuple[int, str]] = {
    "ref_for_path": (0, "path"),
    "dir_view": (0, "root"),
    "wiki_view": (0, "wiki_root"),
    "facade_for": (0, "knowledge_root"),
    "content_reader_for": (0, "knowledge_root"),
}
assert frozenset(SEAM_PATH_ARG) == SEAM_CALLS

#: The store method that returns a folder (athenaeum#3919): the folder census counts it.
DIRECTORY_CALL = "directory"

#: The annotation aliases that mark a transitional legacy keyword, and the call that
#: is the reverse-path escape (athenaeum#3940).
LEGACY_ALIASES = frozenset({"LegacyKnowledgeRoot", "LegacyWikiRoot", "LegacyRawRoot"})
LEGACY_CALL = "legacy_path"
#: The transitional annotation and calls the transition census counts (athenaeum#3919).
TRANSITION_ALIASES = frozenset({"StoreArg"})
TRANSITION_CALLS = ("as_store", "resolve_store_arg")

Entry = tuple[str, str, str]
LegacyEntry = tuple[str, str, str, int]
DirectoryEntry = tuple[str, str, int]
FunctionKey = tuple[str, str]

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


def _is_legacy_annotation(
    annotation: ast.expr | None, aliases: frozenset[str] = LEGACY_ALIASES
) -> bool:
    """Whether *annotation* names one of *aliases* (quoted or not)."""
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id in aliases:
            return True
        if isinstance(node, ast.Attribute) and node.attr in aliases:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if any(alias in node.value for alias in aliases):
                return True
    return False


def _legacy_parameters(
    node: ast.FunctionDef | ast.AsyncFunctionDef, aliases: frozenset[str] = LEGACY_ALIASES
) -> list[str]:
    a = node.args
    return [
        x.arg
        for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
        if x is not None and _is_legacy_annotation(x.annotation, aliases)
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
            hits.update(n for n in _path_arg_names(node) if n in live)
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


def _path_arg_names(call: ast.Call) -> Iterator[str]:
    """The name passed as the seam call's path argument (:data:`SEAM_PATH_ARG`).

    A starred argument before or at the path's position could be the path, so the
    name it unpacks counts too.
    """
    name = _call_name(call)
    assert name is not None
    position, keyword = SEAM_PATH_ARG[name]
    candidates: list[ast.expr] = []
    for i, arg in enumerate(call.args):
        if isinstance(arg, ast.Starred):
            candidates.append(arg.value)
            break
        if i == position:
            candidates.append(arg)
            break
    candidates += [k.value for k in call.keywords if k.arg == keyword or k.arg is None]
    for arg in candidates:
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


def _count_calls(source: str, call: str) -> dict[str, int]:
    """The calls named *call* made directly in each function: ``(function) -> n``.

    A call outside any function is counted under ``<module>``; a call in a nested
    function counts on the nested function.
    """
    counts: dict[str, int] = {}

    def visit(body: ast.AST, prefix: str, function: str) -> None:
        for child in ast.iter_child_nodes(body):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.", function)
            elif isinstance(child, _FUNCTIONS):
                qualified = f"{prefix}{child.name}"
                visit(child, f"{qualified}.", qualified)
            else:
                if isinstance(child, ast.Call) and _call_name(child) == call:
                    counts[function] = counts.get(function, 0) + 1
                visit(child, prefix, function)

    visit(ast.parse(source), "", "<module>")
    return counts


def scan_directory_source(source: str, module: str) -> dict[FunctionKey, int]:
    """The folder-census counts of one module: ``(module, function) -> n`` calls."""
    return {(module, fn): n for fn, n in _count_calls(source, DIRECTORY_CALL).items()}


def directory_census(src: Path = SRC) -> list[DirectoryEntry]:
    """Every ``directory(...)`` call in *src* outside ``storage/``, per function."""
    found: dict[FunctionKey, int] = {}
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(src).parts[0] == "storage":
            continue
        found.update(
            scan_directory_source(path.read_text(encoding="utf-8"), _module_name(path, src))
        )
    return sorted((*key, n) for key, n in found.items())


def render_directory(entries: list[DirectoryEntry]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(DIRECTORY_HEADER)
    writer.writerows(sorted(entries))
    return buffer.getvalue()


def read_directory_baseline(path: Path = DIRECTORY_BASELINE) -> list[DirectoryEntry]:
    """The folder baseline's rows, in file order."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert tuple(rows[0]) == DIRECTORY_HEADER, (
        f"{path} must start with {','.join(DIRECTORY_HEADER)}"
    )
    return [(r[0], r[1], int(r[2])) for r in rows[1:]]


def baseline_functions(*baselines: Iterable[tuple[Any, ...]]) -> set[FunctionKey]:
    """The ``(module, function)`` of every row of *baselines*: what the relaxed ratchet allows."""
    return {(row[0], row[1]) for rows in baselines for row in rows}


def ratchet_failures(
    label: str,
    current: Iterable[tuple[Any, ...]],
    baseline: Iterable[tuple[Any, ...]],
    allowed: set[FunctionKey] | None,
    *,
    strict: bool,
    counted: bool = False,
) -> list[str]:
    """Why *current* does not pass the ratchet against *baseline* (``[]``: it passes).

    Strict: every row must be in the baseline, and every baseline row in the census.
    Relaxed: a baseline row the census no longer finds passes, and a row not in the
    baseline passes when *counted* (the last field is a count) and the baseline has the
    same row with a count at least as high, or when its ``(module, function)`` is in
    *allowed* (``None``: nothing is; the shrink-only censuses pass ``None``).
    """
    now, base = set(current), set(baseline)
    ceiling = {r[:-1]: r[-1] for r in base} if counted else {}

    def passes(r: tuple[Any, ...]) -> bool:
        if counted and r[:-1] in ceiling and r[-1] <= ceiling[r[:-1]]:
            return True
        return allowed is not None and (r[0], r[1]) in allowed

    added = sorted(r for r in now - base if strict or not passes(r))
    failures = [f"new {label}: {','.join(map(str, r))}" for r in added]
    if strict:
        failures += [
            f"baseline line the census no longer finds: {','.join(map(str, r))}"
            for r in sorted(base - now)
        ]
    return failures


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


def scan_transition_source(source: str, module: str) -> dict[tuple[str, str, str], int]:
    """The transition-census counts of one module: ``(module, function, item) -> n``.

    ``item`` is ``param:<name>`` for a parameter annotated ``StoreArg``, or the name of a
    transitional call (``as_store``, ``resolve_store_arg``) made directly in that
    function (a call outside any function is counted under ``<module>``).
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
                for name in _legacy_parameters(child, TRANSITION_ALIASES):
                    add(qualified, f"param:{name}")
                visit(child, f"{qualified}.", qualified)
            else:
                if isinstance(child, ast.Call) and _call_name(child) in TRANSITION_CALLS:
                    add(function, str(_call_name(child)))
                visit(child, prefix, function)

    visit(ast.parse(source), "", "<module>")
    return counts


def transition_census(src: Path = SRC) -> list[LegacyEntry]:
    """Every ``StoreArg`` parameter and transitional call in *src* outside ``storage/``."""
    found: dict[tuple[str, str, str], int] = {}
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(src).parts[0] == "storage":
            continue
        found.update(
            scan_transition_source(path.read_text(encoding="utf-8"), _module_name(path, src))
        )
    return sorted((*key, n) for key, n in found.items())


def read_transition_baseline(path: Path = TRANSITION_BASELINE) -> list[LegacyEntry]:
    """The transition baseline's rows, in file order (same columns as the legacy one)."""
    return read_legacy_baseline(path)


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
    parser.add_argument(
        "--write-directory", action="store_true", help="regenerate the folder census baseline CSV"
    )
    parser.add_argument(
        "--write-transition",
        action="store_true",
        help="regenerate the transition census baseline CSV",
    )
    args = parser.parse_args(argv)
    if args.write_transition:
        transition = transition_census()
        TRANSITION_BASELINE.write_text(render_legacy(transition), encoding="utf-8")
        print(f"wrote {TRANSITION_BASELINE.relative_to(REPO)}: {len(transition)} entries")
        return 0
    if args.write_directory:
        folders = directory_census()
        DIRECTORY_BASELINE.write_text(render_directory(folders), encoding="utf-8")
        print(f"wrote {DIRECTORY_BASELINE.relative_to(REPO)}: {len(folders)} entries")
        return 0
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
