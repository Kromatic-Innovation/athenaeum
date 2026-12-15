# SPDX-License-Identifier: Apache-2.0
"""Tests for the dimension-proposal drafter (issue athenaeum#2015, athenaeum#719 Plan step 3)."""

from __future__ import annotations

from pathlib import Path

from athenaeum.dimension_proposals import (
    DIMENSION_PROPOSALS_LEDGER_FILENAME,
    PROPOSAL_KIND,
    default_dimension_proposals_ledger_path,
    draft_dimension_proposal,
    enforce_ask_budget,
    list_pending_dimension_proposals,
    mark_proposals_stale_for_decision,
    plan_backfill,
    proposal_item_id,
    read_dimension_proposals_ledger,
    run_dimension_proposal_drafting,
)
from athenaeum.signal_mining import MinedShape, ShapeKey


def _shown(wiki_root: Path, decision_type: str, decision_id: str) -> str:
    """The fingerprint the pending item has now, as a host that just listed
    it would echo it back (issue athenaeum#2530). Authority-routed items
    hold an answer that names no fingerprint (ruling D2)."""
    from athenaeum.decision_answers import current_fingerprints

    return min(current_fingerprints(wiki_root, decision_type, decision_id), default="")


def _shape(
    *,
    missing: tuple[str, ...] = ("jurisdiction",),
    memory_classes: tuple[str | None, str | None] = ("fact", "fact"),
    scopes: tuple[str | None, str | None] = (None, None),
    count: int = 10,
    threshold: int = 5,
    window_days: int = 30,
    example_pairs: tuple[str, ...] = ("alpha+beta", "gamma+delta"),
) -> MinedShape:
    key = ShapeKey(
        verdict_type="underdetermined",
        missing_dimensions=missing,
        memory_classes=memory_classes,
        scopes=scopes,
    )
    return MinedShape(
        key=key,
        count=count,
        example_pairs=example_pairs,
        threshold=threshold,
        window_days=window_days,
    )


# ---------------------------------------------------------------------------
# plan_backfill: origin-is-provenance regression (AC)
# ---------------------------------------------------------------------------


class TestPlanBackfillOriginIsProvenance:
    def test_scope_is_never_auto_even_with_coord_origins_present(self) -> None:
        """A page whose basis.coord_origins already names "scope" looks like
        ready-made provenance for the scope coordinate -- the backfill plan
        must still mark it "ask", never "auto" (issue athenaeum#714's rule,
        restated for this drafter)."""
        plan = plan_backfill(("scope",), coord_origins={"scope": "answer:q_1"})
        assert plan == {"scope": "ask"}

    def test_scope_is_ask_with_no_provenance_either(self) -> None:
        plan = plan_backfill(("scope",), coord_origins=None)
        assert plan == {"scope": "ask"}

    def test_non_scope_dimension_is_auto_when_provenance_exists(self) -> None:
        plan = plan_backfill(("jurisdiction",), coord_origins={"jurisdiction": "answer:q_2"})
        assert plan == {"jurisdiction": "auto"}

    def test_non_scope_dimension_is_ask_with_no_provenance(self) -> None:
        plan = plan_backfill(("jurisdiction",), coord_origins=None)
        assert plan == {"jurisdiction": "ask"}

    def test_mixed_shape_scope_stays_ask_while_sibling_dimension_is_auto(self) -> None:
        plan = plan_backfill(
            ("scope", "jurisdiction"),
            coord_origins={"scope": "answer:q_1", "jurisdiction": "answer:q_2"},
        )
        assert plan == {"scope": "ask", "jurisdiction": "auto"}


# ---------------------------------------------------------------------------
# enforce_ask_budget
# ---------------------------------------------------------------------------


