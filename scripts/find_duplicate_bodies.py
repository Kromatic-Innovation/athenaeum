#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Find function bodies that are copy-pasted across modules (athenaeum#3385).

Each function's body is normalised (docstring dropped, ``ast.dump`` without
line numbers; the function NAME and signature are not part of the hash, so a
renamed copy still collides) and grouped by hash. A body smaller than
``--min-nodes`` AST nodes is ignored: ``return None``-sized bodies collide by
chance and are not worth a shared helper.

Usage::

    python scripts/find_duplicate_bodies.py [--src src/athenaeum] [--min-modules 2]

Exit status is 1 when any group spans at least ``--min-modules`` modules.
``tests/test_no_triplicated_helpers.py`` imports :func:`find_duplicates`.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import sys
from pathlib import Path

DEFAULT_MIN_NODES = 25


def _body_without_docstring(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return body


def normalised_body_hash(fn: ast.FunctionDef | ast.AsyncFunctionDef, min_nodes: int) -> str | None:
    """Hash of *fn*'s docstring-stripped body, or ``None`` if it is too small."""
    body = _body_without_docstring(fn)
    if not body:
        return None
    nodes = sum(1 for stmt in body for _ in ast.walk(stmt))
    if nodes < min_nodes:
        return None
    dumped = "\n".join(
        ast.dump(stmt, annotate_fields=True, include_attributes=False) for stmt in body
    )
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()[:12]


def find_duplicates(
    src_root: Path, *, min_modules: int = 2, min_nodes: int = DEFAULT_MIN_NODES
) -> dict[str, list[str]]:
    """Map body hash -> ``["module:function", ...]`` for every body that appears
    in at least *min_modules* distinct modules under *src_root*."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(Path(src_root).rglob("*.py")):
        module = path.relative_to(src_root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                digest = normalised_body_hash(node, min_nodes)
                if digest is not None:
                    groups.setdefault(digest, []).append((module, node.name))
    return {
        digest: [f"{m}:{n}" for m, n in sorted(members)]
        for digest, members in sorted(groups.items())
        if len({m for m, _ in members}) >= min_modules
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--src", type=Path, default=Path("src/athenaeum"))
    parser.add_argument("--min-modules", type=int, default=2)
    parser.add_argument("--min-nodes", type=int, default=DEFAULT_MIN_NODES)
    args = parser.parse_args(argv)
    dups = find_duplicates(args.src, min_modules=args.min_modules, min_nodes=args.min_nodes)
    for digest, members in dups.items():
        print(f"{digest}  x{len(members)}")
        for member in members:
            print(f"    {member}")
    print(f"{len(dups)} duplicated body group(s) across >= {args.min_modules} modules")
    return 1 if dups else 0


if __name__ == "__main__":
    sys.exit(main())
