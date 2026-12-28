# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the delta-compile primitives (issue athenaeum#370 PR2).

Complements the end-to-end equivalence gate (test_delta_compile_equivalence.py)
with targeted coverage of the building blocks: the fallback triggers (D1 no
report, D3 stale index), the report splice, and run()'s D5 veto of the delta
path under LLM contradiction mode.
"""

from __future__ import annotations

from pathlib import Path

from athenaeum import memory_passes
from athenaeum.clusters import Cluster
from athenaeum.delta import (
    AffectedScope,
    compute_affected_clusters,
    splice_cluster_report,
)


def _write_am(root: Path, scope: str, name: str, body: str) -> Path:
    d = root / "raw" / "auto-memory" / scope
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(f"---\nname: {name[:-3]}\ntype: auto-memory\n---\n{body}\n")
    return p


def _config(root: Path) -> None:
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# splice_cluster_report
# ---------------------------------------------------------------------------


def test_splice_replaces_affected_keeps_rest() -> None:
    prior = [
        {"cluster_id": "a-1", "member_paths": ["alpha/x.md"], "centroid_score": 1.0},
        {"cluster_id": "b-2", "member_paths": ["beta/y.md"], "centroid_score": 0.9},
    ]
    new_partial = [Cluster(cluster_id="a-9", member_paths=["alpha/x.md", "alpha/z.md"])]
    spliced = splice_cluster_report(prior, {"a-1"}, new_partial)
    ids = [c.cluster_id for c in spliced]
    assert ids == ["b-2", "a-9"]  # kept row first, then the re-clustered partial
    assert spliced[0].member_paths == ["beta/y.md"]


def test_splice_kept_row_without_embedder_key_still_deserializes() -> None:
    """Issue athenaeum#1032: a pre-athenaeum#1032 JSONL row has no "embedder" key at all —
    ``splice_cluster_report`` must still reconstruct a ``Cluster`` from it
    (defaulting to ``EMBEDDER_UNKNOWN``) rather than raising a KeyError."""
    from athenaeum.clusters import EMBEDDER_UNKNOWN

    prior = [
        {"cluster_id": "b-2", "member_paths": ["beta/y.md"], "centroid_score": 0.9},
    ]
    spliced = splice_cluster_report(prior, set(), [])
    assert len(spliced) == 1
    assert spliced[0].embedder == EMBEDDER_UNKNOWN


# ---------------------------------------------------------------------------
# compute_affected_clusters fallbacks
# ---------------------------------------------------------------------------


def test_d1_no_prior_report_returns_none(
    tmp_path: Path, content_reader, open_test_store, tmp_path_factory
) -> None:
    root = tmp_path
    _config(root)
    p = _write_am(root, "alpha", "project_x.md", "hello world content")
    from athenaeum.config import resolve_extra_intake_roots
    from athenaeum.librarian import discover_auto_memory_files

    files = discover_auto_memory_files(open_test_store(root), reader=content_reader)
    scope = compute_affected_clusters(
        {p},
        [],  # D1: empty prior report
        files,
        indexed_roots=resolve_extra_intake_roots(root),
        cache_dir=tmp_path_factory.mktemp("cache"),
        threshold=0.55,
        max_affected_clusters=8,
        max_affected_members=200,
    )
    assert scope is None


def test_d3_changed_file_missing_from_index_returns_none(
    tmp_path: Path, content_reader, open_test_store, tmp_path_factory
) -> None:
    """A changed file that HAS a prior cluster but is not in chromadb → D3."""
    root = tmp_path
    _config(root)
    p = _write_am(root, "alpha", "project_x.md", "hello world content")
    from athenaeum.config import resolve_extra_intake_roots
    from athenaeum.librarian import discover_auto_memory_files

    files = discover_auto_memory_files(open_test_store(root), reader=content_reader)
    # Prior report references the file, but NO chromadb index exists at cache_dir
    # → fetch_embeddings returns {} → the changed file is live but not a hit → D3.
    prior = [
        {
            "cluster_id": "alpha-old",
            "member_paths": ["alpha/project_x.md"],
            "centroid_score": 1.0,
        }
    ]
    scope = compute_affected_clusters(
        {p},
        prior,
        files,
        indexed_roots=resolve_extra_intake_roots(root),
        cache_dir=tmp_path_factory.mktemp("cache") / "does-not-exist",
        threshold=0.55,
        max_affected_clusters=8,
        max_affected_members=200,
    )
    assert scope is None


def test_new_file_missing_index_is_ok_not_d3(
    tmp_path: Path, content_reader, open_test_store, tmp_path_factory
) -> None:
    """A brand-new file (no prior cluster) missing from chromadb is NOT D3."""
    root = tmp_path
    _config(root)
    _write_am(root, "alpha", "project_x.md", "hello world content")
    new = _write_am(root, "alpha", "project_new.md", "totally different subject")
    from athenaeum.config import resolve_extra_intake_roots
    from athenaeum.librarian import discover_auto_memory_files

    files = discover_auto_memory_files(open_test_store(root), reader=content_reader)
    prior = [
        {
            "cluster_id": "alpha-old",
            "member_paths": ["alpha/project_x.md"],
            "centroid_score": 1.0,
        }
    ]
    # No index, but the CHANGED file (project_new) has no prior cluster → new_paths,
    # and project_x is unchanged, so no D3. Falls back to hashing-trick vectors.
    scope = compute_affected_clusters(
        {new},
        prior,
        files,
        indexed_roots=resolve_extra_intake_roots(root),
        cache_dir=tmp_path_factory.mktemp("cache") / "none",
        threshold=0.55,
        max_affected_clusters=8,
        max_affected_members=200,
    )
    assert scope is not None
    assert isinstance(scope, AffectedScope)
    assert new in scope.new_paths


# ---------------------------------------------------------------------------
# D5: run's delta veto under LLM contradiction mode
# ---------------------------------------------------------------------------


class _FakeClient:
    # Issue athenaeum#554 (L11): left ad-hoc rather than repointed at
    # tests.conftest.FakeLLMClient — this is a null placeholder (the D5 tests
    # below only check that a "live client" is truthy/non-None; `.messages`
    # is never called), so there is no `messages.create` shape to share.
    pass


def _capture_compile(monkeypatch):
    seen: dict[str, object] = {}

    def fake_cluster(
        files,
        kr,
        *,
        config=None,
        dry_run=False,
        changed_paths=None,
        out_embedder_counts=None,
    ):
        seen["cluster_changed_paths"] = changed_paths
        return None

    def fake_merge(kr, **kwargs):
        seen["only_cluster_ids"] = kwargs.get("only_cluster_ids")
        return []

    monkeypatch.setattr(memory_passes, "_run_cluster_pass", fake_cluster)
    monkeypatch.setattr(memory_passes, "merge_clusters_to_wiki", fake_merge)
    return seen


def test_d5_live_client_delta_eligible_by_default(
    tmp_path: Path, monkeypatch, content_reader, open_test_store
) -> None:
    """Issue athenaeum#463 supersedes the original D5 fallback: a live client is now
    delta-ELIGIBLE by default (``librarian.delta.live_client`` defaults True,
    ``full_compile_due`` defaults False).

    Historical note: prior to athenaeum#463, ANY live client unconditionally forced a
    whole-corpus compile (the original D5 fallback trigger). athenaeum#463 replaces
    that blanket veto with the periodic full-compile cadence backstop
    (``full_compile_due``) — see ``test_d5_live_client_full_compile_due_forces_
    whole_corpus`` below for the case that still forces whole-corpus.
    """
    root = tmp_path
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    p = _write_am(root, "alpha", "project_x.md", "content")
    from athenaeum.librarian import discover_auto_memory_files
    from athenaeum.storage import load_config

    config = load_config(root)
    files = discover_auto_memory_files(open_test_store(root), config=config, reader=content_reader)
    seen: dict[str, object] = {}

    def fake_cluster(
        files,
        kr,
        *,
        config=None,
        dry_run=False,
        changed_paths=None,
        out_embedder_counts=None,
    ):
        seen["cluster_changed_paths"] = changed_paths
        return {"alpha-new"}  # pretend one cluster was affected

    def fake_collision(kr, cfg, ids):
        return False

    def fake_merge(kr, **kwargs):
        seen["only_cluster_ids"] = kwargs.get("only_cluster_ids")
        return []

    monkeypatch.setattr(memory_passes, "_run_cluster_pass", fake_cluster)
    monkeypatch.setattr(memory_passes, "_delta_slug_collision", fake_collision)
    monkeypatch.setattr(memory_passes, "merge_clusters_to_wiki", fake_merge)
    memory_passes.compile_auto_memory(
        files,
        open_test_store(root),
        config=config,
        dry_run=False,
        client=_FakeClient(),
        changed_paths={p},
    )
    # athenaeum#463: the cluster pass DOES receive changed_paths and the merge DOES
    # scope to the affected cluster — the live client no longer vetoes delta.
    assert seen["cluster_changed_paths"] == {p}
    assert seen["only_cluster_ids"] == {"alpha-new"}


def test_d5_live_client_full_compile_due_forces_whole_corpus(
    tmp_path: Path, monkeypatch, content_reader, open_test_store
) -> None:
    """A live client WITH ``full_compile_due=True`` still forces whole-corpus —
    the periodic reconciliation cadence (issue athenaeum#463) is the backstop that
    replaces the old blanket D5 veto.
    """
    root = tmp_path
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    p = _write_am(root, "alpha", "project_x.md", "content")
    from athenaeum.librarian import discover_auto_memory_files
    from athenaeum.storage import load_config

    config = load_config(root)
    files = discover_auto_memory_files(open_test_store(root), config=config, reader=content_reader)
    seen = _capture_compile(monkeypatch)
    memory_passes.compile_auto_memory(
        files,
        open_test_store(root),
        config=config,
        dry_run=False,
        client=_FakeClient(),
        changed_paths={p},
        full_compile_due=True,
    )
    # The cluster pass ran WHOLE-CORPUS (changed_paths not threaded through).
    assert seen["cluster_changed_paths"] is None
    assert seen["only_cluster_ids"] is None


def test_delta_live_client_key_removed_no_longer_forces_whole_corpus(
    tmp_path: Path, monkeypatch, content_reader, open_test_store
) -> None:
    """athenaeum#2461: ``librarian.delta.live_client`` is removed; a stale config
    still setting it to ``false`` must have no effect — the live-client delta
    path stays eligible (mirrors ``test_d5_live_client_delta_eligible_by_default``
    except the config also sets the removed key).
    """
    root = tmp_path
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
        "librarian:\n  delta:\n    live_client: false\n"
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    p = _write_am(root, "alpha", "project_x.md", "content")
    from athenaeum.librarian import discover_auto_memory_files
    from athenaeum.storage import load_config

    config = load_config(root)
    files = discover_auto_memory_files(open_test_store(root), config=config, reader=content_reader)
    seen: dict[str, object] = {}

    def fake_cluster(
        files,
        kr,
        *,
        config=None,
        dry_run=False,
        changed_paths=None,
        out_embedder_counts=None,
    ):
        seen["cluster_changed_paths"] = changed_paths
        return {"alpha-new"}

    def fake_collision(kr, cfg, ids):
        return False

    def fake_merge(kr, **kwargs):
        seen["only_cluster_ids"] = kwargs.get("only_cluster_ids")
        return []

    monkeypatch.setattr(memory_passes, "_run_cluster_pass", fake_cluster)
    monkeypatch.setattr(memory_passes, "_delta_slug_collision", fake_collision)
    monkeypatch.setattr(memory_passes, "merge_clusters_to_wiki", fake_merge)
    memory_passes.compile_auto_memory(
        files,
        open_test_store(root),
        config=config,
        dry_run=False,
        client=_FakeClient(),
        changed_paths={p},
    )
    # The removed key has no effect — delta still engages.
    assert seen["cluster_changed_paths"] == {p}
    assert seen["only_cluster_ids"] == {"alpha-new"}


def test_delta_enabled_key_removed_no_longer_forces_whole_corpus(
    tmp_path: Path, monkeypatch, content_reader, open_test_store
) -> None:
    """athenaeum#2461: ``librarian.delta.enabled`` is removed; a stale config
    still setting it to ``false`` must have no effect on the deterministic
    ``client=None`` path — delta stays engaged (mirrors
    ``test_delta_engages_on_client_none`` except the config also sets the
    removed key).
    """
    root = tmp_path
    (root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
        "librarian:\n  delta:\n    enabled: false\n"
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    p = _write_am(root, "alpha", "project_x.md", "content")
    from athenaeum.librarian import discover_auto_memory_files
    from athenaeum.storage import load_config

    config = load_config(root)
    files = discover_auto_memory_files(open_test_store(root), config=config, reader=content_reader)

    seen: dict[str, object] = {}

    def fake_cluster(
        files,
        kr,
        *,
        config=None,
        dry_run=False,
        changed_paths=None,
        out_embedder_counts=None,
    ):
        seen["cluster_changed_paths"] = changed_paths
        return {"alpha-new"}

    def fake_collision(kr, cfg, ids):
        return False

    def fake_merge(kr, **kwargs):
        seen["only_cluster_ids"] = kwargs.get("only_cluster_ids")
        return []

    monkeypatch.setattr(memory_passes, "_run_cluster_pass", fake_cluster)
    monkeypatch.setattr(memory_passes, "_delta_slug_collision", fake_collision)
    monkeypatch.setattr(memory_passes, "merge_clusters_to_wiki", fake_merge)

    memory_passes.compile_auto_memory(
        files,
        open_test_store(root),
        config=config,
        dry_run=False,
        client=None,
        changed_paths={p},
    )
    # The removed key has no effect — delta still engages.
    assert seen["cluster_changed_paths"] == {p}
    assert seen["only_cluster_ids"] == {"alpha-new"}


def test_delta_engages_on_client_none(
    tmp_path: Path, monkeypatch, content_reader, open_test_store
) -> None:
    """client=None → delta threads changed_paths and scopes the merge."""
    root = tmp_path
    _config(root)
    p = _write_am(root, "alpha", "project_x.md", "content")
    from athenaeum.librarian import discover_auto_memory_files
    from athenaeum.storage import load_config

    config = load_config(root)
    files = discover_auto_memory_files(open_test_store(root), config=config, reader=content_reader)

    seen: dict[str, object] = {}

    def fake_cluster(
        files,
        kr,
        *,
        config=None,
        dry_run=False,
        changed_paths=None,
        out_embedder_counts=None,
    ):
        seen["cluster_changed_paths"] = changed_paths
        return {"alpha-new"}  # pretend one cluster was affected

    def fake_collision(kr, cfg, ids):
        return False

    def fake_merge(kr, **kwargs):
        seen["only_cluster_ids"] = kwargs.get("only_cluster_ids")
        return []

    monkeypatch.setattr(memory_passes, "_run_cluster_pass", fake_cluster)
    monkeypatch.setattr(memory_passes, "_delta_slug_collision", fake_collision)
    monkeypatch.setattr(memory_passes, "merge_clusters_to_wiki", fake_merge)

    memory_passes.compile_auto_memory(
        files,
        open_test_store(root),
        config=config,
        dry_run=False,
        client=None,
        changed_paths={p},
    )
    assert seen["cluster_changed_paths"] == {p}
    assert seen["only_cluster_ids"] == {"alpha-new"}
