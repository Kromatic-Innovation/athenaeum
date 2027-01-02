# Security & Dependency Maintenance Posture

**Status:** POLICY, in force and partly superseded by [the access model](access.md) (see the note below). The review dates it records are past; a maintainer should re-confirm it.

Last reviewed: 2026-05-12. Next scheduled review: **2026-08-06**.

This document records the threat model and dependency-upgrade policy for `athenaeum`. Patterned after the Kromatic games-and-tools workspace posture (origin: `plinkromatic/docs/design/security-posture.md`), adapted for this repo's published-library shape.

> **Superseded in part by [the access model](access.md) (athenaeum#3283, access epic athenaeum#3282).**
> That note is the one description of how a person, an agent or an automated
> writer is authorised to read, write or decide. It is mostly *planned*; until
> each child lands, the text below still describes what runs today. It replaces
> or demotes these claims: the process-wide `caller_audience` pin and "a
> single-owner filter, not a multi-user ACL" (section 2.1); the owner-only
> tool checks and the remote profile as the way to keep acts off HTTP
> (section 2.1); the `principal(context)` identity provider protocol and its
> hard-coded startup choice (section 2.7); and the vault read gate as a
> separate decider (section 2.8). Content below is kept, not deleted.

## 1. Shape of this repo (the load-bearing fact)

Athenaeum is an **open-source Python library** (Apache 2.0) published to PyPI. It is not a deployed service.

- Built with `hatchling` from `pyproject.toml`.
- Released via `.github/workflows/release.yml` on git-tag push (`v*`).
- Tested across Python 3.11 / 3.12 / 3.13 in CI.
- Critical deps have **explicit upper-bound caps** documented in pyproject.toml comments (`pyproject.toml:39-48`):
  - `anthropic>=0.39.0,<1.0` — "pre-1.0 and ships breaking changes freely"
  - `pydantic>=2.0,<3.0`
  - `chromadb>=0.5.0,<2.0` — "has shipped sqlite schema migrations in minor bumps"
  - `fastmcp>=4.1.0,<5.0` — post-1.0 but still iterating on its MCP protocol surface; 4.0.x
    turns off the idle-session cleanup that fixes GHSA-84m7-p3x7-pcfv. From 4.1.0 on,
    `athenaeum serve --transport http` closes a session after 30 minutes without a request
  - `mcp>=2.2.0,<3.0` — a FLOOR as much as a cap: `cli_tool_bridge.py` imports the
    `mcp` SDK directly and uses the 2.x `on_list_tools`/`on_call_tool` registration
    surface, which does not exist on 1.x (and `fastmcp` 3.x declares `mcp<2.0`).
    2.2.0 is the first release with fixes for the five advisories on 2.0.0 to 2.1.1
  - **Verify these against `pyproject.toml` quarterly** (see §3.3) — this table is a snapshot, not the source of truth; `pyproject.toml` is.
- Third-party GitHub Actions are **pinned to SHAs** in both CI and release workflows for supply-chain hygiene.

The threat model is "**library consumer drift**" — a dep that ships a subtle behavior change can affect every athenaeum user's deployment without them noticing. Patches are usually safe; minors on the explicitly-flagged deps need a human eye.

## 2. What this library does and doesn't do

> **Read-scoping is one enforcement of the two-path invariant, not the whole of
> it.** The system-wide rule — *one path in, one path out*: every write enters as
> raw intake compiled by a single writer, and every read leaves through the
> recall/read interface, with no caller opening a store directly — is stated
> canonically in [`docs/design/one-way-in-one-way-out.md`](one-way-in-one-way-out.md).
> This section (and §2.1) documents how far that egress half is currently
> *enforced* over the MCP tool surface. Surfaces it does not cover are still
> governed by the invariant even though nothing today refuses a caller that
> goes around it. Since athenaeum#883/#885/#886 the off-corpus excluded surfaces
> (the contact-data surface, and whatever else an operator routes off-corpus)
> are reachable *through* the interface for every entity class — via
> `recall(include_sensitive=True)` or the generic `read_entity` — so going around them
> is no longer the only way to answer a question. That closes the gap that
> produced the direct read this invariant was written after; it does not add an
> access control, which remains the deferred athenaeum#864 question.

| Surface | Present? | Notes |
|---|---|---|
| User-facing service | **No** | Athenaeum is a library, run by consumers in their own processes. |
| Direct network access | Via consumers' use | When wrapping the Anthropic API, requests go from the consumer's process. |
| Local file/SQLite operations | Yes (chromadb optional extra) | SQLite schema migrations have happened in chromadb minors — hence the hold list. |
| Build-time secret handling | At release time only | Trusted-publishing identity uses GitHub OIDC; no long-lived PyPI token. |
| Read-scoping of recall (athenaeum#312) | Yes (opt-in) | `athenaeum serve --audience <role,…>` (also `ATHENAEUM_AUDIENCE` / `serve.audience`) pins a server process to a restricted read scope so a secondary agent/routine recalls only `access: open` pages and pages whose `audience:` list grants one of its roles; untagged / `confidential` / `personal` pages fail closed (withheld). The audience is pinned by the operator at serve time, not chosen by the `recall` caller, so a restricted agent can't widen its own scope. Enforced inside each backend query (ranking/top-k) and re-checked against fresh on-disk frontmatter at render. Unset = owner = full access. This is NOT a full multi-user auth/ACL system — it is a single-owner read filter for the owner's own secondary agents. |
| Intake-side secret/PII screening (athenaeum#320) | **Shipped** | `remember()`'s write path calls `athenaeum.screening.screen_intake` (`src/athenaeum/remember.py:remember_write`, screener defined at `src/athenaeum/screening.py:212`) to classify sensitive content and resolve the read-time `access:` label BEFORE the single append-only write. Opt-in via a `screening` config resolved by `athenaeum.storage_settings.resolve_screening`; `None` (default) preserves prior unscreened behavior. |

### 2.1 MCP tool audience scoping (athenaeum#312 → athenaeum#538)

> **Superseded by [docs/design/access.md](access.md) (planned):** the per-process `caller_audience` pin, the owner-only write row, the remote-profile row and the closing statement that this is "a single-owner filter, **not** a multi-user ACL system" are replaced by one decider with per-principal grants. Acts (`resolve_question`, `resolve_merge`, `review_audit_item`, `set_capture_rule`) are accepted only through a local channel and never served over HTTP, and the tool listing is derived from grants. Until those children merge, this section is accurate for the shipped code.

> Scope note: this section decides *who* may read what **across the 15 MCP
> tools**. It does not, and is not meant to, establish that the MCP surface is
> the only way to reach a store — that is the egress half of the invariant in
> [`docs/design/one-way-in-one-way-out.md`](one-way-in-one-way-out.md), which this
> scoping enforces for one surface among several.

`caller_audience` (§2, row "Read-scoping of recall") is pinned **once** by the
operator at `athenaeum serve` time and governs the **whole** MCP process, not
just `recall`. Issue athenaeum#538 closed the gap where `recall` was the only one of the
then-11 registered tools that applied it — a restricted caller could read the same
bytes from a different tool, or mutate the operator's decision queue unchecked.
The decided model (this is the "write it down" outcome athenaeum#538 asked for):

| Tool group | Tools | Restricted (`caller_audience != None`) behavior |
|---|---|---|
| Scoped reads | `recall`, `list_pending_questions`, `list_pending_merges`, `list_pending_decisions`, `queue_digest`, `read_entity`, `enumerate_entities`, `entity_schema` | Fail-closed by the SAME predicate `recall` uses (`is_page_authorized`): an item is withheld unless the caller is authorized for **every** source page behind it. A restricted caller can never obtain page content `recall` would refuse. `read_entity` additionally never returns an excluded value for a page it withholds — the authorization check runs before any excluded data is assembled (issues athenaeum#864, athenaeum#886). `recall`'s `include_sensitive` join likewise runs strictly AFTER that predicate, so it can never be used to probe whether a record exists behind a page the caller may not read (issue athenaeum#885). (The person-shaped `read_person` tool applied the identical check before its removal in athenaeum#888.) `enumerate_entities` (issue athenaeum#965) applies the identical per-candidate check before a row is included in its result — `src/athenaeum/enumeration.py` re-checks `is_page_authorized(meta, caller_audience)` for every candidate, commented "Layer C fail-closed audience re-check (issue athenaeum#538), identical predicate to every other read tool" — and its `include_sensitive` gate on PII-scoped predicate/output fields mirrors `recall`'s. `entity_schema` (issue athenaeum#964) is scoped the same way one level up: its per-class `count` and `fields` are computed only over pages the caller may read, because `resolve_entity_classes_cached`/`resolve_entity_classes` thread `caller_audience` into that same `is_page_authorized` filter (`src/athenaeum/entity_schema.py`) — a restricted caller's schema can never reveal the existence of, or the field keys carried by, a page it cannot read. It never returns page body or excluded values, only aggregate counts and field-key names. |
| Owner-only writes | `resolve_question`, `resolve_merge`, `review_audit_item`, `set_capture_rule` | **Fail closed** — adjudicating the operator's contradiction/merge/calibration queue is an owner action. `set_capture_rule` (athenaeum#2649) changes what the deployment remembers, so it is owner-only too: a restricted caller gets `forbidden` for both a direct edit and a proposal. Under local stdio it edits the relevance policy file and appends an audit record (the `manage-policy` act); under `--transport http` it performs no act: a remote caller can only file a proposal that the owner approves in the decisions queue, so it never edits policy itself. `resolve_question`, `resolve_merge` and `review_audit_item` are *acts* (athenaeum#3295): each call asks the access module, which accepts an act only from a local channel (`cli`, `stdio`, `hand-edit`, `scheduled`) and only from an actor who holds the right (`approve`), and no process served over HTTP registers one, under any profile or audience. `list_pending_decisions` likewise withholds the `retraction`/`audit` calibration items (no readable source-page path to authorize against). |
| Intentionally open | `remember`, `raise_decision` | **Not** audience-scoped. Intake is write-only and compiles through the read-time screening path (athenaeum#320); a restricted secondary agent contributing raw memories is the intended use. It cannot read anything back it isn't authorized for. `raise_decision` (issue athenaeum#912) is open by the same logic, stated explicitly in its own docstring: unlike the three owner-only mutators above, it only ever ADDS a new item to `_pending_questions.md` — it never adjudicates an existing one — which puts it in the same category as `remember` rather than `resolve_question`/`resolve_merge`/`review_audit_item`. A restricted agent filing a question or confirmation into the human-decision queue is this tool's intended caller; gating it owner-only would defeat its purpose. |
| Metadata reads | `list_axiom_audit`, `scan_retraction_cascade`, `calibration_summary`, `relevance_policy` | Not page-content bearing (governance history, provenance flags, tier counts; `relevance_policy` (athenaeum#2643) echoes only the operator's own rule table of verdict/type/tag/subject-uid, never a page). Left unscoped; revisit if any starts echoing page bodies. |
| Remote profile (athenaeum#2383) | `remember`, `raise_decision`, `set_capture_rule`, `resolve_question`, `resolve_merge`, `review_audit_item` | A SEPARATE serve-time pin, independent of `caller_audience` and composable with it. `athenaeum serve --profile remote` (also `ATHENAEUM_SERVE_PROFILE` / `serve.profile`) does not REGISTER `resolve_question` / `resolve_merge` / `review_audit_item` at all (and, since athenaeum#3295, no HTTP process registers them, with or without the profile), so they are absent from `tools/list` rather than served and refusing: the owner-only row above fails them closed for a restricted caller, this removes them from the surface a third-party host can see at all. `remember` and `raise_decision` stay registered (decision D5) — both only ever ADD to the operator's queue, per the "Intentionally open" row, and a remote agent contributing memories and raising questions is the point of serving it. `set_capture_rule` stays registered too (athenaeum#3691): over HTTP it only files a relevance-policy proposal into the decision queue for the owner to approve or reject (see the owner-only row above), so it adds to the queue the same way. A test pins the full remote tool list, so a new tool reaches a remote host only by a deliberate change. `serve.tools` is the general form: an explicit ALLOWLIST of tool names that composes with the profile (a tool must clear both), validated at startup against what `create_server` actually registered — a name that is not a tool of this deployment fails startup rather than silently shrinking the served surface. The profile also presets `serve.sensitive_reads: off`, which withholds every excluded (off-corpus) VALUE on the process: `recall` coerces `include_sensitive` off before the search runs — closing BOTH the per-hit Layer-C join and `identity_resolution`'s handle-shaped reverse lookup, which a gate at the join alone would have left open — and appends a withheld notice; `read_entity` coerces `include_sensitive` off at the assembly argument, so no value is materialised and then edited back out; `enumerate_entities` refuses a PII-scoped predicate or requested output field outright. Residual disclosure, stated rather than implied: a withheld read still reports a field AS withheld together with how many values are on file (`pii.RedactionMarker`), exactly as it does for any caller that did not ask for excluded values — this pin removes values, not the existence of a record. Like `caller_audience` and `screening`, all three pins are `create_server` ARGUMENTS and never tool parameters, so no tool's input schema gains anything and a remote caller has nothing it could pass to turn them off. |

Rationale for the write split: the three decision-queue mutators change
**human-decision** state the owner uses to adjudicate the knowledge base, so a
non-owner caller has no business writing them. `remember` is different in kind —
it is append-only intake behind the screening pin, so scoping it would block the
one write a secondary agent legitimately makes without adding any read
protection. As with the read scope, this is a single-owner filter, **not** a
multi-user ACL system.

### 2.2 Outbound LLM path — prompt hygiene and PII posture (athenaeum#543)

Athenaeum sends prompts to a model on two backends: the Anthropic SDK (`api`)
and a local `claude -p` subprocess (`claude-cli`). Audit findings **L4/L5/L6**
covered what leaves the process on that path and what comes back.

- **L4 — prompt never in the process table.** The `claude-cli` backend passes
  the user prompt on **stdin**, not as a `-p <prompt>` argv element, so the
  user's own notes are not visible to a local `ps` for the (up to 300s) life of
  the call. The argv-list form (no `shell=True`; the audit confirmed zero
  `shell=True` / `os.system` across the tree) is retained.
- **The `claude-cli` subprocess is text-only, asserted rather than inherited
  (athenaeum#906).** Tier prompts embed fenced *untrusted* intake content, so
  what the subprocess can DO is part of the injection surface. Two flags pin it
  shut, both constructed in `provider.ClaudeCliClient._build_argv` and both
  covered by argv regression tests: `--strict-mcp-config` (athenaeum#775) keeps
  MCP servers from loading, and `--tools ""` disables Claude Code's own
  built-in tools (Bash, Edit, Read, WebFetch, …). Before athenaeum#906 only the
  first flag was passed, so built-in tool availability inside the subprocess was
  whatever `claude -p` defaulted to — unverified rather than controlled. The
  `--tools` spelling and its empty-string "disable all tools" semantics were
  read from the installed CLI's own `claude --help` and confirmed to parse
  (CLI **2.1.226**, 2026-08-19); a CLI old enough to lack the flag fails loudly
  with `unknown option`, not silently with tools enabled. The asymmetry is
  deliberate: on the `api` backend the requests carry no `tools` key at all, so
  there is nothing to pin — the subprocess is the one path whose answer would
  otherwise come from a default this repository does not control.
- **The `claude-cli` subprocess inherits no operator hooks either, asserted
  rather than inherited (athenaeum#1908).** The tools/MCP pin above is
  necessary but not sufficient: a bare `claude -p` spawn is otherwise a normal,
  hook-eligible Claude Code session on the operator's own user-level config,
  and on the operator host every call fired `SessionStart`, `UserPromptSubmit`
  and `SessionEnd` — 20-30s of added latency per short reply, plus the
  `SessionEnd` hook specifically, which can invoke `athenaeum session-end` (an
  ingest) while a write lane holds the corpus run lock, the same
  writer-lock-contention class the kill switch already guards for the
  scheduled ingest path. `provider.ClaudeCliClient._create`'s subprocess `env=`
  merge — not `_build_argv`, which only ever carried argv-level flags — now
  sets `CLAUDE_CODE_SAFE_MODE=1`. Safe mode drops ALL user/project Claude Code
  customizations for the subprocess (hooks, `CLAUDE.md`, skills, plugins,
  custom commands/agents) while leaving auth, model selection and built-in
  tools normal — orthogonal to, and layered on top of, the `--tools ""` /
  `--strict-mcp-config` pin above. Set as an environment variable rather than
  an equivalent `--safe-mode` argv flag, and the athenaeum#906 paragraph's own
  argument inverts here rather than repeating: that paragraph treats a CLI old
  enough to lack a flag failing loudly with `unknown option` as a *virtue* —
  fail loud rather than silently fall back to tools-enabled. For hooks, failing
  loud would mean the provider stops working *entirely* on an older CLI just to
  avoid a latency/contention problem, which is a worse trade than the one it
  fixes; an unrecognized env var is inert, so the provider degrades to
  "hooks still fire" on an old CLI instead of "does not run at all." Verified
  against CLI **2.1.267** with a credential-free positive control: hooks fire
  during session hydration, before the (auth-gated) model turn, so all three
  sentinels appear on the unsuppressed argv and none with the env var set —
  confirmed both under an isolated `CLAUDE_CONFIG_DIR` and an operator-shaped
  `$HOME/.claude/settings.json`. Regression-pinned by
  `tests/test_provider.py::TestHermeticSpawnSuppressesOperatorHooks`, which
  spawns the real binary rather than asserting an argv/env token in isolation —
  it pins that a spawn inherits *nothing* from the operator's Claude Code
  config, the property none of the three prior leaks (athenaeum#906,
  athenaeum#775, athenaeum#377) asserted, so the next config surface Claude
  Code adds fails this test on its own instead of being found on an operator
  host by `ps` a hundred minutes into a run.
- **L5 — response logging is redacted.** The one response-logging site that
  embedded raw model output in an error (`provider._parse_envelope`) now runs it
  through `redact_outbound_text` first, matching the sibling site in `tiers.py`.

- **L6 — outbound PII redaction on egress: intended posture is NO chokepoint,
  by design (option S).** `outbound_pii.redact_outbound_text` exists and is
  wired to *log-line* redaction (L5 above, and `tiers.py`), but **no call site
  redacts prompt CONTENT on the way to a model, and that is intentional.**
  Athenaeum is a single-user *personal memory* tool whose entire job is to
  remember personal things and reason over them with a model; a blanket egress
  redactor on `build_llm_client` would corrupt the very content the tool exists
  to process. So the deliberate posture is: **the outbound path is not a PII
  boundary.** The genuinely hard half — egress *refusal* (an agent declining to
  reveal PII even when asked), and any conditional/consented redaction that is
  narrower than "redact everything" — is a policy decision that stays parked on
  **athenaeum#428** (see `outbound_pii.py` module docstring, lines 8-10), which owns the
  enforcement design if the posture ever changes. This section is the "write it
  down" half of L6: the redaction module is called by nothing on the egress path
  **on purpose**, not by oversight.

  **One exception since athenaeum#3375:** an external *decision provider*
  (`llm.decision_providers.<knob>`) is an off-machine endpoint chosen by the
  operator, so its payload is redacted by default (`redact_outbound: true`); an
  explicit `false` is the only opt-out. The text-model path above is unchanged.

### 2.3 Contact-value provenance and permitted use (athenaeum#866)

**Stored and syncable is not the same as usable for outreach.** An address
obtained from a data vendor and an address someone used to write to you are
different facts with different permissions, and before this they were stored
identically. The distinction is *not* "is this private" — both are, and both
carry `pii: true`. It is **"may this be used to initiate contact"**.

Each contact value therefore carries its own provenance (which system asserted
it, and when) and a usage classification, at the level of the **individual
value** rather than the record — a person's record commonly lists one address
of each kind, so a record-level marker cannot express it:

| `usage_class` | Meaning | Address-book population | Outreach |
|---|---|---|---|
| `observed` | Seen in prior communication with this person | permitted | **permitted** |
| `provider` | Supplied by a data vendor | permitted | **not permitted** |
| `unclassified` | Written before the marker existed — provenance unknown | permitted | **not permitted** |

Two rules make this hold up:

- **No downgrade.** A `provider` assertion of an address already recorded
  `observed` is refused — evidence of use outranks purchase. The observed
  provenance is preserved along with the class, because it is precisely what
  justifies the surviving permission. The upgrade direction (`provider` →
  `observed`, on real communication) is allowed.
- **Unclassified is never silently usable.** A legacy value is reported *as*
  `unclassified` — a positive statement that the provenance is unknown — and is
  not outreach-eligible. Absence of a marker never reads as permission.

**The marker is the authority, and it lives in the store** (`athenaeum.pii`),
not in each consumer: there will be more than one consumer, and a rule
reimplemented per consumer is a rule that eventually is not implemented. The
read interface returns every value with its classification attached, and
accepts a `usage_classes` filter so a caller that must not see
provider-sourced addresses cannot receive one by accident. **Every surface
carries that filter**, which is what keeps the rule from being escapable by
choosing a different entry point: `pii.read_entity` / `read_entities`; the
`read_entity` MCP tool (takes `usage_classes`); `recall`'s `include_sensitive` join
(which threads `usage_classes` to the same assembly); and, on the shell,
`athenaeum entity --usage-class` and `athenaeum recall --include-sensitive
--usage-class`. (The person-shaped `pii.read_person` / `read_people`, the
`read_person` MCP tool, and the removed `query person --usage-class` CLI command carried
the identical filter before their removal in athenaeum#888.) A generic tool
that had dropped the filter
would not have been a smaller version of the same tool — it would have been a
way around this section. `pii.is_outreach_eligible` is the
single predicate a consumer calls. A consumer-side check is still wanted as
defense in depth — it is never the mechanism.

Deliberately **not** answered here: *who* may request which class
(authorization, deferred with athenaeum#864's same question), and whether an
address is still deliverable — that is `is_bounced_identifier`, a separate
question with a separate predicate. A caller about to send needs both.

### 2.4 Erasure classification and taint rules (athenaeum#985)

`athenaeum.erasure` (split (c) of athenaeum#718's re-scope, athenaeum#911
design lock §8) is the classification and taint-propagation layer that
decides *which* content is erasure-class and *what may be written about it*
— independent of where the bytes ultimately land (that is athenaeum#984's
off-corpus storage mechanics, a separate slice this one does not depend on
or wire into). Two pieces of that layer are recorded here rather than only
in code, per athenaeum#985's own acceptance criteria.

#### Erasure egress disclosure

**Erasure is a single-store delete of every copy the system controls** —
the corpus, any off-corpus surface, and the HMAC-keyed hash pointers
`athenaeum.erasure.erasure_content_hash` writes — **plus enumerable-but-
unreachable copies in session transcripts and downstream agent outputs.**

Recall into a session is an egress event. Once erasure-class content has
been pushed into a session (a human's chat transcript, an agent's own
working memory, a log a downstream tool wrote from that session's output),
athenaeum's erasure cascade has no reach into it — those copies are outside
every store this library controls. This is stated here as a **disclosed
gap, not a silent one**: `athenaeum.erasure.EGRESS_DISCLOSURE` carries this
exact guarantee into every redaction-ledger record's `to_dict()` output
(`athenaeum.erasure.RedactionLedgerRecord`), so an operator reading the
ledger after an erasure sees the disclosure attached to the action, not just
in this document.

**None of this is reachable from a CLI command or an MCP tool today.** The
guarantee above describes what the primitives in `athenaeum.erasure` are
designed to carry once an erase operation exists; no such operation can be
invoked by a user yet. Full, user-facing erasure will be designed
separately.

This does not weaken the erasure guarantee for what the system DOES
control — it says precisely what "erasure" does and does not reach, the
same posture §2.2's L6 note takes for the outbound-LLM path ("the outbound
path is not a PII boundary... this section is the 'write it down' half").
Closing the session-log gap itself is a separate, parked question (egress
*refusal*, athenaeum#428) — this module documents the gap honestly; it does
not close it.

#### Erasure remediation: misclassified in-git content

`athenaeum.erasure`'s taint rules (derivation, re-ingestion, push-is-egress)
and its conservative default (an unknown-jurisdiction data subject is always
erasure-class) exist to keep erasure-class content off the git-versioned
corpus in the first place. When they fail — a claim is misclassified and
lands in git anyway — git's own durability, the exact property that makes
ordinary content recoverable, is what makes an in-git "erasure" a lie: a
`git rm` alone leaves the content in history on every clone until a rewrite
is force-pushed everywhere (`docs/extending/whole-store-adapter-design.md` §4.5).

The named remediation, **last resort, not a routine tool**:

1. **Identify every commit that ever introduced the misclassified content**
   (`git log -p --all --full-history -- <path>`, or a full-history grep if the content
   moved paths). A single `git rm` commit does NOT remove it from history —
   this step is what a naive remediation misses.
2. **Rewrite history** with a purpose-built tool (`git filter-repo`
   recommended over the deprecated `git filter-branch`; BFG Repo-Cleaner is
   an alternative) to strip the content from every commit that carries it.
3. **Force-push the rewritten history to every remote.**
4. **Blast radius — stated, not glossed over:**
   - **Every machine with a clone must re-clone.** A rewritten history is a
     different set of commit SHAs; a machine that pulls/merges against its
     old clone resurrects the stripped content on the next sync. There is
     no incremental-update path — this is the cost of a git-durability
     erasure remediation, and it is the reason the ordinary case is
     "classify correctly before it enters git," not "rewrite history after."
   - **Ledger re-anchor.** Every durable record that names a commit SHA as a
     recovery/provenance pointer into the rewritten range — the decay-sweep
     ledger's `recovering_commit`
     (`athenaeum.decay_sweep.SweepLedgerRecord.recovering_commit`), the
     merge-provenance ledger, any other SHA-keyed record — points at a SHA
     that no longer exists post-rewrite. Those records must be re-anchored
     to the corresponding SHA in the new history (`git filter-repo` and BFG
     both emit an old-SHA-to-new-SHA mapping for exactly this purpose); an
     un-reconciled ledger entry is a dangling pointer, not a security
     defect, but it will read as one to a future auditor unless it is fixed
     in the same remediation pass.
   - **Any external reference to a stripped commit SHA** (an issue comment,
     a CI run's logged SHA, a teammate's local branch) goes stale the same
     way a clone does.
5. **Redaction-ledger entry, written as part of the remediation, not
   after.** `athenaeum.erasure.build_history_rewrite_remediation_record`
   builds the entry (reason code `history-rewrite-remediation`,
   `action_taken: refuse-write`) — this function BUILDS the record; it does
   not perform the rewrite itself. The record carries the same "that-and-
   why, never what" guarantee every redaction-ledger entry carries (§2.4's
   sibling AC8): which opaque subject reference, which data/memory class,
   the HMAC-keyed content hash for correlation — never the content that was
   misclassified.

This protocol is **documented, not implemented** — athenaeum#985 ships the
classification/taint machinery and the ledger-entry builder; it does not
ship a history-rewrite command, and it never runs against live data (see
that issue's "Out of scope").

### 2.5 Off-corpus erasure boundary (athenaeum#984)

**The boundary this section documents is physical, not merely policy.** The
wiki store is a git repository with history, clones, and remotes — a delete
committed there survives in history on every clone until a rewrite is
force-pushed everywhere, so it is not an erasure. `athenaeum.off_corpus`
(split (b) of the athenaeum#718 re-scope, `docs/extending/whole-store-adapter-design.md`
§8) gives erasure-class content a genuinely separate, non-git-tracked store:
a delete there (`athenaeum.off_corpus.erase_off_corpus_record`) is a real
`os.unlink`-level removal, with no git history for it to survive in.

**Reached by `athenaeum retire` (athenaeum#3151).** `athenaeum retire
--uids <uid> --apply` resolves a uid to whichever store holds it and, for an
off-corpus record, calls `erase_off_corpus_record`: the content and both index
shards go in one call, with no provenance snapshot, because copying the record
into git history would undo the erasure. The dry run and the apply output both
say an off-corpus retirement cannot be recovered. The reason is appended to
`_retirements.jsonl` in the off-corpus store itself (uid, path and reason, no
content). The command only retires what the caller can access: a uid on a
store whose `_store/access.yaml` does not grant the owner `read` reads as
unknown, and one without `compile` (or on a `read_only` surface, or under an
invalid declaration) is refused by name, refusing the whole run.

What retirement covers, by store:

- **Wiki pages** — archived, not erased: the page is first copied to the
  shared undo area (section 2.9), then removed; on a git store that is a
  provenance snapshot commit, then `git rm`. Recovery is within the undo
  window (`librarian.undo_window_days`), or through the storage medium after
  it; on a git store the content stays in git history.
- **Contact records** on the excluded contacts surface, named with
  `contact:<uid>` — archived the same way (undo copy, then snapshot commit and
  `git rm`; refused on a store without git), then
  dropped from the persisted contact-record index (athenaeum#2182). Like a
  page, the record is recoverable within the undo window and from git history
  after it; retirement is for stale records, not for erasure.
- **Contact records of a retired page** — kept (athenaeum#2217). Each is renamed to
  `<name>.md.retired` in the same private folder, where nothing reads it any more. A merge and
  `repair --contact-records` do the same. Such a file has no end date. `contact:<uid>` with
  `--force-retire` archives it like a live record.

`retire` names the contact files of the person that stay, in the dry run and after `--apply`: the
`.retired` ones, the record of somebody else that took their values over in a merge, and the undo
copies with their end (athenaeum#4570). It looks into every private folder that a storage rule
sends contact details to. When such a folder is not there although something says that it should be, or is an empty
one although the merge ledger says that contact records of the person were folded, what stays is not
known: the page is refused, and `--force-retire` retires it without settling the records. What says
so is a place outside the store that the settings name, the merge ledger, the git history, the
contact index or undo copies in the cache, or a pointer on the page. A git history that is cut off
(a shallow clone) counts too, since it cannot tell. A folder with no record in it is treated like one
that is not there, because a disk that is not mounted often leaves an empty folder. Without any such
sign `retire` goes on, and says that records on a disk that is away would not be listed. It prints file names, which
can be made from an address, to the terminal only: no log, commit message or answer over HTTP has
them.

- **Off-corpus records** — erased (above).

**Erasure of the key itself is out of scope.** `athenaeum.erasure.purge_erasure_key`
is still not reachable from the CLI or the MCP tool surface; an
operator-invokable purge will be designed separately.

- **Enforced at configuration time, not merely documented.**
  `athenaeum.off_corpus.off_corpus_root` refuses (`OffCorpusConfigError`,
  fail-closed) to resolve an `off_corpus.adapter` whose `surface_root` lands
  inside `knowledge_root` at all — not just outside `wiki/`, which is all the
  existing `excluded` storage-adapter surface (§2's "off-corpus excluded
  surfaces") guarantees. A misconfigured off-corpus surface cannot silently
  become git-tracked and defeat the erasure guarantee; it fails to resolve at
  all.
- **`capabilities.purgeable`/`capabilities.versioned` are real, not just
  declared.** The `Store` this module builds is constructed with the
  off-corpus root itself as its `FilesystemStore` `knowledge_root` argument
  (see `athenaeum.store.FilesystemStore`'s `versioned` capability: whether
  `knowledge_root/.git` exists) — so `versioned` reads `False` for the
  physically-correct reason (no `.git` there), not because the flag was
  hand-set.
- **Single-store, single-operation erasure (reached by `athenaeum
  retire`).** `erase_off_corpus_record` deletes the content key and
  incrementally rebuilds BOTH off-corpus index shards (FTS5 + vector) in the
  same call, so a caller cannot observe an intermediate state where the
  content is gone but a stale index shard still serves it through `recall`.
  `athenaeum retire` is its one CLI caller; no MCP tool calls it.
- **Federation does not widen the audience gate.** An off-corpus hit
  federated into `recall` (see
  [`docs/design/recall-architecture.md`](recall-architecture.md#off-corpus-federation-athenaeum984))
  passes through the SAME Layer C `is_page_authorized`/`recallable` checks
  every other hit does — no off-corpus-specific carve-out exists in that
  code path. An operator controls whether off-corpus content is recallable
  AT ALL, independent of `off_corpus.enabled`, by the SAME
  `storage.adapters.<name>.corpus_policy.recallable` flag §2 already
  documents for the `excluded` surface.
- **The ledger boundary is symmetric.** `athenaeum.verdicts.record_pair_decision`
  routes a verdict pair with an erasure-class side (`refuse_if_erasure_class`
  — the same `pii:`-flag signal athenaeum#712 already gated a refusal on;
  real HMAC-keyed erasure classification is athenaeum#985's separate scope,
  not this module's) to the off-corpus ledger shard instead of the in-git
  ledger, INCLUDING a cross-boundary pair where only one side is
  erasure-class — the whole pair routes off-git, never a partial write. See
  [`docs/reference/configuration.md`](../reference/configuration.md#resolve_off_corpus_enabled).
- **Off by default.** With `off_corpus.enabled` unset, none of this code
  runs — no off-corpus index, no federation, and `record_pair_decision`
  keeps its pre-athenaeum#984 behavior of refusing (not writing anywhere) an
  erasure-class pair.

### 2.6 Encryption at rest (athenaeum#3076)

Nothing athenaeum writes is encrypted. The store is plain markdown, and the
keyword and vector indexes sit in plain files in the cache directory. The
contact-data module is corpus hygiene, not encryption. Encryption at rest is
not built (athenaeum#2627); this subsection records what protects each surface
today and what encrypting it would add.

**Confidentiality on a librarian's machine rests on full-disk encryption (FDE)
plus host access control.** A machine where the librarian runs must hold any key
needed to compile and to answer recall, so application-level encryption there
adds little that FDE does not already give.

| Surface | What already protects it | What it does not protect against | What app-level encryption would add |
|---|---|---|---|
| **Local disk, FDE on** | A lost or stolen powered-off machine, a disposed drive | Malware or another process running as the same OS user, a logged-in or unlocked machine, root | Almost nothing: the librarian holds the key, so anything that reads files as that user can usually read the key or process memory too |
| **Local disk, FDE off** | Only OS file permissions on a running system | A stolen or imaged disk, a shared machine | Real protection against disk theft, but only if the key is not stored beside the data. Turning on FDE gives the same result at no engineering cost |
| **Local index and caches** (the cache directory: keyword database, vector store, contact and entity caches, ledgers, off-corpus shards, the erasure key) | The same as the disk it sits on | Backups: if the backup tool includes the cache directory and the backup volume is not encrypted, the backup holds a plaintext index | Little: encrypting the index alone leaves every other cache file in clear. The fix is an encrypted backup target, or leaving the cache directory out of backups (all of it except the erasure key can be rebuilt) |
| **Hosted git remote** | Outsiders, through private repositories and access control; the provider's own disk encryption | The provider and its staff, anyone granted read (including members who later leave), forks, CI runners that check out the repository, a leaked clone or token, legal requests to the provider | Substantial: the host and every clone hold only ciphertext. This is the one surface where encryption buys something FDE cannot |
| **Cloud-synced folder** (a store or cache directory inside a consumer sync client) | Provider-side encryption and account access control | The same as a hosted git remote, plus silent sync of the cache directory and its key files | The same as a hosted git remote when the store is what gets synced. Better advice: keep the cache directory out of synced folders |
| **Remote HTTPS server mode** (`athenaeum serve --transport http`) | TLS on the wire; volume encryption on the server's disk | The server holds both the plaintext and any key at run time | Protection only against theft of the server's disk or backups, which volume encryption already covers |
| **Model provider** (compile prompts; recall results injected into agent prompts) | Whatever the provider's contract says | Every option sends plaintext to the model | Nothing |

What follows from the table:

- **Embeddings count as plaintext.** They are partly invertible to the text they
  were made from, so a vector index is as sensitive as the pages it indexes.
- **The cache directory belongs outside synced folders**, and only on encrypted
  backups (or out of backups). It holds the index, the ledgers and the erasure
  key.
- **No at-rest option reduces what the model provider sees.** Compile prompts
  and recalled text reach the provider as plaintext whatever is encrypted on
  disk or in git.
- **The per-turn recall hook sends the previous turn to the topic extractor
  model** (athenaeum#3105). To pick pages for a follow-up message, the
  `athenaeum-claude-hook` extractor call carries, per turn, the new message
  plus the previous user message and the end of the assistant's last reply,
  each capped at 1,500 characters. The previous turn is read from the session
  transcript at the `transcript_path` Claude Code passes in the hook payload;
  when that transcript is missing or unreadable, only the new message is sent.
  This is on by default. Set `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0` in the
  hook's environment or its cache `config.env` to turn it off, which sends the
  new message alone. The hook does not read `athenaeum.yaml` for this switch.
- **Content in a running librarian or MCP process, anything a member already
  read or copied, file paths, and commit metadata** are outside what any
  at-rest option protects.

One property is kept so a filter-based scheme (a git clean/smudge filter, such
as one that encrypts committed blobs) can be adopted later without silently
breaking multi-writer sync: every store read of a file at a past revision goes
through the repository's smudge filters, so `sync.mode: integrate` merges the
plaintext a checkout would write and not the committed bytes.

**That property means sync runs filter commands (athenaeum#3128).** A git clean or
smudge filter is an arbitrary command. Store reads of a file as a commit holds it
(`read_file_at_revision`, `read_files_at_revision`, and `read_blob` when given a path)
run `git cat-file --filters`. That covers the `sync.mode: integrate` merge, the
push-time filing checks and the `raw_values_in_history` row of `athenaeum doctor`, which
reads committed raw files when a routing or discard rule is configured. Where the
knowledge folder has no `.git` of its own and the row reads a parent repository, it runs
no filter of that repository: a file with a `filter` attribute is reported as not read.
`athenaeum doctor` also starts git with no file system monitor, hook or signature
program, no lazy fetch and no transport, so it contacts no remote; an object a partial
clone lacks is reported as not read.
Integrate-mode writes of a
merged file (`build_merged_tree`) run `git hash-object --path`. Both execute whatever
filter driver the store's attributes select for that path. The command runs
as the librarian's user, with its environment, during the sync step that
runs before compile (`athenaeum run`), or when `athenaeum doctor` runs. There it
is the user who started it, with that user's environment. Nobody has to check anything out for it
to happen. With no filter configured these calls behave like plain
`git cat-file blob` and `git hash-object`, and nothing extra runs.

What this means for a store cloned from someone else:

- **A clone does not bring filter commands with it.** Git reads a driver's
  command only from git config: the store's own `.git/config`, your global
  config, the system config. A committed `.gitattributes` can only *name* a
  driver, and `git clone` does not copy the remote's `.git/config`.
- **A named driver you already define will run on their content.** If the
  store's `.gitattributes` names a driver that your global or system config
  defines (for example a decryption filter you set up for your own stores),
  sync runs that command over every file the attribute matches, and
  `athenaeum doctor` over every raw file it matches.
- **A copied store is different from a cloned one.** A store set up by
  copying someone's whole directory, `.git/config` included, carries their
  filter commands, and sync and `athenaeum doctor` will run them.
- **Check before the first sync or `athenaeum doctor`** of a store you did not create:
  `git config --show-origin --get-regexp '^filter\.'` lists every driver
  command git would use there, and `git check-attr filter -- <path>` (or the
  store's `.gitattributes`) shows which paths select one. These are the same
  filters a `git checkout` or `git pull` of that store would run, so trusting
  the store for sync is the same decision as trusting it for checkout.

### 2.7 Identity providers (athenaeum#3171)

> **Superseded by [docs/design/access.md](access.md) (planned):** providers become plug-ins selected by `access.identity.provider`, return an identity key together with an identity proof level, and the `local` provider returns the installation identity when one exists. The startup rule below (a network server uses `oidc`, anything else `local`) and the "no group claim" and "group membership from a directory out of scope" statements are replaced by the configured provider and directory. This section describes shipped behaviour today.

An access check needs the caller as a principal: an identity key, the tuple
`models.asserter_identity_key` derives from an `asserter` block, which is what
`access.can` takes. An `IdentityProvider` turns the context of a request into
that key. It has one method, `principal(context)`, and returns the key or
`None` when the request carries no identity. `IdentityContext` carries the
claims of a verified token (or `None`) and the resolved configuration.

Two providers are built in:

- **`local`** returns the install's owner, the key of `owner.asserter`, or
  `None` when no owner is configured.
- **`oidc`** returns the principal of a bearer token the network server has
  already verified. It reads `iss` and `sub` and builds `(iss, sub)`; when the
  token carries both the Microsoft Entra tenant (`tid`) and object (`oid`)
  identifiers it builds the tenant-scoped `(iss, "entra", tid, oid)` key, since
  an Entra `sub` is pairwise per app. The mapping is `serve_auth.verified_asserter`
  feeding `asserter_identity_key`, so a token and an `asserter` block for the
  same person give equal keys.

`oidc` reads the verified identity and nothing else. No role, group, audience
or scope claim is consulted, so a token claiming extra ones yields the same
principal. A token that failed verification never reaches a provider: the
provider is asked only about the access token the verifier returned.

No provider stores a credential, issues a token or calls an identity
provider's management interface. The server stays a resource server only.

**Registration.** `register_identity_provider(name, provider)` adds another
provider; a built-in name (`local`, `oidc`) cannot be shadowed and raises
`ValueError`. `get_identity_provider(name)` looks one up.

**Choice at startup.** A stdio server and the command line use `local`; a
network server configured as an OAuth resource server (`serve.auth.*`) uses
`oidc`. The choice is made once when the server is created and is not a tool
parameter, so a caller cannot choose who it is. The created server exposes
`current_principal()` for the request being served. Providers for other
protocols and group membership from a directory are out of scope.

### 2.8 A read grant on the vault for a sensitive read (athenaeum#3176)

> **Demoted by [docs/design/access.md](access.md) (planned):** the vault read gate becomes one grant evaluated by the single decider, and the `serve.sensitive_reads` ceiling and the built-in contact-details read policy are replaced by an explicit `contact_details:` choice in the policy. The built-in contact-details read policy is already gone (athenaeum#3304): a deployment that can admit more than one principal must make that choice to start. The rest of the behaviour below is what ships today.

The process ceiling (`serve.sensitive_reads`) is all-or-nothing: a served
process returns sensitive values to every allowlisted caller or to none. On a
server reached over the network (a resource server, `serve.auth.*`) a sensitive
read now also asks the principal of the request, per vault.

- **Order.** The ceiling applies first. With it off, no caller receives a value
  and no grant is asked. With it on, a caller receives the values held in a
  vault only when `access.can(principal, vault, "read")` is true for the
  vault the value lives in. The check is made per vault, before the vault's
  index is built or any record opened for values, so a caller with read on one
  vault and not another receives the first vault's values only.
- **Refusal.** A refused vault is the read that never asked for values:
  `read_entity` returns the same payload as with the ceiling off (the same
  markers and the same `sensitive_reads_withheld` key) and `recall` renders no
  block for the hit and appends the same withheld notice. The two are equal, so
  a caller cannot tell a missing grant from the ceiling. A request with no
  principal holds nothing and receives markers. The caller's principal is read
  from the verified request (section 2.7) and is not a tool parameter.
- **Where it runs.** At the places a vault's values are read for a caller: the
  excluded-field join of `recall`, the handle-shaped reverse lookup of
  `recall`, the excluded read and vault-page read of `read_entity`, the
  routed-value pointers `read_entity` resolves in a page body, and the
  vault-held value of a field-correction question that
  `list_pending_decisions(include_sensitive=True)` resolves (athenaeum#3220).
  For that tool the owner condition sits between the ceiling and the grant: a
  restricted caller never receives the value and no grant is asked. A refused
  vault shows the same redaction marker as a listing without
  `include_sensitive`, and the item is still listed. The check is made only
  for the items on the returned page.
- **Audit.** The grant is one decision of the storage facade's authorizer, and
  the facade writes the one audit row (`access_audit` in the cache directory):
  the principal, the operation, the vault and the outcome (`granted` or
  `denied`), written before the read proceeds. It carries no value and no field
  name. If the ledger cannot be written the read fails. The server's own audit
  log (`serve.audit_log`) records the tool call and no longer carries a
  separate vault row.
- **Unchanged.** A local stdio server and the command line have no resource
  server and no grant check: the sensitive-read flag alone decides.

**Where this is a boundary.** For a caller with no file access to the host: a
client of the served process can only reach a vault's values through the
process, and the process refuses them without a grant.

**Where it is not.** Any process running as the account that holds the vault
can read the vault's files directly, so it is not a boundary against that
account (the encryption at rest of section 2.6 is the measure for the stolen
disk or backup, not for the running account). A refused read still reports a
field as withheld with how many values are on file, as the ceiling does, so it
opens the record to count them. Per-caller page audiences and write grants
through the server are out of scope: `caller_audience`, the scopes and the
owner-only tools cover those.

### 2.9 The undo area: content kept for the undo window (athenaeum#3582)

Policy: [`undo-window.md`](undo-window.md). Backup and long-term undo are the
storage medium's job. Athenaeum keeps one short rolling undo, and that undo is a
retained copy of content, so it belongs in this posture.

**What it holds.** Every operation that removes or replaces content copies it into
the shared undo area first, on every storage medium: a retired or dropped raw file
(including one held out of commits by the raw-screening hold, and values a storage
route discards from compiled output), a page before a recompile rewrites it, a
decay-swept page, and a folded page's body. A fold leaves only the `folded_into`
redirect stub in the tree, and archived merge blocks keep no draft body.

**Where and for how long.** The area is the `undo/` directory under the cache
directory, never inside a store: it is not staged, committed or synced with the
knowledge directory. Entries are `0600` files in a `0700` directory. Each entry
is purged once it is older than the one window setting,
`librarian.undo_window_days` (environment `ATHENAEUM_UNDO_WINDOW_DAYS`, default 7
days), at the end of every real `athenaeum run`.

**What this means for recovery and erasure.** Every recovery statement in the docs
reads the same way: within the undo window, from the undo area; after it, through
the storage medium (git history, or a sync service's version history). A plain
directory has no history, so after the window removed content is gone. Contact records are the
exception: those of a retired page, a merge or a repair are not removed but renamed to `.retired`,
and stay with no end date (section 2.5). The undo
area is not an erasure path: an off-corpus erasure (section 2.5) takes no undo
copy, and erasure hashes, the redaction ledger and the screening ledgers are
metadata outside the window. A raw file that is retired rather than erased does
get an undo copy, whatever it contains. To make removed content
unrecoverable before the window ends, shorten `librarian.undo_window_days` and
run, or delete the entries from the cache directory.

## 3. Dependency-upgrade policy

This repo follows the Kromatic maintenance-posture playbook, with one critical adaptation: **the package's own upper-bound caps in `pyproject.toml` define what Dependabot can propose at all.** Auto-merge eligibility is layered on top of those caps.

### 3.1 Patch and minor bumps (Dependabot)

Auto-merge is wired in `.github/workflows/dependabot-auto-merge.yml`. The policy:

- **All patch updates** (`x.y.Z`) auto-merge when CI is green (matrix across Python 3.11/3.12/3.13).
- **Minor updates** (`x.Y.z`) auto-merge **except** when the PR touches a hold-list package:
  - `anthropic` — pre-1.0, breaking changes ship freely per pyproject.toml comment.
  - `fastmcp` — pre-1.0, MCP protocol may shift.
  - `chromadb` — minor bumps have migrated SQLite schemas (data loss on downgrade).
- **Major updates** never auto-merge — and most would exceed the pyproject.toml upper bounds anyway, so Dependabot can't propose them within current caps.

#### 3.1.1 Why an exact-pinned tool bump can't desync `requirements-ci.txt` (athenaeum#2324)

`pyproject.toml` exact-pins a couple of dev/type-check tools with `==`
(`ruff` today) so lint/type results are deterministic run-to-run.
`requirements-ci.txt` (see its own header) is a separate, full freeze of the
transitive dependency tree, applied to CI installs as a **constraints**
file. Twice — athenaeum#1922 (hand-fixed in athenaeum#1929) and
athenaeum#2284 — a Dependabot PR bumped the `pyproject.toml` pin without
touching the lock's own stale copy of the same pin, so the two `==`
constraints contradicted each other and every install step in CI died with
`ResolutionImpossible` before a single test ran. Worse, the check that
actually reported this (`CI Required`) never named the real cause — it just
saw a downstream `Coverage` job skipped because `test` never got past
install.

Three designs were weighed to close this:

- **(A) Single source of truth — chosen.** A direct dependency
  `pyproject.toml` already exact-pins has nothing to gain from a duplicate
  entry in `requirements-ci.txt`; the duplicate is the defect, not the fix.
  `requirements-ci.txt` no longer carries a `ruff` line at all — see its
  header. A `ruff` bump then cannot desync *by construction*: there is
  nothing left to fall out of step with, which satisfies both "a bump either
  gets the lock updated automatically, or never ships out of step" and "a
  later rebase/recreate of that PR does not reintroduce the mismatch" for
  free, with no new runtime mechanism to keep working. `scripts/
  check_exact_pin_parity.py`, wired into `.github/workflows/ci.yml`'s
  `pin-parity` job (runs before `test`/`types`/`clean-venv` even start
  installing, since it is pure stdlib with no install step of its own),
  fails the build by name if a duplicate pin is ever reintroduced and goes
  stale — the counter-example this issue asked for.
- **(B) Auto-update the lock on Dependabot PRs — rejected as the primary
  mechanism, though empirically viable here.** `dependabot-auto-merge.yml`'s
  `pull_request`-triggered runs for this repo DO get a writable
  `GITHUB_TOKEN` (`actions/permissions` reports
  `default_workflow_permissions: write`; concretely, that workflow's "Enable
  auto-merge" step actually called `gh pr merge --auto` and succeeded on
  athenaeum#2284 itself, which later merged) — so a design that pushed a
  regenerated lock back onto the PR branch was not ruled out by a read-only
  token the way it would be on a repo without that opt-in. It was rejected
  anyway: regenerating the **whole** transitive closure on every single-
  package bump reintroduces exactly the drift this lock exists to prevent
  (an unrelated transitive package could shift versions on a PR that only
  touched `ruff`), and this repo's own precedent (athenaeum#1929's PR
  description) already rejected full regeneration in favor of a targeted,
  single-line edit for this same reason. A bot that pushes commits back onto
  Dependabot's branch is also one more moving part needing its own
  re-run-on-`synchronize` handling to survive AC2 (rebase/recreate) — (A)
  needs none of that.
- **(C) A fail-fast named check only — insufficient alone.** Reporting the
  mismatch by name early is necessary (it is what actually diagnoses the
  failure line in athenaeum#1922/#2284) but not sufficient by itself: a
  check that only reports does not stop the mismatch from being mergeable
  in the first place, or from recurring on every future bump. (C) is kept as
  part of (A) — `pin-parity` — rather than treated as a standalone fix.

Locking `mypy` is out of scope here (it is currently unpinned by
`requirements-ci.txt` and stays that way); the rule above generalizes to it
automatically if that ever changes — `scripts/check_exact_pin_parity.py`
scans every exact `==` pin anywhere in `pyproject.toml`, not just `ruff`.

#### 3.1.2 Jobs that can sign in install by hash (athenaeum#4404)

`requirements-ci.txt` fixes versions, not files, and pip accepts no hashes in a
constraints file used with an editable install. The jobs that read a secret or
may request an identity token therefore install from `requirements-evals.txt` or
`requirements-release.txt`, with `--require-hashes` and `--only-binary :all:`
(building a source archive would download that build's requirements unchecked),
and build athenaeum with the locked backend. The other jobs hold nothing worth
stealing and keep the constraints file for their editable installs. Tools that
two of them add on top are locked by hash as well (athenaeum#4512): uv in
`requirements-uv.txt`, twine and pyroma in `requirements-checkers.txt`.

These files repeat versions from `requirements-ci.txt`, the kind of duplicate
§3.1.1 warns about. It is acceptable here because all are
`requirements*.txt` files in the root directory: Dependabot edits every such
file that lists the package it is bumping, and refreshes the hashes. The stale
copies in athenaeum#1922 and athenaeum#2284 were in a `.lock` file, which it does
not read. `tests/test_hashed_requirements_parity.py` fails if the copies ever
differ. A bump that brings in a package no file lists fails the required
`locked-install` or `locked-release-build` job, and needs a new pin by hand. How to rebuild the files:
[CONTRIBUTING.md](../../CONTRIBUTING.md#hash-locked-installs).

### 3.2 Major version bumps + cap bumps

A "major bump" here is sometimes Dependabot proposing to raise the upper-bound cap in `pyproject.toml` (rather than the dep itself). Disposition:

- **Anthropic 1.0** when it ships → schedule a focused PR. Audit breaking changes. Bump the cap and run the full test matrix.
- **Pydantic 3.0** → same.
- **Chromadb 2.0** → review SQLite migration path; consumers' existing databases must keep working.
- **Fastmcp 4.0** was the trigger named here and it has now been taken: the range is `fastmcp>=4.1.0,<5.0`, its cap raised from `<4.0` when the bridge was ported to the `mcp` 2.x API. So a `4.x` release needs no cap-bump PR — it resolves inside the existing range and takes the ordinary minor-bump path in §3.1 (still hold-listed there, so still a human eye). **Fastmcp 5.0** is the next cap-bump trigger — audit MCP protocol changes when it ships.
- **Mcp 3.0** is a cap-bump trigger in its own right, and a sharper one than the others here, because the cap is paired with a floor: `mcp>=2.2.0,<3.0` covers the registration surface `cli_tool_bridge.py` codes against directly, and `mcp` removed the pre-2.0 `@server.list_tools()`/`@server.call_tool()` decorators in exactly one major step. A 3.0 needs the bridge's handler registration audited against whatever surface it exposes, plus `tests/test_cli_tool_bridge_mcp_api_guard.py` updated to assert it — not just the cap moved.

For all of these, the worktree-internal version cap shift is the actual change; the dependency bump is a consequence.

A major bump that arrives outside the four named triggers above (one Dependabot opens that this repo does not schedule a focused PR for) gets closed rather than merged. The only sanctioned close path is `scripts/preserve-then-close-pr.sh`, shipped in `Kromatic-Innovation/code-workspace-config` (see `Kromatic-Innovation/code-workspace-config#2639`). It creates `refs/heads/held/<original-branch-name>` at the PR's head SHA, re-reads the ref to verify it landed, and only then closes the PR — failing closed (leaving the PR open) if the ref cannot be verified. This matters because Dependabot deletes its own `dependabot/*` head ref within seconds of the PR closing, so without a preserved ref the code and its full-green CI evidence would be unrecoverable.

**Recovery trigger:** if a closed major bump needs revisiting, raise a fresh PR from the preserved `held/<original-branch-name>` ref. A new PR opened from that preserved SHA does re-run CI — it is not treated as already-verified.

### 3.3 Quarterly review checkpoint

Quarterly (next: 2026-08-06):

1. Confirm `anthropic` is still < 1.0 (or update strategy if 1.0 ships).
2. Confirm `chromadb` minor releases haven't introduced an SQLite migration that would break consumers downgrading.
3. **Partial gap:** no `pip-audit` (or equivalent dependency-vulnerability scan) runs anywhere in CI yet — verified against `.github/workflows/*` (no `pip-audit` reference in any workflow). The lockfile half is now closed: a CI-only `requirements-ci.txt` pins the full transitive dependency tree for reproducible CI (athenaeum#556), so a future `pip-audit -r requirements-ci.txt` step would have a concrete resolved set to scan. Wiring that scan step is still open. This line exists so the remaining gap stays visible at each quarterly review rather than being silently assumed covered.
4. Confirm action SHA pins are still up-to-date with their semver tags.
5. Re-evaluate hold list. If any pre-1.0 dep has stabilized (e.g. Anthropic 1.0), remove from hold list.
6. Re-verify the dependency-cap table in §1 against `pyproject.toml` — copy the live ranges verbatim; do not let this doc drift from the source of truth.

## 4. What CI already enforces

- **`ci.yml`** — pytest across Python 3.11/3.12/3.13. Matrix testing catches Python-version-specific dep breakage.
- **`release.yml`** — gated on tag push; trusted-publishing OIDC.
- Action SHA pinning provides supply-chain protection beyond what Dependabot offers.

## 5. Coverage snapshot

Test suite is pytest with pytest-cov. Coverage was not measured in this session due to disk constraints; should be captured at Q3 review.

The 3-Python-version test matrix is itself meaningful coverage — many dep regressions show up version-specifically.

## 6. Branch protection posture (issue athenaeum#557)

Last reviewed: 2026-08-01 (owner ruling).

Two branch-protection settings were evaluated for `develop` and `main` and **both were declined** by the repo owner on 2026-08-01, in a comment on issue athenaeum#557. Recording the decision here so a future audit does not re-file it as a gap.

### 6.1 The two declined settings

- **`enforce_admins`** — declined. Stays `false` on `develop` and `main`.
- **Required pull request review** (`required_pull_request_reviews`) — declined. No required review is configured on `develop` or `main`.

Both are deliberate owner decisions, not oversights, made in an Occam issue-graph sweep and recorded directly on the issue (not inferred by an agent).

### 6.2 Rationale

- **Force-push and branch deletion are already blocked**, redundantly, by two independent organization-level rulesets (`local-clones-branch-baseline`, `dont-delete-branches`) that apply to `develop`, `main`, and `staging`. Direct writes to `main` are further restricted by a third org ruleset, and `main` carries a required-status-check rule. None of this is visible through the classic branch-protection API, so a finding based on that API alone overstates the risk.
- **CI already runs on every path.** A direct push to `develop` triggers `ci.yml`. The gap identified was never test execution — it was the absence of a *required review* gate.
- **Required review would break the overnight self-merge conveyor.** This repo's automated feature-build lane (hestia) self-merges its own PRs into `develop` once CI is green — that is how the majority of this repo ships. A required human review on `develop` would halt that conveyor.
- **`enforce_admins` is declined alongside it for coherence.** With no required review, the only thing `enforce_admins` would gate is the maintainer's own CI check on a solo-maintained repo — it would add friction without adding a second reviewer, which is the change that would actually alter the security posture.

### 6.3 Method note for future audits

GitHub exposes branch protection through **two independent systems**. Reading `/repos/{owner}/{repo}/branches/{branch}/protection` alone is incomplete and will understate this repo's actual posture. A complete audit must also read `/repos/{owner}/{repo}/rules/branches/{branch}` (effective rules, including organization-level rulesets).

Five organization-level rulesets apply to this repo (all `source=Organization`, all `enforcement=active`):

| ruleset | refs | rules |
|---|---|---|
| `local-clones-branch-baseline` | develop, main, staging | `deletion`, `non_fast_forward` |
| `dont-delete-branches` | main, staging, develop, default branch | `deletion`, `non_fast_forward` |
| `local-clones-main-write-restriction` | main | `update` |
| `local-clones-staging-write-restriction` | staging | `update` |
| `main-ci-required` | main | `required_status_checks` |

None of these five rulesets add a pull-request review requirement — so the "no required review" half of the original finding stands even after accounting for them. What they do change is the blast radius: force-push and deletion are not actually open on `develop`/`main`/`staging`, contrary to what a classic-API-only read would suggest.

### 6.4 When to revisit

This posture assumes a **single maintainer** and an **automated overnight merge conveyor**. Reconsider required review if either changes:

- A second regular committer joins the repo (required review then adds a genuine second pair of eyes, not just ceremony).
- The overnight self-merge automation is retired or no longer merges directly to `develop`.

## 7. Pointers

- Maintenance-posture origin: the sibling project's security-posture design document.
- Auto-merge workflow: `.github/workflows/dependabot-auto-merge.yml`.
- Dependabot grouping config: `.github/dependabot.yml`.
- Distribution: PyPI (`pyproject.toml` + `hatchling`).
- Releases: `.github/workflows/release.yml` (triggered by `v*` tags).
- Supply-chain hygiene: action SHA pinning (see workflow comments).
