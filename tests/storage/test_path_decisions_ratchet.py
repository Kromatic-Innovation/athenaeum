# SPDX-License-Identifier: Apache-2.0
"""No containment decision by a path string (athenaeum#3505, athenaeum#3513).

Inside ``src/athenaeum/storage/`` the only code that may decide "is this path inside that root"
is :mod:`athenaeum.storage.paths`, which compares ``(st_dev, st_ino)`` of opened ancestors. A
string produced by ``os.path.realpath``, ``Path.resolve`` or ``os.path.normpath`` and then compared
is the bug class of athenaeum#3505 (case aliases; a symlink and ``..`` ordered differently by the
check and the writer).

What is flagged (each occurrence is one *site*):

* an attribute named ``realpath``, ``normpath``, ``resolve``, ``is_relative_to``, ``commonpath``
  or ``commonprefix`` (``os.path.realpath(p)``, ``p.resolve()``, ``p.is_relative_to(r)``);
* the same names imported bare, ``from os.path import realpath`` (also ``as rp``, and from
  ``posixpath`` / ``ntpath``), at every use of the imported name;
* ``x in <expr>.parents`` (and ``not in``);
* ``.startswith(...)`` used as a path-containment test. A ``startswith`` of a *logical name* (a key,
  a cursor, a git ref) is not one, so the rule is textual and deliberately narrow: the call is
  flagged when its receiver or an argument mentions ``os.sep``, ``os.path``, ``os.fspath`` or
  ``str(``, or a banned attribute, or a local name the same function assigned from such an
  expression. The ``lease.py`` ``"gitdir:"`` line prefix and the wiki key prefixes stay unflagged.

**Counting is per call site, not per function.** A site is keyed by ``(file relative to storage/,
enclosing function, source text of the expression)`` and ALLOWED states how many sites with that key
are allowed. The key survives unrelated edits above it (no line numbers), while a *second*
``p.resolve()`` added inside an already-allowed function raises the count and fails the test. To
allow a new site, add one to the count of its entry, or add an entry, with the reason.

Every allowed site is one of:

* ``KEY`` -- the string is a dictionary key, a hash input, a display value, content or a path handed
  to ``subprocess`` or ``open``; no containment verdict is drawn from comparing it.
* ``LEGACY`` -- a containment or mount-matching decision that predates the primitive and belongs to
  another lane's module (facade, lease). It is listed so it cannot grow and cannot spread;
  converting one deletes its entry here, and the stale-entry test makes the deletion mandatory.
  The LEGACY total may only go down.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

STORAGE = Path(__file__).resolve().parents[2] / "src" / "athenaeum" / "storage"
_BANNED = frozenset(
    {"realpath", "normpath", "resolve", "is_relative_to", "commonpath", "commonprefix"}
)
_PATH_MODULES = frozenset({"os.path", "posixpath", "ntpath"})
#: Substrings of a ``startswith`` receiver/argument that make it a path-containment test.
_PATH_MARKERS = ("os.sep", "os.path", "os.fspath", "str(")

KEY = "key"
LEGACY = "legacy"

Site = tuple[str, str, str]  # (file relative to storage/, enclosing function, expression text)

#: ``site -> (kind, why, count)``: *count* sites with exactly this key are allowed. Edit by hand.
ALLOWED: dict[Site, tuple[str, str, int]] = {
    ("hold_net.py", "uncleared", "uid.startswith('name:')"): (
        KEY,
        "the uid of a page, not a path: tells it from the key of a page without one",
        1,
    ),
    ("backends/git.py", "set_raw_hold", "Path(knowledge_root).resolve"): (
        KEY,
        "the key a hold is stored under; every lookup is by identity (_raw_hold_for)",
        1,
    ),
    ("keep_local.py", "_named", "os.path.realpath"): (
        KEY,
        "the folder's own last name behind a link, matched with two fixed names",
        1,
    ),
    ("facade.py", "_make_root", "os.path.normpath"): (
        LEGACY,
        "lexical collapse of the root path before creating it",
        1,
    ),
    ("facade.py", "_owning_facade", "os.path.normpath"): (
        LEGACY,
        "lexical prefix match of a path against facade roots",
        1,
    ),
    ("facade.py", "_owning_facade", "text.startswith(prefix)"): (
        LEGACY,
        "the prefix match itself, on the normalised root text",
        1,
    ),
    ("facade.py", "place_file", "os.path.normpath"): (
        LEGACY,
        "lexical normalisation of the path to place",
        1,
    ),
    ("facade.py", "_in_git_tree", "found not in self._knowledge_root.parents"): (
        LEGACY,
        "ancestry test of a found repository against the knowledge root",
        1,
    ),
    ("facade.py", "_append_raw_screened", "os.path.commonprefix"): (
        KEY,
        "common prefix of two text bodies (ledger lines), not of paths",
        1,
    ),
    ("facade.py", "ref_for_path", "os.path.normpath"): (
        LEGACY,
        "lexical prefix match of a path against roots",
        2,
    ),
    ("facade.py", "ref_for_path", "text.startswith(prefix.rstrip(os.sep) + os.sep)"): (
        LEGACY,
        "the lexical prefix match of the normalised path against a root",
        1,
    ),
    ("facade.py", "ref_for_path", "text.startswith(prefix)"): (
        LEGACY,
        "the lexical prefix match of the normalised path against an intake target",
        1,
    ),
    ("filestore.py", "uncommitted_paths", "(knowledge_root / rel).resolve"): (
        KEY,
        "resolved path of a git-reported record, a set member matched by equality against the "
        "resolved requested paths; no containment verdict (moved in with athenaeum#3225)",
        1,
    ),
    ("filestore.py", "uncommitted_paths", "Path(p).resolve"): (
        KEY,
        "resolved requested path looked up in that set; no containment verdict (moved in with "
        "athenaeum#3225)",
        1,
    ),
    ("sync_lease.py", "acquire_repo_lease", "gdir.resolve"): (
        KEY,
        "key of the per-process held-lease table; no verdict (moved in with athenaeum#3225)",
        1,
    ),
    ("sync_lease.py", "release_repo_lease", "git_dir(repo).resolve"): (
        KEY,
        "key of the per-process held-lease table; no verdict (moved in with athenaeum#3225)",
        1,
    ),
    ("lease.py", "_git_dir_of", "(root / target).resolve"): (
        KEY,
        "the git directory a .git file names, handed to a backend root",
        1,
    ),
    ("lease.py", "scope_for_root", "os.path.realpath"): (
        KEY,
        "key of the per-root lease scope",
        1,
    ),
    ("lease.py", "_adopt_legacy_journal", "legacy.resolve"): (
        LEGACY,
        "same-directory test of two journal locations",
        1,
    ),
    ("lease.py", "_adopt_legacy_journal", "target.resolve"): (
        LEGACY,
        "same-directory test of two journal locations",
        1,
    ),
    ("local.py", "system_file_target", "os.path.realpath"): (
        KEY,
        "returns the resolved target of a registered system file",
        1,
    ),
    ("local.py", "probe", "p.resolve"): (
        KEY,
        "reports the resolved path of a probed path; no verdict",
        1,
    ),
    ("routing.py", "inside_git_repository", "path.resolve"): (
        KEY,
        "probes each real ancestor for .git through the kernel; no two paths are compared",
        2,
    ),
    ("routing.py", "read_only_surface_roots", "adapter.resolve_root(knowledge_root).resolve"): (
        KEY,
        "returns the resolved root as a value; containment is decided through paths",
        1,
    ),
    ("routing.py", "resolve_indexed_surfaces", "root.resolve"): (
        KEY,
        "resolved root stored on an IndexedSurface and as a set key; no verdict",
        2,
    ),
    ("routing.py", "resolve_indexed_surfaces", "r.resolve"): (
        KEY,
        "set-membership keys dropping an extra root already listed; no verdict",
        2,
    ),
    ("screen.py", "ledger_filename", "Path(knowledge_root).resolve"): (
        KEY,
        "hash input naming a ledger file",
        1,
    ),
    # athenaeum#3790: the storage undo hook. Each realpath is an identity key (one copy per
    # physical object per operation) or an equality match on a recorded header path; none
    # decides containment.
    ("facade.py", "_undo_copy", "os.path.realpath"): (
        KEY,
        "the per-operation dedupe identity of the object about to be replaced",
        1,
    ),
    ("facade.py", "_view_undo_copy", "os.path.realpath"): (
        KEY,
        "the per-operation dedupe identity of a directory-view object",
        1,
    ),
    ("undo.py", "_identity", "os.path.realpath"): (
        KEY,
        "the per-operation dedupe identity of an explicit put_undo copy",
        1,
    ),
    ("undo.py", "put_undo_file", "os.path.realpath"): (
        KEY,
        "the dedupe identity recorded for an explicit put_undo_file copy",
        1,
    ),
    ("undo.py", "forget_undo_for", "os.path.realpath"): (
        KEY,
        "equality of a recorded header path with the erased path; no containment verdict",
        2,
    ),
}


def _pathy(node: ast.AST, bare: dict[str, str]) -> bool:
    """Whether *node* contains a banned attribute, a bare banned name or a path marker."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and (sub.attr in _BANNED or sub.attr == "parents"):
            return True
        if isinstance(sub, ast.Name) and sub.id in bare:
            return True
    text = ast.unparse(node)
    return any(marker in text for marker in _PATH_MARKERS)


