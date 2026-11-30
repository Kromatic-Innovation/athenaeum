# SPDX-License-Identifier: Apache-2.0
"""The storage-wave harness answers per lane (athenaeum#3520).

A lane's acceptance test blames only that lane's modules; the phases hold an open
facade so a path token resolves to the store; the harness files have an owner.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

import pytest

from tests.storage_wave.e2e.pipeline import PHASES
from tests.storage_wave.support import (
    SRC,
    Guard,
    files_no_git_config,
    lane_modules,
    memory_config,
)

LANE_A = "wb04-pending-merges"
LANE_B = "wb08-corrections"


def _call_from(module: str, target: Path) -> None:
    """Make a ``builtins.open`` call whose nearest athenaeum frame is *module*'s file."""
    code = compile(
        "def reach(p):\n    return open(p, 'rb').close()\n",
        str(SRC / f"{module}.py"),
        "exec",
    )
    scope: dict[str, Any] = {}
    exec(code, scope)
    scope["reach"](target)


def test_lane_filter_ignores_other_lanes_modules(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_bytes(b"x")
    own = lane_modules(LANE_A)[0]
    foreign = lane_modules(LANE_B)[0]

    with Guard(lane=LANE_A).active() as scoped:
        _call_from(foreign, target)
    with Guard().active() as unscoped:
        _call_from(foreign, target)
    assert scoped.disk == []
    assert len(unscoped.disk) == 1 and foreign in unscoped.disk[0]

    # Counter-example: the lane's own module is blamed whichever way the guard is built.
    with Guard(lane=LANE_A).active() as scoped:
        _call_from(own, target)
    with Guard().active() as unscoped:
        _call_from(own, target)
    assert len(scoped.disk) == 1 and own in scoped.disk[0]
    assert len(unscoped.disk) == 1


def test_lane_filter_ignores_modules_no_lane_owns(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_bytes(b"x")
    with Guard(lane=LANE_A).active() as scoped:
        _call_from("no_such_module_in_any_lane", target)
    assert scoped.disk == []


def _guard_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names ``Guard`` and the ``support`` module go by in a file (imports and aliases)."""
    guards = {"Guard"}
    support = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "tests.storage_wave.support":
            guards |= {a.asname or a.name for a in node.names if a.name == "Guard"}
        elif isinstance(node, ast.ImportFrom) and node.module == "tests.storage_wave":
            support |= {a.asname or a.name for a in node.names if a.name == "support"}
        elif isinstance(node, ast.Import):
            support |= {a.asname for a in node.names if a.name == "tests.storage_wave.support"}
    return guards, support


def _is_guard_call(node: ast.Call, guards: set[str], support: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in guards
    return isinstance(func, ast.Attribute) and func.attr == "Guard"


def _passes_lane(node: ast.Call) -> bool:
    return any(
        kw.arg == "lane" and isinstance(kw.value, ast.Name) and kw.value.id == "LANE"
        for kw in node.keywords
    )


def test_every_lane_acceptance_test_passes_its_lane() -> None:
    from tests.storage_wave.test_storage_boundary import _load_script

    owners = _load_script("storage_wave_owners")
    module_lanes = owners.read_module_lanes()
    offenders: list[str] = []
    files = sorted(Path(__file__).parent.glob("test_*_acceptance.py"))
    assert files
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # LANE is the lane the file's name implies, as a literal: a lane cannot name another.
        literals = [
            n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "LANE" for t in n.targets)
            and isinstance(n.value, ast.Constant)
        ]
        expected = owners.acceptance_lane(path, module_lanes)
        if expected is None or literals != [expected]:
            offenders.append(f"{path.name}: LANE is {literals}, the file belongs to {expected}")
        guards, support = _guard_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_guard_call(node, guards, support) and not _passes_lane(node):
                offenders.append(f"{path.name}:{node.lineno}: Guard() built without lane=LANE")
            func = node.func
            callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if callee in {"assert_lane_clean", "lane_hits", "lane_modules"} and not (
                node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "LANE"
            ):
                offenders.append(f"{path.name}:{node.lineno}: {callee}() not given LANE")
    assert not offenders, offenders


def test_guard_check_catches_a_foreign_lane_and_an_aliased_guard(tmp_path: Path) -> None:
    """The check itself: a wrong literal and ``support.Guard()`` are both seen."""
    tree = ast.parse(
        "from tests.storage_wave import support as sup\nLANE = 'wa1-config'\nsup.Guard()\n"
    )
    guards, support = _guard_names(tree)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert [_is_guard_call(c, guards, support) for c in calls] == [True]
    assert not _passes_lane(calls[0])


def test_lane_filter_looks_through_legacy_and_unowned_modules(tmp_path: Path) -> None:
    """``lane -> atomic_io -> open`` is the lane's; a foreign lane in between ends the walk."""
    target = tmp_path / "f.txt"
    target.write_bytes(b"x")
    own = lane_modules(LANE_A)[0]
    foreign = lane_modules(LANE_B)[0]

    def chain(*modules: str) -> Any:
        """A call stack ``modules[0] -> modules[1] -> ... -> open`` of synthetic frames."""
        scope: dict[str, Any] = {"fn": lambda p: open(p, "rb").close()}  # test frame: skipped
        fn = scope["fn"]
        for module in reversed(modules):
            code = compile("def hop(f, p):\n    return f(p)\n", str(SRC / f"{module}.py"), "exec")
            ns: dict[str, Any] = {}
            exec(code, ns)
            fn = (lambda hop, inner: lambda p: hop(inner, p))(ns["hop"], fn)
        return fn

    with Guard(lane=LANE_A).active() as g:
        chain(own, "atomic_io")(target)
    assert len(g.disk) == 1 and own in g.disk[0]
    with Guard(lane=LANE_A).active() as g:
        chain(own, "no_such_module_in_any_lane")(target)
    assert len(g.disk) == 1 and own in g.disk[0]
    with Guard(lane=LANE_A).active() as g:
        chain(own, foreign)(target)  # the foreign lane is the nearer culprit
    assert g.disk == []
    with Guard(lane=LANE_A).active() as g:
        chain(foreign, "atomic_io")(target)
    assert g.disk == []


class _WatchedGuard(Guard):
    """A guard that records whether a live facade owns the root on entry and on exit."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.seen: list[bool] = []

    def _held(self) -> bool:
        from athenaeum.storage.facade import _OPEN_FACADES, _is_root_of

        text = os.path.abspath(self.root)
        return any(_is_root_of(f, text) for f in list(_OPEN_FACADES))

    def active(self):  # type: ignore[override]
        from contextlib import contextmanager

        parent = super().active

        @contextmanager
        def watched():
            with parent() as guard:
                self.seen.append(self._held())
                yield guard
                self.seen.append(self._held())

        return watched()


@pytest.mark.parametrize("kind", ["memory", "files"])
@pytest.mark.parametrize("phase", sorted(PHASES))
def test_phases_hold_an_open_facade(phase: str, kind: str, tmp_path: Path) -> None:
    if kind == "memory":
        root, config = tmp_path / "knowledge-root-token", memory_config()
    else:
        root, config = tmp_path / "knowledge", files_no_git_config()
        root.mkdir()
    guard = _WatchedGuard(root)
    PHASES[phase](root, config, guard)
    assert guard.seen == [True, True], f"{phase}/{kind}: no live facade owned {root.name}"


def test_harness_files_are_owned() -> None:
    from tests.storage_wave.test_storage_boundary import _load_script

    rows = _load_script("storage_wave_owners").read_owners()
    for name in (
        "tests/storage_wave/support.py",
        "tests/storage_wave/e2e/pipeline.py",
        "tests/storage_wave/e2e/test_whole_pipeline.py",
        "tests/storage_wave/test_support_guard.py",
    ):
        assert rows.get(name) == "wx-shared", name
