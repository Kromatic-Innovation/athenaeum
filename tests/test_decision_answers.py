# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum.decision_answers`` (issue athenaeum#908).

Unified decision resolution as intake: an answer is a conformant raw-intake
record carrying the decision id it resolves, applied deterministically at
tier 0 (no LLM call) on the next ``athenaeum ingest-answers`` tick. The
three per-type mutator MCP tools (``resolve_question`` / ``resolve_merge`` /
``review_audit_item``) become thin conveniences that write the same answer
files instead of mutating state directly.

Acceptance criteria under test (class -> AC):

- ``TestRenderParseRoundTrip`` / ``TestBackCompatLegacyRecords`` -> AC1, AC3
  (the format carries the decision id + covers question/merge/audit/
  proposed-rule; a legacy no-``decision_id`` record still parses as before).
- ``TestApplyQuestion`` / ``TestApplyMerge`` / ``TestApplyAudit`` -> AC2, AC4
  (deterministic tier-0 apply per type; each round-trips end to end).
- ``TestApplyProposedRule`` -> AC3, AC6, athenaeum#921 (real applier against
  the athenaeum#905 store: accept round-trip, reject round-trip, unknown id,
  already-resolved id, invalid verdict — all fail-soft where applicable).
- ``TestBatch`` -> AC5 (several answer files, mixed types, one tick).
- ``TestFailSoft`` -> AC6 (unknown id / already-resolved id / malformed file
  — logged, uncorrupted, batch continues).
- ``TestNoLLMCall`` -> AC2's "no language-model call" guarantee.
- ``TestMutatorsDefer`` -> AC4 (the three MCP tools write answer files and
  defer; pre-flight ``error_code`` contract is unchanged).
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.decision_answers import (
    VALID_DECISION_TYPES,
    MalformedDecisionAnswer,
    _load_decision_answer,
    apply_decision_answers,
    preflight_audit,
    preflight_merge,
    preflight_question,
    render_decision_answer,
    write_decision_answer,
)
from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
from tests.conftest import init_git_repo
from tests.store_support import queue_store, scratch_store

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _store(root: Path) -> Any:
    """The store of the knowledge root *root* (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _wiki_store(wiki: Path) -> Any:
    """The store whose wiki is *wiki*: the fixture's ``<tmp>/wiki``."""
    assert wiki.name == "wiki"
    return _store(wiki.parent)


def _raw_store(raw: Path) -> Any:
    """The store whose raw side is *raw*: the fixture's ``<tmp>/raw``."""
    assert raw.name == "raw"
    return _store(raw.parent)


def _shown(wiki_root: Path, decision_type: str, decision_id: str) -> str:
    """The fingerprint the pending item has now, as a host that just listed
    it would echo it back (issue athenaeum#2530). Authority-routed items
    hold an answer that names no fingerprint (ruling D2)."""
    from athenaeum.decision_answers import current_fingerprints

    return min(current_fingerprints(_wiki_store(wiki_root), decision_type, decision_id), default="")


