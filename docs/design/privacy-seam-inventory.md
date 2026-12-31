<!-- SPDX-License-Identifier: Apache-2.0 -->

# Privacy seam inventory: every function outside the storage package that detects, redacts, scrubs or routes a private value

**Status:** Plan step 1 of athenaeum#3526 wrote this inventory (read at develop `564f47ef`); steps 2 to 4 have since replaced the rows marked Done below, and `tests/test_no_caller_side_routing.py` is the gate that keeps them replaced. The scrubber rows moved out of 0.36.0.

The storage epic's privacy decision (athenaeum#3221) puts classification and
routing of private values in the storage write seam (`src/athenaeum/storage/`).
The operator rulings recorded on athenaeum#3646 say every write under a store's
root goes through the store, and the whole privacy chain ships in 0.36.0. This
document lists the older mechanisms that still do part of that job outside the
seam, sorts each into one of the issue's four groups, and names what replaces
it. It is bound to the source by `tests/test_privacy_seam_inventory.py`: every
`src/athenaeum/<path>.py:<symbol>` cited here must exist.

## 1. How the list was built

1. A name pass over `src/athenaeum/**/*.py` (storage package excluded) for
   functions whose names contain `scrub`, `redact`, `sensitive`, `pii`,
   `private`, `off_corpus`, `taint`, `mask`, `vault`, `marker` or `restore`.
2. A call-site pass (AST) for every function outside the storage package that
   references one of the privacy primitives: `off_corpus_root`,
   `off_corpus_store`, `append_verdict_off_corpus`, `erase_off_corpus_record`,
   `contacts_surface_root`, `excluded_surface_root`, `INLINE_REDACTION_MARKER`,
   `POINTER_PREFIX`, `classify_inference_taint`, `classify_by_provenance`,
   `route_sensitive_values`, `screen_intake_content`, `screen_raw_for_compile`,
   `find_inline_emails`, `find_inline_phones`, `record_contact_value`,
   `place_contact_value`, `write_record_section`, `write_surface_record`,
   `retire_contact_record`, `mark_bounced`, `scrub_pending_merges`,
   `scrub_compiled_contact_tokens`.
3. Each candidate was then read. Name matches that handle no private value are
   listed in section 8 so their absence from the groups is not read as a gap.

The membership test checks the direction the acceptance criterion asks for:
each named symbol exists. It does not require every future call site to be
listed, because parallel storage-wave lanes add and move call sites; step 3's
source scan (`tests/test_no_caller_side_routing.py`) is the tripwire for new
writers.

**Lane** is the owning storage-wave lane from
`tests/storage_wave/module_lanes.csv` (`none` when the module is in no wave
issue). **Step** is the issue's Plan step that replaces the row.

The issue's four groups do not cover pure detectors (code that finds a private
value but neither redacts, scrubs, routes nor stores it). They get a fifth
disposition, section 6: a classifier input the seam calls, which stays.

## 2. Group A: marker vocabulary

Two vocabularies existed, and the seam's own pointer and discard marker were
defined twice, in `storage/screen.py` and again, byte for byte, in
`sensitivity_routing.py`. **Done in athenaeum#3523:** every routed-value format is
defined once, in `src/athenaeum/storage/markers.py:pointer_text`,
`src/athenaeum/storage/markers.py:discard_marker`,
`src/athenaeum/storage/markers.py:render_vault_record`,
`src/athenaeum/storage/markers.py:POINTER_PREFIX` and
`src/athenaeum/storage/markers.py:POINTER_RE`; the rows below record where the
second copies were.

