# Unbound directory-view writes, grouped by entry point (2026-12-11)

This is the inventory athenaeum#3846 asked for, step 1 of athenaeum#3646: every
production write that goes through a directory view no open store owns, with
the entry point that reaches it, grouped so that one lane can move each group
under an open store in one session. It changes no write behaviour.

Measured at `origin/develop` `2d5ac2cb` on Python 3.13.18.

## Summary

- **178 write sites** (one row per module, function and operation) in 94
  modules. 131 were seen writing through an unbound view while the full test
  suite ran; 47 were found only by reading the code.
- **19 groups**, each filed as a child issue of athenaeum#3646 and wired as a
  native `blocked_by` edge on it (athenaeum#3848 to athenaeum#3866). None is
  labelled `ready`.
- **Operator decision needed:** G01, G11, G17, G18, G19 (yes), and G05, G06, G12 (possibly: the
  backfill batch limit and the retire cascade could not be pinned to one group
  without building the migration; each issue says what to check first). These
  are the behaviour changes athenaeum#3646 lists as product calls.
- **Touch files that open PR athenaeum#3843 changes** (`mcp_server.py` or an
  adapter): G08, G09, G11, G14, G15. Every other group can open its store in its own `_cmd_*`
  handler or librarian pass without touching `cli.py`, `mcp_server.py`, an
  adapter or `storage/facade.py`.

## How it was collected

### Observation

Every view write resolves its owner in `DirView._access`
(`src/athenaeum/storage/wiki_dir.py`). The unbound case is the `if not
primary:` return, which hands back a plain disk engine and no facade. A
temporary recorder (source in the appendix; it is not committed as code)
wrapped `DirView._access` and kept every call whose operation was `put`,
`delete` or `erase` and whose result had no owning facade. For each one it
kept the stack frames under `src/athenaeum/` outside `storage/wiki_dir.py`,
the public `wiki_dir` function the write came through (`put`, `append`,
`move`, `delete`, `ensure_dir`, `remove_empty_dir`, `redact_file`,
`erase_file`) and up to five test ids.

It was installed by an import hook, so it also patched each pytest-xdist
worker and any subprocess that inherited `PYTHONPATH`. It ran over the full
suite with the repository's default selection:

```
pytest -p unbound_recorder tests/ -n 3 --dist loadfile
```

Result: 26568 passed, 2 failed, 188 skipped, 15 xfailed, 1 xpassed. Both
failures are bound to the lane environment and unrelated to storage
(`tests/test_cli.py::TestServe::test_serve_reads_vector_backend_from_config`
reads a mounted corpus instead of its fixture;
`tests/test_shell_hooks.py::TestRebuildIndex::test_builds_fts5_index_into_cache`
needs a `sqlite3` binary). The recorder kept 599 distinct stacks. Eight of them
had no production frame: tests calling `write_file` or a view directly. Those
are test code and are not rows.

The **write site** of a stack is its innermost frame outside
`storage/wiki_dir.py`. A row is one `(module, function, operation)`; a `move`
counts once although it writes and deletes. `Lines` are the lines in that
function where the write was seen or found.

### Entry points

- When a recorded stack passes through a `_cmd_*.py` handler, the entry point
  is that CLI command. When it passes through `librarian.py`, it is the
  outermost librarian function below `run` (the pass or phase). Rows found
  this way say `observed` in the last column.
- Otherwise the test called the module directly, and the entry points come
  from a static reverse call graph: every function's calls, matched by name to
  definitions in modules the caller imports, walked up from the outermost
  production frame of each recorded stack until a `_cmd_*.py`, `mcp_server.py`,
  `librarian.py` or hook or adapter frame. These rows say `observed (entry by
  call graph)`. Name matching over-approximates, so a helper with a common name
  can show more entry points than it really has.
- No MCP tool appeared on any recorded stack: the suite drives the MCP tools'
  helpers directly. Every MCP entry point in this document comes from the call
  graph.

### Static reading

An AST scan of `src/athenaeum/` (outside `storage/wiki_dir.py`) for calls to
`write_file`, `append_file`, `remove_file`, `redact_file`, `erase_file`, and
for `put`, `append`, `move`, `delete`, `ensure_dir` and `remove_empty_dir` on
a `files`, `pages` or `schema` attribute or a view, found 192 call lines.
126 are inside a function the recorder saw. 15 are false positives (a list
named `pages` or `files`, or a store facade's own `pages`). The other 51 lines
are the 47 rows marked `static only`.

A static-only row was not seen writing unbound. Either every test that
reaches it opens a store first, or no test reaches it. Its child issue says to
confirm it before migrating.

The grep in athenaeum#3846 (`dir_view(`, `wiki_view(`, `write_file(`,
`append_file(`, `remove_file(`, `redact_file(`, `erase_file(`) finds 366 lines
outside `storage/wiki_dir.py`, reads included; this inventory replaces it.

### Limits

- A subprocess started with an explicit environment that drops `PYTHONPATH`
  is not recorded. Only one CLI subprocess run was.
- A row reached from several entry points is in one group only, the one whose
  migration should change its helper to take a bound view. Callers in other
  groups keep passing an unbound view until their own group lands, so the
  shared-helper groups (G08, G09, G11, G18) are best built early.
- "Tests expected to change" lists the tests the recorder saw reaching each
  row (at most five per stack), so it is a lower bound.

## Groups and child issues

### G01: CLI `import-memory`

- **Child issue:** athenaeum#3848, "Storage (G01): run the CLI import-memory writers under an open store"
- **Entry point:** CLI: `_cmd_import_memory.py`
- **Rows:** 1
- **Modules:** `_cmd_import_memory.py`
- **Tests expected to change (at least):** `tests/test_cmd_import_memory.py`
- **Operator decision needed:** Yes: refusing or adopting a store changes a write into a symlinked auto-memory scope (`test_cmd_import_memory.py`).
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G02: Small CLI commands: authority, axiom, calibration, owner, relate, decompose-page, drops, pii-restore, correct-notes

- **Child issue:** athenaeum#3849, "Storage (G02): run the small CLI command writers (authority, axiom, calibration, owner, relate, decompose-page, drops, pii-restore, correct-notes) under an open store"
- **Entry point:** CLI: one `_cmd_*.py` handler each
- **Rows:** 12
- **Modules:** `_cmd_authority.py`, `axiom_governance.py`, `calibration.py`, `drops.py`, `note_corrections.py`, `owner_page.py`, `page_decompose.py`, `page_relations.py`, `pii_restore.py`
- **Tests expected to change (at least):** `tests/test_authority_manifest.py`, `tests/test_axiom_governance.py`, `tests/test_calibration.py`, `tests/test_calibration_cli.py`, `tests/test_calibration_default_acceptance_source.py`, `tests/test_cmd_pii_restore.py`, `tests/test_cmd_relate.py`, `tests/test_decision_answers.py`, `tests/test_decisions_migration.py`, `tests/test_merge_reasoning_wiring.py`, `tests/test_name_structure_rejoin_bound.py`, `tests/test_owner_page_end_to_end.py` and 4 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G03: Small CLI commands: index registry, test-mcp, recompile, recover-parked, quarantine

