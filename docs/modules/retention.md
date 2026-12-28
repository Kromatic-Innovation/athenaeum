# Retention and decay

**Reference page.** For the fuller design context, see
[shape rules](../design/shape-rules.md) and
[security posture](../design/security-posture.md).

## What it does

Retention is three separate, independently-configured mechanisms that decide
how long a piece of memory stays live, where it lives, and what happens to it
once it stops being current:

- **Decay sweep** (`athenaeum decay-sweep`, `athenaeum.decay_sweep`) —
  deterministic, zero-LLM-call removal of expired `bucket: daily` wiki pages.
  A page joins the kill-list only when it carries `bucket: daily` AND its
  `valid_until` has passed; a daily-bucket page with no `valid_until` (or one
  not yet passed) is retained. Every page is copied into the shared undo area
  before it is removed, on every storage medium, and the sweep removes nothing if a
  copy can't be written. On a git store the removal is also a two-commit `git rm` (a
  provenance snapshot, then the removal). Recovery is within the undo window
  (`librarian.undo_window_days`), or through the storage medium after it.
- **Ephemeral-intake classification** (`athenaeum.ephemeral.classify_ephemeral`)
  — identifies operational/throwaway auto-memory content (an explicit
  `ephemeral: true` flag, a scope matching a configured
  ephemeral-scope glob, or a multi-signal operational-marker match) at
  intake time, before it is ever compiled into a `wiki/auto-*.md` page.
- **The `preserve` disposition** (`athenaeum.rules`, part of the shape-rules
  engine) — the log-retention mechanism for source documents that should
  never be compiled into wiki prose at all. The operator framing that drove
  it: *"These logs are like a daily diary. We don't need the blow-by-blow
  into the wiki. We need to retain the log as an artifact and point any facts
  that we do ingest to that log as the source."* `preserve` **moves** a
  matching raw file out of `raw/` into an operator-configured preserved area
  and, optionally, compiles one fact from it whose `source` points back at
  the moved artifact as provenance. The file is not merely skipped by
  discovery — moving it makes it *not discoverable*, since
  `intake.discover_raw_files` only ever walks `raw/`.
- **Move-then-retire** (`athenaeum run`'s librarian pipeline,
  `athenaeum.retire`) — the *other direction* from the three above: once a
  raw `auto-memory` file's fact has been compiled into a `wiki/auto-*.md`
  page with no contradiction detected, this pass moves the fact permanently
  (a verified footnote + a `retired: true` marker on the wiki page) and
  `git rm`s the now-redundant raw copy so it stops re-entering every future
  nightly loop. See [librarian](librarian.md) and `src/athenaeum/retire.py`'s
  module docstring for the full move-vs-hold contract; this page covers only
  the **live-session guard** in front of it below.

Retention-pack classification (`athenaeum.erasure`) sits above all three as an
optional authority: when a page's frontmatter carries both `memory_class` and
`data_class`, the active retention pack can override the decay sweep's
`bucket: daily` handling and route a page off-corpus instead of archiving it
in git. No shipped write path stamps `data_class` today, so this gate is
dormant on any corpus produced by shipped code — see "What it refuses" below.

### Retired: memory tiers (`athenaeum.memory_tiers`)

A fourth mechanism used to sit here — a **retrieval-cost tier** vocabulary
(`hot` / `warm` / `cold` / `refused`) stamped on every compiled page, plus an
automatic `hot`<->`warm` sweep gated by `librarian.memory_tier_sweep_enabled`.
Both are now retired. The short version of why: one four-valued word spanned
three unrelated mechanisms, and only one of them was a preference.

| Old tier value | What actually enforced it | Where it lives now |
|---|---|---|
| `hot` / `warm` | a push-preference gate | **Gone.** The gate was removed; selection is relevance alone (`athenaeum.context._apply_budget` and the per-turn recall hook). |
| `cold` | **storage-surface policy** — `storage.is_embedded(entity_class, config)`, class+config, never per-page | Unchanged. A class mapped to a non-embedded surface produces no index row at all. |
| `refused` | **the never-ingest gate** — `athenaeum.never_ingest`, upstream of storage entirely | Unchanged. Refused content is never written, so there is nothing downstream to exclude. |

