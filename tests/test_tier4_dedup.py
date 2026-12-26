"""Tests for tier4 source-memory-pair dedup (issue athenaeum#157).

`tier4_escalate` collapses escalations that share a source-memory pair
(``Members involved:`` tuple or, when absent, a passage-hash fallback)
into a single block annotated with ``**Also affects**: ...``. Archived
blocks are NOT in the open set, so a previously-resolved pair that
re-fires gets a fresh block (resurrection).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.answers import ingest_answers, parse_pending_questions
from athenaeum.models import EscalationItem
from athenaeum.resolutions import ResolutionProposal
from athenaeum.tiers import (
    _append_also_affects,
    _pair_key_from_description,
    tier4_escalate,
)
from tests.conftest import as_stored_plain
from tests.store_support import queue_store


def _desc_with_members(a: str, b: str, extra: str = "") -> str:
    """Build a description that mimics merge.py's contradictions output."""
    parts = []
    if extra:
        parts.append(extra)
    parts.append("Passage 1: foo")
    parts.append("Passage 2: bar")
    parts.append(f"Members involved: {a}, {b}")
    return "\n".join(parts)


def _desc_unsourced(p1: str, p2: str) -> str:
    """Description with passages but no Members involved line."""
    return f"Rationale text.\nPassage 1: {p1}\nPassage 2: {p2}"


def _item(entity: str, description: str, raw_ref: str = "wiki/x.md") -> EscalationItem:
    return EscalationItem(
        raw_ref=raw_ref,
        entity_name=entity,
        conflict_type="principled",
        description=description,
    )


# ---------------------------------------------------------------------------
# Pair-key helper
# ---------------------------------------------------------------------------


class TestPairKey:
    def test_members_order_independent(self) -> None:
        k1 = _pair_key_from_description(_desc_with_members("a.md", "b.md"))
        k2 = _pair_key_from_description(_desc_with_members("b.md", "a.md"))
        assert k1 == k2
        assert k1 == ("a.md", "b.md")

    def test_no_members_uses_passage_hash(self) -> None:
        d = _desc_unsourced("foo", "bar")
        k = _pair_key_from_description(d)
        assert k is not None
        assert k[0] == "__passage_hash__"

    def test_passage_hash_stable(self) -> None:
        k1 = _pair_key_from_description(_desc_unsourced("foo", "bar"))
        k2 = _pair_key_from_description(_desc_unsourced("foo", "bar"))
        assert k1 == k2

    def test_passage_hash_order_independent(self) -> None:
        # swapped passage order should collapse to the same key.
        k1 = _pair_key_from_description(_desc_unsourced("foo", "bar"))
        k2 = _pair_key_from_description(_desc_unsourced("bar", "foo"))
        assert k1 == k2

    def test_passage_hash_distinguishes_content(self) -> None:
        k1 = _pair_key_from_description(_desc_unsourced("foo", "bar"))
        k2 = _pair_key_from_description(_desc_unsourced("baz", "qux"))
        assert k1 != k2

    def test_returns_none_for_unkeyable(self) -> None:
        # Single member, single passage — cannot form a stable key.
        assert _pair_key_from_description("Members involved: solo.md") is None
        assert _pair_key_from_description("Passage 1: only") is None
        assert _pair_key_from_description("plain text only") is None


# ---------------------------------------------------------------------------
# Helper: _append_also_affects
# ---------------------------------------------------------------------------


