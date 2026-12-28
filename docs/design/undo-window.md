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
- **What was removed.** `removed_paths` lists the paths removed since a time. The entry of
  an object that a storage write replaced says `replaced`, and a path whose newest entry
  says so is left out. The answer pass
  uses it to tell a file that was compiled from one that went missing (athenaeum#4412).
- **Restore.** `restore_undo` writes an entry back through the store facade and re-applies the
  recorded file mode. The entry stays until it ages out.
- **Purge.** `purge_undo` removes entries older than the window and nothing newer. It is
  idempotent, acts only on entry names inside the area (it takes no path and refuses anything
  else), and runs at the end of every real `athenaeum run`, the nightly run.
- **Every medium alike.** None of these calls asks whether the store is git, a synced folder
  or a plain directory.

## The storage layer files the copy

Since [athenaeum#3790](https://github.com/Kromatic-Innovation/athenaeum/issues/3790) the
storage module takes the undo copy itself. Callers do not opt in, and no write call takes a
flag that turns the copy off.

- **Where it happens.** Every write path of the storage module that replaces or removes an
  object files its current bytes before the backend acts: `StorageFacade.put` over an existing
  object and `StorageFacade.delete`; a directory view's `put` over an existing file, its
  `delete` and its overwriting `move` (so `write_file`, `remove_file` and
  `dir_view(...).pages.put` are covered); and each step of a transaction commit that swaps or
  deletes an object. A create files nothing. `StorageFacade.move` never overwrites (it
  refuses an existing destination), so it files nothing either.
- **Fail closed.** A copy that cannot be filed raises `UndoCopyError` before the backend is
  called. The write does not happen and the object stays byte for byte as it was.
- **One copy per logical operation.** A transaction files one copy of each object it replaces,
  with its bytes from before the commit. A caller with a retry or rollback loop wraps it in
  `undo_operation()`; inside it, the first replace of an object files its copy and later ones
  file nothing. A copy filed explicitly with `put_undo` inside the block is the operation's
  copy.
- **The id.** `undo_filed()` is the scoped accessor for the ids the storage layer filed inside
  a block (`for_ref`, `for_path`), for a caller that records the id. `find_undo` finds a copy
  by the object's reference afterwards.
- **Which cache.** The copy goes to the undo area under the cache directory of the store that
  owns the object.

### Exemptions are declared in the registry

Whether an object is copied is decided by what it is, in one place:
`athenaeum.storage.registry.undo_treatment(namespace, name)`, which returns `copy` or
`exempt`. Each store namespace has an entry in `UNDO_BY_NAMESPACE`, and the names exempt in
any namespace are in `UNDO_EXEMPT_NAMES`, each with its reason. Every artifact registry row
carries the derived `undo_treatment`, and a test fails if a namespace or a row has none.

| Object | Treatment | Why |
|---|---|---|
| pages, raw intake, queues, quarantine, store configuration | `copy` | Content or operator input that nothing can recompute. |
| ledgers and any `.jsonl` row file | `exempt` | A run record: each row is history in its own right. |
| run state, and underscore-named machine files (manifests, state, keys) | `exempt` | Rebuilt by the run that writes them. Underscore-named Markdown and YAML files are queues and settings people edit, and are copied. |
| vault records (`sensitivity/<class>/<id>.md`) | `exempt` | A private value. The undo area is outside every vault, so a copy there would keep the value outside its vault and past an erasure. |
| transaction vault versions (`records/<page type>/<uid>/<hash>`) | `exempt` | Create-only and content addressed: never replaced. |

The undo area itself, the transaction journal and the git backend's crash stash are
machine-local kinds, not store content, and never pass through these write paths.

### A store with no history

On `storage.history: none` the nightly run takes no pre-run snapshot. Every page and raw file
the run replaces or removes (tier-0 and tier-3 page updates included) is copied to the undo
area first and is restorable with `restore_undo` within the window; the run's start-up log
line says so. Past the window, a plain directory has nothing to recover from.

### Erasure

An erasure must not leave the erased bytes in the undo area. `StorageFacade.erase` and
`athenaeum.storage.erase_file` (the erasure counterpart of `remove_file`, used by
`erasure.erase_pages_and_commit`) take no copy, and remove every copy an earlier replace or
delete of the same object filed in the store's undo area. An entry is matched by its
reference or by its file path, so a copy filed by path alone is removed too, and by the `uid`
in the page's frontmatter, so a copy filed before the page was renamed is removed as well. Only
copies of pages are matched by `uid`: a raw note that carries the same one keeps its copy. If
another page shares the `uid`, its copies go too, because they may be from before a rename,
and the log names that page. A page without a `uid` has no such link to its earlier names. If an entry in the area cannot be
read, the purge raises `UndoError` instead of reporting that no copy is left.

Both `erase_file` and `redact_file` require the `erase` authorization on the file's location
before they change anything, as `StorageFacade.forget_undo` does: removing a file's undo
history is as destructive as erasing it, so a caller allowed only to write or delete cannot
use them to opt out of the copy. The copies matched by `uid` go wherever the page was when
they were filed, also at another location of the store: they hold the same page, and leaving
one behind would undo the erasure.

One gap remains. A few explicit callers (listed under "Explicit copies that remain" below)
accept a `cache_dir` argument and file their copy in that directory's undo area. An erasure
purges the store's own undo area only, so a copy filed under a different cache directory is
not reached. When those callers are given no `cache_dir`, as in normal operation, their
copies land in the same default area and are purged.

A redaction is treated the same way. `athenaeum.storage.redact_file` replaces a file with its
redacted bytes, takes no copy of the bytes it replaces, and removes every earlier copy of the
file, since those hold the redacted values too. `decisions scrub-pii` and the `migrate-pii`
apply use it for the origin page, the excluded record and, for an email-shaped name, the
inbound link rewrites whose old slug is the address; a renamed origin's old page is removed
with `erase_file`.
Status rewrites such as `tombstone_repair` redact nothing and keep their copies.

### Explicit copies that remain

A few callers still file their own copy with `put_undo` / `put_undo_for_path`, inside
`undo_operation()` so the storage layer does not file a second one. Each is listed, with its
reason, in `EXPLICIT_UNDO_CALLERS` in `tests/storage/test_undo_by_storage.py`, and a test
fails on any other `put_undo*` call outside `athenaeum/storage/`. The reasons are: the caller
records the id before the write that needs it (the fold stub, the recompile ledger, the
record of what a `coordinate` answer wrote); it copies
a whole batch before the first removal so one failed copy removes nothing; a git-history store
removes the file with `git rm`, which no storage write path sees; or it names its own undo
area (a caller-chosen cache directory) where the storage layer would use the owning store's.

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
