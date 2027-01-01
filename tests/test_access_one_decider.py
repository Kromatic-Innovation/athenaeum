# SPDX-License-Identifier: Apache-2.0
"""One decider: no authorization decision outside ``src/athenaeum/access/`` (athenaeum#3305).

The access epic puts every "may this caller do this?" in one place, the
:mod:`athenaeum.access` package. This file is the lint that keeps it there. It reads the
source of ``src/athenaeum/**/*.py`` with :mod:`ast` (so comments and strings never
count), runs offline and has no baseline file and no allow-list of current hits: the
expected result of every scan is empty.

The lint
========

``test_no_authorization_vocabulary_outside_access``
    The five old decision names, :data:`BANNED_NAMES`, may not appear outside
    ``access/`` as an ``ast.Name``, an ``ast.Attribute`` attribute, an argument, a keyword
    argument, an import (name or alias), a function or class definition, an exception
    handler name or a ``global``/``nonlocal`` name. A string that merely contains one
    (a docstring, a log message) is not a use.

``test_only_access_source_writes_athenaeum_source``
    "Writes" means: puts the label key on a mapping or in a note. Precisely, in any module
    other than ``access/source.py``: an assignment, augmented assignment or ``del`` of a
    subscript keyed ``"athenaeum_source"`` (or ``LABEL_KEY``); an assignment to an attribute
    called ``athenaeum_source``; ``.setdefault`` / ``.pop`` / ``.__setitem__`` with that key
    as the first argument; ``.update`` with a dict holding that key or with the keyword;
    any call with the keyword ``athenaeum_source=``; a dict display (``{"athenaeum_source":
    ...}``, with or without ``**`` merges) holding that key; a string literal that opens a
    ``athenaeum_source:`` line. A *read* (``.get("athenaeum_source")``, a ``Load`` subscript)
    is not a write: ranking a claim by its label needs to read it. Code that has a label
    and needs a mapping that carries it calls ``access.source.with_label``.

``test_filing_context_is_called_only_from_file_note``
    Outside ``access/``, the name ``filing_context`` may appear (called, imported or
    passed) only inside ``athenaeum.routing.file_note``.

``test_system_callers_are_constructed_only_in_tiers_7_and_8``
    A system caller is built by ``Caller.system(...)`` / ``RequestContext.system(...)`` or by
    one of the entry-point builders ``access.context.{system, cli, hook, hand_edit,
    scheduled}``. A call is recognised when its name resolves, through the module's own
    imports (relative ones too), to an ``athenaeum.`` name -- the same rule as ``R8`` of
    ``tests/storage_wave/test_storage_boundary.py``. A module may make such a call only
    when its tier in ``tests/fixtures/tier_map.txt`` is 7 (orchestration) or 8 (surfaces).
    Known limit: a use inside the module that *defines* the class is not an import and is
    not seen, so ``request_context.internal_listing`` (which runs a non-value listing as the
    system caller ``cli`` for ``pii``, ``decisions`` and ``identity_resolution``) is outside
    this scan.

``test_every_act_and_operation_reaches_the_decider``
    The "every registered act and content-dependent operation calls ``access.decide``"
    rule, made concrete in four parts (see the tests below):

    1. *The verdict functions reach ``decide``.* Within the access package, the
       authorizer methods ``check`` (a content operation), ``check_act`` and
       ``check_recorded`` (an act) and the act gates ``acts.authorize``,
       ``acts.authorize_recorded`` and ``acts.edit_permitted`` each reach
       :func:`athenaeum.access.decision.decide` through the package's call graph
       (calls by bare name, ``self.<method>`` calls and the three authorizer methods
       by attribute). "Reach" means some path, because ``check`` on a single-user
       install deliberately answers from today's checks (:class:`DefaultAuthorizer`) and
       never builds a decision context.
    2. *Every registered act is gated where it is performed.* For each name in
       ``access.acts.ACTS`` there is a call, anywhere in ``src/athenaeum``, to a function
       that reaches one of the gates (the closure of ``authorize``, ``authorize_recorded``,
       ``edit_permitted``, ``check_act`` and ``check_recorded`` over the whole source tree) with
       the act's name as a positional string argument; an act that has no name at its call
       site (``access break-glass``) is instead gated by a gate call that passes
       ``Right.<ITS RIGHT>``.
    3. *Every storage operation resolves to a right.* Each operation the storage layer
       can ask its authorizer about (``storage.authz.OPERATIONS``) is a key of
       ``access.authorization.OP_RIGHTS``, and every literal operation passed to the
       facade's ``_gate`` is one too. An unknown operation would be refused, never
       allowed, but the refusal would be a bug in a content path.
    4. *Every content method of the facade is gated.* Each public method of
       ``StorageFacade`` reaches ``_gate``, ``_view_gate``, ``_gate_repository`` or an
       ``_authorizer.check`` call (``self.<m>`` and bare-name call graph inside
       ``storage/facade.py``), unless it is one of :data:`FACADE_NON_CONTENT_METHODS`:
       the methods that return a handle, a path, a flag or a registry and read or write
       no content (a handle's own methods are gated per call).
       The exemption list is deliberately the other way round from an allow-list of
       hits: a *new* method is checked by default and is exempt only by a reviewed
       edit of this file.

Each check also has a self-test proving it catches a synthetic violation, so a
parser change that made a scan match nothing would fail here rather than pass quietly.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "athenaeum"
TIER_MAP = REPO / "tests" / "fixtures" / "tier_map.txt"

#: The five decision names that live only in ``access/``.
BANNED_NAMES = frozenset(
    {
        "caller_audience",
        "is_page_authorized",
        "OWNER_ONLY_ACCESS_LEVELS",
        "held_identity_rights",
        "resolve_writer_identity_enforced",
    }
)

LABEL_KEYS = frozenset({"athenaeum_source"})
LABEL_NAMES = frozenset({"LABEL_KEY", "_LABEL_KEY"})
LABEL_LINE = re.compile(r"""\A\s*["']?athenaeum_source["']?\s*:""")

#: ``StorageFacade`` public methods that read or write no content: they return a handle
#: (``history``, ``sync``, ``repository``, ``content_reader``, ``directory`` -- each call on
#: the handle passes the authorizer), a path or flag, or a registry.
FACADE_NON_CONTENT_METHODS = frozenset(
    {
        "capabilities",
        "content_reader",
        "created_root_dirs",
        "directory",
        "has_history",
        "history",
        "init_result",
        "legacy",
        "location_for",
        "locations",
        "policy",
        "ref_for_path",
        "register_cache_invalidator",
        "register_index",
        "release_all_leases",
        "repository",
        "sync",
        "sync_locations",
    }
)

#: ``StorageFacade`` methods that move content through a directory view, which asks this
#: store's authorizer where this scan of the source cannot see it. Each is proved by a
#: deny-all test in ``tests/storage/test_authorization_point.py`` (athenaeum#3353).
FACADE_VIEW_GATED_METHODS = frozenset({"migrate_legacy_ledger"})

SYSTEM_BUILDERS = frozenset({"system", "cli", "hook", "hand_edit", "scheduled"})

#: ``(relative path, source text)``.
Files = list[tuple[str, str]]
#: ``(relative path, line, what)``.
Hit = tuple[str, int, str]


# ---------------------------------------------------------------------------
# reading the tree
# ---------------------------------------------------------------------------


def source_files() -> Files:
    return [
        (path.relative_to(SRC).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(SRC.rglob("*.py"))
    ]


@lru_cache(maxsize=1)
def _cached_files() -> tuple[tuple[str, str], ...]:
    return tuple(source_files())


def files() -> Files:
    return list(_cached_files())


def module_name(relpath: str) -> str:
    """The dotted name ``tier_map.txt`` uses: ``storage/facade.py`` is ``storage.facade``."""
    parts = relpath.removesuffix(".py").split("/")
    if parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts)


def in_access(relpath: str) -> bool:
    return relpath.startswith("access/")


def outside_access(all_files: Files) -> Files:
    return [(rel, text) for rel, text in all_files if not in_access(rel)]


@lru_cache(maxsize=1)
def tier_map() -> dict[str, int]:
    tiers: dict[str, int] = {}
    for line in TIER_MAP.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, tier, _group = line.split()
            tiers[name] = int(tier)
    return tiers


def fmt(hits: Iterable[Hit]) -> str:
    return "\n".join(f"  src/athenaeum/{rel}:{line}: {what}" for rel, line, what in sorted(hits))


# ---------------------------------------------------------------------------
# check 1: the banned vocabulary
# ---------------------------------------------------------------------------


def banned_uses(relpath: str, text: str, banned: frozenset[str] = BANNED_NAMES) -> list[Hit]:
    hits: list[Hit] = []
    for node in ast.walk(ast.parse(text)):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, ast.keyword):
            names = [node.arg] if node.arg else []
        elif isinstance(node, ast.alias):
            names = [node.name.split(".")[-1]] + ([node.asname] if node.asname else [])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.ExceptHandler):
            names = [node.name] if node.name else []
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names = list(node.names)
        for name in names:
            if name in banned:
                hits.append((relpath, getattr(node, "lineno", 0), name))
    return hits