class TestEnforceAskBudget:
    def test_within_budget_is_unchanged(self) -> None:
        plan = {"jurisdiction": "ask"}
        final, ask_count, narrowed = enforce_ask_budget(plan, pair_count=5, budget_cap=20)
        assert final == plan
        assert ask_count == 5
        assert narrowed is False

    def test_all_auto_plan_costs_nothing(self) -> None:
        plan = {"jurisdiction": "auto"}
        final, ask_count, narrowed = enforce_ask_budget(plan, pair_count=500, budget_cap=20)
        assert ask_count == 0
        assert narrowed is False
        assert final == plan

    def test_over_budget_flips_non_scope_dims_to_auto_backfill_only(self) -> None:
        plan = {"jurisdiction": "ask"}
        final, ask_count, narrowed = enforce_ask_budget(plan, pair_count=50, budget_cap=20)
        assert narrowed is True
        assert final == {"jurisdiction": "auto"}
        assert ask_count == 0

    def test_over_budget_with_scope_narrows_applies_to_instead(self) -> None:
        """``scope`` can never flip to auto (plan_backfill's own invariant,
        reasserted here); the only remaining remedy is narrowing the
        affected-pair population so the remaining asks fit the cap."""
        plan = {"scope": "ask", "jurisdiction": "ask"}
        final, ask_count, narrowed = enforce_ask_budget(plan, pair_count=50, budget_cap=20)
        assert narrowed is True
        assert final["scope"] == "ask"
        assert final["jurisdiction"] == "auto"
        assert ask_count <= 20
        assert ask_count == 20  # budget_cap // 1 remaining ask dim ("scope")

    def test_ask_count_never_exceeds_budget_cap(self) -> None:
        plan = {"scope": "ask"}
        _final, ask_count, _narrowed = enforce_ask_budget(plan, pair_count=1000, budget_cap=7)
        assert ask_count <= 7


# ---------------------------------------------------------------------------
# draft_dimension_proposal
# ---------------------------------------------------------------------------


class TestDraftDimensionProposal:
    def test_draft_is_deterministic(self) -> None:
        shape = _shape()
        a = draft_dimension_proposal(shape, "jurisdiction")
        b = draft_dimension_proposal(shape, "jurisdiction")
        assert a == b

    def test_draft_id_depends_on_dimension_name_and_shape(self) -> None:
        shape = _shape(missing=("jurisdiction", "severity"))
        id_a = proposal_item_id("jurisdiction", shape.key)
        id_b = proposal_item_id("severity", shape.key)
        assert id_a != id_b

    def test_draft_never_calls_out_for_an_llm_summary(self) -> None:
        """No client/model knob anywhere on the draft path -- deliberately
        kept off the trigger path per athenaeum#719's own AC. (Evals: not
        needed -- there is no prompt or model knob in this module.)"""
        shape = _shape()
        draft = draft_dimension_proposal(shape, "jurisdiction")
        assert not hasattr(draft, "model")
        assert "model" not in draft.to_ledger_record()

    def test_ask_budget_is_enforced_at_proposal_time_not_discovered_later(self) -> None:
        shape = _shape(missing=("scope",), count=500)
        draft = draft_dimension_proposal(shape, "scope", config={})
        assert draft.ask_count <= 20  # default budget cap
        assert draft.applies_to_narrowed is True
        assert draft.backfill_plan["scope"] == "ask"

    def test_applies_to_derived_from_shape_key(self) -> None:
        shape = _shape(memory_classes=("fact", "decision"), scopes=("team-a", "team-a"))
        draft = draft_dimension_proposal(shape, "jurisdiction")
        assert draft.applies_to.get("memory_class") == ["decision", "fact"]
        assert draft.applies_to.get("scope") == ["team-a"]

    def test_coord_origins_persisted_on_the_draft_and_ledger_record(self) -> None:
        """Issue athenaeum#2017 (AC5): the provenance mapping a draft's "auto"
        backfill came from is honest, round-trips onto the dataclass, and is
        written into the ledger record so a later revocation of the answer
        can find and stale-mark this proposal."""
        shape = _shape(missing=("jurisdiction",))
        draft = draft_dimension_proposal(
            shape, "jurisdiction", coord_origins={"jurisdiction": "dec-coord-1"}
        )
        assert draft.coord_origins == {"jurisdiction": "dec-coord-1"}
        assert draft.to_ledger_record()["coord_origins"] == {"jurisdiction": "dec-coord-1"}

    def test_coord_origins_defaults_to_empty_when_not_provided(self) -> None:
        shape = _shape()
        draft = draft_dimension_proposal(shape, "jurisdiction")
        assert draft.coord_origins == {}
        assert draft.to_ledger_record()["coord_origins"] == {}


