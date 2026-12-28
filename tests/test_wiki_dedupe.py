# SPDX-License-Identifier: Apache-2.0
"""Tests for the wiki-page dedup pass (issue athenaeum#290).

Mirrors the stub-embedder convention used by
``tests/test_recurring_claims.py`` / ``tests/test_resolved_semantic_match.py``
— a text->vector dict keyed on exact page body text, never real chromadb, so
the suite is deterministic and dependency-free.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.decisions import list_pending_decisions
from athenaeum.verdicts import lookup_pair
from tests.conflict_fakes import conflict_client
from tests.store_support import queue_store


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


_BODY_A = "Kromatic is Tristan's primary venture and main business focus."
_BODY_B = "Tristan's primary venture is Kromatic, his main company."
_BODY_C = "The main venture Tristan runs day to day is Kromatic."
_BODY_UNRELATED = "Rock climbing is a fun weekend hobby unrelated to work."

# Two duplicate-topic vectors close together (cosine > 0.9), a third
# slightly further but still above a 0.8 threshold, and an orthogonal
# unrelated vector.
_VEC_A = [1.0, 0.0]
_VEC_B = [0.98, 0.2]
_VEC_C = [0.95, 0.31]
_VEC_UNRELATED = [0.0, 1.0]

_TEXT_TO_VEC = {
    _BODY_A: _VEC_A,
    _BODY_B: _VEC_B,
    _BODY_C: _VEC_C,
    _BODY_UNRELATED: _VEC_UNRELATED,
}


def _fake_embed(texts: list[str]) -> list[list[float]] | None:
    return [_TEXT_TO_VEC.get(t.strip(), [0.0, 0.0]) for t in texts]


def _write_page(
    wiki_root: Path,
    filename: str,
    *,
    page_type: str = "concept",
    name: str | None = None,
    description: str = "",
    tags: list[str] | None = None,
    superseded_by: str = "",
    merge_rejected_with: list[str] | None = None,
    body: str = "",
) -> Path:
    wiki_root.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name or filename[:-3]}", f"type: {page_type}"]
    if description:
        lines.append(f"description: {description}")
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {t}" for t in tags)
    if superseded_by:
        lines.append(f"superseded_by: {superseded_by}")
    if merge_rejected_with:
        quoted = ", ".join(f'"{n}"' for n in merge_rejected_with)
        lines.append(f"merge_rejected_with: [{quoted}]")
    lines.append("---")
    lines.append(body)
    path = wiki_root / filename
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def duplicate_topic_wiki(tmp_path: Path) -> Path:
    """3 near-duplicate 'concept' pages (same real-world topic) + 1 unrelated."""
    wiki_root = tmp_path / "knowledge" / "wiki"
    _write_page(wiki_root, "venture-a.md", body=_BODY_A)
    _write_page(wiki_root, "venture-b.md", body=_BODY_B)
    _write_page(wiki_root, "venture-c.md", body=_BODY_C)
    _write_page(wiki_root, "hobby.md", body=_BODY_UNRELATED)
    return wiki_root.parent  # knowledge_root


class TestDiscoverCandidates:
    def test_type_filter_includes_concept_reference_principle(
        self, tmp_path: Path, content_reader
    ) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "a.md", page_type="concept", body="a")
        _write_page(wiki_root, "b.md", page_type="reference", body="b")
        _write_page(wiki_root, "c.md", page_type="principle", body="c")
        _write_page(wiki_root, "person.md", page_type="person", body="d")

        candidates = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        names = {c.path.name for c in candidates}
        assert names == {"a.md", "b.md", "c.md"}

    def test_archived_tag_excluded(self, tmp_path: Path, content_reader) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "live.md", body="live")
        _write_page(wiki_root, "old.md", tags=["archived"], body="old")

        candidates = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        names = {c.path.name for c in candidates}
        assert names == {"live.md"}

    def test_superseded_by_excluded(self, tmp_path: Path, content_reader) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "live.md", body="live")
        _write_page(wiki_root, "old.md", superseded_by="live", body="old")

        candidates = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        names = {c.path.name for c in candidates}
        assert names == {"live.md"}

    def test_auto_prefixed_and_sidecar_files_excluded(self, tmp_path: Path, content_reader) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        _write_page(wiki_root, "auto-something.md", body="auto")
        (wiki_root / "_pending_merges.md").write_text("# Pending Merges\n")
        _write_page(wiki_root, "real.md", body="real")

        candidates = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        names = {c.path.name for c in candidates}
        assert names == {"real.md"}


_COMPARATOR_CONFIG = {"librarian": {}}


def _fake_llm_client(payload_json: str):
    """A MagicMock mirroring the Anthropic SDK's ``messages.create`` response
    shape — the same convention ``tests/test_comparator.py`` uses."""
    return conflict_client(payload_json)


def _content_payload(relation: str, *, passages: list[str] | None = None) -> str:
    import json

    return json.dumps(
        {
            "content_relation": relation,
            "conflicting_passages": passages or [],
            "predicate_a": "a-predicate",
            "predicate_b": "b-predicate",
            "rationale": "test rationale",
        }
    )


class TestProposeWikiPageMerges:
    """Issue athenaeum#715 cut-over: candidate PAIRS from the same clustering as
    before, but each pair is now decided by the five-verdict comparator
    (:mod:`athenaeum.comparator`) and enacted via
    :mod:`athenaeum.verdict_effects`, instead of the retired
    confidence/suppression-gate/``write_pending_merge`` algorithm.
    """

    def test_default_config_proposes_a_merge_for_near_duplicate_pages(
        self, duplicate_topic_wiki: Path
    ) -> None:
        """athenaeum#3367: there is no switch. An EMPTY config (every default)
        de-duplicates near-duplicate pages: the model call is stubbed to say
        ``equivalent`` and a ``duplicate`` verdict is decided and enacted."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config={},
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )

        assert results, "default config must propose merges for the near-duplicate pages"
        assert all(r["verdict"] == "duplicate" for r in results)
        assert all(r["action"] != "noop" for r in results)
        assert client.messages.create.called
        assert (duplicate_topic_wiki / "wiki" / FOLD_EVIDENCE_DIRNAME).is_dir()

    def test_duplicate_cluster_writes_fold_evidence_not_a_merge_proposal(
        self, duplicate_topic_wiki: Path
    ) -> None:
        """The retired path wrote an LLM-adjacent draft straight to
        ``_pending_merges.md``. The comparator's ``duplicate`` verdict must
        instead write EVIDENCE (athenaeum#658 D2) — never a merged body, never
        ``_pending_merges.md``."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        wiki_root = duplicate_topic_wiki / "wiki"
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )

        assert results, "the venture-a/b/c cluster must yield decided pairs"
        assert all(r["verdict"] == "duplicate" for r in results)
        assert all(r["action"] != "noop" for r in results)
        merges_path = wiki_root / "_pending_merges.md"
        assert not merges_path.exists(), "duplicate verdicts must never write _pending_merges.md"
        assert (wiki_root / FOLD_EVIDENCE_DIRNAME).is_dir()

    def test_second_run_is_memoized_not_reenacted(self, duplicate_topic_wiki: Path) -> None:
        """Load-bearing: a pair whose verdict is already fresh in the ledger
        is skipped, not re-decided or re-enacted (issue athenaeum#715 AC5)."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            first = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
            assert first
            call_count_after_first = client.messages.create.call_count

            second = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert second == []  # every pair was already fresh
        assert client.messages.create.call_count == call_count_after_first

    def test_dry_run_previews_without_ledgering_or_enacting(
        self, duplicate_topic_wiki: Path
    ) -> None:
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        results = propose_wiki_page_merges(
            _store(duplicate_topic_wiki),
            list_pending=list_pending_decisions,
            config=_COMPARATOR_CONFIG,
            threshold=0.8,
            embedding_provider=_fake_embed,
            client=client,
            dry_run=True,
        )
        assert results
        assert all("action" not in r for r in results)  # nothing enacted
        wiki_root = duplicate_topic_wiki / "wiki"
        assert not (wiki_root / "_verdicts").exists()
        assert not (wiki_root / FOLD_EVIDENCE_DIRNAME).exists()

    def test_no_lock_and_not_dry_run_skips_pass_entirely(self, duplicate_topic_wiki: Path) -> None:
        """A real (non-dry-run) comparison requires the caller's lock — see
        ``athenaeum.verdicts``' single-appender contract. Without one this
        pass logs and skips rather than comparing unsafely."""
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        results = propose_wiki_page_merges(
            _store(duplicate_topic_wiki),
            list_pending=list_pending_decisions,
            config=_COMPARATOR_CONFIG,
            threshold=0.8,
            embedding_provider=_fake_embed,
            client=client,
            lock=None,
        )
        assert results == []
        assert client.messages.create.call_count == 0

    def test_unrelated_page_not_included(self, duplicate_topic_wiki: Path) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        all_sources = {Path(s).name for r in results for s in r["sources"]}
        assert "hobby.md" not in all_sources

    def test_no_wiki_root_returns_empty(self, tmp_path: Path) -> None:
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        results = propose_wiki_page_merges(
            _store(tmp_path),
            list_pending=list_pending_decisions, config=_COMPARATOR_CONFIG, threshold=0.8
        )
        assert results == []

    def test_fewer_than_two_candidates_short_circuits_before_embedding(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "solo.md", body="solo")

        def _boom(texts: list[str]):  # must not be called
            raise AssertionError("embedder should not be invoked for <2 candidates")

        results = propose_wiki_page_merges(
            _store(tmp_path),
            list_pending=list_pending_decisions,
            config=_COMPARATOR_CONFIG,
            threshold=0.8,
            embedding_provider=_boom,
        )
        assert results == []

    def test_cross_class_pair_skipped_before_any_llm_call(self, tmp_path: Path) -> None:
        """Issue athenaeum#715: the comparator's own MEMORY_CLASS dimension is not
        yet ENFORCED, so ``cross_class_precheck`` survives as a pre-comparator
        filter (see module docstring) — a cross-class pair must never reach
        Gate 2."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(
            wiki_root,
            "policy-a.md",
            page_type="concept",
            body=_BODY_A,
        )
        # A second page in the same near-duplicate embedding neighborhood
        # but a DIFFERENT declared memory_class.
        path_b = _write_page(wiki_root, "policy-b.md", page_type="concept", body=_BODY_B)
        text = path_b.read_text(encoding="utf-8")
        path_b.write_text(
            text.replace("type: concept", "type: concept\nmemory_class: fact"),
            encoding="utf-8",
        )
        path_a = wiki_root / "policy-a.md"
        text_a = path_a.read_text(encoding="utf-8")
        path_a.write_text(
            text_a.replace("type: concept", "type: concept\nmemory_class: guideline"),
            encoding="utf-8",
        )

        knowledge_root = wiki_root.parent
        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(knowledge_root)
        with lock:
            results = propose_wiki_page_merges(
                _store(knowledge_root),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert results == []
        assert client.messages.create.call_count == 0


def _chain_bodies(n: int) -> list[str]:
    """*n* distinct page bodies for the single-linkage chain fixture below."""
    return [f"Chain page number {i} of the athenaeum#803 regression fixture." for i in range(n)]


def _circle_provider(bodies: list[str], degrees: float = 20.0):
    """Embed each body on a unit circle, ``degrees`` apart from its neighbor.

    Mirrors ``tests/test_librarian_clusters.py::TestClusterFormationIsCompleteLinkage``'s
    circle-of-vectors fixture: adjacent pages have cosine ``cos(20 deg) ~= 0.94``
    (an edge at threshold 0.9); pages two apart have ``cos(40 deg) ~= 0.77``
    (below 0.9, NOT an edge). So the pages form a single-linkage CHAIN but no
    clique larger than 2.
    """
    import math

    vec_by_body = {
        body: [
            math.cos(math.radians(degrees * i)),
            math.sin(math.radians(degrees * i)),
            0.0,
        ]
        for i, body in enumerate(bodies)
    }

    def provider(texts: list[str]) -> list[list[float]]:
        return [vec_by_body[t.strip()] for t in texts]

    return provider


class TestResolveWikiEmbeddingsObservability:
    """Issue athenaeum#1032: ``_resolve_wiki_embeddings`` itself — the per-file
    embedder-source map it returns, and the one-time WARNING it emits when it
    engages the hashing-trick fallback.
    """

    def test_real_vectors_branch_records_chromadb_default_and_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
    ) -> None:
        import logging

        from athenaeum.clusters import EMBEDDER_CHROMADB_DEFAULT
        from athenaeum.wiki_dedupe import (
            _resolve_wiki_embeddings,
            discover_wiki_dedupe_candidates,
        )

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(wiki_root, "a.md", body=_BODY_A)
        _write_page(wiki_root, "b.md", body=_BODY_B)
        files = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)

        caplog.set_level(logging.WARNING, logger="athenaeum.wiki_dedupe")
        embeddings, sources = _resolve_wiki_embeddings(files, embedding_provider=_fake_embed)
        assert set(embeddings) == {str(am.path) for am in files}
        assert set(sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}
        assert not caplog.records

    def test_fallback_branch_warns_once_and_records_fallback_hashing(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        content_reader,
    ) -> None:
        import logging

        import athenaeum.wiki_dedupe as wiki_dedupe_module
        from athenaeum.clusters import EMBEDDER_FALLBACK_HASHING

        # The one-time-warning flag is process-global module state — reset it
        # so an earlier test's fallback engagement can't mask this assertion.
        monkeypatch.setattr(wiki_dedupe_module, "_WIKI_FALLBACK_WARNED", False)

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(wiki_root, "a.md", body=_BODY_A)
        _write_page(wiki_root, "b.md", body=_BODY_B)
        files = wiki_dedupe_module.discover_wiki_dedupe_candidates(
            _wiki_store(wiki_root), reader=content_reader
        )

        def _none_provider(texts: list[str]) -> list[list[float]] | None:
            return None

        caplog.set_level(logging.WARNING, logger="athenaeum.wiki_dedupe")
        embeddings, sources = wiki_dedupe_module._resolve_wiki_embeddings(
            files, embedding_provider=_none_provider
        )
        assert set(embeddings) == {str(am.path) for am in files}
        assert set(sources.values()) == {EMBEDDER_FALLBACK_HASHING}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "fallback-hashing" in warnings[0].getMessage()

        caplog.clear()
        wiki_dedupe_module._resolve_wiki_embeddings(files, embedding_provider=_none_provider)
        assert not caplog.records  # one-time — no repeat warning on the second call


class TestWikiClusterFormationIsCompleteLinkage:
    """Issue athenaeum#803: pin complete-linkage FORMATION through the wiki-page
    entry points specifically. ``find_wiki_page_clusters`` /
    ``propose_wiki_page_merges`` route through the shared
    ``athenaeum.clusters.cluster_auto_memory_files`` (see the ``wiki_dedupe``
    module docstring) — the SAME formation routine issue athenaeum#681 fixed
    for the raw-source clusterer. This class exercises that sharing through
    the wiki-page entry points, mirroring
    ``tests/test_librarian_clusters.py::TestClusterFormationIsCompleteLinkage``,
    which only covers the raw ``AutoMemoryFile`` entry point
    (``cluster_auto_memory_files`` itself is not re-tested here — it already
    has its own unit tests; these confirm the WIKI wrapper actually reaches
    it with a real single-linkage-chain shape, and that nothing between the
    wiki entry points and that shared function re-flattens the result back
    into a single-linkage component).
    """

    def test_chain_is_not_one_giant_cluster(self, tmp_path: Path) -> None:
        """The degenerate all-member giant cluster must not exist."""
        from athenaeum.wiki_dedupe import find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        bodies = _chain_bodies(5)
        for i, body in enumerate(bodies):
            _write_page(wiki_root, f"chain-{i}.md", body=body)

        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.9, embedding_provider=_circle_provider(bodies)
        )

        assert all(len(c.member_paths) < 5 for c in clusters)
        assert clusters, "the chain's adjacent pairs must still cluster"

    def test_min_pairwise_score_recorded_not_just_centroid(self, tmp_path: Path) -> None:
        """Every multi-member wiki cluster is a clique whose MINIMUM pairwise
        cosine clears the threshold, not merely its centroid (mean)."""
        from athenaeum.wiki_dedupe import find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        bodies = _chain_bodies(5)
        for i, body in enumerate(bodies):
            _write_page(wiki_root, f"chain-{i}.md", body=body)

        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.9, embedding_provider=_circle_provider(bodies)
        )

        multi = [c for c in clusters if len(c.member_paths) > 1]
        assert multi
        for c in multi:
            assert c.min_pairwise_score >= 0.9

    def test_no_legitimate_pair_lost_once_comparator_decides_each_one(self, tmp_path: Path) -> None:
        """A 7-page chain that WOULD have been one 7-source single-linkage
        component (the loss mode issue athenaeum#681's AC3 was written to
        detect on the raw-source clusterer) forms multiple small cliques
        (never one giant component), and — since issue athenaeum#715's
        cut-over — every pair inside each clique is independently decided by
        the comparator rather than gated by a size/confidence suppression
        gate (which no longer exists on this path). No legitimate pair is
        dropped; no proposal ever touches ``_pending_merges.md``.
        """
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        wiki_root = tmp_path / "knowledge" / "wiki"
        bodies = _chain_bodies(7)
        for i, body in enumerate(bodies):
            _write_page(wiki_root, f"chain-{i}.md", body=body)
        knowledge_root = wiki_root.parent

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(knowledge_root)
        with lock:
            results = propose_wiki_page_merges(
                _store(knowledge_root),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.9,
                embedding_provider=_circle_provider(bodies),
                client=client,
                lock=lock,
            )

        assert results, "legitimate near-duplicate pairs must not be dropped"
        merges_path = wiki_root / "_pending_merges.md"
        assert not merges_path.exists()

        # No member of a legitimate small cluster is dropped: every compared
        # source is one of the original chain pages, and no pair folds in an
        # out-of-chain source.
        all_sources = {Path(s).name for r in results for s in r["sources"]}
        assert all_sources <= {f"chain-{i}.md" for i in range(7)}


class TestRejectedPairSplitFromCluster:
    """Issue athenaeum#2546 ("honoured everywhere" — the clusterer): a raw
    similarity cluster containing two ``merge_rejected_with``-linked pages
    must be split (never handed to the comparator / a fold as one group
    that unites them), the counter-example the issue's AC requires.
    """

    def test_cluster_containing_a_rejected_pair_is_split(self, tmp_path: Path) -> None:
        from athenaeum.wiki_dedupe import find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        # A, B, C all cluster together under the fake embedder (same shape
        # as duplicate_topic_wiki). A and B were previously ruled "two
        # different things" by an operator.
        _write_page(
            wiki_root,
            "venture-a.md",
            name="Venture A",
            body=_BODY_A,
            merge_rejected_with=["Venture B"],
        )
        _write_page(wiki_root, "venture-b.md", name="Venture B", body=_BODY_B)
        _write_page(wiki_root, "venture-c.md", name="Venture C", body=_BODY_C)

        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.8, embedding_provider=_fake_embed
        )

        for cluster in clusters:
            names = {Path(p).stem for p in cluster.member_paths}
            assert not {"venture-a", "venture-b"} <= names, (
                f"rejected pair A/B both present in cluster {cluster.cluster_id}: {names}"
            )
        # The pair is split, not the whole candidate group refused: C still
        # clusters with whichever of A/B survived the split.
        assert any(len(c.member_paths) >= 2 for c in clusters), (
            "expected at least one surviving 2+ member cluster after the split"
        )

    def test_rejected_pair_alone_yields_no_cluster(self, tmp_path: Path) -> None:
        """Two pages, mutually rejected, with nothing else to cluster with —
        the AC's "or refused" branch: dropping the loser leaves a
        singleton, which this function already drops."""
        from athenaeum.wiki_dedupe import find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(
            wiki_root,
            "venture-a.md",
            name="Venture A",
            body=_BODY_A,
            merge_rejected_with=["Venture B"],
        )
        _write_page(wiki_root, "venture-b.md", name="Venture B", body=_BODY_B)

        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.8, embedding_provider=_fake_embed
        )
        assert clusters == []


# --- Issue athenaeum#1142: durable embedder + suppression attribution ---
#
# athenaeum#715's comparator cut-over removed both surfaces athenaeum#1142's
# coverage asserted on: the wiki-dedupe pass no longer writes
# ``wiki/_pending_merges.md`` proposal blocks, and the suppression sidecar
# ledger has no producer under the comparator path. Those tests
# (``TestSuppressionLedger``, and the two proposal-attribution / run-
# comparison cases) are recovered verbatim from ref ``b79efc0`` in issue
# athenaeum#1243, which re-sites athenaeum#1142's requirement onto the
# comparator's verdict ledger. Only the blast-radius guard below survives
# here: it exercises ``pending_merges.write_pending_merge`` directly and
# guards ``merge.py``'s raw-intake path, which athenaeum#715 does not touch.


class TestEmbedderAttributionOnProposals:
    """Blast-radius guard for the raw-intake proposal write path."""

    def test_raw_intake_write_path_unaffected_no_embedder_line(self, tmp_path: Path) -> None:
        """Blast-radius guard: ``write_pending_merge`` called without
        ``embedder=`` (both of ``merge.py``'s raw-intake call sites, neither
        modified by athenaeum#1142) renders byte-identical to before this
        field existed -- no ``**Embedder**:`` line, empty string on parse."""
        from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

        merges_path = tmp_path / "wiki" / "_pending_merges.md"
        merges_path.parent.mkdir()
        write_pending_merge(
            merges_path, store=queue_store(merges_path),
            merge_target_name="some-topic",
            sources=[str(tmp_path / "a.md"), str(tmp_path / "b.md")],
            rationale="test",
            draft_merged_body="body",
            confidence=0.9,
        )
        text = merges_path.read_text(encoding="utf-8")
        assert "**Embedder**" not in text
        pm = parse_pending_merges(merges_path)[0]
        assert pm.embedder == ""


# --- Issue athenaeum#1140: chunk-and-mean-pool fixes the truncation collapse ---
#
# Root cause (full measurement trail in the issue): chromadb's default ONNX
# MiniLM embedding function hard-codes a 256-token truncation window. Content
# past that window is invisible to the embedder. This corpus's wiki pages
# open with a structurally uniform lede (``H1 | blank | para | H2``), so two
# pages sharing that lede but diverging completely in their body collapse to
# a near-identical vector once both are truncated to "lede only" — the
# defect this AC targets directly.
#
# The fixture below models that failure mode explicitly rather than
# hand-waving it: LEDE is long enough (930 raw chars) that it alone exceeds
# ``_CHUNK_CHARS`` (900) — i.e. long enough to fill an entire truncation
# window by itself, exactly like the corpus's real ledes with their H1 +
# intro paragraph. BODY_A and BODY_B are two substantively different,
# same-length continuations. A pre-athenaeum#1140 whole-page embed would see
# only the shared lede for both pages (truncated at the SAME point,
# independent of which body follows) and report them as identical; the
# chunk-and-mean-pool representation embeds every chunk — including the
# chunks made up entirely of body content the old representation never
# reached — so the differing bodies pull the pooled vectors apart.


_SHARED_LEDE = (
    "Merge Workflow Standard Operating Procedure\n\n"
    "This page documents the standard operating procedure every reviewer follows "
    "before approving a proposed wiki merge in this knowledge base, independent of "
    "which two pages are actually involved in any given proposal. The reviewer "
    "first confirms both source pages are still live and unresolved, then reads "
    "the synthesized draft body end to end checking for any accidental loss of a "
    "distinguishing fact, and only then flips the checkbox to approve or leaves a "
    "rejection note explaining what specifically should be preserved instead of "
    "folded together. This same checklist applies uniformly no matter which two "
    "workspaces happen to be the source of the cluster under review, since the "
    "review procedure itself is workspace-agnostic and was written once for the "
    "whole knowledge base rather than per team, and it has not changed since the "
    "process was first documented two reorganizations ago. "
)

_DIVERGENT_BODY_A = (
    "For the finance workspace specifically, every invoice above the departmental "
    "threshold routes through a three-stage approval chain: the cost-center controller "
    "signs off first, then a CFO delegate reviews the vendor contract terms, and "
    "finally the vendor-master data owner confirms the banking details before the "
    "payment batch is released to the clearing house. Exceptions require a written "
    "waiver from the controller and are logged in the quarterly audit trail alongside "
    "every other manual override issued that quarter. " * 3
)

_DIVERGENT_BODY_B = (
    "For the marketing workspace specifically, every campaign brief above the "
    "quarterly spend threshold routes through a two-stage creative review: the brand "
    "lead checks tone and asset compliance first, and then the paid-media buyer signs "
    "off on the channel mix and flight dates before any spend is committed to a "
    "vendor. Exceptions require a written waiver from the brand lead and are logged "
    "in the campaign register alongside every other late addition made that quarter. " * 3
)

assert len(_SHARED_LEDE) > 900, "fixture assumption: lede alone must exceed _CHUNK_CHARS"

_PAGE_A_CONTENT = _SHARED_LEDE + _DIVERGENT_BODY_A
_PAGE_B_CONTENT = _SHARED_LEDE + _DIVERGENT_BODY_B


def _build_chunk_vector_map(chunks_a: list[str], chunks_b: list[str]) -> dict[str, list[float]]:
    """Map every chunk to one of three orthogonal vectors.

    A chunk shared verbatim between both pages' chunk lists (there is at
    least one — the lede, which is long enough to fill a chunk on its own)
    maps to ``LEDE_VEC``; a chunk unique to page A maps to ``BODY_A_VEC``;
    a chunk unique to page B maps to ``BODY_B_VEC``. Orthogonal vectors
    make the mean-pooled cosine fully deterministic and hand-checkable —
    no hashing noise, no dependence on a particular chromadb version's
    actual semantic geometry.
    """
    shared = set(chunks_a) & set(chunks_b)
    assert shared, (
        "fixture design assumption broken: expected the shared lede to "
        "produce at least one identical chunk between page A and page B"
    )
    vector_map: dict[str, list[float]] = {}
    for chunk in chunks_a:
        vector_map[chunk] = _LEDE_VEC if chunk in shared else _BODY_A_VEC
    for chunk in chunks_b:
        if chunk not in vector_map:
            vector_map[chunk] = _LEDE_VEC if chunk in shared else _BODY_B_VEC
    return vector_map


_LEDE_VEC = [1.0, 0.0, 0.0]
_BODY_A_VEC = [0.0, 1.0, 0.0]
_BODY_B_VEC = [0.0, 0.0, 1.0]


class TestChunkAndMeanPoolFixesTruncationCollapse:
    """Issue athenaeum#1140 AC2: shared-lede/divergent-body pages must NOT reach
    cosine >= 0.55 under the chunk-and-mean-pool representation, even though
    a pre-fix whole-page embed (truncated to the shared lede) would have."""

    def test_old_whole_page_truncation_would_have_collapsed_them(self) -> None:
        """Not a tautology: pin the REGRESSION this AC fixes. A hypothetical
        embedder that only ever sees the first ~900 chars of a page (chromadb's
        real truncation behavior) reports these two substantively different
        pages as byte-identical, because both pages' first 900 characters
        ARE the shared lede."""
        from athenaeum.vecmath import cosine

        assert _PAGE_A_CONTENT[:900] == _PAGE_B_CONTENT[:900]
        truncated_a = _PAGE_A_CONTENT[:900]
        truncated_b = _PAGE_B_CONTENT[:900]
        old_style_vectors = {truncated_a: _LEDE_VEC}  # same key for both
        cos_old = cosine(old_style_vectors[truncated_a], old_style_vectors[truncated_b])
        assert cos_old == 1.0

    def test_chunk_and_mean_pool_representation_stays_below_threshold(
        self, tmp_path: Path, content_reader
    ) -> None:
        from athenaeum.vecmath import cosine as vec_cosine
        from athenaeum.wiki_dedupe import (
            _chunk_page_text,
            _resolve_wiki_embeddings,
            discover_wiki_dedupe_candidates,
        )

        wiki_root = tmp_path / "knowledge" / "wiki"
        path_a = _write_page(wiki_root, "shared-lede-a.md", body=_PAGE_A_CONTENT)
        path_b = _write_page(wiki_root, "shared-lede-b.md", body=_PAGE_B_CONTENT)

        chunks_a = _chunk_page_text(_PAGE_A_CONTENT)
        chunks_b = _chunk_page_text(_PAGE_B_CONTENT)
        assert len(chunks_a) > 1 and len(chunks_b) > 1, (
            "fixture design assumption broken: each page must span multiple "
            "chunks for mean-pooling to have anything to combine"
        )
        vector_map = _build_chunk_vector_map(chunks_a, chunks_b)

        def stub_provider(texts: list[str]) -> list[list[float]]:
            return [vector_map[t] for t in texts]

        files = discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        by_name = {am.path.name: am for am in files}
        embeddings, sources = _resolve_wiki_embeddings(files, embedding_provider=stub_provider)
        vec_a = embeddings[str(by_name[path_a.name].path)]
        vec_b = embeddings[str(by_name[path_b.name].path)]
        cos_new = vec_cosine(vec_a, vec_b)

        assert cos_new < 0.55, (
            f"chunk-and-mean-pool cosine {cos_new!r} did not clear the "
            "shared-lede/divergent-body pair below the 0.55 formation "
            "threshold — the athenaeum#1140 defect is not fixed"
        )

    def test_pages_do_not_cluster_together(self, tmp_path: Path) -> None:
        """End-to-end confirmation through the real entry point: at the
        production 0.55 threshold, the two pages never land in the same
        cluster once the chunk-and-mean-pool representation is in effect."""
        from athenaeum.wiki_dedupe import _chunk_page_text, find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(wiki_root, "shared-lede-a.md", body=_PAGE_A_CONTENT)
        _write_page(wiki_root, "shared-lede-b.md", body=_PAGE_B_CONTENT)

        chunks_a = _chunk_page_text(_PAGE_A_CONTENT)
        chunks_b = _chunk_page_text(_PAGE_B_CONTENT)
        vector_map = _build_chunk_vector_map(chunks_a, chunks_b)

        def stub_provider(texts: list[str]) -> list[list[float]]:
            return [vector_map[t] for t in texts]

        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.55, embedding_provider=stub_provider
        )
        assert clusters == []


# --- Issue athenaeum#1252: residual over-clustering after athenaeum#1140 ---
#
# athenaeum#1140's chunk-and-mean-pool fix reduced but did not resolve
# over-clustering (99-page largest cluster, 88% of the corpus, at the live
# 0.55 threshold — full trail in the issue). This lane characterizes ONE of
# the issue's three candidate causes purely from code + synthetic fixtures
# (no real embedder, no corpus content — counts/classes only, per the
# issue's own privacy requirement): eligibility
# (``discover_wiki_dedupe_candidates``) admitting pages whose body is too
# short for athenaeum#1140's fix to help at all.
#
# The pipeline fact this rests on is ``mean_pool``'s own documented
# behavior (athenaeum.vecmath): "A single-vector input is returned
# re-normalized (a no-op...)". A page that fits in one
# ``_CHUNK_CHARS``-sized chunk therefore gets EXACTLY the same vector
# athenaeum#1140 would have produced pre-fix — chunking a single-chunk page
# changes nothing, mathematically, regardless of embedder quality. The new
# ``librarian.wiki_dedupe_min_body_chars`` knob (default 0 = off) lets an
# operator exclude that unprotected short end of the eligible population.


class TestSingleChunkPagesAreStructurallyUnprotectedByMeanPool:
    """Eligibility characterization (athenaeum#1252 AC2): a page short enough
    to fit in one chunk gets zero benefit from athenaeum#1140's fix, by
    construction of ``mean_pool`` — provable without any embedder."""

    def test_short_page_produces_exactly_one_chunk(self) -> None:
        from athenaeum.wiki_dedupe import _CHUNK_CHARS, _chunk_page_text

        short_body = "word " * 50  # well under _CHUNK_CHARS
        assert len(short_body) < _CHUNK_CHARS
        assert len(_chunk_page_text(short_body)) == 1

    def test_mean_pool_of_one_chunk_is_a_no_op(self) -> None:
        """Pins the exact claim the knob's rationale rests on: mean-pooling
        a single chunk vector reproduces the pre-athenaeum#1140 whole-page
        embedding (a re-normalize of itself), never diluting it."""
        from athenaeum.vecmath import cosine, mean_pool

        whole_page_vector = [3.0, 4.0, 0.0]  # not unit length on purpose
        pooled = mean_pool([whole_page_vector])
        assert cosine(pooled, whole_page_vector) == pytest.approx(1.0)

    def test_two_chunk_page_dilutes_lede_by_only_half(self) -> None:
        """Contrast case: the modal real-corpus shape (one shared/boilerplate
        lede chunk + exactly one divergent body chunk) gets the WEAKEST
        non-zero dilution the athenaeum#1140 fix can provide — the lede
        chunk still contributes half the pooled vector's weight, unlike a
        page with many divergent chunks (see the existing
        ``TestChunkAndMeanPoolFixesTruncationCollapse`` fixture above, whose
        multi-chunk divergent body dilutes far more)."""
        from athenaeum.vecmath import cosine, mean_pool

        lede_vec = [1.0, 0.0, 0.0]
        divergent_a = [0.0, 1.0, 0.0]
        divergent_b = [0.0, 0.0, 1.0]

        pooled_a = mean_pool([lede_vec, divergent_a])
        pooled_b = mean_pool([lede_vec, divergent_b])

        # Two fully orthogonal bodies still leave the pooled pair at exactly
        # 0.5 cosine once diluted by only one shared lede chunk — a real
        # (non-orthogonal) embedder's baseline prose-to-prose similarity
        # only pushes this UP, never down. This is the structural ceiling,
        # not a live measurement.
        assert cosine(pooled_a, pooled_b) == pytest.approx(0.5)


class TestWikiDedupeMinBodyCharsKnob:
    """The athenaeum#1252 fix behind its config knob. DEFAULT 0 (off) means
    every call site that does not opt in sees byte-identical eligibility to
    before this issue — see ``resolve_wiki_dedupe_min_body_chars``."""

    _SHORT_BODY = "A short stub page with almost no distinguishing content."
    _LONG_BODY = _SHARED_LEDE + _DIVERGENT_BODY_A  # well over any small floor

    def test_default_off_short_page_still_eligible(self, tmp_path: Path, content_reader) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "short.md", body=self._SHORT_BODY)
        _write_page(wiki_root, "long.md", body=self._LONG_BODY)

        # No config at all (existing call sites) ...
        names = {
            c.path.name
            for c in discover_wiki_dedupe_candidates(_wiki_store(wiki_root), reader=content_reader)
        }
        assert names == {"short.md", "long.md"}

        # ... and an explicit config with the knob simply absent.
        names = {
            c.path.name
            for c in discover_wiki_dedupe_candidates(
                _wiki_store(wiki_root), config={"librarian": {}}, reader=content_reader
            )
        }
        assert names == {"short.md", "long.md"}

    def test_configured_floor_excludes_short_page_only(
        self, tmp_path: Path, content_reader
    ) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        wiki_root = tmp_path / "wiki"
        _write_page(wiki_root, "short.md", body=self._SHORT_BODY)
        _write_page(wiki_root, "long.md", body=self._LONG_BODY)

        config = {"librarian": {"wiki_dedupe_min_body_chars": 200}}
        candidates = discover_wiki_dedupe_candidates(
            _wiki_store(wiki_root), config=config, reader=content_reader
        )
        names = {c.path.name for c in candidates}
        assert names == {"long.md"}

    def test_configured_floor_removes_short_page_from_clustering_end_to_end(
        self, tmp_path: Path
    ) -> None:
        """With the knob on, a short page never reaches the embedder at all
        — proven with a deterministic stub embedder that raises if handed
        the short page's body."""
        from athenaeum.wiki_dedupe import _chunk_page_text, find_wiki_page_clusters

        wiki_root = tmp_path / "knowledge" / "wiki"
        _write_page(wiki_root, "short-a.md", body=self._SHORT_BODY)
        _write_page(wiki_root, "short-b.md", body=self._SHORT_BODY + " ")
        _write_page(wiki_root, "long-a.md", body=_PAGE_A_CONTENT)
        _write_page(wiki_root, "long-b.md", body=_PAGE_B_CONTENT)

        def _stub_provider(texts: list[str]) -> list[list[float]]:
            for t in texts:
                assert "short stub page" not in t, (
                    "the short-body candidate must be excluded before "
                    "embedding when the floor is configured"
                )
            # Deterministic vectors keyed only on which long page a chunk
            # came from — reuses the athenaeum#1140 fixture's vector map.
            chunks_a = _chunk_page_text(_PAGE_A_CONTENT)
            chunks_b = _chunk_page_text(_PAGE_B_CONTENT)
            vector_map = _build_chunk_vector_map(chunks_a, chunks_b)
            return [vector_map[t] for t in texts]

        config = {"librarian": {"wiki_dedupe_min_body_chars": 200}}
        clusters = find_wiki_page_clusters(
            _wiki_store(wiki_root), threshold=0.55, embedding_provider=_stub_provider, config=config
        )
        all_members = {name for c in clusters for name in c.member_paths}
        assert "short-a.md" not in all_members
        assert "short-b.md" not in all_members

    def test_configured_floor_is_a_yaml_only_knob_no_env_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mirrors ``resolve_min_cluster_cohesion``'s shape: no env var —
        this is a corpus-tuning knob, not an ops-emergency dial."""
        from athenaeum.merge_settings import resolve_wiki_dedupe_min_body_chars

        monkeypatch.setenv("ATHENAEUM_WIKI_DEDUPE_MIN_BODY_CHARS", "500")
        assert resolve_wiki_dedupe_min_body_chars({"librarian": {}}) == 0


# Issue athenaeum#2468 removed athenaeum#1142/#1243's re-sited attribution
# ledger (`athenaeum.wiki_dedupe_attribution`: `write_attribution_report`,
# `read_attribution_report`, `explain_pair`, and every `OUTCOME_*`-keyed test
# below that read it) -- nothing outside this module's own tests ever read
# it. The helpers below this comment (`_identical_embed`/
# `_seed_identical_pages`/`_run_pass`) remain in use by other test classes in
# this file; only the attribution-row assertions and the classes that
# existed solely to exercise them are gone. See
# `tests/test_wiki_dedupe.py::TestNoAttributionLedgerWritten` for the
# replacement negative assertion.


def _identical_embed(texts: list[str]) -> list[list[float]]:
    """Every chunk to the same unit vector — one cohesive cluster at any
    threshold, independent of page bodies."""
    return [[1.0, 0.0] for _ in texts]


def _seed_identical_pages(root: Path, n: int = 3) -> Path:
    """*n* byte-identical-body ``concept`` pages; returns the knowledge_root."""
    wiki_root = root / "knowledge" / "wiki"
    for i in range(n):
        _write_page(
            wiki_root,
            f"dup-{i}.md",
            body="Shared identical body text for the run-comparison fixture.",
        )
    return wiki_root.parent


def _run_pass(knowledge_root: Path, **kw):
    """Run the pass with a held lock and the comparator enabled."""
    from athenaeum.storage.runlock import RunLock
    from athenaeum.wiki_dedupe import propose_wiki_page_merges

    kw.setdefault("config", _COMPARATOR_CONFIG)
    kw.setdefault("threshold", 0.8)
    kw.setdefault("embedding_provider", _identical_embed)
    kw.setdefault("client", None)
    lock = RunLock(knowledge_root)
    with lock:
        kw.setdefault("list_pending", list_pending_decisions)
        return propose_wiki_page_merges(_store(knowledge_root), lock=lock, **kw)


class TestNoAttributionLedgerWritten:
    """Issue athenaeum#2468: a test per removed writer asserting the run no
    longer creates that file. FAILS on pre-athenaeum#2468 code, which wrote
    ``_wiki_dedupe_attribution.jsonl`` (plus its timestamped rotation) into
    ``wiki_root`` on every real (non-dry-run, lock-held) pass.
    """

    def test_a_real_pass_creates_no_attribution_ledger_file(self, tmp_path: Path) -> None:
        knowledge_root = _seed_identical_pages(tmp_path, n=3)
        _run_pass(knowledge_root)
        assert not list(knowledge_root.rglob("_wiki_dedupe_attribution*.jsonl"))


# ---------------------------------------------------------------------------
# Issue athenaeum#1996 ratchet guard 1: the real pipeline wiring resolves the
# decision queue's effort-budget breach ONCE per run and threads the SAME
# value into every ``enact_verdict_effect`` call -- never a comment-only
# intent, never re-derived per pair.
# ---------------------------------------------------------------------------


def _fake_duplicate_verdict(wiki_root, page_a, page_b, **kw):
    from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome
    from athenaeum.verdicts import make_pair_key

    return {
        "ok": True,
        "pair": make_pair_key(page_a.id, page_b.id),
        "verdict": VERDICT_DUPLICATE,
        "skipped": None,
        "reason": None,
        "outcome": CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={}),
    }


class TestEffortBudgetBreachWiring:
    """``propose_wiki_page_merges`` is the ONE real pipeline caller of
    :func:`athenaeum.auto_apply.enact_verdict_effect`
    (:mod:`athenaeum.wiki_dedupe`'s own module docstring). Each test here
    monkeypatches :func:`athenaeum.decision_budget.budget_report` (the
    collaborator the wiring calls through, same discipline
    ``TestEveryRemainingBranchIsAccountedFor`` uses) rather than the wiring
    itself, so this exercises the real production call site, not a
    restatement of it."""

    def _spy_on_enact(self, monkeypatch: pytest.MonkeyPatch, wd) -> list[Any]:
        seen: list[Any] = []
        real_enact = wd.enact_verdict_effect

        def _spy(*args, **kwargs):
            seen.append(kwargs.get("effort_budget_breach"))
            return real_enact(*args, **kwargs)

        monkeypatch.setattr(wd, "enact_verdict_effect", _spy)
        return seen

    def test_breach_true_reaches_every_enact_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as db_module
        import athenaeum.wiki_dedupe as wd

        knowledge_root = _seed_identical_pages(tmp_path, n=2)
        monkeypatch.setattr(wd, "record_comparison", _fake_duplicate_verdict)
        monkeypatch.setattr(
            db_module,
            "budget_report",
            lambda *a, **kw: {"breach": True, "breach_dims": ["items_per_day"]},
        )
        seen = self._spy_on_enact(monkeypatch, wd)

        _run_pass(knowledge_root, list_pending=lambda *a, **kw: [])

        assert seen, "enact_verdict_effect was never called -- test setup is wrong"
        assert all(b is True for b in seen)

    def test_no_breach_is_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decision_budget as db_module
        import athenaeum.wiki_dedupe as wd

        knowledge_root = _seed_identical_pages(tmp_path, n=2)
        monkeypatch.setattr(wd, "record_comparison", _fake_duplicate_verdict)
        monkeypatch.setattr(
            db_module, "budget_report", lambda *a, **kw: {"breach": False, "breach_dims": []}
        )
        seen = self._spy_on_enact(monkeypatch, wd)

        _run_pass(knowledge_root, list_pending=lambda *a, **kw: [])

        assert seen, "enact_verdict_effect was never called -- test setup is wrong"
        assert all(b is False for b in seen)

    def test_a_read_hiccup_in_the_breach_check_fails_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Best-effort posture (same as the attribution-snapshot writer and
        ``status.py``'s own budget section): a broken collaborator must
        never take the whole dedupe pass down, and must never make
        auto-apply MORE permissive by accident either -- it degrades to
        ``effort_budget_breach=False`` (pre-athenaeum#1996 behavior)."""
        import athenaeum.wiki_dedupe as wd

        knowledge_root = _seed_identical_pages(tmp_path, n=2)
        monkeypatch.setattr(wd, "record_comparison", _fake_duplicate_verdict)

        def _boom(*a, **kw):
            raise RuntimeError("simulated decisions-queue read failure")

        seen = self._spy_on_enact(monkeypatch, wd)

        results = _run_pass(knowledge_root, list_pending=_boom)

        assert results, "the pass itself must still complete"
        assert seen, "enact_verdict_effect was never called -- test setup is wrong"
        assert all(b is False for b in seen)


# ---------------------------------------------------------------------------
# Issue athenaeum#1991: per-claim/per-cluster batching replaces the per-pair
# coordinate queue for the ``underdetermined`` verdict.
# ---------------------------------------------------------------------------


def _fake_underdetermined_factory(missing: list[str] | None = None):
    from athenaeum.comparator import VERDICT_UNDERDETERMINED, CompareOutcome
    from athenaeum.verdicts import make_pair_key

    def _fake(wiki_root, page_a, page_b, **kw):
        return {
            "ok": True,
            "pair": make_pair_key(page_a.id, page_b.id),
            "verdict": VERDICT_UNDERDETERMINED,
            "skipped": None,
            "reason": None,
            "outcome": CompareOutcome(
                verdict=VERDICT_UNDERDETERMINED, missing=missing or ["scope"]
            ),
        }

    return _fake


class TestCoordinateBatchingReplacesPerPairQueueing:
    def test_multi_pair_cluster_produces_exactly_one_queued_item(
        self, duplicate_topic_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The venture-a/b/c cluster is 3 pages -> 3 pairs. Before issue
        athenaeum#1991, each pair's ``underdetermined`` verdict queued its
        own item (3 items). After, the whole cluster collapses into ONE,
        and ``results`` still carries exactly 3 entries -- the pre-existing
        "one entry per decided pair" contract, unbroken by batching."""
        import athenaeum.wiki_dedupe as wd
        from athenaeum.comparator import VERDICT_UNDERDETERMINED
        from athenaeum.decisions import list_pending_decisions

        monkeypatch.setattr(wd, "record_comparison", _fake_underdetermined_factory())
        results = _run_pass(duplicate_topic_wiki, embedding_provider=_fake_embed)

        assert len(results) == 3, "one result entry per decided pair, never a synthetic extra"
        assert all(r["verdict"] == VERDICT_UNDERDETERMINED for r in results)
        batch_refs = {r["batch_ref"] for r in results}
        assert len(batch_refs) == 1, "all 3 pairs must land in the SAME batch"
        assert all(r["action"] == "queued" for r in results)

        wiki_root = duplicate_topic_wiki / "wiki"
        decisions = list_pending_decisions(_wiki_store(wiki_root))
        # Issue athenaeum#1993: a coordinate batch now renders through
        # `decisions.coordinate_to_decision` (type "coordinate"), whose
        # batch-ref field is named `batch_ref`, not the generic question
        # fallback's `source`.
        underdetermined_items = [
            d
            for d in decisions
            if str(d["payload"].get("batch_ref", "")).startswith("coordinate-batch:")
        ]
        assert len(underdetermined_items) == 1, (
            "3 undecided pairs in one cluster must collapse into ONE "
            f"queue item, got {len(underdetermined_items)}"
        )

    def test_no_item_is_ever_keyed_to_a_bare_pair_key(
        self, duplicate_topic_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sweep: neither the batched (cluster) path nor a direct single-pair
        ``apply_verdict_effect`` call (no sink) ever produces a queue item
        whose ``source`` is the retired ``comparator:<pair_key>`` shape --
        and exactly 2 items exist in total (one 3-pair batch from the
        cluster run, one batch-of-one from the direct call), so this
        assertion cannot pass vacuously on an empty queue."""
        import athenaeum.wiki_dedupe as wd
        from athenaeum.comparator import VERDICT_UNDERDETERMINED, CompareOutcome
        from athenaeum.decisions import list_pending_decisions
        from athenaeum.verdict_effects import apply_verdict_effect

        monkeypatch.setattr(wd, "record_comparison", _fake_underdetermined_factory())
        _run_pass(duplicate_topic_wiki, embedding_provider=_fake_embed)

        wiki_root = duplicate_topic_wiki / "wiki"

        # A second, direct (non-batched, no-sink) caller -- the shape every
        # pre-athenaeum#1991 call site used -- appends to the SAME file.
        from athenaeum.comparator import page_from_path

        pages = sorted((duplicate_topic_wiki / "wiki").glob("venture-*.md"))
        page_a = page_from_path(pages[0])
        page_b = page_from_path(pages[1])
        direct_outcome = CompareOutcome(verdict=VERDICT_UNDERDETERMINED, missing=["scope"])
        apply_verdict_effect(page_a, page_b, direct_outcome, store=_wiki_store(wiki_root))

        decisions = list_pending_decisions(_wiki_store(wiki_root))
        # Issue athenaeum#1993: see the comment in the sibling test above --
        # the batch-ref field is `batch_ref`, not `source`, now that this
        # renders as a real `type: "coordinate"` item.
        sources = [str(d["payload"].get("batch_ref", "")) for d in decisions]
        matched = [s for s in sources if s.startswith("coordinate-batch:")]
        assert len(matched) == 2, f"expected exactly 2 batched items, got {sources!r}"
        assert not any(s.startswith("comparator:") for s in sources), (
            f"a queue item is keyed to a bare pair_key -- the per-pair path "
            f"athenaeum#1991 retires: {sources!r}"
        )

    def test_a_mid_loop_exception_still_flushes_already_decided_pairs(
        self, duplicate_topic_wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1991: ``record_comparison`` ledgers a pair's
        verdict BEFORE this call site's effect runs, so a pair decided this
        run is already "fresh" on the next one. If an exception partway
        through a run dropped its coordinate request along with everything
        after it, that pair's request would be lost permanently, not merely
        delayed. The ``finally``-block flush must still queue whatever was
        decided before the exception, and the exception itself must still
        propagate (never swallowed)."""
        import athenaeum.wiki_dedupe as wd
        from athenaeum.decisions import list_pending_decisions

        calls = {"n": 0}
        fake = _fake_underdetermined_factory()

        def _flaky(wiki_root, page_a, page_b, **kw):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise RuntimeError("simulated mid-loop failure")
            return fake(wiki_root, page_a, page_b, **kw)

        monkeypatch.setattr(wd, "record_comparison", _flaky)

        with pytest.raises(RuntimeError, match="simulated mid-loop failure"):
            _run_pass(duplicate_topic_wiki, embedding_provider=_fake_embed)

        wiki_root = duplicate_topic_wiki / "wiki"
        decisions = list_pending_decisions(_wiki_store(wiki_root))
        # Issue athenaeum#1993: see the comment in
        # test_multi_pair_cluster_produces_exactly_one_queued_item above.
        batched = [
            d
            for d in decisions
            if str(d["payload"].get("batch_ref", "")).startswith("coordinate-batch:")
        ]
        assert len(batched) == 1, "the 2 pairs decided before the raise must still be queued"
        assert "Members:" in str(batched[0]["payload"].get("description", ""))


class TestCoordinateBatchesForCluster:
    """Unit coverage for ``_coordinate_batches_for_cluster`` in isolation --
    issue athenaeum#1991 AC1 (per-claim aggregation) and AC2 (per-cluster
    batching when the missing dimension is shared) are two DIFFERENT rules;
    the sweep tests above only exercise the case where both agree."""

    @staticmethod
    def _member(pair_key: str, a_id: str, b_id: str, dims: list[str]) -> dict:
        return {
            "pair_key": pair_key,
            "request": {
                "dimensions": dims,
                "sides": {"a": {"id": a_id, "title": a_id}, "b": {"id": b_id, "title": b_id}},
                "question": f"differ by {dims}?",
            },
            "conflict_type": "ambiguous",
        }

    def test_disjoint_claims_with_different_dims_give_two_batches(self) -> None:
        from athenaeum.wiki_dedupe import _coordinate_batches_for_cluster

        members = [
            self._member("a+b", "a", "b", ["scope"]),
            self._member("c+d", "c", "d", ["valid-time"]),
        ]
        batches = _coordinate_batches_for_cluster(members)
        assert len(batches) == 2
        assert {tuple(sorted(m["pair_key"] for m in b)) for b in batches} == {
            ("a+b",),
            ("c+d",),
        }

    def test_chained_claims_with_different_dims_give_one_batch(self) -> None:
        """AC1: a-b and b-c share claim ``b`` -- one claim group, even though
        the two pairs name different missing dimensions."""
        from athenaeum.wiki_dedupe import _coordinate_batches_for_cluster

        members = [
            self._member("a+b", "a", "b", ["scope"]),
            self._member("b+c", "b", "c", ["valid-time"]),
        ]
        batches = _coordinate_batches_for_cluster(members)
        assert len(batches) == 1
        assert len(batches[0]) == 2

    def test_disjoint_claims_with_identical_dims_give_one_batch(self) -> None:
        """AC2: a-b and c-d share NO claim, but every member names the same
        missing dimension -- the whole cluster collapses into one batch."""
        from athenaeum.wiki_dedupe import _coordinate_batches_for_cluster

        members = [
            self._member("a+b", "a", "b", ["scope"]),
            self._member("c+d", "c", "d", ["scope"]),
        ]
        batches = _coordinate_batches_for_cluster(members)
        assert len(batches) == 1
        assert len(batches[0]) == 2

    def test_empty_cluster_gives_no_batches(self) -> None:
        from athenaeum.wiki_dedupe import _coordinate_batches_for_cluster

        assert _coordinate_batches_for_cluster([]) == []


_LOW_BODY_X = "Alpha topic body used for the confidence-floor fixture."
_LOW_BODY_Y = "Beta topic body used for the confidence-floor fixture."
_LOW_VECS = {_LOW_BODY_X: [1.0, 0.0], _LOW_BODY_Y: [0.6, 0.8]}  # cosine 0.60


def _low_cosine_embed(texts: list[str]) -> list[list[float]]:
    return [_LOW_VECS[t.strip()] for t in texts]


def _seed_low_cosine_pair(root: Path) -> Path:
    wiki_root = root / "knowledge" / "wiki"
    _write_page(wiki_root, "low-x.md", body=_LOW_BODY_X)
    _write_page(wiki_root, "low-y.md", body=_LOW_BODY_Y)
    return wiki_root.parent


class TestAthenaeum2080ConfidenceFloor:
    """athenaeum#2080 AC3: pair cosine is a first-class field, and a
    ``duplicate`` below the configured floor is archived, not queued."""

    def _run(self, knowledge_root: Path, **kw):
        kw.setdefault("embedding_provider", _low_cosine_embed)
        kw.setdefault("threshold", 0.55)
        kw.setdefault("client", _fake_llm_client(_content_payload("equivalent")))
        return _run_pass(knowledge_root, **kw)

    def test_below_floor_duplicate_is_archived_not_queued(self, tmp_path: Path) -> None:
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.verdicts import lookup_pair

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        results = self._run(knowledge_root)

        assert len(results) == 1
        assert results[0]["action"] == "archived-below-confidence-floor"
        assert results[0]["confidence"] == pytest.approx(0.6)
        wiki_root = knowledge_root / "wiki"
        assert not (wiki_root / FOLD_EVIDENCE_DIRNAME).exists()
        assert not (wiki_root / "_pending_questions.md").exists()
        # The verdict itself is still ledgered.
        entry = lookup_pair(_wiki_store(wiki_root), "low-x+low-y")
        assert entry is not None and entry.verdict == "duplicate"

    def test_floor_is_configurable_and_zero_disables(self, tmp_path: Path) -> None:
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        config = {"librarian": {"wiki_dedupe_min_confidence": 0}}
        results = self._run(knowledge_root, config=config)
        assert results[0]["action"] != "archived-below-confidence-floor"
        assert (knowledge_root / "wiki" / FOLD_EVIDENCE_DIRNAME).is_dir()

    def test_floor_lowered_below_cosine_queues(self, tmp_path: Path) -> None:
        knowledge_root = _seed_low_cosine_pair(tmp_path)
        config = {"librarian": {"wiki_dedupe_min_confidence": 0.5}}
        results = self._run(knowledge_root, config=config)
        assert results[0]["action"] != "archived-below-confidence-floor"
        assert results[0]["confidence"] == pytest.approx(0.6)

    def test_memoized_duplicate_below_floor_is_rearchived_then_enacted_when_floor_drops(
        self, tmp_path: Path
    ) -> None:
        """Review fix: the floor is re-applied to a memoized-fresh duplicate."""
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        wiki_root = knowledge_root / "wiki"
        high = {"librarian": {"wiki_dedupe_min_confidence": 0.9}}
        low = {"librarian": {"wiki_dedupe_min_confidence": 0.5}}

        first = self._run(knowledge_root, config=high)
        assert first[0]["action"] == "archived-below-confidence-floor"
        # Second run, floor unchanged: verdict is memoized-fresh but the pair
        # is still archived (and the archive row re-recorded), not "fresh".
        second = self._run(knowledge_root, config=high)
        assert second[0]["action"] == "archived-below-confidence-floor"
        assert not (wiki_root / FOLD_EVIDENCE_DIRNAME).exists()
        # Third run, floor lowered under the pair's 0.6 cosine: now enacted.
        third = self._run(knowledge_root, config=low)
        assert third[0]["action"] != "archived-below-confidence-floor"
        assert third[0]["action"] == "fold-proposal"
        assert (wiki_root / FOLD_EVIDENCE_DIRNAME / "low-x+low-y.md").is_file()
        # Fourth run: enacted pair is genuinely memoized now, and spends no
        # LLM call (issue athenaeum#2095 AC2).
        fourth_client = _fake_llm_client(_content_payload("equivalent"))
        assert self._run(knowledge_root, config=low, client=fourth_client) == []
        assert fourth_client.messages.create.call_count == 0

    def test_memoized_duplicate_redo_not_duplicate_converges(self, tmp_path: Path) -> None:
        """Issue athenaeum#2095 AC1: a memoized ``duplicate`` whose floor
        re-check recompute is NOT a duplicate is ledgered, so only the first
        re-check spends an LLM call."""
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.verdicts import lookup_pair

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        wiki_root = knowledge_root / "wiki"
        high = {"librarian": {"wiki_dedupe_min_confidence": 0.9}}
        low = {"librarian": {"wiki_dedupe_min_confidence": 0.5}}

        # Run 0 archives a ``duplicate`` under the high floor.
        first = self._run(knowledge_root, config=high)
        assert first[0]["action"] == "archived-below-confidence-floor"

        distinct_client = _fake_llm_client(_content_payload("compatible"))
        for _ in range(3):
            self._run(knowledge_root, config=low, client=distinct_client)

        assert distinct_client.messages.create.call_count == 1
        entry = lookup_pair(_wiki_store(wiki_root), "low-x+low-y")
        assert entry is not None and entry.verdict == "distinct"
        assert not (wiki_root / FOLD_EVIDENCE_DIRNAME).exists()

    def _queue_artifacts(self, knowledge_root: Path) -> list[Path]:
        return sorted(
            p
            for name in ("_decisions_queue.jsonl", "_pending_questions.md")
            for p in knowledge_root.rglob(name)
        )

    def test_a_page_folded_after_discovery_is_not_compared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A folded page costs no call and is never re-flagged.

        ``_content_payload("conflicting")`` on these coordinate-less pages
        yields ``underdetermined`` -- a verdict that WOULD queue a decision if
        enacted -- so any enactment shows up as a queue artifact."""
        from athenaeum.verdicts import lookup_pair

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        wiki_root = knowledge_root / "wiki"
        high = {"librarian": {"wiki_dedupe_min_confidence": 0.9}}
        low = {"librarian": {"wiki_dedupe_min_confidence": 0.5}}
        self._run(knowledge_root, config=high)
        page = next(wiki_root.glob("low-x*.md"))
        text = page.read_text()
        before = self._queue_artifacts(knowledge_root)
        # Folded after discovery: a page already folded is no candidate at all
        # (athenaeum#4193).
        from athenaeum import wiki_dedupe

        cluster = wiki_dedupe.find_wiki_page_clusters

        def fold_after(*args, **kwargs):
            found = cluster(*args, **kwargs)
            if "status: folded" not in page.read_text():
                page.write_text(
                    text.replace("---\n", "---\nstatus: folded\nfolded_into: low-y\n", 1)
                )
            return found

        monkeypatch.setattr(wiki_dedupe, "find_wiki_page_clusters", fold_after)
        earlier = lookup_pair(_wiki_store(wiki_root), "low-x+low-y")
        client = _fake_llm_client(_content_payload("conflicting"))
        runs = [self._run(knowledge_root, config=low, client=client) for _ in range(2)]
        assert runs == [[], []]
        assert client.messages.create.call_count == 0
        assert lookup_pair(_wiki_store(wiki_root), "low-x+low-y") == earlier
        assert self._queue_artifacts(knowledge_root) == before
        assert "folded" in page.read_text()

    def test_redo_without_verdict_is_not_memoized_and_retries(self, tmp_path: Path) -> None:
        """A redo with no verdict (no client) writes nothing and is retried."""
        from athenaeum.verdict_effects import FOLD_EVIDENCE_DIRNAME
        from athenaeum.verdicts import lookup_pair

        knowledge_root = _seed_low_cosine_pair(tmp_path)
        wiki_root = knowledge_root / "wiki"
        high = {"librarian": {"wiki_dedupe_min_confidence": 0.9}}
        low = {"librarian": {"wiki_dedupe_min_confidence": 0.5}}
        self._run(knowledge_root, config=high)
        ledger_before = lookup_pair(_wiki_store(wiki_root), "low-x+low-y")
        assert ledger_before is not None and ledger_before.verdict == "duplicate"
        queue_before = self._queue_artifacts(knowledge_root)

        for _ in range(2):
            self._run(knowledge_root, config=low, client=None)
            assert lookup_pair(_wiki_store(wiki_root), "low-x+low-y") == ledger_before
            assert not (wiki_root / FOLD_EVIDENCE_DIRNAME).exists()
            assert self._queue_artifacts(knowledge_root) == queue_before

        # Retried: once a client is available the pair is enacted, not stuck.
        results = self._run(knowledge_root, config=low)
        assert results[0]["action"] == "fold-proposal"

    def test_confidence_is_recorded_on_every_row_even_above_floor(self, tmp_path: Path) -> None:
        knowledge_root = _seed_identical_pages(tmp_path, n=2)
        results = _run_pass(knowledge_root, client=_fake_llm_client(_content_payload("equivalent")))
        assert results[0]["confidence"] == pytest.approx(1.0)
        assert results[0]["action"] != "archived-below-confidence-floor"

    def test_non_duplicate_verdicts_are_not_gated(self, tmp_path: Path) -> None:
        knowledge_root = _seed_low_cosine_pair(tmp_path)
        results = self._run(knowledge_root, client=_fake_llm_client(_content_payload("compatible")))
        assert results[0]["verdict"] == "distinct"
        assert results[0]["action"] != "archived-below-confidence-floor"

    def test_fallback_embedder_cosines_are_recorded_but_never_gated(self, tmp_path: Path) -> None:
        knowledge_root = _seed_low_cosine_pair(tmp_path)
        results = self._run(knowledge_root, embedding_provider=lambda texts: None)
        for r in results:
            assert r["action"] != "archived-below-confidence-floor"
            assert r["confidence"] is not None

    def test_resolver_default_env_and_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum.merge_settings import (
            resolve_wiki_dedupe_min_confidence as resolve,
        )

        monkeypatch.delenv("ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE", raising=False)
        assert resolve(None) == 0.75
        assert resolve({"librarian": {"wiki_dedupe_min_confidence": 0.9}}) == 0.9
        assert resolve({"librarian": {"wiki_dedupe_min_confidence": True}}) == 0.75
        assert resolve({"librarian": {"wiki_dedupe_min_confidence": "x"}}) == 0.75
        assert resolve({"librarian": {"wiki_dedupe_min_confidence": -1}}) == 0.0
        monkeypatch.setenv("ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE", "0")
        assert resolve({"librarian": {"wiki_dedupe_min_confidence": 0.9}}) == 0.0


class TestRunLevelCapsBoundThePairLoop:
    """Issue athenaeum#2132: ``--max-api-calls`` and ``--max-runtime`` were
    ADVISORY for this pass. It accepted the run-level ``TokenUsage`` so its
    Gate-2 calls were counted against the run budget, but took no ceiling and
    had no stop condition, so one 2026-10-25 run made 3980 calls against a cap
    of 150 and spent 16,386s against a 3600s deadline — starving every
    downstream phase (entity, auto-memory, retire, reresolve, drain) for the
    night. Both caps are now checked BETWEEN candidate pairs.
    """

    def _usage_at(self, api_calls: int):
        from athenaeum.models import TokenUsage

        return TokenUsage(api_calls=api_calls)

    def test_budget_already_exhausted_examines_zero_pairs(self, duplicate_topic_wiki: Path) -> None:
        """AC4, first half: a pass handed a ``TokenUsage`` already at the cap
        must spend NOTHING — not even the one pair a check placed after the
        comparator call would have let through."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import STOP_REASON_BUDGET, propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        stop: dict[str, Any] = {}
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                usage=self._usage_at(150),
                lock=lock,
                max_api_calls=150,
                out_stop=stop,
            )

        assert client.messages.create.call_count == 0, "zero comparator calls"
        assert results == []
        assert stop["reason"] == STOP_REASON_BUDGET
        assert stop["pairs_examined"] == 0
        # The venture-a/b/c cluster's three pairs are all left for the next
        # run — undecided, not force-decided (AC1).
        assert stop["pairs_remaining"] == 3

    def test_expired_deadline_examines_zero_pairs(self, duplicate_topic_wiki: Path) -> None:
        """AC4, second half: same shape for the wall clock. Before this issue
        the caller's only deadline check ran AFTER this whole pass returned,
        which is why the live incident's trip was logged as "exceeded during
        post-compile" 12,786s past the cap."""
        import time

        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import STOP_REASON_DEADLINE, propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        stop: dict[str, Any] = {}
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                usage=self._usage_at(0),
                lock=lock,
                deadline=time.monotonic() - 1.0,
                out_stop=stop,
            )

        assert client.messages.create.call_count == 0, "zero comparator calls"
        assert results == []
        assert stop["reason"] == STOP_REASON_DEADLINE
        assert stop["pairs_examined"] == 0
        assert stop["pairs_remaining"] == 3

    def test_unbounded_pass_reports_completed_and_a_full_pair_count(
        self, duplicate_topic_wiki: Path
    ) -> None:
        """The positive control the two trip tests above need: with no caps
        passed (every caller before this issue), the pass behaves exactly as
        before and accounts for every pair. Without this, a bug that stopped
        the loop unconditionally would pass both tests above."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import (
            STOP_REASON_COMPLETED,
            propose_wiki_page_merges,
        )

        client = _fake_llm_client(_content_payload("equivalent"))
        stop: dict[str, Any] = {}
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            results = propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
                out_stop=stop,
            )

        assert results, "the venture-a/b/c cluster must yield decided pairs"
        assert stop["reason"] == STOP_REASON_COMPLETED
        assert stop["pairs_examined"] == 3
        assert stop["pairs_remaining"] == 0

    def test_budget_tripped_mid_loop_leaves_the_rest_for_the_next_run(
        self, duplicate_topic_wiki: Path
    ) -> None:
        """AC1's resumability half, measured rather than asserted by
        construction: a cap reached partway through stops the loop where it
        is and reports the remainder, instead of running the cluster out."""
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import STOP_REASON_BUDGET, propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        usage = self._usage_at(0)
        stop: dict[str, Any] = {}
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                usage=usage,
                lock=lock,
                # One Gate-2 call's worth of head-room: the first pair spends
                # it, and the second pair's pre-check trips.
                max_api_calls=1,
                out_stop=stop,
            )

        assert usage.api_calls >= 1, "the first pair really did spend a call"
        assert stop["reason"] == STOP_REASON_BUDGET
        assert stop["pairs_examined"] == 1
        assert stop["pairs_remaining"] == 2


class TestGate2CallsCountAgainstTheRunBudget:
    """Issue athenaeum#2132, the wiring under
    ``TestRunLevelCapsBoundThePairLoop`` above. ``comparator.content_relation``
    landed its Gate-2 response through ``TokenUsage.add_tokens``, whose own
    contract reserves it for callees whose ORCHESTRATING call site counts
    ``api_calls`` separately — and no caller of it ever did. So Gate-2 tokens
    and cost reached the run-level ``TokenUsage`` while ``api_calls``, the
    counter ``librarian.max_api_calls`` is denominated in, never moved: a
    ceiling could not have bound this phase no matter where it was checked.
    """

    def test_each_gate2_call_increments_api_calls(self, duplicate_topic_wiki: Path) -> None:
        from athenaeum.models import TokenUsage
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        client = _fake_llm_client(_content_payload("equivalent"))
        usage = TokenUsage()
        lock = RunLock(duplicate_topic_wiki)
        with lock:
            propose_wiki_page_merges(
                _store(duplicate_topic_wiki),
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                usage=usage,
                lock=lock,
            )

        gate2_calls = client.messages.create.call_count
        assert gate2_calls == 3, "the venture-a/b/c cluster's three pairs"
        assert usage.api_calls == gate2_calls
        # ``succeeded_calls`` (the counter that DID move before this issue)
        # must still agree — ``add`` delegates to ``add_tokens``, so this is
        # an addition to the accounting, never a substitution.
        assert usage.succeeded_calls == gate2_calls


def test_an_unsubstantiated_conflict_is_not_queued_and_is_counted(tmp_path: Path) -> None:
    """athenaeum#4158: ``conflicting`` with no statement of why is dropped, and
    the pair is left to be compared again."""
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import get_verdict_status
    from athenaeum.wiki_dedupe import propose_wiki_page_merges

    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    coords = "subject: locks\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
    for name in ("page-a", "page-b"):
        (root / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: concept\n{coords}---\n\nRule {name}.\n", encoding="utf-8"
        )
    reply = {"content_relation": "conflicting", "claim_a": "", "conflicting_passages": []}
    response = MagicMock(content=[MagicMock(text=json.dumps(reply))])
    client = MagicMock()
    client.messages.create.return_value = response
    stop: dict[str, Any] = {}
    with RunLock(root) as lock:
        propose_wiki_page_merges(
            _store(root),
            list_pending=list_pending_decisions,
            config={"librarian": {"wiki_dedupe_min_body_chars": 0}},
            threshold=0.8,
            embedding_provider=lambda texts: [[1.0, 0.0] for _ in texts],
            client=client,
            lock=lock,
            out_stop=stop,
        )

    assert stop["conflicts_dropped"] == 1
    assert get_verdict_status(_store(root), "page-a+page-b")["fresh"] is False
    assert not (root / "wiki" / "_pending_questions.md").exists()


def test_a_dropped_reordering_is_reopened_by_the_pass_after_a_rewrite(
    tmp_path: Path,
) -> None:
    """athenaeum#4158: the dropped pair comes back once a page really conflicts."""
    from athenaeum.verdicts import lookup_pair

    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    coords = "subject: locks\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"

    def _write(name: str, body: str) -> None:
        (root / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: concept\n{coords}---\n\n{body}\n", encoding="utf-8"
        )

    _write("page-a", "- Release a lock.\n- Refresh a lock.")
    _write("page-b", "- Refresh a lock.\n- Release a lock.")
    no_order = {"order_matters": False, "same_thing": False, "other_contradiction": False}
    client = conflict_client(json.dumps({"content_relation": "conflicting"} | no_order))
    kw: dict[str, Any] = {
        "config": {"librarian": {"wiki_dedupe_min_body_chars": 0}},
        "client": client,
    }

    _run_pass(root, **kw)
    _run_pass(root, **kw)
    assert client.messages.create.call_count == 2
    assert lookup_pair(_store(root), "page-a+page-b").verdict == "distinct"

    _write("page-b", "Never release a lock.")
    _run_pass(root, **kw)

    assert lookup_pair(_store(root), "page-a+page-b").verdict == "contradiction"
    assert (root / "wiki" / "_pending_questions.md").exists()


@pytest.mark.parametrize(
    ("body_a", "body_b", "queued"),
    [
        (
            "- Release a lock only when you own it.\n- Refresh a lock before it expires.",
            "- Refresh a lock before it expires.\n- Release a lock only when you own it.",
            False,
        ),
        ("Deploys must run on Friday.", "Deploys must not run on Friday.", True),
    ],
)
def test_only_an_actual_incompatibility_is_queued_as_principled(
    tmp_path: Path, body_a: str, body_b: str, queued: bool
) -> None:
    """athenaeum#4158, through the pass that raises the questions."""
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import lookup_pair
    from athenaeum.wiki_dedupe import propose_wiki_page_merges

    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    coords = "subject: locks\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
    for name, body in (("page-a", body_a), ("page-b", body_b)):
        (root / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: concept\n{coords}---\n\n{body}\n", encoding="utf-8"
        )
    # The one fake answer serves both calls: the order check, made only for
    # the reordered lists, reads its own three fields from it.
    no_order = {"order_matters": False, "same_thing": False, "other_contradiction": False}
    client = _fake_llm_client(json.dumps(json.loads(_content_payload("conflicting")) | no_order))
    with RunLock(root) as lock:
        propose_wiki_page_merges(
            _store(root),
            list_pending=list_pending_decisions,
            config={"librarian": {"wiki_dedupe_min_body_chars": 0}},
            threshold=0.8,
            embedding_provider=lambda texts: [[1.0, 0.0] for _ in texts],
            client=client,
            lock=lock,
        )

    assert client.messages.create.call_count == (1 if queued else 2)
    entry = lookup_pair(_store(root), "page-a+page-b")
    assert entry is not None
    assert entry.verdict == ("contradiction" if queued else "distinct")
    pending = root / "wiki" / "_pending_questions.md"
    text = pending.read_text(encoding="utf-8") if pending.exists() else ""
    assert ("**Conflict type**: principled" in text) is queued
    assert bool(text) is queued


def _billed_client(payload: str, input_tokens: int = 1_000_000) -> MagicMock:
    """A backend whose every call reports *input_tokens* billed input tokens."""
    from types import SimpleNamespace

    response = MagicMock()
    response.content = [MagicMock(text=payload)]
    response.usage = SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=0,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    client = MagicMock()
    client.messages.create.return_value = response
    return client


def _four_identical_pages(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    for name in ("page-a", "page-b", "page-c", "page-d"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_A)
    return root


def _ceiling_config(max_usd: float) -> dict[str, Any]:
    return {
        "librarian": {"wiki_dedupe_min_body_chars": 0},
        "spend": {"max_usd_per_run": max_usd},
    }


_COMPATIBLE = json.dumps({"content_relation": "compatible"})


@pytest.mark.parametrize("shared_usage", [True, False])
def test_the_pair_loop_stops_at_the_spend_ceiling(
    tmp_path: Path, shared_usage: bool
) -> None:
    """athenaeum#4228: six pairs, a ceiling the first call passes."""
    from athenaeum.models import TokenUsage

    root = _four_identical_pages(tmp_path)
    client = _billed_client(_COMPATIBLE)
    stop: dict[str, Any] = {}
    kw: dict[str, Any] = {"usage": TokenUsage()} if shared_usage else {}

    _run_pass(
        root, config=_ceiling_config(0.01), client=client, out_stop=stop, **kw
    )

    assert client.messages.create.call_count == 1
    assert stop["reason"] == "spend-ceiling"
    assert stop["pairs_examined"] == 1
    assert stop["pairs_remaining"] == 5


def test_pairs_left_at_the_spend_ceiling_are_decided_by_a_later_run(
    tmp_path: Path,
) -> None:
    root = _four_identical_pages(tmp_path)
    client = _billed_client(_COMPATIBLE)
    _run_pass(root, config=_ceiling_config(0.01), client=client)

    stop: dict[str, Any] = {}
    _run_pass(root, config=_ceiling_config(1000.0), client=client, out_stop=stop)

    assert client.messages.create.call_count == 6
    assert stop["reason"] == "completed"


def _rewritten_after_a_compatible_pass(tmp_path: Path) -> Path:
    """Six ledgered ``distinct`` pairs, then every page rewritten (athenaeum#4226)."""
    root = _four_identical_pages(tmp_path)
    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1))
    for name in ("page-a", "page-b", "page-c", "page-d"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_B)
    return root


def test_the_pass_compares_a_bounded_number_of_changed_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 2)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    client = _billed_client(_COMPATIBLE, input_tokens=1)

    waiting = []
    calls = []
    for _ in range(3):
        stop: dict[str, Any] = {}
        _run_pass(root, client=client, out_stop=stop)
        waiting.append(stop.get("pairs_waiting", 0))
        calls.append(client.messages.create.call_count)

    assert waiting == [4, 2, 0]
    assert calls == [2, 4, 6]
    _run_pass(root, client=client)
    assert client.messages.create.call_count == 6


def test_new_pairs_are_compared_before_changed_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.models import TokenUsage

    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 2)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    _write_page(root / "wiki", "page-e.md", body=_BODY_B)

    _run_pass(
        root,
        client=_billed_client(_COMPATIBLE, input_tokens=1),
        usage=TokenUsage(),
        max_api_calls=8,
    )

    # A quarter of the calls goes to changed pairs first; the rest to new ones.
    store = _store(root)
    for other in ("a", "b", "c", "d"):
        assert lookup_pair(store, f"page-{other}+page-e") is not None