- **Child issue:** athenaeum#3850, "Storage (G03): run the small CLI command writers (index registry, test-mcp, recompile, recover-parked, quarantine) under an open store"
- **Entry point:** CLI: one `_cmd_*.py` handler each
- **Rows:** 12
- **Modules:** `_cmd_index.py`, `_cmd_query.py`, `page_recompile_generic.py`, `page_recompile_plan.py`, `parked_recovery.py`, `quarantine.py`, `tiers.py`
- **Tests expected to change (at least):** `tests/storage/test_files_layout.py`, `tests/storage_wave/test_wb09_retire_erasure_acceptance.py`, `tests/test_answers.py`, `tests/test_auto_apply.py`, `tests/test_auto_supersession_wiring.py`, `tests/test_c4_capability_register.py`, `tests/test_cli.py`, `tests/test_comparator_phase2_integration.py`, `tests/test_coordinate_answer_loop.py`, `tests/test_create_name_gate_1173.py`, `tests/test_decision_answers.py`, `tests/test_decision_answers_immediate_apply_2531.py` and 23 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G04: CLI measurement and reporting: measure, push-metrics, subject-population

- **Child issue:** athenaeum#3851, "Storage (G04): run the measure, push-metrics and subject-population CLI writers under an open store"
- **Entry point:** CLI: `_cmd_measure.py`, `_cmd_push_metrics.py`, `_cmd_subject_population.py`
- **Rows:** 7
- **Modules:** `measurement_docs.py`, `shadow_parity.py`, `subject_population.py`
- **Tests expected to change (at least):** `tests/test_backlog_price_sheet.py`, `tests/test_measure_cli.py`, `tests/test_measurement_docs.py`, `tests/test_ordinary_night_table.py`, `tests/test_push_metrics.py`, `tests/test_push_metrics_cli.py`, `tests/test_shadow_linkage.py`, `tests/test_shadow_parity.py`, `tests/test_subject_population.py`
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G05: CLI `repair` family

- **Child issue:** athenaeum#3852, "Storage (G05): run the repair CLI writers under an open store"
- **Entry point:** CLI: `_cmd_repair.py`
- **Rows:** 10
- **Modules:** `contact_record_fold.py`, `contact_record_repair.py`, `fold_target_repair.py`, `pii.py`, `repair.py`, `tombstone_repair.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb11_fold_repair_acceptance.py`, `tests/test_authorized_reader_facts.py`, `tests/test_backfill_sources.py`, `tests/test_bounce_identifier_resolution.py`, `tests/test_bounce_join_public_api.py`, `tests/test_contact_classification.py`, `tests/test_contact_index_cache.py`, `tests/test_contact_value_placement.py`, `tests/test_correspondent_contact_record.py`, `tests/test_pii_off_corpus.py`, `tests/test_repair.py`, `tests/test_tombstone_status_pairs_3541.py` and 3 more
- **Operator decision needed:** Possibly: the backfill batch limit named in athenaeum#3646 may sit here (`repair.process` is reached by `tests/test_backfill_sources.py`); unconfirmed, check before building.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G06: CLI storage, schema and fold migrations and the backfills

- **Child issue:** athenaeum#3853, "Storage (G06): run the storage, schema and fold migration and backfill CLI writers under an open store"
- **Entry point:** CLI: `_cmd_storage.py`, `_cmd_merges.py`, `_cmd_schema.py`, `_cmd_fold_migrate.py`, `_cmd_memory_class.py`, `_cmd_description.py`
- **Rows:** 13
- **Modules:** `_cmd_storage.py`, `fold_migrate.py`, `memory_class_backfill.py`, `page_description.py`, `pending_merges.py`, `pending_merges_pii.py`, `schema_migrate.py`, `storage/undo.py`, `storage_migrate.py`
- **Tests expected to change (at least):** `tests/test_memory_class_backfill.py`, `tests/test_page_description.py`, `tests/test_schema_migrate.py`, `tests/test_storage_migrate_pii.py`
- **Operator decision needed:** Possibly: the backfill batch limit named in athenaeum#3646 may sit here (`memory_class_backfill`, `page_description` backfill); unconfirmed, check before building.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G07: CLI decisions, merges and pending answer paths

- **Child issue:** athenaeum#3854, "Storage (G07): run the decisions, merges and pending CLI answer-path writers under an open store"
- **Entry point:** CLI: `_cmd_decisions.py`, `_cmd_merges.py`, `_cmd_pending.py`
- **Rows:** 10
- **Modules:** `answers.py`, `decision_answers.py`, `retraction_cascade.py`, `supersession.py`, `unfold.py`, `verdicts.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb11_fold_repair_acceptance.py`, `tests/test_answers.py`, `tests/test_auto_supersession_wiring.py`, `tests/test_classification_failed_reingest_2705.py`, `tests/test_cli.py`, `tests/test_comparator_phase2_integration.py`, `tests/test_coordinate_answer_loop.py`, `tests/test_decision_answer_record_2530.py`, `tests/test_decision_answers.py`, `tests/test_decision_answers_immediate_apply_2531.py`, `tests/test_decision_answers_pending_visibility.py`, `tests/test_decision_budget.py` and 13 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G08: Shared decision-queue ledgers

- **Child issue:** athenaeum#3855, "Storage (G08): run the shared decision-queue ledger writers under an open store"
- **Entry point:** Shared helpers reached from CLI `decisions`/`pending`/`curate`/`lifecycle`/`doctor`/`triage` and the MCP `resolve_*` / `review_audit_item` tools
- **Rows:** 12
- **Modules:** `answers.py`, `decision_budget.py`, `decision_presentations.py`, `decisions.py`, `entity_rename.py`, `fingerprint.py`, `pending_merges.py`, `provenance.py`, `resolution_claims.py`, `verdicts.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb10_merge_dedupe_acceptance.py`, `tests/test_answers.py`, `tests/test_classification_failed_reingest_2705.py`, `tests/test_cli.py`, `tests/test_comparator.py`, `tests/test_contact_record_fold.py`, `tests/test_contradiction_writeback_2519.py`, `tests/test_convergence.py`, `tests/test_corpus_pii_lint.py`, `tests/test_correct_authorship_gate.py`, `tests/test_decision_answers.py`, `tests/test_decision_answers_immediate_apply_2531.py` and 38 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** Yes: entry points in `mcp_server.py` (`_is_uncompiled_display_prefix`, `_resolve_hit_path`, `list_pending_decisions`, `resolve_merge`, `resolve_question`, `review_audit_item`) and an adapter. Build after athenaeum#3843 merges.

### G09: Shared resolution enactment (resolutions, rule and relevance-policy edits, page recompile apply and undo)

