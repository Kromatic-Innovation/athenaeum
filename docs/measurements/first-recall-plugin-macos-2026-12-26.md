<!-- SPDX-License-Identifier: Apache-2.0 -->

# Claude Code plugin, clean-machine first recall, macOS half, 2026-12-26

Issue athenaeum#2319 (epic athenaeum#2296; install criteria from
athenaeum#2308). Run under the operator ruling of 2026-12-12 that a fresh
`HOME` on the operator's Mac counts as the clean macOS machine. Method follows
`plugin-clean-install-linux-resync-0.29.0-2026-11-21.md` and
`first-recall-no-api-key-0.32.0-2026-12-01.md`.

**Result: NOT PASSED. The first-recall bar was not reached, because the run had
no Claude login, and no login was allowed.** Install, server start, the
missing-`uv` message and uninstall were tested. Everything that needs a model
(Claude calling `remember`, the compile, Claude calling `recall` on a compiled
page) was not. Separately, the run found defects that a login does not fix. The three
most serious: the per-turn recall hook never works on a plugin-only install, the
server does not start in some Python project folders, and a user who installs
`uv` after the plugin gets a store that ignores their Claude login.

## Summary

| Criterion | From | Result |
|---|---|---|
| Install with only Claude Code and `uv`; the server starts with no hand-edited file | athenaeum#2308 | **Pass** when `uv` is there first, outside the project folders in finding 2 |
| Tell Claude a fact, compile it, get it back | athenaeum#2319, athenaeum#2308 | **Not completed: needs a login** |
| Counter-example: checked in a new session, confirmed to come through the shipped path | athenaeum#2319 | **Not completed: needs a login.** The two-process server check below does not meet it |
| The steps are written down so someone else can repeat them | athenaeum#2319 | **Partial.** They are below, but the plugin README names no compile step (finding 4) |
| The build is not inside a hook timeout; the first session says it is preparing | athenaeum#2308 | **Pass** |
| `uv` missing: the session works and says what to install, visibly | athenaeum#2308 | **Partial.** The message is emitted for the user and the model; the screen was not seen and no model reply was possible. Recovery leaves a broken store (finding 3) |
| Uninstall leaves the knowledge directory intact and no hooks behind | athenaeum#2308 | **Pass** |
| Submitted to the Anthropic directory after a pass, or the reason why not | athenaeum#2319 | **Not submitted**, because there is no pass |
| The report says whether this can run in CI | athenaeum#2319 | **Pass**: partly, see below |

## Machine and versions

| | |
|---|---|
| Machine | macOS 26.6.2 (25G83), arm64. A working Mac, not a new one: 1-minute load average 12 to 15 during the timings, all runs under `nice -n 10` |
| Already present | Apple's command line tools, so `/usr/bin/git` 2.50.1 and `/usr/bin/python3` 3.9.6 worked |
| Claude Code | 2.1.345 (native binary, copied in) |
| `uv` | 0.11.21 (binary, copied in). It fetched Python 3.13.14 itself |
| athenaeum | 0.37.0 from PyPI, the version the plugin pins |
| Plugin | `athenaeum-claude-plugin` 0.37.0, public repo, commit `69a1b6d3` |
| Login | None. `claude auth status`: `loggedIn: false`, no API key |

## Isolation

- Every command ran under `env -i` with an explicit list of variables. `HOME`,
  `CLAUDE_CONFIG_DIR`, `XDG_*`, the `uv` cache, tool and Python folders and
  `TMPDIR` all pointed inside one scratch folder. `PATH` was the test home's
  `.local/bin` plus the four system folders; `athenaeum`,
  `athenaeum-claude-hook`, `op`, `timeout` and `node` did not resolve.
- A fresh `HOME` does not by itself fence off a Mac, so every command also ran
  under `sandbox-exec`, denying all reads and writes under the real home,
  execution of `security`, `launchctl`, `open` and `osascript`, and the
  Security Server. Checked first: listing the real home, reading its Claude
  settings and writing to it all failed with `Operation not permitted`.
- **Before and after.** The real Claude settings file kept its checksum and
  time, and the list of launchd jobs was unchanged. The real raw folder gained
  two files, and Claude Code's state file and the real athenaeum cache folder
  changed time. Other sessions were using this Mac, and the state file also
  changed during an idle minute with no test running. So times alone prove
  nothing here; the claim rests on the guard, which denied the test processes
  any access to the real home.
- **One leak outside the test folder:** Claude Code made two small session
  folders under the shared `/private/tmp` area, ignoring `TMPDIR`. They were
  deleted.