def _four_coordinated_pages(tmp_path: Path) -> Path:
    """Four pages Gate 1 cannot separate and whose conflicts can be asked about."""
    root = _four_identical_pages(tmp_path)
    coords = "subject: locks\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
    for name in ("page-a", "page-b", "page-c", "page-d"):
        page = root / "wiki" / f"{name}.md"
        page.write_text(
            page.read_text(encoding="utf-8").replace("---\n", f"---\n{coords}", 1),
            encoding="utf-8",
        )
    return root


def test_the_pass_bounds_second_tries_and_counts_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows already unshown must not all queue their questions in one run."""
    monkeypatch.setattr("athenaeum.wiki_dedupe.RETRY_UNSHOWN_PAIRS_PER_PASS", 2)
    root = _four_coordinated_pages(tmp_path)
    misquoted = json.dumps(
        {
            "content_relation": "conflicting",
            "claim_a": "claim of A",
            "claim_b": "claim of B",
            "why_incompatible": "one denies the other",
            "conflicting_passages": ["not on a page", "not on a page either"],
        }
    )
    client = _billed_client(misquoted, input_tokens=1)
    first: dict[str, Any] = {}
    _run_pass(root, client=client, out_stop=first)
    assert client.messages.create.call_count == 6
    # A first try is waiting too, so the run records no unchanged fingerprint.
    assert first["pairs_waiting"] == 6

    stop: dict[str, Any] = {}
    results = _run_pass(root, client=client, out_stop=stop)

    assert client.messages.create.call_count == 8
    assert stop["pairs_waiting"] == 4
    assert len(results) == 2


def test_pairs_set_aside_are_counted_on_every_pass(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _four_coordinated_pages(tmp_path)
    unstated = {"content_relation": "conflicting", "why_incompatible": ""}
    client = _billed_client(json.dumps(unstated), input_tokens=1)
    _run_pass(root, client=client)

    with caplog.at_level("INFO"):
        second: dict[str, Any] = {}
        _run_pass(root, client=client, out_stop=second)
    third: dict[str, Any] = {}
    _run_pass(root, client=client, out_stop=third)

    assert second["pairs_set_aside"] == 6
    assert third["pairs_set_aside"] == 6
    assert client.messages.create.call_count == 12
    assert "dropped=claims-not-stated" in caplog.text


def test_a_rechecked_duplicate_reports_the_verdict_that_was_written(
    tmp_path: Path,
) -> None:
    root = tmp_path / "knowledge"
    coords = "subject: locks\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
    (root / "wiki").mkdir(parents=True)
    for name, body in (
        ("page-a", "- Release a lock.\n- Refresh a lock."),
        ("page-b", "- Refresh a lock.\n- Release a lock."),
    ):
        (root / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: concept\n{coords}---\n\n{body}\n", encoding="utf-8"
        )
    kw: dict[str, Any] = {"config": {"librarian": {"wiki_dedupe_min_body_chars": 0}}}
    _run_pass(root, client=conflict_client(json.dumps({"content_relation": "equivalent"})), **kw)
    (evidence,) = (root / "wiki" / "_fold_evidence").glob("*.md")
    evidence.unlink()

    no_order = {"order_matters": False, "same_thing": False, "other_contradiction": False}
    results = _run_pass(
        root,
        client=conflict_client(json.dumps({"content_relation": "conflicting"} | no_order)),
        **kw,
    )

    assert [(r["verdict"], r["action"]) for r in results] == [("distinct", "conflict-dropped")]


def test_an_order_checks_spend_stops_the_pair_loop(tmp_path: Path) -> None:
    """athenaeum#4228: a pair's extra call counts toward the same check."""
    from types import SimpleNamespace

    root = _four_coordinated_pages(tmp_path)
    one, two = "- Release a lock.\n- Refresh a lock.", "- Refresh a lock.\n- Release a lock."
    for name, body in (("page-a", one), ("page-b", two), ("page-c", one), ("page-d", two)):
        page = root / "wiki" / f"{name}.md"
        page.write_text(
            page.read_text(encoding="utf-8").replace(_BODY_A, body), encoding="utf-8"
        )

    quoting = conflict_client(json.dumps({"content_relation": "conflicting"}))
    no_order = {"order_matters": False, "same_thing": False, "other_contradiction": False}
    ordering = conflict_client(json.dumps(no_order))
    calls: list[int] = []

    def _create(**kwargs: Any) -> Any:
        first = not calls
        calls.append(1)
        answer = (quoting if first else ordering).messages.create(**kwargs)
        answer.usage = SimpleNamespace(
            input_tokens=0 if first else 1_000_000,
            output_tokens=0,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        return answer

    client = MagicMock()
    client.messages.create.side_effect = _create
    stop: dict[str, Any] = {}

    _run_pass(root, config=_ceiling_config(0.01), client=client, out_stop=stop)

    assert client.messages.create.call_count == 2
    assert stop["reason"] == "spend-ceiling"
    assert stop["pairs_examined"] == 1


def _rows(root: Path) -> dict[str, Any]:
    """The live verdict of every pair."""
    from athenaeum.verdicts import iter_live_entries

    return {entry.pair: entry for _, entry in iter_live_entries(_store(root))}


def _date_rows(root: Path, dates: dict[str, str]) -> None:
    """Give the named pairs' ledger rows the dates in *dates*, the rest a later one."""
    for month in (root / "wiki" / "_verdicts").glob("*.jsonl"):
        rows = [json.loads(line) for line in month.read_text("utf-8").splitlines()]
        for row in rows:
            row["at"] = dates.get(row["pair"], "2030-01-01")
        month.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _paid(root: Path, pair: str) -> bool:
    """True once *pair* was compared on the rewritten bodies."""
    from athenaeum.comparator import page_from_path
    from athenaeum.content_hashing import content_hash

    body = content_hash(page_from_path(root / "wiki" / "page-a.md").body)
    return body in _rows(root)[pair].basis.content_hashes


def test_the_oldest_verdict_is_compared_again_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 1)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    # Neither the first nor the last pair by name is the oldest.
    _date_rows(root, {"page-b+page-c": "2020-01-01", "page-a+page-d": "2021-01-01"})
    client = _billed_client(_COMPATIBLE, input_tokens=1)

    _run_pass(root, client=client)
    assert [pair for pair in _rows(root) if _paid(root, pair)] == ["page-b+page-c"]
    _run_pass(root, client=client)
    assert {p for p in _rows(root) if _paid(root, p)} == {"page-b+page-c", "page-a+page-d"}


