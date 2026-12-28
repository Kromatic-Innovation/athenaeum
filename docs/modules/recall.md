# Recall and enumeration

**Reference page.** The full design record is
[recall architecture](../design/recall-architecture.md); this page is the operational
summary.

## What it does

`recall` is a **ranked** search over the compiled wiki: it takes a query string, tokenizes
it, and returns pages ordered by relevance. Three interchangeable backends implement the
same `SearchBackend` protocol:

- **FTS5** (the recommended default) — SQLite full-text search with BM25 ranking and porter
  stemming. Tokens under three characters or in the stopword list are dropped before the
  query runs.
- **Vector** — chromadb plus a local embedding model (`pip install 'athenaeum[vector]'`).
- **Keyword** — a zero-dependency scan-on-query fallback that rereads every page on every
  call. Documented as a fallback for small wikis and tests, not a production default.

`recall` is not the only read path. `enumerate_entities` takes **no query text at all** — it
is the unranked counterpart for "every entity of type X matching these criteria," built for
questions a ranked search answers only partially. `read_entity` is a one-call read of a
single entity by uid, for any declared class. `entity_schema` reports which entity classes
this deployment declares and observes, and which fields each carries — call it before
narrowing `recall` or `enumerate_entities` by `type`, since the tool schemas exposed at
server start advertise only the cheap declared set — scanning the whole corpus to enumerate
observed classes is too slow to sit inside a client's MCP connect budget.

Example: `recall("Jordan Reyes")` ranks Jordan Reyes's wiki page against every other match by
relevance. `enumerate_entities(entity_type="person", predicates=[{"fields": "company",
"kind": "eq", "value": "Acme Corp"}])` instead lists every person page at Acme Corp,
unranked, complete, with pagination — the question `recall` cannot reliably answer because a
ranked top-k can omit a true match that just scores lower.

A bare email address, or a query phrased as a lookup question, bypasses the ranked pipeline
entirely and resolves as an exact reverse lookup against the identity registry instead of a
BM25/vector search.

## Parent and sub-page relations

A page can declare a parent/child relation to another page — set by hand, by a fold
decision, or as the by-product of splitting an oversized page. `recall` surfaces that
relation on a hit without changing which pages come back or in what order:

- A hit on a **child** page renders a `**Parent:** <uid> — <Name>` line.
- A hit on a **parent** page renders a `**Sub-pages:** <uid> — <Name>, ...` line, capped at
  a configurable number with a count of the remainder.
- Both lines pass through the exact same audience and policy filter the hit itself passed —
  a sub-page the caller isn't authorized to see is neither named nor counted toward the
  remainder.
- A uid already named on one of these two lines is dropped from the hit's `**Links:**` line,
  so it is never shown twice.
- A sub-page is never pulled into the result set on its own — these are rendering additions
  to an already-selected hit, not a ranking or selection change.

**Sub-pages created by a split are hidden from listings by default.** A page attached under
a parent, or folded into one, is a real entity of its own type and always appears in
`enumerate_entities` results and in `entity_schema`'s page counts. A page created by
*splitting* an oversized page inherits its parent's type, so it is excluded from both by
default — otherwise a listing of every page of a given type would include every split-off
fragment of every other page of that type. Pass `include_split=True` to `enumerate_entities`
(or `--include-split` on the CLI) to include them.

## Per-claim provenance: the `footnotes` map

A compiled page is itself a source for the level above, so an agent following
breadcrumbs needs the sentence it is reading to resolve to the source of *that
claim* — not to a bibliography covering the whole page. Compiled pages
therefore carry an inline `[^src-N]` marker on each sentence, naming the source
of the claim that sentence came from, and both read paths resolve those markers
for the caller so nobody has to parse markdown to follow one:

- **`read_entity`** returns a `footnotes` map alongside `body` — every footnote
  label defined on the page, mapped to the source string its definition
  renders:

  ```json
  {
    "uid": "0a1b2c3d",
    "body": "Jordan Reyes joined Acme Corp in 2011.[^src-1]\n\n[^src-1]: **Source:** ...",
    "footnotes": { "src-1": "**Source:** user-stated — `abc123#turn4`" }
  }
  ```

  The map is **derived from `body`, not stored**: the page markdown stays the
  single source of truth, and a page with no footnotes yields an empty map
  rather than a missing key.

- **`recall`** renders a `**Footnotes:**` block on a hit, resolving only the
  markers the returned **snippet** actually cites. Scoping it to the snippet is
  the point: resolving the page's whole bibliography onto an excerpt would put
  back exactly the page-level union the marker replaces. A hit whose snippet
  cites nothing renders with no such block at all.

**What the granularity actually is.** A marker attaches at the granularity of
the memory that contributed the sentence, so one memory citing two sources
marks its sentences with both. That resolves a sentence to the sources of the
claim it came from, which the page-level list could not do — and it is not yet
per-sentence provenance. Claims as addressable units with their own coordinates
is a separate, larger piece of work.

**The uncited-prose guardrail.** `athenaeum status` reports pages whose share of
prose sentences carrying no marker exceeds `librarian.unmarked_sentence_max_ratio`
(default `0.5`; `1.0` switches it off). Deterministic, and **warn-only** — the
same posture as the oversized-page guardrail. Nothing is ever blocked,
rewritten, or refused on this number.

## Per-turn push: harness-injected text is not a prompt

The per-turn push builds its query from what the prompt says, so it must only
fire on text a person or a calling program wrote. A host harness can deliver its
own text through the prompt channel (a background-task completion notice, a
message from another agent, a system reminder); a query built from that text
matches the notice, not the work.

- **Pseudo-prompt** (the whole submission is injected text): no push is made,
  nothing is added to the session's seen-list, and the push ledger gets one row
  with an empty `items` list, `"pushed_count": 0` and a `skip_reason`
  (`harness_injected`).
- **Mixed submission** (injected text plus user text): the injected spans are
  removed and the query is built from the user text only.
- **Normal prompt**: unchanged.

The engine owns the skip (`athenaeum.context.build_context_for_turn`'s
`injected_patterns` argument); a host adapter supplies the patterns. The Claude
Code adapter supplies patterns for `<task-notification>`, `<teammate-message>`
and `<system-reminder>` spans. A span must have its closing tag to match, so a
person typing a lone opening tag is never skipped. With no patterns (the
default for any other caller) behaviour is as before.

## Per-turn push: a declared-off turn is recorded as a skip

A caller that knows its run is self-contained turns the per-turn push off by
setting `AUTO_RECALL=false` for that run. The hook then does not push (the
witness call still runs), and the push ledger gets one row with an empty
`items` list, `"pushed_count": 0` and `skip_reason` `declared`. The row holds
only the reason, the session id and the timestamp: its `query_hash` and
`backend` are empty, and it carries no query terms or page ids. No row is
written while the recall kill switch is on, and none when `AUTO_RECALL` is
unset or `true`.

`athenaeum push-metrics baseline` reports skips as their own figure:
`skipped_turns` (with a per-reason breakdown, `skipped_by_reason`) and
`skip_only_sessions`, the sessions in the window whose only rows are skips.
An `--exclude-session` drops that session's skips as well; they are counted in
`excluded_skipped_turns`, and the session is listed in `excluded_sessions` even
when it has no push rows.
Neither is folded into `push_records` or `sessions`. Reference determination
gives a skip-only session the reason `push-skipped` rather than
`no-push-records`.

Skip rows live in the same ledger file but are not pushes:
`push_metrics.read_push_records` omits them by default (so baseline, coverage,
liveness and usage reports count real pushes only), and
`push_metrics.read_skip_records` returns just the skips, so the skip rate is
`skips / (skips + pushes)` over a window. Ledgers written before this change
have no `skip_reason` key and read as before.

### A hook step out of budget is recorded as a skip

When the per-turn hook runs out of its foreground budget, the turn gets no
recall. The push ledger gets one row with an empty `items` list,
`"pushed_count": 0`, `skip_reason` `budget` and
`"skipped": {"step", "elapsed_ms", "budget_ms"}`; the viewer payload lists it
under `skips` (see the viewer payload section of `docs/reference/data-formats.md`).
`push-metrics baseline` counts it with the other skips (`skipped_turns`,
`skipped_by_reason`), so a budget skip is a turn in the denominator that got no
recall, the same as a `declared` one.

### Recording the extracted query terms

The push ledger keeps a hash of the prompt, never the prompt. To tell "the
extractor picked the wrong terms" apart from "ranking missed", each push row
also records the terms the push searched on and which extractor produced them:

- `query_terms`: the topic terms (at most 12, each cut to 64 characters).
- `extractor`: `model` (the topic model's terms were used), `regex_fallback`
  (the model was tried and gave nothing, so the regex and stopword extractor
  ran) or `regex_only` (the model was not tried, e.g. `--no-llm`).

**Default: on.** The terms are derived from the prompt, so they are the one
free-text-derived field in a ledger that otherwise holds opaque page ids and
counts. The default is on because a measurement field that is off records
nothing until the data it would have held is already gone, and the exposure is
bounded: topic words only, never the prompt, in the same local cache-dir ledger
as the pushed-page ids, outside the wiki corpus. Turn it off if a topic word is
sensitive in your deployment: `ATHENAEUM_PUSH_RECORD_QUERY_TERMS=0` or
`push_metrics.record_query_terms: false`. New rows then carry neither key. The
per-turn hook reads the environment variable (it does not load
`athenaeum.yaml`), so set it there or in the cache dir's `config.env`.

Both keys are optional on read: rows written earlier, or with the field off,
read cleanly. `athenaeum push-metrics tail` projects them when present (the
plain-text view prints a `terms=` line under the row), and `athenaeum demo`
shows them under "last turn", falling back to the local topics trace for older
rows.

## Per-turn push: an optional relevance floor

The per-turn push can drop candidates that score below a floor before the
count cap is applied. The floor is the push-path relevance floor
(`recall.relevance_floor.push.<backend>` in `athenaeum.yaml`, or
`ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5` in the environment). It is set
separately from the floor on an explicit `recall` call, and it is off by
default: with no floor set, the push is exactly what it was.

- Each candidate is judged in its own backend's units and direction: an FTS5
  candidate by its BM25 rank, a vector candidate by its cosine distance. Lower
  is better for both, and a candidate exactly at the floor is kept. The vector
  distance is used for this check only and does not appear in the envelope.
  Each search leg is floored before the two are merged, so a page both legs
  found is kept when either hit clears its own floor. When the vector leg
  falls back to the FTS5 index (chromadb not installed), its hits are judged
  by the FTS5 floor.
- A dropped candidate does not take a slot, and it is not counted in the
  "N more matching results were withheld" line. A page below the floor is not
  a relevant result.
- The floor only removes candidates. It never reorders or rescores the ones
  it keeps.
- Only the per-turn push applies it (`build_context_for_turn`, and
  `athenaeum context`, which runs the same sequence). A direct
  `build_context` call, the static-refresh adapter for example, never does.

The packaged per-turn hook does not read `athenaeum.yaml` itself, so it
picks up a floor from its environment (the launcher's environment, or
`config.env`) through `ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5`. A vector floor
is yaml-only, so it reaches the hook only through a caller that passes the
loaded config.

## Per-turn push: the linked neighbours of every hit

The per-turn push ends with a block of the pages the matched pages link to,
under a `Linked from the matches above:` line, one `name — description` line
each. The answer to a task is often one `related` link away from what the
message matched; this block names that page without a `recall` round trip.

- The neighbours are the targets of the final candidates' `related` rows,
  pooled across every candidate and deduplicated. A page the bullets already
  name is never listed again.
- Order is fixed: candidates in rank order, and each candidate's `related` rows
  in frontmatter order, so the neighbours of a higher-ranked hit come first.
- At most six lines. A target that names no page, a retired, tombstoned or
  superseded page, or a page with no `name` is left out, and at most 24 targets
  are looked up per push. A hit with no `related` rows adds nothing, and with no
  neighbours there is no block.
- It goes after the excerpt and takes only what the push-token budget and the
  10,000-character hook output cap leave. A line that does not fit is skipped,
  never cut, and a later shorter one is still tried. Its token cost is added to
  the top candidate's `token_cost`.
- The edges are read from the pages themselves, so it needs a `wiki_root`.
  `build_context_for_turn` passes `neighbour_lines=6` (the packaged Claude Code
  hook passes a wiki root); a direct `build_context` call defaults to `0` and
  renders none. Neighbours are not added to the session's seen list, so a page
  shown only as a neighbour can still be pushed as a match later.

Each push ledger row written by a push that asked for neighbours records how
many lines it carried as `neighbour_lines` (`0` when none were linked or none
fit). Rows written by a push that did not ask, and every row written before the
field existed, have no such key. `athenaeum push-metrics tail` projects it when
present.

## What it reads

- The compiled wiki (`wiki/*.md`) and its search index — FTS5's SQLite database or the
  vector store. **One resolution rule, everywhere:** `search_backend` in
  `athenaeum.yaml` over the shipped default (`vector`), via
  `athenaeum.recall_settings.resolve_search_backend`. There is no second default: the
  `recall` CLI, the MCP `recall` tool, `athenaeum context`,
  `athenaeum codex-context`, the Claude Code hook, `reindex` and `doctor` all
  answer on the backend that resolver returns. An explicit `--backend` on the
  commands that offer it wins over the config; omitting it means "whatever is
  configured", not a fixed `fts5`.
- The recall-cap ceiling, resolved the same single way:
  `ATHENAEUM_RECALL_CAP_CEILING` env over `recall.cap.ceiling` yaml over the
  shipped default, via `athenaeum.recall_settings.resolve_recall_cap_ceiling`. It bounds
  the push path (the per-turn hook and the Codex snapshot); an explicit `recall`
  call still passes its own `top_k`.
- `recall.extra_intake_roots` — additional roots folded into the search surface beyond the
  compiled wiki (default `["raw/auto-memory", "raw/claude-session", "raw/remote-session"]`;
  `[]` restricts recall to the wiki alone). `raw/claude-session` is where the `remember`
  tool writes under the stdio transport and `raw/remote-session` is where it writes under
  `--transport http`, so both are recallable by default. Every hit from one of these roots is labelled `[uncompiled]` and ranked
  below every compiled wiki page, regardless of its raw relevance score.
- The audience pinned at process start, applied as a predicate *inside* the query's `WHERE`
  clause — never as a post-filter — so a forbidden or wrong-typed page can never occupy a
  top-k slot and starve a page the caller is actually permitted to see.
- `wiki/_schema/types.md` (or the built-in known-types fallback) for `entity_schema`'s
  declared-class list.
- A page's frontmatter *keys* (never values) for `entity_schema`'s field union.

## What it writes

- Nothing. Every tool in this module is read-only. Indexing is the one exception: the FTS5
  and vector indexes are built or incrementally updated as a side effect of a query, keyed
  to a schema version that forces a full rebuild on mismatch, and to each file's
  `(mtime, size)` to skip unchanged content between runs. A periodic full re-hash (default
  every 7 days) catches an edit that happened to preserve both.
- `athenaeum reindex` (optionally `--full --backend vector`) rebuilds the index explicitly
  rather than relying on the incidental per-query update.

## Which indexes exist, and what keeps them current

Both live in the cache directory and can be deleted and rebuilt at any time.

| Index | Files | Used for |
|---|---|---|
| FTS5 | `wiki-index.db`, `fts5-manifest.json` | Keyword matches, and the pages a query names exactly (by name or alias), which `recall` puts first. Used with every backend except `keyword`. |
| Vector | `wiki-vectors/`, `vector-manifest.json` | Matches by meaning, with `search_backend: vector`. |

With `search_backend: vector`, these refresh **both** indexes: `athenaeum reindex`, `run`,
`ingest`, `session-end`, and the commands that change pages and then rebuild the index
(such as `retire`, `decay-sweep` and `entity rename`). The FTS5 index is built first, because
it takes a moment and a vector build can take minutes; a vector build that fails or is
stopped still leaves exact names current. If the FTS5 build fails, that is logged, the
vector build goes on, the old entries keep answering, and the next refresh tries again, with the
FTS5 build alone when the vector index is current. `reindex --backend fts5` always builds
the FTS5 index alone. The periodic full re-hash covers both indexes at once, when the first
of them is due.

A `session-end` never rebuilds the whole vector index (it leaves that to `run` or
`reindex`), but it still refreshes the FTS5 index. A note saved with `remember` is added at
once to the configured backend's own index only; the FTS5 index gets it at the next
refresh.

One process builds the FTS5 index at a time. A command waits up to 30 seconds for another
build and then changes nothing (`athenaeum reindex` exits `75`); a tool call waits up to 5,
and the example hook script `session-start-recall.sh` one second. When a build was killed
while it saved the index, searches find nothing until the next refresh or `session-end`,
which puts the previous index back first.

`recall.include_globs` and `recall.exclude_globs` say which pages the indexes hold.
`enumerate_entities` still lists the pages they leave out.

`athenaeum doctor` warns under `exact_name_index` when the FTS5 index is missing, or is
older than the vector index and differs from it.

## What it refuses

- **An empty or all-stopword query returns no results, not an error.** FTS5 returns `[]`
  immediately when no query terms survive tokenization, and again if the index database
  doesn't exist yet or SQLite raises an operational error mid-query.
- **The keyword backend refuses a full-corpus scan a caller didn't explicitly ask for.** On a
  storage surface that doesn't support a cheap local scan, it raises rather than silently
  paying an unbounded round-trip — an explicit "refuse and name what's missing" rule instead
  of a slow, quiet fallback.
- **`enumerate_entities` refuses to touch an `include_sensitive`-gated field without the flag.**
  Referencing a contact-identifier-prefixed field as a predicate or requested output field
  without `include_sensitive=True` raises `ValueError` naming exactly which fields require it — a
  caller who forgot the flag gets a loud error, never a silently incomplete row.
- **An unrecognized `entity_type` is not an error** — `enumerate_entities` returns an empty
  hit set plus the sorted list of classes this deployment actually has, so a caller can
  self-correct instead of parsing an exception.
- **A pagination cursor is bound to its exact query shape.** Resuming with a different
  `(entity_type, sort_key, descending)` triple raises `ValueError`; a malformed cursor raises
  `ValueError` naming the bad value. A cursor that has gone stale because the corpus changed
  falls back to resuming from the start rather than raising.
- **`entity_schema` never reports an excluded-surface field name**, even as a bare field
  name with no value attached — so the schema tool itself can never become an oracle for
  "which PII fields exist" by naming what it will not show.
- **`entity_schema`'s page counts are audience-filtered**, and the memoization cache key
  includes the caller's audience — a restricted caller's class list can never leak the
  existence of a page it isn't allowed to read, even through a cached response meant for a
  different caller.
- **`recall(include_sensitive=True)`'s excluded-record join runs strictly after page authorization**,
  never before or inside the index. Moving it earlier would turn the flag into a timing
  side-channel for probing whether an excluded record exists behind a page the caller cannot
  read at all.
- **A degraded vector index raises rather than returning a plausible-looking but meaningless
  ranking.** A non-ranked or degenerate result set from the vector backend is a hard error,
  not a silent pass-through.
- **A recall kill switch (`ATHENAEUM_DISABLED`) returns an empty envelope of the same shape**
  rather than an error or a partial result, so a caller relying on the shape of the response
  doesn't need a separate code path for "recall is off."
- **Query-topic extraction never raises and never blocks a turn.** A missing key, missing
  SDK, network failure, timeout, or unparseable response all collapse to an empty topic
  list, which the caller treats as "fall back to the built-in regex/stopword extractor" —
  never as a reason to fail the surrounding recall call.

## See also

- Guides — [Claude Code integration](../guides/claude-code.md) · [Vector search](../guides/vector-search.md) · [Daily operation](../guides/daily-operation.md)
- Modules — [mcp](mcp.md) · [sensitivity](sensitivity.md)
- Design — [recall architecture](../design/recall-architecture.md)
- Extending — [authorized reader contract](../extending/authorized-reader-contract.md)
- Reference — [configuration](../reference/configuration.md)
