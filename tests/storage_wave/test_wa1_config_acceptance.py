# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wa1-config (athenaeum#3242).

Part of the storage epic, athenaeum#3221. The lane's modules reach files, git
and processes only through ``athenaeum.storage``; the last one, ``init``,
landed in athenaeum#3473, so the ``storage_wave`` marker is gone and this test
runs in the default suite. Helpers: ``tests/storage_wave/support.py``.
"""

from __future__ import annotations

from tests.storage_wave.support import assert_lane_clean

LANE = "wa1-config"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)