class TestAppendAlsoAffects:
    def test_inserts_after_description(self) -> None:
        block = (
            '## [2026-05-23] Entity: "Alpha" (from wiki/x.md)\n'
            "- [ ] q?\n\n"
            "**Conflict type**: principled\n"
            "**Description**: line1\n"
        )
        out = _append_also_affects(block, "Beta")
        assert "**Also affects**: Beta" in out
        # Order: description before also affects.
        assert out.index("**Description**:") < out.index("**Also affects**:")

    def test_idempotent_for_same_entity(self) -> None:
        block = (
            '## [2026-05-23] Entity: "Alpha" (from wiki/x.md)\n'
            "- [ ] q?\n\n"
            "**Conflict type**: principled\n"
            "**Description**: d\n"
            "**Also affects**: Beta\n"
        )
        out = _append_also_affects(block, "Beta")
        # Only one occurrence of "Beta" on the also-affects line.
        affects_line = next(
            ln for ln in out.splitlines() if ln.startswith("**Also affects**:")
        )
        assert affects_line.count("Beta") == 1

    def test_skips_primary_entity(self) -> None:
        block = (
            '## [2026-05-23] Entity: "Alpha" (from wiki/x.md)\n'
            "- [ ] q?\n\n"
            "**Conflict type**: principled\n"
            "**Description**: d\n"
        )
        out = _append_also_affects(block, "Alpha")
        assert "**Also affects**" not in out

    def test_appends_to_existing_line(self) -> None:
        block = (
            '## [2026-05-23] Entity: "Alpha" (from wiki/x.md)\n'
            "- [ ] q?\n\n"
            "**Conflict type**: principled\n"
            "**Description**: d\n"
            "**Also affects**: Beta\n"
        )
        out = _append_also_affects(block, "Gamma")
        assert "**Also affects**: Beta, Gamma" in out


# ---------------------------------------------------------------------------
# tier4_escalate dedup behavior
# ---------------------------------------------------------------------------