def _tainted_names(fn: ast.AST, bare: dict[str, str]) -> set[str]:
    """Local names *fn* assigns from a path expression (repeated until nothing new joins)."""
    tainted: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            uses = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
            if _pathy(value, bare) or uses & tainted:
                for target in targets:
                    for name in ast.walk(target):
                        if isinstance(name, ast.Name) and name.id not in tainted:
                            tainted.add(name.id)
                            changed = True
    return tainted


def violations(source: str, filename: str) -> Counter[Site]:
    """Every banned site in *source*, as ``(filename, enclosing function, text) -> count``."""
    found: Counter[Site] = Counter()
    tree = ast.parse(source)
    bare: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _PATH_MODULES:
            for alias in node.names:
                if alias.name in _BANNED:
                    bare[alias.asname or alias.name] = alias.name

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []
            self.taint: list[set[str]] = []

        def _fn(self, node: ast.AST) -> None:
            self.scope.append(node.name)  # type: ignore[attr-defined]
            self.taint.append(_tainted_names(node, bare))
            self.generic_visit(node)
            self.taint.pop()
            self.scope.pop()

        visit_FunctionDef = _fn
        visit_AsyncFunctionDef = _fn

        def _add(self, text: str) -> None:
            found[(filename, self.scope[-1] if self.scope else "<module>", text)] += 1

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if node.attr in _BANNED:
                self._add(ast.unparse(node))
            self.generic_visit(node)

        def visit_Name(self, node: ast.Name) -> None:
            if node.id in bare and isinstance(node.ctx, ast.Load):
                self._add(node.id)

        def visit_Compare(self, node: ast.Compare) -> None:
            for op, right in zip(node.ops, node.comparators, strict=True):
                if (
                    isinstance(op, (ast.In, ast.NotIn))
                    and isinstance(right, ast.Attribute)
                    and right.attr == "parents"
                ):
                    self._add(ast.unparse(node))
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "startswith":
                parts = [func.value, *node.args]
                names = {n.id for p in parts for n in ast.walk(p) if isinstance(n, ast.Name)}
                if any(_pathy(p, bare) for p in parts) or (self.taint and names & self.taint[-1]):
                    self._add(ast.unparse(node))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _tree_violations() -> Counter[Site]:
    found: Counter[Site] = Counter()
    for path in sorted(STORAGE.rglob("*.py")):
        relative = path.relative_to(STORAGE).as_posix()
        if relative == "paths.py":
            continue
        found += violations(path.read_text(encoding="utf-8"), relative)
    return found


