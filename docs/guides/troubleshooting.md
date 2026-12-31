**Reference:** [recall](../modules/recall.md) · [mcp](../modules/mcp.md)

# Troubleshooting

A symptom-first index. Find what you're seeing, then follow the link.

**Start here:** `athenaeum doctor` checks the install end to end — package
version against the latest release (skipped offline), interpreter version,
MCP server registration, hook presence (including whether a registered
hook's target script actually exists on disk), which mode LLM calls run in
(API key, Claude Code login, or the regex fallback), whether the search
index has been built, and the last compile time. It also fails when a
feature you have switched on cannot import its package: an explicit
`search_backend: vector` without `chromadb` (extra `vector`), the witness
ledger enabled without `athenaeum_witness` (extra `witness`), a registered
MCP server without `mcp`/`fastmcp` (extra `mcp`), or a logged witness import
failure newer than the last ledger write. Each message names the missing package and
the install extra that provides it; features that are off
are skipped. It is read-only and makes
no writes; a failed check prints what is wrong and the command or doc that
fixes it, and exits non-zero. Run it before working through the tables
below.

## Per-turn recall

| Symptom | Check |
|---|---|
| Session message shows `0 wiki pages` | `$KNOWLEDGE_ROOT/wiki/` is empty or unreadable — if `raw/` has files, run `athenaeum run` |
| `remember` saves but `recall` finds nothing | Raw observations only compile to wiki when `athenaeum run` (or `ingest`/`session-end`) fires. Check `ls ~/knowledge/raw/` for pending files, then run `athenaeum run --path ~/knowledge`. See [Daily operation](daily-operation.md). |
| No context injected on user turns | Run `sqlite3 ~/.cache/athenaeum/wiki-index.db 'select count(*) from wiki'` — should be > 0 |
| Vector backend silent | The per-turn hook is fail-silent by design; pipe the hook's stdin JSON into `athenaeum context --stdin-json` to see the real error — usually the vector extra is missing. See [Vector search](vector-search.md). |
| `query-topics` not returning topics | Under the default Anthropic provider: `cat ~/.cache/athenaeum/config.env` — should contain `ANTHROPIC_API_KEY=...`. Under `llm.provider: claude-cli`, no key is needed — run `athenaeum context --stdin-json` directly to see the real error instead. |
| Hook ran "green" but recall never fires | Check the settings snippet was merged correctly: `grep UserPromptSubmit ~/.claude/settings.json`. See [Per-turn recall via hooks](sidecar.md). |
| A hook seems to ignore an `athenaeum.yaml` change | `AUTO_RECALL` / `SEARCH_BACKEND` exports in your shell profile beat the cached config — check your shell environment before the yaml. |

## Claude Code auth

| Symptom | Check |
|---|---|
| `401 OAuth authentication is currently not supported` from the Anthropic API | Claude Code's own `CLAUDE_CODE_OAUTH_TOKEN` is scoped to its inference endpoint and is rejected by the Messages API. The pipeline and example hooks need a separate console API key (or `llm.provider: claude-cli`) — see [Supplying an API key](../../examples/claude-code/README.md#supplying-an-api-key). |
| `athenaeum run` from cron/launchd fails with `ANTHROPIC_API_KEY not set` although the hooks work | `~/.cache/athenaeum/config.env` feeds only the hooks (and `athenaeum audit`); `run` needs the key in its own environment, or `llm.provider: claude-cli`. See [Supplying an API key](../../examples/claude-code/README.md#supplying-an-api-key). |
| Recall names look generic / topic extraction seems off | With no key, topic extraction silently falls back to a regex extractor, and the one session-start warning is discarded by the snippet's `2>/dev/null`. Run `session-start-recall.sh` by hand and look for `No ANTHROPIC_API_KEY cached`. See [What happens with no key](../../examples/claude-code/README.md#what-happens-with-no-key). |

## Permission prompts (macOS)

| Symptom | Check |
|---|---|
| A dialog keeps reappearing: "“op” would like to access data from other apps" (App Data), sometimes naming `bash`, `node`, or `python` | Don't keep approving it — the grant often doesn't stick for CLI binaries. Set `OP_LOAD_DESKTOP_APP_SETTINGS=false` and `OP_BIOMETRIC_UNLOCK_ENABLED=false` wherever `op` runs, or stop using `op` for athenaeum; reset with `tccutil reset SystemPolicyAppData`. Full explanation: [Repeated permission prompts](../../examples/claude-code/README.md#repeated-permission-prompts). |
| SessionStart hook seems to time out | The snippet's SessionStart timeout is 15 s; a vector-index rebuild alone can take ~45 s. See [Hook timeouts](../../examples/claude-code/README.md#hook-timeouts). |

## Runs, budgets, and exit codes

| Symptom | Check |
|---|---|
| A run ended with `Done (DEGRADED — budget exhausted)` | The run hit its API-call ceiling (`ATHENAEUM_MAX_API_CALLS`, default 800) or file batch cap and wrote `wiki/_deferred_work.md`. The deferred files stay on disk and are picked up automatically by the next run. A degraded run exits `0` by default; pass `--strict-budget` for exit-code-based alerting. See [Upgrading](upgrading.md) and [reference/exit-codes.md](../reference/exit-codes.md). |
| A script needs to distinguish "graceful stop" from "was killed" | Both used to collapse to exit `124`. They no longer do: `75` is athenaeum's own internal wall-clock deadline (resumable, partial progress committed) or the run lock being held by another process; `124` is reserved for an externally-delivered kill signal. Full contract: [reference/exit-codes.md](../reference/exit-codes.md). |
| Two overlapping invocations (nightly cron + manual) seem to race | `run`, `ingest`, `reindex`, and `session-end` are single-flight against each other on the same knowledge directory via a shared run lock — one waits or exits `EXIT_LOCK_HELD` rather than racing wiki writes or the budget. |

## Deploy freshness

| Symptom | Check |
|---|---|
| Unsure whether the athenaeum process actually running is behind `main` | Read the commit SHA stamp Athenaeum writes on every build/deploy — see [Deploy-SHA stamp](../measurements/deploy-sha-stamp.md) for the file's location and format, and how the fleet deploy-lag tooling reads it. |

## Known trade-offs (not bugs)

These are intentional for the current release line, not things to debug:

- **No published retrieval benchmarks.** The hybrid-search claim rests on
  concrete failure modes and production use, not a benchmarked recall@k
  against other memory tools.
- **FTS5 index rebuilds are non-atomic and unlocked** against the example
  shell hook specifically (the CLI commands themselves are single-flight
  via the run lock). The race window is small and single-user wikis don't
  hit it in practice.
- **The `keyword` search backend is a scan-on-query fallback** — it reads
  every wiki page on every query. Fine under ~1,000 entities, painful past
  that. Use `fts5` or `vector` (what the hooks default to) for any
  non-trivial wiki.
- **Pending decisions are a file, not a workflow.** Conflicts land in
  `wiki/_pending_questions.md`; there's no PR-opening or chat integration
  — see [Answering pending decisions](decisions.md).

## A contact record under the wrong person

Versions 0.22.43 to 0.39.1 named a new contact record after the address. When a file of that name was
there and belonged to somebody else, it got the new person's `uid`, and the addresses of both were in
it from then on. The first person had no contact record any more. `athenaeum doctor`
names the people this may have happened to, in its row `contact_record_owner`. It changes nothing.

athenaeum cannot tell which address is whose, so put it right by hand:

1. Open the folder your setting `storage.mapping.pii` names. Find the file that has the first
   person's name in `name` or `contact_of` and the second person's `uid`.
2. See what it was before. For seven days (`librarian.undo_window_days`) there is a copy in the undo
   area, `~/.cache/athenaeum/undo/`: one file for each replaced file, with its path in the first
   line. When the folder is in a git repository, `git log -p -- <file>` in that repository shows
   every change. A synced folder has the version history of its service.
3. Copy the file under another name, such as `contact-<uid>.md` with the second person's `uid`.
   Leave in the copy only what is the second person's, with their name.
4. In the first file, write the first person's `uid`, and take out the second person's addresses:
   in the lists, and their entries in `contact_classification` and `field_sources`.
5. Run `athenaeum doctor` again.

## See also

- Guides — [Daily operation](daily-operation.md) · [Per-turn recall via hooks](sidecar.md) · [Vector search](vector-search.md) · [Upgrading](upgrading.md) · [Answering pending decisions](decisions.md)
- Modules — [recall](../modules/recall.md) · [mcp](../modules/mcp.md)
- Design — [recall architecture](../design/recall-architecture.md) · [security posture](../design/security-posture.md)
- Reference — [exit codes](../reference/exit-codes.md) · [configuration](../reference/configuration.md)
- Measurements — [Deploy-SHA stamp](../measurements/deploy-sha-stamp.md)