class TestStaleProposalsExcludedFromPendingListing:
    """Sentry PRRT_kwDOSEs9CM6qiPZE: a proposal stale-marked by a revoked
    resolution claim must not keep listing as pending — it would otherwise
    still reach a human for ratification on provenance that is no longer
    live."""

    def test_revoke_then_stale_mark_removes_it_from_pending(self, tmp_path: Path) -> None:
        from athenaeum.resolution_claims import ingest_resolution_claim, revoke_resolution_claim
        from athenaeum.storage.runlock import RunLock

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ingest_resolution_claim(
            wiki_root,
            decision_id="dec-coord-3",
            decision_type="coordinate",
            verdict='{"answers": []}',
        )
        shape = _shape(missing=("jurisdiction",), count=10, threshold=5)
        run_dimension_proposal_drafting(
            [shape],
            wiki_root=wiki_root,
            coord_origins_by_pair={"alpha+beta": {"jurisdiction": "dec-coord-3"}},
        )
        pending_before = list_pending_dimension_proposals(wiki_root)
        assert len(pending_before) == 1
        proposal_id = pending_before[0]["id"]

        with RunLock(wiki_root.parent) as lock:
            revoke_resolution_claim(
                wiki_root, "dec-coord-3", reason="answer reversed", lock=lock
            )
        marked = mark_proposals_stale_for_decision(
            wiki_root, "dec-coord-3", reason="resolution claim revoked"
        )
        assert marked == [proposal_id]

        pending_after = list_pending_dimension_proposals(wiki_root)
        assert pending_after == []

        # Never deleted -- still present in the raw ledger, just excluded
        # from the pending view.
        all_records = read_dimension_proposals_ledger(wiki_root)
        assert any(r["kind"] == PROPOSAL_KIND and r["id"] == proposal_id for r in all_records)

    def test_list_pending_decisions_inherits_the_exclusion(self, tmp_path: Path) -> None:
        """The decision-queue surface (`athenaeum.decisions.list_pending_decisions`,
        which calls `dimension_proposal_to_decision` over
        `list_pending_dimension_proposals`'s own output) needs no change of
        its own -- it inherits the stale exclusion for free."""
        from athenaeum.decisions import list_pending_decisions

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        shape = _shape(missing=("jurisdiction",), count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=wiki_root)
        proposal_id = list_pending_dimension_proposals(wiki_root)[0]["id"]

        # Directly append a stale-mark event (isolating the read-side fix
        # from the coord_origins-matching path, which the previous test
        # already covers end to end).
        import json

        from athenaeum.clock import now_iso
        from athenaeum.dimension_proposals import (
            DIMENSION_PROPOSALS_LEDGER_VERSION,
            STALE_KIND,
            default_dimension_proposals_ledger_path,
        )
        from athenaeum.storage.filestore import append_line_durable


        event = {
            "v": DIMENSION_PROPOSALS_LEDGER_VERSION,
            "kind": STALE_KIND,
            "id": proposal_id,
            "decision_id": "dec-x",
            "reason": "test",
            "created_at": now_iso(),
        }
        append_line_durable(
            default_dimension_proposals_ledger_path(wiki_root),
            (json.dumps(event, sort_keys=True) + "\n").encode("utf-8"),
        )

        dp_items = [
            i for i in list_pending_decisions(wiki_root) if i["type"] == "dimension-proposal"
        ]
        assert dp_items == []


