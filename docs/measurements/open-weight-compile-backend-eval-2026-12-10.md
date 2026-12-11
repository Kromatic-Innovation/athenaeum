# Open-weight model as compile backend — 2026-12-10

Issue: athenaeum#2314.

**Question.** Can a mid-size open-weight model, run locally, replace the
current model on the two compile steps where a wrong answer costs the most:
classifying a memory's `claim_kind`, and the Gate-2 comparator that decides
whether two memories say the same thing (and so may be merged)?

**Short answer.** No, not this model. `gemma3:27b` failed all three checks
of the pass bar posted on the issue before the run. The deciding failure is
false merges: it called 9 of 49 non-duplicate pairs duplicates (18%), where
the current model called none. It was also 7 to 9 times slower per call.
**Verdict: NO-GO.**

## Pass bar (fixed before the run)

1. `claim_kind` accuracy at least the current model's minus 0.05, and above
   the majority-class baseline.
2. Comparator agreement with the recorded verdicts at least the current
   model's re-run minus 0.05.
3. False merges (a non-duplicate pair judged a duplicate) no more than the
   current model's re-run count, and no more than 2% of non-duplicate pairs.

## Method

Harness: `scripts/eval_open_weight_backend.py`. It calls the real entry
points (`classify_claim_kind` and `content_relation`) twice per case: once
with the current default model routing, and once with a small adapter that
sends the same prompt to a local Ollama server at temperature 0. The current
arm ran at the production default (the harness sets no temperature), so the
two arms did not use the same sampling setting. Cases come
from a deployment's own labelled memories and recorded Gate-2 verdicts,
sampled with the selection code of the earlier `claim_kind` and comparator
evals (seed 42). Only counts are reported here; no case content.

- `claim_kind`: 50 cases, stratified by label. Majority-class baseline 0.26.
- Comparator: the first 200 of 15,845 usable recorded verdicts, ordered by
  pair key (not a random sample). The ledger is dominated by duplicates, but
  the first 200 by key hold 151 duplicates and 49 non-duplicates, so
  non-duplicates are underrepresented and the false-merge rate rests on 49
  pairs. A verdict counts as a merge when the comparator answers
  `equivalent`.
- Context window: the harness never sets `num_ctx`. The Ollama server log
  shows it ran the model at its trained maximum of 131,072 tokens. The
  harness did not record per-call prompt sizes; the server log shows the
  largest of its 460 logged requests at 2,558 tokens, with none truncated.

## Results

| check | current model | gemma3:27b | result |
|---|---|---|---|
| `claim_kind` accuracy | 0.72 (36/50) | 0.62 (31/50) | fail (bar 0.67) |
| comparator agreement | 0.975 (195/200) | 0.92 (184/200) | fail (bar 0.925) |
| false merges | 0/49 | 9/49 | fail (bar 0) |
| median seconds per call, `claim_kind` | 0.64 | 4.67 | |
| median seconds per call, comparator | 1.73 | 15.77 | |

No call failed or came back unparsable on either side.

Where the open model went wrong:

- **Comparator.** It never missed a true duplicate (151/151), but it merged
  7 of 33 compatible pairs, 1 of 15 conflicting ones, and the one pair whose
  recorded verdict was `specialization` (a label outside the three the
  answer key maps), for 9 of 49 (33 + 15 + 1). It labelled 7 more
  conflicting pairs merely compatible. The current model called that
  `specialization` pair conflicting, not a duplicate, so its false merges
  stay at 0. Leaning towards "these are the same"
  is the costly direction, because a wrong merge loses information.
- **`claim_kind`.** It was weakest on decisions (5/11 against 10/11),
  mostly calling them policies. Both models struggled with facts (2/13 and
  3/13), so that weakness is not specific to the open model.

## Cost of running it

- Host: Apple M2 Max, 96 GB unified memory.
- Install: Ollama 0.40.21 from Homebrew and a 17 GB model download; no
  configuration beyond starting the server.
- Time: the open model's calls took about 60 minutes in total, the current
  model's about 7 minutes. Selecting the comparator pairs (which rebuilds
  some sources from git history) took most of the remaining wall clock,
  about 1 hour 40 minutes end to end.

## What would change the verdict

A larger or stronger open model might pass; this run tested one mid-size
model only. The harness takes any Ollama model by name (`--open-model`), so
a rerun costs one download and about an hour. Any candidate has to clear the
false-merge check first: the other two misses were small, that one was not.
