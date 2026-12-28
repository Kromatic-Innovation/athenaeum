#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Point importers of ``athenaeum.config`` at the module that owns each setting.

One-off rewrite for athenaeum#3344, kept so the change can be checked by running
it again on the parent commit. The owner of a name is found by reading the
definitions in ``config_core.py``, ``env_flags.py`` and every ``*_settings.py``;
a name ``config.py`` defines itself is left alone. It rewrites two shapes:

* ``from athenaeum.config import a, b`` becomes one import per owning module;
* ``config.a``, where ``config`` is the module imported once in the file,
  becomes ``<owner>.a`` and the import line follows.

With ``--prose`` it instead corrects the address in comments, docstrings and
pages: ``athenaeum.config.a``, ``config.a`` and ``config.py::a``.

Anything else that reaches a moved name through ``config`` (a string handed to
``getattr`` or ``monkeypatch.setattr``, a module bound more than once, a star
import) is printed as ``HAND`` and left as it was: whether a patch belongs on
the owner depends on where the code under test looks the name up.

    python scripts/rewrite_config_imports.py src tests scripts          # report
    python scripts/rewrite_config_imports.py --write src tests scripts
    ruff check --select I --fix src tests scripts                       # sort
    python scripts/rewrite_config_imports.py --write --prose src tests docs/modules
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG = REPO_ROOT / "src" / "athenaeum"
CONFIG = "athenaeum.config"

Edit = tuple[int, int, str]


