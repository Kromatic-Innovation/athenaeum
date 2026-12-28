# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3863: the librarian's proposal and signal-mining phase writers run under an open store.

One test per entry point of group G16, each driving the REAL phase function inside
``record_unbound_writes``: ``_run_auto_apply_proposals_phase`` (both of its drafters),
``_run_signal_mining_phase``, ``_run_rule_proposal_phase``,
``_run_tier_movement_proposals_phase`` and ``_write_cluster_report_and_prune``. Each
asserts the write happened and that no write site of the group's modules took the
unbound branch.
"""

from __future__ import annotations

import gc
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from athenaeum.auto_apply_proposals import read_auto_apply_proposals_ledger
from athenaeum.clusters import Cluster
from athenaeum.dimension_proposals import read_dimension_proposals_ledger
from athenaeum.librarian import (
    _run_auto_apply_proposals_phase,
    _run_rule_proposal_phase,
    _run_signal_mining_phase,
    _run_tier_movement_proposals_phase,
)
from athenaeum.memory_passes import _write_cluster_report_and_prune
from athenaeum.storage import facade as facade_mod
from athenaeum.tier_movement_proposals import read_tier_movement_proposals_ledger
from tests import unbound_writes
from tests.store_support import run_roots, scratch_store, unopened_store
from tests.test_librarian_run_phases import _rule_proposal_ctx, _rule_proposals_config
from tests.test_rule_proposals import _fake_client
from tests.test_sibling_proposal_rail_phases import (
    _make_ctx as _sibling_ctx,
)
from tests.test_sibling_proposal_rail_phases import (
    _master_config,
    _patch_usage_report,
    _seed_attribution_disagreement,
    _seed_resolver_outcomes,
    _usage,
)
from tests.test_signal_mining_phase import (
    _make_ctx as _signal_ctx,
)
from tests.test_signal_mining_phase import (
    _seed_underdetermined,
    _signal_mining_config,
)
from tests.unbound_writes import record_unbound_writes

_GROUP = (
    "auto_apply_proposals.py",
    "clusters.py",
    "dimension_proposals.py",
    "rule_proposals.py",
    "tier_movement_proposals.py",
)


@pytest.fixture(autouse=True)
def _watch_append(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorder watches put/delete/erase; this group also appends."""
    monkeypatch.setattr(unbound_writes, "WRITE_OPS", unbound_writes.WRITE_OPS | {"append"})


def _assert_bound(writes: Any) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def _settle(root: Path) -> None:
    """Drop the stores that set-up code opened, and prove none is left on *root*.

    A live store on the root would make the entry point look bound without it opening
    one, so the entry point must be the only thing that does.
    """
    facade_mod._RETAINED.clear()
    gc.collect()
    live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
    assert not live, f"set-up left {len(live)} live store(s) on {root}"


def test_auto_apply_phase_appends_its_widen_proposals_bound(tmp_path: Path) -> None:
    wiki_root = tmp_path / "knowledge" / "wiki"
    ctx = _sibling_ctx(
        tmp_path, wiki_root=wiki_root, config=_master_config(enabled=True, dry_run=False)
    )
    with scratch_store(wiki_root.parent) as seed_store:
        _seed_resolver_outcomes(seed_store)
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_auto_apply_proposals_phase(ctx)
    assert ctx.auto_apply_proposals_summary["proposed"] >= 1
    with scratch_store(wiki_root.parent) as wiki_store:
        assert read_auto_apply_proposals_ledger(wiki_store)  # _append_jsonl_line: append
    _assert_bound(writes)


def test_auto_apply_phase_appends_its_attribution_proposals_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_sibling_proposal_rail_phases import _patch_calibration_record

    wiki_root = tmp_path / "knowledge" / "wiki"
    question_class = "held-elsewhere"
    _patch_calibration_record(monkeypatch, question_class=question_class, threshold=0.9)
    config = {
        "librarian": {
            "signal_mining": {"enabled": True, "dry_run": False},
            "auto_apply_proposals": {"enabled": True},
        }
    }
    with scratch_store(wiki_root.parent) as seed_store:
        _seed_attribution_disagreement(
            seed_store,
            question_class=question_class,
            overturned=0,
            confirmed=10,
        )
    ctx = _sibling_ctx(tmp_path, wiki_root=wiki_root, config=config)
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_auto_apply_proposals_phase(ctx)
    assert ctx.attribution_threshold_proposals_summary["proposed"] == 1
    with scratch_store(wiki_root.parent) as wiki_store:
        assert read_auto_apply_proposals_ledger(wiki_store)  # _append_jsonl_line: append
    _assert_bound(writes)