Both boundaries are preserved; only their naming changed. Neither ever needed
the tier value to do its work — `memory_tiers.is_refused` was documented as
"a thin, read-only bridge," and an excluded storage surface is fail-closed by
path.

**The sweep is retired outright**, not left inert: the librarian phase, its
`librarian.memory_tier_sweep_enabled` and `memory_tiers.demote_after_days`
config keys, and the `_tier_sweep_records.jsonl` ledger are all gone.
Measured before removal: that ledger had never been created, so promote-on-use
had never run and no page had ever moved tier automatically.

#### The frontmatter key: what happened to `memory_tier:` on disk

**Nothing. That is the migration, and it is deliberate.** Pages that carry a
`memory_tier:` frontmatter scalar keep it; no page was rewritten. The key is
**orphaned** — no code reads it, no code writes it, and no schema validates
frontmatter against a closed key set, so it produces no warnings.

Chosen over deleting the key because it is the only fully reversible option.
Reverting this change is `git revert` plus one index rebuild: no page content
has to be reconstructed, because none was destroyed. Rewriting the key out of
a ~25k-page corpus would not have been reversible in the same sense, and the
corpus is not in this repository.

## What it reads

- **Decay sweep** reads `bucket:`/`valid_until` frontmatter on every
  non-underscore `wiki/*.md` page (shallow scan), plus, when a page also
  carries `data_class`, the active retention pack
  (`erasure.retention_pack` / `erasure.retention_packs.<name>`).
- **Ephemeral-intake classification** reads an auto-memory page's
  frontmatter and body, plus `librarian.ephemeral_scopes` and
  `librarian.operational_markers` (both default `[]` — off until an operator
  opts in).
- **The `preserve` disposition** reads `librarian.preserved_log_dir` and
  `librarian.preserved_log_adapter` (see "Config keys" below), plus whatever
  shape rule matched the raw file and its optional `correction:` block.
- **Move-then-retire's live-session guard** reads `librarian.live_session_guard`
  / `librarian.live_session_guard_quiet_window_seconds`, each candidate raw
  file's mtime and `originSessionId` frontmatter (falling back to the
  session-recovery join over its scope's transcripts when absent), the
  scope's session-end marker (`<cache_dir>/live-session-markers/<scope>.json`),
  and `<projects_root>/<scope>/*.jsonl` transcript mtimes.

### Config keys: `preserved_log_dir` and `preserved_log_adapter`

```yaml
librarian:
  preserved_log_dir: logs
  # or, to route outside the knowledge git repo entirely:
  preserved_log_adapter: mural-archive
```

- **`preserved_log_dir`** names a folder *under the knowledge root* —
  relative, versioned by the same git repo as everything else. An absolute
  value, or one that escapes the root via `..`, is rejected with a warning
  and treated as unset.
- **`preserved_log_adapter`** names a registered `storage.adapters.<name>`
  (`athenaeum.storage`) whose `surface_root` may be absolute, so a preserved
  log can land on a different filesystem or mount than the knowledge repo.

**Both keys are fully wired.** `athenaeum.intake_settings.resolve_preserved_log_dir`
and `resolve_preserved_log_adapter` are consumed by two real call sites:
`athenaeum.rules`'s `preserve` disposition handler (`src/athenaeum/rules.py`
around line 2312, which calls both resolvers directly and branches on their
results — adapter wins if both are set, an unknown adapter name raises
`StorageConfigError`, neither set falls through to the reasoning tiers with
the raw file untouched) and `athenaeum.tiers`'s `log_demote` oversize-page
disposition (`src/athenaeum/tiers.py` around line 4571, which calls
`resolve_preserved_log_dir` and falls back to `review` when it resolves to
`None`). Neither key is config-only or dark: both have a real consumer that
reads the value and acts on it.