- **Child issue:** athenaeum#3856, "Storage (G09): run the shared resolution-enactment writers (resolutions, rule and relevance-policy edits, page recompile apply/undo) under an open store"
- **Entry point:** Shared helpers reached from CLI `decisions`/`pending`/`recompile` and the MCP `resolve_*` / `review_audit_item` / `set_capture_rule` tools
- **Rows:** 14
- **Modules:** `page_recompile_apply.py`, `page_recompile_undo.py`, `relevance_policy_edit.py`, `resolutions.py`, `rule_proposals.py`, `store_links.py`
- **Tests expected to change (at least):** `tests/test_answers.py`, `tests/test_auto_apply_human_verdict.py`, `tests/test_auto_apply_threshold.py`, `tests/test_conflict_resolution.py`, `tests/test_correct_authorship_gate.py`, `tests/test_enact_keep_deprecate.py`, `tests/test_enact_resolution.py`, `tests/test_page_recompile_apply.py`, `tests/test_resolutions.py`, `tests/test_rule_proposals.py`
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** Yes: entry points in `mcp_server.py` (`_audit_relevance_override`, `resolve_merge`, `resolve_question`, `review_audit_item`, `set_capture_rule`). Build after athenaeum#3843 merges.

### G10: Dedupe and supersession enactment

- **Child issue:** athenaeum#3857, "Storage (G10): run the dedupe and supersession enactment writers under an open store"
- **Entry point:** CLI `_cmd_curate.py` and librarian `_run_wiki_dedup_phase`
- **Rows:** 8
- **Modules:** `dedupe.py`, `reasoning_tiers.py`, `supersession.py`, `verdict_effects.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb10_merge_dedupe_acceptance.py`, `tests/test_auto_apply.py`, `tests/test_auto_supersession_wiring.py`, `tests/test_calibration_cli.py`, `tests/test_comparator_phase2_integration.py`, `tests/test_conflict_resolution.py`, `tests/test_dedupe.py`, `tests/test_merge_reasoning_wiring.py`, `tests/test_reasoning_tiers.py`, `tests/test_supersession.py`, `tests/test_t2_reasoning_tier.py`, `tests/test_tombstone_status_pairs_3541.py` and 2 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G11: Retire and contact-record cascade

- **Child issue:** athenaeum#3858, "Storage (G11): run the retire and contact-record cascade writers under an open store"
- **Entry point:** CLI `_cmd_retire.py`, `_cmd_attribution.py`, and shared PII helpers reached from many commands
- **Rows:** 11
- **Modules:** `contact_index_cache.py`, `contact_record_fold.py`, `erasure.py`, `pii.py`, `pii_attribution.py`, `retire_targets.py`, `retire_tombstone.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb11_fold_repair_acceptance.py`, `tests/test_attribution_escalation.py`, `tests/test_contact_index_cache.py`, `tests/test_contact_record_fold.py`, `tests/test_corrections.py`, `tests/test_decisions_cli.py`, `tests/test_erasure.py`, `tests/test_erasure_key_source.py`, `tests/test_page_size_gate.py`, `tests/test_pii_attribution.py`, `tests/test_pii_off_corpus.py`, `tests/test_retire_tombstone_3560.py` and 4 more
- **Operator decision needed:** Yes: the retire contacts cascade named in athenaeum#3646 lives here.
- **Touches files in athenaeum#3843:** Yes: entry points in `mcp_server.py` (`resolve_merge`, `resolve_question`, `review_audit_item`). Build after athenaeum#3843 merges.

### G12: Librarian retire pass, finalize and run-level files

- **Child issue:** athenaeum#3859, "Storage (G12): run the librarian retire pass, finalize and run-level file writers under an open store"
- **Entry point:** Librarian: `_run_retire`, `_run_finalize_phase`, `_run_audit_nightly_drain_phase`, `_write_stuck_ledger`, `_write_quarantine_candidates`, `_write_deferred_manifest`, `rebuild_index`
- **Rows:** 14
- **Modules:** `audit.py`, `librarian.py`, `retire.py`, `stuck_ledger.py`, `verdicts.py`
- **Tests expected to change (at least):** `tests/storage/test_files_layout.py`, `tests/storage/test_intake_roots_retire_extra.py`, `tests/storage_wave/test_wb09_retire_erasure_acceptance.py`, `tests/test_3407_spend_limit_reporting.py`, `tests/test_audit.py`, `tests/test_audit_1667.py`, `tests/test_audit_queue.py`, `tests/test_librarian.py`, `tests/test_librarian_audit_nightly_drain_phase.py`, `tests/test_librarian_auto_memory.py`, `tests/test_librarian_quarantine.py`, `tests/test_librarian_stuck_files.py` and 7 more
- **Operator decision needed:** Possibly: the retire pass is where the retire contacts cascade shifted in the reverted prototype (`tests/storage_wave/test_wb09_retire_erasure_acceptance.py`); confirm before building.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G13: Librarian per-file compile and entity tier

- **Child issue:** athenaeum#3860, "Storage (G13): run the librarian per-file compile and entity-tier writers under an open store"
- **Entry point:** Librarian: `process_one`, `_run_entity_tier_phase`, `_run_pending_batch_collect_phase`, `_apply_tier3_results`
- **Rows:** 11
- **Modules:** `batch.py`, `field_constraints.py`, `intake.py`, `librarian.py`, `rules.py`, `schema_amendment_proposals.py`, `structured_upsert.py`, `wiki_write_guard.py`
- **Tests expected to change (at least):** `tests/test_create_name_gate_1173.py`, `tests/test_field_constraints.py`, `tests/test_page_size_gate.py`, `tests/test_schema_amendment_proposals.py`
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G14: Librarian auto-memory compile, merge and stamping

- **Child issue:** athenaeum#3861, "Storage (G14): run the librarian auto-memory compile, merge and stamping writers under an open store"
- **Entry point:** Librarian: `_run_auto_memory_phase`, `_run_merge_only_phase`, `_bridge_owner_memories`, stamping passes; CLI `_cmd_index.py`; MCP `remember_write`
- **Rows:** 9
- **Modules:** `claim_kind.py`, `decay_bucket.py`, `intake.py`, `merge.py`, `owner_memory_bridge.py`, `raw_screening.py`, `sensitivity_routing.py`
- **Tests expected to change (at least):** `tests/test_3175_intake_screen.py`, `tests/test_3178_raw_screen_hold.py`, `tests/test_claim_kind.py`, `tests/test_compile_as_of.py`, `tests/test_decay_bucket_classify.py`, `tests/test_merge_write_routing.py`, `tests/test_native_memory_source_recovery.py`, `tests/test_owner_memory_bridge_2690.py`, `tests/test_sensitive_flag_rename.py`, `tests/test_sensitivity_value_routing.py`, `tests/test_storage_multi_target.py`, `tests/test_vault_read_grant.py` and 1 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** Yes: entry points in `mcp_server.py` (`remember_write`). Build after athenaeum#3843 merges.

