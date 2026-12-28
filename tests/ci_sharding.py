"""Deterministic test-suite sharding for CI.

ci.yml's `test` job runs the suite as a matrix of N runner shards, and each
shard runs its slice under pytest-xdist (`--dist loadfile`). This module is
the pure half: given every collected nodeid, it decides which shard owns each
one. tests/conftest.py is the pytest half (the `--ci-shard` option, the
collection filter, and the xdist scheduler, which share `unit_key` below).

Three properties keep this safe, and tests/test_ci_sharding.py pins them:

* **Partition.** Every unit lands in exactly one shard. The `coverage` job in
  ci.yml also checks at runtime that the shards' selected counts sum to the
  collected total, so a dropped test fails the gate instead of passing.
* **Determinism.** Every process computes the same assignment: each xdist
  worker in each shard collects independently. There is no `hash()` (it is
  salted per process) and no reliance on set or dict order. Units are sorted
  with a full tie-break.
* **Unit integrity.** The assignment unit is the same as the xdist scheduling
  unit (`unit_key`), so a module's module-scoped fixtures still build once.

The weights only steer balance, never correctness. A stale weight costs some
wall clock and can never drop or duplicate a test.
"""

from __future__ import annotations

from collections.abc import Iterable

#: Modules whose xdist work unit is split by the FIRST param id of each test
#: (e.g. `[core-...]` / `[medium-...]`). Each one parametrizes an expensive
#: module-scoped fixture by that id, so splitting by it still builds each
#: fixture instance exactly once, just on separate workers or shards.
SPLIT_BY_LEADING_PARAM = frozenset({"tests/evals/test_recall_covers_grep.py"})

