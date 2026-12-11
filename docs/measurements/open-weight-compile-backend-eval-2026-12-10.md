# Open-weight model as compile backend — 2026-12-10

Issue: athenaeum#2314.

**Question.** Can a mid-size open-weight model, run locally, replace the
current model on the two compile steps where a wrong answer costs the most:
classifying a memory's `claim_kind`, and the Gate-2 comparator that decides
whether two memories say the same thing (and so may be merged)?

**Short answer.** No, neither of the two models tried. `gemma3:27b` failed
all three checks of the pass bar posted on the issue before the run, with
9 false merges in 49 non-duplicate pairs. `llama3.3:70b` passed the two
accuracy checks but still failed on false merges (3 of 49, against 1 for
the current model in the same run), and at about 20 times the current
model's time per comparator call it is too slow for a nightly compile on
this host anyway. **Verdict: NO-GO for both.**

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

## Second run: `llama3.3:70b` (2026-12-11)

Same harness, cases and seed; only `--open-model` changed. The current
model was re-run alongside it, so its numbers moved slightly (one
`claim_kind` case and one comparator pair changed answer between runs).

| check | current model | llama3.3:70b | bar | result |
|---|---|---|---|---|
| `claim_kind` accuracy | 0.72 (36/50) | 0.70 (35/50) | 0.67 | pass |
| comparator agreement | 0.970 (194/200) | 0.955 (191/200) | 0.920 | pass |
| false merges | 1/49 | 3/49 | 1, and at most 2% | fail |
| median seconds per call, `claim_kind` | 0.70 | 8.09 | | |
| median seconds per call, comparator | 1.85 | 36.66 | | |

Notes:

- **The false-merge gap is small in absolute terms**: 3 against 1 out of 49
  is not strong evidence on its own that the model is worse. The open
  model's 3 are two compatible pairs and the one `specialization` pair; the
  current model's 1 is a compatible pair. It still fails
  the bar as written, and the bar was set before either run.
- **The 2% clause is stricter than the current model's own run-to-run
  noise.** With 49 non-duplicate pairs, 2% allows zero false merges, and the
  current model itself made one in this re-run. A future bar should use a
  larger sample of non-duplicate pairs, or compare against the current
  model only.
- **Speed rules it out on this host regardless.** The 200 comparator pairs
  took 2 hours 22 minutes. Ollama loaded the model with its default
  131,072-token context (86 GB, about 5% on the CPU); a smaller context would
  be faster, but not by the factor of 20 it would need.
- Wall clock for the run: about 3 hours 10 minutes, after a 43 GB download.

## What would change the verdict

The 70B model came within the accuracy bars, so model quality is no longer
the main obstacle; false merges and speed are. A rerun is worth doing only
on faster hardware or with a model that is both smaller and stronger, with a
larger non-duplicate sample so the false-merge check can tell one or two
mistakes from noise. The harness takes any Ollama model by name
(`--open-model`).