def scan_banned(all_files: Files) -> list[Hit]:
    return [hit for rel, text in outside_access(all_files) for hit in banned_uses(rel, text)]


def test_no_authorization_vocabulary_outside_access() -> None:
    hits = scan_banned(files())
    assert not hits, (
        "authorization vocabulary used outside src/athenaeum/access/ -- ask the access "
        "package (athenaeum.access) instead:\n" + fmt(hits)
    )


@pytest.mark.parametrize("name", sorted(BANNED_NAMES))
@pytest.mark.parametrize(
    "template",
    [
        "x = {n}",
        "obj.{n}(1)",
        "def {n}(): pass",
        "class {n}: pass",
        "def f({n}): pass",
        "f({n}=1)",
        "from athenaeum.access import {n}",
        "from athenaeum.access import other as {n}",
        "import {n}",
        "try:\n    pass\nexcept Exception as {n}:\n    pass",
        "def f():\n    global {n}",
    ],
)
def test_the_ban_catches_each_shape(name: str, template: str) -> None:
    hits = banned_uses("surface.py", template.format(n=name))
    assert [h[2] for h in hits] and {h[2] for h in hits} == {name}


def test_the_ban_ignores_strings_and_comments_and_access() -> None:
    text = '"""caller_audience"""\n# is_page_authorized\nx = "held_identity_rights"\n'
    assert banned_uses("surface.py", text) == []
    assert scan_banned([("access/predicate.py", "def held_identity_rights(): pass\n")]) == []


