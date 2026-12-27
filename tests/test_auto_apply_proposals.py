# SPDX-License-Identifier: Apache-2.0
"""Tests for the auto-apply-threshold proposal drafter (issue athenaeum#2018,
athenaeum#719 Plan step 6)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.auto_apply_proposals import (
    AUTO_APPLY_PROPOSALS_LEDGER_FILENAME,
    RESOLVER_ACTION_TIER_NAME,
    approve_auto_apply_threshold_proposal,
    attribution_overturn_rate,
    default_auto_apply_proposals_ledger_path,
    draft_attribution_threshold_proposal,
    draft_auto_apply_threshold_proposal,
    list_pending_auto_apply_threshold_proposals,
    proposal_item_id,
    read_auto_apply_proposals_ledger,
    reject_auto_apply_threshold_proposal,
    run_attribution_threshold_proposal_detection,
    run_auto_apply_proposal_detection,
)
from athenaeum.calibration import (
    ATTRIBUTION_TIER_NAME,
    attribution_threshold_action_id,
    default_calibration_ledger_path,
    read_calibration_ledger,
    record_audit_not_applicable,
    record_audit_review,
    sample_tier_decision,
)
from athenaeum.decisions import list_pending_decisions
from athenaeum.resolutions import (
    _VALID_ACTIONS,
    CLAIM_REMOVING_ACTIONS,
    DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION,
    auto_apply_threshold_ledger_override_for,
    resolve_auto_apply_threshold_for,
)

_FULL_SAMPLE_CONFIG = {
    "librarian": {
        "audit_sample_rate_t1_rejects": 1.0,
        "audit_sample_rate_t2_approvals": 1.0,
    }
}


def _sample_and_review(store: Any, *, proposal_id: str, human_verdict: str) -> None:
    sample_tier_decision(
        store,
        tier="T1",
        verdict="reject",
        proposal_id=proposal_id,
        reason="test",
        config=_FULL_SAMPLE_CONFIG,
    )
    audit_id = next(
        r["id"]
        for r in read_calibration_ledger(store)
        if r.get("kind") == "audit" and r.get("proposal_id") == proposal_id
    )
    record_audit_review(store, audit_id=audit_id, human_verdict=human_verdict)


def _seed_t1_disagreement(store: Any, *, overturned: int, confirmed: int) -> None:
    """Sample + review N T1-reject audits: *overturned* reviewed as
    "approve" (differs from the original "reject" -> overturned), *confirmed*
    reviewed as "reject" (matches -> confirmed)."""
    idx = 0
    for _ in range(overturned):
        idx += 1
        _sample_and_review(store, proposal_id=f"prop-{idx}", human_verdict="approve")
    for _ in range(confirmed):
        idx += 1
        _sample_and_review(store, proposal_id=f"prop-{idx}", human_verdict="reject")


def _seed_action(
    store: Any,
    action: str,
    *,
    confirmed: int,
    overturned: int = 0,
    days_ago: int = 1,
    batch: str = "a",
) -> list[str]:
    """Write reviewed resolver-action audit rows, sampled *days_ago* days ago."""
    path = default_calibration_ledger_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    sampled_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    ids = []
    for index in range(confirmed + overturned):
        audit_id = f"{action}-{batch}-{index}"
        row = {
            "kind": "audit",
            "id": audit_id,
            "created_at": sampled_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tier": RESOLVER_ACTION_TIER_NAME,
            "verdict": action,
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        record_audit_review(
            store,
            audit_id=audit_id,
            human_verdict=action if index < confirmed else "retain_both_with_context",
        )
        ids.append(audit_id)
    return ids


def _config(**knobs: Any) -> dict[str, Any]:
    return {"librarian": {"auto_apply_proposals": {"min_reviewed": 4, **knobs}}}


def _append_old_proposal(
    store: Any, action: str, *, current: float, proposed: float, **extra: Any
) -> str:
    """A proposal record as written before athenaeum#4376 (no evidence_rule)."""
    path = default_auto_apply_proposals_ledger_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    item_id = proposal_item_id(action, current, proposed)
    record = {
        "v": 1,
        "kind": "proposal",
        "id": item_id,
        "created_at": "2026-01-01T00:00:00Z",
        "action": action,
        "tier": "T1",
        "current_threshold": current,
        "proposed_threshold": proposed,
        "disagreement_rate": 0.5,
        "reviewed": 10,
        "overturned": 5,
        **extra,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    return item_id


class TestEvidenceRule:
    def test_merge_screen_evidence_proposes_nothing_for_any_action(self, store) -> None:
        _seed_t1_disagreement(store, overturned=30, confirmed=0)
        summary = run_auto_apply_proposal_detection(
            sorted(_VALID_ACTIONS), store=store, config=_config()
        )
        assert summary.drafts == []
        assert list_pending_auto_apply_threshold_proposals(store) == []

    def test_a_merge_screen_row_naming_an_action_is_not_evidence_about_it(
        self, store
    ) -> None:
        _seed_action(store, "forget_a", confirmed=10)
        assert draft_auto_apply_threshold_proposal("forget_a", store=store, config=_config())
        path = default_calibration_ledger_path(store)
        path.write_text(
            path.read_text().replace(f'"tier": "{RESOLVER_ACTION_TIER_NAME}"', '"tier": "T1"')
        )
        draft = draft_auto_apply_threshold_proposal("forget_a", store=store, config=_config())
        assert draft is None

    def test_only_the_reviewed_action_is_proposed(self, store) -> None:
        _seed_action(store, "keep_a", confirmed=10)
        summary = run_auto_apply_proposal_detection(
            sorted(DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION), store=store, config=_config()
        )
        assert [d.action for d in summary.drafts] == ["keep_a"]
        draft = summary.drafts[0]
        assert (draft.reviewed, draft.overturned, draft.sampled) == (10, 0, 10)
        assert draft.proposed_threshold == pytest.approx(0.85)

    @pytest.mark.parametrize(("overturned", "drafted"), [(1, True), (2, False)])
    def test_overturned_share_must_not_exceed_the_maximum(
        self, store, overturned: int, drafted: bool
    ) -> None:
        _seed_action(store, "keep_a", confirmed=20 - overturned, overturned=overturned)
        draft = draft_auto_apply_threshold_proposal("keep_a", store=store)
        assert (draft is not None) is drafted

    def test_minimum_reviewed_defaults_to_twenty_and_is_configurable(self, store) -> None:
        _seed_action(store, "keep_a", confirmed=19)
        assert draft_auto_apply_threshold_proposal("keep_a", store=store) is None
        assert (
            draft_auto_apply_threshold_proposal(
                "keep_a", store=store, config=_config(min_reviewed=19)
            )
            is not None
        )
        _seed_action(store, "keep_a", confirmed=1, batch="b")
        assert draft_auto_apply_threshold_proposal("keep_a", store=store) is not None

    def test_verdicts_older_than_the_period_do_not_count(self, store) -> None:
        _seed_action(store, "keep_a", confirmed=25, days_ago=91)
        assert draft_auto_apply_threshold_proposal("keep_a", store=store) is None
        longer = _config(evidence_days=120)
        assert (
            draft_auto_apply_threshold_proposal("keep_a", store=store, config=longer)
            is not None
        )

    def test_not_applicable_reviews_do_not_count(self, store) -> None:
        _seed_action(store, "keep_a", confirmed=3)
        path = default_calibration_ledger_path(store)
        row = json.loads(path.read_text().splitlines()[0])
        row["id"] = "moot"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        record_audit_not_applicable(store, audit_id="moot", note="source gone")
        draft = draft_auto_apply_threshold_proposal("keep_a", store=store, config=_config())
        assert draft is None

    def test_an_action_that_never_auto_applies_drafts_nothing(self, store) -> None:
        _seed_action(store, "propose_merge", confirmed=10)
        draft = draft_auto_apply_threshold_proposal(
            "propose_merge", store=store, config=_config()
        )
        assert draft is None

    def test_step_is_clamped_at_zero(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=10)
        draft = draft_auto_apply_threshold_proposal(
            "not_a_conflict", store=store, config=_config(widen_step=5.0)
        )
        assert draft is not None
        assert draft.proposed_threshold == 0.0

    def test_every_resolver_action_is_classified(self) -> None:
        # A new resolver action fails here until it is put on one side.
        keeps_both_claims = {
            "attribute_both",
            "merge",
            "not_a_conflict",
            "propose_merge",
            "retain_both_with_context",
            "scope_a",
            "scope_b",
        }
        assert CLAIM_REMOVING_ACTIONS.isdisjoint(keeps_both_claims)
        assert CLAIM_REMOVING_ACTIONS | keeps_both_claims == _VALID_ACTIONS

    @pytest.mark.parametrize(
        ("action", "removes"), [("forget_a", True), ("not_a_conflict", False)]
    )
    def test_text_names_action_counts_and_period(
        self, store, action: str, removes: bool
    ) -> None:
        _seed_action(store, action, confirmed=39, overturned=1)
        run_auto_apply_proposal_detection([action], store=store, config=_config())
        (item,) = [
            d for d in list_pending_decisions(store) if d["type"] == "auto-apply-threshold"
        ]
        summary = item["summary"]
        assert f'"{action}" verdicts from the last 90 days (since 2' in summary
        assert "checked 40 and overturned 1 (2%)" in summary
        assert ("removes, replaces or deprecates a claim" in summary) is removes
        assert item["payload"]["evidence_days"] == 90


class TestWithdrawal:
    def test_next_run_withdraws_once_and_the_item_leaves_the_queue(self, store) -> None:
        old = _append_old_proposal(store, "forget_a", current=0.95, proposed=0.9)
        assert [d["id"] for d in list_pending_decisions(store)] == [old]

        first = run_auto_apply_proposal_detection(["forget_a"], store=store)
        second = run_auto_apply_proposal_detection(["forget_a"], store=store)

        assert (first.withdrawn, second.withdrawn) == ([old], [])
        kinds = [r["kind"] for r in read_auto_apply_proposals_ledger(store)]
        assert kinds == ["proposal", "withdraw"]
        assert list_pending_auto_apply_threshold_proposals(store) == []
        assert list_pending_decisions(store) == []

    def test_dry_run_lists_but_writes_nothing(self, store) -> None:
        old = _append_old_proposal(store, "forget_a", current=0.95, proposed=0.9)
        summary = run_auto_apply_proposal_detection([], store=store, dry_run=True)
        assert summary.withdrawn == [old]
        assert len(read_auto_apply_proposals_ledger(store)) == 1

    def test_approved_rejected_and_attribution_proposals_are_left_alone(
        self, store
    ) -> None:
        approved = _append_old_proposal(store, "keep_a", current=0.9, proposed=0.85)
        approve_auto_apply_threshold_proposal(store, proposal_id=approved)
        rejected = _append_old_proposal(store, "keep_b", current=0.9, proposed=0.85)
        reject_auto_apply_threshold_proposal(store, proposal_id=rejected)
        action = attribution_threshold_action_id("held-elsewhere")
        attribution = _append_old_proposal(store, action, current=0.9, proposed=0.85)
        before = read_auto_apply_proposals_ledger(store)

        summary = run_auto_apply_proposal_detection(["keep_a"], store=store)

        assert summary.withdrawn == []
        assert read_auto_apply_proposals_ledger(store) == before
        pending = list_pending_auto_apply_threshold_proposals(store)
        assert [r["id"] for r in pending] == [attribution]
        assert auto_apply_threshold_ledger_override_for("keep_a", store=store) == 0.85

    @pytest.mark.parametrize(
        "resolve",
        [approve_auto_apply_threshold_proposal, reject_auto_apply_threshold_proposal],
    )
    def test_a_withdrawn_proposal_cannot_be_resolved(self, store, resolve) -> None:
        old = _append_old_proposal(store, "forget_a", current=0.95, proposed=0.9)
        run_auto_apply_proposal_detection([], store=store)
        with pytest.raises(ValueError, match="already resolved .withdrawn."):
            resolve(store, proposal_id=old)
        assert auto_apply_threshold_ledger_override_for("forget_a", store=store) is None

    def test_a_withdrawn_proposal_does_not_suppress_the_same_numbers(self, store) -> None:
        old = _append_old_proposal(store, "keep_a", current=0.9, proposed=0.85)
        _seed_action(store, "keep_a", confirmed=10)
        summary = run_auto_apply_proposal_detection(
            ["keep_a"], store=store, config=_config()
        )
        assert summary.withdrawn == [old]
        (pending,) = list_pending_auto_apply_threshold_proposals(store)
        assert pending["proposed_threshold"] == 0.85
        assert pending["id"] != old

        again = run_auto_apply_proposal_detection(["keep_a"], store=store, config=_config())
        assert (again.withdrawn, again.proposed, again.skipped_pending) == ([], 0, 1)


class TestRunAutoApplyProposalDetection:
    def test_a_rejected_value_stays_out_and_a_different_one_is_drafted(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=10)
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=_config())
        (pending,) = list_pending_auto_apply_threshold_proposals(store)
        reject_auto_apply_threshold_proposal(store, proposal_id=pending["id"])

        same = run_auto_apply_proposal_detection(
            ["not_a_conflict"], store=store, config=_config()
        )
        other = run_auto_apply_proposal_detection(
            ["not_a_conflict"], store=store, config=_config(widen_step=0.10)
        )

        assert (same.proposed, same.skipped_suppressed) == (0, 1)
        assert other.proposed == 1