@pytest.fixture
def wiki_root(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    return wiki


@pytest.fixture
def raw_root(tmp_path: Path) -> Path:
    raw = tmp_path / "raw"
    raw.mkdir()
    return raw


def _write_question_block(
    pending_path: Path,
    *,
    date: str = "2026-04-20",
    entity: str = "Acme Corp",
    source: str = "sessions/20240406T120000Z-aabb0011.md",
    question: str = "Is Acme still Series A?",
    conflict_type: str = "principled",
    description: str = "Wiki says Series A; new raw implies Series B.",
) -> str:
    """Write a single unanswered question block; return its id."""
    block = (
        f'## [{date}] Entity: "{entity}" (from {source})\n'
        f"- [ ] {question}\n"
        f"**Conflict type**: {conflict_type}\n"
        f"**Description**: {description}\n"
    )
    pending_path.write_text("# Pending Questions\n\n" + block, encoding="utf-8")
    from athenaeum.answers import parse_pending_questions

    return parse_pending_questions(pending_path)[0].id


def _write_short_name_escalated_block(
    pending_path: Path,
    *,
    date: str = "2026-04-20",
    entity: str = "cwc",
    source: str = "sessions/20240406T120000Z-shortname.md",
    observation: str = "cwc tracks the short-name mint policy itself.",
) -> str:
    """Write an unanswered ``short_name_escalated`` notice; return its id.

    Mirrors :func:`athenaeum.tiers.tier4_escalate`'s real rendering (issue
    athenaeum#2526): the parked observation rides in its own fenced
    ``**Observation**:`` field, via the SAME
    :func:`athenaeum.answers.render_observation_field` helper that function
    calls — not a hand-rolled fence — so this fixture is byte-shape-true to
    a real escalation, the same precedent
    ``tests/test_page_recompile_apply.py``'s own
    ``test_notice_with_a_parked_observation_stays_open`` already set for the
    sibling ``oversize_page`` notice class.
    """
    from athenaeum.answers import parse_pending_questions, render_observation_field

    block = (
        f'## [{date}] Entity: "{entity}" (from {source})\n'
        f"- [ ] create suppressed for a short, generic name?\n"
        f"**Conflict type**: short_name_escalated\n"
        f"**Description**: Tier-3 create for {entity!r} was suppressed "
        f"(issue athenaeum#1173).\n"
        f"{render_observation_field(observation)}\n"
    )
    pending_path.write_text("# Pending Questions\n\n" + block, encoding="utf-8")
    return parse_pending_questions(pending_path)[0].id


def _write_entity_page(
    wiki_root: Path, *, uid: str, name: str, body: str = "\nBody text.\n"
) -> Path:
    """Write a minimal real entity page under *wiki_root* (issue athenaeum#2526's
    short-name-escalated answer target) — same minimal shape
    ``tests/test_entity_rename.py``'s own ``_write_page`` fixture uses."""
    wiki_root.mkdir(parents=True, exist_ok=True)
    path = wiki_root / f"{uid}.md"
    path.write_text(f"---\nuid: {uid}\ntype: company\nname: {name}\n---\n{body}", encoding="utf-8")
    return path


def _write_source(path: Path, *, name: str, body: str = "body\n") -> None:
    path.write_text(f"---\nname: {name}\ntype: feedback\n---\n{body}", encoding="utf-8")


def _write_merge(
    merges_path: Path,
    *,
    target: str,
    src_a: Path,
    src_b: Path,
) -> str:
    """Seed one pending-merge block via the real writer; return its id."""
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

    _write_source(src_a, name="alpha")
    _write_source(src_b, name="beta")
    write_pending_merge(
        merges_path, store=queue_store(merges_path),
        merge_target_name=target,
        sources=[str(src_a), str(src_b)],
        rationale="similar topic",
        draft_merged_body="merged body\n",
        confidence=0.9,
    )
    return parse_pending_merges(merges_path)[0].id


def _seed_audit_item(wiki_root: Path, *, pid: str) -> str:
    """Sample one T2-approve audit item deterministically; return its id."""
    from athenaeum.calibration import sample_tier_decision

    with scratch_store(wiki_root.parent) as store:
        rec = sample_tier_decision(
            store,
            tier="T2",
            verdict="approve",
            proposal_id=pid,
            reason="calibration check",
            config={
                "librarian": {
                    "audit_sample_rate_t1_rejects": 1.0,
                    "audit_sample_rate_t2_approvals": 1.0,
                }
            },
        )
    assert rec is not None
    return rec["id"]


# ---------------------------------------------------------------------------
# TestRenderParseRoundTrip — AC1, AC3
# ---------------------------------------------------------------------------


class TestRenderParseRoundTrip:
    @pytest.mark.parametrize("decision_type", sorted(VALID_DECISION_TYPES))
    def test_round_trip_per_type(self, tmp_path: Path, decision_type: str) -> None:
        path = tmp_path / "answer.md"
        text = render_decision_answer(
            decision_id="abc123def456",
            decision_type=decision_type,
            verdict="approve" if decision_type == "merge" else "some verdict text",
            note="an operator note",
        )
        path.write_text(text, encoding="utf-8")

        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.decision_id == "abc123def456"
        assert parsed.decision_type == decision_type
        assert parsed.note == "an operator note"
        assert parsed.resolved_at
        # Issue athenaeum#1996: omitted origin_decision_type defaults to the
        # applier type — correct for every writer that does not know the
        # two diverge.
        assert parsed.origin_decision_type == decision_type

    def test_origin_decision_type_round_trips_when_it_diverges_from_applier(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#1996 (Seer finding on PR athenaeum#2005): confirmation's
        applier is "question" — origin_decision_type must survive the
        round trip distinctly from decision_type."""
        path = tmp_path / "answer.md"
        path.write_text(
            render_decision_answer(
                decision_id="c1",
                decision_type="question",
                verdict="approve",
                origin_decision_type="confirmation",
            ),
            encoding="utf-8",
        )
        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.decision_type == "question"
        assert parsed.origin_decision_type == "confirmation"

    def test_legacy_file_with_no_origin_decision_type_key_falls_back(
        self, tmp_path: Path
    ) -> None:
        """A pre-athenaeum#1996 answer file has no `origin_decision_type` key
        at all — must fall back to the applier type, not raise or go
        missing."""
        path = tmp_path / "answer.md"
        path.write_text(
            "---\n"
            "source: decision-answer\n"
            "decision_id: legacy1\n"
            "decision_type: merge\n"
            "verdict: approve\n"
            "resolved_at: '2026-01-01T00:00:00Z'\n"
            "---\n",
            encoding="utf-8",
        )
        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.origin_decision_type == "merge"

    def test_multiline_verdict_round_trips(self, tmp_path: Path) -> None:
        """A free-text question answer body can be multi-line markdown —
        must not corrupt the YAML frontmatter block."""
        verdict = "keep_a: this is the ratified answer.\n\nSecond paragraph.\n- bullet"
        path = tmp_path / "answer.md"
        path.write_text(
            render_decision_answer(
                decision_id="q1", decision_type="question", verdict=verdict
            ),
            encoding="utf-8",
        )
        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.verdict == verdict

    def test_render_rejects_invalid_decision_type(self) -> None:
        with pytest.raises(ValueError):
            render_decision_answer(
                decision_id="x", decision_type="not-a-real-type", verdict="v"
            )

    def test_render_rejects_empty_decision_id(self) -> None:
        with pytest.raises(ValueError):
            render_decision_answer(decision_id="", decision_type="question", verdict="v")

    def test_write_decision_answer_creates_file_under_answers_dir(
        self, raw_root: Path
    ) -> None:
        path = write_decision_answer(
            _raw_store(raw_root), decision_id="m1", decision_type="merge", verdict="approve"
        )
        assert path.parent == raw_root / "answers"
        assert path.exists()
        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.decision_id == "m1"

    def test_write_decision_answer_collision_gets_suffix(self, raw_root: Path) -> None:
        p1 = write_decision_answer(
            _raw_store(raw_root), decision_id="dup", decision_type="merge", verdict="approve"
        )
        p2 = write_decision_answer(
            _raw_store(raw_root), decision_id="dup", decision_type="merge", verdict="reject"
        )
        assert p1 != p2
        assert p1.exists() and p2.exists()


class TestBackCompatLegacyRecords:
    """A legacy ``pending_question_answer`` record (no ``decision_id``) must
    parse exactly as it does today — i.e. be silently ignored by the
    decision-answer applier, never treated as a decision answer."""

    def test_legacy_record_has_no_decision_id(self, tmp_path: Path) -> None:
        from athenaeum.answers import PendingQuestion, _render_answer_raw_file

        pq = PendingQuestion(
            id="legacy1",
            entity="Acme Corp",
            source="sessions/x.md",
            question="Q?",
            conflict_type="principled",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Series B."],
            raw_block="## ...",
        )
        text = _render_answer_raw_file(pq, "2026-01-01T00:00:00Z")
        path = tmp_path / "legacy.md"
        path.write_text(text, encoding="utf-8")

        assert _load_decision_answer(path) is None

    def test_apply_skips_legacy_records_untouched(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.answers import PendingQuestion, _render_answer_raw_file

        answers_dir = raw_root / "answers"
        answers_dir.mkdir(parents=True)
        pq = PendingQuestion(
            id="legacy2",
            entity="Acme Corp",
            source="sessions/x.md",
            question="Q?",
            conflict_type="principled",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Series B."],
            raw_block="## ...",
        )
        legacy_path = answers_dir / "legacy.md"
        legacy_path.write_text(
            _render_answer_raw_file(pq, "2026-01-01T00:00:00Z"), encoding="utf-8"
        )
        before = legacy_path.read_text(encoding="utf-8")

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 0
        assert legacy_path.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# TestApplyQuestion — AC2, AC4
# ---------------------------------------------------------------------------


class TestApplyQuestion:
    def test_apply_marks_block_answered(self, wiki_root: Path, raw_root: Path) -> None:
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 0
        text = pending_path.read_text(encoding="utf-8")
        assert "- [x]" in text
        assert "Series B." in text

    def test_full_tick_completes_writeback_and_archive(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Applying the decision answer, then running the existing
        ``ingest_answers`` pass right after (mirrors ``cmd_ingest_answers``'s
        wiring) completes the write-back + archival — AC2's "next tick"."""
        from athenaeum.answers import ingest_answers

        # Issue athenaeum#1804: the default block's source ref must resolve, or
        # this non-empty-answer/detector-raised block is now HELD instead of
        # archived — this test is about the decision-answer tick, not the
        # hold path.
        (raw_root / "sessions").mkdir(parents=True, exist_ok=True)
        (raw_root / "sessions" / "20240406T120000Z-aabb0011.md").write_text(
            "Acme Corp raw session notes.\n", encoding="utf-8"
        )

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )

        decision_report = apply_decision_answers(_wiki_store(wiki_root))
        assert decision_report.applied == 1
        count = ingest_answers(pending_path, _raw_store(raw_root), client=None, config=None)

        assert count == 1
        assert (wiki_root / "_pending_questions_archive.md").exists()
        # The primary file no longer carries the resolved block.
        assert "Is Acme still Series A?" not in pending_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# TestApplyMerge — AC2, AC4
# ---------------------------------------------------------------------------


class TestApplyMerge:
    def test_apply_reject_flips_checkbox(self, wiki_root: Path, raw_root: Path) -> None:
        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="merged-topic",
            src_a=wiki_root / "feedback_alpha.md",
            src_b=wiki_root / "feedback_beta.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="reject"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        text = merges_path.read_text(encoding="utf-8")
        assert "- [x]" in text
        assert "**Decision**: reject" in text

    def test_apply_approve_writes_merged_target_page(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="approved-topic",
            src_a=wiki_root / "feedback_gamma.md",
            src_b=wiki_root / "feedback_delta.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        target = wiki_root / "approved-topic.md"
        assert target.exists()
        assert target.read_text(encoding="utf-8") == "merged body"

    def test_apply_uppercase_verdict_normalized(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """``verdict`` for a merge is normalized (case/whitespace) before
        dispatch, so an answer file hand-authored with 'Approve' still
        applies instead of failing invalid_decision."""
        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="norm-topic",
            src_a=wiki_root / "feedback_e.md",
            src_b=wiki_root / "feedback_f.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="  Reject  "
        )

        report = apply_decision_answers(_wiki_store(wiki_root))
        assert report.applied == 1

    def test_tombstoned_source_archives_block_and_is_not_rerefused(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Issue athenaeum#2072: a fold-into-existing approve whose source was
        already tombstoned by a DIFFERENT fold in the meantime is refused
        with ``fold_source_already_tombstoned`` on the first
        ``ingest-answers`` tick — but, unlike a transient refusal, the
        block is archived right then so the SAME never-deleted
        decision-answer file is not re-refused identically on every future
        tick."""
        from athenaeum.pending_merges import write_pending_merge

        target = wiki_root / "canonical.md"
        target.write_text("---\nname: Canonical\ntype: concept\n---\nc\n", encoding="utf-8")
        src_a = wiki_root / "already-folded-elsewhere.md"
        src_a.write_text(
            "---\nname: Already Folded Elsewhere\ntype: concept\n---\na\n",
            encoding="utf-8",
        )

        merges_path = wiki_root / "_pending_merges.md"
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        # Folded elsewhere after it was proposed (a proposal for a page that
        # is already a tombstone is never written, athenaeum#4154).
        src_a.write_text(
            "---\nname: Already Folded Elsewhere\ntype: concept\nstatus: folded\n"
            "folded_into: other\nembedded: false\n---\na\n",
            encoding="utf-8",
        )
        init_git_repo(wiki_root)
        from athenaeum.pending_merges import parse_pending_merges

        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        first = apply_decision_answers(_wiki_store(wiki_root))
        first_outcome = next(o for o in first.outcomes if o.decision_id == mid)
        assert first_outcome.applied is False
        assert first_outcome.error_code == "fold_source_already_tombstoned"
        assert mid not in {pm.id for pm in parse_pending_merges(merges_path)}
        assert (wiki_root / "_pending_merges_archive.md").exists()

        # The SAME answer file is still sitting under raw/answers/ (never
        # deleted) — a second tick must NOT re-emit the identical refusal.
        second = apply_decision_answers(_wiki_store(wiki_root))
        second_outcome = next(o for o in second.outcomes if o.decision_id == mid)
        assert second_outcome.applied is False
        assert second_outcome.error_code != "fold_source_already_tombstoned"
        assert second_outcome.error_code == "id_not_found"

    def test_non_collision_approve_with_incompatible_scope_applies_via_ingest_answers(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Issue athenaeum#2076 AC1/AC3: a human-approved fold proposed by
        a detector OTHER than the name-collision scan, whose sources carry
        a disjoint ``claimed_scope``, folds through the real
        ``apply_decision_answers`` entry point (the same one
        ``athenaeum ingest-answers`` drives) on the FIRST tick — it is
        never left re-refusing the same never-deleted answer file."""
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        target = wiki_root / "canonical.md"
        target.write_text(
            "---\nname: Canonical\ntype: concept\nclaimed_scope: team-a\n---\nOLD\n",
            encoding="utf-8",
        )
        src_a = wiki_root / "old-a.md"
        src_a.write_text(
            "---\nname: Old A\ntype: concept\nclaimed_scope: team-b\n---\na\n",
            encoding="utf-8",
        )
        init_git_repo(wiki_root)

        merges_path = wiki_root / "_pending_merges.md"
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="athenaeum#1577 qualified-name scan: same qualified name",
            draft_merged_body="NEW\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))
        outcome = next(o for o in report.outcomes if o.decision_id == mid)

        assert outcome.applied is True, outcome.message
        from athenaeum.models import parse_frontmatter

        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["claimed_scope"] == "*"

    def test_non_collision_approve_with_incompatible_enum_reports_skip_detail(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Issue athenaeum#2076 AC2/AC4: a human-approved, non-collision
        fold with an incompatible ENUM ``memory-class`` (athenaeum#2083 moved
        the IDENTITY ``subject`` case to the pick-and-alias shortcut) raises
        ``fold_widen_impossible`` through ``apply_decision_answers``, and the outcome carries the
        structured skip detail (proposal id via ``decision_id``, dimension
        name, both values) — not just a count."""
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        target = wiki_root / "canonical.md"
        target.write_text(
            "---\nname: Canonical\ntype: concept\n---\nOLD\n", encoding="utf-8"
        )
        src_a = wiki_root / "old-a.md"
        src_a.write_text(
            "---\nname: Old A\ntype: concept\nmemory_class: guideline\n---\na\n",
            encoding="utf-8",
        )
        src_b = wiki_root / "old-b.md"
        src_b.write_text(
            "---\nname: Old B\ntype: concept\nmemory_class: fact\n---\nb\n",
            encoding="utf-8",
        )
        init_git_repo(wiki_root)

        merges_path = wiki_root / "_pending_merges.md"
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="wiki-dedupe cluster: 2 pages in the same semantic cluster",
            draft_merged_body="NEW\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))
        outcome = next(o for o in report.outcomes if o.decision_id == mid)

        assert outcome.applied is False
        assert outcome.error_code == "fold_widen_impossible"
        assert outcome.dimension_name == "memory-class"
        assert {outcome.value_a, outcome.value_b} == {"fact", "guideline"}


class TestApplyMergeAttachAsSubpage:
    """Issue athenaeum#2539 AC1: the ``attach-as-subpage`` verdict is accepted
    through the UNIFIED answer path (``preflight_merge`` -> ``write_decision_
    answer`` -> ``apply_decision_answers``) — not merely through
    ``resolve_merge`` called directly (covered separately in
    ``tests/test_pending_merges_resolve.py::TestResolveMergeAttachAsSubpage``,
    which also carries this verdict's AC2/AC3/AC7 tests)."""

    @staticmethod
    def _write_attach_candidates(wiki_root: Path) -> tuple[Path, Path, Path]:
        merges_path = wiki_root / "_pending_merges.md"
        target = wiki_root / "widget.md"
        child = wiki_root / "gizmo.md"
        target.write_text(
            "---\nuid: widget-uid\nname: Widget\ntype: reference\n---\nbody\n",
            encoding="utf-8",
        )
        child.write_text(
            "---\nuid: gizmo-uid\nname: Gizmo\ntype: reference\n---\nbody\n",
            encoding="utf-8",
        )
        return merges_path, target, child

    def test_preflight_accepts_the_verdict(self, wiki_root: Path) -> None:
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        merges_path, target, child = self._write_attach_candidates(wiki_root)
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="widget",
            sources=[str(target), str(child)],
            rationale="r",
            draft_merged_body=target.read_text(encoding="utf-8"),
            confidence=0.6,
        )
        mid = parse_pending_merges(merges_path)[0].id

        ok, error_code, message = preflight_merge(merges_path, mid, "attach-as-subpage")

        assert ok, (error_code, message)

    def test_apply_attach_as_subpage_sets_the_relation(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """A full round trip through the real tier-0 apply path — the one
        ``athenaeum ingest-answers`` drives in production — sets the
        relation exactly as a direct ``resolve_merge`` call would."""
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        merges_path, target, child = self._write_attach_candidates(wiki_root)
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="widget",
            sources=[str(target), str(child)],
            rationale="r",
            draft_merged_body=target.read_text(encoding="utf-8"),
            confidence=0.6,
        )
        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=mid,
            decision_type="merge",
            verdict="attach-as-subpage",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        child_meta, _ = parse_frontmatter(child.read_text(encoding="utf-8"))
        assert child_meta.get("parent") == "widget-uid"
        text = merges_path.read_text(encoding="utf-8")
        assert "**Decision**: attach-as-subpage" in text

    def test_invalid_old_vocabulary_check_still_rejects_bogus_verdicts(
        self, wiki_root: Path
    ) -> None:
        """Widening ``preflight_merge``'s vocabulary to three tokens must not
        accidentally widen it to anything -- a genuinely unknown verdict is
        still refused."""
        merges_path, target, child = self._write_attach_candidates(wiki_root)
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="widget",
            sources=[str(target), str(child)],
            rationale="r",
            draft_merged_body=target.read_text(encoding="utf-8"),
            confidence=0.6,
        )
        mid = parse_pending_merges(merges_path)[0].id

        ok, error_code, _ = preflight_merge(merges_path, mid, "maybe")

        assert not ok
        assert error_code == "invalid_decision"


# ---------------------------------------------------------------------------
# TestDefaultAcceptanceTaggedAtAnswerTime — issue athenaeum#1996 ratchet guard 2.
#
# A human answering a merge item with "reject" (merge's proposed_default) is
# a default-acceptance, tagged right here in apply_decision_answers (the
# SAME call site athenaeum.decisions answer / athenaeum ingest-answers
# drives) and offered to calibration's deterministic sampler. Answering
# "approve" (overriding the default) must never be sampled.
# ---------------------------------------------------------------------------


class TestDefaultAcceptanceTaggedAtAnswerTime:
    _SAMPLE_ALL_CONFIG = {"librarian": {"default_acceptance_audit_sample_rate": 1.0}}

    def test_accepting_the_default_is_not_sampled_for_a_human_answer(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """
        RETIRED: the default_acceptance calibration population is retired
        (athenaeum#2079; ruling recorded on athenaeum#2096). Every answer file reaching
        apply_decision_answers carries source: decision_answer, and a human cannot audit
        their own ruling, so this test pins that NOTHING is sampled -- it does not
        exercise a live sampling path.
        """
        from athenaeum.calibration import read_calibration_ledger

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="rubber-stamp-topic",
            src_a=wiki_root / "feedback_rs_a.md",
            src_b=wiki_root / "feedback_rs_b.md",
        )
        # merge's proposed_default is "reject (keep the pages separate)" —
        # answering reject accepts it unmodified.
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="reject"
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1

        ledger = read_calibration_ledger(_wiki_store(wiki_root))
        audit_records = [r for r in ledger if r.get("kind") == "audit"]
        assert audit_records == [], (
            "default_acceptance is RETIRED (athenaeum#2079): a human "
            "decision_answer must never be sampled as a default-acceptance audit"
        )

    def test_overriding_the_default_is_never_sampled(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.calibration import read_calibration_ledger

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="overridden-topic",
            src_a=wiki_root / "feedback_ov_a.md",
            src_b=wiki_root / "feedback_ov_b.md",
        )
        # "approve" OVERRIDES merge's "reject" default — never a
        # default-acceptance, so it must never be sampled, even at rate 1.0.
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1
        assert read_calibration_ledger(_wiki_store(wiki_root)) == []

    def test_a_free_text_question_answer_is_never_sampled(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """question is free-text — there is no discrete default a free-text
        answer could match unmodified, so it can never register as a
        default-acceptance, no matter what the human wrote."""
        from athenaeum.calibration import read_calibration_ledger

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=qid,
            decision_type="question",
            verdict="leave unresolved",
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1
        assert read_calibration_ledger(_wiki_store(wiki_root)) == []


# ---------------------------------------------------------------------------
# TestEveryDeclaredDefaultAcceptanceTypeIsReachable — Seer finding on PR athenaeum#2005
# (issue athenaeum#1996).
#
# `is_default_acceptance` was being called with `answer.decision_type` — the
# INBOUND APPLIER type — not the ORIGINAL outbound-queue type.
# `answerable_as` translates "confirmation" -> applier "question" before the
# answer file is ever written (see `_cmd_decisions.py::_cmd_answer`), so a
# confirmation default-acceptance was silently UNREACHABLE: the fixture-rate
# test above never caught this because it only ever samples from decisions
# the test itself hands to the sampler directly, bypassing the real
# `decision_type` vs `origin_decision_type` distinction entirely. This test
# instead drives each of the THREE now-declared types
# (`_DEFAULT_ACCEPTANCE_VERDICT` in `decision_framing.py` — `quarantine` was
# dropped as genuinely unreachable, having no applier at all) through the
# SAME write_decision_answer(..., origin_decision_type=...) shape
# `_cmd_answer` produces, end to end through `apply_decision_answers`, and
# asserts each one IS tagged and sampled. Parametrized so a future type
# dropped from reachability without dropping its table entry fails loudly
# here rather than quietly biasing the measured rate.
# ---------------------------------------------------------------------------


class TestEveryDeclaredDefaultAcceptanceTypeIsReachable:
    _SAMPLE_ALL_CONFIG = {"librarian": {"default_acceptance_audit_sample_rate": 1.0}}

    def test_confirmation_default_acceptance_is_tagged_through_its_real_applier(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """The exact Seer-found regression: a confirmation item is answered
        through its REAL applier (`answerable_as("confirmation") ==
        "question"`), carrying `origin_decision_type="confirmation"`
        separately — exactly what `_cmd_decisions.py::_cmd_answer` writes.

        RETIRED population (athenaeum#2079, ruling on athenaeum#2096): every answer file
        reaching apply_decision_answers carries source: decision_answer and a human cannot
        audit their own ruling, so this pins that NOTHING is sampled -- it is not a live
        sampling path.
        """
        from athenaeum.calibration import read_calibration_ledger
        from athenaeum.decision_framing import answerable_as

        applier_type = answerable_as("confirmation")
        assert applier_type == "question"  # pins the translation this guards

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        # confirmation's proposed_default is "accept the narrowed scope" —
        # answering "approve" accepts it unmodified.
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=qid,
            decision_type=applier_type,
            verdict="approve",
            origin_decision_type="confirmation",
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1

        ledger = read_calibration_ledger(_wiki_store(wiki_root))
        audit_records = [r for r in ledger if r.get("kind") == "audit"]
        assert audit_records == [], (
            "default_acceptance is RETIRED (athenaeum#2079): a human "
            "decision_answer must never be sampled as a default-acceptance audit"
        )

    @pytest.mark.parametrize(
        "decision_type,origin_decision_type,accepting_verdict",
        [
            ("question", "confirmation", "approve"),
            ("merge", "merge", "reject"),
            ("proposed-rule", "proposed-rule", "reject"),
        ],
    )
    def test_every_declared_type_is_tagged_via_its_real_write_shape(
        self,
        wiki_root: Path,
        raw_root: Path,
        decision_type: str,
        origin_decision_type: str,
        accepting_verdict: str,
    ) -> None:
        """RETIRED population (athenaeum#2079, ruling on athenaeum#2096): every answer file
        reaching apply_decision_answers carries source: decision_answer and a human cannot
        audit their own ruling, so this pins that NOTHING is sampled -- it is not a live
        sampling path.
        """
        from athenaeum.calibration import read_calibration_ledger

        if origin_decision_type == "merge":
            merges_path = wiki_root / "_pending_merges.md"
            decision_id = _write_merge(
                merges_path,
                target=f"topic-{origin_decision_type}",
                src_a=wiki_root / f"feedback_{origin_decision_type}_a.md",
                src_b=wiki_root / f"feedback_{origin_decision_type}_b.md",
            )
        elif origin_decision_type == "proposed-rule":
            decision_id = _seed_rule_proposal(wiki_root, source=f"src-{origin_decision_type}")
        else:  # confirmation, via its real "question" applier
            pending_path = wiki_root / "_pending_questions.md"
            decision_id = _write_question_block(pending_path)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=decision_id,
            decision_type=decision_type,
            verdict=accepting_verdict,
            origin_decision_type=origin_decision_type,
            shown_fingerprint=_shown(wiki_root, decision_type, decision_id),
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1

        ledger = read_calibration_ledger(_wiki_store(wiki_root))
        audit_records = [r for r in ledger if r.get("kind") == "audit"]
        assert audit_records == [], (
            "default_acceptance is RETIRED (athenaeum#2079): a human "
            "decision_answer must never be sampled as a default-acceptance audit"
        )


# ---------------------------------------------------------------------------
# TestConfirmationGuard2ThroughTheRealCliPath — issue athenaeum#1996.
#
# The two classes above prove the mechanism (`is_default_acceptance` checked
# against `origin_decision_type`) by calling `write_decision_answer(...,
# origin_decision_type=...)` directly. That proves the applier-side fix but
# not the writer side: the only thing that forwards `origin_decision_type`
# for a real confirmation answer is `_cmd_decisions.py::_cmd_answer`, one
# specific call site. If that forwarding were ever dropped, every test above
# would stay green (they hand `origin_decision_type` in by hand), and only
# this test — which drives the real CLI entry point, exactly as an operator
# or agent would — would catch it.
# ---------------------------------------------------------------------------


class TestConfirmationGuard2ThroughTheRealCliPath:
    _SAMPLE_ALL_CONFIG = {"librarian": {"default_acceptance_audit_sample_rate": 1.0}}

    @staticmethod
    def _cli_answer(store: Path, *, decision_id: str, verdict: str) -> int:
        from athenaeum.cli import main as cli_main

        return cli_main(
            [
                "decisions", "answer", "--path", str(store), "--id", decision_id,
                "--type", "confirmation", "--answer", f'{{"verdict": "{verdict}"}}',
                "--apply", "deferred",
            ]
        )

    def test_accepting_the_default_through_the_cli_is_tagged(
        self, tmp_path: Path, wiki_root: Path, raw_root: Path
    ) -> None:
        """confirmation's default_action is "accept the narrowed scope" —
        answering "approve" through the real CLI must round-trip
        `origin_decision_type="confirmation"` into the written answer file
        and be tagged as a default-acceptance when applied.

        RETIRED population (athenaeum#2079, ruling on athenaeum#2096): every answer file
        reaching apply_decision_answers carries source: decision_answer and a human cannot
        audit their own ruling, so this pins that NOTHING is sampled -- it is not a live
        sampling path.
        """
        from athenaeum.calibration import read_calibration_ledger

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)

        rc = self._cli_answer(tmp_path, decision_id=qid, verdict="approve")
        assert rc == 0

        written = sorted((raw_root / "answers").glob("*.md"))
        assert len(written) == 1
        parsed = _load_decision_answer(written[0])
        assert parsed is not None
        assert parsed.decision_type == "question"  # the real applier type
        assert parsed.origin_decision_type == "confirmation"

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1

        ledger = read_calibration_ledger(_wiki_store(wiki_root))
        audit_records = [r for r in ledger if r.get("kind") == "audit"]
        assert audit_records == [], (
            "default_acceptance is RETIRED (athenaeum#2079): a human "
            "decision_answer must never be sampled as a default-acceptance audit"
        )

    def test_overriding_the_default_through_the_cli_is_not_tagged(
        self, tmp_path: Path, wiki_root: Path, raw_root: Path
    ) -> None:
        """Answering with "reject" overrides confirmation's default — must
        NOT be tagged as a default-acceptance."""
        from athenaeum.calibration import read_calibration_ledger

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)

        rc = self._cli_answer(tmp_path, decision_id=qid, verdict="reject")
        assert rc == 0

        report = apply_decision_answers(
            _wiki_store(wiki_root), config=self._SAMPLE_ALL_CONFIG
        )
        assert report.applied == 1
        assert read_calibration_ledger(_wiki_store(wiki_root)) == []


# ---------------------------------------------------------------------------
# TestVerdictLedgerWiring — issue athenaeum#712 Wiring AC.
#
# The verdict ledger is "consumed within this same issue by writing verdicts
# for the decisions the current pipeline already makes": a merge
# approve/reject applied here (the SAME apply_decision_answers path
# `athenaeum ingest-answers` drives) records a verdict when
# `librarian.verdict_ledger_enabled` is on AND the caller passes its
# already-acquired lock — and does neither when the flag is off (byte-
# identical to before athenaeum#712) or no lock is supplied (every
# pre-athenaeum#712 caller).
# ---------------------------------------------------------------------------


class TestVerdictLedgerWiring:
    def test_flag_off_writes_no_verdict(self, wiki_root: Path, raw_root: Path) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import ledger_exists

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="flag-off-topic",
            src_a=wiki_root / "feedback_off_a.md",
            src_b=wiki_root / "feedback_off_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": False}},
                lock=lock,
            )
        assert report.applied == 1
        assert ledger_exists(_wiki_store(wiki_root)) is False

    def test_flag_on_with_lock_records_duplicate_verdict_on_approve(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import list_by_verdict

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="flag-on-topic",
            src_a=wiki_root / "feedback_on_a.md",
            src_b=wiki_root / "feedback_on_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": True}},
                lock=lock,
            )
        assert report.applied == 1
        entries = list_by_verdict(_wiki_store(wiki_root))
        assert len(entries) == 1
        assert entries[0]["verdict"] == "duplicate"

    def test_flag_on_with_lock_records_distinct_verdict_on_reject(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import list_by_verdict

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="flag-on-reject-topic",
            src_a=wiki_root / "feedback_rej_a.md",
            src_b=wiki_root / "feedback_rej_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="reject"
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": True}},
                lock=lock,
            )
        assert report.applied == 1
        entries = list_by_verdict(_wiki_store(wiki_root))
        assert len(entries) == 1
        assert entries[0]["verdict"] == "distinct"

    def test_flag_on_without_lock_writes_no_verdict(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """No lock supplied (every pre-athenaeum#712 caller) -> no ledger write,
        even with the flag on — see apply_decision_answers's `lock` docstring."""
        from athenaeum.verdicts import ledger_exists

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="no-lock-topic",
            src_a=wiki_root / "feedback_nl_a.md",
            src_b=wiki_root / "feedback_nl_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        report = apply_decision_answers(
            _wiki_store(wiki_root),
            config={"librarian": {"verdict_ledger_enabled": True}},
        )
        assert report.applied == 1
        assert ledger_exists(_wiki_store(wiki_root)) is False


