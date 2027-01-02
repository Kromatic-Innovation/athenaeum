# SPDX-License-Identifier: Apache-2.0
"""Two ways a test failed by chance (athenaeum#4618)."""

from __future__ import annotations

import pytest

from athenaeum import page_names
from tests.privacy_support import without_ids

POINTER = "[sensitive:contact-details:c40134d8c40134d8c40134d8c40134d8 \u2014 value withheld]"


@pytest.mark.parametrize("turn", [1, 2])
def test_the_counters_of_a_run_start_at_zero(turn: int) -> None:
    """Both turns run in one worker; each leaves a count for the other."""
    assert page_names.shortened_names() == 0
    page_names._COUNT[0] += turn


def test_digits_in_the_id_of_a_pointer_are_not_found() -> None:
    assert "0134" in POINTER and "0134" not in without_ids(f"Call {POINTER}.")


def test_digits_beside_a_pointer_are_still_found() -> None:
    left = without_ids(f"Call 555-0134 or {POINTER}, then 0142.")

    assert "0134" in left and "0142" in left and "[sensitive:contact-details" in left