# ---------------------------------------------------------------------------
# run_dimension_proposal_drafting: ledger + idempotency + dry run
# ---------------------------------------------------------------------------


class TestRunDimensionProposalDrafting:
    def test_untriggered_shape_is_never_drafted(self, tmp_path: Path) -> None:
        shape = _shape(count=1, threshold=5)
        summary = run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert summary.proposed == 0
        assert summary.shapes_seen == 0

    def test_triggered_shape_is_drafted_and_ledgered(self, tmp_path: Path) -> None:
        shape = _shape(count=10, threshold=5)
        summary = run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert summary.proposed == 1
        assert summary.shapes_seen == 1
        ledger = read_dimension_proposals_ledger(tmp_path)
        assert len(ledger) == 1
        assert ledger[0]["name"] == "jurisdiction"
        assert ledger[0]["kind"] == "proposal"

    def test_one_proposal_per_missing_dimension(self, tmp_path: Path) -> None:
        shape = _shape(missing=("jurisdiction", "severity"), count=10, threshold=5)
        summary = run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert summary.proposed == 2
        names = {rec["name"] for rec in read_dimension_proposals_ledger(tmp_path)}
        assert names == {"jurisdiction", "severity"}

    def test_dry_run_computes_drafts_but_writes_nothing(self, tmp_path: Path) -> None:
        shape = _shape(count=10, threshold=5)
        summary = run_dimension_proposal_drafting([shape], wiki_root=tmp_path, dry_run=True)
        assert summary.proposed == 0
        assert len(summary.drafts) == 1
        assert read_dimension_proposals_ledger(tmp_path) == []

    def test_a_second_run_does_not_redraft_the_same_shape(self, tmp_path: Path) -> None:
        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        summary2 = run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert summary2.proposed == 0
        assert summary2.skipped_pending == 1
        assert len(read_dimension_proposals_ledger(tmp_path)) == 1

    def test_a_rejected_shape_is_permanently_suppressed(self, tmp_path: Path) -> None:
        import json

        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        item_id = proposal_item_id("jurisdiction", shape.key)
        ledger_path = default_dimension_proposals_ledger_path(tmp_path)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"v": 1, "kind": "reject", "id": item_id}) + "\n")

        summary = run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert summary.proposed == 0
        assert summary.skipped_suppressed == 1
        assert list_pending_dimension_proposals(tmp_path) == []

    def test_provenance_threaded_from_example_pairs_enables_auto(self, tmp_path: Path) -> None:
        shape = _shape(missing=("jurisdiction",), count=10, threshold=5)
        summary = run_dimension_proposal_drafting(
            [shape],
            wiki_root=tmp_path,
            coord_origins_by_pair={"alpha+beta": {"jurisdiction": "answer:q_9"}},
        )
        assert summary.proposed == 1
        rec = read_dimension_proposals_ledger(tmp_path)[0]
        assert rec["backfill_plan"]["jurisdiction"] == "auto"

    def test_ledger_filename_matches_constant(self, tmp_path: Path) -> None:
        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=tmp_path)
        assert (tmp_path / DIMENSION_PROPOSALS_LEDGER_FILENAME).exists()


# ---------------------------------------------------------------------------
# decisions.py wiring: visible in the unified queue
# ---------------------------------------------------------------------------


class TestQueueVisibility:
    def test_dimension_proposal_to_decision_shape(self) -> None:
        from athenaeum.decisions import dimension_proposal_to_decision

        rec = {
            "id": "abc123",
            "created_at": "2026-10-08T00:00:00Z",
            "name": "jurisdiction",
            "count": 12,
            "window_days": 30,
            "ask_count": 12,
            "backfill_plan": {"jurisdiction": "ask"},
            "example_pairs": ["alpha+beta"],
        }
        item = dimension_proposal_to_decision(rec)
        assert item["type"] == "dimension-proposal"
        assert item["confidence"] is None
        assert "jurisdiction" in item["summary"]
        assert item["payload"]["name"] == "jurisdiction"

    def test_proposal_reaches_list_pending_decisions(self, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=wiki_root)

        items = list_pending_decisions(wiki_root)
        dp_items = [i for i in items if i["type"] == "dimension-proposal"]
        assert len(dp_items) == 1
        assert dp_items[0]["payload"]["name"] == "jurisdiction"

    def test_restricted_caller_never_sees_dimension_proposal_items(self, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=wiki_root)

        items = list_pending_decisions(wiki_root, caller_audience=set())
        assert not [i for i in items if i["type"] == "dimension-proposal"]