def test_an_older_row_with_a_later_updated_date_goes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 1)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    _date_rows(root, {"page-a+page-b": "2020-01-01"})
    page = root / "wiki" / "page-d.md"
    page.write_text(
        page.read_text("utf-8").replace("---\n", "---\nupdated: '2030-06-01'\n", 1),
        encoding="utf-8",
    )

    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1))

    assert [p for p in _rows(root) if _paid(root, p)] == ["page-a+page-d"]


def test_changed_pairs_get_a_share_when_new_pairs_take_the_whole_budget(
    tmp_path: Path,
) -> None:
    from athenaeum.models import TokenUsage

    root = _rewritten_after_a_compatible_pass(tmp_path)
    for name in ("page-e", "page-f", "page-g", "page-h"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_B)

    client = _billed_client(_COMPATIBLE, input_tokens=1)
    _run_pass(root, client=client, usage=TokenUsage(), max_api_calls=8)

    # 22 new pairs and 6 changed ones, 8 calls.
    assert client.messages.create.call_count == 8
    assert sum(_paid(root, p) for p in _rows(root) if p[-1] in "bcd") == 2


def test_changed_pairs_get_a_share_of_the_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as real_time
    from types import SimpleNamespace

    root = _rewritten_after_a_compatible_pass(tmp_path)
    for name in ("page-e", "page-f", "page-g", "page-h"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_B)
    clock = [0.0]
    monkeypatch.setattr(
        "athenaeum.wiki_dedupe.time",
        SimpleNamespace(monotonic=lambda: clock[0], time=real_time.time),
    )
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    answer = client.messages.create.return_value

    def _slow(**kwargs: Any) -> Any:
        clock[0] += 10.0
        return answer

    client.messages.create.side_effect = _slow

    _run_pass(root, client=client, deadline=80.0)

    # A quarter of 80 seconds: two calls, before 6 of the 8 go to new pairs.
    assert client.messages.create.call_count == 8
    assert sum(_paid(root, p) for p in _rows(root) if p[-1] in "bcd") == 2