# ---------------------------------------------------------------------------
# TestDecidedByDiscrimination — issue athenaeum#2523.
#
# A merge resolved from a human answer must record `decided_by: human:
# <actor>` rather than the same `pipeline:merge-<decision>` stamp an
# automated resolution gets — calibration/audit data (and, eventually, the
# athenaeum#2077 prior-ruling cooldown) need to tell the two apart. The
# positive signal is `DecisionAnswer.actor` (threaded from `write_decision_
# answer`'s `actor` kwarg); its absence is the one thing that still produces
# the pre-existing `pipeline:` stamp.
# ---------------------------------------------------------------------------


class TestDecidedByDiscrimination:
    def test_human_answer_with_actor_records_human_decided_by(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """AC1: an answer that carries a real actor (the shape issue
        athenaeum#2489 will eventually supply) flows through to
        `human:<actor>` verbatim."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import list_by_verdict

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="human-actor-topic",
            src_a=wiki_root / "human_actor_a.md",
            src_b=wiki_root / "human_actor_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=mid,
            decision_type="merge",
            verdict="approve",
            actor="alice",
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": True}},
                lock=lock,
            )
        assert report.applied == 1
        entries = list_by_verdict(_wiki_store(wiki_root))
        assert len(entries) == 1
        assert entries[0]["decided_by"] == "human:alice"

    def test_automated_answer_with_no_actor_keeps_pipeline_decided_by(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """AC1's counter-example: an answer with no actor signal at all
        (what an automated/pipeline writer would produce, had one ever
        written through this raw-intake path) must keep the pre-existing
        `pipeline:merge-<decision>` stamp — the human label requires a
        positive signal, never a default."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import list_by_verdict

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="no-actor-topic",
            src_a=wiki_root / "no_actor_a.md",
            src_b=wiki_root / "no_actor_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": True}},
                lock=lock,
            )
        assert report.applied == 1
        entries = list_by_verdict(_wiki_store(wiki_root))
        assert len(entries) == 1
        assert entries[0]["decided_by"] == "pipeline:merge-approve"

    def test_unattributed_human_surface_records_human_unattributed(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """AC2: until athenaeum#2489's attributable-answer field exists, the
        MCP and CLI human surfaces both stamp the placeholder actor
        "unattributed" (see mcp_server.py's `resolve_merge` tool and
        _cmd_decisions.py's `_cmd_answer`) — never `pipeline:`."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdicts import list_by_verdict

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="unattributed-topic",
            src_a=wiki_root / "unattributed_a.md",
            src_b=wiki_root / "unattributed_b.md",
        )
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=mid,
            decision_type="merge",
            verdict="reject",
            actor="unattributed",
        )

        lock = RunLock(wiki_root.parent)
        with lock:
            report = apply_decision_answers(
                _wiki_store(wiki_root),
                config={"librarian": {"verdict_ledger_enabled": True}},
                lock=lock,
            )
        assert report.applied == 1
        entries = list_by_verdict(_wiki_store(wiki_root))
        assert len(entries) == 1
        assert entries[0]["decided_by"] == "human:unattributed"


# ---------------------------------------------------------------------------
# TestFoldRecoverability — issue athenaeum#947 AC4; issue athenaeum#716 turned the
# recovery mechanism from "deleted, but git-revertible" into "never deleted
# at all" (a tombstone).
#
# Drives the REAL deferred (MCP-shaped) path end to end: write a
# decision-answer file approving a fold-into-existing merge (the exact
# shape mcp_server.resolve_merge produces via write_decision_answer), apply
# it through apply_decision_answers (the same function
# _cmd_pending.cmd_ingest_answers calls after acquiring the run lock), and
# assert the folded-away page is recoverable afterward — now trivially,
# because it was tombstoned in place rather than deleted.
# ---------------------------------------------------------------------------


class TestFoldRecoverability:
    def test_folded_source_tombstoned_and_content_preserved(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        target_path = wiki_root / "canonical-topic.md"
        target_path.write_text(
            "---\nname: Canonical Topic\ntype: concept\n---\n"
            "ORIGINAL CANONICAL PROSE\n",
            encoding="utf-8",
        )
        src_path = wiki_root / "old-source.md"
        src_path.write_text(
            "---\nname: Old Source\ntype: feedback\n---\n"
            "THE ORIGINAL SOURCE CONTENT\n",
            encoding="utf-8",
        )
        init_git_repo(wiki_root)

        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        merges_path = wiki_root / "_pending_merges.md"
        # write_kind is left to derive (target already exists at this slug,
        # so classify_write_kind derives fold-into-existing — mirrors the
        # real proposal-time path, not a hand-set override).
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical Topic",
            sources=[str(src_path)],
            rationale="consolidate duplicate",
            draft_merged_body="MERGED PROSE\n",
            confidence=0.9,
        )
        mid = parse_pending_merges(merges_path)[0].id
        assert parse_pending_merges(merges_path)[0].write_kind == "fold-into-existing"

        # Same shape mcp_server.resolve_merge produces (issue athenaeum#908):
        # a decision-answer file under raw/answers/ — NOT a synchronous
        # apply. Nothing in the wiki has moved yet at this point.
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )
        assert src_path.exists()

        # Apply through the same deferred path _cmd_pending.cmd_ingest_answers
        # drives (after acquiring the CLI run lock — see
        # pending_merges._apply_fold_into_existing's docstring, AC3).
        report = apply_decision_answers(_wiki_store(wiki_root))
        assert report.applied == 1
        assert report.skipped == 0

        # Working tree: the folded-away source is TOMBSTONED, never deleted
        # (issue athenaeum#716); the target survived with the merged content.
        assert src_path.exists()
        src_meta, src_body = parse_frontmatter(src_path.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        assert tombstone_target(src_meta) == "canonical-topic"
        assert src_meta["embedded"] is False
        # athenaeum#3619: the tree keeps only the redirect stub; the original
        # content is in the shared undo area, under the id the stub records.
        assert src_body == ""
        from athenaeum.config import resolve_cache_dir

        entry = resolve_cache_dir(None) / "undo" / f"{src_meta['fold_body_undo']}.undo"
        assert b"THE ORIGINAL SOURCE CONTENT" in entry.read_bytes()
        assert target_path.exists()
        assert "MERGED PROSE" in target_path.read_text(encoding="utf-8")

        # Git history: no commit DELETES old-source.md anymore — it is only
        # ever modified (the provenance-snapshot commit, then the tombstone
        # stamp as part of the fold commit).
        rel_src = "old-source.md"
        log = subprocess.run(
            ["git", "log", "--diff-filter=D", "--format=%H", "--", rel_src],
            cwd=str(wiki_root),
            capture_output=True,
            text=True,
            check=True,
        )
        deleting_commits = [c for c in log.stdout.splitlines() if c]
        assert deleting_commits == []


# ---------------------------------------------------------------------------
# TestApplyShortNameEscalated — issue athenaeum#2526
# ---------------------------------------------------------------------------


class TestApplyShortNameEscalated:
    """AC2/AC3/AC4: a ``short_name_escalated`` notice is answered with a
    target page uid (+ optional rename), and the answer is APPLIED by
    ``ingest-answers`` instead of being archived as free text."""

    def test_known_uid_attaches_the_parked_observation_and_resolves(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(
            pending_path, observation="cwc is the cross-workspace-config short name."
        )
        page_path = _write_entity_page(wiki_root, uid="page0001", name="Acme")

        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="page0001"
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 0
        outcome = report.outcomes[0]
        assert outcome.error_code is None

        # The parked observation landed on the target page body, not just
        # in the archived block's inert answer text.
        page_text = page_path.read_text(encoding="utf-8")
        assert "cwc is the cross-workspace-config short name." in page_text
        assert "athenaeum#2526" in page_text

        # Checkbox flipped — the item is resolved, and the subsequent
        # ingest_answers pass (same tick) archives it cleanly, no hold.
        pending_text = pending_path.read_text(encoding="utf-8")
        assert "- [x]" in pending_text

        from athenaeum.answers import ingest_answers

        count = ingest_answers(pending_path, _raw_store(raw_root), client=None, config=None)
        assert count == 1
        assert (wiki_root / "_pending_questions_archive.md").exists()
        assert "short_name_escalated" not in pending_path.read_text(encoding="utf-8")

    def test_answer_with_a_new_name_renames_through_the_2488_primitive(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.entity_rename import read_rename_provenance
        from athenaeum.models import parse_frontmatter

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(pending_path)
        page_path = _write_entity_page(wiki_root, uid="page0002", name="cwc")

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=qid,
            decision_type="question",
            verdict="page0002",
            name="Cross-Workspace Config",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        meta, _body = parse_frontmatter(page_path.read_text(encoding="utf-8"))
        assert meta["name"] == "Cross-Workspace Config"
        assert "cwc" in meta.get("aliases", [])

        records = read_rename_provenance(_wiki_store(wiki_root))
        assert len(records) == 1
        assert records[0]["old_name"] == "cwc"
        assert records[0]["new_name"] == "Cross-Workspace Config"

    def test_unknown_uid_is_refused_and_the_item_stays_open(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(pending_path)
        # No page written at all — "nope" resolves to nothing.

        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="nope"
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        outcome = report.outcomes[0]
        assert outcome.applied is False
        assert outcome.error_code == "uid_not_found"

        # The checkbox was never flipped — the item stays open.
        pending_text = pending_path.read_text(encoding="utf-8")
        assert "- [ ]" in pending_text
        assert "- [x]" not in pending_text

    def test_refused_answer_is_never_archived_by_the_same_ingest_tick(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Seer review finding (PR athenaeum#2632): does ``ingest_answers``
        archive a ``short_name_escalated`` block regardless of whether the
        applier actually ran? No — archival in
        :func:`athenaeum.answers.ingest_answers` is gated on
        ``pq.answered`` (checked BEFORE ``writeback_class`` is even
        consulted), and the checkbox is flipped ONLY by
        :func:`athenaeum.decision_answers._apply_short_name_escalated_answer`
        calling ``resolve_by_id`` — which a refusal (unknown uid here)
        returns before ever reaching. Drives the FULL tick (decision-answer
        apply, then ``ingest_answers``, exactly like
        ``_cmd_pending.cmd_ingest_answers`` wires them) to prove the block
        is neither archived nor silently dropped, and the parked
        observation is still sitting in the (unanswered, still-open)
        primary file afterward."""
        from athenaeum.answers import ingest_answers

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(
            pending_path, observation="an observation that must not be lost."
        )
        # No page written at all — "nope" resolves to nothing.

        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="nope"
        )
        decision_report = apply_decision_answers(_wiki_store(wiki_root))
        assert decision_report.applied == 0

        count = ingest_answers(pending_path, _raw_store(raw_root), client=None, config=None)

        assert count == 0
        assert not (wiki_root / "_pending_questions_archive.md").exists()
        pending_text = pending_path.read_text(encoding="utf-8")
        assert "short_name_escalated" in pending_text
        assert "- [ ]" in pending_text
        assert "- [x]" not in pending_text
        assert "an observation that must not be lost." in pending_text

    def test_a_raise_mid_apply_propagates_and_leaves_the_checkbox_unflipped(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seer review finding (PR athenaeum#2632): this applier has no
        try/except around ``apply_rename``/``_attach_short_name_observation``
        -- but neither does any peer applier that performs a real write
        (``_apply_merge_answer`` -> ``resolve_merge``;
        ``_apply_page_recompile_answer`` -> ``write_apply``;
        ``_apply_coordinate_answer`` -> ``atomic_write_text``, all called
        with no surrounding try/except). The ONLY try/except blocks in
        ``apply_decision_answers`` guard POST-apply, best-effort
        instrumentation (the decision-budget ledger, the calibration
        sampler) explicitly commented "must never break apply" -- never the
        dispatch call itself. This pins the SAME fail-loud behaviour for
        the new applier: an exception propagates out of
        ``apply_decision_answers`` rather than being silently swallowed,
        and -- because it happens before ``resolve_by_id`` is ever reached
        -- the checkbox is left unflipped, not half-applied."""
        import athenaeum.decision_answers as decision_answers_mod

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(pending_path)
        _write_entity_page(wiki_root, uid="page0005", name="Acme")

        def _boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("disk full (simulated)")

        monkeypatch.setattr(
            decision_answers_mod, "_attach_short_name_observation", _boom
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="page0005"
        )

        with pytest.raises(RuntimeError, match="disk full"):
            apply_decision_answers(_wiki_store(wiki_root))

        pending_text = pending_path.read_text(encoding="utf-8")
        assert "- [ ]" in pending_text
        assert "- [x]" not in pending_text

    def test_name_matching_the_current_name_is_a_clean_noop_rename(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Issue athenaeum#2488's rename idempotence carries through: naming
        the page's OWN current name is not an error, no alias/provenance is
        written, and the observation is still attached + the item still
        resolves."""
        from athenaeum.entity_rename import read_rename_provenance
        from athenaeum.models import parse_frontmatter

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(pending_path)
        page_path = _write_entity_page(wiki_root, uid="page0003", name="cwc")

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=qid,
            decision_type="question",
            verdict="page0003",
            name="cwc",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        meta, _body = parse_frontmatter(page_path.read_text(encoding="utf-8"))
        assert meta["name"] == "cwc"
        assert meta.get("aliases", []) == []
        assert read_rename_provenance(_wiki_store(wiki_root)) == []
        assert "cwc tracks the short-name mint policy itself." in page_path.read_text(
            encoding="utf-8"
        )

    def test_the_applier_reads_through_the_store_it_was_given(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3919: the short-name applier looks the target page up through
        the store ``apply_decision_answers`` was handed, and no longer turns the
        pending file's folder back into a store through the path seam."""
        import athenaeum.entity_rename as entity_rename
        from athenaeum import storage

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_short_name_escalated_block(pending_path)
        _write_entity_page(wiki_root, uid="page0003", name="cwc")
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="page0003"
        )
        store = _wiki_store(wiki_root)
        seen: list[Any] = []
        real = entity_rename.resolve_rename_target

        def _spy(arg: Any, *a: Any, **kw: Any) -> Any:
            seen.append(arg)
            return real(arg, *a, **kw)

        def _no_seam(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("the short-name applier resolved a path to a store")

        monkeypatch.setattr(entity_rename, "resolve_rename_target", _spy)
        monkeypatch.setattr(storage, "resolve_store_arg", _no_seam)

        report = apply_decision_answers(store)

        assert report.applied == 1
        assert seen and all(arg is store for arg in seen)


# ---------------------------------------------------------------------------
# TestApplyAudit — AC2, AC4
# ---------------------------------------------------------------------------


class TestApplyAudit:
    def test_apply_records_review(self, wiki_root: Path, raw_root: Path) -> None:
        from athenaeum.calibration import read_calibration_ledger

        audit_id = _seed_audit_item(wiki_root, pid="proposal-1")
        write_decision_answer(
            _raw_store(raw_root), decision_id=audit_id, decision_type="audit", verdict="approve"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        records = read_calibration_ledger(_wiki_store(wiki_root))
        reviews = [r for r in records if r.get("kind") == "review"]
        assert len(reviews) == 1
        assert reviews[0]["id"] == audit_id
        assert reviews[0]["overturned"] is False  # verdict matches sampled verdict

    def test_apply_ingests_the_review_as_a_resolution_claim(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """Issue athenaeum#2017 AC1: a contradiction call (the audit review of a
        sampled contradiction) is ingested as a claim with provenance."""
        from athenaeum.resolution_claims import read_resolution_claims

        audit_id = _seed_audit_item(wiki_root, pid="proposal-1")
        write_decision_answer(
            _raw_store(raw_root), decision_id=audit_id, decision_type="audit", verdict="approve"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))
        assert report.applied == 1

        claims = read_resolution_claims(_wiki_store(wiki_root))
        assert any(
            c.get("decision_id") == audit_id and c.get("decision_type") == "audit"
            for c in claims
        )


# ---------------------------------------------------------------------------
# TestApplyProposedRule — AC3, AC6, athenaeum#921
# ---------------------------------------------------------------------------


def _seed_rule_proposal(
    wiki_root: Path,
    *,
    source: str = "test-source",
    key_fingerprint: str = "a" * 16,
) -> str:
    """Append one ``proposal`` record directly to the rule-proposals ledger
    (bypassing detection/drafting -- no LLM call, no exemplar plumbing) and
    return its deterministic id. Mirrors
    ``tests/test_rule_proposals.py::_write_proposal_record``."""
    import json

    from athenaeum.rule_proposals import (
        PROPOSAL_KIND,
        RULE_PROPOSALS_LEDGER_VERSION,
        _append_jsonl_line,
        default_rule_proposals_ledger_path,
        proposal_item_id,
    )

    item_id = proposal_item_id(source, key_fingerprint)
    rule_name = f"proposed-{item_id[:8]}"
    rule_yaml = (
        "version: 1\n"
        f"name: {rule_name}\n"
        "mode: observe\n"
        f"match:\n  source: {source}\n  key_fingerprint: {key_fingerprint}\n"
        "disposition: drop\n"
    )
    record = {
        "v": RULE_PROPOSALS_LEDGER_VERSION,
        "kind": PROPOSAL_KIND,
        "id": item_id,
        "created_at": "2026-08-21T12:00:00Z",
        "source": source,
        "key_fingerprint": key_fingerprint,
        "count": 3,
        "window_days": 7,
        "threshold": 3,
        "rule_name": rule_name,
        "rule_yaml": rule_yaml,
        "projected_impact": "test impact",
        "rationale": "test rationale",
        "exemplar_refs": [],
        "tier3_linked": False,
        "tier3_note": "not linkable",
        "model": "test-model",
    }
    _append_jsonl_line(
        default_rule_proposals_ledger_path(_wiki_store(wiki_root)),
        json.dumps(record, sort_keys=True) + "\n",
    )
    return item_id


class TestApplyProposedRule:
    def test_schema_round_trips(self, tmp_path: Path) -> None:
        """The answer-FILE format round-trip -- unrelated to the store,
        still valid coverage per athenaeum#921 AC6."""
        path = tmp_path / "rule.md"
        path.write_text(
            render_decision_answer(
                decision_id="rule-1",
                decision_type="proposed-rule",
                verdict="approve",
            ),
            encoding="utf-8",
        )
        parsed = _load_decision_answer(path)
        assert parsed is not None
        assert parsed.decision_type == "proposed-rule"
        assert parsed.verdict == "approve"

    def test_apply_approve_round_trips_to_observe_mode_rule(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.rule_proposals import list_pending_rule_proposals
        from athenaeum.rules import load_rules

        item_id = _seed_rule_proposal(wiki_root)
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", item_id),
            verdict="approve",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 0
        outcome = report.outcomes[0]
        assert outcome.applied is True
        assert outcome.error_code is None

        # The proposal has reached its resolved state.
        assert list_pending_rule_proposals(_wiki_store(wiki_root)) == []

        # knowledge_root is derived as wiki_root.parent (see
        # _apply_proposed_rule_answer's docstring) -- this asserts against
        # that SAME layout, not an assumption about it.
        knowledge_root = wiki_root.parent
        rules, errors = load_rules(_store(knowledge_root))
        assert errors == []
        assert len(rules) == 1
        assert rules[0].mode == "observe"

    def test_apply_reject_round_trips_to_resolved_state(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.rule_proposals import (
            list_pending_rule_proposals,
            read_rule_proposals_ledger,
        )

        item_id = _seed_rule_proposal(wiki_root, source="reject-source")
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", item_id),
            verdict="reject",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 0
        assert list_pending_rule_proposals(_wiki_store(wiki_root)) == []
        ledger = read_rule_proposals_ledger(_wiki_store(wiki_root))
        assert any(r["kind"] == "reject" and r["id"] == item_id for r in ledger)
        # No rule file written on reject.
        assert not (wiki_root.parent / "rules").exists()

    def test_apply_unknown_id_skipped_without_mutation(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        write_decision_answer(
            _raw_store(raw_root),
            decision_id="no-such-proposal",
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", "no-such-proposal"),
            verdict="approve",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        assert report.outcomes[0].error_code == "id_not_found"
        assert not (wiki_root.parent / "rules").exists()

    def test_apply_already_resolved_id_skipped_without_corrupting_state(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.rule_proposals import reject_rule_proposal

        item_id = _seed_rule_proposal(wiki_root, source="already-resolved-source")
        reject_rule_proposal(_wiki_store(wiki_root), proposal_id=item_id)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", item_id),
            verdict="approve",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        assert report.outcomes[0].error_code == "already_resolved"
        # The original reject stands; no approve/rule file materialized.
        assert not (wiki_root.parent / "rules").exists()

    def test_apply_invalid_verdict_skipped_without_mutation(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.rule_proposals import list_pending_rule_proposals

        item_id = _seed_rule_proposal(wiki_root, source="invalid-verdict-source")
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", item_id),
            verdict="maybe",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.outcomes[0].error_code == "invalid_decision"
        # Still pending -- nothing resolved.
        assert len(list_pending_rule_proposals(_wiki_store(wiki_root))) == 1


# ---------------------------------------------------------------------------
# TestRatchetGuardEffortBudgetBreach — issue athenaeum#2449 (athenaeum#2019
# Ratchet guard 1, wired)
# ---------------------------------------------------------------------------

#: Same disagreement trigger/widen step `_seed_auto_apply_threshold_pending`
#: below relies on -- so a proposal seeded here is guaranteed drafted.
_RATCHET_AUTO_APPLY_CONFIG = {
    "librarian": {
        "audit_sample_rate_t1_rejects": 1.0,
        "audit_sample_rate_t2_approvals": 1.0,
        "auto_apply_proposals": {
            "disagreement_trigger": 0.2,
            "widen_step": 0.05,
        },
    }
}


def _seed_auto_apply_threshold_pending(store: Any) -> str:
    """Seed one pending ``auto-apply-threshold`` widen proposal; return its
    id (same calibration-sample-then-review dance that makes
    ``run_auto_apply_proposal_detection`` draft a real widen proposal).
    """
    from athenaeum.auto_apply_proposals import (
        list_pending_auto_apply_threshold_proposals,
        run_auto_apply_proposal_detection,
    )
    from athenaeum.calibration import (
        read_calibration_ledger,
        record_audit_review,
        sample_tier_decision,
    )

    for idx in range(4):
        human_verdict = "approve" if idx < 3 else "reject"
        proposal_id = f"prop-{idx}"
        sample_tier_decision(
            store,
            tier="T1",
            verdict="reject",
            proposal_id=proposal_id,
            reason="test",
            config=_RATCHET_AUTO_APPLY_CONFIG,
        )
        audit_id = next(
            r["id"]
            for r in read_calibration_ledger(store)
            if r.get("kind") == "audit" and r.get("proposal_id") == proposal_id
        )
        record_audit_review(store, audit_id=audit_id, human_verdict=human_verdict)

    run_auto_apply_proposal_detection(
        ["not_a_conflict"], store=store, config=_RATCHET_AUTO_APPLY_CONFIG
    )
    return list_pending_auto_apply_threshold_proposals(store)[0]["id"]


class TestRatchetGuardEffortBudgetBreach:
    """AC1-AC4: an ``approve`` of an auto-apply-threshold widening proposal
    is refused while the decision queue's effort budget is in breach, and
    refused with a DIFFERENT named reason (fails CLOSED) when the breach
    signal cannot be read at all -- operator ruling 2026-11-12. A
    ``reject`` is never refused by this guard either way.

    Each test monkeypatches ``athenaeum.decision_budget.budget_report`` --
    the function :func:`athenaeum.decision_answers.
    _resolve_auto_apply_effort_budget_breach` imports fresh on every call,
    so patching the attribute on its home module is enough to control what
    the guard observes, without needing to engineer a real breach via
    ledger timestamps/thresholds.
    """

    def test_approve_in_breach_is_refused_and_ledger_unchanged(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as decision_budget_mod
        from athenaeum.auto_apply_proposals import (
            list_pending_auto_apply_threshold_proposals,
        )

        item_id = _seed_auto_apply_threshold_pending(_wiki_store(wiki_root))
        pending_before = list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root))

        real_budget_report = decision_budget_mod.budget_report

        def _forced_breach(*args: object, **kwargs: object) -> dict:
            result = real_budget_report(*args, **kwargs)  # type: ignore[arg-type]
            result["breach"] = True
            return result

        monkeypatch.setattr(decision_budget_mod, "budget_report", _forced_breach)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="auto-apply-threshold",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "auto-apply-threshold", item_id),
            verdict="approve",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        outcome = report.outcomes[0]
        assert outcome.applied is False
        assert outcome.error_code == "queue_inflow_breach"
        assert "queue_inflow_breach" in outcome.message
        assert "pending" in outcome.message
        # No ledger append: the proposal is still exactly where it was.
        assert (
            list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root)) == pending_before
        )

    def test_approve_not_in_breach_still_applies(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.auto_apply_proposals import (
            list_pending_auto_apply_threshold_proposals,
        )

        item_id = _seed_auto_apply_threshold_pending(_wiki_store(wiki_root))
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="auto-apply-threshold",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "auto-apply-threshold", item_id),
            verdict="approve",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        outcome = report.outcomes[0]
        assert outcome.applied is True
        assert outcome.error_code is None
        assert list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root)) == []

    def test_reject_in_breach_still_applies(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as decision_budget_mod
        from athenaeum.auto_apply_proposals import (
            list_pending_auto_apply_threshold_proposals,
        )

        item_id = _seed_auto_apply_threshold_pending(_wiki_store(wiki_root))

        real_budget_report = decision_budget_mod.budget_report

        def _forced_breach(*args: object, **kwargs: object) -> dict:
            result = real_budget_report(*args, **kwargs)  # type: ignore[arg-type]
            result["breach"] = True
            return result

        monkeypatch.setattr(decision_budget_mod, "budget_report", _forced_breach)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="auto-apply-threshold",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "auto-apply-threshold", item_id),
            verdict="reject",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        outcome = report.outcomes[0]
        assert outcome.applied is True
        assert outcome.error_code is None
        assert list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root)) == []

    def test_approve_with_unreadable_breach_signal_is_refused_and_ledger_unchanged(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as decision_budget_mod
        from athenaeum.auto_apply_proposals import (
            list_pending_auto_apply_threshold_proposals,
        )

        item_id = _seed_auto_apply_threshold_pending(_wiki_store(wiki_root))
        pending_before = list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root))

        def _boom(*args: object, **kwargs: object) -> dict:
            raise RuntimeError("decision-budget ledger unreadable (test)")

        monkeypatch.setattr(decision_budget_mod, "budget_report", _boom)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="auto-apply-threshold",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "auto-apply-threshold", item_id),
            verdict="approve",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        outcome = report.outcomes[0]
        assert outcome.applied is False
        assert outcome.error_code == "breach_signal_unreadable"
        assert "breach_signal_unreadable" in outcome.message
        assert "pending" in outcome.message
        # No ledger append: the proposal is still exactly where it was.
        assert (
            list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root)) == pending_before
        )

    def test_reject_with_unreadable_breach_signal_still_applies(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as decision_budget_mod
        from athenaeum.auto_apply_proposals import (
            list_pending_auto_apply_threshold_proposals,
        )

        item_id = _seed_auto_apply_threshold_pending(_wiki_store(wiki_root))

        def _boom(*args: object, **kwargs: object) -> dict:
            raise RuntimeError("decision-budget ledger unreadable (test)")

        monkeypatch.setattr(decision_budget_mod, "budget_report", _boom)

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=item_id,
            decision_type="auto-apply-threshold",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "auto-apply-threshold", item_id),
            verdict="reject",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        outcome = report.outcomes[0]
        assert outcome.applied is True
        assert outcome.error_code is None
        assert list_pending_auto_apply_threshold_proposals(_wiki_store(wiki_root)) == []