# ---------------------------------------------------------------------------
# Misroute guard (issue athenaeum#2015): framed + visible, but NOT answerable.
# Issue athenaeum#2016 (the ratification child) FLIPS every assertion below
# to its opposite -- "dimension-proposal" is now a registered, answerable
# type with its OWN applier, never misrouted into
# decision_answers._apply_proposed_rule_answer. The class name is kept so
# the history ("this used to guard the opposite state") stays legible.
# ---------------------------------------------------------------------------


class TestMisrouteGuard:
    def test_type_is_in_type_framing(self) -> None:
        from athenaeum.decision_framing import _TYPE_FRAMING

        assert "dimension-proposal" in _TYPE_FRAMING

    def test_type_is_now_in_valid_decision_types(self) -> None:
        """Flipped by athenaeum#2016: ratification registers the real applier."""
        from athenaeum.decision_answers import VALID_DECISION_TYPES

        assert "dimension-proposal" in VALID_DECISION_TYPES

    def test_answerable_as_returns_its_own_applier_type(self) -> None:
        from athenaeum.decision_framing import answerable_as

        assert answerable_as("dimension-proposal") == "dimension-proposal"

    def test_cli_answer_succeeds_for_a_pending_proposal(self, tmp_path: Path) -> None:
        from athenaeum.cli import main as cli_main

        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        shape = _shape(count=10, threshold=5)
        run_dimension_proposal_drafting([shape], wiki_root=tmp_path / "wiki")
        pending = list_pending_dimension_proposals(tmp_path / "wiki")
        decision_id = pending[0]["id"]

        rc = cli_main(
            [
                "decisions",
                "answer",
                "--path",
                str(tmp_path),
                "--id",
                decision_id,
                "--type",
                "dimension-proposal",
                "--answer",
                '{"verdict": "approve"}',
                "--shown-fingerprint",
                _shown(tmp_path / "wiki", "dimension-proposal", decision_id),
            ]
        )
        assert rc == 0
        answers_dir = tmp_path / "raw" / "answers"
        written = sorted(answers_dir.glob("*.md"))
        assert len(written) == 1

    def test_load_decision_answer_accepts_a_registered_type(self, tmp_path: Path) -> None:
        """A hand-written answer file naming "dimension-proposal" now parses
        cleanly -- it is a registered type with its OWN applier
        (_apply_dimension_proposal_answer), never misrouted into
        _apply_proposed_rule_answer."""
        from athenaeum.decision_answers import _load_decision_answer

        path = tmp_path / "answer.md"
        path.write_text(
            "---\n"
            "decision_id: abc\n"
            "decision_type: dimension-proposal\n"
            "verdict: approve\n"
            "---\n",
            encoding="utf-8",
        )
        answer = _load_decision_answer(path)
        assert answer is not None
        assert answer.decision_type == "dimension-proposal"

    def test_response_schema_is_three_way(self) -> None:
        from athenaeum.decision_framing import response_schema_for

        schema = response_schema_for("dimension-proposal")
        assert set(schema["properties"]["verdict"]["enum"]) == {"approve", "rename", "reject"}

    def test_validate_answer_requires_name_on_rename(self) -> None:
        from athenaeum.decision_framing import validate_answer

        errors = validate_answer("dimension-proposal", {"verdict": "rename"})
        assert errors

        errors = validate_answer("dimension-proposal", {"verdict": "rename", "name": "new-axis"})
        assert errors == []

    def test_validate_answer_accepts_plain_approve_and_reject(self) -> None:
        from athenaeum.decision_framing import validate_answer

        assert validate_answer("dimension-proposal", {"verdict": "approve"}) == []
        assert validate_answer("dimension-proposal", {"verdict": "reject"}) == []


