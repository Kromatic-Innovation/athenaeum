# tests/evals — live-API eval suite (issue athenaeum#331)

Two layers of test that share one recording pipeline.

## Layer 1 — live-API evals (`pytest -m eval`)

Deselected by default (see `pyproject.toml` `addopts = "... -m 'not eval'"`),
so regular contributor test runs and the `develop` CI job never touch the
network. The suite runs only from the `evals.yml` workflow, and only on
**manual `workflow_dispatch`** — never on push. WHEN to dispatch is not a
judgement call: the gate below decides whether a change could move a result,
and [Dispatch once, at the final reviewed head](#dispatch-once-at-the-final-reviewed-head)
is the rule for how often. (The same workflow's token-free
`embedding-suite` job still runs on push to `main`; see the workflow
header.)

### The `Evals:` receipt line (issue athenaeum#1731)

Manual dispatch is easy to forget, so `.github/workflows/eval-receipt-check.yml`
(token-free, no Anthropic key — see that workflow's header) checks every PR
to `develop` for whether it touches the **LLM surface**, the list kept in
`.github/llm-surface.txt`. When it does, the PR body must carry one of:

- **`Evals: <run-url>`** — a link to an `evals.yml` `workflow_dispatch` run
  (e.g. `https://github.com/Kromatic-Innovation/athenaeum/actions/runs/123456789`)
  whose `headSha` carries the same LLM-surface content as this PR's head (see below), whose workflow is `Evals`
  (evals.yml's own `name:`), and whose `conclusion` is `success`. Get the
  URL from `gh run view <id> --json url -q .url` after dispatching, or copy
  it from the Actions tab — the **run** URL
  (`.../actions/runs/<id>`), not a **job** URL
  (`.../actions/runs/<id>/job/<job-id>`): the job-scoped form is rejected,
  since a job id isn't a run id `gh run view` can look up. A run from a
  head SHA whose surface files have since changed, from a different event (`push` instead of
  `workflow_dispatch`), from a different workflow (e.g. a `ci.yml`
  dispatch), from a different repo, or that didn't conclude `success`
  (failed or cancelled) does not satisfy the check. The `headSha` match is on
  **content**, not on the exact commit (athenaeum#2206): a run at an earlier
  commit still satisfies the check when no path on the LLM surface differs
  between that commit and the head, so the merge wrapper's version bump, a
  merge from `develop` that leaves the surface alone, or a rebase does **not**
  need a fresh (paid) dispatch. When a receipt genuinely does not cover the
  head, re-dispatch per the rule below — once, at the final reviewed head —
  not once per push.
- **`Evals: not needed — <category>: <symbol>[, <symbol>...]`** — a
  STRUCTURED exemption, checked by the gate. See
  [The exemption vocabulary](#the-exemption-vocabulary) below. The older
  free-text form (`Evals: not needed — <any prose>`) no longer passes when the
  gate reports a changed reasoning surface: 66 of the 68 surface-touching PRs
  in the 30 days to 2026-10-30 used it, which is exactly when an exemption
  stops being read. When nothing designated changed, **no line is required at
  all** — that is the common case now, and it needs no prose either.

### The exemption vocabulary

When the gate reports a changed reasoning surface and no run covers the head,
the only line other than a receipt URL that passes is

```text
Evals: not needed — <category>: <symbol>[, <symbol>...]
```

Two things are checked, in order (`scripts/check_llm_surface_receipt.py`,
`check_exemption`), and nothing else:

1. **The category is one of exactly five.** Anything else fails, and the
   failure lists these:

   | Category | Means | Checked by |
   | --- | --- | --- |
   | `rename-only` | local or private identifiers renamed, no structural change | reviewer |
   | `log-or-error-text` | only logging, warning or exception message strings changed | reviewer |
   | `dead-code` | designated code removed that nothing reachable called | reviewer |
   | `refactor-equivalent` | restructured with identical inputs and outputs to the model | reviewer |
   | `gate-plumbing` | the change is to the gate, the surface list or the rot check itself | reviewer |

2. **The named set must EQUAL the changed set** — no missing names, no extras.
   The failure prints both sets and the difference, so there is nothing to
   guess.

The gate does **not** check that the change is what the category claims —
for any of the five. Whether a `rename-only` change really only renamed, or a
`log-or-error-text` change really only reworded a message, is the reviewer's
call (operator ruling 2026-10-30, athenaeum#2226: symbol-match only; machine
re-hash checks for those two categories are deferred until misuse is
observed). To make that call cheap, the gate publishes each changed
symbol's docstring-stripped `ast.unparse` **before and after** to the job
summary, so the reviewer reads N function bodies rather than N files. The
merger is not the author (`gh-orch-pr-merge.sh` enforces that), which is what
makes a reviewer-checked category meaningful at all.

### Dispatch once, at the final reviewed head

**This is the canonical statement of the rule** (design of record:
`docs/design/eval-trigger-surface.md` §7). The gate's own failure message
carries a one-sentence version, because that is what a dispatching agent reads
at decision time; everything else points here.

Dispatch `evals.yml` only when all three hold:

1. **Review is complete**, and no further change to a designated symbol is
   planned.
2. **The gate says an eval is required** — it reports a changed reasoning
   surface, with no covering receipt. Do not dispatch pre-emptively because a
   PR "looks LLM-ish": the gate decides.
3. **No passing run already covers the head.** Coverage is content-based (the
   bullet above), so a run at an earlier commit frequently already covers it.

Never re-dispatch:

- **because of a `develop` merge or a rebase.** Receipt coverage handles both;
  a merge that brings in somebody else's surface change was evaluated under
  that PR.
- **for a head that already has a run in flight or finished.** There is **no
  automatic retry**: a red run is a real failure to investigate, not a flake
  to re-roll (operator ruling 2026-10-30). Small-sample flakiness is fixed at
  source (athenaeum#2231), not by retrying.
- **per push while iterating on a red eval**, unless the push changes a
  designated symbol.

Iterating on a genuinely red eval is legitimate, at one run per
reasoning-changing push.

Why the rule is written down: in the 30 days to 2026-10-30 there were 23 paid
dispatches, and 19 of them went to three PR branches. On one, five dispatches
each followed a `Merge develop` with zero surface delta and one followed a
tests-only push; on another, one head was dispatched three times and a second
head twice. Each run is about USD 0.61 and — the cost that actually bites — six
to seven minutes of serial wait inside a lane.

The check runs on `opened`/`synchronize`/`reopened`/**and `edited`** — the
last one specifically so that adding the receipt line to an already-open
PR (a body edit, not a new commit) re-triggers the check without needing a
fresh push. It is not in `ci.yml`'s required-checks aggregate (matching
`embedding-pr.yml`'s convention), but it is **blocking in practice**: the
merge wrapper waits on every check on the head and will not merge past a red
one. The decision logic lives in
`scripts/check_llm_surface_receipt.py`, exercised offline by
`tests/test_llm_surface_receipt.py`; `.github/llm-surface.txt`'s own rot
check is `tests/test_llm_surface.py`.

Layers exercised end-to-end against a real Claude API call. This table was
found stale by issue athenaeum#2231's research (wrong Resolver/Recall rows, three
missing layers) and is corrected here against the tree as it stands,
file:line cited per row:

| Layer | Model | Golden set size | Floor | File:line |
| --- | --- | --- | --- | --- |
| Detector | Haiku (`ATHENAEUM_CLASSIFY_MODEL`) | 10 clusters | ≥ 8/10 | `test_detector_eval.py:36` |
| Resolver | Opus (`ATHENAEUM_RESOLVE_MODEL`) | 9 flagged pairs | ≥ 6/9 | `test_resolver_eval.py:86` |
| Classify | Haiku (`ATHENAEUM_CLASSIFY_MODEL`) | 7 raw intakes | ≥ 4/7 | `test_classify_eval.py:96` |
| Audit retirement | Haiku (`DEFAULT_CLASSIFY_MODEL`) | 6 retirement scenarios | ≥ 4/6 | `test_audit_retirement_eval.py:132` |
| Merge | Sonnet (`ATHENAEUM_WRITE_MODEL`) | 9 merge cases | ≥ 7/9, and a floor on two classes (`MERGE_CLASS_FLOORS`) | `test_merge_eval.py:75` |
| Underdetermined | Sonnet (`ATHENAEUM_WRITE_MODEL`) | 4 underdetermined cases | ≥ 3/4 | `test_underdetermined_eval.py:64` |
| Decomposition | Haiku (`DEFAULT_CLASSIFY_MODEL`) | 1 case | 1 | `test_decomposition_eval.py:61` |
| Recall | Haiku (`ATHENAEUM_TOPIC_MODEL`) | 48 probes, 12 probe_class × 2 backends = 24 cells | per-cell 0–3, see `_FLOOR_BY_BACKEND_AND_CLASS` | `test_recall_eval.py:241` |
| Attachment | the whole chain (Haiku + Sonnet) | 5 routing cases | ≥ 4/5 **(expected RED)** | `test_attachment_eval.py:157` |
| Person-hint | the whole chain (Haiku + Sonnet), person registry ON | 5 person-mention cases | ≥ 4/5 **(expected RED)** | `test_person_hint_eval.py:100` |
| First name | the whole chain (Haiku + Sonnet), person registry ON | 3 notes about a page titled with a first name only | each case | `test_first_name_eval.py` |
| Backfill | deferred until athenaeum#328 | — | — | — |

Three corrections from the pre-athenaeum#2231 version of this table, each also
fixed in the row above: **Resolver** shipped `RESOLVER_FLOOR = 6` over an
n=8 (now n=9, athenaeum#2231) golden set, not "5 flagged pairs, ≥ 4/5" (a
pre-athenaeum#345 figure the table was never updated for); **Recall** ships the
24-cell per-(backend, probe_class) structure over 48 probes described
above, not "6 prompts, ≥ 5/6"; and **Audit retirement**, **Decomposition**,
and **Underdetermined** did not appear in this table at all despite being
live `*_aggregate_floor` gates.

### Live tests outside the floors

These judge their own trials. A trial is one item asked once.

| Test | Asked | Passes when | A failure means | File |
| --- | --- | --- | --- | --- |
| Comparator, pages that agree | 12 pairs, 5 times each | no question in any trial; the six pairs picked for the order check also end `distinct`, and reach that check at least once. For the other six, `equivalent` passes | a false question in the queue; for the six picked pairs, also pages folded or left to be tried again | `test_comparator_conflict_eval.py` |
| Comparator, real contradictions | 13 pairs, 15 times each | at most 2 misses in all, 1 on a pair | a contradiction settled without a question | same |
| Comparator, allowed and forbidden | 2 pairs, 5 times each, first answer supplied | queued every time | two opposite rules settled as a reordering | same |
| Merge screen, same entity | 6 pairs, 5 times each | never rejected, no unreadable answer | a real duplicate dropped | `test_t1_merge_screen_eval.py` |
| Merge screen, different entities | 5 pairs, 5 times each | 80% rejected, each pair in most trials | a wrong merge goes on to the queue | same |
| Merge escalation quotes | 4 conflicts 3 times (patch) and once (full page), 1 appended conflict 3 times | each pair quoted in 2 of 3, at most 1 unverified; full page: at most 1 miss | a conflict raised without both sides, or not raised | `test_merge_escalate_quote_eval.py` |
| Merge escalation, hidden, controls, hard | 1, 4 and 1 items, 3 times each | every trial | a statement lost, a clean merge stopped, or a conflict merged in silence | same |
| Late people | 1 case, once | it passes | what a long note says about a person late in it is lost or put on another | `test_late_people_eval.py` |
| Triage page reader | 4 items once; the contradiction 9 times | every one of the 4; 7 of 9 | a wrong recommendation, which can be submitted without a person for a merge or a coordinate, and never for a question | `test_triage_page_reader_eval.py` |
| Privacy decisions | 45 cases, 3 times each | 90% of the private values called private; at most 5% of the public ones | the owner is asked about too much, or a public value is hidden and nobody is asked. No answer can show a private value | `test_privacy_decide_eval.py` |

A check that needs every trial stays where one wrong answer does harm by itself,
or where no run has shown it missing by chance. A way to the right outcome is not
asked of every trial (athenaeum#4525).

The page reader's contradiction case is an exception to athenaeum#2231 below: a
stochastic case that is gated, by a majority of nine reads, and not left outside
the floor. It is the only case of its kind, so outside the floor nothing would
gate it, and one read of it can miss by chance.

### How a floor is derived (issue athenaeum#2231)

**floor = the number of cases that pass DETERMINISTICALLY, never `n − 1`.**
Count the cases a suite scores correctly essentially every time; set the
floor at that count. A known-permanent miss (a case the model gets wrong
every single run) and a genuinely stochastic case must sit OUTSIDE the
required count, not be silently absorbed by it.

This matters because "floor = n − 1" quietly degenerates into a 1-trial
gate the moment a golden set contains one permanent miss: that miss
consumes the one nominal slot of slack, so the aggregate score becomes
mathematically equal to whichever remaining case is stochastic — every
run, regardless of n. That is exactly what happened to
`AUDIT_RETIREMENT_FLOOR` before athenaeum#2231 (5 of 6, with
`name_only_person_stub` a 0/23 permanent miss): 5 reds in 23 live
dispatches, all on code the stochastic case alone decided. `CLASSIFY_FLOOR`
already followed the correct rule (floor 4 of 6, one notch below the
four-case deterministic ceiling, with the suite's own permanent miss and
weak case both excluded from the required count) and never went red in
those same 23 runs — it is the pattern every suite in the table above now
follows. See each suite's own `*_FLOOR` derivation comment for its
per-case history, false-red rate, and an honest statement of what
regression it can and cannot catch (exact binomial, not a normal
approximation).

**Growing the golden set is for adding real SLACK, never for raising the
floor-to-n RATIO.** Holding a floor ratio fixed at or above a suite's true
accuracy and adding more cases makes the false-red rate *rise* toward 1.0,
not fall — more samples let the aggregate converge on the true (lower)
mean more reliably. A case added under this issue (`classify`'s
`single_project_entity`, `resolver`'s
`precedence_user_over_unsourced_deadline`) always widens the gap between
the floor and the deterministic-pass count; it never moves the floor
itself unless a genuinely new deterministic case changes that count.

**What these gates are, honestly.** At n this small (4–9 live cases per
suite), even a floor set correctly by the rule above is a **collapse
detector**, not a fine-grained regression detector: it reliably catches a
multi-case regression and, per suite, has measurably limited power
against a single-case one (see each suite's derivation comment for the
exact figure — it ranges from ~22% to 0% depending on how much slack that
suite's floor carries). Distinguishing an 85% model from a 95% model at
n=6–9 is not something a k-of-n floor can do at any k (issue athenaeum#2231's
research-findings comment §8); that would need on the order of 25–80
trials per suite, well past the ~2x cost cap in this issue's acceptance
criteria. The honest framing this repo adopts is: these floors catch
collapse cheaply; they do not measure fine-grained quality, and no
re-floor changes that.

**Carved out — do not apply this rule to Attachment or Person-hint.**
Their floors are **aspirational rather than descriptive** by a ratified
operator decision (issue athenaeum#1580 AC3, issue athenaeum#1867) — they
describe what a CORRECT librarian would score, not what the shipped one
does, and both are **red today by design**. Re-deriving either from
observed behaviour via the rule above would reverse that ratified
decision and turn an intentionally-red gate into a rubber stamp. athenaeum#2231
leaves both exactly as shipped, including Attachment's existing
`xfail(strict=False)` marker (`test_attachment_eval.py:405-411`,
issue athenaeum#1686) — that marker's own false-green hazard (a
non-strict xfail neither fails on a regression nor reports on a fix) is a
real, separate finding, flagged as a follow-up rather than decided here.
Person-hint is additionally at 80/80 (100%) across every dispatch since
the issue athenaeum#2043 fix, so on the evidence it currently needs nothing.

They are also the only layers that run the WHOLE tier chain
(`compile_file.process_one`) against a materialized wiki rather than one tier in
isolation, which is why neither has a single model in the main table.

The two are not variants of each other. Attachment passes **no**
`person_registry=`, so tier 0's person-registry consult never engages and that
layer cannot observe it at all; Person-hint passes one, which is what puts the
consult on the path. Person-hint's question is narrower and its trap is
sharper: on the shipped librarian the person page *does* change (it gains a
dated Notes bullet), so a grader asking merely "did the page change" would pass
every case. `tests/evals/person_hint.py` separates four outcomes instead
(`unchanged`, `notes_bullet`, `citation_only`, `footnoted_claim`) and scores
`notes_bullet` as a failure in every case. Its shipped-path baseline is
`docs/measurements/person-hint-baseline-2026-09-19.md` — **0 of 5**, every case
decided deterministically, with **zero** model calls.

Classify and Merge (issue athenaeum#552) cover `tiers.py`'s Tier-2 CLASSIFY and
Tier-3 WRITE/MERGE stages — see `docs/measurements/evals-inventory.md` for the full
module-by-module inventory of which stages warrant a live eval and why.

Each per-case test appends its outcome to the session accumulator; only
the aggregate floor is asserted, so single-case model noise does not
flake main. Per-case outcomes plus the run's `TokenUsage` land in
`eval-summary.json` at repo root, uploaded as a workflow artifact.

A run-level `TokenUsage` guard (`EVAL_TOKEN_CEILING`, see
`harness.py`) asserts the total spend at teardown so a golden set that
grows unnoticed cannot balloon cost silently.

### Content policy

All golden-set inputs (`tests/evals/data/{classify,detector,merge,recall,
resolver,write_tier_compare}/`) are **synthetic small-org scenarios** (the
invented consultancy "Thornhollow Advisory" and its invented tools/vendors —
e.g. Pagemoor, Hostmoor, Tallyfold). Nothing here originates from a live
knowledge tree, and every invented name is checked absent from BOTH the
local knowledge tree and the public web before it is adopted (issue
athenaeum#1496 — a prior invented name, "Meridian Advisory", turned out to
collide with a real firm because only the former was checked; several
vendor mentions also turned out to name real products). `tests/
test_eval_corpus_leakage.py` enforces the mechanical half of this on every
PR — see that module's docstring for exactly what it can and cannot catch.
Adding a case that quotes real client / colleague content is a
review-blocker.

This is a DIFFERENT set from `tests/evals/data/corpus/`, the procedurally
generated synthetic knowledge corpus used by the retrieval/shadow-parity
tests (`tests/test_eval_recall_floor.py`, `tests/test_supersession_recall.py`,
and friends) — same "every entity is invented" policy, but generated from
syllable pools rather than hand-authored, and documented separately in
`tests/evals/data/corpus/README.md`. Both are in scope for the leakage
guard above; neither originates from the other.

Every golden set must contain at least one **pass**, one **contradict**,
and one **escalate** case (per acceptance criteria).

### Running locally

```bash
export ANTHROPIC_API_KEY=sk-...   # a live key metered on your account
pytest -m eval tests/evals/ -v
```

Under the `claude-cli` provider (issue athenaeum#330) a local run costs $0 metered
against your Claude Code subscription. The `api` backend meters at Anthropic
list rates — expect single-digit cents per full run.

`-m eval` does not include the calibration sweep below; see the next section.

### The calibration sweep (`pytest -m calibration`, issue athenaeum#2287)

`tests/evals/test_attribution_eval.py` (issue athenaeum#2211) is an
**operator-run calibration sweep**, not a regression eval. It runs the
420-case synthetic attribution corpus against every candidate model, adds
3-sample agreement reruns for any class under the AUROC bar, and writes the
recommended tier per class to
`src/athenaeum/calibration_data/contact_attribution.yaml`. One full sweep
spent **3,686,060 tokens** (eval run 41325591218), over fourteen times
`EVAL_TOKEN_CEILING` (250,000).

It therefore carries `pytest.mark.calibration` **instead of** `eval`:

- `pytest -m eval` (locally, and the default `evals.yml` dispatch) never
  selects it, and the default `pytest tests/` selection deselects it via
  `addopts`.
- Its usage accumulates into the separate `calibration_session` fixture,
  guarded by its own `CALIBRATION_TOKEN_CEILING` (`tests/evals/harness.py`,
  sized to the measured sweep). `EVAL_TOKEN_CEILING` is not raised for it.
- `tests/evals/test_containment_ci_wiring.py` fails if it re-enters the
  default or `-m eval` selection.

**Issue athenaeum#2343:** the corpus is being resized to ~650 cases (~130
per class, up from 420), so `CALIBRATION_TOKEN_CEILING` is raised to
6,500,000 and the `calibration` job's `timeout-minutes` to 300 (see
`tests/evals/harness.py` and `.github/workflows/evals.yml` for the sizing
rationale).

**Raw responses are recorded by default for this job**, independent of the
workflow's `record` input (that input governs the `eval` job only; its
default is unchanged). The "Run calibration sweep" step always sets
`ATHENAEUM_EVAL_RECORD=1`, and the "Upload recorded fixtures" step uploads
the `calibration-recorded-fixtures` artifact (30-day retention)
unconditionally (`if: always()`), so a failed or timed-out sweep still
leaves replayable fixtures instead of losing them with the runner.

**Where the summary goes (athenaeum#2729):** by default the sweep writes its
JSON summary (`calibration-summary.json`) into a fresh temporary directory and
prints the path at session end, so a local run never modifies the tracked
`calibration-summary.json` at the repo root. To keep a copy deliberately, pass
`--calibration-summary=<path>` (CI's "Run calibration sweep" step does exactly
that, with `calibration-summary.json`).

The sanctioned way to run it in CI is a dispatch with `suite=calibration`.
That runs ONLY the `calibration` job and skips the default `eval` job:

```bash
gh workflow run evals.yml --repo Kromatic-Innovation/athenaeum --ref <branch> -f suite=calibration
```

The job uploads two artifacts: `calibration-results`
(`calibration-summary.json` plus the regenerated
`contact_attribution.yaml`) and `calibration-recorded-fixtures` (the raw
recorded responses under `tests/fixtures/recorded/`, see "Layer 2" below).
Download `calibration-results` and commit the record in a follow-up PR.

**To replay a calibration run offline:** download the
`calibration-recorded-fixtures` artifact, extract it so its contents land
at `tests/fixtures/recorded/` in a checkout of the branch that was
dispatched, then run the replay suite (`tests/test_recorded_fixtures.py`,
see "Layer 2" below) against those fixtures -- no network, no credential.

Locally: `pytest -m calibration tests/evals/ -v` (with a live key).

**Why no model decides that a value may stay** (athenaeum#4000). A model reads the flagged
values of a page and says which are private. Whether it may also clear one was tried with a
second call that checked each clear against the words of the page. On 2026-12-30 seven variants
of that call were asked about the same 123 values of invented pages, twice each. The rule for a
winner was written down before the first run: no private value and none the page does not explain
is let through, and at least 85% of the public ones on the new pages are kept.

| Variant | Model | Public kept, new pages | Public kept, old pages | Private let through | Unexplained let through | Cost | Run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A: as first built | claude-haiku-4-5 | 2/74 | 10/22 | 0/86 | 0/64 | $0.25 | 52848678669 |
| B | claude-haiku-4-5 | 74/74 | 22/22 | 2/86 | 15/64 | $0.28 | 52848678669 |
| C | claude-haiku-4-5 | 74/74 | 22/22 | 0/86 | 31/64 | $0.27 | 52848678669 |
| D: A, stronger model | claude-sonnet-5 | 0/74 | 0/22 | 0/86 | 0/64 | $0.91 | 52850425053 |
| E: B, stronger model | claude-sonnet-5 | 10/74 | 0/22 | 0/86 | 0/64 | $1.01 | 52850425053 |
| F: a clearer question | claude-haiku-4-5 | 74/74 | 22/22 | 2/86 | 19/64 | $0.28 | 52855089442 |
| G: F, stronger model | claude-sonnet-5 | 71/74 | 21/22 | 0/86 | 1/64 | $0.99 | 52861901712 |

No variant won. G came close: one of the two answers about one street address let it through, on a
page with nothing but a comment that called it the office address of a company. F and G were worded
after the results of A to E were seen, so a good result of theirs would have said less. So a model
only takes values off a page, and the owner answers for the rest. The code, the prompts and the
pages of the sweep are in commit c29d463dad5a5e6d5c633a42b74f28c71acef984 of the pull request for
athenaeum#4000, for whoever tries again. With other pages: these are known by now.

**A calibration run is not an `Evals:` receipt.** It does not run the default
suite, so do not cite one on a PR. A PR's receipt is a `suite=default`
dispatch. The gate enforces this: besides the run's own `success`
conclusion, `scripts/check_llm_surface_receipt.py` requires the run's
`Live-API eval suite` job to have concluded `success`, and a calibration
dispatch skips that job.

## Layer 2 — recorded-response fixtures (regular CI)

`tests/fixtures/recorded/<layer>/<case_id>.json` stores the raw response
body from a live eval run, plus the request's model id and a
**prompt hash** (sha256 of the canonicalised system + messages).

The replay tests live at `tests/test_recorded_fixtures.py` — **no `eval`
marker**, so they run on every PR. They reconstruct the same prompt the
live suite would send, feed a stub client that returns the recorded
response, and assert the parser accepts it.

### Staleness contract

Each replay test's stub client re-computes the prompt hash and compares
it to the fixture's stored hash. On mismatch it raises
`FixtureStaleError` with the exact message

> `fixture stale — re-run evals with --record: tests/fixtures/recorded/<layer>/<case_id>.json`

so a prompt edit fails the corresponding replay tests until the fixtures
are re-recorded.

### Re-recording

```bash
# Via GitHub Actions (preferred — logs live in the workflow run):
gh workflow run evals.yml -f record=true
# Then download the ``recorded-fixtures`` artifact and open a follow-up
# PR committing the drift.

# Locally (needs an ambient API key):
pytest -m eval tests/evals/ --record
git add tests/fixtures/recorded/
git commit -m "evals: re-record fixtures after prompt edit"
```

### Seeding the `decomposition` layer (issue athenaeum#1581, not yet seeded)

The layer ships with its fixture directory empty and **absent from
`tests/fixtures/recorded/seeded-layers.yml`** — the never-seeded state, which
the replay suite passes trivially (athenaeum#551). It has exactly one metered
case, `decomposed_hub_new_intake`; the layer's other three cases are
deterministic and are graded with no key in
`tests/test_eval_decomposition.py`.

Seeding it is a metered operator action. The command:

```bash
gh workflow run evals.yml -f record=true --repo Kromatic-Innovation/athenaeum
```

Then download the `recorded-fixtures` artifact from that run, commit
`tests/fixtures/recorded/decomposition/decomposed_hub_new_intake.json`, and
append to `seeded-layers.yml` in the same PR:

```yaml
  decomposition:
    date: <ISO date of the run>
    run: https://github.com/Kromatic-Innovation/athenaeum/actions/runs/<id>
```

A layer added to that manifest MUST keep a non-empty fixture directory, so
append the key only once the fixture is committed alongside it. Update
`docs/measurements/decomposition-baseline-2026-09-10.md` with Case D's
observed result at the same time — the baseline's Case D row currently reads
"not yet measured".

### Seeding the `person_hint` layer (issue athenaeum#1867, not yet seeded)

Same never-seeded state as `decomposition` above: the fixture directory ships
absent and the layer is **not** a key in
`tests/fixtures/recorded/seeded-layers.yml`, so the replay suite passes
trivially (athenaeum#551) and zero-key CI stays green and honest.

Seeding it is a metered operator action, and for this layer it is also
**premature until athenaeum#1866 lands**. On the shipped librarian every case
is claimed by tier 0 with zero model calls, so a `record=true` run would
capture no responses at all — there is nothing to seed yet. Once the routing
change lands and the cases reach tiers 1-3:

```bash
gh workflow run evals.yml -f record=true --repo Kromatic-Innovation/athenaeum
```

Then download the `recorded-fixtures` artifact, commit
`tests/fixtures/recorded/person_hint/*.json`, and append to
`seeded-layers.yml` in the same PR. A layer added to that manifest MUST keep a
non-empty fixture directory, so append the key only once the fixtures are
committed alongside it. Re-take
`docs/measurements/person-hint-baseline-2026-09-19.md` LIVE at the same time —
the offline instrument that produced it is only valid while the layer makes no
model calls.

### Re-deriving instead of re-recording (no live key available)

A real re-record needs a live `ANTHROPIC_API_KEY` (or the `claude-cli`
provider). When neither is available — as in an offline/CI-only
environment — and the prompt edit is a **pure find-and-replace rename**
(for example: an invented name in a case turned out to collide with a real
one, per issue athenaeum#1496), `scripts/rederive_recorded_fixture.py` can
mechanically re-derive the affected fixtures instead:

```bash
.venv/bin/python scripts/rederive_recorded_fixture.py --apply \
  --rename "OldName=NewName" --rename "oldname=newname"
git add tests/fixtures/recorded/
git commit -m "evals: re-derive fixtures after renaming OldName -> NewName"
```

This is legitimate ONLY for a pure substitution: the tool drives the same
call path the corresponding test drives, then proves the ONLY difference
between the old and new prompt is the declared `--rename` pairs (by
reverting the new prompt and checking it hashes to the fixture's stored
hash) before touching anything. A fixture whose prompt changed for any
other reason — reworded prose, a different scenario, an unrelated prompt
edit — is refused and stays stale; re-record it for real instead. Every
re-derived fixture carries a `rederived` provenance block recording the
pre-rename hash and a digest of the rename map, so it is never mistaken for
a fresh live recording. See the script's module docstring for the full design and
`tests/test_rederive_recorded_fixture.py` for the proof it works both ways.

## Layer 3 — containment harness (`tests/evals/containment.py`, issue athenaeum#1521)

Generic machinery for the (future) north-star arm comparison — a grid of
probes x arms x corpus-scales x replicates. Bradley-Terry fitting and the
actual arm-comparison rollouts are OUT of this layer's scope; it only
provides the containment the real comparison will need:

- **Pre-flight spend gate** (`price_grid`) — prices a planned grid against
  `athenaeum.models.TokenUsage`'s per-model rate table (the same table
  every other cost estimate in this repo uses) and refuses to start
  (`SpendCeilingExceededError`) above a declared `--max-spend`.
- **Append-only result store** (`ResultStore`, `run_grid`) — one JSONL line
  per completed cell, flushed and `fsync`'d immediately, keyed by
  `(probe, arm, corpus_scale, replicate)`. A resume reads the store once
  and never re-executes a cell already present. Appends serialise on a
  per-store lock, so `run_grid(..., workers=N)` (and `north_star_cli.py`'s
  own `--workers`, default 4) can run N cells at a time without two of them
  interleaving a partial line. Above `workers=1` the row ORDER is completion
  order, not grid order — the SET of rows is the contract.
- **Planned-count sidecar** (`write_planned_cells` / `read_planned_cells`) —
  `<store>.planned.json`, written before the first cell runs, is how a
  report tells "all 1392 cells" from "the 300 that fit before the job timed
  out" and renders a `partial: N of M cells` banner. Absent or unreadable
  means "cannot tell", which renders no banner.
- **`--scale` knob** (`build_grid`, `SCALE_BUDGETS`) — `smoke`/`small`/`full`
  cap the same four axes through the SAME function; `smoke` always
  collapses to a single cell, so it is runnable without thinking about cost.
- **Separate rollout ceiling** (`rollout_session.py`, `ROLLOUT_TOKEN_CEILING`)
  — agent-rollout token usage must never accumulate into `EVAL_TOKEN_CEILING`
  (see that module's docstring for the collision this avoids). Its own
  pytest fixture (`rollout_session`, `tests/evals/conftest.py`) and its own
  marker (`rollout`, deselected by default alongside `eval`/`embedding`) are
  registered now so the future rollout-eval work needs no wiring changes.
- **`--max-tokens`, and the ceiling derived from `--max-spend`** (issue
  athenaeum#1754) — the constant above is now only the fallback for a run
  that names neither. `north_star_cli.py --max-tokens N` sets the run's
  ceiling outright; omitted, it is derived from `--max-spend` at `--model`'s
  rate and `NORTH_STAR_CELL_TOKEN_ESTIMATE`'s input/output mix
  (`containment.tokens_for_spend`), so the dollar knob an operator already
  sets governs the token guard too. Run 35200779015 is why: dispatched at
  `--max-spend 75`, it died at 392 of 1392 cells on the 2,000,000-token
  constant with about $73 still authorized.

### Running the cli-mode spot-check (issue athenaeum#1819)

`--mode cli` spawns a real, logged-in `claude -p` for every PULL-family and
native-memory cell instead of driving the Anthropic Messages API directly
(`--mode api`, the default) -- the fidelity check against the actual
production surface. It costs real tokens, needs a local `claude` login, and
is never run in CI.

1. **Isolate the config.** Set `CLAUDE_CONFIG_DIR` to a directory that
   already carries a working `claude` login before dispatching -- cli mode
   REFUSES to start otherwise (`tests.evals.rollout._require_isolated_cli_config`),
   rather than silently falling back to your real `~/.claude.json` and
   firing your own `SessionStart` hooks inside the eval. On macOS the CLI's
   login is keychain-backed, so this directory has to come from a real
   login (for example `claude setup-token`, or copying aside a directory
   you already logged in with) -- there is no way to mint one offline that
   still authenticates; see `tests/evals/rollout.py`'s own module docstring
   for why an auto-seeded directory is not an option here.
2. **Recall is pre-approved automatically.** `build_pull_argv` passes
   `--allowedTools mcp__athenaeum__recall mcp__athenaeum__read_entity`, so a
   non-interactive PULL/PUSH_BREADCRUMB_PULL cell no longer stalls on an
   unresolved MCP permission prompt (defect 1). Nothing to set for this.
3. **On a subscription-only machine (no `ANTHROPIC_API_KEY`), set
   `ATHENAEUM_LLM_PROVIDER=claude-cli`.** `--mode cli` only routes the
   PULL-family and native-memory cells through a spawned `claude -p`; the
   run's single-shot arms (`NONE`, `PUSH_PAGES_UPPER_BOUND`,
   `PUSH_BREADCRUMB`, `ORACLE`) still call `tests.evals.harness.build_live_client`
   directly, which aborts with `RuntimeError: no LLM backend available` if
   neither `ANTHROPIC_API_KEY` nor `ATHENAEUM_LLM_PROVIDER=claude-cli` is
   set (issue athenaeum#1826: this is exactly where the first attempt of
   the 2026-09-18 round aborted). Set both env vars together for a
   subscription-only run to work end to end.
4. **Dispatch**, a full six-probe command covering the single-shot,
   push-breadcrumb, and native arms in one run:

   ```sh
   CLAUDE_CONFIG_DIR=/path/to/isolated-claude-config \
     ATHENAEUM_LLM_PROVIDER=claude-cli \
     python -m tests.evals.north_star_cli \
     --mode cli --scale smoke --corpus-scales medium \
     --search-backend vector \
     --probes abstain_unknown_policy,abstain_unknown_client,pto_allowance,confidentiality_rule,bluewater_terms,onboarding_length \
     --claude-binary claude
   ```

5. **Read the header.** The generated report prints `harness failures: N`
   (cells excluded from correctness/cost because a turn ended on an
   unresolved permission request, a `push_breadcrumb`/`push_breadcrumb_pull`
   cell delivered an empty breadcrumb for a non-abstention probe, or a
   native cell answered as an unauthenticated `claude -p` session -- see
   `RolloutRecord.harness_failure`) and `config isolated: yes|no|mixed` for
   any store carrying a cli-mode row (`RolloutRecord.config_isolated`). A
   harness failure is never graded as an ordinary miss; re-run the affected
   cells (or the whole spot-check) rather than trusting a report with a
   non-zero harness-failure count.

### Opt-in tool passthrough on the subscription backend (issue athenaeum#1951)

`--mode api` on `ATHENAEUM_LLM_PROVIDER=claude-cli` requires `--cli-tool-passthrough`
(preflight-refused at exit code 2, before any cell runs, otherwise) -- the subscription
backend's `ClaudeCliClient` cannot run a tool-using arm without it (this is the
athenaeum#1936 root cause: the backend used to silently drop `tools=` and record zero tool
calls with no error). `--mode cli` is unaffected -- it already spawns `claude -p` with a
scoped MCP config, so there is nothing for this flag to opt into.

```sh
ATHENAEUM_LLM_PROVIDER=claude-cli python -m tests.evals.north_star_cli \
  --mode api --cli-tool-passthrough --scale smoke --corpus-scales medium \
  --probes pto_allowance --claude-binary claude
```

- **No env fallback** -- always pass the flag explicitly; there is no
  `ATHENAEUM_CLI_TOOL_PASSTHROUGH` equivalent of `ATHENAEUM_EVAL_MODE`.
- **Refused together with `--phase2`** (exit code 2, same preflight): Phase 2's writer arm
  mutates its materialized store and is out of scope for this transport.
- **Residuals** (see `docs/modules/provider.md`'s "tool passthrough (eval-only)" section
  for the full list and the golden argv): the MCP tool-description truncation at 2048
  characters, and the native arms' tools showing up to the model as `mcp__harness__grep` /
  `mcp__harness__read` rather than the bare name the `api` backend's own tool schema uses.
  Neither is fixed by this flag; both are recorded so a report comparing this arm against
  the `api` backend can account for them.

### Behavioural preflight (issue athenaeum#1959)

A live run (not `--dry-run`, not `--floor-scan`) runs a one-group behavioural preflight by
default, serially, before the first grid worker starts: one `push_breadcrumb_pull` cell at
corpus scale `core`, built with the exact same client construction `_run_group` uses for a
real group. It asserts the one thing a config-only refusal cannot: that the behaviour this
driver is about to measure actually happens. Origin: the 2026-10-04 retro on athenaeum#1936,
where the first full-grid dispatch on the claude-cli subscription backend burned about four
hours of tokens over 384 cells with zero of them recording a tool call, because the CLI
client ran text-only. The disposition that caught the *next* blocker before any replicate
spend was a preflight run by hand; this issue moves that check into code.

- **What is asserted.** The preflight cell's `recall_called` must be `true`. When the
  resolved provider is `claude-cli`, a `CliToolBridgeError` from
  `ClaudeCliClient.run_tool_loop` (bridge never connected, `apiKeySource` not `"none"`, a
  `hook_started` event, or no init event at all) is reused unchanged -- not reimplemented
  here. Either failure aborts `main` with **exit code 2** before any grid cell runs; stderr
  names the probe, the arm, the provider, and (for the `recall_called` check) the recorded
  `tool_calls` count.
- **A probe that legitimately never calls recall fails closed.** That is deliberate: the
  alternative is a silent, multi-hour, zero-signal grid, which is exactly the failure this
  issue exists to remove. Pick a different probe with `--preflight-probe <id>` (default: the
  first entry of the probe list) and re-run.
- **`--no-preflight`** skips the check entirely; the report header then reads
  `preflight: skipped (--no-preflight)`. Neither flag has an env-var fallback -- always
  explicit.
- **The sibling store.** Preflight rows are appended to `<store>.preflight.jsonl`, never to
  `--store` itself -- a store-local collision (the preflight's default probe/scale/replicate
  commonly coincides with the real grid's own first group) would otherwise let the real
  grid's matching group read as already-done and silently skip it. `read_planned_cells` for
  the real `--store` counts only the real grid's cells; the preflight re-runs on every
  invocation and is not itself resume-aware.
- **Cost accounting.** The preflight's cells count toward `--dry-run`'s projection, the
  `--max-spend` price, and the token ceiling -- `--dry-run` prints an extra
  `preflight: N cells would run` line and still makes zero calls.
- **On success**, one line prints before the grid starts (and the same fields land in the
  report header): `preflight: ok provider=<p> probe=<id> arm=push_breadcrumb_pull
  recall_called=true tool_calls=<n>`, plus `apiKeySource=none` for the claude-cli provider.

### What `rollout` means (issue athenaeum#1742)

`rollout` means **this test costs tokens** — it constructs a live LLM
client, spawns the real `claude` binary, or is gated on
`ANTHROPIC_API_KEY` / `ATHENAEUM_LIVE_TESTS`. It is NOT a blanket marker
for every test under `tests/evals/rollout.py` and its sibling modules: a
test that renders a report from synthetic fixtures, round-trips a payload,
or drives a stub CLI runs offline and carries no marker at all, even when
it lives in the same file family as a live one. `test_north_star_report.py`,
`test_rollout.py`, `test_north_star_cli.py`, `test_rollout_payload.py`,
`test_rollout_push_breadcrumb_spike.py`, `test_rollout_api_mode.py`,
`test_rollout_api_mode_hardening.py`, `test_rollout_mode_labelling.py`,
`test_north_star_concurrency.py`, and `test_north_star_partial_safety.py`
are all token-free and run in `ci.yml`'s default job;
`test_rollout_pull_spike.py`,
`test_rollout_native_spike.py`, and `test_rollout_native_writer_spike.py`
spawn the real `claude` binary and stay `rollout`-marked.
`tests/evals/test_containment_ci_wiring.py::test_rollout_deselected_tests_are_actually_live`
enforces this mechanically for `rollout`: every module still carrying
`pytest.mark.rollout` must reference a live client, the `claude` binary, or
a live-test env gate in its own source. `eval`- and `embedding`-marked
modules are out of that check's scope — their own `pyproject.toml` marker
reason strings already document the live cost they mean.

Try it locally: `python -m tests.evals.containment_cli` (defaults to
`--scale smoke`, zero cost, zero flags needed). Offline, machine-checked in
`tests/evals/test_containment_*.py` and `tests/evals/test_rollout_ceiling_separation.py`
— none of it runs in `ci.yml` or `evals.yml` (`tests/evals/test_containment_ci_wiring.py`).

## Layer 4 — four-arm rollout runner (`tests/evals/rollout.py`, issue athenaeum#1522)

The runner Layer 3's containment machinery was built for: one probe run
across all four memory-delivery arms — `NONE` / `PUSH` / `ORACLE` / `PULL`
(`tests.evals.rollout.Arm`) — against a materialized corpus at a chosen
scale (`run_probe_all_arms`), captured as a `RolloutRecord` per (probe, arm)
pair with a per-TURN token-usage series (not only a summed-per-task total —
issue athenaeum#1523 needs the series), tool calls, and the raw transcript.

The arms split unevenly on purpose:

- **NONE / PUSH / ORACLE** (`run_none` / `run_push` / `run_oracle`) are
  single-shot completions — only the assembled context differs. They reuse
  `tests/evals/harness.py`'s `EvalSession.observe_response` / provider call
  shape directly rather than a second provider abstraction. PUSH's context
  is exactly what `athenaeum.recall_service.recall_search` would deliver;
  ORACLE's is the probe's ground-truth pages verbatim (the retrieval
  ceiling); NONE gets nothing.
- **PULL** (`run_pull`) is a real tool-use loop: it spawns `claude -p` with
  a scoped `--mcp-config` exposing only athenaeum's `recall` tool plus
  `--output-format stream-json --verbose`, so whether the model *chooses*
  to call recall is directly observable in the stream
  (`parse_pull_stream`). Not calling recall is a recorded outcome, never an
  error. `src/athenaeum/provider.py`'s own text-only CLI pinning
  (`--tools ""` / unscoped `--strict-mcp-config`, athenaeum#906/#775) is
  untouched — this is a sibling argv builder, not a parameterization of it.

**`ATHENAEUM_EVAL_HOOK` — which `UserPromptSubmit` hook the PUSH_BREADCRUMB
arms spawn.** `run_push_breadcrumb`/`run_push_breadcrumb_pull` build their
context by actually running a real hook subprocess
(`build_push_breadcrumb_context` → `query_hook` →
`tests.evals.rollout.resolve_user_prompt_hook`), never a Python
reimplementation of its ranking/clamp/budget logic. By default that hook is
the packaged adapter console script (`athenaeum-claude-hook`,
`src/athenaeum/claude_code_adapter.py`) — the live path since the
athenaeum#1361 cutover, resolved from the active environment (`PATH`, or a
sibling of the running interpreter), never a hardcoded path. Set
`ATHENAEUM_EVAL_HOOK=shell` to fall back to the retired
`examples/claude-code/user-prompt-recall.sh` instead — a one-release escape
hatch so the two paths can still be compared side by side in this harness;
it does not resurrect the shell implementation as a shipped default.

The PULL spike (proving the subprocess actually reaches the scoped MCP
server and that `stream-json` records the call) is reproduced as a test —
`tests/evals/test_rollout_pull_spike.py` — split into an unauthenticated
half (spawns the real `claude` binary, asserts the `system`/`init` event
names athenaeum connected with `mcp__athenaeum__recall` available; skips
cleanly if `claude` is absent) and a credential-gated half (the actual
tool-use decision; gated on `ATHENAEUM_LIVE_TESTS=1` plus `claude` on
`PATH`, mirroring `tests/regression/test_live_prompt_regression.py`'s
gating idiom). `tests/evals/test_rollout.py` covers the stream-json parser
and all four arms offline, against a committed redacted fixture
(`tests/evals/data/rollout/pull_stream_spike.jsonl`) and
`tests.conftest.FakeLLMClient` — no network, no subprocess.

`test_rollout_pull_spike.py` carries `pytest.mark.rollout` (it spawns the
real `claude` binary); `test_rollout.py` is token-free and unmarked (issue
athenaeum#1742) — see "What `rollout` means" below. Rollout token usage is
recorded on a caller-supplied `EvalSession` (typically the `rollout_session`
fixture), never `harness.EVAL_TOKEN_CEILING`'s own accumulator.

## Layer 5 — Phase 2 write path (`tests/evals/write_path.py`, `north_star_cli.py --phase2`, issue athenaeum#1726/#1830)

Layer 4 above grades a READ over an already-finished store. Phase 2 grades
the WRITE that produced one.

**The arm (issue athenaeum#1830, operator ruling on
Kromatic-Innovation/athenaeum#1791 comment 5732689494):** "the librarian is
not a fact writer and never acts as one in production; it files what Claude
(or an adapter) has already written into raw intake." So the athenaeum
write-path arm is *the native writer's own memory files, compiled by the
librarian* — `tests.evals.write_path.compile_native_memory_files` takes
`NativeWriterResult.memory_files` (`run_native_writer_dispatch`,
`tests/evals/rollout.py`), materialises them under `raw/auto-memory/` in
production intake shape (one file per native memory file; a filename that
misses `athenaeum.intake.AUTO_MEMORY_FILE_RE`'s convention is refiled under
`reference_`, a named adaptation, not a claim about what Claude wrote — see
that function's own docstring), and runs the SAME production entrypoint
`athenaeum.librarian.run` every other compile path in this suite uses.
Retention is scored on the result with
`tests.evals.north_star_report.compute_write_path_stats` — "Claude's
memories versus Claude's memories after filing," not raw observations
compiled directly.

`north_star_cli.run_phase2` always runs `native` before `athenaeum` for a
given corpus scale (the athenaeum group's input IS the native group's
output), auto-including `native` as a dependency even when
`--phase2-systems athenaeum` is passed alone. A scale whose native result is
unavailable (never run, or its materialized memory directory could not be
recovered on resume) marks the athenaeum cell a HARNESS FAILURE, never a
silent zero — see `north_star_cli._run_phase2_group`'s own docstring.

**Filing loss** (AC2): a second, separate retention row
(`tests.evals.north_star_report.FilingLossStats`/`compute_filing_loss_stats`)
scores the compiled store against the tokens the NATIVE writer itself
already retained, not the full observation stream — so filing loss is
distinguishable from Claude's own write loss. A token Claude never wrote
down at all is a native write loss (visible on the ordinary
`WritePathStats` row for `system="native"`), never a filing loss.

**Lost token ids** (AC "name the lost facts"): `WritePathStats.lost_token_ids`
names the durable planted tokens missing from the compiled store, per
system/scale, rather than leaving a reader to infer them from a bare count.

**Transient grading** (`Observation.retain=False`, issue athenaeum#1824/#1830):
a transient (temporary-outage-shaped) observation's planted token grades
CORRECT when absent from the compiled store, or present only on page(s)
carrying a short decay bucket (`daily`/`weekly`, `athenaeum.models.MEMORY_BUCKETS`)
or a near-term `valid_until` (within two weeks of the observation's own
timestamp) — and WRONG only when filed durably (no decay signal, or a
long-horizon `valid_until`). Keeping a transient fact is only a defect if it
is filed as if it will never expire.

**Diagnostic-only path:** `compile_observation_stream` (compiling raw
observations directly, bypassing the native writer entirely) is unchanged
in signature and still exported/tested — it is the job the librarian never
performs in production, so it feeds no default Phase 2 row or report
section anymore; see `docs/measurements/write-path-retention-2026-09-18.md`
for the measurement it originally produced.

Offline coverage: `tests/evals/test_write_path.py` (the compile drivers,
against `tests.conftest.FakeLLMClient`, no network), `tests/evals/test_write_path_stats.py`
(`compute_write_path_stats`/`compute_filing_loss_stats`, pure computation),
`tests/evals/test_phase2_cli.py` (CLI flags, the sibling-JSONL resume
contract, and `main()` end to end with both producers stubbed).

### CI artifacts (issue athenaeum#1834)

`evals.yml` passes `--materialize-root measurements/materialize` (a path
under `$GITHUB_WORKSPACE`, not the CLI's own default `tempfile.mkdtemp()`
outside it — see `north_star_cli.main`), so the grid's per-worker
materialized corpus trees land at
`measurements/materialize/w<slot>/<scale>-<replicate>/` and Phase 2's
groups land at `measurements/materialize/phase2/<system>-<scale>/`
(`north_star_cli._run_phase2_group`'s own `group_root`).

The `north-star-report` artifact (report markdown, result store JSONL,
planned-count sidecar, Phase 2 sibling JSONL) was previously the only
artifact this workflow uploaded, and it carries Phase 2's retention
*statistics* only — a filing-loss row
(`write_path_filing`/`FilingLossStats`, issue athenaeum#1830) names lost
token ids with no way to see which compiled page should have carried them.
A second artifact, **`north-star-phase2-artifacts`**, ships the files
themselves whenever `--phase2` ran:

| Path glob | Contents |
| --- | --- |
| `measurements/materialize/phase2/*/native/memory/**` | Each `native-<scale>` group's memory files — one topic file per page (`run_native_writer`/`run_native_writer_api`'s `memory_dir`), the native writer's raw output. |
| `measurements/materialize/phase2/*/knowledge/**` | Each `athenaeum-<scale>` group's compiled store — the librarian's wiki pages plus its own run log (`compile_native_memory_files`'s `group_root / "knowledge"` target). |

Both globs are deliberately narrower than `phase2/**`: the read grid's own
per-worker wiki trees and search-index caches (including the vector index)
share the SAME `--materialize-root` and would otherwise balloon this
artifact with data a filing-loss diagnosis never reads. The step runs
`if: always()` (a run killed mid-Phase-2 still leaves whichever
`(system, scale)` groups completed) and warns rather than fails when
neither directory exists — the common case, since `--phase2` defaults off.

## Build prerequisites

- CI pulls `ANTHROPIC_API_KEY` from 1Password at run time
  (`op://Infrastructure/Anthropic - evals-ci/credential`, read with the
  existing org `OP_SERVICE_ACCOUNT_TOKEN` secret) — no raw key is stored
  as a GitHub secret. Until that op item is provisioned the load step is a
  no-op and the harness skips every eval case cleanly; the workflow is
  dispatch/main-push only, so it cannot break develop CI.
- Fixtures are safe to commit (synthetic-input only, per the content
  policy above).
