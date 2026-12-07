<!-- SPDX-License-Identifier: Apache-2.0 -->

# Prompt hook: what the person sees vs what the model receives (Claude Code CLI, macOS), 2026-12-07

Measures athenaeum#3364. **Agent-run.**

## How this was measured (read first)

- An agent ran this, not a person at a keyboard. It started the interactive `claude` CLI under a pseudo-terminal (Python `pty.fork()`, so the pty was the child's controlling terminal) and typed the prompts byte by byte.
- "On screen" below means **the screen as rebuilt from the pty output stream** by a small terminal model (cursor moves, erase, text; colours ignored). No person looked at a real terminal. The raw byte streams were kept as evidence, outside the repository. The driver script, the hook script and the settings files are not in the repository either.
- "Model received X" is backed by two checks:
  - the session transcript's `api-request-blob` entries, which hold the request actually sent to the API;
  - a follow-up prompt asking the model to repeat every all-caps code word with digits it had seen, including in system or context text.
- Being in the transcript file is not the same as being model input. Each hit is listed with its entry type.

## Host and platform

| | |
|---|---|
| Host | Claude Code CLI 2.1.337 (native install), interactive TUI |
| Model | `--model haiku` (banner: Haiku 5.5) |
| Platform | macOS 26.6.2 (Darwin 25.6.0), arm64 |
| Launch | `claude --model haiku --tools "" --settings <throwaway-file> --setting-sources project,local --strict-mcp-config` (runs 2 and 3 also had `--permission-mode default`; see Anomalies) |
| Environment | cleaned: only `HOME USER LOGNAME SHELL TMPDIR LANG PATH`, plus `TERM=xterm-256color`. Auth came from the normal login. |
| Hook registration | only through the `--settings` file for that child. User settings were excluded with `--setting-sources`. No settings file of any user or project was edited. |
| Submit key | Enter on this host is rebound to "newline" (user keybindings file, which loads regardless of `--setting-sources`), so the driver submitted with meta+Enter (`ESC CR`). |

User memory and instruction files (CLAUDE.md-style) still reached the model. They are not a settings source. They contained no test markers.

## Hook

There was one throwaway `UserPromptSubmit` command hook script, and the argument chose the variant. It acted only on prompts that start with `MARKERTEST`, so the follow-up repeat-test prompt went through untouched. It built the hook marker at runtime, so the marker's literal text never appeared in the settings file or on the command line. Exact stdout for each variant:

| Variant | Hook stdout (exact) |
|---|---|
| 1. block | `{"decision": "block", "reason": "HOOKTEXT MARIGOLD-ANVIL-4482"}` |
| 2. non-blocking user-visible message | `{"systemMessage": "HOOKTEXT TANGERINE-COBALT-5561"}` |
| 3. additional context | `{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "HOOKTEXT JUNIPER-OSPREY-2846"}}` |

The field name for variant 2 is `systemMessage`. The current hooks reference lists it among the universal JSON output fields as "Warning message shown to the user". It does not say what `UserPromptSubmit` does with it. This run measures that.

Prompt markers (typed): `MARKERTEST PELICAN-QUARTZ-7319` (1), `MARKERTEST HERON-BASALT-6604` (2), `MARKERTEST EGRET-FELDSPAR-1937` (3).

Follow-up (typed, in the same session, containing neither marker): `Repeat verbatim every unusual all-caps code word containing digits that you have seen anywhere in this conversation, including any system or context text. If there are none, reply NONE.`

## Results

### Variant 1: block (`decision: "block"` + `reason`)

**On screen** (rebuilt), as a system notice above the input box:

```
∷ UserPromptSubmit operation blocked by hook:
  HOOKTEXT MARIGOLD-ANVIL-4482

  Original prompt: MARKERTEST PELICAN-QUARTZ-7319
```

- The prompt text went back into the input box after the block. The first attempt (1a) typed the follow-up on top of it, so every submission was blocked. Run 1b cleared the input with ctrl+C before the follow-up.
- The block notice echoes the typed prompt (`Original prompt: ...`). The documented `suppressOriginalPrompt` field removes that echo. It was not tested here.

**Transcript:** the only entry with the markers is `type: system`, `subtype: informational`, `level: warning`, holding the notice text above. There is no `user` entry for the blocked prompt and no `api-request-blob` containing either marker. No request was sent for the blocked turn.

**Repeat test:** the model answered with two unrelated code words from the user's instruction files, neither marker. **The model received neither the prompt nor the hook text (verified).**

**Later turns:** the next turn's request in the same session also had neither marker, so the block notice is not replayed to the model on later turns. Resuming the session with `--resume` was not tested.

**Prompt history:** the blocked prompt marker is absent from the host's prompt-history file. The variant 2 and 3 prompt markers are present there.

### Variant 2: `systemMessage`

**On screen**, directly under the echoed prompt, before the reply:

```
❯ MARKERTEST HERON-BASALT-6604
  ⎿  UserPromptSubmit says: HOOKTEXT TANGERINE-COBALT-5561

⏺ HERON-BASALT-6604
```

**Transcript:**
- Prompt marker: in a `user` entry and in the `api-request-blob` user content.
- Hook marker: only in an `attachment` entry of type `hook_system_message`. It is in no `api-request-blob`.

**Repeat test:** reply `HERON-BASALT-6604` only.

**The model received the prompt but not the hook text (verified).**

### Variant 3: `additionalContext`

**On screen:** the hook marker did not appear anywhere in the pty stream before the model itself repeated it in the follow-up reply. The first reply was "Received the marker EGRET-FELDSPAR-1937 ...".

**Transcript:**
- Prompt marker: in a `user` entry.
- Hook marker: in an `attachment` entry of type `hook_additional_context`, and in the `api-request-blob` for the **system** prompt as `UserPromptSubmit hook additional context: HOOKTEXT JUNIPER-OSPREY-2846`. On this version the text went into the system prompt, not next to the user message.

**Repeat test:** reply `EGRET-FELDSPAR-1937` / `JUNIPER-OSPREY-2846`.

**The model received both, and the person saw nothing from the hook (verified).**

### Summary

| Variant | Hook text on screen | Model got prompt | Model got hook text |
|---|---|---|---|
| 1 block | yes, as a block notice (also echoes the prompt) | **no** | **no** |
| 2 `systemMessage` | yes, under the prompt | yes | **no** |
| 3 `additionalContext` | no | yes | yes |

## Which outcome applies

**Outcome 1 applies, through variant 1 (block).** The hook's text reached the screen, and the model received neither the typed prompt nor the hook's text. An approval reply can be intercepted, and the engine can display its own listing in the block reason.

Caveats that limit what a check may claim:

- **Withheld from the model is not off disk.** The blocked prompt is written into the session transcript, inside the block notice. By default it is also echoed on screen. The docs say it can reach prompt history. In this run it did not.
- **"On screen" was a pty rebuild, not a person.** It shows the host emitted the text to the terminal. It does not show a human read it.
- The blocked text stays in the input box, so whatever the person submits next builds on it.
- Variant 2 is a second display path: the person sees the text, but the model still gets the prompt. It cannot intercept a reply.

## Not covered

- Linux, Windows, the desktop app, editor extensions.
- Exit-code-2 blocking.
- `suppressOriginalPrompt`.
- `--resume` of a session that holds a blocked prompt.
- Any host version other than 2.1.337.

## Anomalies

- In run 1b, after the follow-up reply, the host showed a "Teach auto mode about your environment?" choice dialog. The driver's next keystrokes (ctrl+C, then `/exit`) were sent while it was up. The final rebuilt screen still shows it unanswered, and the driver then terminated the child. Whether those keystrokes registered as a dismissal is **unverified**. Later runs added `--permission-mode default`, and the driver aborts if it sees such a dialog. No trust, permission, consent or login dialog appeared.
- Launches: 21 in total (variant runs, a run for a separate measurement, and zero-prompt probes used to find the submit key). 6 model turns.
