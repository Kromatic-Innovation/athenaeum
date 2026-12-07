<!-- SPDX-License-Identifier: Apache-2.0 -->

# Which hosts and platforms report an interactive human prompt (witness ledger), 2026-12-07

Measures athenaeum#3365. **macOS only.** Claude Code CLI typed by an agent and by a person, and the desktop app typed by a person.

## Headline finding

**A prompt typed by an agent through a pseudo-terminal was recorded as `channel: interactive`, `prompt_kind: human` (verified).** That is the classification the rule reserves for an interactive human prompt. A person-typed prompt in the macOS Terminal app recorded the same channel, kind, entry point, attended and terminal values (verified). A person typing in the desktop app was recorded as `unknown`, so on this host the channel accepts an agent driving a terminal and does not recognise a person using the desktop app.

The classifier's signals are:
- `entrypoint=cli`, which the CLI sets itself;
- `attended=1`, which the CLI sets itself;
- `has_tty=true`, which any pty satisfies.

None of them can tell a person at a keyboard from a program driving a pty. In the worst case, an `interactive` line on this host proves only that something typed into a terminal-attached CLI. A feature that relies on a signed interactive human prompt cannot treat this channel as proof of a human.

**Second finding: inherited environment changes the result (verified).** When the CLI was started from a shell that inherited the environment of a Claude Code desktop-app session, the hook saw `CLAUDE_CODE_ENTRYPOINT=claude-desktop`. The inherited `CLAUDE_CODE_ENTRYPOINT` passed through to the hook unchanged, so the same agent-typed prompt was recorded as `channel: unknown`. The CLI did rewrite `AI_AGENT`: the inherited value named an older version with an `_agent` suffix, and the hook saw `claude-code_2-1-337_harness`. So the CLI overrides some inherited variables and not others. Whether the child replaced the inherited `CLAUDE_PID` was not checked directly. `has_tty: true` suggests the probe hit the child's own pty (**unverified**). On this evidence the entry point can reflect an outer launcher rather than the process that took the keystrokes.

**Third finding: a witness line does not mean the model received the prompt (verified).** The athenaeum#3364 runs registered the witness hook beside a hook that blocked the prompt. The blocked prompts were still written as `interactive`/`human` turn lines (ledger seq 2–5 include them), because the hooks run in parallel and the witness hook cannot see the block decision.

## How this was measured

- The interactive `claude` CLI ran under a pseudo-terminal opened with Python `pty.fork()`, so the pty was the controlling terminal. The agent typed each prompt byte by byte and submitted with the key this host binds to submit.
- The witness hook was registered only for that child, through `--settings` with a throwaway file. User settings were excluded with `--setting-sources project,local`. No live settings or config file was edited.
- The hook ran the classifier from `athenaeum-witness` (source checkout of 0.2.0rc1) as `athenaeum-witness hook claude-code --event user-prompt-submit`. This is the same `record_turn` path the bundled athenaeum adapter calls once the ledger is turned on. Because it was not an installed distribution, the line reports `hook_version` as `athenaeum-witness 0+unknown`.
- Hook environment:
  - `ATHENAEUM_WITNESS_DIR` set to a throwaway ledger directory;
  - `XDG_CONFIG_HOME` and `XDG_STATE_HOME` pointed inside the same throwaway work area;
  - `ATHENAEUM_WITNESS_KEY_PROVIDER=none`, so no signing key was created. Channel and kind classification do not depend on signing. Lines are unsigned (`key.strength: none`).
- Before each run the hook also wrote a few environment names and values to a side file, plus whether `CLAUDE_PID` was set and its tty. These were `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_SESSION_ATTENDED`, `CLAUDE_CODE_CHILD_SESSION`, `CLAUDECODE` and `AI_AGENT`. No secrets were included.
- "Cleaned environment" means only `HOME USER LOGNAME SHELL TMPDIR LANG PATH`, plus `TERM=xterm-256color`. Auth kept working through the normal login.

## Rows

| Host | Platform | Host version | Who typed | Env | channel | prompt_kind | host / harness field | entrypoint | attended | has_tty | Interactive human? |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Claude Code CLI in a terminal (pty) | macOS 26.6.2 arm64 | 2.1.337 | agent via pty | cleaned | `interactive` | `human` | `host.app=claude-code`, `host.version=2.1.337` (source `env:AI_AGENT`) | `cli` | `1` | `true` | **yes** (verified) |
| Claude Code CLI in a terminal (pty) | macOS 26.6.2 arm64 | 2.1.337 | agent via pty | inherited from a desktop-app session | `unknown` | `human` | same | `claude-desktop` | `1` | `true` | **no** (verified) |
| Claude Code CLI in a terminal | macOS 26.6.2 arm64 | 2.1.337 | a person | macOS Terminal app, entry point pre-checked unset | `interactive` | `human` | `host.app=claude-code`, `host.version=2.1.337` | `cli` | `1` | `true` | **yes** (verified) |
| Claude Code desktop app (project-level hook) | macOS 26.6.2 arm64 | 2.1.335 | a person | desktop app | `unknown` | `human` | `host.app=claude-code`, `host.version=2.1.335` | `claude-desktop` | `1` | `false` | **no** (verified) |

Cleaned-environment row:
- 9 ledger lines across 4 sessions, all with identical fields.
- `argv_probe: ps` on each process's first turn; `bridge_present: false`; `agent_id: null`.
- `child_session: "1"` on every line, including top-level sessions. This matches the classifier's note that this flag is not usable.
- The hook environment also showed `AI_AGENT=claude-code_2-1-337_harness`.

No combination failed to write a line.

## Not tried

- Linux, for any host.
- Windows, for any host. The terminal probe returns nothing there by design, so `interactive` is unreachable until a Windows probe exists.
- Editor extensions (VS Code, JetBrains), on any platform.
- The Claude Code desktop app on platforms other than macOS.

## How the person-typed rows were taken

The maintainer typed both on 2026-12-07. Neither run edited an existing settings file. The desktop app does run project-level hooks.

### A. Terminal (CLI)

- A new window of the macOS Terminal app was used, not the desktop app's terminal panel or a shell started from a Claude session: those can carry `CLAUDE_CODE_ENTRYPOINT=claude-desktop`.
- Before launch, `CLAUDE_CODE_ENTRYPOINT` was confirmed to be unset.
- From an already trusted folder, `claude` was started with `--settings` pointing at a throwaway file that registered only the witness hook, plus `--setting-sources project,local --strict-mcp-config`.
- One short prompt was typed by hand and submitted, then the session was ended with `/exit`.
- The channel, prompt kind, host, entry point, attended and terminal fields were read from the last ledger line.

### B. Desktop app

The desktop app has no `--settings` flag, so a hook needs a settings file the app loads.

- To avoid touching live settings, a new, otherwise empty folder was prepared whose project settings registered only the witness hook, pointed at the same throwaway ledger.
- That folder was opened as the project in the desktop app's Claude Code view. The app may raise a trust prompt at this point, which the person answers.
- One short prompt was typed, the session was ended, and the last ledger line was read as in A.
- Result: the hook ran and wrote one line (the desktop row above).
