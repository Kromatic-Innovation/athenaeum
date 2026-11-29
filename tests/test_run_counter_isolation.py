# SPDX-License-Identifier: Apache-2.0
"""Run-scoped storage counters start empty in every test (athenaeum#3404).

``librarian.run()`` resets the vault-page and discard counters only at its own
top, so a test that reached a later phase directly used to inherit a previous
test's counts. The autouse ``_reset_run_scoped_storage_counters`` fixture in
``tests/conftest.py`` closes that. These tests run in file order: the first
counts, the second asserts it starts empty.
"""

from __future__ import annotations

from athenaeum.storage import (
    discard_counts,
    note_discard,
    note_vault_page,
    vault_page_counts,
)


class TestCountersDoNotLeakBetweenTests:
    def test_a_counts_vault_pages_and_discards(self) -> None:
        note_vault_page("vault")
        note_discard("rule")
        assert vault_page_counts() == {"vault": 1}
        assert discard_counts() == {"rule": 1}

    def test_b_following_test_starts_with_empty_counters(self) -> None:
        assert vault_page_counts() == {}
        assert discard_counts() == {}