def _failing_first(root: Path, failures: int) -> MagicMock:
    """A backend whose first *failures* answers hold no verdict."""
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    good = client.messages.create.return_value
    bad = MagicMock(content=[MagicMock(text="no json here")], usage=good.usage)
    calls: list[int] = []

    def _create(**kwargs: Any) -> Any:
        calls.append(1)
        return bad if len(calls) <= failures else good

    client.messages.create.side_effect = _create
    return client


def _failures(cache: Path) -> dict[str, Any]:
    record = cache / "failed-comparisons.json"
    return json.loads(record.read_text("utf-8")) if record.exists() else {}


def test_pairs_that_keep_failing_go_behind_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 2)
    monkeypatch.setattr("athenaeum.wiki_dedupe.FAILED_PAIRS_PER_PASS", 1)
    monkeypatch.setattr("athenaeum.wiki_dedupe.RETRY_UNSHOWN_PAIRS_PER_PASS", 0)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    cache = tmp_path / "cache"
    failing = _failing_first(root, failures=1000)

    stop: dict[str, Any] = {}
    _run_pass(root, client=failing, out_stop=stop, cache_dir=cache)
    # Both failures still wait.
    assert stop["pairs_waiting"] == 6
    assert failing.messages.create.call_count == 2
    assert len(_failures(cache)) == 2
    _run_pass(root, client=failing, cache_dir=cache)
    # Two not yet tried, and one of those that failed.
    assert failing.messages.create.call_count == 5

    client = _billed_client(_COMPATIBLE, input_tokens=1)
    _run_pass(root, client=client, cache_dir=cache)

    # The two never tried, then one of those that failed.
    assert client.messages.create.call_count == 3
    assert len(_failures(cache)) == 3
    for _ in range(2):
        _run_pass(root, client=client, cache_dir=cache)
    assert all(_paid(root, p) for p in _rows(root))
    # One record a pair while it fails, and none once it is decided.
    assert _failures(cache) == {}


