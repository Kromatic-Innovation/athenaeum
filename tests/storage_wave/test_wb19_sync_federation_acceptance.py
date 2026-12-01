# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb19-sync-federation (athenaeum#3242).

Part of the storage epic, athenaeum#3221. The lane's modules reach files, git
and processes only through ``athenaeum.storage``. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

from tests.storage_wave.support import assert_lane_clean

LANE = "wb19-sync-federation"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)
