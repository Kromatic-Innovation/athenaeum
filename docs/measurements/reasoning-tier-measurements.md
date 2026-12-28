# Reasoning-tier (T1/T2) measurements

Durable record of measurements taken against the live `~/knowledge` store for the
reasoning-tier screening subsystem (`src/athenaeum/reasoning_tiers.py`, issues
athenaeum#518 / athenaeum#602 / athenaeum#432).

Figures here are **measured**, never estimated. Every section records the exact
commands that produced it so a later agent with no session memory can reproduce a
comparable number.

**Attributability note (issue athenaeum#1200).** Through athenaeum#787's own
2026-08-23 arming and the eight-day window that followed, T1 and T2 shared
ONE flag (`reasoning_tier_auditing_enabled`) — "armed" was unambiguous.
athenaeum#1200 split the gate: T1 (`reasoning_tier_auditing_enabled`) and
T2's unreviewed auto-apply (`reasoning_tier_t2_auto_apply_enabled`) are now
independently armable, T2 defaulting off. **Every window recorded here from
athenaeum#1200 onward must state which tier(s) were armed** — `T1 only`,
`T2 only`, `both`, or `neither` — as a named field in that window's
Provenance table, not folded into a single "enabled: yes/no". A readout
that only says "the flag was on" is no longer attributable: it cannot tell
a T1-only window (proposal-screening measurement) from a both-armed window
(the one that also exercises T2's auto-apply blast radius) after this
split. Baseline 0 below predates the split and is retroactively `neither`
(the single then-existing flag was unset for its entire window).

See [`merge-inflow-restoration.md`](../design/merge-inflow-restoration.md) (athenaeum#1030) for
the follow-on analysis of the `max_merge_sources` suppression this doc
measures below — what the recorded suppression counts do and do not support,
and a proposed cap value for athenaeum#787's operator ratification.

---

## Baseline 0 — pre-enable, 2026-08-19

Recorded for athenaeum#784. `ATHENAEUM_REASONING_TIER_AUDITING_ENABLED` was **unset
(off)** for the entire measurement, and every command below is read-only: nothing
acquired `~/knowledge/.athenaeum.lock`, and no wiki page, raw file, or ledger was
written.

### Provenance

| | |
|---|---|
| Measured | 2026-08-19 (UTC 2026-08-20T02:0x) |
| Store | `~/knowledge` (live) |
| athenaeum version | `0.19.0` |
| Interpreter | `~/local-deploys/athenaeum/.venv/bin/python` — the pinned deploy checkout the nightly librarian runs from (`librarian-run.sh` resolves this same path) |
| Deploy checkout git SHA | `ca038f5bfa5856bf12a0a3f9eb58990cdf403a3a` (committed 2026-08-16) |
| Provider at measurement time | `llm.provider: api` (flipped from `claude-cli` on 2026-08-14, athenaeum#774) |
| Tiers armed | **neither** (retroactive, issue athenaeum#1200: the single then-existing `reasoning_tier_auditing_enabled` flag was unset for this entire window — predates the T1/T2 split) |

Interpreter choice is load-bearing: this host carries three athenaeum installs and
the bare `athenaeum` on `PATH` is a stale pyenv 0.15.0. Reproduce with the deploy
venv path above, not with `athenaeum`.

### Window and its justification

Two windows are used, and they are not interchangeable:

- **Queue state** (depth, safe-class, sample review) is a **point-in-time snapshot**
  as of 2026-08-19. A queue with no inflow (see next section) has no meaningful
  rate, so a snapshot is the correct instrument.
- **Proposal generation rate** is measured over the **9 nights between 2026-08-05
  and 2026-08-17 on which the nightly sweep log records a completed `wiki-dedupe`
  phase**: 08-05, 08-06, 08-07, 08-11, 08-13, 08-14, 08-15, 08-16, 08-17.
  Nights in that span with no usable `wiki-dedupe` record are excluded rather
  than counted as zero. Separately, **2026-08-18 and 2026-08-19 had no librarian
  run at all** — the wrapper's pre-flight refused with
  `LIBRARIAN-GUARD: OUT OF CREDITS` (exit 69, ~2–3s) — so a naive
  per-calendar-night denominator over the last week would understate any rate.

### AC — human merge-queue depth

**405 unresolved entries, 0 resolved**, in `wiki/_pending_merges.md`.

By `created_at` on the entry:

| created_at | unresolved entries |
|---|---|
| 2026-08-07 | 4 |
| 2026-08-08 | 399 |
| 2026-08-10 | 2 |

By write kind: `fold-into-existing` 350, `create-merged` 55.

By source-page count:

| source pages | entries |
|---|---|
| 2 | 226 |
| 3 | 95 |
| 4 | 58 |
| 5 | 26 |

### AC — merge proposals generated per night

**Zero, on every one of the 9 observed nights.**

Over the same 9 nights the `wiki-dedupe` phase evaluated candidates and
**suppressed all of them pre-proposal** as degenerate over-clusters
(`> max_merge_sources=5`), 127–132 suppressions per night:

| night | suppressed proposals | written proposals |
|---|---|---|
| 2026-08-05 | 127 | 0 |
| 2026-08-06 | 128 | 0 |
| 2026-08-07 | 128 | 0 |
| 2026-08-11 | 129 | 0 |
| 2026-08-13 | 129 | 0 |
| 2026-08-14 | 130 | 0 |
| 2026-08-15 | 132 | 0 |
| 2026-08-16 | 132 | 0 |
| 2026-08-17 | 132 | 0 |

The last night on which the sweep log shows a proposal actually written to
`_pending_merges.md` is **2026-08-04 (3 proposals)**.

**Interpretation that the post-enable comparison must carry:** the 405-entry queue
is a **static backlog, not a flowing stream**. The bulk (399 entries) carries a
`created_at` of 2026-08-08, which does not correspond to any proposal write in the
nightly sweep log — it was produced by an invocation outside the nightly wrapper.
Consequently T1's post-enable value is measurable as **backlog drain**, not as
inflow suppression, and any "T1 rejected N tonight" figure will be ~0 until
proposal generation resumes. If a post-enable measurement is taken while
`max_merge_sources=5` is still suppressing every candidate, it measures nothing.

### AC — T2 safe-class count (auto-apply blast radius)

**321 of 405 unresolved proposals (79.3%) are inside T2's safe class** and would
therefore be eligible for `resolve_merge(auto_applied=True)` — applied without
human review — once T2 is enabled.

Computed by calling `athenaeum.reasoning_tiers.safe_class_violation()` directly on
`build_bounded_source_view()` of every source of every unresolved proposal:

| safe_class_violation | entries |
|---|---|
| `None` (SAFE) | **321** |
| `too_many_pages` | 84 |
| `pii_flagged` | 0 |
| `axiom_member` | 0 |
| `cross_memory_class` | 0 |

**The three semantic guards are inert on this corpus.** Across all **1099** source
page views loaded, **every single one has `memory_class` absent from its
frontmatter** (`memory_class = None`, 1099/1099) and **none is `pii`-flagged**
(0/1099). Live wiki frontmatter carries `access`, `created`, `name`, `refines`,
`source`, `tags`, `type`, `uid`, `updated` — there is no `memory_class` key. So
`pii_flagged`, `axiom_member`, and `cross_memory_class` cannot fire, and the safe
class collapses to the single mechanical condition **`len(sources) <= 3`**.

The count is also an **upper bound in one further respect**: it was computed with
`authority_manifest=None`, so the `live_source_duplicate` check was not applied.
Enabling T2 with a manifest present could only reduce 321, never raise it.

### AC — reviewed sample: how many would a human obviously reject

Without this figure, "T1 rejected N" is uninterpretable. A **deterministic
systematic sample of 25** unresolved proposals was drawn (sort by proposal id,
take every `floor(405/25)`-th entry) and each was classified by reading its
`merge_target_name`, source page slugs, and rationale.

Classification rule used: **obvious-reject** = the sources are not one topic; the
cluster is an artifact of lexical/embedding similarity (e.g. several unrelated
tracker issues clustered on the token "issue", or two unrelated bug pages from
different subsystems). **Plausible** = a human would at least have to read the
bodies to decide.

| | count | share of sample |
|---|---|---|
| obvious-reject | **13** | 52% |
| plausible | 12 | 48% |

Obvious-reject proposal ids (2026-08-19 snapshot):
`09da2f04617d`, `120cea781dcc`, `1befe00e44ca`, `26e68a15208e`, `3272a51c6372`,
`4df854f6cb2c`, `810bcbf844ef`, `a026b41dc109`, `b327040faddb`, `ba04f3d95a30`,
`c6f418053ab2`, `e8f09b326308`, `f3c41d221c3b`.

**Cross-tabulating the two figures is the headline risk number.** Of those 13
obvious-rejects, **9 have ≤3 source pages and therefore sit inside T2's safe
class**: `120cea781dcc`, `1befe00e44ca`, `4df854f6cb2c`, `810bcbf844ef`,
`a026b41dc109`, `b327040faddb`, `ba04f3d95a30`, `e8f09b326308`, `f3c41d221c3b`.

That is **9 of 25 sampled proposals (36%) that a human would obviously reject and
that T2's safe class would nonetheless permit to auto-apply** if T2's own model
verdict came back "approve". The safe class is doing no semantic filtering on this
corpus — only a page-count cap — so the entire protection against auto-applying a
bad merge rests on T2's model judgement, with no structural backstop.

### AC — baseline LLM spend for the merge path, per knob

`athenaeum spend --by-knob`, both windows:

**Last 7 days** — subscription 88k tokens (324 calls, 14 runs); API $26.65 (1587 calls, 223 runs):

| knob | subscription | api |
|---|---|---|
| classify | 88k tok | $26.48 |
| write | 88k tok | $26.48 |
| topic | 0 tok | $0.17 |

**Last 30 days** — subscription 2.5M tokens (2291 calls, 100 runs); API $128.82 (7529 calls, 807 runs):

| knob | subscription | api |
|---|---|---|
| (unattributed) | 1.7M tok | $102.17 |
| classify | 853k tok | $26.48 |
| write | 853k tok | $26.48 |
| resolve | 35k tok | $0.00 |
| topic | 0 tok | $0.17 |

Merge-path baseline, stated precisely:

- `resolve` (the merge resolver): **$0.00 API over 30 days**, 35k subscription
  tokens — all of it predating the 2026-08-14 provider flip.
- `reasoning_t1` / `reasoning_t2`: **absent from the ledger entirely**, i.e. $0.00
  and zero calls. This is the expected reading with the tiers disabled and is the
  correct zero to compare a post-enable figure against.
- By run type over 30 days: `librarian` $128.61, `query-topics` $0.18,
  `answers` $0.03.

Caveat for the post-enable comparison: `(unattributed)` is 79% of 30-day API
spend, so per-knob attribution is incomplete on this ledger. Compare
`reasoning_t1` / `reasoning_t2` (which start at a hard zero) rather than trying to
reconcile against the total.

### Exact commands

Run from any directory; all paths absolute. None takes `.athenaeum.lock`.

```sh
PY=~/local-deploys/athenaeum/.venv/bin/python
BIN=~/local-deploys/athenaeum/.venv/bin/athenaeum

# provenance
"$PY" -c 'import athenaeum, sys; sys.stdout.write(athenaeum.__file__)'
git -C ~/local-deploys/athenaeum log -1 --format='%H %ci'
grep -n '^version' ~/local-deploys/athenaeum/pyproject.toml

# queue depth, write kinds, source-page histogram, safe-class breakdown
"$PY" - <<'EOF'
import collections, json
from pathlib import Path
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.reasoning_tiers import (
    SAFE_CLASS_MAX_PAGES, build_bounded_source_view, safe_class_violation)
W = Path.home() / "knowledge" / "wiki"
pms = parse_pending_merges(W / "_pending_merges.md")
un = [p for p in pms if not p.resolved]
print("unresolved", len(un), "resolved", len(pms) - len(un))
print(collections.Counter(p.created_at[:10] for p in un))
print(collections.Counter(p.write_kind for p in un))
print(collections.Counter(len(p.sources) for p in un))
viol = collections.Counter()
for p in un:
    viol[safe_class_violation([build_bounded_source_view(s) for s in p.sources]) or "SAFE"] += 1
print(viol, "SAFE_CLASS_MAX_PAGES=", SAFE_CLASS_MAX_PAGES)
EOF

# frontmatter reality check (memory_class / pii presence across merge sources)
"$PY" - <<'EOF'
import collections
from pathlib import Path
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.reasoning_tiers import build_bounded_source_view
from athenaeum.contact_patterns import is_pii_flagged
W = Path.home() / "knowledge" / "wiki"
mc, pii = collections.Counter(), collections.Counter()
for p in parse_pending_merges(W / "_pending_merges.md"):
    if p.resolved:
        continue
    for s in p.sources:
        v = build_bounded_source_view(s)
        mc[str(v.frontmatter.get("memory_class"))] += 1
        pii[bool(is_pii_flagged(v.frontmatter))] += 1
print(mc, pii)
EOF

# deterministic sample of 25 for the human-reject classification
"$PY" - <<'EOF'
from pathlib import Path
from athenaeum.pending_merges import parse_pending_merges
W = Path.home() / "knowledge" / "wiki"
un = [p for p in parse_pending_merges(W / "_pending_merges.md") if not p.resolved]
un.sort(key=lambda p: p.id)
for p in un[:: max(1, len(un) // 25)][:25]:
    print(p.id, len(p.sources), round(p.confidence, 2), p.write_kind, p.merge_target_name)
    print("   ", ", ".join(Path(s).stem for s in p.sources))
EOF

# spend
"$BIN" spend --by-knob
"$BIN" spend --since 30d --by-knob
"$BIN" spend --since 30d --by-provider

# proposal-generation rate (nightly sweep log)
grep -hE "wiki-page dedup" ~/Library/Logs/pre-dawn-sweep.out.log \
  | grep -v SUPPRESSED | awk '{print substr($1,1,10)}' | sort | uniq -c
grep -hE "wiki-page dedup: SUPPRESSED" ~/Library/Logs/pre-dawn-sweep.out.log \
  | awk '{print substr($1,1,10)}' | sort | uniq -c

# issue athenaeum#1085: over-cluster size distribution, bucketed by n_sources per
# night, across BOTH suppression call sites ("wiki-page dedup: SUPPRESSED" in
# wiki_dedupe.py AND "resolutions: SUPPRESSED" in merge.py -- the line-count-
# only command above covers only the former, and neither command above
# retains the message text, so n_sources was discarded even where the
# size-gate reason string happened to carry it). n_sources is now a
# structured field on every SUPPRESSED line unconditionally, regardless of
# which gate fired (size cap, single-linkage chain, mean-cohesion floor, or
# confidence floor) -- see athenaeum#1085 -- so this recovers the distribution
# merge-inflow-restoration.md §2 documents as unmeasurable under the two
# commands above.
grep -hE "wiki-page dedup: SUPPRESSED|resolutions: SUPPRESSED" ~/Library/Logs/pre-dawn-sweep.out.log \
  | awk '{
      date = substr($1, 1, 10);
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^n_sources=[0-9]+;?$/) {
          n = $i; gsub(/[^0-9]/, "", n);
          print date, n;
        }
      }
    }' | sort | uniq -c

# same, split per call site -- answers merge-inflow-restoration.md §2
# consequence 3 specifically: the resolver-path (merge.py) slice was never
# counted by any command above it.
grep -hE "wiki-page dedup: SUPPRESSED" ~/Library/Logs/pre-dawn-sweep.out.log \
  | awk '{
      date = substr($1, 1, 10);
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^n_sources=[0-9]+;?$/) {
          n = $i; gsub(/[^0-9]/, "", n);
          print date, n;
        }
      }
    }' | sort | uniq -c
grep -hE "resolutions: SUPPRESSED" ~/Library/Logs/pre-dawn-sweep.out.log \
  | awk '{
      date = substr($1, 1, 10);
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^n_sources=[0-9]+;?$/) {
          n = $i; gsub(/[^0-9]/, "", n);
          print date, n;
        }
      }
    }' | sort | uniq -c
```

### Carried forward to the enable-and-measure pass

1. Compare `reasoning_t1` / `reasoning_t2` spend against a hard **$0.00 / 0 calls**.
2. The **321** safe-class figure is the auto-apply exposure to watch, and **it is a
   page-count cap only** — three of the four safe-class conditions cannot fire
   while wiki frontmatter carries no `memory_class` key.
3. A "T1 rejected N" number is only interpretable against the **52% obvious-reject**
   share measured here, and only once proposal generation resumes — inflow was
   **0/night across all 9 observed nights**.

---

## Window 1 — post-enable check, 2026-09-03 (T1 armed 11 days; T2 never armed)

Recorded for athenaeum#787. Tiers armed for this window, per athenaeum#1200's split
gate (see the attributability note above):

| | |
|---|---|
| Measured | 2026-09-03 |
| Store | `~/knowledge` (live) |
| athenaeum version | `0.20.0` |
| Deploy checkout git SHA | `2aa8d38df2a014ecddc04682125a9e3afd86486e` (2026-09-03 09:29:08 -0400) |
| `librarian.reasoning_tier_auditing_enabled` (T1) | `true` — set 2026-08-23 (operator decision), **11 days elapsed**, exceeds the 7-day window |
| `librarian.reasoning_tier_t2_auto_apply_enabled` (T2) | **absent → defaults `false`.** athenaeum#1200's migration (shipped after 2026-08-23) silently narrowed the operator's original combined `true` to T1-only; the T2 auto-apply authority the operator originally armed was never explicitly re-armed under the new key. T2 has therefore been **off for this entire window**, not just briefly. |
| Tiers armed | **T1 only** |

### Anomaly: T1 shows zero recorded activity despite 11 days armed and confirmed proposal inflow

This is the headline finding and the reason this window does **not** close out
athenaeum#787.

- `wiki/_reasoning_tier_decisions.jsonl` **does not exist** — T1 has never written a
  decision.
- `athenaeum spend --by-knob` at 7d, 14d, and 30d windows shows **no `reasoning_t1`
  or `reasoning_t2` line at all** — a hard $0.00 / 0 calls, identical to the
  pre-enable baseline's zero.
- Proposal inflow has demonstrably resumed since the baseline: the pending-merge
  queue grew from **405 → 752 unresolved entries** (0 resolved in both), with new
  `created_at` dates on 2026-08-21, 08-22, 08-23, 08-24, 08-25, 08-31, 09-01,
  09-02, 09-03. The rotated `pre-dawn-sweep.out.log.1.gz` confirms non-suppressed
  `wiki-page dedup` proposal writes on 08-21 (216), 08-22 (213), 08-23 (214),
  08-24 (243), 08-25 (251), 08-31 (259) — i.e. proposals were actively being
  generated throughout the window T1 was armed.

**So T1 being "on" for 11 days produced no observable screening behavior despite
proposals flowing the entire time.** This is not the same finding as the baseline's
zero (baseline zero was explained by zero inflow; this zero has confirmed inflow and
is unexplained). Either T1 is not actually being invoked on the live nightly path
despite the flag, or its decisions are not being persisted where expected. Root
cause was **not** investigated here — out of scope for athenaeum#787 per its own
"out of scope" section (no tuning/logic changes), and diagnosing the live code path
belongs in a dedicated follow-up bug, not folded into this measurement pass.

### Current queue snapshot (for the record; not attributable to T1/T2 behavior)

752 unresolved, 0 resolved. Safe-class breakdown:

| safe_class_violation | entries |
|---|---|
| `SAFE` | 472 |
| `cross_memory_class` | 153 |
| `too_many_pages` | 127 |
| `pii_flagged` | 0 |
| `axiom_member` | 0 |

Note `cross_memory_class` is no longer structurally inert as it was at baseline —
some wiki frontmatter now carries a `memory_class` key. This changes the safe-class
math from Baseline 0's "collapses to `len(sources) <= 3`" simplification; it should
be re-derived, not assumed, in any future window.

### AC status — not satisfiable this window

- T1 proposals seen/rejected/passed-up: **0/0/0** (decisions log absent).
- Sampled review of T1 rejects: **sample size 0** — nothing to sample.
- T2 approve/amend/draft/escalate/auto-applied counts: **0 across the board** — T2
  was never armed this window (see table above).
- Sampled review of T2 auto-applies: **sample size 0**.
- LLM spend on `reasoning_t1` / `reasoning_t2`: **$0.00 / 0 calls**, unchanged from
  baseline's $0.00.
- Recommendation: **cannot yet be made.** The armed mechanism (T1) shows no
  evidence of having exercised its intended behavior despite 11 days and confirmed
  inflow — that needs to be root-caused (a new issue) before a keep/off/adjust call
  means anything. Separately, whether to re-arm T2's auto-apply (silently
  disarmed by athenaeum#1200's migration) is an explicit operator decision that
  was never made and should not be assumed either way.

### Exact commands (delta from Baseline 0)

```sh
PY=~/local-deploys/athenaeum/.venv/bin/python
BIN=~/local-deploys/athenaeum/.venv/bin/athenaeum

ls -la ~/knowledge/wiki/_reasoning_tier_decisions.jsonl   # does not exist
"$BIN" spend --by-knob
"$BIN" spend --since 14d --by-knob
"$BIN" spend --since 30d --by-knob

grep -n "reasoning_tier_auditing_enabled\|reasoning_tier_t2_auto_apply_enabled" ~/knowledge/athenaeum.yaml

zgrep -h "wiki-page dedup" ~/Library/Logs/pre-dawn-sweep.out.log.1.gz \
  | grep -v SUPPRESSED | awk '{print substr($1,1,10)}' | sort | uniq -c
```

---

## Follow-up — root-cause investigation, 2026-09-10 (issue athenaeum#1487)

Window 1 above ended with an open question and an explicit deferral: "Root cause
was **not** investigated here... diagnosing the live code path belongs in a
dedicated follow-up bug." issue athenaeum#1487 is that follow-up. This section is a
CODE-LEVEL trace, not a new live-store measurement pass (this investigation ran
from a read-only mount of the store's `wiki/`/`raw/` trees, with no access to the
operator's `athenaeum.yaml`, `spend` ledger, or sweep logs — those remain
host-side; see the PR for athenaeum#1487).

**Re-confirmed, live:** `wiki/_reasoning_tier_decisions.jsonl` still does not
exist under the mounted store as of this date — same finding as Window 1,
unchanged.

### The traced path (config resolver -> consumer -> log writer)

1. `athenaeum.config.resolve_reasoning_tier_auditing_enabled(config)` — reads
   env `ATHENAEUM_REASONING_TIER_AUDITING_ENABLED` first, else
   `config["librarian"]["reasoning_tier_auditing_enabled"]` (bool only), else
   `False`. `athenaeum.storage.load_config` reloads the yaml fresh on every call
   (no caching), so a stale cached config is not a live explanation.
2. `athenaeum.merge.merge_clusters_to_wiki` resolves this ONCE per run into
   `reasoning_t1_enabled` and threads it, together with the `reasoning_t1`
   knob's own per-knob LLM client (`athenaeum.provider.resolve_provider` /
   `LLMClientCache`, issue athenaeum#841), into
   `athenaeum.reasoning_screens.t1_screen_rejects_merge_proposal` at the one
   call site in `_emit_escalation` — immediately before the ONLY
   `write_pending_merge` call in `merge.py`. Every proposal that reaches the
   human queue passes this line first.
3. `t1_screen_rejects_merge_proposal` calls
   `athenaeum.reasoning_tiers.run_reasoning_pipeline`, passing `wiki_root`.
   That function appends a record via
   `athenaeum.reasoning_tiers.record_reasoning_tier_decision` for **every**
   decision it produces — reject or pass-up — before ever inspecting the
   verdict. This is unit-pinned
   (`tests/test_reasoning_tiers.py::TestDecisionLog::test_pipeline_records_every_tier_decision`)
   and exercised at full `merge_clusters_to_wiki` fidelity, with a real
   `config["librarian"]["reasoning_tier_auditing_enabled"] = True` dict (not a
   hand-passed bool) and a real per-knob client, in
   `tests/test_librarian_merge.py::test_reasoning_t1_and_t2_knobs_use_their_own_clients`,
   which already asserts the `reasoning_t1` client's `messages.create` is
   called exactly once.

### Cause, ruled in/out

- **"Never reads the flag / wrong key / wrong file / stale cache" (candidate
  1) — ruled OUT.** The resolver reads exactly
  `librarian.reasoning_tier_auditing_enabled` from a freshly-reloaded config on
  every call, and every call site names and reads that same resolver. No
  alternate key, file, or cache path exists in the code.
- **"Four predicates gate the tier out" (candidate 2) — ruled OUT, and
  additionally misattributed in the issue.** The four-predicate safe class
  (same `memory_class`, <=3 pages, no `pii`, no `axiom` member —
  `athenaeum.reasoning_tiers.safe_class_violation`) belongs to **T2's**
  auto-apply eligibility gate, not T1's. T1 has its own, different, two-item
  set of cheap pre-model checks (cross-`memory_class`, live-source-duplicate),
  but even when one of THOSE fires, the resulting `reject` decision is still
  appended to the log via `run_reasoning_pipeline` before the function
  returns — a predicate can change which verdict gets logged, never whether a
  row gets logged at all. Window 1's own safe-class table (472 SAFE / 153
  cross_memory_class / 127 too_many_pages / 0 pii / 0 axiom, of 752 total) is
  additional evidence for the same point: the population is not predicate-
  starved (472 of 752 are SAFE), yet the T1 log is still entirely empty. AC4 is
  therefore discharged as conditional-not-applicable: no new live-corpus
  predicate measurement was taken, because the predicates are demonstrably not
  the mechanism at fault.
- **"Decisions are written elsewhere" (candidate 3) — ruled OUT.**
  `record_reasoning_tier_decision` is the only writer of tier-decision records
  anywhere in the codebase; `REASONING_TIER_LOG_FILENAME` /
  `default_reasoning_tier_log_path` are the single source of truth for the
  path, consistently `wiki_root / "_reasoning_tier_decisions.jsonl"` at every
  call site (`wiki_root` is one variable, `knowledge_root / "wiki"`, shared with
  the `_pending_merges.md` write in the same function). Nothing else in the
  tree constructs a similarly-shaped decision record.
- **Actual defect found: an observability gap, not a wiring bug.** The write
  path is provably correct by code trace and by the two tests named above. The
  gap is that nothing ever READS the unsampled log to report tier health.
  `athenaeum calibration summary` — the one existing status surface — reads
  ONLY `athenaeum.calibration.calibration_summary`, which is fed exclusively
  by `sample_tier_decision`, itself called only on a T1 **reject** (sampled at
  `audit_sample_rate_t1_rejects`, default 7.5%) or a T2 auto-applied
  **approve**. A T1 that is fully armed, fully invoked, and correctly passing
  every proposal up (a legitimate, common outcome — "these are different
  entities") produces the exact same permanent `sampled: 0` that a T1 which
  was never invoked at all would produce. `read_reasoning_tier_decisions`
  (the unsampled reader) existed in `reasoning_tiers.py` with **zero callers**
  anywhere in the codebase before this fix — nothing had ever wired it to a
  report. This is why 16 days of silence was indistinguishable from "off" and
  required a code-reading investigation rather than a one-line status check.
  Fixed in athenaeum#1487 by extending `athenaeum calibration summary` to also
  report, per tier, the unsampled decision count and last-decision timestamp
  from the raw log, with an explicit "ARMED BUT SILENT" warning when a tier's
  own flag resolves true and its logged-decision count is zero — see
  `src/athenaeum/_cmd_calibration.py`.
- **What remains host-side.** Whether THIS store's T1 is (a) genuinely never
  invoked (e.g. the `reasoning_t1` knob's client resolves to `None` — an
  `llm.providers.reasoning_t1` / API-key issue specific to that knob, unlike
  the global provider) or (b) invoked but degrading somewhere not covered by
  the two tests above cannot be settled from a read-only mount with no
  `athenaeum.yaml` access. `athenaeum calibration summary --json` run against
  the live store, once this fix ships, will show `T1.decisions_logged` (and,
  if it comes back `0` with `armed: true`, the specific "ARMED BUT SILENT"
  line to hand to the operator as the next diagnostic step) — this is a
  reportable follow-up, not something decided here.

---

## Window 2 — T1 readout, 2026-09-15 (T1 armed 23 days; T2 held off by operator decision)

Recorded for athenaeum#787. Every command below is read-only; nothing took
`.athenaeum.lock` and no config, wiki page, or ledger was changed.

### Provenance

| | |
|---|---|
| Measured | 2026-09-15 (~19:10Z) |
| Store | `~/knowledge` (live) |
| athenaeum version | `0.21.0` |
| Deploy checkout git SHA | `70f7e70f4a601a1af46b4e9bb65cc3c38da74d99` (fast-forwarded 2026-09-15 02:16 -0400; contains PR athenaeum#1633 merge `72cd82b`) |
| `librarian.reasoning_tier_auditing_enabled` (T1) | `true` (`athenaeum.yaml:310`), armed 2026-08-23 19:30 -0400 in `~/knowledge` commit `a0a710036`. **Runtime-confirmed** via `resolve_reasoning_tier_auditing_enabled(load_config(...))` → `True` |
| `librarian.reasoning_tier_t2_auto_apply_enabled` (T2) | absent → runtime-resolves `False`. **Held off by operator decision 2026-09-15: T2 auto-apply is exercised on the eval corpus only, never live.** |
| Tiers armed | **T1 only** |
| Window | 2026-08-23 → 2026-09-15 (23 days), split at the PR athenaeum#1633 deploy (2026-09-15 06:16Z): **pre** = 23 days, **post** = 2 librarian runs (06:51Z, 11:32Z) |
| Confounders | `max_merge_sources` 5 → 8 and reasoning-trigger cadence changed the same day T1 was armed (see the 2026-08-23 arming comment on athenaeum#787) |

Revert (unchanged): set `librarian.reasoning_tier_auditing_enabled: false` or remove
the key.

### Measurement rows

| Row | Pre-athenaeum#1633 (08-23 → 09-15 06:16Z) | Post-athenaeum#1633 (2 runs) | Baseline 0 |
|---|---|---|---|
| T1 proposals seen / rejected / passed up | **0 / 0 / 0** | **0 / 0 / 0** | n/a (off) |
| `wiki/_reasoning_tier_decisions.jsonl` | absent | absent (also none under `~/.cache/athenaeum/`) | absent |
| `athenaeum calibration summary --json` T1 | — | `armed=true, decisions_logged=0, last_decision_at=null, armed_but_silent=true` | — |
| T1 census (`t1-screen` phase, PR athenaeum#1633) | not instrumented | `screened=0 unscreened=251` in **both** runs; reasons only `deliberate-name-collision:212`, `deliberate-name-structure:39`; zero `disabled` / `no-client` / `dry-run` / `no-members` / `ceiling` | — |
| T2 approve / amend / draft / escalate / auto-applied | not armed live; held by operator decision 2026-09-15 | same | — |
| Human merge-queue depth | 752 unresolved at Window 1 (09-03) | **838 unresolved, 0 resolved** | 405 unresolved, 0 resolved |
| **Sampled review of T1 rejects** | **sample size 0** — reject population is empty | **sample size 0** | — |
| Sampled review of T2 auto-applies | not armed live; held by operator decision 2026-09-15 | same | — |
| `reasoning_t1` / `reasoning_t2` spend | **$0.00 — no ledger line** (`--since 2026-08-23`: API $286.96 total, all under classify/write/resolve/topic) | **$0.00 — no ledger line** (`--since 2026-09-15`: API $1.08) | $0.00 |

The `t1-screen` census figures are **call counts, not new proposals**: every run
re-evaluates the same standing 212 name collisions and 39 qualified-name splits,
deduped on write. Actual inflow, as distinct unresolved proposal ids by
`created_at`, is 416 proposals dated 2026-08-23 onward (08-25: 22, 09-01: 283,
09-10: 35, 09-14: 22, others single digits to 19); the one proposal dated
2026-09-15 (`4d45da14c6a7`) is a name-collision proposal. athenaeum#1557 attributed the
417 proposals as of 09-14 to `name_collisions` 348, `name_structure` 39, and the
`merge.py` cluster path 30.

### Findings

1. **T1 has made zero decisions in 23 days, so the sampled-reject review cannot
   be performed.** There is no reject to sample — not a small sample, an empty
   population — confirmed three independent ways: the unsampled decision reader
   (`decisions_logged=0`), the absent log file, and a spend ledger with no
   `reasoning_t1` attribution at all. No proxy sample was substituted.
2. **PR athenaeum#1633 did not widen T1's reach; it made the zero legible.** athenaeum#1620's
   AC1 decision keeps `name_collisions` and `name_structure` deliberately
   unscreened, so T1's ceiling is the cluster path alone. Post-deploy that path
   wrote nothing (`merge pass: delta scope matched no cluster rows — nothing to
   merge`), so T1 reach in the post window is **0%**, down from a ≤7% ceiling.
3. **athenaeum#1620's closing inference ("by elimination, `enabled=False`") is
   contradicted live** for the post window: the flag runtime-resolves `True`
   from the live config. Why the ~30 pre-deploy
   cluster-path proposals produced no T1 call remains unexplained; the census
   will name the reason on the next cluster-path proposal.
4. No wrongly rejected merge was found — because none was rejected. This is
   "unexercised", not "safe".

### Recommendation

**Keep T1 armed, stop the measurement clock.** T1 costs a hard $0.00, holds no
write authority, and currently screens nothing, so turning it off buys nothing
and leaving it on costs nothing. The blocker has moved from T1 wiring to
**cluster-path inflow**: 387 of 417 recent proposals come from writers that are
unscreened by design, and the one screened writer produced zero proposals since
the census shipped. A future window should start only once the `t1-screen`
census shows `screened > 0`; until then a longer window measures the same zero.
Whether T1 should cover the name-based writers at all is a scope question for
athenaeum#1620's decision, not for this readout.

### Exact commands (delta from Window 1)

```sh
PY=~/local-deploys/athenaeum/.venv/bin/python
BIN=~/local-deploys/athenaeum/.venv/bin/athenaeum

cd ~/knowledge
"$BIN" calibration summary --json
"$BIN" spend --by-knob --since 2026-08-23
"$BIN" spend --by-knob --since 2026-09-15
"$BIN" merges count
ls -la ~/knowledge/wiki/_reasoning_tier_decisions.jsonl ~/.cache/athenaeum/
git -C ~/local-deploys/athenaeum reflog -3 --date=iso

# runtime flag resolution
"$PY" -c 'from pathlib import Path; from athenaeum.storage import load_config; from athenaeum.audit_settings import resolve_reasoning_tier_auditing_enabled as t1, resolve_reasoning_tier_t2_auto_apply_enabled as t2; c=load_config(Path.home()/"knowledge"); print(t1(c), t2(c))'

# T1 census per run (PR athenaeum#1633)
"$PY" -c 'import json,os; [print(r["ts"], r["phases"]["t1-screen"]) for r in map(json.loads, open(os.path.expanduser("~/.cache/athenaeum/run_summary.jsonl"))) if "t1-screen" in r.get("phases", {})]'

# cluster-path activity and T1 skip lines since the deploy
grep -h -E 'merge pass|T1 reasoning screen not run' \
  ~/Library/Logs/pre-dawn-sweep.out.log ~/Library/Logs/athenaeum-reasoning-triggers.err.log

# inflow as distinct unresolved proposals by created_at
"$PY" - <<'EOF'
import collections
from pathlib import Path
from athenaeum.pending_merges import parse_pending_merges
un = [p for p in parse_pending_merges(Path.home() / "knowledge/wiki/_pending_merges.md") if not p.resolved]
print(len(un), len({p.id for p in un}))
print(sorted(collections.Counter(p.created_at[:10] for p in un).items()))
EOF
```
