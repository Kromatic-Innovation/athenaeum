# Claude Code entry paths: the claude.ai bridge row (2026-12-10)

The one row the earlier live runs could not reach ([2026-11-14](claude-entry-paths-live-run-2026-11-14.md), [2026-11-17](claude-entry-paths-live-run-2026-11-17.md)): a prompt sent to a local Claude Code session from a claude.ai remote session. Part of athenaeum#2161.

**Result: the bridge row passes.** A prompt sent from the Claude mobile app classified as `prompt_kind: human`, `channel: bridge`, one `typed` segment, `resumed: false`, which is the harness's expected row (`claude-ai-bridge` in `tests/integration/test_claude_entry_paths.py`). The `bridge` channel is outside interactive intake (`channel-not-interactive`), as designed.

**New observation:** with Remote Control on, a prompt typed at the local keyboard is classified `channel: bridge` too. See [Locally typed prompts in a Remote Control session](#locally-typed-prompts-in-a-remote-control-session).

## Setup

- Host: macOS, Claude Code 2.1.337 (as recorded on the witness lines), started with `claude --remote-control <name>`.
- The harness has no bridge driver (the row is skipped by design), so this was run by hand with the harness's own isolation: inherited `CLAUDE_CODE_*` variables scrubbed, the witness ledger enabled into a throwaway directory (`ATHENAEUM_WITNESS_DIR`), a throwaway cache directory, and recall off. The installed `athenaeum-claude-hook` wrote the witness lines. A second `UserPromptSubmit` hook recorded the session-marker variables each prompt arrived with: values for the named markers, names only for every other `CLAUDE_CODE_*` variable.
- Two prompts in one session: first one typed at the local terminal, then one sent from the Claude mobile app to the same session.
- The live ledger and the live configuration were not touched.

## Observations

| | Local keyboard | Mobile app (remote) |
|---|---|---|
| `prompt_kind` | human | human |
| `channel` | bridge | bridge |
| segments | typed | typed |
| `resumed` | false | false |
| `CLAUDE_CODE_BRIDGE_SESSION_ID` | set | set (same value) |
| `CLAUDE_CODE_CHILD_SESSION` | `1` | `1` |
| `CLAUDE_CODE_ENTRYPOINT` | `cli` | `cli` |
| tty present | yes | yes |

Assumptions from athenaeum#2149 this settles:

- **A claude.ai bridge session exposes `CLAUDE_CODE_BRIDGE_SESSION_ID` to the hook.** Confirmed: the variable is set, with a `session_`-prefixed value.
- **A remote prompt is human, typed and not resumed.** Confirmed.
- **`CLAUDE_CODE_CHILD_SESSION` in a top-level session.** It is `1` here, in a session the operator launched directly, so it does not mean "spawned by another Claude session" on this path either. The 2026-11-17 run saw the same in a headless hook.

The mobile app and the claude.ai website reach a local session through the same Remote Control link; only the mobile app was exercised in this run.

## Locally typed prompts in a Remote Control session

`CLAUDE_CODE_BRIDGE_SESSION_ID` is set for the whole process once Remote Control is on, not per prompt. The hook sees the same environment for a prompt typed at the keyboard as for one sent remotely, so it classifies both as `bridge`.

This is a safe miss, not a false positive: a locally typed prompt in such a session is kept out of interactive intake. No remote prompt is counted as interactive. The cost is that interactive work done in a Remote Control session is not witnessed as interactive. Telling the two apart would need a per-prompt signal from the host, which the hook input does not carry today.

## Not done here

- Separating a locally typed prompt from a remote one inside a Remote Control session, tracked in athenaeum#3868. Until then a local human prompt in such a session is labelled `bridge` and excluded from interactive intake.
- Enabling the witness ledger on the live deployment, and the first-nightly `athenaeum receipts attest-readout` (athenaeum#2161's remaining criterion). That waits on the operator's decision about what may rely on the `interactive` channel ([witness-interactive-by-host-platform-2026-12-07](witness-interactive-by-host-platform-2026-12-07.md)).