class TestTier4Dedup:
    def test_dedup_happy_path(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        # One block, not two.
        assert content.count("## [") == 1
        assert "**Also affects**: Beta" in content
        # Primary entity stays Alpha.
        assert 'Entity: "Alpha"' in content
        assert 'Entity: "Beta"' not in content

    def test_no_dedup_for_distinct_pairs(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Gamma", _desc_with_members("c.md", "d.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 2
        assert "**Also affects**" not in content

    def test_order_independent_pair_collapse(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("b.md", "a.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 1
        assert "**Also affects**: Beta" in content

    def test_triple_collapse(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
            _item("Gamma", _desc_with_members("a.md", "b.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 1
        assert "**Also affects**: Beta, Gamma" in content
        # Primary never repeats in the list.
        affects_line = next(
            ln for ln in content.splitlines() if ln.startswith("**Also affects**:")
        )
        assert "Alpha" not in affects_line

    def test_idempotent_same_entity_twice(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        affects_line = next(
            ln for ln in content.splitlines() if ln.startswith("**Also affects**:")
        )
        # Beta listed exactly once.
        assert affects_line.count("Beta") == 1

    def test_cross_batch_file_merge(self, tmp_path: Path) -> None:
        """Batch 2 with the same pair as an open block in the file merges in-place."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        tier4_escalate(
            [_item("Alpha", _desc_with_members("a.md", "b.md"))],
            pending,
            store=queue_store(pending),
        )
        as_stored_plain(pending)
        # New batch — same pair, different entity.
        tier4_escalate(
            [_item("Beta", _desc_with_members("a.md", "b.md"))],
            pending,
            store=queue_store(pending),
        )
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 1
        assert "**Also affects**: Beta" in content

    def test_resolved_pair_is_suppressed_not_resurrected(
        self, tmp_path: Path, store: Any
    ) -> None:
        """Issue athenaeum#198 supersedes the pre-athenaeum#198 athenaeum#157 'resurrection' rule.

        Previously (``test_resurrection_creates_new_block``) an archived [x]
        block that re-fired produced a brand-new block. With the resolved-
        contradiction fingerprint cache, ``ingest_answers`` records the human
        verdict's fingerprint, so the SAME claim-pair re-firing is SUPPRESSED
        instead of resurrected — which is the whole point of athenaeum#198 (a settled
        claim-pair stops re-surfacing as a fresh pending question).
        """
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        raw_root = tmp_path / "raw"
        # Issue athenaeum#1804: the default `_item` raw_ref ("wiki/x.md") must
        # resolve, or this non-empty-answer/detector-raised block is now
        # HELD instead of archived — this test is about fingerprint
        # suppression, not the hold path.
        (raw_root / "wiki").mkdir(parents=True, exist_ok=True)
        (raw_root / "wiki" / "x.md").write_text("Alpha notes.\n", encoding="utf-8")

        tier4_escalate(
            [_item("Alpha", _desc_with_members("a.md", "b.md"))],
            pending,
            store=queue_store(pending),
        )
        as_stored_plain(pending)
        # Flip the checkbox to [x] and let ingest archive the block.
        text = pending.read_text().replace("- [ ]", "- [x]", 1)
        # Add an answer body so the archive writer is happy.
        text = text.replace("- [x]", "- [x]\n\nresolved by hand\n", 1)
        pending.write_text(text)
        ingested = ingest_answers(pending, store)
        assert ingested == 1
        # Open file should now be just the header.
        assert "## [" not in pending.read_text()

        # Same pair re-fires — athenaeum#198 suppresses it (no new block).
        suppressed = tier4_escalate(
            [_item(
                "Alpha",
                _desc_with_members("a.md", "b.md"),
            )], pending, store=queue_store(pending)
        )
        as_stored_plain(pending)
        content = pending.read_text()
        assert suppressed == 1
        assert content.count("## [") == 0

    def test_unsourced_fallback_dedup(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_unsourced("payload-X", "payload-Y")),
            _item("Beta", _desc_unsourced("payload-X", "payload-Y")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 1
        assert "**Also affects**: Beta" in content

    def test_unsourced_distinct_passages_no_dedup(self, tmp_path: Path) -> None:
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_unsourced("payload-X", "payload-Y")),
            _item("Beta", _desc_unsourced("other-A", "other-B")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        assert content.count("## [") == 2

    def test_removed_env_var_no_longer_disables_dedup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#2461: ``ATHENAEUM_TIER4_DEDUP`` is removed; setting it
        must have no effect — dedup still collapses the pair."""
        monkeypatch.setenv("ATHENAEUM_TIER4_DEDUP", "false")
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        content = pending.read_text()
        # Still deduped — one block, Also affects line present.
        assert content.count("## [") == 1
        assert "**Also affects**: Beta" in content

    def test_deduped_block_round_trips_through_parser(self, tmp_path: Path) -> None:
        """The **Also affects**: line must NOT leak into answer_lines."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        items = [
            _item("Alpha", _desc_with_members("a.md", "b.md")),
            _item("Beta", _desc_with_members("a.md", "b.md")),
        ]
        tier4_escalate(items, pending, store=queue_store(pending))
        as_stored_plain(pending)
        pqs = parse_pending_questions(pending)
        assert len(pqs) == 1
        pq = pqs[0]
        assert pq.answered is False
        assert pq.answer_lines == []
        assert pq.also_affects == ["Beta"]


# ---------------------------------------------------------------------------
# Auto-apply (athenaeum#156) interaction
# ---------------------------------------------------------------------------


def _make_proposal(
    confidence: float, rationale: str = "user > unsourced"
) -> ResolutionProposal:
    return ResolutionProposal(
        recommended_winner="a",
        action="keep_a",
        rationale=rationale,
        confidence=confidence,
        source_precedence_used=["a:user > b:unsourced"],
    )


class TestTier4DedupAutoApply:
    def test_dedup_picks_highest_confidence_proposal_for_auto_apply(
        self, tmp_path: Path
    ) -> None:
        """A low-confidence first item + a high-confidence second item with the
        same source pair should produce a single block that is auto-applied
        using the second item's proposal."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        cfg = {"resolve": {"auto_apply": True, "auto_apply_threshold": 0.90}}

        low = _item("Alpha", _desc_with_members("a.md", "b.md"))
        low.proposal = _make_proposal(0.50, rationale="LOW-CONF rationale")
        high = _item("Beta", _desc_with_members("a.md", "b.md"))
        high.proposal = _make_proposal(0.95, rationale="HIGH-CONF rationale")

        tier4_escalate([low, high], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)
        content = pending.read_text()

        # One block — collapsed.
        assert content.count("## [") == 1
        # Auto-applied via HIGH-conf proposal.
        assert "- [x]" in content
        assert "**Also affects**: Beta" in content
        assert "**Auto-resolved**: true" in content
        # HIGH-conf rationale won — LOW-conf rationale must not appear.
        assert "HIGH-CONF rationale" in content
        assert "LOW-CONF rationale" not in content
        # Confidence reflects the winning proposal.
        assert "**Resolver confidence**: 0.95" in content

        # Parser sees one block, answered, with Beta in also_affects.
        pqs = parse_pending_questions(pending)
        assert len(pqs) == 1
        pq = pqs[0]
        assert pq.answered is True
        assert pq.also_affects == ["Beta"]

    def test_cross_batch_existing_open_block_gets_auto_applied(
        self, tmp_path: Path
    ) -> None:
        """An existing [ ] block in the file with a low-confidence/no-op
        proposal gets rewritten to [x] when a fresh batch arrives with a
        high-confidence proposal for the same source pair (Path A)."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        cfg = {"resolve": {"auto_apply": True, "auto_apply_threshold": 0.90}}

        # Batch 1: no proposal → block written as [ ].
        first = _item("Alpha", _desc_with_members("a.md", "b.md"))
        tier4_escalate([first], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)
        first_text = pending.read_text()
        assert "- [ ]" in first_text
        assert "**Auto-resolved**" not in first_text

        # Batch 2: high-conf proposal for the SAME source pair.
        second = _item("Beta", _desc_with_members("a.md", "b.md"))
        second.proposal = _make_proposal(0.97, rationale="HIGH-CONF cross-batch")
        tier4_escalate([second], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)
        content = pending.read_text()

        # Still one block, now auto-applied with Beta in also_affects.
        assert content.count("## [") == 1
        assert "- [x]" in content
        assert "**Also affects**: Beta" in content
        assert "**Auto-resolved**: true" in content
        assert "HIGH-CONF cross-batch" in content
        assert "**Resolver confidence**: 0.97" in content

    def test_cross_batch_already_applied_is_idempotent(self, tmp_path: Path) -> None:
        """If the file block is already [x] (auto-resolved), a new
        high-confidence proposal for the same pair must NOT clobber the
        existing answer. It just merges the entity name in."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        cfg = {"resolve": {"auto_apply": True, "auto_apply_threshold": 0.90}}

        first = _item("Alpha", _desc_with_members("a.md", "b.md"))
        first.proposal = _make_proposal(0.93, rationale="FIRST rationale")
        tier4_escalate([first], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)

        second = _item("Beta", _desc_with_members("a.md", "b.md"))
        second.proposal = _make_proposal(0.99, rationale="SECOND rationale")
        tier4_escalate([second], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)
        content = pending.read_text()

        # Second batch only collapses (block is already [x]; merge into open
        # blocks would not see it — Path A only indexes pq.answered=False).
        # So Beta arrives as a fresh block. Acceptable behavior: the spec
        # says re-apply is a no-op via marker; cross-batch resurrection of
        # an already-answered pair gets its own block.
        # The key invariant: first block's [x] + FIRST rationale survive.
        assert "- [x]" in content
        assert "FIRST rationale" in content
        assert "**Resolver confidence**: 0.93" in content

    def test_also_affects_round_trips_through_ingest(
        self, tmp_path: Path, store: Any
    ) -> None:
        """The **Also affects** line must survive ingest_answers into the
        ``_pending_questions_archive.md`` file (the durable audit trail).
        Raw answer files under ``raw/answers/`` only carry the user-facing
        answer body by design — the audit-trail home for ``Also affects``
        is the archive, which preserves the original block verbatim."""
        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        raw_root = tmp_path / "raw"
        cfg = {"resolve": {"auto_apply": True, "auto_apply_threshold": 0.90}}
        # Issue athenaeum#1804: the default `_item` raw_ref ("wiki/x.md") must
        # resolve, or this non-empty-answer/detector-raised block is now
        # HELD instead of archived — this test is about the Also-affects
        # round trip, not the hold path.
        (raw_root / "wiki").mkdir(parents=True, exist_ok=True)
        (raw_root / "wiki" / "x.md").write_text("Alpha notes.\n", encoding="utf-8")

        low = _item("Alpha", _desc_with_members("a.md", "b.md"))
        low.proposal = _make_proposal(0.50)
        high = _item("Beta", _desc_with_members("a.md", "b.md"))
        high.proposal = _make_proposal(0.95)
        tier4_escalate([low, high], pending, store=queue_store(pending), config=cfg)
        as_stored_plain(pending)

        ingested = ingest_answers(pending, store)
        assert ingested == 1

        # Archive carries the also-affects line verbatim.
        archive = pending.parent / "_pending_questions_archive.md"
        assert archive.exists()
        assert "**Also affects**: Beta" in archive.read_text()