class _Outage(Exception):
    pass


def _down_client() -> MagicMock:
    client = MagicMock()
    client.messages.create.side_effect = _Outage("provider unreachable")
    return client


def test_a_long_outage_ends_each_pass_early_and_is_made_up_afterwards(
    tmp_path: Path,
) -> None:
    root = _rewritten_after_a_compatible_pass(tmp_path)
    cache = tmp_path / "cache"
    down = _down_client()

    first: dict[str, Any] = {}
    _run_pass(root, client=down, out_stop=first, cache_dir=cache)
    assert first["reason"] == "provider-errors"
    assert down.messages.create.call_count == 5

    # Once every pair left has already failed, the pass is complete: it waits
    # for its interval and does not run again on every tick.
    for _ in range(2):
        stop: dict[str, Any] = {}
        _run_pass(root, client=down, out_stop=stop, cache_dir=cache)
        assert stop["reason"] == "completed"
        assert stop["pairs_waiting"] == 6

    assert len(_failures(cache)) == 6  # one record a pair, not one a failure
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    done: dict[str, Any] = {}
    _run_pass(root, client=client, out_stop=done, cache_dir=cache)

    # All six at once, although only five failed pairs have a queue of their own.
    assert client.messages.create.call_count == 6
    assert done["reason"] == "completed"
    assert "pairs_waiting" not in done
    assert _failures(cache) == {}