def _allowed() -> Counter[Site]:
    return Counter({site: count for site, (_kind, _why, count) in ALLOWED.items()})


def test_no_new_banned_path_decision_in_the_storage_package() -> None:
    over = _tree_violations() - _allowed()
    assert not over, (
        f"{sorted(over.items())}: containment is decided by athenaeum.storage.paths "
        "(identity of opened ancestors), not by strings from realpath/resolve/normpath/"
        "is_relative_to/startswith/commonpath/.parents. If a site makes no containment decision, "
        "raise its count in ALLOWED as KEY with the reason."
    )


def test_every_allowed_entry_is_still_needed() -> None:
    stale = _allowed() - _tree_violations()
    assert not stale, f"lower the count, or remove from ALLOWED, the use is gone: {sorted(stale)}"


def test_storage_wave_files_hold_no_banned_call_except_the_named_key_uses() -> None:
    held = {k[:2] for k in _tree_violations() if k[0] in {"backends/files.py", "local.py"}}
    assert held == {("local.py", "system_file_target"), ("local.py", "probe")}


def test_routing_protection_checks_decide_by_identity_not_by_string() -> None:
    """The write-guard / vault / overlap checks of routing.py hold no banned containment site."""
    held = {k[1] for k in _tree_violations() if k[0] == "routing.py"}
    assert held <= {
        "inside_git_repository",
        "read_only_surface_roots",
        "resolve_indexed_surfaces",
    }


