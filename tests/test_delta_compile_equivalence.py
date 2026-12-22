# SPDX-License-Identifier: Apache-2.0
"""THE merge gate for issue athenaeum#370 PR2 — delta-scoped incremental compile.

Proves that the delta-scoped compile (cluster + merge only the changed files and
their affected clusters) produces BYTE-IDENTICAL output to the whole-corpus
compile, on the deterministic ``client=None`` path. Built on a REAL chromadb
index so ``fetch_embeddings`` runs the production embedding path (real MiniLM
vectors), not the hashing-trick fallback.

For each scenario S ∈ {new-cluster, join-existing, bridge-two, leave-cluster,
cascade-that-trips-fallback}:

- GOLDEN-BASE: write the fixture, build the index, full compile → wiki + report.
- Branch A: from a copy of GOLDEN-BASE, apply S, reindex, WHOLE-CORPUS compile.
- Branch B: from a copy of GOLDEN-BASE, apply S, reindex, DELTA compile.

Assertions:
- Branch A wiki bytes == Branch B wiki bytes (every ``auto-*.md``, incl. orphans).
- Cluster membership per stabilized ``cluster_id`` equal between A and B.
- UNTOUCHED entries in Branch B are byte- AND mtime-identical to GOLDEN-BASE
  (proving the delta path did not rewrite them).
- The cascade scenario logs a D2 blow-up WARNING and its delta output equals the
  whole-corpus output (a correct full fallback).

The embedding thresholds are deterministic for a fixed MiniLM model (the fixture
cosines were probed: near-dups ~0.99, cross-topic <0.25, the bridge ~0.60 to
both bridged clusters). ``pytest.importorskip("chromadb")`` skips when the
``[vector]`` extra is absent (repo convention).
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from athenaeum.clusters import DEFAULT_CLUSTER_THRESHOLD
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.delta import compute_affected_clusters
from athenaeum.librarian import _compile_auto_memory, discover_auto_memory_files
from athenaeum.merge import read_cluster_rows, resolve_cluster_output_path
from athenaeum.storage import load_config
from tests.store_support import scratch_store

# ---------------------------------------------------------------------------
# Fixture corpus: 12 files / 4 scope dirs → 5 clusters (alpha×4, beta×3,
# gamma×3, plus two singletons in the `misc` scope). Probed cosines: within a
# cluster ~0.99; every cross-cluster pair < 0.25.
# ---------------------------------------------------------------------------

# Bodies are wrapped with implicit string concatenation (NOT reflowed) so the
# exact text — and therefore the probed MiniLM cosines — stays byte-identical.
_A = (
    "Voltaire the autonomous inbox EA labels the inbox, drafts replies, "
    "and surfaces low-confidence items as pending decisions during email triage."
)
_B = (
    "The postgres pgvector migration runbook covers ivfflat and hnsw index rebuilds, "
    "dimension changes, and reindex ordering for the vector store."
)

BASE_FILES: dict[str, dict[str, str]] = {
    "alpha": {
        "project_voltaire_triage_a.md": _A,
        "project_voltaire_triage_b.md": (
            "Voltaire the autonomous inbox EA labels the inbox, drafts replies, "
            "and surfaces low-confidence email items as pending triage decisions "
            "each session."
        ),
        "project_voltaire_triage_c.md": (
            "Voltaire the autonomous inbox executive assistant labels the inbox, "
            "drafts replies, and surfaces low-confidence items as pending "
            "decisions in email triage."
        ),
        "feedback_voltaire_triage_d.md": (
            "During email triage Voltaire the autonomous inbox EA labels the inbox "
            "and drafts replies, surfacing low confidence items as pending decisions."
        ),
    },
    "beta": {
        "project_pgvector_migrate_a.md": _B,
        "project_pgvector_migrate_b.md": (
            "The postgres pgvector migration runbook covers hnsw and ivfflat index "
            "rebuilds, dimension changes, and reindex ordering for the vector store "
            "column."
        ),
        "reference_pgvector_migrate_c.md": (
            "Postgres pgvector migration runbook: ivfflat and hnsw index rebuilds, "
            "dimension changes, and reindex ordering for the vector store table."
        ),
    },
    "gamma": {
        "reference_docker_orphan_a.md": (
            "Force-quitting Docker Desktop kills only the GUI while "
            "com.docker.backend keeps running and holds every socket, blocking the "
            "next launch."
        ),
        "reference_docker_orphan_b.md": (
            "Force quitting Docker Desktop kills only the GUI but com.docker.backend "
            "keeps running and holds each socket, blocking the next Docker launch."
        ),
        "reference_docker_orphan_c.md": (
            "When you force-quit Docker Desktop it kills only the GUI; "
            "com.docker.backend keeps running and holds every socket and blocks the "
            "next launch."
        ),
    },
    "misc": {
        "reference_linkedin_export.md": (
            "The LinkedIn data export lives under the Desktop WIP folder for the "
            "given year and contains the connections CSV and company follows."
        ),
        "reference_apollo_yaml.md": (
            "The apollo enricher script splices two-space tag entries into "
            "zero-space blocks, breaking yaml safe_load on thousands of wiki files."
        ),
    },
}

# Distinct-topic bodies used by scenarios.
_NEW_TOPIC = (
    "Kubernetes horizontal pod autoscaler tuning for burst traffic with custom "
    "metrics and cooldown windows on the staging cluster."
)
# Bridge body: 2×alpha + 2×beta text → probed ~0.60 to alpha, ~0.68 to beta
# (both above the 0.55 threshold), so it single-links alpha and beta.
_BRIDGE = f"{_A} {_A} {_B} {_B}"


def _write_config(root: Path, extra: str = "") -> None:
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n" + extra,
        encoding="utf-8",
    )


def _write_am_file(root: Path, scope: str, name: str, body: str) -> Path:
    d = root / "raw" / "auto-memory" / scope
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(
        f"---\nname: {name[:-3]}\ntype: auto-memory\n---\n{body}\n", encoding="utf-8"
    )
    return path


def _write_base(root: Path) -> None:
    for scope, files in BASE_FILES.items():
        for name, body in files.items():
            _write_am_file(root, scope, name, body)
    _write_config(root)
    (root / "wiki").mkdir(parents=True, exist_ok=True)


def _cache_of(root: Path) -> Path:
    """The vector cache of *root*: beside it, never inside it.

    A machine-local cache may not live inside a store location
    (``storage.local._refuse_in_store``). The compile now opens the knowledge root's
    store to write the cluster report (athenaeum#3863), which declares the root a store
    location for the rest of the process, so a cache inside the root would be refused
    from then on, as it is in every real run.
    """
    return root.parent / f"{root.name}-cache"


def _build_index(root: Path) -> Path:
    from athenaeum.search import VectorBackend

    cache = _cache_of(root)
    cache.mkdir(parents=True, exist_ok=True)
    with scratch_store(root) as store:
        VectorBackend().build_index(
            store, cache, indexed_roots=[root / "raw" / "auto-memory"]
        )
    return cache


def _compile(root: Path, *, changed: set[Path] | None, monkeypatch, content_reader) -> None:
    """Drive the exact auto-memory compile run() uses, on the client=None path.

    ``changed=None`` → whole-corpus; a set → delta (run's own D5/F6 gates apply
    inside ``_compile_auto_memory``).
    """
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(_cache_of(root)))
    config = load_config(root)
    with scratch_store(root) as store:
        files = discover_auto_memory_files(store, config=config, reader=content_reader)
        _compile_auto_memory(
            files,
            store,
            config=config,
            dry_run=False,
            client=None,
            changed_paths=changed,
        )


def _read_wiki(root: Path) -> dict[str, bytes]:
    wiki = root / "wiki"
    return {p.name: p.read_bytes() for p in sorted(wiki.glob("auto-*.md"))}


def _wiki_mtimes(root: Path) -> dict[str, int]:
    wiki = root / "wiki"
    return {p.name: p.stat().st_mtime_ns for p in sorted(wiki.glob("auto-*.md"))}


def _cluster_membership(root: Path) -> dict[str, list[str]]:
    with scratch_store(root) as store:
        path = resolve_cluster_output_path(store, config=load_config(root))
    return {
        str(r.get("cluster_id", "")): sorted(str(m) for m in r.get("member_paths", []))
        for r in read_cluster_rows(path)
    }


@pytest.fixture
def golden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader) -> Path:
    """Build the base corpus + index and produce the whole-corpus GOLDEN-BASE."""
    pytest.importorskip("chromadb")
    root = tmp_path / "golden"
    _write_base(root)
    _build_index(root)
    _compile(root, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)
    return root


def _make_branch(golden_root: Path, dest: Path) -> Path:
    """Copy GOLDEN-BASE (raw + wiki + report, and its cache) into a fresh branch dir.

    ``copytree`` preserves mtimes (copy2), so an unaffected wiki file that the
    delta path does not rewrite keeps GOLDEN-BASE's mtime — the load-bearing
    signal for the "not rewritten" assertion.
    """
    shutil.copytree(golden_root, dest)
    shutil.copytree(_cache_of(golden_root), _cache_of(dest))
    return dest


def _reindex(root: Path) -> None:
    from athenaeum.search import VectorBackend

    # Incremental (athenaeum#348): re-embeds only the added/changed/removed file(s).
    with scratch_store(root) as store:
        VectorBackend().build_index(
            store, _cache_of(root), indexed_roots=[root / "raw" / "auto-memory"]
        )


# ---------------------------------------------------------------------------
# Scenario mutators: each applies S to a branch's raw + returns changed abspaths.
# ---------------------------------------------------------------------------


def _s_new_cluster(root: Path) -> set[Path]:
    return {_write_am_file(root, "misc", "reference_k8s_hpa.md", _NEW_TOPIC)}


def _s_join_existing(root: Path) -> set[Path]:
    # Near-dup of the alpha cluster → joins it (alpha grows 4 → 5).
    body = (
        "Voltaire the autonomous inbox EA labels the inbox and drafts replies, "
        "surfacing low confidence items as pending decisions during email triage "
        "sessions."
    )
    return {_write_am_file(root, "alpha", "project_voltaire_triage_e.md", body)}


def _s_bridge_two(root: Path) -> set[Path]:
    # Single-links alpha and beta into one cluster (alpha4 + beta3 + bridge = 8).
    return {_write_am_file(root, "alpha", "project_bridge_ab.md", _BRIDGE)}


def _s_leave_cluster(root: Path) -> set[Path]:
    # Rewrite an alpha member's body to a near-dup of the gamma (docker) topic:
    # it LEAVES alpha (4 → 3) and joins gamma (3 → 4). Both clusters keep their
    # existing topic slugs (alpha still "triage/voltaire", gamma still
    # "docker/orphan"), so there is no run-global slug collision — this exercises
    # the clean delta path (member leaves a cluster) end-to-end.
    body = BASE_FILES["gamma"]["reference_docker_orphan_a.md"]
    path = root / "raw" / "auto-memory" / "alpha" / "project_voltaire_triage_c.md"
    path.write_text(
        f"---\nname: project_voltaire_triage_c\ntype: auto-memory\n---\n{body}\n",
        encoding="utf-8",
    )
    return {path}


SCENARIOS = {
    "new-cluster": _s_new_cluster,
    "join-existing": _s_join_existing,
    "bridge-two": _s_bridge_two,
    "leave-cluster": _s_leave_cluster,
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_delta_equals_full(
    golden: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    content_reader,
) -> None:
    mutate = SCENARIOS[scenario]
    golden_wiki = _read_wiki(golden)
    golden_mtimes = _wiki_mtimes(golden)

    # Branch A — whole-corpus compile including S.
    branch_a = _make_branch(golden, tmp_path / f"{scenario}-A")
    mutate(branch_a)
    _reindex(branch_a)
    _compile(branch_a, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)

    # Branch B — delta compile with the same S.
    branch_b = _make_branch(golden, tmp_path / f"{scenario}-B")
    changed = mutate(branch_b)
    _reindex(branch_b)
    _compile(branch_b, changed=changed, monkeypatch=monkeypatch, content_reader=content_reader)

    wiki_a = _read_wiki(branch_a)
    wiki_b = _read_wiki(branch_b)

    # (1) Full == delta, byte-for-byte, over the entire wiki (orphans included).
    assert wiki_a == wiki_b, (
        f"[{scenario}] delta wiki diverged from full wiki: "
        f"A-only={set(wiki_a) - set(wiki_b)}, B-only={set(wiki_b) - set(wiki_a)}"
    )

    # (2) Cluster membership per stabilized cluster_id is identical.
    assert _cluster_membership(branch_a) == _cluster_membership(
        branch_b
    ), f"[{scenario}] spliced delta report diverged from full report"

    # (3) Untouched entries in Branch B are byte + mtime identical to GOLDEN
    #     (proof the delta path did not rewrite them). "Affected" = any entry
    #     the whole-corpus compile changed vs GOLDEN, plus any new entry.
    affected = {
        name
        for name in set(golden_wiki) | set(wiki_a)
        if golden_wiki.get(name) != wiki_a.get(name)
    }
    assert affected, f"[{scenario}] expected at least one affected entry"
    b_mtimes = _wiki_mtimes(branch_b)
    for name, gbytes in golden_wiki.items():
        if name in affected:
            continue
        assert wiki_b[name] == gbytes, f"[{scenario}] untouched {name} bytes changed"
        assert (
            b_mtimes[name] == golden_mtimes[name]
        ), f"[{scenario}] untouched {name} was rewritten (mtime changed) by delta"


def test_cascade_trips_fallback(
    golden: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    content_reader,
) -> None:
    """A change whose closure exceeds the caps trips D2 → correct full fallback."""
    # Branch A — whole-corpus compile including the bridge (affects 2 clusters).
    branch_a = _make_branch(golden, tmp_path / "cascade-A")
    _s_bridge_two(branch_a)
    _reindex(branch_a)
    _compile(branch_a, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)

    # Branch B — delta requested but with a max_affected_clusters cap of 1: the
    # bridge pulls in alpha AND beta (2 clusters) → D2 blow-up → full fallback.
    branch_b = _make_branch(golden, tmp_path / "cascade-B")
    _write_config(
        branch_b,
        extra="librarian:\n  delta:\n    max_affected_clusters: 1\n",
    )
    changed = _s_bridge_two(branch_b)
    _reindex(branch_b)
    with caplog.at_level(logging.WARNING, logger="athenaeum.delta"):
        _compile(branch_b, changed=changed, monkeypatch=monkeypatch, content_reader=content_reader)

    # A D2 blow-up WARNING was logged, and the fallback output equals the full
    # whole-corpus output.
    assert any(
        "blow-up (D2)" in rec.getMessage() for rec in caplog.records
    ), "expected a D2 blow-up WARNING"
    assert _read_wiki(branch_a) == _read_wiki(branch_b)
    assert _cluster_membership(branch_a) == _cluster_membership(branch_b)


def test_no_changed_paths_is_byte_identical_to_full(
    golden: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content_reader,
) -> None:
    """A recompile with ``changed_paths=None`` reproduces GOLDEN byte-for-byte.

    Guards the invariant that the new params default to whole-corpus behaviour:
    a re-run over the unchanged corpus rewrites every entry to identical bytes
    (the content-addressed cluster_id is stable), so nothing drifts.
    """
    golden_wiki = _read_wiki(golden)
    rerun = _make_branch(golden, tmp_path / "rerun")
    _compile(rerun, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)
    assert _read_wiki(rerun) == golden_wiki


# ---------------------------------------------------------------------------
# Chain topology: A–B–C where B is the SOLE bridge linking A and C (probed
# cosines: A~B=0.60, B~C=0.66, A~C=-0.06). Under single-linkage this would be
# ONE cluster; under complete-linkage (athenaeum#681) it is NOT — greedy
# complete linkage merges the strongest pair B~C=0.66 into a {B,C} clique and
# leaves A a singleton (A~C=-0.06 forbids the clique from spanning all three).
# Changing B to drop the B~C link and strengthen A~B must repartition the
# affected closure: B leaves {B,C} to join A, and C splits into its own
# singleton — and the delta path must reproduce that whole repartition exactly
# like a full run, INCLUDING pulling A into the pool via B's new similarity
# even though A was not in B's prior clique.
#
# THE FILENAME IS PART OF THE VECTOR (athenaeum#1603, re-tuned in
# athenaeum#1649). ``VectorBackend._add_records`` used to embed a page's raw
# bytes — frontmatter first, body after. Since athenaeum#1603 it strips the
# frontmatter and LEADS with the page's ``name`` instead, so a page's title now
# carries real weight in every cosine this fixture is tuned on. That silently
# re-partitioned the chain: with B named ``project_inbox_triage_bridge`` the
# shared ``inbox``/``triage`` title tokens pushed A~B from 0.59 to 0.72 and
# dropped B~C to 0.51 (below the 0.55 threshold), so the golden run produced
# {A,B}, {C} instead of {A}, {B,C}. The bridge is therefore named for BOTH
# topics it bridges, and its body is re-weighted 3×A + 2×B, which restores
# B~C as the strongest pair while keeping A~B above threshold. Re-probe these
# three cosines (``_assert_chain_cosines`` below does it at run time) before
# touching either the names or the bodies.
# ---------------------------------------------------------------------------

# B mixes both topics (== the bridge recipe) so it links A (voltaire) and C
# (pgvector); A and C do not link each other. Kept verbatim for stable cosines.
# Filenames are chosen so the post-split clusters derive DISTINCT topic slugs
# ({A,B} → "triage-bridge-inbox", {C} → "pgvector-store"), exercising the clean
# delta path rather than the F6 slug-collision fallback (covered separately).
_CHAIN_A_NAME = "project_inbox_triage_a"
_CHAIN_B_NAME = "project_triage_pgvector_bridge"
_CHAIN_C_NAME = "reference_pgvector_store"
_CHAIN_B = f"{_A} {_A} {_A} {_B} {_B}"
_CHAIN_DOCK = BASE_FILES["gamma"]["reference_docker_orphan_a.md"]


def _write_chain_base(root: Path, b_body: str) -> None:
    _write_am_file(root, "chain", f"{_CHAIN_A_NAME}.md", _A)
    _write_am_file(root, "chain", f"{_CHAIN_B_NAME}.md", b_body)
    _write_am_file(root, "chain", f"{_CHAIN_C_NAME}.md", _B)
    # An unrelated singleton, to prove delta leaves untouched entries alone.
    _write_am_file(root, "misc", "reference_docker_note.md", _CHAIN_DOCK)
    _write_config(root)
    (root / "wiki").mkdir(parents=True, exist_ok=True)


def _break_bridge(root: Path) -> set[Path]:
    """Rewrite B to a pure-A near-dup so it no longer links C (B~C falls below).

    Probed after the rewrite: A~B=0.94, B~C=0.06 — A~B becomes the strongest
    pair in the corpus and B~C drops far below the 0.55 threshold.
    """
    p = root / "raw" / "auto-memory" / "chain" / f"{_CHAIN_B_NAME}.md"
    p.write_text(
        f"---\nname: {_CHAIN_B_NAME}\ntype: auto-memory\n---\n{_A}\n",
        encoding="utf-8",
    )
    return {p}


def _chain_cosines(root: Path) -> dict[str, float]:
    """Pairwise cosines of the three chain pages, READ BACK from the index.

    Reads the vectors the clustering path actually consumed
    (``VectorBackend.fetch_embeddings`` — a pure read, it never re-embeds)
    rather than re-deriving them, so the numbers in the section comment above
    are checked against the production embedding text, whatever that text
    currently is. Ids are the recall-index form ``{extra_root.name}/{relpath}``
    that ``clusters._indexed_id_for`` reconstructs.
    """
    from athenaeum.search import VectorBackend

    ids = {
        "A": f"auto-memory/chain/{_CHAIN_A_NAME}.md",
        "B": f"auto-memory/chain/{_CHAIN_B_NAME}.md",
        "C": f"auto-memory/chain/{_CHAIN_C_NAME}.md",
    }
    vecs = VectorBackend().fetch_embeddings(ids.values(), _cache_of(root))
    missing = [k for k, i in ids.items() if i not in vecs]
    assert not missing, f"chain pages missing from the vector index: {missing}"

    def cos(x: str, y: str) -> float:
        u, v = vecs[ids[x]], vecs[ids[y]]
        nu = sum(a * a for a in u) ** 0.5 or 1.0
        nv = sum(b * b for b in v) ** 0.5 or 1.0
        return sum(a * b for a, b in zip(u, v)) / (nu * nv)

    return {"A~B": cos("A", "B"), "B~C": cos("B", "C"), "A~C": cos("A", "C")}


def _assert_chain_cosines(root: Path) -> None:
    """Pin the chain's similarity SHAPE, so a vector change names itself.

    athenaeum#1649: when athenaeum#1603 changed which text
    ``VectorBackend._add_records`` embeds, this fixture's cosines moved and the
    only symptom was an opaque clique-membership mismatch three asserts later.
    Checking the shape here turns that into a message naming the pair that
    moved. Bands, not point values — the exact cosines are model-specific and
    are recorded in the section comment above.
    """
    cos = _chain_cosines(root)
    tau = DEFAULT_CLUSTER_THRESHOLD
    shape = ", ".join(f"{k}={v:+.4f}" for k, v in cos.items())
    assert cos["B~C"] >= tau, f"B~C must link (>= {tau}); measured {shape}"
    assert cos["A~B"] >= tau, f"A~B must link (>= {tau}); measured {shape}"
    assert cos["B~C"] > cos["A~B"], f"B~C must be the strongest pair; got {shape}"
    assert cos["A~C"] < tau, f"A~C must NOT link (< {tau}); measured {shape}"


@pytest.mark.embedding
def test_chain_transitive_repartition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
) -> None:
    """A complete-linkage chain A–B–C repartitions correctly when the sole
    bridge B changes: B's prior clique {B,C} is pooled, A is pulled into the
    closure via B's new similarity, and the pool re-clusters so B joins A and C
    (unchanged, no longer linked by B) splits into its own singleton — matching
    a full run byte-for-byte.
    """
    pytest.importorskip("chromadb")

    golden = tmp_path / "chain-golden"
    _write_chain_base(golden, _CHAIN_B)
    _build_index(golden)
    # Read the vectors BEFORE the compile: it opens a store on ``golden`` (the content
    # reader's facade, athenaeum#3486), and this fixture keeps its cache inside that
    # root, which a store refuses to share with a machine-local kind. A real cache
    # never lives inside the store.
    _assert_chain_cosines(golden)
    _compile(golden, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)

    # Sanity: under complete-linkage (athenaeum#681) the chain is NOT one cluster — the
    # strongest pair (B~C=0.66) forms a {B,C} clique and A is a singleton
    # (A~C=-0.06 forbids a clique spanning all three), plus the docker singleton.
    # Check the similarity shape the cliques below are derived from FIRST, so a
    # change in what gets embedded reports itself as a moved cosine rather than
    # as an unexplained membership diff (athenaeum#1649). Checked above, before the
    # compile.
    gmem = _cluster_membership(golden)
    gmem_sorted = sorted(sorted(m) for m in gmem.values())
    assert gmem_sorted == [
        ["chain/project_inbox_triage_a.md"],
        [f"chain/{_CHAIN_B_NAME}.md", f"chain/{_CHAIN_C_NAME}.md"],
        ["misc/reference_docker_note.md"],
    ], f"expected complete-linkage cliques {{A}}, {{B,C}}, {{docker}}, got {gmem_sorted}"
    golden_wiki = _read_wiki(golden)
    golden_mtimes = _wiki_mtimes(golden)

    # (a) Pin the closure: compute_affected_clusters must pool the ENTIRE prior
    #     cluster {A,B,C} even though changed B no longer links C.
    probe = _make_branch(golden, tmp_path / "chain-probe")
    changed = _break_bridge(probe)
    _reindex(probe)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(_cache_of(probe)))
    config = load_config(probe)
    with scratch_store(probe) as probe_store:
        files = discover_auto_memory_files(probe_store, config=config, reader=content_reader)
        prior_rows = read_cluster_rows(
            resolve_cluster_output_path(probe_store, config=config)
        )
    scope = compute_affected_clusters(
        changed,
        prior_rows,
        files,
        indexed_roots=resolve_extra_intake_roots(probe),
        cache_dir=_cache_of(probe),
        threshold=DEFAULT_CLUSTER_THRESHOLD,
        max_affected_clusters=8,
        max_affected_members=200,
    )
    assert scope is not None
    assert sorted(p.name for p in (f.path for f in scope.pool)) == sorted(
        [
            f"{_CHAIN_A_NAME}.md",
            f"{_CHAIN_B_NAME}.md",
            f"{_CHAIN_C_NAME}.md",
        ]
    )

    # (b) Full == delta, byte-for-byte + membership, and C split into a singleton.
    branch_a = _make_branch(golden, tmp_path / "chain-A")
    _break_bridge(branch_a)
    _reindex(branch_a)
    _compile(branch_a, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)

    branch_b = _make_branch(golden, tmp_path / "chain-B")
    changed_b = _break_bridge(branch_b)
    _reindex(branch_b)
    _compile(branch_b, changed=changed_b, monkeypatch=monkeypatch, content_reader=content_reader)

    wiki_a = _read_wiki(branch_a)
    wiki_b = _read_wiki(branch_b)
    assert wiki_a == wiki_b
    assert _cluster_membership(branch_a) == _cluster_membership(branch_b)
    # C really was repartitioned out into its own cluster.
    assert any(
        m == [f"chain/{_CHAIN_C_NAME}.md"]
        for m in _cluster_membership(branch_b).values()
    ), "C should split into its own singleton cluster after the bridge breaks"

    # The unrelated docker singleton is untouched (byte + mtime) by the delta.
    affected = {
        name
        for name in set(golden_wiki) | set(wiki_a)
        if golden_wiki.get(name) != wiki_a.get(name)
    }
    b_mtimes = _wiki_mtimes(branch_b)
    for name, gbytes in golden_wiki.items():
        if name in affected:
            continue
        assert wiki_b[name] == gbytes
        assert (
            b_mtimes[name] == golden_mtimes[name]
        ), f"untouched {name} was rewritten by delta"


def test_f6_slug_collision_falls_back(
    golden: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    content_reader,
) -> None:
    """An affected entry's base slug colliding with another corpus entry trips
    the F6 guard → full whole-corpus fallback (WARNING logged; delta == full).

    Rewriting alpha's ``project_voltaire_triage_c`` body to a distinct topic
    makes it LEAVE the alpha cluster as a singleton — but it keeps its
    voltaire/triage filename, so its derived base slug still equals the shrunken
    alpha cluster's slug. ``_delta_slug_collision`` detects that and forces a
    full compile (the subset merge could otherwise pick a divergent suffix).
    """

    def mutate(root: Path) -> set[Path]:
        p = root / "raw" / "auto-memory" / "alpha" / "project_voltaire_triage_c.md"
        p.write_text(
            "---\nname: project_voltaire_triage_c\ntype: auto-memory\n---\n"
            f"{_NEW_TOPIC}\n",
            encoding="utf-8",
        )
        return {p}

    branch_a = _make_branch(golden, tmp_path / "f6-A")
    mutate(branch_a)
    _reindex(branch_a)
    _compile(branch_a, changed=None, monkeypatch=monkeypatch, content_reader=content_reader)

    branch_b = _make_branch(golden, tmp_path / "f6-B")
    changed = mutate(branch_b)
    _reindex(branch_b)
    with caplog.at_level(logging.WARNING, logger="athenaeum"):
        _compile(branch_b, changed=changed, monkeypatch=monkeypatch, content_reader=content_reader)

    assert any(
        "collides run-globally (F6)" in rec.getMessage() for rec in caplog.records
    ), "expected an F6 slug-collision WARNING"
    assert _read_wiki(branch_a) == _read_wiki(branch_b)
    assert _cluster_membership(branch_a) == _cluster_membership(branch_b)