### The `log_demote` disposition's retired-name guard, and undoing one

`log_demote` does not leave a stub or hub behind in `wiki/` — the page is
moved to `<preserved_log_dir>/oversize-wiki-pages/<original filename>` in
full, and nothing with that name remains in the wiki index. To keep that
name from being silently re-minted the next time a raw file mentions it,
the move also writes a small record — the demoted page's `uid`, `name`,
`aliases`, the destination path, and the date — to a sidecar file at
`<wiki_root>/_retired_names.yaml`. Its leading underscore keeps it out of
the normal page-matching walk, so it can only ever be consulted by the
create-path check described next, never re-entered as an ordinary page.

**What happens to a later mention.** When intake next classifies a name (or
one of its aliases) that resolves to an entry in `_retired_names.yaml`, the
create is refused rather than diverted or silently allowed — no new page is
minted under that name. The observation is not dropped: it is escalated to
`wiki/_pending_questions.md`, with the demoted page's preserved-log location
named in the description, so an operator can still find the original
content and decide by hand whether it belongs somewhere. This refusal is
scoped to the exact identity that was demoted (by `uid`, keyed off its name
and aliases) — an unrelated name is never affected by another name's
retirement record.

**Undoing a demotion.** If a page was demoted in error (or an operator
decides a persona/session-log page should become a real entity again after
all), remove that page's entry from `<wiki_root>/_retired_names.yaml` — or
delete the whole file if every entry in it should be reinstated — and
commit the change. With no matching record left, the create-path check has
nothing to refuse, and the name mints normally on its next mention. The
demoted content itself is untouched by this: it is still sitting wherever
`log_demote` moved it (`<preserved_log_dir>/oversize-wiki-pages/...`, per
the record's own `demoted_to` field, or the vault path an adapter reported),
and copying it back into `wiki/` is a manual, separate step — removing the
retired-name record only re-opens the name for a *new* page, it does not
restore the old one automatically.

### Move-then-retire's live-session guard

The move-then-retire pass deletes raw intake — recoverable within the undo window
(`librarian.undo_window_days`), or through your storage medium after it, but a delete
all the same. Retiring a memory file while the Claude Code
session that owns it is still open races that session: an agent could still
be amending, correcting, or contradicting the very fact this pass is about
to move into the wiki and `git rm` from `raw/`. The guard closes that race by
holding a file until its OWNING session is provably closed — and a scope can
hold more than one live session at once (two agents, two terminals, one
project), so "the scope looks quiet" is never treated as "this file's owner
is closed" on its own.

**Signal order** (`athenaeum.live_session_guard`), first hit wins:

1. **Session-end marker, matched to the file's owning session.**
   `athenaeum session-end` (`athenaeum.librarian.session_end`) stamps a
   small marker naming its own session id, for that session's scope, on
   every non-dry-run invocation. The marker releases a candidate file's hold
   only when its session id matches the file's OWNING session (its
   `originSessionId` frontmatter, or — failing that — the same session-
   recovery join `athenaeum.intake.discover_auto_memory_files` already uses)
   AND the marker is newer than the file's mtime. A marker recorded for one
   session ending is never read as license to retire a file a DIFFERENT,
   still-live session owns.
2. **Quiet window, over every transcript in the scope.** Consulted whenever
   the marker rung does not release the hold — no marker, a marker for a
   different session, a marker older than the file, or the file's owning
   session could not be determined at all. The guard checks
   `<projects_root>/<scope>/*.jsonl` (the same scope-directory join key
   `athenaeum.transcript_verify` and `athenaeum.session_recovery` already
   use) for ANY transcript in the scope modified within the configurable
   quiet window, regardless of which session it belongs to. Nothing modified
   within the window across the whole scope — including no transcripts at
   all — releases the hold.

An unresolved owner never short-circuits to a bare release: it simply means
rung 1 has nothing to match against, so rung 2 decides — the conservative
default this pass uses everywhere else ("if in doubt, keep it").

