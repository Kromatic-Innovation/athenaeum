# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wl1-wl3-librarian (athenaeum#3242).

Part of the storage epic, athenaeum#3221. Red until the lane's modules reach
files, git and processes only through ``athenaeum.storage``. The lane removes
the ``storage_wave`` marker from the tests it makes pass. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.support import (
    Guard,
    assert_lane_clean,
    files_no_git_config,
    memory_config,
)

pytestmark = pytest.mark.storage_wave

LANE = "wl1-wl3-librarian"


def test_part_three_remaining_reads_and_state_use_only_the_storage_seam() -> None:
    """athenaeum#3274 scope; also the whole-lane lint for parts one to three."""
    assert_lane_clean(LANE)


def test_part_one_run_gate_needs_no_git_on_plain_files(tmp_path: Path) -> None:
    """athenaeum#3272 scope: sync and the run gate, on ``storage.history: none``."""
    from tests.storage_wave.e2e.pipeline import PHASES

    root = tmp_path / "knowledge"
    root.mkdir()
    guard = Guard(lane=LANE)
    error = PHASES["compile"](root, files_no_git_config(), guard)
    assert not guard.git and not guard.processes and not guard.disk, (
        f"{LANE}: process/disk call(s) outside athenaeum.storage in the run gate: "
        f"{(guard.git + guard.processes + guard.disk)[:3]} (raised: {error})"
    )


def test_part_two_compile_writes_leave_memory_root_absent(tmp_path: Path) -> None:
    """athenaeum#3273 scope: compile writes go through the facade."""
    from tests.storage_wave.e2e.pipeline import PHASES

    token = tmp_path / "knowledge-root-token"
    guard = Guard(lane=LANE)
    error = PHASES["compile"](token, memory_config(), guard)
    assert not token.exists() and not guard.disk, (
        f"{LANE}: token exists={token.exists()}, {len(guard.disk)} disk call(s); "
        f"first: {guard.disk[:3]} (raised: {error})"
    )
