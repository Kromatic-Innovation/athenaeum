# Conflict Resolution — Audit and Lock (issue athenaeum#91)

**Status:** LOCK, implemented. An audit of existing behaviour pinned as of merge SHA `b0ee25c`; `tests/test_conflict_resolution.py` asserts each rule. Permalinks and line numbers below are anchored on that SHA and may have drifted from `develop`.

This document is the LOCK for athenaeum's conflict-resolution behavior as of
merge SHA `b0ee25c` on `develop` (post-Lane-E). It catalogs every code path
that resolves disagreements between two pieces of data — between raw intake
and the wiki, between two cluster members, between a canonical wiki and an
absorbed duplicate — and pins the exact rule each one applies.

The companion test suite at `tests/test_conflict_resolution.py` asserts each
documented rule. **Any future PR that changes a documented rule MUST update
this document AND the corresponding test in the same change.** Schema-tightening
PRs that surface new conflict surfaces MUST add a new section here.

The audit is read-only — no behavior changes shipped with athenaeum#91. Bug findings are
filed as separate `moscow:could` (or `moscow:should` when correctness-critical)
issues; see the PR body for the live list.

GitHub permalinks below all anchor on `b0ee25c`.

---

## 1. `librarian.py:tier0_passthrough`

- **File:** [`src/athenaeum/librarian.py` lines 304–388](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/librarian.py#L304-L388)
- **Trigger:** Runs first in `process_one()` for every raw-intake file. Promotes
  pre-structured raw markdown (already valid wiki schema with `uid` + `type` +
  `name`) verbatim to `wiki/` without invoking any LLM tier.
- **Resolution rule:** **Skip-on-conflict.** This path does NOT resolve conflicts
  at all. It enforces a strict eligibility gate and bails to `None` (caller falls
  through to Tier 1/2/3) if any of these are true:
  - frontmatter does not parse,
  - `uid`, `type`, or `name` is empty,
  - `type` is not in the schema's allowlist,
  - the uid already exists in the index (idempotent re-run guard),
  - a file with the target filename already exists on disk.
- **Provenance behavior (post-athenaeum#90):** Passes raw frontmatter through byte-for-byte.
  If the raw carries `field_sources`, it survives intact. If it does not, no
  attribution is synthesized — no Apollo call runs in this path.
- **Known edge cases:**
  - Custom-namespace fields (`relationship:`, `apollo_*`, `linkedin_url`, etc.)
    round-trip via `render_frontmatter`'s `extra="allow"` schema — the LLM tiers
    would drop them.
  - `created` is stamped only if missing; `updated` is always overwritten with
    today's date. This is the one mutation tier0 makes to incoming frontmatter.

## 2. `tiers.py:tier3_create`

- **File:** [`src/athenaeum/tiers.py` lines 305–353](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/tiers.py#L305-L353)
- **Trigger:** Tier 3 write phase — when a `ClassifiedEntity` from Tier 2 has
  `is_new=True` and Tier 1 found no existing match.
- **Resolution rule:** **No conflict possible by construction.** Tier 3 create
  runs only after Tier 1 (programmatic match) AND Tier 2 (LLM dedupe via the
  "skip these" allowlist) have agreed the entity is new. The only failure mode
  is API-level — `messages.create` exceptions propagate to the caller.
- **Provenance behavior (post-athenaeum#90):** Sets `created` and `updated` to today.
  Does not write `field_sources` — `field_sources` is an Apollo-namespace
  contract, not a schema-wide one.
- **Known edge cases:**
  - The LLM is instructed to write footnotes citing `source_ref`, but does not
    populate `field_sources`. Per-claim provenance for Tier 3 creates lives in
    the body, not the frontmatter.

## 3. `tiers.py:tier3_merge`

- **File:** [`src/athenaeum/tiers.py` lines 356–398](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/tiers.py#L356-L398)
- **Trigger:** Tier 3 write phase — when a `ClassifiedEntity` matches an
  existing wiki page (`existing_uid` set).
- **Resolution rule:** **LLM-mediated, three-class resolution** dictated by the
  `MERGE_SYSTEM` prompt:
  - **Factual contradiction** (verifiable fact): the LLM is told to "keep the
    more reliable source, note the discrepancy" — the LLM picks which side
    wins, athenaeum does not enforce a rule.
  - **Contextual difference** (opinions, preferences): "capture both with context"
    — both retained in body.
  - **Principled tension** (values, axioms): the LLM emits `ESCALATE: <description>`
    the prompt asks for no page text with it. `tier3_merge` returns
    `(body_or_None, EscalationItem(conflict_type="principled"))`.
    The reply must also carry `PAGE_QUOTE:` and `NEW_QUOTE:` lines, each found
    on its side (athenaeum#4227): a whole line or bullet, or at least 10
    characters of whole words. An `ESCALATE:` line further down the reply is
    found too, and nothing of such a reply is written. Otherwise the item is queued with
    `conflict_type="principled_unverified"`, counted as
    `unverified_escalations`, and nothing is retried. Either way the raw file
    is consumed, and the queued block carries a copy of the observation.
- **Provenance behavior (post-athenaeum#90):** Stamps `meta["updated"]` with today's date
  via `stamp_merge_provenance`, called from `tiers.py:tier3_derive_actions`
  (the LLM-call phase; see §4) immediately after a successful merge — not
  from `tier3_write`, which no production caller reaches (§4). Does not
  touch `field_sources`. Existing body is passed in plain; the merged body
  is written verbatim from the LLM.
- **Known edge cases:**
  - When the LLM returns `ESCALATE:` without page text, `body=None` is
    returned and the caller does NOT update the existing page — the escalation
    is queued, the wiki is unchanged.
  - There is no deterministic "incoming-wins" or "existing-wins" rule. Behavior
    is fully delegated to the LLM and the prompt's three-class taxonomy. **Bug
    finding filed as separate issue** — see PR body.

## 4. `tiers.py:tier3_derive_actions` + caller-owned flush (post-athenaeum#898)

- **File:** [`src/athenaeum/tiers.py:tier3_derive_actions`](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/tiers.py)
  (the LLM-call phase, writes nothing) and
  `src/athenaeum/compile_file.py:_apply_tier3_results` (the flush). The
  production caller, `compile_file.py:process_one`, calls
  `tier3_derive_actions` directly and owns the flush itself — it does
  **not** call `tiers.py:tier3_write`. `tier3_write` still exists as a thin
  wrapper (calls `tier3_derive_actions` then flushes unconditionally) but
  has no caller left in `src/` outside its own test suite; it is kept for
  back-compat, not production use.
- **Trigger:** Wraps the per-action loop for a single raw file.
- **Resolution rule:** **No write-time locking. Last-write-wins on disk.**
  All Tier 3 LLM calls run first via `tier3_derive_actions`, which
  accumulates `pending_updates` and returns them without writing; only
  after the call returns cleanly does `_apply_tier3_results` write to disk.
  This gives an all-or-nothing semantic per raw file but does NOT
  coordinate concurrent writers. Two pipelines processing different raw
  files that target the same wiki entity will race on the filesystem.
  Issue athenaeum#898 split the LLM phase out of `tier3_write` specifically so
  `process_one` can checkpoint BETWEEN "all this file's LLM calls are done"
  and "this file's writes land on disk" — on an over-budget trip
  (`RawFileOverBudgetError`, issue athenaeum#994) the caller still flushes the
  partial progress durably via `_apply_tier3_results` before re-raising,
  rather than discarding completed, billed work.
- **Provenance behavior (post-athenaeum#90):** `meta["updated"]` is set to today before
  rendering. `field_sources` is preserved if it exists on the existing page;
  it is neither added to nor pruned.
- **Known edge cases:**
  - All-or-nothing applies WITHIN one raw file. If raw file A and raw file B
    both produce `update` actions for the same wiki entity, A's full update is
    written, then B's full update overwrites — no per-field merge across raw
    files; whichever runs second wins. **Documented but not flagged as a bug**:
    this is the deliberate single-writer assumption baked into the librarian.
  - Schema validation runs on the merged frontmatter via `render_frontmatter`
    only (no `validate_wiki_meta` call here, unlike tier0).

## 5. `merge.py` — auto-memory cluster merge

`merge.py` is **NOT** a field-level wiki merger. It consolidates auto-memory
cluster JSONL into one `wiki/auto-<topic-slug>.md` per cluster. The "merge" verb
overlaps with the dedupe path's per-field merge but the surfaces are disjoint.

### 5a. `merge_cluster_row`

- **File:** [`src/athenaeum/merge.py` lines 387–527](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/merge.py#L387-L527)
- **Trigger:** Per cluster row from the canonical cluster JSONL.
- **Resolution rule (per field):**
  - `topic_slug`: derived from member filenames; collisions resolved by
    `merge_clusters_to_wiki` via cluster_id suffixing (lines 619–627).
  - `origin_scopes`: union with first-seen ordering preserved (line 477).
  - `sources`: union with `(session, turn)` dedupe key, **first occurrence
    wins** (`dedupe_sources` line 305). `(session, date)` is explicitly NOT
    used as a dedupe key.
  - `body`: concatenate-with-paragraph-dedupe — every member's body is appended
    in cluster input order, paragraphs seen verbatim earlier are dropped
    (`synthesize_body` line 333). **Exact-match string compare on whitespace-trimmed
    paragraphs**; variant phrasings are kept.
  - `cluster_centroid_score`: comes from the JSONL row, not merged.
- **Provenance behavior (post-athenaeum#90):** `sources[]` carries `origin_scope` per
  entry. The new entity-schema `field_sources` map is irrelevant here —
  auto-memory entries do not use it.
- **Known edge cases:**
  - Members that fail to resolve to a live file are dropped with a warning
    (line 419); the cluster proceeds with its surviving members.
  - When a cluster member has no `sources[]` at all, a synthetic source is
    built from `originSessionId`+`originTurn` (`_am_as_implicit_source`).

### 5b. `merge_clusters_to_wiki`

- **File:** [`src/athenaeum/merge.py` lines 557–683](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/merge.py#L557-L683)
- **Trigger:** Top-level entry point. Reads cluster JSONL, runs C4 contradiction
  detection, writes `wiki/auto-*.md`, queues escalations.
- **Resolution rule:**
  - **Slug collisions:** first wins; subsequent get a `-<cluster_id>` suffix.
  - **Contradictions detected:** does NOT block the write. The merged entry is
    still rendered with `contradictions_detected: true` + `status:
    contradiction-flagged` in frontmatter. An `EscalationItem` is queued to
    `_pending_questions.md` for human review.
- **Provenance behavior (post-athenaeum#90):** N/A — same as 5a.

## 6. `contradictions.py:detect_contradictions`

- **File:** [`src/athenaeum/contradictions.py` lines 247–304](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/contradictions.py#L247-L304)
- **Trigger:** Called by `merge_clusters_to_wiki` once per cluster (every cluster,
  including dry-run).
- **Resolution rule:** **DETECT-ONLY, NEVER AUTO-RESOLVE.** This module's
  contract is to surface contradictions for human review; it returns a
  `ContradictionResult` and the caller writes both the merged entry AND an
  escalation. The cluster's body is unchanged regardless of detector output.
- **Resolution boundary:** Three contradiction types are distinguished — `factual`
  (incompatible facts about the same thing), `prescriptive` (opposing guidance),
  and `stance` (opinion attribution — see §13; issue athenaeum#327). Tier 3's `principled`
  class is intentionally separate: it lives in the entity-wiki path, not the
  auto-memory path.
- **Provenance behavior (post-athenaeum#90):** N/A — operates over auto-memory bodies.
- **Known edge cases:**
  - Singleton clusters return `detected=False` without a network call.
  - No client (`ANTHROPIC_API_KEY` unset) returns
    `ContradictionResult(detected=False, rationale="llm-unavailable")`.
  - Any API error degrades to `detected=False` (`rationale="llm-unavailable"`).
  - Detector returning an invalid `conflict_type` literal degrades to
    `detected=False`.
  - The detector echoes member refs that are validated against the input
    cluster's known refs; basename-fallback matches are accepted; unknown
    refs are dropped silently.

## 7. `dedupe.py:_perform_merge` (and `_merge_meta`)

- **File:** [`src/athenaeum/dedupe.py` lines 365–471](https://github.com/Kromatic-Innovation/athenaeum/blob/b0ee25c/src/athenaeum/dedupe.py#L365-L471)
- **Trigger:** Called per `DuplicatePair` from `find_duplicate_persons`. Merges
  the absorbed person wiki into the canonical, then deletes the absorbed file.
- **Resolution rule (per field type — THIS IS THE LOCK):**

| Field class | Keys | Rule |
|-------------|------|------|
| List union | `emails`, `alt_emails`, `former_emails`, `phones`, `tags`, `aliases` | Canonical entries first, then absorbed entries not already seen. Order preserved within each side. |
| Coalesce (canonical wins if truthy) | Apollo namespace (`apollo_id`, `apollo_headline`, `apollo_location`, `apollo_employment_history`, `current_title`, `current_company`); LinkedIn namespace (`linkedin_url`, `linkedin_position_at_connect`, `linkedin_company_at_connect`, `linkedin_connected_on`); Google namespace (`google_contact` and the fields in `dedupe.google_contact_keys`) | If canonical is truthy, canonical wins. Else absorbed wins. **`None`/`""`/`[]`/`{}` count as falsy.** |
| Max numeric | `warm_score`, `meeting_count_24mo`, `sent_count_24mo` | Higher number wins. Non-numeric → `-inf`. `None` on one side → other wins. |
| Max date (lexicographic ISO compare) | `last_touch`, `updated`, `apollo_enriched_on` | Later date wins by string comparison. Empty/None on one side → other wins. |
| Implicit alias | `aliases` | If absorbed's `name` differs from canonical's `name`, absorbed's `name` is appended to `aliases`. |
| Job pairs | `current_title` + `current_company`; `linkedin_position_at_connect` + `linkedin_company_at_connect` | One page's title is never joined to the other page's company. A differing current job is also written as a sentence in the merged body. |
| Visibility | `access`, `audience`, `embedded` | The narrower wins. No `access` ranks between `open` and `internal`; roles are intersected; `embedded: false` stays. Unknown `access` values that differ refuse the merge. |
| Do not email | `do_not_email`, `_reason`, `_date` | A mark on either page, or on the absorbed person's contact record, marks the merged page. |
| Any other field | | Absorbed-only values carry over and lists are joined, without the owner's addresses (in prose the address alone is replaced by `[address removed]`, and the field is named as below). Otherwise the field is named in `merged_from_differing: {absorbed_uid: {page, fields}}`: a differing value, a lifecycle or provenance field, a validity or scope field, an unlisted `google_contact_*` field, and a vendor field that is not configured. The value itself is not copied, because a field is kept private by its name (the sensitive-read gate, `storage.routes`), which a copy under another key would escape. It stays in the history of the absorbed page. |
| Audit trail | `merged_from` | List append (deduped). `absorbed_uid` is added on every merge, with the absorbed page's own `merged_from`. |
| Audit trail (source) | `merged_from_sources` | Dict map `{absorbed_uid: absorbed_source}`. Canonical's wiki-level `source` always wins; absorbed's `source` is archived under this map. |
| Stamp | `updated` | Always set to today (overrides max-date result above). |
| Body | (markdown body) | If absorbed body is empty: canonical wins. If canonical body is empty: absorbed wins. If absorbed body is a substring of canonical: canonical wins. Else: canonical body + `\n\n## Merged from <absorbed_uid>\n\n` + absorbed body. The absorbed body's footnote labels get the absorbed uid as a prefix (`[^1]` becomes `[^<absorbed_uid>-1]`), so each claim keeps its own source. Links to the absorbed page point at the canonical one. |

- **`field_sources` resolution (`_merge_field_sources` lines 330–362):**
  - **The source follows the value that was kept:** canonical's when both pages say
    the same, absorbed's when only its value was kept.
  - Keys present on absorbed but not canonical are carried forward — preserves
    per-value attribution for list fields whose values originated on absorbed.
  - Any `field_sources` entry whose key is no longer present in the merged
    frontmatter is pruned (no dangling attributions).
- **Provenance behavior (post-athenaeum#90):** This is the reference implementation
  for athenaeum#90 provenance carry-forward. The `_merge_field_sources` helper is the
  contract.
- **Known edge cases:**
  - A pair is merged only when both files still hold the reported uids and still
    share the id or name that paired them, and when its rating is `HIGH` in the
    report and on the pages as they are, or a person set `approved: true` on a
    `REVIEW` pair. A pair with no word in common (`WRONG_ID`) is never merged
    (athenaeum#4427).
  - `dedupe persons --apply` stops before any write unless every page of the
    report is in the last git commit as it is now, or `--without-history` is
    given.
  - Links are repointed in one pass over the wiki after the last merge, in the
    order of the merges, so in a chain they end at the final page
    (athenaeum#4441).
  - A run stopped between a page merge and what follows it is finished by
    applying the same report again: the contact record is folded and links are
    repointed for a pair whose absorbed page some page's `merged_from` names.
  - List union uses `repr(item)` as the dedupe key for dict/list members — a
    shallow but stable identity. Two semantically-equal dicts with different
    key order would NOT dedupe.
  - Idempotence guard lives in `merge_duplicate_persons` (`already_merged`
    counter when absorbed file is gone), NOT `_perform_merge` itself.

> **Note (2026-05-09):** A previous "section 8" documented the
> `connectors/apollo.py:enrich_person` resolver and the CLI
> `enrich --persons` write path. Both were extracted from the OSS package
> in athenaeum#112 and now live in a separate private toolkit.

## 9. Disjoint temporal validity — sequential states are not conflicts (issue athenaeum#324)

- **Files:** `src/athenaeum/models.py` (`validity_windows_disjoint`),
  `src/athenaeum/merge.py` (`_all_pairs_disjoint`, `_detected_pair_disjoint`),
  `src/athenaeum/resolutions.py` (`_disjoint_validity_verdict`),
  `src/athenaeum/contradictions.py` (`_member_scope_header`).
- **Trigger:** Two claims carry `valid_from` / `valid_until` frontmatter (athenaeum#308
  slice 1) whose windows do not overlap in time — e.g. A is true through
  2026-03-31 and B is true from 2026-04-01. These are *sequential states of the
  world*, not a contradiction, but the cheap C4 detector (which strips
  frontmatter) cannot see the windows and re-flags them every compile.
- **Shared predicate:** `validity_windows_disjoint(meta_a, meta_b)` parses each
  side with the fail-open `parse_valid_from` / `parse_valid_until`. Windows are
  disjoint **iff** one side has a CLOSED upper bound ending strictly before the
  other side's lower bound: `a_until is not None and b_from is not None and
  a_until < b_from` (or the symmetric `b_until < a_from`). `valid_until` is the
  INCLUSIVE last-valid date, so the comparison is strict `<` — a window ending
  2026-04-01 and one starting 2026-04-01 SHARE that day and are NOT disjoint. A
  missing or malformed bound coerces to `None` (open) and therefore OVERLAPS by
  default (fail-open → detection proceeds).
- **Resolution rules (four surfaces, but only #3 and #4 are reachable in the
  live pipeline today — see below):**
  1. **Pre-detection short-circuit (`merge.py`) — removed, not just uncalled.**
     This described the primary cluster-detector loop pruning declared pairs
     via `_filter_declared_pairs` then skipping the Haiku call when
     `_all_pairs_disjoint(filtered)`. That loop called `detect_contradictions`,
     which `merge.py` no longer does (issue athenaeum#1256) — and
     `_all_pairs_disjoint` itself no longer exists in `merge.py`. Historical
     record only.
  2. **Post-detection guard (`merge.py`) — removed, not just uncalled.** Same
     retirement: `_detected_pair_disjoint`, which re-checked a detector's
     flagged pair and downgraded it to `disjoint-validity`, no longer exists
     in `merge.py` either, for the same reason as #1.
  3. **Resolver synthetic (`resolutions.py`) — still live.** `_disjoint_validity_verdict`
     keeps a real caller: the `athenaeum pending` re-resolve path
     (`tiers.py:reresolve_open_questions` → `resolutions.propose_resolution`)
     reconstructs a `ContradictionResult` for an already-escalated pending
     question and can still reach this check. If a flagged disjoint pair still
     reaches `propose_resolution`, `_disjoint_validity_verdict` returns
     `not_a_conflict` at `confidence=1.0` with NO Opus call — checked FIRST,
     before the declared-winner short-circuit.
  4. **Scope header (`contradictions.py`) — live only via `athenaeum measure
     shadow-parity`.** `detect_contradictions` itself only runs from that
     measurement path today (see the status note atop
     [`docs/design/contradiction-detection.md`](contradiction-detection.md)),
     but `_member_scope_header` renders a
     single TRUSTED `scope:` line per member (`valid: <from> → <until> · source:
     <source_type> · updated: <date>`, each segment omitted at its default)
     OUTSIDE the untrusted `<memory>` block. `_DETECT_SYSTEM` marks it as trusted
     temporal/provenance metadata so the detector can reason about overlapping
     windows too. The memory BODY stays untrusted inside `<memory>` tags.
- **Provenance behavior:** None of the four surfaces mutate frontmatter or
  bodies. The `disjoint-validity` rationale is recorded on the in-memory
  `ContradictionResult` / `ResolutionProposal` only.
- **Known edge cases:**
  - Both bounds absent on either side ⇒ open window ⇒ never disjoint ⇒ detection
    proceeds (a claim with no window is treated as always-valid).
  - Touching boundary (A `valid_until = B valid_from`) ⇒ shares that inclusive
    day ⇒ NOT disjoint.
  - A cluster > 2 is short-circuited only when EVERY pair is disjoint; one
    overlapping pair sends the whole (declared-pruned) remainder to the detector,
    where the post-guard still catches any individually-flagged disjoint pair.

---

## 10. Resolver interval-close on temporal supersession (issue athenaeum#308 slice 2)

- **Files:** `src/athenaeum/resolutions.py` (`enact_resolution` and the
  `_close_interval` / `_sequential_snapshot_close` / `_member_ingestion_date`
  helpers), reusing `models.parse_valid_from` / `models._coerce_iso_date`.
- **Trigger:** a resolution establishes a **temporal supersession** — the loser
  is *valid-then-replaced* history, not a wrong/transient claim. `enact_resolution`
  stamps the loser's `valid_until` in ADDITION to the existing supersession mark
  (§8 provenance-shape: "Augments, does not replace, `superseded_by` /
  `deprecated`"), so the loser stays `superseded_by` the winner and is filtered
  by `is_inactive_memory`.
- **Which verdicts close an interval:**
  - `keep_a` / `keep_b` — close the loser at the **winner's `valid_from`** when
    known, else the **resolution date** (`date.today()`). Enacted via the
    existing athenaeum#191 marking branch, now augmented with the close.
  - Sequential-snapshot `not_a_conflict` — two dated snapshots (older → newer);
    the **older** member closes at the newer's lower bound. Ordering: `valid_from`,
    else ingestion date (`created_at` → `updated_at`); **no reliable ordering
    signal ⇒ no stamp**. Deliberately NOT in `ENACTING_ACTIONS` — the merge-pass
    suppress/drop routing is byte-identical; the close fires only when a caller
    routes the pair through `enact_resolution`.
  - **Never** for `correct_*` / `forget_*` (loser was WRONG), `deprecate_both`
    (both stale), `retain_both_with_context`, `merge`, `propose_merge`.
- **Only-close-never-widen:** if the loser already carries an EARLIER
  `valid_until`, it is preserved; a resolution must not EXTEND validity. The
  stored value is the inclusive last-valid date (`YYYY-MM-DD`).
- **Boundary reconciliation with §9 / athenaeum#324:** `validity_windows_disjoint` uses a
  STRICT `<` on the inclusive `valid_until`, so `loser.valid_until =
  winner.valid_from` leaves the pair **non-disjoint at the boundary day by
  design** (they share that day). Safe because the loser is also `superseded_by`
  and hence inactive — it never re-surfaces regardless of the one-day overlap. No
  minus-one-day is subtracted (§8 specifies none).
- **Provenance behavior:** best-effort frontmatter write via
  `_mark_member_frontmatter`; a read/write error is logged and swallowed
  (enactment must never crash the merge pass). Winner file is never mutated.
- **Follow-up (athenaeum#329):** generalized this interval-close to non-time scopes
  (org/locale) via the three-way scope verdict + `scope_*` resolver actions —
  see Section 12.

---

## 11. Resolver source-precedence taxonomy — channel split (issue athenaeum#326)

- **Domain-scoped override (experimental; design under reconsideration, do not build on it):** `docs/design/trust-graph.md` (issue athenaeum#2145) adds an opt-in override layer on top of this global taxonomy — a deployment-configured edge can outrank this taxonomy's order within one (entity type, field, evidence kind) domain, falling back to the taxonomy below wherever no edge matches.
- **File:** [`src/athenaeum/resolutions.py`](https://github.com/Kromatic-Innovation/athenaeum/blob/develop/src/athenaeum/resolutions.py)
  — the `_RESOLVE_SYSTEM` prompt's `SOURCE-PRECEDENCE TAXONOMY` block.
- **Trigger:** the resolver LLM applies this taxonomy when a
  keep_a/keep_b/correct_a/correct_b decision needs to name a winner and
  the two sides carry different `source:` shorthand types.
- **Resolution rule (unchanged for existing tiers):** the taxonomy is
  ordered highest-to-lowest; ties break by newer source date. The tiers
  are the SourceRef `<type>:<ref>` shorthand's type component (`user:`,
  `witnessed:`, `linkedin:`, `twitter:`, `api:`, `wikipedia:`,
  `agent-observed:`, `claude:`, `script:`, `model-prior:`, `unsourced`).
- **Change (athenaeum#326):** issue athenaeum#326 introduced a NEW tier `model-prior:<model-id>`
  ranked BELOW `script:<slug>`. Rationale is locked in
  `docs/design/provenance-shape.md` §10.1 — a training prior is unverifiable and
  silently stale past the model cutoff, while a pipeline slug at least names
  a repeatable in-tree process.
- **Change (athenaeum#328):** issue athenaeum#328 inserts a NEW tier
  `agent-observed:<model>:<session-ref>` at **rank 5** — BELOW
  `wikipedia:<page>` (it is not a curated authority) and ABOVE
  `claude:tier3`/inferred (it is grounded in a real in-session artifact the
  agent READ — file contents or tool output — verifiable against the
  transcript, not an unsupported leap). This shifts `claude:`→6, `script:`→7,
  `model-prior:`→8, `unsourced`→9. The tier is written by the
  `repair --backfill-sources` pass (issue athenaeum#328) when it re-classifies a
  memory whose source was DEFAULTED to `claude:inferred` and finds the claim
  in a tool-result block. This is a §10.1 LOCK-DISCIPLINE change — the
  taxonomy in `resolutions.py` (`_RESOLVE_SYSTEM`), the golden
  `tests/data/prompts/resolutions.resolve_system.txt` snapshot (regenerated
  via `python scripts/regen_prompt_goldens.py`, pinned by
  `tests/test_prompt_goldens.py::test_prompt_matches_golden`), and the
  Section 11 test class in `tests/test_conflict_resolution.py` are updated
  together.
- **Change (this issue — athenaeum#2159):** issue athenaeum#2159 adds a SECOND
  token `witnessed:<session-ref>` to the EXISTING tier 1, alongside
  `user:<conversation-ref>` — the same "two tokens, one rank" form tier 2
  (`linkedin:` / `twitter:`) already uses. **No rank shifts**: there are
  still 9 tiers, every other tier keeps its rank, and
  `precedence.UNKNOWN_SOURCE_RANK` stays `9`. Operator ruling 9
  (2026-10-28, epic athenaeum#2144) declined a separate tier ABOVE `user:`:
  a harness witness corroborates the user's own word, it does not outrank
  it. `witnessed:` is written by intake (and by
  `repair --backfill-sources`) when a `user-stated` claim additionally
  attests against the hash-chained `athenaeum-witness` ledger
  (`src/athenaeum/witness_attestation.py`, issue athenaeum#2158), gated by
  `librarian.witness_attestation_enabled`. In the scalar
  `witnessed:<session>#turn<N>`, `N` is the MEMORY's `originTurn` — the
  same numbering `transcript_verify._best_effort_ref` and `repair`'s
  `user:<ref>` use. The witness ledger's own per-session `turn` counter is
  a DIFFERENT numbering and appears only inside `witness_ref` (as `seq`),
  never in a `#turn` ref. This is a §10.1 LOCK-DISCIPLINE change — the
  taxonomy in `resolutions.py` (`_RESOLVE_SYSTEM`),
  `precedence.SOURCE_PRECEDENCE_TIERS`, the golden
  `tests/data/prompts/resolutions.resolve_system.txt`, this list,
  `docs/design/provenance-shape.md` §10.1,
  `docs/design/contradiction-detection.md` §3, and the Section 11 test
  class in `tests/test_conflict_resolution.py` are updated together.
- **Cross-reference:** the channel-split source_type vocabulary (with
  the parallel `agent-observed` and `model-prior` claim-level values)
  is locked in `docs/design/provenance-shape.md` §10; the two docs cross-link
  so a future change to either the vocabulary OR the precedence rank
  updates both plus `tests/test_conflict_resolution.py` in the same
  change (Section 11 test class).
- **Provenance behavior:** the taxonomy is enforced at PROMPT time only
  — no deterministic winner-picker runs in-process. The LLM's returned
  `source_precedence_used` field records the comparison it used.
- **Change (athenaeum#797):** this is no longer the taxonomy's only enforcement
  point. `src/athenaeum/precedence.py`'s `SOURCE_PRECEDENCE_TIERS` /
  `source_rank()` is a deterministic, LLM-free MIRROR of this same 9-tier
  list, added for the tier-0 field-correction applier
  (`docs/design/field-corrections.md` §6.1), which cannot call an LLM. It is a
  fourth site in the drift-guard set alongside `resolutions.py`'s docstring
  and `_RESOLVE_SYSTEM` comment and the golden-prompt snapshot — bound to
  THIS block by `tests/test_precedence.py`, which parses (not transcribes)
  the taxonomy text above and asserts order AND per-tier membership.

---

## 12. Scoped claims — three-way overlap verdict + scope-edit actions (issue athenaeum#329)

- **Files:** `src/athenaeum/scoped_claims.py` (poset model + verdict);
  `src/athenaeum/resolutions.py` (`_scope_verdict_proposal` short-circuit,
  `scope_a` / `scope_b` actions, `_narrow_scope_interval` enactment);
  `src/athenaeum/contradictions.py` (`_member_scope_header` org/locale segment).
- **Companion tests:** `tests/test_scoped_claims.py` (poset, verdict, resolver
  short-circuit, enactment) plus the `ENACTING_ACTIONS` lock in
  `tests/test_enact_resolution.py`.
- **Model.** athenaeum#308 gave claims a TIME dimension; athenaeum#329 generalizes to a small
  **product poset** over `{org, locale, time}`. Each dimension has TOP =
  *unscoped*; org/locale are **trees** (`kromatic/platform ⊑ kromatic`;
  `en-US ⊑ en`), time is **intervals under inclusion**. The org/locale tree is a
  **versioned config** (`scope.org` / `scope.locale` node lists in
  `athenaeum.yaml`); a value **not** in the tree normalizes to *unscoped* and
  logs a breadcrumb — authors may not mint scope values (the Cyc-microtheory
  lesson), and the fail-open direction is toward detection.
- **Three-way verdict** (`scope_comparison`, replaces binary conflict/no-conflict):
  - **DISJOINT** — the componentwise meet is empty in some dimension (incomparable
    org/locale subtrees, or disjoint time windows). The contexts never co-apply
    → `not_a_conflict`, confidence 1.0, **no Opus call**. Generalizes Section 9's
    disjoint-time pre-filter.
  - **OVERRIDE** — one context is strictly below the other in the **org/locale
    trees**: the specific claim is an exception carving out its region; the
    general claim governs the remainder. Both stay active → `not_a_conflict`,
    confidence 1.0 (defeasible specificity — the false positive that every
    org-rule/team-exception pair would otherwise become).
  - **OVERLAP** — same-context or incomparable-but-overlapping → the scope path
    returns `None` and the pair falls through to the declared / LLM resolver as a
    genuine contradiction.
- **Wiring.** `propose_resolution` calls `_scope_verdict_proposal` right after the
  athenaeum#324 disjoint-time check and before the declared-relationship + LLM paths. On a
  fresh install with **no `scope:` config** the org/locale coordinates normalize
  to unscoped, so the verdict reduces to time-only and returns `None` for anything
  Section 9 did not already catch — **no default-behavior change**.
- **Scope-edit actions `scope_a` / `scope_b`.** NARROW the named side's scope until
  the meet is empty, converting an apparent contradiction into two durably-true
  **scoped** claims that never re-enter detection. BOTH members stay **active** —
  unlike `keep_*` (retire loser), `correct_*` / `forget_*` (delete). Enactment
  (`enact_resolution`) narrows the **TIME** dimension: closes the named side's
  `valid_until` to the day BEFORE the other side's `valid_from` (strict-`<`
  disjoint, minus-one-day so both stay live — contrast Section 10's boundary-day
  share, which relies on `superseded_by` for inactivity). Only-close-never-widen.
  Added to `ENACTING_ACTIONS` + `flip_action`; auto-apply threshold 0.90.
- **Deliberately deferred (design-only, to the athenaeum#329 ADR):**
  - **Time-interval NESTING does not trigger OVERRIDE** — only org/locale
    tree-specificity does. Section 9/#308 shipped a semantic where nested-but-
    overlapping time windows still reach the resolver; auto-promoting a
    sub-interval to a silent override would change that, so it is left to the ADR.
  - **Org/locale coordinate PINNING enactment** — `scope_*` narrows only the time
    dimension. Pinning an org/locale coordinate as the narrowing edit needs the
    caller-context write path; when the pair has no time boundary, `scope_*`
    no-ops (escalates to the human) rather than guessing a coordinate.
  - **Recall `serve --scope` caller-context filter/ranking** and the broader
    team/multi-tenant scope-IDENTITY system (athenaeum#314) are out of scope.

---

## 13. Opinion attribution — evaluative claims are never resolved by precedence (issue athenaeum#327)

- **Files:** `src/athenaeum/models.py` (`CLAIM_KINDS`, `parse_claim_kind`,
  `compare_asserters`, `AutoMemoryFile.claim_kind`); `src/athenaeum/claim_kind.py`
  (intake-time classifier `classify_claim_kind` / `stamp_claim_kind`);
  `src/athenaeum/resolutions.py` (`_stance_attribution_verdict` short-circuit,
  `attribute_both` action, `enact_resolution` attribution stamp);
  `src/athenaeum/contradictions.py` (`stance` conflict type);
  `src/athenaeum/merge.py` (`_emit_escalation` attribute_both drop path).
- **Companion tests:** `tests/test_claim_kind.py` (classify + tier0 round-trip +
  fail-open), `tests/test_models.py::TestCompareAsserters`,
  `tests/test_resolutions.py::TestOpinionAttribution`,
  `tests/test_conflict_resolution.py::TestOpinionAttributionLock`,
  `tests/test_librarian_merge.py::TestOpinionAttributionMerge`, plus the
  `ENACTING_ACTIONS` lock in `tests/test_enact_resolution.py`.
- **`claim_kind` (epistemic shape).** Orthogonal to `source_type` (origin
  channel). One of `fact | observation | opinion | decision | policy |
  definition`, classified ONCE at intake by a cheap LLM pass (tier2-style,
  routed through the `models.classify` knob), stored in frontmatter, and
  round-tripped byte-for-byte by tier0 passthrough. **Absent → unclassified
  (`""`), fail-open** — the stance short-circuit does not fire and the pair
  resolves exactly as pre-athenaeum#327.
- **Asserter comparison.** `compare_asserters(a, b)` reuses the OIDC-durable
  `asserter_identity_key` (§10 of `provenance-shape.md`) and returns
  **`same` / `different` / `unknown`**. `unknown` when EITHER side has no
  durable identity — the common case, since a Claude session carries no OIDC
  identity. Identity is CAPTURED when a caller/`remember()` supplies an
  `_asserter` block (issue athenaeum#326); it is NEVER fabricated from a transcript.
- **`_stance_attribution_verdict` short-circuit** (deterministic, **no Opus
  call**). Engages when BOTH sides carry `claim_kind: opinion`, OR the detector
  routed the pair as `conflict_type: stance` AND neither side is EXPLICITLY a
  non-opinion kind. Then, by asserter comparison:
  - **different** (both known, distinct) → `attribute_both`, confidence 1.0.
    Both stay active with explicit attribution.
  - **unknown** (missing identity on either side) → `attribute_both`,
    confidence 1.0. **REQUIRED fallback** — an opinion is NEVER superseded or
    deleted by precedence when identity is missing.
  - **same** + a distinguishing date → supersession (`keep_a`/`keep_b`, keep the
    newer), as with any dated same-author update.
  - **same** + undated → `attribute_both` (cannot order; keep both).
  If EITHER side is explicitly `fact`/`decision`/`policy`/`observation`/
  `definition`, the guard returns `None` and the normal precedence path runs —
  an opinion-vs-fact pair is not an attribution case.
- **Wiring.** `propose_resolution` calls `_stance_attribution_verdict` right
  after the declared-relationship check (an explicit `supersedes` still wins)
  and before the LLM path. `merge._emit_escalation` treats `attribute_both`
  like the suppress/refines short-circuit: it enacts the non-destructive
  attribution stamp and **drops** the pending-question escalation, so the pair
  **never re-queues** to the human. Both members stay **active** (no
  `superseded_by`/`deprecated`; each keeps its own `asserter:` block). A
  re-detected pair hits the deterministic guard again next run (cheap, no Opus
  call) and is dropped identically.
- **`attribute_both` action.** Added to `ENACTING_ACTIONS`; enactment stamps
  `attributed: true` on BOTH members (non-destructive — nothing deleted or
  retired). Orientation-AGNOSTIC (symmetric), so `flip_action` returns `None`
  (applied unchanged, like `deprecate_both`). Auto-apply threshold 0.90 (the
  deterministic guard emits confidence 1.0; the threshold matters only for an
  LLM-returned `attribute_both`).

---

## 14. `correct_a` / `correct_b` destructive auto-delete gated on transcript-verified human authorship, not confidence (issue athenaeum#752)

- **Files:** `src/athenaeum/resolutions.py` (`_transcript_authorizes_correct`,
  `_winning_member_path`, `_member_origin_and_claim`); `src/athenaeum/tiers.py`
  (`tier4_escalate._should_auto_apply`, `reresolve_open_questions._should_auto_apply`
  — both call sites share the resolutions.py helper rather than duplicating
  the logic); `src/athenaeum/transcript_verify.py` (`classify_backfill_claim`,
  reused unchanged from issue athenaeum#328).
- **Companion tests:** `tests/test_correct_authorship_gate.py` (the primary
  suite — unit tests on the helper plus `tier4_escalate` /
  `reresolve_open_questions` integration), plus the updated fixtures in
  `tests/test_enact_resolution.py` and `tests/test_auto_apply_threshold.py`.
- **The rule.** `enact_resolution` DELETES the losing raw-memory member for
  `correct_a`/`correct_b` — the resolver's single most dangerous action.
  Before athenaeum#752 the only barrier to that delete was a confidence float
  (`resolve.auto_apply_threshold_per_action.correct_a`/`correct_b`, default
  `0.95`). Confidence is the wrong axis for an irreversible delete: models are
  poorly calibrated exactly at the top of their range. athenaeum#752 REPLACES the
  confidence gate for these two actions (it does not stack on top of it — see
  `docs/reference/configuration.md`) with a check against a record the model did not
  author: **auto-apply fires only when the WINNING member's claim — the side
  named by the resolver's `recommended_winner`, i.e. the side asserting the
  correction — is classified `user-stated` by
  `transcript_verify.classify_backfill_claim` against its ORIGIN-SESSION
  transcript, evaluated fresh at ENACT time.** `agent-observed`, `inferred`,
  and `unavailable` (missing/rolled-off transcript — the most likely
  production outcome) all escalate to the human instead of deleting. The
  check deliberately **never reads the member's own `source_type`
  frontmatter field** — that field is self-declared by whoever wrote the
  memory (possibly the model itself), and trusting it would let a model grant
  itself deletion authority by emitting a string, exactly the hole this gate
  closes. The gate decision (channel + ref) is logged for every `correct_*`
  verdict, permit or refuse, via the module logger.
- **Scope boundary — `forget_a`/`forget_b` unchanged.** `forget_*` deletes a
  *transient* member cleanly with no human assertion behind it (legitimate
  janitorial cleanup, not a disputed correction) and is explicitly OUT OF
  SCOPE for athenaeum#752; it keeps auto-applying on its `0.95` confidence floor
  with no transcript check, pinned by
  `tests/test_correct_authorship_gate.py::TestTier4CorrectGateIntegration::test_ac6_forget_a_still_enacts_on_confidence_floor_no_authorship_check`.
  `keep_*`/`scope_*` are non-destructive (mark, don't delete) and were never
  in scope either.
- **Scope boundary — human-ratified answers are NOT gated.** Two other
  `enact_resolution` call sites construct a `correct_a`/`correct_b` proposal
  from a verdict a HUMAN already typed, not a fresh model auto-apply
  decision: `answer_ingest._writeback_source` (a human checked `[x]` on a pending
  question and wrote `correct_a` as their answer; `ingest-answers` relays it)
  and `tiers.tier4_escalate`'s prior-human-verdict reconciliation branch
  (gated on `record.get("resolved_by") == "human"`, re-applying a verdict a
  human already ratified for the identical claim pair on an earlier run).
  Both stay ungated by athenaeum#752 — a human's literal typed answer is already the
  kind of record-the-model-didn't-author this gate exists to require, and is
  a stronger signal than a transcript substring match.

### Durable transcript receipts (issue athenaeum#753) — surviving roll-off

Opt-in (`librarian.transcript_receipts_enabled`, default **off**; see
`docs/reference/configuration.md`). With it off, nightly intake never
touches `wiki/_transcript_receipts/` and the gate above is byte-identical to
the original athenaeum#752 behaviour — this section only describes what
changes when an operator turns it on.

**Mechanism.** During nightly intake (`librarian._run_auto_memory_phase`,
under the SAME `RunLock` the run already holds), for each auto-memory file
with a resolvable origin session and a present transcript,
`transcript_receipts.write_receipt_for_origin` re-runs the exact athenaeum#752
classification and, unless the transcript is `unavailable`, appends a
**receipt** to `wiki/_transcript_receipts/<YYYY-MM>.jsonl`
(`store.append_line_durable`, monthly partitions — same shape as
`wiki/_verdicts/`). A receipt carries **no plaintext**: only the classified
channel, origin coordinates, a `memory_digest` (SHA-256 of the claim text —
the ONE function `transcript_receipts.memory_digest` that both the writer
and the gate call, so they can never derive the lookup key differently), an
`utterance_digest` (for `user-stated` only), and a `transcript_prefix_digest`
+ `transcript_line_count` snapshot of the transcript as of receipt time.

**At the gate** (`resolutions._transcript_authorizes_correct`, via
`transcript_receipts.classify_for_correct_gate`), looked up by
`(origin_scope, memory_digest(claim))` — never by frontmatter
`originSessionId`, so a memory whose session was only ever RECOVERED (issue
athenaeum#2038's gap) can still be found:

- Transcript present, no receipt, or the receipt's recorded prefix still
  matches the live file: **unchanged** — the live classification decides,
  exactly as athenaeum#752 always did.
- Transcript present, receipt's prefix **mismatches**: refuse, logged
  `transcript-modified <ref>` — the tamper signal. A session RESUMED (lines
  appended after the receipt was written) is NOT flagged — only the first
  `transcript_line_count` lines are re-hashed.
- Transcript absent (rolled off) and a `"user-stated"` receipt matches:
  **authorize**, logged `receipt <ref>` — this is what lets a `correct_*`
  survive roll-off.
- Transcript absent and no receipt, or the receipt's `memory_digest` no
  longer matches the member's current claim (the memory was edited since):
  refuse, same `unavailable <ref>` athenaeum#752 always returned.
- The athenaeum#752 frontmatter-forgery pin is unchanged and extends to this
  path: `source_type` is never consulted, with or without a receipt.

**The sealer seam.** Git history of the knowledge repo is the ONLY
tamper-evidence layer for the receipt ledger itself — the operator
confirmed (2026-10-09) the remote cannot refuse force-push, so that history
is a log, not a cryptographic seal. `transcript_receipts.Sealer` is a small
interface (`seal` a contiguous range of just-appended lines, `verify` a
previously-sealed range) whose default, `NoopSealer`, records nothing beyond
the ledger line itself. Both real sealers now live behind it, in
`receipt_sealers.py`, and `transcript_receipts.py` was not changed by
either: `SigningSealer` (issue athenaeum#2039) signs a range with an
operator-held key, answering *who sealed this*; `AnchoringSealer` (issue
athenaeum#2040) anchors a whole partition's content digest with an external
timestamp, answering *by when did this content exist*. They are
independent — sign without anchoring, anchor without signing, or both —
which is why anchorer selection is its own function (`select_anchorers`)
rather than another branch inside `select_sealer`. Anchoring is never
called from `append_receipt`: one network round trip per receipt is not a
cost intake can pay, and the whole-partition digest it commits to would be
invalidated by the very next appended line, so it runs at the end of the
nightly run (and on demand, `athenaeum receipts anchor`) under the run
lock. See `docs/design/witness-ledger.md` ("Anchoring") for the subjects,
the adapters and the lock rule.

### Known limits — do not mistake this for a verified-identity guarantee

- **Substring matching establishes that the user typed these words, not that
  the user authorized this deletion.** `classify_backfill_claim` matches the
  claim as a whitespace-normalized, case-insensitive substring of a
  user-authored transcript message. Pasting an error log containing "the
  Heroku page is wrong" produces a user-authored turn containing those words.
  This is a limit on what the mechanism can *mean*, not a gap in its rigor.
  Unchanged by the receipt ledger: a receipt records the SAME substring
  match, just earlier.
- **Transcripts roll off.** The failure mode is safe (`unavailable` →
  escalate, never delete), but authority that expires is not durable
  authority — a legitimately user-stated claim whose transcript has aged out
  will escalate exactly like an unverifiable one, UNLESS the opt-in
  transcript-receipt ledger (above) already captured a receipt for it.
- **The transcript is not immutable.** Session transcripts are plain JSONL
  under `~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects/`),
  user-owned, with no signature and no hash chain. A process with filesystem
  access — including an agent with shell tools — can rewrite one. athenaeum#752
  raises self-authorization from "emit a string in a memory's frontmatter" to
  "deliberately write to a file outside the memory channel" — a real
  escalation in difficulty and deliberateness, but not a cryptographic
  guarantee.
- **Receipts detect tampering only from the moment they are written, never
  before.** An agent that forges a transcript line, or edits a memory to
  match an existing human line, BEFORE the next nightly intake pass gets
  that forgery minted into a genuine-looking receipt — intake has no way to
  distinguish a forged `type: "user"` record from a real one. The window
  between a session ending and the next nightly run is also unprotected
  (receipts are written under `RunLock` at nightly intake, not at
  session_end). The two sealers narrow this but do not close it: a
  signature (athenaeum#2039) makes a forged receipt line require the key,
  and an anchor (athenaeum#2040) bounds a partition's content to a time it
  demonstrably existed by — neither says anything about lines appended
  after the last anchor, which is exactly the window named here. Only
  harness-side signing of the transcript itself, upstream of this repo,
  would close it. A forged human turn APPENDED after a
  legitimate receipt was already written is structurally indistinguishable
  from an ordinary resumed session — both are "more complete lines after
  the recorded prefix" — so the prefix-digest check cannot catch a forgery
  that only ever appends, by design (appending is exactly what a resumed
  session legitimately does).
- **A forger with filesystem access can also append a fake receipt line
  directly to the ledger, and can delete the ledger outright.** Appending
  bypasses the classification step entirely. With the default `NoopSealer`,
  nothing beyond "it shows up as an addition in a git diff" catches this — git history is a log, not a seal
  (the knowledge remote cannot refuse force-push). This is the same
  limitation the ledger's own design review flagged for a hand-rolled
  commit-provenance check, which is why that candidate criterion was
  dropped rather than built. Deleting the ledger wholesale is the
  degenerate case, and it is detectable only off-machine: the anchor
  records the nightly mirrors into `wiki/_witness_anchors/` are pushed
  with the knowledge repo, so a ledger that is gone can still be shown to
  have existed, up to the last mirrored `seq`, with an attestation for
  when (issue athenaeum#2040). Those records are no-plaintext by
  construction — `ledger_id`, `seq`, `line_hash` and the attestations,
  never a prompt digest.
- **Receipt digests are dictionary-recoverable.** Human utterances are
  short; a `memory_digest`/`utterance_digest` published anywhere outside the
  knowledge repo (a public mirror, a shared export) is attackable by
  dictionary. Receipts are not designed to be published, and travel
  wherever the knowledge repo itself is pushed — treat the repo's own
  visibility as the receipt ledger's visibility.
- **Self-declared and channel-implied identity (issues athenaeum#2041, athenaeum#3305).**
  Two other authority decisions take their authority from fields the writer
  chose, not from a record the model did not write: auto-supersession reads
  the frontmatter `asserter` block, and `ingest-answers` records
  `resolved_by="human"` for any escalation answer that arrives on the owner
  channel, which `tier4_escalate` then auto-applies to a re-surfaced
  fingerprint. A memory's own `asserter.grants` never rank one asserter above
  another (the opt-in flag `librarian.writer_identity_enforced` and the grant
  ranking were removed in athenaeum#3305, and a configuration that still sets
  the flag is refused): two different asserters are equal, so a contradiction
  between them is applied only when an independent third claim corroborates,
  and is queued otherwise. **No path can verify a named writer.** The writer
  registry only labels. The limits above, including "the user typed these
  words is not the user authorized this" and the in-session forgery window,
  still stand. See [Writer identity](writer-identity.md).
- **`_is_human_record` narrows WHICH record counts, not what a match means
  (issue athenaeum#2146).** Before this fix, every `type: "user"` record —
  including sub-agent/background-task results, peer messages, `isMeta`
  records, and (on older harness versions) harness-wrapper text — counted as
  a human utterance; a claim appearing only in a sub-agent's report could
  classify as `user-stated`. The shared `_is_human_record(record)` helper
  (used by `_user_authored_text`, `verify_user_stated`, and
  `transcript_receipts._matching_human_utterance`) now requires
  `origin.kind == "human"` when `origin` is present, or (on legacy
  transcripts with no `origin` field) that the text not open with a known
  harness-wrapper tag. This tightens WHICH record can win the substring
  match above — it does not change what winning a substring match proves.
- **A paste is attested as human, and marked only where detectable
  (athenaeum#2770).** `witness_paste: "detected"` means the prompt had a
  `<pasted_content>` wrapper; a short paste has none and is recorded as
  typed, so `typed` means "no paste wrapper", not "keystrokes". See
  [the witness ledger](witness-ledger.md#prompt-kind-and-channel-claude-code).

### Witnessed receipts (issue athenaeum#2158) — attesting `user-stated` against the witness ledger

**Files:** `src/athenaeum/witness_attestation.py` (new, L2); `src/athenaeum/transcript_receipts.py`
(`_matching_human_utterance` now returns the matched record, `write_receipt_for_origin`,
`ReceiptRun`, `ReceiptEntry` schema v2, `classify_for_correct_gate`); `src/athenaeum/models.py`
(`SOURCE_TYPES` gains `"witnessed"`).

**The problem this closes.** A `"user-stated"` classification
(`transcript_verify.classify_backfill_records`) has no witness outside the
session transcript, which the model's own Bash tool can edit — `"the user
typed these words"` has never meant `"the user authorized this"` (see
"Known limits" above), and until this issue it had no corroborating signal
at all. The epic (athenaeum#2144) states the normative security boundary this
mechanism operates inside, reproduced here verbatim:

> The witness ledger is written by the `UserPromptSubmit` hook, which runs
> as the same OS user, with the same environment, as the model's Bash
> tool. **With a separate OS user excluded, no file and no key on this
> machine is outside the model's reach.** Any process running as the user
> can run the same append code, recompute a valid chain hash, and ask any
> key to sign. `chflags uappnd` / `chattr +a` can be cleared by the file's
> owner; only `sappnd` cannot, and it needs root.

`"witnessed"` therefore proves only what the hash chain, the hook's write
timing, and the recorded channel/signature-strength signals can prove —
never a verified human identity. See the epic's full mechanism table (also
reproduced in `docs/design/witness-ledger.md`) for exactly what each layer
does and does not establish.

**Mechanism.** `witness_attestation.AttestationIndex.load(witness_dir)`
builds a witness lookup index once per run, verifies the
chain once, and scans anchor coverage once — held on `ReceiptRun` exactly
as the receipt ledger's own index already is, so the witness ledger is
opened a FIXED number of times per partition per run, never once per
memory. For a `"user-stated"` claim, `write_receipt_for_origin` looks the
matched utterance up by the transcript record's `promptId` (falling back
to `(session, utterance_digest)`) and runs an eleven-condition AND rule —
`prompt_kind` human (or `slash-command` with a `slash-args` segment, the
claim lying inside that span), `channel == "interactive"`, matching
session, digest equality, an intact hash chain through that line, the
transcript record's `origin.kind` (human when present), `promptSource`
(`typed`/`queued`), and `isSidechain` not true. A hit upgrades the
receipt's `channel` to `"witnessed"` and stamps `witness_tag`/`witness_ref`/
`witness_strength`/`witness_anchored`; a miss leaves the channel
`"user-stated"` and stamps one of twelve `witness_miss` reasons
(`ledger-absent`, `no-entry`, `kind-not-human:<kind>`,
`channel-not-interactive:<ch>`, `digest-mismatch`, `session-mismatch`,
`chain-broken`, `transcript-origin-not-human`,
`transcript-promptsource:<value>`, `sidechain`, `flag-off`,
`witness-unavailable`). `witness-unavailable` means the `athenaeum_witness`
package could not be imported while attestation was on (athenaeum#3306).

**Misses are incidents, not a tolerated rate (operator ruling 10).** Every
miss other than `flag-off` is an incident. Every miss other than `flag-off`
and `witness-unavailable` is logged at WARNING naming the reason and the
`witness_ref`/session only — never claim text, never a digest;
`witness-unavailable` is logged once per process instead of once per claim.
The readout counts a `witness-unavailable` receipt as an incident whenever
`athenaeum_witness` imports in the process building it. Only while the package
is still missing there does it report `witness_available: false` and leave
those receipts out of the incident set, so `attest-readout` exits 0 on a host
that lacks the package; once the install is repaired, the outage shows up as
incidents. A miss that
otherwise looks human-and-interactive (`transcript_origin == "human"` and
the witness line's own recorded entrypoint is `"cli"`) is logged as a
PROVENANCE INCIDENT, still exactly one log record.

**Receipt schema v2 — purely additive.** `SCHEMA_VERSION` is now `2`; a v1
receipt on disk is NEVER rewritten, and `ReceiptEntry.from_dict` tolerates
every v1 line missing every new field (each defaults to `None`). The
append idempotency key (`(origin_scope, memory_digest, channel,
origin_session_id, origin_turn, transcript_prefix_digest,
transcript_line_count)`) gains nothing — `channel` already distinguishes
`"user-stated"` from `"witnessed"`, so a claim upgraded to `"witnessed"`
mints a successor through the existing "changed channel" path, which is
intended.

**The gate.** `classify_for_correct_gate`'s transcript-absent arm now
authorizes on a `"user-stated"` OR `"witnessed"` receipt — refusing a
`"witnessed"` receipt post-roll-off would be a regression relative to the
plain `"user-stated"` case for the identical claim. The LIVE-classification
arm (transcript present) is unchanged: nothing new gates on attestation.

**Flag-off is byte-identical.** `librarian.witness_attestation_enabled`
defaults off (env `ATHENAEUM_WITNESS_ATTESTATION_ENABLED`). With it off,
`ReceiptRun` never resolves or reads the witness ledger directory at all —
`witness_attestation.attest` is called with `index=None` and returns
immediately with `witness_miss="flag-off"` and no I/O — and the
`correct_*` gate's decision is byte-identical to the pre-athenaeum#2158
behaviour (`tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical`).

**Out of scope for this issue.** Persisting the source rewrite / changing
the precedence taxonomy (athenaeum#2159, which also keeps `"witnessed"` sharing
tier 1 with `"user-stated"` — no rank change); the readout CLI (athenaeum#2160);
and any new gating decision.

---

## Comparison matrix — who wins on each field type

| Resolver | Scalar (truthy/either) | Scalar (always) | List | Numeric | Date | Body | Provenance (`field_sources`) |
|----------|------------------------|------------------|------|---------|------|------|------------------------------|
| `tier0_passthrough` | n/a (skip-on-conflict) | incoming verbatim | incoming verbatim | incoming verbatim | `created`: keep if present; `updated`: today | incoming verbatim | passthrough |
| `tier3_create` | n/a (no existing) | LLM | LLM | LLM | `created`/`updated`: today | LLM | not written |
| `tier3_merge` | LLM-decided per the prompt's three-class taxonomy | LLM | LLM | LLM | `updated`: today | LLM | unchanged |
| `tier3_write`\* | (delegates to merge/create) | (delegates) | (delegates) | (delegates) | `updated`: today | (delegates) | unchanged |
| `merge.py` cluster merge | n/a | n/a | sources: `(session,turn)`-dedupe; origin_scopes: union | n/a | n/a | concat with paragraph-dedupe | n/a |
| `contradictions.py` | DETECT-ONLY — never resolves (disjoint-validity pairs skip the LLM entirely, §9) | — | — | — | — | — | — |
| `dedupe._perform_merge` | canonical wins if truthy | canonical wins | union (canonical first) | max | max (lex ISO) | canonical + appended absorbed | canonical wins per key; absorbed-only keys carried forward |

\* `tier3_write`'s per-field behavior above is accurate for the function
itself, but it has no production caller today — see §4 for the live path
(`tiers.py:tier3_derive_actions` + `compile_file.py:_apply_tier3_results`),
which applies the same per-field rules.

**Lock semantics:** every cell above MUST stay accurate. A future PR that
changes any cell must update both this matrix AND the corresponding
`tests/test_conflict_resolution.py` test in the same change.

---

## Coverage notes

`tests/test_conflict_resolution.py` exercises every documented rule above. The
combined whole-module line coverage on the in-tree target files
(`merge.py`, `contradictions.py`, `dedupe.py`, `librarian.py`, `tiers.py` —
`tier3_*` and `tier0_passthrough` are within
`tiers.py`/`librarian.py`) is **~48% line coverage** when measured against the
whole modules. This is below the issue's 80% target, but the residual lines
are NOT in the resolvers themselves — they live in:

- `librarian.py`: `discover_*` / CLI orchestration (~80% of the file is
  pipeline plumbing outside `tier0_passthrough`).
- `tiers.py`: `tier1_programmatic_match` (covered separately by
  `test_tiers.py`) and `tier2_classify` (covered by `test_tiers.py`).
- `dedupe.py`: name normalization, wiki loading, YAML round-trip — covered
  by integration tests in `test_dedupe.py`.
- `merge.py`: top-level `merge_clusters_to_wiki` orchestration — covered by
  `test_librarian_merge.py`.
- `contradictions.py`: 80% reached by this suite; remaining lines are
  malformed-response error paths covered by `test_librarian_merge.py`.

The resolver functions themselves (`tier0_passthrough`, `tier3_create`,
`tier3_merge`, `tier3_write`, `merge_cluster_row`, `_perform_merge`,
`_merge_meta`, `_merge_field_sources`, `dedupe_sources`, `synthesize_body`,
`detect_contradictions`) all have at least one passing test
asserting their documented rule.

When future PRs change resolver behavior, the rule of thumb is: every NEW
or CHANGED rule needs a test in `test_conflict_resolution.py`. Total
module-coverage targets are tracked in the wider `tests/` suite, not this
lock document.

---

## The five-verdict comparator (athenaeum#715) — what replaces this, and when

Everything below/above describes the **split paths**: duplicate detection
(`merge.py`) and contradiction detection (`contradictions.py`) as two
separate operations over the same clusters. That split is the defect
athenaeum#715 exists to remove — it is how a 2,207-source cluster could be a
merge candidate while the contradiction detector reported zero conflicts.

**The replacement is ONE comparison returning FIVE verdicts**
(`src/athenaeum/comparator.py`):

```
duplicate | contradiction | specialization | distinct | underdetermined
```

with two gates, cheapest first:

- **Gate 1 — typed, free, no LLM.** Consults only the KNOWN coordinates of
  SEPARATOR dimensions (athenaeum#714's registry) that are `enforced` and whose
  `applies_to` matches both sides. Any `disjoint` relation exits immediately
  as DISTINCT. **Sequencers (`observed-time`, `recorded-time`) are excluded
  by construction** — they order beliefs about one territory and feed
  supersession, they never make two claims DISTINCT.
- **Gate 2 — `content_relation`, the ONE LLM judgement, and it runs LAST**,
  only on pairs Gate 1 could not settle. It returns `equivalent |
  conflicting | compatible`, judged **cold** (no exemplar/few-shot channel;
  corpus page bodies are untrusted data), with conflicts **located** to
  passages rather than a page-global verdict. `compatible` is the answer to
  "these answer different questions about the same subject" — the measured
  priority-vs-lifecycle false-conflict class — and yields DISTINCT(coexist).
  Before a `conflicting` pair is queued as a contradiction it must quote a
  passage from each page and, where the answer carries the claim fields, state
  both claims and why they cannot both hold. One that does not is not queued and
  is compared again, at most twice for the same pages: then, if either answer
  stated claims, it is queued for a human (and no page is superseded on it), and
  if neither did it is left stale, so it authorizes nothing, and is not asked
  again until a page changes. One that says both can be true is
  not queued and coexists. Where the two quotes point at lists holding the same items in
  different orders, the lists are read from the pages and a second question is
  asked: is the order meant, is it of the same thing, and do the pages disagree
  about anything else? Only an explicit answer showing no conflict drops the
  pair, which then coexists until either page changes; a numbered list states an
  order, so there the two orders must be of different things. Numbered lists
  under identical text, and numbers that do not count from 1, are queued without
  asking. A failed second call records no verdict. The run summary counts dropped pairs as `conflicts_dropped`
  (athenaeum#4158). The underdetermined, specialization and supersession paths
  are not subject to any of this.

Every verdict is memoized in the athenaeum#712 verdict ledger, so a pair whose
verdict is fresh is never re-compared and never re-spends an LLM call. One
exception (athenaeum#4226): an engine-made `distinct` verdict is compared again
once a page body changes. Other engine verdicts stay fresh after a rewrite.
The wiki dedup pass gives such pairs a quarter of its call and time limits
before other pairs. A comparison that gives no verdict is recorded in the cache
(`failed-comparisons.json`, one record a pair) and that pair goes behind the
rest. Five provider failures in a row, not all on one page, end the pass.
**There are no confidence thresholds anywhere** in the new path: model
self-reported confidence never ranks correctness (the two highest-confidence
historical merge proposals were both wrong, at 0.84 and 0.82, while the one
verified-correct cluster sat at 0.77), and similarity's only remaining job is
proposing which pairs to compare.

### Status: both old paths retired; one comparator domain still dark

The comparator and its verdict effects (auto-supersession with its
partial-order authority treatment and rate limits, evidence-artifact fold
proposals, the `compatible` TTL re-check, sibling-scope widening probes) are
**built and tested** and always on (the former `librarian.comparator_enabled`
switch was removed in athenaeum#3367).

**Tier 3 / `tier3_merge` and this document's audit-locked frontmatter
disagreement catalog are unaffected and still describe live behaviour.**
`athenaeum.wiki_dedupe`'s wiki-page-vs-wiki-page dedup pass (already-COMPILED
`wiki/*.md` pages compared against each other) had its own
confidence/suppression-gate algorithm **deleted outright** and replaced by
the comparator (always on). The
C1-C4 auto-memory pipeline's own intra-cluster contradiction detector
(`athenaeum.merge` / `athenaeum.contradictions`, see
[`docs/design/contradiction-detection.md`](contradiction-detection.md) for the
full pipeline and its current status) was **retired from the live pipeline
by issue athenaeum#1256** (merged via PR athenaeum#1974, 2026-10-05):
`merge.py` no longer calls `detect_contradictions`, and that function now
runs only under the `athenaeum measure shadow-parity` measurement path. The
raw-cluster-domain bridge that would otherwise replace it
(`athenaeum.cluster_comparator`, issue athenaeum#1255) has no live
production caller yet either — tracked separately as athenaeum#1946, an
operator-ruled non-blocker of athenaeum#1256 — so `athenaeum.retire` holds
multi-member clusters conservatively until that lands, rather than either
path running in parallel. The other live reader of the new (page-level)
path (besides `athenaeum.wiki_dedupe` above) is the explicit, opt-in
`athenaeum decisions recompare` command, which re-runs the comparator over the
existing pending merge proposals and records a verdict per source pair —
dry-run by default, and with no path to approving a merge at all.

## 15. Unfold, the fold-graph lint, and auto-apply for reversible verdicts (athenaeum#716)

Issue athenaeum#716 changed the fold write path from DELETING a folded-away
source to TOMBSTONING it in place (`status: folded`, `folded_into:
<canonical-slug>`, `embedded: false` — `athenaeum.models.stamp_tombstone` /
`is_tombstone` / `tombstone_target`) and added the pieces below on top of
that representation.

**Unfold — the compensating repair path (`src/athenaeum/unfold.py`).**
Restoring a tombstone is a COMPENSATING operation, never claimed to be a
perfect inverse: `stamp_tombstone` overwrites whatever `status:` a page
carried pre-fold, so restoring clears the tombstone's three stamped keys
rather than recovering a prior value, and a fold's fidelity decays the
longer the canonical accumulates independent post-fold edits. Concretely:
**unfold executes directly while the canonical is byte-identical to its
state immediately after the fold (an actual content-hash comparison —
`athenaeum.verdicts.content_hash_for_path` against the merge-provenance
record's `canonical_content_hash` — never a timestamp or mtime heuristic),
and becomes a queued, human-adjudicated proposal once it is not.** The
direct path re-points every inbound wikilink the fold itself rewrote
(`links_rewritten`, scoped per-source so a multi-source fold's sibling
source is never touched) and re-embeds by virtue of the file changing — the
next incremental index build re-evaluates `athenaeum.storage.page_is_embedded`
and picks the page back up; this module never calls an embedding backend.

*Two ledger-contract gaps found and reported, not papered over, while
building this:* (1) the pinned `canonical_content_hash` field is a HASH, not
a text snapshot, so a queued proposal cannot literally carry "a diff against
the canonical's post-fold text" as worded — `unfold.py` instead diffs the
canonical's CURRENT text against the tombstoned source's own current text,
clearly labeled as such, which is a real and useful diff for a human but not
the one the ledger as specified can produce. (2) when two different sources
folded into the same canonical both rewrote a link in the SAME sibling file
to the same slug, the post-rewrite occurrences are textually identical and
`links_rewritten`'s `{path, from_slug, to_slug}` shape cannot disambiguate
which occurrence came from which source — `unfold.py` detects this
collision and refuses to touch that file rather than risk mis-repointing a
still-folded sibling's link, surfacing it in the result instead.

*What was decided goes with the fold (athenaeum#4462).* A direct unfold marks the
`duplicate` verdicts about the page stale before any page changes, and needs the
run lock for it. That a merge was undone is read from the merge ledger and the pages
(`src/athenaeum/undone_folds.py`: two pages of one executed fold that lead to
different pages now), which an interruption cannot leave out of step. A page that is
deleted later cannot say so. For `repair --contact-records`, which looks for just those, an
unfold also appends a row of the kind `unfold` to the merge ledger, before it changes
anything (athenaeum#4558). On that reading rest the new
id of a repeated proposal (`pending_merges.merge_proposal_id`, the block's
`**Undone before**:` line), the "Asked again" sentence of a repeated fold question,
and the `merge_undone_before` refusal of every approval that is not a person's. A
fold records the `uid` of each of its pages, so a page is recognized after its file
was renamed; an older record is read by file name only.

**Fold-graph lint (`src/athenaeum/fold_graph_lint.py`, `athenaeum
fold-lint`).** Read-only by default: scans the live store for violations of
the two fold-graph invariants — the `folded_into` graph is acyclic, and
every connected fold set has exactly one live (non-tombstone) canonical,
never zero (an orphaned fold set) or more than one (an ambiguous merge).

**Auto-apply for reversible verdicts.** A single config key,
`librarian.reversible_verdict_auto_apply_enabled` (env
`ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED`, **default `false`**),
gates whether `athenaeum.verdict_effects` may enact a reversible operation
with no human in the loop, in addition to a FRESH verdict basis
(`athenaeum.verdicts.can_authorize_auto_operation` — a verdict athenaeum#712
marked stale can never authorize a new automatic fold, though an operation
already applied under an earlier, then-fresh verdict stands either way). The
complete, enumerated set of operations that may ever reach this gate is
`athenaeum.verdict_effects.AUTO_APPLY_OPERATIONS` — `fold-on-duplicate`,
`specialization-refines`, `supersession-marking` — enforced by a dispatch
checkpoint that refuses (raises) anything outside it; everything irreversible
(an unresolved `contradiction`, `distinct`, `underdetermined`) never reaches
the gate at all.

*Specialization's `refines:` write is retained UNCONDITIONAL* (it has had no
gate since athenaeum#715 shipped the comparator — `_apply_specialization`
never consults the new key, and
`tests/test_verdict_effects.py::TestEF6SpecializationWritesRefines` pins
that), and *supersession's own auto-apply decision belongs entirely to
`athenaeum.supersession` under athenaeum#715's own conditions* — this module
only records what it decided. Only the `duplicate` branch is actually gated
by the new key today.

*Cross-lane gap, reported rather than built around hastily:* the `duplicate`
branch's two-gate AUTHORIZATION check (operator opt-in + fresh basis) is
fully implemented and tested, but this module does not itself perform the
fold WRITE when authorized — the fold-write primitive (tombstone + inbound
link rewrite + a reversible merge-provenance record) lives in
`athenaeum.pending_merges`, which `athenaeum.verdict_effects`'s own module
docstring states it does not import, and which has no standalone,
non-human-approval entry point today (only the `PendingMerge` flow via
`resolve_merge`, which requires a mandatory `confidence`/draft body this
module is banned from fabricating). Duplicating that write path's
git-recoverability safety gate here would be a real regression risk done
hastily. An authorized duplicate verdict therefore still falls back to the
existing evidence-plus-queue behavior, with the authorization recorded in
`EffectResult.details` so the gap is visible on every call rather than
hidden. Wiring the actual write is a follow-up, not a silent no-op.

**Repair-debt instrumentation.** Surfaced on `athenaeum status`
(`StatusInfo["repair_debt"]`, populated in `src/athenaeum/status.py`), not
the per-run run-summary log: these are standing, cumulative corpus-state
counters (how much reversible-operation debt currently exists), not a
per-invocation phase timing the run-summary ledger's `{phase: {secs,
calls, ...}}` shape is built around. Three counters: `auto_applied_folds`
(a live count over the merge-provenance ledger's `write_kind ==
"fold-into-existing" and auto_applied == true` records — real today via the
pre-existing T2 reasoning-tier auto-finalize path even though this issue's
own comparator-driven auto-fold does not yet execute, per the gap above),
and `unfold_direct` / `unfold_queued` (persisted by `athenaeum.unfold` in a
small cache-dir sidecar, mirroring `athenaeum.zero_yield`'s state-file
convention), from which the queued-fraction is derived with both the
numerator and the denominator present rather than only a ratio.

**Known limitation — existing folded/merged pages are not retroactively
migrated.** Every fold applied BEFORE this issue landed used the prior
DELETE-based write path: the source page is gone from disk, not tombstoned,
and no merge-provenance record for it carries the fields `athenaeum.unfold`
needs (`folded_sources` / `links_rewritten` / `canonical_content_hash`).
There is no code path — in this issue or otherwise — that can resurrect a
deleted observation's original text from a hash or from nothing; pretending
a migration could do so would be worse than naming the gap. A prior merge's
provenance record is readable (`athenaeum.merge_provenance.read_merge_provenance`)
and tells you THAT a page was folded away and roughly when, but not what it
said. A follow-up issue has been filed to decide what, if anything, should
be done for that population (see the lane report for this issue for the
exact title/body filed).
