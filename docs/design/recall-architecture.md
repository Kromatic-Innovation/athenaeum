# Recall architecture

**Status:** IMPLEMENTED. Describes the shipped recall pipeline and its load-bearing invariants (`athenaeum.claude_code_adapter` is the `UserPromptSubmit` hook).

How the UserPromptSubmit hook surfaces wiki context — the hybrid FTS5 + vector pipeline, the optional LLM query-topic preprocessor, and the load-bearing invariants that a future "simplification" must not remove.

## Pipeline

```
┌─────────────────┐    ┌──────────────────┐    ┌────────────┐    ┌───────────┐
│ UserPromptSubmit│ -> │ query-topics     │ -> │ FTS5 + vec │ -> │ injected  │
│  (raw prompt)   │    │ (Haiku, optional)│    │ hybrid     │    │ context   │
└─────────────────┘    └──────────────────┘    └────────────┘    └───────────┘
                              │
                              ▼ (any failure)
                       regex + stopword
                       fallback extractor
```

1. **Source config.** `~/.cache/athenaeum/config.env` is sourced under `set -a` / `set +a` so that `ANTHROPIC_API_KEY` propagates to child processes. Without `set -a`, the LLM topic extractor silently runs without its key.

2. **Query-topic extraction (optional, LLM).** `athenaeum query-topics "$PROMPT" --timeout 3` calls a cheap Haiku classifier that returns a JSON array of substantive topics, ignoring meta-instructions like "quote verbatim" or "don't call tools". On any failure (missing CLI, missing API key, timeout, bad JSON), the hook falls back silently to a regex + stopword extractor.

