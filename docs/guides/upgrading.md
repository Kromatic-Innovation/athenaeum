**Reference:** [retention](../modules/retention.md) · [librarian](../modules/librarian.md) · [decisions](decisions.md)

# Upgrading and data lifecycle

## I want to know what 0.40 does with addresses and phone numbers on my pages

You need no setting for this. The rule that ships, `contact-details`, looks for email
addresses, phone numbers and street addresses in what athenaeum writes on a page.

| | What 0.40 does |
| --- | --- |
| Email address, phone number or street address on a page the librarian writes | Moved to a private record, with a pointer where it stood |
| One of them in the name of a new page | Cut out of the name, which gets a mark, "Ann Reed (3f9a2c41)"; in the text a pointer |
| One of them in a note that is taken in as it is | Moved in the same way |
| A value listed in `wiki/_pii-allowlist.yml` | Stays on the page |

**Only you can let a value stay.** When the model does not call a value private, you get a
question about it in `athenaeum decisions list`. Count on one for each such value on each page it
comes in on; more than three of one rule on one page in one run are one question. Without an
answer the value stays private, and nothing else waits for you.

To get fewer questions, list what you know to be public, such as your own switchboard, in
`wiki/_pii-allowlist.yml` before the first run.

Pages you have already are not touched by the upgrade, and flagged values that stand on them are
not asked about. A value that an earlier version had already withheld, with a pointer on a page and
no question, can get its question on the first run after the upgrade. When the
librarian next merges something into one of them, it goes over the whole text, so the values that
stood there before leave too, each with a question.
`athenaeum privacy settle --all --dry-run` counts the flagged values on them. Without `--dry-run`
it takes every value off that you have not cleared, so expect up to one question for each value it
counted, less those the model calls private and those that are asked about together. See
[Privacy rules](privacy-rules.md).

## I want to know what happens to a large access ledger after upgrading

The two access ledgers (`access-audit.jsonl` and the decision log, in the cache
directory) are now bounded: 256 MiB of live rows and 90 days each, then the
oldest segment is compressed into an archive. A ledger an earlier release left
larger than that becomes the first segment unchanged.

Compressing it takes minutes at several gigabytes (about 40 seconds per gigabyte
of decision log, about 5 per gigabyte of audit ledger, on one machine), so no
hook and no ordinary command does it. It waits for the nightly run, which does
it when its deadline leaves time, or for you:

```sh
athenaeum access log archive           # what is due
athenaeum access log archive --apply   # do it now
```

If `athenaeum doctor` says the decision log is unsealed, nothing is archived until
you have checked and re-sealed it. Run `athenaeum access log reseal`, then
`athenaeum access log reseal --apply`, then `athenaeum access log archive --apply`
once (or let the nightly run do it). The nightly run archives last: if your runs
use up their deadline it defers every time, so run the command yourself. `access_ledgers.max_bytes`, `max_age_days`
and `at_limit` change the bounds. See
[section 13 of the access design](../design/access.md).

## I want to know why remote claims of `user` no longer outrank other sources

This applies to every install whose `athenaeum.yaml` has an `access:` block, even
when the block names one person: the block is what switches it on, not the number
of people in it. An install with no `access:` block ranks sources exactly as
before.

**What changed.** Field corrections and supersession used to rank a claim by
the source type it declared, so a remote `remember` that said `user` ranked at
tier 1, above everything but another `user` or `witnessed` claim. On a
multi-principal install that claim is only a claim, so it is now ranked by an
effective token:

