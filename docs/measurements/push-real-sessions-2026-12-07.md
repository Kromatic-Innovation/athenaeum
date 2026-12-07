<!-- SPDX-License-Identifier: Apache-2.0 -->

# The 0.29.0 per-turn push in real sessions, 2026-12-07: the use-rate target is missed, recall-through holds

Issue athenaeum#3068 (real-session half).

**Results in five lines.**

1. **Interactive session use rate (LLM rule): 0.114 (12/105), 95% interval 0.057 to 0.181. Target: at
   least 0.20. Missed.** The upper bound of the interval is below the target. The point estimate equals
   the 2026-11-15 reading (0.114, 12/105). The two samples are different tasks; the identical value is a
   coincidence of the counts.
2. **Recall-through: 0.063 (15/239), 95% interval 0.015 to 0.115. Target: not below 0.036. Met on the
   point estimate.** The interval's lower bound is below 0.036, so this does not show a rise. It shows
   no fall. The 15 relevant recalls come from 7 of 105 tasks.
3. **Raw pulls per pushed window, counted without labels.** Since 0.29.0 shipped, 44 of 1,324 interactive pushed
   windows (3.3%, session-cluster 95% interval 2.4% to 4.4%) hold an Athenaeum pull (`recall` or
   `read_entity`). In the week before the deploy it was 13 of 226 (5.8%, 3.1% to 8.5%), and section 5
   of `pull-diagnosis-2026-11-21.md` had 42 of 679 (6.2%). Headless pulls went from 0 to 51 of 914
   windows (5.6%, 4.2% to 7.1%). These are not recall-through: they count every pull, relevant or not.
4. **Bullet pages per turn stayed flat. Pages named per turn and push tokens per turn rose.** The push
   bullets carry a mean of 11.6 pages per interactive window, against 13.8 the week before (median 7 in
   both). Counting the new linked-neighbour lines as well, a window names a mean of 15.6 pages (median
   10). Push tokens rose from a mean of 537 to 829 per interactive window (1.5x), and from 272 to 501
   per push (1.8x). No push exceeded the 1,200-token budget, before or after.
5. **The grid half was already read, in PR athenaeum#3095** (`combined-push-grid-2026-11-21.md`).
   It was not re-run here.

The labels were made by an LLM (section 8), not by a person. As in the 2026-11-15 report, read every
labelled number as "against LLM labels".

## 1. Targets, set before the change, and their status

The targets come from section 6 of `pull-diagnosis-2026-11-21.md` (push-carrying lever) and from
athenaeum#3068.

| Target | Before (2026-11-15, interactive) | Target | This run | Met? |
| --- | --- | --- | --- | --- |
| Session use rate, LLM rule | 0.114 (12/105, session bootstrap 0.064 to 0.165) | at least 0.20 | **0.114** (12/105); session bootstrap 0.057 to 0.181; Wilson 0.067 to 0.189 | **missed** |
| Recall-through | 0.036 (14/385, session bootstrap 0.014 to 0.062) | not below 0.036 | **0.063** (15/239); session bootstrap 0.015 to 0.115; Wilson 0.038 to 0.101 | **met** on the point estimate; the interval includes 0.036 |
| Gain not from more pages per turn | n/a | pages per turn not up | Bullet pages: 11.6 against 13.8 mean per interactive window (median 7 and 7). Bullet pages plus neighbour lines: 15.6 (median 10) against 13.8 (median 7) | holds on bullets. Once neighbour lines count, pages per turn rose. The recall-through reading does not depend on pushed pages |
| Gain not from exceeding the token budget | n/a | no push over budget | 0 of 2,188 interactive and 0 of 925 headless pushes over 1,200 tokens | holds |

One target is missed. The miss is filed as athenaeum#3743.

**Other labelled readings, interactive, beside 2026-11-15** (session-cluster bootstrap; one task per
session here, so it equals the task bootstrap):

