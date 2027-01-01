# SPDX-License-Identifier: Apache-2.0
"""No module outside the storage package picks a location for a write (athenaeum#3526).

Part one (off-corpus): erasure-class content goes where the storage seam
(:mod:`athenaeum.storage.off_corpus_route`) sends it. A writer that built the off-corpus
store, or appended to the off-corpus verdict shard, itself would be a second routing
decision. The scan is by call, not by prose.

Part two (every location):

The closing gate of the placement work. A writer of a contact value, a vault record or an
off-corpus record asks the store where it goes (``field_destination``,
``record_destination``, ``value_class_destination``, ``location_destination``) and writes
there; it does not resolve a location itself, and it does not loop over several
destinations because a route names exactly one.

Two source scans (AST, no import of the modules) over every ``src/athenaeum/**/*.py``
outside ``src/athenaeum/storage/``:

* the calls that choose a root: ``contacts_surface_root``, ``excluded_surface_root``,
  ``surface_root_for_class``, ``resolve_contacts_root``, ``off_corpus_root``,
  ``off_corpus_root_for``, ``target_root``, and a ``.resolve_root(...)`` method call on an
  adapter;
* the loops over destinations: any use of ``apply_to_targets``, a ``for`` or comprehension
  over a route decision's or a placement's ``.targets`` (directly, or through a local name
  assigned from it), over ``rule_target_names(...)``, and a slice of ``.targets``.

A remaining call may stay only in the explicit allowlists below, each entry naming
``module:function`` and why it is a READ. A write site is never listed there. A listed
entry that no longer matches any call fails the test, so the lists only shrink.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "athenaeum"

#: Calls that choose where something is kept or read. ``resolve_root`` is the adapter
#: method every one of the others ends in.
ROOT_CHOOSERS = frozenset(
    {
        "contacts_surface_root",
        "excluded_surface_root",
        "surface_root_for_class",
        "resolve_contacts_root",
        "off_corpus_root",
        "off_corpus_root_for",
        "target_root",
        "resolve_root",
    }
)

#: Receivers whose ``.targets`` is a route decision's or a placement's list of destinations
#: (other objects, such as a retire plan, also have a ``targets`` that is not one).
ROUTE_RECEIVERS = frozenset({"decision", "placement", "route", "item", "primary", "rule"})

Key = tuple[str, str, str]  # (path under src/athenaeum, function, name)

#: READ sites that still resolve a location. Each is keyed ``(path, function, name)``.
READ_ROOT_SITES: dict[Key, str] = {
    ("access/migrate.py", "plan_migration", "resolve_root"): (
        "reads each location's store declaration to plan an access migration"
    ),
    ("access/predicate.py", "can", "resolve_root"): (
        "reads a location's declaration to answer an access question"
    ),
    ("corrections.py", "_resolve_email_handle", "contacts_surface_root"): (
        "reads the contact records to resolve a handle"
    ),
    ("corrections.py", "SurfaceRecordIndexes.contacts", "contacts_surface_root"): (
        "builds the read index over the contacts surface"
    ),
    ("doctor.py", "check_multi_target_divergence.records_of", "target_root"): (
        "lists the records a location holds, to report a divergence"
    ),
    ("erasure.py", "_refuse_key_beside_the_ledger", "resolve_root"): (
        "compares every location root with the erasure key's path to refuse a key inside one"
    ),
    ("librarian.py", "_run_pipeline", "resolve_root"): (
        "lists location roots to read the rights each store declares at run start"
    ),
    ("off_corpus.py", "build_off_corpus_index", "off_corpus_root"): (
        "reads the off-corpus tree to index it; the address is the one the store gives"
    ),
    ("off_corpus.py", "off_corpus_root", "off_corpus_root_for"): (
        "the read wrapper that readers call; it answers from the store and issues nothing a "
        "write accepts"
    ),
    ("off_corpus.py", "query_off_corpus", "off_corpus_root"): "reads the off-corpus tree to search",
    ("off_corpus.py", "erase_off_corpus_record", "off_corpus_root"): (
        "checks the root is outside the corpus and builds the undo-copy path; the delete "
        "itself goes through the store's own handle for the off-corpus location"
    ),
    ("pii.py", "contacts_surface_root", "excluded_surface_root"): (
        "the read wrapper that readers call; it answers from the store and issues nothing a "
        "write accepts"
    ),
    ("pii.py", "_apply_retention_action", "target_root"): (
        "tests whether a named location is inside a git working tree, to narrow a placement"
    ),
    ("pii_verdicts.py", "_iter_off_corpus_pii_entries", "off_corpus_root"): (
        "reads the off-corpus verdict entries"
    ),
    ("retire_targets.py", "_surface_of", "resolve_root"): (
        "plan time scan: names the location a found path sits under"
    ),
    ("retire_targets.py", "_Stores.__init__", "resolve_contacts_root"): (
        "plan time scan of the contact records; retiring them goes through the destination "
        "the store issues"
    ),
    ("retire_targets.py", "_Stores.__init__", "off_corpus_root"): (
        "plan time scan of the off-corpus tree"
    ),
    ("retire_targets.py", "_apply_off_corpus", "off_corpus_root"): (
        "turns a found record's path into the name erase_off_corpus_record takes; the erase "
        "does not use this root"
    ),
    ("retire_targets.py", "contact_places", "resolve_contacts_root"): (
        "lists the private folders to say which contact files stay, or that one is away"
    ),
    ("storage_status.py", "build_status", "resolve_root"): "reports where each location is",
    ("store_access_check.py", "check_access", "resolve_root"): (
        "probes each location's root to check access to it"
    ),
    ("store_decisions.py", "resolve_mounts", "resolve_root"): (
        "finds the mounted stores to read their decisions"
    ),
    ("sync_integrate.py", "plan_repo_syncs", "resolve_root"): (
        "works out each location's path inside its git repository for a sync plan; "
        "nothing is placed"
    ),
    ("vault_declaration.py", "scan_undeclared_fields", "resolve_root"): (
        "scans a vault for fields its declaration does not name"
    ),
}

#: READ sites that go over a decision's or placement's destinations.
READ_LOOP_SITES: dict[Key, str] = {
    ("access/deployment.py", "contact_span_holders", "targets-loop"): (
        "names the locations in a message"
    ),
    ("access/migrate.py", "_vault_class_conflicts", "targets-loop"): (
        "groups classes by vault to report differing read audiences"
    ),
    ("pii.py", "_combine_placements", "targets-loop"): (
        "the read-side decision: unions the answers of several text routes into one placement"
    ),
    ("pii.py", "_apply_retention_action", "targets-loop"): (
        "keeps the names of a placement that are outside git; the decision only narrows"
    ),
}

#: WRITE-side loops that are not fixed, recorded so the gate does not hide them. When one
#: is fixed its entry must go: a listed entry that no longer matches fails the test.
#: athenaeum#3919: ``corrections.drop_pending_value`` was the last one; its sweep is now
#: one store call (``storage.remove_record_entry``).
OPEN_WRITE_LOOPS: dict[Key, str] = {}


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _modules_outside_storage(src: Path) -> list[tuple[str, ast.Module]]:
    out = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        if rel.parts[0] == "storage":
            continue
        out.append((rel.as_posix(), ast.parse(path.read_text(encoding="utf-8"))))
    return out


class _Walker(ast.NodeVisitor):
    """Collects, per enclosing function, the root-choosing calls and the destination loops."""

    def __init__(self, rel: str, aliases: dict[str, str]) -> None:
        self.rel = rel
        self.aliases = aliases
        self.stack: list[str] = []
        self.assigned: list[dict[str, list[ast.AST]]] = [{}]
        self.roots: set[Key] = set()
        self.loops: set[Key] = set()

    def _qual(self) -> str:
        return ".".join(self.stack)

    def _scoped(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.assigned.append({})
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if isinstance(target, ast.Name):
                        self.assigned[-1].setdefault(target.id, []).append(sub.value)
        self.generic_visit(node)
        self.assigned.pop()
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        name = self.aliases.get(name, name) if name else name
        if name in ROOT_CHOOSERS:
            self.roots.add((self.rel, self._qual(), str(name)))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if self.aliases.get(node.id, node.id) == "apply_to_targets":
            self.loops.add((self.rel, self._qual(), "apply_to_targets"))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "apply_to_targets":
            self.loops.add((self.rel, self._qual(), "apply_to_targets"))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # ``targets[:1]`` keeps the one destination; ``targets[1:]`` is the secondary copies.
        if (
            isinstance(node.slice, ast.Slice)
            and node.slice.lower is not None
            and self._is_route_targets(node.value)
        ):
            self.loops.add((self.rel, self._qual(), "targets-slice"))
        self.generic_visit(node)

    @staticmethod
    def _is_route_targets(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "targets"
            and isinstance(node.value, ast.Name)
            and node.value.id in ROUTE_RECEIVERS
        )

    def _lists_destinations(self, node: ast.AST, depth: int = 0) -> bool:
        for sub in ast.walk(node):
            if self._is_route_targets(sub):
                return True
            if isinstance(sub, ast.Call) and _call_name(sub) == "rule_target_names":
                return True
            if isinstance(sub, ast.Name) and depth < 3:
                for value in self.assigned[-1].get(sub.id, []):
                    if self._lists_destinations(value, depth + 1):
                        return True
        return False

    def _iterates(self, node: ast.AST) -> None:
        if self._lists_destinations(node):
            self.loops.add((self.rel, self._qual(), "targets-loop"))

    def visit_For(self, node: ast.For) -> None:
        self._iterates(node.iter)
        self.generic_visit(node)

    visit_AsyncFor = visit_For  # type: ignore[assignment]

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self._iterates(node.iter)
        self.generic_visit(node)


def _aliases(tree: ast.Module) -> dict[str, str]:
    """``from x import target_root as t`` makes ``t(...)`` a call of ``target_root``."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname:
                    found[alias.asname] = alias.name
    return found


