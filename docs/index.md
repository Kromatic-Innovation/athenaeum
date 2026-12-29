# Athenaeum documentation

Everything in `docs/` is reachable from this page.

| If you are… | Start here |
|---|---|
| **Evaluating** — deciding whether to care | [Why Athenaeum](why-athenaeum.md), then the [README](../README.md) quick start |
| **Operating** — running it | [Guides](#guides) and [Reference](#reference) |
| **Extending** — writing an adapter | [Extending](#extending) |
| **Excavating** — why is it like this | [Design records](#design-records) |

---

## Start here

- [**Why Athenaeum**](why-athenaeum.md) — the problem, the four questions a production
  memory has to answer, how this differs from Claude's built-in memory, Anthropic's memory
  tool, RAG, and the agent-memory libraries.
- [**North star**](north-star.md) — the purpose and operating principles every design
  decision is checked against, including what the project deliberately does not do.
- [**Use cases**](use-cases.md) — the north star decomposed into the questions memory is
  asked, current and aspirational, and the kill criterion: beat the host agent's native
  memory or be shelved.
- [**Team scenarios**](team-scenarios.md) — the two multi-person deployments the
  organisation use cases describe: a small company on one served deployment, and
  independent people sharing one project.

## Guides

Task-shaped. *"I want to ___."* Each guide names the module page that backs it.

- [Install](guides/install.md) — Python 3.13+, extras, first `init`.
- [Daily operation](guides/daily-operation.md) — `run`, `ingest`, `reindex`, `session-end`,
  `status`, and which one to reach for.
- [Nightly cost and page recompile](guides/nightly-cost.md) — what the unattended nightly run spends, and how to bound or turn it off.
- [Answering decisions](guides/decisions.md) — working the decision queue, and
  letting the triage lane recommend answers or settle narrow kinds of item.
- [Moving to an access policy](guides/access-migration.md) — `athenaeum access migrate`: write the
  first `access:` block from today's audience, allow-lists and store declarations, with a proof that
  no read widens.
- [Sidecar](guides/sidecar.md) — passive recall on every turn.
- [Privacy rules](guides/privacy-rules.md) — saying what is private and the one place it goes.
- [Field constraints](guides/field-constraints.md) — declaring a per-type field
  constraint in `wiki/_schema/` and what happens when a write violates it.
- [Codex context file](guides/codex.md) — Tier-2 snapshot adapter for OpenAI Codex.
- [Claude Code integration](guides/claude-code.md) — wiring the MCP server and the example hooks.
- [Cursor](guides/cursor.md) — MCP setup, the explicit-tool-call model, and the Claude Code hook passthrough.
- [Other clients and platforms](guides/clients.md) — Claude Desktop, Cursor, ChatGPT/Grok, Codex; macOS, Linux, Windows.
- [Remote mode](guides/remote.md) — serving over HTTPS to a host that cannot launch a
  local process: TLS proxy, external OIDC provider, the `remote` profile, scheduling,
  rotation, and what egress to a host provider means.
- [Walkthrough: claude.ai to your own store](guides/remote-claude-ai.md) — one concrete
  remote-mode path: Cloudflare named tunnel, Auth0 with passkeys and a pasted client ID,
  launchd on a Mac, and how to accept and operate it.
- [Reading a shared store](guides/shared-store-reader.md) — a second install that mounts
  someone else's git repository read-only: clone, mount config, pull and index schedule,
  connecting an assistant, and what your own `remember` calls do.
- [Sharing one page type](guides/shared-page-type.md) — keep one page type in its own git
  repository, route it there, and let a second person read it: the declaration, what enforces
  what, and the limits.
- [Vector search](guides/vector-search.md) — optional embedding backends and query-topic extraction.
- [Upgrading](guides/upgrading.md) — data lifecycle and what a version bump does to an existing wiki.
- [Git hooks and commit signing](guides/git-hooks-and-signing.md) — athenaeum's own git operations skip your hooks and signing by default; how to turn them on.
- [Troubleshooting](guides/troubleshooting.md) — symptom → cause.
- [What counts as stable](guides/stability.md) — which surfaces beyond `__all__` you can build on, which are experimental, which are internal.

## Modules

One page per component, each answering the same four questions: **what it does, what it
reads, what it writes, what it refuses.** The last one is the section to read before
integrating anything.

- [Intake](modules/intake.md) — append-only raw, the observation filter, tier-0 passthrough.
- [Librarian](modules/librarian.md) — the compile pipeline, the run lock, the spend ceiling.
- [Corrections](modules/corrections.md) — the armed-attribute allowlist and every way a
  correction is refused.
- [Shape](modules/shape.md) — shape rules, claim kinds, provenance shape.
- [Routing](modules/routing.md) — entity routing and classification.
- [Field constraints](modules/field-constraints.md) — operator-declared per-type
  field constraints and the write-boundary guard that enforces them.
- [Conflicts](modules/conflicts.md) — contradiction detection, source precedence, merges,
  the decision queue.
- [Retention](modules/retention.md) — decay, the `preserve` disposition, preserved logs.
- [Recall](modules/recall.md) — the query path, FTS5 and vector backends, enumerate vs recall.
- [Sensitivity](modules/sensitivity.md) — access levels, sensitivity classes, PII exclusion.
- [MCP surface](modules/mcp.md) — the 18 tools.
- [Provider](modules/provider.md) — the `api` and `claude-cli` backends.

## Reference

- [Configuration](reference/configuration.md) — every configurable key, generated from
  the `resolve_*` functions in `config.py` and the settings modules.
- [CLI](reference/cli.md) — every subcommand and flag, generated from the real argparse tree.
- [Environment variables](reference/environment.md) — the common knobs and the precedence chain.
- [Data formats](reference/data-formats.md) — raw intake, wiki frontmatter, degraded-run artifacts.
- [Exit codes](reference/exit-codes.md).
- [Store declaration](reference/store-declaration.md) — the `_store/access.yaml` format: roles, rights, sync mode, locations.
- [0.27.0 build notes](changelog/0.27.0-build-notes.md) — the per-merge entries behind the
  `[0.27.0]` changelog section.
- [0.26.0 build notes](changelog/0.26.0-build-notes.md) — the per-merge entries behind the
  `[0.26.0]` changelog section.
- [0.25.0 build notes](changelog/0.25.0-build-notes.md) — the per-merge entries behind the
  `[0.25.0]` changelog section.
- [0.24.0 build notes](changelog/0.24.0-build-notes.md) — the per-merge entries behind the
  `[0.24.0]` changelog section.
- [0.23.5 build notes](changelog/0.23.5-build-notes.md) — the release digest and per-merge entries behind the
  `[0.23.5]` changelog section.
- [Changelog archive](../CHANGELOG-archive.md) — the release sections for 0.24.0 and older,
  moved out of `CHANGELOG.md` unchanged.
- [Glossary](glossary.md) — one term per concept, with the retired synonyms.

## Extending

Contracts an adapter or storage author must satisfy.

- [Adapter contract](extending/adapter-contract.md)
- [Storage adapter contract](extending/storage-adapter-contract.md)
- [Sidecar adapter contract](extending/sidecar-adapter-contract.md)
- [Storage interface (backend protocol, facade, conformance suite)](extending/store-contract.md)
- [Whole-store adapter design](extending/whole-store-adapter-design.md)
- [Tier-0 bounce-note contract](extending/tier0-bounce-note-contract.md)
- [Authority manifest](extending/authority-manifest.md)
- [Authorized reader contract](extending/authorized-reader-contract.md)
- [Source handles](extending/source-handles.md)
- [Trust policy](extending/trust-policy.md) — answer athenaeum's questions about sources with your own rules.

## Design records

The *why*. These are decision records — read them when a module page raises a question it
does not answer.

- [Memory taxonomy](design/memory-taxonomy.md)
- [Provenance shape](design/provenance-shape.md)
- [One way in, one way out](design/one-way-in-one-way-out.md) — the two-path invariant.
- [Undo window](design/undo-window.md) — the storage medium keeps the backup; Athenaeum keeps
  only a short, configurable rolling undo.
- [Method rejections](design/method-rejections.md) — approaches considered and declined, moved out of the north star.
- [Field corrections](design/field-corrections.md)
- [Note corrections](design/note-corrections.md) — why a CLI pass, not a fast-path record
  or a `decompose-page` extension.
- [Shape rules](design/shape-rules.md)
- [Routing](design/routing.md)
- [Conflict resolution](design/conflict-resolution.md)
- [The access model](design/access.md) — principals, rights, proof levels and the two team topologies (largely planned).
- [Writer identity](design/writer-identity.md) — where authority over a fact comes from, and the opt-in
  enforcement flag.
- [Contradiction detection](design/contradiction-detection.md)
- [Recall metrics](design/recall-metrics.md) — push coverage, recall-through, use precision and session use rate, and the gold set that makes them computable.
- [Auto-resolve](design/auto-resolve.md)
- [Merge inflow restoration](design/merge-inflow-restoration.md)
- [Recall architecture](design/recall-architecture.md)
- [Librarian email-gate index coherence](design/librarian-email-gate-index-coherence.md) — why the
  email-named-candidate gate reuses the compile run's own entity index rather than a
  persisted one, and what stays true across mid-run page writes.
- [Native-memory baseline](design/native-memory-baseline.md) — the comparison against the
  host agent's own memory that decides whether the project continues.
- [Push behaviour for self-contained prompts](design/push-self-contained-prompts.md) — declared skip
  for programmatic runs, then a measured relevance floor on the push path.
- [Prompts](design/prompts.md)
- [Sensitivity class vocabulary](design/sensitivity-class-vocabulary.md)
- [Sensitivity value routing](design/sensitivity-value-routing.md)
- [Privacy seam inventory](design/privacy-seam-inventory.md) — every function outside the storage
  package that detects, redacts, scrubs or routes a private value, and what replaces it.
- [Security posture](design/security-posture.md)
- [Bounce surface convergence](design/bounce-surface-convergence.md)
- [Contact-index writer coherence](design/contact-index-writer-coherence.md) — how a
  persisted contact-record index stays correct across compile-loop writes, and why an
  erasure must reach it.
- [Deprecated email tracking](design/deprecated-email-tracking.md)
- [Attribution verification](design/attribution-verification.md) — checking whose contact
  value it is before filing it: the verification seam every writer calls, the deterministic
  checks, measured-tier escalation and re-attribution, and the calibration eval.
- [PII classification policy](design/pii-classification-policy.md) — the five classes that
  separate a non-contact token from a genuine personal address, the page-purpose rule, and
  the over-restoring-is-worse-than-under-restoring principle.
- [Prompt witness ledger](design/witness-ledger.md) — the hash-chained, no-plaintext witness
  ledger, the security boundary it does and does not prove, and the boundary between
  athenaeum and the `athenaeum-witness` package.
- [Eval trigger surface](design/eval-trigger-surface.md) — when a change must carry a paid
  eval receipt: the symbol-level reasoning surface, the structural fingerprint, and the
  structured exemption line.
- [Trust graph](design/trust-graph.md) (experimental; design under reconsideration, do not build on it) — domain-scoped source trust edges as an override
  layer over the 9-tier precedence ladder: the evidence-kind vocabulary, the three decision
  seams, and the resolved open questions.
- [Cursor as a host](design/host-cursor.md) — what Cursor desktop, the CLI and cloud agents
  can reach today, why Cursor's prompt hook cannot carry auto-recall, the session-start
  context snapshot, and the hazard of Cursor running Claude Code's hooks.
- [ChatGPT host and remote mode](design/host-chatgpt.md) — ratified: ChatGPT's verified
  connector requirements, an OAuth resource-server remote mode, what "auto-recall" can
  honestly mean without a per-turn hook, and the operator rulings.
- [Grok as a host](design/host-grok.md) — Grok's three surfaces (Grok Build, the Grok
  apps, the xAI API), what each can reach today, what "auto-recall" can honestly mean on
  each, and the cross-host hook hazard.
- [Federation: store access](design/federation-store-access.md) — design, not built: who
  may read, propose to and compile each store: the three permissions, who owns a store's
  decision queue, scheduled review of one store by another, and why an install never holds
  a store it may not read.
- [Federation: multi-writer sync](design/federation-multi-writer-sync.md) — design, not
  built: how several installs write one shared store, syncing its pages, bench and inbox,
  which conflicts merge by rule, how a librarian adjudicates the rest, and wider uids for
  new pages.
- [Federation: intake routing](design/federation-intake-routing.md) — design, not built:
  the one intake decision (keep it or not, which store, which type), routing rules as a
  destination column on the capture rules, why an unsure fact stays in the personal store,
  how a store limits what it takes, and where intake waits before compile.
- [Federation: raise and retract](design/federation-raise-retract.md) — design, not
  built: how a page is copied from one store to another with provenance and no link back,
  where proposals wait, how a retraction or a newer version follows the copy, and what
  happens to a copy whose origin can no longer be watched.
- [Memory strategy: research and design history](design-history/memory-strategy/README.md) —
  historical, unmaintained notes from before the current design: the research and decisions
  behind the plaintext-wiki memory model. The documents are
  [context](design-history/memory-strategy/00-context.md),
  [Anthropic memory](design-history/memory-strategy/01-research-r1-anthropic.md),
  [related workstreams](design-history/memory-strategy/02-research-issues.md),
  [Karpathy wiki](design-history/memory-strategy/03-research-karpathy-wiki.md),
  [external systems](design-history/memory-strategy/04-research-r2-external-systems.md),
  [sidecar patterns](design-history/memory-strategy/05-research-sidecar-patterns.md),
  [knowledge organization](design-history/memory-strategy/06-research-knowledge-organization.md),
  [trust and provenance](design-history/memory-strategy/07-research-trust-provenance.md),
  [entity template](design-history/memory-strategy/08-entity-page-template.md),
  [entity template v2](design-history/memory-strategy/09-entity-template-v2.md),
  [design draft](design-history/memory-strategy/10-design-doc-draft.md) and
  [decision log](design-history/memory-strategy/11-decision-log.md).

## Measurements

Evidence, kept out of the reading path.

- [Evals inventory](measurements/evals-inventory.md)
- [Unbound directory-view writes](measurements/unbound-view-writes-2026-12-11.md) — every write that goes
  through a directory view no open store owns, grouped by the entry point that reaches it.
- [`import-memory` first real-login run](measurements/import-memory-real-login-run-2026-11-17.md) — one supervised compile on a real Claude Code login with invented memory: the cost estimate was about 38 times too low, recall worked, and a resume after the cap stop did not finish when files were held.
- [Eval-gate FIRE replay over merged PRs](measurements/eval-fire-replay-2026-10-30.md) — replays the symbol-level eval trigger over every PR merged to `develop` in the 30
  days to 2026-10-30: of the 68 that tripped the old whole-file gate, 34 would not
  trip the symbol-level one at all.
- [Maya and Jev PII-hazard eval](measurements/maya-pii-hazard-eval-2026-10.md) — a local
  yes/no cross-encoder (Maya) and a hosted classifier (Jev) measured against the
  regex PII-hazard gate on the same fixture set.
- [Maya as an ordering signal for the name-collision queue](measurements/maya-collision-triage-eval-2026-10.md) — ordering-only eval against the resolved name-collision ledger; inconclusive, 0 usable labelled pairs in the live corpus as of this run; Maya never authorises a merge.
- [Jev vs. current-model eval: `claim_kind`](measurements/jev-claim-kind-eval-2026-10.md) — accuracy, latency, and cost comparison on the `claim_kind` classify-knob question; recommends keeping the current model.
- [Jev comparator eval](measurements/jev-comparator-eval-2026-10.md) — a hosted
  Choice-question classifier measured against the five-verdict comparator's recorded
  verdicts for the same source pairs.
- [Transcript-receipts writer: ledger scans and transcript reads](measurements/transcript-receipts-writer-2026-10.md) — synthetic before/after for the nightly receipts phase.
- [Frontmatter parse cost](measurements/frontmatter-parse-cost-2026-10-31.md) — full vs.
  field-selective frontmatter parsing over a generated 26k-page corpus.
- [North-star grid noise floor](measurements/north-star-noise-floor-2026-11-06.md) — the
  smallest difference the north-star grid can detect, per class and scale, with the
  replicate-to-replicate variance behind it, the `oracle` ceiling-arm counter-example,
  and the probe count the epic's question would need. Relayed evidence, recorded
  in-tree because the Actions artifacts expire after 30 days:
  [pooled summary](measurements/north-star-noise-floor-2026-11-06/noise-floor-pooled.md),
  [run 42169666857 receipt](measurements/north-star-noise-floor-2026-11-06/noise-floor-run1-42169666857.md),
  [run 42174214012 receipt](measurements/north-star-noise-floor-2026-11-06/noise-floor-run2-42174214012.md),
  [render, run 42169666857](measurements/north-star-noise-floor-2026-11-06/north-star-render-run1-42169666857.md),
  [render, run 42174214012](measurements/north-star-noise-floor-2026-11-06/north-star-render-run2-42174214012.md),
  [artifact manifest](measurements/north-star-noise-floor-2026-11-06/manifest.md).
- [Routed section-level content vs pointers plus tool](measurements/routed-section-arm-2026-11-06.md) — the
  `push_sections_pull` arm (routed sections under a byte budget, recall still available)
  against the shipped `push_breadcrumb_pull` under a higher-tier model and Haiku, read
  against the measured noise floor. Relayed evidence, recorded in-tree because the
  Actions artifacts expire after 30 days:
  [higher-tier floor and coverage](measurements/routed-section-arm-2026-11-06/noise-floor-sonnet.md),
  [Haiku coverage and spend](measurements/routed-section-arm-2026-11-06/noise-floor-haiku.md),
  [render, higher tier](measurements/routed-section-arm-2026-11-06/north-star-render-sonnet.md),
  [render, Haiku](measurements/routed-section-arm-2026-11-06/north-star-render-haiku.md),
  [artifact manifest, higher tier](measurements/routed-section-arm-2026-11-06/manifest-sonnet.md),
  [artifact manifest, Haiku](measurements/routed-section-arm-2026-11-06/manifest-haiku.md).
- [Clean-machine first-recall test (Linux, PyPI quick start)](measurements/clean-machine-first-recall-linux-2026-11-14.md) — fresh-container run of the README quick start; the fact compiled but a new session could not recall it until the search backend was changed by hand.
- [Clean-machine first-recall test, Linux re-run (0.26.0 from PyPI)](measurements/clean-machine-first-recall-linux-rerun-2026-11-18.md) — the README quick start now passes end to end through a real Claude session; `doctor` still cannot come back clean and a saved note is not recallable before compile.
- [First recall without an API key (claude-cli login, measured plan usage)](measurements/clean-machine-first-recall-no-api-key-2026-11-18.md) — default no-key compile measured at about 4,000 tokens per note; the no-login counter-example fails (false login-detected check, opaque error).
- [Memory-model measurements](measurements/memory-model-measurements.md)
- [Reasoning-tier measurements](measurements/reasoning-tier-measurements.md)
- [Retrieval entry-point measurements](measurements/retrieval-entry-point-measurements.md)
- [Recall relevance floor sweep](measurements/recall-relevance-floor-sweep.md)
- [Recall hybrid RRF fusion — real-embedder sweep](measurements/recall-hybrid-fusion-sweep.md)
- [Follow-through on real sessions](measurements/follow-through-real-sessions-2026-11-14.md) — whether pushed pages were opened afterward, by interactive and headless population and session length; rates and counts only.
- [Recall metrics on a real-session gold set](measurements/recall-metrics-real-sessions-2026-11-15.md) — push coverage, recall-through, use precision and session use rate per population against LLM relevance labels, plus the `used` heuristic's precision and recall; operator spot-check pending.
- [Why real sessions do not pull](measurements/pull-diagnosis-2026-11-21.md) — what the published counts settle about the low recall-through, the reader that counts Athenaeum and native-memory pulls per pushed turn, and lever targets set before those counts; host counts pending.
- [Recall pull rate under host config](measurements/pull-rate-host-config-2026-11-21.md) — the `push_breadcrumb_pull` recall rate in the real CLI with tools upfront, deferred behind `ToolSearch`, and with a coding plugin: deferral does not lower the pull rate on task-shaped probes, the plugin may on tasks that never mention memory.
- [Native-memory baseline across models](measurements/native-baseline-models-2026-11-21.md) — Claude Code's built-in memory against athenaeum's push and pull on Haiku, Sonnet and Opus, then one-factor tests of push shape, instruction, plugin and a takeover arm on Sonnet with an Opus spot-check; the push stays, with an excerpt and an instruction line.
- [Native memory against the push at realistic corpus size](measurements/native-vs-push-at-scale-2026-11-21.md) — a truncated `MEMORY.md` index at 1,000 and 3,000 pages, and a push that carries the linked neighbours of every hit: native memory's advantage on tasks that never mention the fact does not survive, the neighbour push does.
- [Combined push grid: native memory on vs off](measurements/combined-push-grid-2026-11-21.md) — the shipped 0.29.0 push (excerpt, instruction line, linked notes) at 1,000 and 3,000 pages: leaving native memory on costs 34-68% more per correct answer for no accuracy gain, plus the relationship and abstention-cost readings.
- [The 0.29.0 per-turn push in real sessions](measurements/push-real-sessions-2026-12-07.md) — against LLM labels, the interactive session use rate missed its target (0.114, target 0.20) and recall-through did not fall.
- [Prompt hook: what the person sees vs what the model receives](measurements/prompt-hook-display-vs-model-2026-12-07.md) — on Claude Code CLI 2.1.337 on macOS, a blocking hook's reason reached the screen and the model received neither the prompt nor the hook text.
- [Carrying conversation context into topic extraction, round 1](measurements/context-carryover-round1-2026-11-21.md) — the earlier gold set's candidate pools missed about half the relevant pages, and of six context arms only the previous user message plus the tail of the last reply beats prompt-only extraction; the two-call arms and the gate add cost, not coverage. Round 2 confirmed it (pooled gain +.043 strict) and recommends building it ungated.
- [Why pushed pages are irrelevant](measurements/irrelevant-push-causes-2026-11-19.md) — attributes every irrelevant pushed page from the 2026-11-15 sample to one cause (missed ranking, missing page, harness-text query, non-descriptive prompt, no memory needed, filler), interactive and headless apart, with a second-pass agreement check.
- [`used` column heuristic accuracy (synthetic)](measurements/used-column-heuristic-accuracy-2026-09-15.md)
- [`used` column heuristic accuracy — original substring rule](measurements/used-column-heuristic-accuracy-2026-09-10.md)
- [Decomposition baseline](measurements/decomposition-baseline-2026-09-10.md)
- [Attachment baseline](measurements/attachment-baseline-2026-09-15.md)
- [Person-hint baseline](measurements/person-hint-baseline-2026-09-19.md) — whether a person page gains a claim only when the source asserts something about that person, and which tier decided.
- [Relatedness baseline](measurements/relatedness-baseline-2026-09-15.md)
- [Native-memory baseline — measurement report](measurements/native-memory-baseline-2026-09-17.md) — the read-path comparison against Claude Code auto memory.
- [Native-memory baseline — wave-2 measurement report](measurements/native-memory-baseline-2026-09-18.md) — the sixth north-star grid, adding the report-only classes and the two-oracle gate.
- [Native-memory baseline — validating grid for the `follow_through` path-to-beat](measurements/native-memory-baseline-2026-09-19.md) — the reading taken after the four `follow_through` path-to-beat changes landed: no class regressed on the verdict arm, and §7 passes at `medium` for the first time.
- [North-star grid — rendered report, run 35443944736](measurements/north-star-grid-2026-09-19-run-35443944736.md) — the full rendered report that reading was taken from, recorded in-tree because the Actions artifact expires.
- [Native-memory baseline re-run, 2026-11-19: the oracle control failed](measurements/native-memory-baseline-2026-11-19.md) — the re-run for the kill criterion: the oracle positive control failed on `single_hop` and `redundancy`, so the decision rows are void; records provenance, derived spend, the failing cells, and that the corpus digests differ from 2026-09-19.
- [North-star oracle control: the 30 failing cells, classified and re-graded offline, 2026-11-19](measurements/north-star-oracle-control-regrade-2026-11-19.md) — sorts the 30 failing oracle cells of the 2026-11-19 run into probe defect, matcher defect and model failure; matcher-only re-grade per class, repaired-marker view, and the 2026-09-19 oracle re-count.
- [North-star grid — rendered report, run 44438673846](measurements/north-star-grid-2026-11-19-run-44438673846.md) — the full rendered report from that run, recorded in-tree because the Actions artifact expires; its decision block is void.
- [Native-memory baseline re-run, 2026-11-20: the oracle control failed again, on fewer cells](measurements/native-memory-baseline-2026-11-20.md) — the second re-run for the kill criterion, on the repaired grader: `single_hop` and `redundancy` now clear, but `multi_hop` and `follow_through` fall below 1.000 at oracle, so the decision rows are void; records provenance, derived spend, the failing cells, and the open rulings.
- [North-star grid — rendered report, run 44783114473](measurements/north-star-grid-2026-11-20-run-44783114473.md) — the full rendered report from that run, recorded in-tree because the Actions artifact expires; its decision block is void.
- [Native-memory baseline, 2026-11-20 regrade: the decision block read under the oracle-tolerance rule](measurements/native-memory-baseline-2026-11-20-regrade.md) — run 44783114473 re-read offline under the oracle-tolerance rule: one excluded pair, per-scale reading of the three conditions, set beside the real-session numbers; states no go or no-go.
- [Abstention cost, 2026-11-21: why a correct "I don't know" costs the verdict arm so much](measurements/abstention-cost-2026-11-21.md) — per-row tool-call and turn counts for the abstention probes of run 44783114473, verdict arm against native; the unmatched-names `recall` signal shipped against the narrowing-search loop, replayed over every stored `recall` call, and its projected cost on the same rows.
- [North-star grid — re-rendered report, run 44783114473, oracle-tolerance grader](measurements/north-star-grid-2026-11-20-run-44783114473-regrade-3029.md) — the verbatim offline re-render of that run's stored rows; does not pool with the earlier render of the same run.
- [Rollout eval layer — packaged adapter vs. the shell hook](measurements/rollout-eval-adapter-cutover-2026-09-26.md) — the score against the packaged `athenaeum-claude-hook` adapter, next to the last shell-hook run; `push_breadcrumb_pull` reads below the recorded floor.
- [Rollout eval layer — packaged adapter re-measurement](measurements/rollout-eval-adapter-cutover-2026-09-29.md) — re-run against the packaged adapter after an overflow-notice fix; `push_breadcrumb_pull` recovers partway toward the shell-hook floor but does not reach it.
- [Rollout eval layer — packaged adapter re-measurement, term-parity fix](measurements/rollout-eval-adapter-cutover-2026-10-01.md) — re-run after a query-term retrieval-parity fix; retrieval parity between the adapter and the retired shell hook is now byte-identical, but `push_breadcrumb_pull` does not recover toward the shell-hook floor.
- [Rollout eval layer — paired replicate design](measurements/rollout-eval-replicate-1936-2026-10-04.md) — 4 interleaved replicates per hook under the subscription backend's tool-passthrough transport, with a pre-registered McNemar decision rule; the earlier single-reading gap does not reproduce under replication.
- [Write-path retention — per-gate diagnosis](measurements/write-path-retention-2026-09-18.md) — why the Phase 2 smoke compile retained 5 of 36 planted facts, the gate that did it, and the transient-observation ground truth.
- [Deploy SHA stamp](measurements/deploy-sha-stamp.md)
- [Session shapes — merged ledger](measurements/session-shapes-2026-09-24.md) — the both/hook-only/pull-only/unknown-only session split against the live push-records ledger, before/after a split date.
- [LLM provider cost audit](measurements/audits/2026-08-06-llm-provider-cost-audit.md)
- [Tier-0 attributed-paste cleanup — proposer agreement](measurements/tier0-paste-cleanup-2026-09-24.md)
- [Tier-0 attributed-paste cleanup — apply run](measurements/tier0-paste-cleanup-apply-2026-10-01.md) — the three reading passes, both destructive apply passes, eval-sheet results, and the two mechanism-limitation follow-ups.
- [Retirement audit-v5 follow-through — retire counts](measurements/retirement-audit-v5-2026-09-29.md) — the full-corpus audit's candidate list's sampled precision, the operator's per-type retire policy, and the retire/keep counts from the behind-a-tag retire run.
- [Page-decompose host apply — Streak CRM tool page](measurements/page-decompose-streak-2026-10-02.md) — bullet/disposition counts, operator rulings, and the before/after tool-page size from the behind-a-tag `decompose-page` apply.
- [Page-decompose host apply — IAP Outreach pipeline tool page](measurements/iap-pipeline-decompose-2026-10-05.md) — clause-level split counts, operator rulings (0 ruled-attach, 23 ruled-drop), and the before/after tool-page size from the behind-a-tag `decompose-page --split-clauses` apply.
- [C4 retirement coverage gate — live subject backfill](measurements/c4-retirement-coverage-gate-2026-10-05.md) — before/after coverage and Gate 1 (wiki + cluster domain) over the live apply, the shadow-parity re-run, and the GO/NO-GO verdict on precondition (c) of the 2026-09-15 adjudication.
- [Raw auto-memory cluster member `subject` coverage](measurements/raw-member-subject-coverage-2026-10-07.md) — fixture before/after coverage and before/after relation split for the two release/hold clusters, from a direct script run against the real library code.
- [Person-hint strict floor — 2026-10-09](measurements/person-hint-strict-floor-2026-10-09.md) — the recorded-response diagnosis for the `person_hint` strict floor's 2/5-or-1/5 reads, the merge-anchor and dangling-footnote fixes, and the two post-fix green runs.
- [Claude Code witness hook latency — 2026-10-28](measurements/claude-code-witness-hook-latency-2026-10-28.md) — the witness path's own added p95 latency against the pre-existing fork/exec baseline, for `key_provider: none` and for a local Ed25519 stand-in standing in for the `software-file` adapter.
- [Claude Code periodic anchor spawn latency — 2026-10-28](measurements/claude-code-witness-anchor-spawn-latency-2026-10-28.md) — the due-vs-not-due subprocess delta for the periodic in-session anchor spawn, with a bare-`Popen` control isolating this container's own fork/exec cost from anything the design itself adds.
- [Contact-attribution calibration — 2026-11-11](measurements/attribution-calibration-2026-11-11.md) — the first live calibration of the contact-value attribution judge (run 42959041029): per-class pass table, token spend, and the names-other failure pattern.
- [`two_surnames_former_name` gold-label audit — 2026-11-15](measurements/two-surnames-former-name-label-audit-2026-11-15.md) — the written alias / same-entity / own rule for former names, 0 label changes, and the 22 cases whose "former name" equalled the current name, repaired at the generator.
- [Claude Code entry-path live run — 2026-11-14](measurements/claude-entry-paths-live-run-2026-11-14.md) — the first real-binary pass of the entry-path harness: the headless row passes, the interactive rows were not exercised (harness driver defects), and the ledger was not enabled.
- [Claude Code entry-path live run — 2026-11-17](measurements/claude-entry-paths-live-run-2026-11-17.md) — the interactive rows run for real: 9 of 10 pass, four adapter assumptions corrected, two intake gaps pinned as safe misses, bridge row not run, ledger not enabled.
- [Claude Code entry paths: the claude.ai bridge row — 2026-12-10](measurements/claude-entry-paths-bridge-row-2026-12-10.md) — the bridge row passes from the Claude mobile app; with Remote Control on, locally typed prompts are classified `bridge` too (a safe miss); ledger not enabled by this run.
- [Remote mode against a local OIDC provider — 2026-11-18](measurements/remote-mode-local-oidc-smoke-2026-11-18.md) — the remote deployment guide followed verbatim with a self-hosted OIDC provider and a TLS proxy on a private network: per-check results, cold-process latency, five guide gaps, and what only a public-host run can still prove.
- [Remote mode on a public host — 2026-12-04](measurements/remote-mode-public-host-smoke-2026-12-04.md) — the public-host run: a real TLS tunnel, a hosted OIDC provider, MCP Inspector and a remote client through OAuth with PKCE, per-check results, cold first-call latency, and the provider and proxy findings.
- [Witness-attestation readout — template](measurements/witness-attestation-readout.md) — the fill-in shape for a witnessed-hits / per-miss-incident reading from `athenaeum receipts attest-readout`; a template, not a reading.
- [Claude Code plugin clean install on Linux — 2026-11-20](measurements/plugin-clean-install-linux-2026-11-20.md) — marketplace install in a clean container: why the MCP server did not start, the hook timing, the missing-`uv` counter-example and uninstall.
- [Claude Code plugin clean install on Linux, repeated on 0.29.0 — 2026-11-21](measurements/plugin-clean-install-linux-resync-0.29.0-2026-11-21.md) — the same container run against the re-synced plugin: the server now starts on the first session, `remember` and `recall` work, a configured knowledge path is used, and the two remaining failures.
- [Claude Code plugin on macOS, clean-machine test at 0.37.0](measurements/first-recall-plugin-macos-2026-12-26.md): not passed; what worked, the defects found, and the steps a person needs to finish it
- [Schedule install/remove host verification — 2026-11-14](measurements/schedule-host-verification-2026-11-14.md) — a real scheduled tick on macOS (launchd) and Linux (cron, in a container), the no-key counter-example, `doctor` states and `remove` listings against baseline.
- [Schedule install/remove with systemd — 2026-11-16](measurements/schedule-systemd-verification-2026-11-16.md) — the systemd user timer in a container with systemd as PID 1: a timer-fired tick with no login environment, `doctor` states, and the unit-path listings before and after `remove`.
- [First recall without an API key — 2026-11-20](measurements/first-recall-no-api-key-2026-11-20.md) — the published package in a clean Linux container on a Claude Code login: remember, compile and recall in a new session, plan usage per compile, and the no-key, no-login counter-example.
- [First recall without an API key on 0.29.0 — 2026-11-21](measurements/first-recall-no-api-key-0.29.0-2026-11-21.md) — the published 0.29.0 in a clean container on a Claude Code login: recall after `session-end` works, recall after `athenaeum run` alone returns a stale raw hit, and the plan-usage disclosure ranges need refreshing.
- [First recall without an API key on 0.32.0 — 2026-12-01](measurements/first-recall-no-api-key-0.32.0-2026-12-01.md) — the published 0.32.0 on a Claude Code login: recall in a new session after `athenaeum run` and after `session-end`, the `[uncompiled]` label clearing by session 2, plan usage per compile with the corrected disclosure ranges, and the no-key, no-login counter-example.
- [`athenaeum run` search-index refresh cost — 2026-11-22](measurements/run-index-refresh-cost-2026-11-22.md) — what the index refresh `run` performs after its compile adds to a scheduled run, with nothing changed and with a few pages changed, on the `fts5` and `vector` backends.
- [Per-type guidance before/after on Tier-3 merges — 2026-11-17](measurements/type-guidance-eval-2026-11-17.md) — verbatim retention of planted rule phrases across sequential merges (patch vs full-echo), the `ESCALATE:` rate for other-person observations with and without guidance, and the keep verdict on the precedence clause.
- [Open-weight model as compile backend — 2026-12-10](measurements/open-weight-compile-backend-eval-2026-12-10.md) — `gemma3:27b` and `llama3.3:70b` run locally against the current model on `claim_kind` and the Gate-2 comparator: NO-GO for both. The 27B model failed all three pre-registered checks; the 70B model passed both accuracy checks but made 3 false merges against 1 and was about 20 times slower per comparator call.
- [Which hosts report an interactive human prompt (witness ledger) — 2026-12-07](measurements/witness-interactive-by-host-platform-2026-12-07.md) — on macOS, an agent typing through a pseudo-terminal was recorded as `interactive`/`human`, and a person typing in the desktop app was recorded as `unknown`.

---

## Limitations

Stated plainly, and in one place.

- **Anthropic only.** The provider seam has two backends, the Anthropic API and the `claude`
  CLI. There is no OpenAI, local-model, or Ollama backend. The seam is extensible; no other
  provider ships. → [provider](modules/provider.md)
- **Single-owner by default, not multi-tenant.** Who may read what is decided by the
  `access:` policy in `athenaeum.yaml`; with no policy, the install has one owner. Page
  `access:` and `audience:` frontmatter no longer filters reads, and there is no per-user
  memory isolation. → [Moving to an access policy](guides/access-migration.md)
- **The librarian is a batch job.** Compilation is nightly once scheduling is installed; `session-end` closes
  the same-day gap. There is no streaming write path to the wiki.
  → [librarian](modules/librarian.md)
- **Storage is markdown on disk.** The storage-adapter seam exists and resolves each entity
  class to a backing store and corpus policy, but only two adapters ship — the default
  markdown surface and an `excluded` surface for PII. No database-backed wiki exists in-tree.
  → [storage adapter contract](extending/storage-adapter-contract.md)
- **Reasoning-tier screening is off by default.** The T1 and T2 screens sit behind separate
  opt-ins, both off. T2 can auto-apply a safe-class merge with no human review, which is why
  it stays opt-in. → [conflicts](modules/conflicts.md)
- **Triage recommends nothing and settles nothing with a model by default.** The page reader
  is an opt-in. Letting it settle an item without you is a second one, limited to two narrow
  kinds and to a measured agreement with your own answers.
  → [Answering decisions](guides/decisions.md#letting-the-triage-lane-work-through-the-queue)
- **The observation filter does not tune itself.** It is a prompt fragment you edit;
  the librarian never changes it. → [intake](modules/intake.md)