| Metric | 2026-11-15 | 2026-12-07 |
| --- | --- | --- |
| Push coverage | 0.527 (203/385) [0.444, 0.600] | 0.410 (98/239) [0.310, 0.504] |
| Push coverage, required pages only | 0.310 (9/29) | 0.269 (7/26) [0.080, 0.478] |
| Recall-through of pushed | 0.049 (10/203) [0.010, 0.093] | 0.051 (5/98) [0.000, 0.114] |
| Use precision, citation rule | 0.000 (0/28) | 0.000 (0/18), Wilson upper 0.176 |
| Use precision, LLM rule | 0.143 (3/21) [0.031, 0.316] | 0.353 (6/17) [0.133, 0.571] |
| Session use rate, citation rule | 0.038 (4/105) [0.000, 0.087] | 0.010 (1/105) [0.000, 0.029] |

- **Where relevant pages came from:** of 239 relevant pages, 95 were pushed in the turn window, 3
  earlier in the session, and 141 were found only by the evaluator's search.
- **Use under the LLM rule:** 30 labelled pages changed the work. 17 had been delivered (11 by push
  alone, the rest recalled or opened), and 13 had not been delivered.
- **Neighbour lines are not in the delivered set.** The ledger records the bullet pages only, so a page
  named only on a neighbour line cannot be credited. An upper-bound check counted every `related`
  target of a window-pushed page, from today's wiki, without the six-line cap, as delivered. It adds 1
  changed-work page, in a task already counted as used. The use rate stays 12/105.

## 2. Windows and samples

All windows come from one deployment's push ledger, frozen as a copy at 2026-12-07 13:41 UTC (the
time of its last row), and from the session transcripts still on the host.

| Window | From | To | Interactive (sessions / pushed windows) | Headless (sessions = windows) |
| --- | --- | --- | --- | --- |
| Section 5 window (positive control) | ledger start | 2026-11-15 00:00 UTC | 20 / 222 | 248 |
| Pre-deploy week | 2026-11-15 00:00 UTC | 2026-11-21 21:50:28 UTC | 23 / 226 | 187 |
| **Post-deploy** | 2026-11-21 21:50:28 UTC | 2026-12-07 13:41 UTC | **167 / 1,324** | **914** |

**The deploy boundary** is the first ledger row carrying `neighbour_lines`, a field only the 0.29.0 push
writes (athenaeum#3070). Every non-skip sidecar row from that instant on carries it (4,274 rows; 1,248
of them record 0 neighbour lines). The 1,214 sidecar rows after the boundary that lack it are all skip rows
(`skip_reason` set, `pushed_count` 0), which the reader drops. The pre-deploy week had no excerpt
either. Its tokens per push are 272, against 276 before 2026-11-15, and they rise to 501 only after the
boundary.