def scan(src: Path) -> tuple[set[Key], set[Key]]:
    """``(root-choosing calls, destination loops)`` outside ``storage/`` under *src*."""
    roots: set[Key] = set()
    loops: set[Key] = set()
    for rel, tree in _modules_outside_storage(src):
        walker = _Walker(rel, _aliases(tree))
        walker.visit(tree)
        roots |= walker.roots
        loops |= walker.loops
    return roots, loops


def _fmt(keys: set[Key]) -> str:
    return "\n".join(f"  {path}:{func}: {name}" for path, func, name in sorted(keys))


def _assert_no_unexplained_roots() -> None:
    roots, _ = scan(SRC)
    stale = set(READ_ROOT_SITES) - roots
    assert not stale, (
        "allowlisted read sites that no longer call a root chooser; delete them:\n" + _fmt(stale)
    )
    unexplained = roots - set(READ_ROOT_SITES)
    assert not unexplained, (
        "code outside src/athenaeum/storage picks a contacts, vault or off-corpus location. "
        "A write asks the store (field_destination, record_destination, "
        "value_class_destination, location_destination) and writes to what it issues. "
        "A pure read may be added to READ_ROOT_SITES with its reason:\n" + _fmt(unexplained)
    )


#: Calls that pick the off-corpus location for a write: building the store (or its
#: adapter) a caller then puts to, and appending a verdict to the shard by hand.
_CHOOSERS = frozenset(
    {
        "off_corpus_store",
        "off_corpus_store_for",
        "off_corpus_adapter",
        "off_corpus_adapter_for",
        "off_corpus_root_for",
        "append_verdict_off_corpus",
    }
)

