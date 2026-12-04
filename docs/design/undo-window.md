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
- The behaviour is **the same on every storage backend**: git, a synced folder or a plain
  directory. Every operation that removes or replaces content puts its undo copy in the undo
  area, whatever the medium is. Nothing checks "is this git?" to decide whether to keep an undo
  copy or whether to run at all. A storage adapter may deliver the undo through the medium's own
  mechanism, but only when it is written explicitly to do that; the default is the shared undo
  area.

A delete or a merge older than the window is recovered through the medium: `git log` and
`git checkout` for a git store, the service's version history for a synced folder. A plain
directory has no such history, and after the window the content is gone. That is a property of
the medium the user chose, not something Athenaeum compensates for.

The configuration key is **`librarian.undo_window_days`** (environment override
`ATHENAEUM_UNDO_WINDOW_DAYS`), a positive whole number of days, default **7**. It is the only
window setting; see the generated [configuration
reference](../reference/configuration.md#resolve_undo_window_days).

## The shared undo area

The area is implemented in `athenaeum.storage.undo` (tracked in
[athenaeum#3617](https://github.com/Kromatic-Innovation/athenaeum/issues/3617)).

- **Where.** The `undo/` directory under the cache directory (the machine-local `undo_area`
  kind of `athenaeum.storage.local`), never inside a store. The local face refuses an area
  that resolves inside a store location, so an undo copy is never staged, committed or
  synced with the store.
- **Modes.** Entries are `0600` files in a `0700` directory.
- **Put.** `put_undo` reads the object through the store facade and files an undo copy: the
  bytes, the original reference and path, the file mode and the time. It returns an id.
- **Restore.** `restore_undo` writes an entry back through the store facade and re-applies the
  recorded file mode. The entry stays until it ages out.
- **Purge.** `purge_undo` removes entries older than the window and nothing newer. It is
  idempotent, acts only on entry names inside the area (it takes no path and refuses anything
  else), and runs at the end of every real `athenaeum run`, the nightly run.
- **Every medium alike.** None of these calls asks whether the store is git, a synced folder
  or a plain directory.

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
   to make a delete reversible. Use the shared undo area, on every backend.
2. If a short-lived recovery copy is genuinely needed (for example a store with no history at
   all, or a file that cannot be committed yet), write it to the shared undo area and let the
   shared purge remove it.
3. Do not branch on the medium. Do not refuse work, or skip the undo copy, because the store is
   or is not git. Copy what would be lost into the undo area, then remove it. An undo built on git
   history (blob ids, snapshots in commits) is not a substitute for the undo area unless it lives
   in a storage adapter written for that purpose.
4. Do not add a second window setting. Read the shared one.
5. Before keeping content "in case", ask whether it is an undo copy. If it is, the answer above
   applies. If it is metadata a correct or private result depends on, say so in the design note
   next to it.

## What this does not change

- Erasure, redaction and the screening ledgers keep working as designed. They are metadata.
- A store on git keeps full history through git. The window only bounds Athenaeum's own copies.
- Recovery older than the window is a medium operation, not an Athenaeum command.
