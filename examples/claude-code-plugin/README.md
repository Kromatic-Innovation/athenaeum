# Claude Code plugin (staged contents)

This directory is the **staged contents** of the athenaeum Claude Code
plugin: the manifest, the MCP server registration, the hooks config, and a
`uv`-only launcher. It is built and tested here, inside athenaeum's own CI
(issue athenaeum#2368).

**The installable plugin lives in a separate thin repo:**
[`Kromatic-Innovation/athenaeum-claude-plugin`](https://github.com/Kromatic-Innovation/athenaeum-claude-plugin).
That repo holds the manifest, the hooks and the launcher, and also serves as
the self-hosted marketplace (`.claude-plugin/marketplace.json`). It is
**private** for now. Publishing it waits on the install bugs athenaeum#2762
and athenaeum#2764, and the public flip is an operator step. Once public, the
install is:

```text
/plugin marketplace add Kromatic-Innovation/athenaeum-claude-plugin
/plugin install athenaeum@athenaeum-claude-plugin
```

You need two programs on your machine:

- `uv`, which runs athenaeum.
- `git`. Claude Code uses it to add the marketplace, and athenaeum uses it to
  keep the history of your knowledge folder.

Claude Code plugin marketplaces install from a *repository*, not from a
subdirectory of a larger repo, which is why the thin repo exists. This
directory remains the place the plugin is developed and tested; the thin repo
is where it ships. Tracking issue: athenaeum#2308. Nothing here has been
exercised against a real Claude Code install or marketplace by this repo's own
test suite (`tests/test_claude_code_plugin.py`), which proves only what needs
no login or network: every JSON file parses, every hook command resolves to a
real script, the version pin matches the release, and the launcher's two
documented failure/pending paths behave as described below. The clean-machine
acceptance test is part of athenaeum#2308.

## How notes become pages

1. **You save a note.** Claude calls `remember`. The note is a small file under
   `raw/` in your knowledge folder (`~/knowledge` unless you set another).
2. **The note is not lost while it waits.** `recall` can return it, marked
   `[uncompiled]`.
3. **A compile turns notes into pages.** It reads the waiting notes, asks a
   model to sort their facts, writes pages under `wiki/`, saves them in git and
   updates the search index.

**A compile happens only when you ask for it.** No hook of this plugin
compiles. Type:

```text
/athenaeum:compile
```

Claude runs the compile and tells you how many pages it wrote, how many notes
are left and what went wrong. If Claude Code is not logged in for command-line
use, run `claude` in a terminal, type `/login`, and compile again. No note is
lost. If your knowledge folder is not set up as a store, the compile changes
nothing and names the command that sets it up (see "Setting up the knowledge
store").

**What one compile uses.**

- On a new knowledge folder with no `ANTHROPIC_API_KEY` set, the compile uses
  your Claude Code login (`llm.provider: claude-cli`), so it counts against
  your plan's usage limits. In earlier tests one note took about 2 to 3 model
  calls and 17 to 50 seconds.
- With `llm.provider: api` in `athenaeum.yaml`, it is billed to your API key.
  By default it stops at $10 per compile and $20 per day.
- One compile takes at most 50 new notes and 800 model calls.
  `/athenaeum:compile` also stops after 8 minutes. Run it again for the rest.
- It also uses your computer's processor and disk for the search index. The
  first compile may download athenaeum and a small search model.

### Compile without typing

This is **off** unless you set it up. It needs athenaeum installed as its own
command, because a hook or a timer cannot use the plugin's copy. Install the
same version the plugin uses (`version` in `.claude-plugin/plugin.json`):

```bash
uv tool install --python 3.13 'athenaeum==<version>'
```

Update it when you update the plugin. Then choose one of these.

**Once a day.** athenaeum writes the timer for your system:

```bash
athenaeum schedule install --path ~/knowledge
athenaeum schedule remove    # turns it off again
```

**At the end of each session.** Add this to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionEnd": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "athenaeum-claude-lifecycle session-end 2>/dev/null || true",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

It starts the compile in the background. If Claude Code cannot find the
command, write its full path (`uv tool dir --bin` shows the folder). For a
knowledge folder other than `~/knowledge`, set `KNOWLEDGE_ROOT` to it.

Add only this `SessionEnd` entry. The plugin already runs the other athenaeum
hooks, and adding them by hand would run them twice. `athenaeum doctor`
recognises the plugin and warns about such a double set.

## Removing the plugin

```text
/plugin uninstall athenaeum@athenaeum-claude-plugin
/plugin marketplace remove athenaeum-claude-plugin
```

Also undo anything you set up above: `athenaeum schedule remove`, the
`SessionEnd` entry, and `uv tool uninstall athenaeum`.

Uninstalling the plugin leaves `uv`'s downloads on your disk (about 535 MB in
our test). `uv` shares them with every other project that uses it, so remove
them only if that is all right:

```bash
uv cache clean              # ALL of uv's download cache, for every project;
                            # other projects download again when next run
uv python list --only-installed --managed-python
uv python uninstall 3.13    # only if uv installed it for this plugin and
                            # nothing else needs it
```

athenaeum also keeps a search index and logs in `~/.cache/athenaeum` (and any
`config.env` you wrote there). The search model is in `~/.cache/chroma`, which
other programs may share. Your knowledge folder is your data. Keep it unless
you want to delete your notes and pages.

## Keeping the thin repo in sync

The thin repo was populated from this directory, with one deliberate
difference: its hooks are self-contained.

`hooks/hooks.json` here references `${CLAUDE_PLUGIN_ROOT}/../claude-code/...`,
which resolves only because `examples/claude-code-plugin/` and
`examples/claude-code/` are siblings in this repo. `hooks.json` references
three reused hook scripts, as the argument of a `hooks/launcher.sh` mode. The
thin repo has no such sibling, so:

- **Three are vendored** into the thin repo's `hooks/` as verbatim copies, and
  its `hooks.json` points at `${CLAUDE_PLUGIN_ROOT}/hooks/<script>`:
  `session-start-recall.sh`, `wiki-context-inject.sh`, `pre-compact-save.sh`.
  `user-prompt-recall.sh` is no longer used by the plugin (athenaeum#4371):
  delete the thin repo's copy at the next sync.
- The per-prompt recall and the decision-queue entries are
  `launcher.sh --user-prompt-hook` and `launcher.sh --session-start-hook`,
  already part of the plugin tree, so there is nothing to vendor for them
  (athenaeum#2532 removed `pending-questions-surface.sh`).

This repo's copies in `examples/claude-code/` remain the single source of
truth. The thin repo's copies must not be edited in place.

**At each release cut**, in the same pass that bumps the version pin (see
"Version-bump rule"), diff the vendored scripts against this repo's copies and
re-sync any that differ:

```bash
# from an athenaeum checkout at the release commit; THIN is the thin repo's clone
for f in session-start-recall wiki-context-inject pre-compact-save; do
  diff -q "examples/claude-code/$f.sh" "$THIN/hooks/$f.sh"
done
cp examples/claude-code/<script>.sh "$THIN/hooks/"   # for each one that differs
```

Also copy over any change to `hooks/launcher.sh`, `commands/`, `.mcp.json` and
`.claude-plugin/plugin.json`, apart from the thin-repo-only edits above. Copy
the user text here (the `git` and `uv` needs, "How notes become pages" and
"Removing the plugin") into the thin repo's README, which is what users read. In
the thin repo, bump `version` in both `plugin.json` and `marketplace.json`,
and update the "Vendored from athenaeum commit" line in its README. The thin
repo's `CI Required` workflow checks JSON validity, script syntax and hook
path resolution, so a PR there must be green to merge.

Open that PR against the thin repo's `develop` branch, not `main`. Plugin
installs read `main`, so the sync reaches users only when `develop` is
promoted with the thin repo's Promote Main workflow.

`hooks.json`'s `${CLAUDE_PLUGIN_ROOT}` substitution and `.mcp.json`'s
`command` path both assume `hooks/launcher.sh` sits at the same relative
location in the thin repo (`hooks/launcher.sh` under the repo root).

Open items on the thin repo (tracked in athenaeum#2308): the thin repo
must be re-synced from this tree (the launcher, `.mcp.json` and `hooks.json`
changed in athenaeum#3046), the plugin has no icon, and `plugin.json` keeps a `_versionPinNote` field that Claude Code
ignores but `claude plugin validate --strict` warns about.

## Version-bump rule

`.claude-plugin/plugin.json`'s top-level `"version"` field is the **one**
pinned athenaeum release this plugin runs through `uv` (see
`hooks/launcher.sh`) — not an independent plugin-semver counter.

**The pin tracks the latest release, not per-merge bumps.** Every merge to
`develop` bumps `pyproject.toml`'s PATCH digit (see `docs/guides/install.md`'s
Quick start), but only a release tag publishes that version to PyPI. A pin to
an unpublished PATCH version would break plugin installs, so the pin names
the latest released version: the first dated `## [X.Y.Z] - <date>` heading in
`CHANGELOG.md` (the one after `## [Unreleased]`).

`tests/test_claude_code_plugin.py::test_manifest_version_pin_matches_latest_release`
fails CI when:

- the pin differs from that latest released CHANGELOG version, or
- the pin's MAJOR.MINOR differs from `pyproject.toml`'s `[project].version`,
  or the pin is greater than it.

The second check catches a pin that drifts far, for example a MINOR bump in
`pyproject.toml` made without a CHANGELOG cut. Per-merge PATCH bumps on
`develop` do not fail it.

**Bump the pin at the release cut, and nowhere else.** When a release
retitles `[Unreleased]` to `[X.Y.Z] - <date>`, update `plugin.json`'s
`"version"` to `X.Y.Z` in the same change.

## What happens when `uv` is missing (AC3)

`hooks/launcher.sh` requires `uv`, with no pip fallback. If `uv` is not on
`PATH`, it prints a message naming `uv` and what to install, and **exits
0** — a missing optional tool must degrade the session, not kill it, and
must never be a silently-dead hook. `athenaeum doctor`
(`src/athenaeum/doctor.py`) was the obvious place to borrow wording from,
but as of this writing it has **no uv-specific check at all** — it checks
the installed package, interpreter floor, MCP registration, hook presence,
LLM key mode, search index and schedule, never the presence of `uv` itself.
So the launcher's message is new wording, written to stay consistent with
`docs/guides/install.md`'s own "What happens when a prerequisite is
missing" section (the only existing athenaeum prose on this exact failure),
rather than a quote lifted from doctor.py.

The message must reach the person and the model, not just a debug log. In
`--ensure-ready` (the SessionStart hook) the launcher prints it to **stdout**
as hook JSON: `systemMessage` shows it to the user and
`hookSpecificOutput.additionalContext` hands it to the model. `hooks.json`
no longer discards that command's stderr or stdout (it keeps `|| true`, so
the session is never blocked). In the MCP passthrough mode stdout is the
protocol channel, so the same text goes to stderr there.
`tests/test_claude_code_plugin.py`
proves the exit-0-and-names-uv contract with a from-scratch minimal `PATH`
directory that genuinely lacks `uv` — never the real `PATH`.

### After installing `uv`: the 15-minute cached failure (troubleshooting)

If the first session ran without `uv`, the athenaeum MCP server failed to
connect, and Claude Code remembers that failure. A new session started right
after you install `uv` can show the server as failed with `Skipping connection
(recent failure cached retries automatically in 15 min, or edit the plugin
config to retry now)`, and no `remember` or `recall` tools. The cause is
Claude Code's cache, not the plugin. Either wait about 15 minutes and start a
new session, or retry at once by editing the plugin config, as Claude Code's
own message says: run `/plugin`, open athenaeum and save its configuration
(leaving the values as they are is enough), or run `claude plugin configure
athenaeum@athenaeum-claude-plugin`, then start a new session. The launcher's
missing-`uv` message carries the same advice.

In that second session the SessionStart line `still preparing athenaeum
<version> via uv (first run, just started)` is about the background warm-up of
the pinned release, which starts now that `uv` exists. It does not mean the MCP
server is starting; the launcher cannot see Claude Code's connection cache. If
the tools are missing, use the retry above.

## The folder Claude Code is opened in

Every `uv run` goes through one function in `hooks/launcher.sh`, which passes
`--no-project --isolated --directory /` and unsets `VIRTUAL_ENV` and `CONDA_PREFIX`. So a
project's `pyproject.toml`, `uv.toml`, `.python-version` or `.venv` changes
nothing and nothing is written there, while the command itself still starts in
that folder. `--no-config` was not used: it would also drop your own user-level
`uv` settings, such as a company package index, and `UV_*` variables, which
must keep applying (athenaeum#4372). `--isolated` keeps the pinned release from
being replaced: without it, `uv` runs in the environment of your Python 3.13
when that one already has athenaeum at the pinned version.

## What the hooks run, and what happens when one fails

No hook needs athenaeum on `PATH`. Each goes through `hooks/launcher.sh`:

| Event | Launcher mode | What it does |
|---|---|---|
| `SessionStart` | `--ensure-ready` | starts preparing the pinned release |
| `SessionStart` | `--index-hook session-start-recall.sh` | builds the search index, with the pinned release's Python |
| `SessionStart` | `--shell-hook wiki-context-inject.sh` | names wiki pages that match the folder |
| `SessionStart` | `--session-start-hook` | the decision-queue notice |
| `UserPromptSubmit` | `--user-prompt-hook` | adds the wiki pages that match your message |
| `PreCompact` | `--shell-hook pre-compact-save.sh` | reminds Claude to save |

The three that run athenaeum run the pinned release with `uv run --offline`, so
none ever downloads. Until the release has been prepared they add nothing; on a
first install that means the index is built at the next session start. They also
open only a folder that is set up as a store (a `wiki/_schema/`, or a
configuration other than the marker), because opening one writes into it. For a
folder that the server will not set up either, the session-start notice says so
and names the `launcher.sh init --path` command that does, at most once a day for
the same folder.

A hook that fails never blocks the session or the prompt. You see one message
per hook per session (at most hourly if Claude Code sends no session id),
naming a log under
`~/.cache/athenaeum/claude-code-plugin/` (athenaeum#4371).

### Which folders the hooks use

**Knowledge folder.** A folder set in the `knowledgePath` option is used by
every hook, as by the MCP server, and `KNOWLEDGE_ROOT`,
`KNOWLEDGE_WIKI_PATH` and `KNOWLEDGE_RAW_PATH` are then ignored by the hooks.
With the option unset, or left at `~/knowledge`, the hooks use
`KNOWLEDGE_ROOT` and then `~/knowledge`. The server does not read
`KNOWLEDGE_ROOT`, so set the option if you want both on another folder.

Claude Code hands each hook the option as the environment variable
`CLAUDE_PLUGIN_OPTION_KNOWLEDGEPATH`
([plugin reference](https://code.claude.com/docs/en/plugins-reference)), and
the launcher reads it there. The value is never put into a command line.

**Cache folder.** The index, `config.env` and the logs are in
`ATHENAEUM_CACHE_DIR`, or `~/.cache/athenaeum` when it is unset. If you set it,
move any `config.env` you wrote yourself. The old index is left where it is and
is not read; you may delete it.

The index records which knowledge folder it was built from. A prompt is not
answered from an index that records another folder, and the next session start
replaces it. An index built by an earlier version records no folder, so it
still answers prompts until the next session start replaces it. After you
upgrade or change `knowledgePath`, start a new session.

## Setting up the knowledge store

At each server start, and before a compile, the launcher runs `athenaeum init`
if the store was never set up (athenaeum#4373). `init` makes a git repository and commits what is
there, so it runs only when the folder is missing or empty, or holds nothing but
what athenaeum makes before `init`: the marker configuration (also with the empty
`storage: intake_roots: []` that a failed compile adds to it) or
`wiki/_decisions_queue.jsonl`, the lock and journal, and notes under
`raw/<source>/` with athenaeum's own file names. A folder with anything else, or
one that cannot be listed, is left alone; `hooks/launcher.sh init --path
<folder>` sets it up if you want that.

## First run while the dependency build is pending (AC4)

The pinned athenaeum release is resolved through `uv run --with
'athenaeum[mcp]==<pin>'` (the `[mcp]` extra supplies `fastmcp`, which
`athenaeum serve` imports), which can take real time on a cold cache — longer than a
hook's timeout should ever have to wait. `hooks.json`'s `SessionStart` entry
therefore runs `launcher.sh --ensure-ready` first: it checks a ready marker
under `$ATHENAEUM_CACHE_DIR/claude-code-plugin/` (default
`~/.cache/athenaeum/claude-code-plugin/`, same `ATHENAEUM_CACHE_DIR`
resolution every other shipped hook already uses — no new environment
variable was introduced for this). If the marker is missing, it either
reports that another invocation is already preparing (a lock directory is
present) or takes the lock itself, forks the real `uv run` as a detached
background job, and returns immediately either way — the pattern
`examples/claude-code/session-start-recall.sh` already uses for its own
background vector-index rebuild (issue athenaeum#2204), reused here rather
than reinvented. The MCP start itself (`launcher.sh serve ...`) installs the pinned release and
sets up the knowledge store synchronously when it has to, so it never depends on
this warm-up having finished: Claude Code caches a failed first MCP connect
for about 15 minutes, and a first-session race must not turn into a dead
server. The session is told it is still preparing (recall running
in reduced/FTS5-only mode) until a later session finds the marker.
`tests/test_claude_code_plugin.py` drives this by creating the pending lock
directly, with no real `uv` invocation needed to prove the fast return.

### Recovering from an interrupted first run

A first-time dependency build is exactly the long operation a user is most
likely to interrupt — SIGKILL, closing the laptop, a reboot mid-build. If
the `--prepare` worker dies before reaching its own cleanup line, the lock
directory can survive it. Without a liveness check, every future
`--ensure-ready` would read the bare presence of that directory as "still
preparing" forever, with no self-recovery and no reason for an operator to
know a stray cache directory is the cause (PR athenaeum#2575 review).

`--ensure-ready` therefore records the worker's PID and a UTC-epoch start
time inside the lock directory (`pid`, `started-at`) and, on seeing an
existing lock, decides live vs. stale: **live** only if the recorded PID is
readable AND currently running (`kill -0`) AND the recorded start time is
within `STALE_LOCK_TIMEOUT_SECONDS` (`hooks/launcher.sh`, currently 1800s /
30 minutes — picked with headroom over a realistic cold `uv` build on a
slow link, deliberately not tight). Any missing or unreadable liveness
datum reads as **stale**, never as live by default — a worker that died
before writing its own PID file does not get mistaken for one still
running. A stale lock is cleared and the prepare worker relaunched
immediately, and the message says so explicitly ("previous attempt ...
appears to have died ... restarting it"), distinct from the plain "still
preparing" an operator sees while a worker is genuinely in flight.
`tests/test_claude_code_plugin.py::test_ensure_ready_recovers_from_a_dead_prepare_worker`
and `::test_ensure_ready_does_not_reclaim_a_genuinely_live_lock` cover both
directions — recovery, and the regression guard against reclaiming (and
thereby stampeding) a worker that is actually still running.

## `userConfig` and secrets — what we could and could not establish

The manifest declares one `userConfig` field, `knowledgePath` (the
`athenaeum serve --path` equivalent), following the shape of a real shipped
Claude Code plugin manifest available locally for inspection (an Anthropic
first-party plugin's `.claude-plugin/plugin.json`): a dict of
`{type, title, description, default, options?}` entries. That local example
pins down the FORM of `userConfig` but not its security properties, and
this repo has no network access to Claude Code's own documentation to
confirm the latter from the primary source. Specifically:

**`knowledgePath` is wired through `.mcp.json`.** The server entry's args
are `["serve", "--path", "${user_config.knowledgePath}"]`, so a configured
value reaches `athenaeum serve --path`. The launcher reads that `--path`
too: when the store is not set up, the MCP start runs `athenaeum
init --path <dir>` (non-interactive, output sent to stderr) before `serve`,
and an empty or unsubstituted value falls back to `~/knowledge`. The
`${user_config.<key>}` substitution syntax follows Claude Code's plugin
documentation as recalled when this was written; it was not re-verified
against a live Claude Code in this repo's CI. If a Claude Code version does
not substitute it, the launcher sees the literal token and uses the default
path, so the failure mode is the old behaviour, not a dead server. The
default (`~/knowledge`) stays declared in `plugin.json`. Claude Code's
install screen was seen reporting the option as "not set" despite that
default; the launcher does not depend on it.

**The "not yet set" notice at install is expected.** `claude plugin install`
prints `1 userConfig option not yet set`, and `claude plugin configure` lists
`knowledgePath` as `(optional, not set)`. That is Claude Code's own wording and
the plugin cannot change it. The option is optional: leave it unset and the
server uses `~/knowledge`, creating it on first start. Set it only to keep
the knowledge base somewhere else. To make the default visible where Claude
Code does show the option's `title`, the manifest's title is `Knowledge base
path (default ~/knowledge)` and its description opens with `Optional: leave
unset to use ~/knowledge.` Whether the interactive `/plugin` screen shows
either was not checked.

- **Established:** `userConfig` values of `type: "string"`/`"boolean"` are
  the mechanism Claude Code plugins use to collect a user-supplied setting,
  with a `default` and (for enums) `options`. The one real example found
  locally declares several string/boolean settings and uses none of them
  for a credential.
- **Could NOT establish:** whether a `userConfig` value is stored
  encrypted, redacted from logs/telemetry, or otherwise treated as a secret
  by Claude Code itself. No `type: "secret"`/`"password"` variant, and no
  masking behavior, appears anywhere in the one real manifest schema found
  locally, which is at best weak negative evidence, not a confirmed
  "userConfig is not secret-safe" finding — nor a confirmed "it is",
  either.
- **Practical consequence (conservative):** treat `userConfig` as **NOT**
  secret-safe until that is confirmed, and do **not** put a real API key
  (`ANTHROPIC_API_KEY`, `JEV_API_KEY`) into a `userConfig` default or value.
  This plugin does not define a `userConfig` field for either key, on
  purpose — it leaves API-key handling entirely to the credential paths
  `examples/claude-code/README.md` already documents in depth ("Supplying
  an API key"): an inherited environment variable, or the plaintext
  (mode-`600`, not encrypted) `~/.cache/athenaeum/config.env` the
  SessionStart hook reads. Both of those are already documented as
  plaintext-on-disk, not "secret-safe" either — the gap here is narrower
  than it first looks, but `userConfig` specifically is unconfirmed, so it
  gets the more conservative default (don't use it for a key at all) rather
  than being assumed equivalent to a mechanism this repo has already
  described honestly as not encrypted.
- **What would confirm it:** Claude Code's own plugin-authoring
  documentation (unavailable here, no network egress), or a live Claude
  Code session inspecting where a `userConfig` value actually lands on
  disk / in logs after being set once.

## Native auto-memory is left on (opt-in recommendation)

The plugin does not set `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, so Claude Code's
native auto-memory stays on. With the per-turn push installed, turning it off
measured 30 to 70% cheaper per correct answer at the same correctness, but it
also stops new auto-memory files reaching the librarian's `raw/auto-memory/`
intake. How to opt in, what it stops and how to check it:
[`docs/guides/claude-code.md`](../../docs/guides/claude-code.md#8-optional-turn-off-native-auto-memory-beside-the-push).

## Why the hooks are referenced here, not copied

`hooks/hooks.json` hands the launcher
`${CLAUDE_PLUGIN_ROOT}/../claude-code/<script>.sh`, not a second copy under
this directory. A second copy of `session-start-recall.sh` and the others is a
copy that can drift from the one tested and shipped in the wheel. Per-prompt
recall needs no script: the launcher runs the packaged
`athenaeum-claude-hook` directly, which is all `user-prompt-recall.sh` does.

The thin repo is the one place a copy is made, and only as a release-time
vendoring of this repo's scripts (see "Keeping the thin repo in sync"), never
as an independently edited second copy.

## Running the tree's own tests

```bash
python -m pytest tests/test_claude_code_plugin.py -v
```

No network access, login, or real `uv` network call is required — the two
tested launcher paths (`uv` absent, a pending prepare lock already held)
return before touching the filesystem beyond the minimal fixture
`pytest` builds under `tmp_path`, and the inert `uv` stub those tests
construct is never actually executed.