def _defined(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def owners() -> dict[str, str]:
    """Name -> stem of the module that defines it, for every name that moved."""
    stays = _defined(PKG / "config.py")
    found: dict[str, str] = {}
    for path in [PKG / "config_core.py", PKG / "env_flags.py", *sorted(PKG.glob("*_settings.py"))]:
        for name in _defined(path) - stays:
            # A private helper two modules each define is never a moved name.
            found[name] = "" if name in found else path.stem
    return {name: stem for name, stem in found.items() if stem}


class _File:
    def __init__(self, text: str) -> None:
        self.text = text
        self.tree = ast.parse(text)
        self.starts = [0]
        for line in text.encode().splitlines(keepends=True):
            self.starts.append(self.starts[-1] + len(line))
        self.edits: list[Edit] = []
        self.hand: list[tuple[int, str]] = []

    def span(self, node: ast.stmt | ast.expr) -> tuple[int, int]:
        assert node.end_lineno is not None and node.end_col_offset is not None
        return (
            self.starts[node.lineno - 1] + node.col_offset,
            self.starts[node.end_lineno - 1] + node.end_col_offset,
        )

    def replace_statement(self, node: ast.stmt, lines: list[str]) -> None:
        """Swap *node* for *lines*, giving each the ``# noqa`` the old one had."""
        start, end = self.span(node)
        raw = self.text.encode()
        eol = raw.find(b"\n", end)
        tail = raw[end : eol if eol != -1 else len(raw)].decode()
        inside = raw[start:end].decode()
        if "#" in inside or tail.strip().startswith(";"):
            self.hand.append((node.lineno, "comment or second statement inside the import"))
            return
        join = "\n" + " " * node.col_offset
        note = tail.rstrip() if re.match(r"\s*#\s*(noqa|type:)", tail) else ""
        self.edits.append((start, end, (note + join).join(lines)))

    def result(self) -> str:
        raw = self.text.encode()
        for start, end, new in sorted(self.edits, reverse=True):
            raw = raw[:start] + new.encode() + raw[end:]
        return raw.decode()


def _alias(alias: ast.alias) -> str:
    return f"{alias.name} as {alias.asname}" if alias.asname else alias.name


def _from_imports(file: _File, owner: dict[str, str]) -> None:
    for node in ast.walk(file.tree):
        if not (isinstance(node, ast.ImportFrom) and node.module == CONFIG and not node.level):
            continue
        groups: dict[str, list[str]] = {}
        for alias in node.names:
            groups.setdefault(owner.get(alias.name, "config"), []).append(_alias(alias))
        if set(groups) == {"config"}:
            if "*" in groups["config"]:
                file.hand.append((node.lineno, "star import"))
            continue
        lines = []
        for stem in sorted(groups):
            line = f"from athenaeum.{stem} import {', '.join(sorted(groups[stem]))}"
            if len(line) + node.col_offset > 88:
                pad = " " * node.col_offset
                body = "".join(f"\n{pad}    {name}," for name in sorted(groups[stem]))
                line = f"from athenaeum.{stem} import ({body}\n{pad})"
            lines.append(line)
        file.replace_statement(node, lines)


def _module_uses(file: _File, owner: dict[str, str]) -> None:
    bound: list[tuple[ast.stmt, str]] = []
    for node in ast.walk(file.tree):
        if isinstance(node, ast.ImportFrom) and node.module == "athenaeum" and not node.level:
            bound += [(node, a.asname or a.name) for a in node.names if a.name == "config"]
        elif isinstance(node, ast.Import):
            bound += [(node, a.asname or CONFIG) for a in node.names if a.name == CONFIG]
    if not bound:
        return
    names = {name for _, name in bound}
    uses: list[ast.Attribute] = []
    keep = False
    for node in ast.walk(file.tree):
        if isinstance(node, ast.Attribute) and ast.unparse(node.value) in names:
            if node.attr in owner:
                uses.append(node)
            else:
                keep = True
        elif isinstance(node, ast.Call) and node.args and ast.unparse(node.args[0]) in names:
            # ``f(config)`` is the module only when no variable shadows the name.
            literal = next((a.value for a in node.args[1:] if isinstance(a, ast.Constant)), None)
            if isinstance(literal, str) and literal in owner:
                file.hand.append((node.lineno, f"{literal!r} looked up on config by string"))
            keep = True
    if not uses:
        return
    if len(bound) > 1:
        file.hand += [(u.lineno, f"config.{u.attr}: config is bound more than once") for u in uses]
        return
    node, _ = bound[0]
    modules = {owner[u.attr] for u in uses}
    taken = {n.id for n in ast.walk(file.tree) if isinstance(n, ast.Name)} & modules
    if taken:
        file.hand.append((node.lineno, f"{sorted(taken)} already names something else"))
        return
    names_kept: list[str] = []
    if isinstance(node, ast.ImportFrom):
        names_kept = [_alias(a) for a in node.names if keep or a.name != "config"]
        lines = [f"from athenaeum import {', '.join(sorted({*names_kept, *modules}))}"]
    else:
        lines = [ast.unparse(node)] if keep else []
        lines.append(f"from athenaeum import {', '.join(sorted(modules))}")
    file.replace_statement(node, lines)
    if file.hand and file.hand[-1][0] == node.lineno:
        return
    for use in uses:
        start, end = file.span(use.value)
        file.edits.append((start, end, owner[use.attr]))


def rewrite(text: str, owner: dict[str, str]) -> tuple[str, list[tuple[int, str]]]:
    """The rewritten *text*, and ``(line, why)`` for each use left to a person."""
    file = _File(text)
    _from_imports(file, owner)
    _module_uses(file, owner)
    return file.result(), sorted(file.hand)


def rewrite_prose(text: str, owner: dict[str, str]) -> str:
    """*text* with every written-out address of a moved name corrected."""

    def fix(match: re.Match[str]) -> str:
        stem = owner.get(match["name"])
        return f"{match['pre']}{stem}{match['sep']}{match['name']}" if stem else match[0]

    dotted = r"(?P<pre>(?<![\w.])(?:athenaeum\.)?)config(?P<sep>\.)(?P<name>\w+)"
    by_file = r"(?P<pre>)\bconfig(?P<sep>\.py::?)(?P<name>[A-Za-z_]\w*)"
    return re.sub(by_file, fix, re.sub(dotted, fix, text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--write", action="store_true", help="edit the files in place")
    parser.add_argument("--prose", action="store_true", help="correct written-out addresses")
    parser.add_argument("roots", nargs="+", type=Path)
    args = parser.parse_args(argv)
    owner = owners()
    changed = 0
    suffixes = {".py", ".md"} if args.prose else {".py"}
    found = {p for root in args.roots for p in ([root] if root.is_file() else root.rglob("*"))}
    for path in sorted(p for p in found if p.suffix in suffixes):
        if path.resolve() == PKG / "config.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "config" not in text:
            continue
        new, hand = (rewrite_prose(text, owner), []) if args.prose else rewrite(text, owner)
        for line, why in hand:
            print(f"HAND {path}:{line}: {why}")
        if new != text:
            changed += 1
            if args.write:
                path.write_text(new, encoding="utf-8")
    print(f"{changed} file(s) {'rewritten' if args.write else 'to rewrite'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