**The post-deploy window spans more than one build.** The deployment moved from 0.29.0 to 0.33.0 within
it. From 2026-12-06 23:24 UTC, 153 rows also carry `withheld` (athenaeum#3731, a ledger-only change).
A keyword scan of the changelog from 0.30.0 through the unreleased section finds no other change to
the per-turn push text. That is a changelog scan, not a check of each build's push output. So the
post-deploy readings belong to "0.29.0 and later", not to the excerpt and linked notes alone.

**Population shift.** The post-deploy window has 167 interactive sessions, against 23 in the week before
and 40 in section 5. Interactive and headless come from each transcript's `entrypoint`, with the same
mapping as the 2026-11-15 report. This note does not establish why the interactive population grew. A
change in which kinds of session run interactively would move the pull rate by itself.

## 3. Positive control: passes for the reader, fails for coverage

On the section 5 window the reader found 222 interactive windows across 20 sessions and 248 headless
windows. Section 5 had 679 across 40, and 1,730. Only 268 of the 5,989 ledger sessions before
2026-11-15 still have a transcript on the host. An independent count by file name gives the same 268,
and the reader found a pushed window in every one of them (`sessions_without_pushed_window` 0). The
oldest transcript left was last written on 2026-11-07. So the shortfall is transcripts that are no
longer on the host. The cause of the deletion, such as a retention setting, is **unestablished**. The
reader itself reproduces: on the surviving sessions, 14 of 222 interactive windows hold a `recall`
(6.3%), against section 5's 6.2%.

So section 5's figures cannot be re-read today on the same sessions. The pre-deploy week, whose
transcripts survive, is the like-for-like comparison window in this note.

## 4. Raw pull counts (`pull-diagnosis` reader)

Counted per pushed window, never conditioned on relevance. Headless sessions contribute their first
pushed window only. Intervals are a session-cluster bootstrap (2,000 resamples, seed 20261207).

| Population, window | Pushed windows | Windows with an Athenaeum pull | Rate [95%] | `recall` calls | `read_entity` calls | Windows with `ToolSearch` for `recall` | Windows with a native topic read (built-in / other) | Windows with a `Bash` command naming a memory dir |
| --- | ---: | ---: | --- | ---: | ---: | ---: | --- | ---: |
| Interactive, section 5 (2026-11-21 run) | 679 | 42 | 6.2% | 53 | 1 | 42 | 14: 0 / 14 | 44 |
| Interactive, section 5 window re-read today | 222 | 14 | 6.3% [3.7%, 9.4%] | 15 | 0 | 14 | 5: 0 / 5 | 8 |
| Interactive, pre-deploy week | 226 | 13 | 5.8% [3.1%, 8.5%] | | | | | |
| **Interactive, post-deploy** | **1,324** | **44** | **3.3% [2.4%, 4.4%]** | 74 | 4 | 40 | 14: 0 / 14 | 34 |
| Headless, section 5 (2026-11-21 run) | 1,730 | 0 | 0.0% | 0 | 0 | 1 | 0 | 0 |
| Headless, pre-deploy week | 187 | 0 | 0.0% [0.0%, 0.0%] | | | | | |
| **Headless, post-deploy** | **914** | **51** | **5.6% [4.2%, 7.1%]** | 71 | 0 | 73 | 5: 0 / 5 | 1 |

Blank cells were not split out for that window. Its pull count comes from the per-turn script
described in section 7, which uses the reader's own window code.

Post-deploy session states: `recall` deferred behind tool search in 167 of 167 interactive and 898 of
914 headless sessions. `recall` was called in 62 interactive and 124 headless sessions (counting any
window). The Athenaeum server failed in 1 interactive and 74 headless sessions. 2 ledger sessions had no
transcript, and 7 had no pushed window.

**Reading.** In interactive sessions the raw pull rate fell, from 5.8% to 3.3% against the pre-deploy
week. The two intervals touch: 3.1% is the lower bound before and 4.4% the upper bound after. That fits
a push that carries more of the answer, but it does not show it. Without labels this note cannot tell a
pull that was no longer needed from a relevant pull that was lost. Headless sessions pull for the first
time (0 of 187, then 51 of 914). This note does not establish the cause. Candidates include the recall
instruction line, the population shift, and changes during the window to the host's own agent
instructions.

## 5. Push volume per turn

Pushed pages are the sum of `pushed_count` over the proactive push rows in a window. Linked-neighbour
lines are reported apart: they name pages, but they are not counted in `pushed_count`. In the code,
`pushed_count` is the number of the push's bullet items, and the neighbour block is rendered after the
bullets without being added to them. Counting both, an interactive window names a mean of 15.6 pages
(median 10, p90 25) after the deploy, against 13.8 (median 7) the week before. A headless window
names 9.5 (median 9), against 7.0. Tokens are the
sum of the rows' `token_cost`, which includes the excerpt and the neighbour block (0.29.0 changelog).
`token_cost_estimated` is true on every row in every window, so all token figures are estimates. Skip
rows are excluded, as the reader excludes them.

| Population, window | Pushes per window, mean (median) | Pushed pages per window, mean / median / p90 | Push tokens per window, mean / median / p90 | Tokens per push, mean / median / p90 | Neighbour lines per push, mean / median / p90 | Pushes over 1,200 tokens |
| --- | --- | --- | --- | --- | --- | ---: |
| Interactive, section 5 window | 2.07 | 14.5 / 7 / 28 | 571 / 324 / 1,074 | 276 / 293 / 353 | none (pre-0.29.0) | 0 of 459 |
| Interactive, pre-deploy week | 1.97 | 13.8 / 7 / 28 | 537 / 316 / 1,085 | 272 / 287 / 352 | none | 0 of 446 |
| **Interactive, post-deploy** | 1.65 | **11.6 / 7 / 21** | **829 / 565 / 1,398** | **501 / 517 / 700** | 2.43 / 2 / 6 | 0 of 2,188 |
| Headless, section 5 window | 1.00 | 7.0 / 7 / 7 | 236 / 255 / 320 | 236 / 255 / 320 | none | 0 of 248 |
| Headless, pre-deploy week | 1.00 | 7.0 / 7 / 7 | 245 / 257 / 331 | 245 / 257 / 331 | none | 0 of 187 |
| **Headless, post-deploy** | 1.01 | **7.1 / 7 / 7** | **492 / 493 / 677** | **486 / 493 / 674** | 2.35 / 2 / 6 | 0 of 925 |

The push-token budget is the source default of 1,200 tokens per turn (`resolve_push_token_budget`). No
override was found in the deployment's config file, settings file or cache env file, and none was set in
the shell that ran the readers. Other places an override could live were not checked. The excerpt and
the neighbour block are fitted into what the budget leaves after the bullets, within each push. The
budget bounds each push, not a window: a window with several
pushes can sum above 1,200, and the interactive p90 of 1,398 tokens per window does.

The 2026-11-15 report's "median 14 pushed pages per task" counted pushes from earlier turns of the
session too, so it is not comparable with the per-window figures above.

## 6. Grid half: already read, not re-run

Read in PR athenaeum#3095, merged 2026-11-21, as
[`combined-push-grid-2026-11-21.md`](combined-push-grid-2026-11-21.md). It ran the 0.29.0 push (excerpt,
recall line and linked notes) through the real hook. On the grid's strict rule, the push keeps the
relationship (`multi_hop`) win at `medium`: 5/9 (`SOFF`) and 8/9 (`SON`), against 0/9 for native
memory. On the content rule native memory is not beaten (7/9 at `medium`), so the win lies in delivering
the page, not in answer accuracy. Acceptance criterion 2 of athenaeum#3068 is met by that note.

## 7. Method and commands

The repository and the installed CLI were read at commit `5a52d712` (0.33.0). The CLI is an editable
install of that checkout's `src`. Its version was read from package metadata, not from the source
`__version__`, which reports `0.0.0+unknown`. The only model calls were the labeller's (section 8).
Nothing was written to the deployment.
The ledger was copied first, and every command read the copy. `ATHENAEUM_CACHE_DIR` pointed at an empty
scratch directory for every run.

```sh
# freeze
cp -p <deployment-cache>/_push_records.jsonl <deployment-cache>/_push_references.jsonl <frozen>/
# post-deploy ledger: rows with ts >= the boundary (5,619 of 18,721 rows); references copied unchanged
python -I -c 'import json,sys; [sys.stdout.write(l) for l in open(sys.argv[1]) if l.strip() and json.loads(l).get("ts","") >= "2026-11-21T21:50:28Z"]' \
  <frozen>/_push_records.jsonl > <frozen-post>/_push_records.jsonl
cp -p <frozen>/_push_references.jsonl <frozen-post>/

# positive control (section 5 window)
athenaeum push-metrics pull-diagnosis --cache-dir <frozen> --projects-root <transcripts-root> \
  --before 2026-11-15T00:00:00Z --json
# post-deploy window (the reader has --before but no lower bound, hence the filtered copy)
athenaeum push-metrics pull-diagnosis --cache-dir <frozen-post> --projects-root <transcripts-root> --json
```

The remaining steps were run with Python scripts that are not in the repository, so their command
lines are not given. What each one did:

- **Per-window volume.** The per-turn script computed push volume and session-cluster intervals for all
  three windows (post-deploy, pre-deploy week and section 5 window) from the frozen ledger and the
  transcripts, with a budget of 1,200 tokens.
- **Sample.** A sampling script drew the 105 tasks from the frozen ledger, leaving out the sessions of
  this measurement, and built each task's candidate pages.
- **Calibration** (section 8). The labelling script relabelled 10 tasks of the 2026-11-15 sample, and an
  agreement script compared them with the 2026-11-15 labels.
- **Full labelling run** (section 8). The same labelling script labelled the sample.
- **Scoring.** A scoring script computed the labelled metrics, and a second one ran the neighbour-line
  upper-bound check of section 1.

The labelled metrics are computed with the real-session scorer `athenaeum.recall_metrics`, called from
the scoring script with an in-memory gold set, as on 2026-11-15 (the YAML loader rejects tasks with no
relevant page). The labelling script ran each call as `claude -p --model claude-opus-5-5 --effort low
--no-session-persistence --setting-sources "" --settings '{"disableAllHooks":true}' --tools ""
--strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --system-prompt <rubric>
--output-format stream-json --verbose`. The environment holds only `HOME`, `PATH`, `USER`, `TMPDIR`,
`LANG` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, and the working directory is empty. It aborts unless
the init event reports `apiKeySource: none` and no tools or MCP servers. Claude Code 2.1.337.

The per-turn script is a read-only script of about 150 lines. It reuses the reader's own
window code (`pull_diagnosis._window_starts`, `_record_ts`, `_classify_tool_use`, and the same
`read_push_records` row set). Its window and pull counts equal the reader's on both runs: 1,324 and 914,
44 and 51 post-deploy; 222, 248 and 14 on the control.

## 8. Labelled sample and labelling

**Sample.** Interactive turns that start after the deploy boundary and have at least one proactive push
in their window. The task unit, the window (prompt time minus 2 s up to the next authored prompt), the
filter for harness-injected prompts, and the masking and excerpt rules are those of the 2026-11-15 run.
The pool held 1,286 turns across 161 sessions. 2 sessions had no transcript. The sessions of this
measurement were excluded. One turn was drawn at random from each of 105 randomly drawn sessions
(seed 3068), so 105 tasks across 105 sessions. By session record count: 27 under 500, 49 from 500 to
1,999, 17 from 2,000 to 4,999, and 12 at 5,000 or more. Pooled figures are unweighted.

**Candidates.** As on 2026-11-15: the pages pushed in the turn window, plus the top 8 of a semantic
search and the top 8 of a keyword (FTS5) search for the request text. Both searches ran on private
copies: the vector store was copied, and the FTS5 index was built from the live wiki, read-only, into a
scratch directory. That gave 2,594 candidate pages, a mean of 24.7 per task. 115 pushed ids no longer
resolve to a page (pages renamed or retired since the push) and were dropped, against 1,138 that
resolved. On 2026-11-15 the dropped share was 64 of 2,220.

**Labeller.** The 2026-11-15 system prompt and user template, read verbatim from that run's script.
The same model (`claude-opus-5-5`, confirmed on every response) at effort `low`, and the same label
mapping. Differences from 2026-11-15:

- **Route.** `claude -p` on a Claude subscription login, not the Anthropic API. Every call's init
  event reported `apiKeySource: none`, and the child environment carried no API-key variable.
- **Isolation.** The child ran with no tools, no MCP servers, no settings files (so no hooks or plugins
  from settings), hooks disabled, slash commands off, auto memory off, no session persistence, and an
  empty working directory. Five builtin Claude Code plugins stayed loaded; with no tools they had
  nothing to call. Whether any of them sends metadata was not checked. Claude Code still attached one
  short system reminder, about 90 words, holding the account's email address. No push-ledger row was
  written by a labelling call. All 31 ledger rows written from 13:50 UTC, before the first probe,
  until the end of the run belong to sessions that have a transcript, and the labelling calls kept
  none.
- **Sampling.** One turn from each of 105 of the 161 eligible sessions, where 2026-11-15 took up to
  three turns from every session. This weights the sample differently, and it makes the session-cluster
  bootstrap equal the task bootstrap. Keep that in mind when comparing intervals between the runs.
- **Scorer version.** 2026-11-15 scored at commit `0b6cffd8`, this run at `5a52d712`, and
  `recall_metrics` was refactored in between. The old sample cannot be re-scored as a check, because
  most of its transcripts are gone (section 3). The calibration below covers the labeller, not the
  scorer.
- **Batching.** Up to 60 candidates per call instead of 40. 103 tasks fit in one call, and 2 needed
  two.
- **Retries.** No call failed, was refused or was retried: 107 calls, 107 complete label sets.

**Calibration.** Before the full run, 10 interactive tasks from the 2026-11-15 sample (275 items,
chosen at random, seed 3068) were relabelled through this route with this batching. Against the
2026-11-15 labels: relevant-versus-not agreement 0.978 (Wilson 0.953 to 0.990), Cohen's kappa 0.877
(28 against 26 relevant, 24 in common). Three-class agreement 0.978. `changed_work`: 4 and 4, all 4 in
common (kappa 1.0). The route and batching change therefore did not visibly shift labels on that
sample. Ten tasks is a small check.

**Label distribution.** 2,594 items: 26 `required`, 213 `helpful`, 2,355 `not_relevant`, 30
`changed_work = true`. 29 of 105 tasks have no relevant page. They are left out of the per-page rates
and stay in the session use rate, as on 2026-11-15.

**Scorer.** `athenaeum.recall_metrics` (`observe_task`, `score_task`, `_estimate`) at commit
`5a52d712`, with the 2026-11-15 run's per-task observation: pushes before the end of the turn, and the
transcript of the turn window only. Session-cluster bootstrap: 2,000 resamples. The 2026-11-15 `used`
heuristic scoring was not repeated.

**Spend.** No metered API call was made. The client reported a nominal list-price figure, which was
not billed: about USD 13.90 for the full run (1.56 million input tokens, 69,000 output tokens) and USD
1.60 for calibration. That is plan usage on the subscription.

**Operator agreement:** no human spot-check of these labels was done.

## 9. What this does and does not say

- Against LLM labels, the 0.29.0 push did not raise the interactive use rate: 0.114 then, 0.114 now,
  and the target of 0.20 is above the new interval. Recall-through did not fall (0.063, interval 0.015
  to 0.115). The sample has 105 tasks, so a modest rise in use would not show; a rise to 0.20 would.
- Push coverage is lower (0.410 against 0.527). The candidate set, the wiki and the dropped-page share
  all differ between the runs, so this note does not attribute that change.
- It does say that the push grew in tokens. Bullet pages per turn stayed flat, but pages named per turn
  rose once the neighbour lines are counted (13.8 to 15.6 interactive). Every push stayed inside its
  budget, so a later labelled gain could not come from budget overrun. Whether it comes from more pages
  depends on whether the neighbour lines count as pages.
- Raw interactive pulls fell, and headless pulls appeared. Neither has an established cause.
- Scope: a single deployment, and only the transcripts that survive on the host. The post-deploy window
  covers 0.29.0 through 0.33.0, and its interactive population differs from the earlier windows.