def test_failures_all_on_one_page_do_not_end_the_pass(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    for name in "abcdefg":
        _write_page(root / "wiki", f"page-{name}.md", body=_BODY_A)
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    good = client.messages.create.return_value
    calls: list[int] = []

    def _create(**kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) <= 6:  # page-a's six pairs, the first six compared
            raise _Outage("this page is refused")
        return good

    client.messages.create.side_effect = _create
    stop: dict[str, Any] = {}

    _run_pass(root, client=client, out_stop=stop)

    assert stop["reason"] == "completed"
    assert len(calls) == 21


def test_a_failure_on_earlier_bodies_does_not_hold_a_pair_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, cap in (("REOPEN", 1), ("RETRY_UNSHOWN", 0), ("FAILED", 0)):
        monkeypatch.setattr(f"athenaeum.wiki_dedupe.{name}_PAIRS_PER_PASS", cap)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    _date_rows(root, {"page-b+page-c": "2020-01-01"})
    cache = tmp_path / "cache"
    _run_pass(root, client=_failing_first(root, failures=1000), cache_dir=cache)
    assert list(_failures(cache)) == ["page-b+page-c"]
    for name in ("page-a", "page-b", "page-c", "page-d"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_A + " Again.")

    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1), cache_dir=cache)

    # Still the oldest of the untried pairs: its failure was on other bodies.
    assert [p for p in _rows(root) if _paid(root, p)] == ["page-b+page-c"]


