# SPDX-License-Identifier: Apache-2.0
"""The stuck ledger drops entries escalated against a retired error class
(athenaeum#1597 AC1 item 3).

The person-rewrite guard that raised ``PersonNeverLLMRewriteError`` is gone;
a live ledger can still carry entries naming it, and those files must be
re-attempted rather than left escalated forever.
"""

from __future__ import annotations

import json
from pathlib import Path


class TestStuckLedgerDropsRetiredPersonRefusals:
    """athenaeum#1597 AC1 item 3: the 305 pre-existing
    ``PersonNeverLLMRewriteError`` entries in a live stuck ledger must be
    cleared so those files are re-attempted, rather than left escalated
    forever against a refusal that no longer exists in the code.

    Mechanism chosen (see the PR body for the alternatives considered): a
    ledger-LOAD-time drop in :func:`athenaeum.stuck_ledger.load_stuck_ledger`
    of any entry whose ``last_error`` names a retired class, rather than a
    one-off migration script run once against the live
    ``~/knowledge/wiki/_stuck_files.json``. This is exercised here directly
    against the leaf function (offline, no real ledger touched) rather than
    against the live host file, per this lane's build-environment scope.
    """

    def test_a_retired_last_error_entry_is_dropped_on_load(self, store, tmp_path: Path) -> None:
        from athenaeum.stuck_ledger import STUCK_MANIFEST_NAME, load_stuck_ledger

        wiki = tmp_path / "wiki"
        wiki.mkdir(exist_ok=True)
        (wiki / STUCK_MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "updated": "2026-09-10T00:00:00Z",
                    "files": {
                        "sessions/retired-refusal.md": {
                            "failures": 3,
                            "hash": "deadbeef",
                            "escalated": True,
                            "last_error": "PersonNeverLLMRewriteError",
                            "last_failed": "2026-09-10T00:00:00Z",
                            "first_failed": "2026-09-01T00:00:00Z",
                        },
                        "sessions/still-broken.md": {
                            "failures": 3,
                            "hash": "cafef00d",
                            "escalated": True,
                            "last_error": "BadRequestError",
                            "last_failed": "2026-09-10T00:00:00Z",
                            "first_failed": "2026-09-01T00:00:00Z",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        ledger = load_stuck_ledger(store)

        assert "sessions/retired-refusal.md" not in ledger, (
            "a PersonNeverLLMRewriteError entry must be dropped at load time "
            "so the file is re-attempted, not left escalated against a "
            "refusal that no longer exists (athenaeum#1597 AC1)"
        )
        assert "sessions/still-broken.md" in ledger, (
            "an entry escalated against a real, still-existing error class "
            "must NOT be dropped -- only the retired-class entries are"
        )
