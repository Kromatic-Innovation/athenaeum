# SPDX-License-Identifier: Apache-2.0
"""No containment decision by ``realpath`` / ``Path.resolve`` / ``normpath`` (athenaeum#3505).

Inside ``src/athenaeum/storage/`` the only code that may decide "is this path inside that root"
is :mod:`athenaeum.storage.paths`, which compares ``(st_dev, st_ino)`` of opened ancestors. A
string produced by ``os.path.realpath``, ``Path.resolve`` or ``os.path.normpath`` and then compared
is the bug class of athenaeum#3505 (case aliases; a symlink and ``..`` ordered differently by the check and
the writer).

Every remaining use is named below with the function that holds it and *why* it is allowed:

* ``KEY`` -- the string is a dictionary key, a hash input, a display value or a path handed to
  ``subprocess`` or ``open``; no containment verdict is drawn from comparing it.
* ``LEGACY`` -- a containment or mount-matching decision that predates the primitive and belongs to
  another lane's module (routing, facade, lease, git). It is listed so it cannot grow and cannot
  spread; converting one deletes its line here, and the stale-entry test makes the deletion
  mandatory. The set may only shrink.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

STORAGE = Path(__file__).resolve().parents[2] / "src" / "athenaeum" / "storage"
_BANNED = frozenset({"realpath", "normpath", "resolve"})

KEY = "key"
LEGACY = "legacy"

#: ``(file relative to storage/, enclosing function) -> (kind, why)``.
ALLOWED: dict[tuple[str, str], tuple[str, str]] = {
    ("local.py", "system_file_target"): (
        KEY,
        "returns the resolved target of a registered system file",
    ),
    ("local.py", "probe"): (KEY, "reports the resolved path of a probed path; no verdict"),
    ("screen.py", "ledger_filename"): (KEY, "hash input naming a ledger file"),
    ("backends/git.py", "set_raw_hold"): (KEY, "key of the raw-hold registry"),
    ("backends/git.py", "_held_raw_paths"): (KEY, "lookup in the raw-hold registry"),
    ("backends/git.py", "held_raw_paths_for_commit"): (KEY, "lookup in the raw-hold registry"),
    ("backends/git.py", "open"): (KEY, "lookup in the raw-hold registry"),
    ("facade.py", "open_store"): (KEY, "lookup in the raw-hold registry"),
    ("lease.py", "_git_dir_of"): (
        KEY,
        "the git directory a .git file names, handed to a backend root",
    ),
    ("lease.py", "scope_for_root"): (KEY, "key of the per-root lease scope"),
    ("lease.py", "_adopt_legacy_journal"): (LEGACY, "same-directory test of two journal locations"),
    ("facade.py", "_owning_facade"): (
        LEGACY,
        "lexical prefix match of a path against facade roots",
    ),
    ("facade.py", "_make_root"): (LEGACY, "lexical collapse of the root path before creating it"),
    ("facade.py", "place_file"): (LEGACY, "lexical normalisation of the path to place"),
    ("facade.py", "ref_for_path"): (LEGACY, "lexical prefix match of a path against roots"),
}
for _fn in (
    "inside_git_repository",
    "vault_for_path",
    "read_only_surface_roots",
    "declared_compile_refusal_of",
    "read_only_surface_of",
    "validate_indexed_surfaces",
    "gathered_surface_mounts",
    "resolve_indexed_surfaces",
):
    ALLOWED[("routing.py", _fn)] = (LEGACY, "mount and surface matching in routing; own lane")


def violations(source: str, filename: str) -> set[tuple[str, str]]:
    """``(filename, enclosing function)`` of each banned call in *source*."""
    found: set[tuple[str, str]] = set()
    tree = ast.parse(source)

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []

        def _fn(self, node: ast.AST) -> None:
            self.scope.append(node.name)  # type: ignore[attr-defined]
            self.generic_visit(node)
            self.scope.pop()

        visit_FunctionDef = _fn
        visit_AsyncFunctionDef = _fn

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if node.attr in _BANNED:
                found.add((filename, self.scope[-1] if self.scope else "<module>"))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _tree_violations() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(STORAGE.rglob("*.py")):
        relative = path.relative_to(STORAGE).as_posix()
        if relative == "paths.py":
            continue
        found |= violations(path.read_text(encoding="utf-8"), relative)
    return found


def test_no_new_use_of_realpath_resolve_or_normpath_in_the_storage_package() -> None:
    new = _tree_violations() - set(ALLOWED)
    assert not new, (
        f"{sorted(new)}: containment is decided by athenaeum.storage.paths "
        "(identity of opened ancestors), not by strings from realpath/resolve/normpath. "
        "If this use makes no containment decision, add it to ALLOWED as KEY with the reason."
    )


def test_every_allowed_entry_is_still_needed() -> None:
    stale = set(ALLOWED) - _tree_violations()
    assert not stale, f"remove from ALLOWED, the use is gone: {sorted(stale)}"


def test_storage_wave_files_and_local_hold_no_banned_call_except_the_named_key_uses() -> None:
    held = {k for k in _tree_violations() if k[0] in {"backends/files.py", "local.py"}}
    assert held == {("local.py", "system_file_target"), ("local.py", "probe")}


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
    assert violations(bad, "x.py") == {("x.py", "inside"), ("x.py", "inside2"), ("x.py", "inside3")}
    good = (
        "from athenaeum.storage import paths\n"
        "def inside(p, fd):\n    return paths.is_within(p, fd)\n"
    )
    assert violations(good, "x.py") == set()


def test_the_allow_list_records_why_for_every_entry() -> None:
    for (file, fn), (kind, why) in ALLOWED.items():
        assert kind in {KEY, LEGACY} and why, (file, fn)


@pytest.mark.parametrize("legacy_count", [sum(1 for k, _ in ALLOWED.values() if k == LEGACY)])
def test_the_legacy_set_only_shrinks(legacy_count: int) -> None:
    assert legacy_count <= 13, "a new legacy containment decision was added; use paths.is_within"
