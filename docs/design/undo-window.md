<!-- SPDX-License-Identifier: Apache-2.0 -->

# Undo window — the storage medium keeps the backup

**Status:** POLICY. Decided 2026-11-30. The implementation is tracked in
[athenaeum#3582](https://github.com/Kromatic-Innovation/athenaeum/issues/3582), under the storage
epic [athenaeum#3221](https://github.com/Kromatic-Innovation/athenaeum/issues/3221) and its
follow-ups [athenaeum#3554](https://github.com/Kromatic-Innovation/athenaeum/issues/3554). This
page is the canonical statement of the rule; other documents link here rather than restating it.

## The rule

> **Backup and long-term undo are the storage medium's job.**

If the store is a git repository, git history is the backup. If it is a Dropbox or Google Drive
folder, that service keeps its own version history. Athenaeum does not build a second, long-term
backup or archive of its own on top of that. A copy that exists only so that a delete or a merge
can be reversed next year is a duplicate of work the medium already does, and it has a cost: it
keeps content the user thought was gone.

Athenaeum keeps one thing instead: a **short rolling undo**.

- It is a **local undo area**, kept outside the store and **never committed** to the store's
  history.
- It is **purged automatically** once an entry is older than the window.
- The window is **configurable**, with a default of **7 days**.
- There is **one window for the whole product**. Every Athenaeum undo area reads the same single
  configuration setting. No feature gets its own window.

A delete or a merge older than the window is recovered through the medium: `git log` and
`git checkout` for a git store, the service's version history for a synced folder.

The configuration key is introduced by the implementation work in
[athenaeum#3582](https://github.com/Kromatic-Innovation/athenaeum/issues/3582). It does not exist
yet, and this page names it once it does.

## What counts as an undo copy

The test is what the retained thing is for.

| | Example | Under the rule? |
|---|---|---|
| **Undo copy** | The bytes of a raw file kept after it is retired, a dropped file moved aside, the pre-image of a merged page, kept "in case" someone wants it back | **Yes.** It goes in the undo area and ages out with the window. It is not committed and it does not live in the tree forever. |
| **Correctness or privacy metadata** | An erasure tombstone or keyed hash that stops erased content being ingested again, a ledger row recording that something was screened, dropped or swept, a `folded_into` redirect stub, a decision record (who decided what, and why) | **No.** The product behaves wrongly or leaks without it, so it is not a copy of content. It is out of scope of the window and is not purged by it. |

Two cases that look alike:

- A tombstone that holds only an identifier, a keyed hash or a redirect is metadata. A
  "tombstone" that still carries the removed page's body is a retained copy of content, and it
  falls under the rule.
- A ledger row that says *that* something happened and *why* is metadata. The same row used as
  the only place a lost file's text survives is acting as an undo copy and is treated as one.
- A decision log (resolved merge proposals, answered questions) is metadata, but only the decision
  is. A proposed draft body copied into the log is a retained copy of content and is not kept
  there.

Merging pages follows the same line: the `folded_into` redirect stays in the tree, and the
folded page's body goes to the undo area, so a merge can be undone in-product within the window
and through the medium after it.

## What this means for new work

1. Do not add an archive directory, a `.bak` file, a trash folder or an in-tree copy that exists
   to make a delete reversible. If the store has history, rely on it.
2. If a short-lived recovery copy is genuinely needed (for example a store with no history at
   all, or a file that cannot be committed yet), write it to the shared undo area and let the
   shared purge remove it.
3. Do not refuse work just because the store has no history (a synced folder rather than git).
   Copy what would be lost into the undo area, then remove it. Recovery after the window is the
   medium's own version history.
4. Do not add a second window setting. Read the shared one.
5. Before keeping content "in case", ask whether it is an undo copy. If it is, the answer above
   applies. If it is metadata a correct or private result depends on, say so in the design note
   next to it.

## What this does not change

- Erasure, redaction and the screening ledgers keep working as designed. They are metadata.
- A store on git keeps full history through git. The window only bounds Athenaeum's own copies.
- Recovery older than the window is a medium operation, not an Athenaeum command.
