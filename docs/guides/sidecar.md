**Reference:** [recall](../modules/recall.md) · [mcp](../modules/mcp.md)

# Per-turn recall via hooks

For a fully passive experience where Claude recalls relevant context
on every prompt and saves observations without explicit commands, wire
Claude Code hooks around the commands this repo ships. Athenaeum does not
install a hook for you — it ships the `athenaeum session-end` command and
an **example** hook set under `examples/claude-code/`; the actual hook
wiring in `~/.claude/settings.json` is something you (or your workspace
config) own.

## I want per-turn recall and auto-remember on every turn

1. Merge the shipped `settings-snippet.json` into `~/.claude/settings.json`.
   Every command in it is a console script the package installs
   (`athenaeum-claude-lifecycle` and `athenaeum-claude-hook`), so there is
   nothing to copy and no path to edit. The snippet ships inside the
   installed package, at `athenaeum/examples/claude-code/settings-snippet.json`
   relative to wherever `athenaeum` was installed; `athenaeum doctor` prints
   its full path. From a source checkout, it is
   `examples/claude-code/settings-snippet.json`.

   If the venv that installed `athenaeum` is not on the `PATH` Claude Code's
   hook subprocess inherits, write each command's full path instead (for
   example `/path/to/venv/bin/athenaeum-claude-hook`).

2. Add CLAUDE.md instructions for proactive memory — see
   `CLAUDE.md.example`, next to the snippet. Copy at least its "Per-turn push"
   section; its last line tells the agent to follow a relevant pushed item
   with a `recall` call of its own:

   ```text
   When a `[Knowledge context]` item pushed into your turn looks relevant, call `recall` yourself with its name or the task's key terms before you answer, and read what it returns.
   ```

   To add just that line to your user-level instruction file, copied from
   the shipped example (re-running it adds nothing twice). Read the
   interpreter off the `athenaeum` entry point's shebang line, which names
   the real interpreter even when `uv tool install` or `pipx` put only a
   symlink on your `PATH`:

   ```bash
   PY="$(head -1 "$(command -v athenaeum)")"; PY="${PY#\#!}"
   EXAMPLES="$("$PY" -c \
     "import importlib.resources as r; print(r.files('athenaeum') / 'examples' / 'claude-code')")"
   KEY='pushed into your turn looks relevant'
   grep -qF "$KEY" ~/.claude/CLAUDE.md 2>/dev/null \
     || grep -F "$KEY" "$EXAMPLES/CLAUDE.md.example" >> ~/.claude/CLAUDE.md
   ```

3. Restart Claude Code. The session-start message should say
   `[Knowledge] FTS5 index: N wiki pages`. On the very first session there
   is no index yet: `index-check` starts a background rebuild and says
   recall is unavailable for that session.

This gives you:

- **Per-turn recall** — an FTS5 index is built at session start (~300ms); each
  user message triggers a search that injects relevant wiki pages into
  context, with an excerpt of the best match (see
  [the per-turn push](claude-code.md#7-per-turn-push-and-the-recall-instruction-line)).
- **Auto-remember** — Claude proactively saves important facts without
  being asked.
- **Context checkpointing** — observations are saved before
  context-window compaction.

The snippet wires these commands:

| Event | Command | What it does |
|---|---|---|
| `SessionStart` | `athenaeum-claude-lifecycle index-check` | Reports index freshness, writes the cache `config.env`, fetches missing credentials; a missing index starts a detached rebuild |
| `SessionStart` | `athenaeum-claude-lifecycle sidecar` | Lists wiki pages relevant to the project being opened |
| `SessionStart` | `athenaeum-claude-hook --session-start` | Injects the decision queue's one-line headline when something needs you now (nothing otherwise); answer with the bundled `resolve-decisions` skill or `athenaeum decisions review` |
| `UserPromptSubmit` | `athenaeum-claude-hook` | Runs the hybrid FTS5+vector search and injects the top matching wiki page names |
| `PreCompact` | `athenaeum-claude-lifecycle precompact` | Reminds the model to call `remember` on anything load-bearing |
| `SessionEnd` | `athenaeum-claude-lifecycle session-end` | Starts a detached rebuild and returns at once; the rebuild compiles raw intake new since the last build (an ingest that can call the LLM and incur spend) and then reindexes |

The same directory also ships a shell-script kit (`session-start-recall.sh`,
`wiki-context-inject.sh`, `user-prompt-recall.sh`, `pre-compact-save.sh`,
`rebuild-index.sh`, and the optional `Stop` hook `stop-hook-validate.sh`, see
[Claude Code auto-memory integration](claude-code.md)) for a deployment that
wants to read or adapt the hook logic. The recommended wiring above does not
need it.

## How the per-turn hook works

There is one implementation of per-turn recall: the packaged
`athenaeum.claude_code_adapter`, which calls the same core that
`athenaeum context` uses. The snippet points the `UserPromptSubmit` hook
straight at its console script, `athenaeum-claude-hook`. The shell kit's
`user-prompt-recall.sh` is only a thin launcher in front of the same
adapter: it contains no search logic of its own and just `exec`s it.

Installing the Python package (see [Install](install.md)) puts the console
script on the `PATH` — or, from a source checkout: `pip install -e .`.

```bash
which athenaeum-claude-hook
```

The snippet's `UserPromptSubmit` entry:

```json
"hooks": {
  "UserPromptSubmit": [
    {
      "matcher": "",
      "hooks": [
        {
          "type": "command",
          "command": "athenaeum-claude-hook 2>/dev/null || true",
          "timeout": 15
        }
      ]
    }
  ]
}
```

Use the full path to the console script (for example
`/path/to/venv/bin/athenaeum-claude-hook`) if the venv that installed
`athenaeum` is not already on the `PATH` Claude Code's hook subprocess
inherits.

The empty `"matcher": ""` means "no filter": Claude Code runs the group on every
event. Keep the key: Cursor's CLI skips a Claude-format hook group that has no
`matcher` key, silently, so a group without it gives you no push and no error.

The adapter reads no flags — it takes its input from the hook's stdin JSON
and its cache directory from `ATHENAEUM_CACHE_DIR` (or the same
`~/.cache/athenaeum` default `athenaeum context` uses) — and it never
blocks a turn: a recall failure, a missing index, or no matching pages all
exit `0` with nothing printed, rather than surfacing hook noise.

If Grok Build (xAI's terminal agent, which also reads Claude Code's hook
configuration) ends up invoking this hook, it silently no-ops; set
`[compat.claude] hooks = false` in Grok's `config.toml` if you would rather
Grok skip Claude Code's hooks entirely.

If Cursor ends up invoking this hook (it also reads Claude Code's
`.claude/settings.json` when its "Include Third-Party Plugins, Skills, and
Other Configs" setting — Settings → Agents → Third-Party Imports — is on,
which is on by default), it silently no-ops, and turning that setting off
is the user-side opt-out.

**Rollback.** Turning off per-turn recall means removing the
`UserPromptSubmit` hook block (or setting `AUTO_RECALL=false`) — there is
no second live implementation to switch back to. The previous
shell-only implementation is recoverable from this repo's git history if
it is ever needed again.

## The lifecycle hooks

The other Claude Code hooks ship as one console script,
`athenaeum-claude-lifecycle`, with a subcommand per hook. Installing the
package puts it on the `PATH` next to `athenaeum-claude-hook`. The snippet
registers `index-check`, `sidecar`, `precompact` and `session-end`.

| Subcommand | Event | What it does |
|---|---|---|
| `index-check` | `SessionStart` | Warns about broken `~/.claude/projects/*/memory` symlinks, runs `drift-check`, rewrites `config.env` from `athenaeum.yaml` (keeping cached credential lines), caches the stopword list, fetches missing credentials, and reports the index page count and staleness. It also warns when `athenaeum.yaml` cannot be used. It never rebuilds in the foreground. When there is no index it starts a detached `rebuild` and says recall is unavailable this session. |
| `drift-check` | `SessionStart` | Lists memory files under `raw/auto-memory/`, `raw/retros/` and `wiki/` that are untracked or modified in the knowledge directory's git repository. Read-only: it changes nothing, and its status read does not refresh the git index. A nightly run holding `.athenaeum.lock` with a live PID silences it. A lock with a dead or unreadable holder does not, and the report names it. |
| `sidecar` | `SessionStart` | Lists up to three wiki pages whose first 30 lines match a keyword from the working directory. |
| `precompact` | `PreCompact` | Reminds the model to call `remember` before the context is compacted. |
| `session-end` | `SessionEnd` | Reads `session_id` from the hook's stdin, starts a detached `rebuild` and returns at once. |
| `rebuild` | none (worker) | See below. Run it yourself with `--force` to force a full ingest and reindex. |

`index-check` already runs the drift check. Register `drift-check` on its
own only when you do not use `index-check`.

`rebuild` does these steps in order:

1. Reference determination: `athenaeum session-end --references-only` for
   the ending session. It always runs, before any gate, and a failure is
   logged, never fatal.
2. A change gate: skip when nothing under `wiki/` (`*.md`) or `raw/` is newer
   than the last successful build (`rebuild.stamp` in the cache). `--force`
   bypasses it.
3. A single-flight lock (`rebuild.lock/` in the cache). A live holder makes
   the run skip. A dead holder's lock is reclaimed, and what it left running
   is stopped.
4. `athenaeum session-end`, the incremental ingest and reindex. For the
   `vector` backend that refreshes the FTS5 index as well, which hybrid recall
   also reads ([which indexes exist](../modules/recall.md#which-indexes-exist-and-what-keeps-them-current)). Exit `75` (a
   graceful stop) falls back to `athenaeum reindex`. Any other failure also
   falls back, but the stamp is then not advanced, so the next trigger
   retries the ingest. When `athenaeum.yaml` cannot be used, `reindex` stops
   too and the old index stays in use.

Every step is logged to `rebuild.log` in the cache. The log is rotated to
`rebuild.log.1` when it is larger than `KNOWLEDGE_REBUILD_LOG_MAX_BYTES`.

The hooks that return context print Claude Code's hook JSON:
`hookSpecificOutput.additionalContext` for `SessionStart`, and
`systemMessage` for `PreCompact`. Notices for the operator (drift, index
freshness) go to stderr. Every hook exits `0` on any problem, so a hook never
fails a session start or end. The exception is `rebuild`, which exits `1` when
a rebuild aborted.

Register them in `~/.claude/settings.json`:

```json
"hooks": {
  "SessionStart": [
    {
      "matcher": "",
      "hooks": [
        { "type": "command", "command": "athenaeum-claude-lifecycle index-check", "timeout": 30 },
        { "type": "command", "command": "athenaeum-claude-lifecycle sidecar", "timeout": 5 }
      ]
    }
  ],
  "SessionEnd": [
    {
      "matcher": "",
      "hooks": [
        { "type": "command", "command": "athenaeum-claude-lifecycle session-end", "timeout": 10 }
      ]
    }
  ],
  "PreCompact": [
    {
      "matcher": "",
      "hooks": [
        { "type": "command", "command": "athenaeum-claude-lifecycle precompact" }
      ]
    }
  ]
}
```

Use the full path to the console script if the venv that installed
`athenaeum` is not on the `PATH` Claude Code's hook subprocess inherits.

Every hook and the index build must see the same `ATHENAEUM_CACHE_DIR` and
knowledge folder. The index records which wiki folder it was built from: a
prompt is not answered from an index that records another folder, and the next
build replaces it. An index built by an earlier version records no folder: it
still answers prompts until the next session start rebuilds it. The
[Claude Code plugin](../../examples/claude-code-plugin/README.md#which-folders-the-hooks-use)
also passes its `knowledgePath` option to every hook; a folder set there wins
over `KNOWLEDGE_ROOT`.

The knobs these hooks read:

| Variable | Default | Used by |
|---|---|---|
| `KNOWLEDGE_ROOT` | `~/knowledge` | all |
| `KNOWLEDGE_WIKI_PATH` | `$KNOWLEDGE_ROOT/wiki` | `index-check`, `sidecar`, `rebuild` |
| `KNOWLEDGE_RAW_PATH` | `$KNOWLEDGE_ROOT/raw` | `rebuild` change gate. Must be `$KNOWLEDGE_ROOT/raw` or a folder inside it: any other value is refused, and `index-check` prints the refusal at session start because the detached rebuild's own output is discarded (it is also logged to `rebuild.log`) |
| `ATHENAEUM_CACHE_DIR` | `~/.cache/athenaeum` | all, including the shell scripts `session-start-recall.sh` and `rebuild-index.sh` |
| `KNOWLEDGE_LOCK_PATH` | `$KNOWLEDGE_ROOT/.athenaeum.lock` | `drift-check` |
| `KNOWLEDGE_DRIFT_TIMEOUT` | `10` (seconds) | `drift-check` |
| `KNOWLEDGE_DRIFT_MAX_LIST` | `20` | `drift-check` |
| `KNOWLEDGE_STALE_SECONDS` | `86400` | `index-check` |
| `ATHENAEUM_OP_KEY_PATH` | unset (skipped) | `index-check`: 1Password reference for `ANTHROPIC_API_KEY` |
| `ATHENAEUM_OP_JEV_KEY_PATH` | unset (skipped) | `index-check`: 1Password reference for `JEV_API_KEY` |
| `ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE` | unset (skipped) | `index-check`: macOS keychain item holding `OP_SERVICE_ACCOUNT_TOKEN`, read with `/usr/bin/security find-generic-password` (5 s timeout; any failure means no token) |
| `ATHENAEUM_OP_TOKEN_KEYCHAIN_ACCOUNT` | `service-account-token` | `index-check` |
| `OP_TOKEN_PREFER_ENV` | unset | `index-check`: `1` keeps an inherited `OP_SERVICE_ACCOUNT_TOKEN` |
| `OP_READ_TIMEOUT_SEC` | `15` | `index-check`: bound on one `op read` |
| `OP_RATE_LIMIT_MAX_RETRIES` | `3` | `index-check` |
| `OP_RATE_LIMIT_BASE_DELAY_SEC` | `2` | `index-check` |
| `KNOWLEDGE_REBUILD_TIMEOUT` | `900` (seconds) | `rebuild`: bound on each ingest or reindex |
| `KNOWLEDGE_REFERENCES_TIMEOUT` | `120` (seconds) | `rebuild`: bound on reference determination |
| `KNOWLEDGE_REBUILD_LOG_MAX_BYTES` | `10485760` | `rebuild` |
| `KNOWLEDGE_SESSION_ID` | `$CLAUDE_CODE_SESSION_ID` | `rebuild`: scopes the ingest to one session (`--session`) |
| `KNOWLEDGE_REFERENCES_SESSION_ID` | the ingest session | `rebuild`: session for reference determination (`--references-session`) |
| `KNOWLEDGE_REBUILD_SETSID` | unset | `rebuild`: `1` starts a new session first |
| `ATHENAEUM_BIN` | the `athenaeum` script next to the interpreter | `rebuild` |
| `ATHENAEUM_PYTHON` | the running interpreter | `rebuild`, when `ATHENAEUM_BIN` is unset |

A credential is fetched only when it is not already in the environment, an
`op` CLI is on the `PATH`, its reference variable is set, and
`OP_SERVICE_ACCOUNT_TOKEN` is set (an interactive `op` would hang the session
start). Values are written only to `config.env`, which is `0600`, and are
never printed.

## I want to understand why `remember` didn't make something recallable

Athenaeum has two phases:

1. **Intake (immediate, hook-driven).** When Claude calls `remember`, an
   observation lands in `~/knowledge/raw/claude-session/` as a timestamped
   markdown file. The hooks and MCP server write to `raw/` only.
2. **Compile (batched, you schedule it).** `athenaeum run` (or the
   on-demand `athenaeum ingest` / `athenaeum session-end`, see [Daily
   operation](daily-operation.md)) reads pending `raw/` files, passes them
   through the tiered librarian, and writes compiled entity pages to
   `wiki/`.

`recall.extra_intake_roots` (default `raw/auto-memory` and
`raw/claude-session`) is what bridges the gap between the two phases without
waiting for a compile: `recall` returns a matching note from either raw
intake root immediately, with no model call, labelled `[uncompiled]` and
ranked below every compiled wiki page. **On your computer that note is returned
VERBATIM — whatever text was saved — and it stays returnable from ANY session
reading the same knowledge directory, not just the one that saved it, until it
is compiled.** Over HTTP, a fixed text stands in place of each value a
[privacy rule](privacy-rules.md) flags, and a note that may belong in a private
store is left out. (After the compile the raw file is normally removed, so the compiled
wiki page is what a later `recall` returns instead.) The per-turn hook can
surface the same uncompiled content too, since it queries the identical
index `recall` does — but the hook's own rendering does not add the
`[uncompiled]` marker or the below-wiki ranking, so treat anything it
injects as potentially uncompiled as well. Setting
`recall.extra_intake_roots` to `[]` restricts both to the compiled wiki only,
restoring the pre-compile "recall returns nothing" behavior.

Compiling (`athenaeum run` / `ingest` / `session-end`) is still how a note
becomes a durable, citable wiki entity rather than a raw file that can be
edited or superseded by the next matching `remember` call — `recall`
surfacing it early does not substitute for that.

## I want the actual round-trip verified without a live session

```bash
# 1. Build the index
athenaeum reindex --path ~/knowledge

# 2. Simulate a prompt (stdin is JSON)
echo '{"prompt":"tell me about innovation accounting","session_id":"test"}' \
  | athenaeum-claude-hook
```

Expected: a single-line JSON object with a `hookSpecificOutput` key
listing matching wiki pages. Empty output means either the wiki has no
relevant pages, or the index hasn't been built — check
`~/.cache/athenaeum/`.

## I want the `used` column to populate for every session (SessionEnd)

Two different things happen at SessionEnd, and wiring them as one call is a
mistake worth avoiding:

1. **The change-gated pass** — `athenaeum session-end` compiles this session's
   new raw intake and refreshes the index. It is a function of the **corpus**,
   so skipping it when no knowledge page changed is correct and cheap.
2. **Reference determination** — which of the pages pushed into this session
   were actually referenced afterward. It is a function of the **finished
   transcript**, which by definition just changed, so it is relevant on every
   session — including the majority that never touch the corpus.

A hook that guards the whole SessionEnd call behind a corpus-change check
therefore silently suppresses (2) as well, and the viewer's `used` column
reads `pending` forever for those sessions.

Call determination on its own, unconditionally, before any corpus-change
gate:

```bash
athenaeum session-end --references-only "$SESSION_ID"
```

The contract a hook can rely on:

- **Cheap and independent.** No ingest, no reindex, no corpus scan, no index
  build, no LLM call, and it does not take the nightly run lock — so it is
  safe to call on every session, and safe to call while a nightly run is in
  flight.
- **One JSON line on stdout**, with `outcome` one of `determined`,
  `already-determined`, `noop`, `undetermined` or `error`, plus `session`,
  `reason`, `recorded`, `failed` and `exit_code`.
- **Exit status.** `0` when a record was written, when an identical one
  already existed, or when there was simply nothing to determine (no pages
  were pushed into the session). `1` when determination was owed but could
  not be produced — for example the transcript could not be located. `2` for
  a usage error (no session id). A failure also logs a `WARNING` naming the
  session id and the cause, so the hook can log the status and an operator
  can find out why rather than staring at an indefinite `pending`.
- **Never fatal, never double-counted.** Determination is best-effort and
  never raises; the non-zero is a *reported* status for the hook to log, not
  a reason to abort its own work. Running this mode and then the ordinary
  `session-end` on the same session records one verdict, not two — an
  identical repeat is skipped, while a genuinely changed verdict is still
  appended.

`--session "$SESSION_ID"` is accepted as an alternative to the positional
form. The ordinary `session-end` path still runs determination itself, so a
hook that already calls it unconditionally needs no change.

## I want to bridge Claude Code's own auto-memory into Athenaeum

That's a separate integration — see [Claude Code auto-memory
integration](claude-code.md). It's complementary to the per-turn recall
hooks above and can be run alongside them.

## I want a scheduled or scripted run to skip the per-turn push

Some runs carry all of their input in the prompt: a scheduled routine, or a
script that sends the same templated prompt (a classifier, an extractor, a
planner) every time. The per-turn push matches pages on that template's own
words, so it adds context the run did not need.

For those runs, have the routine's launcher set `AUTO_RECALL=false` in the
environment it starts the run with:

```bash
AUTO_RECALL=false claude -p "$(cat classify-prompt.md)"
```

The per-turn push is then skipped for that run. The explicit `recall` tool
still works, so a routine that does want memory can still ask for it.

The setting is per process. The hook reads `AUTO_RECALL` from the environment
it was started with. When it loads `~/.cache/athenaeum/config.env`, it never
overwrites a key that environment already has, so a launcher value beats the
cached config. Interactive sessions and other routines are unaffected and keep
pushing. To turn the push back on for a routine, stop setting the value.

## I want to know which knobs the hooks read

The hooks read `AUTO_RECALL` (per-turn recall on/off) and `SEARCH_BACKEND`
(`fts5` or `vector`) from the shell environment after sourcing
`~/.cache/athenaeum/config.env` — so an export in your shell profile beats
the cached config. That's intentional (it lets you A/B-test a backend
without editing `athenaeum.yaml`), and it's the first thing to check when
a hook seems to "ignore" a config change. The full environment-variable
table lives in [reference/configuration.md](../reference/configuration.md);
troubleshooting the hooks themselves is in [Troubleshooting](troubleshooting.md).

## See also

- Guides — [Claude Code integration](claude-code.md) · [Daily operation](daily-operation.md) · [Vector search](vector-search.md) · [Troubleshooting](troubleshooting.md) · [Codex context file](codex.md)
- Modules — [recall](../modules/recall.md) · [mcp](../modules/mcp.md)
- Design — [recall architecture](../design/recall-architecture.md)
- Reference — [configuration](../reference/configuration.md)
