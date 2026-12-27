---
description: Compile saved athenaeum notes into wiki pages now
disable-model-invocation: true
---

Compile the saved notes into wiki pages. Run this exact command with the Bash
tool, with `timeout` set to 600000 (10 minutes). The first run may download
athenaeum, and a compile can take several minutes.

```bash
"${CLAUDE_PLUGIN_ROOT}/hooks/launcher.sh" compile --path '${user_config.knowledgePath}'
```

If the command moves to the background, wait for it to finish. Do not start a
second one.

Then tell the user, in plain words, using only what the command printed:

- How many pages were created and updated (the `Done` line). `No raw files to
  process` means there were no new notes. `Nothing compiled` means every waiting
  note is on hold after it failed before; say when they are tried again.
- How many notes are left (`Raw files pending`). Notes that are left stay
  saved. They are tried again on the next compile.
- Anything that went wrong (`ERROR`, `error:`, `WARNING` or `why:` lines).
  `DEGRADED` means some notes were left; the reason is in the brackets.
- The path of the full log.

If the output says Claude is not logged in (`claude CLI is not logged in`),
or that its login or key was refused:
nothing was compiled and nothing was lost. Ask the user to run `claude` in a
terminal, type `/login`, and then run `/athenaeum:compile` again. An
`ANTHROPIC_API_KEY` also works if `athenaeum.yaml` in the knowledge folder has
`llm.provider: api`.

If the exit code is 75, the compile reached its time limit. The finished work is
saved. Offer to run `/athenaeum:compile` again for the rest.

If the output says the folder is not set up as a knowledge store, nothing was
compiled. Show the user the `init` command it printed and let them decide. Do
not run it yourself: it commits the files in that folder.

If the output says `uv` was not found, pass on the install steps it printed.