A held file is **never** silently skipped: the librarian's run summary
carries the COUNT (`retire ... held_live_session=N ...`), and the file is
named — with its hold reason — in `RetireReport.dispositions` (and the
`--dry-run` report, which surfaces those same dispositions).

**Config keys**, under the existing `librarian:` section:

```yaml
librarian:
  live_session_guard: true                       # default: on
  live_session_guard_quiet_window_seconds: 1800   # default: 30 minutes
```

- **`live_session_guard`** — set to `false` to disable the guard entirely
  (retire behaves exactly as it did before this guard existed). The
  `athenaeum run --no-live-session-guard` CLI flag overrides this to off at
  the call site regardless of yaml.
- **`live_session_guard_quiet_window_seconds`** — how long, past a scope's
  most recent transcript activity, the guard waits before treating that
  scope's owning session as closed (fallback rung only; the session-end
  marker rung ignores this window entirely). Non-positive or non-integer
  values fall through to the default.

## What it writes

- **Decay sweep**, on `--apply`: a durable, append-only sweep ledger
  (`wiki/_decay_sweep_records.jsonl` in the store's `ledgers` namespace)
  recording which page,
  why (bucket + `valid_until`), when, and the recovering commit SHA — written
  *before* the archival commit, and a ledger-write failure aborts the sweep
  rather than being swallowed. Then a two-commit `git rm` of the kill-list.
- **The `preserve` disposition**: moves the raw file to
  `<preserved_dir>/<source>/<filename>` (suffixing a same-named collision
  rather than clobbering it), and, if the rule also carries a `correction:`
  block, compiles one fact whose `source.ref` points at the moved artifact
  (`preserved-log:<path>#<locator>`).
- **`athenaeum session-end`**, on every non-dry-run invocation with a known
  session id: a session-end marker (`<cache_dir>/live-session-markers/
  <scope>.json`) for that session's resolved scope — the signal the
  move-then-retire live-session guard's first rung reads.

## What it refuses

| Reason | Trigger |
|---|---|
| Decay sweep refuses to archive (no commit) | `knowledge_root` is not a git repository — never degrades to a bare `unlink`. |
| Decay sweep aborts before `git rm` | The sweep ledger write fails — a page can never be archived without a durable record of why. |
| A page is retained, not archived | `bucket: daily` with no `valid_until`, or one not yet passed (fail-open: absent `valid_until` means "currently valid"). |
| A page is retained, not archived | Unreadable page content — retained for safety rather than assumed expired. |
| Ephemeral-intake classification reports no ephemeral signal | The page is not `type: auto-memory`, or `classify_ephemeral` finds no ephemeral/operational signal. |
| `preserve` disposition tallies `preserve-unconfigured`, raw file untouched | Neither `preserved_log_dir` nor `preserved_log_adapter` is configured — the feature is opt-in twice over (the area AND a matching rule). |
| `preserved_log_dir` value ignored, with a warning | The value is absolute, or escapes the knowledge root via `..` — that key's contract is "a directory under the knowledge root"; an operator who needs to land outside it must use `preserved_log_adapter`. |
| `preserve` raises `StorageConfigError` | `preserved_log_adapter` names an adapter that is not registered — never a silent fallback to the local directory. |
| `preserve` tallies `preserve-failed`, raw file left in place | The move (local or adapter-routed) fails — an adapter-routed move writes the destination first and only removes the source once that write succeeds, so a cross-device failure never strands a half-moved log. |
| `preserve` tallies `transform-error`, raw file untouched | The optional `correction:` block fails to resolve — the correction is built *before* the move, so a bad transform never strands a half-moved log. |
| Decay sweep's off-corpus routing does not fire | No off-corpus surface is configured, or the page carries no explicit `data_class` — no shipped write path stamps `data_class` today, so this gate is dormant on any corpus produced by shipped code regardless of whether a retention pack is active. |
| Move-then-retire holds a file, tallied `held_live_session` | The live-session guard finds no session-end marker for the file's OWNING session newer than the file AND some transcript in its scope modified within the quiet window (default 30 min) — the owning session is not provably closed, and a different session sharing the scope may still be live. Counted in the run summary, named (with its hold reason) in `RetireReport.dispositions` and `--dry-run`, never silently skipped. |

## See also

- Guides — [Daily operation](../guides/daily-operation.md) · [Decisions](../guides/decisions.md)
- Modules — [corrections](corrections.md) · [shape](shape.md) · [routing](routing.md) · [MCP surface](mcp.md)
- Design — [shape rules](../design/shape-rules.md) · [provenance shape](../design/provenance-shape.md) · [security posture](../design/security-posture.md) · [memory taxonomy](../design/memory-taxonomy.md)
- Reference — [configuration](../reference/configuration.md)

## Redaction ledger and erasure key

The redaction ledger records that something was erased and why, never what; nothing can
rebuild it afterwards, so it is store content Two settings under `erasure:`
place it and its key:

- The ledger is always written through the store's `ledgers` namespace
  (`wiki/_redaction_ledger.jsonl`), so it travels with backups, restores and other machines; a
  call that passes no store is refused, not redirected to the cache. `erasure.redaction_ledger`
  (env `ATHENAEUM_REDACTION_LEDGER` beats the yaml value) is retired: `store`
  is the only behaviour, and `machine`, which once kept a cache file, still loads but writes the
  store and logs a warning asking you to remove it. Any other value is a `StorageConfigError`.
  `athenaeum storage migrate --apply` merges an old cache-dir ledger into the store ledger.
- `erasure.key_source` is a mapping with a `type`, which is `local-file` (the default),
  `keychain` or `1password`. Any other `type` is refused as having no implementation, and none
  ever falls back to the local file. Both consumers of the key, the ledger's content
  fingerprints and the contact index cache, resolve it through the same `ErasureKeySource`,
  so purging it shreds both.
  - `local-file` takes an optional absolute `path` for the key file. The default is
    `_erasure_hmac_key` in the cache directory, mode `0600`.
  - `keychain` keeps the key in the macOS login keychain, as the item with service
    `athenaeum` and account `erasure-hmac-key`, and takes no other setting. It needs the
    extra (`pip install 'athenaeum[keychain]'`) and always uses the `keyring` package's macOS
    backend, directly: `PYTHON_KEYRING_BACKEND`, a `keyringrc.cfg` file and installed backend
    plugins are not consulted. Off macOS, without the extra, or when the keychain refuses
    access (locked, denied), loading and purging raise an `ErasureKeyError` and the key is not
    kept anywhere else. As `keyring` documents, any script run by the same Python executable
    as the same user can read the item without a prompt.
  - `1password` keeps the key in the item named by `ref`, written
    `op://<vault>/<item>/<field>` (exactly three parts, required), and takes no other setting.
    It uses the 1Password CLI (`op`), found on `PATH` once, run without a shell, with a
    timeout, standard input closed and its output never logged. The item is created on the
    first load, with the key sent on standard input rather than in an argument list; purge
    deletes it rather than archiving it; 1Password may still hold a deleted item in Recently
    Deleted until that is emptied or expires, so check that before relying on purge to shred. A missing `op`, a signed-out account, a
    timeout, a non-zero exit, empty output, or several items matching the reference raise an
    `ErasureKeyError`, and nothing is created or replaced. `op` must be signed in when
    athenaeum runs unattended, for example through a service account token in its environment.

A `local-file` key that resolves inside any store location is refused while the ledger is in
the store: a key kept beside the fingerprints it protects ends up in that store's history, and
purging it would no longer shred. Changing the key source behaves like a purge followed by a
fresh key; there is no migration between sources.

To purge the key, call `purge_configured_erasure_key(config, knowledge_root=...)`: it purges the
configured source. `purge_erasure_key()` only reaches the cache default, so with an
`erasure.key_source.path` it would leave the configured key, and every fingerprint made with it,
in place.