#: Measured worker-seconds under 4-way xdist contention on a GitHub-hosted 4-vCPU
#: runner. Each entry is the MEDIAN over ten full 6-shard merge-queue runs of
#: 2026-12-28 (ids 52235441616 to 52267452950), read from the per-worker `-v`
#: timelines: per worker, the gap between consecutive results is attributed to the
#: module of the later result.
#:
#: One unit's cost varies up to threefold between runs of the same code, because runners
#: differ, so two runs that agree within 25% (the earlier rule here) are rare among the
#: heavy units, and leaving those unpriced is worse: a 900 s unit then counts as 5 s. A
#: median over many runs is the replacement. Checked by leaving each run out in turn:
#: the slowest shard's work was 1.16 times the mean shard's on average, against 1.69 with
#: the weights before this.
#:
#: Priced: every unit whose median is 30 s or more. The others weigh
#: DEFAULT_SECONDS_PER_TEST per test, which is their measured average.
#:
#: Two entries are ESTIMATES, marked below: their slowest tests were made faster after
#: those runs, and the saving measured locally was taken off. To refresh: take the
#: medians again from recent runs, all entries at once.
UNIT_WEIGHT_SECONDS: dict[str, float] = {
    "tests/test_4222_batch_request_errors.py": 879.0,
    "tests/test_access_local_drops.py": 584.0,
    "tests/test_4190_name_embedding_cache.py": 479.0,  # estimate
    "tests/test_4375_no_model_reachable.py": 437.0,
    "tests/test_4189_batch_backoff.py": 398.0,
    "tests/test_ingest_tick_scan_resume.py": 249.0,
    "tests/evals/test_north_star_preflight.py": 237.0,
    "tests/test_4282_update_without_uid.py": 193.0,
    "tests/test_access_scan_rows.py": 180.0,
    "tests/test_4188_batch_money_gaps.py": 166.0,
    "tests/test_shell_hooks.py": 162.0,
    "tests/test_owner_memory_bridge_2690.py": 161.0,
    "tests/test_session_end.py": 158.0,
    "tests/test_4192_batch_poll_tick.py": 144.0,
    "tests/test_4188_batch_orphan_spend.py": 143.0,
    "tests/test_uid_lookup_reparse.py": 140.0,
    "tests/test_4303_late_people.py": 132.0,
    "tests/test_batch_mode.py": 131.0,
    "tests/test_budget_deferred.py": 130.0,
    "tests/test_librarian_auto_memory_open_store.py": 123.0,
    "tests/test_sync_integrate.py": 121.0,
    "tests/test_relevance_hint_2654.py": 115.0,
    "tests/test_4307_past_cap.py": 109.0,
    "tests/test_eval_corpus_leakage.py": 109.0,
    "tests/test_librarian_per_file_compile_open_store.py": 109.0,
    "tests/test_raw_root_subfolder.py": 109.0,
    "tests/test_corrections_trust_policy.py": 107.0,
    "tests/test_decision_queue_ledgers_open_store.py": 104.0,
    "tests/test_relevance_classify.py": 103.0,
    "tests/test_batch_deadline_4159.py": 101.0,
    "tests/test_incremental_compile_cost_3399.py": 101.0,
    "tests/test_librarian_quarantine.py": 101.0,
    "tests/test_access_one_decider.py": 99.0,
    "tests/test_claude_code_plugin.py": 96.0,
    "tests/test_4292_long_notes.py": 92.0,
    "tests/test_live_delta_cadence.py": 92.0,
    "tests/test_storage_move_type.py": 90.0,
    "tests/test_sync_filing_checks.py": 89.0,
    "tests/test_3178_raw_screen_hold.py": 88.0,
    "tests/test_index_rebuild_marker.py": 87.0,
    "tests/test_access_arrival.py": 86.0,
    "tests/test_ingest_reindex.py": 86.0,
    "tests/test_ingest_tick_compiles_first.py": 84.0,
    "tests/test_config_reads_use_resolvers.py": 83.0,
    "tests/test_relevance_gate.py": 77.0,
    "tests/test_sync_uid_collision.py": 77.0,
    "tests/test_import_graph_acyclic.py": 75.0,
    "tests/test_librarian_stuck_file_backoff.py": 75.0,
    "tests/test_sync_held_decision.py": 75.0,
    "tests/test_wiki_dedupe.py": 74.0,
    "tests/test_ingest_noop_pass_4164.py": 71.0,
    "tests/storage_wave/test_path_params.py": 70.0,
    "tests/test_env_docs.py": 69.0,
    "tests/test_ingest_policy_4159.py": 67.0,
    "tests/test_librarian_retire_finalize_open_store.py": 66.0,
    "tests/storage/test_dir_view.py": 64.0,
    "tests/storage/test_repository_gate.py": 63.0,
    "tests/test_3223_ingest_raw_targeted.py": 63.0,
    "tests/test_answer_pass_cost.py": 63.0,
    "tests/evals/test_write_path.py": 62.0,
    "tests/test_1322_lane_a_window_composition.py": 59.0,
    "tests/test_page_recompile_undo.py": 59.0,
    "tests/storage/test_registry_complete.py": 58.0,
    "tests/test_unreferenced_definitions.py": 58.0,
    "tests/test_librarian_auto_memory.py": 55.0,
    "tests/test_access_ledger_bounds_4171.py": 54.0,
    "tests/test_retire_contact_cascade_open_store.py": 53.0,
    "tests/test_deploy_guard.py": 52.0,
    "tests/test_llm_surface.py": 50.0,
    "tests/storage_wave/test_storage_boundary.py": 49.0,
    "tests/test_librarian_intake_floor.py": 49.0,
    "tests/test_eval_corpus_generator.py": 48.0,  # estimate
    "tests/test_librarian_corrections_shape_rules_open_store.py": 48.0,
    "tests/test_no_caller_side_routing.py": 48.0,
    "tests/test_refresh_both_indexes.py": 48.0,
    "tests/storage/test_single_write_screen.py": 47.0,
    "tests/storage_wave/test_public_signatures.py": 47.0,
    "tests/test_librarian_run_summary.py": 46.0,
    "tests/test_declared_imports.py": 45.0,
    "tests/test_librarian_corrections.py": 45.0,
    "tests/evals/test_recall_covers_grep.py[medium]": 44.0,
    "tests/test_cmd_attribution.py": 44.0,
    "tests/test_attribution_escalation.py": 43.0,
    "tests/test_list_pending_decisions_vault_gate.py": 41.0,
    "tests/test_sync_integrate_e2e.py": 41.0,
    "tests/storage/test_leases.py": 40.0,
    "tests/test_librarian_deadline.py": 40.0,
    "tests/test_librarian_entity_share.py": 40.0,
    "tests/test_per_type_write_routing.py": 40.0,
    "tests/test_triage_agreement.py": 40.0,
    "tests/test_triage_recommendations.py": 39.0,
    "tests/evals/test_attribution_eval_stub.py": 38.0,
    "tests/storage/test_close_facade.py": 37.0,
    "tests/test_access_identifier_lookups.py": 37.0,
    "tests/test_access_writers.py": 37.0,
    "tests/test_never_ingest.py": 37.0,
    "tests/evals/test_rollout_push_breadcrumb_spike.py": 36.0,
    "tests/test_import_memory_healthy_run_2736.py": 36.0,
    "tests/test_intake_format_version.py": 36.0,
    "tests/test_vector_refresh_failure.py": 36.0,
    "tests/test_2367_claude_cli_first_recall.py": 35.0,
    "tests/test_4298_batch_tier0.py": 35.0,
    "tests/test_merge_keeps_page.py": 35.0,
    "tests/storage/test_single_read_seam.py": 34.0,
    "tests/test_librarian_push.py": 34.0,
    "tests/test_preload_4410.py": 34.0,
    "tests/storage/test_local_face.py": 33.0,
    "tests/storage_wave/test_seam_monkeypatch_lint.py": 33.0,
    "tests/test_3406_triggered_ingest_spend_limit.py": 33.0,
    "tests/test_cmd_pii_restore.py": 33.0,
    "tests/test_intake_scheduling_fairness.py": 33.0,
    "tests/test_sync_lease.py": 33.0,
    "tests/test_storage_migrate_pii.py": 31.0,
    "tests/evals/test_recall_covers_grep.py[core]": 30.0,
    "tests/test_4242_pass_cost.py": 30.0,
}