#: Where those names are defined or delegated: the storage package and the domain module
#: whose public wrappers (kept for compatibility) delegate to it.
_EXEMPT = ("storage/", "off_corpus.py")


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _choosers_in(source: str) -> list[str]:
    return [
        name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and (name := _called_name(node)) in _CHOOSERS
    ]


def test_no_writer_outside_storage_chooses_an_off_corpus_location() -> None:
    """The acceptance test: no off-corpus or contacts location is chosen for a write."""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(_EXEMPT[0]) or rel == _EXEMPT[1]:
            continue
        for name in _choosers_in(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}: calls {name}")
    assert offenders == [], (
        "these call sites choose an off-corpus location themselves; route the write through "
        "athenaeum.storage.route_erasure_class_write / append_erasure_class_ledger / "
        f"append_erasure_class_verdict instead: {offenders}"
    )
    _assert_no_unexplained_roots()


@pytest.mark.parametrize(
    "planted",
    [
        "store = off_corpus_store(config, root)",
        "from athenaeum import off_corpus\noff_corpus.append_verdict_off_corpus(c, r, d, at=a)",
        "adapter = off_corpus.off_corpus_adapter(config)",
        "storage.off_corpus_store_for(config, root).put(key, data)",
    ],
)
def test_the_scan_catches_a_writer_that_chooses_the_location(planted: str) -> None:
    assert _choosers_in(planted) != []