| Symbol | Lane | Today | Replacement |
|---|---|---|---|
| `sensitivity_routing.py` `POINTER_PREFIX` | wb21-storage-ops | Second definition of the pointer prefix `sensitive`. | Done (athenaeum#3523): imported from `storage/markers.py`. |
| `sensitivity_routing.py` `_pointer_text` (removed) | wb21-storage-ops | Second copy of the seam's pointer text. | Done (athenaeum#3523): `storage/markers.py`. |
| `sensitivity_routing.py` `_discard_marker` (removed) | wb21-storage-ops | Second copy of the discard marker. | Done (athenaeum#3523): `storage/markers.py`. |
| `src/athenaeum/sensitivity_routing.py:_POINTER_RE` | wb21-storage-ops | Was a second pointer parser (used by `routed_classes_in`). | Done (athenaeum#3523): now the name of `storage/markers.py`'s one parser. |
| `src/athenaeum/storage_migrate.py:INLINE_REDACTION_MARKER` | wb21-storage-ops | The contact-migration marker `[contact redacted → excluded surface]`, written into page text. | Moves into the marker module as the legacy redaction marker. Text already on disk stays readable and is not rewritten. Step 2. |
| `src/athenaeum/storage_migrate.py:_redact_inline_tokens` | wb21-storage-ops | Replaces each migrated token with `INLINE_REDACTION_MARKER`. | Uses the marker module's renderer. Step 2 (marker); the caller is a backfill, section 3. |
| `src/athenaeum/storage_migrate.py:_migrate_str_value` | wb21-storage-ops | Redacts a frontmatter string value with the legacy marker. | Marker module's renderer. Step 2. |
| `src/athenaeum/pending_merges_pii.py:_redact` | wb04-pending-merges | Writes `INLINE_REDACTION_MARKER` into merge-proposal bodies. | Marker module's renderer. Step 2. |
| `src/athenaeum/pii_restore.py:MARKER` | wb03-pii-attribution | Alias of `INLINE_REDACTION_MARKER` that the restore tool searches for. | Marker module's legacy-marker parser. Step 2. |
| `src/athenaeum/pii_restore.py:find_markers` | wb03-pii-attribution | Finds every legacy marker on a page. | Marker module's parser; behaviour must be identical on old pages (`test_legacy_redaction_marker_still_reads`). Step 2. |
| `src/athenaeum/pii_restore.py:_find_preimage_token` | wb03-pii-attribution | Anchored restore around a marker. | Unchanged logic, parser from the marker module. Step 2. |
| `src/athenaeum/pii_restore.py:_plan_anchored_restore` | wb03-pii-attribution | Plans the restore of each marker. | As above. Step 2. |
| `src/athenaeum/pii_restore.py:_apply_page_restorations` | wb03-pii-attribution | Writes the restored token in place of the marker. | As above. Step 2. |
| `src/athenaeum/pii_restore.py:build_restore_plan` | wb03-pii-attribution | Public entry of the restore tool. | Public signature kept. Step 2. |
| `src/athenaeum/pii_restore.py:apply_restore_plan` | wb03-pii-attribution | Public apply of the restore tool. | Public signature kept. Step 2. |

## 3. Group B: scrubbers

Whether a scrubber runs in the normal pipeline decides whether demoting it is a
behaviour change. Read for each:

| Symbol | Lane | Runs from | Today | Replacement |
|---|---|---|---|---|
| `src/athenaeum/pending_merges_pii.py:scrub_pending_merges` | wb04-pending-merges | CLI only: `athenaeum decisions scrub-pii` and `storage migrate-pii` | Redacts contact values from `_pending_merges.md`, because a proposal's `draft_merged_body` is a verbatim, unscreened copy of page text. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/pending_merges_pii.py:_scrub_one_block` | wb04-pending-merges | Inside the above | Per-proposal redaction. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/pending_merges_pii.py:_detect_values` | wb04-pending-merges | Inside the above | Detector pass (`find_inline_emails` / `find_inline_phones`) for the standalone sweep. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/queue_scrub.py:scrub_queue` | wb04-pending-merges | CLI only: `athenaeum decisions scrub-pii`; counts for `athenaeum doctor` | Puts pointers in place of values in queue files written before `src/athenaeum/queue_privacy.py`, with the step of `src/athenaeum/privacy_decide.py`. | Stays: a command for old files. |
| `src/athenaeum/_cmd_storage.py:_cmd_storage_migrate_pii_single` and `src/athenaeum/_cmd_storage.py:_cmd_storage_migrate_pii_bulk` | wb21-storage-ops | CLI `storage migrate-pii` | Run the migration, then `_scrub_merge_sidecar`. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/_cmd_storage.py:_scrub_merge_sidecar` | wb21-storage-ops | CLI only: inside `storage migrate-pii` | Calls `scrub_pending_merges` with the values that run just migrated. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/_cmd_merges.py:_cmd_scrub_pii` | wb04-pending-merges | CLI `athenaeum decisions scrub-pii` | Command entry for the sweep. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/storage_migrate.py:plan_pii_migration` | wb21-storage-ops | CLI only: `storage migrate-pii` | Detects contact values on a live page, moves them to the excluded surface and redacts the page with the legacy marker. | Done for the record write (athenaeum#4023: the place comes from `record_destination`); it stays a backfill command. The scrubber step is moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/pii_attribution.py:scrub_compiled_contact_tokens` | wb03-pii-attribution | **Normal compile run** (every tier-3 create and merge, sync and batch) | Removes every email/phone token from a compiled body *before* it reaches disk. Not fully enforced (the default): parks every token as a shadow suspect on the contacts surface (`park_suspect`). Fully enforced: files a passing token on the subject's record with `pii.record_contact_value`, and parks the rest. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |
| `src/athenaeum/tiers.py:_scrub_prose_compile_body` | wb01-tiers | **Normal compile run** (`src/athenaeum/tiers.py:tier3_entity_from_response`, `src/athenaeum/tiers.py:parse_merge_ops_response`, `src/athenaeum/tiers.py:tier3_merge_full`) | Thin wrapper over the above; passes the body through when no attribution context is supplied. Since athenaeum#3999 it first settles each flagged value (`src/athenaeum/privacy_decide.py:settle_text`), and the scrub takes out only what stays undecided. Since athenaeum#4002 the store itself holds a page with a value nobody cleared (`src/athenaeum/storage/hold_net.py:uncleared`), whoever writes it. | Moved to the post-0.36.0 classification epic (athenaeum#3997). |

## 4. Group C: caller-side routing

Writers that classify a value or a page themselves and pick the private
location themselves. The replacement for each is the same shape: the writer
hands the content to the facade, and the seam routes it by `storage.routes`
using the writer's classification as an input.

| Symbol | Lane | Today | Replacement |
|---|---|---|---|
| `src/athenaeum/merge.py:_route_merged_entry_write` | wb10-merge-dedupe | Calls `classify_inference_taint`; if tainted, writes the page to `off_corpus_store` itself, else to the wiki. With off-corpus unconfigured it writes the tainted page to the corpus and logs a warning. | Done (athenaeum#3526, step 3b): the writer still asks `classify_inference_taint` what is tainted; where the bytes go is `src/athenaeum/storage/off_corpus_route.py:route_erasure_class_write`, which refuses with `ErasureRouteRefused` when off-corpus is unconfigured. The page is skipped, logged and counted in `out_stats["erasure_refused"]`; nothing lands in the corpus, and `merge_clusters_to_wiki` returns only the entries it wrote under `wiki/`, so the retire pass never takes a refused or off-corpus-routed page. |
| `src/athenaeum/merge.py:_off_corpus_erasure_class_slugs` | wb10-merge-dedupe | Lists off-corpus slugs to feed the taint check. | Done (athenaeum#3526, step 3b): reads membership through `src/athenaeum/storage/off_corpus_route.py:off_corpus_page_stems`; it supplies the classifier's input set and builds no store. |
| `src/athenaeum/answer_ingest.py:ingest_answers` | wb06-answers | Classifies a re-ingested answer by provenance (`classify_by_provenance`) and writes it under `off_corpus_root(...)/answers/` itself, or to raw intake with a warning. | Done (athenaeum#3526, step 3b): `classify_by_provenance` stays the classifier; the write goes through `route_erasure_class_write`. Unconfigured, the answer is refused: its block stays pending (never archived), is retried next run, and `IngestAnswersReport.erasure_refused` counts it. |
| `src/athenaeum/decay_sweep.py:build_sweep_report` | wb09-retire-erasure | Decides per page that the retention pack makes it erasure-class and queues it for off-corpus routing. | Done (athenaeum#3526, step 3b): stays the classifier, and now classifies through the retention pack whether or not off-corpus is configured. Unconfigured, an erasure-class page is left in place and named in `report.refused` (printed by `athenaeum decay-sweep`, no effect on its exit code); it no longer falls back to the `valid_until` sweep. |
| `src/athenaeum/decay_sweep.py:_apply_off_corpus_routing` | wb09-retire-erasure | Writes each queued page to `off_corpus_store` and `git rm`s the corpus copy. | Done (athenaeum#3526, step 3b): the page write goes through `route_erasure_class_write`; with off-corpus unconfigured at apply time it reports the refusal at error level and leaves the page where it is. |
| `src/athenaeum/pii_verdicts.py:record_is_pii` | wb03-pii-attribution | Writes an is-PII verdict to the off-corpus ledger shard itself when off-corpus is configured. | Done (athenaeum#3526, step 3b): writes through `src/athenaeum/storage/off_corpus_route.py:append_erasure_class_verdict`; unconfigured it still returns `erasure_class_refused`. |
| `src/athenaeum/verdicts.py:record_pair_decision` | wb07-decisions-verdicts | Routes an erasure-class pair verdict to `append_verdict_off_corpus` instead of the in-git ledger. | Done (athenaeum#3526, step 3b): the location decision is the seam's `off_corpus_adapter_for`/`append_erasure_class_verdict`; unconfigured it still refuses with `erasure_class_refused` (this path never had a fallback). |
| `src/athenaeum/off_corpus.py:append_verdict_off_corpus` | wb16-search-index | Writes the off-corpus verdict shard. | Done (athenaeum#3526, step 3b): kept as a public wrapper that delegates to `append_erasure_class_verdict`; no caller outside `off_corpus.py` calls it. |
| `src/athenaeum/retire_targets.py:_apply_off_corpus` | wb09-retire-erasure | Erases off-corpus records itself through `erase_off_corpus_record`. | Done (athenaeum#3526, step 3b): the retirement-ledger append goes through `append_erasure_class_ledger`; the store and adapter lookups are gone. The erase itself still calls `erase_off_corpus_record`, which rebuilds the search index and so cannot move into the storage layer. |
| `src/athenaeum/off_corpus.py:erase_off_corpus_record` | wb16-search-index | Deletes from the off-corpus store and both index shards. | Kept in `off_corpus.py` (it rebuilds the index shards, a layer above storage); `retire_targets` still calls it, by the location-relative path. Step 3 leaves it. |
| `src/athenaeum/off_corpus.py:off_corpus_store` | wb16-search-index | Builds the store a caller writes off-corpus through. | Done (athenaeum#3526, step 3b): the construction is `off_corpus_route.py:off_corpus_store_for`; `off_corpus_store` is a public wrapper over it and no caller outside `off_corpus.py` calls it (`tests/test_no_caller_side_routing.py`). |
| `src/athenaeum/off_corpus.py:off_corpus_root` | wb16-search-index | The path a caller writes off-corpus under. | Done (athenaeum#3526, step 3b): read-side callers keep it (section 4a); no write caller resolves it to choose a location. |
| `sensitivity_routing.py` `route_sensitive_values`, `_route_one`, `_route_one_field`, `_vault_targets_for_class`, `_vault_root_for_class`, `_render_vault_record`, `screen_intake_content`, `screen_raw_for_compile` (all removed) | wb21-storage-ops | The legacy screen: detected classed values, wrote each vault record itself and returned the text with pointers. | Done (athenaeum#3523): moved into the storage package as `src/athenaeum/storage/value_routing.py:screen_note_for_intake` (intake) and `src/athenaeum/storage/value_routing.py:screen_raw_for_read` (the compile read, in memory). Both take the caller's configuration and a stable ref, so their output is byte-identical to the legacy screen's. Operator ruling on athenaeum#3523: store-owned entry points, not a removal. |
| `src/athenaeum/compile_file.py:process_one` | wl1-wl3-librarian | Called the legacy compile screen on each raw before the tiers. | Done (athenaeum#3523): calls `storage.screen_raw_for_read`. |
| `src/athenaeum/batch.py:process_batch_run` and `src/athenaeum/batch.py:_states_for_classify_handle` | wb23-spend-batch | Same call on the batch transport. | Done (athenaeum#3523): as above. |
| `src/athenaeum/remember.py:remember_write` | wb05-mcp-memory | Called the legacy intake screen before writing. | Done (athenaeum#3523): calls `storage.value_routing.screen_note_for_intake`. |
| `src/athenaeum/raw_screening.py:screen_raw_intake` | wb28-raw-screening | Called the legacy intake screen on raw files. | Done (athenaeum#3523): calls `storage.screen_note_for_intake`; the hold and ledger stay. |

### 4a. Reads that name a private location (not writers; no change)

These resolve or display off-corpus or contacts-surface content on the read
path. They choose no write location, so step 3's scan must not flag them:
`src/athenaeum/recall_service.py:resolve_hit_path`,
`src/athenaeum/recall_service.py:_recall_via_backend`,
`src/athenaeum/recall_service.py:drop_vanished_hits`,
`src/athenaeum/recall_service.py:_excluded_block_for_hit`,
`src/athenaeum/off_corpus.py:query_off_corpus`,
`src/athenaeum/off_corpus.py:build_off_corpus_index`,
`src/athenaeum/pii_verdicts.py:_iter_off_corpus_pii_entries`,
`src/athenaeum/_cmd_query.py:_excluded_suffix_for_hit`, the recall re-rankers
`src/athenaeum/recall_service.py:_reorder_hits_by_currency`,
`src/athenaeum/recall_service.py:_reorder_hits_by_supersession` and
`src/athenaeum/recall_service.py:_reorder_hits_uncompiled_last`, and the index
rebuilds `src/athenaeum/_cmd_index.py:_rebuild_off_corpus_index_if_live` and
`src/athenaeum/librarian.py:reindex`.

These resolve `contacts_surface_root` or `excluded_surface_root` and hand the
path to a reader or to one of the writers in section 5a. They write nothing
themselves. Done (athenaeum#4018 to athenaeum#4024): the ones that fed a writer now take the
store's destination, and the reads ask the store through `records_root_for_read`: `src/athenaeum/_cmd_attribution.py:_resolve_roots`,
`src/athenaeum/_cmd_decisions.py:_cmd_scan_retractions`,
`src/athenaeum/_cmd_pii_restore.py:cmd_pii_restore`,
`src/athenaeum/_cmd_repair.py:_cmd_repair_bounce_fold`,
`src/athenaeum/_cmd_surface_divergence.py:cmd_surface_divergence`,
`src/athenaeum/contact_record_fold.py:resolve_contacts_root`,
`src/athenaeum/corrections.py:_resolve_email_handle`,
`src/athenaeum/identity_resolution.py:_assemble_contact_values`,
`src/athenaeum/identity_resolution.py:_walk_email_handle`,
`src/athenaeum/identity_resolution.py:prepare_excluded_index`,
`src/athenaeum/librarian.py:_run_entity_tier_phase`,
`src/athenaeum/mcp_server.py:create_server`,
`src/athenaeum/pii_attribution.py:build_attribution_context`,
`src/athenaeum/vault_declaration.py:previous_field_list` and
`src/athenaeum/retire_targets.py:_Stores`.

## 5. Group D: contact fields

The contacts surface is a second private-data store with its own write
functions and its own read join. The replacement: declared field routes
(`storage.routes` with a field list, handled by `build_job(fields=True)` for
raw and quarantine and by field resolution for pages) are the write path, and
the facade's vault join is the read path. The surface stays where it is on
disk.

### 5a. Location and write functions

| Symbol | Lane | Today | Replacement |
|---|---|---|---|
| `src/athenaeum/pii.py:contacts_surface_root` | wb02-pii | The path callers write contact records under. More than fifteen callers resolve it themselves. | Done (athenaeum#4018, athenaeum#4019, athenaeum#4020, athenaeum#4021, athenaeum#4022, athenaeum#4023): it stays as the read wrapper. No writer resolves it: the callers left are reads, each named in the allowlist of `tests/test_no_caller_side_routing.py`. |
| `src/athenaeum/pii.py:excluded_surface_root` | wb02-pii | Root of the excluded surface for a class. | Done, as above: the read wrapper over the store's answer. No writer resolves it: the callers left are reads, each named in the allowlist of `tests/test_no_caller_side_routing.py`. |
| `src/athenaeum/pii.py:record_contact_value` | wb02-pii | Writes an identifier onto a uid's contact record, minting it if needed. | Done (athenaeum#4020): takes a `Destination` the store issued (or a `Path` from an explicit override); the callers no longer resolve the place. |
| `src/athenaeum/pii.py:record_observed_contact_value` | wb02-pii | Records an observed contact value. | Done (athenaeum#4018, athenaeum#4020): as above. |
| `src/athenaeum/pii.py:place_contact_value` | wb02-pii | Places a value on a record by classification. | Done (athenaeum#4020): the callers hand it the `pii` class destination the store issued; it picks the field and uid inside. |
| `src/athenaeum/pii.py:write_record_section` | wb02-pii | Writes a payload to a record section on each target. | Done (athenaeum#4022: one destination, no copy loop; athenaeum#3526 gate lane: the location is opened through `location_destination`, which issues the `Destination`). |
| `src/athenaeum/pii.py:delete_record_section` | wb02-pii | Deletes a record section. | Done, as above (athenaeum#4022, athenaeum#3526 gate lane). |
| `src/athenaeum/pii.py:write_surface_record` | wb02-pii | Writes a whole record file. | It takes the record's file path and chooses nothing; the writers that build that path take its root from a `Destination` the store issued (athenaeum#4018 to athenaeum#4022). |
| `src/athenaeum/pii.py:retire_contact_record` | wb02-pii | Moves a record to the retired area. | Done (athenaeum#4019, athenaeum#4021): takes a `Destination | Path`; the fold and retire callers hand it the store's destination. |
| `src/athenaeum/pii.py:mark_bounced` | wb02-pii | Writes a bounce mark on a record. | Done (athenaeum#4018): the bounce mark's destination comes from `record_destination`. |
| `src/athenaeum/pii.py:fold_orphaned_bounce_marks` | wb02-pii | Re-files orphaned bounce marks through `mark_bounced`. | Done (athenaeum#4021): the repair command's default root comes from the store. |
| `src/athenaeum/pii.py:append_observation` | wb02-pii | Appends to the observation ledger under the contacts surface. | Done: takes a `Destination | Path` and has no caller outside `pii.py`; nothing resolves its place. |
| `src/athenaeum/pii_attribution.py:park_suspect` | wb03-pii-attribution | Writes the raw value to `<contacts_root>/_attribution/suspects/`, a path it chooses. | Done (athenaeum#4020): the default follows the attribution context, which holds the destination the store issued, or the uncommitted `excluded` location when that would be `wiki/`; `where=` accepts a `Destination | Path`. |
| `src/athenaeum/pii_attribution.py:_escalate_suspect_inner` | wb03-pii-attribution | Places an escalated value with `place_contact_value`. | Done (athenaeum#4020). |
| `src/athenaeum/pii_attribution.py:record_attribution_audit_review` | wb03-pii-attribution | Places a reviewed value with `place_contact_value`. | Done (athenaeum#4020). |
| `src/athenaeum/_cmd_attribution.py:_cmd_place` | wb27-cli-ledgers | CLI that places a value with `place_contact_value`. | Done (athenaeum#4020): `--contacts-root` stays as an explicit override. |
| `src/athenaeum/retire_targets.py:_apply_contacts` | wb09-retire-erasure | Retires and erases the contact records of the retire targets, resolving the erasure key source itself. | Done (athenaeum#4019): the cache invalidation root comes from `record_destination`; a refused placement retires nothing. |
| `src/athenaeum/contact_index_cache.py:erase_contact_record` | wb17-recall-surfaces | Erases a contact record and its index entry. | Done (athenaeum#4019): accepts the destination the store issued. It has no production caller; only tests call it. |
| `src/athenaeum/tier0_marks.py:record_correspondent_contact` | wl1-wl3-librarian | Records a correspondent's address on a page the compile created. | Done (athenaeum#4018): `field_destination` for the address, the `pii` class destination when no rule places it; the copy-to-every-destination mirror is gone. |
| `src/athenaeum/tier0_marks.py:tier0_bounce_mark` | wl1-wl3-librarian | Writes bounce marks during tier 0. | Done (athenaeum#4018): `record_destination` for the `pii` class. |
| `src/athenaeum/corrections.py:store_pending_value` | wb08-corrections | Stores a withheld correction value on the record. | Done (athenaeum#4022): one routed destination; the vault is opened through `location_destination` (athenaeum#3526 gate lane). |
| `src/athenaeum/corrections.py:store_withheld_corrections` | wb08-corrections | Keeps allowlist-withheld values in a vault. | Done, as above. |
| `src/athenaeum/corrections.py:pending_vault_targets` | wb08-corrections | Chooses the vault targets for a correction. | Done (athenaeum#4022): refuses a placement that names several locations. |
| `src/athenaeum/corrections.py:_write_surface_record` | wb08-corrections | Local writer of a surface record. | Done (athenaeum#4022): the surface root comes from `field_destination`. |
| `src/athenaeum/corrections.py:discard_pending_value` and `src/athenaeum/corrections.py:drop_pending_value` | wb08-corrections | Delete a pending value's record section. | Done for `discard_pending_value` (athenaeum#4022). Done for `drop_pending_value` (athenaeum#3919, ruling on athenaeum#3526: move the sweep into storage): one call to `storage.remove_record_entry`, which removes the entry where the field's route names, or, when the rules have moved since the block was written, from each location a rule names. `OPEN_WRITE_LOOPS` is empty. |
| `src/athenaeum/contact_record_fold.py:fold_contact_record` | wb11-fold-repair | Folds a duplicate record and retires the loser. | Done (athenaeum#4021): `resolve_contacts_destination` returns the store's destination. |
| `src/athenaeum/contact_record_fold.py:fold_duplicate_record` and `src/athenaeum/contact_record_fold.py:settle_removed_uid_records` | wb11-fold-repair | Retire records through `retire_contact_record`. | Done (athenaeum#4021). |
| `src/athenaeum/contact_record_repair.py:apply_contact_record_repair` | wb11-fold-repair | Repairs records in place. | Done (athenaeum#4021). |
| `src/athenaeum/storage_migrate.py:plan_pii_migration` | wb21-storage-ops | Also listed in section 3: writes the excluded record. | Done (athenaeum#4023): the excluded record's place comes from `record_destination`; the record is still written with `redact_file` at the planned path. |

### 5b. Read join

| Symbol | Lane | Today | Replacement |
|---|---|---|---|
| `src/athenaeum/pii.py:assemble_excluded_read` | wb02-pii | Joins a page with its contact record on a sensitive read. | Not a location chooser (the gate finds no root-choosing call in it); athenaeum#4024 moved its callers' record lookups onto the store's read seam. |
| `src/athenaeum/pii.py:read_entity` | wb02-pii | Sensitive entity read over the contacts surface. | Done (athenaeum#4024): records are located through `records_root_for_read`. |
| `src/athenaeum/pii.py:read_entities` | wb02-pii | Batch form. | Done (athenaeum#4024), as above. |
| `src/athenaeum/pii.py:read_identifier_facts` | wb02-pii | Reads identifier facts from records. | Done (athenaeum#4024), as above. |
| `src/athenaeum/storage/routing.py:resolve_excluded_fields` | wb02-pii | Which record fields are data, per surface class. | Unchanged: it reads the declared field list and resolves no location. |
| `src/athenaeum/pii.py:vault_page_path` | wb02-pii | Path of a vault page. | Done for the delivery edges (athenaeum#4024: `mcp_server` no longer calls it). It stays public for the whole-page reads of `pii`. |

## 6. Detectors: classifier inputs to the seam (stay)

These find a private value and do nothing else. The seam calls them, or will
call them as classifier inputs. None is replaced.

| Symbol | Lane | Role |
|---|---|---|
| `src/athenaeum/sensitivity.py:classify` | none | Class detection the seam's screen uses. |
| `src/athenaeum/sensitivity.py:email_matches` | none | Email recognizer. |
| `src/athenaeum/sensitivity.py:phone_matches` | none | Phone recognizer. |
| `src/athenaeum/screening.py:screen_intake` | none | Returns the `access:` level to stamp on raw intake. |
| `src/athenaeum/screening.py:is_medical` | none | Medical-signal detector. |
| `src/athenaeum/contact_patterns.py:find_inline_emails` | wb02-pii | Email detector shared by the lint, the scrubbers and the outbound lint. |
| `src/athenaeum/pii.py:find_inline_phones` | wb02-pii | Phone detector, same consumers. |
| `src/athenaeum/pii.py:classify_contact_value` | wb02-pii | Classifies a contact value's usage. |
| `src/athenaeum/pii.py:name_field_pii_values` | wb02-pii | The name-field carve-out. |
| `src/athenaeum/pii.py:scan_corpus_pii` | wb02-pii | `lint-pii` scan. Its findings become the step 5 evidence that the seam leaks nothing. |
| `src/athenaeum/pii.py:adjudicate_corpus_pii` | wb02-pii | Splits lint findings against the allowlist. |
| `src/athenaeum/contact_patterns.py:is_pii_flagged` | wb02-pii | Reads the `pii` flag on a page. |
| `src/athenaeum/pii.py:mask_contact_address` | wb02-pii | Masks an address for display and logs. Display-only callers: `src/athenaeum/pii_attribution.py:_build_queue_item`, `src/athenaeum/retire_targets.py:plan_pageless_retirement`, `src/athenaeum/drops.py:safe_excerpt`. |
| `src/athenaeum/contact_patterns.py:detect_hard_bounce_fact`, `src/athenaeum/contact_patterns.py:detect_bounce_verdict_fact`, `src/athenaeum/pii.py:detect_do_not_email_fact` | wb02-pii | Bounce and do-not-email fact detectors over text. |
| `src/athenaeum/pii_attribution.py:_build_child_c_indexes` and `src/athenaeum/pii_attribution.py:_value_occurrences` | wb03-pii-attribution | Token detection for the attribution checks. |
| `src/athenaeum/erasure.py:classify_inference_taint` | wb09-retire-erasure | Decides a page is derivation-tainted. Keeps deciding; stops deciding where the bytes go. Becomes a classifier input in step 3. |
| `src/athenaeum/erasure.py:classify_by_provenance` | wb09-retire-erasure | Decides content is erasure-class by provenance. Same as above. |
| `src/athenaeum/erasure.py:classify_retention` | wb09-retire-erasure | Retention class from the active pack. |
| `src/athenaeum/pii_attribution.py:check_contact_attribution` | wb03-pii-attribution | Attribution verdict for a contact token. |
| `src/athenaeum/pii_verdicts.py:lookup_is_pii_verdict` | wb03-pii-attribution | Reads a recorded is-PII verdict. |
| `src/athenaeum/pii_verdicts.py:is_marked_not_pii` | wb03-pii-attribution | Reads the not-PII allowlist verdict. |
| `src/athenaeum/recompare.py:identify_pii_hazards` | wb04-pending-merges | Flags a merge proposal as a PII hazard. |
| `src/athenaeum/filing_checks.py:contact_values` | wb29-uncovered-modules | Finds addresses and phones in text for filing checks. |
| `src/athenaeum/page_description.py:_strip_contact_data` | wb13-page-structure | Cuts contact data out of a generated description before it is stored. A pre-write strip of derived text; kept, and its output is screened by the seam anyway. |
| `src/athenaeum/identity_resolution.py:_email_tokens` | wb22-subjects-owner | Email tokens for identity resolution. |
| `src/athenaeum/registry.py:_body_emails` | wb03-pii-attribution | Emails in a body for the person registry. |
| `src/athenaeum/vault_declaration.py:require_declared_vault_data` | wb21-storage-ops | Refuses undeclared vault data. A guard on the declared routes, kept. |
| `src/athenaeum/vault_grant.py:caller_vault_read_check` | none | Read-grant check for vault reads. Kept. |

## 7. Out of scope

Per the issue's Out of scope: `src/athenaeum/outbound_pii.py:redact_outbound_text`
and `src/athenaeum/outbound_pii.py:lint_outbound_text` screen text leaving the
system. The calls in `src/athenaeum/tiers.py:parse_merge_ops_response`,
`src/athenaeum/tiers.py:parse_tier3_merge`, `src/athenaeum/provider.py:_claude_cli_exit_error`,
and `src/athenaeum/provider.py:ClaudeCliClient` (`_parse_envelope`, `run_tool_loop`)
redact model output only for log lines and error messages, and
`src/athenaeum/resolutions.py:_propose_via_jev` redacts the prompt it sends to
an external decision model. Nothing any of them produces is stored. Moving
anything on disk is athenaeum#3227.

## 8. Considered and excluded (name matches with no private value)

`src/athenaeum/quiesce.py:_marker`, `src/athenaeum/live_session_guard.py:marker_path`,
`src/athenaeum/index_rebuild_marker.py:marker_path`,
`src/athenaeum/schedule.py:_no_prior_crontab_marker_path`, the citation
footnotes `src/athenaeum/footnote_markers.py:attach_markers`,
`src/athenaeum/footnote_markers.py:marker_label`,
`src/athenaeum/footnote_markers.py:render_marker` and
`src/athenaeum/footnote_markers.py:resolve_markers`,
`src/athenaeum/ephemeral.py:_marker_hits`, `src/athenaeum/drops.py:restore_drop`,
`src/athenaeum/fold_bodies.py:restore_page`,
`src/athenaeum/retire_tombstone.py:restore_text`,
`src/athenaeum/fold_migrate.py:restore_migration`,
`src/athenaeum/dimensions.py:restore_dimension`,
`src/athenaeum/access/install_key.py:_private_from_seed` and
`src/athenaeum/receipt_sealers.py:_load_private_key` (key material, not corpus
values), and the host-environment marker checks
`src/athenaeum/claude_code_adapter.py:_cursor_env_marker_present`,
`src/athenaeum/claude_code_adapter.py:_foreign_host_env_marker_present` and
`src/athenaeum/claude_code_adapter.py:_grok_env_marker_present`. None reads,
writes or routes a private corpus value.

Also read and left out, because they already sit on the seam or route no
private value: `src/athenaeum/compile_routing.py:classify_route` (which entity
page a correspondent summary belongs on, not where a private value goes);
`src/athenaeum/intake_destination.py:destination_for_entity` (asks
`storage.routing.vault_route_for_page_type`, the seam's own route, for a
whole-page vault); `src/athenaeum/erasure.py:append_redaction_ledger` (already
requires an open store).

## 9. Findings that bear on steps 2 to 5

1. **The seam's pointer is defined twice.** `sensitivity_routing.py` and
   `storage/screen.py` each define the pointer text, the discard marker and a
   `_POINTER_RE`. Step 2 has three markers to unify, not two.
2. **`sensitivity_routing` writes vault records outside the store.**
   `_route_one` calls `atomic_write_text` on a vault path it resolved itself.
   That is caller-side routing in the module whose name says it is the seam.
3. **`scrub_compiled_contact_tokens` is not an after-the-fact scrubber.** It runs
   on every tier-3 compile before the body is written. In the default (not fully
   enforced) mode it parks every removed token on the contacts surface through
   `park_suspect`; fully enforced, it also files passing tokens with
   `pii.record_contact_value`. Demoting it to a
   backfill changes behaviour unless the seam's page screen removes the same
   email and phone tokens, and today it does not: the storage package has no
   email or phone recognizer, and its screen does nothing unless value routing
   or a `storage.routes` entry is configured (`src/athenaeum/storage/screen.py:rules_configured`,
   `src/athenaeum/storage/screen.py:routing_enabled`). **Operator ruling
   (athenaeum#3526):** prove, by test, that the store's screen removes the same
   tokens from a compiled page, extending the screen until it does, and only
   then demote the scrubber.
4. **Three writers keep a warn-and-keep fallback.** When off-corpus is not
   configured, `merge._route_merged_entry_write` writes the tainted page into
   the ordinary corpus with an `erasure-taint-not-routed` warning,
   `answer_ingest.ingest_answers` writes the tainted answer into ordinary raw intake
   with the same warning, and `decay_sweep._apply_off_corpus_routing` logs an
   error and leaves the erasure-class page in the corpus. **Operator ruling
   (athenaeum#3526): refuse.** A tainted or erasure-class write with off-corpus
   unconfigured is refused, in all three places. Step 3 removes the fallback;
   this is a deliberate, user-visible behaviour change for deployments without
   off-corpus, and step 3 carries a release-notes line for it.
5. **Two of the four named scrubbers are CLI-only.** `scrub_pending_merges` and
   `_scrub_merge_sidecar` run only from commands; the compile pair in finding 3
   runs on every compile.

## 10. Proposed split of steps 2 to 5

Cut along storage-wave lanes so no child collides with a parallel lane. Order
is by dependency.

1. **Privacy seam (2/5): one marker module and parser.** Scope:
   `storage/screen.py` (or a new `storage/markers.py`), `sensitivity_routing.py`
   (pointer and parser copies), `storage_migrate.py` (`INLINE_REDACTION_MARKER`),
   `pending_merges_pii.py` (`_redact`), `pii_restore.py` (parser). Tests:
   `tests/test_single_marker_vocabulary.py`. Lanes wb21, wb04, wb03. First:
   steps 3 and 5 depend on one parser.
2. **Privacy seam (3a/5): sensitivity_routing onto the facade.** Scope:
   `sensitivity_routing.py`, `remember.py` (`remember_write`),
   `raw_screening.py`, `librarian.py` and `batch.py` (the two
   `screen_raw_for_compile` calls). Removes the direct vault writes. Lanes wb21,
   wb05, wb28, wl1-wl3, wb23. After 1.
3. **Privacy seam (3b/5): erasure taint and provenance as classifier inputs.**
   Scope: `storage/screen.py` (the refusal lives in the seam), `merge.py`,
   `answer_ingest.py`, `decay_sweep.py`, `retire_targets.py`, `verdicts.py`,
   `pii_verdicts.py`, `off_corpus.py`. Builds the finding 4 ruling, refuse: a
   tainted or erasure-class write with off-corpus unconfigured is refused at
   all three fallbacks (`merge._route_merged_entry_write`,
   `answer_ingest.ingest_answers`, `decay_sweep._apply_off_corpus_routing`), never
   written to the ordinary corpus. Tests:
   `tests/test_no_caller_side_routing.py`, `tests/test_erasure.py`,
   `tests/test_erasure_wiring.py`, and a refusal test that writes tainted
   content with off-corpus unconfigured and asserts the write is refused and
   nothing lands in the corpus. Adds a CHANGELOG `[Unreleased]` line for the
   behaviour change. After 2.
4. **Privacy seam (4a/5): contact-field writes through declared routes.** Scope:
   `pii.py` write functions, `corrections.py`, `librarian.py` contact writers,
   `contact_record_fold.py`, `contact_record_repair.py`, `pii_attribution.py`
   (`park_suspect` and the two `place_contact_value`
   callers), `_cmd_attribution.py`, `contact_index_cache.erase_contact_record`,
   `retire_targets._apply_contacts`, `storage_migrate.py` record write. Lanes
   wb02, wb08, wl1-wl3, wb11, wb03, wb27, wb17, wb09, wb21. Probably needs
   a further split by caller family (more than fifteen `contacts_surface_root`
   callers). After 3. **Done** (athenaeum#4018, athenaeum#4019, athenaeum#4020,
   athenaeum#4021, athenaeum#4022, athenaeum#4023), gated by `tests/test_no_caller_side_routing.py`.
   The last open loop, `corrections.py:drop_pending_value` (section 5a), is now one
   store call, `storage.remove_record_entry` (athenaeum#3919).
5. **Privacy seam (4b/5): contact-field read join through the facade.** Scope:
   `pii.py` read functions, `mcp_server.py` sensitive reads. After 4. **Done** (athenaeum#4024).
6. **Privacy seam (5/5): scrubbers to backfills.** Moved to the post-0.36.0 classification epic (athenaeum#3997). Not part of 0.36.0 (operator ruling, 2026-12-15). The two sub-steps below stay as the plan for that epic, in order:
   - **6a, prove then extend (first).** Per the finding 3 ruling, write the test
     that a compiled page carrying an email and a phone number, put through the
     store, comes out without them. It fails today: the storage package has no
     email or phone recognizer, and the screen does nothing without routes
     configured. Extend the seam (a contact-value recognizer in `storage/`, and
     the route or default that makes the screen run on compiled pages) until it
     passes. Scope: `storage/screen.py` and the storage routing it needs.
   - **6b, demote.** Only after 6a is green: `pending_merges_pii.py`,
     `_cmd_storage.py` (`_scrub_merge_sidecar`), `_cmd_merges.py`,
     `pii_attribution.py` (`scrub_compiled_contact_tokens`; its attribution
     parking stays) and `tiers.py` (`_scrub_prose_compile_body`). Tests:
     `tests/test_scrubbers_are_backfills.py`.
