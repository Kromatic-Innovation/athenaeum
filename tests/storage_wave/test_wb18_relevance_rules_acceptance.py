# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb18-relevance-rules (athenaeum#3242).

Part of the storage epic, athenaeum#3221. Red until the lane's modules reach
files, git and processes only through ``athenaeum.storage``. The lane removes
the ``storage_wave`` marker from the tests it makes pass. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

import pytest

from tests.storage_wave.support import assert_lane_clean

pytestmark = pytest.mark.storage_wave

LANE = "wb18-relevance-rules"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)