def test_the_scan_ignores_the_read_side_and_prose() -> None:
    clean = (
        '"""Mentions off_corpus_store in prose."""\n'
        "root = off_corpus_root(config, kroot)\n"
        "hits = query_off_corpus(config, store, cache, q, backend_name='b', top_k=3)\n"
    )
    assert _choosers_in(clean) == []


def test_no_writer_outside_storage_loops_over_destinations() -> None:
    _, loops = scan(SRC)
    listed = set(READ_LOOP_SITES) | set(OPEN_WRITE_LOOPS)
    stale = listed - loops
    assert not stale, (
        "allowlisted loops that no longer exist (a fixed open write loop goes here):\n"
        + _fmt(stale)
    )
    unexplained = loops - listed
    assert not unexplained, (
        "code outside src/athenaeum/storage loops over destinations or copies to every "
        "one. A route names exactly one destination:\n" + _fmt(unexplained)
    )


_OFFENDING = """
from athenaeum.storage import target_root as t, apply_to_targets
from athenaeum import pii

def writes_somewhere(config, kdir, decision):
    root = pii.contacts_surface_root(kdir, config)
    other = t("main", config, kdir)
    apply_to_targets(decision.targets, lambda n: None)
    for name in decision.targets:
        pass
    names = list(decision.targets)
    return [n for n in names], decision.targets[1:], other, root

class K:
    def m(self, adapter, kdir):
        return adapter.resolve_root(kdir)
"""


def test_the_scan_bites_on_a_reintroduced_offending_call(tmp_path: Path) -> None:
    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "inside.py").write_text(_OFFENDING)  # storage is exempt
    (tmp_path / "librarian.py").write_text(_OFFENDING)
    roots, loops = scan(tmp_path)
    assert roots == {
        ("librarian.py", "writes_somewhere", "contacts_surface_root"),
        ("librarian.py", "writes_somewhere", "target_root"),
        ("librarian.py", "K.m", "resolve_root"),
    }
    assert {name for _, _, name in loops} == {"apply_to_targets", "targets-loop", "targets-slice"}
    assert all(path == "librarian.py" for path, _, _ in loops)


#: Names and text that only the storage package uses to say where a private value is
#: (athenaeum#3999).
VAULT_PATH_NAMES = frozenset(
    {
        "VAULT_RECORD_DIR",
        "vault_record_key",
        "unowned_record_key",
        "card_location",
    }
)


def _vault_paths(tree: ast.Module) -> set[str]:
    """The names of :data:`VAULT_PATH_NAMES` and the ``sensitivity/`` paths *tree* uses."""
    docs = {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    found = set()
    for node in ast.walk(tree):
        name = getattr(node, "id", None) or getattr(node, "attr", None)
        if isinstance(node, ast.alias):
            name = node.name
        if name in VAULT_PATH_NAMES:
            found.add(name)
        if isinstance(node, ast.Constant) and node not in docs and isinstance(node.value, str):
            if node.value.startswith("sensitivity/") or "/sensitivity/" in node.value:
                found.add(node.value)
    return found


def test_no_vault_path_outside_storage() -> None:
    """The librarian hands a private value to the store; it never says where it is kept."""
    modules = _modules_outside_storage(SRC)
    found = {rel: hits for rel, tree in modules if (hits := _vault_paths(tree))}
    # ``doctor`` counts the records under a class's folder; it writes none.
    assert found.pop("doctor.py") == {"sensitivity/"}
    assert found == {}


def test_the_vault_path_scan_sees_a_path() -> None:
    tree = ast.parse('path = root / f"sensitivity/{rule}/{name}.md"\nkey = vault_record_key(a)\n')
    assert _vault_paths(tree) == {"sensitivity/", "vault_record_key"}


def test_the_decision_step_joins_no_path() -> None:
    tree = ast.parse((SRC / "privacy_decide.py").read_text(encoding="utf-8"))
    joins = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
    ]
    assert joins == []
