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


def test_every_lane_acceptance_test_passes_its_lane() -> None:
    offenders: list[str] = []
    files = sorted(Path(__file__).parent.glob("test_*_acceptance.py"))
    assert files
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Guard"
            ):
                continue
            ok = any(
                kw.arg == "lane" and isinstance(kw.value, ast.Name) and kw.value.id == "LANE"
                for kw in node.keywords
            )
            if not ok:
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"Guard() built without lane=LANE: {offenders}"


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