def test_the_check_catches_a_string_containment_decision() -> None:
    """Negative control: a classic offender is flagged, one through paths.py is not."""
    bad = (
        "import os\nfrom pathlib import Path\n"
        "def inside(path, root):\n"
        "    return Path(path).resolve().is_relative_to(Path(root).resolve())\n"
        "def inside2(path, root):\n"
        "    return os.path.realpath(path).startswith(os.path.realpath(root))\n"
        "def inside3(path):\n"
        "    return os.path.normpath(path)\n"
    )
    assert {k[:2] for k in violations(bad, "x.py")} == {
        ("x.py", "inside"),
        ("x.py", "inside2"),
        ("x.py", "inside3"),
    }
    good = (
        "from athenaeum.storage import paths\n"
        "def inside(p, fd):\n    return paths.is_within(p, fd)\n"
    )
    assert violations(good, "x.py") == Counter()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            "from os.path import realpath\ndef f(p):\n    return realpath(p)\n",
            {("x.py", "f", "realpath"): 1},
            id="imported-name",
        ),
        pytest.param(
            "from os.path import normpath as np\ndef f(p):\n    return np(p)\n",
            {("x.py", "f", "np"): 1},
            id="imported-alias",
        ),
        pytest.param(
            "from posixpath import realpath\ndef f(p):\n    return realpath(p)\n",
            {("x.py", "f", "realpath"): 1},
            id="imported-from-posixpath",
        ),
        pytest.param(
            "def f(p, r):\n    return p.is_relative_to(r)\n",
            {("x.py", "f", "p.is_relative_to"): 1},
            id="is_relative_to",
        ),
        pytest.param(
            "import os\ndef f(p, r):\n    return os.path.commonpath([p, r]) == r\n",
            {("x.py", "f", "os.path.commonpath"): 1},
            id="commonpath",
        ),
        pytest.param(
            "import os\ndef f(a, b):\n    return os.path.commonprefix([a, b])\n",
            {("x.py", "f", "os.path.commonprefix"): 1},
            id="commonprefix",
        ),
        pytest.param(
            "def f(p, r):\n    return r in p.parents\n",
            {("x.py", "f", "r in p.parents"): 1},
            id="in-parents",
        ),
        pytest.param(
            "def f(p, r):\n    return r not in p.parents\n",
            {("x.py", "f", "r not in p.parents"): 1},
            id="not-in-parents",
        ),
        pytest.param(
            "import os\ndef f(t, r):\n    return t.startswith(r + os.sep)\n",
            {("x.py", "f", "t.startswith(r + os.sep)"): 1},
            id="startswith-os-sep",
        ),
        pytest.param(
            "def f(p, r):\n    return str(p).startswith(str(r))\n",
            {("x.py", "f", "str(p).startswith(str(r))"): 1},
            id="startswith-str-path",
        ),
        pytest.param(
            "import os\ndef f(p, r):\n    t = os.fspath(p)\n    return t.startswith(r)\n",
            {("x.py", "f", "t.startswith(r)"): 1},
            id="startswith-on-a-name-assigned-from-a-path",
        ),
        pytest.param(
            "def f(p):\n    return p.resolve()\ndef g(p):\n    return p.resolve() + p.resolve()\n",
            {("x.py", "f", "p.resolve"): 1, ("x.py", "g", "p.resolve"): 2},
            id="second-call-in-a-function",
        ),
    ],
)
def test_each_banned_construct_is_caught(source: str, expected: dict[Site, int]) -> None:
    """Negative control per construct: the kill for each way a string decision can be written."""
    assert violations(source, "x.py") == Counter(expected)


def test_a_logical_name_prefix_test_is_not_flagged() -> None:
    """The ``startswith`` rule is narrow: a key or a line prefix is not a path decision."""
    ok = "def f(name, prefix):\n    return name.startswith(prefix) or name.startswith('gitdir:')\n"
    assert violations(ok, "x.py") == Counter()


def test_a_second_site_in_an_allowed_function_is_caught() -> None:
    """Counting is per site: allowing one ``resolve`` in ``f`` does not allow another."""
    allowed = Counter({("x.py", "f", "p.resolve"): 1})
    one = violations("def f(p):\n    return p.resolve()\n", "x.py")
    two = violations("def f(p):\n    a = p.resolve()\n    return a, p.resolve()\n", "x.py")
    assert not one - allowed
    assert two - allowed == Counter({("x.py", "f", "p.resolve"): 1})


def test_the_key_is_stable_against_a_line_shift() -> None:
    shifted = "\n\n# a comment\nx = 1\ndef f(p):\n    return p.resolve()\n"
    assert violations(shifted, "x.py") == violations("def f(p):\n    return p.resolve()\n", "x.py")


def test_the_allow_list_records_why_for_every_entry() -> None:
    for site, (kind, why, count) in ALLOWED.items():
        assert kind in {KEY, LEGACY} and why and count >= 1, site


#: The LEGACY total may only go down: converting a site to ``paths`` lowers this number.
_LEGACY_CAP = 11


def test_the_legacy_set_only_shrinks() -> None:
    legacy = sum(count for kind, _why, count in ALLOWED.values() if kind == LEGACY)
    assert legacy <= _LEGACY_CAP, "a new legacy containment decision was added; use paths.is_within"
    assert legacy == _LEGACY_CAP, f"lower _LEGACY_CAP to {legacy}: a legacy site was converted"