# ---------------------------------------------------------------------------
# TestBatch — AC5
# ---------------------------------------------------------------------------


class TestBatch:
    def test_no_answers_dir_is_a_clean_noop(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """``raw_root/answers`` not existing at all (nothing has ever
        written an answer file) must not error — it's an empty batch."""
        report = apply_decision_answers(_wiki_store(wiki_root))
        assert report.applied == 0
        assert report.skipped == 0
        assert report.outcomes == []

    def test_mixed_batch_applies_in_one_tick(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """AC5: a ``proposed-rule`` answer participates in a mixed-type
        batch applied in one tick, alongside question/merge/audit."""
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="batch-topic",
            src_a=wiki_root / "feedback_batch_a.md",
            src_b=wiki_root / "feedback_batch_b.md",
        )

        audit_id = _seed_audit_item(wiki_root, pid="batch-proposal")
        rule_id = _seed_rule_proposal(wiki_root, source="batch-rule-source")

        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=audit_id, decision_type="audit", verdict="approve"
        )
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=rule_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", rule_id),
            verdict="approve",
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 4
        assert report.skipped == 0
        assert "- [x]" in pending_path.read_text(encoding="utf-8")
        assert "- [x]" in merges_path.read_text(encoding="utf-8")
        assert (wiki_root / "batch-topic.md").exists()

        from athenaeum.rule_proposals import list_pending_rule_proposals

        assert list_pending_rule_proposals(_wiki_store(wiki_root)) == []

    def test_batch_via_cmd_ingest_answers_end_to_end(self, tmp_path: Path) -> None:
        """The real CLI entry point applies decision answers AND completes
        the legacy question write-back/archive in one locked invocation."""
        import argparse

        from athenaeum._cmd_pending import cmd_ingest_answers

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        # Issue athenaeum#1804: the default block's source ref must resolve, or
        # this non-empty-answer/detector-raised block is now HELD instead of
        # archived — this test is about the CLI end-to-end tick, not the
        # hold path.
        (raw / "sessions").mkdir()
        (raw / "sessions" / "20240406T120000Z-aabb0011.md").write_text(
            "Acme Corp raw session notes.\n", encoding="utf-8"
        )
        pending_path = wiki / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw), decision_id=qid, decision_type="question", verdict="Series B."
        )

        rc = cmd_ingest_answers(argparse.Namespace(path=tmp_path))

        assert rc == 0
        assert (wiki / "_pending_questions_archive.md").exists()

    def test_ingest_answers_verbose_prints_fold_skip_detail(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Issue athenaeum#2076 AC2: ``--verbose`` prints the proposal id,
        dimension, and both values for a ``fold_widen_impossible`` skip —
        absent without the flag, present with it, additive only."""
        import argparse

        from athenaeum._cmd_pending import cmd_ingest_answers
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        target = wiki / "canonical.md"
        target.write_text(
            "---\nname: Canonical\ntype: concept\n---\nOLD\n", encoding="utf-8"
        )
        src_a = wiki / "old-a.md"
        src_a.write_text(
            "---\nname: Old A\ntype: concept\nmemory_class: guideline\n---\na\n",
            encoding="utf-8",
        )
        src_b = wiki / "old-b.md"
        src_b.write_text(
            "---\nname: Old B\ntype: concept\nmemory_class: fact\n---\nb\n",
            encoding="utf-8",
        )
        init_git_repo(wiki)

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="athenaeum#1577 qualified-name scan: same qualified name",
            draft_merged_body="NEW\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw), decision_id=mid, decision_type="merge", verdict="approve"
        )

        rc = cmd_ingest_answers(argparse.Namespace(path=tmp_path, verbose=True))
        assert rc == 0
        out = capsys.readouterr().out
        assert "fold_widen_impossible" in out
        assert f"proposal={mid}" in out
        assert "dimension='memory-class'" in out
        assert "value_a='fact'" in out or "value_b='fact'" in out


class TestWidenQuestionAnswerPath:
    """Issue athenaeum#2115 AC1/AC2: an approved fold that hit
    ``fold_widen_impossible`` is unblocked by answering its question through
    the real ``ingest-answers`` entry point."""

    @staticmethod
    def _setup(tmp_path: Path) -> tuple[Path, Path, Path, str]:
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        target = wiki / "canonical.md"
        target.write_text(
            "---\nname: Canonical\ntype: concept\n---\nOLD\n", encoding="utf-8"
        )
        sources = []
        for name, cls in (("old-a", "guideline"), ("old-b", "fact")):
            src = wiki / f"{name}.md"
            src.write_text(
                f"---\nname: {name}\ntype: concept\nmemory_class: {cls}\n---\nx\n",
                encoding="utf-8",
            )
            sources.append(str(src))
        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="Canonical",
            sources=sources,
            rationale="athenaeum#1577 qualified-name scan: same qualified name",
            draft_merged_body="NEW\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        mid = parse_pending_merges(merges_path)[0].id
        write_decision_answer(
            _raw_store(raw), decision_id=mid, decision_type="merge", verdict="approve"
        )
        return wiki, raw, target, mid

    @staticmethod
    def _tick(tmp_path: Path) -> None:
        import argparse

        from athenaeum._cmd_pending import cmd_ingest_answers

        assert cmd_ingest_answers(argparse.Namespace(path=tmp_path, verbose=True)) == 0

    def test_answering_the_question_unblocks_the_approved_fold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.answers import parse_pending_questions
        from athenaeum.provenance import read_merge_provenance

        monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
        wiki, raw, target, mid = self._setup(tmp_path)

        self._tick(tmp_path)  # refused; raises the question
        (question,) = parse_pending_questions(wiki / "_pending_questions.md")
        assert "memory_class" not in target.read_text(encoding="utf-8")

        write_decision_answer(
            _raw_store(raw), decision_id=question.id, decision_type="question", verdict="guideline"
        )
        self._tick(tmp_path)  # answer recorded + archived
        self._tick(tmp_path)  # the approved fold now applies

        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "guideline"
        record = read_merge_provenance(wiki)[0]
        assert record["widen_answers"] == {"memory-class": question.id}

    def test_free_text_answer_is_refused_and_not_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.answers import parse_pending_questions

        monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
        wiki, raw, target, mid = self._setup(tmp_path)
        self._tick(tmp_path)
        (question,) = parse_pending_questions(wiki / "_pending_questions.md")
        write_decision_answer(
            _raw_store(raw),
            decision_id=question.id,
            decision_type="question",
            verdict="whatever you think is best",
        )

        report = apply_decision_answers(_wiki_store(wiki))

        outcome = next(o for o in report.outcomes if o.decision_id == question.id)
        assert outcome.applied is False
        assert outcome.error_code == "invalid_decision"
        (still_open,) = parse_pending_questions(wiki / "_pending_questions.md")
        assert still_open.answered is False


# ---------------------------------------------------------------------------
# TestFailSoft — AC6
# ---------------------------------------------------------------------------


class TestFailSoft:
    def test_unknown_question_id_logged_and_skipped(
        self, wiki_root: Path, raw_root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # File exists but carries no matching block, so the outcome is a
        # genuine "id not found" rather than "file missing".
        (wiki_root / "_pending_questions.md").write_text(
            "# Pending Questions\n\n", encoding="utf-8"
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id="no-such-id", decision_type="question", verdict="x"
        )
        with caplog.at_level(logging.INFO, logger="athenaeum.decision_answers"):
            report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.skipped == 1
        assert report.outcomes[0].error_code == "id_not_found"
        assert any("no-such-id" in rec.message for rec in caplog.records)

    def test_already_answered_question_logged_and_skipped_without_reapplying(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        # Answer it once, directly (bypassing the decision-answer path) so
        # it is already answered by the time the decision-answer file lands.
        from athenaeum.answers import resolve_by_id

        first = resolve_by_id(pending_path, qid, "already answered directly")
        assert first["ok"] is True

        write_decision_answer(
            _raw_store(raw_root),
            decision_id=qid,
            decision_type="question",
            verdict="a second, different answer",
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.outcomes[0].error_code == "already_answered"
        # The original answer must survive untouched — no corruption.
        text = pending_path.read_text(encoding="utf-8")
        assert "already answered directly" in text
        assert "a second, different answer" not in text

    def test_already_resolved_merge_logged_and_skipped(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.pending_merges import resolve_merge

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="already-topic",
            src_a=wiki_root / "feedback_g.md",
            src_b=wiki_root / "feedback_h.md",
        )
        first = resolve_merge(merges_path, mid, "reject", store=_wiki_store(wiki_root))
        assert first["ok"] is True

        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.outcomes[0].error_code == "already_resolved"
        # Original reject decision untouched; no approve target written.
        assert not (wiki_root / "already-topic.md").exists()

    def test_already_reviewed_audit_logged_and_skipped(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        from athenaeum.calibration import record_audit_review

        audit_id = _seed_audit_item(wiki_root, pid="dup-proposal")
        store = _wiki_store(wiki_root)
        record_audit_review(store, audit_id=audit_id, human_verdict="approve")

        write_decision_answer(
            _raw_store(raw_root), decision_id=audit_id, decision_type="audit", verdict="reject"
        )
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.outcomes[0].error_code == "already_resolved"

    def test_malformed_answer_file_skipped_batch_continues(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        answers_dir = raw_root / "answers"
        answers_dir.mkdir(parents=True)
        # Malformed: decision_id present but decision_type missing.
        (answers_dir / "20260101T000000Z-bad.md").write_text(
            "---\nsource: decision_answer\ndecision_id: bad1\nverdict: x\n"
            "resolved_at: 2026-01-01T00:00:00Z\n---\n\nbody\n",
            encoding="utf-8",
        )

        # A good file in the same batch must still apply.
        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 1
        malformed_outcomes = [o for o in report.outcomes if o.error_code == "malformed"]
        assert len(malformed_outcomes) == 1
        assert malformed_outcomes[0].decision_id is None
        # The malformed file is left in place, not deleted (audit trail).
        assert (answers_dir / "20260101T000000Z-bad.md").exists()

    def test_stale_page_split_answer_file_skipped_batch_continues(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        """athenaeum#2465: a pre-upgrade ``page-split`` answer file sitting in
        an operator's queue must not crash ``apply_decision_answers`` -- it
        is skipped the same way :data:`VALID_DECISION_TYPES` refuses any
        other unrecognized ``decision_type`` (see
        ``TestLoadDecisionAnswerEdgeCases::
        test_removed_page_split_decision_type_raises_malformed``), and a good
        file in the same batch still applies.

        Written as raw frontmatter text, not via ``write_decision_answer``
        -- that helper itself now refuses ``decision_type="page-split"``
        (it validates against the same :data:`VALID_DECISION_TYPES`), so it
        cannot construct the stale file this test needs; a file written by
        a pre-upgrade athenaeum version would have no such guard.
        """
        answers_dir = raw_root / "answers"
        answers_dir.mkdir(parents=True)
        (answers_dir / "20260101T000000Z-page-split-ps1.md").write_text(
            "---\nsource: decision_answer\ndecision_id: ps1\n"
            "decision_type: page-split\nverdict: approve\n"
            "resolved_at: 2026-01-01T00:00:00Z\n---\n\nbody\n",
            encoding="utf-8",
        )

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 1
        assert report.skipped == 1
        malformed_outcomes = [o for o in report.outcomes if o.error_code == "malformed"]
        assert len(malformed_outcomes) == 1
        assert malformed_outcomes[0].decision_id is None
        # The stale file is left in place, not deleted (audit trail).
        assert (answers_dir / "20260101T000000Z-page-split-ps1.md").exists()

    def test_invalid_merge_verdict_rejected_without_mutation(
        self, wiki_root: Path, raw_root: Path
    ) -> None:
        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="invalid-verdict-topic",
            src_a=wiki_root / "feedback_i.md",
            src_b=wiki_root / "feedback_j.md",
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="maybe"
        )

        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 0
        assert report.outcomes[0].error_code == "invalid_decision"
        assert "- [ ]" in merges_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# TestNoLLMCall — AC2 ("no language-model call")
# ---------------------------------------------------------------------------


class TestNoLLMCall:
    def test_apply_never_calls_the_llm_backend(
        self, wiki_root: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import provider

        def _boom(*args: object, **kwargs: object) -> None:
            raise AssertionError(
                "apply_decision_answers must never touch the LLM backend"
            )

        monkeypatch.setattr(provider, "build_llm_client", _boom)

        pending_path = wiki_root / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="no-llm-topic",
            src_a=wiki_root / "feedback_k.md",
            src_b=wiki_root / "feedback_l.md",
        )
        audit_id = _seed_audit_item(wiki_root, pid="no-llm-proposal")
        rule_id = _seed_rule_proposal(wiki_root, source="no-llm-rule-source")

        write_decision_answer(
            _raw_store(raw_root), decision_id=qid, decision_type="question", verdict="Series B."
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=mid, decision_type="merge", verdict="approve"
        )
        write_decision_answer(
            _raw_store(raw_root), decision_id=audit_id, decision_type="audit", verdict="approve"
        )
        write_decision_answer(
            _raw_store(raw_root),
            decision_id=rule_id,
            decision_type="proposed-rule",
            shown_fingerprint=_shown(raw_root.parent / "wiki", "proposed-rule", rule_id),
            verdict="approve",
        )

        # Must not raise -- proves the LLM entry point was never invoked,
        # even on the real (not fail-closed) proposed-rule approve path.
        report = apply_decision_answers(_wiki_store(wiki_root))

        assert report.applied == 4  # question + merge + audit + proposed-rule
        assert report.skipped == 0


# ---------------------------------------------------------------------------
# TestMutatorsDefer — AC4
# ---------------------------------------------------------------------------

# athenaeum#2460: the legacy ``block`` / ``error`` / ``resolved_block``
# aliases were removed from every resolve_question / resolve_merge /
# review_audit_item response. Every mutator result checked below is swept
# for these keys.
_LEGACY_MCP_RESPONSE_KEYS = {"block", "error", "resolved_block"}


class TestMutatorsDefer:
    def _server(self, tmp_path: Path, *, wiki: Path, raw: Path):
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        return create_server(store=raw, wiki_store=wiki)

    def _call(self, server, name: str, caller):
        import asyncio

        async def _run():
            tool = await server.get_tool(name)
            return caller(tool.fn)

        return asyncio.run(_run())

    def test_a_raw_folder_that_is_not_the_stores_is_refused_not_filed_elsewhere(
        self, tmp_path: Path
    ) -> None:
        """The answer writers file under the store's own ``raw/answers/``, so a server
        given another raw folder refuses the adjudication tools (athenaeum#3919)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "elsewhere" / "raw"
        raw.mkdir(parents=True)
        qid = _write_question_block(wiki / "_pending_questions.md")

        server = self._server(tmp_path, wiki=wiki, raw=raw)
        calls = {
            "resolve_question": lambda fn: fn(qid, "Series B.", apply="deferred"),
            "resolve_merge": lambda fn: fn(qid, "approve", apply="deferred"),
        }
        for name, caller in calls.items():
            result = self._call(server, name, caller)
            assert result["ok"] is False, name
            assert result["error_code"] == "unsupported_layout", name
            assert result["answer_file"] is None, name
        assert not list((tmp_path / "raw").rglob("*.md"))  # nothing filed under the store's raw
        assert not list(raw.rglob("*.md"))

    def test_resolve_question_defers_and_writes_answer_file(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        pending_path = wiki / "_pending_questions.md"
        qid = _write_question_block(pending_path)

        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(
            server, "resolve_question", lambda fn: fn(qid, "Series B.", apply="deferred")
        )

        assert result["ok"] is True
        assert result["deferred"] is True
        assert result["decision_id"] == qid
        answer_file = Path(result["answer_file"])
        assert answer_file.exists()
        # Not yet applied -- checkbox still unchecked.
        assert "- [x]" not in pending_path.read_text(encoding="utf-8")
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    def test_resolve_question_preflight_still_reports_already_answered(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        pending_path = wiki / "_pending_questions.md"
        qid = _write_question_block(pending_path)
        from athenaeum.answers import resolve_by_id

        resolve_by_id(pending_path, qid, "already answered")

        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(server, "resolve_question", lambda fn: fn(qid, "second"))

        assert result["ok"] is False
        assert result["error_code"] == "already_answered"
        # Nothing written on the error path.
        assert not (raw / "answers").exists()
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    def test_resolve_merge_defers_and_writes_answer_file(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        merges_path = wiki / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="mcp-topic",
            src_a=wiki / "feedback_mcp_a.md",
            src_b=wiki / "feedback_mcp_b.md",
        )

        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(
            server, "resolve_merge", lambda fn: fn(mid, "approve", "note text", apply="deferred")
        )

        assert result["ok"] is True
        assert result["deferred"] is True
        answer_file = Path(result["answer_file"])
        assert answer_file.exists()
        # Not yet applied -- no target page written, checkbox unflipped.
        assert not (wiki / "mcp-topic.md").exists()
        assert "- [x]" not in merges_path.read_text(encoding="utf-8")
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    def test_resolve_merge_preflight_still_reports_invalid_decision(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(
            server, "resolve_merge", lambda fn: fn("whatever", "bogus-decision")
        )
        assert result["ok"] is False
        assert result["error_code"] == "invalid_decision"
        assert not (raw / "answers").exists()
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    def test_review_audit_item_defers_and_writes_answer_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        audit_id = _seed_audit_item(wiki, pid="mcp-proposal")

        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(
            server, "review_audit_item", lambda fn: fn(audit_id, "approve", apply="deferred")
        )

        assert result["ok"] is True
        assert result["deferred"] is True
        answer_file = Path(result["answer_file"])
        assert answer_file.exists()
        # Not yet applied -- no review record in the ledger.
        from athenaeum.calibration import read_calibration_ledger

        records = read_calibration_ledger(_store(wiki.parent))
        assert not [r for r in records if r.get("kind") == "review"]
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    def test_review_audit_item_preflight_still_reports_unknown_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = tmp_path / "raw"
        raw.mkdir()
        server = self._server(tmp_path, wiki=wiki, raw=raw)
        result = self._call(
            server, "review_audit_item", lambda fn: fn("no-such-id", "approve")
        )
        assert result["ok"] is False
        assert result["error_code"] == "id_not_found"
        assert not (_LEGACY_MCP_RESPONSE_KEYS & set(result))

    @pytest.mark.parametrize(
        ("name", "call"),
        [
            ("resolve_question", lambda fn: fn("no-such-id", "an answer")),
            ("resolve_merge", lambda fn: fn("no-such-id", "reject")),
        ],
    )
    def test_kill_switch_response_has_no_legacy_keys(
        self, tmp_path: Path, name: str, call
    ) -> None:
        # athenaeum#2460: the kill-switch refusal shape (``_kill_switch_result``)
        # used to carry legacy ``block`` / ``error`` / ``resolved_block``
        # aliases alongside ``message`` — removed for every mutator it backs.
        from athenaeum import killswitch

        # The server holds a store on the knowledge root (athenaeum#3486), and a cache
        # directory inside a store is refused: keep the cache beside it, not under it.
        wiki = tmp_path / "kb" / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "kb" / "raw"
        raw.mkdir()
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        killswitch.disable(killswitch.SCOPE_ALL, cache_dir=cache_dir)

        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        server = create_server(store=raw, wiki_store=wiki, cache_dir=cache_dir)
        result = self._call(server, name, call)

        assert result["ok"] is False
        assert result["error_code"] == "disabled"
        assert result.get("message")
        assert "block" not in result
        assert "error" not in result
        assert "resolved_block" not in result


# ---------------------------------------------------------------------------
# Preflight helpers (used directly by the mutators; light unit coverage)
# ---------------------------------------------------------------------------


class TestPreflightHelpers:
    def test_preflight_question_file_missing(self, tmp_path: Path) -> None:
        ok, code, _ = preflight_question(tmp_path / "nope.md", "any-id")
        assert ok is False
        assert code == "file_missing"

    def test_preflight_merge_invalid_decision_short_circuits_before_file_check(
        self, tmp_path: Path
    ) -> None:
        ok, code, _ = preflight_merge(tmp_path / "nope.md", "any-id", "bogus")
        assert ok is False
        assert code == "invalid_decision"

    def test_preflight_audit_unknown_id(self, wiki_root: Path) -> None:
        ok, code, _ = preflight_audit(_wiki_store(wiki_root), "no-such-id")
        assert ok is False
        assert code == "id_not_found"

    def test_preflight_question_id_not_found_with_file_present(
        self, wiki_root: Path
    ) -> None:
        pending_path = wiki_root / "_pending_questions.md"
        _write_question_block(pending_path)
        ok, code, _ = preflight_question(pending_path, "no-such-id")
        assert ok is False
        assert code == "id_not_found"

    def test_preflight_merge_file_missing(self, wiki_root: Path) -> None:
        ok, code, _ = preflight_merge(
            wiki_root / "_pending_merges.md", "any-id", "approve"
        )
        assert ok is False
        assert code == "file_missing"

    def test_preflight_merge_id_not_found_with_file_present(
        self, wiki_root: Path
    ) -> None:
        merges_path = wiki_root / "_pending_merges.md"
        _write_merge(
            merges_path,
            target="preflight-topic",
            src_a=wiki_root / "feedback_pf_a.md",
            src_b=wiki_root / "feedback_pf_b.md",
        )
        ok, code, _ = preflight_merge(merges_path, "no-such-id", "approve")
        assert ok is False
        assert code == "id_not_found"

    def test_preflight_merge_already_resolved(self, wiki_root: Path) -> None:
        from athenaeum.pending_merges import resolve_merge

        merges_path = wiki_root / "_pending_merges.md"
        mid = _write_merge(
            merges_path,
            target="preflight-resolved-topic",
            src_a=wiki_root / "feedback_pf_c.md",
            src_b=wiki_root / "feedback_pf_d.md",
        )
        resolve_merge(merges_path, mid, "reject", store=_wiki_store(wiki_root))
        ok, code, _ = preflight_merge(merges_path, mid, "approve")
        assert ok is False
        assert code == "already_resolved"

    def test_preflight_audit_already_resolved(self, wiki_root: Path) -> None:
        from athenaeum.calibration import record_audit_review

        audit_id = _seed_audit_item(wiki_root, pid="preflight-proposal")
        store = _wiki_store(wiki_root)
        record_audit_review(store, audit_id=audit_id, human_verdict="approve")
        ok, code, _ = preflight_audit(_wiki_store(wiki_root), audit_id)
        assert ok is False
        assert code == "already_resolved"


class TestLoadDecisionAnswerEdgeCases:
    """Direct unit coverage of ``_load_decision_answer``'s schema-validation
    branches (each corresponds to one flavor of "malformed" AC6 covers via
    ``apply_decision_answers``'s batch loop)."""

    def test_unreadable_file_raises_malformed(self, tmp_path: Path) -> None:
        # A directory is not readable as text -- read_text() raises OSError.
        a_directory = tmp_path / "not-a-file.md"
        a_directory.mkdir()
        with pytest.raises(MalformedDecisionAnswer):
            _load_decision_answer(a_directory)

    def test_empty_decision_id_raises_malformed(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.md"
        path.write_text(
            "---\nsource: decision_answer\ndecision_id: \"\"\n"
            "decision_type: question\nverdict: x\n---\n\nbody\n",
            encoding="utf-8",
        )
        with pytest.raises(MalformedDecisionAnswer):
            _load_decision_answer(path)

    def test_missing_verdict_raises_malformed(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.md"
        path.write_text(
            "---\nsource: decision_answer\ndecision_id: q1\n"
            "decision_type: question\n---\n\nbody\n",
            encoding="utf-8",
        )
        with pytest.raises(MalformedDecisionAnswer):
            _load_decision_answer(path)

    def test_removed_page_split_decision_type_raises_malformed(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2465: ``page-split`` was a registered ``decision_type``
        and is now removed from :data:`VALID_DECISION_TYPES`. An existing
        answer file an operator drafted before the upgrade (or a stale
        pending-decisions entry carried over the same way) must not crash
        the loader -- it is refused the same way any other unrecognized
        ``decision_type`` is, via :class:`MalformedDecisionAnswer`.
        """
        assert "page-split" not in VALID_DECISION_TYPES
        path = tmp_path / "stale-page-split.md"
        path.write_text(
            "---\nsource: decision_answer\ndecision_id: ps1\n"
            "decision_type: page-split\nverdict: approve\n"
            "resolved_at: 2026-01-01T00:00:00Z\n---\n\nbody\n",
            encoding="utf-8",
        )
        with pytest.raises(MalformedDecisionAnswer):
            _load_decision_answer(path)

    def test_render_rejects_empty_verdict(self) -> None:
        with pytest.raises(ValueError):
            render_decision_answer(decision_id="x", decision_type="question", verdict="")


# ---------------------------------------------------------------------------
# Storage wave (athenaeum#3260): every read-modify-write re-plans on conflict
# ---------------------------------------------------------------------------


def _race_once(monkeypatch: pytest.MonkeyPatch, target: Path, mutate) -> list[int]:
    """Make the first ``decision_answers._write_text`` to *target* lose a race.

    *mutate* runs just before that write (a concurrent writer), so the version the
    caller read is stale. The returned list counts the writes to *target*.
    """
    import athenaeum.decision_answers as da

    real = da._write_text
    calls: list[int] = []

    def racing(path: Path, text: str, **kwargs: object) -> str:
        if path == target:
            calls.append(1)
            if len(calls) == 1:
                mutate()
        return real(path, text, **kwargs)

    monkeypatch.setattr(da, "_write_text", racing)
    return calls


class TestStorageConflicts:
    def test_answer_file_name_collision_takes_the_next_counter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import datetime as real_datetime

        import athenaeum.decision_answers as da

        class _Frozen(real_datetime.datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[no-untyped-def]
                return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)

        monkeypatch.setattr(da, "datetime", _Frozen)
        raw_root = tmp_path / "raw"
        kwargs = dict(decision_id="abc123", decision_type="question", verdict="yes")
        first = write_decision_answer(_raw_store(raw_root), **kwargs)
        second = write_decision_answer(_raw_store(raw_root), **kwargs)
        assert second.name == first.name.replace(".md", "-1.md")
        assert first.read_text(encoding="utf-8") != ""
        assert second.exists() and first != second

    def test_attached_observation_replans_against_the_changed_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_answers as da
        import athenaeum.schemas as schemas

        monkeypatch.setattr(schemas, "validate_wiki_meta", lambda meta: None)
        page = tmp_path / "page.md"
        page.write_text("---\nname: Page\n---\nBody.\n", encoding="utf-8")

        def concurrent_writer() -> None:
            page.write_text("---\nname: Page\n---\nBody.\nAdded meanwhile.\n", encoding="utf-8")

        calls = _race_once(monkeypatch, page, concurrent_writer)
        da._attach_short_name_observation(page, observation="Parked fact.", decision_id="d1")

        assert len(calls) == 2
        text = page.read_text(encoding="utf-8")
        assert "Added meanwhile." in text  # the concurrent edit was not overwritten
        assert "Parked fact." in text  # and the observation landed on top of it

    def test_coordinate_answer_replans_the_pair_against_the_changed_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.storage.runlock import RunLock
        from tests.test_coordinate_scope_sameness import (
            _same_subject_verdict,
            _seed_same_subject_scope_pending,
        )

        (tmp_path / "wiki").mkdir()
        with RunLock(tmp_path) as lock:
            path_a, path_b, id_a, id_b, pair_key, pq = _seed_same_subject_scope_pending(
                tmp_path / "wiki", scope_a="one scope", scope_b="another scope"
            )
            write_decision_answer(
                _store(tmp_path),
                decision_id=pq.id,
                decision_type="coordinate",
                verdict=_same_subject_verdict(pair_key, id_a, id_b),
            )

            def concurrent_writer() -> None:
                path_a.write_text(
                    path_a.read_text(encoding="utf-8") + "\nAdded meanwhile.\n", encoding="utf-8"
                )

            calls = _race_once(monkeypatch, path_a, concurrent_writer)
            report = apply_decision_answers(_store(tmp_path), lock=lock, client=None)

        assert report.applied == 1
        assert len(calls) == 2
        meta_a, body_a = parse_frontmatter(path_a.read_text(encoding="utf-8"))
        assert "Added meanwhile." in body_a  # the concurrent edit survived
        assert meta_a.get("subject") == "alice"  # and the coordinate landed on the fresh text


class TestSurfaceAsTheWikiSide:
    """A store's surface named as the wiki location stays that surface (athenaeum#3903).

    Handing only a store to the next converted function would resolve the main
    ``wiki/`` instead.
    """

    def test_fingerprints_apply_and_scan_read_the_surface(self, tmp_path: Path) -> None:
        from athenaeum import storage as st
        from athenaeum.answers import parse_pending_questions
        from athenaeum.decision_answers import current_fingerprints, scan_unapplied_answers

        for d in ("wiki", "raw", "excluded"):
            (tmp_path / d).mkdir()
        (tmp_path / "wiki" / "a.md").write_bytes(b"a")
        surf = tmp_path / "excluded"
        pending = surf / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme Corp" (from sessions/x.md)\n'
            "- [ ] Is Acme still Series A?\n**Conflict type**: principled\n"
            "**Description**: d\n",
            encoding="utf-8",
        )
        qid = parse_pending_questions(pending)[0].id
        with st.acting_as(st.Caller.system("cli")):
            surface_store = st.open_facade({"storage": {"history": "none"}}, tmp_path)
            fps = current_fingerprints(surface_store, "question", qid, location="excluded")
            assert fps
            write_decision_answer(
                surface_store,
                decision_id=qid,
                decision_type="question",
                verdict="yes",
                shown_fingerprint=min(fps),
                location="excluded",
            )
            assert (
                len(scan_unapplied_answers(surface_store, decision_id=qid, location="excluded"))
                == 1
            )
            report = apply_decision_answers(surface_store, location="excluded")
        assert [(o.applied, o.error_code) for o in report.outcomes] == [(True, None)]
        assert "- [x]" in pending.read_text()


class TestFindPageByIdWithoutAUsableStore:
    """``_find_page_path_by_id`` is a best-effort lookup: a store argument that names no
    wiki is a miss, not a crash (athenaeum#3919)."""

    @pytest.mark.parametrize("unusable", [None, "not-a-store", 3])
    def test_an_object_that_is_not_a_store_is_a_miss(self, unusable: Any) -> None:
        from athenaeum.decision_answers import _find_page_path_by_id

        assert _find_page_path_by_id(unusable, "any-page-id") is None

    def test_a_location_the_store_does_not_have_is_a_miss(self, tmp_path: Path) -> None:
        from athenaeum.decision_answers import _find_page_path_by_id

        (tmp_path / "wiki").mkdir()
        assert _find_page_path_by_id(_store(tmp_path), "any-page-id", location="nope") is None
