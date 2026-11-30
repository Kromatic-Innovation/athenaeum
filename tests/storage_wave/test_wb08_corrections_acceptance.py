# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb08-corrections (athenaeum#3242).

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
    memory_config,
)

pytestmark = pytest.mark.storage_wave

LANE = "wb08-corrections"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)


def test_corrections_runs_on_memory_without_touching_disk(tmp_path: Path) -> None:
    from tests.storage_wave.e2e.pipeline import PHASES

    token = tmp_path / "knowledge-root-token"
    guard = Guard(lane=LANE)
    error = PHASES["corrections"](token, memory_config(), guard)
    assert not token.exists(), f"{LANE}: {token.name} was created (raised: {error})"
    assert not guard.disk and not guard.processes, (
        f"{LANE}: {len(guard.disk)} disk, {len(guard.processes)} process call(s) outside "
        f"athenaeum.storage; first: {(guard.disk + guard.processes)[:3]} (raised: {error})"
    )