### G15: Librarian corrections and shape-rule phases

- **Child issue:** athenaeum#3862, "Storage (G15): run the librarian corrections and shape-rule phase writers under an open store"
- **Entry point:** Librarian: `_run_correction_phase`, `_run_shape_rule_phase`
- **Rows:** 11
- **Modules:** `compiled_exempt.py`, `corrections.py`, `rules.py`
- **Tests expected to change (at least):** `tests/test_corrections.py`, `tests/test_corrections_opaque_refs.py`, `tests/test_intake_audit.py`, `tests/test_librarian_run_phases.py`, `tests/test_rules_dispositions.py`, `tests/test_rules_preserve.py`
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** Yes: entry points in `mcp_server.py` (`raise_decision`, `resolve_merge`, `resolve_question`, `review_audit_item`). Build after athenaeum#3843 merges.

### G16: Librarian proposal and signal-mining phases

- **Child issue:** athenaeum#3863, "Storage (G16): run the librarian proposal and signal-mining phase writers under an open store"
- **Entry point:** Librarian: `_run_auto_apply_proposals_phase`, `_run_signal_mining_phase`, `_run_rule_proposal_phase`, `_run_tier_movement_proposals_phase`, cluster report
- **Rows:** 6
- **Modules:** `auto_apply_proposals.py`, `clusters.py`, `dimension_proposals.py`, `rule_proposals.py`, `tier_movement_proposals.py`
- **Tests expected to change (at least):** `tests/storage_wave/test_wb10_merge_dedupe_acceptance.py`, `tests/test_auto_apply_proposals.py`, `tests/test_decision_answers.py`, `tests/test_dimension_proposals.py`, `tests/test_librarian_clusters.py`, `tests/test_librarian_run_phases.py`, `tests/test_resolution_claims.py`, `tests/test_rule_proposals.py`, `tests/test_sibling_proposal_rail_phases.py`, `tests/test_signal_mining.py`, `tests/test_signal_mining_phase.py`, `tests/test_status.py` and 2 more
- **Operator decision needed:** No.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G17: Sync, push and receipts

- **Child issue:** athenaeum#3864, "Storage (G17): run the sync, push and receipts writers under an open store"
- **Entry point:** Librarian pull/push (`_maybe_pull_before_run`, `_maybe_push_after_run`), `_run_store_intake_phase`, nightly anchor; CLI `_cmd_receipts.py`
- **Rows:** 8
- **Modules:** `decay_sweep.py`, `store_decisions.py`, `store_reviews.py`, `sync_integrate.py`, `transcript_receipts.py`, `witness_anchor.py`
- **Tests expected to change (at least):** `tests/test_receipt_anchoring.py`, `tests/test_receipt_sealers.py`, `tests/test_store_decisions.py`, `tests/test_store_intake_dispatch.py`, `tests/test_store_reviews.py`, `tests/test_sync_filing_checks.py`, `tests/test_sync_held_decision.py`, `tests/test_sync_integrate_e2e.py`, `tests/test_transcript_receipts.py`, `tests/test_witness_readout.py`
- **Operator decision needed:** Yes: a sync-integration write into a store that does not grant compile is refused (`test_sync_held_decision.py`).
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G18: Legacy spend reservation and reconcile ledger migration

- **Child issue:** athenaeum#3865, "Storage (G18): run the legacy spend reservation and reconcile ledger migration writers under an open store"
- **Entry point:** Shared: `spend.reservation_ledger_path` / `batch_state.reconcile_ledger_path`, reached from most commands that spend
- **Rows:** 2
- **Modules:** `spend.py`
- **Tests expected to change (at least):** `tests/test_batch_state.py`, `tests/test_spend.py`
- **Operator decision needed:** Yes: the legacy reservation and reconcile ledger migration changes (`test_spend.py`, `test_batch_state.py`).
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

### G19: Public functions with no in-tree entry point

- **Child issue:** athenaeum#3866, "Storage (G19): migrate or retire the unbound writers in public functions with no in-tree entry point"
- **Entry point:** None found: reached only by tests (and any library caller)
- **Rows:** 7
- **Modules:** `dimensions.py`, `raise_acceptance.py`, `verdicts.py`
- **Tests expected to change (at least):** `tests/test_config.py`, `tests/test_dimensions.py`, `tests/test_verdicts.py`
- **Operator decision needed:** Yes: migrate them (a caller must open a store) or retire them; both change what a library caller sees.
- **Touches files in athenaeum#3843:** No, provided the store is opened in the group's own handler or pass, not in `cli.py` or `storage/facade.py`.

## Inventory

