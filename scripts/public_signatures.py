#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Snapshot athenaeum's public function signatures from source, AST only (athenaeum#3919).

0.36.0 changes many public signatures (a path argument becomes an open store). The
release notes must name each one, so the release is diffed against ``v0.35.0``. CI's
test jobs clone shallowly and cannot read the tag, so the ``v0.35.0`` side is committed
as ``tests/fixtures/public_signatures_v0.35.0.json``, generated once by this script::

    python scripts/public_signatures.py --ref v0.35.0 \\
        --out tests/fixtures/public_signatures_v0.35.0.json

Without ``--ref`` it reads the working tree's ``src/athenaeum``. Nothing is imported or
installed; the output is canonical JSON (sorted keys), so the same tree always gives the
same bytes.

What is public (operator ruling of 2026-12-15 on athenaeum#3919):

- every name in a module's ``__all__`` (``__all__ = [...]``, ``__all__: list[str] =``
  and each ``__all__ += [...]``);
- every name a package serves lazily: ``_LAZY_EXPORTS`` and ``_STORAGE_EXPORTS`` in
  ``athenaeum/__init__.py``, and the tables in ``athenaeum/storage/__init__.py``
  (:data:`EXPORT_MAPS`; ``**dict.fromkeys(...)`` entries included);
- every function or class the reference docs (``docs/reference/*.md``) name by its
  dotted path, such as ``athenaeum.storage.dir_view``.

A module that fails to parse stops the generator with an error; it is never skipped.

Each public name is resolved to the module that defines it. A public function is
recorded with its parameters; a public class with ``__init__`` and its public methods.
A parameter is ``[name, kind, annotation, has_default]``, with *kind* one of
``positional_only``, ``positional``, ``var_positional``, ``keyword_only`` and
``var_keyword``, and the annotation as written (``""`` when there is none).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
SRC_PREFIX = "src/athenaeum/"
DOCS_PREFIX = "docs/reference/"
#: A dotted athenaeum name in the reference docs, such as ``athenaeum.storage.dir_view``.
DOC_NAME = re.compile(r"\bathenaeum(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
FORMAT = 1

#: Per package ``__init__``, the tables that serve names lazily, and how to read them.
#: ``module``: a dict whose value is the defining module, or a ``(module, attr)`` tuple
#: (``attr`` ``""`` meaning the name itself). ``attr-of``: a dict whose value is the
#: attribute name in the given package. ``set-in``: a set of names all served from the
#: given module.
EXPORT_MAPS: dict[str, dict[str, tuple[str, str | None]]] = {
    "athenaeum": {
        "_LAZY_EXPORTS": ("module", None),
        "_STORAGE_EXPORTS": ("attr-of", "athenaeum.storage"),
    },
    "athenaeum.storage": {
        "_TYPE_ALIASES": ("set-in", "athenaeum.storage.transition"),
        "_FACADE_NAMES": ("module", None),
        "_BACKEND_MODULES": ("module", None),
        "_WAVE_NAMES": ("module", None),
        "_LOADING_NAMES": ("set-in", "athenaeum.storage.loading"),
    },
}
#: Where a package's ``__getattr__`` looks last for a name no table lists.
FALLBACK = {"athenaeum.storage": "athenaeum.storage.routing"}

Param = list[Any]
#: The kinds a parameter record names, in signature order.
KINDS = ("positional_only", "positional", "var_positional", "keyword_only", "var_keyword")


def module_name(rel: str) -> str:
    """``src/athenaeum/a/b.py`` -> ``athenaeum.a.b``; a package ``__init__`` names the package."""
    parts = list(Path(rel).with_suffix("").parts)
    assert parts[0] == "src", rel
    parts = parts[1:]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _strings(node: ast.expr) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        out = [e.value for e in node.elts if isinstance(e, ast.Constant)]
        if all(isinstance(v, str) for v in out) and len(out) == len(node.elts):
            return out
    return None


def _all_names(tree: ast.Module) -> list[str]:
    names: list[str] = []
    for node in tree.body:
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == "__all__" and value is not None:
            listed = _strings(value)
            if listed is not None:
                if isinstance(node, ast.AugAssign):
                    names += listed
                else:
                    names = list(listed)
    return names


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[Param]:
    a = fn.args

    def one(x: ast.arg, kind: str, default: bool) -> Param:
        return [x.arg, kind, ast.unparse(x.annotation) if x.annotation else "", default]

    positional = [*a.posonlyargs, *a.args]
    first_default = len(positional) - len(a.defaults)
    out = [
        one(x, "positional_only" if i < len(a.posonlyargs) else "positional", i >= first_default)
        for i, x in enumerate(positional)
    ]
    if a.vararg is not None:
        out.append(one(a.vararg, "var_positional", False))
    out += [
        one(x, "keyword_only", d is not None)
        for x, d in zip(a.kwonlyargs, a.kw_defaults, strict=True)
    ]
    if a.kwarg is not None:
        out.append(one(a.kwarg, "var_keyword", False))
    return out


def _methods(cls: ast.ClassDef) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for node in cls.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("_") and node.name != "__init__":
            continue
        if any(_is_property(d) for d in node.decorator_list):
            continue
        yield node.name, node


def _is_property(decorator: ast.expr) -> bool:
    if isinstance(decorator, ast.Name):
        return decorator.id in {"property", "cached_property"}
    if isinstance(decorator, ast.Attribute):
        return decorator.attr in {"setter", "deleter", "getter", "cached_property"}
    return False


def _constants(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            out[node.targets[0].id] = node.value.value
    return out


def _export_map(
    tree: ast.Module, package: str, wanted: Mapping[str, tuple[str, str | None]]
) -> dict[str, tuple[str, str]]:
    """``public name -> (module, attribute)`` from the package's lazy-export dicts."""
    consts = _constants(tree)

    def text(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id)
        return None

    def target(name: str, value: ast.expr, how: tuple[str, str | None]) -> tuple[str, str] | None:
        kind, where = how
        if kind == "attr-of":
            attr = text(value)
            return (str(where), attr) if attr is not None else None
        if isinstance(value, ast.Tuple) and len(value.elts) == 2:
            mod, attr = text(value.elts[0]), text(value.elts[1])
            return (mod, attr or name) if mod is not None and attr is not None else None
        mod = text(value)
        return (mod, name) if mod is not None else None

    tables: dict[str, dict[str, tuple[str, str]]] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            name_node, value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            name_node, value = node.targets[0], node.value
        else:
            continue
        if not (isinstance(name_node, ast.Name) and name_node.id in wanted) or value is None:
            continue
        how = wanted[name_node.id]
        out = tables.setdefault(name_node.id, {})
        if how[0] == "set-in":
            # ``frozenset({...})``, ``frozenset((...))`` or a bare set literal.
            if isinstance(value, ast.Call) and len(value.args) == 1:
                value = value.args[0]
            elts = value.elts if isinstance(value, (ast.Set, ast.List, ast.Tuple)) else []
            for elt in elts:
                name = text(elt)
                if name is not None:
                    out[name] = (str(how[1]), name)
            continue
        if not isinstance(value, ast.Dict):
            continue
        for key, val in zip(value.keys, value.values, strict=True):
            if key is None:
                # ``**dict.fromkeys((names...), module)``
                if (
                    isinstance(val, ast.Call)
                    and isinstance(val.func, ast.Attribute)
                    and val.func.attr == "fromkeys"
                    and len(val.args) == 2
                ):
                    for name in _strings(val.args[0]) or []:
                        hit = target(name, val.args[1], how)
                        if hit is not None:
                            out[name] = hit
                continue
            name = text(key)
            if name is None:
                continue
            hit = target(name, val, how)
            if hit is not None:
                out[name] = hit
    # The first table that lists a name serves it, in the order ``__getattr__`` asks.
    merged: dict[str, tuple[str, str]] = {}
    for table in wanted:
        for name, hit in tables.get(table, {}).items():
            merged.setdefault(name, hit)
    return merged


def _imported(tree: ast.Module, module: str, is_package: bool) -> dict[str, tuple[str, str]]:
    """``local name -> (module, attribute)`` for the module's top-level ``from ... import``."""
    package = module if is_package else module.rpartition(".")[0]
    out: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            base = package.split(".")
            base = base[: len(base) - (node.level - 1)]
            source = ".".join([*base, *([node.module] if node.module else [])])
        else:
            source = node.module or ""
        if not source.startswith("athenaeum"):
            continue
        for alias in node.names:
            if alias.name != "*":
                out[alias.asname or alias.name] = (source, alias.name)
    return out


def extract(sources: Mapping[str, str]) -> dict[str, Any]:
    """The public-signature snapshot of *sources* (repository path -> text).

    *sources* holds ``src/athenaeum/**.py`` and ``docs/reference/**.md``. A module that
    does not parse raises :class:`ValueError`: a skipped module would silently drop its
    public names from the snapshot.
    """
    trees: dict[str, ast.Module] = {}
    rel_is_package: dict[str, bool] = {}
    for rel in sorted(sources):
        if rel.startswith(SRC_PREFIX) and rel.endswith(".py"):
            try:
                tree = ast.parse(sources[rel])
            except SyntaxError as exc:
                raise ValueError(f"{rel} does not parse ({exc}); fix it or the snapshot") from exc
            trees[module_name(rel)] = tree
            rel_is_package[module_name(rel)] = rel.endswith("/__init__.py")

    defs: dict[str, dict[str, ast.AST]] = {
        mod: {
            n.name: n
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        for mod, tree in trees.items()
    }
    exports: dict[str, dict[str, tuple[str, str]]] = {
        pkg: _export_map(trees[pkg], pkg, wanted)
        for pkg, wanted in EXPORT_MAPS.items()
        if pkg in trees
    }

    imports = {mod: _imported(tree, mod, rel_is_package[mod]) for mod, tree in trees.items()}

    def resolve(mod: str, name: str, seen: frozenset[tuple[str, str]] = frozenset()) -> str | None:
        if (mod, name) in seen:
            return None
        if name in defs.get(mod, {}):
            return f"{mod}.{name}"
        hop = exports.get(mod, {}).get(name) or imports.get(mod, {}).get(name)
        if hop is None and mod in FALLBACK:
            hop = (FALLBACK[mod], name)
        if hop is not None:
            return resolve(hop[0], hop[1], seen | {(mod, name)})
        return None

    public: dict[str, str | None] = {}
    for mod, tree in trees.items():
        for name in _all_names(tree):
            public[f"{mod}.{name}"] = resolve(mod, name)
    for pkg, table in exports.items():
        for name in table:
            public[f"{pkg}.{name}"] = resolve(pkg, name)
    # A function or class the reference docs name by its dotted path (operator ruling of
    # 2026-12-15 on athenaeum#3919). A name that is a module, a constant or nothing the
    # source defines is not a signature and is left out.
    for rel in sorted(sources):
        if not (rel.startswith(DOCS_PREFIX) and rel.endswith(".md")):
            continue
        for mention in sorted(set(DOC_NAME.findall(sources[rel]))):
            parts = mention.split(".")
            for cut in range(len(parts) - 1, 0, -1):
                mod = ".".join(parts[:cut])
                if mod in trees:
                    key = f"{mod}.{parts[cut]}"
                    defined = resolve(mod, parts[cut])
                    if defined is not None:
                        public.setdefault(key, defined)
                    break

    functions: dict[str, list[Param]] = {}
    for qualified in sorted({d for d in public.values() if d is not None}):
        mod, _, name = qualified.rpartition(".")
        node = defs[mod][name]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[qualified] = _params(node)
        elif isinstance(node, ast.ClassDef):
            for method, fn in _methods(node):
                functions[f"{qualified}.{method}"] = _params(fn)
    return {
        "format": FORMAT,
        "functions": dict(sorted(functions.items())),
        "public": dict(sorted(public.items())),
    }


def render(snapshot: Mapping[str, Any], generated_from: str) -> str:
    """Canonical JSON text: sorted keys, one parameter per line, trailing newline."""

    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    lines = ["{", f' "format": {dump(snapshot["format"])},', ' "functions": {']
    functions = sorted(snapshot["functions"].items())
    for n, (name, params) in enumerate(functions):
        end = "," if n < len(functions) - 1 else ""
        if not params:
            lines.append(f"  {dump(name)}: []{end}")
            continue
        lines.append(f"  {dump(name)}: [")
        lines += [f"   {dump(p)}{',' if k < len(params) - 1 else ''}" for k, p in enumerate(params)]
        lines.append(f"  ]{end}")
    lines.append(" },")
    lines.append(f' "generated_from": {dump(generated_from)},')
    lines.append(' "public": {')
    public = sorted(snapshot["public"].items())
    lines += [
        f"  {dump(k)}: {dump(v)}{',' if n < len(public) - 1 else ''}"
        for n, (k, v) in enumerate(public)
    ]
    lines += [" }", "}"]
    return "\n".join(lines) + "\n"


def working_tree_sources(repo: Path = REPO) -> dict[str, str]:
    files = [
        *sorted((repo / "src" / "athenaeum").rglob("*.py")),
        *sorted((repo / "docs" / "reference").rglob("*.md")),
    ]
    return {p.relative_to(repo).as_posix(): p.read_text(encoding="utf-8") for p in files}


def ref_sources(ref: str, repo: Path = REPO) -> dict[str, str]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout

    names = git("ls-tree", "-r", "--name-only", ref, "--", "src/athenaeum", "docs/reference")
    wanted = [
        n
        for n in sorted(names.split())
        if (n.startswith(SRC_PREFIX) and n.endswith(".py"))
        or (n.startswith(DOCS_PREFIX) and n.endswith(".md"))
    ]
    return {n: git("show", f"{ref}:{n}") for n in wanted}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ref", help="a git ref to read instead of the working tree")
    parser.add_argument("--out", type=Path, help="write here instead of standard output")
    args = parser.parse_args(argv)
    sources = ref_sources(args.ref) if args.ref else working_tree_sources()
    text = render(extract(sources), args.ref or "working-tree")
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
        snapshot = json.loads(text)
        modules = sum(1 for n in sources if n.startswith(SRC_PREFIX))
        docs = sum(1 for n in sources if n.startswith(DOCS_PREFIX))
        unresolved = sum(v is None for v in snapshot["public"].values())
        print(
            f"wrote {args.out}: {len(snapshot['functions'])} signatures from "
            f"{len(snapshot['public'])} public names ({unresolved} not a function or class), "
            f"{modules} modules and {docs} reference docs read"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