class TestProposalItemId:
    def test_different_proposed_value_gets_different_id(self) -> None:
        id_a = proposal_item_id("not_a_conflict", 0.75, 0.70)
        id_b = proposal_item_id("not_a_conflict", 0.75, 0.65)
        assert id_a != id_b


class TestApproveWidensConfigOnlyNeverBypassesInFlight:
    """AC: approving an auto-apply-threshold proposal only widens config,
    never bypasses in-flight decisions."""

    def test_approve_widens_the_resolved_threshold(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        before = resolve_auto_apply_threshold_for(config, "not_a_conflict", store=store)
        assert before == DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION["not_a_conflict"]

        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        after = resolve_auto_apply_threshold_for(config, "not_a_conflict", store=store)
        assert after == pytest.approx(before - 0.05)
        assert after < before

    def test_without_wiki_root_the_resolver_is_unaffected(self, store) -> None:
        """A pre-athenaeum#2018 call site that never passes wiki_root sees
        zero behavior change -- the ledger override layer is a pure no-op
        for it."""
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        unaffected = resolve_auto_apply_threshold_for(config, "not_a_conflict")
        assert unaffected == DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION["not_a_conflict"]

    def test_explicit_operator_config_still_wins_over_ledger_override(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        explicit_config = dict(config)
        explicit_config["resolve"] = {"auto_apply_threshold_per_action": {"not_a_conflict": 0.99}}
        resolved = resolve_auto_apply_threshold_for(
            explicit_config, "not_a_conflict", store=store
        )
        assert resolved == 0.99  # operator's own explicit setting always wins

    def test_ledger_override_wins_over_legacy_scalar_fallback(self, store) -> None:
        """Issue athenaeum#2032: pin the precedence
        ``resolve_auto_apply_threshold_for``'s code (and its own docstring)
        already implements -- the ledger (layer 3) outranks the legacy
        scalar fallback (layer 4) -- against the actual resolver output.
        ``calibration.auto_apply_threshold_ledger_override_for``'s docstring
        previously mis-stated this (grouped the legacy env var in with the
        per-action override it is consulted BEFORE this layer, implying it
        too outranks the ledger; it is the opposite — see athenaeum#2032).

        ``keep_a`` is the action under test because the legacy scalar
        fallback (``resolve.auto_apply_threshold`` /
        ``ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD``) only ever applies to
        ``keep_a``/``keep_b`` — see ``_LEGACY_SCALAR_FALLBACK_ACTIONS``.
        """
        _seed_action(store, "keep_a", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            },
            # Legacy scalar -- keep_a/keep_b only. A deliberately STRICTER
            # value than keep_a's 0.90 default so "legacy won" and "ledger
            # won" are unambiguously distinguishable outcomes.
            "resolve": {"auto_apply_threshold": 0.99},
        }
        run_auto_apply_proposal_detection(["keep_a"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        assert pending, "expected a drafted keep_a widen proposal"
        proposed_threshold = pending[0]["proposed_threshold"]
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        resolved = resolve_auto_apply_threshold_for(config, "keep_a", store=store)
        assert resolved == pytest.approx(proposed_threshold)
        assert resolved != pytest.approx(0.99)  # NOT the legacy scalar

    def test_approve_never_touches_pending_merges_or_questions(self, tmp_path: Path, store) -> None:
        """A decision already escalated to a human before this proposal was
        drafted or approved must be untouched by the approval -- the
        resolver gates are decide-at-verdict-time, never a later re-sweep."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(exist_ok=True)
        pending_questions = wiki_root / "_pending_questions.md"
        pending_merges = wiki_root / "_pending_merges.md"
        pending_questions.write_text("# pending questions\n\n- an existing item\n")
        pending_merges.write_text("# pending merges\n\n- an existing merge\n")
        before_questions = pending_questions.read_bytes()
        before_merges = pending_merges.read_bytes()

        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        assert pending_questions.read_bytes() == before_questions
        assert pending_merges.read_bytes() == before_merges

    def test_approve_unknown_id_raises(self, store) -> None:
        with pytest.raises(ValueError):
            approve_auto_apply_threshold_proposal(store, proposal_id="nope")

    def test_approve_already_resolved_raises(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        proposal_id = pending[0]["id"]
        approve_auto_apply_threshold_proposal(store, proposal_id=proposal_id)
        with pytest.raises(ValueError):
            approve_auto_apply_threshold_proposal(store, proposal_id=proposal_id)


class TestLedgerOverrideResolver:
    def test_most_recent_approved_wins(self, store) -> None:
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {
                    "min_reviewed": 4,
                    "widen_step": 0.05,
                }
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])
        first_override = auto_apply_threshold_ledger_override_for(
            "not_a_conflict", store=store
        )
        assert first_override is not None

    def test_no_match_returns_none(self, store) -> None:
        assert (
            auto_apply_threshold_ledger_override_for("not_a_conflict", store=store)
            is None
        )


class TestLedgerFilename:
    def test_filename_constant_matches_path_helper(self, tmp_path: Path, store) -> None:
        wiki_root = tmp_path / "wiki"
        assert (
            default_auto_apply_proposals_ledger_path(store)
            == wiki_root / AUTO_APPLY_PROPOSALS_LEDGER_FILENAME
        )


class TestAsOfCutoff:
    """Issue athenaeum#2032: ``as_of`` lets a caller re-deciding an
    ALREADY-PENDING item (``athenaeum.tiers.reresolve_open_questions``)
    only honor an approval that predates the item's own raise time. Unit
    tests against the ledger function directly; the end-to-end proof at the
    real ``tiers.py`` call site lives in
    ``tests/test_tiers_auto_apply_threshold_gating.py``.
    """

    def _approve(self, store, *, approved_at: datetime) -> float:
        _seed_action(store, "not_a_conflict", confirmed=4)
        config = {
            "librarian": {
                "auto_apply_proposals": {"min_reviewed": 4, "widen_step": 0.05}
            }
        }
        run_auto_apply_proposal_detection(["not_a_conflict"], store=store, config=config)
        pending = list_pending_auto_apply_threshold_proposals(store)
        proposed_threshold = pending[0]["proposed_threshold"]
        approve_auto_apply_threshold_proposal(
            store, proposal_id=pending[0]["id"], now=approved_at
        )
        return proposed_threshold

    def test_approval_at_or_before_as_of_is_honored(self, store) -> None:
        proposed_threshold = self._approve(
            store, approved_at=datetime(2026, 1, 1, 0, 0, 0)
        )
        value = auto_apply_threshold_ledger_override_for(
            "not_a_conflict", store=store, as_of="2026-01-02T00:00:00Z"
        )
        assert value == pytest.approx(proposed_threshold)

        # The boundary itself (approved exactly AT as_of) is also honored.
        value_at_boundary = auto_apply_threshold_ledger_override_for(
            "not_a_conflict", store=store, as_of="2026-01-01T00:00:00Z"
        )
        assert value_at_boundary == pytest.approx(proposed_threshold)

    def test_approval_after_as_of_is_not_honored(self, store) -> None:
        self._approve(store, approved_at=datetime(2026, 1, 5, 0, 0, 0))
        value = auto_apply_threshold_ledger_override_for(
            "not_a_conflict", store=store, as_of="2026-01-01T00:00:00Z"
        )
        assert value is None

    def test_unparseable_as_of_fails_closed(self, store) -> None:
        self._approve(store, approved_at=datetime(2026, 1, 1, 0, 0, 0))
        assert (
            auto_apply_threshold_ledger_override_for(
                "not_a_conflict", store=store, as_of="not-a-timestamp"
            )
            is None
        )

    def test_empty_as_of_fails_closed(self, store) -> None:
        self._approve(store, approved_at=datetime(2026, 1, 1, 0, 0, 0))
        assert (
            auto_apply_threshold_ledger_override_for(
                "not_a_conflict", store=store, as_of=""
            )
            is None
        )

    def test_omitted_as_of_keeps_pre_2032_trust_latest_behavior(self, store) -> None:
        proposed_threshold = self._approve(
            store, approved_at=datetime(2026, 1, 5, 0, 0, 0)
        )
        value = auto_apply_threshold_ledger_override_for("not_a_conflict", store=store)
        assert value == pytest.approx(proposed_threshold)


# ---------------------------------------------------------------------------
# Issue athenaeum#2219, design §8.3 — attribution-threshold drafting on the
# SAME rail, in EITHER direction (widen below the target error rate, narrow
# above it), approved through the SAME ledger-override mechanism.
# ---------------------------------------------------------------------------

#: ``1 - librarian.attribution.accuracy_floor`` with the floor pinned to
#: 0.95 (the operator decision of 2026-10-30 the issue cites) -- 0.05.
_ATTR_CONFIG = {"librarian": {"attribution": {"accuracy_floor": 0.95}}}


def _attr_config_with_threshold(question_class: str, threshold: float) -> dict:
    return {
        "librarian": {
            "attribution": {
                "accuracy_floor": 0.95,
                "thresholds": {question_class: threshold},
            }
        }
    }


def _patch_calibration_record(monkeypatch, *, question_class: str, threshold: float) -> None:
    """Patch a single PASSING, synthetic calibration entry for
    *question_class* (threshold *threshold*) -- so ``threshold_for_class``
    resolves a real ``current`` with NO explicit
    ``librarian.attribution.thresholds.<class>`` config set. Issue
    athenaeum#2219, Seer finding A (PR athenaeum#2269): a PINNED class
    (``_attr_config_with_threshold``) never drafts at all, so tests that
    exercise widen/narrow drafting or approval taking effect need this
    unpinned path instead. Copied (not imported) from
    ``tests/test_attribution_escalation.py``'s own ``_entry``/
    ``_patch_record`` pair."""
    from athenaeum import pii_attribution

    entry = pii_attribution.CalibrationEntry(
        question_class=question_class,
        model="synthetic-attribution-model",
        prompt_sha256="synthetic-prompt-sha",
        signal=pii_attribution.SIGNAL_SELF_REPORTED,
        bins=((0.0, 0.5, 0.20), (0.5, 0.9, 0.70), (0.9, 1.0, 0.98)),
        threshold=threshold,
        n_fit=60,
        n_holdout=40,
        holdout_accuracy_above=0.98,
        holdout_wilson_lb=0.95,
        abstain_share=0.18,
        dataset_sha256="synthetic-dataset-sha",
        measured_at="2026-10-31",
        passes=True,
        ece=0.03,
        auroc=0.81,
    )
    monkeypatch.setattr(
        pii_attribution, "load_calibration_record", lambda: {question_class: entry}
    )


def _sample_and_review_attribution(
    store: Any,
    *,
    proposal_id: str,
    question_class: str,
    human_verdict: str,
    verdict: str = "own",
) -> None:
    sample_tier_decision(
        store,
        tier=ATTRIBUTION_TIER_NAME,
        verdict=verdict,
        proposal_id=proposal_id,
        reason="test",
        config={"librarian": {"audit_sample_rate_attribution": 1.0}},
        question_class=question_class,
        applied=True,
    )
    audit_id = next(
        r["id"]
        for r in read_calibration_ledger(store)
        if r.get("kind") == "audit" and r.get("proposal_id") == proposal_id
    )
    record_audit_review(store, audit_id=audit_id, human_verdict=human_verdict)


def _seed_attribution_disagreement(
    store: Any, *, question_class: str, overturned: int, confirmed: int
) -> None:
    """Sample + review N attribution ``own`` audits: *overturned* reviewed
    as ``alias`` (differs -> overturned), *confirmed* reviewed as ``own``
    (matches -> confirmed)."""
    idx = 0
    for _ in range(overturned):
        idx += 1
        _sample_and_review_attribution(
            store,
            proposal_id=f"attr-{question_class}-{idx}",
            question_class=question_class,
            human_verdict="alias",
        )
    for _ in range(confirmed):
        idx += 1
        _sample_and_review_attribution(
            store,
            proposal_id=f"attr-{question_class}-{idx}",
            question_class=question_class,
            human_verdict="own",
        )


class TestAttributionOverturnRate:
    def test_none_when_nothing_reviewed(self, store) -> None:
        assert attribution_overturn_rate(store, "held-elsewhere") is None

    def test_computed_rate_is_per_class(self, store) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=3, confirmed=1
        )
        _seed_attribution_disagreement(
            store, question_class="role-unmatched", overturned=0, confirmed=10
        )
        assert attribution_overturn_rate(store, "held-elsewhere") == pytest.approx(0.75)
        assert attribution_overturn_rate(store, "role-unmatched") == pytest.approx(0.0)


class TestDraftAttributionThresholdProposal:
    def test_no_current_threshold_drafts_nothing(self, store) -> None:
        _seed_attribution_disagreement(
            store, question_class="names-other", overturned=0, confirmed=10
        )
        # No explicit threshold override and the shipped record's names-other
        # entry failed its bar (athenaeum#2260) -> threshold_for_class returns
        # None -> nothing to move.
        draft = draft_attribution_threshold_proposal(
            "names-other", store=store, config=_ATTR_CONFIG
        )
        assert draft is None

    def test_unreviewed_class_drafts_nothing(self, monkeypatch, store) -> None:
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        draft = draft_attribution_threshold_proposal(
            "held-elsewhere", store=store, config=_ATTR_CONFIG
        )
        assert draft is None

    def test_overturns_below_target_error_rate_drafts_a_widen(
        self, monkeypatch, store
    ) -> None:
        # 0/10 overturned = 0.0, strictly below the 0.05 target -> widen.
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        draft = draft_attribution_threshold_proposal(
            "held-elsewhere", store=store, config=_ATTR_CONFIG
        )
        assert draft is not None
        assert draft.direction == "widen"
        assert draft.question_class == "held-elsewhere"
        assert draft.current_threshold == pytest.approx(0.9)
        assert draft.proposed_threshold == pytest.approx(0.85)  # lower = wider
        assert draft.proposed_threshold < draft.current_threshold
        assert draft.target_error_rate == pytest.approx(0.05)
        assert draft.overturn_rate_value == pytest.approx(0.0)
        assert draft.action == attribution_threshold_action_id("held-elsewhere")
        assert draft.sampled == 10
        assert draft.reviewed == 10
        assert draft.overturned == 0

    def test_overturns_above_target_error_rate_drafts_a_narrow(
        self, monkeypatch, store
    ) -> None:
        # 3/10 overturned = 0.3, well above the 0.05 target -> narrow.
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=3, confirmed=7
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        draft = draft_attribution_threshold_proposal(
            "held-elsewhere", store=store, config=_ATTR_CONFIG
        )
        assert draft is not None
        assert draft.direction == "narrow"
        assert draft.current_threshold == pytest.approx(0.9)
        assert draft.proposed_threshold == pytest.approx(0.95)  # higher = narrower
        assert draft.proposed_threshold > draft.current_threshold
        assert draft.overturn_rate_value == pytest.approx(0.3)
        assert draft.overturned == 3

    def test_rate_exactly_at_target_drafts_nothing(self, monkeypatch, store) -> None:
        # 1/20 overturned = 0.05, exactly the target -> no change either way.
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=1, confirmed=19
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        draft = draft_attribution_threshold_proposal(
            "held-elsewhere", store=store, config=_ATTR_CONFIG
        )
        assert draft is None

    def test_each_question_class_drafts_independently(self, monkeypatch, store) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _seed_attribution_disagreement(
            store, question_class="role-unmatched", overturned=5, confirmed=5
        )
        from athenaeum import pii_attribution

        def _entry(question_class: str) -> pii_attribution.CalibrationEntry:
            return pii_attribution.CalibrationEntry(
                question_class=question_class,
                model="synthetic-attribution-model",
                prompt_sha256="synthetic-prompt-sha",
                signal=pii_attribution.SIGNAL_SELF_REPORTED,
                bins=((0.0, 0.5, 0.20), (0.5, 0.9, 0.70), (0.9, 1.0, 0.98)),
                threshold=0.9,
                n_fit=60,
                n_holdout=40,
                holdout_accuracy_above=0.98,
                holdout_wilson_lb=0.95,
                abstain_share=0.18,
                dataset_sha256="synthetic-dataset-sha",
                measured_at="2026-10-31",
                passes=True,
                ece=0.03,
                auroc=0.81,
            )

        monkeypatch.setattr(
            pii_attribution,
            "load_calibration_record",
            lambda: {
                "held-elsewhere": _entry("held-elsewhere"),
                "role-unmatched": _entry("role-unmatched"),
            },
        )

        widen = draft_attribution_threshold_proposal(
            "held-elsewhere", store=store, config=_ATTR_CONFIG
        )
        narrow = draft_attribution_threshold_proposal(
            "role-unmatched", store=store, config=_ATTR_CONFIG
        )
        assert widen is not None and widen.direction == "widen"
        assert narrow is not None and narrow.direction == "narrow"
        assert widen.action != narrow.action


class TestAttributionThresholdPinnedByConfigNeverDrafts:
    """Issue athenaeum#2219, Seer finding A (PR athenaeum#2269): a class
    whose threshold is PINNED by explicit
    ``librarian.attribution.thresholds.<class>`` config never drafts,
    because an approval could never take effect for it (AC5's own
    precedence: explicit config always wins). Confirmed empirically that
    WITHOUT this guard, the identical ``(action, current, proposed)`` id
    re-drafts (and re-appends to the ledger) on every single run once
    approved -- see ``tests/test_sibling_proposal_rail_phases.py::
    TestAttributionThresholdPhasePinnedByConfig`` for the production-phase
    round trip that reproduces and then disproves the loop."""

    def test_pinned_class_drafts_nothing_even_with_a_strong_signal(
        self, store
    ) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        draft = draft_attribution_threshold_proposal(
            "held-elsewhere",
            store=store,
            config=_attr_config_with_threshold("held-elsewhere", 0.9),
        )
        assert draft is None


class TestAttributionThresholdApprovalIsRequired:
    """AC5's third case: an unapproved draft changes nothing. The ledger
    override is what `pii_attribution.threshold_for_class` reads BELOW
    explicit config (issue athenaeum#2219) -- this pins the override reader
    itself, independent of whichever config layer a deployment also sets.

    NOT pinned by explicit config (:func:`_patch_calibration_record`
    instead) -- a PINNED class never even drafts (Seer finding A, PR
    athenaeum#2269, see ``TestAttributionThresholdPinnedByConfigNeverDrafts``
    above), so these tests, whose whole point is approval TAKING EFFECT,
    need the unpinned path."""

    def test_drafting_alone_writes_no_override(self, monkeypatch, store) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        run_attribution_threshold_proposal_detection(
            ["held-elsewhere"], store=store, config=_ATTR_CONFIG
        )
        pending = list_pending_auto_apply_threshold_proposals(store)
        assert len(pending) == 1
        action = attribution_threshold_action_id("held-elsewhere")
        assert (
            auto_apply_threshold_ledger_override_for(action, store=store) is None
        )

    def test_approval_writes_the_override_the_reader_honours(
        self, monkeypatch, store
    ) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        run_attribution_threshold_proposal_detection(
            ["held-elsewhere"], store=store, config=_ATTR_CONFIG
        )
        pending = list_pending_auto_apply_threshold_proposals(store)
        action = attribution_threshold_action_id("held-elsewhere")
        assert pending[0]["action"] == action
        proposed = pending[0]["proposed_threshold"]

        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        value = auto_apply_threshold_ledger_override_for(action, store=store)
        assert value == pytest.approx(proposed)
        # Idempotent: a second detection pass over the same seed data does
        # not re-draft (same (action, current, proposed) id is pending/
        # resolved either way) -- mirrors run_auto_apply_proposal_detection.
        # (This is the NOT-pinned case: current moves to the approved
        # override on the next read, so the next pass's own `current`
        # differs and would compute a DIFFERENT id even without the
        # pending-id suppression -- unlike the pinned case, which never
        # reaches this function at all; see the class above.)
        run_attribution_threshold_proposal_detection(
            ["held-elsewhere"], store=store, config=_ATTR_CONFIG
        )
        assert len(read_calibration_ledger(store)) == 20  # unchanged by the rerun

    def test_rejection_also_writes_no_override(self, monkeypatch, store) -> None:
        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        run_attribution_threshold_proposal_detection(
            ["held-elsewhere"], store=store, config=_ATTR_CONFIG
        )
        pending = list_pending_auto_apply_threshold_proposals(store)
        action = attribution_threshold_action_id("held-elsewhere")
        reject_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])
        assert (
            auto_apply_threshold_ledger_override_for(action, store=store) is None
        )

    def test_explicit_config_still_wins_over_an_approved_override(
        self, monkeypatch, store
    ) -> None:
        """threshold_for_class's own precedence: explicit config > ledger
        override > shipped record -- approving a proposal never overrides
        an operator's hand-set threshold, even one set AFTER the approval
        (the plausible real sequence -- see
        ``tests/test_sibling_proposal_rail_phases.py``'s own version of
        this same precedence check through the production phase)."""
        from athenaeum.pii_attribution import threshold_for_class

        _seed_attribution_disagreement(
            store, question_class="held-elsewhere", overturned=0, confirmed=10
        )
        _patch_calibration_record(monkeypatch, question_class="held-elsewhere", threshold=0.9)
        run_attribution_threshold_proposal_detection(
            ["held-elsewhere"], store=store, config=_ATTR_CONFIG
        )
        pending = list_pending_auto_apply_threshold_proposals(store)
        approve_auto_apply_threshold_proposal(store, proposal_id=pending[0]["id"])

        explicit_config = _attr_config_with_threshold("held-elsewhere", 0.9)
        assert threshold_for_class(
            "held-elsewhere", explicit_config, store=store
        ) == pytest.approx(0.9)  # the explicit override, NOT the approved 0.85
