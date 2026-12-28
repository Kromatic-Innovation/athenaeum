# SPDX-License-Identifier: Apache-2.0
"""Tests for merge-engine type integration (issue athenaeum#433).

Covers two of the original three athenaeum#433 deliverables:

1. Type-compatibility precheck (:mod:`athenaeum.merge_type_gate`) — a
   cross-class cluster is rejected at proposal time with a machine-readable
   reason; a same-class cluster is unaffected (no regression on athenaeum#421's
   mechanical guardrails).
2. Merge-vs-cite routing — a rejected cross-class cluster produces a cite
   proposal instead (never a destructive merge), exercised end to end
   through :func:`athenaeum.wiki_dedupe.propose_wiki_page_merges`.

The third deliverable, inference-block retraction
(``athenaeum.inference_blocks.retract_inference_block``), was removed by
issue athenaeum#2435: it never had a production caller, so its round-trip
coverage was removed from this file along with it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.decisions import list_pending_decisions
from athenaeum.merge_type_gate import (
    CROSS_CLASS_REJECTED,
    build_cite_proposal,
    cross_class_precheck,
)
from athenaeum.wiki_dedupe import read_memory_class

# ---------------------------------------------------------------------------
# Shared fixtures: wiki pages with memory_class frontmatter
# ---------------------------------------------------------------------------

_BODY_A = "Kromatic is Tristan's primary venture and main business focus."
_BODY_B = "Tristan's primary venture is Kromatic, his main company."
_BODY_C = "The main venture Tristan runs day to day is Kromatic."
_BODY_GUIDELINE = "Always squash-merge feature branches before release."


def _write_page(
    wiki_root: Path,
    filename: str,
    *,
    page_type: str = "concept",
    name: str | None = None,
    memory_class: str | None = None,
    body: str = "",
) -> Path:
    wiki_root.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name or filename[:-3]}", f"type: {page_type}"]
    if memory_class is not None:
        lines.append(f"memory_class: {memory_class}")
    lines.append("---")
    lines.append(body)
    path = wiki_root / filename
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestReadMemoryClass:
    def test_reads_present_value(self, tmp_path: Path) -> None:
        p = _write_page(tmp_path, "a.md", memory_class="fact", body=_BODY_A)
        assert read_memory_class(p) == "fact"

    def test_absent_is_none(self, tmp_path: Path) -> None:
        p = _write_page(tmp_path, "b.md", body=_BODY_B)
        assert read_memory_class(p) is None

    def test_empty_string_is_none(self, tmp_path: Path) -> None:
        p = _write_page(tmp_path, "c.md", memory_class="", body=_BODY_C)
        assert read_memory_class(p) is None

    def test_missing_file_is_none(self, tmp_path: Path) -> None:
        assert read_memory_class(tmp_path / "does-not-exist.md") is None


# ---------------------------------------------------------------------------
# AC: cross-class cluster -> precheck rejects with a machine-readable reason
# ---------------------------------------------------------------------------


class TestCrossClassPrecheck:
    def test_cross_class_cluster_rejected(self, tmp_path: Path) -> None:
        fact_page = _write_page(
            tmp_path, "fact-a.md", memory_class="fact", body=_BODY_A
        )
        guideline_page = _write_page(
            tmp_path, "guideline-a.md", memory_class="guideline", body=_BODY_GUIDELINE
        )

        rejection = cross_class_precheck([fact_page, guideline_page], read_class=read_memory_class)

        assert rejection is not None
        assert rejection.reason == CROSS_CLASS_REJECTED
        # Machine-readable: classes_seen maps class -> member paths.
        assert set(rejection.classes_seen) == {"fact", "guideline"}
        assert str(fact_page) in rejection.classes_seen["fact"]
        assert str(guideline_page) in rejection.classes_seen["guideline"]
        assert "fact" in rejection.detail and "guideline" in rejection.detail

    def test_to_dict_is_json_serializable_shape(self, tmp_path: Path) -> None:
        import json

        fact_page = _write_page(tmp_path, "f.md", memory_class="fact", body="x")
        axiom_page = _write_page(tmp_path, "ax.md", memory_class="axiom", body="y")
        rejection = cross_class_precheck([fact_page, axiom_page], read_class=read_memory_class)
        assert rejection is not None
        # Must be json.dumps-able (machine-readable reason-record contract,
        # mirrors athenaeum.merge_provenance.build_merge_provenance_record).
        encoded = json.dumps(rejection.to_dict())
        assert "cross_class_incompatible" in encoded

    def test_three_way_cross_class_lists_all_classes(self, tmp_path: Path) -> None:
        p1 = _write_page(tmp_path, "p1.md", memory_class="fact", body="a")
        p2 = _write_page(tmp_path, "p2.md", memory_class="guideline", body="b")
        p3 = _write_page(tmp_path, "p3.md", memory_class="decision", body="c")
        rejection = cross_class_precheck([p1, p2, p3], read_class=read_memory_class)
        assert rejection is not None
        assert set(rejection.classes_seen) == {"fact", "guideline", "decision"}


# ---------------------------------------------------------------------------
# AC: same-class cluster passes the precheck unchanged (no athenaeum#421 regression)
# ---------------------------------------------------------------------------


class TestSameClassPrecheckPasses:
    def test_same_class_cluster_passes(self, tmp_path: Path) -> None:
        a = _write_page(tmp_path, "a.md", memory_class="fact", body=_BODY_A)
        b = _write_page(tmp_path, "b.md", memory_class="fact", body=_BODY_B)
        c = _write_page(tmp_path, "c.md", memory_class="fact", body=_BODY_C)
        assert cross_class_precheck([a, b, c], read_class=read_memory_class) is None

    def test_all_untyped_cluster_passes(self, tmp_path: Path) -> None:
        # Conservative untyped policy: legacy pages with no memory_class at
        # all must not be blocked by the new gate.
        a = _write_page(tmp_path, "a.md", body=_BODY_A)
        b = _write_page(tmp_path, "b.md", body=_BODY_B)
        assert cross_class_precheck([a, b], read_class=read_memory_class) is None

    def test_typed_plus_untyped_passes(self, tmp_path: Path) -> None:
        # One typed + one untyped member: untyped is compatible-with-anything
        # under the conservative policy, so only ONE distinct typed class is
        # present -> passes.
        typed = _write_page(tmp_path, "typed.md", memory_class="fact", body=_BODY_A)
        untyped = _write_page(tmp_path, "untyped.md", body=_BODY_B)
        assert cross_class_precheck([typed, untyped], read_class=read_memory_class) is None

    def test_singleton_passes(self, tmp_path: Path) -> None:
        a = _write_page(tmp_path, "a.md", memory_class="fact", body=_BODY_A)
        assert cross_class_precheck([a], read_class=read_memory_class) is None

    def test_empty_passes(self) -> None:
        assert cross_class_precheck([], read_class=read_memory_class) is None


# ---------------------------------------------------------------------------
# Cite-proposal shape
# ---------------------------------------------------------------------------


class TestBuildCiteProposal:
    def test_fact_pages_are_cited_not_citing(self, tmp_path: Path) -> None:
        fact_page = _write_page(
            tmp_path, "fact-a.md", memory_class="fact", body=_BODY_A
        )
        guideline_page = _write_page(
            tmp_path, "guideline-a.md", memory_class="guideline", body=_BODY_GUIDELINE
        )
        rejection = cross_class_precheck([fact_page, guideline_page], read_class=read_memory_class)
        assert rejection is not None

        cite = build_cite_proposal(
            [fact_page, guideline_page], rejection, read_class=read_memory_class
        )

        assert str(fact_page) in cite.cited
        assert str(fact_page) not in cite.citing
        assert str(guideline_page) in cite.citing
        assert str(guideline_page) not in cite.cited
        assert cite.action == "propose_cite"
        assert cite.rejection is rejection

    def test_no_fact_present_falls_back_to_alphabetical_primary(
        self, tmp_path: Path
    ) -> None:
        # guideline vs decision, no fact member: deterministic fallback picks
        # the alphabetically-first class ("decision" < "guideline") as citing.
        guideline_page = _write_page(
            tmp_path, "g.md", memory_class="guideline", body=_BODY_GUIDELINE
        )
        decision_page = _write_page(
            tmp_path, "d.md", memory_class="decision", body="Decided to use X."
        )
        rejection = cross_class_precheck(
            [guideline_page, decision_page], read_class=read_memory_class
        )
        assert rejection is not None
        cite = build_cite_proposal(
            [guideline_page, decision_page], rejection, read_class=read_memory_class
        )

        assert str(decision_page) in cite.citing
        assert str(guideline_page) in cite.cited


# ---------------------------------------------------------------------------
# End-to-end: propose_wiki_page_merges routes cross-class clusters to a cite
# proposal and emits ZERO merge proposals; same-class clusters are unaffected.
# ---------------------------------------------------------------------------

_VEC_A = [1.0, 0.0]
_VEC_B = [0.98, 0.2]
_VEC_C = [0.95, 0.31]

_CROSS_CLASS_TEXT_TO_VEC = {
    _BODY_A: _VEC_A,
    _BODY_GUIDELINE: _VEC_B,
}

_SAME_CLASS_TEXT_TO_VEC = {
    _BODY_A: _VEC_A,
    _BODY_B: _VEC_B,
    _BODY_C: _VEC_C,
}


def _fake_embed_factory(mapping: dict[str, list[float]]):
    def _fake_embed(texts: list[str]) -> list[list[float]] | None:
        return [mapping.get(t.strip(), [0.0, 0.0]) for t in texts]

    return _fake_embed


def _fake_comparator_client(relation: str = "equivalent"):
    import json
    from unittest.mock import MagicMock

    client = MagicMock()
    response = MagicMock()
    response.content = [
        MagicMock(
            text=json.dumps(
                {
                    "content_relation": relation,
                    "conflicting_passages": [],
                    "predicate_a": "a-predicate",
                    "predicate_b": "b-predicate",
                    "rationale": "test rationale",
                }
            )
        )
    ]
    client.messages.create.return_value = response
    return client


_COMPARATOR_CONFIG = {"librarian": {}}


class TestProposeWikiPageMergesCrossClassRouting:
    """Issue athenaeum#715 cut-over: ``propose_wiki_page_merges`` no longer
    generates a cite proposal for a rejected cross-class pair (that
    machinery — :func:`build_cite_proposal` — was tied to the retired
    write-a-merge-proposal flow); it now just SKIPS the pair before any
    comparator call, per that function's own module docstring."""

    def test_cross_class_pair_skipped_zero_comparator_calls(
        self, tmp_path: Path, open_test_store
    ) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "wiki"
        _write_page(
            wiki_root,
            "fact-a.md",
            memory_class="fact",
            body=_BODY_A,
        )
        _write_page(
            wiki_root,
            "guideline-a.md",
            memory_class="guideline",
            body=_BODY_GUIDELINE,
        )

        client = _fake_comparator_client()
        lock = RunLock(tmp_path)
        with lock:
            results = propose_wiki_page_merges(
                open_test_store(tmp_path),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed_factory(_CROSS_CLASS_TEXT_TO_VEC),
                client=client,
                lock=lock,
            )

        assert results == []
        assert client.messages.create.call_count == 0
        # Zero merge proposals: no block ever written to _pending_merges.md.
        merges_path = wiki_root / "_pending_merges.md"
        assert not merges_path.exists()

    def test_same_class_cluster_produces_a_decided_verdict(
        self, tmp_path: Path, open_test_store
    ) -> None:
        """Regression guard: a same-class cluster is unaffected by the
        cross-class precheck and reaches the comparator normally."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "venture-a.md", memory_class="fact", body=_BODY_A)
        _write_page(wiki_root, "venture-b.md", memory_class="fact", body=_BODY_B)
        _write_page(wiki_root, "venture-c.md", memory_class="fact", body=_BODY_C)

        client = _fake_comparator_client()
        lock = RunLock(tmp_path)
        with lock:
            results = propose_wiki_page_merges(
                open_test_store(tmp_path),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed_factory(_SAME_CLASS_TEXT_TO_VEC),
                client=client,
                lock=lock,
            )

        assert results
        assert all(r["verdict"] == "duplicate" for r in results)
        merges_path = wiki_root / "_pending_merges.md"
        assert not merges_path.exists()

    def test_untyped_cluster_still_compared_no_regression(
        self, tmp_path: Path, open_test_store
    ) -> None:
        """Legacy/untyped pages (no memory_class at all) must keep reaching
        the comparator exactly as before athenaeum#433 — the conservative
        untyped policy: an untyped page never itself triggers the
        cross-class precheck."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "venture-a.md", body=_BODY_A)
        _write_page(wiki_root, "venture-b.md", body=_BODY_B)
        _write_page(wiki_root, "venture-c.md", body=_BODY_C)

        client = _fake_comparator_client()
        lock = RunLock(tmp_path)
        with lock:
            results = propose_wiki_page_merges(
                open_test_store(tmp_path),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed_factory(_SAME_CLASS_TEXT_TO_VEC),
                client=client,
                lock=lock,
            )

        assert results
        merges_path = wiki_root / "_pending_merges.md"
        assert not merges_path.exists()


