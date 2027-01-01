**Reference:** [librarian](../modules/librarian.md) · [intake](../modules/intake.md)

# Day-to-day operation

The nightly `athenaeum run` is the batch path: it reads pending `raw/`
files, runs them through the tiered librarian, and writes compiled entity
pages to `wiki/`. Everything below is what to reach for between nightly
runs, or once a wiki has been running for a while and needs upkeep.

## I want a just-remembered fact to be recallable right now

`remember` only writes to `raw/`; `recall` only reads the compiled `wiki/`
index; the librarian that connects them normally runs nightly once scheduling is installed (`athenaeum schedule install`). Without
intervention, a memory written by one agent is invisible to every other
agent — and to you — until the next nightly run. Two on-demand commands
close that gap without waiting for the batch job. Both are single-flight
(they share the same run lock as `run`) and print a one-line JSON summary
with counts and duration; both exit non-zero on failure.

```bash
# Compile only raw intake that's new/changed since the last ingest, then
# refresh the search index — the round-trip that makes a memory recallable.
athenaeum ingest              # --incremental is the DEFAULT (fast no-op if nothing changed)
athenaeum reindex             # --incremental hash-diff delta
```

`ingest --incremental` tracks a content-hash stamp
(`~/.cache/athenaeum/ingest-manifest.json`), so it's a fast no-op when
nothing has changed. Pre-structured intake compiles with no LLM cost.
Both also take `--full` (recompile/rebuild from
scratch) and `--session <id>` (scope to one session) — see the
[CLI reference](../reference/cli.md#athenaeum-ingest) for every flag.

## I want cross-agent recall to close automatically at session end

`athenaeum session-end` composes the two on-demand steps above into one
change-gated command, meant to be invoked by a SessionEnd hook (or the
nightly-after-librarian path):

```bash
athenaeum session-end                     # incremental ingest + reindex (DEFAULT)
athenaeum session-end --dry-run           # cheap manifest-diff preview — no compile, no reindex, no model load
```

`--session <id>` and `--full` are also available — see the
[CLI reference](../reference/cli.md#athenaeum-session-end) for every flag.

Both steps are change-gated so an idle SessionEnd is cheap:

1. **Incremental `ingest`** of the session's new/changed raw intake — a
   fast no-op (zero LLM) when nothing is new; structured entries compile
   with no model cost.
2. **Then `reindex`, when the compile ran — or when the index is stale.**
   A compile that ran always reindexes. A no-op compile consults the index
   manifest (a stat-prefiltered corpus walk; no chromadb, no embedding
   model) and reindexes only if pages are actually pending, so a page that
   missed its indexing window is picked up by a later tick instead of
   drifting out of the index forever. An idle SessionEnd against an
   already-current index does no LLM work and no reindex; a failed compile
   never indexes a half-built wiki; `--dry-run` touches nothing.

The result: a memory `remember`ed in one session becomes recallable as a
fully-resolved wiki entry the moment that session ends, with no waiting on
the nightly run. The hook that fires this at session end lives in
your Claude Code workspace config, not in this repo — this repo ships the
command it calls. See [Per-turn recall via hooks](sidecar.md).

### Where full index rebuilds happen, and why session end never runs one

Most index work is incremental: only the pages that changed are re-embedded.
Some changes make the whole existing index unusable instead, and the next
build has to re-embed every page from scratch:

- an upgrade that changes the index format (its schema version);
- a change to `embedding_model`;
- an index file deleted while its manifest survived.

On a large wiki that full rebuild takes many minutes, which is longer than
a SessionEnd hook is allowed to run. If session end tried it, the hook's
time limit would kill it every time, and the next session close would
start it again from nothing. So `session-end` never runs a full rebuild.
When it finds the index needs one, it:

1. writes a marker, `full-rebuild-required.json`, in the cache directory
   (`~/.cache/athenaeum/` by default);
2. skips the reindex. `recall` keeps answering from the existing index
   until the rebuild is done;
3. exits quickly, and its JSON summary carries a `full_rebuild_required`
   entry naming the reason.

The full rebuild runs where there is no session time limit:

- **the nightly `athenaeum run`**, which refreshes the index after it
  compiles; or
- **`athenaeum reindex`** (add `--full` to force it), run by hand.

Either one records each attempt in the marker and deletes the marker when
the rebuild completes. After that, session ends go back to incremental
work. One full rebuild per change, not one per session close.

`athenaeum doctor` reports a pending rebuild under `index_rebuild`. If the
rebuild fails three times in a row (it raised an error, or it was killed
before it finished), the warning says so, so a rebuild that can never
finish does not go unnoticed.

Two cases still build at session end. A first build, when there is no
index yet, builds there as before. `athenaeum session-end --full` is an
explicit request for a full rebuild and is honoured.

## I want intake compiled during the day

`athenaeum ingest --if-triggered` evaluates the reasoning triggers
(`librarian.reasoning_triggers.*`) and compiles only when one fired. Run it on
a timer. These two command lines are the supported entry points for trigger
evaluation; anything else that schedules them needs nothing more, and must not
import athenaeum modules (they move between releases).

```bash
athenaeum ingest --if-triggered    # evaluate, compile on a fire
athenaeum ingest --evaluate-only   # evaluate only: no lock, never compiles
```

`--evaluate-only` prints one JSON line:

| Key | Meaning |
|---|---|
| `fired` | whether a compile should run |
| `trigger` | `backlog-files`, `backlog-bytes`, `interval`, `nightly-backstop`, `quiesced` or `none` |
| `backlog_files`, `backlog_bytes` | the pending raw intake it measured |
| `seconds_since_last_run` | time since the last completed triggered run, or `null` |
| `exit_code` | `2` fired, `0` not fired, `1` the evaluation failed |

A failed evaluation exits `1`, puts `error` in the JSON line and writes the
cause to stderr; keep stderr in your log. A usage error (a misspelled flag)
also exits `2`, so read `fired`, not the exit code alone. With compilation
disabled the line is `{"noop": true, "reason": "disabled", ...}` with no
`fired` key.

### Install the schedule

```bash
athenaeum schedule install --interval                      # every 30 minutes
athenaeum schedule install --interval --every-minutes 60
athenaeum schedule install --interval --unit-name com.example.ingest
athenaeum schedule install --interval --key-command "/usr/local/bin/print-api-key"
```

This installs a second unit (launchd, a systemd user timer, or a crontab line)
beside the nightly one, which it does not touch. The unit runs `athenaeum
ingest --if-triggered` directly; there is no launcher script to maintain. To
regenerate it (after an upgrade that moved the `athenaeum` program, or to
change the interval) run `install --interval` again, with the same options: it
replaces the unit it installed before. `install` refuses when a unit file of the
chosen name exists that it did not install: to keep a label your monitoring
already watches, unload your own unit and move its file away first.
cron accepts only a divisor of 60 minutes, or a whole number of hours that
divides 24.

**Which key a tick uses.** It is read only when a trigger fired:

- with `--key-command`, the command's output. The unit stores the command,
  never the key. The command runs without a shell, so put a pipeline in an
  executable script. It must print exactly one line;
- otherwise the key cached in `<cache-dir>/config.env`;
- if at install time your shell's environment holds a key that is not the
  cached one, that key is written into the unit (owner-only for launchd and
  systemd; in your crontab for cron), because a scheduled job could not see it
  otherwise (`install` says so);
- with `llm.provider: claude-cli`, no key is needed.

Every tick appends its JSON line, or the error, to
`~/Library/Logs/athenaeum-ingest.log` (macOS) or
`~/.local/state/athenaeum/schedule-interval.log` (Linux). A failed tick exits
non-zero. Exit 75 means either that another run holds the lock, or that the
tick's ingest reached its deadline and left work for a later run (the systemd
unit counts 75 as success).

**Which triggers to set.** With none configured, only the nightly backstop
fires: once when 24 hours have passed since the last completed triggered run.
Set `librarian.reasoning_triggers.backlog_files`, `backlog_bytes` or
`interval_hours` to compile during the day. Those runs spend money, up to your
per-day limit.

The "last completed run" clock advances only when a triggered ingest finishes
with exit 0. A tick stopped by its deadline does not advance it, so while a
backlog is too large to clear in one tick, the `interval` and
`nightly-backstop` triggers fire again on every tick until one run completes,
with or without thresholds configured.

**Sharing the run lock with the nightly run.**

- A tick never waits for the lock (`--wait 0`). If the nightly run holds it,
  the tick exits 75 and the next one tries again.
- The nightly `run` waits up to an hour for the lock by default
  (`librarian.lock_timeout` or `--wait` change that).
- A tick's ingest gets a 45 minute deadline (`--max-runtime`, written into the
  unit as `ATHENAEUM_MAX_RUNTIME`), so it normally releases the lock before the
  nightly run gives up. The deadline is checked between units of work and can
  be overshot; if a tick overshoots by more than the remaining margin, that
  night's `run` exits 75. If you shorten the nightly wait (or a wrapper of
  your own passes a shorter `--wait`), shorten this too.