| Item | Ranks as |
| --- | --- |
| Labelled, asserter `self` at authorship `declared`, a source type ranking above `claude` (`script`, `model-prior` and `unsourced` rank below it and keep their rank) | `claude` (tier 6) |
| Labelled `user` or `witnessed`, authorship `declared` (a remote agent's claim) | `claude` (tier 6) |
| Labelled `user` or `witnessed`, authorship `local-account` (command line, hook, hand edit, scheduled routine) | unchanged |
| Unlabelled legacy item whose source is `user` or `witnessed` | `claude` (tier 6) |
| Any other labelled source type | unchanged |

Already-stored values are untouched. A new remote write that applies is stored
under the effective token (`claude:ada`, not `user:ada`). The declared source
survives in the batch envelope and in the correction result.

Only the incoming claim is re-ranked, and a write that applies is stored under
the effective token: a remote `user:ada` that wins is stored as `claude:ada`, so
it never becomes a tier-1 incumbent that blocks later claims. A stored value
keeps the rank its own source token gives it, so a remote caller cannot newly
overwrite a value an operator already holds, whatever source type the caller
declares. Nothing already stored is rewritten. A write from the command line, a
hook, a hand edit or a scheduled routine is stored as written and ranks tier 1.

**What to check.** A correction that relied on a remote `user:` claim winning a
conflict now ranks as `claude`, so it ties with other `claude` claims and is
decided by the date tie-break, or is deferred as before.

**A known cost: values a remote caller wrote as `user` before this change stay at tier 1.** A page records only
the source of a stored value, not who wrote it, so the stored value cannot be
told apart by how it was written. A value that a remote caller stored as `user`
before this change therefore keeps tier 1 (new remote writes are stored as `claude`) until it is corrected locally (from the
command line, or by editing the file on the machine that holds the store). Review
values on a multi-principal install that carry a `user:` or `witnessed:` source
and were not written by you.

## I want to upgrade to 0.40.0

This release is about privacy rules: what is private on your pages, where it goes, and what you
are asked. Read this section before the first run. The full list of changes is in the
[CHANGELOG](../../CHANGELOG.md).

### What changes without you doing anything

- **Contact details leave pages when they are compiled.** The rule that ships needs no setting. See
  [what 0.40 does with addresses and phone numbers](#i-want-to-know-what-040-does-with-addresses-and-phone-numbers-on-my-pages).
- **You get new questions** in `athenaeum decisions list`, about each such value the model does not
  call private. Without an answer the value stays private.
- **A page can be held.** When a page would get a flagged value nobody has decided about, for example
  from a merge, a split or a correction, it is not written. It keeps what it had, and the note or
  answer waits. `athenaeum privacy holds` lists these pages. No setting turns this off.
- **One more model call** for each compiled text that has such values. It uses the small model unless
  you set `models.privacy`. See [Nightly cost](nightly-cost.md#privacy-rules).
- **Log lines are masked.** An email address appears as `c***@example.org`, and a phone number by its last
  two digits.
- **A new file**, `wiki/_store/settings-seen`, is written and committed. It holds the names of the
  settings sections and rules you use, and nothing else.

### What stops, and why

- **A store that had a `storage:`, `privacy:` or `access:` section stops when it is gone.** This is so
  when `athenaeum.yaml` is missing or empty, or when one of the three held something and is now empty.
  Other sections do not count.
  athenaeum cannot tell a lost file from one you emptied, and the settings say what is private. `run`,
  `reindex`, `session-end`, the `privacy` commands, `decisions scrub-pii` and
  `serve --transport http` then exit `1`, and nothing is written. `recall`, `decisions list` and
  `status` still work, with a warning. The message says how to get the file back. To go on with the
  defaults, write `auto_recall: true` into a new `athenaeum.yaml`; if you emptied a section on
  purpose, delete its line. A store that never had one of the three goes on as before. See
  [Write a rule](privacy-rules.md#write-a-rule).
- **An unquoted `action: off`** under `sensitivity.routing.classes` is refused. Write `"off"` with the
  quotes.
- **Scripts and agents cannot answer `not private` or `approve` on a privacy question.** These two
  answers need a terminal,
  or `--confirmed-by-owner`. See
  [When nobody is sure](privacy-rules.md#when-nobody-is-sure).
- **Python code that indexes raw folders** has to say who calls, or it gets `NoCallerError`. Wrap the
  call in `with acting_as(Caller.system("cli")):`, with `from athenaeum import Caller, acting_as`.
- **Python code that builds `ClassifiedEntity`, `EntityAction` or `ProcessingResult`** must name its
  arguments, because new fields stand before existing ones.

### What to do once, in this order

1. Run `athenaeum run` with the version you have, so that no note waits. A waiting note whose label
   does not say that it is yours is treated as somebody else's after the upgrade, and you may be asked
   about it.
2. On every computer that shares the store, stop nightly runs, syncing and `athenaeum serve`.
3. Upgrade every one of these computers, and name your extras: see
   [Upgrading an install that has extras](install.md#i-want-to-upgrade-an-install-that-has-extras).
   An older version cannot resolve the new pointers. With `sync.mode: integrate` this matters twice:
   only the new version joins the `settings-seen` files of two computers.
4. List the values you know to be public, such as your switchboard, in `wiki/_pii-allowlist.yml`, each
   with a `reason`. The [sample](privacy-rules.md#what-happens-to-a-flagged-value) shows how. Do this
   before the first run and before step 8: both withhold what is not listed.
5. Run `athenaeum reindex` on every computer, because each has its own index. The nightly
   `athenaeum run` does it too. Until then `athenaeum session-end` and `remember` leave the index as it
   is, and new notes are not found. With the vector index, count on the time of a full build, once: each
   page with a long id in its text is embedded again, and a session id under `sources:` is one. The
   nightly run holds its lock for that time.
6. Run `athenaeum doctor` on every computer, and follow the `fix:` line of each row that says `WARN`
   or `FAIL`. New rows to read are `settings_file`, `allowlist`, `privacy_questions`,
   `privacy_holds`, `queue_values`, `do_not_email_marks` and `contact_record_owner`.
7. Run `athenaeum privacy settle --all --dry-run` on one computer. It asks no model, writes nothing,
   and counts the flagged values on the pages you have. A page stays as it is until the librarian next
   merges something into it. To clean them all now, run it without `--dry-run`: it calls the model, and takes off every value you have not
   cleared.
8. On the same computer, run `athenaeum decisions scrub-pii`. It counts the values in the files of the
   review queue. **Before you add `--apply`, save what you need from merge proposals:** in the drafts
   in `wiki/_pending_merges.md` the command deletes email addresses and phone numbers and keeps them
   nowhere, also a public address or an order number that looks like a phone number.
   `athenaeum storage lint-pii` shows the values. Copy what you need, or list what is public in
   `wiki/_pii-allowlist.yml`. Then run `athenaeum decisions scrub-pii --apply`. In the other files it
   puts pointers in place of the values and keeps them in their private place.
9. Name a private location for withheld values, or back up `excluded/`. Without a location, the
   records that pointers need stay in that folder, on the computer that made them. See
   [What happens to a flagged value](privacy-rules.md#what-happens-to-a-flagged-value).
10. Turn runs, syncing and `athenaeum serve` on again. After the first run, answer
    `athenaeum decisions list`.

Steps 7 and 8 clean files, not earlier commits. The next push sends those commits, also if nothing
was pushed before.

### What remote callers see

This is about `athenaeum serve --transport http`. On your own computer nothing here changes.

- A caller who may not read a withheld value gets `[sensitive:<rule> — value withheld]` in its place.
- In a note that is not compiled yet, every remote caller gets that text for each flagged value, and
  searches the note as it is shown.
- Each item in the decision queue has another id, `rid-` and 24 letters. Ids noted before the upgrade
  are not used: list the queue again.
- A word or number of 12 or more hexadecimal digits appears as `[id withheld]`, unless it is the uid of a
  page in a link, a file name or after `uid`.
- Questions about whose an address is are listed only for a caller who signed in and may read contact
  details.
- A rule proposed with `set_capture_rule` is listed on your computer, and for a signed-in caller with the
  right `manage-policy`. All remote callers together can propose 200 a day.

More is in [Questions, the drop log and refused
pages](privacy-rules.md#questions-the-drop-log-and-refused-pages).

## I want to upgrade to 0.39.1

This is a security release. Before you upgrade, stop nightly runs and syncing on every
machine that has the store, and set `librarian.push_after_run` to `false`. Then follow the
numbered steps under "Security" in the
[CHANGELOG](../../CHANGELOG.md#0391---2026-12-29). They say how to find out whether earlier
commits hold private contact files, and what to do if they do.

## I want to upgrade to 0.39.0

Run `athenaeum doctor` after the upgrade, then work through each section below that
applies to you. The full list of steps is the 0.39.0 "Upgrading from 0.38.0" block in the
[CHANGELOG](../../CHANGELOG.md#0390---2026-12-28). If you installed extras, name them when
you upgrade: see
[Upgrading an install that has extras](install.md#i-want-to-upgrade-an-install-that-has-extras).

**If `athenaeum serve` is running.** Restart it. An older process does not take the new
lock on the FTS5 index.

**If you ever ran `athenaeum dedupe persons --apply`.** Check the `access` of each page
that has `merged_from`. Earlier versions kept the surviving page's `access`, so a
`personal` page merged into an `internal` one became `internal`. The upgrade does not
correct such pages. Then make a new report with `--find` before you apply one again, and
commit the store first: `--apply` now stops when the pages are not committed. See
[finding and merging duplicate person pages](daily-operation.md#i-want-to-find-and-merge-duplicate-person-pages).

**If you import from an athenaeum submodule.** Many names moved and the old paths are
gone. Look each one up in the 0.39.0 section of the CHANGELOG. What you import from
`athenaeum` itself is unchanged.

**If a script calls `athenaeum decisions unfold` or `challenge-coordinate`.** Both exit
with 1 when something is left to undo; run the command again. `unfold` also takes the run
lock, so it exits with 75 while another command holds it.

**If a nightly run may hang.** Other commands no longer break its lock after six hours,
because a laptop that slept looks the same. End the run, or use `--force`.
`librarian.lock_break_stale_after` now only decides when a warning is logged.

**If you copied an example shell hook** (`session-start-recall.sh` or `rebuild-index.sh`).
Copy it again.

**If you do nothing about triage.** Nothing changes: no model reads your queue until you
set `triage.researcher`, and nothing is settled for you until you set
`triage.auto_settle`. See
[Turning on the page reader](decisions.md#turning-on-the-page-reader).

## I want to upgrade to 0.38.0

Run `athenaeum doctor` after the upgrade, then work through each section below that
applies to you. The full list of steps is the 0.38.0 "Upgrading from 0.37.0" block in the
[CHANGELOG](../../CHANGELOG.md#0380---2026-12-27).

**If you do nothing about trust policies.** Nothing changes: with no `trust_policy`
section, athenaeum's own rules decide which source wins, as before. To add one, see
[Trust policy](../extending/trust-policy.md).

**If you installed the `mcp` extra.** Name the extra when you upgrade with pip:
`athenaeum[mcp]`, not `athenaeum`. Without it, pip leaves an older `mcp` and `fastmcp` in
place, and `mcp` 2.0.0 to 2.1.1 have five published advisories. Then check that `mcp` is
2.2.0 or newer and `fastmcp` 4.1.0 or newer, with `pip show mcp fastmcp`. The commands,
for pip and for `uv tool`, are in
[Upgrading an install that has extras](install.md#i-want-to-upgrade-an-install-that-has-extras).

**If you pin the dependencies of an extra.** The `mcp` extra needs `mcp>=2.2.0` and
`fastmcp>=4.1.0`, and the `dev` and `bench` extras need `pytest>=9.0.3`. An install held
below these no longer resolves.

**If you run `athenaeum serve --transport http`.** The server closes a session that has had
no request for 30 minutes. The client starts a new one.

**If your `wiki/` is a link.** `athenaeum doctor` now fails its `wiki_folder` check.
`athenaeum run` already refused such a folder. Make it a real folder inside the knowledge
directory.

**If you set `librarian.auto_apply_proposals.disagreement_trigger`.** Delete it. It has no
effect.

**If you use the Claude Code plugin.** Update it. If you also registered the server or the
hooks by hand, remove one of the two; `athenaeum doctor` warns when both are there.

**If you copied an example shell hook** (`session-start-recall.sh` or `rebuild-index.sh`)
and set `ATHENAEUM_CACHE_DIR`. Copy it again. The old copy ignores that setting.

## I want to upgrade to 0.37.0

Run `athenaeum doctor` after the upgrade, then work through each section below that
applies to you. The full list of steps is the 0.37.0 "Upgrading from 0.36.0" block in the
[CHANGELOG](../../CHANGELOG.md#0370---2026-12-26).

**If you pass `--wiki-root`.** It must name the store's `wiki/` folder or the root of a
surface declared in `athenaeum.yaml`. Every command refuses any other folder before it
does anything. `dedupe persons` and `pii-restore` act on the store's own wiki, so they
accept only `wiki/`. A folder
that is a link to somewhere else is refused; make it a real folder. That goes for the
default `wiki/` as well: `run` and `drain` refuse it when it is a link, with or without
`--wiki-root`. `run` and `drain` also
need a surface to sit directly under the knowledge directory.

**If the store cannot be opened with your `storage:` settings** (for example an unknown
`storage.backend`, or a `storage.adapters` entry without `backing_store`). Read-only
commands, dry runs and the Claude Code hooks used to work around such settings. They now
stop: a command exits non-zero with the reason, and a hook skips its work and shows one
line. `athenaeum doctor` reports the problem as a failed `knowledge_store` check. An
invalid setting the store can be opened with does not have this effect: an unknown key
under `storage.routes` stops `athenaeum run`, its dry run included, but not `recall` or
`decisions count`, and `athenaeum status` answers with a warning.

**If your cache directory is inside the knowledge directory.** `athenaeum recall` refuses
it, as `run` and `storage migrate` already did. Move `--cache-dir` or
`ATHENAEUM_CACHE_DIR` somewhere else.

**If you copied an example shell hook** (`session-start-recall.sh` or `rebuild-index.sh`).
Copy it again. The old copy imports a function that is gone.

**If something acts on the exit code of a run.** A run that its deadline stopped after the
compile now exits `75`, not `0`. Nothing is lost: the next run continues. See
[Exit codes](../reference/exit-codes.md).

**If your `access:` policy has an `operator:` line.** It may now cover a remote sign-in; see
[what `operator:` does now](#i-want-to-know-what-operator-in-my-access-policy-does-now).

**If your `access:` policy names more than one principal.** Files that other programs put
under `raw/` are held until `access.drops` says whose they are; see
[Moving to an access policy](access-migration.md).

## I call `athenaeum.run` from my own code

From 0.37.0 `run` takes the open store of the knowledge directory, not three folders.
It has no default root, everything after the store is keyword-only, and a folder
raises `TypeError`.

Before:

```python
from pathlib import Path

import athenaeum

root = Path("~/knowledge").expanduser()
athenaeum.run(
    raw_store=root / "raw",
    wiki_store=root / "wiki",
    store=root,
    dry_run=True,
)
```

After:

```python
from pathlib import Path

import athenaeum
from athenaeum import storage

root = Path("~/knowledge").expanduser()
store = storage.facade_for(root)
athenaeum.run(store, dry_run=True)
```

| You passed | Pass now |
| --- | --- |
| `raw_store=root / "raw" / "notes"` (a folder inside `raw/`) | `raw_folder="notes"` |
| `wiki_store=root / "team"` (a declared surface) | `wiki_location=storage.location_of(store, root / "team", "wiki")` |
| A raw or wiki folder outside the knowledge directory | Nothing: a store owns its raw intake and its wiki |

`athenaeum run`, `drain` and `import-memory` do this for you. `athenaeum run
--wiki-root` must name the `wiki/` folder or the root of a declared surface; any
other folder exits 1 before the run lock.

## I want to upgrade to 0.36.0

Run `athenaeum doctor` after the upgrade, then work through each section below that
applies to you. Most of them can apply to a single-user install too, not only the
access settings. The full list of steps is the 0.36.0
"Upgrading from 0.35.0" block in the
[CHANGELOG](../../CHANGELOG.md#0360---2026-12-19).

**If you set `serve.audience`, `librarian.writer_identity_enforced` or
`librarian.authority_grant_implications`, or `ATHENAEUM_AUDIENCE` or
`ATHENAEUM_WRITER_IDENTITY_ENFORCED`.** `serve`, `run`, `ingest-answers`, `recall`,
`resolve-handles` and `enumerate` refuse to run while any of them is set. Run
`athenaeum access migrate` to see the policy it would write, then
`athenaeum access migrate --apply`, and delete the old settings; see
[Moving to an access policy](access-migration.md). Scripts that pass `--audience`
must drop it.

**If more than one principal can reach your deployment.** `athenaeum serve` refuses
to start without an `access:` policy and an `access.contact_details` choice
(`readable`, or `{protect: <location>}`). An HTTP server with an auth issuer counts,
even for one user.

**If a setting names several places for one piece of information.** A
`storage.routes` rule with two or more names in `to` is refused at load: keep the
first, which reads already used. Two settings that place the same information in
different locations are refused with a `PlacementConflictError` naming both; keep one.

**If you pass `--wiki-root` or `--raw-root`, or set `KNOWLEDGE_RAW_PATH`.** Each must
point inside the knowledge directory (`raw/` or a folder in it for raw intake).
`athenaeum serve` is narrower: `KNOWLEDGE_RAW_PATH` must be `<path>/raw` itself, and
`KNOWLEDGE_WIKI_PATH` must be `<path>/wiki` or the root of a surface that holds pages directly under `<path>`. Intake kept
elsewhere is linked under `raw/` and listed in `storage.intake_roots`.

**If your own Python code writes into a knowledge directory.** Open the store first
(`athenaeum.storage.facade_for`, or a scoped open around the work). A write through
an unbound directory view now raises `UnboundStoreWrite` and writes nothing.

**If you write erasure-class content.** Configure an off-corpus location for it. A
write of erasure-class content with no such location is now refused, not kept with
a warning.

**If `athenaeum.yaml` still sets `librarian.scope_aware_recall_enabled`.** Delete it.
The key has been ignored since 0.34.0, and nothing warns about it any more.

## I want to upgrade to 0.35.0

Most stores need no step beyond `athenaeum doctor` after the upgrade. One change needs
a step if it applies to you: the example `pending-questions-surface.sh` hook is
removed. The full list of steps is the 0.35.0 "Upgrading from 0.34.0" block in the
[CHANGELOG](../../CHANGELOG.md#0350---2026-12-10).

**If your Claude Code `settings.json` runs `pending-questions-surface.sh`.** Replace
that `SessionStart` command with
`athenaeum-claude-hook --session-start 2>/dev/null || true`, as
`examples/claude-code/settings-snippet.json` now does. The new command prints the
decision queue's one-line headline when a decision needs you and nothing otherwise.
Unset `ATHENAEUM_PQ_SNOOZE_HOURS` and `ATHENAEUM_PQ_HOOK_DEBUG`; nothing reads them now.

**If you used the `resolve-questions` skill.** Use the bundled `resolve-decisions`
skill instead, or `athenaeum decisions review` in a terminal; see
[decisions](decisions.md) for the queue both read. The skill ships inside the
package under `athenaeum/skills/resolve-decisions/`, where Claude Code does not look,
and the example plugin does not load it. Copy it into your user skills directory
once, and again after each upgrade:

```bash
PY="$(head -1 "$(command -v athenaeum)")"; PY="${PY#\#!}"
SKILL="$("$PY" -c \
  "import importlib.resources as r; print(r.files('athenaeum') / 'skills' / 'resolve-decisions')")"
mkdir -p ~/.claude/skills
cp -R "$SKILL" ~/.claude/skills/
```

The first line reads the interpreter from the `athenaeum` entry point, so it works
for a `uv tool` or `pipx` install too. From a source checkout installed with
`pip install -e .`, copy the repo's own `skills/resolve-decisions/` instead. Without
the skill, `athenaeum decisions review` asks the same questions in a terminal.

## I want to upgrade to 0.34.0

Most stores need no step beyond `athenaeum doctor` after the upgrade. Two changes need
one if they apply to you: the witness ledger moved out of the athenaeum package, and
folded pages no longer keep their bodies in the wiki. The full list of steps is the
0.34.0 "Upgrading from 0.33.0" block in the
[CHANGELOG](../../CHANGELOG.md#0340---2026-12-09).

**If you use the witness ledger.** The witness package is no longer inside athenaeum.
It is the separate `athenaeum-witness` distribution, installed with the `witness` extra;
the [install guide](install.md#i-want-transcript-authorship-attested-experimental) has
the install line and the pre-release version the extra pins. Without the extra, the
witness features report themselves unavailable. Then:

1. Rename every `PROMPTWITNESS_*` environment variable to its `ATHENAEUM_WITNESS_*`
   name (for example `ATHENAEUM_WITNESS_DIR`). The old names are no longer read.
2. Move the ledger's state directory by hand if you want to keep its history: from
   `~/.local/state/promptwitness/` to `~/.local/state/athenaeum-witness/`, or from
   `$XDG_STATE_HOME/promptwitness/` to `$XDG_STATE_HOME/athenaeum-witness/` if you set
   `XDG_STATE_HOME`. If you pointed `PROMPTWITNESS_DIR` somewhere else, point
   `ATHENAEUM_WITNESS_DIR` there instead. The new package does not read or move the
   old directory.
3. Re-enrol `librarian.witness.keys` with device keys and the new strength names
   (`none`, `file`, `keychain`, `hardware`). An entry with an old strength name is
   dropped with a warning.
4. Delete `rfc3161` from `librarian.receipt_anchor.adapters`, and delete
   `librarian.receipt_anchor.rfc3161_url`. A config that still lists `rfc3161` fails
   to load.

Code that imports `promptwitness` must import `athenaeum_witness` and use only its
`__all__`.

**Move the bodies of existing folded pages.** From 0.34.0 a merge fold keeps only the
folded page's redirect stub and decision record in the wiki, and copies the body to
the undo area. `athenaeum fold-migrate` gives folds and archived merge drafts written
before the upgrade the same shape:

1. Dry run. It lists every fold tombstone that still holds a body and every archived
   merge block that still holds a draft, with counts, prints a fingerprint, and changes
   nothing:

   ```bash
   athenaeum fold-migrate --path ~/knowledge
   ```

2. Apply, passing the fingerprint the dry run printed:

   ```bash
   athenaeum fold-migrate --path ~/knowledge --apply --fingerprint <fingerprint>
   ```

   The fingerprint proves the dry run saw the store as it is now. If the store changed
   since, or the undo area cannot be written, the apply refuses (exit `2`) and changes
   nothing: run the dry run again and apply with its new fingerprint. The apply takes
   the run lock, so it exits `75` while another run holds it.

The undo area keeps each body for `librarian.undo_window_days` (default 7 days).
Within that window, `athenaeum fold-migrate --restore` writes the bodies back. After
it, recover them through your storage medium. Code that read a folded page's body from
the wiki must read it from the undo area or the storage medium instead.

**Other 0.34.0 changes to check in the same pass.** Every on/off environment variable
is now read by one rule, so check the values you set; dimension proposals and the
threshold drafters each need their own switch; and removed content is kept in the
undo area for the undo window. The CHANGELOG block lists each one with its step.

## I want to upgrade to 0.33.0 and move my cache-dir data into the store

0.33.0 moves ledgers and the drop quarantine that older releases kept in the machine
cache dir into the knowledge directory. After you upgrade, a store that still
has data in the old form is refused: `athenaeum run` (with or without `--dry-run`)
exits `2` and names `athenaeum storage migrate`. A fresh store, or one with nothing to
move, is never refused. The full list of steps is the 0.33.0 "Upgrading from 0.32.0"
block in the [CHANGELOG](../../CHANGELOG.md#0330---2026-12-03); the command's flags are
in the [`athenaeum storage migrate` reference](../reference/cli.md#athenaeum-storage-migrate).

1. Check which knowledge directory the command will use. It defaults to `~/knowledge`; pass
   `--path <knowledge dir>` to name another, on both the dry run and the apply.
2. Dry run. It lists each pending step and the locations it would move, and writes
   nothing:

   ```bash
   athenaeum storage migrate --path ~/knowledge
   ```

3. Apply:

   ```bash
   athenaeum storage migrate --path ~/knowledge --apply
   ```

   The apply takes the run lock, so it fails fast while another run holds it (add
   `--wait SECONDS` to wait). It moves each location in its own transaction, never
   rewrites what the store already holds, deletes a cache copy only after the store
   copy is read back, and stamps the store's layout version at the end. If it is
   interrupted, run the same command again: it resumes without duplicating rows.
4. Run `athenaeum run` again.

**If the apply stops on a private value.** The three ledgers that move (decay-sweep
records, adapter provenance records and the redaction ledger) are stored as carrying no
free text. A cache row that holds a value the classifier marks private stops the apply
with an error naming the ledger and the class, never the value, and keeps the cache
file. Remove or correct that line in the cache file the error names, then apply again.
Locations moved before the stop stay moved.

**If the apply stops on an erasure key inside a store.** A local-file erasure key inside
a store location is now refused in every mode, and the apply will not move redaction
rows into the store while it is there. Move the key file out of every store and point
`erasure.key_source.path` at its new place, or switch `erasure.key_source` to the
`keychain` or `1password` type. The `keychain` type needs the `keychain` extra and
works on macOS only; the
[install guide](install.md) has the install
step. Then apply again.

**Other 0.33.0 changes to check in the same pass.**

- `--cache-dir` is gone from `athenaeum drops list`, `athenaeum drops restore` and
  `athenaeum provenance adapter`. Drop it from scripts; `provenance adapter` takes
  `--path <knowledge dir>` instead.
- The first `athenaeum run` after the upgrade records the symlinked intake folders it
  finds under `raw/` in `athenaeum.yaml`, under `storage.intake_roots` (a `link` and a
  `target` per entry; see its
  [reference entry](../reference/configuration.md#resolve_storage_intake_roots)). A
  link you add later is not followed until you list it there; `athenaeum doctor` names
  each unlisted folder with the entry to add.
- athenaeum's own git commands now skip your git hooks and commit signing. If a remote
  requires signed commits, or you rely on a hook running on those commits, set
  `storage.git.hooks_and_signing: true`; see
  [Git hooks and commit signing](git-hooks-and-signing.md).

## I want to know what `operator:` in my access policy does now

Read this if your `athenaeum.yaml` has an `access:` block with an `operator:`
line and your `principals.yaml` links a remote sign-in to that person or
service.

**What changed.** `operator: person:ada` (or `service:<id>`) used to have no
effect for a caller over HTTP when the registry listed the bare id `ada`: the
caller never matched it. It now does. `operator: ada` and `operator:
person:ada` name the same registry principal, and a caller signed in as one of
that principal's identities is the install's owner over HTTP. That caller holds
whatever your policy grants to `owner` and to `operator`, including `compile`
and `write` if they are granted. This is wider than before. Acts are still
accepted only from the machine that holds the store.

**What to check.** Run `athenaeum doctor` and read the `access_operator` row. It
says which registry principal the operator is and how many identities are linked
to it. If a remote sign-in should not be the owner, remove the `operator:` line
(the owner is then the local account only) or unlink the identity, and grant
that person only what they need by name.

**Also changed.** A registry person whose id is literally `owner` is no longer
taken for the owner when the policy has no `operator:` line. An identity link
may carry `revoked_at:`, and a running server picks up an edit to
`principals.yaml` within five seconds; see
[Moving to an access policy](access-migration.md).

## I want to know that a service unit still passes a flag that was removed

A unit that starts `athenaeum` with a flag this version no longer accepts exits
as soon as it is started, and its service manager starts it again, for as long
as nobody reads its log. `athenaeum doctor` reports it:

- `[FAIL] service_unit_flags` (exit `1`): names each unit and the flags it
  passes that the command line does not accept. Remove the flag from the unit
  (this guide says what replaced each removed flag) and reload the unit.
- `[WARN] service_unit_flags` (exit `0`): a unit was not read (it is a symbolic
  link, is larger than 256 KiB, or does not parse). It is named, not judged.
- `[OK] service_unit_flags`: says how many units start athenaeum.

Only flag names are printed, never a value.

It reads the launchd agents in `~/Library/LaunchAgents` and the systemd user
units in `~/.config/systemd/user`, and judges only a unit whose own program is
`athenaeum` (or `python -m athenaeum`). A unit that reaches athenaeum through a
shell or a wrapper script, and a unit installed system-wide, is not read.

## I want to check my config for removed or unknown keys before an upgrade takes over

Run `athenaeum doctor` after upgrading and before the next nightly run.
Its `removed_config_keys` row reads your `athenaeum.yaml` against the current
schema:

- `[FAIL] removed_config_keys` (exit `1`): a removed key that stops or pauses a
  stage is still set: `librarian.corrections.sensitive_fields`,
  `storage.excluded_fields`, `storage.excluded_read_mapping` or
  `serve.excluded_fields`. The `fix:` line says what to do.
- `[WARN] removed_config_keys` (exit `0`): a removed key that is only ignored is
  still set (for example `contradiction.resolved_similarity_threshold`), or a
  top-level section is not one athenaeum reads (a typo such as `libarian:`, so
  its settings do nothing). Only top-level names are checked; a misspelt key
  inside a known section is not reported.
- `[OK] removed_config_keys`: nothing to change.

To clear either, delete the named key from `athenaeum.yaml`. For
`librarian.corrections.sensitive_fields`, run `athenaeum corrections-trust-dryrun`
first: it prints the `storage.routes` block that replaces it. Until the key is
gone, a compile skips its field-correction phase (batches stay queued and nothing
is applied), warns once, and carries on, so a stale key no longer stops
the nightly run.

A deployment driven by `scripts/deploy-guard.sh` gets the same check before the
new code takes over: when the live `athenaeum.yaml` still sets a removed key that
makes a stage refuse, the guard aborts with a message naming the key, leaves the
checkout on the running code, and writes the abort line to its log. Remove the
key and run the guard again. A check that cannot run (no config file, an old
venv) only warns; it never blocks a deploy. Override the command with
`ATHENAEUM_GUARD_CONFIG_CHECK_CMD`; run the check by hand with
`python -m athenaeum.deploy_check --config-check`.

## I want to know why page de-duplication now runs on my install

Page de-duplication has no switch any more. Every nightly run compares
near-duplicate wiki pages and queues merge proposals for you to review. Earlier
versions did this only when `librarian.comparator_enabled` (or the environment
variable `ATHENAEUM_COMPARATOR_ENABLED`) was on, so an install that never set it
merged pages only on an exact or qualified name collision.

The comparison makes model calls. The run-level call limit, the run deadline and
the spending limits bound them; `athenaeum doctor` reports the limits in force in
its `spend_limits` row and confirms de-duplication runs in its `page_dedup` row.
If `ATHENAEUM_COMPARATOR_ENABLED` is still set, the next run, `athenaeum doctor`
and `load_config` print a one-line notice that it no longer has any effect; unset
it to clear the notice. From 0.35.0 the `librarian.comparator_enabled` yaml key
no longer gets a notice (its two-minor notice window ended) and is ignored
silently, so delete it from `athenaeum.yaml`.

## I want to check before the first nightly run whether an upgrade left vault data undeclared

After upgrading to 0.32.0, an unattended `athenaeum run` refuses to start when
the installation maps a class outside the corpus (for example
`storage.mapping: {pii: excluded}`) and no `storage.routes` rule names the
fields. `athenaeum doctor` already checks this, read-only, so run it once after
`pip install -U` and before the next nightly run:

- `[FAIL] undeclared_vault_data` (exit `1`): a `storage.mapping` entry points at
  a location outside the corpus and no rule names it. `run` and the contact
  writers will refuse until it is declared. The `fix:` line names the command.
- `[WARN] undeclared_vault_data` (exit `0`): the mapping is covered, but a field
  held in that location still has no rule. The report lists locations, field
  names and record counts, never values. Fields athenaeum itself writes on those
  records, such as `contact_of`, `field_sources` or `updated_at`, are not listed:
  there is nothing to declare for them.
- `[OK] undeclared_vault_data`: nothing to declare.

The row also warns, or adds to a `[FAIL]`, when a record or folder outside the
corpus could not be read: its fields were not checked. A location whose parent
folder is closed stops earlier, at `[FAIL] knowledge_store`.

To declare it, run `athenaeum storage status --suggest-routes` and paste the
printed `storage.routes` entries into `athenaeum.yaml`. An entry printed for a
field in a `[WARN]` also keeps that field off pages of the named type from then
on. Some fields get no entry, for example a `name`, which has to stay on the
page, or a field in a location that several page types share. For those, the
`fix:` line and `--suggest-routes` both say why, and what to do instead: write
the rule by hand, or delete the field from the records. `doctor` itself never
refuses to run and never changes a file.

## I want to know why `serve --profile remote` now refuses to start

`athenaeum serve --transport http --profile remote` exits non-zero when the
config has no `access:` policy. The per-process read pin that earlier releases
asked for (`serve.audience`, `--audience`, `ATHENAEUM_AUDIENCE`) is gone: who may
read what is now decided by the `access:` policy alone, and a remote server
should not serve the whole corpus by omission. An existing remote deployment
must write that policy before it will start again:

```bash
athenaeum access migrate
```

The command reads the old settings and drafts the policy that grants the same
reads; see [Moving to an access policy](access-migration.md). Remove
`serve.audience` and `ATHENAEUM_AUDIENCE` from the deployment, and drop
`--audience` from any service unit, because the flag no longer exists.

stdio serving, and HTTP without `--profile remote`, start as before.

## I want to know what's gone in 0.24.0

`athenaeum merges` and `athenaeum questions` are removed in 0.24.0. Every
command either surface offered has a direct `athenaeum decisions`
replacement — same flags, output and exit codes, just under the unified
queue's name:

| Removed command | Replacement |
|---|---|
| `athenaeum merges list` | `athenaeum decisions list` |
| `athenaeum merges next` | `athenaeum decisions next` |
| `athenaeum merges count` | `athenaeum decisions count` |
| `athenaeum merges revalidate` | `athenaeum decisions revalidate` |
| `athenaeum merges recompare` | `athenaeum decisions recompare` |
| `athenaeum merges scrub-pii` | `athenaeum decisions scrub-pii` |
| `athenaeum merges propose-fold` | `athenaeum decisions propose-fold` |
| `athenaeum merges provenance` | `athenaeum decisions provenance` |
| `athenaeum questions list` | `athenaeum decisions list` |
| `athenaeum questions next` | `athenaeum decisions next` |
| `athenaeum questions count` | `athenaeum decisions count` |

On 0.23.x the left column still works and prints a one-line deprecation
warning to stderr naming its own replacement from the table above; on 0.24.0
each one prints the replacement and exits 2. The switch that silenced those warnings
(`librarian.deprecated_cli_surfaces_enabled` and
`ATHENAEUM_DEPRECATED_CLI_SURFACES_ENABLED`) is removed with them; a stale
yaml key is ignored with a warning, like every other removed key. See
[Answering pending decisions](decisions.md) for the full
`athenaeum decisions` surface.

## I want to know about the removed `rebuild-index` alias

`athenaeum rebuild-index` is removed. It was an undocumented back-compat
alias for `athenaeum reindex` — same command, same flags, same output —
and never printed a deprecation warning, so there is no warning to watch
for. If a cron job, wrapper script, or hook calls `athenaeum
rebuild-index`, change it to call `athenaeum reindex` instead.

`athenaeum run` doesn't just add to your knowledge directory — once a
non-contradictory cluster has been compiled into its canonical
`wiki/auto-<topic>.md` entry, the move-then-retire pass **moves** each
underlying raw fact into the wiki entry (as an origin-traced footnote) and
**`git rm`s the raw file** so it doesn't re-enter the nightly loop. This is
on by default. If you upgrade an existing install and run without reading
this section, raw auto-memory files will start disappearing from the
working tree — recoverable within the undo window (`librarian.undo_window_days`), or
through your storage medium after it.

## I want to know about the removed stranded-ledger warnings

Earlier releases moved the spend ledger (`spend.jsonl`), the LLM-schema
observation ledger (`_llm_schema_observations.jsonl`), and the push-records
ledger (`_push_records.jsonl`) out of the knowledge directory and into your
cache directory, and for a while athenaeum logged a one-time warning per
process if it found a leftover copy of one of these files still sitting at
its old knowledge directory location.

Those warnings are gone. If a leftover ledger from before that move is
still sitting at the old location, athenaeum now simply ignores it — it is
never read and never written. Nothing is deleted or migrated automatically;
if you want those old rows, merge the leftover file into the corresponding
file in your cache directory yourself, then remove the old copy.

## I want to know about the batch-reconcile and batch-reservation ledgers moving

The batch-reconciliation ledger (`batch_reconcile.jsonl`) and the
batch-spend-reservation ledger (`batch_reservations.jsonl`) now live in your
cache directory instead of your knowledge directory.

Unlike the ledgers in the section above, this move **is** handled for you
automatically, and you do not need to do anything. The first time either
ledger is used after you upgrade, if a file from before the move is still
sitting at the old knowledge-directory location, athenaeum copies every
record from it into the corresponding file in your cache directory and then
removes the old file. This happens once per ledger; running it again, or
starting two athenaeum processes at the same moment, is safe — neither loses
a record nor duplicates one. You do not need to merge anything by hand, and
there is nothing left behind in your knowledge directory to clean up
afterward.

## I want to know which ledgers stopped being written, and where the old files are

A cleanup audit found five internal ledgers written by live code but read
by nothing outside their own tests. One is kept and newly exposed; the
other four are no longer written at all. Nothing on disk from before this
change is touched — each leftover file is simply ignored from now on, and
you may delete it:

- **Adapter provenance — kept, now readable.** `athenaeum provenance
  adapter --uid <uid>` prints which adapter and source object produced a
  compiled page, or says none was recorded. `--json` for machine output.
  This is the one ledger of the five that is still written; nothing about
  it changed except that you can now read it from the command line.
- **Compile routes — stopped.** The per-file "which page did this raw file
  write to" record is no longer kept. The one-way routing GUARD it rode
  alongside (refusing or logging a write that lands on the wrong person's
  page) is unaffected. Old file: `_compile_route_records.jsonl` under your
  cache directory (`~/.cache/athenaeum` by default, or `ATHENAEUM_CACHE_DIR`
  if you set it).
- **LLM schema observations — stopped.** The per-parse "did the model's
  response match the expected shape" record is no longer kept; a shape
  mismatch is still logged to the process log as before, just no longer
  durably recorded. The `ATHENAEUM_SCHEMA_OBSERVATIONS_ENABLED` environment
  variable that used to gate this is gone — setting it now does nothing.
  Old file: `_llm_schema_observations.jsonl` under your cache directory.
- **Wiki-dedupe attribution report — stopped.** The per-run snapshot of
  which candidate page pairs the dedupe pass examined, and why each one
  did or didn't become a merge proposal, is no longer written. The dedupe
  pass itself still proposes (or doesn't propose) merges exactly as before.
  Old files: `_wiki_dedupe_attribution.jsonl` and its timestamped rotations
  under `wiki/` in your knowledge directory.
- **Never-ingest refusals — stopped.** The append-only record of which
  files were refused for matching a configured never-ingest class is no
  longer kept. The refusal itself is unchanged: a matching file is still
  excluded from compilation this run and still left untouched on disk.
  Old file: `_never_ingest_refusals.jsonl` under your cache directory.

## I want to know what gets moved vs. what's held back

Only non-contradictory clusters are retired. A cluster is **held** in the
intake queue (never deleted) when:

- the detector flags a contradiction,
- detection degraded (offline / API error / unparseable response), or
- a member is referenced by an open entry in `_pending_questions.md` or
  `_pending_merges.md`.

When in doubt, the pass keeps the raw file.

## I want to recover a retired raw file

Recovery is within the undo window, or through your storage medium after it.
Before the pass removes a raw file it copies the file into the shared undo
area (under the cache directory, never inside the knowledge directory), on
every kind of store: a git repository, a synced folder or a plain directory.
The copy stays for `librarian.undo_window_days` days (default 7) and can be
written back with `athenaeum.storage.restore_undo`. A file whose undo copy
cannot be written is kept, not removed. A raw file that the raw hold keeps out
of commits is copied and removed the same way, and is never committed.

After the window, recovery is whatever your storage medium keeps. On a git
repository each retirement also lands as two commits in your knowledge repo:

- **Commit A — provenance snapshot.** The raw intake about to be retired
  is committed first (a scoped `git add` of exactly those files), so every
  file that's about to be deleted is recoverable from history.
- **Commit B — move + delete together.** The wiki updates (new footnotes,
  a `retired: true` marker) and the raw `git rm`s land in a single commit,
  so the fact is never simultaneously absent from both the raw file and
  the wiki.

To recover after the undo window, find commit B (or A) in your knowledge repo
and `git show`/`git checkout` the path.

**Warning:** after the undo window, recovery depends on your storage medium.
On git, anything that rewrites or discards that history can lose retired raw
permanently — `git gc` pruning unreachable objects, a squash/rebase that
collapses the snapshot commits, or simply never committing (running on a dirty
repo) or never pushing to a backup remote. On a synced folder, use the folder's
own version history. If you rely on retired-raw recovery beyond the window,
keep that history intact and backed up.

## I want the knowledge repo pushed automatically after a run

A scheduled nightly run commits locally but doesn't push by default, so
origin silently drifts and the git-only recovery story only holds on the
machine that ran the librarian. Two ways to turn on a post-run push:

```bash
athenaeum run --push               # one run: push after this run
```

```yaml
# athenaeum.yaml — persistent opt-in
librarian:
  push_after_run: true
  # Optional; defaults are origin + the current branch's upstream.
  # push_remote: origin
  # push_branch: develop
```

The `--push` CLI flag overrides the yaml toggle. When enabled, athenaeum
invokes `git push` (using your ambient git auth — credential helper or
SSH; no tokens or secrets are handled by athenaeum) after a successful run
that produced at least one commit. `--dry-run` never pushes; a run with no
new commits never pushes. A push failure is reported as a non-fatal
warning (log line `athenaeum-push-failed:`) — commits stay local and the
next run retries (`git push` is idempotent).

## I want to preview what a run would retire before it happens

```bash
athenaeum run --dry-run
```

Computes the exact same plan and logs a structured report without moving,
deleting, or committing anything.

## I want to turn move-then-retire off

```bash
athenaeum run --no-retire          # one run: skip the retire pass entirely
```

```yaml
# athenaeum.yaml — persistent opt-out
librarian:
  retire: false
```

The `--no-retire` CLI flag overrides the yaml toggle. When disabled, raw
auto-memory is neither moved into the wiki nor `git rm`'d — it stays in
the intake queue and is re-examined on every run.

## I want to know what's gone: Tier-4 dedup and five default-on librarian switches

Tier-4 pending-question dedup, the compile-time relatedness writer, delta
compile, the delta live client, and the nightly name-collision and
qualified-name scans were each on by default with an off switch. All six
switches are removed; the on behaviour now runs unconditionally:

| Removed switch | What it gated |
|---|---|
| `ATHENAEUM_TIER4_DEDUP` | Collapsing duplicate pending-question escalations by source-memory pair |
| `librarian.relatedness_writer` / `ATHENAEUM_RELATEDNESS_WRITER` | The compile-time `related:` edge writer |
| `librarian.delta.enabled` | Delta-scoped (vs. whole-corpus) compile on the deterministic path |
| `librarian.delta.live_client` | Delta-scoped compile on the nightly LLM run |
| `librarian.name_collision_scan` | The nightly exact-name-collision scan |
| `librarian.qualified_name_scan` | The nightly `name (qualifier)` entity-split scan |

A stale `athenaeum.yaml` still setting one of the four removed yaml keys
above loads fine — the key is ignored and logged with the same warning
every other removed key gets. Setting either removed environment variable
now has no effect.

If you previously set `librarian.delta.enabled: false` (or
`librarian.delta.live_client: false`) to force a whole-corpus compile
instead of a delta-scoped one, run `athenaeum run --full-compile` to get
the same whole-corpus compile for that run.

## I want to know what's gone: the retention module and key

The retention-policy enforcement module and its `librarian.retention` yaml
key are removed. Neither ever shipped a caller — no CLI command, no MCP
tool, and no hook in the librarian pipeline read it — so there is no
behaviour change to anything that was actually running. A stale
`athenaeum.yaml` still setting `librarian.retention` loads fine; the key is
ignored and logged with the same warning every other removed key gets.

This is unrelated to the live raw-intake retention reporting the librarian
pipeline still runs (the size-threshold check that WARNs when a raw source
tree crosses its configured bound) — that stays exactly as it was.

## I want to know what's gone: two deprecated yaml keys

Two yaml keys that were deprecated-but-tolerated are now removed outright:

| Removed key | Replacement |
|---|---|
| `resolve.model` | `models.resolve` |
| `contradiction.resolved_similarity_threshold` | nothing — the knob is gone; the contradiction resolver always uses its built-in default now |

`resolve.model` was the original spelling of the resolver's model knob;
`models.resolve` has been the preferred key for a long time and is the only
one read now. If your `athenaeum.yaml` still sets `resolve.model`,
move the same value to `models.resolve`.

`contradiction.resolved_similarity_threshold` tuned the cosine-similarity
threshold used to recognize a re-detected contradiction as one already
settled in the decision log. With the raw atoms it protected against now
retired on move into the wiki, the knob stopped doing anything useful and
was deprecated with a warning; it is now ignored entirely, with no
replacement to set — the resolver always uses its built-in default.

A stale `athenaeum.yaml` still setting either key loads fine; each key is
ignored and logged with the same warning every other removed key gets.

The matching environment variable `ATHENAEUM_RESOLVED_SIMILARITY_THRESHOLD`
is gone too; setting it now has no effect and produces no warning, the same
as every other removed environment variable.

## I want to know what's gone: the page-split proposal decision type

The page-split proposal decision type and its `librarian.page_split_
proposals.heterogeneity_threshold` yaml key (and the matching
`ATHENAEUM_PAGE_SPLIT_PROPOSALS_HETEROGENEITY_THRESHOLD` environment
variable) are removed. Nothing ever drafted one of these proposals — the
detector that would have raised them was never wired into the nightly
run — so the type could never actually reach the decisions queue, and
removing it changes no observed behavior.

A stale `athenaeum.yaml` still setting the removed yaml key loads fine; the
key is ignored and logged with the same warning every other removed key
gets. If an existing `raw/answers/*.md` file answers a `page-split` item
from before the upgrade, it is skipped with a logged warning rather than
applied — the same fail-soft handling any other unrecognized decision type
gets.

This is unrelated to deterministic heading-based page decomposition, which
is unaffected.

## I want to know about seven one-shot repair commands that are gone in 0.24.0

Each of these commands existed to repair data left behind by one specific,
now-fixed bug. Once the underlying defect was fixed, the command had nothing
left to do for anyone running a current install — so it is removed outright
in 0.24.0, with no deprecation period and no replacement:

| Removed command |
|---|
| `athenaeum auto-memory prune` |
| `athenaeum auto-memory prune-index` |
| `athenaeum auto-memory prune-code-entities` |
| `athenaeum dedup-oversize-escalations` |
| `athenaeum storage prune-dispositions` |
| `athenaeum storage audit-h1-redaction` |
| `athenaeum paste-cleanup` |

**If you are upgrading from an older release and still have the pre-fix data
on disk** (for example, you skipped several releases, or your knowledge directory
predates the engine fix each command was written around), run the command you
need on your *current, pre-upgrade* release before upgrading — each one is
dry-run by default, so you can check first whether it finds anything to do.
Once you upgrade, the command itself is gone; its one-time job cannot be run
again from a newer release.

## I want to know what changed in the MCP decision-queue tool responses

The `resolve_question`, `resolve_merge`, `review_audit_item`, and
`raise_decision` MCP tool responses (and the matching `athenaeum` Python
helpers, `answers.resolve_by_id` and `answers.raise_pending_question`) no
longer carry a handful of legacy keys that duplicated other fields:

- **`error`** is gone everywhere it appeared. Read **`message`** instead —
  `error` was always an exact copy of it (or `None` on success).
- **`block`** is gone from `resolve_question` and `resolve_merge`. Read
  **`resolved_block`** instead — on these two tools it was, and still is,
  always `None`: both defer the actual question/merge rewrite to the next
  `ingest-answers` tick, so neither ever rewrites anything synchronously.
- **`block`** is gone from `raise_decision` (and the underlying
  `answers.raise_pending_question`). Read **`raw_block`** instead — `block`
  was always an exact copy of it (the newly rendered queue block on
  success, `None` on failure).

Nothing else changed: `ok`, `error_code`, `message`, `deferred`,
`answer_file`, `decision_id`, `raw_block`, and `resolved_block` (where it
already carried real data, e.g. `answers.resolve_by_id`) are all unchanged.

## I want to know what replaced `split-oversize`

`athenaeum split-oversize` is removed, along with the module behind it.
Running it now prints which command replaces it and exits non-zero
(every command removed in 0.24.0 does the same, instead of the generic
"unrecognized command" error). There is no deprecation period, but the
pointer is immediate: use
`athenaeum recompile` (`candidates`, `plan`, `apply`) instead. It covers
the same job (restructuring a page that has grown past the size
invariant) through the maintained pipeline — a candidate scan, a
shadow-only planner, and an applier that keeps the original page as a real
parent with its own summary rather than degrading it into a bare link
list, which the retired command's output sometimes did.

`librarian.oversize_page_action: split` still loads — it is a value, not
a key, so it is not covered by the removed-key warning above — but it now
resolves to `review` instead of actually splitting anything, with one
warning per run pointing at `librarian.page_recompile.mode`. Set that
instead if you want pages restructured automatically: `mode: auto` with
`auto_apply_class: structure-only` applies a validated plan unattended
during the nightly run, the nearest equivalent to what the old `split`
action and `--auto` flag did together. `librarian.oversize_page_action:
log_demote` is unaffected and keeps its current meaning.

## I want to know about the removed read-flag spellings and `retire-pages`

The old spellings that the 0.31.0 notes promised to remove are gone. Each one now fails
with a message naming its replacement; nothing is silently ignored.

| Removed | Use instead |
|---|---|
| `athenaeum retire-pages` | `athenaeum retire` (same flags) |
| `--with-pii` on `recall` and `enumerate`; `--include-excluded` on `entity` | `--include-sensitive` |
| `athenaeum serve --excluded-fields` | `--sensitive-reads` |
| `ATHENAEUM_SERVE_EXCLUDED_FIELDS` | `ATHENAEUM_SERVE_SENSITIVE_READS` (`athenaeum serve` refuses to start while it is set) |
| MCP arguments `with_pii` and `include_excluded` | `include_sensitive` (the call returns an error naming it) |

`athenaeum status` also no longer prints the `Oversized pages (warn/flag)` line or the
`pages_warn` and `pages_flag` keys of `--json`; read the page-recompile backlog block instead.

## See also

- Guides — [Daily operation](daily-operation.md) · [Troubleshooting](troubleshooting.md)
- Modules — [retention](../modules/retention.md) · [librarian](../modules/librarian.md)
- Design — [provenance shape](../design/provenance-shape.md) (§8.8, `bucket:`/`valid_until:` contract)
- Reference — [exit codes](../reference/exit-codes.md) · [configuration](../reference/configuration.md)