3. **Hybrid search.**
   - **FTS5** (`wiki-index.db`) — lowercased-and-phrase-quoted OR query, top 3 by BM25 rank, excluding session-seen filenames. **No tier predicate** (issue athenaeum#1345 / athenaeum#1513 — see "Push-token budget, and the tier gate that was removed" below).
   - **Vector** (`wiki-vectors/`, runs when `SEARCH_BACKEND=vector`) — embeds the *concatenated topics* (not the raw prompt; meta-instructions drift the embedding), queries chromadb, returns top 3.
   - **Merge** — FTS5 first, then vector, dedupe by filename, cap at 3.

4. **Enforce the push-token budget (issue athenaeum#1120).** An `awk` pass
   over the merged, deduped, rank-ordered candidates greedily packs them
   into `PUSH_TOKEN_BUDGET` tokens (same `1200` default and env-over-yaml
   precedence as `athenaeum.recall_settings.resolve_push_token_budget`), skipping —
   never truncating — a candidate that would exceed it. See "Push-token
   budget, and the tier gate that was removed" below for the full seam.

5. **Session dedup.** `/tmp/knowledge-seen-${SESSION_ID}` accumulates already-surfaced filenames across turns.

6. **Emit.** `{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":"..."}}`. A flat `{"additionalContext":...}` payload is silently ignored by Claude Code.

## Push-token budget, and the tier gate that was removed (issues athenaeum#1120 → athenaeum#1345 → athenaeum#1513)

> **Read this first.** The hot-tier FILTER described below is **gone**.
> Issue athenaeum#1345 decided it out ("the push path ranks on relevance
> alone — no tier-based inclusion, no tier-based exclusion, no tier term
> in ranking, not as a filter, a weight, a multiplier, or an additive
> nudge"); athenaeum#1513 removed it from this hook after the workspace
> de-vendored the recall hook and the gate reached production.
>
> It excluded 96.5% of the real corpus — 892 hot of 25,505 pages, with
> `principle`/`preference`/`auto-memory` the entire hot pool and **zero**
> of 17,265 `person` pages reachable. Its failure mode was silent
> SUBSTITUTION, not silence: in 10 of 12 sampled queries it still
> returned three hits, just materially worse ones.
>
> `memory_tier` survived the gate's removal as a recorded-but-unenforced
> field, specifically so the mix shifting off 3.5% hot would be
> observable. **It was observed** (athenaeum#1560: on the gated
> `sidecar` path, 98 hot / 0 warm before the fix's deploy instant, 66 hot
> / 1824 warm after), **and issue athenaeum#1514 then retired the whole
> tier vocabulary** — the index column (schema v5), the envelope field
> (sidecar schema v2), the telemetry field, the `**Tier:**` recall
> header, and the `athenaeum.memory_tiers` module itself. The
> frontmatter key is left on disk, orphaned and unread; see
> [retention](../modules/retention.md#retired-memory-tiers-athenaeummemory_tiers).
> The invariant is pinned by `tests/test_shell_hooks.py`
> (`test_gate_removal_returns_the_true_bm25_top3`,
> `test_index_carries_no_tier_column_so_no_gate_is_expressible`,
> `test_no_tier_predicate_survives_on_either_surface`) and, on the
> converged core, by `tests/test_context_core.py`.
>
> **The push-token budget in this section is unaffected and still
> current.** The rest of the section is retained as the design record for
> how the tier verdict came to be index-carried — that mechanism still
> serves the render and the telemetry — with the filter itself struck.

**Relevance-bounded cap (issue athenaeum#1783).** The fixed `head -3`/`LIMIT
3` this section used to describe is also gone, replaced on both surfaces —
this hook and the MCP `recall` tool — by one shared rule
(`athenaeum.search.apply_relevance_cap`): emit every hit that already
cleared the configured relevance floor, up to a hard ceiling
(`athenaeum.recall_settings.resolve_recall_cap_ceiling`, derived from the largest
`aggregation`-class answer set in the eval corpus rather than picked by
argument), and when candidates fall past the ceiling, emit one overflow
breadcrumb line naming how many were withheld and what entity types they
were — never silently, and folding in any candidate the push-token budget
above separately skipped. The overflow wording lives in a packaged prompt
file (`src/athenaeum/prompts/recall_overflow_breadcrumb.md`), not in awk,
per this workspace's prompt-text-is-content policy. On the FTS5-only path
this hook documents a `<50ms` contract for, the ceiling cut and the
withheld tally run entirely in SQL/awk — no Python interpreter is spawned
to do it, exactly as the relevance floor above already does not apply
there.

**An unmatched-names line on the explicit `recall` tool (issue athenaeum#3033).**
A vector backend always returns its nearest neighbours, so a query about a
person or client the store has never heard of still gets five pages back, and
nothing in them says the name is absent. On the 2026-11-20 native-memory grid
the agent searched the full name, the surname and the given name before it
said it did not know. When a capitalised query word appears on none of the
pages shown, the MCP `recall` tool now appends one line saying so
(`athenaeum.recall_overflow.unmatched_name_terms` decides, the wording lives in
`src/athenaeum/prompts/recall_unmatched_names_breadcrumb.md`). The check is over
the rendered result text, so it only states a fact about what was shown. It is
not added on the unprompted push path. It does not catch a topic query
("parental leave policy") whose words do appear on distractor pages. The
replay and projection are in
`docs/measurements/abstention-cost-2026-11-21.md`.

**One resolver per setting, no per-surface defaults (issue athenaeum#2458).**
Both of this section's configured values resolve in exactly one place, and
every read surface calls it rather than carrying a default of its own:

| Setting | Resolver | Precedence |
|---|---|---|
| which backend answers | `athenaeum.recall_settings.resolve_search_backend` | yaml `search_backend` > shipped default (`vector`) |
| the push-path ceiling | `athenaeum.recall_settings.resolve_recall_cap_ceiling` | `ATHENAEUM_RECALL_CAP_CEILING` env > `recall.cap.ceiling` yaml > `RECALL_CAP_CEILING_DEFAULT` |

The surfaces are the `recall` CLI, the MCP `recall` tool and its `serve`
wiring, `athenaeum context`, `athenaeum codex-context` and the Codex Tier-2
adapter, the Claude Code `UserPromptSubmit` adapter, `reindex`/`session-end`,
`doctor`, and `examples/claude-code/session-start-recall.sh`. Each used to
answer with a local default — `fts5` on the sidecar and Codex paths, an inline
`.get("search_backend", "fts5")` on about ten others whose fallback fired for
any config dict that had not come from `load_config`, and the bare ceiling
constant in the Codex adapter — so one query could be ranked three different
ways depending on who asked. A grep for `get("search_backend"` in `src/` now
finds only `resolve_search_backend`'s own body, which is the invariant that
keeps it that way.

Two details that look like exceptions and are not. First, an explicit
`--backend` (or an explicit `n`/`--n`) still wins over the resolved value: the
resolvers answer "what is configured", not "what this call must use". Second,
`session-start-recall.sh` caches the resolved values into `config.env` under
the hook-local names `SEARCH_BACKEND` and `RECALL_CAP_CEILING`, and caches the
**yaml** ceiling only — `ATHENAEUM_RECALL_CAP_CEILING` is dropped from that
subprocess before the resolver runs, so a runtime override is never baked into
a session-long cache. The per-turn adapter applies the override instead, by
handing the cached line back to the same resolver in the yaml position.

**The packaged adapter carries it too, from one Python renderer (issue
athenaeum#1905).** The paragraph above described two implementations of one
rule: a Python one behind `recall`, and an awk one inside
`user-prompt-recall.sh`. Issues athenaeum#1361/athenaeum#1887 then made
`athenaeum.claude_code_adapter` the shipped `UserPromptSubmit` hook, the awk
half stopped running, and the per-turn push path lost the overflow line
without anything failing — athenaeum#1894 measured it as
`push_breadcrumb_pull` dropping from 80.0% to 70.5% against the 2026-09-19
shell-hook reading. The notice now comes from `athenaeum.context`, the
agent-neutral core both the adapter and `athenaeum context` call, which
widens each backend's fetch to `CANDIDATE_WINDOW` (15, the same width as
`athenaeum.recall_service._HYBRID_CANDIDATE_POOL` and the shell hook's own
`WINDOW`), caps back to the ceiling, tallies cap-withheld and
budget-withheld candidates into one `{type: count}` map, and renders the
line through `athenaeum.recall_overflow` — the module the MCP surface now
also renders through, so the wording and the ordering have exactly one
implementation instead of three.

Four differences between the adapter's breadcrumb and the retired shell
hook's are known, intended, and out of athenaeum#1905's scope; they are
stated here rather than left to be rediscovered as bugs.

1. The shell hook's `additionalContext` always ends with a trailing newline
   (its `$MATCHES` accumulator terminates every bullet); the adapter's does
   not. Present on every probe, overflow or not.
2. The shell hook emits a bare `  - ` line ahead of the notice, because
   splitting the `__ATHENAEUM_OVERFLOW__` sentinel off `$RESULTS` leaves a
   trailing newline its render loop then reads as one more (empty) record —
   a defect in a hook whose removal is athenaeum#1363's, not behaviour worth
   reproducing.
3. The two candidate WINDOWS can differ below the rendered top-N. Each hook
   builds its own query terms and runs its own vector leg, so two hooks that
   render an identical bullet list can still have fetched different tails,
   and therefore withheld different candidates. Measured on GitHub Actions
   (2026-09-26, vector backend live): probe `confidentiality_rule` rendered
   the same seven bullets on both sides while the shell reported `at least
   18` withheld and the adapter `at least 19`, with a different type mix.
4. The shell hook applies a relevance floor (issue athenaeum#1665) the core
   does not. Inactive on the default config — `resolve_recall_relevance_floor`
   returns `None` for both backends, so it is not what difference 3 measured
   — but a configured floor would widen that gap further.

`tests/evals/test_adapter_overflow_breadcrumb_1905.py` therefore pins what
can honestly be pinned end to end: wherever the shell hook says candidates
were withheld, the adapter must say so too, and the string it emits must be
byte-identical to what `athenaeum.recall_overflow` renders from the packaged
template. The arithmetic itself — which candidates are withheld, by which
rule, and how the count and breakdown render — is pinned deterministically
and in-process by `tests/test_context_overflow_1905.py`.

Before this issue, `user-prompt-recall.sh` queried FTS5 directly and never
called `recall_search` — so unprompted recall never saw the `hot`-tier
filter or the `push_budget.tokens_per_turn` budget that issue athenaeum#718 /
PR athenaeum#1117 built for the *prompted* path. `push_budget.tokens_per_turn` was a
real, tested dial nothing unprompted actually turned.

**Seam decision: index-carried tier verdict + shell-native budget
enforcement, not a thin-CLI wrapper.** Measured on a representative box:
`sqlite3 :memory: "select 1;"` costs 1-3ms and bare `python3` startup
~12ms, but `import athenaeum.mcp_server` (what `recall_search` needs) costs
~360-400ms warm and ~1090ms cold, and `athenaeum --help` (full CLI dispatch)
~385-450ms. A thin-CLI-wrapper seam would therefore cost ~360-450ms on
EVERY turn of EVERY session — an ~8-10x regression against this hook's
documented `<50ms` FTS5-only contract. Rejected on that measurement.

> **SUPERSEDED 2026-10 (athenaeum#1361 cutover, athenaeum#1363
> de-forking).** The thin-wrapper shape this paragraph argued against is
> what shipped: `user-prompt-recall.sh` is now a 13-line executable-shell
> launcher that `exec`s the packaged `athenaeum.claude_code_adapter`
> (console script `athenaeum-claude-hook`, falling back to `python3 -m
> athenaeum.claude_code_adapter`), which is now the per-turn path. The
> Python-startup-cost measurement above was not wrong — the per-turn path
> now pays it on every turn — it was simply outweighed by the cost of two
> hand-maintained implementations drifting (see the breadcrumb-parity
> discussion above). The shell-native budget-enforcement half of the
> rejected decision did **not** get carried over by shipping the
> thin-CLI shape either: the adapter never passes `budget=` into the
> core, so `ATHENAEUM_PUSH_TOKEN_BUDGET` / `push_budget.tokens_per_turn`
> are inert on the per-turn sidecar path today. That gap is open and
> pinned strict-xfail by
> `tests/test_shell_hooks.py::TestRetiredShellParityGaps`, not silently
> dropped.

**Duplication is minimized deliberately, and stated plainly rather than
hidden:**

- The tier model was NOT reimplemented in shell.
  `memory_tiers.resolve_tier` ran once, at index-build time
  (`athenaeum.search.FTS5Backend._row_for`), and its verdict was stored in
  the FTS5 index (`memory_tier UNINDEXED` column, schema 3 -> 4); the hook
  just read that column. That is the SAME established pattern `audience`
  (athenaeum#312, schema v2) and `type` (athenaeum#964, schema v3 — both
  still current) use, so shell/SQL can read a Python-resolved verdict
  without starting Python. **The hook read the tier column with `WHERE
  memory_tier = 'hot'` until athenaeum#1513, then into the SELECT list
  only; issue athenaeum#1514 dropped the column (schema v5) and the hook
  no longer names it at all.**
- The ONLY duplicated surface is (a) the greedy budget-accumulation loop
  and (b) the token estimator, `athenaeum.push_metrics.estimate_tokens` =
  `max(0, len(text) // 4)` — a single arithmetic expression, expressed in
  `awk` as `int(length(block) / 4)`.
- **There is no tier or coordinate-fit weighting anywhere in push
  selection (issue athenaeum#1353).** `athenaeum.memory_tiers` used to carry
  a tier-weighted `push_score` formula and a `select_for_push` function,
  but neither had a production caller and both were deleted (the module
  itself followed in athenaeum#1514); push
  selection is plain relevance order, budget-packed, everywhere it
  happens — `athenaeum.context._apply_budget` for the agent-neutral
  sidecar core, and this hook's own greedy budget loop below, which
  mirrors that packing behavior directly (not a tier/coordinate-fit
  formula, so there was never anything to reimplement on that axis).

**Legacy-DB safety.** A DB built by an older athenaeum can predate a
column the hook names; selecting it would raise
`sqlite3.OperationalError`, which the hook's own `2>/dev/null || echo ""`
would otherwise swallow into a silent zero-recall until the index happens
to be rebuilt. The hook probes `PRAGMA table_info(wiki)` for such a column
first and falls back to a query naming a literal `''` in its place — today
that applies to `description` (athenaeum#1344).

The `memory_tier` column had the same guard until athenaeum#1514 removed
the column itself. Note the asymmetry that made removal the simpler
direction: a SELECT that does not name a column works against a DB that
has it AND one that does not, so a REMOVAL needs no probe — only an
ADDITION ever did. The schema-version bump (4 -> 5) still force-rebuilds a
stale index, because an existing v4 table has one more column than the
build path now inserts.

**`session-start-recall.sh` was also checked for this gap and is
unaffected (AC2).** It writes stderr diagnostics only and emits no
`hookSpecificOutput`/`additionalContext` at all, so it is not an
unprompted-push path — it is the writer for the FTS5 index and for
`PUSH_TOKEN_BUDGET` in `config.env`. The FTS5 index is still read on the
per-turn path (today, by the packaged adapter `user-prompt-recall.sh`
launches); `PUSH_TOKEN_BUDGET` is written but, per the SUPERSEDED note
above (athenaeum#1363), no longer read by that path.

## Why hybrid — and why both layers are load-bearing

**FTS5 alone** is fragile on synonym or paraphrase queries. Asking about "iterative feedback loops" won't match the wiki page titled "Innovation Accounting" because there's no lexical overlap.

**Vector alone** is fragile on short proper-noun queries. Concrete failure:

> Query: `"Return Path"`
> Nearest vector neighbour: `reference_local_paths.md`
> Distance from the actual entity page: larger than the collision

Short strings are dominated by their common-word components. Out-of-the-box sentence embeddings place "Return Path" closer to `local paths` (sharing "path") than to the sparse entity page for the company "Return Path". FTS5 phrase match on `"return path"` resolves this trivially — no embedding can out-match a literal phrase hit.

**Conclusion:** the hybrid merge is not defence-in-depth. **Each backend rescues a class of queries the other handles poorly.** Removing either collapses recall on its rescue class. When `SEARCH_BACKEND=vector`, the example SessionStart hook still builds FTS5 as a secondary index for the same reason — FTS5 rebuild is ~1s on a 3k-page wiki, cheap next to vector's ~45s.

## Why the LLM preprocessor exists

The regex+stopword fallback extractor sorts words alphabetically and takes the first 8. On a meta-heavy prompt like

> *"Without calling any tools, quote the block about Return Path verbatim."*

the word `return` lands 10th alphabetically and gets dropped. Vector embedding of the raw prompt drifts toward *"without tools / quote / verbatim"* — hook/tooling pages, not entities.

The LLM preprocessor returns `["Return Path"]`, ignoring the meta-wrapper, and both backends then land correctly. It's a cheap Haiku call (~200ms) with a 3s timeout and silent fallback.

## ANTHROPIC_API_KEY bootstrap (SessionStart)

Claude Code authenticates with `CLAUDE_CODE_OAUTH_TOKEN` (starts `sk-ant-o`), scoped to its inference endpoint. Passing that token to the general Anthropic Messages API returns:

```
401 OAuth authentication is currently not supported
```

So the LLM preprocessor needs a real console API key, which it reads from `ANTHROPIC_API_KEY` (or no key at all under `llm.provider: claude-cli`). The reference `session-start-recall.sh` uses, in order: a key already exported in its environment; a cached line in `~/.cache/athenaeum/config.env`; and only then, as an opt-in, a 1Password fetch. It runs `op` for a credential only when all of these hold (athenaeum#2193):

- the key is not already exported, AND nothing is cached in `config.env` for it (or `ATHENAEUM_OP_REFRESH=1` forces a re-fetch over a cached line), AND
- `op` is on `PATH`, AND
- `OP_SERVICE_ACCOUNT_TOKEN` is set, OR the operator opted in with `ATHENAEUM_OP_INTERACTIVE=1`

Each `op read` is bounded by `ATHENAEUM_OP_TIMEOUT_SECONDS` (default 10) and, unless `ATHENAEUM_OP_INTERACTIVE=1`, runs with `OP_LOAD_DESKTOP_APP_SETTINGS=false` and `OP_BIOMETRIC_UNLOCK_ENABLED=false`. The item path defaults are overridable via `ATHENAEUM_OP_KEY_PATH` / `ATHENAEUM_OP_JEV_KEY_PATH`; athenaeum#2205 plans to replace them with a generic credential command. A fetched key is cached in `config.env` with `0600` perms. Every failure mode is silent — the recall hook then degrades to the regex fallback. User-facing setup, including using any secret manager instead of `op`, lives in the "Supplying an API key" section of [`examples/claude-code/README.md`](../../examples/claude-code/README.md#supplying-an-api-key).

**On-disk exposure (athenaeum#1179).** The key is cached in *plaintext*, not
encrypted — `0600` restricts it to the owning OS user, it does not protect it
from another process running as that same user, and it is not cleared
between sessions. `session-start-recall.sh` guarantees `~/.cache/athenaeum`
is `0700` and `config.env` is `0600` on **every** run, regardless of the
file's prior mode (an explicit `chmod` after each write, not just the
process `umask` at creation time — see the "Re-assert the file mode" comment
in the script), and this is asserted by
`tests/test_shell_hooks.py::TestSessionStartRecall::test_preexisting_loose_permissions_are_hardened`.
True zero-disk sourcing (reading from 1Password on every invocation instead
of caching) was considered and rejected for the per-turn hooks: unlike
`session-start-recall.sh` (once per session), `user-prompt-recall.sh` and
`rebuild-index.sh` run as a fresh process on every turn / rebuild, so an
env var exported in one process is not visible to the next — only a file on
disk is. Shelling out to `op read` on every turn would add a 1Password CLI
round-trip (and its own failure modes: session lock, vault re-auth) to the
hot per-turn path this pipeline is designed to keep cheap. The cache is the
accepted, reversible trade-off; the residual exposure is the plaintext file
itself, mitigated to owner-only-readable, not eliminated.

## Failure modes and diagnostics

| Symptom | First check |
|---|---|
| Recall misses proper noun in meta-heavy prompt | `grep ANTHROPIC_API_KEY ~/.cache/athenaeum/config.env` — if missing, `op whoami` |
| Hook runs but model never references the injection | Shape mismatch — output must be `{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit",...}}`, not flat `{"additionalContext":...}` |
| Short entity name returns unrelated page | Vector collision — verify the FTS5 db exists and is being merged first |
| LLM extraction returns `[]` every time | `set -a` / `set +a` missing around `source config.env` — var not exported to child process |
| `athenaeum query-topics` hangs | 3s timeout should kick in; if not, check `ATHENAEUM_PYTHON` points to an env with the athenaeum CLI |

## Recall hit header (provenance/context) — athenaeum#325

Each `recall` hit renders a compact metadata header so a consuming agent can
judge a fact's **trust and currency without opening the page**. The header is
built at render time from the hit's FRESH on-disk frontmatter (the same `fm`
dict the athenaeum#312 Layer-C audience re-check already reads — no index change, no
reindex), and sits between the `**Tags:**` line and the snippet:

```
Deploy target (score: 12.3)
**Path:** wiki/deploy-target.md
**Source:** user-stated (2026-04-10) · **Updated:** 2026-06-30 · **Valid:** 2026-04-01 → open
**Status:** contradiction-flagged (see _pending_questions.md)

<snippet>
```

Fields:

| Field | Source frontmatter | Rendered when |
|---|---|---|
| `**Source:**` | `source_type` + the date part of `source_ref` (falling back to `created`) | `source_type` is a non-default, in-vocabulary origin (`user-stated` / `external` / `document`). The default `inferred` — and an absent/typo'd value — render nothing. |
| `**Updated:**` | `updated` (date part) | `updated` is present. |
| `**Valid:**` | `valid_from` → `valid_until` (via the shared `validity_bound_str` renderer; `open` for a missing bound) | EITHER `valid_from` or `valid_until` is present. |
| `**Status:**` | `status: contradiction-flagged` OR `contradictions_detected: true` | the page is contradiction-flagged. Points the reader at `_pending_questions.md`. |

`Source:`/`Updated:`/`Valid:` share ONE `·`-joined line; `Status:` is a second
line. Header is capped at ~2 lines per hit.

**Omit-at-default rule.** Every field is omitted at its default, so an
uncontested, unscoped page adds at most one extra line (usually just
`**Updated:**`). A page with NONE of source/updated/valid/status renders
exactly the pre-athenaeum#325 output — `**Tags:**`, blank line, snippet — with no blank
metadata line. There is never an empty `**Source:**`/`**Valid:**` segment.

**Why the `Status:` line is load-bearing.** Silently returning one side of a
contradiction-flagged pair — with no signal that the fact is disputed — is the
exact failure this header prevents. The `Status:` line is the reader's cue to
consult the pending-question queue before trusting the snippet.

## Currency-aware ranking and decay buckets (athenaeum#904)

A page may declare `bucket: daily | weekly | durable` (optionally alongside
a suggested `valid_until`) — see `docs/design/provenance-shape.md` §8.8 for the
full frontmatter contract. Recall uses it for exactly one thing: an EXPIRED
`bucket: daily` page is reordered to the bottom of the result set it would
already have occupied, rather than ranking equally alongside current
facts — `recall_service._reorder_hits_by_currency` runs a stable partition over
the hits a backend already selected (never widening the candidate pool,
never dropping a hit). `weekly` / `durable` / unbucketed pages are
untouched, so a corpus with no `bucket:` anywhere sees byte-identical
output to before this feature existed.

Pass `recall(..., history=True)` (or the MCP tool's `history` parameter) to
skip the reorder for one call and get plain relevance order — the
conservative, explicit opt-in for "I am asking about the past, not the
current state." No query-text keyword inference, no LLM intent
classification: both would risk misfiring in either direction, and the
issue's own scope forbids an LLM anywhere near the expiry decision.

An expired `bucket: daily` page stays *findable* in ordinary (non-history)
recall too — it does not disappear, it just ranks lower. This required a
small divergence from the pre-existing "expired claims are hard-filtered by
default" behavior (`docs/design/provenance-shape.md` §8.3):
`athenaeum.search._is_recall_inactive` is a recall-scoped sibling of
`athenaeum.models.is_inactive_memory` that exempts an expired
`bucket: daily` page from that hard filter (every other case — a
superseded/deprecated page, an expired non-daily page — behaves exactly as
before). The C3 merge-compile's own member-activeness check is deliberately
untouched by this: an expired daily-bucket raw member still stops
contributing to the compiled page, which is what makes a rapidly-rewritten
status page collapse to its latest value instead of accumulating stale
content.

The wiki itself never grows an in-tree "archived" marker page for this —
`athenaeum decay-sweep` (`athenaeum.decay_sweep`) periodically `git rm`s an
expired `bucket: daily` page from the live tree (never `weekly`/`durable`/
unbucketed), after copying it to the shared undo area: it is recoverable within the undo
window (`librarian.undo_window_days`), or through the storage medium after it (on a git
store, from git history). Dry-run by default. Every
archived page also gets a
durable sweep-ledger record (`wiki/_decay_sweep_records.jsonl`, a store ledger
since athenaeum#3662, never a page of the corpus) — which page, why, when, and the recovering commit SHA —
and the sweep refuses to archive at all if that ledger write fails (issue
athenaeum#969).

**The expired-`daily` exemption is the SOLE exemption from the fail-closed
expiry filter (issue athenaeum#969).** `_is_recall_inactive`'s divergence
from `is_inactive_memory`, above, is scoped to exactly one condition —
`bucket: daily` AND expired — and nothing else. Every other case the §8.3
"currently-valid-by-default" filter governs (`docs/design/provenance-shape.md`
§8.3) — a superseded/deprecated page, an expired `weekly`/`durable`/
unbucketed page — stays hard-excluded exactly as before. There is no second
carve-out anywhere in the recall path; a future one needs its own issue and
its own review of this invariant, not a quiet extension of this one.

**Swept ≠ cold.** Do not conflate this section's sweep with the memory
model's planned cold tier (`embedded: false`, the storage-adapter
`corpus_policy` bit — `docs/extending/whole-store-adapter-design.md` §8 "Surface 1").
A COLD page stays on disk in the live wiki tree: it is excluded from the
FTS5/vector index, but it remains reachable through `KeywordBackend`'s
full-corpus scan (`cheap_local_scan` — a deep-recall path that does not
depend on the index). A SWEPT page has been `git rm`'d out of the live tree
entirely (above): it has no recall path at all, indexed or not — the only
way back is `git show`/`git log` against the recovering commit the sweep
ledger records, never a `recall()` call of any kind.

## Handle-shaped queries — exact reverse lookup, not similarity search (athenaeum#907)

A query that is **handle-shaped** — a bare address (`alex@example.org`), or a
registry handle framed as a question ("who owns kromatic.example?", "is this
address still current?") — never reaches the FTS5/vector/keyword pipeline
above. `athenaeum.identity_resolution.resolve_handle_query` answers it by
exact reverse lookup instead, and both `recall` entry points
(`recall_service.recall_search`, `athenaeum recall` / `_cmd_query.cmd_recall`)
call that one resolver rather than each re-deriving it.

Detection is deliberately conservative: exactly one email-shaped token in the
query, or the whole query (framing stripped) exactly matching an existing
`registry.json` handle value. Anything else is not handle-shaped and falls
through to the pipeline above completely unchanged — same output as if this
feature did not exist.

An email-shaped query is looked up in the excluded contact store first. When
the store holds no record for the address, the walk falls back to
`registry.json` handle values, then to addresses in the bodies of
`type: person` pages (athenaeum#2714). A company or meeting page that only
mentions an address never resolves it.
Body addresses come from `registry-body-emails-<root hash>.json`, a sidecar (one per
knowledge root, athenaeum#4046) that
`athenaeum registry` writes in the same build, as a private (`0600`) file in the cache
directory rather than beside `registry.json` (athenaeum#3477), so it is rebuilt on each
machine: it maps
a sha256 of the lowercased address to `[uid, filename]` pairs, so it stores
no raw address and a query never scans page bodies. Each candidate page is
re-read to confirm it still carries the address. One matching page resolves;
several return `candidate_uids` with `reason: ambiguous`; none keeps
`reason: no-match`. A corpus without the sidecar (never rebuilt since it was
introduced) answers exactly as before. Matching is exact; `.co` and `.com`
are different addresses.

The response is a JSON document (`json.dumps(..., indent=2, sort_keys=True)`,
nothing else) carrying the person's `uid`, `display_name`, `entity_class`, and
per-value fact fields — usage/provenance classification, bounce history,
validity dates. Excluded values are gated by `include_sensitive` exactly as they are
elsewhere in `recall`, and the excluded-surface lookup runs strictly after the
same audience and `recallable` drops documented below.

**Facts only, never an eligibility predicate.** This is a boundary, not an
implementation detail: the response never carries `outreach_eligible` or
anything shaped like "may this address be used to contact them" — that
decision is the caller's own policy, applied over the facts this module
returns. Access control (who may set `include_sensitive`, or call `recall` at all) is
a separate, deferred question (athenaeum#864); this module implements
neither.

## Type filter, config-derived tool schema, and entity-class discovery (athenaeum#964)

`recall` (the MCP tool and the `athenaeum recall` CLI) accepts an optional
**`type`** filter that narrows the search to one or more entity classes (a
page's `type:`). It is the alternative to a per-kind API (a `people`
endpoint, a `companies` endpoint, ...) — one generalizable argument instead
of a proliferating set of typed interfaces, matching the ratified
`athenaeum-one-ladder-no-typed-interfaces` position already applied to the
resolve/read half of the interface (athenaeum#883/#885/#886).

**Contract:**

- Omitting `type` (the default, `None`) searches every class — byte-identical
  to the pre-athenaeum#964 behavior.
- The value is an **opaque, operator-defined string** — it is NEVER validated
  against `wiki/_schema/types.md`. A corpus can carry a class that isn't
  declared there at all (`auto-memory` is exactly such a class on the live
  corpus, per the issue's own evidence), and a filter on it still works.
- An unrecognized value does NOT error and does NOT read as a silent "nothing
  matched": the response names the deployment's actual entity classes
  alongside the empty result, so a typo is always diagnosable from the
  response itself.
- The predicate is pushed **INSIDE** every backend's query — before
  ranking/top-k is selected, never post-filtered on the result list — the
  same rule athenaeum#312's `caller_audience` predicate already follows. A backend
  that only post-filtered would silently return too few (or wrongly-ranked)
  results once a filtered class fell outside the unfiltered top-k.

**Per-backend implementation:**

| Backend | Storage | Predicate |
|---|---|---|
| `keyword` | none (scans frontmatter live) | checked before scoring, so a non-matching page never enters the candidate list |
| `fts5` | a `type UNINDEXED` column (same shape as the existing `audience` column) | `AND type IN (...)` in the `WHERE` clause, before `ORDER BY rank LIMIT` |
| `vector` | a `type` key in chromadb metadata | a native `where=` clause, composed with the existing `filename` exclusion via `$and` so a call passing both honors both |

**Frontmatter precedence.** `type` appears both top-level (`type: person`,
the documented shape) and, on some pages, nested under `metadata:`
(`metadata: {type: person}`). `athenaeum.models.resolve_page_type` is the
ONE place this precedence is decided — top-level wins, `metadata.type` is
the fallback — and every `type`-column/metadata writer (FTS5's `_row_for`,
the vector backend's `_add_records`) and the entity-class resolver all call
it, so a page authored either way is found identically by every backend.

**Index rebuild.** Because the athenaeum#370 stat pre-filter skips re-reading an
unchanged file's frontmatter, adding a filterable field to the metadata
contract does not "just work" on the next ordinary incremental build — an
untouched page would silently keep serving its old (type-less) metadata
forever. Both indexed backends carry a metadata-schema version stamp checked
before every incremental build: FTS5 reuses its existing
`_SCHEMA_VERSION`/`PRAGMA user_version` mechanism (bumped 2 → 3); the vector
backend gained an equivalent `metadata_schema_version` manifest key (new at
2). A mismatch — including a pre-athenaeum#964 manifest carrying no such key at
all — forces a FULL rebuild rather than being incrementally reused, so every
page picks up the new column/key exactly once. The operator's own ratified
direction for this migration: *"I genuinely don't care if we have to
rebuild ... plan for the long term and generalized use case"* — a full
rebuild is CPU-only (the embedding model runs locally, no API spend) and is
the sanctioned migration path, not a fallback.

**Full-rebuild wall time — PENDING host-side measurement.** The issue asks
for a measured (not predicted) full-rebuild wall time on the live corpus
(22,797 wiki pages at the time the issue was filed) on the vector backend.
This PR was built in a sandboxed lane with no access to the operator's real
`~/knowledge` corpus and no network egress to chromadb's embedding-model
download endpoint, so that measurement could not be produced here — a
fabricated number would be worse than an honest gap. Run once, post-merge,
against the live corpus:

```
time athenaeum reindex --full --backend vector
```

and replace this paragraph with the observed wall time.

**Related-record identity.** Each recall hit now always renders `**Uid:**`
and `**Type:**` (unlike the omit-at-default athenaeum#325 header — "go dig
further" is the point, so these are never hidden), plus a `**Links:**` line
listing the page's outbound `[[wikilink]]` targets when it has any (omitted
entirely when it has none). This closes the identity gap the issue's own
evidence named: previously the only way to reach `read_entity` from a hit was
to string-parse the `<uid>-<slug>.md` filename. Inbound backlinks are
explicitly OUT of scope — serving them needs a new index this issue does not
build; see the issue's own "Out of scope" section.

**Parent/sub-page relation lines (athenaeum#2538, slice R2 of this design).**
Built on the first-class parent/child relation athenaeum#2535 added
(`athenaeum.page_relations`): a recall hit on a child additionally renders a
`**Parent:** <uid> — <Name>` line read off its `parent:` key; a hit on a
parent renders a `**Sub-pages:** <uid> — <Name>, ...` line from its `related`
child rows, capped at a configurable number
(`athenaeum.recall_settings.resolve_recall_sub_pages_cap`) with a count of the
remainder. Both lines are rendered by `recall_service._render_relation_lines`,
next to `_render_outbound_links`, and resolve names through the SAME
per-call `_LinkNameIndex` the Links line already uses — so a call whose hits
carry no relation touches the filesystem no more than it did before this
slice (laziness parity). Both lines pass through the identical audience/
policy predicate the hit itself passed (`_relation_target_visible`) —
applied BEFORE the Sub-pages remainder count is computed, so a sub-page a
restricted caller may not see is neither named nor counted; the count can
never leak a withheld page's existence. A uid named on either line is
dropped from the same hit's `**Links:**` line so it is never repeated.
Ranking and the hit set are untouched — this slice only adds rendered lines
to an already-selected hit; a sub-page is never pulled into the result list
on its own (explicitly out of scope per the issue).

A page whose relation is `via: split` (the oversize-page-split machinery,
`tiers.py:_build_split_child_pages`) is additionally hidden from
`enumerate_entities`, `entity_schema`'s page counts, and (historically)
`athenaeum people` by default — it inherits its parent's type, so an
unfiltered listing of a type like `company` would otherwise include every
company's split-created sub-pages. `athenaeum people` was itself removed
by athenaeum#1079 (superseded by `enumerate_entities`) before this issue was
filed, so the filter lives on the one surviving primitive plus
`entity_schema`'s count; both call the single shared predicate
`page_relations.is_hidden_split_child` rather than each re-deriving "has a
parent" independently. A page attached via `attach`/`fold`/`manual` is a
real entity of its own type and is ALWAYS listed, regardless of this
default — only `via: split` is filtered. `include_split=True` (a parameter
on `enumerate_entities`/`resolve_entity_classes`, `--include-split` on the
CLI) includes it.

The per-turn (Tier-1) hook bullet gets a narrower version of the same idea:
when the caller resolving a turn's context supplies `wiki_root` to
`athenaeum.context.build_context`/`build_context_for_turn` (the shipped
Claude Code adapter does), a child candidate's bullet reads `<Name> (under
<Parent name>) — <description>` unless `<Name>` already contains the
parent's name. Resolution is lazy and bounded (at most one extra read of the
candidate's own page, plus one of its parent's, memoized per parent across
sibling candidates) and is a strict no-op — zero extra file reads, matching
this module's pre-existing "no I/O beyond the FTS5/vector index" contract —
for any caller that does not pass `wiki_root`.

**Entity-class discovery — the `entity_schema` MCP tool.** The ONE new MCP
tool this issue adds (deliberately the only addition — "the only other
endpoint or MCP tooling we should be adding is schema queries," per the
operator's ratified direction). Call it before narrowing with `type=...` when
the deployment's classes aren't already known. It reports, per class:

- `count` — live pages this caller may read (fail-closed audience-scoped,
  same predicate as `recall` itself).
- `declared` — present in `wiki/_schema/types.md`.
- `observed` — at least one live page carries this class.
- `fields` — the union of frontmatter KEYS its pages carry. Keys only, never
  values, and any key routed to an excluded surface (e.g. inline `emails`)
  is omitted entirely rather than listed — the tool can never become a
  "which PII fields exist" oracle.

`declared` and `observed` are reported independently rather than reconciled:
the two CAN legitimately drift (an operator adds a class to the corpus before
updating `types.md`, or the reverse), and this tool's job is to make that
drift visible at the protocol level, not to paper over it — reconciling
`types.md` itself is a separate, out-of-scope corpus-repair job.

`queryable_fields` reports exactly the fields `recall`'s filter arguments
implement today — `["type"]`. It must never advertise a field no filter
actually honors.

**Config-derived tool schema, computed once.** `recall`'s `type` parameter
description — and `entity_schema`'s whole answer — are derived from THIS
deployment's own `wiki/_schema/types.md` and corpus, not from a hardcoded
literal in source. A deployment with no (or an empty) `types.md` degrades to
the observed classes / the collapsed fallback set
(`athenaeum.schemas.KNOWN_TYPES` — see below) rather than failing to register
the tool at all.

Each is computed **once** — not per call. A `types.md` or corpus edit takes
effect on the **next server start**. This is a deliberate choice, not a
limitation: the installed protocol (`mcp` at `2025-11-25`) supports
`notifications/tools/list_changed` for live schema invalidation, and nothing
in this implementation precludes wiring that up later — it is simply out of
scope.

**Where each half is computed, and why they differ (athenaeum#1194).** The two
are no longer computed at the same moment, because they do not cost the same:

| Half | Source | Cost | When |
|---|---|---|---|
| **Declared** classes | `wiki/_schema/types.md` alone | one small file read, O(1) in corpus size | `create_server()` |
| **Observed** classes, live page counts, per-class field-key union | a scan of every page (`resolve_entity_classes`) | O(pages) — one YAML parse each | first tool call that needs it, then memoized for the process |

Nothing corpus-proportional may run at `create_server()` time. That function
is called before `athenaeum serve` answers the MCP `initialize` handshake, and
a client's `tools/list` follows immediately — so the full scan there (28.4s of
user CPU against a real 23.5k-page corpus) blew every client's 30s connect
budget and the athenaeum MCP server failed to connect in **every** session,
silently taking `remember` and `recall` with it.

The visible consequence, since it walks back part of athenaeum#964: the `type` /
`entity_type` parameter descriptions on `recall` and `enumerate_entities`
enumerate this deployment's **declared** classes only, not declared-plus-
observed. An observed-undeclared class (athenaeum#964's own `auto-memory` case)
remains fully usable as a `type` value and still appears in the response's
class list when a filter value matches nothing — and the **`entity_schema`
tool stays authoritative for the complete live list**, which is what those
descriptions now tell the caller. Trading an exhaustive parameter description
for a server that connects at all is not a close call.

The memo is `athenaeum.entity_schema.resolve_entity_classes_cached`, keyed by
`(wiki_root, caller_audience)`. The audience half of that key is
load-bearing, not an optimization: `resolve_entity_classes` filters pages
through the fail-closed `is_page_authorized` predicate (athenaeum#312/#538), so
its result is audience-specific, and a memo shared across audiences would hand
a restricted caller the owner's class list — the exact disclosure those issues
exist to prevent. `resolve_entity_classes` itself stays uncached and pure, so
the CLI (and every test) keeps read-your-writes semantics against a wiki it
has just mutated.

**Frontmatter parsing uses libyaml where available (athenaeum#1194).**
`parse_frontmatter` is the hottest function in the codebase — every
corpus-wide surface pays one YAML parse per page — and the pure-Python PyYAML
scanner accounted for 25.8s of a 27.5s corpus scan. It now prefers
`yaml.CSafeLoader` (8.5x; verified byte-identical across all 23,111 live
frontmatter blocks in the real corpus) and falls back to the pure-Python
loader both when PyYAML ships without the libyaml extension and whenever the
C loader rejects a block the pure-Python one accepts. That fallback is a
correctness requirement, not politeness: an unparseable block is treated as
"no frontmatter at all", so a C-only implementation would make such a page
vanish from every index.

**One fallback source of truth.** Two independently-drifted "fallback entity
types" lists used to exist — `athenaeum.librarian.FALLBACK_TYPES` (a list,
used when `types.md` is missing at compile time) and
`athenaeum.schemas.FALLBACK_TYPES` (a frozenset, used to build
`KNOWN_TYPES` for the athenaeum#93 unknown-type warning). They are collapsed to
one: `athenaeum.schemas.KNOWN_TYPES`, which the entity-class resolver AND
`librarian.py`'s compile-time fallback both now read directly. `librarian.py`
no longer defines its own copy.

## Generalized ENUMERATION primitive (athenaeum#965)

`recall` narrows a **relevance-ranked** search — it always needs query text
to rank against. Even with athenaeum#964's `type` filter, it structurally
cannot answer "give me every entity of type X whose field Y matches,
ordered by field Z": there is no X to rank. `enumerate_entities` (the MCP
tool) / `athenaeum enumerate` (the CLI) is that different primitive —
**why a separate primitive, not an argument on `recall`**: every one of
`recall`'s three backends (`keyword`, `fts5`, `vector`) either returns
nothing or returns meaningless neighbours for empty/no query text (see the
"Type filter..." section above and issue athenaeum#965's own evidence) —
enumeration is not a missing argument, it is a code path that must never
touch query-text ranking at all. It takes a declared entity type, zero or
more field predicates, a sort key, and a limit — and no query string.

**Contract:**

- `entity_type` is **required** — there is no "enumerate everything" mode.
  An unrecognized value does not error: the response's `known_classes`
  names what this deployment DOES declare/observe (the exact same "escalate
  rather than reject" rule `recall`'s `type` filter already follows),
  computed from the SAME resolver (`athenaeum.entity_schema.resolve_entity_classes`,
  issue athenaeum#964) — never a second, independently-drifting list.
- Zero or more `predicates`, AND-combined. Each names one field — or an
  **ordered fallback list of fields**, OR-combined (the generalized form of
  `athenaeum people --company`'s `current_company` /
  `linkedin_company_at_connect` shape) — and a match kind: `eq` (exact),
  `substring`, or `regex`, all case-insensitive. `ne` is `eq` negated (e.g.
  `do_not_email != true`, usable without `include_sensitive` since athenaeum#1122 —
  see the scoping note below), not a fourth independent kind.
- A caller-named `sort_key` (any frontmatter field), descending by default.
  Ties — including an entire class sharing one sort value — are always
  broken by `uid` ascending, regardless of sort direction. Values that parse
  as numeric sort numerically; everything else (including a missing value)
  sorts as its lowercased string form.
- `limit` with a sane default (50, matching `athenaeum people`'s own
  default), `0` = unlimited (matching that same command's `--limit 0`).
  Pagination is an opaque continuation `cursor` from a prior call's
  `next_cursor`; a cursor is only valid for the exact
  `(entity_type, sort_key, descending)` triple it was minted under.
- Every hit carries `uid`, `type`, `name`. A caller may request additional
  declared `fields` per hit; a field absent on a given page is included as
  `null`, never silently omitted, so every hit has the same shape.
- `google_contact_*` is usable as a predicate AND as a requested output
  field, gated behind `include_sensitive=True` — the SAME flag contract
  `recall(include_sensitive=...)` already uses. Referencing it without the flag
  raises (CLI: nonzero exit + message; MCP: an `error` key in the response)
  rather than silently omitting the field. `do_not_email` (and its
  `_reason` / `_date` companions) is usable the same way but is **not**
  gated (athenaeum#1122 removed it from `_PII_GATED_EXACT_FIELDS`, which is
  now empty) — see the scoping note below for why the two fields are no
  longer treated alike.
- Fail-closed audience scoping (issue athenaeum#538), identical to every other
  read tool: a restricted `caller_audience` never enumerates a page it may
  not read.

**Backend.** Enumeration reads the converged filterable-metadata store
athenaeum#964 built: `FTS5Backend.candidates_by_type` runs a plain indexed
`WHERE type = ?` against the SQLite `wiki` table's `type UNINDEXED` column —
the SAME column `recall`'s `type_filter` predicate already applies — never
FTS5 `MATCH`/BM25 ranking. That table has only seven columns (`filename`,
`name`, `tags`, `aliases`, `description`, `audience`, `type`); it does not,
and per the issue's "no new index structures" constraint must not, carry
arbitrary frontmatter fields like `current_company` or `do_not_email`. So
the type column narrows the **candidate set** to pages of the requested
type — bounded, not a corpus-wide scan — and `athenaeum.enumeration` reads
each candidate's frontmatter fresh from disk for predicate evaluation, the
sort key, output field selection, and the fail-closed audience re-check.
This is the same "trust the index for narrowing, re-read fresh frontmatter
for content and authorization" pattern every other read layer in this
codebase already uses (`recall`'s own Layer C, `cmd_recall`,
`entity_schema`'s field-key scan) — not a second, independently-drifting
full-corpus scanner duplicating the `keyword` backend's traversal (the
issue's original Plan step 2, superseded by the 2026-08-20 AC amendment that
named this backend explicitly).

**Pagination cursor.** An opaque, base64-encoded JSON payload:
`{entity_type, sort_key, descending, sort_tuple, uid}` — the exact sort
position of the last-returned hit. Stable because ordering is always fully
determined by `(sort_tuple, uid)`: primary sort ascending/descending by the
caller-named field, secondary always `uid` ascending (a stable double sort —
sort by `uid` first, then by the primary key with a stable algorithm,
so ties retain their `uid`-ascending relative order regardless of
direction). Resuming re-derives the full candidate/predicate/sort
computation and skips forward to the position after the cursor's
`(sort_tuple, uid)` — a best-effort continuation over a live corpus (not a
frozen snapshot): a stale cursor (its row no longer matches, or was
deleted) resumes from the start rather than raising. A cursor presented
against a different `(entity_type, sort_key, descending)` than it was
minted under raises/errors rather than silently returning nonsense.

**PII-gated fields — scoping note.** `google_contact_*` and `do_not_email`
are BOTH read from the SAME on-page frontmatter as every other field — this
is NOT `recall(include_sensitive=True)`'s excluded-surface RECORD JOIN (which
resolves values from an off-corpus contact store for one hit at a time via
`pii.assemble_excluded_read`). Enumeration's job is discovery — which
`uid`s match — not the deep per-entity contact read; a caller that needs
the full excluded-surface record for an enumerated hit still follows up
with `recall(include_sensitive=True)` or `read_entity` by the returned `uid`.

Only `google_contact_*` is actually gated. The gate targets fields whose
VALUE is a durable, cross-system join key — `google_contact_*` lets a
holder join this wiki page to an out-of-band contact system — not fields
that merely relate to email. `do_not_email` was gated on that broader,
looser theory since this module's introduction (athenaeum#965 AC amendment 1)
until athenaeum#1122, when the operator
ruled it wrong: the field is a plain suppression-opt-out boolean with no
excluded-surface join and no durable identifier value, the same shape as
`current_company` or any other ungated field, and gating it made the
*safest* possible question (`do_not_email != true`, the `ne`-predicate
example above) require a *broader* grant than an unrelated one. athenaeum#1122
removed `do_not_email` from `_PII_GATED_EXACT_FIELDS` (now empty) and
deliberately left `do_not_email_reason` / `do_not_email_date` ungated too,
for the identical reason. This is unrelated to the separate `recall` /
`read_entity` reverse-lookup path, where `include_sensitive=True` stays required
because there the lookup KEY is an email address on the excluded surface
(`docs/extending/authorized-reader-contract.md`) — enumeration never looks anything up
by address, so that constraint never applied here.

**Capability parity with `athenaeum people`.** `athenaeum people` was
deprecated by athenaeum#966 in favour of the generalized primitive below and
has since been REMOVED (athenaeum#1079) now that every reproducible surface
had a landed `enumerate` equivalent — same disposition athenaeum#888 applied
to the athenaeum#887 `person` parity precedent. The table below is kept as a
historical record of the mapping; per surface, as `athenaeum people` stood
before removal:

| `athenaeum people` surface | Generalized `enumerate` expression | Notes |
|---|---|---|
| `--company SUBSTR` (repeatable, AND; matches `current_company` OR `linkedin_company_at_connect`) | `--where current_company,linkedin_company_at_connect:substring:SUBSTR` (repeatable) | Reproduced exactly — the ordered-fallback-field predicate generalizes this shape by construction. |
| `--tag VALUE` (repeatable, AND; exact match) | `--where tags:eq:VALUE` (repeatable) | Reproduced — `tags` is a list field; `eq` matches if any list element equals `VALUE`. |
| `--tier VALUE` (sugar for `--tag tier:VALUE`) | `--where tags:eq:tier:VALUE` | Reproduced, minus the shorthand — the caller spells out `tier:VALUE` itself; no special-cased flag. |
| `--title-regex PATTERN` (repeatable, AND) | `--where current_title,linkedin_position_at_connect:regex:PATTERN` (repeatable) | Reproduced exactly. |
| `--company-regex PATTERN` (repeatable, AND) | `--where current_company,linkedin_company_at_connect:regex:PATTERN` (repeatable) | Reproduced exactly. |
| Default order: `warm_score` desc | `--sort warm_score` (descending is `enumerate`'s own default) | Reproduced exactly, with ZERO special-casing — `warm_score` is itself a plain stored frontmatter field (`cmd_people` reads it with a bare `meta.get("warm_score")`); `enumerate`'s generic sort mechanism handles it identically to any other field. This is the intended generalization, not a coincidence. |
| `--top-touch N` (switches order to `meeting_count_24mo*3 + sent_count_24mo`, top N) | **Dropped, without replacement (athenaeum#1079).** | A genuinely COMPUTED composite with no single backing frontmatter field — the exact shape AC amendment 3 names as out of scope ("computed orderings ... are out of scope here"). The athenaeum#1079 caller search found no in-repo caller depending on it. |
| `--limit N` (`0` = unlimited) | `--limit N` (`0` = unlimited) | Reproduced exactly, same semantics. |
| `--format table\|tsv` | **Dropped, without replacement (athenaeum#1079).** `enumerate` prints one JSON document. | Presentation-layer concern outside a generalized primitive's scope; JSON is the strictly more general shape a caller can render as either table or TSV itself. |

## Off-corpus federation (athenaeum#984)

A SEPARATE mechanism from the pipeline above — the shell-hook hybrid merge
this page otherwise documents is the `UserPromptSubmit` convenience path
only. Off-corpus federation lives in the Python `recall` MCP tool
(`athenaeum.recall_service._recall_via_backend`), the interface an agent calls
explicitly, not the hook: `athenaeum.off_corpus.query_off_corpus` queries a
second, independent index shard (its own FTS5 db + vector collection, under
`<cache_dir>/off-corpus/`, never git-tracked — see
[`docs/reference/configuration.md`](../reference/configuration.md#resolve_off_corpus_enabled))
with the SAME `backend_name` the primary corpus query just used, and
`athenaeum.off_corpus.merge_ranked_hits` sorts the two hit lists together by
score before the existing render pipeline (Layer C authorization, the
`recallable` policy check, currency reordering) runs — uniformly, over the
merged list, with no off-corpus-specific carve-out in any of those checks.

**Why same-backend-name is required, not incidental.** Two hit lists are
only comparable by score when they came from the identical scorer (BM25 vs
BM25, or cosine vs cosine) — mixing an FTS5 score with a vector score would
make the merge sort meaningless, the exact reason the shell hook above
concatenates FTS5-then-vector instead of sorting across backend types.
Federation sidesteps this by always querying the off-corpus shard with
whatever `backend_name` the primary query used.

**Erasure boundary.** A hit resolved from the off-corpus shard is tagged
`off-corpus/<relpath>` (a fixed literal prefix, not derived from the
off-corpus root's on-disk name) and resolved back to a path via
`resolve_hit_path`'s `off_corpus_root` branch — the same function every
other hit shape (`wiki/`, extra-root) already resolves through, not a
second resolution path. `athenaeum.off_corpus.erase_off_corpus_record`
deletes the content key and incrementally rebuilds both off-corpus index
shards in the same call, so a call to this primitive followed by `recall`
would observe the record gone from BOTH content and the federated result
set — though nothing in the CLI or MCP tool surface calls this primitive
today; see [`docs/design/security-posture.md`](security-posture.md#25-off-corpus-erasure-boundary-athenaeum984)
for the full erasure-boundary account, including that it is not yet a
user-facing operation.

**Off by default.** With `off_corpus.enabled` unset, `query_off_corpus`
returns `None` immediately and `_recall_via_backend` behaves byte-identically
to before athenaeum#984 — no second query, no merge, no `off-corpus/`-prefixed
hit ever appears.

## Load-bearing invariants

Do not simplify any of these without reading this page and the related commit history. Every one of them is a **silent failure mode** — no exception, no log, just degraded recall quality. The "What breaks" column is what forces a future reviewer to think twice before deleting the guard.

| Invariant | Why it's load-bearing | What breaks if removed |
|---|---|---|
| A caller who may read only some locations gets FTS5 scores computed over the pages they may read (`FTS5Backend._query_readable`), never SQLite's `bm25()` | `bm25()` takes its counts from the whole table. A caller who may read every location keeps `bm25()`. | The order of a reader's results is no longer that of a store with only their pages. |
| `set -a` around `source "$CONFIG_ENV"` | `source` without `-a` sets vars only in the hook shell; child processes inherit a clean env. | `athenaeum query-topics` silently runs keyless. The regex fallback runs on 100% of prompts. Named-entity recall on instruction-heavy prompts degrades to 0. No error logged — the Haiku call just returns empty. |
| FTS5 maintained even when vector is primary | Short proper-noun queries ("Return Path") embed closer to generic pages containing the common word than to the sparse entity page. | Queries like "Return Path" return `reference_local_paths.md` instead of the entity. The model still gets *an* injection, so the hook looks healthy — the wrong page just quietly crowds out the right one. |
| `hookSpecificOutput.hookEventName` wrapper | Claude Code discards flat `{"additionalContext":...}` payloads without logging; the hook runs CI-green, `bash -n` is clean, stdout is valid JSON. | `additionalContext` never reaches the model. Zero recall signal. Only detectable by asking the model "did you receive a knowledge context block?" or by reading Claude Code source. |
| Console API key vs `CLAUDE_CODE_OAUTH_TOKEN` | Messages API rejects OAuth tokens with `401 OAuth authentication is currently not supported`. The tokens look similar (both start `sk-ant-`). | `query-topics` returns empty on every call. Silent fallback to regex extractor. Detectable only by reading the 401 body, which the hook swallows to avoid noisy stderr. |
| Audience filter applied INSIDE each backend query AND re-checked at render (athenaeum#312) | The filter must gate ranking/top-k, not just titles. If moved to a post-hoc filter over already-selected hits, a forbidden page still consumes a BM25/kNN slot and starves a permitted page — and a title-only filter leaks the body. | A restricted routine silently receives fewer permitted pages (forbidden ones ate the slots) or a forbidden page's snippet/body. No error — recall "works", it just leaks or under-serves. Do NOT collapse the three layers (index-time audience column, in-query predicate, fresh-frontmatter re-check) into a single post-hoc title filter. |
| Reads reach a caller through the recall/read interface — never by opening a store path (athenaeum#863) | The interface is the one place a rule about the data can be stated, changed or enforced. A store is an ordinary directory: going around the interface *works*, so nothing signals that it happened. This is doubly true of the off-corpus excluded surfaces, which are excluded from recall by construction but are not access-controlled. Since athenaeum#883/#885/#886 they are reachable THROUGH the interface for every entity class — `recall(include_sensitive=True)` when searching, `pii.read_entity` / `read_entities` (or the `read_entity` tool / `athenaeum entity`) when holding a uid — so there is no longer a question the interface cannot answer. The person-shaped `pii.read_person` / `read_people`, the `read_person` tool and the `query person` CLI command were DEPRECATED wrappers over that same read (athenaeum#887) and have been REMOVED (athenaeum#888) now that every known consumer migrated to the generic path above. See [`docs/design/one-way-in-one-way-out.md`](one-way-in-one-way-out.md). | Every caller grows its own read path. Audience scoping, redaction markers, and any later authorization decision become unenforceable — not because they were removed, but because they are no longer on the path the data actually takes. Silent by nature: the direct read returns correct bytes, so nothing looks broken. |
| `include_sensitive` joins excluded fields at RENDER only — after both Layer-C drops (athenaeum#885) | Excluded values are never indexed and are not searchable; the flag attaches a record to a hit the corpus already produced and already authorized. It runs strictly after (1) the fail-closed `is_page_authorized` re-check and (2) the athenaeum#532 `recallable` drop, so a hit either removes never triggers an excluded-surface lookup at all. Layers A (index build) and B (in-query predicate) are untouched by it. | Moved into Layer A, an excluded value lands in the FTS5/vector store and becomes searchable — permanently, until the index is rebuilt. Moved into Layer B, or run BEFORE either drop, the flag becomes an existence oracle: a restricted caller learns whether a record exists behind a page it may not read, by timing or by the lookup itself. Both fail silently — recall still returns plausible results. |
| Off-corpus federation always queries with the SAME `backend_name` the primary corpus query used (athenaeum#984) | `merge_ranked_hits` sorts two hit lists by raw `score` — valid only when both scores come from the identical scorer. A future caller that queries the off-corpus shard with a different backend than the primary would silently rank incomparable scores against each other. | Off-corpus hits would rank randomly relative to corpus hits (an FTS5 BM25 score compared against a vector cosine-distance score has no shared meaning) — recall still "works" (returns *a* result), it just orders the merge nonsensically, with no error to signal it. |

The shared failure mode — "ships CI-green, degrades silently" — is why
each of these warrants a "what breaks" column rather than a one-line
description. If a future PR proposes removing one, the reviewer should
ask: *how would we detect that this broke?* If the answer is "we
wouldn't, until recall quality drops and someone complains", keep the
invariant.

## References

- Shipped recall-on-turn hook: `examples/claude-code/user-prompt-recall.sh` — a thin launcher that execs the packaged `athenaeum.claude_code_adapter` (athenaeum#1363); the adapter, not this file, is the reference implementation.
- Related PRs: athenaeum athenaeum#40 (JSON shape), athenaeum#42 (query-topics CLI)