def test_the_ledger_is_read_once_a_pass_and_sees_another_appender(
    tmp_path: Path,
) -> None:
    from athenaeum.verdicts import LedgerIndex, lookup_pair

    root = _rewritten_after_a_compatible_pass(tmp_path)
    index = LedgerIndex(_store(root))
    assert index.lookup("page-a+page-b") == lookup_pair(_store(root), "page-a+page-b")
    (month,) = (root / "wiki" / "_verdicts").glob("*.jsonl")
    row = json.loads(month.read_text("utf-8").splitlines()[0])

    with month.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row | {"verdict": "duplicate"}) + "\n")
        handle.write(json.dumps(row | {"pair": "page-x+page-y"})[:20])  # torn
    assert index.lookup(row["pair"]).verdict == "duplicate"
    assert index.lookup("page-x+page-y") is None

    month.write_text(json.dumps(row | {"verdict": "contradiction"}) + "\n", "utf-8")
    assert index.lookup(row["pair"]).verdict == "contradiction"
    assert index.lookup("page-c+page-d") is None


def test_a_pass_does_not_read_the_ledger_for_every_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _rewritten_after_a_compatible_pass(tmp_path)

    def _whole_ledger(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the pair loop parsed the whole ledger")

    monkeypatch.setattr("athenaeum.comparator.lookup_pair", _whole_ledger)
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    _run_pass(root, client=client)

    assert client.messages.create.call_count == 6


def test_reopened_pairs_are_not_counted_as_examined_twice(tmp_path: Path) -> None:
    root = _rewritten_after_a_compatible_pass(tmp_path)
    stop: dict[str, Any] = {}

    results = _run_pass(
        root, client=_billed_client(_COMPATIBLE, input_tokens=1), out_stop=stop
    )

    assert stop["pairs_examined"] == 6
    assert stop["pairs_remaining"] == 0
    assert "pairs_waiting" not in stop
    assert len(results) == 6


def test_a_pair_gate_1_now_settles_takes_no_place_in_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 0)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    page = root / "wiki" / "page-a.md"
    page.write_text(
        page.read_text("utf-8").replace(
            "---\n", "---\nrefines:\n- page-b\n- page-c\n- page-d\n", 1
        ),
        encoding="utf-8",
    )
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    stop: dict[str, Any] = {}

    _run_pass(root, client=client, out_stop=stop)

    assert client.messages.create.call_count == 0
    assert stop["pairs_waiting"] == 3
    rows = _rows(root)
    for other in ("b", "c", "d"):
        assert rows[f"page-a+page-{other}"].basis.comparator_version.startswith("v1.gate1")