| Group | Module | Function | Operation | Lines | Entry point | Found by |
| --- | --- | --- | --- | --- | --- | --- |
| G01 | `_cmd_import_memory.py` | `_stage_file` | put | 656 | CLI `_cmd_import_memory.py` | observed |
| G02 | `_cmd_authority.py` | `_cmd_authority_convert` | put | 162 | CLI `_cmd_authority.py` | observed |
| G02 | `axiom_governance.py` | `_append_jsonl_line` | append | 157 | CLI `_cmd_axiom.py` | observed |
| G02 | `calibration.py` | `_append_jsonl_line` | append | 224 | CLI `_cmd_calibration.py` | observed |
| G02 | `drops.py` | `restore_drop` | put | 434 | CLI `_cmd_drops.py` | static only |
| G02 | `note_corrections.py` | `_put_if_unchanged` | put | 625 | CLI `_cmd_correct_notes.py` | static only |
| G02 | `note_corrections.py` | `_write_text` | put | 602 | none found | static only |
| G02 | `note_corrections.py` | `append_note_corrections_ledger` | append | 631 | CLI `_cmd_correct_notes.py` | static only |
| G02 | `owner_page.py` | `set_owner` | mkdir | 102 | CLI `_cmd_owner.py` | observed (entry by call graph) |
| G02 | `owner_page.py` | `set_owner` | put | 144, 163 | CLI `_cmd_owner.py` | observed (entry by call graph) |
| G02 | `page_decompose.py` | `_write_text` | put | 633 | CLI `_cmd_decompose_page.py` | observed (entry by call graph) |
| G02 | `page_relations.py` | `_write_text` | put | 124 | CLI `_cmd_relate.py` | observed |
| G02 | `pii_restore.py` | `_rewrite_page` | put | 857 | CLI `_cmd_pii_restore.py` | observed |
| G03 | `_cmd_index.py` | `cmd_registry` | delete | 527 | CLI `_cmd_index.py` | observed |
| G03 | `_cmd_index.py` | `cmd_registry` | put | 520 | CLI `_cmd_index.py` | observed |
| G03 | `_cmd_query.py` | `cmd_test_mcp` | mkdir | 1210, 1211 | CLI `_cmd_query.py` | observed |
| G03 | `_cmd_query.py` | `cmd_test_mcp` | put | 1215 | CLI `_cmd_query.py` | observed |
| G03 | `page_recompile_generic.py` | `flag_generic_heading_pages` | put | 101 | CLI `_cmd_recompile.py` | observed |
| G03 | `page_recompile_plan.py` | `_append_record` | append | 1241 | CLI `_cmd_recompile.py`, librarian `_run_page_recompile_phase` | observed (entry by call graph) |
| G03 | `parked_recovery.py` | `_write_raw` | put | 116 | CLI `_cmd_recover_parked.py` | observed |
| G03 | `quarantine.py` | `_move` | move | 226 | CLI `_cmd_quarantine.py` | observed (entry by call graph) |
| G03 | `quarantine.py` | `_move_between_views` | delete | 258 | CLI `_cmd_quarantine.py` | observed (entry by call graph) |
| G03 | `quarantine.py` | `_move_between_views` | put | 256 | CLI `_cmd_quarantine.py` | observed (entry by call graph) |
| G03 | `quarantine.py` | `append_ledger` | append | 203 | CLI `_cmd_quarantine.py` | observed (entry by call graph) |
| G03 | `tiers.py` | `_write_text` | put | 277 | CLI `_cmd_recover_parked.py` | observed |
| G04 | `measurement_docs.py` | `rewrite_text` | put | 95 | CLI `_cmd_push_metrics.py`, CLI `_cmd_measure.py` | observed |
| G04 | `shadow_parity.py` | `materialise_members` | put | 243 | CLI `_cmd_measure.py` | static only |
| G04 | `shadow_parity.py` | `run_shadow_parity` | mkdir | 1122 | CLI `_cmd_measure.py` | static only |
| G04 | `shadow_parity.py` | `write_report` | mkdir | 1427 | CLI `_cmd_measure.py` | observed |
| G04 | `shadow_parity.py` | `write_report` | put | 1439 | CLI `_cmd_measure.py` | observed |
| G04 | `subject_population.py` | `_rewrite_text` | put | 224 | CLI `_cmd_subject_population.py` | observed (entry by call graph) |
| G04 | `subject_population.py` | `save` | put | 386 | CLI `_cmd_subject_population.py` | observed (entry by call graph) |
| G05 | `contact_record_fold.py` | `fold_duplicate_record` | put | 618 | CLI `_cmd_repair.py` | observed (entry by call graph) |
| G05 | `contact_record_repair.py` | `apply_contact_record_repair` | put | 503 | CLI `_cmd_repair.py` | static only |
| G05 | `fold_target_repair.py` | `_repair_one` | put | 276 | CLI `_cmd_repair.py` | static only |
| G05 | `fold_target_repair.py` | `_rewrite_ledger_canonical_slugs` | put | 152 | CLI `_cmd_repair.py` | static only |
| G05 | `pii.py` | `_write_page_text` | put | 250 | CLI `_cmd_repair.py` | observed |
| G05 | `repair.py` | `_atomic_write` | put | 144 | CLI `_cmd_repair.py` | observed |
| G05 | `repair.py` | `process` | put | 862 | CLI `_cmd_repair.py` | observed |
| G05 | `tombstone_repair.py` | `_apply_removal` | delete | 295 | CLI `_cmd_repair.py` | observed |
| G05 | `tombstone_repair.py` | `_apply_removal` | put | 275 | CLI `_cmd_repair.py` | observed (entry by call graph) |
| G05 | `tombstone_repair.py` | `repair_tombstone_status` | put | 130 | CLI `_cmd_repair.py` | observed |
| G06 | `_cmd_storage.py` | `_apply_plan` | redact | 819, 820 | CLI `_cmd_storage.py` | static only |
| G06 | `fold_migrate.py` | `_merge_restored_archive` | put | 309 | CLI `_cmd_fold_migrate.py` | static only |
| G06 | `fold_migrate.py` | `_restore_archive` | put | 278 | CLI `_cmd_fold_migrate.py` | static only |
| G06 | `fold_migrate.py` | `apply_migration` | put | 241, 249 | CLI `_cmd_fold_migrate.py` | static only |
| G06 | `fold_migrate.py` | `restore_migration` | put | 343 | CLI `_cmd_fold_migrate.py` | static only |
| G06 | `memory_class_backfill.py` | `apply_backfill` | put | 588 | CLI `_cmd_memory_class.py` | observed |
| G06 | `page_description.py` | `apply_description_backfill` | put | 599 | CLI `_cmd_description.py` | observed |
| G06 | `pending_merges.py` | `_cas_rewrite` | redact | 300 | CLI `_cmd_storage.py` | observed |
| G06 | `pending_merges_pii.py` | `_write_text` | redact | 152 | CLI `_cmd_merges.py`, CLI `_cmd_storage.py` | static only |
| G06 | `schema_migrate.py` | `apply_migrations` | put | 289 | CLI `_cmd_schema.py` | observed |
| G06 | `storage/undo.py` | `restore_undo` | put | 517 | CLI `_cmd_fold_migrate.py`, CLI `_cmd_merges.py` | static only |
| G06 | `storage_migrate.py` | `apply_name_email_rename` | erase | 1070 | CLI `_cmd_storage.py` | observed |
| G06 | `storage_migrate.py` | `apply_name_email_rename` | redact | 1063, 1068 | CLI `_cmd_storage.py` | observed |
| G07 | `answers.py` | `_apply_reingest_answer` | put | 1542 | CLI `_cmd_pending.py` | observed |
| G07 | `answers.py` | `_write_new_answer_note` | put | 2175 | CLI `_cmd_pending.py` | observed |
| G07 | `answers.py` | `ingest_answers` | put | 2538 | CLI `_cmd_pending.py` | observed (entry by call graph) |
| G07 | `decision_answers.py` | `_write_text` | put | 161 | CLI `_cmd_decisions.py` | observed |
| G07 | `retraction_cascade.py` | `_append_jsonl_line` | append | 116 | CLI `_cmd_decisions.py` | observed |
| G07 | `supersession.py` | `append_supersession_record` | append | 771 | CLI `_cmd_decisions.py` | observed |
| G07 | `unfold.py` | `_rewrite_page` | put | 465 | CLI `_cmd_merges.py` | observed (entry by call graph) |
| G07 | `unfold.py` | `_write_restored_tombstone` | put | 685 | CLI `_cmd_decisions.py` | observed |
| G07 | `unfold.py` | `unsupersede_page` | put | 866 | CLI `_cmd_decisions.py` | observed |
| G07 | `verdicts.py` | `mark_pairs_stale` | put | 1014 | CLI `_cmd_decisions.py` | observed |
| G08 | `answers.py` | `_write_text` | put | 141 | CLI `_cmd_pending.py`, CLI `_cmd_decisions.py`, librarian `_run_intake_audit_phase`, CLI `_cmd_retire.py` | observed |
| G08 | `decision_budget.py` | `record_decision_answered` | append | 143 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_quarantine.py`, MCP `resolve_merge` (+2 more) | observed (entry by call graph) |
| G08 | `decision_budget.py` | `record_overflow_shapes` | append | 366 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_doctor.py`, CLI `_cmd_lifecycle.py` (+5 more) | observed (entry by call graph) |
| G08 | `decision_presentations.py` | `save_presentations` | put | 132 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_doctor.py`, CLI `_cmd_lifecycle.py` (+7 more) | observed (entry by call graph) |
| G08 | `decisions.py` | `migrate_legacy_queues` | put | 2017 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_doctor.py`, CLI `_cmd_lifecycle.py` (+12 more) | observed (entry by call graph) |
| G08 | `entity_rename.py` | `record_rename_provenance` | append | 483 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_query.py`, MCP `resolve_merge` (+2 more) | observed (entry by call graph) |
| G08 | `fingerprint.py` | `record_resolution` | append | 214 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge` (+8 more) | observed (entry by call graph) |
| G08 | `pending_merges.py` | `_write_text` | put | 266 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py` | observed |
| G08 | `pending_merges.py` | `resolve_merge` | mkdir | 3784 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge` (+4 more) | static only |
| G08 | `provenance.py` | `_append_jsonl_line` | append | 562 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge` (+4 more) | observed (entry by call graph) |
| G08 | `resolution_claims.py` | `_append_jsonl_line` | append | 112 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge`, MCP `resolve_question` (+1 more) | observed (entry by call graph) |
| G08 | `verdicts.py` | `_append_jsonl_line` | append | 599 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_measure.py`, CLI `_cmd_merges.py` (+5 more) | observed (entry by call graph) |
| G09 | `page_recompile_apply.py` | `_delete_page` | delete | 349 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | static only |
| G09 | `page_recompile_apply.py` | `_put_page` | put | 344 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | static only |
| G09 | `page_recompile_apply.py` | `_remove_journal` | delete | 420 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | observed (entry by call graph) |
| G09 | `page_recompile_apply.py` | `_write_journal` | put | 413 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | static only |
| G09 | `page_recompile_apply.py` | `rollback_stale_journal` | delete | 475 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | observed (entry by call graph) |
| G09 | `page_recompile_undo.py` | `_delete_page` | delete | 1099 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | static only |
| G09 | `page_recompile_undo.py` | `_put_page` | put | 1094 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py`, MCP `resolve_merge` (+3 more) | static only |
| G09 | `relevance_policy_edit.py` | `_append_record` | append | 105 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_retire.py`, MCP `_audit_relevance_override` (+5 more) | static only |
| G09 | `relevance_policy_edit.py` | `apply_rule_edit` | put | 366 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge`, MCP `resolve_question` (+2 more) | static only |
| G09 | `resolutions.py` | `_mark_member_frontmatter` | put | 2594 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge` (+9 more) | observed (entry by call graph) |
| G09 | `resolutions.py` | `enact_resolution` | delete | 3111 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge` (+9 more) | observed (entry by call graph) |
| G09 | `rule_proposals.py` | `approve_rule_proposal` | put | 951, 958 | CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, MCP `resolve_merge`, MCP `resolve_question` (+1 more) | observed (entry by call graph) |
| G09 | `store_links.py` | `_refuse_write` | append | 294 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py` (+8 more) | static only |
| G09 | `store_links.py` | `_refuse_write` | put | 275 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_recompile.py` (+8 more) | static only |
| G10 | `dedupe.py` | `_perform_merge` | delete | 944 | CLI `_cmd_curate.py` | observed (entry by call graph) |
| G10 | `dedupe.py` | `_perform_merge` | put | 933, 955 | CLI `_cmd_curate.py` | observed (entry by call graph) |
| G10 | `dedupe.py` | `rewrite_references` | put | 1018 | CLI `_cmd_curate.py` | observed (entry by call graph) |
| G10 | `reasoning_tiers.py` | `_append_jsonl_line` | append | 546 | CLI `_cmd_curate.py`, CLI `_cmd_measure.py`, librarian `_run_wiki_dedup_phase` | observed (entry by call graph) |
| G10 | `supersession.py` | `enact_supersession` | put | 724 | CLI `_cmd_curate.py`, librarian `_run_wiki_dedup_phase` | observed (entry by call graph) |
| G10 | `verdict_effects.py` | `_enact_applied_supersession` | put | 1291 | CLI `_cmd_curate.py`, librarian `_run_wiki_dedup_phase` | observed (entry by call graph) |
| G10 | `verdict_effects.py` | `_rewrite_frontmatter` | put | 719 | CLI `_cmd_curate.py`, librarian `_run_wiki_dedup_phase` | observed (entry by call graph) |
| G10 | `verdict_effects.py` | `write_fold_evidence` | put | 600 | CLI `_cmd_curate.py`, librarian `_run_wiki_dedup_phase` | observed (entry by call graph) |
| G11 | `contact_index_cache.py` | `erase_contact_record` | delete | 548 | none found | observed (entry by call graph) |
| G11 | `contact_record_fold.py` | `fold_contact_record` | put | 817 | CLI `_cmd_curate.py`, CLI `_cmd_decay.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py` (+11 more) | observed (entry by call graph) |
| G11 | `erasure.py` | `erase_pages_and_commit` | erase | 1378 | none found | observed (entry by call graph) |
| G11 | `pii.py` | `_append_jsonl_line` | append | 2129 | CLI `_cmd_curate.py`, CLI `_cmd_decay.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py` (+11 more) | observed (entry by call graph) |
| G11 | `pii.py` | `retire_contact_record` | move | 5456 | CLI `_cmd_curate.py`, CLI `_cmd_decay.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py` (+11 more) | observed (entry by call graph) |
| G11 | `pii.py` | `retire_contact_record` | put | 5463 | CLI `_cmd_curate.py`, CLI `_cmd_decay.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py` (+11 more) | observed (entry by call graph) |
| G11 | `pii_attribution.py` | `_append_row` | append | 529 | CLI `_cmd_attribution.py` | observed |
| G11 | `pii_attribution.py` | `_load_or_mint_value_key_secret` | put | 590 | CLI `_cmd_attribution.py`, CLI `_cmd_contact_surface_lint.py`, CLI `_cmd_corrections_trust_dryrun.py`, CLI `_cmd_curate.py` (+14 more) | observed (entry by call graph) |
| G11 | `pii_attribution.py` | `_read_modify_write` | put | 555 | CLI `_cmd_curate.py`, CLI `_cmd_decisions.py`, CLI `_cmd_pending.py`, CLI `_cmd_repair.py` (+8 more) | observed (entry by call graph) |
| G11 | `retire_targets.py` | `_erase_secondary_targets` | erase | 807 | CLI `_cmd_retire.py` | static only |
| G11 | `retire_tombstone.py` | `_edit_page` | put | 383 | CLI `_cmd_retire.py` | observed |
| G12 | `audit.py` | `_apply_verdict` | put | 1603 | librarian `_run_audit_nightly_drain_phase` | observed |
| G12 | `librarian.py` | `_remove_path` | delete | 472 | librarian `_write_quarantine_candidates` | observed |
| G12 | `librarian.py` | `_write_text` | put | 452 | librarian `_write_deferred_manifest`, librarian `_write_quarantine_candidates` | observed |
| G12 | `librarian.py` | `rebuild_index` | put | 887 | CLI `_cmd_retire.py`, librarian `rebuild_index` | observed |
| G12 | `retire.py` | `_delete_in_intake_root` | delete | 813 | librarian `_run_retire` | observed (entry by call graph) |
| G12 | `retire.py` | `_prune_empty_dirs` | rmdir | 239 | librarian `_run_retire` | static only |
| G12 | `retire.py` | `_sweep_one_index` | put | 781 | librarian `_run_retire` | static only |
| G12 | `retire.py` | `run_retire_pass` | mkdir | 1224 | librarian `_run_retire` | observed (entry by call graph) |
| G12 | `retire.py` | `run_retire_pass` | put | 1151 | librarian `_run_retire` | observed (entry by call graph) |
| G12 | `stuck_ledger.py` | `_write_manifest` | delete | 226 | librarian `_write_stuck_ledger` | observed |
| G12 | `stuck_ledger.py` | `_write_manifest` | put | 231 | librarian `_write_stuck_ledger` | observed |
| G12 | `verdicts.py` | `_edit_epoch_registry` | put | 1192 | librarian `_run_finalize_phase` | observed (entry by call graph) |
| G12 | `verdicts.py` | `ensure_ledger_initialized` | mkdir | 1300 | librarian `_run_finalize_phase` | observed |
| G12 | `verdicts.py` | `ensure_ledger_initialized` | put | 1302 | librarian `_run_finalize_phase` | observed |
| G13 | `batch.py` | `process_batch_run` | delete | 2312, 2774 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase` | static only |
| G13 | `batch.py` | `process_batch_run` | put | 2644, 2726 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase` | static only |
| G13 | `field_constraints.py` | `guard_entity_field_constraints` | append | 450 | librarian `_apply_tier3_results` | observed (entry by call graph) |
| G13 | `field_constraints.py` | `guard_entity_field_constraints` | put | 436 | librarian `_apply_tier3_results` | observed (entry by call graph) |
| G13 | `intake.py` | `tier0_passthrough` | put | 1903 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase`, librarian `process_one` | static only |
| G13 | `librarian.py` | `_write_page_text` | put | 464 | librarian `_write_page_text` | static only |
| G13 | `rules.py` | `preserve_raw_file` | move | 1216 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase`, librarian `process_one` | observed (entry by call graph) |
| G13 | `schema_amendment_proposals.py` | `_append_jsonl_line` | append | 102 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase`, librarian `process_one` | observed (entry by call graph) |
| G13 | `structured_upsert.py` | `tier0_structured_upsert` | put | 607 | librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase`, librarian `process_one` | static only |
| G13 | `wiki_write_guard.py` | `guard_entity_write_type` | append | 143 | librarian `_apply_tier3_results`, librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase` | static only |
| G13 | `wiki_write_guard.py` | `guard_entity_write_type` | put | 133 | librarian `_apply_tier3_results`, librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase` | static only |
| G14 | `claim_kind.py` | `stamp_claim_kind` | put | 312 | librarian `_stamp_unclassified_claim_kinds` | observed (entry by call graph) |
| G14 | `decay_bucket.py` | `stamp_decay_bucket` | put | 315 | librarian `_stamp_unbucketed_auto_memory` | observed (entry by call graph) |
| G14 | `intake.py` | `_stamp_in_place` | put | 310 | CLI `_cmd_index.py`, CLI `_cmd_pending.py`, librarian `_compile_auto_memory`, librarian `_run_auto_memory_phase` (+3 more) | observed (entry by call graph) |
| G14 | `merge.py` | `_route_merged_entry_write` | put | 1427 | CLI `_cmd_index.py`, librarian `_compile_auto_memory`, librarian `_run_merge_only_phase` | observed (entry by call graph) |
| G14 | `merge.py` | `compile_as_of` | mkdir | 1754 | CLI `_cmd_index.py` | observed (entry by call graph) |
| G14 | `merge.py` | `merge_clusters_to_wiki` | mkdir | 1647 | CLI `_cmd_index.py`, librarian `_compile_auto_memory`, librarian `_run_merge_only_phase` | observed (entry by call graph) |
| G14 | `owner_memory_bridge.py` | `_stamp_routed` | put | 118 | librarian `_bridge_owner_memories` | observed (entry by call graph) |
| G14 | `raw_screening.py` | `atomic_write_text` | put | 452 | MCP `remember_write`, librarian `_bridge_owner_memories` | static only |
| G14 | `sensitivity_routing.py` | `atomic_write_text` | put | 440 | librarian `_run_git_vcs_io`, librarian `_run_entity_tier_phase` | observed |
| G15 | `compiled_exempt.py` | `mark_exempt` | put | 140 | librarian `_run_correction_phase`, librarian `_run_shape_rule_phase` | observed (entry by call graph) |
| G15 | `corrections.py` | `_append_jsonl_line` | append | 3149 | librarian `_run_correction_phase`, librarian `_run_entity_tier_phase`, librarian `_run_pending_batch_collect_phase`, librarian `_run_shape_rule_phase` (+1 more) | static only |
| G15 | `corrections.py` | `_retire_batch` | delete | 3905 | librarian `_run_correction_phase` | static only |
| G15 | `corrections.py` | `_update_parked_corrections` | put | 3485 | librarian `_run_correction_phase` | observed (entry by call graph) |
| G15 | `corrections.py` | `_write_if_unchanged` | put | 231 | CLI `_cmd_corrections_trust_dryrun.py`, CLI `_cmd_pending.py`, librarian `_run_correction_phase` | static only |
| G15 | `corrections.py` | `_write_text` | put | 207 | CLI `_cmd_attribution.py`, CLI `_cmd_corrections_trust_dryrun.py`, CLI `_cmd_curate.py`, CLI `_cmd_decisions.py` (+23 more) | static only |
| G15 | `corrections.py` | `write_correction_handoff` | put | 3123 | librarian `_run_correction_phase` | observed (entry by call graph) |
| G15 | `rules.py` | `_append_jsonl_line` | append | 1497 | librarian `_run_shape_rule_phase` | observed (entry by call graph) |
| G15 | `rules.py` | `_unlink_quietly` | delete | 1274 | librarian `_run_shape_rule_phase` | observed (entry by call graph) |
| G15 | `rules.py` | `prune_shape_rule_dispositions` | put | 1813 | librarian `_run_shape_rule_phase` | observed (entry by call graph) |
| G15 | `rules.py` | `write_correction_batch` | put | 1006 | librarian `_run_shape_rule_phase` | static only |
| G16 | `auto_apply_proposals.py` | `_append_jsonl_line` | append | 175 | librarian `_run_auto_apply_proposals_phase` | observed |
| G16 | `clusters.py` | `prune_cluster_rotations` | delete | 947 | librarian `_write_cluster_report_and_prune` | observed (entry by call graph) |
| G16 | `clusters.py` | `write_cluster_report` | put | 891, 893 | librarian `_write_cluster_report_and_prune` | observed (entry by call graph) |
| G16 | `dimension_proposals.py` | `_append_jsonl_line` | append | 151 | librarian `_run_signal_mining_phase` | observed |
| G16 | `rule_proposals.py` | `_append_jsonl_line` | append | 174 | librarian `_run_rule_proposal_phase` | observed |
| G16 | `tier_movement_proposals.py` | `_append_jsonl_line` | append | 126 | librarian `_run_tier_movement_proposals_phase` | observed |
| G17 | `decay_sweep.py` | `archive_via_two_commit_git_rm` | delete | 594 | CLI `_cmd_decay.py`, CLI `_cmd_retire.py`, librarian `_run_store_intake_phase` | static only |
| G17 | `store_decisions.py` | `file_decision` | append | 342 | librarian `_maybe_pull_before_run`, librarian `_maybe_push_after_run` | observed |
| G17 | `store_decisions.py` | `resolve_decision` | append | 271 | librarian `_run_store_intake_phase` | observed (entry by call graph) |
| G17 | `store_reviews.py` | `record_review_run` | append | 323 | none found | observed (entry by call graph) |
| G17 | `sync_integrate.py` | `answer_held_decision` | put | 1358 | none found | observed (entry by call graph) |
| G17 | `transcript_receipts.py` | `append_ledger_bytes` | append | 421 | CLI `_cmd_receipts.py`, librarian `_maybe_run_nightly_anchor` | observed |
| G17 | `witness_anchor.py` | `_copy_proof` | put | 415 | hook `witness_anchor.py::run_nightly_anchor` | observed (entry by call graph) |
| G17 | `witness_anchor.py` | `mirror_witness_anchors` | append | 388 | CLI `_cmd_receipts.py`, librarian `_maybe_run_nightly_anchor` | observed |
| G18 | `spend.py` | `_migrate_legacy_ledger` | delete | 467 | CLI `_cmd_audit.py`, CLI `_cmd_curate.py`, CLI `_cmd_description.py`, CLI `_cmd_drain.py` (+9 more) | observed (entry by call graph) |
| G18 | `spend.py` | `_migrate_legacy_ledger` | move | 405, 428 | CLI `_cmd_audit.py`, CLI `_cmd_curate.py`, CLI `_cmd_description.py`, CLI `_cmd_drain.py` (+9 more) | observed (entry by call graph) |
| G19 | `dimensions.py` | `retire_dimension_coordinate_across_wiki` | put | 1232 | none found | observed (entry by call graph) |
| G19 | `raise_acceptance.py` | `_create_exclusive` | put | 596 | none found | static only |
| G19 | `raise_acceptance.py` | `_write_text` | put | 359 | none found | static only |
| G19 | `raise_acceptance.py` | `accept_raise` | delete | 777 | none found | static only |
| G19 | `raise_acceptance.py` | `consume_raw_file` | delete | 847 | none found | static only |
| G19 | `verdicts.py` | `compact` | put | 826 | none found | observed (entry by call graph) |
| G19 | `verdicts.py` | `save_epoch_registry` | put | 1165 | none found | observed (entry by call graph) |