# ---------------------------------------------------------------------------
# AC: every precheck rejection logs a machine-readable reason.
# ---------------------------------------------------------------------------


class TestRejectionLogging:
    def test_rejection_logs_machine_readable_reason(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        fact_page = _write_page(tmp_path, "f.md", memory_class="fact", body="x")
        guideline_page = _write_page(
            tmp_path, "g.md", memory_class="guideline", body="y"
        )
        with caplog.at_level(logging.INFO, logger="athenaeum.merge_type_gate"):
            rejection = cross_class_precheck(
                [fact_page, guideline_page], read_class=read_memory_class
            )
        assert rejection is not None
        assert any(
            CROSS_CLASS_REJECTED in record.message or "REJECTED" in record.message
            for record in caplog.records
        )

    def test_wiki_dedupe_logs_rejection_reason(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, open_test_store
    ) -> None:
        import logging

        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "wiki"
        _write_page(
            wiki_root, "fact-a.md", memory_class="fact", body=_BODY_A
        )
        _write_page(
            wiki_root,
            "guideline-a.md",
            memory_class="guideline",
            body=_BODY_GUIDELINE,
        )

        from athenaeum.storage.runlock import RunLock

        lock = RunLock(tmp_path)
        with caplog.at_level(logging.INFO, logger="athenaeum.wiki_dedupe"), lock:
            propose_wiki_page_merges(
                open_test_store(tmp_path),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed_factory(_CROSS_CLASS_TEXT_TO_VEC),
                client=_fake_comparator_client(),
                lock=lock,
            )

        assert any(
            "cross-class pair skipped" in record.message for record in caplog.records
        )

