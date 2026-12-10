---
name: resolve-decisions
description: Walk the user through the decisions Athenaeum needs from them, in Claude Code's question UI, up to four per round with the recommended option first. Use when the SessionStart line says "N decisions need you", when the user says "resolve decisions" / "go through my decisions" / "what does athenaeum need from me", or when they want to clear the decision queue.
---

# resolve-decisions

Answer the items in Athenaeum's decision queue from inside Claude Code. The
queue holds everything the librarian could not settle without a human: a
contradiction between two sources, a merge proposal, a confirmation an agent
raised. The user is the final authority: **never submit an answer the user did
not pick.** Do not choose for them, even when an item has a recommendation.

This skill replaces the old `resolve-questions` skill, which walked a
`_pending_questions.md` file. It reads the queue through the digest and
item surfaces below and never opens a queue file directly.

## Surface

- `athenaeum decisions digest --json` (MCP: `queue_digest`): the poll. Returns
  `headline` and `actionable_now`, the few items worth answering now. Each
  entry carries `id`, `type`, `summary`, `age_days`, `reversibility`,
  `priority`, `framed`. It does **not** carry the presentation or fingerprint.
- `athenaeum decisions list --json` (MCP: `list_pending_decisions`): the full
  items. Each one carries `id`, `type`, `summary`, `presentation`, `fingerprint`
  and `response_schema`. Match them to the digest by `id`.
- `athenaeum decisions answer` (CLI): records an answer for any item type,
  validated against that item's `response_schema`. The MCP tools
  `resolve_question` and `resolve_merge` take the same answer-record fields
  but only cover their own type, so this skill uses the CLI.

Add `--path <knowledge root>` to each command only if the knowledge root is not
the default.

## Flow

1. Run `athenaeum decisions digest --json`. If `actionable_now` is empty, tell
   the user "no decisions need you" and stop.

2. Run `athenaeum decisions list --json` once and keep the items whose `id` is
   in `actionable_now`. Order is the digest's order.

3. Take the next up-to-4 items. Ask them in **one** AskUserQuestion call, one
   question per item (the tool accepts at most 4 questions per call). For each
   item, from its `presentation`:

   - `question`: `presentation.context`, then `presentation.job` on its own
     line. Keep it to what the user needs to decide; do not paste page bodies.
   - `header`: a short tag, e.g. the item `type`.
   - `options`: one per `presentation.options` entry, `label` from the option's
     `label`, `description` from its `pros` and `cons` ("Pros: ... Cons: ...").
     **Put the option equal to `presentation.recommendation.value` first** and
     end its label with " (Recommended)"; the `recommendation.rationale` goes
     in its description. With no recommendation, keep the given order and mark
     none. Never mark an option recommended that the item did not recommend.
   - The tool takes 2 to 4 options. With more than 4, offer the recommended one
     plus the first three others; the user can type any other value through the
     tool's free-text "Other" entry. With fewer than 2 options, or none (a
     free-text item), ask the user for the answer in plain chat instead of
     using the question UI, and use what they type as the verdict.
   - `multiSelect`: false.

4. For each answered question, submit it. The verdict is the chosen option's
   `value` (not its label), or the user's own text for "Other" or a free-text
   item:

   ```bash
   athenaeum decisions answer \
     --id <id> --type <type> \
     --answer '{"verdict": "<value>"}' \
     --shown-fingerprint <fingerprint> \
     --channel-host claude-code --channel-surface question-ui
   ```

   - Pass the item's `fingerprint` exactly as `decisions list --json` returned
     it, so the answer records what the user was shown. An answer for an item
     whose state changed since is refused as `stale`; report that and re-run
     step 2 for it instead of retrying the same answer.
   - Build the `--answer` JSON with a real JSON encoder or careful quoting:
     verdict text is free-form.
   - If the chosen verdict is `rename` (some item types), ask the user for the
     new name and add `"name": "<name>"` to the JSON. If the user wants to leave
     a note, add `"note": "<text>"`.
   - **Answerer.** The skill does not pass `--answerer-id` or `--answerer-kind`.
     Athenaeum defines no convention for naming a human answerer, so the record
     keeps its default (unattributed) rather than this skill inventing an
     identity.

5. After each submit, read the result. Exit 0 with `applied:` means the answer
   took effect; `refused by the applier` or a non-zero exit means it did not, so
   say so plainly and keep the item for the user to revisit. A `Run
   athenaeum ingest-answers` hint means it was recorded and applies on the next
   run.

6. Offer another round if `actionable_now` had more than the items asked so far.
   Re-run step 1 to pick up the new state. If the user wants to stop, stop. A
   user who dismisses the question UI or skips an item has answered nothing:
   leave that item in the queue.

## Terminal fallback

Outside Claude Code the same loop is `athenaeum decisions review`, an
interactive terminal command that records channel `{host: cli, surface: tty}`.