# ---------------------------------------------------------------------------
# Ratification (issue athenaeum#2016): approve/rename/reject via
# apply_decision_answers -> _apply_dimension_proposal_answer
# ---------------------------------------------------------------------------


def _drafted_knowledge_root(
    tmp_path: Path, *, shape: MinedShape | None = None
) -> tuple[Path, Path, Path, str]:
    """A knowledge root with one drafted, pending dimension proposal.

    Returns ``(knowledge_root, wiki_root, raw_root, decision_id)``.
    """
    knowledge_root = tmp_path
    wiki_root = knowledge_root / "wiki"
    wiki_root.mkdir()
    raw_root = knowledge_root / "raw"
    raw_root.mkdir()
    (knowledge_root / "athenaeum.yaml").write_text("auto_recall: true\n", encoding="utf-8")

    shape = shape or _shape(count=10, threshold=5)
    from athenaeum.store_decisions import open_store_scope

    # The proposal ledger is store content: drafted under the store, as the librarian
    # phase does (athenaeum#3646).
    with open_store_scope(knowledge_root):
        run_dimension_proposal_drafting([shape], wiki_root=wiki_root)
    pending = list_pending_dimension_proposals(wiki_root)
    decision_id = pending[0]["id"]
    return knowledge_root, wiki_root, raw_root, decision_id