def test_signal_mining_phase_appends_its_dimension_proposals_bound(tmp_path: Path) -> None:
    wiki_root = tmp_path / "knowledge" / "wiki"
    ctx = _signal_ctx(
        tmp_path,
        knowledge_root=tmp_path / "knowledge",
        config=_signal_mining_config(enabled=True, dry_run=False),
    )
    _seed_underdetermined(ctx.wiki_root, id_a="a1", id_b="b1", missing=["jurisdiction"])
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_signal_mining_phase(ctx)
    assert ctx.signal_mining_summary["proposed"] == 1
    with scratch_store(wiki_root.parent) as wiki_store:
        assert len(read_dimension_proposals_ledger(wiki_store)) == 1  # _append_jsonl_line: append
    _assert_bound(writes)


def test_rule_proposal_phase_appends_its_proposal_bound(tmp_path: Path) -> None:
    config = _rule_proposals_config(enabled=True, threshold=3)
    ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
    # The helper seeds ``tmp_path/wiki`` and ``tmp_path/raw``; a real run's roots sit under
    # the knowledge root, so make ``tmp_path`` that root.
    ctx.knowledge_root = tmp_path
    ctx.knowledge_res = ctx.wiki_res = ctx.raw_res = None
    _settle(tmp_path)
    # athenaeum#3919: the store run() is handed, over the new root; one no lookup finds, so
    # the phase still opens the first live store itself.
    run_roots(ctx, store=unopened_store(tmp_path))
    with (
        record_unbound_writes() as writes,
        patch("athenaeum.librarian.build_llm_client", return_value=_fake_client()),
    ):
        _run_rule_proposal_phase(ctx)
    assert ctx.rule_proposals_summary is not None
    assert ctx.rule_proposals_summary["proposed"] == 1
    assert (ctx.wiki_root / "_rule_proposals.jsonl").is_file()  # _append_jsonl_line: append
    _assert_bound(writes)


def test_tier_movement_phase_appends_its_proposal_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_usage_report(monkeypatch, {"low-value": _usage()})
    ctx = _sibling_ctx(
        tmp_path,
        config=_master_config(
            enabled=True,
            dry_run=False,
            extra={
                "tier_movement_proposals_enabled": True,
                "tier_movement_pushed_min": 5,
                "tier_movement_referenced_max": 0,
            },
        ),
    )
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_tier_movement_proposals_phase(ctx)
    assert ctx.tier_movement_proposals_summary["proposed"] == 1
    assert (ctx.wiki_root / "_tier_movement_report.json").is_file()  # files.put
    _assert_bound(writes)


def test_auto_apply_phase_withdraws_bound_with_the_drafter_off(tmp_path: Path) -> None:
    ctx = _sibling_ctx(tmp_path, config=_master_config(enabled=False))
    ledger = ctx.wiki_root / "_auto_apply_proposals.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"kind": "proposal", "id": "old-1", "action": "keep_a"}\n', "utf-8")
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_auto_apply_proposals_phase(ctx)
    with scratch_store(ctx.wiki_root.parent) as wiki_store:
        assert [r["kind"] for r in read_auto_apply_proposals_ledger(wiki_store)] == [
            "proposal",
            "withdraw",
        ]
    _assert_bound(writes)


def test_tier_movement_phase_withdraws_bound_with_the_drafter_off(tmp_path: Path) -> None:
    ctx = _sibling_ctx(tmp_path, config=_master_config(enabled=False))
    ledger = ctx.wiki_root / "_tier_movement_proposals.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"kind": "proposal", "id": "old-1"}\n', encoding="utf-8")
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _run_tier_movement_proposals_phase(ctx)
    with scratch_store(ctx.wiki_root.parent) as wiki_store:
        assert [r["kind"] for r in read_tier_movement_proposals_ledger(wiki_store)] == [
            "proposal",
            "withdraw",
        ]
    _assert_bound(writes)


def test_cluster_report_write_and_prune_are_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ATHENAEUM_ROTATION_RETENTION", raising=False)
    knowledge = tmp_path / "knowledge"
    out = knowledge / "raw" / "_librarian-clusters.jsonl"
    out.parent.mkdir(parents=True)
    old = [out.parent / f"_librarian-clusters-2026010{i}T000000Z.jsonl" for i in (1, 2)]
    for p in old:
        p.write_text("{}\n", encoding="utf-8")
    clusters = [
        Cluster(
            cluster_id="scope-0000",
            member_paths=["a/x.md", "a/y.md"],
            centroid_score=0.82,
            rationale="cosine >= 0.60",
        )
    ]
    config = {"librarian": {"rotation_retention": 1}}
    _settle(tmp_path)
    with record_unbound_writes() as writes:
        _write_cluster_report_and_prune(clusters, out, unopened_store(knowledge), config)
    assert out.is_file()  # write_cluster_report: put
    assert not any(p.exists() for p in old)  # prune_cluster_rotations: delete
    _assert_bound(writes)
