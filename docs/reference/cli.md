# CLI Reference

This page is GENERATED from `athenaeum.cli.build_parser()`'s real `argparse` tree by `scripts/gen_cli_reference.py` — do not hand-edit it. CI (`tests/test_generated_docs_parity.py`) regenerates it and fails the build on any diff. To change an entry, change the subcommand's own `add_argument(...)` call in its owning module and regenerate:

```
python scripts/gen_cli_reference.py
```

The `athenaeum-witness` console script is not documented here: it comes from the separate `athenaeum-witness` distribution (the `witness` extra), which documents its own commands. Every `athenaeum` subcommand is registered top-level on one `parser.add_subparsers()` in `cli.py` — there is no `query` group. The following top-level commands (`access`, `access`, `access`, `attribution`, `authority`, `axiom`, `calibration`, `decisions`, `dedupe`, `description`, `dimensions`, `drops`, `entity`, `intake`, `keys`, `measure`, `memory-class`, `owner`, `privacy`, `provenance`, `push-metrics`, `receipts`, `recompile`, `relevance-policy`, `schedule`, `schema`, `storage`, `store`, `store`, `triage`, `verdicts`, `writers`) have their own nested sub-subcommands, listed under their own section below.

## Command index

- [`athenaeum access`](#athenaeum-access) (group) — Access decisions: 'access migrate' writes the first policy from today's settings; 'access log verify' checks the tamper-evident decision log; 'access log export-head' prints its head hash; 'access break-glass' manages emergency read grants.
- [`athenaeum access break-glass`](#athenaeum-access-break-glass) (group) — Time-boxed, audited, read-only emergency grants (an act for a holder of break-glass, from a local channel only).
- [`athenaeum access break-glass grant`](#athenaeum-access-break-glass-grant) (command) — Let a principal read one store until the grant expires.
- [`athenaeum access break-glass list`](#athenaeum-access-break-glass-list) (command) — List break-glass grants and whether each is in force.
- [`athenaeum access break-glass revoke`](#athenaeum-access-break-glass-revoke) (command) — End a break-glass grant now.
- [`athenaeum access log`](#athenaeum-access-log) (group) — The hash-chained access decision log.
- [`athenaeum access log archive`](#athenaeum-access-log-archive) (command) — Rotate and archive both access ledgers past their bounds; dry run unless --apply.
- [`athenaeum access log export-head`](#athenaeum-access-log-export-head) (command) — Print the chain's sealed head hash; exit 3 if unsealed rows follow it.
- [`athenaeum access log reseal`](#athenaeum-access-log-reseal) (command) — Seal unsealed rows and remove a torn line; dry run unless --apply.
- [`athenaeum access log verify`](#athenaeum-access-log-verify) (command) — Walk a chain; exit 1 and name the seq where it first breaks if a row was edited or deleted (a row edited in canonical form shows at the row after it); exit 3 if it is intact but has unsealed rows.
- [`athenaeum access migrate`](#athenaeum-access-migrate) (command) — Write the first access: policy from today's settings, without widening any read.
- [`athenaeum attribution`](#athenaeum-attribution) (group) — Read and answer parked contact-value attribution suspects. `show` prints one suspect through the excluded-surface read gate (the only place a raw contact value is shown); `place` files a human answer through the placement executor.
- [`athenaeum attribution ack-observe-report`](#athenaeum-attribution-ack-observe-report) (command) — Acknowledge one contact-surface-lint --attribution observe report as clean, for the `auto` preflight (design §9.3).
- [`athenaeum attribution place`](#athenaeum-attribution-place) (command) — File a human answer for one parked suspect through the placement executor, with decided_by: human and no calibrated probability.
- [`athenaeum attribution show`](#athenaeum-attribution-show) (command) — Print one parked suspect, including its raw contact value. This is the sanctioned read for that value.
- [`athenaeum audit`](#athenaeum-audit) (command) — Read-and-reason audit pass over wiki pages: stamps last_audited/audit_version, fills determinable valid_from/valid_until/claimed_scope. Dry-run by default; --apply writes.
- [`athenaeum authority`](#athenaeum-authority) (group) — Authority manifest: detect + convert memories that duplicate a live source (skill file, code path, config) into pointer stubs.
- [`athenaeum authority convert`](#athenaeum-authority-convert) (command) — Convert ONE page into a one-line pointer stub for a given manifest source. Default is dry-run; --apply writes the file. Scoped to a single --page; never walks the corpus.
- [`athenaeum authority lint`](#athenaeum-authority-lint) (command) — List wiki pages that duplicate a manifest-listed authoritative source. READ-ONLY — never mutates wiki/.
- [`athenaeum axiom`](#athenaeum-axiom) (group) — Axiom governance: explicit human-approved promotion/demotion of memory_class: axiom pages, plus the assignment audit.
- [`athenaeum axiom demote`](#athenaeum-axiom-demote) (command) — Record a human-approved axiom demotion for a wiki page slug.
- [`athenaeum axiom list`](#athenaeum-axiom-list) (command) — Assignment audit: every slug's current status + full promote/demote history (when/why/by-whom).
- [`athenaeum axiom promote`](#athenaeum-axiom-promote) (command) — Record a human-approved axiom promotion for a wiki page slug.
- [`athenaeum bounce-contract`](#athenaeum-bounce-contract) (command) — Check whether a candidate raw-intake note would be recognized by the Tier-0 hard-bounce gate, before submitting it. Read-only, offline, deterministic.
- [`athenaeum calibration`](#athenaeum-calibration) (group) — Tier-audit calibration: per-tier sampled/reviewed/overturned summary, and record a human confirm/overturn of an audit item.
- [`athenaeum calibration close-not-applicable`](#athenaeum-calibration-close-not-applicable) (command) — Close pending default_acceptance audit items as not applicable (dry run unless --apply); they then count toward no rate.
- [`athenaeum calibration review`](#athenaeum-calibration-review) (command) — Record a human confirm/overturn of a sampled audit item.
- [`athenaeum calibration summary`](#athenaeum-calibration-summary) (command) — Per-tier calibration counts (sampled / reviewed / overturned). The default_acceptance tier is retired: human answers are no longer sampled, so any default_acceptance rows are historical.
- [`athenaeum claims`](#athenaeum-claims) (command) — Detect claims restated across distinct wiki entities (read-only). Default --find prints a YAML report.
- [`athenaeum codex-context`](#athenaeum-codex-context) (command) — Write a periodic Athenaeum knowledge snapshot for OpenAI Codex (Tier-2 static context file)
- [`athenaeum compile`](#athenaeum-compile) (command) — Recompile a historical wiki snapshot as-of a past date into a scratch --out dir (compile-as-of). Distinct from the read-time `recall/reindex --as-of` filter — this re-runs the C3 blend so members expired now but valid then are re-included. Deterministic (no LLM); never mutates the live wiki or raw tree. The export is not checked for private values: do not share or sync it as it is.
- [`athenaeum contact-surface-lint`](#athenaeum-contact-surface-lint) (command) — Read-only contact-surface report: page-less records, shared values, and observed-source mismatches. --attribution adds a report-mode attribution backfill; --attribution --escalate adds the shadow escalation sweep. Prints counts and uids only, never a value.
- [`athenaeum context`](#athenaeum-context) (command) — Build one sidecar context envelope (ranked candidates + rendered text) for a prompt — the agent-neutral core
- [`athenaeum convergence`](#athenaeum-convergence) (command) — Quarterly self-tuning-loop convergence report: supply (dimension-proposal approvals) vs. demand (unregistered-dimension signal), labelled convergence/abandonment/cyc_failure_mode/insufficient_data.
- [`athenaeum correct-notes`](#athenaeum-correct-notes) (command) — Move or drop individual Notes lines on a person/company page, e.g. lines misfiled onto a first-name match-magnet page, or drop a whole ## section by its section_id. Default is APPLY: every bullet/section id and move target in --batch is resolved against one snapshot of the page, and the whole batch is written only when every record resolves. --dry-run reports counts only and changes nothing. Makes no LLM call.
- [`athenaeum corrections-trust-dryrun`](#athenaeum-corrections-trust-dryrun) (command) — Experimental (may change or be dropped without a deprecation cycle; the trust-graph design is under reconsideration). Read-only: list every tier-0 field correction whose verdict would change if librarian.source_trust_edges were enabled. Never mutates the store; works with the flag off.
- [`athenaeum decay-sweep`](#athenaeum-decay-sweep) (command) — Archive expired bucket:daily wiki pages. Default is dry-run (prints kill-list + retained-list); --apply git-archives the kill-list in a two-commit pair and rebuilds the recall index.
- [`athenaeum decisions`](#athenaeum-decisions) (group) — One unified 'human decisions needed' list — pending questions AND merges, each tagged by type, every item framed with its reversibility class, proposed default and response schema. Modes: list, next, count, scan-retractions, raise-confirmation, answer, budget, digest, review, challenge-coordinate, migrate, revalidate, recompare, scrub-pii, propose-fold, provenance, unfold.
- [`athenaeum decisions answer`](#athenaeum-decisions-answer) (command) — Answer one queue item with a JSON object, validated against that item's published response_schema. Refuses a schema-invalid answer without writing anything.
- [`athenaeum decisions budget`](#athenaeum-decisions-budget) (command) — Report the five effort-budget figures (items/day, per-item context size distribution, decision time p50/p95, p95 item age, queue depth trend) and flag a sustained breach prominently.
- [`athenaeum decisions challenge-coordinate`](#athenaeum-decisions-challenge-coordinate) (command) — Take back a previously answered coordinate decision: puts back the values the answer replaced, removes the ones it added, reopens every verdict that read them, and takes back what those verdicts wrote. What somebody changed since is left alone and named. Exits with 1 when something is left to undo; run it again then.
- [`athenaeum decisions count`](#athenaeum-decisions-count) (command) — Print the decisions a person can answer (`N decisions pending (Q questions, M merges; oldest Xd)`), then any not offered, held or unanswerable.
- [`athenaeum decisions digest`](#athenaeum-decisions-digest) (command) — One-screen poll surface: pending/held counts, per-type surfacing caps and the few decisions worth answering now. Makes no model call.
- [`athenaeum decisions list`](#athenaeum-decisions-list) (command) — List pending decisions, oldest first; held ones last.
- [`athenaeum decisions migrate`](#athenaeum-decisions-migrate) (command) — Materialize every pending-merge and pending-question record (resolved and unresolved alike) into the unified-schema mirror, id and disposition unchanged. Idempotent; never touches the legacy files or approves/rejects/answers anything.
- [`athenaeum decisions next`](#athenaeum-decisions-next) (command) — Show the oldest pending decision (single block).
- [`athenaeum decisions pending-answers`](#athenaeum-decisions-pending-answers) (command) — Read-only: list unapplied answer files already on disk for a decision id or a page, with timestamp and verdict. Never mutates.
- [`athenaeum decisions propose-fold`](#athenaeum-decisions-propose-fold) (command) — Propose folding one or more source pages INTO a named canonical page. Derives merge_target_name from the canonical page's `name:` and write_kind from the corpus — no hand-built proposal. Dry-run by default; --apply to queue.
- [`athenaeum decisions provenance`](#athenaeum-decisions-provenance) (command) — List EXECUTED merges from `wiki/_merge_provenance.jsonl` — which source pages each merge relied on.
- [`athenaeum decisions raise-confirmation`](#athenaeum-decisions-raise-confirmation) (command) — File a NEW agent-raised 'implemented X without Y, confirm?' item into the pending-decisions queue — the CLI counterpart of the MCP raise_decision tool's kind="confirmation" path.
- [`athenaeum decisions recompare`](#athenaeum-decisions-recompare) (command) — Re-run the five-verdict comparator over every unresolved merge proposal and record a verdict per source pair in the verdict ledger. Dry-run by default; --apply writes to the LEDGER only — this command never approves, rejects, or archives a proposal, and PII-hazard proposals always route to a human regardless of verdict. --apply acquires the run lock and exits 75 if another process already holds it.
- [`athenaeum decisions revalidate`](#athenaeum-decisions-revalidate) (command) — Re-validate existing unresolved merge proposals against the CURRENT suppression gate and archive stale ones, and retire coordinate items and comparator questions that name a tombstone. Dry-run by default; pass --apply to write. With queue items to retire, --apply exits 75 and changes nothing while another run holds the lock.
- [`athenaeum decisions review`](#athenaeum-decisions-review) (command) — Interactive terminal loop over the digest's actionable decisions: numbered options, recommended first, skip/quit; answers are recorded with channel cli/tty and the shown fingerprint. Needs a TTY on stdin (exit 2 otherwise).
- [`athenaeum decisions revoke-merge-rejection`](#athenaeum-decisions-revoke-merge-rejection) (command) — Revoke a merge_rejected_with link between two pages — the explicit operator action that reverses a prior `resolve_merge(reject)` ruling. Dry-run by default; --apply to write.
- [`athenaeum decisions scan-retractions`](#athenaeum-decisions-scan-retractions) (command) — Flag any completed merge that relied on a now-retracted source for human review. Idempotent; never unmerges.
- [`athenaeum decisions scrub-pii`](#athenaeum-decisions-scrub-pii) (command) — Take private values out of the files of the review queue: pending questions and their archive, the drop log, refused pages and merge-proposal bodies. No model is called and no question or merge is decided. A dry run gives counts; --apply writes.
- [`athenaeum decisions unfold`](#athenaeum-decisions-unfold) (command) — Reverse a fold or a supersession: restore a folded page, or a superseded page with the contested flags, the question and the ruling of the answer that retired it. The ruling and the answer behind a fold are taken back with it. Dry-run by default; --apply to write. Exits 1 and names what is left when something could not be undone: part of a supersession (run it again to go on), a page that only got a question because its canonical page changed, a link that two folds share, or contact records that cannot be told apart (run it again when that is settled).
- [`athenaeum decompose-page`](#athenaeum-decompose-page) (command) — Redistribute an aggregate page's per-entity facts onto the company/person pages they concern, then rewrite the page itself. Default is dry-run: it writes a JSON report to --report and changes nothing. --apply attaches the facts and rewrites the source page, and refuses outright while any bullet is unresolved, sourceless or ambiguously sourced without a ruling in --resolutions. Makes no LLM call.
- [`athenaeum dedupe`](#athenaeum-dedupe) (group) — Find or merge duplicate wiki entries.
- [`athenaeum dedupe persons`](#athenaeum-dedupe-persons) (command) — Person-wiki dedupe (shared strong identifier, LinkedIn URL or Google contact id, or exact name). --find prints a YAML report; --apply reads it and merges the HIGH pairs. Pages that share an id but whose names only partly agree are REVIEW, merged only with `approved: true` in the report; with no word in common they are WRONG_ID, never merged.
- [`athenaeum dedupe wiki-pages`](#athenaeum-dedupe-wiki-pages) (command) — Cluster concept/reference/principle wiki pages and propose merges for near-duplicate topics. Writes idempotent proposals to wiki/_pending_merges.md; --dry-run previews without writing.
- [`athenaeum demo`](#athenaeum-demo) (command) — Open the recall viewer for the current Claude session — resolves the session id, picks a free port, and opens a browser.
- [`athenaeum description`](#athenaeum-description) (group) — Page-summary maintenance: backfill the one-line description: frontmatter the recall hook injects.
- [`athenaeum description backfill`](#athenaeum-description-backfill) (command) — Write description: onto pages that lack it — batched LLM summaries through the 'classify' knob, or --mechanical for a zero-LLM opening-paragraph derivation. Dry-run unless --apply. Never overwrites an existing value. Resumable: re-run to continue.
- [`athenaeum dimensions`](#athenaeum-dimensions) (group) — Dimension registry: show a claim's coordinates or compare two claims' coordinates axis-by-axis.
- [`athenaeum dimensions compare`](#athenaeum-dimensions-compare) (command) — Compare two wiki pages' coordinates axis-by-axis, one relation per dimension.
- [`athenaeum dimensions show`](#athenaeum-dimensions-show) (command) — Show one wiki page's coordinates across every registered dimension.
- [`athenaeum disable`](#athenaeum-disable) (command) — Turn athenaeum's background work off (compile, detectors, recall, notifications). Reversible with 'athenaeum enable'.
- [`athenaeum doctor`](#athenaeum-doctor) (command) — Read-only health check of an athenaeum install — package version, interpreter, MCP registration, hooks, LLM key mode, search index, last compile time, and (storage_layout) whether [`athenaeum storage migrate`](#athenaeum-storage-migrate) has data to move before [`athenaeum run`](#athenaeum-run) will start. Exits non-zero on any failed check.
- [`athenaeum drain`](#athenaeum-drain) (command) — Supervised API+batch drain of the raw-intake backlog (cost-guarded)
- [`athenaeum drops`](#athenaeum-drops) (group) — Inspect and recover from the drop ledger -- raw files the last run consumed without creating or updating anything. 'list' shows recent drops; 'restore <ref>' re-queues one as raw intake.
- [`athenaeum drops list`](#athenaeum-drops-list) (command) — List recorded drops, newest first.
- [`athenaeum drops restore`](#athenaeum-drops-restore) (command) — Re-queue a dropped raw file's recorded content as fresh raw intake.
- [`athenaeum enable`](#athenaeum-enable) (command) — Undo 'athenaeum disable' — restore all background work.
- [`athenaeum entity`](#athenaeum-entity) (group) — One-call read of a SINGLE entity's page by uid, for any entity class, with an explicit --include-sensitive flag (default off). The generic form of `person`; prints the same JSON object shape.
- [`athenaeum entity rename`](#athenaeum-entity-rename) (command) — Rename a wiki page by uid: sets name:, records the previous name in aliases: (deduplicated), refreshes the recall index, and writes a provenance record. Dry-run by default; --apply writes.
- [`athenaeum enumerate`](#athenaeum-enumerate) (command) — Enumerate every entity of a declared type matching field predicates — no query text.
- [`athenaeum explain-routing`](#athenaeum-explain-routing) (command) — Read-only preview: resolved provider/model/batch/price per model knob. Prints what 'athenaeum run' would actually use for this athenaeum.yaml + environment -- no LLM call, no file processed, no routing behavior changed.
- [`athenaeum fold-lint`](#athenaeum-fold-lint) (command) — Read-only check of the two fold-graph invariants: the folded_into graph is acyclic, and every fold set has exactly one live canonical page.
- [`athenaeum fold-migrate`](#athenaeum-fold-migrate) (command) — One-time migration: move the bodies of existing fold tombstones and the draft bodies of archived merge blocks into the undo area, leaving the redirect stub and the decision record. Dry run by default.
- [`athenaeum import-memory`](#athenaeum-import-memory) (command) — Opt-in: discover existing Claude Code memory across projects and offer to compile it. Off by default — nothing is read without an explicit yes, and only the projects you select.
- [`athenaeum ingest`](#athenaeum-ingest) (command) — Compile new/changed raw intake into the wiki on demand. --incremental (default) compiles only files new/changed since the last ingest; --full recompiles. When a compile ran, the one-line JSON summary carries phase_durations: each librarian phase the run reached, with wall_s and cpu_s (process-wide CPU seconds), in run order, including a run stopped early by its deadline. The summary's new_or_changed counts compile intake only: raw files not yet in the ingest stamp, leaving out raw/answers/ (decision-answer records, applied in place and never compiled) and any directory listed in librarian.non_intake_sources; a second run with no new compile intake reports 0. A file no phase will compile is not counted: it is counted by reason under set_aside (reasons: no-source-directory, nested-too-deep, compiled-exempt, unsupported-format, unclaimed, stuck, never-ingest, not-auto-memory, not-store-intake, policy-excluded) and logged once; policy-excluded files are counted again when the config, never-ingest classes or relevance policy change. Files still waiting are counted by owner under waiting. athenaeum status and doctor show the set-aside counts.
- [`athenaeum ingest-answers`](#athenaeum-ingest-answers) (command) — Ingest answered pending questions from _pending_questions.md. The summary ends with a Timing: line (total elapsed seconds); without --quiet, a progress line goes to stderr at least once a minute. Holds the run lock for the whole pass, so a run started meanwhile waits or exits 75. A pass with nothing to write takes time in proportion to the pending-questions file, plus one listing of the wiki (and one read of it when an answered correction names a page): seconds, or a few minutes on a very large wiki
- [`athenaeum ingest-merges`](#athenaeum-ingest-merges) (command) — Archive resolved pending merges from wiki/_pending_merges.md
- [`athenaeum init`](#athenaeum-init) (command) — Initialize a new knowledge directory
- [`athenaeum intake`](#athenaeum-intake) (group) — Read-only checks on raw intake files. Modes: check, unrecognised.
- [`athenaeum intake check`](#athenaeum-intake-check) (command) — Say whether the raw files a producer wrote will be recognised by the compile run, and which of their page types and fields this deployment does not know. Exit 1 on any error, 2 if it cannot run.
- [`athenaeum intake unrecognised`](#athenaeum-intake-unrecognised) (command) — List the raw files that no compile run takes, with their names. A question about them has an id for each one that belongs, or may belong, in a private place.
- [`athenaeum keys`](#athenaeum-keys) (group) — Show, rotate or revoke this installation's signing key. The key is made on first use; its fingerprint is the installation id.
- [`athenaeum keys revoke`](#athenaeum-keys-revoke) (command) — Mark this installation's key revoked locally; it will not sign again.
- [`athenaeum keys rotate`](#athenaeum-keys-rotate) (command) — Make a new installation key and record the change, signed by the old and the new key. The old public key is kept so earlier signatures still verify.
- [`athenaeum keys show`](#athenaeum-keys-show) (command) — Print the full installation key fingerprint.
- [`athenaeum machine-local-check`](#athenaeum-machine-local-check) (command) — Read-only: list machine-local files (per the artifact registry) that a shared repository tracks. Exit 2 when one is found. Changes nothing.
- [`athenaeum measure`](#athenaeum-measure) (group) — v6 memory-model measurement pack: shadow-mode complete-linkage population, backlog price sheet, ordinary-night steady-state table, C4-vs-comparator shadow parity, coordinate-coverage.
- [`athenaeum measure backlog-price`](#athenaeum-measure-backlog-price) (command) — Backlog price sheet with a decision-inflow sensitivity table.
- [`athenaeum measure coordinate-coverage`](#athenaeum-measure-coordinate-coverage) (command) — Read-only, zero-spend per-type dimension-coverage counts (subject/claimed_scope/valid_from/valid_until), plus an optional Gate 1 subject relation distribution over a subject-population report's pairs and/or a raw auto-memory clusters file's within-cluster pairs. Builds no LLM client.
- [`athenaeum measure ordinary-night`](#athenaeum-measure-ordinary-night) (command) — Ordinary-night steady-state table: measured load + amortized comparator-regime assumptions vs the nightly call/wall-clock budgets.
- [`athenaeum measure push-floor-sweep`](#athenaeum-measure-push-floor-sweep) (command) — Read-only, zero-spend offline sweep of candidate push relevance floors against a recall-metrics gold set and a push-ledger file. For each backend, population (interactive/headless, from the session transcript's entrypoint) and floor it reports required-page coverage, pushed-irrelevant share (by cause with --causes) and pushed tokens per push, each with a session-cluster interval, and names the strictest floor that loses no gold 'required' page the unfloored push delivered. Output is counts, rates and floor values only.
- [`athenaeum measure shadow-linkage`](#athenaeum-measure-shadow-linkage) (command) — Shadow-mode complete-linkage cluster population over the live wiki store: embeddings only, zero LLM calls, read-only.
- [`athenaeum measure shadow-parity`](#athenaeum-measure-shadow-parity) (command) — Run the C4 detector and the cluster comparator over the SAME corpus and report their verdict agreement matrix + call multiplier.
- [`athenaeum memory-class`](#athenaeum-memory-class) (group) — Memory-taxonomy class maintenance: backfill the memory_class: frontmatter axis across the wiki.
- [`athenaeum memory-class backfill`](#athenaeum-memory-class-backfill) (command) — Assign memory_class: to pages that lack it — deterministic type-rule map, plus an optional classifier pass over the residual. Dry-run unless --apply. Never overwrites an existing value and never mints 'axiom'.
- [`athenaeum outbound-lint`](#athenaeum-outbound-lint) (command) — Scan outbound-destined text for PII (emails/phones) before it ships; flag findings (default) or --redact them. Offline, deterministic.
- [`athenaeum owner`](#athenaeum-owner) (group) — Manage the knowledge-base owner identity. 'set' creates the owner's person page and records owner.uid.
- [`athenaeum owner set`](#athenaeum-owner-set) (command) — Create the owner's person page and record owner.uid and aliases in athenaeum.yaml. Idempotent; never asks for or writes an email or phone.
- [`athenaeum pii-restore`](#athenaeum-pii-restore) (command) — Anchored PII-restore: recover non-PII tokens a [contact redacted -> excluded surface] marker replaced, via rename-following and retro-filename history lookup. Default is dry-run; pass --apply to write fixes.
- [`athenaeum privacy`](#athenaeum-privacy) (group) — Values the privacy rules flag: decide about those pages already have, take an answer back, and see which page writes were held. No value is printed unless you ask `withhold` for it.
- [`athenaeum privacy holds`](#athenaeum-privacy-holds) (command) — The page writes held on this machine because a value was not decided, by page and rule, newest first, and how many withheld values nobody has decided about.
- [`athenaeum privacy prune`](#athenaeum-privacy-prune) (command) — Remove the private record of a withheld value that nothing points to any more, after a wait. Counts only, unless --apply is given.
- [`athenaeum privacy scrub`](#athenaeum-privacy-scrub) (command) — For pages compiled before the check before a write: take email addresses and phone numbers off them and keep each off the wiki. Asks no model. Leaves what you said is not private. Counts only, unless --apply is given.
- [`athenaeum privacy settle`](#athenaeum-privacy-settle) (command) — Have the librarian decide about the flagged values on pages that are already there. Each of them that you have not cleared moves to its private place and a pointer stays, also when the librarian is not sure or calls it harmless.
- [`athenaeum privacy withhold`](#athenaeum-privacy-withhold) (command) — Take a value off a page again after you answered `not private`. Lists what is cleared on the page; you pick by number and type yes. Needs a terminal. Asks no model.
- [`athenaeum provenance`](#athenaeum-provenance) (group) — Read-only provenance-ledger lookups. `adapter --uid <uid>` prints which adapter/source produced a compiled page, from the adapter-provenance ledger.
- [`athenaeum provenance adapter`](#athenaeum-provenance-adapter) (command) — Print the adapter-provenance ledger row(s) recorded for one compiled page uid -- source, source_object_id, raw_ref, and the captured adapter fields -- or say none were recorded.
- [`athenaeum push-metrics`](#athenaeum-push-metrics) (group) — Push-precision + coverage baseline: compute/record the precision snapshot, sample sessions for a human-reviewed coverage-audit worksheet, record a single hook-path push, stream the documented NDJSON tail contract over the ledgers, and sample/score the `used` heuristic against human labels.
- [`athenaeum push-metrics baseline`](#athenaeum-push-metrics-baseline) (command) — Compute precision + coverage over a window; write the dated snapshot to docs/measurements/memory-model-measurements.md. Refuses to write (exit 1) when the window has zero reference-determination records. See --dry-run to inspect without writing.
- [`athenaeum push-metrics coverage-audit`](#athenaeum-push-metrics-coverage-audit) (command) — Sample N sessions' push records into a worksheet of the structural facts hash-only records support (candidate-pool size, tier/scope concentration, filter removal, policy-set bounds) — never a per-candidate marking or a measured miss rate.
- [`athenaeum push-metrics follow-through`](#athenaeum-push-metrics-follow-through) (command) — Per-pushed-page classification: joins the push ledger to the pushing sessions' own transcripts and reports, in counts and rates only (no session ids, page ids, page text or query text), whether each pushed page was opened afterward (via recall/read_entity/a file read), cited without opening, neither, or opened in a session that never pushed it. Only an open AFTER the push counts as following it. No model calls. Segmented by session length (user turns) and by interactive-vs-headless, a launch-surface proxy read from the transcript 'entrypoint' field (see athenaeum.follow_through's module docstring).
- [`athenaeum push-metrics liveness`](#athenaeum-push-metrics-liveness) (command) — Read-only assertion: PASS if any of the most recent --window rows is sidecar-tagged, FAIL (exit 1) if --window rows exist and none is, INCONCLUSIVE (exit 0) if fewer than --window rows are recorded (including an absent ledger).
- [`athenaeum push-metrics pull-diagnosis`](#athenaeum-push-metrics-pull-diagnosis) (command) — Per turn window that received a proactive push: how often the agent pulled, from athenaeum (recall/read_entity calls) or from native auto-memory (a read of a topic file under projects/<scope>/memory/), and whether the recall tool was deferred behind tool search or its server failed. Counts and rates only (no session ids, page ids, paths or text); no model calls; read-only.
- [`athenaeum push-metrics record`](#athenaeum-push-metrics-record) (command) — Record one hook-path push: the fire-and-forget entry point the per-turn UserPromptSubmit recall hook calls with the session id and the ids it actually injected. Writes a push record tagged source=hook, distinct from an explicit MCP `recall` push (no source key) and the [`athenaeum context`](#athenaeum-context) sidecar adapter (source=sidecar). Always exits 0 — see this subcommand's own docstring.
- [`athenaeum push-metrics sample-for-labelling`](#athenaeum-push-metrics-sample-for-labelling) (command) — Stratified sample of pushed pages, by session-length bucket and population, written as a labelling-ready JSONL worksheet. Tooling only — never fills in the relevant/changed_work judgments itself.
- [`athenaeum push-metrics score-used`](#athenaeum-push-metrics-score-used) (command) — Score the `used` heuristic (push_metrics.determine_references) against a human-labelled file: precision, recall, and the relevant/irrelevant breakdown of unused pushes, with Wilson confidence intervals.
- [`athenaeum push-metrics tail`](#athenaeum-push-metrics-tail) (command) — Stream NDJSON — one object per push record and per reference-determination record, newest-last. Read-only; never mutates the ledgers. See 'push-metrics tail — the public NDJSON contract' in https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/configuration.md for the documented --json record shape, schema version, and compatibility note.
- [`athenaeum quarantine`](#athenaeum-quarantine) (command) — Quarantine maintenance. 'requeue' releases legacy one-shot quarantine entries (LLM-call / wall-clock bound, no attempt history) back into raw/ so they run under the retry schedule; 'release --id <id>' releases any one pending record (legacy or scheduled). Dry-run unless --apply.
- [`athenaeum query-topics`](#athenaeum-query-topics) (command) — Extract substantive search topics from a prompt (Haiku). Used by the UserPromptSubmit hook to rewrite queries before FTS5/vector search. Prints one topic per line to stdout; empty output means fall back to the caller's built-in extractor.
- [`athenaeum quiesce`](#athenaeum-quiesce) (command) — Pause `ingest --if-triggered` without touching the run lock: --for/--reason sets a sentinel, --release clears it, --status reads it. A cooperative alternative to `launchctl bootout` for corpus write lanes.
- [`athenaeum raised-from-lint`](#athenaeum-raised-from-lint) (command) — Read-only: list every page whose raised_from provenance block is malformed, or whose raise: source disagrees with it.
- [`athenaeum recall`](#athenaeum-recall) (command) — Search the wiki from the shell (one tab-separated hit per line)
- [`athenaeum receipts`](#athenaeum-receipts) (group) — Seal, verify and anchor the transcript-receipt ledger. `seal` signs every unsealed line range and needs the configured signing key to be reachable; `verify` checks every seal against the live ledger and needs only the public key; `anchor` externally timestamps every changed partition and mirrors the anchor records off-machine, and needs the run lock; `attest-readout` reports witnessed hits and every provenance miss as an incident, read-only. Output is partitions, line ranges, counts and enum labels only, never receipt content.
- [`athenaeum receipts anchor`](#athenaeum-receipts-anchor) (command) — Anchor every receipt partition that changed since its own last anchor and the witness chain head, upgrade pending OpenTimestamps proofs, and mirror the anchor records into wiki/_witness_anchors/ so they leave the machine with the pushed knowledge repo. Takes the run lock; needs no signing key. The nightly run does this itself at the end of its run.
- [`athenaeum receipts attest-readout`](#athenaeum-receipts-attest-readout) (command) — Report witnessed hits and every provenance miss as an incident, from the receipt ledger and the witness index only. Also reports the unsigned-line count, anchor coverage, the witness hook errors by class, errno and step, and the session-close deficit. Read-only: no key, no run lock. Exits 5 when any incident exists; there is no tolerated miss rate and no window beyond --since.
- [`athenaeum receipts seal`](#athenaeum-receipts-seal) (command) — Sign every unsealed range in every receipt partition. Requires a reachable signing key, so this is a supervised or batched step rather than part of the nightly run.
- [`athenaeum receipts verify`](#athenaeum-receipts-verify) (command) — Report unsealed ranges and seals that no longer verify, by partition and line range. Needs only the public key.
- [`athenaeum recompile`](#athenaeum-recompile) (group) — Page-recompile maintenance pass: a read-only candidate scan, a shadow-only planner, a plan viewer, an applied-plan lister, and the applier and its undo, which DO write pages.
- [`athenaeum recompile apply`](#athenaeum-recompile-apply) (command) — Apply ONE structure-only recompile plan: writes the recompiled parent and its new sub-pages atomically, checks that no content or citation was lost, and records the undo-relevant ledger fields. Refuses a stale plan (the page changed since it was made) and any plan that is not structure-only. Runs under the run lock; exits 75 while another process holds it.
- [`athenaeum recompile candidates`](#athenaeum-recompile-candidates) (command) — Scan for active pages over librarian.page_size_threshold_chars or flagged needs_split: true, and report counts only -- no page name, uid, or filename is ever printed. Read-only: no run lock, no writes, no LLM call.
- [`athenaeum recompile generic-headings`](#athenaeum-recompile-generic-headings) (command) — Find active pages whose name is a configured generic document heading (Open Questions, Summary,...; librarian.generic_heading_names / generic_heading_allowlist) and, with --apply, flag them needs_split so the recompile pipeline re-homes their sections. Dry-run by default; --apply runs under the run lock; exits 75 while another process holds it. No LLM call.
- [`athenaeum recompile list`](#athenaeum-recompile-list) (command) — List recompile plans. --applied lists every applied plan -- manual or unattended alike -- with its plan id, uid, timestamp, and the counts of sub-pages created and sections merged. Read-only: no run lock, no writes, no LLM call.
- [`athenaeum recompile plan`](#athenaeum-recompile-plan) (command) — Plan the recompilation of ONE page (--uid) and append the plan to wiki/_page_recompiles.jsonl as a shadow record. Writes no page.
- [`athenaeum recompile show`](#athenaeum-recompile-show) (command) — Print a recorded plan by its plan id.
- [`athenaeum recompile undo`](#athenaeum-recompile-undo) (command) — Undo an applied recompile plan: restores every page the apply touched from its recorded pre-image and deletes the sub-pages it created. If any touched page changed since the apply, it writes nothing and raises a decision item carrying a diff per changed page; if another page already links to a created sub-page, it refuses and reports how many such links there are. Runs under the run lock; exits 75 while another process holds it.
- [`athenaeum reconcile`](#athenaeum-reconcile) (command) — Retire pending raw-intake files whose content is already materialized in the wiki (dual-write cleanup). Default is dry-run; pass --apply to remove.
- [`athenaeum recover-parked`](#athenaeum-recover-parked) (command) — One-shot recovery of observations parked by refused oversize merges: 'restore' writes the raw files listed in a manifest back from git history so the next librarian run ingests them; 'resolve' then archives the matching pending questions once their files have been consumed. Dry-run unless --apply. Counts only on stdout.
- [`athenaeum recovery-yield`](#athenaeum-recovery-yield) (command) — Read-only readout of the auto-memory origin-recovery yield signal: recovered/uncited counters, basis split, resolved threshold, and the corpus share of type:auto-memory pages with sources:[]. One JSON object on stdout, exit 0 always, no side effects.
- [`athenaeum registry`](#athenaeum-registry) (command) — Compile the source-handle registry.json (entity uid → handle set) from wiki entity frontmatter. Deterministic, no LLM; emits a well-formed registry even when no handles are populated yet.
- [`athenaeum reindex`](#athenaeum-reindex) (command) — Rebuild the search index, per config: FTS5, or vector and the FTS5 index recall reads beside it. --incremental (default) applies only the hash-diff delta; --full rebuilds from scratch. The incremental delta is keyed off each file's whole-content hash, not off how its frontmatter is parsed, so a page whose on-disk text has not changed since it was last indexed is hash-matched and skipped even after a parser fix lands -- an index built before the block-list aliases:/tags: parser fix keeps stale, empty aliases/tags columns for any page an --incremental run does not otherwise touch. Only --full re-parses every page from scratch and refills them. To check the result, run `SELECT COUNT(*) FROM wiki WHERE aliases != ''` against cache-dir/wiki-index.db (swap in tags for the other column). The vector backend disables onnxruntime's telemetry client at import, before it can start its background worker thread, to prevent a shutdown-time crash in that thread.
- [`athenaeum relate`](#athenaeum-relate) (command) — Set or remove the parent/child page relation by hand. `--child <uid> --parent <uid>` attaches it (via: manual); `--child <uid> --detach` removes it. Runs under the run lock; exits 75 while another process holds it.
- [`athenaeum relevance-policy`](#athenaeum-relevance-policy) (group) — List the effective relevance-policy rules (always/never capture rules from wiki/_schema/relevance-policy.md) in evaluation order, last match wins. An `always` rule also protects matching pages from retire, decay-sweep and audit retirement candidates. Read-only.
- [`athenaeum relevance-policy report`](#athenaeum-relevance-policy-report) (command) — List existing wiki pages that match each `never` rule (read-only; a new `never` rule applies forward only) and how many live pages each `always` rule protects from retirement.
- [`athenaeum repair`](#athenaeum-repair) (command) — Repair YAML-frontmatter corruption in wiki files. Default is dry-run; pass --apply to write fixes.
- [`athenaeum reresolve-questions`](#athenaeum-reresolve-questions) (command) — Re-resolve open proposal-less pending questions (self-heal transient cap/offline escalations)
- [`athenaeum resolve-handles`](#athenaeum-resolve-handles) (command) — Look up many handles (for example email addresses) in one process
- [`athenaeum retire`](#athenaeum-retire) (command) — Retire information by uid, in whichever store holds it: a wiki page, a contact record or an off-corpus record. Only what the caller can access is retired: a uid on a store the caller cannot read reads as unknown, and one on a store the caller cannot write is refused by name. Default is dry-run; --apply takes a provenance snapshot commit, removes, reindexes and records --reason. Unknown, ambiguous or refused uids abort the whole run before any write. Recovery is git-only: a retired page's or contact record's content lives in the provenance-snapshot commit (HEAD~1 immediately after that store's archive commit) — run `git show <that-commit-sha>:<path>` to recover it, or `git log --diff-filter=D -- <path>` first if you need to find the commit. an off-corpus record is erased, not archived: that store keeps no history, so it cannot be recovered. For wiki pages only, `--mode tombstone` retires reversibly instead (file and history kept, fold tombstones carried, undone by `--restore`), and a page may be named by filename stem. It names the contact files of the person that stay: a page's contact records are only renamed to `.retired`. While a private folder that held contact details is away, a person's page is refused unless --force-retire is given.
- [`athenaeum run`](#athenaeum-run) (command) — Run the librarian pipeline
- [`athenaeum schedule`](#athenaeum-schedule) (group) — Install or remove a recurring [`athenaeum run`](#athenaeum-run) schedule, and optionally a periodic `ingest --if-triggered` one: a launchd plist on macOS, or a systemd user timer or crontab entry on Linux, with absolute paths and the key source resolved without a login shell.
- [`athenaeum schedule install`](#athenaeum-schedule-install) (command) — Generate the platform's unit, write it, and load it. Refuses (exit 1) if no LLM key source is available, rather than installing a schedule that would fail every night.
- [`athenaeum schedule remove`](#athenaeum-schedule-remove) (command) — Unload and delete everything `install` wrote, plus the run log(s) the schedule created (and, on Linux, the log directory when empty and a crontab athenaeum itself created). A no-op (exit 0) when nothing is installed.
- [`athenaeum schema`](#athenaeum-schema) (group) — Page schema-version maintenance: apply pending EAGER rule-based kernel migrations corpus-wide.
- [`athenaeum schema migrate`](#athenaeum-schema-migrate) (command) — Apply pending rule-based/eager schema migrations (athenaeum.schema_migrations.MIGRATIONS) — dry-run unless --apply. Never touches a model-derivation migration (those advance only via 'athenaeum audit') and never overwrites an already-populated field.
- [`athenaeum serve`](#athenaeum-serve) (command) — Start the MCP memory server
- [`athenaeum session-end`](#athenaeum-session-end) (command) — Change-gated ingest + reindex for SessionEnd: compile this session's new raw intake, then refresh the index — a fast no-op (no LLM, no reindex) when nothing changed.
- [`athenaeum spend`](#athenaeum-spend) (command) — Report LLM spend from the durable ledger ($ for API, tokens for subscription — never blended)
- [`athenaeum status`](#athenaeum-status) (command) — Show knowledge base status
- [`athenaeum stopwords`](#athenaeum-stopwords) (command) — Print the stopword list (one word per line). Used by the example UserPromptSubmit hook's regex fallback to stay in sync with the FTS5 query filter.
- [`athenaeum storage`](#athenaeum-storage) (group) — Storage-surface operator tasks (migrate a page's PII off-corpus).
- [`athenaeum storage forget-location`](#athenaeum-storage-forget-location) (command) — Take a private location for a new one, after you emptied or moved it on purpose. Until then nothing is written there while its folder is missing or empty. Dry-run by default.
- [`athenaeum storage lint-mapping`](#athenaeum-storage-lint-mapping) (command) — storage.mapping completeness lint + the deferred (read_policy, adapter) pair check: every sensitivity class the scanned corpus carries must have a live storage.mapping entry naming a real adapter; exit non-zero on a gap. Advisory-only D4 policy-mismatch findings are also reported but never fail the gate on their own.
- [`athenaeum storage lint-pii`](#athenaeum-storage-lint-pii) (command) — Corpus-wide PII gate: scan EVERY file under wiki/ (queue/index/archive/_-prefixed and.bak files included) for an inline email/phone; exit non-zero on any finding. Also reports raw/ retention as a separate, non-gating count.
- [`athenaeum storage migrate`](#athenaeum-storage-migrate) (command) — Move data an older release kept in a legacy form to its home in the store, and record the store's layout version. Dry-run by default: lists each pending step and what it would move, and writes nothing. --apply moves each location in its own transaction, then stamps the layout version; an interrupted apply resumes where it stopped. Both modes first print the knowledge root and the machine-wide cache dir the data is taken from. [`athenaeum run`](#athenaeum-run) refuses to start while a move is pending.
- [`athenaeum storage migrate-pii`](#athenaeum-storage-migrate-pii) (command) — Move archival contact data (emails/phones) off entity pages to the excluded surface, leaving durable identifiers only. Single page (--page) or bulk (--all / --glob).
- [`athenaeum storage move-private`](#athenaeum-storage-move-private) (command) — Move the pages your privacy rules keep in a private store (rules with `select`) there, whole. Dry-run by default: lists the pages, what would stay in place and why, and the links to the pages. [`athenaeum run`](#athenaeum-run) does the same move at its end.
- [`athenaeum storage move-type`](#athenaeum-storage-move-type) (command) — Move every wiki page of one entity type into a configured, indexed surface that lives in its own git repository. Dry-run by default (lists the pages and any link that would break the store-link rule); --apply snapshots both repositories, moves the pages and commits each; --undo restores both repositories.
- [`athenaeum storage privacy-audit`](#athenaeum-storage-privacy-audit) (command) — Print what screening would have changed in directory-view writes, grouped by object and outcome (would_refuse, would_rewrite, unchanged), from the machine-local view privacy audit ledger. Names and classes only, never a value. Read-only; exit status is zero.
- [`athenaeum storage status`](#athenaeum-storage-status) (command) — Report each location, each route, what is discarded, the history setting, who may read each vault, and how raw intake is kept out of history. Warnings go to stderr. Read-only; exit status is zero.
- [`athenaeum store`](#athenaeum-store) (group) — Store access: 'store access check' compares each declared store's rights with local config and this install's last fetch and push. Read-only.
- [`athenaeum store-link-lint`](#athenaeum-store-link-lint) (command) — Read-only: list every link from a page to a page on a more private store (lower visibility rank). A link to a more shared store is fine.
- [`athenaeum store access`](#athenaeum-store-access) (group) — Access to declared stores.
- [`athenaeum store access check`](#athenaeum-store-access-check) (command) — Read-only: report declared rights, local read_only, the recorded last fetch and push per location, and any difference or refused declaration. Exits 2 on any finding.
- [`athenaeum subject-population`](#athenaeum-subject-population) (command) — Meaning-based subject: population over the comparator-eligible wiki pages (concept/reference/principle) -- the operator CLI over athenaeum.subject_population. Default is dry run (streams a JSONL report); apply happens separately, from that report, via --from-report PATH --apply.
- [`athenaeum surface-divergence`](#athenaeum-surface-divergence) (command) — Report the two-surface divergence for a REGISTERED field (wiki frontmatter vs. the contacts/excluded surface) and, by default, exit non-zero when it exceeds the field's declared allowance. Generalizes bounce-divergence / do-not-email-divergence into one per-field guard. Read-only; output is safe to paste publicly.
- [`athenaeum test-mcp`](#athenaeum-test-mcp) (command) — Smoke-test MCP remember/recall against a synthetic knowledge dir
- [`athenaeum triage`](#athenaeum-triage) (group) — Agent triage lane over the unified decision queue: prepares authority items for the human, absorbs research-resolvable competence items through the same `decisions answer` interface. Modes: run, report, labels, measure, accept-version, place-audit, confirm-settled.
- [`athenaeum triage accept-version`](#athenaeum-triage-accept-version) (command) — Accept the page reader's present version after seeing its results next to those of every other version. Until then, answers that another version was measured on first do not count for it. Needs a terminal, and asks for the version by name.
- [`athenaeum triage confirm-settled`](#athenaeum-triage-confirm-settled) (command) — Confirm an answer that triage settled without a person and that was not sampled. Its pages may then be folded automatically again. `triage report` lists such answers. Shows the answer first, and needs a terminal.
- [`athenaeum triage labels`](#athenaeum-triage-labels) (command) — List the items that are open in an earlier copy of the store and that a person has answered since, one JSON object per line, for `triage measure`. An answer whose record names no person is listed and marked. Reading the file and deleting every answer you did not give yourself is your job: what is left counts as yours. Makes no model call and writes only the output file.
- [`athenaeum triage measure`](#athenaeum-triage-measure) (command) — Run the page reader on the items of a labels file against the earlier copy, and store how its answers compare with yours. Reading and pruning the labels file first is your job: every line left counts as your own answer. Calls a model under the same limits as `triage run`; run it again to go on after a limit.
- [`athenaeum triage place-audit`](#athenaeum-triage-place-audit) (command) — Say what an overturned triage audit was about when its sample does not. While one is open, no bar is met; `triage report` names it. It then counts as a disagreement for that kind and researcher. Needs a terminal.
- [`athenaeum triage report`](#athenaeum-triage-report) (command) — Read-only agent-triage calibration summary, including the confirmed-wrong-in-a-rolling-quarter threshold state and how often the page reader matched your own answers, per kind of item.
- [`athenaeum triage run`](#athenaeum-triage-run) (command) — Walk the pending-decisions queue once: prepare authority items for the human, submit whatever the default researcher resolves and what triage.auto_settle allows, and store what a researcher only recommends.
- [`athenaeum uid-collision-lint`](#athenaeum-uid-collision-lint) (command) — Read-only: list every uid carried by more than one page inside a single surface (tombstones count). The same uid on two different surfaces is not reported. Exits 2 when any collision is found.
- [`athenaeum usage-report`](#athenaeum-usage-report) (command) — Per-claim usage report (pushed / referenced / last-referenced) computed from the push-metrics ledgers — ids-only, no content.
- [`athenaeum verdicts`](#athenaeum-verdicts) (group) — Inspect the verdict ledger (`wiki/_verdicts/`) — pairwise comparison verdicts with their justification basis. Four modes: count, list-by-verdict, show-one-pair, show-stale.
- [`athenaeum verdicts count`](#athenaeum-verdicts-count) (command) — Print the live verdict count.
- [`athenaeum verdicts list-by-verdict`](#athenaeum-verdicts-list-by-verdict) (command) — List all live verdicts, optionally filtered by --verdict.
- [`athenaeum verdicts show-one-pair`](#athenaeum-verdicts-show-one-pair) (command) — Show the current live verdict for one pair.
- [`athenaeum verdicts show-stale`](#athenaeum-verdicts-show-stale) (command) — List every live verdict currently flagged stale.
- [`athenaeum viewer`](#athenaeum-viewer) (command) — Serve a localhost-only, read-only page showing pushed-unbidden vs. pulled-deliberately vs. overlap recall for one session.
- [`athenaeum writers`](#athenaeum-writers) (group) — List, accept, remove or link the installations that write to a shared store. Accepting is a deliberate local act on a full fingerprint.
- [`athenaeum writers accept`](#athenaeum-writers-accept) (command) — Accept a writer by its FULL fingerprint (SHA256:...); writes a signed introduction to the store. Needs the manage-identities right on a local channel.
- [`athenaeum writers link`](#athenaeum-writers-link) (command) — Tie two installations of one person with a countersigned statement: run it here with the other's full fingerprint, then with --countersign there.
- [`athenaeum writers list`](#athenaeum-writers-list) (command) — List the writers seen in a store: full fingerprint, first-seen date, self-given label (unverified), introducer and state.
- [`athenaeum writers remove`](#athenaeum-writers-remove) (command) — Remove a writer by its FULL fingerprint (a signed removal introduction).

## `athenaeum access`

Access decisions: 'access migrate' writes the first policy from today's settings; 'access log verify' checks the tamper-evident decision log; 'access log export-head' prints its head hash; 'access break-glass' manages emergency read grants.

Subcommands:

- `athenaeum access break-glass` — Time-boxed, audited, read-only emergency grants (an act for a holder of break-glass, from a local channel only).
- `athenaeum access log` — The hash-chained access decision log.
- `athenaeum access migrate` — Write the first access: policy from today's settings, without widening any read.

## `athenaeum access break-glass`

Time-boxed, audited, read-only emergency grants (an act for a holder of break-glass, from a local channel only).

Subcommands:

- `athenaeum access break-glass grant` — Let a principal read one store until the grant expires.
- `athenaeum access break-glass list` — List break-glass grants and whether each is in force.
- `athenaeum access break-glass revoke` — End a break-glass grant now.

## `athenaeum access break-glass grant`

Let a principal read one store until the grant expires.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--approver` | — | — | Who approved it, person:<id> or service:<id>. |
| `--cache-dir` | — | — | Cache directory the grants are kept under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--expires` | — | — | How long the grant lasts: seconds or text like '4h'; at most 30 days. |
| `--json` | off (flag absent) | — | Print the result as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--reason-file` | — | — | A file holding the reason for the grant. |
| `--store` | — | — | The policy store the grant covers. |
| `--to` | — | — | The principal to grant read access, person:<id> or service:<id>. |

## `athenaeum access break-glass list`

List break-glass grants and whether each is in force.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the grants are kept under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Print the result as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |

## `athenaeum access break-glass revoke`

End a break-glass grant now.

**Positional arguments:**

- `grant_id` — The grant id, as 'grant' and 'list' print it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the grants are kept under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Print the result as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |

## `athenaeum access log`

The hash-chained access decision log.

Subcommands:

- `athenaeum access log archive` — Rotate and archive both access ledgers past their bounds; dry run unless --apply.
- `athenaeum access log export-head` — Print the chain's sealed head hash; exit 3 if unsealed rows follow it.
- `athenaeum access log reseal` — Seal unsealed rows and remove a torn line; dry run unless --apply.
- `athenaeum access log verify` — Walk a chain; exit 1 and name the seq where it first breaks if a row was edited or deleted (a row edited in canonical form shows at the row after it); exit 3 if it is intact but has unsealed rows.

## `athenaeum access log archive`

Rotate and archive both access ledgers past their bounds; dry run unless --apply.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Do it now, however large (default: list what is due). |
| `--cache-dir` | — | — | Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--chain` | `main` | — | Chain name (default: main). A cross-queue pair keeps its own chain. |
| `--path` | `~/knowledge` | — | Knowledge root whose access_ledgers settings give the bounds (default: ~/knowledge). |

## `athenaeum access log export-head`

Print the chain's sealed head hash; exit 3 if unsealed rows follow it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--chain` | `main` | — | Chain name (default: main). A cross-queue pair keeps its own chain. |

## `athenaeum access log reseal`

Seal unsealed rows and remove a torn line; dry run unless --apply.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Seal the rows (default: report them only). |
| `--cache-dir` | — | — | Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--chain` | `main` | — | Chain name (default: main). A cross-queue pair keeps its own chain. |

## `athenaeum access log verify`

Walk a chain; exit 1 and name the seq where it first breaks if a row was edited or deleted (a row edited in canonical form shows at the row after it); exit 3 if it is intact but has unsealed rows.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--archived` | off (flag absent) | — | Also check every archived segment against the seq and hash recorded when it was archived. |
| `--cache-dir` | — | — | Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--chain` | `main` | — | Chain name (default: main). A cross-queue pair keeps its own chain. |
| `--expect-head` | — | — | A head hash saved earlier; also fails if the tail was changed or dropped. On an unsealed chain it is compared with the sealed head. |
| `--path` | `~/knowledge` | — | Knowledge root whose access_ledgers settings give the bounds (default: ~/knowledge). |

## `athenaeum access migrate`

Write the first access: policy from today's settings, without widening any read.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the block to athenaeum.yaml and move the pages (default: print the plan). |
| `--cache-dir` | — | — | Cache directory the migration record is kept under (default: ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Print the dry-run plan as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum attribution`

Read and answer parked contact-value attribution suspects. `show` prints one suspect through the excluded-surface read gate (the only place a raw contact value is shown); `place` files a human answer through the placement executor.

Subcommands:

- `athenaeum attribution ack-observe-report` — Acknowledge one contact-surface-lint --attribution observe report as clean, for the `auto` preflight (design §9.3).
- `athenaeum attribution place` — File a human answer for one parked suspect through the placement executor, with decided_by: human and no calibrated probability.
- `athenaeum attribution show` — Print one parked suspect, including its raw contact value. This is the sanctioned read for that value.

## `athenaeum attribution ack-observe-report`

Acknowledge one contact-surface-lint --attribution observe report as clean, for the `auto` preflight (design §9.3).

**Positional arguments:**

- `report_id` — Report id, as printed by `contact-surface-lint --attribution`.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--contacts-root` | — | — | Excluded 'pii' surface root, resolved from config by default. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum attribution place`

File a human answer for one parked suspect through the placement executor, with decided_by: human and no calibrated probability.

**Positional arguments:**

- `suspect_id` — Suspect id: <value_key>-<target_uid>.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as` | — | — | The answer to file: own \| other:<uid> \| alias:<relation> \| merge:<uid>. `own` confirms the value is the target's; `other:<uid>` re-attributes it to that uid; `alias:<relation>` files it as an alias with one of the four identifier relations; `merge:<uid>` proposes a same-entity merge and writes no contact value. |
| `--contacts-root` | — | — | Excluded 'pii' surface root, resolved from config by default. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum attribution show`

Print one parked suspect, including its raw contact value. This is the sanctioned read for that value.

**Positional arguments:**

- `suspect_id` — Suspect id: <value_key>-<target_uid>.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--contacts-root` | — | — | Excluded 'pii' surface root, resolved from config by default. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |

## `athenaeum audit`

Read-and-reason audit pass over wiki pages: stamps last_audited/audit_version, fills determinable valid_from/valid_until/claimed_scope. Dry-run by default; --apply writes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write last_audited/audit_version and any determinable coordinate fills/undeterminable markers. Without this flag the command is a dry-run. |
| `--batch` | off (flag absent) | — | Route audit calls through the Batch API transport (athenaeum.batch_transport.execute_batch) instead of one synchronous call per page. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | — | — | Audit at most N pages this pass. |
| `--mechanical-dry-run` | off (flag absent) | — | Skip building an LLM client entirely (every page reported no-llm-client). For CI/offline smoke checks only. |
| `--model` | — | — | Override the model (default: the 'classify' knob's resolved model). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--sample` | — | — | Audit a stratified (by type:) random sample of N pages instead of the whole corpus. Combine with --seed for reproducibility. |
| `--seed` | `0` | — | Seed for --sample (default: 0). The same seed over the same corpus always selects the same pages. |
| `--stale` | off (flag absent) | — | Report mode: list pages whose last_audited is missing/older than audit.stale_after_days, or whose audit_version is behind the current version, oldest/never-audited first. Read-only -- ignores --apply/--batch/--sample/--seed/--uids/--mechanical-dry-run; honors --path/--json/--limit. |
| `--uids` | — | — | Path to a file listing one page uid per line; audit exactly those pages. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum authority`

Authority manifest: detect + convert memories that duplicate a live source (skill file, code path, config) into pointer stubs.

Subcommands:

- `athenaeum authority convert` — Convert ONE page into a one-line pointer stub for a given manifest source. Default is dry-run; --apply writes the file. Scoped to a single --page; never walks the corpus.
- `athenaeum authority lint` — List wiki pages that duplicate a manifest-listed authoritative source. READ-ONLY — never mutates wiki/.

## `athenaeum authority convert`

Convert ONE page into a one-line pointer stub for a given manifest source. Default is dry-run; --apply writes the file. Scoped to a single --page; never walks the corpus.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the converted stub to --page. Without this flag, the command is a dry-run that prints the result to stdout. |
| `--page` | — | — | Path to the wiki page to convert. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge), used to resolve the authority manifest. |
| `--source-slug` | — | — | The manifest source slug this page duplicates. |
| `--title` | — | — | Override the stub's title (default: the page's frontmatter name). |

## `athenaeum authority lint`

List wiki pages that duplicate a manifest-listed authoritative source. READ-ONLY — never mutates wiki/.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum axiom`

Axiom governance: explicit human-approved promotion/demotion of memory_class: axiom pages, plus the assignment audit.

Subcommands:

- `athenaeum axiom demote` — Record a human-approved axiom demotion for a wiki page slug.
- `athenaeum axiom list` — Assignment audit: every slug's current status + full promote/demote history (when/why/by-whom).
- `athenaeum axiom promote` — Record a human-approved axiom promotion for a wiki page slug.

## `athenaeum axiom demote`

Record a human-approved axiom demotion for a wiki page slug.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--by` | — | — | Who is authorizing the demotion. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--reason` | — | — | Why this axiom is being demoted. |
| `--slug` | — | — | The wiki page slug being demoted. |

## `athenaeum axiom list`

Assignment audit: every slug's current status + full promote/demote history (when/why/by-whom).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum axiom promote`

Record a human-approved axiom promotion for a wiki page slug.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--by` | — | — | Who is authorizing the promotion. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--reason` | — | — | Why this page is being promoted to axiom. |
| `--scope` | — | — | Optional context scope (e.g. "applies to resume work"). Stored + surfaced; enforcement is a consumer's concern. |
| `--slug` | — | — | The wiki page slug being promoted. |

## `athenaeum bounce-contract`

Check whether a candidate raw-intake note would be recognized by the Tier-0 hard-bounce gate, before submitting it. Read-only, offline, deterministic.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--file` | — | — | Path to a file holding the candidate note. Mutually exclusive with --text. |
| `--json` | off (flag absent) | — | Emit a machine-readable JSON verdict instead of plain text. |
| `--text` | — | — | The candidate note (frontmatter + body), given inline. Mutually exclusive with --file; if neither is given, the note is read from stdin. |

## `athenaeum calibration`

Tier-audit calibration: per-tier sampled/reviewed/overturned summary, and record a human confirm/overturn of an audit item.

Subcommands:

- `athenaeum calibration close-not-applicable` — Close pending default_acceptance audit items as not applicable (dry run unless --apply); they then count toward no rate.
- `athenaeum calibration review` — Record a human confirm/overturn of a sampled audit item.
- `athenaeum calibration summary` — Per-tier calibration counts (sampled / reviewed / overturned). The default_acceptance tier is retired: human answers are no longer sampled, so any default_acceptance rows are historical.

## `athenaeum calibration close-not-applicable`

Close pending default_acceptance audit items as not applicable (dry run unless --apply); they then count toward no rate.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the closures to the ledger (default is a dry run). |
| `--id` | — | — | Restrict to this audit item id (repeatable). Default: every pending default_acceptance item. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--note` | `not applicable: circular sample of the operator's own answer (athenaeum#2079)` | — | Ledger note recorded on each closure. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum calibration review`

Record a human confirm/overturn of a sampled audit item.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--id` | — | — | The audit item id (from `decisions list`). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--note` | `` | — | Optional free-text note on the review. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--verdict` | — | — | The human's verdict. For an agent-triage item: 'confirm' or 'overturn'. For any other tier: equal to its original verdict = confirm; different = overturn (a calibration signal only). |

## `athenaeum calibration summary`

Per-tier calibration counts (sampled / reviewed / overturned). The default_acceptance tier is retired: human answers are no longer sampled, so any default_acceptance rows are historical.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum claims`

Detect claims restated across distinct wiki entities (read-only). Default --find prints a YAML report.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--find` | off (flag absent) | — | Discover recurring claims and print a YAML report. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--threshold` | — | — | Cosine similarity cutoff (default: 0.85) |

## `athenaeum codex-context`

Write a periodic Athenaeum knowledge snapshot for OpenAI Codex (Tier-2 static context file)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | fts5, vector | Search backend (default: the configured `search_backend`) |
| `--cache-dir` | — | — | Athenaeum cache directory |
| `--interval-seconds` | `900` | — | Declared refresh cadence; must match the scheduler (default: 900) |
| `--max-age-seconds` | — | — | Seconds until the snapshot is stale (default: twice the interval) |
| `--n` | — | — | Max candidates (default: the configured `recall.cap.ceiling`) |
| `--output` | — | — | Snapshot path, or '-' for stdout (default: ~/.codex/athenaeum-context.md) |
| `--seed` | — | — | Static topic string the snapshot is built for |

## `athenaeum compile`

Recompile a historical wiki snapshot as-of a past date into a scratch --out dir (compile-as-of). Distinct from the read-time `recall/reindex --as-of` filter — this re-runs the C3 blend so members expired now but valid then are re-included. Deterministic (no LLM); never mutates the live wiki or raw tree. The export is not checked for private values: do not share or sync it as it is.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as-of` | — | — | Historical date to recompile as of (inclusive). Members whose validity window had closed on this date (or that carry a tombstone) are excluded; members expired now but valid then are re-included. Rewind is valid-time, not transaction-time (see docs §8.7). |
| `--out` | — | — | Scratch directory to write the recompiled wiki into. MUST NOT be the live wiki/ directory. |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |

## `athenaeum contact-surface-lint`

Read-only contact-surface report: page-less records, shared values, and observed-source mismatches. --attribution adds a report-mode attribution backfill; --attribution --escalate adds the shadow escalation sweep. Prints counts and uids only, never a value.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--attribution` | off (flag absent) | — | Run the attribution seam in report mode over every (value, uid) pair on the surface; writes attribution-log rows (writer=lint) and one observe-report record. |
| `--contacts-root` | — | — | Override the resolved excluded contacts surface root. |
| `--escalate` | off (flag absent) | — | With --attribution: also run the shadow escalation sweep over already-parked suspects. Opt-in; makes model calls. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--max-escalations` | — | — | Override the --escalate call cap (default: librarian_max_api_calls). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum context`

Build one sidecar context envelope (ranked candidates + rendered text) for a prompt — the agent-neutral core

**Positional arguments:**

- `prompt` — The prompt text (omit to read JSON from stdin)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | fts5, vector | Search backend (default: the configured `search_backend`) |
| `--budget` | — | — | Push token budget (default: resolved/1200) |
| `--cache-dir` | — | — | Cache dir holding wiki-index.db (default: ~/.cache/athenaeum) |
| `--llm-timeout` | `3.0` | — | LLM extraction timeout in seconds |
| `--n` | `3` | — | Max candidates (default: 3) |
| `--no-llm` | off (flag absent) | — | Skip LLM term extraction, use the regex fallback |
| `--session-id` | — | — | Session id, for dedup bookkeeping by the caller |
| `--stdin-json` | off (flag absent) | — | Read {"prompt":..., "session_id":...} from stdin (hook-input shape) |

## `athenaeum convergence`

Quarterly self-tuning-loop convergence report: supply (dimension-proposal approvals) vs. demand (unregistered-dimension signal), labelled convergence/abandonment/cyc_failure_mode/insufficient_data.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |

## `athenaeum correct-notes`

Move or drop individual Notes lines on a person/company page, e.g. lines misfiled onto a first-name match-magnet page, or drop a whole ## section by its section_id. Default is APPLY: every bullet/section id and move target in --batch is resolved against one snapshot of the page, and the whole batch is written only when every record resolves. --dry-run reports counts only and changes nothing. Makes no LLM call.

**Positional arguments:**

- `uid` — uid of the page the batch's Notes lines are corrected on. Must match the batch file's own source_uid.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--batch` | — | — | Host-path JSON batch file: {source_uid, batch_id, created_at, records: [{bullet_id, action: 'move'\|'drop', target_uid?, note?} \| {section_id, action: 'drop', note?}]}. A record carries exactly one of bullet_id (move/drop a Notes line) or section_id (drop a whole ## heading's span; action must be 'drop', there is no section move). Never read from raw/ -- see the module docstring for why that boundary matters here. A batch_id already present in the ledger makes the whole batch a no-op. |
| `--dry-run` | off (flag absent) | — | Report counts only (records by action, refusals, body characters and file bytes against their respective thresholds) and write nothing. Without this flag the command applies. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum corrections-trust-dryrun`

Experimental (may change or be dropped without a deprecation cycle; the trust-graph design is under reconsideration). Read-only: list every tier-0 field correction whose verdict would change if librarian.source_trust_edges were enabled. Never mutates the store; works with the flag off.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | — | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decay-sweep`

Archive expired bucket:daily wiki pages. Default is dry-run (prints kill-list + retained-list); --apply git-archives the kill-list in a two-commit pair and rebuilds the recall index.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Git-archive the kill-list (two-commit: provenance snapshot, then git rm) and rebuild the recall index. Without this flag the command is a dry-run. |
| `--as-of` | — | — | Rewind the expiry check to this date (YYYY-MM-DD) instead of today. Dry-run only in practice, but accepted by --apply too. |
| `--backend` | — | fts5, vector | Override the recall index backend for the rebuild (default: read from athenaeum.yaml). --apply only. |
| `--cache-dir` | — | — | Cache directory for the recall index rebuild (default: ~/.cache/athenaeum). --apply only. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum decisions`

One unified 'human decisions needed' list — pending questions AND merges, each tagged by type, every item framed with its reversibility class, proposed default and response schema. Modes: list, next, count, scan-retractions, raise-confirmation, answer, budget, digest, review, challenge-coordinate, migrate, revalidate, recompare, scrub-pii, propose-fold, provenance, unfold.

Subcommands:

- `athenaeum decisions answer` — Answer one queue item with a JSON object, validated against that item's published response_schema. Refuses a schema-invalid answer without writing anything.
- `athenaeum decisions budget` — Report the five effort-budget figures (items/day, per-item context size distribution, decision time p50/p95, p95 item age, queue depth trend) and flag a sustained breach prominently.
- `athenaeum decisions challenge-coordinate` — Take back a previously answered coordinate decision: puts back the values the answer replaced, removes the ones it added, reopens every verdict that read them, and takes back what those verdicts wrote. What somebody changed since is left alone and named. Exits with 1 when something is left to undo; run it again then.
- `athenaeum decisions count` — Print the decisions a person can answer (`N decisions pending (Q questions, M merges; oldest Xd)`), then any not offered, held or unanswerable.
- `athenaeum decisions digest` — One-screen poll surface: pending/held counts, per-type surfacing caps and the few decisions worth answering now. Makes no model call.
- `athenaeum decisions list` — List pending decisions, oldest first; held ones last.
- `athenaeum decisions migrate` — Materialize every pending-merge and pending-question record (resolved and unresolved alike) into the unified-schema mirror, id and disposition unchanged. Idempotent; never touches the legacy files or approves/rejects/answers anything.
- `athenaeum decisions next` — Show the oldest pending decision (single block).
- `athenaeum decisions pending-answers` — Read-only: list unapplied answer files already on disk for a decision id or a page, with timestamp and verdict. Never mutates.
- `athenaeum decisions propose-fold` — Propose folding one or more source pages INTO a named canonical page. Derives merge_target_name from the canonical page's `name:` and write_kind from the corpus — no hand-built proposal. Dry-run by default; --apply to queue.
- `athenaeum decisions provenance` — List EXECUTED merges from `wiki/_merge_provenance.jsonl` — which source pages each merge relied on.
- `athenaeum decisions raise-confirmation` — File a NEW agent-raised 'implemented X without Y, confirm?' item into the pending-decisions queue — the CLI counterpart of the MCP raise_decision tool's kind="confirmation" path.
- `athenaeum decisions recompare` — Re-run the five-verdict comparator over every unresolved merge proposal and record a verdict per source pair in the verdict ledger. Dry-run by default; --apply writes to the LEDGER only — this command never approves, rejects, or archives a proposal, and PII-hazard proposals always route to a human regardless of verdict. --apply acquires the run lock and exits 75 if another process already holds it.
- `athenaeum decisions revalidate` — Re-validate existing unresolved merge proposals against the CURRENT suppression gate and archive stale ones, and retire coordinate items and comparator questions that name a tombstone. Dry-run by default; pass --apply to write. With queue items to retire, --apply exits 75 and changes nothing while another run holds the lock.
- `athenaeum decisions review` — Interactive terminal loop over the digest's actionable decisions: numbered options, recommended first, skip/quit; answers are recorded with channel cli/tty and the shown fingerprint. Needs a TTY on stdin (exit 2 otherwise).
- `athenaeum decisions revoke-merge-rejection` — Revoke a merge_rejected_with link between two pages — the explicit operator action that reverses a prior `resolve_merge(reject)` ruling. Dry-run by default; --apply to write.
- `athenaeum decisions scan-retractions` — Flag any completed merge that relied on a now-retracted source for human review. Idempotent; never unmerges.
- `athenaeum decisions scrub-pii` — Take private values out of the files of the review queue: pending questions and their archive, the drop log, refused pages and merge-proposal bodies. No model is called and no question or merge is decided. A dry run gives counts; --apply writes.
- `athenaeum decisions unfold` — Reverse a fold or a supersession: restore a folded page, or a superseded page with the contested flags, the question and the ruling of the answer that retired it. The ruling and the answer behind a fold are taken back with it. Dry-run by default; --apply to write. Exits 1 and names what is left when something could not be undone: part of a supersession (run it again to go on), a page that only got a question because its canonical page changed, a link that two folds share, or contact records that cannot be told apart (run it again when that is settled).

## `athenaeum decisions answer`

Answer one queue item with a JSON object, validated against that item's published response_schema. Refuses a schema-invalid answer without writing anything.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--answer` | — | — | The answer as a JSON object, e.g. '{"verdict": "approve"}'. Must satisfy the item's response_schema. |
| `--answerer-id` | `` | — | Who decided, e.g. a user name or an agent's name. |
| `--answerer-kind` | — | human, agent, unknown | Whether the answerer is a human or an agent (default: unknown). Needs --answerer-id. An agent answer on an authority-routed item is refused. |
| `--apply` | `immediate` | immediate, deferred | immediate (default): after writing the answer record, apply ONLY that one answer file now and report the outcome (applied / refused with an error code / held). deferred: only write the record; the next `athenaeum ingest-answers` tick applies it. |
| `--channel-host` | `` | — | Where the answer was given (default: cli). |
| `--channel-surface` | `` | — | The surface on that host. Default: `tty` in a terminal, else `no-terminal`, or `confirmed-by-owner` with that flag. `tty` counts only when there is a terminal. |
| `--confirmed-by-owner` | off (flag absent) | — | For a script or an agent that runs without a terminal: the owner of the store has seen this question about a withheld value and has given this answer. Without a terminal, `not private` and `approve` to such a question are refused unless this is passed. Never pass it without asking the owner. |
| `--evidence-ref` | — | — | A reference for the evidence (needs --evidence-strength). |
| `--evidence-strength` | — | unverified, asserted, verified | How well the answer is evidenced. Above unverified needs --shown-fingerprint. |
| `--id` | — | — | The decision id being answered. |
| `--include-sensitive` | off (flag absent) | — | With --shown-fingerprint current, also print the withheld values. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--refuse-on-pending-conflict` | off (flag absent) | — | By default, an unapplied answer file already on disk for this id (or, for a merge, for another proposal whose sources overlap) is reported as a warning and the new answer is still written. Pass this to refuse instead — nothing is written. |
| `--shown-fingerprint` | `` | — | The item's `fingerprint` as `athenaeum decisions list --json` showed it. Makes the record answer_version 2. An answer naming a fingerprint the item no longer has is refused as `stale`. Without it the answer applies as unverified on a competence-routed item and is held for re-confirmation on an authority-routed one. For a question about a withheld value, `current` stands for the question as it is now, and prints it. |
| `--type` | — | — | The item's decision type, as reported by `athenaeum decisions list` — it selects the response schema the answer is checked against. |
| `--wait` | — | — | For an immediate answer that needs the run lock (coordinate): block up to SECONDS for it, like `ingest-answers --wait`. If the lock is still held the answer falls back to deferred and says so. Default: ATHENAEUM_LOCK_TIMEOUT env, then librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum decisions budget`

Report the five effort-budget figures (items/day, per-item context size distribution, decision time p50/p95, p95 item age, queue depth trend) and flag a sustained breach prominently.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions challenge-coordinate`

Take back a previously answered coordinate decision: puts back the values the answer replaced, removes the ones it added, reopens every verdict that read them, and takes back what those verdicts wrote. What somebody changed since is left alone and named. Exits with 1 when something is left to undo; run it again then.

**Positional arguments:**

- `answer_id` — The coordinate decision's id (the same id recorded into every affected verdict's basis.coord_origins).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum decisions count`

Print the decisions a person can answer (`N decisions pending (Q questions, M merges; oldest Xd)`), then any not offered, held or unanswerable.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions digest`

One-screen poll surface: pending/held counts, per-type surfacing caps and the few decisions worth answering now. Makes no model call.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions list`

List pending decisions, oldest first; held ones last.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--include-sensitive` | off (flag absent) | — | Show the proposed value of a field-correction question whose field is kept in a vault (default: a redaction marker), and the values a privacy question is about (default: left out). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | `0` | — | Truncate to first N (default: 0 = unlimited). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--with-proposal` | off (flag absent) | — | Include the (optional) `**Proposed resolution**` block on question items. |

## `athenaeum decisions migrate`

Materialize every pending-merge and pending-question record (resolved and unresolved alike) into the unified-schema mirror, id and disposition unchanged. Idempotent; never touches the legacy files or approves/rejects/answers anything.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions next`

Show the oldest pending decision (single block).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--include-sensitive` | off (flag absent) | — | Show the proposed value of a field-correction question whose field is kept in a vault (default: a redaction marker), and the values a privacy question is about (default: left out). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--with-proposal` | off (flag absent) | — | Include the (optional) `**Proposed resolution**` block on question items. |

## `athenaeum decisions pending-answers`

Read-only: list unapplied answer files already on disk for a decision id or a page, with timestamp and verdict. Never mutates.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--id` | — | — | A decision id — list unapplied answer files for this id. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--page` | — | — | A wiki page id (comparator id) — list unapplied coordinate/merge answer files naming this page. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions propose-fold`

Propose folding one or more source pages INTO a named canonical page. Derives merge_target_name from the canonical page's `name:` and write_kind from the corpus — no hand-built proposal. Dry-run by default; --apply to queue.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Queue the proposal. Default: dry-run — print the plan, write nothing. |
| `--draft-file` | — | — | Override the merged draft PAGE TEXT (frontmatter + body) with this file's contents, for a genuine content merge. A file that starts with a `---` frontmatter block is stored verbatim and must carry the canonical page's own `uid:`, or it is refused. A file with no frontmatter block is a body-only override and inherits the canonical page's current frontmatter verbatim. Default: the canonical page's current text VERBATIM. |
| `--into` | — | — | The canonical page to fold sources into (a slug, a `<slug>.md` filename, or a path). Must be an existing wiki page whose filename identity-resolves to its `name:` slug: either `<slug>.md`, or `<uid>-<slug>.md` where `<uid>` is that page's own `uid:` frontmatter. When other live pages share that slug, a `<uid>-<slug>.md` canonical is keyed on its filename stem instead of being refused (as the nightly name-collision path does). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--rationale` | — | — | Optional human rationale recorded on the proposal. |
| `--source` | `[]` | — | A source page to fold away (repeatable). Each must be an existing wiki page and must not equal --into. |

## `athenaeum decisions provenance`

List EXECUTED merges from `wiki/_merge_provenance.jsonl` — which source pages each merge relied on.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--canonical-slug` | — | — | Filter to records for this canonical target slug. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--merge-id` | — | — | Filter to the record for this merge id. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions raise-confirmation`

File a NEW agent-raised 'implemented X without Y, confirm?' item into the pending-decisions queue — the CLI counterpart of the MCP raise_decision tool's kind="confirmation" path.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--alternative` | — | — | The road not taken — what a human might have wanted instead. |
| `--context` | `` | — | Optional standalone context. Auto-phrased from the structured fields above when omitted. |
| `--entity` | `` | — | Optional short human-readable header label. Cosmetic only. |
| `--implemented-behavior` | — | — | What was actually built instead. |
| `--issue-ref` | — | — | The issue or PR the narrowing relates to. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--narrowed-scope` | — | — | What was narrowed — the scope NOT covered. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--question` | `` | — | Optional checkbox question text. Auto-phrased from the structured fields above when omitted. |
| `--raiser` | — | — | Who/what narrowed scope (agent name, lane id,...). |
| `--repo` | — | — | The owner/repo narrowed in. |

## `athenaeum decisions recompare`

Re-run the five-verdict comparator over every unresolved merge proposal and record a verdict per source pair in the verdict ledger. Dry-run by default; --apply writes to the LEDGER only — this command never approves, rejects, or archives a proposal, and PII-hazard proposals always route to a human regardless of verdict. --apply acquires the run lock and exits 75 if another process already holds it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Append the computed verdicts to the verdict ledger. Default: dry-run — compare and report, write nothing. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | `0` | — | Only re-run the first N unresolved proposals (default: 0 = all). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions revalidate`

Re-validate existing unresolved merge proposals against the CURRENT suppression gate and archive stale ones, and retire coordinate items and comparator questions that name a tombstone. Dry-run by default; pass --apply to write. With queue items to retire, --apply exits 75 and changes nothing while another run holds the lock.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Archive proposals the current gate would suppress, and the queue items that name a tombstone. Default: dry-run — report only, write nothing. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions review`

Interactive terminal loop over the digest's actionable decisions: numbered options, recommended first, skip/quit; answers are recorded with channel cli/tty and the shown fingerprint. Needs a TTY on stdin (exit 2 otherwise).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions revoke-merge-rejection`

Revoke a merge_rejected_with link between two pages — the explicit operator action that reverses a prior `resolve_merge(reject)` ruling. Dry-run by default; --apply to write.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--a` | — | — | One of the two pages (a slug, a `<slug>.md` filename, or a path). |
| `--apply` | off (flag absent) | — | Write the removal. Default: dry-run — print the plan, write nothing. |
| `--b` | — | — | The other of the two pages. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions scan-retractions`

Flag any completed merge that relied on a now-retracted source for human review. Idempotent; never unmerges.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions scrub-pii`

Take private values out of the files of the review queue: pending questions and their archive, the drop log, refused pages and merge-proposal bodies. No model is called and no question or merge is decided. A dry run gives counts; --apply writes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--allowlist` | — | — | Adjudicated PII allowlist (default: `wiki/_pii-allowlist.yml`). A value with a reasoned entry there is not PII and is left untouched; an anchored regex `pattern` entry is honoured the same way. |
| `--apply` | off (flag absent) | — | Redact the detected values in place. Default: dry-run — report only, write nothing. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum decisions unfold`

Reverse a fold or a supersession: restore a folded page, or a superseded page with the contested flags, the question and the ruling of the answer that retired it. The ruling and the answer behind a fold are taken back with it. Dry-run by default; --apply to write. Exits 1 and names what is left when something could not be undone: part of a supersession (run it again to go on), a page that only got a question because its canonical page changed, a link that two folds share, or contact records that cannot be told apart (run it again when that is settled).

**Positional arguments:**

- `page` — The folded or superseded page (a slug, a `<slug>.md` filename, or a path).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Perform the reversal. Default: dry-run -- print the plan, write nothing. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum decompose-page`

Redistribute an aggregate page's per-entity facts onto the company/person pages they concern, then rewrite the page itself. Default is dry-run: it writes a JSON report to --report and changes nothing. --apply attaches the facts and rewrites the source page, and refuses outright while any bullet is unresolved, sourceless or ambiguously sourced without a ruling in --resolutions. Makes no LLM call.

**Positional arguments:**

- `uid` — uid of the aggregate page to decompose.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Attach the facts and rewrite the source page. Without this flag the command writes nothing but the report. |
| `--description` | — | — | New frontmatter description: for the source page. Required with --apply, and subject to the same no-subject-names check as the body (the current description is itself a list of companies). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--report` | — | — | Write the JSON report here. The report names subjects and page filenames and is never printed to stdout. |
| `--resolutions` | — | — | JSON object of bullet-id -> uid \| 'drop', ruling on the bullets the dry run could not place. A ruling whose id no longer matches its bullet's text is refused. --apply only. |
| `--rewrite-body` | — | — | Markdown body the source page is rewritten to. Required with --apply. Refused if it exceeds 2 KB, links to a page that does not exist, or still names any decomposed subject. |
| `--split-clauses` | off (flag absent) | — | Split a run-on list item into one candidate per footnote-cited clause before classification, instead of treating the whole item as one fact. A clause ends at a run of inline footnote markers, optionally followed by '.'/';'/',' and then whitespace or the end of the item; an item is only split when that yields 2+ clauses AND --subject-until matches it 2+ times, so a single fact with two mid-sentence citations is never cut. A clause --subject-until does not match exactly once is 'malformed' -- reported unresolved with an empty subject rather than re-cut by a second heuristic; only a 'drop' ruling can resolve it. Off by default: without this flag the report is the version 1 shape, byte-identical to today's. With it, the report is version 2, a strict superset (adds 'items', 'clause_split', and per-bullet 'item_ordinal'/'clause_index'/'clause_shape'). Makes no LLM call either way. |
| `--subject-until` | — | — | Regex marking the end of each bullet's subject. The subject is the bullet's leading span up to the first match; a bullet the regex does not match is reported unresolved rather than guessed at. Supplied at run time so a page's sentence template never has to be recorded in this repo. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum dedupe`

Find or merge duplicate wiki entries.

Subcommands:

- `athenaeum dedupe persons` — Person-wiki dedupe (shared strong identifier, LinkedIn URL or Google contact id, or exact name). --find prints a YAML report; --apply reads it and merges the HIGH pairs. Pages that share an id but whose names only partly agree are REVIEW, merged only with `approved: true` in the report; with no word in common they are WRONG_ID, never merged.
- `athenaeum dedupe wiki-pages` — Cluster concept/reference/principle wiki pages and propose merges for near-duplicate topics. Writes idempotent proposals to wiki/_pending_merges.md; --dry-run previews without writing.

## `athenaeum dedupe persons`

Person-wiki dedupe (shared strong identifier, LinkedIn URL or Google contact id, or exact name). --find prints a YAML report; --apply reads it and merges the HIGH pairs. Pages that share an id but whose names only partly agree are REVIEW, merged only with `approved: true` in the report; with no word in common they are WRONG_ID, never merged.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Read a report and perform the merge (idempotent). |
| `--find` | off (flag absent) | — | Discover duplicate pairs and write a YAML report. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--from` | — | — | Path to the YAML report to apply (default: stdin). --apply only. |
| `--knowledge-root`, `--path` | — | — | Knowledge root the wiki must live inside. Required with --wiki-root (one store owns one wiki). |
| `--out` | — | — | Path to write the YAML report (default: stdout). --find only. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |
| `--wiki-root` | — | — | Wiki directory (default: <knowledge-root>/wiki, else ~/knowledge/wiki). Needs --knowledge-root, and must be inside it. |
| `--without-history` | off (flag absent) | — | Apply although the pages cannot be read back from git history. The absorbed pages are deleted and a value the merge does not keep is then gone. --apply only. |

## `athenaeum dedupe wiki-pages`

Cluster concept/reference/principle wiki pages and propose merges for near-duplicate topics. Writes idempotent proposals to wiki/_pending_merges.md; --dry-run previews without writing.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--dry-run` | off (flag absent) | — | Print what would be proposed without writing to wiki/_pending_merges.md. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--threshold` | — | — | Cosine similarity cutoff (default: librarian.cluster_threshold / 0.55 — same threshold the raw auto-memory cluster pass uses). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum demo`

Open the recall viewer for the current Claude session — resolves the session id, picks a free port, and opens a browser.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--editor` | — | — | Command used to open a clicked page (default: subl). |
| `--limit` | `20` | — | With --list-sessions, the maximum number of sessions to print. Must be a positive integer -- 0 and negative values are rejected (a negative value would silently drop the N MOST RECENT sessions via list slicing, the opposite of a short list) (default: 20). Has no effect otherwise. |
| `--list-sessions` | off (flag absent) | — | Print sessions with recall activity (newest last-activity first), including an items-pushed count and whether each has ended, then exit 0 without binding a port or starting a server. The count sums pushed_count across the session's push records, so an item pushed on N turns counts N times -- it is not distinct pages, which is what the viewer's header counts. Use this to find a session worth demoing, then pass its id via --session. |
| `--no-browser` | off (flag absent) | — | Serve without opening a browser (headless/CI). |
| `--path` | — | — | Knowledge directory (default: ~/knowledge) |
| `--port` | `8756` | — | Preferred TCP port on localhost (default: 8756). Falls back to an OS-assigned free port if this one is busy. |
| `--projects-root` | — | — | Claude Code transcript root (default: ~/.claude/projects) |
| `--session` | — | — | Session id to scope to. Default: $CLAUDE_CODE_SESSION_ID, then $CLAUDE_SESSION_ID, then the newest Claude Code transcript. |

## `athenaeum description`

Page-summary maintenance: backfill the one-line description: frontmatter the recall hook injects.

Subcommands:

- `athenaeum description backfill` — Write description: onto pages that lack it — batched LLM summaries through the 'classify' knob, or --mechanical for a zero-LLM opening-paragraph derivation. Dry-run unless --apply. Never overwrites an existing value. Resumable: re-run to continue.

## `athenaeum description backfill`

Write description: onto pages that lack it — batched LLM summaries through the 'classify' knob, or --mechanical for a zero-LLM opening-paragraph derivation. Dry-run unless --apply. Never overwrites an existing value. Resumable: re-run to continue.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the descriptions. Without this flag the command reports and writes nothing. |
| `--batch-size` | `20` | — | Pages per LLM call (default: 20). |
| `--dry-run` | off (flag absent) | — | Report without writing. Already the default; OVERRIDES --apply when both are given (safe mode wins). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--include-retired` | off (flag absent) | — | Do not skip pages carrying 'retired: true'. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | — | — | Decide at most N pages this pass (the rest are reported 'undecided'). Re-run to continue — already-described pages are skipped, so successive runs drain the backlog. |
| `--mechanical` | off (flag absent) | — | Derive each description from the page's opening paragraph instead of an LLM call. Free and instant; lower quality on pages whose first paragraph is not a summary. |
| `--needs-person` | off (flag absent) | — | With --stale, also list each page that names an ended employer but is not changed, with the reason and the held jobs. |
| `--only` | — | — | With --stale, change only the pages named in FILE, one path below wiki/ per line. A tab and a new text after it allows that text only. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--sample` | `0` | — | Print the first N decided descriptions (dry-run review aid). |
| `--stale` | off (flag absent) | — | Instead of filling empty descriptions, replace one that says no more than a job the history says has ended with the jobs it says are held, keeping the first old text in description_previous. No LLM call. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum dimensions`

Dimension registry: show a claim's coordinates or compare two claims' coordinates axis-by-axis.

Subcommands:

- `athenaeum dimensions compare` — Compare two wiki pages' coordinates axis-by-axis, one relation per dimension.
- `athenaeum dimensions show` — Show one wiki page's coordinates across every registered dimension.

## `athenaeum dimensions compare`

Compare two wiki pages' coordinates axis-by-axis, one relation per dimension.

**Positional arguments:**

- `file_a` — Path to the first wiki page (.md).
- `file_b` — Path to the second wiki page (.md).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory, for loading athenaeum.yaml (default: ~/knowledge). |

## `athenaeum dimensions show`

Show one wiki page's coordinates across every registered dimension.

**Positional arguments:**

- `file` — Path to a wiki page (.md).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory, for loading athenaeum.yaml (default: ~/knowledge). |

## `athenaeum disable`

Turn athenaeum's background work off (compile, detectors, recall, notifications). Reversible with 'athenaeum enable'.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory for the state file (default: ~/.cache/athenaeum). |
| `--compile` | off (flag absent) | — | Granular: stop only the expensive compile/detect pass -- every command that calls a model to compile (session-end, run, ingest, drain, dedupe wiki-pages, recompile, audit, description, decisions recompare) no-ops -- leave recall on. |
| `--reason` | — | — | Optional note recorded in the state file and shown by 'athenaeum status'. |

## `athenaeum doctor`

Read-only health check of an athenaeum install — package version, interpreter, MCP registration, hooks, LLM key mode, search index, last compile time, and (storage_layout) whether [`athenaeum storage migrate`](#athenaeum-storage-migrate) has data to move before [`athenaeum run`](#athenaeum-run) will start. Exits non-zero on any failed check.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all-names` | off (flag absent) | — | Name every file whose frontmatter cannot be read or whose type is kept in a private place. Without it a row names the first 20 and counts the rest. |
| `--cache-dir` | — | — | Cache directory (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum) |
| `--claude-config-dir` | — | — | Claude Code config directory holding settings.json/.claude.json (default: CLAUDE_CONFIG_DIR env, else ~/.claude) |
| `--home` | — | — | Home directory to check the `athenaeum schedule` state under, and to search for a home-level.claude.json MCP registration; default: the real home directory. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--scan` | off (flag absent) | — | Also run the checks that read every page. Without it they report their last measurement, with its time. |

## `athenaeum drain`

Supervised API+batch drain of the raw-intake backlog (cost-guarded)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--knowledge-root`, `--path` | — | — | Knowledge directory (default: ~/knowledge). |
| `--max-files` | — | — | Intake window size — files compiled per window (default: librarian.max_files / 50). The drain loops windows until the backlog empties or the cost ceiling trips. |
| `--max-usd` | — | — | Mandatory cost ceiling in USD applied CUMULATIVELY across the whole drain (not per window). Maps onto the spend.max_usd_per_run ceiling for each window as the remaining budget. The per-day dollar limit (spend.max_usd_per_day, default 20) still applies to every window, so a --max-usd above it stops at the per-day limit; the drain warns when that is so, and ATHENAEUM_SPEND_MAX_USD_PER_DAY raises it for this drain. |
| `--raw-root` | — | — | Raw intake directory: <knowledge-root>/raw or a folder inside it (the default). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |
| `--wiki-root` | — | — | Wiki directory (default: <knowledge-root>/wiki). |
| `--yes` | off (flag absent) | — | Proceed without the interactive cost confirmation (required to run non-interactively — the drain incurs real API spend). |

## `athenaeum drops`

Inspect and recover from the drop ledger -- raw files the last run consumed without creating or updating anything. 'list' shows recent drops; 'restore <ref>' re-queues one as raw intake.

Subcommands:

- `athenaeum drops list` — List recorded drops, newest first.
- `athenaeum drops restore` — Re-queue a dropped raw file's recorded content as fresh raw intake.

## `athenaeum drops list`

List recorded drops, newest first.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--include-sensitive` | off (flag absent) | — | Show each withheld value you may read, and the whole excerpt. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | `20` | — | Show at most N drops (default: 20; 0 = unlimited). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum drops restore`

Re-queue a dropped raw file's recorded content as fresh raw intake.

**Positional arguments:**

- `ref` — The dropped raw file's ref (source/filename).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the shared undo area lives under (default: ~/.cache/athenaeum); use the one the run that dropped the file used. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum enable`

Undo 'athenaeum disable' — restore all background work.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory for the state file (default: ~/.cache/athenaeum). |

## `athenaeum entity`

One-call read of a SINGLE entity's page by uid, for any entity class, with an explicit --include-sensitive flag (default off). The generic form of `person`; prints the same JSON object shape.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--class` | `person` | — | The page's `type:` (person, vendor, …). Selects which excluded SURFACE is read — a `person` page's record lives on the `pii` surface — while the page itself is resolved by uid whatever its type. Default: person. |
| `--include-sensitive` | off (flag absent) | — | Include the actual sensitive values (default: off — withheld fields carry a redaction marker instead). The same flag, under the same name, as `recall --include-sensitive`. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--uid` | — | — | The entity's durable uid. Required for the default read mode (enforced in cmd_entity, not by argparse: a nested `rename` sub-action below needs its OWN, independently required `--uid`, and argparse's PARSER-nargs subparsers action swallows every token after the sub-action name, including any `--uid` meant for THIS parser — so this one can no longer be `required=True` at the argparse level without breaking `entity rename --uid...`). |
| `--usage-class` | `[]` | observed, provider, unclassified | Return only values of this usage class (repeatable; one of observed, provider, unclassified). Default: every value, each carrying its class. |

Subcommands:

- `athenaeum entity rename` — Rename a wiki page by uid: sets name:, records the previous name in aliases: (deduplicated), refreshes the recall index, and writes a provenance record. Dry-run by default; --apply writes.

## `athenaeum entity rename`

Rename a wiki page by uid: sets name:, records the previous name in aliases: (deduplicated), refreshes the recall index, and writes a provenance record. Dry-run by default; --apply writes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the rename. Without this flag the command is a dry-run that changes nothing. |
| `--backend` | — | fts5, vector | Override the recall index backend for the post-apply rebuild (default: read from athenaeum.yaml). --apply only. |
| `--by` | — | — | Who is authorizing the rename, recorded in the provenance record. Default: the OS user running this command (getpass.getuser). |
| `--cache-dir` | — | — | Cache directory, used both for the single-uid resolution fast path and the recall-index rebuild after --apply (default: ~/.cache/athenaeum). |
| `--drop-old-name` | off (flag absent) | — | Do not keep the old name as an alias, and put the new one in its place in the headings. For a page named after a private address or number; use it with --reslug, because the file name has it too. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--name` | — | — | The new name: value. Equal to the page's CURRENT name is a no-op (idempotent rename). |
| `--path` | — | — | Knowledge directory (default: ~/knowledge) |
| `--reason` | `` | — | Why this page is being renamed. Recorded verbatim in the provenance record (--apply only). |
| `--reslug` | off (flag absent) | — | Also rename the file to the new slug and rewrite every inbound [[old-slug]] wikilink to the new slug. Default off: the uid and file slug are left unchanged and only name:/aliases: change. |
| `--uid` | — | — | The page's durable uid. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum enumerate`

Enumerate every entity of a declared type matching field predicates — no query text.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--ascending` | off (flag absent) | — | Sort ascending instead of the default descending. |
| `--cache-dir` | — | — | Cache directory (default: ~/.cache/athenaeum) |
| `--cursor` | — | — | Opaque continuation token from a prior call's `next_cursor`. |
| `--field` | `[]` | — | Additional declared field to include per hit (repeatable), beyond the always-present uid/type/name. |
| `--include-sensitive` | off (flag absent) | — | Required to predicate or select `google_contact_*` fields. The same flag, under the same name, as `recall --include-sensitive`. NOT required for `do_not_email`. |
| `--include-split` | off (flag absent) | — | Include split-created sub-pages (`via: split`) — excluded by default since they inherit their parent's type. Pages attached via attach/fold/manual are always listed. |
| `--limit` | `50` | — | Max rows to return (default: 50; 0 = unlimited). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--sort` | `name` | — | Frontmatter field to sort by (default: name). |
| `--type` | — | — | Declared entity type (a page's `type:`). Use the MCP `entity_schema` tool to discover this deployment's classes. An unrecognized value does not error — the response's `known_classes` names what this deployment DOES have. |
| `--where` | `[]` | — | Field predicate, AND-combined, repeatable. KIND is one of eq, ne, substring, regex (eq/substring/regex all compare case-insensitively). FIELD may be a comma-separated ORDERED fallback list, OR-combined (e.g. current_company,linkedin_company_at_connect:substring:Acme). |

## `athenaeum explain-routing`

Read-only preview: resolved provider/model/batch/price per model knob. Prints what 'athenaeum run' would actually use for this athenaeum.yaml + environment -- no LLM call, no file processed, no routing behavior changed.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of a formatted table. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum fold-lint`

Read-only check of the two fold-graph invariants: the folded_into graph is acyclic, and every fold set has exactly one live canonical page.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum fold-migrate`

One-time migration: move the bodies of existing fold tombstones and the draft bodies of archived merge blocks into the undo area, leaving the redirect stub and the decision record. Dry run by default.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Copy each body to the undo area, then strip it. Needs --fingerprint from a dry run of this store as it is now; refuses if the undo area cannot be written. |
| `--dry-run` | off (flag absent) | — | List every tombstone and archive block that would change, with counts, and print the fingerprint --apply needs. Changes nothing (the default). |
| `--fingerprint` | — | — | The fingerprint a dry run printed (required with --apply). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--restore` | off (flag absent) | — | Within the undo window, write every body the migration stripped back from the undo area. |

## `athenaeum import-memory`

Opt-in: discover existing Claude Code memory across projects and offer to compile it. Off by default — nothing is read without an explicit yes, and only the projects you select.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the resumable import-memory state (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--max-calls` | `100` | — | Cap API calls this run (default 100, same ruling as --max-files). |
| `--max-files` | `20` | — | Cap files compiled this run (default 20). Raise it for a larger batch; re-running with no flag change resumes where the cap stopped. |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |
| `--project` | — | — | Select a discovered project by its scope name (the directory name under the Claude Code projects root). Repeatable. Given at least once, this bypasses the interactive picker entirely — the scripts/tests path. Omitted: an interactive picker runs, with nothing selected by default. |
| `--projects-root` | — | — | Override the Claude Code projects root to scan (default: ~/.claude/projects, honoring CLAUDE_CONFIG_DIR). For tests/scripts. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |
| `--yes` | off (flag absent) | — | Skip the 'proceed?' confirmation after the cost/cap summary prints. Does NOT select any project by itself — selection still requires --project or an interactive pick. |

## `athenaeum ingest`

Compile new/changed raw intake into the wiki on demand. --incremental (default) compiles only files new/changed since the last ingest; --full recompiles. When a compile ran, the one-line JSON summary carries phase_durations: each librarian phase the run reached, with wall_s and cpu_s (process-wide CPU seconds), in run order, including a run stopped early by its deadline. The summary's new_or_changed counts compile intake only: raw files not yet in the ingest stamp, leaving out raw/answers/ (decision-answer records, applied in place and never compiled) and any directory listed in librarian.non_intake_sources; a second run with no new compile intake reports 0. A file no phase will compile is not counted: it is counted by reason under set_aside (reasons: no-source-directory, nested-too-deep, compiled-exempt, unsupported-format, unclaimed, stuck, never-ingest, not-auto-memory, not-store-intake, policy-excluded) and logged once; policy-excluded files are counted again when the config, never-ingest classes or relevance policy change. Files still waiting are counted by owner under waiting. athenaeum status and doctor show the set-aside counts.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the ingest stamp manifest (default: ~/.cache/athenaeum) |
| `--dry-run` | off (flag absent) | — | Run the compile without writing files, committing, or updating the ingest stamp. |
| `--evaluate-only` | off (flag absent) | — | Lock-free public trigger-evaluation mode: evaluate the configured reasoning-tier triggers against LIVE state and print the verdict, then exit — NEVER takes.athenaeum.lock and NEVER compiles, even when a trigger fired (unlike --if-triggered, which compiles on a fire). Reads the exact same reasoning-trigger stamp --if-triggered completion writes. Exit codes: 2 = a trigger fired, 0 = none fired, 1 = an error occurred evaluating (mirrors this repo's dry-run-found-something ternary, e.g. `athenaeum decay-sweep`/`athenaeum repair`). Prints one JSON line with fired, trigger, backlog_files, backlog_bytes and seconds_since_last_run; a failed evaluation also writes its cause to stderr. This is the supported entry point for an external scheduler: read the JSON `fired` field, since a usage error also exits 2. Cannot be combined with --if-triggered. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--full` | off (flag absent) | — | Recompile all pending raw intake, ignoring the ingest stamp. |
| `--if-triggered` | off (flag absent) | — | Additive control signal: before compiling, evaluate the configured reasoning-tier triggers (backlog file count / bytes, elapsed interval, nightly backstop — librarian.reasoning_triggers.*) against LIVE state. An answered question or decision-answer file no completed pass has seen is a trigger too. A run applies answered questions before compiling. When none fired, does NOT compile — prints the same one-line JSON summary carrying trigger="none" and exits 0 (cheap, side-effect-free: no lock taken). When one fired but today's spend already meets a per-day spending limit, it does not compile either: it prints the same summary carrying trigger="per-day-spend-limit" and the limit reached, still applies the answered questions and decision-answer files that need no model call (a free-text answer and a judgement wait; the run lock is taken only when there are some), counts what waits in held_for_spend_limit, exits 0 without calling a model, and logs a WARNING once per accounting day (the next accounting day runs normally). When one fired and there is room to spend, runs the normal incremental ingest exactly as without this flag, with the firing trigger's name in the summary, and — on a clean non-dry-run completion — advances the reasoning-trigger last-run stamp used by the elapsed-interval and nightly-backstop checks. A batch due for a poll fires too (batch-poll), as does a file whose batch error wait has ended (retry-due). This adds a control signal to the existing on-demand poke; it is not a second way for data to enter, and it never forces a full recompile (always --incremental's budgeted, resumable path). |
| `--incremental` | off (flag absent) | — | Compile only raw files new/changed since the last successful ingest (tracked via a content-hash stamp). This is the DEFAULT. |
| `--key-command` | — | — | Run COMMAND (no shell) and use its output as the API key. |
| `--key-from-cache` | off (flag absent) | — | Use the ANTHROPIC_API_KEY cached in <cache-dir>/config.env. |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). --knowledge-root is an alias, matching `run`. |
| `--raw` | — | — | Targeted compile: compile ONLY these raw files, given as paths or globs resolved against the raw root (<knowledge-root>/raw); repeatable. A path outside the raw root is refused with a non-zero exit. Any other pending raw file is left untouched and unstamped, and the corpus-wide phases (wiki-dedupe, name-collision, auto-memory, page recompile and the other late phases) are skipped. Prints an outcome per named file (created, updated, retained, dropped, failed, deferred, held, not-found, not-entity-intake), then refreshes the search index so `recall` finds the result. With --dry-run it runs the compile in no-write mode (no wiki page, raw deletion, stamp or index write) and reports the same outcomes; a file that needs an LLM tier reports would-reach-tier2-3. Cannot be combined with --session, --full, --incremental, --if-triggered or --evaluate-only. |
| `--session` | — | — | Scope the new/changed detection to one originSessionId (the SessionEnd use-case). |
| `--verbose`, `-v` | off (flag absent) | — | Enable debug logging |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum ingest-answers`

Ingest answered pending questions from _pending_questions.md. The summary ends with a Timing: line (total elapsed seconds); without --quiet, a progress line goes to stderr at least once a minute. Holds the run lock for the whole pass, so a run started meanwhile waits or exits 75. A pass with nothing to write takes time in proportion to the pending-questions file, plus one listing of the wiki (and one read of it when an answered correction names a page): seconds, or a few minutes on a very large wiki

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--quiet`, `-q` | off (flag absent) | — | Suppress per-block malformed-block warnings; print only the final summary line(s). |
| `--verbose` | off (flag absent) | — | Print per-skip detail (proposal id, dimension, values) for fold_narrows_coordinate / fold_widen_impossible skips. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum ingest-merges`

Archive resolved pending merges from wiki/_pending_merges.md

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum init`

Initialize a new knowledge directory

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Overwrite existing template files at the destination; no backup is created (only applies with --with-templates and/or --with-rules). |
| `--no-history` | off (flag absent) | — | Keep plain files: write `storage.history: none` into the new athenaeum.yaml and create no git repository (no git command runs). Without a repository there are no history-based commands; deleted content is recoverable from the undo area within librarian.undo_window_days, then through your storage medium. |
| `--owner-name` | — | — | Also record the owner: create the owner's person page and write owner.uid into athenaeum.yaml -- the same code path as 'athenaeum owner set --name'. Omit to configure no owner. |
| `--path` | `~/knowledge` | — | Target directory (default: ~/knowledge) |
| `--rules-dest` | — | — | Override the shape-rules destination directory (default: <path>/rules). |
| `--templates-dest` | — | — | Override the templates destination directory (default: <path>/templates). |
| `--with-rules` | off (flag absent) | — | Also copy bundled EXAMPLE shape rules into <path>/rules/. Every example ships 'mode: observe' -- installing them changes nothing until you review wiki/_shape_rule_dispositions.jsonl and edit a copy to 'mode: live'. See https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/design/shape-rules.md. |
| `--with-templates` | off (flag absent) | — | Also copy bundled entity-author templates (person/company/project/concept/source) into <path>/templates/. |

## `athenaeum intake`

Read-only checks on raw intake files. Modes: check, unrecognised.

Subcommands:

- `athenaeum intake check` — Say whether the raw files a producer wrote will be recognised by the compile run, and which of their page types and fields this deployment does not know. Exit 1 on any error, 2 if it cannot run.
- `athenaeum intake unrecognised` — List the raw files that no compile run takes, with their names. A question about them has an id for each one that belongs, or may belong, in a private place.

## `athenaeum intake check`

Say whether the raw files a producer wrote will be recognised by the compile run, and which of their page types and fields this deployment does not know. Exit 1 on any error, 2 if it cannot run.

**Positional arguments:**

- `targets` — Raw file(s), or directories holding them, to check.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit one machine-readable JSON object instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum intake unrecognised`

List the raw files that no compile run takes, with their names. A question about them has an id for each one that belongs, or may belong, in a private place.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum keys`

Show, rotate or revoke this installation's signing key. The key is made on first use; its fingerprint is the installation id.

Subcommands:

- `athenaeum keys revoke` — Mark this installation's key revoked locally; it will not sign again.
- `athenaeum keys rotate` — Make a new installation key and record the change, signed by the old and the new key. The old public key is kept so earlier signatures still verify.
- `athenaeum keys show` — Print the full installation key fingerprint.

## `athenaeum keys revoke`

Mark this installation's key revoked locally; it will not sign again.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--self` | off (flag absent) | — | Revoke this installation's own key (required). |

## `athenaeum keys rotate`

Make a new installation key and record the change, signed by the old and the new key. The old public key is kept so earlier signatures still verify.

No flags beyond `-h`/`--help`.

## `athenaeum keys show`

Print the full installation key fingerprint.

No flags beyond `-h`/`--help`.

## `athenaeum machine-local-check`

Read-only: list machine-local files (per the artifact registry) that a shared repository tracks. Exit 2 when one is found. Changes nothing.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit JSON instead of text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--repo` | — | — | Check this one git repository instead of the store's integrate-mode ones. |

## `athenaeum measure`

v6 memory-model measurement pack: shadow-mode complete-linkage population, backlog price sheet, ordinary-night steady-state table, C4-vs-comparator shadow parity, coordinate-coverage.

Subcommands:

- `athenaeum measure backlog-price` — Backlog price sheet with a decision-inflow sensitivity table.
- `athenaeum measure coordinate-coverage` — Read-only, zero-spend per-type dimension-coverage counts (subject/claimed_scope/valid_from/valid_until), plus an optional Gate 1 subject relation distribution over a subject-population report's pairs and/or a raw auto-memory clusters file's within-cluster pairs. Builds no LLM client.
- `athenaeum measure ordinary-night` — Ordinary-night steady-state table: measured load + amortized comparator-regime assumptions vs the nightly call/wall-clock budgets.
- `athenaeum measure push-floor-sweep` — Read-only, zero-spend offline sweep of candidate push relevance floors against a recall-metrics gold set and a push-ledger file. For each backend, population (interactive/headless, from the session transcript's entrypoint) and floor it reports required-page coverage, pushed-irrelevant share (by cause with --causes) and pushed tokens per push, each with a session-cluster interval, and names the strictest floor that loses no gold 'required' page the unfloored push delivered. Output is counts, rates and floor values only.
- `athenaeum measure shadow-linkage` — Shadow-mode complete-linkage cluster population over the live wiki store: embeddings only, zero LLM calls, read-only.
- `athenaeum measure shadow-parity` — Run the C4 detector and the cluster comparator over the SAME corpus and report their verdict agreement matrix + call multiplier.

## `athenaeum measure backlog-price`

Backlog price sheet with a decision-inflow sensitivity table.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backlog-count` | — | — | Operator-supplied override for the backlog file count. Omit to re-derive it from the live raw/ tree (default). When supplied, the snapshot records backlog_count_source=operator-supplied. |
| `--cache-dir` | — | — | Cache directory holding the spend ledger (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--calls-per-file` | — | — | Operator-supplied override for calls/file. Omit to re-derive it from the spend ledger (default). When supplied, the snapshot records calls_per_file_source=operator-supplied. |
| `--docs-path` | `docs/measurements/memory-model-measurements.md` | — | Where the snapshot section is written/appended (default: docs/measurements/memory-model-measurements.md). |
| `--dry-run` | off (flag absent) | — | Compute and display the measurement without writing to --docs-path. |
| `--human-daily-budget` | `20` | — | Human decisions/day the sensitivity table paces against (default: 20, per the issue's stated budget). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--prefilter-excluded-fraction` | — | — | Fraction of the backlog a write-refusal/retention-pack pre-filter would exclude (that classifier does not exist yet in this codebase — omit to report the 'with prefilter' column as n/a). |
| `--six-month-days` | `182` | — | Day count marking the 6-month horizon a sensitivity row can breach (default: 182). |
| `--summary-log` | — | — | Path to a nightly log file containing 'librarian-run-summary' lines, used to derive wall-clock/file. Omit to report wall-clock figures as not-yet-measurable (no fabricated figure). |
| `--wall-clock-per-file-seconds` | — | — | Operator-supplied override for wall-clock/file. Omit to re-derive it from --summary-log (default). When supplied, the snapshot records wall_clock_source=operator-supplied. |

## `athenaeum measure coordinate-coverage`

Read-only, zero-spend per-type dimension-coverage counts (subject/claimed_scope/valid_from/valid_until), plus an optional Gate 1 subject relation distribution over a subject-population report's pairs and/or a raw auto-memory clusters file's within-cluster pairs. Builds no LLM client.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--clusters` | `False` | — | Also report the Gate 1 subject relation distribution over one raw auto-memory clusters JSONL file's within-cluster member pairs. With no PATH, uses the newest raw/_librarian-clusters-*.jsonl under --path. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. Counts only -- no page names or uids in either format. |
| `--pairs-from-report` | — | — | A subject-population JSONL report (see `athenaeum subject-population`). When given, also reports the Gate 1 subject relation distribution (EQUAL/UNKNOWN/DISJOINT) over the report's (candidate, top-k) pairs, against CURRENT page frontmatter. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |

## `athenaeum measure ordinary-night`

Ordinary-night steady-state table: measured load + amortized comparator-regime assumptions vs the nightly call/wall-clock budgets.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--audit-sampling-calls-per-night` | `0.0` | — | — |
| `--audit-sampling-seconds-per-night` | `0.0` | — | — |
| `--cache-dir` | — | — | Cache directory holding the spend ledger (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--calls-per-file` | — | — | Operator-supplied override for calls/file. Omit to re-derive it from the spend ledger (default). When supplied, the snapshot records calls_per_file_source=operator-supplied. |
| `--comparator-amortization-nights` | `7` | — | — |
| `--comparator-calls-per-pair` | `1.0` | — | — |
| `--comparator-pair-count` | — | — | Artifact 1's measured comparator_pair_count (complete-linkage), amortized over --comparator-amortization-nights to derive comparator-pairs-per-night. Overridden by --comparator-pairs-per-night if both are given. |
| `--comparator-pairs-per-night` | — | — | — |
| `--comparator-seconds-per-pair` | `0.0` | — | — |
| `--docs-path` | `docs/measurements/memory-model-measurements.md` | — | Where the snapshot section is written/appended (default: docs/measurements/memory-model-measurements.md). |
| `--dry-run` | off (flag absent) | — | Compute and display the measurement without writing to --docs-path. |
| `--files-per-day` | — | — | Operator-supplied override for files/day of ordinary intake. Omit to re-derive it from the trailing --intake-window-days scan of raw/ (default). When supplied, the snapshot records files_per_day_source=operator-supplied. |
| `--intake-window-days` | `14` | — | Trailing window (days) files/day-of-intake is measured over (default: 14). |
| `--invalidation-wave-calls-per-night` | `0.0` | — | — |
| `--invalidation-wave-seconds-per-night` | `0.0` | — | — |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--nights-in-wave` | — | — | — |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--summary-log` | — | — | Path to a nightly log file containing 'librarian-run-summary' lines, used to derive wall-clock/file. Omit to report wall-clock figures as not-yet-measurable (no fabricated figure). |
| `--total-nights` | — | — | — |
| `--ttl-recheck-calls-per-night` | `0.0` | — | — |
| `--ttl-recheck-seconds-per-night` | `0.0` | — | — |
| `--wall-clock-per-file-seconds` | — | — | Operator-supplied override for wall-clock/file. Omit to re-derive it from --summary-log (default). When supplied, the snapshot records wall_clock_source=operator-supplied. |

## `athenaeum measure push-floor-sweep`

Read-only, zero-spend offline sweep of candidate push relevance floors against a recall-metrics gold set and a push-ledger file. For each backend, population (interactive/headless, from the session transcript's entrypoint) and floor it reports required-page coverage, pushed-irrelevant share (by cause with --causes) and pushed tokens per push, each with a session-cluster interval, and names the strictest floor that loses no gold 'required' page the unfloored push delivered. Output is counts, rates and floor values only.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--causes` | — | — | Optional cause-label YAML: 'version: 1' and 'labels', a mapping of page id to cause. Without it the pushed-irrelevant share is one bucket. |
| `--floor` | — | — | Floors to try for one backend (fts5, keyword or vector). Repeatable. Default: deciles of that backend's observed scores. The exact score of the weakest delivered required page is always added. |
| `--gold-set` | — | — | Recall-metrics gold-set YAML (format: https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/design/recall-metrics.md); tasks are joined to ledger rows by session_id. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of Markdown. |
| `--projects-root` | — | — | Claude Code transcript root, read only for each gold session's entrypoint (default: CLAUDE_CONFIG_DIR env's `projects` dir, else ~/.claude/projects). A session without a transcript is 'unknown'. |
| `--push-ledger` | — | — | Push-ledger JSONL file (_push_records.jsonl). Rows without per-item scores are counted and excluded. |
| `--resamples` | `2000` | — | Bootstrap resamples for the session-cluster intervals (default: 2000). |
| `--seed` | `2611` | — | Bootstrap seed, so a report is reproducible (default: 2611). |

## `athenaeum measure shadow-linkage`

Shadow-mode complete-linkage cluster population over the live wiki store: embeddings only, zero LLM calls, read-only.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--docs-path` | `docs/measurements/memory-model-measurements.md` | — | Where the snapshot section is written/appended (default: docs/measurements/memory-model-measurements.md). |
| `--dry-run` | off (flag absent) | — | Compute and display the measurement without writing to --docs-path. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum measure shadow-parity`

Run the C4 detector and the cluster comparator over the SAME corpus and report their verdict agreement matrix + call multiplier.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cases` | — | — | A corpus YAML in the eval case shape (repeatable). Required — the live-corpus route (--path) is not wired here. |
| `--dry-run` | off (flag absent) | — | Projection only: zero paid calls, nothing written. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--max-usd` | — | — | Hard cost ceiling in USD — aborts before the run starts if the projected lower-bound cost already exceeds it, or mid-run as soon as observed spend crosses it (partial report is still written). |
| `--out` | `measurements` | — | Output directory the dated shadow-parity report is written to (default: measurements). |
| `--path` | `~/knowledge` | — | Reserved for the live-corpus run; unused until then. |

## `athenaeum memory-class`

Memory-taxonomy class maintenance: backfill the memory_class: frontmatter axis across the wiki.

Subcommands:

- `athenaeum memory-class backfill` — Assign memory_class: to pages that lack it — deterministic type-rule map, plus an optional classifier pass over the residual. Dry-run unless --apply. Never overwrites an existing value and never mints 'axiom'.

## `athenaeum memory-class backfill`

Assign memory_class: to pages that lack it — deterministic type-rule map, plus an optional classifier pass over the residual. Dry-run unless --apply. Never overwrites an existing value and never mints 'axiom'.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the assignments. Without this flag the command reports and writes nothing. |
| `--batch-size` | `20` | — | Pages per classifier call (default: 20). |
| `--classifier` | off (flag absent) | — | Also class the residual (auto-memory/preference/feedback/incident/issue and untyped-but-frontmattered pages) with batched LLM calls routed through the 'classify' knob. Off by default: the deterministic rule map needs no model and covers ~97%% of pages. |
| `--dry-run` | off (flag absent) | — | Report without writing. This is already the default; the flag exists so a caller can state it, and it OVERRIDES --apply when both are given (safe mode wins). |
| `--include-retired` | off (flag absent) | — | Do not skip pages carrying 'retired: true'. Off by default — a retired page is on its way out and does not merit a classifier call. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum outbound-lint`

Scan outbound-destined text for PII (emails/phones) before it ships; flag findings (default) or --redact them. Offline, deterministic.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--allow` | — | — | An email or phone number already known to the recipient, which is dropped from the report. Repeatable. |
| `--allowlist-file` | — | — | Path to a file with one allowlisted address per line. |
| `--file` | — | — | Path to a file whose contents are scanned. Mutually exclusive with --text. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON findings instead of plain text (ignored in --redact mode). |
| `--redact` | off (flag absent) | — | Strip mode: print the text with each finding replaced by a redaction placeholder (to stdout) instead of reporting findings. |
| `--text` | — | — | Text to scan, given inline. Mutually exclusive with --file; if neither is given, text is read from stdin. |

## `athenaeum owner`

Manage the knowledge-base owner identity. 'set' creates the owner's person page and records owner.uid.

Subcommands:

- `athenaeum owner set` — Create the owner's person page and record owner.uid and aliases in athenaeum.yaml. Idempotent; never asks for or writes an email or phone.

## `athenaeum owner set`

Create the owner's person page and record owner.uid and aliases in athenaeum.yaml. Idempotent; never asks for or writes an email or phone.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--alias` | `[]` | — | Additional alias for name matching (repeatable). Use full names; a single-word alias is ignored by the name matcher. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--name` | — | — | The owner's full name, e.g. 'Ada Example'. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum pii-restore`

Anchored PII-restore: recover non-PII tokens a [contact redacted -> excluded surface] marker replaced, via rename-following and retro-filename history lookup. Default is dry-run; pass --apply to write fixes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write restorations. Without this flag the command is a dry-run. |
| `--contacts-root` | — | — | Excluded 'pii' surface root, resolved from config by default. Never scanned for markers and never written to. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--knowledge-root` | — | — | Knowledge root / git repo root (default: ~/knowledge). |
| `--limit` | — | — | Cap the number of marker sites scanned (debugging/bounded runs). |
| `--reindex` | off (flag absent) | — | After a successful --apply, rebuild the search index so restored text replaces corrupted text in the vector/fts5 index. Rewriting a page changes its content hash -- WITHOUT this, --apply leaves the corrupted prose live in the index. Ignored on a dry-run. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |
| `--wiki-root` | — | — | Wiki directory to scan for markers (default: <knowledge-root>/wiki). |

## `athenaeum privacy`

Values the privacy rules flag: decide about those pages already have, take an answer back, and see which page writes were held. No value is printed unless you ask `withhold` for it.

Subcommands:

- `athenaeum privacy holds` — The page writes held on this machine because a value was not decided, by page and rule, newest first, and how many withheld values nobody has decided about.
- `athenaeum privacy prune` — Remove the private record of a withheld value that nothing points to any more, after a wait. Counts only, unless --apply is given.
- `athenaeum privacy scrub` — For pages compiled before the check before a write: take email addresses and phone numbers off them and keep each off the wiki. Asks no model. Leaves what you said is not private. Counts only, unless --apply is given.
- `athenaeum privacy settle` — Have the librarian decide about the flagged values on pages that are already there. Each of them that you have not cleared moves to its private place and a pointer stays, also when the librarian is not sure or calls it harmless.
- `athenaeum privacy withhold` — Take a value off a page again after you answered `not private`. Lists what is cleared on the page; you pick by number and type yes. Needs a terminal. Asks no model.

## `athenaeum privacy holds`

The page writes held on this machine because a value was not decided, by page and rule, newest first, and how many withheld values nobody has decided about.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the record is kept in (default: ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Emit JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum privacy prune`

Remove the private record of a withheld value that nothing points to any more, after a wait. Counts only, unless --apply is given.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Mark the records found unused, and remove those marked long enough ago. |
| `--cache-dir` | — | — | Cache directory the marks and undo copies are in (default: ~/.cache/athenaeum). |
| `--dry-run` | off (flag absent) | — | Count only (the default). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum privacy scrub`

For pages compiled before the check before a write: take email addresses and phone numbers off them and keep each off the wiki. Asks no model. Leaves what you said is not private. Counts only, unless --apply is given.

**Positional arguments:**

- `page` — The uid or file name of one page.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all` | off (flag absent) | — | Every page of the wiki. |
| `--apply` | off (flag absent) | — | Write the pages. |
| `--dry-run` | off (flag absent) | — | Count only (the default). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum privacy settle`

Have the librarian decide about the flagged values on pages that are already there. Each of them that you have not cleared moves to its private place and a pointer stays, also when the librarian is not sure or calls it harmless.

**Positional arguments:**

- `page` — The uid or file name of one page.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all` | off (flag absent) | — | Every page of the wiki. |
| `--dry-run` | off (flag absent) | — | Count the undecided values. Asks no model and writes nothing. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum privacy withhold`

Take a value off a page again after you answered `not private`. Lists what is cleared on the page; you pick by number and type yes. Needs a terminal. Asks no model.

**Positional arguments:**

- `page` — The uid or file name of the page.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--include-sensitive` | off (flag absent) | — | Show the values to choose from (default: left out). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum provenance`

Read-only provenance-ledger lookups. `adapter --uid <uid>` prints which adapter/source produced a compiled page, from the adapter-provenance ledger.

Subcommands:

- `athenaeum provenance adapter` — Print the adapter-provenance ledger row(s) recorded for one compiled page uid -- source, source_object_id, raw_ref, and the captured adapter fields -- or say none were recorded.

## `athenaeum provenance adapter`

Print the adapter-provenance ledger row(s) recorded for one compiled page uid -- source, source_object_id, raw_ref, and the captured adapter fields -- or say none were recorded.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory whose store holds the ledger (default: ~/knowledge). |
| `--uid` | — | — | The compiled page's durable uid. |

## `athenaeum push-metrics`

Push-precision + coverage baseline: compute/record the precision snapshot, sample sessions for a human-reviewed coverage-audit worksheet, record a single hook-path push, stream the documented NDJSON tail contract over the ledgers, and sample/score the `used` heuristic against human labels.

Subcommands:

- `athenaeum push-metrics baseline` — Compute precision + coverage over a window; write the dated snapshot to docs/measurements/memory-model-measurements.md. Refuses to write (exit 1) when the window has zero reference-determination records. See --dry-run to inspect without writing.
- `athenaeum push-metrics coverage-audit` — Sample N sessions' push records into a worksheet of the structural facts hash-only records support (candidate-pool size, tier/scope concentration, filter removal, policy-set bounds) — never a per-candidate marking or a measured miss rate.
- `athenaeum push-metrics follow-through` — Per-pushed-page classification: joins the push ledger to the pushing sessions' own transcripts and reports, in counts and rates only (no session ids, page ids, page text or query text), whether each pushed page was opened afterward (via recall/read_entity/a file read), cited without opening, neither, or opened in a session that never pushed it. Only an open AFTER the push counts as following it. No model calls. Segmented by session length (user turns) and by interactive-vs-headless, a launch-surface proxy read from the transcript 'entrypoint' field (see athenaeum.follow_through's module docstring).
- `athenaeum push-metrics liveness` — Read-only assertion: PASS if any of the most recent --window rows is sidecar-tagged, FAIL (exit 1) if --window rows exist and none is, INCONCLUSIVE (exit 0) if fewer than --window rows are recorded (including an absent ledger).
- `athenaeum push-metrics pull-diagnosis` — Per turn window that received a proactive push: how often the agent pulled, from athenaeum (recall/read_entity calls) or from native auto-memory (a read of a topic file under projects/<scope>/memory/), and whether the recall tool was deferred behind tool search or its server failed. Counts and rates only (no session ids, page ids, paths or text); no model calls; read-only.
- `athenaeum push-metrics record` — Record one hook-path push: the fire-and-forget entry point the per-turn UserPromptSubmit recall hook calls with the session id and the ids it actually injected. Writes a push record tagged source=hook, distinct from an explicit MCP `recall` push (no source key) and the `athenaeum context` sidecar adapter (source=sidecar). Always exits 0 — see this subcommand's own docstring.
- `athenaeum push-metrics sample-for-labelling` — Stratified sample of pushed pages, by session-length bucket and population, written as a labelling-ready JSONL worksheet. Tooling only — never fills in the relevant/changed_work judgments itself.
- `athenaeum push-metrics score-used` — Score the `used` heuristic (push_metrics.determine_references) against a human-labelled file: precision, recall, and the relevant/irrelevant breakdown of unused pushes, with Wilson confidence intervals.
- `athenaeum push-metrics tail` — Stream NDJSON — one object per push record and per reference-determination record, newest-last. Read-only; never mutates the ledgers. See 'push-metrics tail — the public NDJSON contract' in https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/configuration.md for the documented --json record shape, schema version, and compatibility note.

## `athenaeum push-metrics baseline`

Compute precision + coverage over a window; write the dated snapshot to docs/measurements/memory-model-measurements.md. Refuses to write (exit 1) when the window has zero reference-determination records. See --dry-run to inspect without writing.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--docs-path` | `docs/measurements/memory-model-measurements.md` | — | Where the snapshot section is written/appended (default: docs/measurements/memory-model-measurements.md). |
| `--dry-run` | off (flag absent) | — | Compute and display the baseline without writing to --docs-path. This is the read-only way to check whether a baseline is computable — combine with --json for a read-only machine-readable inspection. Note: --json alone does NOT suppress the write; use --dry-run for that. |
| `--exclude-session` | — | — | Exclude a KNOWN-synthetic session id (e.g. one that ran the test suite and leaked fixture pushes into the ledger) from the precision/session counts. Repeatable. Excluded sessions and their record counts are always reported, never silently dropped. Accepts the full session id or an unambiguous prefix of exactly one known session id; a value matching zero or multiple known session ids is a hard error (exit 1), never a silent zero-effect success. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--since` | — | — | Window lower bound: relative (7d/24h/30m/2w) or absolute ISO-8601. Default: the whole ledger (instrument-enabled to now). |

## `athenaeum push-metrics coverage-audit`

Sample N sessions' push records into a worksheet of the structural facts hash-only records support (candidate-pool size, tier/scope concentration, filter removal, policy-set bounds) — never a per-candidate marking or a measured miss rate.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--exclude-session` | — | — | Exclude a KNOWN-synthetic session id (same semantics as `baseline --exclude-session`) from being sampled and from other sessions' candidate lists. Repeatable. Excluded sessions and their record counts are always reported, never silently dropped. Accepts the full session id or an unambiguous prefix of exactly one known session id; a value matching zero or multiple known session ids is a hard error (exit 1), never a silent zero-effect success. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--n` | `10` | — | Number of sessions to sample (default: 10). |
| `--output` | `coverage-audit-worksheet.json` | — | Worksheet output file (default:./coverage-audit-worksheet.json). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--seed` | — | — | Optional deterministic sample seed (test/repro seam). |

## `athenaeum push-metrics follow-through`

Per-pushed-page classification: joins the push ledger to the pushing sessions' own transcripts and reports, in counts and rates only (no session ids, page ids, page text or query text), whether each pushed page was opened afterward (via recall/read_entity/a file read), cited without opening, neither, or opened in a session that never pushed it. Only an open AFTER the push counts as following it. No model calls. Segmented by session length (user turns) and by interactive-vs-headless, a launch-surface proxy read from the transcript 'entrypoint' field (see athenaeum.follow_through's module docstring).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledger (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--medium-max-user-turns` | — | — | Sessions with fewer user turns than this (and at least the short cutoff) are 'medium'; the rest are 'long' (default: 25). |
| `--projects-root` | — | — | Claude Code transcript root, holding <root>/<scope>/<session_id>.jsonl (default: CLAUDE_CONFIG_DIR env's `projects` dir, else ~/.claude/projects). |
| `--short-max-user-turns` | — | — | Sessions with fewer user turns than this are 'short' (default: 5). |

## `athenaeum push-metrics liveness`

Read-only assertion: PASS if any of the most recent --window rows is sidecar-tagged, FAIL (exit 1) if --window rows exist and none is, INCONCLUSIVE (exit 0) if fewer than --window rows are recorded (including an absent ledger).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--running-version` | — | — | Version of the long-lived server being checked, compared with the installed one. Default: the version of this command itself. |
| `--window` | — | — | Row-count window to check (default: athenaeum.push_metrics.LIVENESS_WINDOW). |

## `athenaeum push-metrics pull-diagnosis`

Per turn window that received a proactive push: how often the agent pulled, from athenaeum (recall/read_entity calls) or from native auto-memory (a read of a topic file under projects/<scope>/memory/), and whether the recall tool was deferred behind tool search or its server failed. Counts and rates only (no session ids, page ids, paths or text); no model calls; read-only.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all-headless-windows` | off (flag absent) | — | Count every pushed window of a headless session, not only its first (the default matches the 2026-11-15 report). |
| `--before` | — | — | Ignore proactive pushes at or after this ISO-8601 instant (the 2026-11-15 report used 2026-11-15T00:00:00Z). |
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledger (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--projects-root` | — | — | Claude Code transcript root, holding <root>/<scope>/<session_id>.jsonl (default: CLAUDE_CONFIG_DIR env's `projects` dir, else ~/.claude/projects). |

## `athenaeum push-metrics record`

Record one hook-path push: the fire-and-forget entry point the per-turn UserPromptSubmit recall hook calls with the session id and the ids it actually injected. Writes a push record tagged source=hook, distinct from an explicit MCP `recall` push (no source key) and the [`athenaeum context`](#athenaeum-context) sidecar adapter (source=sidecar). Always exits 0 — see this subcommand's own docstring.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | — | Optional retrieval-backend label, recorded as-is. |
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--id` | — | — | One id actually injected into the turn. Repeatable. Replaced entirely (not merged) when --stdin-json supplies an `ids` array. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--query` | — | — | Optional raw query text for this push — only its hash is ever retained. |
| `--session-id` | — | — | Consuming session id. Falls back to CLAUDE_CODE_SESSION_ID / CLAUDE_SESSION_ID (push_metrics.resolve_session_id) when omitted and --stdin-json was not passed, or its payload carried none. |
| `--stdin-json` | off (flag absent) | — | Read {"session_id":..., "ids": [...], "query":..., "backend":...} from stdin (hook-input shape, mirrors `athenaeum context --stdin-json`). |

## `athenaeum push-metrics sample-for-labelling`

Stratified sample of pushed pages, by session-length bucket and population, written as a labelling-ready JSONL worksheet. Tooling only — never fills in the relevant/changed_work judgments itself.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--exclude-session` | — | — | Exclude a KNOWN-synthetic session id from the sampling pool (same semantics as `coverage-audit --exclude-session`). Repeatable. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--medium-max` | `10` | — | Push-record count at/below which a session is bucketed 'medium' (above 'short'); anything higher is 'long' (default: 10). |
| `--n-per-stratum` | `10` | — | Max pushed pages to sample from EACH (length, population) stratum (default: 10). |
| `--output` | — | — | Worksheet output file. Defaults under the cache dir (athenaeum.push_used_scoring.default_sample_output_path) — never inside this repo's working tree. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--seed` | — | — | Optional deterministic sample seed (test/repro seam). |
| `--short-max` | `3` | — | Push-record count at/below which a session is bucketed 'short' (default: 3). |

## `athenaeum push-metrics score-used`

Score the `used` heuristic (push_metrics.determine_references) against a human-labelled file: precision, recall, and the relevant/irrelevant breakdown of unused pushes, with Wilson confidence intervals.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--confidence` | `0.95` | — | Confidence level for the Wilson score interval: one of 0.80, 0.90, 0.95, 0.98, 0.99 (default: 0.95). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--labels` | — | — | REQUIRED. Path to a fully-labelled JSONL file (one {session_id, push_id, relevant, changed_work} object per line). Label files live OUTSIDE this repo — there is no default. |
| `--output` | — | — | Report output file. Defaults under the cache dir (athenaeum.push_used_scoring.default_score_output_path) — never inside this repo's working tree. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--projects-root` | — | — | Claude Code `~/.claude/projects` root to read transcripts from when calling determine_references (default: athenaeum.transcript_verify.default_projects_root — the real live root; override for a test/repro run against a scratch tree). |

## `athenaeum push-metrics tail`

Stream NDJSON — one object per push record and per reference-determination record, newest-last. Read-only; never mutates the ledgers. See 'push-metrics tail — the public NDJSON contract' in https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/configuration.md for the documented --json record shape, schema version, and compatibility note.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--follow` | off (flag absent) | — | After draining the ledgers, keep polling and emit records appended afterward, like `tail -f`. Without it, drain and exit. Runs until interrupted (e.g. Ctrl-C). |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--last` | — | — | With --reference-only: emit the latest reference record of each of the last N distinct sessions, oldest first, reading only the end of the reference ledger. 0 emits nothing. Ignores --session/--since; cannot be combined with --follow. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--reference-only` | off (flag absent) | — | Emit only reference-determination records. Required by --last. |
| `--session` | — | — | Only emit records for this consuming session id (exact match). Without this, a viewer process that itself calls recall observes its own pushes mixed into the stream. |
| `--since` | — | — | Only emit records timestamped at/after this bound: relative (7d/24h/30m/2w) or absolute ISO-8601. Default: the whole ledger. |

## `athenaeum quarantine`

Quarantine maintenance. 'requeue' releases legacy one-shot quarantine entries (LLM-call / wall-clock bound, no attempt history) back into raw/ so they run under the retry schedule; 'release --id <id>' releases any one pending record (legacy or scheduled). Dry-run unless --apply.

**Positional arguments:**

- `action` (choices: requeue, release)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write changes. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--id` | — | — | Quarantine record id (release only). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum query-topics`

Extract substantive search topics from a prompt (Haiku). Used by the UserPromptSubmit hook to rewrite queries before FTS5/vector search. Prints one topic per line to stdout; empty output means fall back to the caller's built-in extractor.

**Positional arguments:**

- `prompt` — The user's raw message.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--knowledge-root`, `--path` | — | — | Knowledge directory whose athenaeum.yaml supplies models.topic (default: ~/knowledge). --path is an alias, matching init/status/serve. |
| `--timeout` | `3.0` | — | Seconds to wait for the LLM before giving up (default: 3.0) |

## `athenaeum quiesce`

Pause `ingest --if-triggered` without touching the run lock: --for/--reason sets a sentinel, --release clears it, --status reads it. A cooperative alternative to `launchctl bootout` for corpus write lanes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--for` | — | — | How long to quiesce, as <number>[h\|m\|s] (default unit hours), e.g. 2h, 90m, 3600s. Capped at the configured maximum (librarian.quiesce.max_hours, default 6h) — a longer request is rejected with a clear error, never silently clamped. Required (together with --reason) unless --release or --status is given. |
| `--force` | off (flag absent) | — | Override the holder check: with --release, remove a sentinel held by a DIFFERENT holder; with the default set mode, overwrite an ACTIVE sentinel held by a different holder. Without --force, both cases are refused (exit 1) rather than silently clobbering another party's quiesce. Rejected in combination with --status. |
| `--holder` | — | — | Who/what is holding the quiesce, recorded in the sentinel. Default: '<user>@<hostname>' (see _default_holder) — pass this explicitly for a lane that wants a more specific self-identification (e.g. a hestia lane name) than the OS user. Also usable with --release, to identify the caller asking to release. |
| `--path` | — | — | Knowledge directory the sentinel lives next to the run lock under (default: ~/knowledge). |
| `--reason` | — | — | Free-text reason recorded in the sentinel, for `--status` and for the log line `ingest --if-triggered` emits when it finds an active quiesce. Required (together with --for) unless --release or --status is given. |
| `--release` | off (flag absent) | — | Remove the quiesce sentinel, if present. Idempotent — a no-op, not an error, when nothing is quiesced. Refuses (exit 1) when an ACTIVE sentinel belongs to a different --holder, unless --force is given. Mutually exclusive with --status and with --for/--reason; --holder and --force ARE allowed alongside it. |
| `--status` | off (flag absent) | — | Read-only: report whether a sentinel is currently active (and its holder/reason/expiry if so). Never writes anything, always exits 0. Mutually exclusive with --release and with --for/--reason/--holder/--force. |

## `athenaeum raised-from-lint`

Read-only: list every page whose raised_from provenance block is malformed, or whose raise: source disagrees with it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON (a list of findings) instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum recall`

Search the wiki from the shell (one tab-separated hit per line)

**Positional arguments:**

- `query` — Search query string

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as-of` | — | — | Temporal 'as-of' view. Return the wiki as it stood on this date — pages outside their [valid_from, valid_until] window then are excluded; a fact valid then but expired now is included. Builds a throwaway as-of index in a scratch cache dir (indexed backends) or filters at query time (keyword); the live index is untouched. Unset = today. |
| `--backend` | — | keyword, fts5, vector | Override configured backend (default: read from athenaeum.yaml) |
| `--cache-dir` | — | — | Cache directory (default: ~/.cache/athenaeum) |
| `--include-sensitive` | off (flag absent) | — | Also resolve each matching entity's SENSITIVE fields — contact data for a person, and whatever else the operator routes off-corpus for any other class. Appended to each hit line as tab-separated `field=value` pairs; a withheld field appears as `field=[redacted:N]` so withheld never looks like absent. Default off, and free when off: no excluded surface is scanned at all. The join runs strictly AFTER the temporal and recallable filters, so it can never widen what this command returns. |
| `--json` | off (flag absent) | — | Print a free-text query's hits as one JSON array (one object per hit: score, filename, preview, uid, type, uncompiled) instead of tab-separated lines. A handle-shaped query already prints JSON and is unchanged. Sensitive fields (--include-sensitive) are not joined into the array. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--top-k` | `5` | — | Maximum results to return (default: 5) |
| `--type` | `[]` | — | Narrow to one or more entity classes (a page's `type:`), repeatable (OR semantics). Opaque, NOT validated against wiki/_schema/types.md — see the MCP `entity_schema` tool for the declared/observed registry. Unset = every class (default, unchanged behavior). An unrecognized value prints the deployment's known classes instead of a bare 'no results'. |
| `--usage-class` | `[]` | observed, provider, unclassified | With --include-sensitive, return only sensitive values of this usage class (repeatable; one of observed, provider, unclassified). Matches `entity --usage-class`. Default: every value. |

## `athenaeum receipts`

Seal, verify and anchor the transcript-receipt ledger. `seal` signs every unsealed line range and needs the configured signing key to be reachable; `verify` checks every seal against the live ledger and needs only the public key; `anchor` externally timestamps every changed partition and mirrors the anchor records off-machine, and needs the run lock; `attest-readout` reports witnessed hits and every provenance miss as an incident, read-only. Output is partitions, line ranges, counts and enum labels only, never receipt content.

Subcommands:

- `athenaeum receipts anchor` — Anchor every receipt partition that changed since its own last anchor and the witness chain head, upgrade pending OpenTimestamps proofs, and mirror the anchor records into wiki/_witness_anchors/ so they leave the machine with the pushed knowledge repo. Takes the run lock; needs no signing key. The nightly run does this itself at the end of its run.
- `athenaeum receipts attest-readout` — Report witnessed hits and every provenance miss as an incident, from the receipt ledger and the witness index only. Also reports the unsigned-line count, anchor coverage, the witness hook errors by class, errno and step, and the session-close deficit. Read-only: no key, no run lock. Exits 5 when any incident exists; there is no tolerated miss rate and no window beyond --since.
- `athenaeum receipts seal` — Sign every unsealed range in every receipt partition. Requires a reachable signing key, so this is a supervised or batched step rather than part of the nightly run.
- `athenaeum receipts verify` — Report unsealed ranges and seals that no longer verify, by partition and line range. Needs only the public key.

## `athenaeum receipts anchor`

Anchor every receipt partition that changed since its own last anchor and the witness chain head, upgrade pending OpenTimestamps proofs, and mirror the anchor records into wiki/_witness_anchors/ so they leave the machine with the pushed knowledge repo. Takes the run lock; needs no signing key. The nightly run does this itself at the end of its run.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum receipts attest-readout`

Report witnessed hits and every provenance miss as an incident, from the receipt ledger and the witness index only. Also reports the unsigned-line count, anchor coverage, the witness hook errors by class, errno and step, and the session-close deficit. Read-only: no key, no run lock. Exits 5 when any incident exists; there is no tolerated miss rate and no window beyond --since.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--since` | — | — | Only count records from this YYYY-MM month onwards (receipt partition month / witness line month). Default: every month. |

## `athenaeum receipts seal`

Sign every unsealed range in every receipt partition. Requires a reachable signing key, so this is a supervised or batched step rather than part of the nightly run.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum receipts verify`

Report unsealed ranges and seals that no longer verify, by partition and line range. Needs only the public key.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum recompile`

Page-recompile maintenance pass: a read-only candidate scan, a shadow-only planner, a plan viewer, an applied-plan lister, and the applier and its undo, which DO write pages.

Subcommands:

- `athenaeum recompile apply` — Apply ONE structure-only recompile plan: writes the recompiled parent and its new sub-pages atomically, checks that no content or citation was lost, and records the undo-relevant ledger fields. Refuses a stale plan (the page changed since it was made) and any plan that is not structure-only. Runs under the run lock; exits 75 while another process holds it.
- `athenaeum recompile candidates` — Scan for active pages over librarian.page_size_threshold_chars or flagged needs_split: true, and report counts only -- no page name, uid, or filename is ever printed. Read-only: no run lock, no writes, no LLM call.
- `athenaeum recompile generic-headings` — Find active pages whose name is a configured generic document heading (Open Questions, Summary,...; librarian.generic_heading_names / generic_heading_allowlist) and, with --apply, flag them needs_split so the recompile pipeline re-homes their sections. Dry-run by default; --apply runs under the run lock; exits 75 while another process holds it. No LLM call.
- `athenaeum recompile list` — List recompile plans. --applied lists every applied plan -- manual or unattended alike -- with its plan id, uid, timestamp, and the counts of sub-pages created and sections merged. Read-only: no run lock, no writes, no LLM call.
- `athenaeum recompile plan` — Plan the recompilation of ONE page (--uid) and append the plan to wiki/_page_recompiles.jsonl as a shadow record. Writes no page.
- `athenaeum recompile show` — Print a recorded plan by its plan id.
- `athenaeum recompile undo` — Undo an applied recompile plan: restores every page the apply touched from its recorded pre-image and deletes the sub-pages it created. If any touched page changed since the apply, it writes nothing and raises a decision item carrying a diff per changed page; if another page already links to a created sub-page, it refuses and reports how many such links there are. Runs under the run lock; exits 75 while another process holds it.

## `athenaeum recompile apply`

Apply ONE structure-only recompile plan: writes the recompiled parent and its new sub-pages atomically, checks that no content or citation was lost, and records the undo-relevant ledger fields. Refuses a stale plan (the page changed since it was made) and any plan that is not structure-only. Runs under the run lock; exits 75 while another process holds it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Print the outcome as JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--plan` | — | — | an exact plan id to apply |
| `--uid` | — | — | uid of the page to apply the latest valid plan for |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum recompile candidates`

Scan for active pages over librarian.page_size_threshold_chars or flagged needs_split: true, and report counts only -- no page name, uid, or filename is ever printed. Read-only: no run lock, no writes, no LLM call.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum recompile generic-headings`

Find active pages whose name is a configured generic document heading (Open Questions, Summary,...; librarian.generic_heading_names / generic_heading_allowlist) and, with --apply, flag them needs_split so the recompile pipeline re-homes their sections. Dry-run by default; --apply runs under the run lock; exits 75 while another process holds it. No LLM call.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write needs_split: true on each matching page (default: report only). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Print the rows as JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum recompile list`

List recompile plans. --applied lists every applied plan -- manual or unattended alike -- with its plan id, uid, timestamp, and the counts of sub-pages created and sections merged. Read-only: no run lock, no writes, no LLM call.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--applied` | off (flag absent) | — | List applied plans (currently the only listing mode). |
| `--json` | off (flag absent) | — | Print the rows as a JSON array. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum recompile plan`

Plan the recompilation of ONE page (--uid) and append the plan to wiki/_page_recompiles.jsonl as a shadow record. Writes no page.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--dry-run` | off (flag absent) | — | Run the planner but append nothing to the ledger. |
| `--json` | off (flag absent) | — | Print the plan as JSON. |
| `--no-verify` | off (flag absent) | — | Skip the verify-knob check of the parent summary. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--uid` | — | — | uid of the page to plan |

## `athenaeum recompile show`

Print a recorded plan by its plan id.

**Positional arguments:**

- `plan_id` — plan id, as printed by `recompile plan`

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Print the record as JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum recompile undo`

Undo an applied recompile plan: restores every page the apply touched from its recorded pre-image and deletes the sub-pages it created. If any touched page changed since the apply, it writes nothing and raises a decision item carrying a diff per changed page; if another page already links to a created sub-page, it refuses and reports how many such links there are. Runs under the run lock; exits 75 while another process holds it.

**Positional arguments:**

- `plan_id` — plan id of the apply to undo

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--dry-run` | off (flag absent) | — | Report whether the undo would be direct, queued or refused, and why. Writes nothing -- no page, no ledger record, no decision item, no snapshot commit. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Print the outcome as JSON. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum reconcile`

Retire pending raw-intake files whose content is already materialized in the wiki (dual-write cleanup). Default is dry-run; pass --apply to remove.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Remove reconciled files via `git rm` + commit. Without this flag, the command is a dry-run: nothing is written. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--import-commit` | — | — | Git commit (in --knowledge-root) at which the source dual-wrote raw intake and wiki pages together. No default — pass the exact SHA for the dual-write event you are reconciling. |
| `--knowledge-root` | — | — | Knowledge root (default: ~/knowledge). Must be a git repo containing --import-commit. |
| `--source` | `drive` | — | raw/<source>/ tree to reconcile (default: drive). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum recover-parked`

One-shot recovery of observations parked by refused oversize merges: 'restore' writes the raw files listed in a manifest back from git history so the next librarian run ingests them; 'resolve' then archives the matching pending questions once their files have been consumed. Dry-run unless --apply. Counts only on stdout.

**Positional arguments:**

- `phase` (choices: restore, resolve)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write changes. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--manifest` | — | — | JSON list of {question_id, conflict_type, entity, raw_path, last_commit} rows. Host-side file; never commit it. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--state` | — | — | Recovery state file (default: recovery-state.json beside the manifest). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum recovery-yield`

Read-only readout of the auto-memory origin-recovery yield signal: recovered/uncited counters, basis split, resolved threshold, and the corpus share of type:auto-memory pages with sources:[]. One JSON object on stdout, exit 0 always, no side effects.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory the signal sidecar lives under (default: ~/.cache/athenaeum) |
| `--path` | `~/knowledge` | — | Knowledge directory for the corpus scan (default: ~/knowledge). The signal fields are reported regardless of whether this exists. |

## `athenaeum registry`

Compile the source-handle registry.json (entity uid → handle set) from wiki entity frontmatter. Deterministic, no LLM; emits a well-formed registry even when no handles are populated yet.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--out` | — | — | Where to write registry.json (default: <knowledge-root>/registry.json). |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |
| `--stdout` | off (flag absent) | — | Print the registry JSON to stdout instead of writing a file. |

## `athenaeum reindex`

Rebuild the search index, per config: FTS5, or vector and the FTS5 index recall reads beside it. --incremental (default) applies only the hash-diff delta; --full rebuilds from scratch. The incremental delta is keyed off each file's whole-content hash, not off how its frontmatter is parsed, so a page whose on-disk text has not changed since it was last indexed is hash-matched and skipped even after a parser fix lands -- an index built before the block-list aliases:/tags: parser fix keeps stale, empty aliases/tags columns for any page an --incremental run does not otherwise touch. Only --full re-parses every page from scratch and refills them. To check the result, run `SELECT COUNT(*) FROM wiki WHERE aliases != ''` against cache-dir/wiki-index.db (swap in tags for the other column). The vector backend disables onnxruntime's telemetry client at import, before it can start its background worker thread, to prevent a shutdown-time crash in that thread.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as-of` | — | — | Build an as-of index reflecting the wiki as it stood on this date (pages outside their [valid_from, valid_until] window then are excluded). Always a full build; point --cache-dir at a scratch directory so the live index is not overwritten, then `recall --cache-dir <that>`. Unset = today (the normal live index). |
| `--backend` | — | fts5, vector | Override configured backend (default: read from athenaeum.yaml). fts5 builds that index alone; vector builds both. |
| `--cache-dir` | — | — | Cache directory (default: ~/.cache/athenaeum) |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--full` | off (flag absent) | — | Wipe and fully rebuild instead of applying only the changed/added/deleted delta. Use for seeding or after an embedding-model change; default is incremental. |
| `--incremental` | off (flag absent) | — | Apply only the changed/added/deleted hash-diff delta. This is the DEFAULT; the flag makes it explicit. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum relate`

Set or remove the parent/child page relation by hand. `--child <uid> --parent <uid>` attaches it (via: manual); `--child <uid> --detach` removes it. Runs under the run lock; exits 75 while another process holds it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--child` | — | — | The child page's uid. |
| `--detach` | off (flag absent) | — | Remove --child's current parent relation. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--parent` | — | — | The parent page's uid to attach --child under. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum relevance-policy`

List the effective relevance-policy rules (always/never capture rules from wiki/_schema/relevance-policy.md) in evaluation order, last match wins. An `always` rule also protects matching pages from retire, decay-sweep and audit retirement candidates. Read-only.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

Subcommands:

- `athenaeum relevance-policy report` — List existing wiki pages that match each `never` rule (read-only; a new `never` rule applies forward only) and how many live pages each `always` rule protects from retirement.

## `athenaeum relevance-policy report`

List existing wiki pages that match each `never` rule (read-only; a new `never` rule applies forward only) and how many live pages each `always` rule protects from retirement.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | — | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum repair`

Repair YAML-frontmatter corruption in wiki files. Default is dry-run; pass --apply to write fixes.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all` | off (flag absent) | — | Run all repair passes in sequence (tag-indent then value-quoting). |
| `--apply` | off (flag absent) | — | Write fixes. Without this flag, the command is a dry-run. |
| `--backfill-sources` | off (flag absent) | — | Re-classify memories whose source was DEFAULTED to `claude:inferred` against their origin transcript: user-stated / agent-observed upgrades, else confirm inferred. |
| `--board-marker` | `mural-board-summary/` | — | --board-retellings: a footnote source containing this text counts as one board citation (default: mural-board-summary/). |
| `--board-retellings` | off (flag absent) | — | List live pages citing at least --min-board-sources board-summary records: the pages most likely to retell boards instead of summarising them. Read-only by default; with --flag-recompile --apply, marks each `needs_split: true` so `athenaeum recompile` (the LLM condensing path) picks it up. A page genuinely about a workshop or engagement that cites many board summaries is listed too; raise --min-board-sources, or skip such pages, before --flag-recompile --apply. Not included in --all. |
| `--bounce-fold` | off (flag absent) | — | Fold slug-keyed bounce marks stranded by an older resolve path onto the person record that already lists the same address. Not included in --all — see module docstring. |
| `--contact-records` | off (flag absent) | — | Fold contact records left behind by earlier merges onto the canonical uid's record, and retire slug-only duplicate copies of a uid's record. A copy holding values or facts the uid-named copy lacks is folded onto it first. Counts (and, for page-less uids, bare uids) only. Duplicates whose names or per-address validity differ are reported, never touched. Page-less uids with no merge record are reported, and retired only with --retire-pageless --apply. Not included in --all. |
| `--contacts-root` | — | — | --bounce-fold / --contact-records: override the contacts surface root (defaults to the configured `pii` entity-class surface under --knowledge-root). |
| `--flag-recompile` | off (flag absent) | — | --board-retellings --apply: mark each listed page `needs_split: true` so it becomes a page-recompile candidate. Dry-run only counts. |
| `--fold-targets` | off (flag absent) | — | Rewrite a tombstone's dangling bare-slug `folded_into` (naming no file when the canonical lives at <uid>-<slug>.md) to the resolved canonical's filename stem, when the bare slug resolves to exactly one live page. Ambiguous (0 or >1 candidates) slugs are reported, never touched. Not included in --all. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--knowledge-root` | — | — | Knowledge root (default: ~/knowledge). For --backfill-sources, auto-memory is read from <root>/raw/auto-memory, and the contacts surface is resolved from it via the configured storage mapping unless --contacts-root overrides that. |
| `--legacy-source-slugs` | off (flag absent) | — | Migrate legacy bare-slug `source:` values to typed `script:<slug>` form. |
| `--limit` | — | — | --backfill-sources: cap memories acted on per run (bounded resumable batch). Idempotency makes the resume implicit. |
| `--min-board-sources` | `10` | — | --board-retellings: minimum board-summary citations (default 10). |
| `--projects-root` | — | — | Transcript root for --backfill-sources (default: ~/.claude/projects). |
| `--retire-pageless` | off (flag absent) | — | --contact-records --apply only: retire every page-less uid (a live contact record whose uid has no live page and no merge record) through the same fold-or-retire helper a page removal uses, with no successor. Ignored without --contact-records --apply; dry-run still only reports them. |
| `--stacked-frontmatter` | off (flag absent) | — | Merge a block stacked on top of a page's own frontmatter back into it, when it is one a fold left (it holds `aliases:` or `merge_rejected_with:` and no uid, type or name) and no value would be lost or rewritten differently. Every other stack is reported with its reason, never touched, and makes the exit code non-zero; a page merged with a block still under its own is reported as partly merged. Read the dry-run list before `--apply`: a page with `aliases:` and no uid, type or name above an example block looks the same as fold damage. An applied rewrite re-renders the block (YAML comments dropped, quoting normalised, CRLF becomes LF) and is not committed. Not included in --all. |
| `--tag-indent` | off (flag absent) | — | Normalize block-list indentation under top-level keys (tags:, emails:, aliases:,...). |
| `--tombstone-pairs` | off (flag absent) | — | Remove the unprefixed `<slug>.md` duplicate of each same-uid `<uid>-<slug>.md` pair where BOTH files are tombstones of one page, repointing any `folded_into` that names it. Pairs with a live file and genuine collisions are reported, never touched. Not included in --all. |
| `--tombstone-status` | off (flag absent) | — | Restore `status: folded` on every page that carries `folded_into:` but another status. Not included in --all. |
| `--trailing-prose` | off (flag absent) | — | Move prose that sits after a page's footnote definitions up above them, in order and unchanged. Lossless and idempotent. Not included in --all. |
| `--value-quoting` | off (flag absent) | — | Quote unquoted YAML values that break safe_load (values starting with '-' or '['). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |
| `--wiki-root` | — | — | Wiki folder of the knowledge store: its wiki/ or a surface root (default: <knowledge-root>/wiki). Needs --knowledge-root (one store owns one wiki). |

## `athenaeum reresolve-questions`

Re-resolve open proposal-less pending questions (self-heal transient cap/offline escalations)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum resolve-handles`

Look up many handles (for example email addresses) in one process

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory (default: ~/.cache/athenaeum) |
| `--file` | — | — | Read handles from this file, one per line (default: stdin) |
| `--include-sensitive` | off (flag absent) | — | Include each resolved entity's sensitive values (with their facts), as `recall --include-sensitive` does for one handle. Default off: each withheld field is reported as a redaction marker naming how many values exist, so withheld never looks like absent. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--usage-class` | `[]` | observed, provider, unclassified | With --include-sensitive, return only sensitive values of this usage class (repeatable; one of observed, provider, unclassified). Default: every value. |

## `athenaeum retire`

Retire information by uid, in whichever store holds it: a wiki page, a contact record or an off-corpus record. Only what the caller can access is retired: a uid on a store the caller cannot read reads as unknown, and one on a store the caller cannot write is refused by name. Default is dry-run; --apply takes a provenance snapshot commit, removes, reindexes and records --reason. Unknown, ambiguous or refused uids abort the whole run before any write. Recovery is git-only: a retired page's or contact record's content lives in the provenance-snapshot commit (HEAD~1 immediately after that store's archive commit) — run `git show <that-commit-sha>:<path>` to recover it, or `git log --diff-filter=D -- <path>` first if you need to find the commit. an off-corpus record is erased, not archived: that store keeps no history, so it cannot be recovered. For wiki pages only, `--mode tombstone` retires reversibly instead (file and history kept, fold tombstones carried, undone by `--restore`), and a page may be named by filename stem. It names the contact files of the person that stay: a page's contact records are only renamed to `.retired`. While a private folder that held contact details is away, a person's page is refused unless --force-retire is given.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Retire the selection. Pages: a two-commit pair (provenance snapshot, then git rm + wiki index rebuild + pending-merge withdrawal), the pages' contact records settled, then the recall index rebuilt. Contact records: a two-commit pair, then the persisted contact-record index updated. Off-corpus records: erased with both index shards. Without this flag the command is a dry-run. Recovery is git-only: a retired page's or contact record's content lives in the provenance-snapshot commit (HEAD~1 immediately after that store's archive commit) — run `git show <that-commit-sha>:<path>` to recover it, or `git log --diff-filter=D -- <path>` first if you need to find the commit. an off-corpus record is erased, not archived: that store keeps no history, so it cannot be recovered. |
| `--backend` | — | fts5, vector | Override the recall index backend for the rebuild (default: read from athenaeum.yaml). --apply only. |
| `--cache-dir` | — | — | Cache directory for the recall index rebuild, the persisted contact-record index and the off-corpus index shards (default: ~/.cache/athenaeum). --apply only. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--force-retire` | off (flag absent) | — | Override a retirement guard: retire pages a relevance-policy `always` rule protects, the contact records of a uid whose page is live (they would otherwise be its only contact records), or a page whose contact records are in a private folder that is away. The override is recorded in the archive commit message, and a policy override also in wiki/_relevance_policy_audit.jsonl. |
| `--mode` | `archive` | archive, tombstone | archive (default): git rm, recovery is git-only. tombstone: reversible retirement of wiki pages, for a page family that is out of scope. Keeps each file (`status: retired`, `retired_reason`, `retired_at`, and the prior status/embedded lines for an exact restore), carries every page folded into a named page, drops them from recall and from the comparator, and withdraws pending merges and coordinate/question items that name them. Each --uids entry may be a uid or a filename stem (`my-page` or `my-page.md`). Undo with --restore. |
| `--pageless` | off (flag absent) | — | Select every contact record `athenaeum contact-surface-lint` reports as page-less (no live page and no merge record). Prints, per uid, the record count, each value masked, whether the value also lives on a live record, and the commit that added the record; --apply retires the selection. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--reason` | — | — | Why this information is being retired (required unless --restore). Recorded verbatim in the archive commit messages, every withdrawn pending-merge proposal's archive note, and the off-corpus retirement ledger (--apply only). In --mode tombstone it is also stamped on each page as `retired_reason`. |
| `--restore` | off (flag absent) | — | Bring pages retired with --mode tombstone back byte for byte (named by uid or filename stem; a named fold canonical restores the pages carried with it). Dry-run unless --apply. Withdrawn pending merges and items are not re-raised; the next compile raises them afresh if they still apply. |
| `--uids` | — | — | Either a single path to a file listing one uid per line (blank lines and lines starting with '#' are ignored), or one or more literal uids. A bare uid resolves to whichever store holds it; a uid naming a wiki page retires that page and its contact records. Prefix a uid to pin the store: page:<uid>, contact:<uid>, off-corpus:<uid> (contact:<uid> is how to name the contact records of a uid whose page is live; with --force-retire also those that a merge, a repair or an earlier retirement put away as `.retired`). An unknown, ambiguous or refused uid aborts the whole run before any write. |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum run`

Run the librarian pipeline

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--allow-degraded` | off (flag absent) | — | Exit 0 even when the run stopped early for a resource reason (budget / spend-ceiling / entity-share) AND committed ZERO files -- the DEGRADED REFUSAL, which otherwise exits EXIT_LIBRARIAN_REFUSAL (3) by default so a cron wrapper can tell 'compiled nothing' apart from success by exit code alone. The 'librarian-run-degraded reason=... files=0...' marker line is still logged at ERROR either way -- this flag controls only the exit code, not the log line. Opt-in escape hatch for a deliberate deterministic-phases-only / budget-starved run. --strict-budget takes precedence if both are set (see its help). Full exit-code contract: https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/exit-codes.md. |
| `--batch-mode`, `--no-batch-mode` | — | — | Submit tier-2/tier-3 LLM calls via the Anthropic Messages Batch API at a 50%% token discount. Latency-tolerant: most batches finish within an hour, 24h worst case — intended for the nightly run. Results collected but not applied when the run is stopped are applied by a later run without being paid for again. --no-batch-mode forces the synchronous path even when the env/yaml default is on. Default: ATHENAEUM_BATCH_MODE env, then athenaeum.yaml librarian.batch_mode, then off. |
| `--cluster-only` | off (flag absent) | — | Only run C2 auto-memory discovery + clustering — skip the entity tier pipeline. Writes the cluster JSONL report and exits. Useful for validating the cluster output before C3. |
| `--dry-run` | off (flag absent) | — | Run pipeline without writing files or committing |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--full-compile` | off (flag absent) | — | Force a whole-corpus auto-memory compile this run, bypassing both the delta gate and the librarian.full_compile_every_days cadence. Use for an immediate full reconciliation (e.g. after suspecting delta drift) without waiting for the periodic backstop. |
| `--knowledge-root`, `--path` | — | — | Knowledge git repo root (default: ~/knowledge). --path is an alias, matching init/status/serve. |
| `--max-api-calls` | — | — | Maximum estimated API calls per run (default: ATHENAEUM_MAX_API_CALLS env, then athenaeum.yaml librarian.max_api_calls, then 800) |
| `--max-files` | — | — | Stop after processing this many raw files (default: ATHENAEUM_MAX_FILES env, then athenaeum.yaml librarian.max_files, then 50). With --batch-mode every file in this window is claimed and submitted at once: the entity runtime share stops the applying of results, but does not bound how many files a batch claims |
| `--max-runtime` | — | — | Run-level wall-clock deadline in seconds. On trip the run commits partial progress, releases the lock, and exits 75 (EXIT_GRACEFUL_PARTIAL, resumable; 124 is reserved for an external kill, e.g. coreutils timeout, and is never returned by this internal check) — bounding the WHOLE run incl. the post-compile phases, not just the per-file loop. The clock starts after the run's set-up: the startup checks, the run-lock wait, preconditions and the git pull do not count, and the run summary reports their total as pre_deadline_secs. In batch mode the deadline is checked while waiting on a batch and between files while applying its results. Default: ATHENAEUM_MAX_RUNTIME env, then athenaeum.yaml librarian.max_runtime, then 3600. Pass 0 (or a negative value) to disable the deadline (unbounded run). Full exit-code contract: https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/exit-codes.md. |
| `--merge-only` | off (flag absent) | — | Only run C3 cluster merge — read the canonical cluster JSONL from the last C2 run and emit wiki/auto-*.md entries. Skips discovery, clustering, and the entity tier pipeline. |
| `--no-live-session-guard` | off (flag absent) | — | Disable the move-then-retire live-session guard: a memory file whose scope's owning Claude Code session is not provably closed is normally held rather than retired. Overrides the athenaeum.yaml librarian.live_session_guard toggle (default on). Held files are always counted and named in the run summary and --dry-run report, never silently skipped. |
| `--no-retire` | off (flag absent) | — | Skip the move-then-retire pass: raw auto-memory is neither moved into the wiki nor deleted from git. Overrides the athenaeum.yaml librarian.retire toggle (default on). See https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/guides/upgrading.md. |
| `--pull` | off (flag absent) | — | Before the run starts, invoke `git pull --ff-only --autostash` on the knowledge repo using the operator's ambient git credentials, so the run compiles against origin's latest. Overrides the athenaeum.yaml librarian.pull_before_run toggle (default off). No-op on --dry-run. A pull failure (e.g. diverged history that --ff-only rejects) is reported as a non-fatal warning; the run proceeds against the local tree. |
| `--push` | off (flag absent) | — | After a successful run that produced at least one commit, invoke `git push` on the knowledge repo using the operator's ambient git credentials. Overrides the athenaeum.yaml librarian.push_after_run toggle (default off). No-op on --dry-run or when the run produced no commits. A push failure is reported as a non-fatal warning; commits remain local and the next run retries (`git push` is idempotent). |
| `--raw-root` | — | — | Raw intake directory: <knowledge-root>/raw or a folder inside it (the default) |
| `--run-type` | — | — | Declare which caller invoked this run, for spend-ledger attribution: `athenaeum spend --by-provider` groups ledger rows by this value, so an operator can tell a scheduled nightly compile's burn apart from an interactive session's. Default: ATHENAEUM_RUN_TYPE env, then 'librarian'. The nightly wrapper — which lives in a different repo, not this one — is expected to set the env var rather than pass this flag, since an env var is easier for an external cron/launchd invocation to set; pass 'librarian-nightly' for that case. |
| `--strict-budget` | off (flag absent) | — | Exit nonzero (1) when the run trips the API call budget (the DEGRADED path) instead of the default 0. Opt-in, for exit-code-based alerting; the warning summary and deferred-work manifest are written either way. Broader than a zero-progress refusal (fires on ANY deferral, not just a zero-files one) and wins if both this and --allow-degraded are set. |
| `--verbose`, `-v` | off (flag absent) | — | Enable debug logging |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 3600 (a real run waits for a live holder, before --max-runtime starts counting; --wait 0 fails fast; --dry-run takes no lock). Exit 75 when still held. |
| `--wiki-root` | — | — | Wiki output directory (default: ~/knowledge/wiki) |

## `athenaeum schedule`

Install or remove a recurring [`athenaeum run`](#athenaeum-run) schedule, and optionally a periodic `ingest --if-triggered` one: a launchd plist on macOS, or a systemd user timer or crontab entry on Linux, with absolute paths and the key source resolved without a login shell.

Subcommands:

- `athenaeum schedule install` — Generate the platform's unit, write it, and load it. Refuses (exit 1) if no LLM key source is available, rather than installing a schedule that would fail every night.
- `athenaeum schedule remove` — Unload and delete everything `install` wrote, plus the run log(s) the schedule created (and, on Linux, the log directory when empty and a crontab athenaeum itself created). A no-op (exit 0) when nothing is installed.

## `athenaeum schedule install`

Generate the platform's unit, write it, and load it. Refuses (exit 1) if no LLM key source is available, rather than installing a schedule that would fail every night.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | launchd, systemd, cron | Force a backend instead of auto-detecting from the platform (macOS is always launchd; Linux auto-detects systemd when `systemctl` is on PATH, else cron). |
| `--cache-dir` | — | — | Cache directory to read a cached ANTHROPIC_API_KEY from (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). When it is not the default, `install` also sets ATHENAEUM_CACHE_DIR in the generated unit, so the scheduled run uses this same cache directory. |
| `--every-minutes` | — | — | Minutes between ticks (default: 30). |
| `--home` | — | — | Home directory the unit is written under / read from (default: the real home directory). Mainly for testing an unusual HOME layout. |
| `--hour` | — | — | Hour (0-23, local time) to run at (default: 3). |
| `--interval` | off (flag absent) | — | Install the periodic triggered-ingest unit instead of the nightly one. |
| `--key-command` | — | — | Command whose output is the API key, run without a shell by a tick that compiles. The unit stores the command, never the key. |
| `--max-runtime` | — | — | Deadline for a tick's ingest (default: 2700, below the hour the nightly run waits for the lock). 0 leaves it to the configuration. |
| `--minute` | — | — | Minute (0-59) to run at (default: 0). |
| `--path` | `~/knowledge` | — | Knowledge directory the generated unit runs `athenaeum run` against (default: ~/knowledge) |
| `--unit-name` | — | — | launchd label, or systemd/cron unit name (default: com.athenaeum.ingest on macOS, athenaeum-ingest elsewhere). A unit file of this name that athenaeum did not install is refused. |

## `athenaeum schedule remove`

Unload and delete everything `install` wrote, plus the run log(s) the schedule created (and, on Linux, the log directory when empty and a crontab athenaeum itself created). A no-op (exit 0) when nothing is installed.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | launchd, systemd, cron | Force a backend instead of auto-detecting from the platform (macOS is always launchd; Linux auto-detects systemd when `systemctl` is on PATH, else cron). |
| `--cache-dir` | — | — | Cache directory to read a cached ANTHROPIC_API_KEY from (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). When it is not the default, `install` also sets ATHENAEUM_CACHE_DIR in the generated unit, so the scheduled run uses this same cache directory. |
| `--home` | — | — | Home directory the unit is written under / read from (default: the real home directory). Mainly for testing an unusual HOME layout. |
| `--interval` | off (flag absent) | — | Remove only the interval unit; the default removes both. |
| `--keep-logs` | off (flag absent) | — | Keep the scheduled run's log file(s) instead of deleting them. |
| `--path` | `~/knowledge` | — | Knowledge directory the generated unit runs `athenaeum run` against (default: ~/knowledge) |

## `athenaeum schema`

Page schema-version maintenance: apply pending EAGER rule-based kernel migrations corpus-wide.

Subcommands:

- `athenaeum schema migrate` — Apply pending rule-based/eager schema migrations (athenaeum.schema_migrations.MIGRATIONS) — dry-run unless --apply. Never touches a model-derivation migration (those advance only via 'athenaeum audit') and never overwrites an already-populated field.

## `athenaeum schema migrate`

Apply pending rule-based/eager schema migrations (athenaeum.schema_migrations.MIGRATIONS) — dry-run unless --apply. Never touches a model-derivation migration (those advance only via 'athenaeum audit') and never overwrites an already-populated field.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Write the pending migrations. Without this flag the command reports and writes nothing. |
| `--dry-run` | off (flag absent) | — | Report without writing. This is already the default; the flag exists so a caller can state it, and it OVERRIDES --apply when both are given (safe mode wins). |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum serve`

Start the MCP memory server

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--audit-log` | — | — | Path to the per-call remote audit log. Only written under --transport http with auth configured: one JSON line per tool call naming the verified caller, the tool, a digest of its arguments (never the argument text) and which page uids came back (never page text). Refused calls (bad token, scope, non-allowlisted identity) are recorded too. Overrides ATHENAEUM_SERVE_AUDIT_LOG and serve.audit_log in athenaeum.yaml. Unset = <cache-dir>/remote-audit.jsonl. |
| `--auth-allowed-identities` | — | — | Comma-separated allowlist of identities permitted to use this server: `sub` claim values, or email addresses the issuer marked verified. A token that verifies but presents no allowlisted identity is refused with the same 401 an invalid token gets. Required with --auth-issuer; an empty list is refused rather than read as 'anyone the issuer vouches for'. Overrides ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES and serve.auth.allowed_identities in athenaeum.yaml. |
| `--auth-issuer` | — | — | Make --transport http an OAuth 2.1 RESOURCE SERVER delegating to this external authorization server. The value is the issuer identifier a bearer token's `iss` claim must carry; its key set is read from <issuer>/.well-known/jwks.json. athenaeum never issues a token, stores a credential or shows a consent screen. Setting this (with --auth-resource and --auth-allowed-identities) is also what lifts the loopback-only bind restriction. Overrides ATHENAEUM_SERVE_AUTH_ISSUER and serve.auth.issuer in athenaeum.yaml. Unset = no auth = loopback only. |
| `--auth-resource` | — | — | This server's canonical public URL -- the ONE audience this process serves. Every token's `aud` claim must equal it, it is the `resource` advertised in the RFC 9728 protected resource metadata, and it is what a client passes as the `resource` parameter when requesting a token. Never read back from a token claim or a request parameter: one process, one audience. Required with --auth-issuer. Overrides ATHENAEUM_SERVE_AUTH_RESOURCE and serve.auth.resource in athenaeum.yaml. |
| `--auth-scopes` | — | — | Rename the two OAuth scopes this server requires, as `read=<name>,write=<name>`. A read tool call must carry the read scope and a write tool call the write scope, where read/write is each tool's own readOnlyHint annotation. Both roles are required and must differ. Overrides ATHENAEUM_SERVE_AUTH_SCOPES and serve.auth.scopes in athenaeum.yaml. Unset = athenaeum:read / athenaeum:write. |
| `--cache-dir` | — | — | Cache directory holding the compiled index (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). Point it at the directory the compiler writes to, so recall does not serve a stale or empty index. |
| `--host` | — | — | Bind address for --transport http (default: 127.0.0.1). While no auth issuer is configured only a loopback address literal is accepted: any 127.0.0.0/8 address, the IPv6 loopback [::1] (brackets optional), or an IPv4-mapped IPv6 loopback. Every other address, and every hostname (names are never resolved), is refused with a non-zero exit before anything binds. Ignored under stdio. Overrides ATHENAEUM_SERVE_HOST and serve.host in athenaeum.yaml. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). The raw/wiki roots default to <path>/raw and <path>/wiki; the KNOWLEDGE_RAW_PATH / KNOWLEDGE_WIKI_PATH environment variables override them individually (drop-in parity with the legacy knowledge-mcp server). KNOWLEDGE_RAW_PATH must be <path>/raw. |
| `--path-prefix` | `/mcp` | — | URL path the streamable HTTP endpoint is mounted at (default: /mcp). Ignored under stdio. CLI-only: unlike --transport, --host and --port this knob has no environment variable and no athenaeum.yaml key. |
| `--port` | — | — | TCP port for --transport http (default: 8000, FastMCP's own default). Ignored under stdio. Overrides ATHENAEUM_SERVE_PORT and serve.port in athenaeum.yaml. |
| `--profile` | — | — | Apply a serve-time profile preset. 'remote' pins this server for exposure to a third-party host: the three owner-only decision-queue mutators (resolve_question, resolve_merge, review_audit_item) are not registered at all, while remember, raise_decision and set_capture_rule (which over HTTP only files a proposal into the decision queue) stay registered, and sensitive fields are withheld (see --sensitive-reads). Under an access: policy the caller also needs the right each tool uses: remember needs write, while raise_decision and set_capture_rule write into the wiki and need compile, so a caller without it is refused. Overrides ATHENAEUM_SERVE_PROFILE and serve.profile in athenaeum.yaml. Unset = no preset = unchanged behaviour. |
| `--sensitive-reads` | — | off, on | Whether this server may resolve sensitive (off-corpus) fields such as a person's contact data. 'on' is the historical behaviour -- recall(include_sensitive=True) and read_entity(include_sensitive=True) return the values. 'off' withholds them: recall returns a withheld notice instead, read_entity returns none, and enumerate_entities refuses a PII-scoped predicate or output field. Defaults to 'off' under --profile remote, otherwise 'on'. Overrides ATHENAEUM_SERVE_SENSITIVE_READS and serve.sensitive_reads in athenaeum.yaml. |
| `--tools` | — | — | Pin this server to an ALLOWLIST of MCP tools. Comma-separated tool names (e.g. 'recall,read_entity'). A tool outside the list is never registered, so it is absent from tools/list rather than refusing when called; a name that is not a tool of this deployment fails startup. Composes with --profile (a tool must clear both). Overrides ATHENAEUM_SERVE_TOOLS and serve.tools in athenaeum.yaml. Unset = no allowlist. |
| `--transport` | — | stdio, http | MCP transport (default: stdio). 'stdio' speaks MCP over this process's own stdin/stdout and binds no socket -- the historical, unchanged behaviour. 'http' serves FastMCP's streamable HTTP transport on --host/--port under --path-prefix. HTTP is opt-in because it binds a listening socket, and while no auth issuer is configured it refuses any non-loopback --host before binding. Overrides ATHENAEUM_SERVE_TRANSPORT and serve.transport in athenaeum.yaml. |

## `athenaeum session-end`

Change-gated ingest + reindex for SessionEnd: compile this session's new raw intake, then refresh the index — a fast no-op (no LLM, no reindex) when nothing changed.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--backend` | — | fts5, vector | Override configured search backend (default: read from athenaeum.yaml) |
| `--cache-dir` | — | — | Cache directory holding the ingest + index manifests (default: ~/.cache/athenaeum) |
| `--dry-run` | off (flag absent) | — | Run the compile without writing files, committing, updating the ingest stamp, or reindexing. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--full` | off (flag absent) | — | Force a full recompile of all pending raw intake AND a full index rebuild (operator escape hatch). |
| `--incremental` | off (flag absent) | — | Compile only raw new/changed since the last ingest and apply the index delta. This is the DEFAULT. |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). --knowledge-root is an alias, matching `run`/`ingest`. |
| `--references-only` | — | — | Run ONLY reference determination for SESSION (or --session) and exit: no ingest, no reindex, no corpus scan, no run lock. Cheap enough for a SessionEnd hook to call unconditionally. Prints a one-line JSON status and exits non-zero when determination was owed but could not be produced (never fatal to the hook's own work). |
| `--session` | — | — | Scope the new/changed detection to one originSessionId (the SessionEnd use-case). |
| `--verbose`, `-v` | off (flag absent) | — | Enable debug logging |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum spend`

Report LLM spend from the durable ledger ($ for API, tokens for subscription — never blended)

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--by-knob` | off (flag absent) | — | Break down per model knob (classify/write/resolve/topic/reasoning_t1/reasoning_t2). |
| `--by-model` | off (flag absent) | — | Break down per serving model. |
| `--by-provider` | off (flag absent) | — | Break down per run type within each cost path. |
| `--by-surface` | off (flag absent) | — | Break down per declared non-batched surface (C4 contradiction detector/resolver, same-page multi-merge, the truncation retry, the tier-3 full-echo fallback) plus an unattributed remainder. |
| `--cache-dir` | — | — | Cache dir holding spend.jsonl (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). |
| `--candidate-max-pct-per-day` | — | — | Ceiling backtest: candidate spend.max_pct_per_day value to replay (only takes effect paired with --candidate-weekly-token-limit). |
| `--candidate-max-tokens-per-day` | — | — | Ceiling backtest: candidate spend.max_tokens_per_day value to replay. |
| `--candidate-max-tokens-per-run` | — | — | Ceiling backtest: candidate spend.max_tokens_per_run value to replay. |
| `--candidate-max-usd-per-day` | — | — | Ceiling backtest: candidate spend.max_usd_per_day value to replay. |
| `--candidate-max-usd-per-run` | — | — | Ceiling backtest: candidate spend.max_usd_per_run value to replay. |
| `--candidate-weekly-token-limit` | — | — | Ceiling backtest: candidate spend.weekly_token_limit value to replay (only takes effect paired with --candidate-max-pct-per-day). |
| `--ceiling-backtest` | off (flag absent) | — | Replay candidate spend ceilings (--candidate-* below) against the ledger in the --since window and report per-run/per-day trip rates, using the SAME ceiling_tripped predicate a live run is gated on. Does not choose or arm any ceiling — that is an operator decision — this only reports what a candidate value would have done. READ-ONLY — the ledger file is never modified. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON (what /good-morning consumes). |
| `--ledger` | — | — | Explicit ledger file path (overrides --cache-dir and config). |
| `--path` | `~/knowledge` | — | Knowledge directory for config resolution (default: ~/knowledge). |
| `--reprice` | off (flag absent) | — | Recompute historical rows from their per-model token attribution at the CURRENT rates and report the delta against the stored figures. READ-ONLY — the ledger file is never modified. |
| `--since` | `7d` | — | Lower bound: a window (7d / 24h / 30m / 2w) or an ISO date (2026-07-01). Default: 7d. |

## `athenaeum status`

Show knowledge base status

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the kill-switch state and the ingest stamp (default: ~/.cache/athenaeum). |
| `--json` | off (flag absent) | — | Emit the whole status snapshot as JSON on stdout instead of the human-readable report (the kill-switch line is suppressed so the output is parseable). The API dollar limits are under spend_limit_fields.per_run and.per_day, each with amount (dollars, null for no limit), source (environment, config, default, none or skipped) and is_default. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--scan` | off (flag absent) | — | Read every page to measure the entity counts, the page backlog and the uncited pages, and keep the counts. Without it they come from the last measurement, with its time. |
| `--verbose` | off (flag absent) | — | Implies --scan. Also list the page names behind the page-recompile backlog counts. Without it the backlog block is counts only. |

## `athenaeum stopwords`

Print the stopword list (one word per line). Used by the example UserPromptSubmit hook's regex fallback to stay in sync with the FTS5 query filter.

No flags beyond `-h`/`--help`.

## `athenaeum storage`

Storage-surface operator tasks (migrate a page's PII off-corpus).

Subcommands:

- `athenaeum storage forget-location` — Take a private location for a new one, after you emptied or moved it on purpose. Until then nothing is written there while its folder is missing or empty. Dry-run by default.
- `athenaeum storage lint-mapping` — storage.mapping completeness lint + the deferred (read_policy, adapter) pair check: every sensitivity class the scanned corpus carries must have a live storage.mapping entry naming a real adapter; exit non-zero on a gap. Advisory-only D4 policy-mismatch findings are also reported but never fail the gate on their own.
- `athenaeum storage lint-pii` — Corpus-wide PII gate: scan EVERY file under wiki/ (queue/index/archive/_-prefixed and.bak files included) for an inline email/phone; exit non-zero on any finding. Also reports raw/ retention as a separate, non-gating count.
- `athenaeum storage migrate` — Move data an older release kept in a legacy form to its home in the store, and record the store's layout version. Dry-run by default: lists each pending step and what it would move, and writes nothing. --apply moves each location in its own transaction, then stamps the layout version; an interrupted apply resumes where it stopped. Both modes first print the knowledge root and the machine-wide cache dir the data is taken from. `athenaeum run` refuses to start while a move is pending.
- `athenaeum storage migrate-pii` — Move archival contact data (emails/phones) off entity pages to the excluded surface, leaving durable identifiers only. Single page (--page) or bulk (--all / --glob).
- `athenaeum storage move-private` — Move the pages your privacy rules keep in a private store (rules with `select`) there, whole. Dry-run by default: lists the pages, what would stay in place and why, and the links to the pages. `athenaeum run` does the same move at its end.
- `athenaeum storage move-type` — Move every wiki page of one entity type into a configured, indexed surface that lives in its own git repository. Dry-run by default (lists the pages and any link that would break the store-link rule); --apply snapshots both repositories, moves the pages and commits each; --undo restores both repositories.
- `athenaeum storage privacy-audit` — Print what screening would have changed in directory-view writes, grouped by object and outcome (would_refuse, would_rewrite, unchanged), from the machine-local view privacy audit ledger. Names and classes only, never a value. Read-only; exit status is zero.
- `athenaeum storage status` — Report each location, each route, what is discarded, the history setting, who may read each vault, and how raw intake is kept out of history. Warnings go to stderr. Read-only; exit status is zero.

## `athenaeum storage forget-location`

Take a private location for a new one, after you emptied or moved it on purpose. Until then nothing is written there while its folder is missing or empty. Dry-run by default.

**Positional arguments:**

- `location` — Name of the location, as in storage.adapters.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Forget what was there. Without this flag nothing is written. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum storage lint-mapping`

storage.mapping completeness lint + the deferred (read_policy, adapter) pair check: every sensitivity class the scanned corpus carries must have a live storage.mapping entry naming a real adapter; exit non-zero on a gap. Advisory-only D4 policy-mismatch findings are also reported but never fail the gate on their own.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--corpus` | — | — | Corpus root to scan for sensitivity_class: frontmatter (default: the --path knowledge root). Always caller-supplied — this lint never falls back to a hardcoded or environment-derived path. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON findings instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge); also the default corpus root. |

## `athenaeum storage lint-pii`

Corpus-wide PII gate: scan EVERY file under wiki/ (queue/index/archive/_-prefixed and.bak files included) for an inline email/phone; exit non-zero on any finding. Also reports raw/ retention as a separate, non-gating count.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--allowlist` | — | — | Adjudicated allowlist of values that are NOT PII (service accounts, tagged test addresses, example-domain placeholders, identifier/timestamp digit runs the phone axis misreads). Each entry needs a non-empty reason, and is either an exact `value` or an anchored regex `pattern` matched via re.fullmatch -- e.g. a domain-level entry covering every localpart at that domain with one entry. Default: <knowledge-root>/wiki/_pii-allowlist.yml. A missing file means nothing is adjudicated. The allowlist is excluded from its own scan. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON findings instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |

## `athenaeum storage migrate`

Move data an older release kept in a legacy form to its home in the store, and record the store's layout version. Dry-run by default: lists each pending step and what it would move, and writes nothing. --apply moves each location in its own transaction, then stamps the layout version; an interrupted apply resumes where it stopped. Both modes first print the knowledge root and the machine-wide cache dir the data is taken from. [`athenaeum run`](#athenaeum-run) refuses to start while a move is pending.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Move and stamp (default: dry-run, writes nothing). Takes the run lock. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum storage migrate-pii`

Move archival contact data (emails/phones) off entity pages to the excluded surface, leaving durable identifiers only. Single page (--page) or bulk (--all / --glob).

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--all` | off (flag absent) | — | Bulk: migrate every entity page (top-level wiki/*.md, skipping _-prefixed queue/index/archive files) that carries contact data. Idempotent — re-running skips already-migrated pages, so a run that dies halfway resumes cleanly with no double-writes. |
| `--apply` | off (flag absent) | — | Write the changes (rewrite the origin page + create the excluded contact record). Without this flag the command is a dry-run that prints what would change and writes nothing. In bulk mode the dry-run prints a summary (pages affected, records to create), not one diff per page. |
| `--glob` | — | — | Bulk: migrate every file under wiki/ matching PATTERN (supports recursive ** globs; not restricted to *.md), e.g. an archive to redact in place. Same idempotent/resumable semantics as --all. |
| `--list-deferred` | off (flag absent) | — | List the pages the rename slice deferred (ambiguous local-part) with their reason, instead of only counting them. This is the operator's manual-naming worklist — the rename deliberately never guesses a display name, so the deferred set is work a human has to do and needs to be enumerable. |
| `--page` | — | — | Path to a single live entity wiki page to migrate. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--reindex` | off (flag absent) | — | After a successful --apply, rebuild the search index so the migrated contact data is no longer recallable. Rewriting a page changes its content hash, so an incremental reindex evicts the stale index entry and re-embeds the scrubbed text — WITHOUT this, --apply leaves the pre-migration text live in the index and every migrated address stays reachable via recall. Ignored on a dry-run (nothing changed to reindex). |
| `--rename-name-email` | off (flag absent) | — | Also migrate the name-is-an-email population: a page whose name:/preferred_name: IS an email address is renamed to a display name derived from the local-part (e.g. jane.doe@example.com -> 'Jane Doe'), the address is moved to the excluded contact record, and inbound [[wikilink]]s are rewritten to the new slug. An ambiguous local-part (role address, +tag, initial-blob, numeric/opaque) is left unrenamed and counted as a residual rather than guessed at. Scoped by whichever target selector is in use (--page / --all / --glob); combines with the ordinary contact-data migration in the same run unless --rename-only is given. |
| `--rename-only` | off (flag absent) | — | Run ONLY the name-is-an-email rename slice; skip the body-text contact-data migration entirely. Implies --rename-name-email. Use this when the body-migration pass would act on findings you do not want migrated — e.g. while the phone axis still carries detector false positives, where a full --all --apply would redact real prose. |
| `--rename-to` | — | — | Operator-supplied display name for a --page rename. The rename refuses to GUESS a name from an ambiguous local-part; this flag supplies one, where the only alternative is a hand-edit, which skips the excluded record, the slug rename and the inbound-link rewrite. This is a human asserting the name, so it bypasses the confidence gate by design. Requires --page and --rename-name-email (or --rename-only). |

## `athenaeum storage move-private`

Move the pages your privacy rules keep in a private store (rules with `select`) there, whole. Dry-run by default: lists the pages, what would stay in place and why, and the links to the pages. [`athenaeum run`](#athenaeum-run) does the same move at its end.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Perform the move. Without this flag nothing is written. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--json` | off (flag absent) | — | Emit the plan or report as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum storage move-type`

Move every wiki page of one entity type into a configured, indexed surface that lives in its own git repository. Dry-run by default (lists the pages and any link that would break the store-link rule); --apply snapshots both repositories, moves the pages and commits each; --undo restores both repositories.

**Positional arguments:**

- `entity_type` — The entity type (frontmatter `type:`) whose wiki pages move.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Perform the move. Without this flag the command is a dry run that writes nothing. Refused while any link would break the store-link rule or any destination file already exists. |
| `--cache-dir` | — | — | Where move records are kept (default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). |
| `--force` | off (flag absent) | — | With --undo: reset even if a repository has moved on or has uncommitted changes. |
| `--json` | off (flag absent) | — | Emit the dry-run plan as JSON. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--to` | — | — | Target surface: a storage.adapters name (embedded: true, own git repo). |
| `--undo` | — | — | Undo a previous --apply: RECORD is the record id --apply printed (found in the cache dir) or the path of its JSON file. Restores both repositories to their pre-move snapshots. |

## `athenaeum storage privacy-audit`

Print what screening would have changed in directory-view writes, grouped by object and outcome (would_refuse, would_rewrite, unchanged), from the machine-local view privacy audit ledger. Names and classes only, never a value. Read-only; exit status is zero.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the ledger (default: the configured cache root). |
| `--json` | off (flag absent) | — | Emit the groups as a JSON list. |

## `athenaeum storage status`

Report each location, each route, what is discarded, the history setting, who may read each vault, and how raw intake is kept out of history. Warnings go to stderr. Read-only; exit status is zero.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit the report as JSON; the warnings are in its `warnings` list. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--suggest-routes` | off (flag absent) | — | Print the storage.routes entries that keep the previous behaviour for undeclared vault data, and each location, field name and record count no rule covers (no values), with the entry that covers it or why there is none. Never edits athenaeum.yaml. |

## `athenaeum store`

Store access: 'store access check' compares each declared store's rights with local config and this install's last fetch and push. Read-only.

Subcommands:

- `athenaeum store access` — Access to declared stores.

## `athenaeum store-link-lint`

Read-only: list every link from a page to a page on a more private store (lower visibility rank). A link to a more shared store is fine.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum store access`

Access to declared stores.

Subcommands:

- `athenaeum store access check` — Read-only: report declared rights, local read_only, the recorded last fetch and push per location, and any difference or refused declaration. Exits 2 on any finding.

## `athenaeum store access check`

Read-only: report declared rights, local read_only, the recorded last fetch and push per location, and any difference or refused declaration. Exits 2 on any finding.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum subject-population`

Meaning-based subject: population over the comparator-eligible wiki pages (concept/reference/principle) -- the operator CLI over athenaeum.subject_population. Default is dry run (streams a JSONL report); apply happens separately, from that report, via --from-report PATH --apply.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--apply` | off (flag absent) | — | Apply a report's decisions to the wiki. Requires --from-report; refused otherwise. Never used with a fresh collection run -- apply always replays a report, at zero LLM spend. |
| `--cache-dir` | — | — | Cache directory holding the spend ledger consulted for the per-day ceiling (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum). Collection mode only. |
| `--force` | off (flag absent) | — | Break the run lock even if a process is still holding it (the current holder is logged first) and proceed. Use ONLY when you are certain the holder is hung or dead; never run two --force invocations concurrently. |
| `--from-report` | — | — | Replay PATH's decisions (zero LLM spend, no LLM client constructed). Requires --apply; refused otherwise. Refuses unless --path is a git repository, the run lock can be acquired, and no target page has uncommitted changes. Warns (does not refuse) when no `athenaeum quiesce` sentinel is active. Never commits -- the operator commits. |
| `--include-raw-members` | — | — | Additionally run meaning-based subject population over the raw auto-memory cluster members named in this clusters JSONL file (see `athenaeum measure coordinate-coverage --clusters`), additive to the wiki-page pass above -- same dry-run-by-default, --resume, spend-ceiling, fail-closed, and --from-report --apply contract. Collection mode only; a replayed --from-report --apply always applies every row a report carries, wiki or raw, with no separate flag needed. |
| `--json` | off (flag absent) | — | Emit a machine-readable JSON summary instead of plain text. |
| `--limit` | — | — | Stop after this many NEWLY-decided pages this run (a deliberate, zero-error pause -- never counts a replayed --resume row). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge). |
| `--report` | — | — | Where to stream the JSONL decision report (default: ~/.cache/athenaeum/1944/subject-population-<UTC timestamp>.jsonl). Ignored when --resume is given (the resumed path IS the report path). |
| `--resume` | — | — | Resume a previously-interrupted collection run: read PATH's existing decision rows, skip those uids, and append new decisions to the SAME file. Produces a report identical to an uninterrupted run given the same embedder/confirmer answers. |
| `--types` | — | concept, principle, reference | Restrict the pass to this subset of comparator-eligible types (default: all three). |
| `--wait` | — | — | Block up to SECONDS for the run lock instead of failing fast. Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml librarian.lock_timeout, then 0 (fail fast). |

## `athenaeum surface-divergence`

Report the two-surface divergence for a REGISTERED field (wiki frontmatter vs. the contacts/excluded surface) and, by default, exit non-zero when it exceeds the field's declared allowance. Generalizes bounce-divergence / do-not-email-divergence into one per-field guard. Read-only; output is safe to paste publicly.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--contacts-root` | — | — | Override the contacts/excluded surface root (defaults to the configured `pii` entity-class surface). |
| `--field` | — | bounced, do_not_email | Registered field to check. |
| `--json` | off (flag absent) | — | Emit the report as JSON instead of plain text. Carries the same opaque handles — no addresses or names in either form. |
| `--path` | `~/knowledge` | — | Knowledge-base root to report on. Both surfaces are resolved from it (the contacts/excluded surface through the configured storage mapping). |
| `--report-only` | off (flag absent) | — | Preserve the older exit-0-unless-unreadable contract for interactive inspection: never fail on divergence, only on an unreadable surface. Do not pass this from an unattended caller — a divergence would go unnoticed. |
| `--wiki-root` | — | — | Override the wiki surface root (defaults to <path>/wiki). |

## `athenaeum test-mcp`

Smoke-test MCP remember/recall against a synthetic knowledge dir

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--keep` | off (flag absent) | — | Don't delete the temp knowledge dir on exit (for debugging) |

## `athenaeum triage`

Agent triage lane over the unified decision queue: prepares authority items for the human, absorbs research-resolvable competence items through the same `decisions answer` interface. Modes: run, report, labels, measure, accept-version, place-audit, confirm-settled.

Subcommands:

- `athenaeum triage accept-version` — Accept the page reader's present version after seeing its results next to those of every other version. Until then, answers that another version was measured on first do not count for it. Needs a terminal, and asks for the version by name.
- `athenaeum triage confirm-settled` — Confirm an answer that triage settled without a person and that was not sampled. Its pages may then be folded automatically again. `triage report` lists such answers. Shows the answer first, and needs a terminal.
- `athenaeum triage labels` — List the items that are open in an earlier copy of the store and that a person has answered since, one JSON object per line, for `triage measure`. An answer whose record names no person is listed and marked. Reading the file and deleting every answer you did not give yourself is your job: what is left counts as yours. Makes no model call and writes only the output file.
- `athenaeum triage measure` — Run the page reader on the items of a labels file against the earlier copy, and store how its answers compare with yours. Reading and pruning the labels file first is your job: every line left counts as your own answer. Calls a model under the same limits as `triage run`; run it again to go on after a limit.
- `athenaeum triage place-audit` — Say what an overturned triage audit was about when its sample does not. While one is open, no bar is met; `triage report` names it. It then counts as a disagreement for that kind and researcher. Needs a terminal.
- `athenaeum triage report` — Read-only agent-triage calibration summary, including the confirmed-wrong-in-a-rolling-quarter threshold state and how often the page reader matched your own answers, per kind of item.
- `athenaeum triage run` — Walk the pending-decisions queue once: prepare authority items for the human, submit whatever the default researcher resolves and what triage.auto_settle allows, and store what a researcher only recommends.

## `athenaeum triage accept-version`

Accept the page reader's present version after seeing its results next to those of every other version. Until then, answers that another version was measured on first do not count for it. Needs a terminal, and asks for the version by name.

**Positional arguments:**

- `version` — The version set up now, as `triage report` names it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum triage confirm-settled`

Confirm an answer that triage settled without a person and that was not sampled. Its pages may then be folded automatically again. `triage report` lists such answers. Shows the answer first, and needs a terminal.

**Positional arguments:**

- `answer_id` — The answer, as `triage report` names it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum triage labels`

List the items that are open in an earlier copy of the store and that a person has answered since, one JSON object per line, for `triage measure`. An answer whose record names no person is listed and marked. Reading the file and deleting every answer you did not give yourself is your job: what is left counts as yours. Makes no model call and writes only the output file.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--out` | — | — | The file to write, readable by you alone, since it holds your answers. It must not exist, and must lie outside both stores. |
| `--path` | `~/knowledge` | — | Knowledge directory of the live store (default: ~/knowledge) |
| `--snapshot` | — | — | An earlier copy of the store, from before the items were answered. Opened read-only. |

## `athenaeum triage measure`

Run the page reader on the items of a labels file against the earlier copy, and store how its answers compare with yours. Reading and pruning the labels file first is your job: every line left counts as your own answer. Calls a model under the same limits as `triage run`; run it again to go on after a limit.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--labels` | — | — | The file `triage labels` wrote, after you have deleted lines from it. A line that was added or changed is refused and counted. |
| `--limit` | — | — | Most items the page reader reads, in place of triage.max_items_per_run. |
| `--path` | `~/knowledge` | — | Knowledge directory of the live store (default: ~/knowledge) |
| `--snapshot` | — | — | An earlier copy of the store, from before the items were answered. Opened read-only. |

## `athenaeum triage place-audit`

Say what an overturned triage audit was about when its sample does not. While one is open, no bar is met; `triage report` names it. It then counts as a disagreement for that kind and researcher. Needs a terminal.

**Positional arguments:**

- `audit_id` — The audit, as `triage report` names it.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--kind` | — | coordinate, merge, question-contradiction, question-direction, question-fold, question-widen, question-short-name, question-other | The kind of item it was about. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--researcher` | — | — | Who gave the answer, when the sample does not say. |

## `athenaeum triage report`

Read-only agent-triage calibration summary, including the confirmed-wrong-in-a-rolling-quarter threshold state and how often the page reader matched your own answers, per kind of item.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum triage run`

Walk the pending-decisions queue once: prepare authority items for the human, submit whatever the default researcher resolves and what triage.auto_settle allows, and store what a researcher only recommends.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--dry-run` | off (flag absent) | — | Report what would happen without submitting, sampling or storing anything, and without calling a model. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--limit` | — | — | Most items the page reader reads, in place of triage.max_items_per_run. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--researcher` | — | deterministic, page-reader | Who to ask, in place of the triage.researcher setting. |

## `athenaeum uid-collision-lint`

Read-only: list every uid carried by more than one page inside a single surface (tombstones count). The same uid on two different surfaces is not reported. Exits 2 when any collision is found.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON (collisions with page paths and tombstone flags) instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--surface` | — | — | Scan only this surface (wiki or a configured surface name). Default: each surface on its own. |

## `athenaeum usage-report`

Per-claim usage report (pushed / referenced / last-referenced) computed from the push-metrics ledgers — ids-only, no content.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--claim-id` | — | — | Report usage for a single claim id only. |
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path`, `--knowledge-root` | `~/knowledge` | — | Knowledge directory whose wiki/ push-records ledger this report reads (default: ~/knowledge). |
| `--since` | — | — | Window lower bound: relative (7d/24h/30m/2w) or absolute ISO-8601. Default: the whole ledger. |

## `athenaeum verdicts`

Inspect the verdict ledger (`wiki/_verdicts/`) — pairwise comparison verdicts with their justification basis. Four modes: count, list-by-verdict, show-one-pair, show-stale.

Subcommands:

- `athenaeum verdicts count` — Print the live verdict count.
- `athenaeum verdicts list-by-verdict` — List all live verdicts, optionally filtered by --verdict.
- `athenaeum verdicts show-one-pair` — Show the current live verdict for one pair.
- `athenaeum verdicts show-stale` — List every live verdict currently flagged stale.

## `athenaeum verdicts count`

Print the live verdict count.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum verdicts list-by-verdict`

List all live verdicts, optionally filtered by --verdict.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--verdict` | — | duplicate, contradiction, specialization, distinct, underdetermined | Filter to only this verdict value. |

## `athenaeum verdicts show-one-pair`

Show the current live verdict for one pair.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--pair` | — | — | Pair key, e.g. 'id-a+id-b' (order-independent). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum verdicts show-stale`

List every live verdict currently flagged stale.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--json` | off (flag absent) | — | Emit machine-readable JSON instead of plain text. |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |

## `athenaeum viewer`

Serve a localhost-only, read-only page showing pushed-unbidden vs. pulled-deliberately vs. overlap recall for one session.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Cache directory holding the push-metrics ledgers (default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum) |
| `--editor` | — | — | Command used to open a clicked page (default: subl). Split with shell-like quoting and executed as an argv list, never via a shell. |
| `--json` | off (flag absent) | — | Print the viewer payload (what /data.json serves) once to stdout as one JSON object, then exit 0 without binding a port or opening a browser. On a ledger failure exits 1 with the reason on stderr and nothing on stdout. Shape: https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/reference/data-formats.md ('Viewer payload'). |
| `--path` | `~/knowledge` | — | Knowledge directory (default: ~/knowledge) |
| `--poll-interval` | `3.0` | — | Seconds between the served page's automatic /data.json polls, so a live session updates without a manual reload (default: 3.0s). Each poll is a full ledger drain, so lower this with care. Pass 0 to disable polling (manual reload only); an operator can also pause/resume live updates from the page itself. |
| `--port` | `8756` | — | TCP port to bind on localhost (default: 8756). Pass 0 to let the OS assign a free port. |
| `--recent-sessions` | `20` | — | How many of the most recent ended sessions the --json payload's `recent_precision` trend lists (default: 20; 0 gives an empty list). Only the end of the reference ledger is read. |
| `--session` | — | — | Scope the view to one consuming session id. Strongly recommended: without it, the view includes every session in the ledger, and if the viewer's own process ever triggers a recall call its own activity would appear mixed in. |

## `athenaeum writers`

List, accept, remove or link the installations that write to a shared store. Accepting is a deliberate local act on a full fingerprint.

Subcommands:

- `athenaeum writers accept` — Accept a writer by its FULL fingerprint (SHA256:...); writes a signed introduction to the store. Needs the manage-identities right on a local channel.
- `athenaeum writers link` — Tie two installations of one person with a countersigned statement: run it here with the other's full fingerprint, then with --countersign there.
- `athenaeum writers list` — List the writers seen in a store: full fingerprint, first-seen date, self-given label (unverified), introducer and state.
- `athenaeum writers remove` — Remove a writer by its FULL fingerprint (a signed removal introduction).

## `athenaeum writers accept`

Accept a writer by its FULL fingerprint (SHA256:...); writes a signed introduction to the store. Needs the manage-identities right on a local channel.

**Positional arguments:**

- `fingerprint` — The full SHA256:<43 characters> fingerprint.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as` | — | — | The person this installation belongs to. |
| `--cache-dir` | — | — | Machine-local cache directory. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--store` | `wiki-markdown-embedded` | — | Store id (default: wiki-markdown-embedded); its location comes from the access policy's stores block. |

## `athenaeum writers link`

Tie two installations of one person with a countersigned statement: run it here with the other's full fingerprint, then with --countersign there.

**Positional arguments:**

- `fingerprint` — The other installation's full fingerprint.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--as` | — | — | The person both installations belong to. |
| `--cache-dir` | — | — | Machine-local cache directory. |
| `--countersign` | — | — | Add this installation's signature to link ID. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--store` | `wiki-markdown-embedded` | — | Store id (default: wiki-markdown-embedded); its location comes from the access policy's stores block. |

## `athenaeum writers list`

List the writers seen in a store: full fingerprint, first-seen date, self-given label (unverified), introducer and state.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Machine-local cache directory. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--store` | `wiki-markdown-embedded` | — | Store id (default: wiki-markdown-embedded); its location comes from the access policy's stores block. |

## `athenaeum writers remove`

Remove a writer by its FULL fingerprint (a signed removal introduction).

**Positional arguments:**

- `fingerprint` — The full SHA256:<43 characters> fingerprint.

| Flag | Default | Choices | Help |
|---|---|---|---|
| `--cache-dir` | — | — | Machine-local cache directory. |
| `--path` | `~/knowledge` | — | Knowledge root (default: ~/knowledge). |
| `--store` | `wiki-markdown-embedded` | — | Store id (default: wiki-markdown-embedded); its location comes from the access policy's stores block. |
