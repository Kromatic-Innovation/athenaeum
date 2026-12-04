#!/usr/bin/env python3
"""Count top-level definitions under ``src/athenaeum`` that nothing references.

Issue athenaeum#3382. The reference count is an ``ast`` count, not a text
search, with one deliberate exception: a string constant that contains a
definition's name as a whole word counts as a *possible dynamic use* (string
keyed dispatch, ``getattr`` registries, lazy exports), and so does a word in a
non-Python file that can name code (``pyproject.toml`` console scripts,
workflows, shell hooks under ``examples/`` and ``scripts/``).

A top-level function, class or constant lands in one of two groups:

``unreferenced``
    Nothing references it: no other module, no script, no example, no skill,
    no tool, no workflow and no test. Uses inside its own module count only
    when they come from a definition that is itself reachable (a helper called
    only by a dead function is dead too).

``tests_only``
    Referenced only from ``tests/``.

Usage::

    python scripts/count_unreferenced_definitions.py [--json] [--root PATH]

Importable: :func:`find_unreferenced` takes plain ``{path: source}`` mappings so
a test can feed it a synthetic module.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Trees whose references count as real (non-test) use.
REFERENCE_ROOTS = ("src", "scripts", "examples", "skills", "tools")
#: Non-Python files read as plain text (any word may name code).
TEXT_SUFFIXES = {".sh", ".toml", ".yml", ".yaml", ".json", ".md", ".cfg", ".txt", ".plist"}
#: Decorators that do not register the decorated definition anywhere.
INERT_DECORATORS = {
    "dataclass",
    "lru_cache",
    "cache",
    "total_ordering",
    "runtime_checkable",
    "final",
    "overload",
    "staticmethod",
    "classmethod",
    "cached_property",
}


@dataclass(frozen=True)
class Finding:
    module: str  # path relative to the repo root, e.g. src/athenaeum/foo.py
    name: str
    kind: str  # function | class | constant
    line: int
    end_line: int
    status: str  # unreferenced | tests_only

    @property
    def stem(self) -> str:
        return Path(self.module).stem

    @property
    def lines(self) -> int:
        return self.end_line - self.line + 1


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _mentions(node: ast.AST, skip: set[int]) -> set[str]:
    """Every identifier-ish mention inside ``node``, strings included."""
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            out.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            out.add(sub.attr)
        elif isinstance(sub, ast.alias):
            out.add(sub.name.split(".")[-1])
            if sub.asname:
                out.add(sub.asname)
        elif isinstance(sub, ast.keyword) and sub.arg:
            out.add(sub.arg)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in skip:
            out.update(WORD.findall(sub.value))
    return out


def _decorator_name(dec: ast.expr) -> str:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Name):
        return target.id
    return "?"


@dataclass
class _Def:
    name: str
    kind: str
    line: int
    end_line: int
    mentions: set[str]
    root: bool  # registered through a decorator


def _top_level(tree: ast.Module) -> tuple[list[_Def], set[str]]:
    """Top-level definitions plus the mentions made by module-level code."""
    skip = _docstring_ids(tree)
    defs: list[_Def] = []
    live: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if _is_dunder(stmt.name):
                live |= _mentions(stmt, skip)
                continue
            kind = "class" if isinstance(stmt, ast.ClassDef) else "function"
            first = min([stmt.lineno, *(d.lineno for d in stmt.decorator_list)])
            registered = any(
                _decorator_name(d) not in INERT_DECORATORS for d in stmt.decorator_list
            )
            defs.append(
                _Def(
                    stmt.name,
                    kind,
                    first,
                    stmt.end_lineno or stmt.lineno,
                    _mentions(stmt, skip),
                    registered,
                )
            )
            continue
        targets: list[str] = []
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            targets = [stmt.target.id]
        targets = [t for t in targets if not _is_dunder(t)]
        if targets:
            m = _mentions(stmt, skip)
            for t in targets:
                defs.append(
                    _Def(t, "constant", stmt.lineno, stmt.end_lineno or stmt.lineno, m, False)
                )
        else:
            live |= _mentions(stmt, skip)
    return defs, live


def _is_dunder(name: str) -> bool:
    """Module protocol hooks (``__getattr__``, ``__all__``) are never dead code."""
    return name.startswith("__") and name.endswith("__")


def _words_of_python(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(WORD.findall(source))
    return _mentions(tree, _docstring_ids(tree))


def _reachable(defs: list[_Def], roots: set[str], outside: set[str]) -> set[str]:
    """Names of ``defs`` live through outside use or live own-module code."""
    names = {d.name for d in defs}
    live = {d.name for d in defs if d.root or d.name in outside}
    frontier = set(live) | (roots & names)
    live |= frontier
    by_name: dict[str, list[_Def]] = {}
    for d in defs:
        by_name.setdefault(d.name, []).append(d)
    while frontier:
        nxt: set[str] = set()
        for n in frontier:
            for d in by_name.get(n, []):
                for m in d.mentions & names:
                    if m not in live:
                        live.add(m)
                        nxt.add(m)
        frontier = nxt
    return live


def find_with_allowed(
    modules: Mapping[str, str],
    reference_sources: Mapping[str, str],
    test_sources: Mapping[str, str],
    allowed: Callable[[list[Finding]], set[str]] | None = None,
) -> tuple[list[Finding], list[Finding]]:
    """Classify the top-level definitions of ``modules``.

    ``modules`` are the files under inspection (path -> source). A word in any
    *other* file of ``modules``, in ``reference_sources`` (non-test code and
    text) or in ``test_sources`` is a reference; a module's own words count only
    when they sit in a reachable definition or in module-level code.

    Returns ``(raw, effective)``. ``raw`` is the plain count. ``effective`` is
    the count again after ``allowed(raw)`` names are treated as live: whatever a
    deliberately kept definition uses is kept with it, so allowing one name
    never leaves its helpers flagged.
    """
    word_files: dict[str, set[str]] = {}

    def _index(path: str, words: Iterable[str], into: dict[str, set[str]]) -> None:
        for w in words:
            into.setdefault(w, set()).add(path)

    for path, src in modules.items():
        _index(path, _words_of_python(src), word_files)
    for path, src in reference_sources.items():
        words = _words_of_python(src) if path.endswith(".py") else set(WORD.findall(src))
        _index(path, words, word_files)
    test_files: dict[str, set[str]] = {}
    for path, src in test_sources.items():
        _index(path, _words_of_python(src), test_files)

    parsed: list[tuple[str, list[_Def], set[str], set[str]]] = []
    for path, src in sorted(modules.items()):
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        defs, roots = _top_level(tree)
        outside = {d.name for d in defs if word_files.get(d.name, set()) - {path}}
        parsed.append((path, defs, roots, outside))

    def _classify(extra_live: set[str]) -> list[Finding]:
        out: list[Finding] = []
        for path, defs, roots, outside in parsed:
            live = _reachable(defs, roots, outside | extra_live)
            for d in defs:
                if d.name not in live:
                    status = "tests_only" if test_files.get(d.name) else "unreferenced"
                    out.append(Finding(path, d.name, d.kind, d.line, d.end_line, status))
        return out

    raw = _classify(set())
    if allowed is None:
        return raw, raw
    return raw, _classify(allowed(raw))


def find_unreferenced(
    modules: Mapping[str, str],
    reference_sources: Mapping[str, str],
    test_sources: Mapping[str, str],
) -> list[Finding]:
    """The plain count: see :func:`find_with_allowed`."""
    return find_with_allowed(modules, reference_sources, test_sources)[0]


def _read_tree(root: Path, sub: str, suffixes: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    base = root / sub
    if not base.exists():
        return out
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix not in suffixes or "__pycache__" in p.parts:
            continue
        try:
            out[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
    return out


def load_repo(root: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Read ``(modules, reference_sources, test_sources)`` from a checkout."""
    modules = _read_tree(root, "src/athenaeum", {".py"})
    refs: dict[str, str] = {}
    for sub in REFERENCE_ROOTS:
        refs.update(_read_tree(root, sub, {".py"} | TEXT_SUFFIXES))
    if (root / "pyproject.toml").exists():
        refs["pyproject.toml"] = (root / "pyproject.toml").read_text(encoding="utf-8")
    refs.update(_read_tree(root, ".github", {".yml", ".yaml", ".txt", ".sh"}))
    for k in modules:
        refs.pop(k, None)
    return modules, refs, _read_tree(root, "tests", {".py"})


def scan_repo(
    root: Path, allowed: Callable[[list[Finding]], set[str]] | None = None
) -> tuple[list[Finding], list[Finding]]:
    """Run the count over a checkout rooted at ``root``: ``(raw, effective)``."""
    return find_with_allowed(*load_repo(root), allowed=allowed)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    args = ap.parse_args(argv)
    found = scan_repo(args.root)[0]
    if args.json:
        json.dump(
            [f.__dict__ | {"lines": f.lines} for f in found],
            sys.stdout,
            indent=1,
        )
        print()
        return 0
    for status in ("unreferenced", "tests_only"):
        group = [f for f in found if f.status == status]
        print(f"## {status}: {len(group)} definitions, {sum(f.lines for f in group)} lines")
        for f in sorted(group, key=lambda f: (-f.lines, f.module, f.name)):
            print(f"{f.lines:5d}  {f.module}:{f.line}  {f.kind:8s} {f.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