- The embedded `ATHENAEUM_MAX_RUNTIME` overrides `librarian.max_runtime`, even
  a stricter one. `--max-runtime 0` writes nothing and leaves the deadline to
  your configuration.
- The per-day spending limit is shared too: ticks can use it up before the
  nightly run starts in the same accounting day.

### Pause or remove it

To pause compiling without unloading anything, use
[`athenaeum quiesce`](#i-want-to-be-sure-a-quiesce-hold-is-actually-mine-before-i-apply):
ticks keep running and report `quiesced`. To remove:

```bash
athenaeum schedule remove --interval   # only the interval unit
athenaeum schedule remove              # the interval unit and the nightly one
```

`athenaeum doctor` reports under `interval_schedule` whether the unit is
installed and loaded.

## I want to find claims restated across different wiki entities

Read-only. Scans the wiki, embeds each claim, and prints a YAML report
grouping claims that recur across two or more distinct entities:

```bash
athenaeum claims --find
```

Default cosine cutoff is `0.85`, overridable with `--threshold`. This command
never mutates `wiki/` — it only reports. With no embedding backend available
it degrades to an empty report rather than failing. See the
[CLI reference](../reference/cli.md#athenaeum-claims) for every flag.

## I want to find and merge duplicate person pages

```bash
athenaeum dedupe persons --find --knowledge-root ~/knowledge --out pairs.yaml
athenaeum dedupe persons --apply --knowledge-root ~/knowledge --from pairs.yaml
```

`--find` writes nothing to the store. It pairs pages that share a strong
identifier, a LinkedIn URL or a Google contact id, or have the same name. If you
keep one Google contact field per account, list the fields under
[`dedupe.google_contact_keys`](../reference/configuration.md#dedupe); `--find`
names any `google_contact_*` field it saw that is not listed. Each field is
compared with the same field only.

Each pair has a `confidence`:

- `HIGH`: `--apply` merges it. Every word of one name is accounted for by the
  other, by the same word or by an initial: `Ada Stone` and `Ada B. Stone`.
  Accents, titles and word order do not count.
- `REVIEW`: `--apply` leaves it until you change its `approved: false` to
  `approved: true`. The names agree only in part (`Maria Garcia Lopez` and
  `Juan Garcia Lopez`), something beside them differs (`Jr`, a number, a
  second name after `&`, `and`, `/` or a comma), or one page fits two people. Pages that share only a name are `REVIEW` when it is one
  word or when their ids, employers or addresses differ.
- `WRONG_ID`: the pages share an id and no word of their names. One of them
  probably carries another person's id. `--apply` never merges it. Remove the
  wrong id from its page.

`--apply` deletes the absorbed page. So it stops before it writes anything when
the store has no git history, or when a page of the report is not committed as it
is now. Commit the store and run it again. `--without-history` goes on anyway;
then a value the merge does not keep is gone.

`--apply` checks each pair on the pages as they are and leaves out one whose
pages changed since the report: another page in the file, or an id or name they
no longer share. That holds for a report from an earlier version too, but such a
report lacks the pairs `--find` has learned to see, so make a new one. If a run
is stopped, commit and apply the same report again: it finishes the contact
records and links of the pages already merged. Then repeat `--find`, commit and
`--apply` until no `HIGH` pair is left, because merging three pages can take two
rounds.

The merged page keeps the narrower `access` and the other page's name as an
alias. A field whose value differs keeps the surviving page's value;
`merged_from_differing` names the field and the file that had the other value,
which is in the store's history. A differing current job is also written in the
text. The rules are in
[conflict resolution](../design/conflict-resolution.md#7-dedupepy_perform_merge-and-_merge_meta).

## I want to find and merge duplicate wiki pages

`dedupe wiki-pages` clusters already-compiled concept/reference/principle
pages by topic/embedding similarity — complementing the raw-intake
clustering that runs during `athenaeum run`:

```bash
athenaeum dedupe wiki-pages
```

True duplicates are routed through the same `wiki/_pending_merges.md` /
`resolve_merge` approval flow used elsewhere — nothing is ever
auto-applied. Writing a proposal is idempotent: rerunning for a source set
already proposed is a no-op. `--threshold` overrides
`librarian.cluster_threshold` (default `0.55`). `athenaeum run` also runs
this pass automatically whenever `wiki/` exists; failures are logged and
non-fatal to the run. See the
[CLI reference](../reference/cli.md#athenaeum-dedupe-wiki-pages) for every flag.

## I want the resolved-decisions archive to stop growing unbounded

`resolve_merge` and `resolve_question` only flip the checkbox in place —
neither archives on its own. Two commands move resolved blocks out of the
live sidecar files:

```bash
athenaeum ingest-merges --path ~/knowledge
athenaeum ingest-answers --path ~/knowledge
```

`ingest-merges` moves every resolved block out of
`wiki/_pending_merges.md` into `wiki/_pending_merges_archive.md`
(newest-first, append-only). The archive is a decision record: it keeps who decided
what, when and why, and drops the proposed draft body. `ingest-answers` rewrites each answered
question as a raw intake file under `raw/answers/`, then moves it into
`wiki/_pending_questions_archive.md`; the next `athenaeum run` folds the
answer into the wiki entity. See [Answering pending questions](decisions.md)
for the full loop. Both are idempotent and should be scheduled
periodically — this is exactly the archival step that, left unrun, let a
live sidecar file grow into the millions of lines in production before
these commands existed.

## I want to archive expired daily-bucket pages

`decay-sweep` archives EXPIRED `bucket: daily` wiki pages — `weekly` /
`durable` / unbucketed pages are never candidates:

```bash
athenaeum decay-sweep              # dry-run: prints kill-list + retained-list
athenaeum decay-sweep --apply      # archive the kill-list, rebuild the recall index
```

Makes zero LLM calls — it's deterministic frontmatter/date comparison
only. `--apply` first copies every page on the kill-list into the shared
undo area (the same on a git store, a synced folder and a plain directory;
the sweep removes nothing if a copy can't be written), then removes it. On a
git store it also writes a provenance-snapshot commit and a removal commit.
Recovery is within the undo window (`librarian.undo_window_days`, 7 days by
default) from the undo area, and through your storage medium after it (git
history, the synced folder's version history, a backup). See
the `bucket:` / `valid_until:` frontmatter contract in
[provenance shape](../design/provenance-shape.md) §8.8.

## I want to be sure a quiesce hold is actually mine before I apply

`athenaeum quiesce` pauses the scheduled `ingest --if-triggered` path so a
long-running write lane isn't contended against. Before relying on that
pause — right before an apply, not just when you first set it — confirm the
hold is still yours:

```bash
athenaeum quiesce --status
```

Read the `holder` field back and compare it against the identity you
expect: the auto-derived `<user>@<hostname>`, or whatever you passed
explicitly to `--holder`. A hold set by someone (or something) else, or one
that has silently expired and been re-taken, is not a barrier you can trust
— `--status` is cheap and read-only, so there's no reason to skip it.

If you took the quiesce with an explicit `--holder` (for example, a lane
identity rather than the default OS user), release it with the **same**
`--holder` value:

```bash
athenaeum quiesce --release --holder my-lane-identity
```

A release whose `--holder` doesn't match a still-active sentinel's
on-disk holder now refuses rather than silently dropping someone else's
hold — the JSON response carries a `refused` marker and the sentinel stays
on disk. `--force` overrides the check when you deliberately need to clear
a hold that belongs to another party.

## The nightly run just recompiled a page / keeps asking me to

That is the page-recompile pass, and it is **on by default**. Every night,
after the entity and auto-memory phases and before the run finalizes, the
librarian looks for pages the page-size invariant says are too big and drafts
a plan for cutting the biggest few into a parent page plus linked sub-pages.
A plan that only restructures the page itself — nothing moved to another
page, nothing attached, no alias moved — is **applied right then, with no
item raised at all**: that is the default (`mode: auto`,
`auto_apply_class: structure-only`), relying on the undo path rather than
your answer. A plan that touches another page, or whose page carries a
`type:` you listed in `never_auto_types`, is still drafted and raised as a
`page-recompile` item in `athenaeum decisions`, and nothing in that class is
rewritten until you answer one.

**Which pages get picked up** is decided by one existing setting:
`librarian.page_size_threshold_chars`. A page whose body exceeds it — or one
already flagged `needs_split: true` — is a candidate. Pages above
`librarian.oversize_hard_ceiling_chars` go first, then the most recently
updated, then the largest.

**What it costs.** The pass makes real model calls every night: a cheap
labelling pass over the page's sections, one planning call, and one call that
checks each sentence of the proposed parent summary against the sections it
cites. Six knobs bound it, all under `librarian.page_recompile`:

| Key | Default | What it bounds |
|---|---|---|
| `max_pages_per_run` | 3 | Pages planned per run, once no candidate is over the hard ceiling |
| `opening_max_pages_per_run` | 10 | Pages planned per run while **any** candidate is still over the hard ceiling |
| `max_input_chars_per_run` | 200000 | Total page-body characters fed to a model per run |
| `max_api_calls_per_run` | 40 | The pass's own model calls per run, counted against the run's `librarian.max_api_calls` |
| `max_open_items` | 5 | Unanswered `page-recompile` items before the pass stops raising new ones — and stops spending |
| `max_auto_applies_per_run` | 3 (same as `max_pages_per_run`) | Unattended writes per run in `mode: auto` -- a structure-only plan found after this is spent waits for a later run, applied or queued either |

The larger opening budget is not a second knob you have to remember to change:
it applies automatically while the corpus still holds an over-ceiling page and
drops to the steady budget on the first run where none does.

A page that already has an unanswered item pinned to its current content is
skipped before any model call, so an item you have not got to yet costs
nothing on later nights and does not consume a slot the rest of the backlog
needs. Edit that page and it is re-planned: the item was pinned to bytes the
page no longer holds, so no answer to it could have been applied anyway.

The pass takes no reserved share of the run's wall-clock budget. It runs last,
so it simply uses what the earlier phases left, is skipped entirely when the
run deadline has already tripped, and re-checks the deadline between pages.

**Three answers**, on each QUEUED item (a plan that was auto-applied never
reaches this list at all):

- **approve** — carry out the plan. The parent keeps its identity and a cited
  summary, the sub-pages are created and linked both ways, and it all lands
  under the run lock. Reversible with `athenaeum recompile undo`.
- **approve-structure-only** — authorise only the in-page restructure, and
  nothing that would touch another page.
- **reject** — leave the page alone. The pass will not ask again until the
  page's content actually changes, so a rejection is not a decision you have
  to keep repeating.

If you answer an item after the page has been edited, nothing is applied: the
plan is pinned to the content it was drafted over, the stale item drops out of
the queue, and the pass drafts a fresh plan for the new text on a later run.

**Modes**, via `librarian.page_recompile.mode`:

```yaml
librarian:
  page_recompile:
    mode: auto     # off | shadow | queue | auto (default)
```

- `off` — **the off switch.** The phase returns before it even builds a model
  client, so it costs nothing at all.
- `shadow` — plans are drafted and recorded, but no page is written and no
  item is raised. The cheapest way to see what the pass would propose.
- `queue` — every plan is raised for your answer, structure-only or not.
  Set this to go back to asking before every write.
- `auto` — **the default.** A structure-only plan that passes every
  validation is applied unattended, exactly as described above; everything
  else (cross-page, a `never_auto_types` page, or
  `auto_apply_class: none`) is still queued. Which class may apply
  unattended is `librarian.page_recompile.auto_apply_class` (`none` or
  `structure-only`, default `structure-only`), and
  `librarian.page_recompile.never_auto_types` (default empty) names page
  `type:` values whose plans always go to the queue regardless.

See what the pass has actually done with `athenaeum recompile list
--applied` (plan id, uid, when, and the counts of sub-pages created and
sections merged) or in `athenaeum status`, under *Page recompile backlog*:
how many candidates there are, how many plans are awaiting your approval,
how many were applied in the last 7 days, and how many nights it has been
since the pass last made progress.

## I want to undo a recompile I just applied

`athenaeum recompile apply` rewrites one oversized page into a parent plus
sub-pages, and prints the plan id it applied; an unattended `mode: auto`
write works the exact same way and leaves the exact same kind of record, so
the steps below undo either one — find the plan id with `athenaeum recompile
list --applied` if you don't already have it. `athenaeum recompile undo`
takes that plan id back out again. Check what it would do first — the dry
run writes nothing at all:

```bash
athenaeum recompile undo --dry-run <plan-id>
athenaeum recompile undo <plan-id>
```

Both forms take the run lock, so an undo never races the nightly run;
they exit 75 while another process holds it.

The apply copies each page it rewrites into the shared undo area first, on every
storage medium, so the undo restores from that copy while it is inside the undo
window (`librarian.undo_window_days`, 7 days by default). After the window it
falls back to the page's git history when the store has one; on a store with no
history a plan older than the window can no longer be undone this way.

There are exactly three outcomes, and the dry run names the one you would
get plus the reason for it:

- **direct** — every page the apply touched still holds exactly what the
  apply wrote. Each one is restored byte for byte from the pre-image the
  apply recorded, the sub-pages it created are deleted, and the whole undo
  lands as one commit in the knowledge directory. A merged section's originals
  come back verbatim.
- **queued** — a page has been edited since the apply (or its pre-image is
  no longer in the store's git objects, which happens when the page was
  never committed before the apply ran). Nothing is written. One item goes
  into the pending-decisions queue carrying a diff of the pre-image against
  what is on disk now, so you can see exactly what a restore would
  discard. Answer it with `athenaeum decisions list` and the other `athenaeum decisions` subcommands.
- **refused** — another page already links to one of the created
  sub-pages, so deleting it would leave a dangling link. The command
  reports how many such links there are, and where each one is, and
  changes nothing. Re-point those links first, then undo. All four ways a
  page can reference another count: a `related` row, a `parent:` key, a
  `[[uid|Label]]` wikilink, and an ordinary markdown inline link whose
  target is the sub-page's own `uid-slug.md` filename.

A page restored by an undo is not re-planned while it still holds the
restored text, so an unattended pass cannot immediately re-apply what you
just undid. Editing the page lifts that on its own — the skip is a content
comparison, not a timer.

**The coarse fallback.** When undo reports queued or refused and you want
the apply gone regardless, revert the apply's own snapshot commit in the
knowledge directory. Each apply makes exactly one commit, subject
`page-recompile apply <uid> (<plan-id>)`:

```bash
git -C <knowledge_root> log --oneline --grep="page-recompile apply"
git -C <knowledge_root> revert <commit-sha>
```

That reverses the whole apply — including any merged section's originals,
which is why the originals stay reachable through that commit — but it
reverts the page wholesale, so any later edit to the page is reverted with
it. That is the trade the finer-grained command exists to avoid.

## I edited a page while a run was working on it

Your edit stays. Before a run writes the result of a merge, it compares the page with the text it
read, and leaves the page alone when somebody changed, removed or renamed it in between. The note
that was to be merged stays in `raw/` and is merged into your version by a later run, an hour later
at the earliest. The log names the page, the run's summary has `page_changed=1`, `athenaeum status`
says how many notes wait for this reason, and the exit code is `0`. A file that was only saved again
with the same text, or with other line ends, is no change.

Each try asks the model again, so the pause before the next one doubles each time, up to 20 hours.
When a page changes in three runs in a row while the run works on it, the log says so once, because a
program may be saving that page all the time. The note is never set aside.

Commands that read a page, change it and write it at once, such as `athenaeum description backfill`, do not
make this comparison. What they replace is in the undo area for the undo window.

## I want to stop athenaeum spending money on compilation

```bash
athenaeum disable --compile   # compilation off, per-turn recall stays on
athenaeum disable             # everything off
athenaeum enable              # back to normal
```

With compilation disabled, every command that would call a model to compile
exits straight away with code 0 and a one-line JSON `noop` summary naming
`"reason": "disabled"`, and no model client is built. That covers `run`,
`session-end`, `ingest` (including the scheduled `ingest --if-triggered`),
`drain`, `dedupe wiki-pages`, `recompile plan` and `recompile apply`, `audit`,
`description backfill` and `decisions recompare`. Per-turn recall keeps its
own model client under `--compile`; only a full `athenaeum disable` stops it.
`ATHENAEUM_DISABLED=compile` in the environment has the same effect as the
command.

## See also

- Guides — [Answering pending decisions](decisions.md) · [Upgrading](upgrading.md) · [Troubleshooting](troubleshooting.md)
- Modules — [librarian](../modules/librarian.md) · [intake](../modules/intake.md) · [retention](../modules/retention.md)
- Design — [provenance shape](../design/provenance-shape.md)
- Reference — [configuration](../reference/configuration.md) · [CLI](../reference/cli.md) · [exit codes](../reference/exit-codes.md)