DEFAULT_SECONDS_PER_TEST = 0.15


def unit_key(nodeid: str) -> str:
    """The indivisible scheduling unit for *nodeid*: its file, or for a
    `SPLIT_BY_LEADING_PARAM` module, its file plus leading param id."""
    scope = nodeid.split("::", 1)[0]
    if scope in SPLIT_BY_LEADING_PARAM and "[" in nodeid:
        leading = nodeid.split("[", 1)[1].split("-", 1)[0].rstrip("]")
        return f"{scope}[{leading}]"
    return scope


def parse_shard(spec: str) -> tuple[int, int]:
    """`"2/3"` -> `(2, 3)`. Raises ValueError on anything malformed, so a bad
    value fails the run loudly instead of silently running all or nothing."""
    index_text, sep, total_text = spec.partition("/")
    if not sep or not index_text.isdigit() or not total_text.isdigit():
        raise ValueError(f"--ci-shard must look like INDEX/TOTAL (e.g. 2/3), got {spec!r}")
    index, total = int(index_text), int(total_text)
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"--ci-shard {spec!r}: need 1 <= INDEX <= TOTAL and TOTAL >= 1")
    return index, total


def assign_units(nodeids: Iterable[str], total: int) -> dict[str, int]:
    """Map each unit of *nodeids* to a 1-based shard index.

    Uses greedy longest-processing-time bin packing: heaviest unit first,
    each onto the currently lightest shard, with ties broken by unit name and
    then by shard index, so the result is a pure function of the input."""
    counts: dict[str, int] = {}
    for nodeid in nodeids:
        key = unit_key(nodeid)
        counts[key] = counts.get(key, 0) + 1
    weighted = sorted(
        (
            (UNIT_WEIGHT_SECONDS.get(key, count * DEFAULT_SECONDS_PER_TEST), key)
            for key, count in counts.items()
        ),
        key=lambda pair: (-pair[0], pair[1]),
    )
    load = [0.0] * total
    owner: dict[str, int] = {}
    for weight, key in weighted:
        lightest = min(range(total), key=lambda i: (load[i], i))
        load[lightest] += weight
        owner[key] = lightest + 1
    return owner