# ---------------------------------------------------------------------------
# check 2: only access/source.py writes athenaeum_source
# ---------------------------------------------------------------------------


def _is_label_key(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant):
        return node.value in LABEL_KEYS
    if isinstance(node, ast.Name):
        return node.id in LABEL_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in LABEL_NAMES
    return False


def _dict_has_label_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Dict) and any(_is_label_key(k) for k in node.keys if k is not None)


def label_writes(relpath: str, text: str) -> list[Hit]:
    hits: list[Hit] = []
    for node in ast.walk(ast.parse(text)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if _is_label_key(node.slice):
                hits.append((relpath, line, "subscript assignment or deletion"))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.attr in LABEL_KEYS:
                hits.append((relpath, line, "attribute assignment"))
        elif isinstance(node, ast.Dict):
            if _dict_has_label_key(node):
                hits.append((relpath, line, "dict display carrying the key"))
        elif isinstance(node, ast.Call):
            func = node.func
            attr = func.attr if isinstance(func, ast.Attribute) else None
            if attr in {"setdefault", "pop", "__setitem__"} and node.args:
                if _is_label_key(node.args[0]):
                    hits.append((relpath, line, f".{attr}() with the key"))
            if attr == "update" and any(_dict_has_label_key(a) for a in node.args):
                hits.append((relpath, line, ".update() with the key"))
            if any(kw.arg in LABEL_KEYS for kw in node.keywords):
                hits.append((relpath, line, "keyword argument athenaeum_source="))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if LABEL_LINE.match(node.value):
                hits.append((relpath, line, "string that opens an athenaeum_source: line"))
    return hits


def scan_label_writes(all_files: Files) -> list[Hit]:
    return [
        hit
        for rel, text in all_files
        if rel != "access/source.py"
        for hit in label_writes(rel, text)
    ]


def test_only_access_source_writes_athenaeum_source() -> None:
    hits = scan_label_writes(files())
    assert not hits, (
        "athenaeum_source written outside src/athenaeum/access/source.py -- only the "
        "engine's stamper writes the label (use access.source.with_label to carry one):\n"
        + fmt(hits)
    )


@pytest.mark.parametrize(
    "snippet",
    [
        'meta["athenaeum_source"] = x',
        'meta["athenaeum_source"] += x',
        'del meta["athenaeum_source"]',
        "meta[LABEL_KEY] = x",
        "obj.athenaeum_source = x",
        'meta.setdefault("athenaeum_source", x)',
        'meta.pop("athenaeum_source", None)',
        'meta.update({"athenaeum_source": x})',
        "meta.update(athenaeum_source=x)",
        "make(athenaeum_source=x)",
        'record = {"source": s, "athenaeum_source": x}',
        'record = {**old, "athenaeum_source": x}',
        'line = "athenaeum_source:\\n  v: 1\\n"',
    ],
)
def test_the_label_write_scan_catches_each_shape(snippet: str) -> None:
    assert label_writes("surface.py", snippet)


@pytest.mark.parametrize(
    "snippet",
    [
        'x = meta.get("athenaeum_source")',
        'x = meta["athenaeum_source"]',
        'if "athenaeum_source" in meta: pass',
        'msg = "the note\'s own athenaeum_source: was dropped"',
        "x = access.source.with_label(rec, label)",
    ],
)
def test_the_label_write_scan_lets_reads_through(snippet: str) -> None:
    assert label_writes("surface.py", snippet) == []


def test_the_label_write_scan_skips_only_access_source() -> None:
    bad = 'm["athenaeum_source"] = 1\n'
    assert scan_label_writes([("access/source.py", bad)]) == []
    assert scan_label_writes([("access/other.py", bad)])
    assert scan_label_writes([("corrections.py", bad)])


# ---------------------------------------------------------------------------
# check 3: filing_context only from file_note
# ---------------------------------------------------------------------------


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """``id(node) -> innermost enclosing function name`` for every node under *tree*."""
    out: dict[int, str] = {}

    def visit(node: ast.AST, current: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            current = node.name
        out[id(node)] = current
        for child in ast.iter_child_nodes(node):
            visit(child, current)

    visit(tree, "<module>")
    return out


def filing_context_uses(relpath: str, text: str) -> list[Hit]:
    tree = ast.parse(text)
    where = _enclosing_functions(tree)
    allowed = module_name(relpath) == "routing"
    hits: list[Hit] = []
    for node in ast.walk(tree):
        used = (
            (isinstance(node, ast.Name) and node.id == "filing_context")
            or (isinstance(node, ast.Attribute) and node.attr == "filing_context")
            or (isinstance(node, ast.alias) and node.name.split(".")[-1] == "filing_context")
        )
        if used and not (allowed and where.get(id(node)) == "file_note"):
            hits.append((relpath, getattr(node, "lineno", 0), "filing_context"))
    return hits


def scan_filing_context(all_files: Files) -> list[Hit]:
    return [
        hit for rel, text in outside_access(all_files) for hit in filing_context_uses(rel, text)
    ]


def test_filing_context_is_called_only_from_file_note() -> None:
    hits = scan_filing_context(files())
    assert not hits, (
        "filing_context used outside athenaeum.routing.file_note (it is the only routine "
        "allowed to read what a submitter holds in the target store):\n" + fmt(hits)
    )


def test_file_note_really_calls_filing_context() -> None:
    """Guards the scan against matching nothing: the one allowed call site exists."""
    text = dict(files())["routing.py"]
    tree = ast.parse(text)
    where = _enclosing_functions(tree)
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "filing_context"
    ]
    assert [where[id(n)] for n in calls] == ["file_note"]


def test_the_filing_context_scan_catches_a_violation() -> None:
    other = "def f(access, r):\n    return access.filing_context(r, 'n', policy=None)\n"
    assert scan_filing_context([("surface.py", other)])
    assert scan_filing_context([("routing.py", other)])  # routing, but not file_note
    ok = "def file_note(access, r):\n    return access.filing_context(r, 'n', policy=None)\n"
    assert scan_filing_context([("routing.py", ok)]) == []
    assert scan_filing_context([("surface.py", ok)])  # file_note elsewhere does not count
    assert scan_filing_context([("access/filing.py", other)]) == []
    imported = "from athenaeum.access import filing_context\n"
    assert scan_filing_context([("surface.py", imported)])


# ---------------------------------------------------------------------------
# check 4: system callers only in tiers 7 and 8
# ---------------------------------------------------------------------------


def _import_aliases(tree: ast.AST, relpath: str) -> dict[str, str]:
    """Local name -> dotted target, for the imports of one module (relative ones resolved)."""
    package = module_name(relpath).split(".")
    if not relpath.endswith("__init__.py"):
        package = package[:-1]
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    aliases[head] = head
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                prefix = ".".join(["athenaeum", *base, *([node.module] if node.module else [])])
            else:
                prefix = node.module or ""
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{prefix}.{alias.name}"
    return aliases


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    head = aliases.get(node.id, node.id)
    return ".".join([head, *reversed(parts)])


def is_system_builder(dotted: str) -> bool:
    parts = dotted.split(".")
    if parts[0] != "athenaeum":
        return False
    if len(parts) >= 2 and parts[-1] == "system" and parts[-2] in {"Caller", "RequestContext"}:
        return True
    return (
        len(parts) >= 3
        and parts[-1] in SYSTEM_BUILDERS
        and parts[-2] == "context"
        and parts[-3] == "access"
    )


def system_caller_builds(relpath: str, text: str, tiers: dict[str, int] | None = None) -> list[Hit]:
    tiers = tier_map() if tiers is None else tiers
    tier = tiers.get(module_name(relpath))
    if tier in (7, 8):
        return []
    tree = ast.parse(text)
    aliases = _import_aliases(tree, relpath)
    hits: list[Hit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            dotted = _dotted(node.func, aliases)
            if dotted is not None and is_system_builder(dotted):
                hits.append((relpath, node.lineno, f"{dotted}() in a tier {tier} module"))
    return hits


def scan_system_callers(all_files: Files) -> list[Hit]:
    return [hit for rel, text in all_files for hit in system_caller_builds(rel, text)]


def test_system_callers_are_constructed_only_in_tiers_7_and_8() -> None:
    hits = scan_system_callers(files())
    assert not hits, (
        "a system caller is built outside tiers 7 and 8 (orchestration and surfaces); "
        "only an entry point starts work as a system caller:\n" + fmt(hits)
    )


def test_the_known_system_caller_sites_are_seen_by_the_scan() -> None:
    """Guards the scan against matching nothing: the real sites are found, then excused by tier."""
    seen: dict[str, int] = {}
    for rel, text in files():
        tree = ast.parse(text)
        aliases = _import_aliases(tree, rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                dotted = _dotted(node.func, aliases)
                if dotted is not None and is_system_builder(dotted):
                    seen[module_name(rel)] = seen.get(module_name(rel), 0) + 1
    for module in ("librarian", "claude_code_lifecycle", "cli"):
        assert module in seen, module
    assert {tier_map()[m] for m in seen if not m.startswith("access")} <= {7, 8}


@pytest.mark.parametrize(
    "snippet",
    [
        "from athenaeum.request_context import RequestContext\nRequestContext.system('x')",
        "from athenaeum.storage import Caller\nCaller.system('x')",
        "from athenaeum import storage as _storage\n_storage.Caller.system('x')",
        "from athenaeum import access\naccess.context.cli()",
        "from athenaeum import access as _a\n_a.context.system('x', c)",
        "from athenaeum.access import context\ncontext.hook()",
        "from athenaeum.access import context as c\nc.scheduled()",
        "from .access import context\ncontext.hand_edit()",
    ],
)
def test_the_system_caller_scan_catches_each_shape(snippet: str) -> None:
    tiers = {"surface": 6, "access.thing": 3}
    assert system_caller_builds("surface.py", snippet, tiers)
    assert system_caller_builds("surface.py", snippet, {**tiers, "surface": 7}) == []
    assert system_caller_builds("surface.py", snippet, {**tiers, "surface": 8}) == []


def test_a_use_in_the_defining_module_is_outside_the_scan() -> None:
    """The documented limit: a local, un-imported ``RequestContext.system`` is not seen."""
    snippet = "def f():\n    return RequestContext.system('cli')\n"
    assert system_caller_builds("request_context.py", snippet, {"request_context": 0}) == []


#: The one sanctioned way a module below tier 7 runs as the owner: the tier-0
#: ``request_context.internal_listing()`` block (the athenaeum#3486 disposition: an
#: internal existence or redaction listing, never a value read). The scan above
#: cannot see the ``RequestContext.system`` call inside the defining module, so these
#: two tests close that gap instead: the defining module builds a system caller in
#: ``internal_listing`` and nowhere else, and only the modules named here call it. A
#: new caller is an authorization decision outside the access package and must be
#: argued for in review, not added silently.
#: ``enumeration`` refreshes the index that all callers share: refreshed as a caller who
#: may not read a location, it would lose that location's pages. ``queue_access`` lists
#: file names to learn which location a page is in. Neither returns anything it read
#: that way; the pages and items themselves are read and filtered as the caller.
INTERNAL_LISTING_CALLERS = frozenset(
    # decision_answers: the queue as a remote caller is shown it, to compare the id and the
    # fingerprint an answer names. No value comes out: every one is a marker there.
    {"pii", "identity_resolution", "decisions", "decision_answers", "enumeration", "queue_access"}
)


def _system_calls_by_function(text: str) -> list[tuple[str, int]]:
    """``(enclosing function, line)`` for each ``<x>.system(...)`` call in *text*."""
    tree = ast.parse(text)
    enclosing = _enclosing_functions(tree)
    return [
        (enclosing.get(id(node), "<module>"), node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "system"
    ]


def internal_listing_uses(relpath: str, text: str) -> list[Hit]:
    """Each reference to ``internal_listing`` in *relpath*, outside its defining module."""
    if module_name(relpath) == "request_context":
        return []
    tree = ast.parse(text)
    hits: list[Hit] = []
    for node in ast.walk(tree):
        named = (
            (isinstance(node, ast.Name) and node.id == "internal_listing")
            or (isinstance(node, ast.Attribute) and node.attr == "internal_listing")
            or (
                isinstance(node, ast.ImportFrom)
                and any(a.name == "internal_listing" for a in node.names)
            )
        )
        if named:
            hits.append((relpath, node.lineno, "internal_listing"))
    return hits


def test_the_defining_module_builds_a_system_caller_only_in_internal_listing() -> None:
    text = (SRC / "request_context.py").read_text(encoding="utf-8")
    calls = _system_calls_by_function(text)
    assert calls, "request_context.internal_listing no longer builds a system caller"
    stray = [(fn, line) for fn, line in calls if fn != "internal_listing"]
    assert not stray, "request_context.py builds a system caller outside internal_listing: " + repr(
        stray
    )


def test_internal_listing_is_called_only_from_the_named_modules() -> None:
    hits = [hit for rel, text in files() for hit in internal_listing_uses(rel, text)]
    callers = {module_name(rel) for rel, _line, _what in hits}
    stray = [hit for hit in hits if module_name(hit[0]) not in INTERNAL_LISTING_CALLERS]
    assert not stray, (
        "request_context.internal_listing runs work as the owner; a new caller is an "
        "authorization decision outside the access package:\n" + fmt(stray)
    )
    assert callers == INTERNAL_LISTING_CALLERS, (
        f"named callers that no longer call internal_listing: "
        f"{sorted(INTERNAL_LISTING_CALLERS - callers)}; shrink the list"
    )


def test_the_internal_listing_scan_catches_a_new_caller() -> None:
    snippet = (
        "from athenaeum.request_context import internal_listing\n"
        "with internal_listing():\n    pass\n"
    )
    assert len(internal_listing_uses("search.py", snippet)) == 2
    assert internal_listing_uses("request_context.py", snippet) == []


def test_the_system_caller_scan_ignores_other_calls() -> None:
    snippet = (
        "import platform\nplatform.system()\nx.system('y')\n"
        "from athenaeum import access\naccess.context.stdio(None)\n"
    )
    assert system_caller_builds("surface.py", snippet, {"surface": 6}) == []


# ---------------------------------------------------------------------------
# check 5: every act and content operation reaches the decider
# ---------------------------------------------------------------------------


def _callee_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _function_bodies(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def reaching(
    trees: Iterable[ast.AST],
    seeds: Iterable[str],
    *,
    attr_edges: frozenset[str] | None = None,
    self_only: bool = False,
) -> set[str]:
    """Names of the functions under *trees* that reach a function named in *seeds*.

    Edges: a bare-name call ``f()``, a ``self.f()`` call, a reference ``self.f`` passed as a value,
    and (with *attr_edges*) an attribute call ``<anything>.f()`` for ``f`` in *attr_edges*.
    With *self_only* the attribute edges are exactly ``self.<m>`` and *attr_edges*.
    """
    graph: dict[str, set[str]] = {}
    for tree in trees:
        for fn in _function_bodies(tree):
            edges = graph.setdefault(fn.name, set())
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name):
                        edges.add(func.id)
                    elif isinstance(func, ast.Attribute):
                        on_self = isinstance(func.value, ast.Name) and func.value.id in {
                            "self",
                            "cls",
                        }
                        if on_self or (attr_edges is not None and func.attr in attr_edges):
                            edges.add(func.attr)
                        elif not self_only and attr_edges is None:
                            edges.add(func.attr)
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    edges.add(node.attr)
    reached = set(seeds)
    changed = True
    while changed:
        changed = False
        for name, edges in graph.items():
            if name not in reached and edges & reached:
                reached.add(name)
                changed = True
    return reached


def _access_trees(all_files: Files) -> list[ast.AST]:
    return [ast.parse(text) for rel, text in all_files if in_access(rel)]


ACT_VERDICT_FUNCTIONS = (
    "check",
    "check_act",
    "check_recorded",
    "authorize",
    "authorize_recorded",
    "edit_permitted",
)


def functions_missing_the_decider(all_files: Files) -> list[str]:
    """The verdict functions of the access package that do not reach ``decide``."""
    reached = reaching(
        _access_trees(all_files),
        {"decide"},
        attr_edges=frozenset({"check_act", "check_recorded", "check"}),
    )
    return [name for name in ACT_VERDICT_FUNCTIONS if name not in reached]


def test_the_verdict_functions_reach_decide() -> None:
    missing = functions_missing_the_decider(files())
    assert not missing, f"access verdict functions that never reach access.decide: {missing}"


def test_decide_is_defined_where_the_scan_looks() -> None:
    defs = {
        fn.name
        for rel, text in files()
        if rel == "access/decision.py"
        for fn in _function_bodies(ast.parse(text))
    }
    assert "decide" in defs


def test_the_decider_scan_catches_a_verdict_that_skips_decide() -> None:
    ok = (
        "def decide(c, r, x): ...\n"
        "class A:\n"
        "    def _v(self): return decide(1, 2, 3)\n"
        "    def check(self): return self._v()\n"
        "    def check_act(self): return self._v()\n"
        "    def check_recorded(self): return self._v()\n"
        "def authorize(): return A().check_act()\n"
        "def authorize_recorded(): return A().check_recorded()\n"
        "def edit_permitted(): return authorize_recorded()\n"
    )
    assert functions_missing_the_decider([("access/x.py", ok)]) == []
    bad = ok.replace("def check_act(self): return self._v()", "def check_act(self): return True")
    assert functions_missing_the_decider([("access/x.py", bad)]) == ["check_act", "authorize"]


def acts_without_a_gate(all_files: Files, acts: dict[str, str]) -> list[str]:
    """Registered acts (name -> right member name) with no gated call site."""
    trees = [ast.parse(text) for _, text in all_files]
    seeds = {"authorize", "authorize_recorded", "edit_permitted", "check_act", "check_recorded"}
    gates = reaching(trees, seeds)
    named: set[str] = set()
    righted: set[str] = set()
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = _callee_name(node)
            if callee not in gates:
                continue
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    named.add(arg.value)
                if (
                    isinstance(arg, ast.Attribute)
                    and isinstance(arg.value, ast.Name)
                    and arg.value.id == "Right"
                    and callee in seeds
                ):
                    righted.add(arg.attr)
    return sorted(act for act, right in acts.items() if act not in named and right not in righted)


def _registered_acts() -> dict[str, str]:
    from athenaeum.access.acts import ACTS

    return {name: act.right.name for name, act in ACTS.items()}


def test_every_registered_act_is_gated_where_it_is_performed() -> None:
    acts = _registered_acts()
    assert len(acts) >= 11, acts  # guards against the registry reading as empty
    missing = acts_without_a_gate(files(), acts)
    assert not missing, (
        "registered acts that no surface gates (no call to authorize / authorize_recorded / "
        "edit_permitted / check_act / check_recorded, or to a function that reaches one, "
        f"names them): {missing}"
    )


def test_the_act_gate_scan_catches_an_ungated_act() -> None:
    gate = "def authorize(name, caller): return 1\n"
    surface = "def go(access):\n    return access.acts.authorize('do_thing', ctx)\n"
    assert (
        acts_without_a_gate([("access/acts.py", gate), ("s.py", surface)], {"do_thing": "APPROVE"})
        == []
    )
    assert acts_without_a_gate([("access/acts.py", gate)], {"do_thing": "APPROVE"}) == ["do_thing"]
    wrapped = (
        "def _act_refusal(tool):\n    return access.acts.authorize(tool, c)\n"
        "def handler():\n    return _act_refusal('do_thing')\n"
    )
    assert (
        acts_without_a_gate([("access/acts.py", gate), ("s.py", wrapped)], {"do_thing": "APPROVE"})
        == []
    )
    # a call to something that is not a gate does not count, whatever it is passed
    other = "def handler():\n    return log('do_thing')\n"
    assert acts_without_a_gate(
        [("access/acts.py", gate), ("s.py", other)], {"do_thing": "APPROVE"}
    ) == ["do_thing"]
    # an act with no name at its call site is gated by its Right
    by_right = "def go(a):\n    return a.check_act(c, Right.BREAK_GLASS, 's')\n"
    assert acts_without_a_gate([("s.py", by_right)], {"access break-glass": "BREAK_GLASS"}) == []
    assert acts_without_a_gate([("s.py", by_right)], {"access break-glass": "APPROVE"}) == [
        "access break-glass"
    ]


def test_every_storage_operation_resolves_to_a_right() -> None:
    from athenaeum.access.authorization import OP_RIGHTS
    from athenaeum.storage.authz import OPERATIONS

    assert not set(OPERATIONS) - set(OP_RIGHTS), sorted(set(OPERATIONS) - set(OP_RIGHTS))
    facade_text = dict(files())["storage/facade.py"]
    ops = literal_gate_operations(facade_text)
    assert ops, "no operation found at the facade's gate calls"
    assert not ops - set(OP_RIGHTS), sorted(ops - set(OP_RIGHTS))


def literal_gate_operations(text: str) -> set[str]:
    """String operations passed to the facade's gate calls (``_gate``, ``_view_gate``)."""
    ops: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Call):
            continue
        name = _callee_name(node)
        position = {"_gate": 1, "_view_gate": 0, "_gate_repository": 1}.get(name or "")
        if position is None or len(node.args) <= position:
            continue
        arg = node.args[position]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            ops.add(arg.value)
    return ops


def test_the_gate_operation_scan_reads_literals() -> None:
    text = (
        "class S:\n    def f(self, c):\n        self._gate(c, 'put', ['a'])\n"
        "        self._view_gate('read', 'a')\n"
    )
    assert literal_gate_operations(text) == {"put", "read"}


def ungated_facade_methods(text: str) -> list[str]:
    """Public ``StorageFacade`` methods that reach no gate and are not exempt."""
    tree = ast.parse(text)
    seeds = {"_gate", "_view_gate", "_gate_repository"}
    # `self._authorizer.check(...)` is the other direct gate.
    extra: set[str] = set()
    for fn in _function_bodies(tree):
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "check"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "_authorizer"
            ):
                extra.add(fn.name)
    reached = reaching([tree], seeds | extra, self_only=True)
    facade = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StorageFacade")
    return sorted(
        m.name
        for m in facade.body
        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not m.name.startswith("_")
        and m.name not in reached
        and m.name not in FACADE_NON_CONTENT_METHODS | FACADE_VIEW_GATED_METHODS
    )


def test_every_content_method_of_the_facade_is_gated() -> None:
    missing = ungated_facade_methods(dict(files())["storage/facade.py"])
    assert not missing, (
        "StorageFacade methods that reach no authorizer gate (_gate, _view_gate, "
        f"_gate_repository, _authorizer.check) and are not listed as non-content: {missing}"
    )


def test_the_non_content_exemptions_are_real_methods() -> None:
    tree = ast.parse(dict(files())["storage/facade.py"])
    facade = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StorageFacade")
    public = {
        m.name
        for m in facade.body
        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("_")
    }
    exempt = FACADE_NON_CONTENT_METHODS | FACADE_VIEW_GATED_METHODS
    assert exempt <= public, sorted(exempt - public)


def test_the_facade_scan_catches_an_ungated_content_method() -> None:
    text = (
        "class StorageFacade:\n"
        "    def _gate(self, c, op, locs): ...\n"
        "    def _helper(self, c): return self._gate(c, 'read', ['a'])\n"
        "    def read(self, ref): return self._helper(ref)\n"
        "    def delete(self, ref): return open(ref).read()\n"
        "    def locations(self): return []\n"
    )
    assert ungated_facade_methods(text) == ["delete"]
    direct = text.replace(
        "return open(ref).read()", "return self._authorizer.check(c, 'delete', 'a')"
    )
    assert ungated_facade_methods(direct) == []


# ---------------------------------------------------------------------------
# the single-user install behaves as before
# ---------------------------------------------------------------------------
#
# With no ``access:`` block the owner reads, writes and performs every registered act, and
# nothing is refused. The same install's other pins live in ``test_access_authorizer.py``
# (``test_a_single_user_install_answers_exactly_as_today``: the authorizer answers as the
# default authorizer does, for every caller, operation and location) and in
# ``test_access_acts.py`` (the single-user answer, ingestion and policy-edit tests); this one
# goes through the real entry-point context end to end, and adds the engine-written label.


@pytest.fixture
def single_user_kb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("KNOWLEDGE_RAW_PATH", "KNOWLEDGE_WIKI_PATH"):
        monkeypatch.delenv(var, raising=False)
    kb = tmp_path / "kb"
    (kb / "raw").mkdir(parents=True)
    (kb / "wiki").mkdir()
    return kb


def test_single_user_owner_reads_writes_and_performs_every_act(
    single_user_kb: Path, tmp_path: Path, open_test_store: Any
) -> None:
    from athenaeum import access
    from athenaeum.access.acts import ACTS
    from athenaeum.access.authorization import OP_RIGHTS
    from athenaeum.storage import load_config
    from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME

    config = load_config(single_user_kb)
    assert "access" not in config
    cli = access.context.cli()
    authorizer = access.authorizer(config, single_user_kb, cache_dir=tmp_path / "cache")
    assert authorizer.single_user
    for op in sorted(OP_RIGHTS):
        decision = authorizer.check(cli, op, DEFAULT_ADAPTER_NAME)
        assert decision.allowed, (op, decision)
    for name in ACTS:
        verdict = access.acts.authorize(
            name,
            cli,
            config=config,
            store=open_test_store(single_user_kb),
            cache_dir=tmp_path / "cache",
        )
        assert verdict.allowed, (name, verdict)


def test_single_user_raw_item_gets_the_engine_written_label(single_user_kb: Path) -> None:
    from athenaeum import access
    from athenaeum.models import parse_frontmatter
    from athenaeum.remember import remember_write
    from athenaeum.request_context import acting_as
    from athenaeum.storage.facade import open_store

    with acting_as(access.context.cli()), access.authorizing():
        store = open_store({"storage": {"history": "none"}}, single_user_kb, create=True)
        reply = remember_write(
            store,
            "A fact.\n",
            "s",
            sources={"_source": "user-stated:t", "_model": "m-1", "_on_behalf_of": "pat"},
            stamp_env_provenance=False,
        )
    saved = Path(reply.splitlines()[0].removeprefix("Saved to "))
    text = saved.read_text(encoding="utf-8")
    assert "A fact." in text  # the write went through: nothing was refused
    label = access.source.read_label(text)
    assert label is not None and label["v"] == access.source.LABEL_VERSION
    assert list(parse_frontmatter(text)[0])[-1] == "athenaeum_source"


def test_iter_helpers_cover_the_tree() -> None:
    """A smoke check that the scans see the whole tree, access included."""
    paths = {rel for rel, _ in files()}
    assert {"access/decision.py", "storage/facade.py", "routing.py", "mcp_server.py"} <= paths
    assert len(paths) > 150