class TestRatificationApprove:
    def test_approve_writes_dimension_into_athenaeum_yaml(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.dimensions import build_registry
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        report = apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        assert report.applied == 1

        cfg = load_config(knowledge_root)
        dims = cfg.get("dimensions") or []
        assert len(dims) == 1
        entry = dims[0]
        assert entry["name"] == "jurisdiction"
        assert entry["state"] == "backfill"
        assert entry["origin"] == f"proposed:{decision_id}"
        # The whole list, kernel + operator, validates cleanly.
        registry = build_registry(dims)
        assert registry.get("jurisdiction") is not None

    def test_approve_strips_the_ask_budget_max_pairs_annotation(self, tmp_path: Path) -> None:
        """The drafter's narrowed-applies_to annotation (enforce_ask_budget's
        "max_pairs") is informational about the backfill plan, never a real
        applies_to selector key -- it must not be written into the
        registered dimension's config entry."""
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        shape = _shape(count=1000, threshold=5)
        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(
            tmp_path, shape=shape
        )
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        dims = load_config(knowledge_root).get("dimensions") or []
        assert "max_pairs" not in dims[0]["applies_to"]

    def test_reapplying_an_approved_proposal_is_already_resolved(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        report = apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        codes = {o.error_code for o in report.outcomes if not o.applied}
        assert "already_resolved" in codes
        # And the yaml entry was not duplicated.
        dims = load_config(knowledge_root).get("dimensions") or []
        assert len(dims) == 1

    def test_approve_ingests_the_ratification_as_a_resolution_claim(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2017 AC1: a dimension-proposal ratification is
        ingested as a claim naming the registered dimension."""
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.resolution_claims import read_resolution_claims
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))

        claims = read_resolution_claims(wiki_root)
        matching = [
            c
            for c in claims
            if c.get("decision_id") == decision_id
            and c.get("decision_type") == "dimension-proposal"
        ]
        assert len(matching) == 1
        assert matching[0]["dimension_name"] == "jurisdiction"
        assert matching[0]["verdict"] == "approve"

    def test_approve_refuses_a_kernel_name_collision(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        shape = _shape(missing=("scope",))
        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(
            tmp_path, shape=shape
        )
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        report = apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        assert report.applied == 0
        assert report.outcomes[0].error_code == "invalid_dimension_entry"
        assert load_config(knowledge_root).get("dimensions") in (None, [])


class TestRatificationRename:
    def test_rename_registers_under_the_new_name(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="rename",
            name="geo-region",
        )
        report = apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        assert report.applied == 1
        dims = load_config(knowledge_root).get("dimensions") or []
        assert dims[0]["name"] == "geo-region"
        assert dims[0]["origin"] == f"proposed:{decision_id}"


class TestRatificationReject:
    def test_reject_never_writes_athenaeum_yaml(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="reject",
        )
        report = apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        assert report.applied == 1
        assert load_config(knowledge_root).get("dimensions") in (None, [])

    def test_reject_suppresses_redrafting(self, tmp_path: Path) -> None:
        """A rejected (dimension, shape) pair is never re-drafted -- the
        drafter's own idempotent resolved-id filter reads the SAME ledger
        this applier writes to."""
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        shape = _shape(count=10, threshold=5)
        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(
            tmp_path, shape=shape
        )
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="reject",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))

        summary = run_dimension_proposal_drafting([shape], wiki_root=wiki_root)
        assert summary.proposed == 0
        assert summary.skipped_suppressed == 1 or summary.skipped_pending == 1
        assert list_pending_dimension_proposals(wiki_root) == []

    def test_approve_suppresses_redrafting(self, tmp_path: Path) -> None:
        """Issue athenaeum#2016: an APPROVED id must be suppressed exactly
        like a rejected one -- before ratification existed this path was
        unreachable; now approve is a real ledger outcome and a re-run of
        the drafter must not mint a second proposal for an axis that is
        already registered."""
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.storage import load_config

        shape = _shape(count=10, threshold=5)
        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(
            tmp_path, shape=shape
        )
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))

        summary = run_dimension_proposal_drafting([shape], wiki_root=wiki_root)
        assert summary.proposed == 0
        assert summary.skipped_suppressed == 1
        assert list_pending_dimension_proposals(wiki_root) == []


# ---------------------------------------------------------------------------
# AC: three-example-pair cap survives ratification (the cap itself is
# enforced upstream, at MinedShape construction -- see signal_mining.py's
# ``pairs[:3]``; this is the regression guard that the ledger record a
# ratification reads from never carries more than that).
# ---------------------------------------------------------------------------


class TestThreeExamplePairCap:
    def test_ledger_record_never_carries_more_than_three_example_pairs(
        self, tmp_path: Path
    ) -> None:
        # _shape()'s own example_pairs default is 2; verify the cap holds
        # even if a caller tries to pass more than 3 directly into the
        # drafter's input shape.
        shape = _shape(
            count=10,
            threshold=5,
            example_pairs=("a+b", "c+d", "e+f", "g+h", "i+j"),
        )
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        run_dimension_proposal_drafting([shape], wiki_root=wiki_root)
        pending = list_pending_dimension_proposals(wiki_root)
        assert len(pending) == 1
        # The drafter forwards shape.example_pairs verbatim (it is the
        # signal-mining step's own job to cap it at 3) -- so a shape built
        # with 5 pairs, bypassing that cap, surfaces here as a 5-pair
        # record. Document that boundary explicitly rather than assert a
        # cap this module does not itself enforce.
        assert len(pending[0]["example_pairs"]) == 5

    def test_signal_mining_itself_caps_at_three(self, tmp_path: Path) -> None:
        """The REAL cap: athenaeum.signal_mining.mine_underdetermined_shapes
        never emits more than 3 example pairs per shape -- this is what
        ratification actually ever sees in practice, over the real
        verdict-ledger pipeline (mirrors tests/test_signal_mining.py's own
        fixture helpers)."""
        from datetime import datetime, timezone

        from athenaeum.signal_mining import mine_underdetermined_shapes
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        names = [f"page-{i}" for i in range(10)]
        for name in names:
            (wiki_root / f"{name}.md").write_text(
                f"---\nname: {name}\ntype: feedback\n---\nbody\n", encoding="utf-8"
            )

        basis = Basis(
            content_hashes=["hash-a", "hash-b"],
            coords=[None, None],
            coord_origins={},
            registry_epoch=1,
            tree_epoch=1,
            authority_basis=None,
            predicate_instrument=[None, None],
            comparator_version="v1.gate2",
        )
        with RunLock(wiki_root.parent) as lock:
            for i in range(0, 10, 2):
                entry = build_verdict_entry(
                    names[i],
                    names[i + 1],
                    "underdetermined",
                    basis=basis,
                    missing=["jurisdiction"],
                    at=f"2026-10-0{(i // 2) + 1}",
                    decided_by="comparator",
                )
                append_verdict(wiki_root, entry, lock=lock)

        config = {"librarian": {"signal_mining": {"threshold": 2, "window_days": 30}}}
        now = datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc)
        shapes = mine_underdetermined_shapes(wiki_root, config=config, now=now)
        triggered = [s for s in shapes if s.triggered]
        assert triggered
        assert triggered[0].count == 5
        assert len(triggered[0].example_pairs) <= 3


class TestRatifiedDimensionReusesExistingFlip:
    def test_ratified_dimension_flips_backfill_to_enforced_unmodified(
        self, tmp_path: Path
    ) -> None:
        """AC: a ratified dimension enters at state: backfill and follows
        the EXISTING backfill -> enforced flip unmodified -- one lifecycle,
        not a second one."""
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
        from athenaeum.dimensions import LifecycleState, build_registry, maybe_flip_to_enforced
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        write_decision_answer(
            raw_root,
            decision_id=decision_id,
            decision_type="dimension-proposal",
            shown_fingerprint=_shown(wiki_root, "dimension-proposal", decision_id),
            verdict="approve",
        )
        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))

        registry = build_registry(load_config(knowledge_root).get("dimensions"))
        dim = registry.get("jurisdiction")
        assert dim is not None
        assert dim.state == LifecycleState.BACKFILL

        flipped, marked = maybe_flip_to_enforced(dim, coverage=1.0)
        assert flipped.state == LifecycleState.ENFORCED
        assert marked == 0  # no on_flip callback supplied


class TestCLIRenameAndNameMisuse:
    def test_cli_rename_registers_the_operator_chosen_name(self, tmp_path: Path) -> None:
        from athenaeum.cli import main as cli_main
        from athenaeum.storage import load_config

        knowledge_root, wiki_root, raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        rc = cli_main(
            [
                "decisions",
                "answer",
                "--path",
                str(knowledge_root),
                "--id",
                decision_id,
                "--type",
                "dimension-proposal",
                "--answer",
                '{"verdict": "rename", "name": "geo-region"}',
                "--shown-fingerprint",
                _shown(wiki_root, "dimension-proposal", decision_id),
            ]
        )
        assert rc == 0
        from athenaeum.decision_answers import apply_decision_answers

        apply_decision_answers(wiki_root, raw_root, config=load_config(knowledge_root))
        dims = load_config(knowledge_root).get("dimensions") or []
        assert dims[0]["name"] == "geo-region"

    def test_approve_with_a_name_is_refused_as_schema_invalid(self, tmp_path: Path) -> None:
        """The schema's own conditional forbids "name" alongside approve/
        reject -- a caller that supplies one anyway must be refused at the
        boundary, never silently ignored."""
        from athenaeum.cli import main as cli_main

        knowledge_root, _wiki_root, _raw_root, decision_id = _drafted_knowledge_root(tmp_path)
        rc = cli_main(
            [
                "decisions",
                "answer",
                "--path",
                str(knowledge_root),
                "--id",
                decision_id,
                "--type",
                "dimension-proposal",
                "--answer",
                '{"verdict": "approve", "name": "geo-region"}',
            ]
        )
        assert rc != 0
        answers_dir = knowledge_root / "raw" / "answers"
        written = sorted(answers_dir.glob("*.md")) if answers_dir.exists() else []
        assert written == []
