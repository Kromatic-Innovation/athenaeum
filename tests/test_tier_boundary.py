# SPDX-License-Identifier: Apache-2.0
"""Tier boundary guard (athenaeum#3230).

Every athenaeum module sits in one of nine tiers, written down in
``tests/fixtures/tier_map.txt``. Bottom to top:

====  ===================================================
tier  name
====  ===================================================
0     foundation
1     settings
2     policy
3     seams: three groups, ``storage``, ``access``, ``provider``
4     records
5     recall
6     routines
7     orchestration and workflow
8     surfaces
====  ===================================================

A module may import its own tier or a lower one. Inside the seams tier,
``access`` may import ``storage``; ``storage`` never imports ``access``;
``provider`` imports neither.

The import edges come from :func:`tests.test_import_graph_acyclic.scan_imports`,
the scanner the acyclicity guard also uses: module-scope, function-local and
``TYPE_CHECKING``-only imports, plus ``import_module("athenaeum.X")`` with a
constant name. An ``import_module`` call with a computed name is allowed only
in the dispatchers named in :data:`DISPATCHERS`.

Five libraries have a home: ``anthropic`` in the provider group, ``fastmcp``
and ``mcp`` in the surfaces tier (``mcp`` also in ``cli_tool_bridge``),
``urllib.request`` in the seams tier (also in ``doctor``), ``onnxruntime`` in
``embedding`` only and ``chromadb`` in ``embedding`` and ``search`` only.
``from athenaeum import <name>`` inside the package fails when the name
is neither a submodule nor ``__version__``.

What exists today that breaks these rules is listed in
``tests/fixtures/tier_exceptions.txt``. That file only shrinks: a new
violation fails, and so does a listed exception that no longer matches a
violation. An edge that breaks a tier rule and has the storage group at either end
(a module in tier 3 group ``storage``) is listed under ``[storage]`` rather than
``[upward]`` or ``[seam-to-seam]``, so athenaeum#3353 can clear those lines on their
own. Nothing is exempt: an unlisted violation fails, and so does a stale line.

The seam contract (athenaeum#3355): a module outside a seam group may take from a
module of that group only the names in that module's ``__all__``, and nothing at all
from a group module whose own name starts with an underscore. A group module with no
``__all__`` offers nothing. :func:`scan_name_uses` lists every name one module takes
from another, whether imported (``from athenaeum.spend import read_ledger``) or read
off the module (``from athenaeum import spend`` then ``spend.read_ledger``); the seam
rule is a filter over that list. The uses that break the rule today are listed in
``tests/fixtures/seam_contract_baseline.txt``, which only shrinks in the same way.

Private names (athenaeum#3358): a module may not take a name that starts with an
underscore from a module in a different tier. This is a second filter over
:func:`scan_name_uses`, so reading ``pii._x`` off the module counts like importing it.
Dunder names are ignored, and so is an underscore in the module's own name. Two seam
groups share tier 3, so between them only the seam contract applies. Today's cases are
listed in ``tests/fixtures/private_import_baseline.txt``, which only shrinks too.

Not seen by the name scan: a name reached through a computed ``getattr``, a module
object passed to another function or stored on an object, and the strings in the
package root's ``_LAZY_EXPORTS``.

This replaces ``tests/test_layer_boundary.py`` and its hand-maintained
``tests/fixtures/layer_declarations.py``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from tests.test_import_graph_acyclic import (
    SRC,
    ImportScan,
    build_import_graph,
    discover_modules,
    scan_imports,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TIER_MAP_PATH = FIXTURES / "tier_map.txt"
TIER_EXCEPTIONS_PATH = FIXTURES / "tier_exceptions.txt"
SEAM_BASELINE_PATH = FIXTURES / "seam_contract_baseline.txt"
PRIVATE_BASELINE_PATH = FIXTURES / "private_import_baseline.txt"

#: The group name a module of each tier carries in the map. Tier 3 carries
#: one of :data:`SEAM_GROUPS` instead.
TIER_GROUPS: dict[int, str] = {
    0: "foundation",
    1: "settings",
    2: "policy",
    4: "records",
    5: "recall",
    6: "routines",
    7: "orchestration",
    8: "surfaces",
}
SEAM_TIER = 3
SEAM_GROUPS: tuple[str, ...] = ("storage", "access", "provider")

#: Seam-to-seam imports that are allowed: (importer group, target group).
ALLOWED_SEAM_EDGES: frozenset[tuple[str, str]] = frozenset({("access", "storage")})

#: The ``storage`` submodules that sit at tier 0 rather than in the seam.
STORAGE_FOUNDATION: frozenset[str] = frozenset(
    {
        "storage.local",
        "storage.paths",
        "storage.backend",
        "storage.backends.memory",
        "storage.backends.files",
    }
)

#: Libraries that have a home outside their tier: (library, module).
LIBRARY_EXTRA_HOMES: frozenset[tuple[str, str]] = frozenset(
    {("mcp", "cli_tool_bridge"), ("urllib.request", "doctor")}
)

#: The only modules allowed to import each of these libraries.
LIBRARY_ONLY_HOMES: dict[str, frozenset[str]] = {
    "chromadb": frozenset({"embedding", "search"}),
    "onnxruntime": frozenset({"embedding"}),
}

#: Where a computed ``import_module`` name is allowed: (module, function).
#: A function of ``None`` allows the whole module.
DISPATCHERS: frozenset[tuple[str, str | None]] = frozenset(
    {
        # The subcommand loader behind ``cli._SUBCOMMAND_LOADERS``.
        ("cli", "_build_lazy_parser"),
        # The prompt registry resolves each prompt's home module by name.
        ("prompt_registry", "_resolve"),
        # The package root's lazy ``__getattr__`` exports.
        ("__init__", "__getattr__"),
        # Loads every module of the package, by the names found on disk.
        ("preload", "load_own_modules"),
        # The storage package resolves its names lazily (storage/__init__.py).
        ("storage", None),
    }
)

SECTIONS: tuple[str, ...] = ("upward", "seam-to-seam", "storage", "libraries")


@dataclass(frozen=True)
class Placement:
    tier: int
    group: str


@dataclass
class TierMap:
    placements: dict[str, Placement] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class Exceptions:
    entries: dict[str, set[tuple[str, str]]] = field(
        default_factory=lambda: {s: set() for s in SECTIONS}
    )
    errors: list[str] = field(default_factory=list)


@dataclass
class TierReport:
    """What the checker found. Every entry of :attr:`failures` fails the test."""

    failures: list[str] = field(default_factory=list)


def _content_lines(text: str) -> list[tuple[int, str]]:
    out = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append((number, line))
    return out


def parse_tier_map(text: str) -> TierMap:
    """Parse ``tier_map.txt``: one ``module tier group`` line per module, sorted."""
    result = TierMap()
    order: list[str] = []
    for number, line in _content_lines(text):
        parts = line.split()
        if len(parts) != 3 or not parts[1].isdigit():
            result.errors.append(f"tier_map.txt:{number}: expected `module tier group`: {line!r}")
            continue
        module, tier, group = parts[0], int(parts[1]), parts[2]
        if tier == SEAM_TIER:
            if group not in SEAM_GROUPS:
                result.errors.append(
                    f"tier_map.txt:{number}: {module}: a tier 3 module's group must be one "
                    f"of {', '.join(SEAM_GROUPS)}, not {group!r}"
                )
        elif tier not in TIER_GROUPS:
            result.errors.append(f"tier_map.txt:{number}: {module}: no tier {tier}")
        elif group != TIER_GROUPS[tier]:
            result.errors.append(
                f"tier_map.txt:{number}: {module}: tier {tier} is {TIER_GROUPS[tier]!r}, "
                f"not {group!r}"
            )
        if module in result.placements:
            result.errors.append(f"tier_map.txt:{number}: {module} is listed twice")
        result.placements[module] = Placement(tier, group)
        order.append(module)
    if order != sorted(order):
        result.errors.append("tier_map.txt: lines are not sorted by module name")
    for module, placement in result.placements.items():
        if module.startswith("storage."):
            want = (
                Placement(0, "foundation")
                if module in STORAGE_FOUNDATION
                else Placement(SEAM_TIER, "storage")
            )
            if placement != want:
                result.errors.append(f"tier_map.txt: {module} must be `{want.tier} {want.group}`")
    return result


def parse_exceptions(text: str) -> Exceptions:
    """Parse ``tier_exceptions.txt``: ``importer -> target`` lines under sections."""
    result = Exceptions()
    section: str | None = None
    for number, line in _content_lines(text):
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section not in SECTIONS:
                result.errors.append(f"tier_exceptions.txt:{number}: unknown section {line}")
                section = None
            continue
        parts = [p.strip() for p in line.split("->")]
        if section is None or len(parts) != 2 or not all(parts):
            result.errors.append(
                f"tier_exceptions.txt:{number}: expected `importer -> target` "
                f"under one of {', '.join(f'[{s}]' for s in SECTIONS)}: {line!r}"
            )
            continue
        pair = (parts[0], parts[1])
        if pair in result.entries[section]:
            result.errors.append(f"tier_exceptions.txt:{number}: listed twice: {line}")
        result.entries[section].add(pair)
    return result


def _in_storage_group(placement: Placement) -> bool:
    return placement.tier == SEAM_TIER and placement.group == "storage"


def _library_allowed(importer: str, library: str, placement: Placement) -> bool:
    if (library, importer) in LIBRARY_EXTRA_HOMES:
        return True
    if library in LIBRARY_ONLY_HOMES:
        return importer in LIBRARY_ONLY_HOMES[library]
    if library == "anthropic":
        return placement.tier == SEAM_TIER and placement.group == "provider"
    if library in ("fastmcp", "mcp"):
        return placement.tier == 8
    if library == "urllib.request":
        return placement.tier == SEAM_TIER
    raise AssertionError(f"no rule for library {library!r}")


def _describe(tier_map: TierMap, importer: str, target: str) -> str:
    a, b = tier_map.placements[importer], tier_map.placements[target]
    return f"{importer} (tier {a.tier} {a.group}) -> {target} (tier {b.tier} {b.group})"


def evaluate(scan: ImportScan, tier_map: TierMap, exceptions: Exceptions) -> TierReport:
    """Check ``scan`` against the map and the exceptions."""
    report = TierReport()
    report.failures += tier_map.errors + exceptions.errors

    placements = tier_map.placements
    for module in sorted(set(scan.modules) - set(placements)):
        report.failures.append(f"{module} is missing from tier_map.txt")
    for module in sorted(set(placements) - set(scan.modules)):
        report.failures.append(f"tier_map.txt names {module}, which is not a module")

    found: dict[str, dict[tuple[str, str], list[str]]] = {s: {} for s in SECTIONS}
    for edge in scan.edges:
        if edge.importer not in placements or edge.target not in placements:
            continue
        a, b = placements[edge.importer], placements[edge.target]
        if a.tier < b.tier:
            section = "storage" if _in_storage_group(a) or _in_storage_group(b) else "upward"
        elif (
            a.tier == b.tier == SEAM_TIER
            and a.group != b.group
            and (a.group, b.group) not in ALLOWED_SEAM_EDGES
        ):
            section = "storage" if _in_storage_group(a) or _in_storage_group(b) else "seam-to-seam"
        else:
            continue
        where = (
            f"{_describe(tier_map, edge.importer, edge.target)} "
            f"at {edge.path}:{edge.line} [{edge.kind}]"
        )
        found[section].setdefault((edge.importer, edge.target), []).append(where)

    for importer, library, path, line, kind in scan.libraries:
        if importer not in placements:
            continue
        placement = placements[importer]
        if not _library_allowed(importer, library, placement):
            where = (
                f"{importer} (tier {placement.tier} {placement.group}) -> {library} "
                f"at {path}:{line} [{kind}]"
            )
            found["libraries"].setdefault((importer, library), []).append(where)

    for section in SECTIONS:
        listed = exceptions.entries[section]
        for pair, wheres in sorted(found[section].items()):
            if pair not in listed:
                report.failures += [f"new {section} import: {w}" for w in wheres]
        for pair in sorted(listed - set(found[section])):
            report.failures.append(f"stale exception [{section}]: {pair[0]} -> {pair[1]}")

    for importer, name, path, line, kind in scan.root_names:
        report.failures.append(
            f"root import of {name!r} in {importer} at {path}:{line} [{kind}]: "
            "`from athenaeum import X` must name a submodule or __version__"
        )

    for computed in scan.computed:
        allowed = (computed.importer, computed.function) in DISPATCHERS or (
            (computed.importer, None) in DISPATCHERS and Path(computed.path).name == "__init__.py"
        )
        if not allowed:
            report.failures.append(
                f"computed import_module name in {computed.importer} "
                f"({computed.function or 'module scope'}) at {computed.path}:{computed.line}; "
                "only the dispatchers in DISPATCHERS may compute the name"
            )
    return report


def _live_report() -> TierReport:
    return evaluate(
        scan_imports(),
        parse_tier_map(TIER_MAP_PATH.read_text(encoding="utf-8")),
        parse_exceptions(TIER_EXCEPTIONS_PATH.read_text(encoding="utf-8")),
    )


_HOW_TO_FIX = (
    "\nFix the import, or move the module in tests/fixtures/tier_map.txt if its "
    "tier is wrong. A deliberate exception goes in tests/fixtures/tier_exceptions.txt, "
    "and the pull request needs the `layering-exception` label."
)


def test_tier_boundary_holds() -> None:
    """No import breaks the tier rules beyond the listed exceptions, and no
    listed exception is stale."""
    report = _live_report()
    assert not report.failures, (
        "Tier boundary violations:\n  " + "\n  ".join(report.failures) + _HOW_TO_FIX
    )


# --- The seam contract (athenaeum#3355) -----------------------------------

#: The name recorded when a module is imported whole and no name of it is seen in use,
#: and for ``from athenaeum.x import *``.
WHOLE_MODULE = "*"

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


@dataclass(frozen=True)
class NameUse:
    """One name that ``importer`` takes from the athenaeum module ``target``."""

    importer: str
    target: str
    name: str
    path: str
    line: int


def _module_of_call(node: ast.AST) -> str | None:
    """``X`` for an ``import_module("athenaeum.X")`` call with a constant name."""
    if not (isinstance(node, ast.Call) and node.args):
        return None
    func = node.func
    called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    arg = node.args[0]
    if (
        called == "import_module"
        and isinstance(arg, ast.Constant)
        and isinstance(arg.value, str)
        and arg.value.startswith("athenaeum.")
    ):
        return arg.value.removeprefix("athenaeum.")
    return None


class _NameUseScanner(ast.NodeVisitor):
    """Collects the :class:`NameUse` list of one file.

    ``scopes`` maps a local name to the module it is bound to (``""`` for the package
    root), or to ``None`` where a parameter or an assignment hides an outer binding.
    """

    def __init__(self, importer: str, path: str, modules: Iterable[str]) -> None:
        self.importer = importer
        self.path = path
        self.modules = frozenset(modules)
        self.scopes: list[dict[str, str | None]] = []
        self.uses: set[NameUse] = set()
        self.whole: dict[str, int] = {}

    def scan(self, tree: ast.Module) -> list[NameUse]:
        self._enter(tree.body, {})
        named = {use.target for use in self.uses}
        for target, line in self.whole.items():
            if target not in named:
                self._use(target, WHOLE_MODULE, line)
        return sorted(self.uses, key=lambda u: (u.line, u.target, u.name))

    # Bindings: read a scope's own statements first, so a use may precede them.

    def _enter(self, body: list[ast.stmt], params: dict[str, str | None]) -> None:
        scope = dict(params)
        assigned: set[str] = set()
        stack: list[ast.AST] = list(body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self._bind_import(node, scope)
            elif isinstance(node, ast.Assign) and _module_of_call(node.value) in self.modules:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        scope[target.id] = _module_of_call(node.value)
                continue
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                assigned.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                assigned.add(node.name)
                continue
            elif isinstance(node, ast.Lambda):
                continue
            stack.extend(ast.iter_child_nodes(node))
        for name in assigned:
            scope.setdefault(name, None)
        self.scopes.append(scope)
        for statement in body:
            self.visit(statement)
        self.scopes.pop()

    def _bind_import(self, node: ast.Import | ast.ImportFrom, scope: dict[str, str | None]) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name
            if isinstance(node, ast.Import):
                if alias.name == "athenaeum" or alias.name.startswith("athenaeum."):
                    dotted = alias.name.removeprefix("athenaeum").lstrip(".")
                    scope[alias.asname or "athenaeum"] = dotted if alias.asname else ""
                else:
                    scope.setdefault(bound.split(".")[0], None)
                continue
            module = self._child(node.module, alias.name) if node.level == 0 else None
            scope[bound] = module

    def _child(self, package: str | None, name: str) -> str | None:
        """The module ``from <package> import <name>`` names, if it names one."""
        if package != "athenaeum" and not (package or "").startswith("athenaeum."):
            return None
        dotted = f"{package}.{name}".removeprefix("athenaeum.")
        return dotted if dotted in self.modules else None

    def _function(self, node: _FunctionNode) -> None:
        args = node.args
        every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        params: dict[str, str | None] = {a.arg: None for a in every if a is not None}
        # Defaults, annotations and decorators belong to the enclosing scope.
        self.visit(args)
        if isinstance(node, ast.Lambda):
            self._enter([ast.copy_location(ast.Expr(node.body), node.body)], params)
            return
        for outer in (*node.decorator_list, node.returns):
            if outer is not None:
                self.visit(outer)
        self._enter(node.body, params)

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function

    # Uses.

    def _use(self, target: str, name: str, line: int) -> None:
        if target and target != self.importer and not (name[:2] == "__" == name[-2:]):
            self.uses.add(NameUse(self.importer, target, name, self.path, line))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            dotted = alias.name.removeprefix("athenaeum.")
            if alias.name.startswith("athenaeum.") and dotted in self.modules:
                self.whole.setdefault(dotted, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level != 0:
            return
        for alias in node.names:
            module = self._child(node.module, alias.name)
            if module is not None:
                self.whole.setdefault(module, node.lineno)
            elif (node.module or "").startswith("athenaeum."):
                self._use(node.module.removeprefix("athenaeum."), alias.name, node.lineno)

    def _module(self, node: ast.AST) -> str | None:
        """The module an expression evaluates to, ``""`` for the package root."""
        if isinstance(node, ast.Name):
            for scope in reversed(self.scopes):
                if node.id in scope:
                    return scope[node.id]
            return None
        if isinstance(node, ast.Attribute):
            parent = self._module(node.value)
            if parent is None:
                return None
            dotted = f"{parent}.{node.attr}" if parent else node.attr
            return dotted if dotted in self.modules else None
        called = _module_of_call(node)
        return called if called in self.modules else None

    def visit_Attribute(self, node: ast.Attribute) -> None:
        parent = self._module(node.value)
        if parent is None:
            self.generic_visit(node)
        elif self._module(node) is None:
            self._use(parent, node.attr, node.lineno)

    def visit_Call(self, node: ast.Call) -> None:
        called = _module_of_call(node)
        if called in self.modules:
            self.whole.setdefault(called, node.lineno)
        if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) > 1:
            module, name = self._module(node.args[0]), node.args[1]
            if module and isinstance(name, ast.Constant) and isinstance(name.value, str):
                self._use(module, name.value, node.lineno)
        self.generic_visit(node)


def scan_name_uses(src: Path = SRC) -> list[NameUse]:
    """Every name one athenaeum module takes from another, under ``src``.

    Counts module-scope, function-local and ``TYPE_CHECKING``-only imports and constant
    ``import_module`` calls. The target is the module the code names: a name that a
    package serves lazily is a use of the package. Dunder names are left out.
    """
    modules = discover_modules(src)
    uses: list[NameUse] = []
    for importer, path in modules.items():
        rel = path.relative_to(src.parent.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        uses += _NameUseScanner(importer, rel, modules).scan(tree)
    return uses


def _literal_names(node: ast.expr) -> set[str] | None:
    try:
        value = ast.literal_eval(node)
    except ValueError:
        return None
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return set(value)
    return None


def declared_names(tree: ast.Module) -> tuple[frozenset[str], str | None]:
    """The names in a module's ``__all__``, and what is wrong with it, if anything.

    No ``__all__`` declares nothing. It must be written as a literal list or tuple of
    strings, optionally extended with ``+=``. An extension under ``if TYPE_CHECKING:``
    counts: it offers names that exist only for a type checker (athenaeum#3356).
    """
    names: set[str] = set()
    body: list[ast.stmt] = []
    for node in tree.body:
        body.append(node)
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            body += node.body
    for node in body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        read = _literal_names(value)
        if read is None:
            return frozenset(names), f"__all__ at line {node.lineno} is not a literal list"
        names = names | read if isinstance(node, ast.AugAssign) else read
    return frozenset(names), None


#: One line of the seam or private-name baseline: (importer, target module, name).
NameEntry = tuple[str, str, str]


def _parse_name_entry(line: str) -> NameEntry | None:
    """``importer -> target : name`` as a triple, or ``None`` when a part is missing."""
    importer, _, rest = (p.strip() for p in line.partition("->"))
    target, _, name = (p.strip() for p in rest.partition(":"))
    return (importer, target, name) if importer and target and name else None


@dataclass
class SeamBaseline:
    entries: dict[str, set[NameEntry]] = field(
        default_factory=lambda: {g: set() for g in SEAM_GROUPS}
    )
    errors: list[str] = field(default_factory=list)


def parse_seam_baseline(text: str) -> SeamBaseline:
    """Parse ``seam_contract_baseline.txt``: ``importer -> target : name`` lines."""
    result = SeamBaseline()
    section: str | None = None
    order: dict[str, list[NameEntry]] = {g: [] for g in SEAM_GROUPS}
    for number, line in _content_lines(text):
        where = f"seam_contract_baseline.txt:{number}"
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section not in SEAM_GROUPS:
                result.errors.append(f"{where}: unknown section {line}")
                section = None
            continue
        entry = _parse_name_entry(line)
        if section is None or entry is None:
            result.errors.append(
                f"{where}: expected `importer -> target : name` under one of "
                f"{', '.join(f'[{g}]' for g in SEAM_GROUPS)}: {line!r}"
            )
            continue
        if entry in result.entries[section]:
            result.errors.append(f"{where}: listed twice: {line}")
        result.entries[section].add(entry)
        order[section].append(entry)
    for group, entries in order.items():
        if entries != sorted(entries):
            result.errors.append(f"seam_contract_baseline.txt: [{group}] is not sorted")
    return result


def seam_violations(
    uses: Iterable[NameUse],
    placements: Mapping[str, Placement],
    declared: Mapping[str, frozenset[str]],
) -> dict[str, dict[NameEntry, list[str]]]:
    """Group -> entry -> where, for each use that a seam module does not offer."""
    found: dict[str, dict[NameEntry, list[str]]] = {g: {} for g in SEAM_GROUPS}
    for use in uses:
        importer, target = placements.get(use.importer), placements.get(use.target)
        if importer is None or target is None or target.tier != SEAM_TIER:
            continue
        if importer.group == target.group:
            continue
        private = use.target.rsplit(".", 1)[-1].startswith("_")
        offered = declared.get(use.target, frozenset())
        if not private and (use.name in offered or (use.name == WHOLE_MODULE and offered)):
            continue
        entry = (use.importer, use.target, use.name)
        found[target.group].setdefault(entry, []).append(f"{use.path}:{use.line}")
    return found


def evaluate_seam_contract(src: Path, tier_map: TierMap, baseline: SeamBaseline) -> list[str]:
    """What breaks the seam contract under ``src`` beyond the baseline, and stale lines."""
    failures = list(baseline.errors)
    declared: dict[str, frozenset[str]] = {}
    for module, path in discover_modules(src).items():
        placement = tier_map.placements.get(module)
        if placement is None or placement.tier != SEAM_TIER:
            continue
        declared[module], error = declared_names(ast.parse(path.read_text(encoding="utf-8")))
        if error:
            failures.append(f"{module}: {error}")
    found = seam_violations(scan_name_uses(src), tier_map.placements, declared)
    for group in SEAM_GROUPS:
        listed = baseline.entries[group]
        for entry in sorted(set(found[group]) - listed):
            importer, target, name = entry
            failures.append(
                f"new [{group}] use: {importer} -> {target} : {name} "
                f"at {', '.join(found[group][entry])}"
            )
        for importer, target, name in sorted(listed - set(found[group])):
            failures.append(f"stale baseline line [{group}]: {importer} -> {target} : {name}")
    return failures


_HOW_TO_FIX_SEAM = (
    "\nTake a name the seam module lists in __all__, or add the name there if the seam "
    "should offer it. Delete a stale line from tests/fixtures/seam_contract_baseline.txt. "
    "That file only shrinks: a pull request that adds a line needs the "
    "`layering-exception` label."
)


def test_code_outside_a_seam_uses_only_its_declared_names() -> None:
    """No module takes an undeclared name from a seam beyond the baseline, and no
    baseline line is stale."""
    failures = evaluate_seam_contract(
        SRC,
        parse_tier_map(TIER_MAP_PATH.read_text(encoding="utf-8")),
        parse_seam_baseline(SEAM_BASELINE_PATH.read_text(encoding="utf-8")),
    )
    assert not failures, "Seam contract violations:\n  " + "\n  ".join(failures) + _HOW_TO_FIX_SEAM


# --- Private names across tiers (athenaeum#3358) ---------------------------


def parse_private_baseline(text: str) -> tuple[set[NameEntry], list[str]]:
    """Parse ``private_import_baseline.txt``: its entries, and what is wrong with it."""
    entries: list[NameEntry] = []
    errors: list[str] = []
    for number, line in _content_lines(text):
        where = f"private_import_baseline.txt:{number}"
        entry = _parse_name_entry(line)
        if entry is None:
            errors.append(f"{where}: expected `importer -> target : name`: {line!r}")
            continue
        if entry in entries:
            errors.append(f"{where}: listed twice: {line}")
        entries.append(entry)
    if entries != sorted(entries):
        errors.append("private_import_baseline.txt: lines are not sorted")
    return set(entries), errors


def private_name_uses(
    uses: Iterable[NameUse], placements: Mapping[str, Placement]
) -> dict[NameEntry, list[str]]:
    """Entry -> where, for each underscore-private name taken from another tier."""
    found: dict[NameEntry, list[str]] = {}
    for use in uses:
        importer, target = placements.get(use.importer), placements.get(use.target)
        if importer is None or target is None or importer.tier == target.tier:
            continue
        if use.name.startswith("_"):
            entry = (use.importer, use.target, use.name)
            found.setdefault(entry, []).append(f"{use.path}:{use.line}")
    return found


def evaluate_private_names(src: Path, tier_map: TierMap, baseline: str) -> list[str]:
    """Cross-tier private names under ``src`` beyond the baseline, and stale lines."""
    listed, failures = parse_private_baseline(baseline)
    found = private_name_uses(scan_name_uses(src), tier_map.placements)
    for entry in sorted(set(found) - listed):
        importer, target, name = entry
        failures.append(
            f"new private name use: {_describe(tier_map, importer, target)} : {name} "
            f"at {', '.join(found[entry])}"
        )
    for importer, target, name in sorted(listed - set(found)):
        failures.append(f"stale baseline line: {importer} -> {target} : {name}")
    return failures


_HOW_TO_FIX_PRIVATE = (
    "\nA name that starts with an underscore belongs to its own module: use a public name, "
    "or rename it if other tiers should use it. Delete a stale line from "
    "tests/fixtures/private_import_baseline.txt. That file only shrinks: a pull request "
    "that adds a line needs the `layering-exception` label."
)


def test_no_new_private_name_is_taken_across_tiers() -> None:
    """No module takes an underscore-private name from another tier beyond the
    baseline, and no baseline line is stale."""
    failures = evaluate_private_names(
        SRC,
        parse_tier_map(TIER_MAP_PATH.read_text(encoding="utf-8")),
        PRIVATE_BASELINE_PATH.read_text(encoding="utf-8"),
    )
    assert not failures, (
        "Private names used across tiers:\n  " + "\n  ".join(failures) + _HOW_TO_FIX_PRIVATE
    )


# --- The checker itself, on synthetic input -------------------------------


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    src = tmp_path / "src" / "athenaeum"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    for rel, body in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return src


_SYNTHETIC_MAP = """\
__init__ 8 surfaces
models 0 foundation
recall_mod 5 recall
routine 6 routines
"""


def test_a_synthetic_upward_import_is_reported(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "models.py": "",
            "recall_mod.py": "def go():\n    from athenaeum import routine\n",
            "routine.py": "from athenaeum.models import X\n",
        },
    )
    report = evaluate(scan_imports(src), parse_tier_map(_SYNTHETIC_MAP), Exceptions())
    assert report.failures == [
        "new upward import: recall_mod (tier 5 recall) -> routine (tier 6 routines) "
        "at src/athenaeum/recall_mod.py:2 [local]"
    ]


def test_a_listed_upward_import_passes(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {"models.py": "", "recall_mod.py": "import athenaeum.routine\n", "routine.py": ""},
    )
    exceptions = parse_exceptions("[upward]\nrecall_mod -> routine\n")
    report = evaluate(scan_imports(src), parse_tier_map(_SYNTHETIC_MAP), exceptions)
    assert report.failures == []


def test_a_synthetic_stale_exception_fails(tmp_path: Path) -> None:
    src = _tree(tmp_path, {"models.py": "", "recall_mod.py": "", "routine.py": ""})
    exceptions = parse_exceptions("[upward]\nrecall_mod -> routine\n")
    report = evaluate(scan_imports(src), parse_tier_map(_SYNTHETIC_MAP), exceptions)
    assert report.failures == ["stale exception [upward]: recall_mod -> routine"]


_STORAGE_MAP = (
    "__init__ 8 surfaces\nmodels 0 foundation\noff_corpus 3 storage\npolicy_mod 2 policy\n"
    "routine 6 routines\nstorage 3 storage\nstorage.routing 3 storage\n"
)


def test_an_upward_edge_into_storage_fails_until_listed_under_storage(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "models.py": "",
            "policy_mod.py": "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    from athenaeum.storage.routing import R\n",
            "storage/__init__.py": "",
            "storage/routing.py": "",
            "off_corpus.py": "",
            "routine.py": "",
        },
    )
    report = evaluate(scan_imports(src), parse_tier_map(_STORAGE_MAP), Exceptions())
    assert report.failures == [
        "new storage import: policy_mod (tier 2 policy) -> storage.routing (tier 3 storage) at "
        "src/athenaeum/policy_mod.py:3 [type-checking]"
    ]
    listed = parse_exceptions("[storage]\npolicy_mod -> storage.routing\n")
    assert evaluate(scan_imports(src), parse_tier_map(_STORAGE_MAP), listed).failures == []
    wrong_section = parse_exceptions("[upward]\npolicy_mod -> storage.routing\n")
    failures = evaluate(scan_imports(src), parse_tier_map(_STORAGE_MAP), wrong_section).failures
    assert len(failures) == 2 and failures[0].startswith("stale exception [upward]")


def test_an_edge_out_of_the_storage_group_fails_until_listed_under_storage(
    tmp_path: Path,
) -> None:
    src = _tree(
        tmp_path,
        {
            "models.py": "",
            "storage/__init__.py": "",
            "storage/routing.py": "import athenaeum.routine\n",
            "off_corpus.py": "from athenaeum import routine\n",
            "policy_mod.py": "",
            "routine.py": "",
        },
    )
    report = evaluate(scan_imports(src), parse_tier_map(_STORAGE_MAP), Exceptions())
    assert report.failures == [
        "new storage import: off_corpus (tier 3 storage) -> routine (tier 6 routines) at "
        "src/athenaeum/off_corpus.py:1 [top]",
        "new storage import: storage.routing (tier 3 storage) -> routine (tier 6 routines) at "
        "src/athenaeum/storage/routing.py:1 [top]",
    ]


def test_a_stale_storage_line_fails(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "models.py": "",
            "storage/__init__.py": "",
            "storage/routing.py": "",
            "off_corpus.py": "",
            "policy_mod.py": "",
            "routine.py": "",
        },
    )
    listed = parse_exceptions("[storage]\nstorage.routing -> routine\n")
    report = evaluate(scan_imports(src), parse_tier_map(_STORAGE_MAP), listed)
    assert report.failures == ["stale exception [storage]: storage.routing -> routine"]


def test_a_root_import_of_a_non_module_name_is_reported(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "models.py": "",
            "routine.py": "from athenaeum import models, __version__\n",
            "other.py": "def go():\n    from athenaeum import Config, models\n",
        },
    )
    tier_map = parse_tier_map(
        "__init__ 8 surfaces\nmodels 0 foundation\nother 6 routines\nroutine 6 routines\n"
    )
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "root import of 'Config' in other at src/athenaeum/other.py:2 [local]: "
        "`from athenaeum import X` must name a submodule or __version__"
    ]


def test_seam_rule(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "vault.py": "import athenaeum.access\n",
            "access.py": "import athenaeum.vault\n",
            "provider.py": "import importlib\nimportlib.import_module('athenaeum.access')\n",
        },
    )
    tier_map = parse_tier_map(
        "__init__ 8 surfaces\naccess 3 access\nprovider 3 provider\nvault 3 storage\n"
    )
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "new seam-to-seam import: provider (tier 3 provider) -> access (tier 3 access) "
        "at src/athenaeum/provider.py:2 [import_module]",
        "new storage import: vault (tier 3 storage) -> access (tier 3 access) "
        "at src/athenaeum/vault.py:1 [top]",
    ]


def test_library_homes(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "provider.py": "import anthropic\nfrom urllib import request\n",
            "routine.py": "from anthropic import types\n",
            "server.py": "import fastmcp\nfrom mcp.types import Tool\n",
            "fetch.py": "import urllib.request\n",
        },
    )
    tier_map = parse_tier_map(
        "__init__ 8 surfaces\nfetch 6 routines\nprovider 3 provider\n"
        "routine 6 routines\nserver 8 surfaces\n"
    )
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "new libraries import: fetch (tier 6 routines) -> urllib.request "
        "at src/athenaeum/fetch.py:1 [top]",
        "new libraries import: routine (tier 6 routines) -> anthropic "
        "at src/athenaeum/routine.py:1 [top]",
    ]


def test_embedding_libraries_outside_their_homes_are_reported(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "embedding.py": "import chromadb\nimport onnxruntime\n",
            "search.py": "import chromadb\nimport onnxruntime\n",
            "routine.py": "import chromadb\n",
            "cli_tool_bridge.py": "import mcp\n",
            "doctor.py": "import urllib.request\n",
        },
    )
    tier_map = parse_tier_map(
        "__init__ 8 surfaces\ncli_tool_bridge 6 routines\ndoctor 7 orchestration\n"
        "embedding 3 provider\nroutine 6 routines\nsearch 5 recall\n"
    )
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "new libraries import: routine (tier 6 routines) -> chromadb "
        "at src/athenaeum/routine.py:1 [top]",
        "new libraries import: search (tier 5 recall) -> onnxruntime "
        "at src/athenaeum/search.py:2 [top]",
    ]


def test_map_must_name_every_module_and_only_modules(tmp_path: Path) -> None:
    src = _tree(tmp_path, {"models.py": "", "unmapped.py": ""})
    tier_map = parse_tier_map("__init__ 8 surfaces\ngone 6 routines\nmodels 0 foundation\n")
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "unmapped is missing from tier_map.txt",
        "tier_map.txt names gone, which is not a module",
    ]


def test_map_lines_are_checked() -> None:
    tier_map = parse_tier_map(
        "b 2 policy\na 3 records\nc 9 nowhere\nd 4 recall\n"
        "storage.local 3 storage\nstorage.routing 3 storage\nd 4 records\nbad line\n"
    )
    assert tier_map.errors == [
        "tier_map.txt:2: a: a tier 3 module's group must be one of storage, access, "
        "provider, not 'records'",
        "tier_map.txt:3: c: no tier 9",
        "tier_map.txt:4: d: tier 4 is 'records', not 'recall'",
        "tier_map.txt:7: d is listed twice",
        "tier_map.txt:8: expected `module tier group`: 'bad line'",
        "tier_map.txt: lines are not sorted by module name",
        "tier_map.txt: storage.local must be `0 foundation`",
    ]


def test_computed_import_module_only_in_dispatchers(tmp_path: Path) -> None:
    body = "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n"
    src = _tree(tmp_path, {"cli.py": body, "routine.py": body})
    tier_map = parse_tier_map("__init__ 8 surfaces\ncli 8 surfaces\nroutine 6 routines\n")
    report = evaluate(scan_imports(src), tier_map, Exceptions())
    assert report.failures == [
        "computed import_module name in cli (load) at src/athenaeum/cli.py:5; "
        "only the dispatchers in DISPATCHERS may compute the name",
        "computed import_module name in routine (load) at src/athenaeum/routine.py:5; "
        "only the dispatchers in DISPATCHERS may compute the name",
    ]


def test_the_live_map_is_well_formed() -> None:
    """The map and the exceptions file parse cleanly on their own."""
    assert parse_tier_map(TIER_MAP_PATH.read_text(encoding="utf-8")).errors == []
    assert parse_exceptions(TIER_EXCEPTIONS_PATH.read_text(encoding="utf-8")).errors == []


# --- The seam contract, on synthetic input --------------------------------

_SEAM_MAP = """\
__init__ 8 surfaces
_hidden 3 provider
access 3 access
access.inner 3 access
bare 3 provider
provider 3 provider
routine 6 routines
"""

_SEAM_FILES = {
    "provider.py": "__all__ = ['build']\n__all__ += ['Client']\n",
    "bare.py": "def go(): ...\n",
    "_hidden.py": "__all__ = ['retry']\n",
    "access/__init__.py": "__all__ = ['can', 'inner']\n",
    "access/inner.py": "__all__ = ['cli']\n",
}


def _seam_failures(tmp_path: Path, routine: str, baseline: str = "", **more: str) -> list[str]:
    files = {**_SEAM_FILES, "routine.py": routine, **{f"{k}.py": v for k, v in more.items()}}
    return evaluate_seam_contract(
        _tree(tmp_path, files), parse_tier_map(_SEAM_MAP), parse_seam_baseline(baseline)
    )


def test_declared_names_pass_in_every_import_shape(tmp_path: Path) -> None:
    routine = """\
import importlib
import athenaeum.provider
from athenaeum import access, provider as p
from athenaeum.access import can, inner
from athenaeum.provider import build
p.Client, access.can, access.inner.cli, inner.cli, athenaeum.provider.build
importlib.import_module("athenaeum.provider").build
p.__name__
"""
    assert _seam_failures(tmp_path, routine) == []


def test_a_new_seam_violation_is_reported(tmp_path: Path) -> None:
    routine = """\
from athenaeum.provider import build, other


def go():
    from athenaeum import provider
    from athenaeum._hidden import retry
    from athenaeum.bare import go

    return provider.private_thing, provider.build
"""
    at = "at src/athenaeum/routine.py"
    assert _seam_failures(tmp_path, routine) == [
        f"new [provider] use: routine -> _hidden : retry {at}:6",
        f"new [provider] use: routine -> bare : go {at}:7",
        f"new [provider] use: routine -> provider : other {at}:1",
        f"new [provider] use: routine -> provider : private_thing {at}:9",
    ]


def test_a_listed_seam_violation_passes_and_a_stale_line_fails(tmp_path: Path) -> None:
    baseline = "[provider]\nroutine -> bare : go\nroutine -> provider : gone\n"
    assert _seam_failures(tmp_path, "from athenaeum.bare import go\n", baseline) == [
        "stale baseline line [provider]: routine -> provider : gone"
    ]


def test_a_seam_module_that_offers_nothing_may_not_be_imported_whole(tmp_path: Path) -> None:
    routine = "from athenaeum import _hidden, bare, provider\nfrom athenaeum.provider import *\n"
    at = "at src/athenaeum/routine.py:1"
    assert _seam_failures(tmp_path, routine) == [
        f"new [provider] use: routine -> _hidden : * {at}",
        f"new [provider] use: routine -> bare : * {at}",
    ]


def test_uses_through_every_whole_module_shape_are_seen(tmp_path: Path) -> None:
    routine = """\
import importlib
from typing import TYPE_CHECKING
import athenaeum.provider
import athenaeum.provider as alias
from athenaeum import access

if TYPE_CHECKING:
    from athenaeum.provider import Hint
loaded = importlib.import_module("athenaeum.provider")
athenaeum.provider.one, alias.two, loaded.three, access.inner.four
getattr(alias, "five")
importlib.import_module("athenaeum.provider").six
"""
    found = [f.split(" at ")[0].split(" : ")[1] for f in _seam_failures(tmp_path, routine)]
    assert sorted(found) == sorted(["four", "Hint", "one", "two", "three", "five", "six"])


def test_a_local_name_that_hides_the_module_is_not_a_use(tmp_path: Path) -> None:
    routine = """\
from athenaeum import provider


def by_parameter(provider):
    return provider.anything


def by_assignment():
    provider = object()
    return provider.anything


by_lambda = lambda provider: provider.anything
nested = lambda: provider.caught
"""
    assert _seam_failures(tmp_path, routine) == [
        "new [provider] use: routine -> provider : caught at src/athenaeum/routine.py:14"
    ]


def test_a_group_member_may_use_undeclared_names_and_another_seam_may_not(tmp_path: Path) -> None:
    assert _seam_failures(tmp_path, "", bare="from athenaeum.provider import other\n") == []
    other = tmp_path / "other"
    other.mkdir()
    failures = _seam_failures(other, "", provider="from athenaeum.access import secret\n")
    assert failures == [
        "new [access] use: provider -> access : secret at src/athenaeum/provider.py:1"
    ]


def test_an_unreadable_dunder_all_is_reported(tmp_path: Path) -> None:
    failures = _seam_failures(tmp_path, "", provider="__all__ = sorted(['build'])\n")
    assert failures == ["provider: __all__ at line 1 is not a literal list"]


def test_only_a_type_checking_block_may_extend_dunder_all(tmp_path: Path) -> None:
    routine = "from athenaeum.provider import Hint, build\n"
    provider = "__all__ = ['build']\nif {test}:\n    __all__ += ['Hint']\n"
    typed = provider.format(test="TYPE_CHECKING")
    assert _seam_failures(tmp_path, routine, provider=typed) == []
    other = tmp_path / "other"
    other.mkdir()
    assert _seam_failures(other, routine, provider=provider.format(test="DEBUG")) == [
        "new [provider] use: routine -> provider : Hint at src/athenaeum/routine.py:1"
    ]


def test_seam_baseline_lines_are_checked() -> None:
    baseline = parse_seam_baseline(
        "early -> provider : x\n[nowhere]\n[provider]\nb -> provider : x\n"
        "a -> provider : x\na -> provider : x\na -> provider\n"
    )
    name = "seam_contract_baseline.txt"
    expected = "expected `importer -> target : name` under one of [storage], [access], [provider]"
    assert baseline.errors == [
        f"{name}:1: {expected}: 'early -> provider : x'",
        f"{name}:2: unknown section [nowhere]",
        f"{name}:6: listed twice: a -> provider : x",
        f"{name}:7: {expected}: 'a -> provider'",
        f"{name}: [provider] is not sorted",
    ]


def _private_failures(tmp_path: Path, routine: str, baseline: str = "") -> list[str]:
    files = {"models.py": "", "recall_mod.py": "", "routine.py": routine, "sibling.py": ""}
    tier_map = parse_tier_map(_SYNTHETIC_MAP + "sibling 6 routines\n")
    assert tier_map.errors == []
    return evaluate_private_names(_tree(tmp_path, files), tier_map, baseline)


def test_a_new_private_name_from_another_tier_is_reported(tmp_path: Path) -> None:
    routine = """\
from athenaeum import recall_mod
from athenaeum.models import _clean, public


def go():
    from athenaeum.models import _clean

    return recall_mod._rank, recall_mod.rank
"""
    at = "at src/athenaeum/routine.py"
    assert _private_failures(tmp_path, routine) == [
        "new private name use: routine (tier 6 routines) -> models (tier 0 foundation) "
        f": _clean {at}:2, src/athenaeum/routine.py:6",
        "new private name use: routine (tier 6 routines) -> recall_mod (tier 5 recall) "
        f": _rank {at}:8",
    ]


def test_a_listed_private_name_passes_and_a_stale_line_fails(tmp_path: Path) -> None:
    baseline = "routine -> models : _clean\nroutine -> models : _gone\n"
    assert _private_failures(tmp_path, "from athenaeum.models import _clean\n", baseline) == [
        "stale baseline line: routine -> models : _gone"
    ]


def test_same_tier_private_names_and_dunder_names_are_not_reported(tmp_path: Path) -> None:
    routine = "from athenaeum.models import __doc__\nfrom athenaeum.sibling import _near\n"
    assert _private_failures(tmp_path, routine) == []


def test_private_baseline_lines_are_checked() -> None:
    entries, errors = parse_private_baseline(
        "# a comment\nb -> models : _x\na -> models : _x\na -> models : _x\na -> models\n"
    )
    name = "private_import_baseline.txt"
    assert entries == {("a", "models", "_x"), ("b", "models", "_x")}
    assert errors == [
        f"{name}:4: listed twice: a -> models : _x",
        f"{name}:5: expected `importer -> target : name`: 'a -> models'",
        f"{name}: lines are not sorted",
    ]


# --- Specific edges, kept from tests/test_layer_boundary.py ---------------


def test_rules_does_not_import_intake_audit() -> None:
    """The literal edge an athenaeum#1133 review injected (``rules`` ->
    ``intake_audit``) to prove the acyclicity guard alone would not catch it."""
    assert "intake_audit" not in build_import_graph()["rules"]


# page_merge (athenaeum#2773) is a pure function: no git helper, store, provider
# or file access. It may parse a page and read the type spec (models) and use the
# shared section helpers (page_text).
PAGE_MERGE_ALLOWED_ATHENAEUM = frozenset({"models", "page_text"})
PAGE_MERGE_FORBIDDEN_STDLIB = frozenset(
    {"subprocess", "os", "pathlib", "shutil", "tempfile", "io", "socket", "urllib", "http"}
)


def _page_merge_import_violations(athenaeum: set[str], stdlib: set[str]) -> list[str]:
    bad = [f"athenaeum.{m}" for m in sorted(athenaeum - PAGE_MERGE_ALLOWED_ATHENAEUM)]
    bad += sorted(stdlib & PAGE_MERGE_FORBIDDEN_STDLIB)
    return bad


def _stdlib_top_level_imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


def test_page_merge_imports_no_git_store_provider_or_file_module() -> None:
    athenaeum_imports = build_import_graph()["page_merge"]
    stdlib_imports = _stdlib_top_level_imports(SRC / "page_merge.py")
    assert _page_merge_import_violations(athenaeum_imports, stdlib_imports) == [], (
        f"page_merge imports {sorted(athenaeum_imports)} / {sorted(stdlib_imports)}; "
        f"only {sorted(PAGE_MERGE_ALLOWED_ATHENAEUM)} may be imported and no file or process module"
    )


def test_page_merge_import_check_flags_a_git_store_or_file_import() -> None:
    """Positive control: the check above fails on the imports it exists to stop."""
    assert _page_merge_import_violations({"models", "storage"}, set()) == ["athenaeum.storage"]
    assert _page_merge_import_violations({"provider"}, {"subprocess"}) == [
        "athenaeum.provider",
        "subprocess",
    ]
    assert _page_merge_import_violations({"runlock"}, {"pathlib"}) == [
        "athenaeum.runlock",
        "pathlib",
    ]