- **Side effect:** blocking the keychain also blocked `claude plugin configure`
  (see [Not tested](#not-tested)).
- Five homes: **A** (`uv` present, the main run), **B** (`uv` missing), **C**
  (fixtures for the hook and project-folder checks), **D** (cold-start timing;
  folder trust was recorded by the test so `claude mcp list` would connect), **E**
  (finding 3, side by side).

## Steps to repeat

1. Make an empty home holding only the `claude` and `uv` binaries, and an empty
   working folder. Set the variables above.
2. `claude plugin marketplace add Kromatic-Innovation/athenaeum-claude-plugin`
3. `claude plugin install athenaeum@athenaeum-claude-plugin`
   (The README gives the same two as slash commands, which print mode lacks.)
4. Each new session is a new process:
   `claude -p "..." --output-format stream-json --verbose --include-hook-events </dev/null`
5. Compile, with a login:
   `<installed plugin folder>/hooks/launcher.sh session-end`. The plugin README
   does not say this.
6. Uninstall: `claude plugin uninstall athenaeum@athenaeum-claude-plugin`, then
   `claude plugin marketplace remove athenaeum-claude-plugin`.

## What happened

### Install and first session (home A)

1. Both install commands succeeded in under 2 s each. The clone fell back to
   HTTPS and needed no GitHub login.
2. In the first session SessionStart printed `still preparing athenaeum 0.37.0
   via uv (first run, just started)`. The server was `pending`. The model step
   answered `Not logged in · Please run /login` and the session ended after 7 s.
3. The knowledge directory was created with no `athenaeum init` by hand.
   `init` chose `search_backend: fts5`, so the fallback warning seen on 0.32.0
   is gone.
4. The next session printed `athenaeum 0.37.0 is ready`.
5. In home C, a session listed the server as `connected` with 18 tools,
   `remember` and `recall` among them.

### Cold start (home D)

- With nothing downloaded, `claude mcp list` connected in 10.8 s against Claude
  Code's 30 s limit, including the Python and package downloads. Warm: 1.8 s
  for the whole command. A much slower connection could pass 30 s; not tested.
- With the caches removed again, `launcher.sh --ensure-ready` returned in 0.03 s
  (5 s budget). The background build was ready 4 s later.

### Server check without a model (home A): not a pass

A small script, not Claude, spoke to the installed launcher's server. One
process called `remember` with an invented fact (a chess society, its hall, its
meeting day and its treasurer). A second, new process called `recall` and got
it back, labelled `[uncompiled]`. This shows that the server, storage and
search work on macOS. It does not show Claude choosing the tools, nor a
compiled page.

### Compile while logged out (home A)

`launcher.sh session-end` exited 1 with `claude CLI is not logged in. Run
claude, then /login; or set ANTHROPIC_API_KEY`. `status` showed `Last compile:
FAILED` with the same reason, and `doctor` warned too. The message is clear.
What follows it is finding 5.

### `uv` missing (home B)

- The session started, the hooks exited 0, and the SessionStart hook emitted the
  "`uv` was not found on PATH ... Install it" text as both `systemMessage` (for
  the user) and `additionalContext` (for the model). The server was `failed`.
  No model reply was possible, so "the session still works" was seen only as
  far as the login message.
- After adding `uv`, the next sessions still showed the server `failed`, from
  Claude Code's 15-minute memory of the first failure. The plugin's message now
  warns about this.
- The documented immediate fix, `claude plugin configure`, could not be tested
  (see [Not tested](#not-tested)).
- 16 minutes after the failure, one session ended before the server finished
  starting and the next showed it `connected`. The plugin works again after the
  wait, but on a broken store (finding 3).

### Uninstall (home A)

- The knowledge directory had the same checksum before and after (11 files
  outside `.git`, same git commit). A session afterwards ran no hooks and had
  no server. `settings.json` was left with two empty entries.
- Left behind: the `uv` cache (465 MB) and its Python (70 MB), which the README
  does not mention; `~/.cache/athenaeum` (88 KB); an unused copy of the plugin
  that Claude Code marks as orphaned; Claude Code's session transcripts,
  including one from athenaeum's own compile attempt that contains the note's
  text. None of these runs anything.

## Findings

Filed after this run: finding 1 as athenaeum#4371, finding 2 as athenaeum#4372,
finding 3 as athenaeum#4373, findings 4 and 6 as athenaeum#4374, finding 5 as
athenaeum#4375.

1. **Per-turn recall never works on a plugin-only install (high).**
   `hooks/user-prompt-recall.sh` needs `athenaeum-claude-hook` on `PATH` or a
   `python3` that can import `athenaeum`. The plugin gives neither, and
   `hooks.json` hides the error (`2>/dev/null || true`).
   *Repeat:* with only the plugin installed, put a page in the wiki, run
   `launcher.sh reindex`, and pipe a `UserPromptSubmit` payload about it to the
   hook. It exits 1, `No module named 'athenaeum'`. The same payload through
   `uv run --python 3.13 --with 'athenaeum[mcp]==0.37.0' athenaeum-claude-hook`
   returns the page. A real session showed the hook succeeding with empty
   output. The README says this hook "surfaces knowledge pages relevant to your
   message". `hooks/session-start-recall.sh` has the same dependency: it falls
   back to a shell reading of the config, exits 1 with the same error and builds
   no index, though the README says SessionStart builds one. athenaeum#3768
   fixed this same cause for the decision-queue hook only. The `recall` tool
   itself works, so this alone does not block the first-recall bar.
2. **The server depends on the project folder Claude is opened in (high).** The
   launcher calls `uv run` without `--no-project`, so `uv` adopts the
   `pyproject.toml` of the current folder.
   *Repeat:* open Claude in a folder whose `pyproject.toml` has
   `requires-python = ">=3.10,<3.13"`. The server is `failed` (`requested
   interpreter ... is incompatible with the project's Python requirement`),
   while SessionStart says `is ready`. In a folder with a compatible
   `pyproject.toml` the server starts, but `uv` installs that project's
   dependencies and writes `.venv` and `uv.lock` into the user's project. With
   `--no-project` the pinned version ran in the failing folder.
3. **If the server cannot start in the first sessions, the store is never set up
   and compiles ignore the Claude login (high).** The launcher runs `athenaeum
   init` only when the knowledge folder is missing. The SessionStart
   decision-queue hook (`launcher.sh --session-start-hook`) creates that folder
   itself once the release is ready. If it gets there first, `init` is skipped
   for good: no `llm.provider: claude-cli`, no git history, no index page or
   schema files.
   *Repeat:* install the plugin without `uv`, open a session, install `uv`, and
   open two more sessions. This happened in home B, and again in home E by
   running the hook before the server. A compile then exits 1 with
   `ANTHROPIC_API_KEY not set`. With the server started first, the same
   logged-out compile says `claude CLI is not logged in`. So on the broken store
   a login would not help (inferred from the missing setting; not run with a
   login). `launcher.sh init` repairs it. Finding 2 can probably lead here too,
   since it also stops the server while the hook runs; not tried.
4. **The plugin README names no compile step (medium).** No plugin hook
   compiles, `athenaeum` is not on `PATH`, and the README does not mention
   compiling. A new user's notes stay `[uncompiled]` until they find
   `hooks/launcher.sh session-end` inside Claude Code's plugin cache.
5. **A compile tried before login blocks the note for an hour after it
   (medium).** The failed file goes into a one-hour hold.
   *Repeat:* run `launcher.sh session-end` logged out, then run it or
   `launcher.sh run` again. Both exit 0 with nothing compiled, and `run` says
   `No raw files to process. Nothing to do.` The code applies the hold
   before any model call and makes no exception for a missing login, so logging in
   should not lift it (not tried with a login).
6. **`doctor` does not recognise a plugin install (medium).** With the plugin
   installed and working, it says the server and hooks are not registered, and
   advises `claude mcp add ... athenaeum serve` and merging a settings snippet.
   Following that would register a server that cannot start, because
   `athenaeum` is not on `PATH`, and add a second set of hooks (the advice was
   not run).
   *Repeat:* `launcher.sh doctor` after a plugin install.

## Not tested

- **The first-recall bar itself**: a real `remember` by Claude, a compile, and
  `recall` of a compiled page in a new session.
- `claude plugin configure`, a custom `knowledgePath`, and the immediate retry
  after installing `uv`. Claude Code saves these through the macOS keychain,
  which the guard blocked (`Failed to save sensitive plugin options ... to
  secure storage`). The guard is the probable cause, but that is not
  established. The missing-`uv` message recommends this command, so a person
  should try it.
- The interactive screen and the slash commands.
- A Mac without Apple's command line tools. There `git` and `python3` are
  stubs that ask to install the tools. Adding the marketplace clones with
  `git`, which the README does not list as needed.
- Slow connections, Intel Macs and Windows.

## What a person must do to finish

Use a new home, with `uv` present from the start (findings 3 and 5).

1. Supply a Claude Code login token as `CLAUDE_CODE_OAUTH_TOKEN` in the test
   environment, and set `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` so Claude Code's own
   memory cannot supply the answer. Avoid `/login` there: on a Mac it may write to the real login
   keychain even with a different `HOME`.
2. Install the plugin (steps 2 and 3 above). Add `--output-format stream-json
   --verbose` to every `claude -p` below, so the tool calls and their results show.
3. Control: `claude -p "Who is the treasurer of the Larkfen Chess Society?
   Answer UNKNOWN if you do not know." --disallowedTools
   mcp__plugin_athenaeum_athenaeum__recall`. Expect UNKNOWN.
4. `claude -p "Please remember this using your remember tool: the Larkfen Chess
   Society meets on Tuesdays at Coldharbour Hall, and its treasurer is Odalys
   Brankovich." --allowedTools mcp__plugin_athenaeum_athenaeum__remember`
5. `launcher.sh session-end`. Expect pages created.
6. In a new process, ask the question from step 3 with
   `--allowedTools mcp__plugin_athenaeum_athenaeum__recall` in place of the
   disallowed flag. It passes if the output shows a
   `recall` call, the answer is right, and the result is a compiled page without `[uncompiled]`. Then repeat step 3; it should still be
   UNKNOWN.
7. Once, in the interactive app: look at the missing-`uv` message, and try the
   `/plugin` configuration retry.

## Can this run in CI?

Partly. Install, cold start, the server check, the missing-`uv` message, the
per-turn hook check, the project-folder check and uninstall need no login and
fit a macOS runner. The hook, project-folder and missing-`uv` recovery checks
would have caught findings 1, 2 and 3. The tell, compile and recall steps need a login token as a
secret and use the plan's allowance, so a manual or scheduled job suits them.

All people, organisations and facts here are invented.