## Appendix: the recorder

Two files on `PYTHONPATH`, with `UNBOUND_RECORD=1` in the environment. Each
process appends its records to `/tmp/unbound/rec-<pid>.jsonl` when it exits.

`sitecustomize.py`:

```python
# Temporary (not committed): patch athenaeum.storage.wiki_dir as soon as it is imported,
# in the pytest process, its xdist workers and any subprocess that inherits PYTHONPATH.
import os, sys
if os.environ.get("UNBOUND_RECORD") == "1":
    import importlib.abc, importlib.machinery, atexit

    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname != "athenaeum.storage.wiki_dir":
                return None
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            if spec is None or spec.loader is None:
                return spec
            inner = spec.loader.exec_module

            def exec_module(module, _inner=inner):
                _inner(module)
                import unbound_recorder
                unbound_recorder._install(module)
            spec.loader.exec_module = exec_module
            return spec

    sys.meta_path.insert(0, _Finder())
```

`unbound_recorder.py`:

```python
"""Temporary pytest plugin (NOT committed): records every write through DirView._access
that resolves to the unbound branch (no owning facade). Loaded with -p unbound_recorder."""
import json, os, sys, traceback, atexit

_SRC = os.sep + os.path.join("src", "athenaeum") + os.sep
_WRITE_OPS = {"put", "delete", "erase"}
_PUBLIC = {"put", "append", "move", "delete", "ensure_dir", "remove_empty_dir",
           "write_file", "append_file", "remove_file", "redact_file", "erase_file",
           "touch", "set_mode", "rename"}
_seen = {}


_done = []


def _install(wiki_dir=None):
    if wiki_dir is None:
        from athenaeum.storage import wiki_dir
    if getattr(wiki_dir.DirView._access, "_unbound_rec", False):
        return
    orig = wiki_dir.DirView._access

    def _access(self, op, name="", *, directory=False, alive=None):
        result = orig(self, op, name, directory=directory, alive=alive)
        if op in _WRITE_OPS and result.facade is None:
            frames = traceback.extract_stack()[:-1]
            logical = None
            for f in reversed(frames):
                if f.filename.endswith("storage/wiki_dir.py") and f.name in _PUBLIC:
                    logical = f.name
                    break
            src = [(f.filename.split(_SRC, 1)[1], f.name, f.lineno)
                   for f in frames if _SRC in f.filename
                   and not f.filename.endswith("storage/wiki_dir.py")]
            key = (op, logical, tuple(src))
            test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
            entry = _seen.setdefault(key, {"n": 0, "tests": []})
            entry["n"] += 1
            if len(entry["tests"]) < 5 and test not in entry["tests"]:
                entry["tests"].append(test)
        return result

    _access._unbound_rec = True
    wiki_dir.DirView._access = _access
    if not _done:
        _done.append(1)
        atexit.register(_dump)


def _dump():
    if not _seen:
        return
    path = f"/tmp/unbound/rec-{os.getpid()}.jsonl"
    with open(path, "a") as fh:
        for (op, logical, src), entry in _seen.items():
            fh.write(json.dumps({"op": op, "logical": logical, "stack": src, **entry}) + "\n")
    _seen.clear()


def pytest_configure(config):
    _install()


def pytest_unconfigure(config):
    _dump()
```
