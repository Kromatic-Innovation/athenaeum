<!-- SPDX-License-Identifier: Apache-2.0 -->

# First recall without an API key, live check on 0.32.0, 2026-12-01

Issue athenaeum#2307 (epic athenaeum#2296). Re-run of
[the 2026-11-21 run on 0.29.0](first-recall-no-api-key-0.29.0-2026-11-21.md)
against the current release on PyPI, 0.32.0, to confirm the two fixes that
run was waiting on: the stale hit after `athenaeum run` (athenaeum#3090) and the
disclosure figures (athenaeum#3092).

**Result: all five criteria pass.** The literal README path (`athenaeum run`,
then a new session asking) now returns the compiled page, so the athenaeum#3090
ghost hit is gone. The `[uncompiled]` label shows before the first compile and
has cleared by session 2. With no key and no login, `init`, `doctor` and
`status` say what is missing, and recall still returns the saved note,
labelled. Plan usage was measured on four compiles. The disclosure figures needed
one more small correction, made in the same PR as this report (see AC2). All
people, organisations and facts in this report are invented. Counts only; no
host paths and no credential material.

The macOS clean-machine half (athenaeum#2319) stays with the operator and is not
covered here.

## Environment

| Item | Value |
| --- | --- |
| athenaeum | **0.32.0** from PyPI, `uv tool install --python 3.13 'athenaeum[mcp]'`. The unpinned install resolved to 0.32.0 and `doctor` reported "0.32.0 (latest)" |
| Host | A throwaway hestia build-lane container: Debian 12, arm64 |
| Claude Code CLI | 2.1.332 |
| uv / Python | uv 0.13.10, Python 3.13.18 |
| Isolation | Every command ran under `env -i` with a new, empty temporary `HOME`, so the knowledge root, the `athenaeum` config and cache, the Claude Code config and the `uv` tool directory were all new. No git configuration was inherited. Nothing from the operator's knowledge base was readable |
| Run A (login) | `CLAUDE_CODE_OAUTH_TOKEN` passed in from the container's own environment, so the value never appeared on a command line or in a file; `ANTHROPIC_API_KEY` verified unset. `claude auth status` reported a login |
| Run B (no login) | `claude` on `PATH`, no token, no key. `claude -p` printed `Not logged in · Please run /login` |
| Run C (no `claude`) | `claude` not on `PATH`, no token, no key |

The login drew on the operator's plan under the 2026-11-14 operator ruling; no
metered API cost was incurred (`athenaeum spend`: API $0.00, 0 calls). All
captured output was scanned for the token's prefix afterwards; it was not there.

## Steps

The README quick start in order, then the documented first session:

```bash
uv tool install --python 3.13 'athenaeum[mcp]'
athenaeum --version                   # athenaeum 0.32.0
athenaeum test-mcp                    # 3 passed, 0 failed
athenaeum init                        # printed the claude-cli provider, the disclosure and the run caps
claude mcp add --scope user athenaeum -- athenaeum serve --path ~/knowledge
athenaeum doctor                      # mcp OK, key_mode OK ("Claude Code login confirmed"); hooks, search_index WARN
# each step below is a separate `claude -p` process with CLAUDE_CODE_DISABLE_AUTO_MEMORY=1,
# with the athenaeum MCP tool allowed or disallowed
claude -p "<question>; answer UNKNOWN if you do not know" --disallowedTools mcp__athenaeum__recall   # control
claude -p "Please remember this using your remember tool: <fact>" --allowedTools mcp__athenaeum__remember
claude -p "<question>; use your recall tool" --allowedTools mcp__athenaeum__recall    # session 1, before compile
athenaeum run                         # the README's compile step
claude -p "<question>; use your recall tool" --allowedTools mcp__athenaeum__recall    # session 2, a new process
```

Then the `session-end` path with a second fact, and two more `run` compiles (one
note, then three notes) to sample plan usage. Six facts in all, each told
through the real `remember` tool. No hand edits in run A. No step failed.

## Results per acceptance criterion

### AC1. No key, real login: the documented first session ends with a fact compiled and returned by `recall` in a new session. PASS

- Control before (recall tool disallowed): **UNKNOWN**. Control after the
  compile (recall still disallowed): **UNKNOWN** again, so every correct answer
  came through the shipped recall path and not shared context.
- Tell: Claude called `remember`; one raw file landed in `raw/claude-session/`.
- **`athenaeum run` (the README's literal step), then a new process asking:**
  the compile with the default `claude-cli` provider wrote a person page and a
  company page, and the new process's `recall` returned the person page and
  answered from it. The shell `athenaeum recall` returned the two compiled pages
  and no raw note. On 0.29.0 this path returned a stale hit for the deleted raw
  note (athenaeum#3090); that is fixed.
- **`athenaeum session-end`, then a new process asking** (second fact): the
  compiled page came back and the question was answered from it.
- After the three-note `run`, a new process asked about one of the three and was
  answered from its compiled page.

### AC2. Dated report with plan usage per compile, and a verdict on the disclosure. MEASURED; disclosure corrected in this PR

**Source.** The librarian spend ledger (`spend.jsonl` in the cache dir, also
summarised by `athenaeum spend`), written by the `claude-cli` provider with
`billing_mode: subscription`. One row per compile run. It records model calls,
input and output tokens, cache tokens and `notional_usd`, the API-price
equivalent (the real `estimated_cost_usd` is 0.0 on this path). Wall time is
measured around the command.

**Limits.** These are the CLI's own token counts, not plan units. Nothing the CLI
printed gave a percentage of the plan's rolling limit or a remaining
allowance, so neither the share of a plan one compile uses nor the number of
compiles a plan allows can be stated. Four compiles, one login, one container,
one sitting; wall time depends on load.

| Compile | Command | Notes in | Pages out | Model calls | Input tokens | Output tokens | Total (in+out) | Cache written / read | Wall time | Notional USD |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | `run` | 1 | 2 | 3 | 1,652 | 1,142 | 2,794 | 6,553 / 0 | 17.0 s | 0.0358 |
| B | `session-end` | 1 | 2 | 3 | 1,638 | 1,519 | 3,157 | 6,570 / 0 | 18.6 s | 0.0377 |
| C | `run` | 1 | 1 | 2 | 1,644 | 2,376 | 4,020 | 3,290 / 0 | 24.9 s | 0.0284 |
| D | `run` | 3 | 6 | 9 | 4,931 | 6,258 | 11,189 | 19,714 / 0 | 66.8 s | 0.1229 |

- Per single-note compile: **2 to 3 model calls, 2,794 to 4,020 tokens
  (in+out), 17.0 to 24.9 s, 0.028 to 0.038 notional USD.** A smaller model
  (Haiku 4.5) does the classify step and a larger one (Sonnet 5) the write step.
  Most tokens go to classify; the write step's input is almost all cache writes.
- Three notes in one run: 9 calls, 11,189 tokens, about 3,700 per note, so
  batching still gives no visible discount.
- `athenaeum spend` after the four compiles: "Subscription 57k tokens (17
  calls, 4 run(s))"; it counts cache tokens as well as input and output.

**Does the disclosure need correcting?** Yes, the ranges, slightly. Before this
PR, `athenaeum init`, the README and `docs/guides/install.md` quoted "about 2-3
model calls, 3,200-7,000 tokens (in+out) and 18-50 s per note; 3 notes in one
run took 7 calls, about 9,200 tokens and 51 s", measured on 0.28.0 and 0.29.0.
Against 0.32.0, the call count holds, but two of three single-note samples fall
below the token floor (2,794 and 3,157 against 3,200), one falls below the time
floor (17.0 s against 18 s), and the three-note run took more than quoted (9
calls, 11,189 tokens, 66.8 s against 7, about 9,200 and 51). This PR widens
the quoted ranges to cover all three releases: about 2 to 3 calls, 2,800 to
7,000 tokens and 17 to 50 s per note; three notes in one run took 7 to 9 calls,
about 9,200 to 11,200 tokens and 51 to 67 s. The qualitative statements stay
true: compiles draw on plan usage limits, the CLI gives no percentage, and
batching gives no discount. The per-run caps printed by `init` (50 files / 800
API calls for `run`, 20 files / 100 API calls for `session-end`) were not hit.

### AC3. The `[uncompiled]` label has cleared by session 2. PASS

- Session 1, right after `remember` and before any compile: a new process
  calling `recall` returned the note, and the model quoted the status label
  **`[uncompiled]`** with the note's text. The shell `athenaeum recall` showed
  the same marker.
- Session 2, after the README's `athenaeum run`: the hit was the compiled page,
  tagged only `active`, with no `[uncompiled]` marker. No manual reindex. On
  0.29.0 the label did not clear on this path (athenaeum#3090).
- After `session-end` (second fact): also cleared, as on 0.29.0.

### AC4. Counter-example: no key and no login; setup says what is missing, no silently empty recall. PASS

Run B (`claude` present, not logged in) and run C (no `claude` binary). One
invented raw note was placed by hand in `raw/claude-session/`, because
`remember` through Claude needs a working login.

| Step | B: not logged in | C: no `claude` binary |
| --- | --- | --- |
| `athenaeum init` | `warning: setup pending: llm.provider=claude-cli but Claude Code is not logged in (`claude auth status` reports no login); compiles cannot run`, with `fix: run claude and /login, or set ANTHROPIC_API_KEY`; exit 0 | `warning: setup pending: no ANTHROPIC_API_KEY ... and no claude binary on PATH; compiles cannot run`, with a fix naming both options; exit 0 |
| `athenaeum doctor` | `key_mode` WARN, same text and fix; no false OK; exit 0 | `key_mode` WARN, same text and fix; exit 0 |
| `recall` before any index step | `No results: the search index is missing or empty. Run athenaeum doctor to diagnose.`; exit 0 | same |
| `athenaeum run` | exit 0, logging `Failed files (will retry next run)`; `athenaeum status` then shows `Last compile: FAILED (1 file(s) failing ...)` with `why: claude CLI is not logged in. Run claude, then /login; or set ANTHROPIC_API_KEY and use llm.provider: api.` | `ANTHROPIC_API_KEY not set`; exit 1 |
| `athenaeum session-end` (first run) | exit 0; reindexed 1 page | exit 1 (the compile step failed); **reindexed 1 page** |
| `recall` after `session-end` | returned the uncompiled note, labelled `[uncompiled]` | same |

Changes against 0.29.0:

- The `why:` line in `status` is now a plain sentence. On 0.29.0 it ended with
  200 characters of the CLI's raw JSON, cut mid-token (athenaeum#3091).
- `athenaeum run` with `claude` present but not logged in now exits 0 and
  reports the failure as a failing file to retry. On 0.29.0 it exited 1. The
  user is still told: `run` logs the failed file, `status` shows the failed
  compile and why, and `doctor`'s `key_mode` warns.

A second `session-end` with nothing new reports `reindexed: false`, because it
is change-gated. That is not a regression: the note stays recallable from the
first reindex.

### AC5. The report contains no real memory content. PASS

Every person, organisation and fact above was invented for this run. The
counts, versions and messages are copied from the run's output; scratch paths
are omitted.

## Notes on the README

- The README says `athenaeum init` writes `search_backend: fts5` when the
  `vector` extra is not installed. On 0.32.0, `init` still writes `vector`, so
  every `recall` and every compile prints a one-line fallback warning
  ("chromadb is not installed ... falling back to the fts5 backend"). Search
  works through the fallback. The README describes `develop`, where
  athenaeum#3431 already makes `init` write `fts5`; it is in the unreleased
  CHANGELOG section and reaches users with the next release.
- `doctor`'s `last_compile` check reports OK with a timestamp after a failed
  compile. It is informational by design (it only says when a compile last
  ran); the failure itself is reported by `status` and by `doctor`'s `key_mode`.

## Method notes

- `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` for every `claude -p`, so the model used
  the athenaeum `remember` tool and not Claude Code's own memory.
- The per-turn recall hook was not wired (`doctor` `hooks` WARN, as the README
  says), so a SessionStart reindex could not have hidden a stale index.
- The runs used a fresh `HOME` under `env -i` inside the lane container, not a
  separate container per run as on 0.29.0. The first attempt inherited the
  lane's own git configuration (a branch-protection hook), which refused
  athenaeum's pre-compile snapshot commit. That came from the lane, not
  athenaeum, and the clean runs reported here inherited no git configuration.
- All scratch directories were deleted afterwards.

## Disposition

All five criteria are met on 0.32.0. The disclosure correction AC2 calls for is
in the same PR as this report. The macOS half stays with athenaeum#2319.
