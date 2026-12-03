# SPDX-License-Identifier: Apache-2.0
"""Policy-pack-edit proposal ledger-reader and decision-queue tests (athenaeum#719 Plan step 6)."""

from __future__ import annotations

import json
from pathlib import Path

from athenaeum.decision_answers import VALID_DECISION_TYPES
from athenaeum.decision_framing import ANSWERABLE_AS, answerable_as
from athenaeum.policy_pack_edit_proposals import (
    default_policy_pack_edit_proposals_ledger_path,
    read_policy_pack_edit_proposals_ledger,
)
from athenaeum.verdict_effects import AUTO_APPLY_OPERATIONS


def _diff() -> dict:
    return {
        "memory_class": "fact",
        "data_class": "contact",
        "jurisdiction": "us",
        "old_action": "store-off-corpus",
        "new_action": "refuse-write",
    }


def _write_proposal(wiki_root: Path) -> None:
    """Seed the ledger directly: nothing in src/ writes it any more."""
    record = {
        "v": 1,
        "kind": "proposal",
        "id": "abc123",
        "created_at": "2026-10-08T00:00:00Z",
        "pack_name": "us-default",
        "proposed_diff": _diff(),
        "rationale": "tighten gate",
    }
    default_policy_pack_edit_proposals_ledger_path(wiki_root).write_text(
        json.dumps(record) + "\n", encoding="utf-8"
    )


class TestMisrouteGuard:
    """AC: policy-pack-edit is proposal-only, never auto-applied; the only
    path to an effective change is a future human 'approve' answer.
    """

    def test_not_in_answerable_as(self) -> None:
        assert "policy-pack-edit" not in ANSWERABLE_AS
        assert answerable_as("policy-pack-edit") is None

    def test_not_a_valid_inbound_decision_answer_type(self) -> None:
        assert "policy-pack-edit" not in VALID_DECISION_TYPES

    def test_not_an_auto_apply_operation(self) -> None:
        """auto_apply.py / verdict_effects.py's auto-apply vocabulary is
        keyed on comparator VERDICTS, not decision-queue TYPES -- this
        string can never appear there structurally. Asserted directly so
        the invariant is not just structural but tested.
        """
        assert "policy-pack-edit" not in AUTO_APPLY_OPERATIONS


class TestLedgerTolerance:
    def test_read_tolerates_torn_trailing_line(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ledger_path = default_policy_pack_edit_proposals_ledger_path(wiki_root)
        ledger_path.write_text(
            '{"v": 1, "kind": "proposal", "id": "a"}\n{"v": 1, "kind": "pro', encoding="utf-8"
        )
        records = read_policy_pack_edit_proposals_ledger(wiki_root)
        assert len(records) == 1
        assert records[0]["id"] == "a"


class TestQueueVisibility:
    def test_policy_pack_edit_proposal_to_decision_shape(self) -> None:
        from athenaeum.decisions import policy_pack_edit_proposal_to_decision

        rec = {
            "id": "abc123",
            "created_at": "2026-10-08T00:00:00Z",
            "pack_name": "us-default",
            "proposed_diff": _diff(),
            "rationale": "tighten gate",
        }
        item = policy_pack_edit_proposal_to_decision(rec)
        assert item["type"] == "policy-pack-edit"
        assert item["confidence"] is None
        assert "us-default" in item["summary"]
        assert item["payload"]["pack_name"] == "us-default"

    def test_proposal_reaches_list_pending_decisions(self, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        _write_proposal(wiki_root)

        items = list_pending_decisions(wiki_root)
        pp_items = [i for i in items if i["type"] == "policy-pack-edit"]
        assert len(pp_items) == 1
        assert pp_items[0]["payload"]["pack_name"] == "us-default"

    def test_restricted_caller_never_sees_policy_pack_edit_items(self, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        _write_proposal(wiki_root)

        items = list_pending_decisions(wiki_root, caller_audience=set())
        assert not [i for i in items if i["type"] == "policy-pack-edit"]