def test_the_spend_ceiling_reads_the_unit_of_the_provider_given(
    tmp_path: Path,
) -> None:
    from athenaeum.models import TokenUsage

    root = _four_identical_pages(tmp_path)
    client = _billed_client(_COMPATIBLE)
    stop: dict[str, Any] = {}
    config = {
        "librarian": {"wiki_dedupe_min_body_chars": 0},
        "spend": {"max_tokens_per_run": 10},
    }

    _run_pass(
        root,
        config=config,
        client=client,
        usage=TokenUsage(),
        out_stop=stop,
        provider="claude-cli",
    )

    assert stop["reason"] == "spend-ceiling"
    assert client.messages.create.call_count == 1


def test_second_tries_that_keep_failing_leave_room_for_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.RETRY_UNSHOWN_PAIRS_PER_PASS", 2)
    monkeypatch.setattr("athenaeum.wiki_dedupe.FAILED_PAIRS_PER_PASS", 1)
    root = _four_coordinated_pages(tmp_path)
    misquoted = json.dumps(
        {
            "content_relation": "conflicting",
            "claim_a": "claim of A",
            "claim_b": "claim of B",
            "why_incompatible": "one denies the other",
            "conflicting_passages": ["not on a page", "not on a page either"],
        }
    )
    cache = tmp_path / "cache"
    _run_pass(root, client=_billed_client(misquoted, input_tokens=1), cache_dir=cache)
    stop: dict[str, Any] = {}
    failing = _failing_first(root, failures=1000)
    _run_pass(root, client=failing, out_stop=stop, cache_dir=cache)
    assert stop["pairs_waiting"] == 6

    client = _billed_client(_COMPATIBLE, input_tokens=1)
    _run_pass(root, client=client, out_stop=stop, cache_dir=cache)

    # Two never tried, then the two that failed, in the room the changed queue left.
    assert client.messages.create.call_count == 4
    assert stop["pairs_waiting"] == 2


def test_second_tries_are_taken_before_changed_pairs(tmp_path: Path) -> None:
    """The one call there is goes to the second try."""
    from athenaeum.models import TokenUsage
    from athenaeum.verdicts import iter_live_entries

    root = _four_coordinated_pages(tmp_path)
    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1))
    month = next((root / "wiki" / "_verdicts").glob("*.jsonl"))
    rows = [json.loads(line) for line in month.read_text("utf-8").splitlines()]
    for row in rows:
        if row["pair"] == "page-c+page-d":
            row |= {"verdict": "contradiction", "stale": True, "stale_reason": "conflict-misquoted"}
        else:
            row["basis"]["content_hashes"] = ["earlier-a", "earlier-b"]
    month.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    _run_pass(
        root,
        client=_billed_client(_COMPATIBLE, input_tokens=1),
        usage=TokenUsage(),
        max_api_calls=1,
    )

    entries = [e for _, e in iter_live_entries(_store(root))]
    retried = [e for e in entries if e.pair == "page-c+page-d" and not e.stale]
    assert retried


@pytest.mark.parametrize("stems", [("Acme Page", "Beta Page"), ("acme", "beta")])
def test_an_auto_apply_pair_is_compared_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stems: tuple[str, str]
) -> None:
    """athenaeum#4047: a pair the fold cannot take is queued once and remembered."""
    from athenaeum import comparator
    from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome
    from tests.conftest import init_git_repo

    wiki = tmp_path / "knowledge" / "wiki"
    for stem in stems:
        _write_page(wiki, f"{stem}.md", body="Shared identical body text for this fixture.")
    init_git_repo(wiki)
    calls = [0]

    def compare(*_a, **_kw):
        calls[0] += 1
        return CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})

    monkeypatch.setattr(comparator, "compare_pages", compare)
    config = {"librarian": {"reversible_verdict_auto_apply_enabled": True}}

    for _run in range(4):
        _run_pass(wiki.parent, config=config)

    assert calls[0] == 1
    queued = wiki / "_pending_questions.md"
    if " " in stems[0]:
        assert queued.read_text(encoding="utf-8").count("Acme Page") >= 1
        assert not (wiki / "_pending_merges.md").exists()


def _refusing(*markers: str) -> MagicMock:
    """A backend that refuses every request quoting one of *markers*."""
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    good = client.messages.create.return_value

    def _create(**kwargs: Any) -> Any:
        sent = kwargs["messages"][0]["content"]
        if any(marker in sent for marker in markers):
            raise _Outage("refused")
        return good

    client.messages.create.side_effect = _create
    return client


def _numbered_pages(tmp_path: Path, count: int) -> Path:
    root = tmp_path / "knowledge"
    for n in range(count):
        _write_page(root / "wiki", f"page-{n:02d}.md", body=f"{_BODY_A} Marker-{n:02d}.")
    return root


def test_two_pages_the_provider_refuses_do_not_stop_the_pass_for_good(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 12)
    cache = tmp_path / "cache"
    client = _refusing("Marker-00.", "Marker-01.")
    reasons = []

    for _ in range(12):
        stop: dict[str, Any] = {}
        _run_pass(root, client=client, out_stop=stop, cache_dir=cache)
        reasons.append(stop["reason"])

    # 66 pairs, 21 of them holding a refused page.
    assert len(_rows(root)) == 45
    assert reasons[-1] == "completed"


def test_a_success_clears_the_failure_streak(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 8)
    client = _billed_client(_COMPATIBLE, input_tokens=1)
    good = client.messages.create.return_value
    calls: list[int] = []

    def _create(**kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) % 5:  # four refused, then one answered
            raise _Outage("refused")
        return good

    client.messages.create.side_effect = _create
    stop: dict[str, Any] = {}

    _run_pass(root, client=client, out_stop=stop)

    assert stop["reason"] == "completed"
    assert len(calls) == 28


def test_an_answer_that_never_parses_is_given_up_after_three_tries(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 2)
    cache = tmp_path / "cache"
    client = _billed_client("no json here", input_tokens=1)

    stops = []
    for _ in range(5):
        stop: dict[str, Any] = {}
        _run_pass(root, client=client, out_stop=stop, cache_dir=cache)
        stops.append(stop)

    assert client.messages.create.call_count == 3
    assert [s.get("pairs_given_up", 0) for s in stops] == [0, 0, 1, 1, 1]
    assert "pairs_waiting" not in stops[-1]

    _write_page(root / "wiki", "page-00.md", body=_BODY_B)
    _run_pass(root, client=client, cache_dir=cache)

    assert client.messages.create.call_count == 4


def test_rows_that_cannot_tell_keep_a_fifth_of_the_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("athenaeum.wiki_dedupe.REOPEN_PAIRS_PER_PASS", 5)
    root = _rewritten_after_a_compatible_pass(tmp_path)
    # One row that cannot say whether a body moved, dated before all the others.
    month = next((root / "wiki" / "_verdicts").glob("*.jsonl"))
    rows = [json.loads(line) for line in month.read_text("utf-8").splitlines()]
    for row in rows:
        if row["pair"] == "page-c+page-d":
            row["basis"]["content_hashes"] = ["earlier-a", "earlier-b"]
    month.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    for name in ("page-a", "page-b"):
        page = root / "wiki" / f"{name}.md"
        page.write_text(
            page.read_text("utf-8").replace("---\n", "---\nupdated: '2099-01-01'\n", 1),
            encoding="utf-8",
        )

    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1))

    assert _paid(root, "page-c+page-d")
    assert sum(_paid(root, pair) for pair in _rows(root)) == 5


def test_a_page_is_read_once_and_again_after_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.comparator import page_from_path
    from athenaeum.wiki_dedupe import _PageMemory

    path = tmp_path / "page-a.md"
    _write_page(tmp_path, "page-a.md", body=_BODY_A)
    reads: list[Path] = []

    def _read(found: Path) -> Any:
        reads.append(found)
        return page_from_path(found)

    monkeypatch.setattr("athenaeum.wiki_dedupe.page_from_path", _read)
    memory = _PageMemory()

    assert memory.page(path) is memory.page(path)
    assert len(reads) == 1
    _write_page(tmp_path, "page-a.md", body=_BODY_B + " Changed.")
    assert "Changed." in memory.page(path).body
    assert len(reads) == 2
    path.unlink()
    with pytest.raises(FileNotFoundError):
        memory.page(path)


def test_refused_pages_do_not_stop_the_pass_when_their_rows_are_stale(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 12)
    cache = tmp_path / "cache"
    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1))
    for month in (root / "wiki" / "_verdicts").glob("*.jsonl"):
        rows = [json.loads(line) for line in month.read_text("utf-8").splitlines()]
        for row in rows:
            row |= {"stale": True, "stale_reason": "dimension-activated"}
        month.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    client = _refusing("Marker-00.", "Marker-01.")
    reasons = []

    for _ in range(12):
        stop: dict[str, Any] = {}
        _run_pass(root, client=client, out_stop=stop, cache_dir=cache)
        reasons.append(stop["reason"])

    # 66 pairs, 21 of them holding a refused page.
    assert sum(not row.stale for row in _rows(root).values()) == 45
    assert reasons[-1] == "completed"


def test_undecided_pairs_that_failed_use_the_room_the_other_queues_leave(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 8)
    cache = tmp_path / "cache"
    down = _down_client()
    stop: dict[str, Any] = {}
    for _ in range(8):
        _run_pass(root, client=down, out_stop=stop, cache_dir=cache)
    assert stop["reason"] == "completed"
    assert len(_failures(cache)) == 28

    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1), cache_dir=cache)

    assert len(_rows(root)) == 28


def test_a_folded_page_costs_no_call(tmp_path: Path) -> None:
    root = _numbered_pages(tmp_path, 3)
    stub = root / "wiki" / "page-00.md"
    stub.write_text(
        stub.read_text("utf-8").replace("---\n", "---\nstatus: folded\nfolded_into: page-01\n", 1),
        encoding="utf-8",
    )
    client = _billed_client(_COMPATIBLE, input_tokens=1)

    _run_pass(root, client=client)

    assert client.messages.create.call_count == 1
    assert list(_rows(root)) == ["page-01+page-02"]


def test_a_page_folded_after_discovery_is_not_owed_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import wiki_dedupe

    root = _rewritten_after_a_compatible_pass(tmp_path)
    page = root / "wiki" / "page-a.md"
    cluster = wiki_dedupe.find_wiki_page_clusters

    def fold_after(*args: Any, **kwargs: Any) -> Any:
        found = cluster(*args, **kwargs)
        text = page.read_text("utf-8")
        page.write_text(
            text.replace("---\n", "---\nstatus: folded\nfolded_into: page-b\n", 1), "utf-8"
        )
        return found

    monkeypatch.setattr(wiki_dedupe, "find_wiki_page_clusters", fold_after)
    stop: dict[str, Any] = {}

    _run_pass(root, client=_billed_client(_COMPATIBLE, input_tokens=1), out_stop=stop)

    assert "pairs_waiting" not in stop


def test_failed_pairs_already_taken_leave_less_room_for_undecided_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _rewritten_after_a_compatible_pass(tmp_path)
    cache = tmp_path / "cache"
    down = _down_client()
    for _ in range(3):
        _run_pass(root, client=down, cache_dir=cache)
    for name in ("page-e", "page-f", "page-g", "page-h"):
        _write_page(root / "wiki", f"{name}.md", body=_BODY_B)
    for _ in range(8):
        _run_pass(root, client=down, cache_dir=cache)
    # 6 reopened pairs and 22 undecided ones have failed.
    assert len(_failures(cache)) == 28
    for name, value in (("REOPEN", 8), ("RETRY_UNSHOWN", 0), ("FAILED", 1)):
        monkeypatch.setattr(f"athenaeum.wiki_dedupe.{name}_PAIRS_PER_PASS", value)
    client = _billed_client(_COMPATIBLE, input_tokens=1)

    _run_pass(root, client=client, cache_dir=cache)

    # 6 reopened use 5 of the 8 unused places; the undecided get 1 and the other 3.
    assert client.messages.create.call_count == 10
