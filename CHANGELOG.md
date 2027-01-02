# Changelog

All notable changes to Athenaeum are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

From 0.25.0 on, each release opens with a short `**Summary.**`
paragraph and its `**Upgrading from ...**` steps, followed by sections headed with the Keep a Changelog names, in
this order and only the ones that apply: `### Removed`, `### Changed`,
`### Added`, `### Fixed`, `### Security`. Each heading appears once per
release, so release-notes tooling can parse them. Release sections before
0.25.0 are in [CHANGELOG-archive.md](CHANGELOG-archive.md), kept as they were
written.

From the release after 0.29.0 on, a change the summary calls
security-relevant also gets an entry under `### Security`, so a reader who
scans the headings finds it. Likewise, a release that changes how
`sync.mode: integrate` behaves names that change in its
`**Upgrading from ...**` block for `sync.mode: integrate` users, even while
the mode is experimental.

Entries under `[Unreleased]` follow seven conventions, so a release section
can be read in a minute:

- Within each heading, behaviour changes come first. Docs and measurement
  entries open with `Docs:` and follow them as a trailing group, so the
  upgrade-relevant lines are found first.
- An internal slice name (such as `S3a`) is never used without a gloss
  saying what that slice does.
- Bullets are not separated by blank lines; a blank line comes only before
  and after a heading.
- When a release carries two themes, its summary opens with a one-sentence
  headline for each.
- A change the summary lists as a behaviour change goes at the head of
  `### Changed`, even when it also fixes a bug, so a reader who scans
  `### Changed` for what to check after upgrading finds it there.
  `### Fixed` holds fixes that only restore the behaviour already documented.
- A measurement entry is one or two sentences plus a link to its report; the
  numbers, intervals and follow-up issues live in the report.
- Measurement reports and eval-harness changes are not a theme. When a
  release ships any, its summary ends with one sentence naming them, for
  example "It also ships two measurement reports and an eval-harness change;
  neither changes behaviour." Each eval-harness change gets its own entry
  opening with `Eval harness:`, after the `Docs:` entries, rather than
  being folded into a report's entry.

The 0.30.0 section was revised after its cut to follow the conventions on
behaviour changes and measurement entries, and its Upgrading block gained the cost of the index refresh
`athenaeum run` now does; the 0.33.0 section was revised after its cut to
add the `erasure.key_source` and `athenaeum[keychain]` entries, to say in its
Upgrading block that they are new, and to name the removed `athenaeum.store`
module (athenaeum#3672) and, later, to note the `SECURITY.md` response-time
change, name the breaking changes not marked `**BREAKING:**` and the commands
added outside the storage theme, and mark internal `### Added` entries
(athenaeum#3675); the 0.34.0 section was revised after its cut so that
its summary opens with one headline sentence for each of its three themes
(athenaeum#3757), lists every caller-visible break, not only the four witness
entries marked `**BREAKING:**` (athenaeum#3753), and names
`librarian.undo_window_days` in its upgrade bullet as a setting to review
(athenaeum#3756); the 0.35.0 section was revised after its cut so that its
summary says the session-start hook adds a line to the session's context,
read by the model, rather than showing a notice (athenaeum#3769); the 0.36.0
section was revised after its cut so that its summary names
`athenaeum keys` and `athenaeum access log` among the added commands
(athenaeum#4061); the 0.37.0 section was revised after its cut so that its
summary names all eight exports whose signatures changed and says which
`storage:` settings stop a command (athenaeum#4337); the 0.38.0 section was
revised after its cut so that step 1 of its Upgrading block names the `mcp`
extra and says how to check the installed `mcp` and `fastmcp` versions
(athenaeum#4428). Earlier release sections are kept as cut.

Release cadence and support: releases ship when their changes are ready, on
no fixed schedule, so sometimes several land close together (two minors can
share a date). Only the latest release is supported, and breaking changes
ship without a deprecation period. See the
[support policy](docs/guides/install.md#support-policy), and
[Running athenaeum in production](docs/guides/stability.md#running-athenaeum-in-production)
for how to pin and upgrade under it.

The witness ledger is the separate `athenaeum-witness` package (import
`athenaeum_witness`), installed with the `witness` extra. It is experimental:
it is not part of the athenaeum public API, is not covered by semver, and is
subject to change without notice. From the release after 0.27.2 on, changes to
it get their own line in the release section, separate from `athenaeum`
entries. Up to 0.33.0 it was bundled inside the athenaeum wheel under the name
`promptwitness`.

## [Unreleased]

### Changed

- Eval harness: the escalation quote eval accepts a merge that says in one sentence that releases never
  ship on a Friday and that the release notes do go out then, in any of the usual wordings. It now
  refuses "not published" and "no longer published" as it refused "never published" (athenaeum#4619).

### Added

- `athenaeum privacy prune` counts the private records of withheld values that nothing points to, and
  `--apply` removes those found unused for 30 days (`librarian.unused_record_days`). When a place that
  can hold a pointer cannot be read, it removes nothing and says so (athenaeum#4516).
- `athenaeum doctor` and the dry run of `athenaeum storage move-private` count and name the memory
  pages that have a file a privacy rule picks among their sources, such as those made before the rule.
  A second list has the pages where this cannot be told (athenaeum#4524).
- `athenaeum privacy withhold <page>` takes a value off a page again after you answered `not private`, also while that answer waits to be carried out; a later note with the value leaves a pointer and asks nobody (athenaeum#4584).

### Fixed

- **A question about "a private page" says what to do, and `dismiss` closes it (athenaeum#4583).** A
  question raised by a note that gave text to a private page said neither where to act nor that an
  answer changes no page, and `athenaeum ingest-answers` held every answer to it, `dismiss` too. It
  now says both, and `dismiss` closes it, also one that an older release held. Any other answer is
  held and written nowhere. A note gets one such question instead of one for each thing it raised;
  the private file lists them all under its id. And when the model takes a company that has a public
  page for a person, the questions of that note stay in the public queue. See
  [Privacy rules](docs/guides/privacy-rules.md).
- A private location on a disk that is not connected is no longer made anew, with a second page for a
  person or a second key. While the folder of a location that held something is missing or empty,
  nothing is written there, the notes that need it stay in `raw/`, and `athenaeum doctor` names it.
  Nor is a second key made when the settings choose another location and the key is still in the old
  one: the log gives the command that moves the files. After you emptied a location on purpose, run
  `athenaeum storage forget-location <name>` (athenaeum#4580).
- A note about a page whose private disk is not connected waits (athenaeum#4580).
- An edit you save while a run merges a note into that page is no longer written over. The page stays
  as you saved it, and the note waits in `raw/` for a later run (athenaeum#4593).
- A note that failed after one of its pages was written, or whose run was killed there, added its text to that page again on each further run, batch and live. Its questions are now asked before its pages are written, and a new committed file, `wiki/_note_progress.json`, records as hashes which lines such a note added and which questions it asked, until its raw file is removed. It is a hint only: a page is left alone when all these lines are on it now (athenaeum#4562).
- A question about a page that the same note is about to make says that the page did not exist yet (athenaeum#4562).
- The same goes for the text of a page that was made straight from a note with its own `uid`, `type` and `name`: it is not added a second time. And no question says "Nothing was written" about what an earlier run of the same note wrote; a row in the drop ledger names the note and the reason (athenaeum#4562).
- When a note is tried again, its questions and its row in the drop ledger do not quote it if it gave text, or may have given text, to a page in a private place (athenaeum#4562).
- In a live run, a raw file that cannot be removed ends the work on that note only. The log names the file, and the other notes go on (athenaeum#4562).
- When one note updated the same page twice, for example because the model returned it under its name and its alias, only the last update was kept. Each update now starts from what the one before made of the page, batch and live. An update that gives the page just what the one before gave it, in the same place, is left out and logged (athenaeum#4573).
- A note that reaches its own call or time limit between two updates of one page leaves that page alone until it is tried again, instead of writing half of what it has for it (athenaeum#4573).
- A note that gives the `uid` of a page and asks not to email somebody is now asked about in a live run as in a batch run, when the request could not be applied. Before, the live run used the note up and asked nothing (athenaeum#4589).
- "Do not email Ada Quill, write to bo.lark@example.com instead" marked the page that has that address, and nobody was asked. An address that is only where to write to no longer counts as the one the request is about, and neither does the address of somebody other than the person the request names. No page is marked then, and one question shows the note and whose the address is (athenaeum#4589).
- "Stop emailing" and "never email" are recognised as requests not to be emailed. The guide lists the wordings that are, and what to do with others (athenaeum#4589).
- A batch run records the address of a note's sender in the contact record of the person it made, or asks, as a live run does. When a run stops after it made the page and before it recorded the address, the next run does it, batch and live. So it does when the address could not be written. When the note made no page of a person, the log says that the address, half masked, is not recorded (athenaeum#4588).
- A note that names its sender waits in `raw/` in a batch run too while the decision queue cannot be read (athenaeum#4588).
- A live run goes on when a row of the drop ledger cannot be written: only that note fails, stays in
  `raw/` and is tried again, as in batch. The raw file of a note of which a part was left out is now
  removed after its rows are written (athenaeum#4581).
- A private folder that cannot be written no longer ends a batch run with a traceback while the store has no key yet. In both modes the log names the folder, the notes that need the key stay in `raw/`, the others are compiled and the run exits 1. `athenaeum status` shows the next try of a note that pauses (athenaeum#4596).
- A batch run goes on as well when that row is of a note that changed on disk while it was compiled
  (athenaeum#4581).
- A batch run writes the row about a request not to email that nobody was asked about before it
  removes the raw file. When the row cannot be written, the note stays in `raw/` and is tried again,
  as in a live run (athenaeum#4581).
- A note once found to belong to a private page stays hidden from callers who may not read that page,
  also when a later try fails for another reason or the list of such notes is damaged
  (athenaeum#4526).
- The row `raw_values_in_history` of `athenaeum doctor` said `ok` for a raw folder that is a git
  submodule, or a link that leads into one, though nobody had looked at the files. It now warns and
  names each. A link that leaves the repository and comes back is followed as the system follows it,
  also where it has `..` after another link (athenaeum#4600).
- The first `recall` after a server start no longer reads every raw file: what the privacy rules need
  of each is kept with the search index (athenaeum#4526).
- `athenaeum doctor` names the memory files that a privacy rule picks because their frontmatter
  cannot be read (athenaeum#4526).
- A page that `storage.routes` keeps in a vault is now found by a `uid` with `@`, `:`, `.` or another
  character that is no letter, digit, `_` or `-`. A later note with that `uid` is used up when the page
  has all of it. One that says more waits, and `athenaeum doctor` names it with the right reason. A
  note that an earlier version held for this is tried again once you edit it (athenaeum#4590).
- A memory that joins a cluster no longer leaves a second `wiki/auto-*.md` page (athenaeum#4582). The cluster keeps the file name of its own page, and text added to that page is kept when its members change. What a memory no longer says does not come back on a page nobody edited. A page that records only other memories is no longer written over. A ``## From `` heading in a code block is now text.

### Security

- Internal: the CI test job and the packaging check install uv, twine and pyroma by version and sha256 hash. What `pip install athenaeum` resolves is unchanged (athenaeum#4512).

## [0.40.1] - 2027-01-01

**Summary.** 0.40.1 is a security release, and it makes 0.40.0 faster on large stores.

- **Security-relevant.** Text and file names of notes meant for a private place could be committed to
  the wiki ([GHSA-7cw4-mvrx-f4pc](https://github.com/Kromatic-Innovation/athenaeum/security/advisories/GHSA-7cw4-mvrx-f4pc)).
  This also completes the fix for
  [GHSA-cgfj-3wqq-pf5c](https://github.com/Kromatic-Innovation/athenaeum/security/advisories/GHSA-cgfj-3wqq-pf5c).
  Upgrading is not enough on its own: read "What to do" in the advisory if you keep whole pages in a
  private place, by a privacy rule, a route or a mapping, or if other programs send corrections.
- **Faster.** `athenaeum doctor`, `athenaeum run` and the figures for `athenaeum status` read less.
- **What changes for scripts.** A command given a folder that is no store now exits 1. Many exited 0
  before, and some 2.

**Upgrading from 0.40.0**

1. Stop scheduled runs and syncing on every computer that shares the store, and upgrade all of them.
2. If one of the cases under "Security-relevant" is yours, follow the advisory before you turn runs on
   again. `athenaeum doctor` has a row `drop_ledger_private_notes` for one of the files it names.
3. Turn runs and syncing on again. Coming from 0.39.1 or earlier, follow [I want to upgrade to
   0.40.0](docs/guides/upgrading.md#i-want-to-upgrade-to-0400) and install 0.40.1.

### Fixed

- A run on a large store is no longer slowed down by reading the settings. `athenaeum.yaml` is still
  read each time and refused when it is missing or empty, but the same text is parsed once, and the
  search for pages of a private type opens only pages that changed since the last run
  (athenaeum#4574).
- A note that asks not to email somebody and names several addresses raises one question, which
  says how many addresses it has; answer with the names of the pages to mark `do_not_email`. So
  does a note of your own about one address, when no page could be marked. Before, both could end
  in `athenaeum drops list` with no question (athenaeum#4553).
- A note that only looks like such a request ("do not email this on") is not asked about, unless
  a caller who may not read contact details wrote it about one address. `athenaeum drops list`
  has it, with the reason (athenaeum#4553).
- The answer to such a question no longer marks the wrong one of two pages with the same name, and
  a page whose name begins with a word such as "Skip" can be named. Give the uid, as in
  `Ada Quill (aaaa0001)`, when several pages have the name (athenaeum#4553).
- An answer that names a page without a `uid`, or one whose frontmatter is not valid, holds that
  question alone. Before, `athenaeum ingest-answers` ended with exit code 2 and applied no other
  answer after it (athenaeum#4553).
- The reason put on a page marked `do_not_email` is the sentence with the request, never the whole
  note (athenaeum#4553).
- One byte that is not valid UTF-8 in `wiki/_pending_questions.md`, `wiki/_pending_merges.md` or one of their archives no longer stops every `athenaeum run`. The run names the file and the line, asks nothing, applies no answer, leaves the four files as they are, goes on with the rest and exits 1; a note with a question to ask waits in `raw/` until the file is repaired. `athenaeum doctor` names every such file, what to do and how many notes wait; the summary of `athenaeum ingest` and the session-start hook say that the queue is closed (athenaeum#4534).
- A changed file that athenaeum may not read no longer stops the automatic commit: the commit leaves it out and a warning names it (athenaeum#4534).
- One byte that is not valid UTF-8 in `_attribution_observe_report_acks.jsonl` no longer makes every note fail (athenaeum#4534).
- A failing test assertion no longer prints the environment, tokens included: the tests that put an
  environment into an assertion compare first and report names, and a new check in the suite finds
  such an assertion by its syntax tree (athenaeum#4559).
- `athenaeum decisions unfold` also takes back the fold of the contact records: the restored person has their records again, and the other one loses only what the merge added. When one of the records was changed since in what the merge touched, or the merge is from before this version, it changes no contact record, names the files and exits with 1; the pages are restored all the same (athenaeum#4558).
- `athenaeum retire` names the contact files of a person that stay: `.retired` records, the record of somebody else that took their values over in a merge, and the undo copies with their end. `contact:<uid>` also finds the `.retired` records of that person and removes them with `--force-retire`; before, it called the person unknown. When something says that the private folder had contact records and it is not there or is empty, `retire` refuses a person's page unless `--force-retire` is given; and it says "committed" only on a store with git (athenaeum#4570).
- `athenaeum repair --contact-records` no longer folds contact records because of a merge that was undone. A merge undone by an earlier version is not recognized (athenaeum#4558).
- `athenaeum doctor` takes much less time on a large store: it reads each contact record once for all
  checks, and says on stderr which check comes next when one may take long. Every command reads the
  break-glass grants again only when they changed; each read under one is still logged
  (athenaeum#4575).
- A command given a `--path` that does not exist, or that is no store, says so and exits 1. Many
  printed an all-clear such as "0 values to withhold" and exited 0, and some made files there
  (athenaeum#4566).
- `athenaeum doctor` no longer counts pages without frontmatter, such as the files `athenaeum init`
  puts in `wiki/_schema/`, as contact records that could not be read (athenaeum#4567).
- The `raw_values_in_history` row of `athenaeum doctor` follows every link in `raw/` as it was
  committed. It said `ok` without a look when the link on the disk was another one, was inside
  `raw/`, or was spelled otherwise, and it called a loop a link out of the repository
  (athenaeum#4522).
- A page or note whose frontmatter is not valid YAML no longer counts as private when one plain
  `type:` line says what it is. Any doubt about the type keeps it private. `athenaeum doctor` counts
  the files whose frontmatter cannot be read, pages among them only when a private type is set, and
  says what to correct. It names the first 20 of each kind, and all with `--all-names`
  (athenaeum#4576).
- A short-lived memory counts again from the compile that sees only a link target changed
  (`[[alice]]` to `[[bob]]`), or only a `#` line in a code block. When a merge of other pages
  repoints a link on the compiled page, the end date moves once. Comparing a note with its page now
  takes time in proportion to its length; before, 3,000 paragraphs with values withheld took 41 s
  (athenaeum#4544).
- A short-lived memory whose source has an `excerpt` or `claim` of several lines expires. Before, its
  date moved at every compile (athenaeum#4544).
- Removing expired undo copies at the end of `athenaeum run` checks the undo area once, not once
  for each copy and each store location. The run says how many it removes before it starts
  (athenaeum#4592).
- `athenaeum run`, `ingest`, `session-end` and every other command that takes the run lock no longer
  make a folder at a path that does not exist before they exit 1 (athenaeum#4592).
- `athenaeum run` writes a start line and a done line with the time for each step after its last phase:
  the search index, the undo copies and the status figures. Before, minutes could pass without a line
  (athenaeum#4592).
- The figures `athenaeum run` measures for `status` and `doctor` no longer hold the run lock, read each
  page once instead of several times, and stop after 15 minutes, or 5 where `ingest` measures them
  before its work. `athenaeum status` then names the
  figures that were not reached and how old they are, and the next run begins with them
  (athenaeum#4592).

### Security

- The records athenaeum keeps in `wiki/` about its own work, such as the drop ledger and the list of
  deferred notes, name and quote no note that a privacy rule or a route keeps, or may keep, in a
  private place. An id stands for the note; on your machine `athenaeum drops restore` and
  `athenaeum drops list --include-sensitive` find it while the copy for undo is kept. `athenaeum
  doctor` counts older rows of the drop ledger that quote such a note
  ([Records in the wiki](docs/guides/privacy-rules.md#records-in-the-wiki)).
- A label in a list, such as `access: [personal]`, is read on a raw note as it is on a page. A
  question about files that no run takes, and the lists `athenaeum storage migrate` moves into the
  wiki, have ids for private notes too. The new command `athenaeum intake unrecognised` lists such
  files with their names.
- A note that gave text to a page in a private place is neither named nor quoted in those records and
  in questions, also when an earlier run on the same machine made the page.
- `athenaeum decisions unfold` asks no question when the page was folded into one that is in a
  private store. It says so on the terminal and exits with 1.
- The plan of a page split is recorded without the values a privacy rule flags in the names,
  descriptions and summary it proposes.

## [0.40.0] - 2026-12-31

**Summary.** 0.40.0 is about privacy: athenaeum keeps private values off pages, and asks you when
it is not sure.

- **New.** Privacy rules say what is private and where it goes. One ships and needs no setting. It
  looks for email addresses, phone numbers and street addresses. A rule can also keep whole pages in
  a private store.
- **What changes.** A compile moves such a value to a private place and leaves a pointer. Only you
  can let one stay, and you are asked about each that the model does not call private. A page that
  would get a value nobody has decided about is not written (`athenaeum privacy holds`).
- **What stops.** If a store had a `storage:`, `privacy:` or `access:` section and `athenaeum.yaml` is
  missing or empty, nothing is written, and most commands exit 1. Other sections do not count.
- **Security-relevant.** Remote callers get a fixed text in place of withheld values, and of flagged
  values in notes that are not compiled yet. Log lines show addresses and numbers half masked. A
  do-not-email mark on any contact record of a person counts. See `### Security`.
- **Cost.** A compiled text with flagged values takes one more model call, with the small model.
- Serving over HTTP with sign-in and `sync.mode: integrate` are still experimental.
- It also ships an eval-harness change; it does not change behaviour.

**Upgrading from 0.39.1**

The guide has the details: [I want to upgrade to
0.40.0](docs/guides/upgrading.md#i-want-to-upgrade-to-0400).

1. Run `athenaeum run`, so that no old note waits. Then stop scheduled runs, syncing and
   `athenaeum serve` on every computer that shares the store.
2. Upgrade every one of these computers, with your extras.
3. List values you know to be public in `wiki/_pii-allowlist.yml`, each with a `reason`.
4. Run `athenaeum reindex` on every computer.
5. Run `athenaeum doctor` on every computer, and follow each `fix:` line of a `WARN` or `FAIL` row.
6. Run `athenaeum privacy settle --all --dry-run`. It only counts the values on your pages.
7. Run `athenaeum decisions scrub-pii`, which counts the values in the files of the review queue.
   Before you run it with `--apply`, copy what you need from the drafts in `wiki/_pending_merges.md`:
   there it deletes email addresses and phone numbers and keeps them nowhere, also a public address or
   a number that only looks like a phone number. `athenaeum storage lint-pii` shows the values.
   Cleaning files does not clean earlier commits, and the next push sends them, also if nothing was
   pushed before.
8. Name a private location for withheld values, or back up the folder `excluded/`: without a location
   the values stay there, on the computer that made them.
9. Turn runs, syncing and `athenaeum serve` on again. After the first run, answer
   `athenaeum decisions list`.
10. If you use `sync.mode: integrate`: do not sync before every computer is upgraded. The file
    `wiki/_store/settings-seen` of two computers is now joined and keeps the names of both; an older
    version holds it for you instead.

### Changed

- A store that had a `storage:`, `privacy:` or `access:` section stops when it is gone. An empty
  or missing `athenaeum.yaml` stops every write, `run`, `reindex` and `serve --transport
  http`; `recall`, `decisions list` and the local `serve` go on, with a warning. The message says how to restore it, or which key to write to go on with the
  defaults. A `storage:`, `privacy:` or `access:` that had content and is now empty stops them
  too; delete its line if you emptied it on purpose. A store that never had one of the three goes on as
  before. If you deleted the file on
  purpose and committed that, this stops you at the first run: write `auto_recall: true`
  into a new `athenaeum.yaml` to go on (athenaeum#4552).
- A privacy rule that had a file in `privacy-rules/` and is in no file or setting any more
  stops athenaeum in the same way, and so does a `privacy: rules:` that held rules and has
  nothing after it. The message names the rule and the command that brings it back. If you
  removed it on purpose, name it under `privacy: removed_rules:`, or write `rules: []`. A rule
  you removed and committed before the upgrade is not asked about (athenaeum#4552).
- When a privacy rule moves a page that had been folded into another one, the text it had
  before the fold is kept beside it in the private store, as `whole-pages/_folded-<page>`, and
  `athenaeum decisions unfold` says where it is.
- A section such as `storage: 7` that is not a set of fields is refused like broken YAML.
  `athenaeum doctor` and the session start warn about an empty file and a misspelt
  `storage:` key (athenaeum#4552).
- `athenaeum reindex` and every other index build stop when the settings cannot be used;
  the old index stays in use (athenaeum#4552).
- `ingest-merges`, `ingest-answers`, `reresolve-questions`, `access migrate`,
  `dedupe persons --apply` and `decay-sweep --apply` exit 1 and say on stderr that
  `athenaeum.yaml` cannot be used, where they did nothing and exited 0
  (athenaeum#4531).
- So do `privacy settle`, `privacy scrub` and `privacy holds`: the rules they go by are in
  that file (athenaeum#4552).
- So do `repair`, `storage move-private`, `pii-restore`, `fold-migrate`, `dedupe
  wiki-pages`, `access log archive`, `calibration review` and `close-not-applicable`, and
  `decisions scan-retractions`, `revalidate`, `recompare` and `scrub-pii`. Some of them
  reported that there was nothing to do (athenaeum#4531).
- **A page with an email address, phone number or street address that nobody decided about
  is no longer written.** Just before any page others may read is written, its text is
  checked against the privacy rules. A flagged value that no person has cleared, by an
  answer or in `wiki/_pii-allowlist.yml`, holds the whole page: nothing is taken out, the page
  keeps what it had, and the note, answer, merge or correction it came from is kept. Values
  already in a page's text do not hold later changes to it, but they do hold a split, or a
  merge into another page. **Before the first compile
  after upgrading, run `athenaeum privacy settle --all --dry-run`**, which only counts, to
  see how many pages have such values; `athenaeum privacy settle --all` takes every value you
  have not cleared off them, at one model call or more a page. There is no setting that turns the
  check off (athenaeum#4002).
- **A compile no longer takes out an email address or phone number that no privacy rule
  looks for.** The older step that removed them from compiled pages is now a command,
  `athenaeum privacy scrub`. If a rule replaces the shipped one and leaves out the `email`
  or `phone` detector (`detectors: []` leaves out both), and no sensitivity class routes
  its matches, those values stay on compiled pages, and in questions and merge proposals too.
  `athenaeum doctor` warns when that is so. With a routed class a value leaves a pointer and a
  record where it left a gap. A value whose field a setting stores nowhere (`to: []`) is still cut
  (athenaeum#4003).
- Notes taken in as they are and auto-memory pages now go through the librarian's privacy
  decision too, at one model call for each new text with flagged values (athenaeum#4002).
  In a run without a model those values are withheld until one can be asked (athenaeum#4000).
- `athenaeum pii-restore --apply` leaves a page as it is, and exits 1, when an address to put
  back is not cleared. List an address from `pii.restore.safe_email_exact` in
  `wiki/_pii-allowlist.yml` too (athenaeum#4002).
- The text of a bounce record does not repeat its address, which is in the `identifier`
  field (athenaeum#4002).
- A person page named by one word, such as a first name, is no longer matched,
  hinted or given long-note passages by that word inside a longer personal name,
  such as "Alex Longname". Some real mentions beside a capitalised word are now
  missed. When a note is merged into a person page with a one-word name or alias and
  also names others with that word, the merge is told their names and to leave out
  what the note says about them. The classifier is told the same about a person it is
  offered as a hint. Pages already filled this way are not changed; see
  `athenaeum correct-notes` (athenaeum#4511).
- When the librarian compiles a page, it now looks at each email address, phone
  number and street address on it. The value moves to its private place and leaves a pointer
  that `include_sensitive=true` resolves. What the model does not call private is withheld too,
  also where the pattern matched ordinary text, and you are asked (athenaeum#4000); the
  pointer's record holds the exact text. What you have cleared stays. Text with such values costs
  one more model call. It counts against the run's spend limits; `models.privacy` or
  `ATHENAEUM_PRIVACY_MODEL` sets the model. The text of a question a merge raises for
  you goes through the same step. A value whose field a `storage.routes` entry stores nowhere
  (`to: []`) is cut before the model is asked, and everything the detector flags is then
  lost, look-alikes included. An older release does not resolve these pointers. See
  [Privacy rules](docs/guides/privacy-rules.md) (athenaeum#3999).
- A remote caller who may not read contact details is not told of a queue item that names an
  address or number half masked (`a***@example.org`): questions about whose an address is, merge
  proposals because of one, and audits of such decisions. A question whose text is kept in a
  private store is listed only for a remote caller who may see such text.
- A note from a caller who may not read contact details waits for your answer where it is
  about an address: a statement about one, a request not to be emailed, the address of the
  note's sender, or a conversation whose text was about to go to somebody else's page. On your
  computer the question says whose the address is; `keep it` files the statement on that
  person's page. For a request not to be emailed, which is offered first, `keep it` marks the
  page `do_not_email` with the reason and the date. Several such requests about one address are
  one question, which shows every different note; an answer that names an older `fingerprint`
  of it is refused as `stale`. When such a note has other text, the question says that no
  answer takes it up, and the reply to the answer says where it is kept. A remote caller is not shown these questions, in no list, count
  or digest, unless it signed in and may read contact details. Every note saved over HTTP now says in its
  `athenaeum_source` label what the caller could read (`channel`, `may_read`); a note saved over HTTP
  without it, or one with a `source` of `remote:…`, counts as from a caller who may not. Notes from your own
  tools, and from callers who may read contact details, are filed as before. See
  [Privacy rules](docs/guides/privacy-rules.md).
  A note from such a caller whose `uid` holds a value a rule flags stays in `raw/`, and no page is
  looked for.
- `read_entity` over HTTP gives a caller who may not read a page in a private location the
  answer for a uid that no page has, also in a store without an `access:` policy, and with
  `include_sensitive` too. On your computer the answer still says that the page is withheld.
  No reply to a remote caller names a folder of the server: a path is relative to the
  knowledge folder, or the file name alone. A refusal has one text for every remote caller.
- Log lines, those of the server's libraries too, show an email address as
  `c***@example.org` and a phone number by its last two digits. Log files that are there are not
  changed: on macOS `~/Library/Logs/athenaeum-run.log`, on Linux
  `~/.local/state/athenaeum/schedule-run.log`.
- `athenaeum decisions list`, `next`, `digest` and `review` print no control or format
  character of a queue item, and put `|` in front of each further line of a text somebody
  wrote. `review` prints the word of each option, such as `[approve]`,
  beside what it does. What an option does always comes from this version of athenaeum, not
  from `wiki/_decision_presentations.jsonl`; only the recommendation is read from that file.
  A `fingerprint` from before the upgrade can be refused as `stale`: list the item again.
- Text that goes into the files of the review queue (questions, the drop log, refused
  pages) follows the privacy rules like a page, without a model call except for the text of a
  question a merge raises: a value nobody cleared is a pointer there. On your computer `athenaeum decisions list
  --include-sensitive` and `athenaeum drops list --include-sensitive` show the values, and
  `values_withheld` counts what an item still withholds. A remote caller sees a fixed
  marker for each value, and the counts, cuts and fingerprints in its replies are made from
  the text with the markers. It sees its own id for each
  item, `rid-` and 24 letters, made with the store's own key; list the queue again to get the
  new id for one from before. Decisions are answered on the computer that holds the knowledge
  folder, where answering takes both ids. In any text a remote caller gets, of the queue or of a
  page, a word or number of 12 or more hexadecimal digits is `[id withheld]`, except the uid of a
  page in a link, a file name or after `uid`, and its searches look at the pages as they are
  shown. The full-text index has a second table for that, which makes it about
  twice as large. **Run `athenaeum reindex` once after the upgrade**, on each computer: it writes the
  full-text index anew and embeds only the pages with such words, or with a pointer, again. The nightly `athenaeum run` does it too. Until
  then a session end and `remember` leave the index as it is, so new notes are not found in it,
  and a full-text search by a remote caller takes seconds. The key is made when a run
  needs it and when `athenaeum serve` starts; without one, the ids in a remote reply are
  empty. Local output and the files keep their ids, but the sentence a short-name answer adds
  to a page no longer names the decision. A remote `set_capture_rule` gets one reply, whatever
  the queue and the policy hold, and no id: proposed rules are listed on the computer that
  holds the knowledge folder and for a caller with the right `manage-policy`, and a digest offers at most one at a time. Remote
  callers can file 200 such proposals a day (UTC) in all. When a remote caller raises a decision a value in it
  is not kept. A question
  that is already open is not raised again because of this. Files from before are not
  changed: `athenaeum decisions scrub-pii`, which covered merge proposals only, now covers
  them too (without `--apply` it only counts), and `athenaeum doctor` warns while it finds
  values there. In the drafts in `_pending_merges.md` `--apply` deletes a value and keeps it
  nowhere: copy what you need first. Values can still remain in these places:
  - `_corrections_parked.json`: the address, value and note of a correction that waits;
  - `_pending_merges.md`: the older check of `scrub-pii` still covers it, for email
    addresses and phone numbers only (athenaeum#3997);
  - `_triage_recommendations.jsonl`: what the researcher wrote;
  - `_stuck_files.json`, `_quarantine.jsonl` and `_pending_retractions.jsonl`: rows from before
    the upgrade;
  - names of notes and files;
  - answers somebody typed;
  - notes set aside in `wiki/_quarantine/`, which stay whole, and out of commits when they
    were held out in `raw/`;
  - git history.

  `athenaeum doctor` does not look at the parked corrections, the recommendations, those
  three files, the notes set aside or git history, and does not warn about typed answers. See
  [Privacy rules](docs/guides/privacy-rules.md).
- For Python code, `subject_population.apply_raw_member_subject_population` now needs the
  `store`.
- Every remote caller, also one who may read contact details, and any caller of a server with
  `serve.sensitive_reads: off`, sees a note that is not compiled yet with the fixed text in place of each value a privacy rule
  flags, in `recall` and `enumerate_entities`, and searches it as it is shown. A value from
  `wiki/_pii-allowlist.yml` is covered too until the note is compiled, and a note whose file
  name or `uid` holds a value is left out. A note that a rule for whole pages sends to a private store is left
  out too, for a caller over HTTP also when the store has no `access:` section. `relevance_policy` covers the values in rules and in its error text;
  `hash` is null then. The reply and the errors of every other tool follow the same rule. On
  your computer nothing changes. Until the index is built anew, such a
  caller's search finds no note that is not compiled yet.
- With `sync.mode: integrate`, the file `wiki/_store/settings-seen` of two computers is joined: it
  keeps the names of both. Upgrade every computer before you sync again (athenaeum#4552).
- Notes that an older version saved and that are not compiled yet are treated as from somebody
  else when their label does not say that they are yours. Answer the question about such a note,
  or run `athenaeum run` before you upgrade.
- Rules proposed with `set_capture_rule` over HTTP: in a store without an `access:` section no
  caller over HTTP is shown them, the owner included, also when signed in. Use `athenaeum
  decisions list` on the computer that holds the knowledge folder.
- The records of dropped notes (`_drops.jsonl`), of notes that failed or were set aside
  (`_stuck_files.json`, `_quarantine.jsonl`) and of retracted sources
  (`_pending_retractions.jsonl`) in `wiki/` hold no value a privacy rule flags, street
  addresses included, unless `wiki/_pii-allowlist.yml` names it. That goes for the excerpt and the
  reason of a dropped note, too. Of the rows from before, `athenaeum decisions scrub-pii --apply`
  changes those in `_drops.jsonl` only (athenaeum#4490).
- When the page of a batched merge is gone by the time the result is collected, the note
  now stays in `raw/` and a later run reads it again. The other pages the note is about
  wait for that run too, so none gets the note twice.
- A caller of the MCP server who may not read a withheld value gets the fixed text
  `[sensitive:<rule> — value withheld]` where the page holds a pointer, in every tool's
  answer. This covers a server with `serve.sensitive_reads: off`
  (the `remote` profile) and a caller without read access to the place that keeps the
  values. The full-text index, the vector index and the keyword search hold the fixed text
  for every pointer, so no search finds a page by a pointer's id, the owner's included,
  and the text a hook adds to a turn shows the fixed text. Files, and the pages the owner reads on the command
  line and the local server, are as before (athenaeum#4510).
- With a `relevance-policy.md` that cannot be read (or a folder in its place),
  the search index holds no raw intake note, and `athenaeum reindex` says so. Compiled pages are indexed as
  before (athenaeum#4492).
- `ClassifiedEntity`, `EntityAction` and `ProcessingResult` have new fields that stand before existing
  ones. Python code that builds one of them must name its arguments: by position,
  `category_confidence`, `unwritten_why` or `relevance_drops` would be lost.
- Python code that builds a search index over raw intake folders must set a
  caller: without one, `refresh_search_indexes`, `build_fts5_index` and
  `build_vector_index` now raise `NoCallerError`. Wrap the call in
  `with acting_as(Caller.system("cli")):`, with `from athenaeum import Caller, acting_as`. Your own script or Python
  code that passes raw intake folders without a caller stops with that error
  (athenaeum#4492).
- Routing values by sensitivity class (`sensitivity.routing.enabled` with a class
  route, or `access.contact_details: protect`) still works as before, and now logs
  a deprecation warning that names the class and prints the privacy rule to use.
  `athenaeum doctor` shows the same. From 0.42.0, routing values on a pattern
  match is refused. Keep the route for now: rules do not cover raw notes or the fields of pages that are there
  (athenaeum#3998).
- `sensitivity.routing.classes.<name>.action` written as an unquoted `off`, `no`
  or `false` is now refused. It was ignored until now and the class was still
  routed: write `action: "off"` in quotes to stop routing it, or `action: route`
  to keep it. An unquoted `on`, `yes` or `true` still means `route`. Any other
  value that is not text, which was also ignored, is now refused. `athenaeum
  doctor` fails on a routing setting that cannot be read (athenaeum#3998).
- A phone number written directly before another number is now found, and the
  reported value is the phone number alone: `(555) 010-0177 12 Harbour Road` gives
  `(555) 010-0177`, where nothing was found before, and `5550100177 48 Maple
  Street` gives `5550100177`, not `5550100177 48`. A house number, year or date
  before a phone number (`12 555-010-0177`, `2026-04-23 5550100177`), and a next
  line that starts with a number, no longer hide it either. An unformatted
  ten-digit id that starts with 2 to 9 looks the same as a phone number, so one
  written beside a number or a date is now reported too. Some spellings are still
  missed, such as `917 555 0177 48`, where nothing but spaces groups the digits,
  and the second number in `5550100177 555-0100`, which was covered before. This
  applies everywhere a phone is detected: compiled pages, `athenaeum storage
  lint-pii`, `athenaeum outbound-lint` and the privacy rules' `phone` detector.
  After upgrading, `athenaeum storage lint-pii` can report numbers it missed, and
  an allowlist entry that holds the old wide value (`5550100177 48`) no longer
  matches: shorten it to the phone number (athenaeum#4498).
- Three more ways of writing a phone number are now found, everywhere a phone is
  detected: with a 1 in front (`1-555-010-0177`, `1.555.010.0177`,
  `1-(555) 010-0177`), whole in parentheses (`(555-010-0177)`, reported without
  them), and a French number in pairs (`+33 1 23 45 67 89`). Some numbers that are
  not phones look the same and can now be reported: in parentheses, an unformatted
  ten-digit number that starts with 2 to 9 (an id, or a size in bytes), or a list
  of three numbers with three, three and four digits; a code or a version number made of a 1 and then three,
  three and four digits, with hyphens or dots; and a list that starts with `+33`,
  one digit and four pairs.
  Still missed are `1 555 010 0177` with spaces only, `(15550100177)`, and numbers
  in pairs from other countries (`+45 12 34 56 78`). `athenaeum storage lint-pii`
  can report numbers it missed before. `(5550100177) 48` is still reported with the
  parentheses and the 48. A long line of unformatted numbers is also
  checked much faster (athenaeum#4500).
- A configuration that still sets `librarian.auto_apply_proposals.disagreement_trigger`, removed in
  0.38.0, no longer gets a removed-key notice (athenaeum#3383). The setting still has no effect; delete it.

### Added

- **How the privacy rules read text (athenaeum#4490).** `git@host:path` and `ssh name@host` are
  commands, not email addresses. A `uid` flagged as an address or a written phone
  number is replaced by a made one; digits alone stay. A later note that says a replaced uid finds
  its page. A link with the old uid does not. A rename rebuilds `wiki/_index.md` and names markdown
  links as well as wikilinks. A
  `wiki/_pii-allowlist.yml` that cannot be read counts for nothing, and `status` and `doctor` say
  so. With git history on, a run still stops at its first commit, before it writes, as for any
  file it cannot read.
- **An allowlist entry that cannot be used is named (athenaeum#4490):** `athenaeum doctor` and
  the run give its line number, never its value.
- `athenaeum privacy scrub` takes email addresses and phone numbers off pages compiled
  before the check before a write, and keeps each one off the wiki. It asks no model and
  counts only unless `--apply` is given. It leaves what you said is not
  private, and values that a setting stores nowhere (athenaeum#4003). It never prints a
  value, and says where it keeps what it takes off.
- Whole pages can be kept in a private store. A privacy rule with
  `select: {label: ...}` or `select: {page_type: ...}` and `to: {store: ...}` picks pages by
  their label or type; `privacy.labels.key` names the frontmatter key of the label (default
  `access`). `athenaeum run` moves the pages at its end: they leave `wiki/`, the search
  index and the undo copies, and no page's label or text changes. Earlier git commits still
  hold them, and there is no undo command, so look first with `athenaeum storage
  move-private`, which lists the pages, what would stay and why, and the links to them, and
  moves with `--apply`. **The first run after you add a rule moves every page it picks.** See
  [Privacy rules](docs/guides/privacy-rules.md#keep-whole-pages-in-a-private-store)
  (athenaeum#4486). With such a rule, and only then:
  - No step starts a public page for one that is in a private store: a structured note, a merge
    answer, a correction, `owner set` and a batch that was sent before the page moved all keep
    what they have.
  - A note that needs a private store that is read-only or on a disk that is not connected
    waits, and is tried again until the store takes it; nothing of it is written before. A
    note that names a private page adds its text to a public page once at most. `athenaeum
    doctor` counts the notes that wait and those that were left, in live and batch mode.
  - A note is not committed when a rule picks its label or type, or when it has none and there
    is such a rule. It is deleted once it is compiled, as every note is, and can then be
    brought back only within `librarian.undo_window_days`.
  - A memory file under `raw/auto-memory/` that a rule picks is compiled into no page, stays in
    `raw/` and is not committed; `athenaeum doctor` counts it, and the committed list of memory
    groups does not name it. Every other memory file is treated as without the rule.
  - `recall` and `enumerate_entities` show a raw file that a rule picks only to a caller who may
    read the private location the rule names.
  - A page that is private as a whole keeps the email addresses and phone numbers in its text.
  - `read_entity` shows a moved page to a caller who may read its location, and joins the
    contact record under the record's own right to read, as for a public page. Anyone else gets
    the answer for a uid that no page has.
  - A page that already links to a moved page can still be written. A link to a person whose
    contact record is in the same location as whole pages is allowed when the person's page
    is public.
- Privacy rules: `privacy.rules` in `athenaeum.yaml`, or one rule per file in
  `privacy-rules/*.yaml` or `*.yml`. A rule has a name, a description, optional detectors and
  exactly one destination, and a bad rule is refused when it is loaded. One rule
  ships, `contact-details`. A rule's `in:` already applies to the named frontmatter field
  of new notes. See
  [Privacy rules](docs/guides/privacy-rules.md) (athenaeum#3998).
- `wiki/_privacy_clears.jsonl` records the values you said may stay on a
  page, by a keyed hash and never the value. `athenaeum doctor` names the rules that do
  not act because a sensitivity class routes the same values (athenaeum#3999).
- `athenaeum privacy settle` takes the flagged values off pages that are already there, except
  those you cleared, and asks you about each that the librarian does not call private.
  `athenaeum privacy holds` lists the page writes that were held. The run summary counts them
  and `athenaeum doctor` warns about recent ones. No value is ever shown (athenaeum#4002,
  athenaeum#4000).
- A note or memory held for privacy is tried again as soon as something that decides about it
  changes, such as the allowlist or a decision about its page. Until then no model is asked
  about it again. A hold for want of an answer, or because a detector failed or a recorded
  decision could not be read or written, does not wait for a change; it is tried again less
  and less often (athenaeum#4002).
- The longest wait before a failed batch, or a file that waits after a failure that was not
  its own, is tried again is 20 hours instead of 24, so a nightly run that starts a little
  early does not skip it (athenaeum#4002).
- **No model lets a flagged value stay on a page.** The librarian only takes values off. What it
  does not call private is withheld too and raises one question in the decision queue for each
  page it was on, without the value in it. `private` keeps it off the page and is not asked
  again; `not private` puts it back where its pointer stands. Without an answer it stays private.
  When the librarian took the value for something harmless, `athenaeum decisions list
  --include-sensitive` shows the words of the page it went by, as a hint nobody checked. List what
  you know to be public in `wiki/_pii-allowlist.yml`, and it is not asked about. See
  [When nobody is sure](docs/guides/privacy-rules.md#when-nobody-is-sure) (athenaeum#4000).
- A flagged value nobody has cleared is also cut out of the name of a new or renamed page, and so
  out of its file name, the index and links; only an entry in `wiki/_pii-allowlist.yml` lets it
  stay there. The page is called "Ann Reed (3f9a2c41)", with a mark made from its own id, and no
  other note joins it by the shortened name, so there can be a duplicate to merge. Pages that exist
  keep their names. `athenaeum privacy holds` lists shortened names, and
  `athenaeum entity rename --drop-old-name` leaves the old name out of the aliases and headings. A
  write from anywhere else that brings such a value into a page's name, `preferred_name`,
  `description`, aliases or file name is held, as for its text. See
  [Names of pages](docs/guides/privacy-rules.md#names-of-pages) (athenaeum#4000).
- While no model has answered, a model is asked again on later runs and you are not;
  `athenaeum privacy holds` counts both. A value whose question is gone from the queue is asked
  about again, unless your answer stands. `athenaeum doctor` counts the values that wait without
  a question, in the row `privacy_questions` (athenaeum#4000).
- A value you call not private goes back on its page, and its private record is removed
  after that, unless another page still points to it. This includes text that earlier versions
  took off a page while nobody could decide about it. An answer that cannot be carried out at
  once is tried again on every run, and `athenaeum privacy holds` lists it. See
  [Putting a value back](docs/guides/privacy-rules.md#putting-a-value-back) (athenaeum#4001).
- A contact value whose owner is unclear is stored once: the suspect file names the private record
  and holds no value. `athenaeum attribution show` and `place` work as before. Each run changes at
  most 500 suspect files from earlier versions, and `athenaeum doctor` counts the ones that are
  left. A value placed on the wrong person can be placed again after you take it off that contact
  record, and `place` says so. After a merge, `place --as own` means the person who stayed. With
  an `athenaeum.yaml` that lost its settings, both commands give that as the reason instead of "no
  parked suspect" (athenaeum#4517).
- A question about whose a contact value is, or about the address of a sender, does not name a
  person whose page is kept in a private store. For the first kind no question is asked: the run
  says how many there are, and `athenaeum attribution show` shows each. For the second the full
  question is in `whole-pages/_questions.md` of that store
  (athenaeum#4486).
- A question that a note raises about a public page does not quote the note in the public queue
  when the same note gave text to a page that is kept private, as far as the model recognised
  whom the note is about. The full question is in the private store (athenaeum#4486).
- When a page moves to a private store, every open question and merge proposal that names it
  by its uid or file name, or is about it, goes there too, not only one that quotes it (athenaeum#4486).
- Frontmatter fields a note brings along are checked against the privacy rules too, each text
  and number in them on its own. One that is private, or not clear, leaves a pointer, and the
  rest of the field stays. When a setting names a private location for such values, the first
  question about a field offers a rule that keeps it private on every page. Only your `approve`
  adds the rule, as a new file in `privacy-rules/`. What no detector flags is not noticed
  (athenaeum#4000).
- More than three undecided values of one rule on one page are one question, with the answers
  `private`, `not private` and `one by one`. `athenaeum decisions list --include-sensitive` shows
  the values a privacy question is about, and `read_entity` with `include_sensitive` also shows
  what is withheld in a frontmatter field (athenaeum#4000).
- `not private` and `approve` are only taken from the owner's own command on this machine, in a
  terminal or with `athenaeum decisions answer --confirmed-by-owner`; the record of the answer says
  which it was. Over MCP and from an answer file they are refused for good, and the reply has the
  command to use (athenaeum#4000, athenaeum#4001).
- `athenaeum decisions answer --shown-fingerprint current` answers a question about a withheld
  value as it is now, and prints it (athenaeum#4000).
- `athenaeum privacy holds --json` prints an object: `holds` has the list of held writes, and
  `withheld` counts the values that wait (athenaeum#4000).
- Values taken off a page that are in `excluded/` only because no setting names a place for
  their rule stay out of every commit athenaeum makes, like the attribution files beside them.
  `athenaeum doctor` counts them (athenaeum#3999).
- When a run files contact values, a contact record that is not text is passed over with a
  warning instead of stopping the run. Reads that say whether somebody may be contacted
  still stop at such a file (athenaeum#3999).
- `privacy.labels` keeps a note with a stricter label off a looser page. The note goes to
  the private location `private_part` names and the page gets a pointer to it; the note is
  not sent to the merge model for that page, and no page's label changes. A label that
  cannot be told counts as the strictest, a stricter note is not committed in `raw/` (also
  with `librarian.hold_unscreened_raw: false`, which is about unscreened values), the
  committed cluster report counts stricter memories instead of naming them, and
  two pages with different labels are not merged. Each note has its own card, read back
  before the raw file is removed; `athenaeum doctor` names notes whose label cannot be read.
  `recall` and the entity listing show a raw file that stays for one of these reasons only
  to a caller who may read the private location. A question such a note raises is listed
  only for that caller, and the queue file calls the note by its card. `metadata.access`
  counts as a label. A page that will not take the pointer gets the note tried a few times
  and then set aside, as for a page that cannot be written; a full or read-only disk is
  waited out. The drop ledger calls the note by its card too, and `drops restore` takes that name or the note's own. An answer about such a note is held and never re-submitted as an unlabelled note. A record of a structured note that cannot be parsed counts as the strictest label, and `remember` keeps a written label with no `privacy.labels.order` too. Off unless `order`, `unlabelled` and
  `private_part` are set. See
  [privacy rules](docs/guides/privacy-rules.md) (athenaeum#4490).
- What you answer about a withheld value holds. Each row of `wiki/_privacy_clears.jsonl` has a
  seal made with the store's key, so a row that somebody changed lets no value stay. `private` to a question that was left open by a stopped
  `not private` takes the value off the page again, and a run closes such a question when it has
  finished the answer. See [Who is trusted with
  what](docs/guides/privacy-rules.md#who-is-trusted-with-what) (athenaeum#4000, athenaeum#4001).
- Eval harness: layers for privacy decisions, which report apart from everything else how often a
  private value is wrongly cleared, and which public values are hidden without a question
  (athenaeum#3999, athenaeum#4000).

### Fixed

- `read_entity` and `athenaeum entity` name the file of a contact record only together with the
  contact details. Without them `contact_record_path` is `null`, unless the page itself is the
  record, and the new field `contact_record`
  says whether there is a record.
- The label that says where a raw note came from can be read back whatever frontmatter the note
  has. Where the note's own block takes no line, the label stands in a block above it, and only
  that one counts. A note an older version labelled in a block that cannot be read counts as one
  from somebody else.
- `athenaeum doctor` names the notes for a private place that wait or were set aside, from the
  first failed try, and says what to do about them.
- A split names no page that goes to a private store on a public page, in a queued question or in
  the record of refused links, and a large page that belongs in a private store is not split.
  `athenaeum status --scan` counts and lists the pages whose `related:` names a page in a private
  store, and the nightly run says how many large pages it leaves alone for that reason.
- `athenaeum run` that has no right to a file or folder it needs ends with one
  line and exit 1, not a traceback. `doctor` warns when something that is no file stands in
  place of `wiki/_pii-allowlist.yml`. A later note finds the page made for a flagged `uid` also
  after that address was put on the allowlist or its rule was changed, and that page counts also
  when it has left the wiki for a private store, so no public page is started. Where there is a
  place for private pages and the store's key cannot be read, a note with a `uid` of another
  system waits. A list of private places that cannot
  be read, or is no regular file, is taken as damaged: the notes that may need it wait, and the
  run does not stop (athenaeum#4490).
- **A note nothing is made from leaves a trace in batch mode too** (athenaeum#4542). In `--batch-mode` a note the classifier assigned to nothing was deleted without a row in the drop ledger, so `athenaeum drops restore` could not find it, a note with a stricter label also got no card, and `librarian.drop_action: quarantine` was not applied. Both ways of running now write the same row and card. Also, the synchronous run checks whether a label changed before it checks a page for held values, as batch does, so a page that is not written records no hold.
- A do-not-email mark counts on whichever contact record of a person it is. Versions up to 0.39.1
  read the first of several records only, so a mark on another one was not seen until a nightly run
  had copied it to the page. `read_entity`, `athenaeum recall --include-sensitive` and
  the calls adapters use now read all records of the person, with their addresses, numbers and
  bounce marks. When one of them cannot be read, the answer is that the person is not to be mailed,
  and why. `athenaeum doctor` names whose mark was not seen, in the row `do_not_email_marks`
  (athenaeum#4550).
- A do-not-email mark stays when a contact record is folded into another one. Versions up to 0.39.1
  carried over its addresses only, so after an approved merge of two people the one who stayed had
  both addresses and no mark, when only the contact record had it. The end of an address that stands
  at the top of a bounce record, private sections, fields of your own and text below the fields are
  carried as well; what has no place goes below the fields, under a heading that says where it is
  from. A merge is refused while a contact record that may be the absorbed person's cannot be read.
  A caller who may not read the contact records and approves a merge over MCP merges nothing;
  `athenaeum ingest-answers` on the machine does it later.
  `athenaeum doctor` names the people whose mark an earlier fold lost, in the row
  `do_not_email_marks`: look at them once after the update (athenaeum#4556).
- A contact record is only ever the one of the person its `uid` names. A new record whose file name
  is taken by somebody else gets another name. This holds for every command that makes a contact record. Two runs
  that file one address under `emails` for two people at the same moment give it to the first one
  only. `athenaeum storage migrate-pii --rename-name-email` no longer
  replaces a page or a contact record of somebody with the new name, and no longer removes a page
  whose file name differs from the new one in capitals only. `migrate-pii` refuses when the contact
  record in its way cannot be read, keeps the text below the fields of one it adds to, and ends
  with 1 when a page is not text. A rename that was stopped halfway is finished only when neither
  page was changed since.
  `athenaeum doctor` names the
  people whose contact record may be under somebody else, in the row `contact_record_owner`. See
  [A contact record under the wrong
  person](docs/guides/troubleshooting.md#a-contact-record-under-the-wrong-person) (athenaeum#4545).
- A `daily` or `weekly` memory with no start date no longer gets a later expiry each
  time a run writes its page again. It counts from the compile that first put it on the
  page or last changed its text there, and the page's `valid_until` then stands for it;
  file times are no longer read. A timestamp in a file name is now read as the local day
  of its instant.
- A page no longer takes the expiry of one memory when another on it has no bucket and
  no `valid_until`, and folding two pages no longer gives the result an expiry or a
  bucket that only one of them had (athenaeum#4541).
- The latest date among the memories of the winning bucket now counts, and a
  `valid_until` you write or remove on a compiled page stays until a memory new to the
  page lasts longer.
- A note with only text between two `---` lines at its start (a sentence, a list, a
  number) is compiled again instead of stopping the run. The text stays in the note's
  body, and no `originSessionId` is written into it (athenaeum#4543).
- A date or number YAML cannot build (`due: 2026-13-45`) stays text instead of stopping
  the run. The source label of a dropped file is written where it can be read
  (athenaeum#4543).
- A recompile whose shared page goes to a private store plans no link to it and says so in
  its result (`shared-page-not-linked`), where it reported `attach-refused` after a plan
  that looked fine (athenaeum#4535).
- Counts by day were off by one for some hours of each day, west of UTC in the evening
  and east of it in the morning: `athenaeum status` (nights since page-recompile
  progress, plans applied in the last 7 days), the age of a waiting decision, and the
  queue depth by day. A UTC timestamp is now read as the local day of its instant, and
  a count is never negative. The decision budget's item age, which can withhold
  auto-apply, now counts whole 24 hours, so your time zone does not move it.
- When `athenaeum.yaml` is there but cannot be used, `athenaeum doctor` now has a
  failed `settings_file` row and exits with 1, and the Claude Code SessionStart hook
  `index-check` says so. Before, for a YAML mistake, an unreadable file or a file that is
  not a list of settings, neither said anything while every compile and save was
  refused.
- A batch run that a later run collects no longer sends a merge request for a
  person the note was only offered as a hint. It costs one request less, and the
  page is changed only when the classify result names it (athenaeum#4513).
- A value in `athenaeum.yaml` with a YAML tag that does not fit it, such as `!!bool text`, is
  reported as "a value in it cannot be read", without the value.
- `athenaeum doctor` now warns, in the `attribution_files` row, when a place your
  settings chose holds attribution files or withheld values that git ignores, so they
  are never committed: an edited `.gitignore` block, or a line of your own. It covers
  contact records there too, gives a count and the ignore file, and changes nothing. A
  folder inside some other repository than the store's is not checked. The start of a
  run now takes out athenaeum's ignore lines for the attribution files once you have
  chosen a place, instead of waiting for the next use of the key (athenaeum#4507).
- `athenaeum doctor` no longer says `ok` when git could not look. The
  `raw_values_in_history` row warns, and says how many committed raw files could not
  be read and which raw folders git could not list (a damaged or partial repository,
  a permission error, a timeout, no `git`). It now reads the files `HEAD` holds, so
  one whose removal is only staged is still read. The `attribution_files` row warns
  the same way when git cannot say what it tracks or what its commits hold, and
  in a shallow clone, where older commits cannot be seen (athenaeum#4508).
- More `athenaeum doctor` rows no longer answer over what they did not read.
  `raw_values_in_history` now reads the history of a knowledge folder that sits inside
  a parent repository, and of a folder committed in another letter case; it warns when
  a repository has commits but the current branch has none, as after a lost ref.
  `storage_history` warns when the `.git` at the knowledge root is one git cannot read.
  `undeclared_vault_data` warns about records and folders outside the corpus that could
  not be read, and `multi_target_divergence` counts the records it could not read. A
  committed link that leads out of the repository stays a warning until you take it out
  of git and list it in `.gitignore` (athenaeum#4508).
- `athenaeum doctor` now contacts no git remote and starts no file system monitor, hook or
  signature program: an object a partial clone lacks is reported as not read. In a
  parent repository it runs no filters, and reports the files they cover as not read
  (athenaeum#4508). A `raw` folder committed as a link to another folder of the
  repository is read where it leads.
- `athenaeum doctor` output is harder to misread: characters that do not print, such as
  a line break in a file name, are written as escapes, and the
  `undeclared_vault_data` and `multi_target_divergence` rows give counts and locations
  (athenaeum#4508).
- A note or page with a very long unbroken word, such as pasted base64 data, no longer holds
  up a run. The search for email addresses took time with the square of the word's length;
  now it grows with the length, and finds the same addresses. The same is true for a street
  address with many blanks after `Apt` or `Suite`. Two numbers of more than 4,300 digits with
  a hyphen between them no longer stop the check with an error (athenaeum#4514).
- The digits of a UUID, such as the session id in a footnote, are no longer taken for a phone
  number. About one random UUID in 120 was, everywhere a phone is detected: compiled pages,
  `athenaeum storage lint-pii` and `migrate-pii`, `athenaeum outbound-lint`, the drop log, the
  merge queue, sync and the privacy rules. A phone number beside a UUID is still found
  (athenaeum#4002).
- A page type that a `storage.routes` rule keeps whole in a private location is kept there
  whatever starts the page: structured notes and `athenaeum owner set` write it there, as
  compile does for other notes. When the location cannot take it, the note waits in `raw/`.
  When it already has the page, the note stays there too, and after three tries `athenaeum
  doctor` counts it as held until you change it. A merge answer or a correction that would have to
  start such a page is refused, and no page is made of auto-memory notes when that type is
  kept private. If you have such a rule, look for pages of the type in `wiki/`: they are not
  moved by themselves. [Routing](docs/modules/routing.md#whole-pages-in-a-vault) says how to
  move them, and `athenaeum doctor` counts them (row `pages_kept_elsewhere`). Without such a
  rule nothing changes.
- Of a note whose `type:` is kept out of the search index only a new page of that type is made.
  When the note is also about something else, the whole note is kept on a card in that private
  location. Each page in `wiki/` it is about gets one line that points to the card, and you are
  asked about a page of another type that was not made. When no page of the type comes of the
  note, or the location is not marked `sensitive`, nothing is written from it, and it stays in
  `raw/`, outside commits. This holds for auto-memory files as
  well, and for a type in a list, in rows of JSON or in frontmatter that cannot be read. It
  also holds for a note that `remember` or another command writes. `recall` and
  `enumerate_entities` show such a raw file at most to a caller who may read that location.
  Several types in one text, `entity_type` and records of JSON over several lines count too.
- A note that an interrupted run had already made into a private page is removed when the page
  has all of its text. A later note about such a page is tried three times and then waits, in
  batch mode as well.
- `athenaeum doctor` counts quarantined files, memory pages and committed raw files made of notes
  whose type is kept private. The committed list of failed notes does not name such a note.
- With a privacy rule for whole pages, or a type kept in a private place, `recall` shows a note
  that waits to be compiled to callers without the right to every private place only after a run
  has finished on that machine. A server with a cache folder of its own does not show them.
- Every other auto-memory file is screened before it is compiled, also one that gives no page
  type.
- The frontmatter of a note or page is read also when blank lines, a byte order mark or
  an HTML comment stand before it, by every command. `remember` adds its fields to that block and
  writes the stricter of two `access:` levels. While a privacy rule selects pages by label, a
  note whose frontmatter cannot be read is not compiled and not committed, and `athenaeum
  doctor` names it.
- A note about a page in `wiki/` whose type is kept out of the search index waits until that
  page has moved or the setting has changed, and is then tried again by itself.
- When a page for a private location cannot be made or written, the note stays in `raw/`. A page
  that is kept there whole keeps the email addresses and phone numbers in its text.
- The letter case of a page type in `storage.routes` and `storage.mapping` no longer matters.
  Two settings that send one type, in two spellings, to different places are refused at load.
- A structured note or a correction of a type that is sent to another searched store starts its
  page there, as other notes do. One of a type sent to a location that is neither searched nor
  marked `sensitive` stays in `raw/`.
- `athenaeum doctor` no longer starts git for every committed raw file, which took
  minutes on a store with thousands of them. With a routing or discard rule
  configured, the `raw_values_in_history` row now reads them through a few shared git
  processes, and reports the same paths and classes. Files git fails to read, and
  files with unusual names (such as one with a line break), still get git processes
  of their own. Permission is still asked file by file (athenaeum#4504).
- A search index rebuild also removes a raw note that a changed relevance policy marks
  `never`. With a policy in place, the first rebuild after
  upgrading reads each indexed raw note once per index (twice with the vector
  backend) (athenaeum#4492).
- `athenaeum doctor` now fails on a `relevance-policy.md` that cannot be read
  (athenaeum#4492).
- When a store lies below a folder that is itself called `_attribution`, a commit athenaeum
  makes in the repository around it leaves out the attribution files too (athenaeum#3999).

### Security

- Remote callers without the right to read contact details get a fixed text in place of each value
  a privacy rule withholds. They are not told of questions about whose an address is
  (athenaeum#4510).
- In a note that is not compiled yet, every remote caller gets the fixed text in place of each value
  a rule flags. A search for such a caller looks at the note as it is shown.
- Each item of the decision queue has an id of its own for remote callers, and other long hexadecimal
  words are `[id withheld]`.
- Log lines show email addresses and phone numbers half masked.
- A store that had settings writes nothing when `athenaeum.yaml` is missing or empty, and
  `athenaeum serve --transport http` does not start (athenaeum#4552).
- A do-not-email mark counts on whichever contact record of a person it is (athenaeum#4550).

See [What remote callers see](docs/guides/upgrading.md#what-remote-callers-see).

## [0.39.1] - 2026-12-29

**Summary.** 0.39.1 is a security release. It fixes two problems, each with its own
advisory: private contact files were committed to the store's git history by default
([GHSA-jwh6-r966-mx84](https://github.com/Kromatic-Innovation/athenaeum/security/advisories/GHSA-jwh6-r966-mx84)),
and the HTTP server started without sign-in when `athenaeum.yaml` could not be read
([GHSA-f9x6-pg9r-rj9q](https://github.com/Kromatic-Innovation/athenaeum/security/advisories/GHSA-f9x6-pg9r-rj9q)).
Upgrading is not enough on its own: read "What to do" under `### Security`.

### Changed

- `athenaeum run`, `athenaeum ingest` and `athenaeum session-end` exit with 1, and write or commit nothing in the store, when `athenaeum.yaml` is there but cannot be read or parsed. The message names the file and, for a YAML mistake, the line. `session-end` still refreshes the search index. While the file is broken, commits and writes made through the store are refused. `athenaeum serve --transport http` does not start. `athenaeum description backfill --apply` and `athenaeum recover-parked --apply` exit with 1 instead of 0. Everything else behaves as before and now logs a warning. A missing or empty file still means the defaults. See `### Security`.
- A run stops with exit 1 before it compiles anything when the key that protects the hashes of contact values is there but cannot be read, does not hold a key, or cannot be moved to where it belongs. The message names the file and says what to do. Such a key used to be replaced with a new one without a word, and the values set aside earlier no longer matched it.
- `athenaeum doctor` has a new row, `attribution_files`. It says when private contact files are on this machine only, are still in `wiki/`, are in earlier commits, or would be part of a commit you make by hand, and when `pii: excluded` makes them part of every commit. It fails when their key cannot be used. It never prints a value or the key. See `### Security`.
- A push logs a warning when it sends commits that hold private contact files and that nobody has pushed yet. It still pushes.

### Security

- Private contact files are no longer written to `wiki/` or committed from there. **What was exposed:** when a contact value looks like it belongs to somebody else, athenaeum sets it aside in a file that holds the value as plain text. The file name and its log rows use a hash protected by a secret key. On a store with no `storage.mapping.pii`, which is the default, the key, the set-aside values and their logs were written to `wiki/_attribution/` and `wiki/_attribution_*.jsonl`, and each run committed them. Whoever has the key can work out the phone numbers and addresses behind the hashes. **Who is affected:** any store that compiled a note without `storage.mapping.pii`; the key was written with the first one. A store that sets it is affected only if it compiled before it was set, or while `athenaeum.yaml` could not be read or parsed. **What changed:** with no private location configured, these files go to `excluded/` in the store, and no commit athenaeum makes includes them, so this machine holds the only copy. The next `athenaeum run` moves the old ones there and never overwrites a key: a second one is kept beside the first as `_key.from-wiki`. A pull or sync keeps the key on this machine when the remote holds another. A store that names a location for `pii` commits what it did before, and that includes the built-in `excluded`, which is a folder inside the store. Contact records that a store with no `storage.mapping.pii` keeps as pages in `wiki/` are not changed by this. **What to do:**
  1. Stop scheduled runs and syncing on every machine that has the store, and set `librarian.push_after_run` to `false`.
  2. Upgrade athenaeum on every machine. An older version writes the files to `wiki/` again.
  3. Run `athenaeum doctor` and read the `attribution_files` row.
  4. Run `athenaeum run` on each machine before it pulls from the others. The first machine's commit takes the files out of `wiki/`, and pulling it by hand first can delete another machine's copy.
  5. If the row says earlier commits hold the files: when those commits were never pushed, remove `wiki/_attribution*` and any `excluded/_attribution*` from history before the next push. When they were pushed and others can read the repository, treat the key and the set-aside values as disclosed. athenaeum does not rewrite history for you, and other clones and forks keep their copies.
  6. Back `excluded/` up outside the repository.
  7. Turn pushing, syncing and scheduled runs back on.
- `athenaeum serve --transport http` no longer starts without sign-in when `athenaeum.yaml` cannot be read or parsed. **What was exposed:** the server read a broken file as an empty one and started without the `serve.auth` issuer, the `access:` policy and the tool limits in it. In that state it listens only on the local machine, but a reverse proxy or tunnel on the same machine counts as local. When such a proxy also replaced the public host name with `localhost`, somebody without a token could read wiki pages and save notes. **Who is affected:** a server whose sign-in is set only in `athenaeum.yaml` and that was started while the file was broken. With the issuer or `--profile remote` on the command line, 0.39.0 refused to start. **What to do:** if the server was ever restarted while the file was broken, look in its log for `Host/Origin guard: on`, which is off when sign-in works, and check `raw/remote-session/` for files you do not expect.
- A broken `athenaeum.yaml` no longer lets private notes into a commit. **What was exposed:** athenaeum used the default settings when the file could not be read or parsed. On a store that keeps private records in a location of their own, or holds raw notes back until they are screened, that turned both rules off. With a YAML mistake, `athenaeum ingest` and `athenaeum session-end` committed raw notes nobody had screened and exited 0; `athenaeum run` stopped with an error and committed nothing. `athenaeum run` did the same as the other two only when the file was valid YAML but not a list of settings. **What to do:** if your `athenaeum.yaml` was ever broken, look at the commits from that time for files under `raw/` and contact pages in `wiki/`.

## [0.39.0] - 2026-12-28

**Summary.** 0.39.0 has three themes. Taking back a decision now takes back
everything that decision did (athenaeum#4359, athenaeum#4461,
athenaeum#4462). A model can read the pages behind a queued question and
recommend an answer, and may settle two narrow kinds of item if you allow it;
both are off by default (athenaeum#4355, athenaeum#4360, athenaeum#4361,
athenaeum#4362). And the refactor that gave every module one job is finished,
so many names have a new import path (athenaeum#3324, athenaeum#3366). It is a
MINOR release because it adds commands and settings, and removes import paths.

For most users:

- Breaking for Python code that imports from a submodule: many names moved, and
  the old path is gone. `athenaeum.__all__` has the same names as before, and
  code that imports only from `athenaeum` keeps working. The moves are listed
  under `### Removed` and `### Changed`.
- Breaking for scripts: `athenaeum dedupe persons --apply` stops with exit 1
  when the store's pages are not committed to git. `athenaeum decisions unfold`
  takes the run lock, so it can exit with 75, and it and
  `athenaeum decisions challenge-coordinate` exit with 1 when something is left
  to undo. No command, flag or setting is removed.
- Behaviour changes: `dedupe persons` merges fewer pairs without asking you. A
  waiting command no longer breaks the run lock of a process that is still
  running; `librarian.lock_break_stale_after` now only decides when a warning is
  logged. With `search_backend: vector`, every index refresh also refreshes the
  FTS5 index, and every command that changes pages refreshes the index when it
  ends. A full or read-only disk ends a run with exit 1 and no longer puts notes
  on hold.
- Nothing new calls a model unless you turn it on: `triage.researcher`,
  `triage.auto_settle` and a higher `librarian.classify_note_chars` are all
  opt-in. With the page reader on, `athenaeum triage run` makes up to one model
  call for each item it reads, and by default stops at 50 items or $1.00 a run
  (a run can pass $1.00 by the cost of one call). `athenaeum triage measure`,
  which automatic settling needs first, calls the model under the same limits.
  No figure for how often the page reader agrees with a person on a real store
  has been published yet.
- Security: this release is security-relevant for anyone who ran
  `athenaeum dedupe persons --apply`, or who serves a store to a reader who may
  see only part of it. See `### Security`.

**Upgrading from 0.38.0**

1. Upgrade with the extras you installed: `pip install -U 'athenaeum[mcp]'`
   for an install with the `mcp` extra, `pip install -U athenaeum` for one with
   none, `uv tool upgrade athenaeum` for `uv tool`. Then run `athenaeum doctor`.
   Its new rows are `exact_name_index` and `held_notes`.
2. Restart a running `athenaeum serve`. An older process does not take the new
   lock on the FTS5 index, and could write it at the same time as a new command.
3. If you ever ran `athenaeum dedupe persons --apply`, check the `access` of
   each page that has `merged_from`. An earlier version kept the surviving
   page's `access`, so a `personal` page merged into an `internal` one became
   `internal`. This release does not correct such pages.
4. If you have a `dedupe persons` report that you have not applied, make a new
   one with `--find`. Commit the store before `--apply`.
5. If you import from an athenaeum submodule, search `### Removed` and
   `### Changed` for each name you import and change the path. Constants and
   helper classes are not all listed one by one: the entry that starts "For a
   name that no entry here lists" says which module to look in.
6. If you call `decisions unfold` or `decisions challenge-coordinate` from a
   script, handle exit 1 (run it again to finish) and, for `unfold`, exit 75
   (the run lock is held).
7. If a scheduled run may hang, end it yourself or use `--force`: other commands
   no longer break its lock after six hours. `athenaeum doctor` names a holder
   that has shown no sign of life for two hours.
8. If you copied `examples/claude-code/session-start-recall.sh` or
   `rebuild-index.sh`, copy them again.
9. There is nothing to do for notes that were put on hold because the disk was
   full or read-only: the next run releases them.

### Removed

- `athenaeum.config.restore_operator_dimension` is removed; no command, document or MCP tool reached it (athenaeum#3343). The other writers that lived in `athenaeum.config` moved, with no alias left behind: `resolve_dimensions` to `athenaeum.dimensions`, `write_dimensions_config` and `render_dimensions_yaml_block` to `athenaeum.dimension_admin`, `write_owner_config` to `athenaeum.owner_page`, `write_default_config` and `default_llm_provider_for_new_config` to `athenaeum.init`, and `write_storage_intake_roots` to `athenaeum.storage.intake_roots`.
- Internal: the module `athenaeum.auto_memory_prune`. Its page listing, all that was left of it, moved into `athenaeum recovery-yield`, the one command that used it. No command, setting or output changes (athenaeum#3354).

### Changed

- `dedupe persons --apply` stops with exit 1 before it writes anything when the store has no git history, or when a page of the report is not committed as it is now, because it deletes the absorbed pages. Commit first, or pass the new `--without-history` (athenaeum#4427).
- `dedupe persons` marks a pair `HIGH` only when every word of one name is accounted for by the other, by the same word or by an initial; accents, titles and word order do not count. A pair whose names agree only in part, or where one page may name a second person or an organisation, is `REVIEW`, and so is one that shares only a name when it is one word or the pages' ids, employers or addresses differ. It is merged only when you set `approved: true` in the report. A pair with a shared id and no word in common is `WRONG_ID` and `--apply` never merges it. `--apply` checks every pair again on the pages as they are and leaves out one whose pages changed since the report. A page is no longer taken for the owner's because the owner confirmed or ruled on it (athenaeum#4427).
- `athenaeum decisions challenge-coordinate` now takes back what the answer wrote, for a person's answer and an agent's alike: it puts back the values the answer replaced and removes the ones it added. It also reopens every verdict athenaeum reached on those values, on any pair, and takes back the `refines:` and the open question that came of it. An answer that keeps a pair apart by itself stands, also when a `refines:` between the two pages is removed (athenaeum#4448). Before, it only marked the answer's own verdicts stale, and the values left on the pages could give the same result again. What somebody changed since is left alone and named. When anything else is left, or the answer was applied by an earlier version and so has no record, the command says so and **exits with 1** (`"ok": false` in `--json`, which gains `values`); run it again to finish a partial one. A replaced value can be put back within `librarian.undo_window_days` (7 by default), and never after a redaction. See [the guide](docs/guides/decisions.md#i-want-to-take-back-an-answer-about-where-a-page-belongs) (athenaeum#4359).
- `athenaeum decisions unfold` takes back all of an "A supersedes B" answer, not only the mark on the retired page. It puts the contested flag back on both pages, asks about the pair again in a new question made from the pages as they are now, and the ruling no longer stands. Athenaeum does not supersede such a pair by itself again. What cannot be undone is named, and the command then exits with 1 and can be run again; it leaves later changes alone. It now takes the run lock for a supersession, so it can exit with 75. `athenaeum.unfold.unsupersede_page` is replaced by `athenaeum.supersession_undo.take_back`. (athenaeum#4461)
- A waiting command no longer takes the run lock from a holder that is still running, however old its heartbeat is. It
  used to after 6 hours (`librarian.lock_break_stale_after`), so a laptop that slept that long during a run could wake to
  two commands writing the same store. The setting keeps its name and default but now only says when a warning is logged.
  A run that hangs for good must be ended, or its lock broken with `--force`; a run that crashes still frees its lock at once.
  `athenaeum status` and `athenaeum doctor` (`run_lock`) name a holder that shows no sign of life for 2 hours (`librarian.lock_warn_stale_after`).
- With `search_backend: vector`, every index refresh (`athenaeum reindex`, `run`, `ingest`, `session-end`, `retire`, `decay-sweep`, `entity rename`) now also refreshes the FTS5 index, `wiki-index.db`, and creates it when it is missing. `reindex --backend vector` does the same; `--backend fts5` builds that index alone. The `athenaeum-claude-lifecycle rebuild` worker no longer builds it in a second step and no longer writes `fts5-secondary.stamp`. The example hook scripts `rebuild-index.sh` and `session-start-recall.sh` use the same refresh and now follow the `recall:` settings on extra intake roots and globs, which they ignored; copy them again if you use a copy (athenaeum#4418).
- A merge or fold question approved by an agent, or by an answerer of unknown kind, is no longer applied as if a person had approved it. Its provenance record and its block now say `auto_applied`, and a fold that only a person may widen is refused with `fold_narrows_coordinate` and stays in the queue. A person's approval is unchanged (athenaeum#4362).
- The review-queue tools of the MCP server answer each caller from the pages they may read, and count only the items they show: `list_pending_questions`, `list_pending_merges`, `list_pending_decisions`, `queue_digest`, `list_axiom_audit`, `calibration_summary` and `scan_retraction_cascade`. An item whose pages cannot be placed is for a caller who may read every location that holds pages. The owner and the command line see the whole queue as before, and so does every reader of a store that keeps its pages in one location. Where pages are kept in more than one, a new question carries a `**Page location**:` line. See [the MCP tools](docs/modules/mcp.md).
- An answer to a question whose note is gone is no longer dropped when it says something by itself, such as "Same person: fold page `aaaa1111` into `bbbb2222`". Its text goes into intake as a new note, once, with whoever answered as its source, and `athenaeum ingest-answers` counts and names these answers. An answer that asks for nothing (`dismiss`, or `dismiss: <why>`) now creates no note even when the question stored text. See [When the note a question came from is gone](docs/guides/decisions.md#when-the-note-a-question-came-from-is-gone) (athenaeum#4416).
- `superseded_claim` on a retired page holds a passage of the other page only if the retired page's readers may read that page too. Otherwise a fixed sentence stands for it (athenaeum#4461).
- Reading a page checks each store folder once, not once for every record of the same store. Searches with the `keyword` backend and compile runs over many pages take less time.
- More names moved, with no supported alias at the old place (athenaeum#3326, athenaeum#3329, athenaeum#3330, athenaeum#3331): the contact detectors `is_pii_flagged`, `find_inline_emails`, `normalize_identifier`, `HardBounceFact`, `BounceVerdictFact`, `detect_hard_bounce_fact`, `detect_bounce_verdict_fact`, `find_hard_bounce_code`, `find_bare_smtp_5xx_code` and `find_verified_bounce_verdict_token` from `athenaeum.pii` to `athenaeum.contact_patterns`; `load_registry` and `load_target_registry` from `athenaeum.corrections` to `athenaeum.corrections_registry`, and `parse_batch_envelope` to `athenaeum.corrections_envelope`; and `rebuild_index` from `athenaeum.librarian` to `athenaeum.wiki_index` (it still works from the package root). The constants that belong to them moved too. Only `athenaeum.provider` and the retry helper `athenaeum._retry` import the Anthropic SDK now.
- For a name that no entry here lists, look in the module its neighbours moved to, since constants and helper classes went with the functions that use them: `audit_log` and `serve_auth` to `access.audit_log` and `access.serve_auth`; `batch` to `batch_transport` and `batch_state`; `corrections` to `corrections_registry` and `corrections_envelope`; `librarian` to `run_settings`, `run_bookkeeping`, `compile_file`, `memory_passes` and `tier0_marks`; `mcp_server` to `recall_service` and `remember`; `pii` to `contact_patterns`; `raw_screening` to `storage.raw_hold`; and `relevance_policy` to `relevance_policy_file`. `unfold.UNSUPERSEDE_RESTORED` is gone. A name that a module only imported from another one may no longer be there either: import it from the module that defines it, such as `RAW_FILE_RE` from `athenaeum.intake`, not from `athenaeum.librarian`.
- `EscalationItem` gains the optional field `page_type`, and `ProcessingResult` gains `pages_written`. Both come before fields that already existed, so pass the later fields by name.
- Internal: `pending_merges.write_pending_merge` takes the step that re-audits each source page as an argument, `audit`, and no longer imports it. Every caller in the package passes `audit_on_touch`, so the pages audited are the same; a caller outside the package that passes `audit_counters` must now pass `audit` too, or no page is audited (athenaeum#3333).
- `batch.execute_batch` and the request, result and error classes it uses are now in `batch_transport`, so `athenaeum audit --batch` no longer loads the run's batch code. Import them from `batch_transport`: `batch` no longer defines them, and the four `BATCH_` polling and size limits are gone from it. None is exported from the package root (athenaeum#3327).
- Text embedding moved from `athenaeum.search` to the new `athenaeum.embedding` (athenaeum#3345): import `embed_texts` and `default_embedder_id` from there, as `search` no longer defines them. Its warnings are now logged under `athenaeum.embedding`. `off_corpus.build_off_corpus_index` and `erase_off_corpus_record` now require `build_fts5_index=` and `build_vector_index=`, and `query_off_corpus` requires `get_backend=` and `degraded_error=`: pass the `athenaeum.search` functions of those names and `DegradedIndexError`. Vectors, indexes and recall results are unchanged.
- The deterministic marks a compile puts on an existing page are now in `tier0_marks`: `tier0_marks`, `tier0_handle_upsert`, `tier0_bounce_mark`, `tier0_bounce_verdict_mark` and `tier0_do_not_email_mark`. Import them from there: `librarian` no longer defines them, except that it still imports `tier0_marks` to call it. None is exported from the package root, and what a compile writes does not change. Their log lines now come from the logger `athenaeum.tier0_marks` (athenaeum#3348).
- Internal: compiling one raw file moved from `athenaeum.librarian` to a new module, `athenaeum.compile_file`: `process_one`, `_apply_tier3_results` and the helpers only they use. `athenaeum.process_one` still works from the package root. `phase_clock` and the two functions that log how long a step took moved to `athenaeum.clock`. Log lines from the moved code now carry the logger names `athenaeum.compile_file` and `athenaeum.clock` (athenaeum#3349).
- Internal: the records of files a run could not compile (the stuck-file ledger, the quarantine candidates and the never-ingest holdouts) moved from `athenaeum.librarian` to a new module, `athenaeum.run_bookkeeping`, and the getters for the run's settings (`librarian_max_runtime`, `librarian_stuck_file_threshold`, `session_end_max_runtime` and the others like them) with their defaults moved to `athenaeum.run_settings`. `librarian_run_type` stays in `librarian`, which keeps no alias for a moved name. What a run does does not change. Log lines from the moved code now carry the logger name `athenaeum.run_bookkeeping` (athenaeum#3350).
- Internal: the passes a run makes over the auto-memory files (the claim-kind and decay-bucket stamps, the owner-note bridge, the transcript receipts, the cluster pass and its merge, retire, and resolving open questions again) moved from `athenaeum.librarian` to a new module, `athenaeum.memory_passes`, with no alias left behind. What a run does does not change. Log lines from the moved code now carry the logger name `athenaeum.memory_passes` (athenaeum#3351).
- Internal: the last imports that pointed up a layer, or from policy into storage, are gone (athenaeum#3353). What is compiled, stored, spent or reported does not change, and there are no aliases at the old names. Moved: the merge ledger functions `build_merge_provenance_record`, `record_merge_provenance`, `read_merge_provenance` and `default_merge_provenance_path`, with the constants `MERGE_PROVENANCE_VERSION` and `MERGE_PROVENANCE_FILENAME`, from `provenance.py` to `athenaeum.merge_provenance`; `load_relevance_policy`, `policy_vocabulary`, `policy_hash_token`, `filter_relevance_never`, `report_never_matches`, `report_always_matches` and the two match records from `relevance_policy.py` to `athenaeum.relevance_policy_file`; `find_duplicates_in_wiki` and `convert_page_to_pointer_stub` from `authority.py` to `athenaeum.authority_pages`; `persist_witnessed_source` and `WitnessedSourceWriteNotLocked` from `intake.py` to `athenaeum.frontmatter_stamp`; and `read_memory_class` from `merge_type_gate.py` to `wiki_dedupe.py`. New required arguments: `list_pending` on `propose_wiki_page_merges` (pass `athenaeum.decisions.list_pending_decisions`), `read_file` on `filter_never_ingest` (pass `athenaeum.storage.read_file`), and `read_class` on `cross_class_precheck` and `build_cite_proposal` (pass `read_memory_class`). `validate_wiki_meta` takes `off_page` in place of `config`: pass `athenaeum.storage.off_page_fields(config)`. The store has a new method, `migrate_legacy_ledger`, which the batch ledgers call. The "kept changing under a frontmatter stamp" warning now comes from the logger `athenaeum.frontmatter_stamp`, and the warnings about moving an old batch ledger from `athenaeum.storage.legacy_ledger`.
- Internal: `athenaeum.serve_auth` and `athenaeum.audit_log` moved into the access package as `athenaeum.access.serve_auth` and `athenaeum.access.audit_log`, with no alias left behind (athenaeum#3357). Import `ServeAuth`, `build_serve_auth`, `fetch_discovery_document`, `SIGNING_ALGORITHM`, `record_tool_call` and `resolve_audit_log_file` from `athenaeum.access`, and `ServeAuthError` from `athenaeum.serve_settings`. `athenaeum.access` also offers `TORN`, `closed_stray` and `reseal_would_repair`. No access decision, setting or log file changes.
- Internal: the recall functions of the MCP server module moved to a new module, `athenaeum.recall_service`, with no alias left behind: `recall_search`, `entity_read`, `read_refused_message`, `_recall_via_backend`, `_render_relation_lines` and the helpers only they use. None was in `athenaeum.__all__`. Their log lines now carry the logger name `athenaeum.recall_service` (athenaeum#3346).
- Internal: the provider modules now list in `__all__` the names the rest of the package takes from them (athenaeum#3356). `with_retry`, `TransientAPIError` and `DEFAULT_MAX_ATTEMPTS` are taken from `athenaeum.provider`; no module outside the group imports the private `athenaeum._retry`. `spend._start_of_accounting_day` is now `spend.start_of_accounting_day`, with no alias. No setting, command or output changes.
- Storage no longer loads a module by name or imports the access seam, and its import cycle is gone (athenaeum#3352). Import these from their new homes; there are no aliases at the old ones. `athenaeum.pii.surface_class_for_page_class` and `athenaeum.pii.resolve_excluded_fields` are now `athenaeum.storage.surface_class_for_page_class` and `athenaeum.storage.resolve_excluded_fields`. `athenaeum.raw_screening.rules_configured`, `athenaeum.raw_screening.hold_requested` and `athenaeum.raw_screening.hold_active` are now `athenaeum.storage.rules_configured`, `athenaeum.storage.hold_requested` and `athenaeum.storage.hold_active`; `athenaeum.raw_screening.raw_hold_for` is now `athenaeum.storage.raw_hold_for` and `athenaeum.raw_screening.make_raw_hold` is now `athenaeum.storage.raw_hold.make_raw_hold`. `athenaeum.storage.routing.write_raw_intake_screened` is now `athenaeum.storage.value_routing.write_raw_intake_screened` (`athenaeum.storage.write_raw_intake_screened` still works). `athenaeum.storage.field_destination` takes a new required `entity_page_type` argument, and `athenaeum.storage.remove_record_entry` new required `record_placement` and `delete_record_section` arguments. The storage write guard now refuses, rather than proceeds, if no provider of declared store rights is installed; the package installs one itself, and a second, different one is refused.
- Internal: `remember_write`, which writes a note to raw intake, moved from `athenaeum.mcp_server` to a new module, `athenaeum.remember`, with the helpers only it uses. The `remember` tool and `athenaeum test-mcp` call it there, and what is accepted and screened is the same. `remember_write` has a new argument, `as_operator`: the server passes the step that audits a kept note for a sender who may write and not read, because the new module establishes no caller, and without it such a note is refused. Their log lines now carry the logger name `athenaeum.remember` (athenaeum#3347).
- Internal: the code that carries out an approved or rejected merge moved from `athenaeum.pending_merges` to a new module, `athenaeum.merge_resolution`, with no alias left behind: `resolve_merge`, `CROSS_STORE_MERGE_ERROR_CODE` and the helpers only they use. `athenaeum.pending_merges` keeps the queue records. Neither name was in `athenaeum.__all__`, and what resolving a merge does is the same. The moved code's log lines now carry the logger name `athenaeum.merge_resolution` (athenaeum#3334).
- Internal: the code that carries out an answered question moved from `athenaeum.answers` to a new module, `athenaeum.answer_ingest`, with no alias left behind: `ingest_answers`, `IngestAnswersReport` and the helpers only they use. `athenaeum.answers` keeps the question records. None was in `athenaeum.__all__`. The moved code's log lines now carry the logger name `athenaeum.answer_ingest` (athenaeum#3332).
- Internal: `athenaeum.config` no longer offers the settings that moved to other modules (athenaeum#3344). Import each name from the module that defines it, with no alias left behind: `config_core` for what they share (`resolve_cache_dir`, `DEFAULT_KNOWLEDGE_ROOT`, `StorageConfigError`), and the `*_settings` module for the area, such as `spend_settings` for `resolve_model` or `owner_settings` for `resolve_owner`. `athenaeum.config` keeps the resolvers it defines itself, and `parse_config`, `resolve_search_backend` and `resolve_recall_cap_ceiling`, which copies of the example hook script `session-start-recall.sh` read from there; no copy needs replacing. `config_core.env_number` lost its leading underscore. No setting, default or message changes.
- Docs: the README, the decisions guide, the documentation index, the conflicts page and the help of `athenaeum triage run` were checked against the code after the triage page reader. The guide's section on triage now goes in order from turning the page reader on to taking an answer back, and no longer says that triage can answer a question item (athenaeum#4363).

### Added

- `athenaeum doctor` has a row `exact_name_index`. It warns when the FTS5 index beside a vector index is missing, or is older and differs from it (athenaeum#4418).
- `athenaeum triage run` has a page reader, off by default (`triage.researcher: page-reader`, or `--researcher page-reader`). A model reads the pages each `merge`, `coordinate` and `question` item names and stores a recommendation with quotes, or a decline; it answers nothing. A run stops at `triage.max_items_per_run` (50, or `--limit`) and `triage.max_usd_per_run` (1.00), and at the usual spend limits. `--dry-run` calls no model. See [decisions](docs/guides/decisions.md#turning-on-the-page-reader) (athenaeum#4355).
- `librarian.classify_note_chars` sets how much of a note is read for new things. Something new that is not a person and is first named after character 4,000 of a note got no page and no question. Set to 12,000, one request reads that far, at about 2,000 more input tokens for a note that long and no extra call, and what is past the limit goes into the note's one question. For a note whose `access` is stricter than `internal`, the question names the note and says how much was not read. The default is 4,000, which changes nothing; the most is 20,000, and a value that is not used as written is named in a warning. `scripts/eval_classify_note_chars.py` compares the two lengths with a real model (athenaeum#4308).
- `athenaeum triage labels` and `athenaeum triage measure` measure how often the page reader's recommendation matches the operator's own answer, per kind of item. `labels` lists the items that were open in an earlier copy of the store and that a person has answered since; after you prune that list, `measure` runs the page reader on them against the copy, which is opened read-only, and stores one row per item in `wiki/_triage_agreement.jsonl`. `athenaeum triage report` shows the figures and whether the bar is met: 95% of at least 40 answers. `triage.min_agreement` and `triage.min_answers` can raise that bar and not lower it. Nothing acts on the figures yet. See [decisions](docs/guides/decisions.md#measuring-how-often-the-page-reader-agrees-with-you) (athenaeum#4360).
- `athenaeum triage run` can settle an item without a person, off by default. `triage.auto_settle` lists the kinds. For `coordinate`, only an answer that keeps the pages apart, adds values and replaces none is given. It is given only with high confidence and while the page reader's measured agreement meets the bar, which is checked for each item and again before the answer is applied. It stops when agreement falls, the reader's version changes or two triage answers were overturned in a quarter. A person's answer goes first. A page of a settled answer is not folded or superseded without a person until that answer was sampled and confirmed. An answer that a plugged-in researcher other than the built-in one resolves now has to pass the same check; before, it was submitted as it was. See [decisions](docs/guides/decisions.md#letting-triage-settle-an-item-without-you) (athenaeum#4361).
- `athenaeum triage report` shows the results of every other researcher version, how many agreements were withdrawn and why, and which overturned audits do not say what they were about. An answer that another version was measured on first no longer counts as agreement, until you accept the version with `athenaeum triage accept-version`. `athenaeum triage place-audit` says what such an audit was about (athenaeum#4361).
- `athenaeum triage report` lists the pages held from automatic folds because triage settled a question about them, with the answer and since when, and `athenaeum triage confirm-settled` confirms an answer that was not sampled. Every settled answer comes back for review until 20 of its kind are confirmed (`triage.confirm_first`, which can only be raised). When a person folds a held page, the page that is kept is held too (athenaeum#4361).
- `athenaeum triage run` can approve a small merge without a person, off by default: list `merge` in `triage.auto_settle`. Only the approval is ever given, only for a fold into an existing page of at most three live pages with no email address, phone number or lost value, and only while the page reader's agreement on approving such merges meets the bar. The pages are checked again before it is submitted and before it is applied. `athenaeum decisions unfold` undoes it, counts against the reader and frees the pages, and the run report counts settled items per kind (`settled_by_kind`). See [decisions](docs/guides/decisions.md#approving-small-merges-without-you) (athenaeum#4362).
- Internal: the tier test now also checks the seams (athenaeum#3355): code outside the storage, access and provider groups takes from their modules only the names in the module's `__all__`. Today's other uses are listed in `tests/fixtures/seam_contract_baseline.txt`, which, like the tier exceptions, may only shrink. The CI step that enforces that is now `scripts/check_shrink_only.py`.
- Internal: the tier test now fails when a module takes a name that starts with an underscore from a module in a different tier (athenaeum#3358). The 140 uses that exist today are listed in `tests/fixtures/private_import_baseline.txt`, which CI lets only shrink.

### Fixed

- `athenaeum decisions unfold` on a folded page takes back what was decided, not only the pages (athenaeum#4462). The pair's `duplicate` verdict no longer stands, unless a later one replaced it. `decisions propose-fold` for the same pages queues a new proposal; before, it exited 0 and queued nothing. The old answer is not applied to a new question or proposal about the pair. With automatic folds on, the engine asks instead of making the undone merge again. This also holds after an interrupted unfold and for merges of more than two pages. `ingest-answers` reports a fold only when it made one. `unfold` now takes the run lock, and exits 1 when the page is still folded and only a question was queued, or when it left a link that two folds share. `unfold.unfold_page` takes the held lock as `lock`, and raises `ValueError` without it when a verdict has to be taken back.
- Erasing or redacting a page also removes the undo copies filed before the page was renamed. Before, a copy was matched by its old path only, and stayed in the local undo area until the window ended. A page without a `uid` is still matched by name only (athenaeum#4359).
- An answer about a lost note is no longer held because `raw/` or an extra intake folder was compiled. Files that Athenaeum itself removed on this machine are not counted as missing, neither after the 24 hours nor for the 30 days that follow a fuller time. Files that went away in any other way count as missing and hold the answer when they are more than a tenth, and files that arrive later do not make up for them. The held line now names the folder and says how many files are missing (athenaeum#4412).
- A person reviewing a sampled triage answer now answers `confirm` or `overturn`. Before, any text that was not the whole stored answer, `confirm` included, was recorded as an overturn and counted toward the two-per-quarter review threshold. Other text is refused with `invalid_audit_verdict`. Each new triage sample records the kind of item, the answer class, the confidence and the researcher version; `athenaeum triage report` counts sampled, reviewed and overturned per kind; the item names the pages still on disk; and `calibration review` accepts a triage item without the reasoning-tier opt-in. Reviews already recorded are not changed. Audits from other tiers are answered as before (athenaeum#4358).
- A page is found first by a new name or alias after any index refresh. With the default `vector` backend the FTS5 index `recall` looks names up in was refreshed only by a Claude Code hook, so a new alias was missed until one ran, and an install without the hooks never put exact names first (athenaeum#4418).
- `retire`, `decay-sweep` and `entity rename` apply `recall.include_globs`, `recall.exclude_globs` and the configured embedding model when they rebuild the index. They ignored all three (athenaeum#4418).
- A full build of the FTS5 index replaces the old one in one step. Searches during the build no longer find an empty index, and a build that is killed is redone instead of being taken for complete (athenaeum#4418).
- An answer typed into `_pending_questions.md` is no longer cut at a `---` line, which lost the rest of the question, or at a `## ` heading, which closed the question with nothing applied. Under the checkbox both are part of the answer. Where a heading leaves it unclear where the answer ends, the question stays open and its `**Write-back**: held` line says what to change.
- An `ingest-answers` pass that is killed or runs out of disk space no longer loses the answered questions it was archiving, deletes the second file of a `forget_a` or `correct_a` pair, or writes an answer to a note or page twice. Each applied question is marked in the queue, archived, and only then taken out of the queue; the next pass finishes what is left.
- Text added to a raw note while the note is being compiled is no longer deleted with it. The note is kept, a warning says so, and the next run compiles it again.
- A page made in batch mode takes the stricter of its own `access` and the note's, as in live mode, also when a later run collects the batch (athenaeum#4308).
- A fact about a known person late in a long note is no longer missed when the note's accented letters are stored as a letter and a separate accent. Positions in such a note were counted in two ways (athenaeum#4308).
- The MCP server's read tools work for a caller who may only read, or may read only some of a store's locations: `list_pending_decisions` and `queue_digest` no longer need the right to write the stored queue, `read_entity` finds a page whatever other locations there are, `recall` fills its results and its "more" line from the pages the caller may read, and `enumerate_entities` keeps the shared index whole.
- For a caller who may read only some of a store's locations, `recall` with the `fts5` or the hybrid `vector` backend computes its word scores and order from the pages that caller may read, so the answer is the one a store with only those pages gives. Pages found by their exact name or alias are looked up and ordered the same way, with every backend. The same goes for a `vector` search that is answered by FTS5 because `chromadb` is not installed, and for the check that a vector index still ranks. When the index does not give the numbers for that, the caller gets the "index unavailable" message, or with `vector` a search by meaning only. Nothing changes for a caller who may read every location, or for a store with one.
- Only one process builds the FTS5 index at a time. Overlapping builds could lose a page, or keep text that had just been removed or made confidential, which the per-turn hook could show. A command that waits 30 seconds for another build changes nothing and `athenaeum reindex` exits 75; `enumerate_entities` returns an error after 5 seconds. Restart a running `athenaeum serve` after the upgrade, since an older process does not take the new lock (athenaeum#4418).
- `remember` indexes its own note and no other page, and applies `recall.include_globs` and `recall.exclude_globs` (athenaeum#4418).
- A full, read-only or closed disk no longer puts notes on hold for good. Each failed write counted as a failure of the note, so after three scheduled runs the notes were never tried again, also when there was space. Now each run first tests whether the wiki folder takes a write; when it does not, the run says why and ends with exit 1 before it asks any model. A note whose own page, or the other disk that page is on, takes no write waits one day at most while the others go on, and nothing is counted, unless some of its pages were already written. Notes that an earlier version held for this reason are released by the next run. A note that cannot be compiled is still set aside after three failures.
- `athenaeum doctor` has a row `held_notes`. It warns about notes that are set aside after too many failures, and says when the wiki folder takes no write or refused one. Before, `doctor` reported OK.
- One scheduled run made while the clock was ahead no longer stops the `interval` and `nightly-backstop` triggers until that date. A stored time more than five minutes ahead is taken as unknown, and the trigger fires. The same goes for the wait of a note that failed and for the weekly full compile.
- With `search_backend: fts5`, `recall` finds pages again after the next `session-end` when an index build was killed while it saved the index. Before, it found nothing until the next `run` or `reindex` (athenaeum#4447).
- The example hook script `session-start-recall.sh` waits one second, not up to 30, for another build of the FTS5 index, and then goes on without refreshing it. Before, the wait could use up the hook's time budget, or fail the hook where there is no `timeout` command; copy the script again if you use a copy (athenaeum#4447).
- `enumerate_entities` and `athenaeum enumerate` no longer put pages that `recall.include_globs` or `recall.exclude_globs` leave out into the FTS5 index. They still list those pages (athenaeum#4447).
- Refreshing the index for one note that is already in it no longer adds a second row for the note (athenaeum#4447).
- `recall` finds the new state after any command that changes pages or raw notes. `athenaeum ingest`, the scheduled `ingest --if-triggered` included, compiled a note, deleted it and left the search index as it was, so `recall` found neither the note nor its page until the next `run`, `reindex` or `session-end`. `ingest-answers`, `decisions answer`, `dedupe`, `repair`, `recompile` and others had the same gap. Each now ends with an incremental refresh when it changed something, and does no index work when it did not. A refresh embeds at most 200 pages and never rebuilds the vector index in full: when more is needed, stderr and `athenaeum doctor` say so and `run` or `reindex` does it. A refresh that is busy, fails or is killed does not change the exit code; the next `ingest` finishes it, even one with nothing to compile. Changes that `athenaeum serve` makes when it applies an answer also reach the index with the next `ingest` or `run`.
- `athenaeum doctor` finds the MCP server when `~/.claude/.claude.json` and `~/.claude.json` both exist and only the second has the entry. It also judges a launchd unit that has `--` inside a comment, which launchd accepts; such a unit was listed as "not a readable unit".
- One `athenaeum doctor` run logs the notice for a removed or unknown setting once, not three times (athenaeum#4430).
- `athenaeum dedupe persons --apply` no longer takes hours on a large wiki. It read every page again for each pair to repoint the links; it now merges all pairs of the report and then repoints the links in one pass. The pages come out the same. A run that is stopped before that pass leaves links to pages it already merged; apply the same report again to finish them, as before. A page that keeps changing during the pass is named as an error and no longer stops the links on the pages after it. A dry run of `dedupe.merge_duplicate_persons` counts the same `references_rewritten` as the real run (athenaeum#4441).
- A lease is no longer taken from a process on this machine that still runs, when its record expired because the machine slept or the process was stopped. A hold now keeps a kernel lock for as long as it lasts; where there is none, an expired lease of a process that may still run is refused for one more hour. A lease left by a process that ended, or by a release that failed to write, can be taken at once. After `--force` broke a hung process's lease, later commands that are not forced are refused until that process ends (athenaeum#4473).
- `athenaeum doctor` no longer warns in `undeclared_vault_data` about fields athenaeum itself writes on records outside the corpus, such as `contact_of`, `field_sources`, `target_uid`, `writer` and `updated_at`. For any other field no rule covers, `athenaeum storage status --suggest-routes` now prints the entry that covers it, or both commands say why there is none and what to do instead (athenaeum#4481).
- `dedupe persons --find` compares the fields listed under `dedupe.google_contact_keys`, each with the same field on other pages; it only compared `google_contact`. It names on stderr the `google_contact_*` fields it saw that are not listed, and leaves folded and retired pages out (athenaeum#4427).
- `dedupe persons --apply` no longer loses what only the absorbed page said. Fields it had no rule for were dropped, `do_not_email` among them; they now move to the merged page, without the owner's addresses. `merged_from_differing` names each field whose value differed and the file that had it; the value stays in the store's history. A differing current job is also written in the body, and a title is no longer joined to the other page's company. Footnotes of the two pages no longer collide, which made a claim cite the other page's source. A do-not-email mark on the absorbed contact record is put on the merged page, links by file name follow the merge, and applying a report again finishes a run that was stopped (athenaeum#4427).
- The Claude Code session-end rebuild no longer logs "partial progress committed" when `session-end` was refused the run lock (also exit 75), and tries again at the next trigger.

### Security

- `dedupe persons --apply` keeps the narrower `access` of the two pages, only the `audience` roles both allow, and `embedded: false`. It kept the surviving page's values, so a `personal` page merged into an `internal` one became `internal`. Pages merged by an earlier version are not corrected: check the `access` of pages that have `merged_from` (athenaeum#4427).
- For a reader who may see only some of a store's locations, `recall`, `list_pending_questions`, `list_pending_merges`, `list_pending_decisions`, `queue_digest`, `list_axiom_audit`, `calibration_summary` and `scan_retraction_cascade` now count and score only the pages that reader may read. Before, a count, a word score or the order of results could depend on a page kept from them. `superseded_claim` no longer quotes a page to readers who may not read it (athenaeum#4461). The entries are under `### Changed` and `### Fixed`.
- Erasing or redacting a page also removes the undo copies made before the page was renamed (athenaeum#4359). See `### Fixed`.

## [0.38.0] - 2026-12-27

**Summary.** 0.38.0 has two themes. You can install a trust policy: a small
Python package that answers how two sources compare when a field correction
meets an existing value (athenaeum#4176, athenaeum#4177). And the Claude Code
plugin works when it is the only thing you installed: recall on each prompt,
the index it needs, and a command that compiles your notes (athenaeum#4371,
athenaeum#4372, athenaeum#4373, athenaeum#4374). It is a MINOR release because
it adds a public interface (`athenaeum.trust_policy`), a plugin command
(`/athenaeum:compile`) and settings (`trust_policy` and
`librarian.rule_proposals.max_usd`), and removes one setting.

For most users:

- The trust policy changes nothing for a deployment that does not add a
  `trust_policy` section: athenaeum's own rules decide, as before. With a
  section, the default mode, `shadow`, asks the policy and ignores its answer;
  only `mode: active` lets it decide. This version asks a policy one question,
  `compare`. The other two in the interface are not asked yet.
- Breaking for installs: the `mcp` extra needs `mcp>=2.2.0` and
  `fastmcp>=4.1.0`, and the `dev` and `bench` extras need `pytest>=9.0.3`
  (step 2). No command or flag is removed. `athenaeum.__all__` is
  unchanged; `ingest` gains an optional `before_compile` argument.
- Behaviour changes: `athenaeum serve --transport http` closes a session after
  30 minutes without a request; the nightly run archives a merge question whose
  pages are gone; `athenaeum doctor` fails when `wiki/` is a link, which `run`
  already refused; and a compile with no Claude login or key no longer puts
  notes on hold.
- Security: this release is security-relevant for anyone who runs
  `athenaeum serve`. The new `mcp` floor leaves out versions with five
  published advisories. See `### Security`.

It also ships one eval-harness change, which does not change behaviour.

**Upgrading from 0.37.0**

1. Upgrade with the extras you installed. For an install made with the `mcp`
   extra, run `pip install -U 'athenaeum[mcp]'`: without the extra, pip leaves
   an older `mcp` and `fastmcp` in place, with the advisories in
   `### Security` still open. Check with `pip show mcp fastmcp`: `mcp` must be
   2.2.0 or newer and `fastmcp` 4.1.0 or newer. With no extra, run
   `pip install -U athenaeum`. If you installed with `uv tool`, run
   `uv tool upgrade athenaeum`, which keeps your extras; check with
   `uv pip list --python "$(uv tool dir)/athenaeum/bin/python"`. Then run
   `athenaeum doctor`. Its new `wiki_folder` check fails if your `wiki/` is a
   link: make it a real folder inside the knowledge root.
2. If you pin or constrain dependencies of the `mcp` extra, allow
   `mcp>=2.2.0` and `fastmcp>=4.1.0`; for the `dev` or `bench` extra, allow
   `pytest>=9.0.3`. An install held below these floors no longer resolves
   (see `### Security`).
3. If you run `athenaeum serve --transport http`, expect a client that made no
   request for 30 minutes to start a new session.
4. If your `athenaeum.yaml` sets
   `librarian.auto_apply_proposals.disagreement_trigger`, delete it. It has no
   effect and prints a notice.
5. If you use the Claude Code plugin, update it, and if you also registered
   the server or the hooks by hand, remove one of the two; `athenaeum doctor`
   warns when both are there.
6. If you copied `examples/claude-code/session-start-recall.sh` or
   `rebuild-index.sh` and set `ATHENAEUM_CACHE_DIR`, copy them again: the old
   copies ignore it.
7. There is nothing to do for notes that an earlier version put on hold because
   Claude was not logged in: the next run after you log in compiles them.

### Removed

- `librarian.auto_apply_proposals.disagreement_trigger`. Nothing reads it; a config that still sets it gets a notice. `### Fixed` says what replaces it (athenaeum#4376).

### Changed

- The nightly run now archives a merge question when fewer than two of its
  source pages exist, instead of only logging a hint; it waits until the absence
  has been seen twice, a day apart. `decisions count` and `list` stop offering
  such a question right away. The other `decisions revalidate` reasons are still
  only reported (athenaeum#4393).
- A `witness_hook_errors.jsonl` line now also holds the `step` of the witness hook that failed and, for an `OSError`, the symbolic `errno` name; `athenaeum receipts attest-readout` lists hook errors grouped by class, errno and step with first and last times (`hook_error_groups` in `--json`), and older lines read as `unknown`. What counts as an incident is unchanged (athenaeum#4357).
- `athenaeum doctor` has a `wiki_folder` check. It fails, with exit 1 and the message `run` prints, when `wiki/` is a link, which `run` and `drain` refuse; it used to pass such a store. A knowledge root that is itself a link still passes (athenaeum#4341).
- The triage ledger records each row's item kind, answer class and researcher version, keeps a researcher's decline so the same unchanged item is not researched again, asks again when the item, a page it rests on or the version changes, and lists pages and reads the ledger a fixed number of times per pass (athenaeum#4353).
- Docs: `SECURITY.md` says which access decisions are written as a row before data returns, and that the local owner's own reads are counted and written later (athenaeum#4336).
- Docs: the `resolve_merge`, `review_audit_item` and `resolve_question` descriptions say the answer is applied at once by default (question answers still reach pages on the next `athenaeum ingest-answers` run); `resolve_merge` lists every accepted decision and how to undo a fold; `review_audit_item` says what confirms and what overturns; `remember` and `recall` say when a note is findable and what `include_sensitive` reads. No behaviour change (athenaeum#4368).
- Docs: the README's compatibility promise now matches [What counts as stable](docs/guides/stability.md), it says recall is scoped by access grants and not by page labels, and it says an `active` trust policy can change the source ranking for field corrections; [Trust policy](docs/extending/trust-policy.md) lists two cases it left out (athenaeum#4179).
- Eval harness: the eval workflow and the release build now install only packages pinned by version and sha256 hash, so two eval runs of one commit use the same versions. Eval runs move from the newest releases to the versions CI tests. What `pip install athenaeum` resolves is unchanged (athenaeum#4404).

### Added

- The Claude Code plugin has a `/athenaeum:compile` command. It compiles waiting notes, reports pages created and updated and notes left, and says what to do when Claude is not logged in. No hook compiles; the plugin README says how notes become pages, how to compile on a schedule or at session end, and how to remove the `uv` downloads. `athenaeum doctor` recognises a plugin install: its `mcp` and `hooks` checks pass without advising a second registration, and warn when the plugin's server or hooks are also registered by hand (athenaeum#4374).
- `librarian.rule_proposals.max_usd` (`ATHENAEUM_RULE_PROPOSALS_MAX_USD`, optionally counted from `max_usd_since`) gives rule proposals a dollar ceiling of their own, on top of the run and day limits: no drafting call is made when recorded spend plus an upper estimate of the call would pass it, or when spend cannot be read (athenaeum#4352).
- The trust-policy interface: a deployment can install a policy that answers questions about sources as a Python package (entry-point group `athenaeum.trust_policies`), select it with the new `trust_policy` section (`provider`, `mode`, `options`), check it with `TrustPolicyConformanceTests`, and see it in a new `trust_policy` row of `athenaeum doctor`. The contract is in [Trust policy](docs/extending/trust-policy.md) (athenaeum#4176).
- A selected trust policy is now asked `compare` when a field correction changes a value or removes one from a list: `trust_policy.mode: shadow` asks and ignores the answer, and `mode: active`, now accepted, lets the answer decide, sending a person anything the policy calls incomparable or fails on where athenaeum would have applied it. The built-in policy, the default, behaves as before. See [Trust policy](docs/extending/trust-policy.md) (athenaeum#4177).
- An example trust policy, [field stewards](examples/field-stewards/README.md): a table says which source is responsible for a field, from which date, and whom to ask. It is a separate package that installs from its folder and implements all three methods. In shadow it can log each record where its answer would have changed athenaeum's decision, and `python -m field_stewards <log file>` prints a summary (athenaeum#4178).

### Fixed

- Plugin: if the server could not start in the first sessions, as when `uv` was installed after the plugin, the knowledge store was never set up and compiles ignored your Claude login. `init` now runs for a store that was never set up, also when its folder exists, and keeps the notes in it; a folder with your own files is left alone. No hook creates the folder (athenaeum#4373).
- Plugin: with only the plugin installed, recall on each prompt never worked and the session-start hook built no index, both without a word. The hooks now run the pinned release through `uv`, never download, and say so once per session when they fail (athenaeum#4371).
- Plugin: `uv` no longer adopts the project of the folder Claude Code is opened in. There the server could fail to start, or `uv` could install that project's dependencies and write `.venv` and `uv.lock` into it. The folder's `uv.toml`, `[tool.uv]`, `.venv` and an activated environment are ignored too, and an athenaeum installed in your Python no longer stands in for the pinned release. Your own user-level `uv` settings and `UV_*` variables still apply (athenaeum#4372).
- An answer about a lost note or missing page, or a merge question whose pages are gone, is no longer closed because a folder stayed half synced for a day. athenaeum remembers the most files each folder has held and closes nothing while one holds less than 90% of that; a folder that stays smaller for 30 days counts as whole again. A folder already half synced when first counted still looks like a small one ([details](docs/guides/decisions.md#when-a-folder-looks-half-synced), athenaeum#4304).
- A store whose main location is in memory (`storage.backend: memory`) runs every phase. `run`, corrections and retire stopped with a storage error, `reindex` indexed no pages, and a vault in memory beside a store on disk stopped `run` too. The content lasts as long as the open store that holds it, and has no history or restore point (athenaeum#3221, athenaeum#4349).
- Opening a root again after its last in-memory store has ended logs one warning that names the root, when that store held data. The new store came back empty without a word (athenaeum#4288).
- `recall` with `include_sensitive` parsed every record of the sensitive location on every call. It reads through the persisted record index, so it parses the records that changed and the ones it returns. It asks for no erasure key. Its ledgers lose the one row each for reading the records when none changed (athenaeum#4295).
- Wiki dedup no longer reads the whole merge archive again for every rejected pair, which on a large store could use up the phase's time before it compared anything. It reads it once per pass, and the rejected-pair check now stops at the phase's time limit. `athenaeum ingest`, which has no run lock and so cannot record a comparison, now skips the phase before it embeds or groups any page (athenaeum#4399).
- A `read_entity` of a uid that has no page parsed every wiki page on every call when the person registry is the wiki folder (the default). It no longer does, and a page whose file name starts with a dot, which that fallback found by uid, is no longer found (athenaeum#4295).
- A `read_entity` of a uid that has no page also parsed every file on every call when a page type is routed whole to a vault, or when `person_registry.root` is outside the wiki folder. Both now parse only the files that changed, and `reindex` and server start build their indexes too. Answers and refusals are unchanged. A look-up that reads no file no longer writes the one `read` row for its scan of that location; its `list` row stays (athenaeum#4295).
- A folder passed where a store is expected raises `TypeError` at the call from `athenaeum.discover_raw_files`, `athenaeum.EntityIndex`, `search.build_fts5_index` and `search.build_vector_index` too, as 0.37.0 documents. They raised `AttributeError`, `EntityIndex` only when it was first used (athenaeum#4339).
- A proposal to lower a resolver action's auto-apply threshold now rests only on reviewed verdicts of that action: at least `librarian.auto_apply_proposals.min_reviewed` (20) from the last `evidence_days` (90), with no more than `max_overturn_rate` (0.05) overturned. It was drafted from how often people overturned the merge screen's rejections, the same counts for every action. Nothing records reviews of resolver actions yet, so none is drafted; the next `athenaeum run` withdraws the pending ones, and `disagreement_trigger` is removed: a config that still sets it gets a notice (athenaeum#4376).
- `reindex`, and `serve` on a background thread as it starts, build the record and page indexes uid look-ups read, so a caller need not wait for a cold build. A request that arrives first still builds what is missing. The server stops reading new files after two minutes. Neither asks for the erasure key. Every server start opens the record location, except over HTTP with sensitive reads off, and writes its ledger rows under the request id `index-warm-up` (athenaeum#4295).
- A page with `bucket: daily` stays in the search index after its `valid_until`, as documented. An incremental refresh dropped each such page once the date passed and the next one put it back, so recall missed them after every second refresh. The first refresh after upgrading reads every page once; unchanged pages are not embedded again (athenaeum#4330).
- A command whose `storage:` settings the store cannot be opened with (an unknown `storage.backend`, a `storage.adapters` entry without `backing_store`) prints one `error:` line with the reason and a pointer to `athenaeum doctor`, where it printed a Python traceback. It still exits `1` (athenaeum#4340).
- A compile run while the `claude` CLI is not logged in, with no key, or with a refused key puts no note on hold and counts no failure against it. It held every note for an hour, and for good after three such runs. The next run after you log in compiles them at once, and it releases notes an earlier version held for this reason. A run that finds only notes on hold says how many there are and when they are tried again, where it said there was nothing to do (athenaeum#4375).
- Plugin: the hooks ignored the `knowledgePath` option, and the index scripts ignored `ATHENAEUM_CACHE_DIR`, so recall on each prompt could read another folder or find no index. Every hook now uses both. The index records its wiki folder: a prompt is not answered from an index that records another folder, and the next build replaces it. An index from an earlier version records no folder, so it still answers until the next session start, which builds a full new one (athenaeum#4389).
- Code replaced under a running `run`, `ingest` or `serve --transport http`, as by an upgrade, no longer reaches it. A module needed late was read from the new version and could fail with an `ImportError`, which cost a `run` that phase and ended an `ingest` with exit 1. These commands now load the whole package first, about two seconds: `run` before it waits for the lock, `ingest` once it has something to do, the HTTP server in the background. A stdio server, one per client session, does not, to save memory. Not covered: package data, third-party packages imported late, the yes/no worker process, and an update that lands while an `ingest` told to wait is waiting for the lock (athenaeum#4410).

### Security

- The `mcp` extra needs `mcp>=2.2.0` (was `>=2.0`) and `fastmcp>=4.1.0` (was `>=4.0.0`), and the `dev` and `bench` extras need `pytest>=9.0.3` (was `>=8.0`). `mcp` 2.0.0 to 2.1.1 have five published advisories (GHSA-84m7-p3x7-pcfv, GHSA-w4fh-qvv9-3v23, GHSA-qx49-fqc8-xw99, GHSA-5h93-6whr-6q8j, GHSA-rwrf-2pqf-9j8j), and `pytest` before 9.0.3 has PYSEC-2026-1845. `fastmcp` 4.0.x turned off the idle-session cleanup that fixes the first one; from these floors on, `athenaeum serve --transport http` closes a session after 30 minutes without a request, and the client starts a new one (athenaeum#4405).
- Docs: `SECURITY.md` lists four `orjson` advisories that have no fixed release and says why athenaeum does not reach that code; a test keeps the statement true (athenaeum#4350).

## [0.37.0] - 2026-12-26

**Summary.** 0.37.0 has two themes. The store-reference rename is finished:
no function turns a folder path into a store any more, so a function that
reads or writes store content takes an open store, and every command and hook
opens the store from its settings (athenaeum#3221, athenaeum#3919). Scheduled
runs and the decision queue hold up on a large store: a run stops at its
deadline and compiles before it scans, batch results are not lost, and
answers are applied sooner (athenaeum#4159, athenaeum#4163, athenaeum#4242).
It is a MINOR release because it changes public function signatures and
removes names, and adds commands (`athenaeum access log archive`,
`athenaeum access log reseal`, `athenaeum schedule install --interval`) and
settings (`access.drops`, `access_ledgers.*` and four under `librarian`).
`athenaeum.__all__` does not change, but the signatures of eight names in it
do, because they take a store now: `run`, `ingest`, `reindex`, `session_end`,
`process_one`, `rebuild_index`, `discover_raw_files` and `EntityIndex`.

For most users:

- If you use only the commands and the hooks, with a default layout and valid
  settings, there is nothing to change. Check steps 2 to 5 below if you pass
  `--wiki-root` or `--cache-dir`, link your `wiki/`, copied the example shell
  hooks, or act on the exit code of a run.
- Breaking for Python callers: a folder passed where a store is expected
  raises `TypeError`, and the `raw_root=`, `wiki_root=` and `knowledge_root=`
  keywords are gone. Open the store once with `athenaeum.storage.facade_for`
  and pass it (step 9). The entries marked **BREAKING:** under `### Changed`
  name every function.
- Breaking for the command line: `--wiki-root` must name the store's `wiki/`
  folder or a declared surface; `run` and `drain` refuse a `wiki/` that is a
  link; `recall` refuses a cache directory inside the knowledge root; and
  `storage:` settings the store cannot be opened with now stop read-only
  commands, dry runs and the hooks too, where they used to be bypassed. Other
  invalid settings do not: an unknown key under `storage.routes` stops
  `athenaeum run`, its dry run included, but not `status`, `recall` or
  `decisions count`.
- Behaviour changes: a run stopped by its deadline after the compile exits
  `75`, where it used to exit `0`; name-collision and duplicate-page scans run
  after the compile; `status` and `doctor` show the last measured page counts
  unless you pass `--scan`; the two access ledgers are bounded at 256 MiB and
  90 days each and then archived; and the engine's own reads are logged as
  counts instead of one row each.
- Security: this release is security-relevant, mostly for a server that other
  people sign in to. A caller with `write` but not `compile` can no longer
  raise the standing of its own note; refusals and errors sent over HTTP no
  longer carry server paths; contact look-ups follow the contact-details
  right; and revoking an identity takes effect within five seconds. One grant
  is wider: an `operator:` line that names a registry person now works over
  HTTP (step 7). See `### Security`.

It also ships five eval-harness changes; none changes behaviour.

**Upgrading from 0.36.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`. Its `knowledge_store` check fails if the `storage:`
   settings cannot be opened, and `service_unit_flags` fails if a scheduled
   unit passes a flag this version does not accept. Fix both first.
2. If you pass `--wiki-root`, point it at `<knowledge-root>/wiki` or at the
   root of a surface declared in `athenaeum.yaml`, or drop it. If your
   `wiki/` is a link, make it a real folder inside the knowledge root (the
   knowledge root itself may be a link).
3. If `--cache-dir` or `ATHENAEUM_CACHE_DIR` points inside the knowledge
   root, move the cache directory out of it.
4. If you copied `examples/claude-code/session-start-recall.sh` or
   `rebuild-index.sh`, copy them again: the old copies import a function that
   is removed.
5. If a script or scheduler acts on the exit code of `athenaeum run` or
   `ingest`, treat `75` as "stopped at the deadline, the next run continues",
   not as a failure.
6. If an access ledger is already larger than 256 MiB, run
   `athenaeum access log archive` to see what is due and
   `athenaeum access log archive --apply` to compress it now; otherwise the
   nightly run does it when its deadline leaves time.
7. If your `access:` policy has an `operator:` line, read the
   `access_operator` row of `athenaeum doctor`: a remote sign-in the registry
   links to that person is now the owner over HTTP. Remove the line or unlink
   the identity if you do not want that.
8. If your `access:` policy names more than one principal and other programs
   put files under `raw/`, set `access.drops` to say whose they are; without
   it those files are held and not compiled.
9. If you call athenaeum from Python, open the store and pass it instead of
   folders. See
   [I call `athenaeum.run` from my own code](docs/guides/upgrading.md#i-call-athenaeumrun-from-my-own-code).

`sync.mode: integrate` behaves as in 0.36.0; only Python callers of
`sync_integrate.answer_held_decision` have something to change.

### Removed

- The transitional store-argument seam is gone (athenaeum#3919): the module `athenaeum.storage.transition`, `storage.resolve_store_arg`, `storage.StoreArg`, `storage.merge_legacy`, `storage.legacy_path` and the keyword types `LegacyKnowledgeRoot`, `LegacyWikiRoot` and `LegacyRawRoot`. No function takes a legacy path keyword any more. Pass the store, and read a folder with `StorageFacade.directory()`.
- `EntityIndex.wiki_root`, `pii_attribution.AttributionContext.wiki_root` and `transcript_receipts.ledger_wiki_arg` are removed; the entries under `### Changed` name what to use instead (athenaeum#3919). None of the names in this section was in `athenaeum.__all__`.

### Changed

- **BREAKING:** an explicit `--wiki-root` must name a location of the knowledge root's store: its `wiki/` folder or the root of a declared surface (athenaeum#3919). `run`, `drain`, `dedupe persons` (`--find` and `--apply`), `repair` (every mode), `pii-restore` and `surface-divergence` refuse any other folder inside the knowledge root (for example `<knowledge-root>/mywiki` or `<knowledge-root>/x/wiki`) before any work, with one message naming the folder (`surface-divergence` exits with its unreadable-surface code). `drain`, `dedupe persons` and `surface-divergence` used to read and write such a folder through a store made over it alone. Pass `<knowledge-root>/wiki`, or declare the folder as a surface of the store in its storage configuration. `dedupe persons` opens the store at the wiki folder's parent, so the folder must be that store's `wiki/` after symlinks are resolved: an explicit `--wiki-root`, or a default `~/knowledge/wiki` that is a symlink to a folder with another name, is refused.
- **BREAKING:** `athenaeum run` and `athenaeum drain` refuse a knowledge directory whose default `wiki/` is a link, without `--wiki-root` too, before they write anything (athenaeum#3919). Make `wiki/` a real folder.
- **BREAKING:** `athenaeum recall` refuses a `--cache-dir` (or `ATHENAEUM_CACHE_DIR`) inside the knowledge root, with one line on stderr and exit 1, as `athenaeum run` and `athenaeum storage migrate` already refuse a cache dir inside the root (athenaeum#3919). It reads through the root's store, and a store refuses a machine-local index inside its location; recall used to fall back to reading the folders directly in that case. Move the cache dir outside the knowledge root.
- **BREAKING:** read-only commands and dry runs open the knowledge root's store the way writing commands do, through `storage.facade_for`, so a storage configuration that cannot be opened now stops them with `StorageConfigError` instead of being bypassed (athenaeum#4109, athenaeum#3919). This covers `status`, `spend`, `recall`, `resolve-handles`, `convergence`, `viewer`, `verdicts`, `axiom list`, `measure coordinate-coverage`, `recovery-yield`, `relevance-policy`, `fold-lint`, `uid-collision-lint`, `audit --stale`, `authority`, `claims`, `dedupe persons --find`, `decisions propose-fold`, the read-only `recompile` subcommands, `registry`, and the dry runs of `description backfill`, `memory-class`, `decay-sweep` and `recover-parked`. Fix or remove the `storage:` section of `athenaeum.yaml` to run them; an `athenaeum.yaml` that is not valid YAML still loads as no configuration.
- **BREAKING:** the remaining command entry points open the knowledge root's store through `storage.facade_for` as well (athenaeum#4109, athenaeum#3919), so an invalid storage configuration now also stops `writers`, `serve` (at its startup access check), `machine-local-check`, `store access check`, `store-link-lint`, `usage-report`, `corrections-trust-dryrun`, `entity` reads, `intake check`, `triage report`, `calibration summary` / `close-not-applicable`, `decisions budget` / `digest` / `review` / `pending-answers` / `propose-fold` / `revoke-merge-rejection` / `unfold`, `receipts verify` / `attest-readout`, `push-metrics sample-for-labelling`, `quarantine`, `storage move-type --undo`, and the dry runs and plans of `access migrate`, `audit`, `correct-notes`, `fold-migrate`, `import-memory`, `pii-restore`, `repair`, `retire`, `schema`, and `storage migrate` / `migrate-pii`. With a valid configuration these commands read the same store as before. Four checks still run without opening a store: `run`'s checks before its lock (athenaeum#3659), `init`'s destination check, `spend` before a knowledge root exists, and `storage migrate`'s check for a cache directory inside the root.
- **BREAKING:** more commands and functions use the knowledge root's store instead of a folder (athenaeum#3919):
  - `doctor`, `reindex` (`--as-of` too), `repair` (dry runs included), `decisions recompare` (dry runs included), `decisions revalidate` (dry runs included), `storage status` and `storage lint-pii` open the store from its settings, so invalid storage settings, or a knowledge repository git cannot read, now stop them. `doctor` reports that as a failed `knowledge_store` check and still runs the checks that need no store; the others exit non-zero with the error.
  - `repair --wiki-root` must name the store's `wiki/` folder or a surface root; any other folder is refused. Without `--wiki-root` it repairs `<knowledge-root>/wiki`, where it used to repair `~/knowledge/wiki` whatever `--knowledge-root` said.
  - `repair --backfill-sources --apply` refuses a `--projects-root` inside the knowledge root (exit 1); it used to read those transcripts with no store open.
  - `decisions revalidate` and `decisions propose-fold` refuse, with one error, a `wiki/` that is a symlink out of the knowledge directory; both used to follow it. Make `wiki/` a real folder inside it (the knowledge directory itself may be a symlink).
  - `pending_merges.write_pending_merge` requires `store=` and takes `location=`; `pending_merges.revalidate_pending_merges` requires `store=` and takes `location=`. Both raise `ValueError` when the queue is not in that location of that store.
  - `repair.repair_tag_indent`, `repair_value_quoting`, `repair_trailing_prose`, `migrate_legacy_source_slugs` and `find_board_retellings`, and `pii.scan_corpus_pii`, `iter_corpus_files` and `scan_excluded_by_name`, take a new `location=`; the three PII functions also take `namespace=` (`"wiki"` or `"raw"`).
- **BREAKING:** the Claude Code hooks open the knowledge root's store from its settings through `storage.facade_for`, like every other command (athenaeum#3919); there is no settings-free store for hooks. When the storage configuration cannot be opened, `athenaeum-claude-hook` (per-turn recall and its `--session-start` digest) and the `athenaeum-claude-lifecycle` hooks `sidecar`, `index-check` and `session-end` skip their own work, exit 0 and print one line as the hook's `systemMessage` on stdout, for example `athenaeum: storage config invalid, recall skipped: <reason>` (a store that fails to open for another reason reads `knowledge store could not be opened`). The message is on stdout because a deployment may run hooks as `<command> 2>/dev/null || true`. `session-end` then starts no rebuild, and the `rebuild` worker logs `rebuild: REFUSED: <reason>` and exits 1. Before, an invalid configuration was bypassed: the hooks read the knowledge root's folders without opening a store. The example shell hooks do the same: `session-start-recall.sh` prints the `systemMessage` line and builds no index, and `rebuild-index.sh` logs `rebuild: REFUSED: <reason>` and exits 1. If you copied either script, copy it again: the old copy imports a function that is removed.
- **BREAKING:** `athenaeum serve` exits 1 with a `[storage]` message, instead of a traceback, when its store cannot be opened or when `KNOWLEDGE_WIKI_PATH` is not the `wiki/` folder or a surface of the `--path` store, or `KNOWLEDGE_RAW_PATH` is not its `raw/` folder (athenaeum#3919). The same line replaces the traceback for a `wiki/` that is a link and for a surface wiki that is not directly under the knowledge root. A folder inside `raw/`, and a wiki elsewhere, already failed at start.
- `athenaeum run` given a wiki surface that is not directly under the knowledge root now fails once
  at its start checks (exit 1, nothing added to the stuck list). It used to fail on every raw file
  (athenaeum#3919).
- Read this if your `access:` policy has an `operator:` line, because it now grants more than before. `operator: person:<id>` or `service:<id>` now takes effect for a caller over HTTP that the principals registry links to that id; it was inert before because the caller never matched. `operator: <id>` and `operator: person:<id>` name the same registry principal. Such a caller is the install's owner over HTTP and holds what `owner` and `operator` are granted. `athenaeum doctor` has an `access_operator` row that says who the operator resolves to. See `docs/guides/upgrading.md`.
- The run deadline (`max_runtime`) now stops every phase after the compile, not only the entity tier and auto-memory: no later phase starts once it has passed, signal mining and the name scans check it inside their loops and log a `librarian-heartbeat` line each minute while they work, and a run stopped this way goes through finalize and exits `75`. Such a run used to exit `0`. A run that compiled nothing because the call budget, a spend ceiling or the entity tier's share refused it still exits `3` (athenaeum#4159).
- Over HTTP, `enumerate_entities` returns at most 200 entities a call, `limit: 0` included, and says so with `truncated` and `limit_applied` when that cut the result. One call could otherwise write a row in the access ledgers for every page of a type.
- `athenaeum status` and `doctor` no longer read every wiki page by default, so both take seconds on a large store. The entity counts, the page recompile backlog, the uncited-page count and doctor's two relation checks show their last measurement with its time, or name the command that measures them: `status --scan` (also refreshed by `run`) and `doctor --scan`. `status --json` carries the same figures with `corpus_measured_at` and `pages_listed`; without `--scan` the page lists (`pages_unmarked`, the backlog's `pages` and `blocked_pages`) are empty, and `entity_count`, the backlog counts and `pages_unmarked_count` are `null` when never measured. Over a wiki with no readable page `--scan` says the figures could not be measured, and over a wiki that holds no page both commands say there are no pages yet, or, when figures were kept before, show them and say that the wiki shows no page now (`doctor` fails those two checks). `run` and `ingest` keep the figures under a day old; a tick also measures before it compiles when they are older than three days and the time limit leaves room, and a tick that could not save them waits a day before trying again (athenaeum#4255).
- Where the embedding model is installed but does not answer, a raw file that needs a new-name check now waits before any model call, for up to three runs (counted per file path), instead of being compiled at once with no duplicate comparison. A model that stops answering part-way through a run is treated the same way: the pages of the file in hand are recorded for the later comparison and the remaining files wait. Pages created after that limit are compared once the model answers, until the run deadline and each pair once, and close names are queued as proposed merges. `doctor` and the run summary say how many files and pages are waiting. A waiting file does not use up a place in the run's file window. Installs without the model are unchanged (athenaeum#4190).
- Under an `access:` block, the local owner's own engine reads (`system:cli`, `system:scheduled`, `system:librarian` on the machine that holds the store) are now written as summary rows with a count per location and operation, as on an install with no policy, so adding a policy for a remote sign-in no longer brings back one row per read. Every other caller, every refusal, write and act, and every read made while serving a request is still a row. A store that writes `audit_reads: true` keeps a row per read, as does `access_ledgers.own_reads: rows`. Each MCP tool call now has a request id, written to both access ledgers, and the reads `athenaeum viewer` makes while answering a request are rows (athenaeum#4171).
- On an install with no `access:` block, the engine's own granted reads (`system:cli`, `system:scheduled`, `system:librarian`) are counted and written as summary rows with a count per location and operation, at intervals and at the end of a run, instead of one row per read. Refusals, writes and every other caller's reads are still one row each; `access_ledgers.own_reads: rows` restores the old behaviour. A command ended by a plain `SIGTERM` writes its pending counts before it dies (athenaeum#4171).
- A librarian run compiles raw intake before it scans the wiki: the name-collision, qualified-name and wiki-dedup passes now run after the entity tier and auto-memory instead of ahead of them (a `--merge-only` or `--cluster-only` run, which has no entity tier, keeps the old order). The entity tier's share of the limit (`librarian.entity_runtime_share`) is now at least that share of the time left when it starts, so time an earlier phase used no longer closes its window. With `librarian.name_collision_automerge` on, the folds of exact and empty duplicates still happen before the compile, in a `name-collision-automerge` phase; the full scan follows after it. Whatever the scans and later phases write is committed by the same run's finalize (athenaeum#4159).
- A triggered `ingest` tick compiles for as much of its limit as the rest of the run leaves. The entity tier's window now runs to the deadline less finalize, the phases that follow it (at their longest recent durations) and any scan that is due on that tick, instead of stopping at `librarian.entity_runtime_share`. Its file window is sized from that time at the pace recent ticks on the same store compiled, up to ten times `max_files`, instead of stopping at `max_files` (default 50); batch mode keeps the configured window. A tick no longer starts a file its window cannot hold at the pace seen. The run summary of a tick gains an `entity-pace` segment. Sizing needs tick history, so a first tick behaves as before. `athenaeum run` is unchanged (athenaeum#4159).
- A triggered `athenaeum ingest --if-triggered` run no longer re-runs every proposal-only scan on each tick. Name collisions, qualified names, wiki dedup, signal mining and tier-movement proposals are skipped when they completed a pass over the same store within `librarian.maintenance_scan_interval_hours` (default `24`; `reason=skipped-interval` in the run summary; `0` turns the skip off). A pass that stopped early, a dry run, and a pass over another store do not count. `athenaeum run` still runs all of them. The run summary gains `signal-mining` and `tier-movement-proposals` segments, and a completed scan's segment carries `store=` (athenaeum#4159).
- A triggered `athenaeum ingest --if-triggered` run runs page recompile at
  most once per `librarian.maintenance_scan_interval_hours`; the nightly run
  is unchanged (athenaeum#4159).
- A triggered `ingest` tick that is past `librarian.maintenance_scan_interval_hours` still skips a proposal-only scan when nothing it reads has changed since its last completed pass (`reason=skipped-unchanged` in the run summary): no file anywhere under the wiki, committed or not, and no setting. A completed scan's segment carries `inputs=`, a fingerprint taken before the scan writes. Seven intervals after that pass the scan runs again whatever the fingerprint says, and an interval of `0` turns this skip off too. Page recompile is skipped by interval only. A wiki-dedup pass that raises is now recorded `reason=failed`, not `completed` (athenaeum#4159).
- The shape-rule and field-correction passes together may use at most `librarian.pre_entity_runtime_share` of `max_runtime` (default `0.3`, and never more than half of the entity tier's own window), whatever their own `runtime_share` settings say. Shares that sum past it are held to it and the run logs one warning; they are not refused. An `ingest` that found no new or changed raw file is not held to it (athenaeum#4159).
- A batch-mode run that compiled nothing while a batch is still out after a failed or timed-out poll now exits 75 (graceful partial) instead of 1, and its summary names each batch in flight with the number of runs and the submit time (athenaeum#4188). An entry point that stamps a completed run only on exit 0 does not stamp such a run.
- `athenaeum run --batch-mode` now checks the run deadline between files while applying batch results, not only while waiting for a batch. A trip writes the run summary and exits `75`; results already collected are applied by a later run without being paid for again (athenaeum#4159).
- A SIGTERM or SIGINT received after the run deadline clock starts now writes a `librarian-run-summary` line with `reason=interrupted` before the run exits `124` (athenaeum#4159).
- The run log gains `phase startup_checks`, `phase lock_wait` and `phase startup` lines, the summary line gains `pre_deadline_secs=`, and the pending-question warnings on stderr carry a timestamp (athenaeum#4159).
- Signal mining resumes a pass the deadline cut short: what it worked out is kept in `signal-mining-progress.json` in the cache directory and the next run carries on from there, so a pass on a large store completes over several runs. It also lists the wiki once per pass instead of twice per ledger entry. A cut pass's run-summary segment carries `entries_done=` (athenaeum#4159).
- The wiki-page dedup pass checks its time limit before its pair loop too: it embeds uncached pages 64 at a time, checks between batches, and keeps each batch in its cache, so a pass stopped there resumes with less to embed (athenaeum#4159).
- Tier-movement proposals are no longer decision-queue items, because nothing can answer them (athenaeum#4238). Each pass writes `wiki/_tier_movement_report.json`, at most one row per claim, only when its claims changed, and the librarian marks the pending proposals an earlier release queued as withdrawn, without anyone doing anything.
- `athenaeum decisions count` leads with the decisions a person can answer and names held answers and unanswerable items apart (athenaeum#4238). `--json` keeps its keys and adds `answerable`, `unanswerable`, `not_offered`, `held` and `by_type`. Its counts and the digest headline use correctly numbered words.
- The first-tier merge screen no longer asks for duplicates to be rejected. Its prompt
  now says `reject` means "do NOT merge these sources" and that a same-entity pair is
  passed up, and a reject that says `same_entity: true` is treated as inconsistent and
  passed up unless a source is already folded or retired. Audit records for sampled
  verdicts now keep each source's uid and tombstone state. The effect of the new
  wording on a live model is not yet measured. Past rejects stay as recorded
  (athenaeum#4156).
- The server `instructions` now say which server is which, for a client that has both connected: a stdio server says that it runs on this computer, and the remote profile says that it is the remote one. Both tell the model to use the local server, and not to ask both, when the two serve the same knowledge directory or a synced copy of it. An HTTP server without the remote profile says neither.
- `recall` and `athenaeum recall` put a page first when the query of two or more words is exactly its `name` or one of its `aliases`, such as a former name. Pages marked `access: confidential` keep their ranked place. An `access: personal` page is found this way by an exact alias as well as by its exact name. The hit shows the matched alias, and no line says that no page mentions a name that is a returned page's alias.
- `athenaeum dedupe persons --knowledge-root <folder>` without `--wiki-root` finds and merges in `<folder>/wiki`, with that folder's `athenaeum.yaml`; it used to work on `~/knowledge/wiki` (athenaeum#4272).
- `storage lint-mapping` (`sensitivity_lint.scan_sensitivity_class_names`) lists the folder it scans through a directory view and opens no store (athenaeum#3919). A `--corpus` folder inside a store's `wiki/` that is not the `wiki/` folder itself (for example `<knowledge-root>/wiki/people`) is now scanned; it used to be refused with `TypeError`.
- `decisions.list_pending_decisions` (and the decision listings built on it) joins the other stores' queues through the store it is given, using that store's own configuration, for a surface location as for the default wiki (athenaeum#3919). A surface outside the knowledge root used to read the configuration of the surface folder's parent, which named no stores, so its listing now also shows the store-decision items the default wiki shows.
- Applying an answer to a short-name collision notice (a `short_name_escalated` question, in `decision_answers.apply_decision_answers`) looks up and renames the target page through the store the answers are applied with, instead of turning the pending-questions file's folder back into a store (athenaeum#3919). For a store a command opened this is the same store as before.
- `athenaeum spend` given a knowledge root that does not exist reads the outstanding batch reservations from the cache dir's ledger alone, with no store (athenaeum#3919). Its output is unchanged.
- The setting resolvers live in modules by topic (`athenaeum.config_core`, `run_settings`, `serve_settings`, `storage_settings` and the other `*_settings` modules) instead of all in `athenaeum.config`. Every function `athenaeum.config` had can still be imported from it; the class `StructuredUpsertSpec` cannot.
- **BREAKING:** `athenaeum.run` (`librarian.run`) takes the open store of the knowledge root as `store`, then keyword-only `raw_location`, `raw_folder` and `wiki_location` (athenaeum#3919). `raw_store` and `wiki_store` are removed, there is no default root, a folder raises `TypeError`, and a positional `dry_run` or any other positional argument after the store fails. A folder inside `raw/` is passed as `raw_folder`, not as a path. `athenaeum run --wiki-root` must name the `wiki/` folder or a surface root. See [upgrading](docs/guides/upgrading.md#i-call-athenaeumrun-from-my-own-code).
- **BREAKING:** `librarian.ingest` takes the open store of the knowledge root as `store`, with `wiki_location` as the keyword for a surface of it to compile into (athenaeum#3919). It no longer takes `raw_store` or `wiki_store`, `store` has no default, everything after it is keyword-only, and a path raises `TypeError`. A keyword that `run` does not take also raises `TypeError`, at once, on a dry run too; it used to pass a dry run unnoticed.
- **BREAKING:** `librarian.session_end` takes the open store of the knowledge root as `store`, with `wiki_location` as the keyword for a surface of it to compile into (athenaeum#3919). It no longer takes `raw_store` or `wiki_store`, `store` has no default, everything after it is keyword-only, and a path raises `TypeError`. A keyword that `run` does not take also raises `TypeError`, at once, on a dry run too; it used to pass a dry run unnoticed.
- **BREAKING:** `librarian.reindex` takes the open store of the knowledge root as `store`, and a location of it to index as the wiki as the keyword `wiki_location` (athenaeum#3919). It no longer takes a wiki folder or `wiki_store=`, `store` has no default, everything after it is keyword-only, and a path raises `TypeError`: open the knowledge root with `storage.facade_for` and name a surface with `storage.location_of(store, <folder>, "wiki")`. The search-index refresh after `athenaeum run --wiki-root` now prints a warning and indexes nothing for a folder that is not a location of the store.
- **BREAKING:** `librarian.process_one` takes the open store of the knowledge root as `store` and a surface of it as the keyword `wiki_location` (athenaeum#3919). It no longer takes a wiki folder, or the `knowledge_store` keyword, and a path raises `TypeError`; the only store it opens itself is one with a `config` that differs from the given store's, held so that a write is refused when either denies it. Open the knowledge root with `storage.open_facade` and name a surface with `storage.location_of(store, <folder>, "wiki")`. In `athenaeum run`, a `wiki_root` that is neither a `wiki/` folder nor the root of a surface now fails the run at its start checks (exit 1); such a run used to fail at its first page read.
- **BREAKING:** `mcp_server.create_server` and `mcp_server.remember_write` take the open store of the knowledge root (athenaeum#3919). The signatures are `create_server(store, *, wiki_location=None, ...)` and `remember_write(store, content, source, *, wiki_location=None, ...)`: the `wiki_store` and `knowledge_store` keywords are gone, and a folder, or `None`, raises `TypeError`. Open the knowledge root with `storage.open_facade` and name a surface with `storage.location_of(store, <folder>, "wiki")`. `remember_write` now always applies the wiki guard and the override audit, which a call given only a raw folder skipped. `create_server` opens its own store with the per-caller vault check, but every other store open over the root is still asked about a vault read: with `serve_auth` and vault declarations, with or without an `access:` policy, a caller store opened without a grant check refuses every vault value, so pass `open_facade(..., vault_read_allowed=...)` (what `storage.facade_for` returns has no check).
- **BREAKING:** nothing turns a path into a store any more (athenaeum#3919). `storage.as_store` returns the open store it is given and raises `TypeError` for a path; the seam behind it is removed (see `### Removed`), and so is the store over a bare folder it built when no store was open there. Open the knowledge root with `storage.facade_for(<root>, <config>)`, name one of its folders with `storage.location_of(<store>, <folder>, "wiki")` (or `"raw"`), and pass the two together as `storage.Resolved(<store>, <location>)` where a function takes both.
  - `storage` (`field_destination`, `location_destination`, `record_destination`, `records_root_for_read`, `remove_record_entry`, `value_class_destination`, `vault_of_page`) and `raw_screening.install_raw_hold` take the store only. `raw_screening.make_raw_hold(root_view, config)` takes a function of no arguments that returns a directory view of the knowledge root.
  - Compiled-exempt raw files are read from the knowledge root of the store that holds the raw intake, whatever location is walked.
  - These took a folder in 0.35.0, take a store now, and were not named in an entry yet. The folder parameter (`wiki_root`, `knowledge_root` or `raw_root`) is now `store`, and most take a new `location=`: `field_constraints` (`guard_entity_field_constraints`, `load_field_constraints`), `intake` (`check_raw_retention`, `discover_raw_backlog_bytes`, `discover_raw_files`), `mcp_server._recall_via_backend`, `name_collisions.resolve_name_collisions`, `name_structure.propose_qualified_name_merges`, `page_recompile_nightly.run_nightly_page_recompile`, `page_recompile_undo` (`compute_undo`, `find_apply_record`, `find_inbound_links`, `last_action_for_plan`, `write_undo`), `person_hints.build_person_hints`, `pii_attribution.threshold_for_class`, `reasoning_tiers` (`default_reasoning_tier_log_path`, `read_reasoning_tier_decisions`, `record_reasoning_tier_decision`, `record_reasoning_tier_t2_decision`, `run_reasoning_pipeline`), `rules.prune_shape_rule_dispositions`, `schema_migrate.apply_migrations`, `store_decisions` (`collect_store_decisions`, `file_decision`, `load_queue`, `queue_path`, `resolve_decision`, `resolve_mounts`), `tier_movement_proposals` (`default_tier_movement_proposals_ledger_path`, `list_pending_tier_movement_proposals`, `read_tier_movement_proposals_ledger`, `run_tier_movement_proposal_drafting`), `tiers.tier3_derive_actions`, `wiki_dedupe` (`discover_wiki_dedupe_candidates`, `propose_wiki_page_merges`) and `witness_readout.build_readout`.
  - Three more parameters were renamed and still take a folder: `wiki_root` is `wiki_dir` in `provenance` (`default_merge_provenance_path`, `read_merge_provenance`, `record_merge_provenance`), and `knowledge_root` is `lock_dir` in `quiesce.write_quiesce`. `store_rights.held_identity_rights` moved to `access.predicate`.
- **BREAKING:** `storage.as_ref(store, ref)` takes only a `Ref`; a path raises `TypeError` naming the replacement (athenaeum#3919). Name store content with `store.<namespace>.ref(name)`, or copy a file named by its path into the undo area with `storage.put_undo_for_path` and find its entries with `storage.find_undo_for_path`.
- **BREAKING:** more of the store-argument seam is gone (athenaeum#3919):
  - `tiers.tier4_escalate` requires `store=`, and `tiers.reresolve_open_questions` takes and requires it. Neither derives a store from the pending file's path, and the wiki behind that file must be a location of the store. A surface's settled answers are read from the store's `raw/`, so automatic rows already in `<surface>/raw/_resolved_contradictions.jsonl` are no longer read, and such a question can be asked once more.
  - `raise_acceptance.submit_raise` and `raise_retract.apply_retract` no longer take `target_root`. The target comes from `mounts`, and a direct caller now gets the same owner-rights check as the dispatcher.
  - `answers.ingest_answers` holds a field correction whose pending file is in no wiki of the store it was given; it used to apply it to the default wiki. The block stays in the file with the reason. `athenaeum ingest-answers` always reads `wiki/_pending_questions.md`, so only a Python caller can see this.
- **BREAKING:** public functions that took a path for store content now take a store, a view or a resolved store (athenaeum#3919):
  - `raw_screening.register_raw_root(store, raw)` and `raw_screening.screen_raw_intake(..., raw=None)`: the run's raw root is a `storage.Resolved(<store>, <location>)`; the keyword `raw_root=` is now `raw=`.
  - `sync_integrate.answer_held_decision(repo_view, store, ...)`: the page's working tree is a `DirView` (`storage.dir_view(<folder>)`); a path raises `TypeError`.
  - `store_decisions.open_store_scope(root, config=None)`, `access.authorizer(config, root, ...)` and `access.AccessAuthorizer(config, root, ...)`: the keyword `knowledge_root=` is now `root=`. Each runs before a store exists, so it still takes the folder.
  - `access.acts` (`authorize`, `authorize_recorded`, `edit_permitted`, `attribute_synced_edit`, `config_unusable`, `load_gate_config`), `access.deployment.startup_refusal`, `access.migrate` (`plan_migration`, `apply_migration`), `access.predicate.can`, `access.principals.load_configured_principals`, `access.source.stamper`, `access.writers` (`accept`, `remove`, `start_link`, `countersign_link`, `peer_answer_honoured`, `notices`, `registry_members`, `store_root_for`, `writer_rows`) and `vault_grant.caller_vault_read_check`: the keyword `knowledge_root=` is now `store=`, a store. `access.writers.write_members_view(view, members)` takes a `DirView` over the store's root where it took `store_root`.
  - `decision_answers` (`write_decision_answer`, `write_and_apply_decision_answer`, `apply_decision_answers`, `scan_unapplied_answers`, `scan_overlapping_merge_proposals`, `check_pending_conflicts`): one `store` now holds both the raw answers folder and the wiki; the separate raw and wiki store arguments and the `raw_root=` / `wiki_root=` keywords are gone. The MCP tools `resolve_question`, `resolve_merge` and `review_audit_item` now refuse with `error_code: "unsupported_layout"` when the server's raw folder is not the raw folder of the store its wiki belongs to.
  - `quarantine` (`quarantine_file`, `release_quarantine`, `discard_quarantine`, `requeue_legacy_quarantine`): the keywords `wiki_root=` / `raw_root=` are now `location=` / `raw_location=`, the named surface inside the store. `rule_proposals.run_rule_proposal_detection` takes `location=`, `raw_store=` and `raw_location=` in their place.
  - These take a store in the first slot, and the keyword `wiki_root=` (a wiki folder) is now `location=` (a surface name in that store, or `None` for the default wiki): `audit`, `audit_queue`, `auto_apply.enact_verdict_effect`, `auto_apply_proposals`, `bounce_divergence.compute_divergence`, `calibration`, `cluster_comparator.run_cluster_comparator`, `comparator`, `decision_answers.apply_decision_answer_file`, `current_fingerprints`, `preflight_audit` and `validate_coordinate_answer`, `decision_digest.queue_digest`, `dedupe` (`find_duplicate_persons`, `merge_duplicate_persons`), `dimension_proposals`, `do_not_email_divergence`, `fold_migrate`, `page_recompile_apply`, `page_recompile_plan`, `page_recompile_queue`, `page_recompile_undo` (all but `read_git_blob`), `pii` (`iter_corpus_files`, `scan_corpus_pii`, `scan_excluded_by_name`), `pii_verdicts` (`is_marked_not_pii`, `load_not_pii_allowlist`, `lookup_not_pii_verdict`, `record_not_pii`), `prior_rulings`, `reasoning_screens.t1_screen_rejects_merge_proposal`, `reasoning_tiers` (the ledger and pipeline functions), `receipt_sealers`, `relevance_policy_edit`, `rule_proposals`, `schema_amendment_proposals`, `schema_migrate` (`build_migrate_report`, `discover_wiki_pages`), `wiki_write_guard`.
  - The legacy path keyword is removed and the store goes in the store slot, with no replacement keyword: `decision_budget` (`budget_report`, `read_decision_budget_events`, `record_decision_answered`), `decision_notify.maybe_notify`, `erasure` (`key_source_from_config`, `purge_configured_erasure_key`, `refuse_local_key_inside_a_store`), `memory_class_backfill` (`build_backfill_report`, `classify_residual`, `discover_wiki_pages`), `page_recompile_undo.read_git_blob`, `pii` (`contacts_surface_root`, `excluded_surface_root`, `read_entity`, `read_entities`, `entity_read_by_uid`, `read_identifier_facts`, `record_placement`, `write_record_section`, `delete_record_section`, `vault_page_path`), `pii_attribution.build_attribution_context`, `pii_verdicts` (`is_marked_is_pii_migrated`, `load_is_pii_values`, `lookup_is_pii_verdict`, `record_is_pii`, `ledger_scan_exclusions`), `raw_screening` (`committed_raw_with_values`, `emit_hold_messages`, `hold_messages`, `install_raw_hold`, `make_raw_hold`, `mark_processed`, `raw_screen_ledger_path`, `unscreened_raw_files`), `reasoning_tiers.load_authority_manifest_for_pipeline`, `resolution_claims` (`ingest_resolution_claim`, `list_active_resolution_claims`, `revoke_resolution_claim`), `supersession`, `unfold` (`find_fold_record`, `unfold_page`), `usage_report`, `vault_declaration`, `verdict_effects` (`apply_verdict_effect`, `queue_coordinate_batch`), `verdicts` (the pair and status functions), `drops.restore_drop` (`raw_root=`).
  - `verdict_effects` (`apply_propose_merge_effect`, `apply_suppress_or_attribute_both_effect`, `write_fold_evidence`): the keyword `wiki_root=` is now `store=`. `verdicts.record_pair_decision`: `knowledge_root=` and `wiki_root=` are now `knowledge_store=`.
  - The first parameter is renamed to `store` and takes a store: `decision_budget` (`default_events_path`, `default_shapes_path`, `record_overflow_shapes`), `resolution_claims` (`default_resolution_claims_path`, `read_resolution_claims`), `retraction_cascade` (`default_retraction_review_path`, `read_retraction_reviews`, `scan_retraction_cascade`), `triage.coordinate_request_researcher` and the `verdicts` ledger functions (`close_wave`, `duty_cycle_report`, `ensure_ledger_initialized`, `epoch_registry_path`, `history_path`, `ledger_dir`, `ledger_exists`, `load_epoch_registry`, `note_run_night`, `open_epoch`, `partition_path`, `read_history_entries`). `dedupe.rewrite_references(..., wiki_view, ...)` takes a `DirView` where it took `wiki_dir`.
  - Already in 0.36.0, but not named in its section: the first parameter was renamed from `wiki_root` or `knowledge_root` to `store`, with no legacy keyword kept, in `authority.find_duplicates_in_wiki`, `axiom_governance`, `bounce_join` (`join_identifier`, `wiki_page_for_uid`), `contact_surface_lint`, `convergence.compute_convergence_report`, `coordinate_coverage`, `filing_checks.file_findings`, `fold_bodies` (`restore_page`, `stash_page`, `window_days`), `fold_graph_lint.scan_fold_graph`, `page_decompose`, `page_description` (`build_description_report`, `discover_wiki_pages`), `policy_pack_edit_proposals`, `raise_filing_checks.run_after_publish`, `recompare`, `schedule` (`generate_cron_line`, `generate_launchd_plist`, `generate_systemd_service`, `install`), `signal_mining` (`mine_decision_shapes`, `mine_underdetermined_shapes`), `storage_status.build_status`, `store_access_check.check_access`, `store_decisions` (all but `open_store_scope`), `store_intake_dispatch.dispatch_store_intake`, `store_reviews`, `subject_population` (`build_raw_member_subject_report`, `build_subject_population_report`, `discover_raw_member_candidates`, `run_subject_population`), `sync_filing_checks.file_findings`, `sync_integrate.plan_repo_syncs`, `tier_movement_proposals` (the ledger functions), `triage` (`run_triage`, `submit_answer`), `uid_collision_lint.scan_uid_collisions`, `witness_anchor`, and `provenance` (`wiki_root` is now `wiki_dir`). Also in 0.36.0: `raise_acceptance.submit_raise` and `raise_retract.apply_retract` take `queue_store` where they took `knowledge_root`, and the keyword is `store=` (was `raw_root=`, `wiki_root=` or `knowledge_root=`) in `owner_memory_bridge.bridge_owner_memories`, `page_description.describe_pages`, `signal_mining.shape_key_for_entry`, `subject_population.apply_subject_population`, `sync_filing_checks.run_after_push` and `sync_integrate.make_held_filer`.
- **BREAKING:** these functions no longer accept a path where they take a store (athenaeum#3919). Each store parameter takes a `StorageFacade` only, and a keyword-only `location=` (`raw_location=` / `wiki_location=` for a raw or wiki store) names a surface in that store, or `None` for the default wiki or raw folder. For a folder, open its knowledge root with `storage.facade_for(<root>)` and pass that store with `location=storage.location_of(<store>, <folder>, "wiki")`.
  - `corrections` (`append_corrections_ledger`, `default_corrections_ledger_path`, `load_parked_corrections`, `previously_handed_off_refs`, `retry_parked_corrections`, `run_correction_phase`, `write_correction_handoff`) and `intake_audit` (`discover_unclaimed_shape_rule_candidates`, `find_unclaimed_raw_files`, `raise_unclaimed_files`, `run_intake_audit`).
  - `decision_budget` (`budget_report`, `default_events_path`, `default_shapes_path`, `read_decision_budget_events`, `record_decision_answered`, `record_overflow_shapes`), `decision_notify.maybe_notify`, `decision_presentations` (`load_presentations`, `save_presentations`), `decisions` (`SubjectResolver`, `collect_unframed_decisions`, `list_pending_decisions`, `list_pending_decisions_page`, `load_migrated_queue`, `migrate_legacy_queues`) and `resolution_claims` (`default_resolution_claims_path`, `ingest_resolution_claim`, `list_active_resolution_claims`, `read_resolution_claims`, `revoke_resolution_claim`; the last three take no `location=`).
  - `retraction_cascade` (`default_retraction_review_path`, `read_retraction_reviews`, `scan_retraction_cascade`), `supersession` (`append_supersession_record`, `decide_supersession`, `enact_supersession`, `read_supersession_records`) and `transcript_receipts` (`ReceiptRun`, `append_receipt`, `iter_receipts`, `list_ledger_names`, `lookup_receipt`, `partition_path`, `write_receipt_for_origin`, `write_receipts_for_files`).
  - `verdict_effects` (`apply_propose_merge_effect`, `apply_suppress_or_attribute_both_effect`, `apply_verdict_effect`, `queue_coordinate_batch`, `write_fold_evidence`) and `verdicts` (`append_verdict`, `challenge_coordinate_answer`, `close_wave`, `duty_cycle_report`, `ensure_ledger_initialized`, `epoch_registry_path`, `get_verdict_status`, `history_path`, `iter_live_entries`, `ledger_count`, `ledger_dir`, `ledger_exists`, `list_by_verdict`, `load_epoch_registry`, `lookup_pair`, `mark_pairs_stale`, `note_run_night`, `open_epoch`, `partition_path`, `read_history_entries`, `record_pair_decision`, `show_one_pair`, `show_stale`).
  - `access.acts` (`attribute_synced_edit`, `authorize`, `authorize_recorded`, `config_unusable`, `edit_permitted`, `load_gate_config`), `access.deployment.startup_refusal`, `access.migrate` (`apply_migration`, `plan_migration`) and `access.writers` (`accept`, `countersign_link`, `notices`, `peer_answer_honoured`, `remove`, `start_link`, `writer_rows`), with no `location=`.
  - `identity_resolution` (`resolve_handle_query`, `resolve_handles`), `off_corpus` (`append_verdict_off_corpus`, `erase_off_corpus_record`, `off_corpus_root`, `off_corpus_store`; no `location=`), `pending_merges` (`revalidate_pending_merges`, `write_pending_merge`; their `store=` keyword) and `triage.coordinate_request_researcher` (no `location=`).
  - `corrections.find_correction_batches` (its `location=` names a raw surface of the store), `corrections.run_trust_dryrun` (one `store=` replaces `raw_store=`, `wiki_store=` and `knowledge_store=`, and the dry run reads that store's default raw intake and wiki), `pii.entity_page_type`, `contact_record_fold.resolve_contacts_destination` and `off_corpus` (`build_off_corpus_index`, `query_off_corpus`).
  - `drain.run_drain` (keyword-only `store=`, with `raw_location=`, `raw_folder=` and `wiki_location=`; `raw_store=` and `wiki_store=` are gone), `resolutions.resolve_auto_apply_threshold_for` (new `location=`), `transcript_receipts.classify_for_correct_gate` (new `location=`), and `transcript_receipts` (`ledger_dir`, `read_ledger_bytes`, `append_ledger_bytes`). `resolutions.propose_resolution` no longer takes `store=`: it never read it.
  - `librarian.pull_read_only_surfaces` (no `location=`: it reads the store's knowledge root).
  - `access.principals.load_configured_principals` and `access.writers` (`registry_members`, `store_root_for`), with no `location=`: each reads the store's knowledge root. A caller that holds only the knowledge-root folder loads the registry with `access.principals.load_principals(config.resolve_principals_path(<folder>, config))`.
  - `access.can` (no `location=`: it reads the store's knowledge root) and `vault_grant.caller_vault_read_check`, whose `store=` also takes a function of no arguments that returns the store, for a caller that hands the check to the store it is still opening (`open_store(vault_read_allowed=...)`).
  - `rebuild_index` (also exported as `athenaeum.rebuild_index`) and `librarian` (`resolve_raw_targets`, `tier0_bounce_mark`, `tier0_bounce_verdict_mark`, `tier0_do_not_email_mark`, `tier0_handle_upsert`), each with a new `location=`. `resolve_raw_targets` reads the raw folder at that location; the others read the wiki.
  - `search`: the backends' `build_index(store, cache_dir, *, location=...)` (`SearchBackend`, `FTS5Backend`, `VectorBackend`, `KeywordBackend`), their `query(..., wiki_store=..., wiki_location=...)`, `FTS5Backend.expired_candidates_by_type(wiki_store, ..., wiki_location=...)`, `build_fts5_index` and `build_vector_index` (new `location=`), and `find_personal_page_by_exact_name(query, cache_dir, store, *, location=...)`. The example hooks `session-start-recall.sh` and `rebuild-index.sh` resolve their wiki folder before building.
  - `pending_merges`: `resolve_merge`'s `store=` is now required, and `close_proposal_as_already_merged` and `withdraw_pending_merges_for_retired_pages` take a new required `store=` with an optional `location=` for the wiki that holds the queue file. `ingest_resolved_merges` takes a new required `store=` for the knowledge root that holds it. Each used to resolve the store from the queue file's folder when none was given. The queue file is still passed as before. `ingest_resolved_merges`, `close_proposal_as_already_merged` and `withdraw_pending_merges_for_retired_pages` (dry run included) raise `ValueError` when the store given does not hold the queue file, so the file is never rewritten in one knowledge root while the store reads another.
  - `mcp_server.recall_search` (its `location=` names a wiki surface of the store; it used to be ignored when the first argument was a path) and `mcp_server.entity_read` (no `location=`: it reads the store's knowledge root). A path raises `TypeError` naming the replacement. A handle-shaped query and the off-corpus shard read through that store as the knowledge root, for a surface's wiki too, where they used to resolve the wiki folder's parent to a store. The MCP server's `recall` and `read_entity` tools search and read through the store the server holds open on its knowledge root. The same rule now holds where a function given a store and a wiki `location=` read the knowledge root: `tiers.tier3_create_params` (per-type guidance), `compile_routing.resolved_correspondent_uid` (the contacts lookup), and, in `decision_answers`, a rule-proposal approval and the recorded actor's access check read the given store, where they resolved the wiki folder's parent to a store. For the default wiki, and for a surface inside the knowledge root, that was already the same store. For a surface whose wiki lies outside the knowledge root, the fold's undo copies, its contact records, a field-correction value in the listing and a new page's surface now come from the knowledge root's store, where they came from the folder above that surface; an oversize page there goes to review instead of being moved.
  - `batch.process_batch_run` and `batch.collect_pending_batches` take a new keyword-only `knowledge_store=`: the store over the parent folder of the wiki they are given. The address gate's identity records, the attribution context, a new page's destination and a collected classify batch read the knowledge root through it, where they turned that folder into a store. It is needed only when the wiki is not the default wiki of a store rooted at its parent (a surface); a call without it then raises `TypeError` before anything is submitted or written.
  - `decision_answers.LiveQueue`, `merge.merge_clusters_to_wiki` (`store=` in place of `knowledge_root=`, no `location=`), `pii.vault_page_holder` (no `location=`), `quarantine` (`list_pending_quarantine`, `read_quarantine_ledger`, `record_attempt`; their `wiki_store` is required), and `spend` (`ceiling_tripped`, `resolve_ledger_path`; `wiki_root=` is gone, and `store=` stays optional).
- **BREAKING:** a receipt `Sealer` is handed a `transcript_receipts.ReceiptPartition` (the store, the month and the location that hold the partition) where it was handed the partition's file path (athenaeum#3919). `Sealer.seal(partition, start_line, end_line, lines)` and `Sealer.verify(partition, ...)` take it, as do `receipt_sealers.read_range` and the built-in sealers; `partition.name` is the file name a seal's payload commits to, so existing seals still verify. `receipt_sealers.AnchoringSealer` no longer takes `wiki_root=`: it writes its records through the partition's store. `transcript_receipts.ledger_wiki_arg` is removed.
- **BREAKING:** `EntityIndex`, the attribution context and the cluster screen carry a store and a location, not a folder (athenaeum#3919). `EntityIndex.wiki_root` is removed: an index has `.store` (a `StorageFacade`) and `.location` (a wiki surface name, `None` for the default wiki), and a caller that needs the folder asks `index.store.directory("wiki", location=index.location)`. `EntityIndex(store, locator, *, location=None)` and `EntityIndex.from_page_records(store, records, locator, *, location=None)` take a store where they took the wiki folder. `pii_attribution.AttributionContext.wiki_root` is removed: the context has `.store` and `.location`, and `build_attribution_context(store, ...)` fills them in. `cluster_comparator.ClusterScreenContext(wiki_root=, knowledge_root=, ...)` is now `ClusterScreenContext(store=, location=None, ...)`. In `entity_index_cache`, `load_with_stats`, `load_entity_index`, `page_by_uid_filename`, `locate_entity_page` and `entity_index_for_uid` take a store only (a wiki folder is no longer accepted), each with a new keyword-only `location=`; the module's `StoreArg` alias is removed (the store parameters are typed by its `WikiStore` protocol). `storage.load_entity_index(store, surfaces=(), *, reader, location=None)` takes the store where it took the wiki folder: it indexes `store.directory("wiki", location=location)`, and the index carries that store and location. To index a folder you have no store for, use `storage.PageLocator(folder, reader=...).index()`, whose index carries no store (`.store` is `None`). `EntityIndex.wiki_directory()` (new) returns an index's wiki folder, falling back to the folder its locator walks. The create-name gate (`tiers.validate_create_name`) reads retired names and short-name matches through the index's store and raises `TypeError` for an index that carries none, where it used to resolve the index's wiki folder to a store.
- **BREAKING:** `off_corpus.build_off_corpus_index`, `query_off_corpus` and `erase_off_corpus_record` read the off-corpus surface through the store they are given, as that store's location for the `off_corpus.adapter` surface (athenaeum#3919). The store must be opened with the configuration that declares the surface (as every command opens it); before, the surface folder was read through a store made over it alone. With a store opened without that surface, the build and the erasure raise `OffCorpusConfigError` naming the surface folder (the erasure before it deletes anything, so no erased record is left in the index) and the query returns no off-corpus hits.
- **BREAKING:** `dedupe.merge_duplicate_persons(..., apply=True, contacts_root=...)` needs `store=` (athenaeum#3919). The contact-record fold runs the attribution seam, which now reads through the store the merge runs on; a call with `contacts_root` and no store raises `TypeError` before any page or contact record changes. Before, the seam read through a store made over the contacts folder's parent. `dedupe persons --apply` always passes its store. A merge with no `contacts_root`, and a dry run, still need no store.
- Two internal checks that run before a store exists take the knowledge folder rather than a store (athenaeum#3919): `init.check_copy_destination(dest, knowledge_dir, *, what=...)`, which `athenaeum init` runs before it creates the store, and `layout_migrate.cache_dir_inside_store_message(knowledge_dir)`, which `athenaeum run` and `athenaeum storage migrate` run before they open one. Neither is in an `__all__`.

### Added

- `athenaeum schedule install --interval` installs a second unit that runs
  `athenaeum ingest --if-triggered` every 30 minutes (`--every-minutes`,
  `--unit-name`, `--key-command`, `--max-runtime`), on launchd, systemd and
  cron. `schedule remove` removes it (`--interval` for it alone), and
  `athenaeum doctor` reports it as `interval_schedule`. `ingest --if-triggered`
  gains `--key-command` and `--key-from-cache`, read only when a trigger fired
  (athenaeum#4163).
- `athenaeum ingest --evaluate-only` is the documented entry point for trigger
  evaluation: its JSON line now also carries `backlog_files`, `backlog_bytes`
  and `seconds_since_last_run`, and tests pin its keys and exit codes
  (athenaeum#4161).
- The agent triage lane can store a **recommendation** instead of answering: a researcher returns a `TriageRecommendation` (value, `high`/`medium`/`low` confidence, rationale, quotes, basis pages) for a `merge`, `question` or `coordinate` item. It is shown by `decisions list`/`review`, listed in `untrusted_text` and appended to `wiki/_triage_recommendations.jsonl`, and withdrawn when the item or a basis page changes. No page text is stored: a quote is kept as a position and content hash, and read from the live page when listed. No answer is submitted for a `merge` item or a `duplicate` (fold) question, and no model is called. A listing never replaces a stored recommendation, and an answer file that would be refused does not block the item. The digest offers items without a confident recommendation first. A researcher that raises is counted as `failed` instead of ending the pass (run deadline and lost lease still end it), and the report gains `competence_recommended`, `competence_failed`, `competence_skipped`, `quotes_dropped` and `answer_check_failed` (athenaeum#4155).
- `athenaeum access log reseal` (dry run unless `--apply`) seals decision-log rows recorded after the head record and records that it did. `verify` and `export-head` exit 3 for an intact but unsealed chain (`export-head` prints only the sealed head), `athenaeum doctor` reports the log, and the run summary carries an `access-log` entry (athenaeum#4160).
- Both access ledgers are bounded and segmented: each keeps 256 MiB and 90 days of rows by default, then compresses its oldest segment into an archive (`access_ledgers.at_limit: drop` deletes it instead). `athenaeum access log verify` walks every retained segment and reports where the retained chain begins, `verify --archived` checks the archives, and `athenaeum doctor` reports each ledger's size and bound. Once segments have been archived, `verify` also fails when an archive is missing, changed or has been moved elsewhere. A large ledger is compressed only by the librarian run or `athenaeum access log archive --apply`, never by a hook (athenaeum#4171).
- `athenaeum doctor` has a `service_unit_flags` row: it fails when a launchd agent or systemd user unit in your own directories starts athenaeum with a flag this version does not accept, and names the unit and the flag. Such a unit exits every time it is started and nothing else reported it. A unit that reaches athenaeum through a shell or a wrapper script is not read.
- A page `description` that says no more than a job the page's own history says has ended can be replaced with the jobs that history says are held: `athenaeum description backfill --stale` lists the changes, `--apply` writes them, the first old text is kept in `description_previous`, every other page naming an ended employer is left to a person (`--needs-person` lists each with the reason), `--only FILE` writes just an approved list, and no model is called (athenaeum#4290).
- `store_decisions.open_store_scope(root, config)` gives the block the store it holds (`with open_store_scope(root) as store:`); it used to give `None` (athenaeum#3919).
- `storage.location_of(store, folder, namespace)` names the location of an open store that a folder stands for: `DEFAULT_ADAPTER_NAME` for the store's `wiki/` (`raw/`) folder, or a surface's name for that surface's root under `"wiki"` (a surface holds pages only, so it is never a raw location) (athenaeum#3919). The folder is compared by identity and only the given store is searched; any other folder raises `TypeError`. Commands use it to turn a `--wiki-root` into a location of the store they opened.
- `storage.find_undo_for_path(store, path)` lists the undo entries of a file named by its path, and `storage.put_undo_for_path(..., refuse_outside=True)` raises `ValueError` for a path no namespace of the store owns instead of copying it by path (athenaeum#3919).
- `athenaeum.storage.owns_path(store, path)` answers whether a store has a place for an operator-named path, and `storage.place_file` takes `store=` to write through a store the caller opened (athenaeum#3919).

### Fixed

- A correction addressed by `alt_emails` is looked up as an `email` one is, through the contact records, so it reaches the person whose address stands only there instead of creating a second person page named after the address. Such a target never creates a page: an unknown address is parked, or held when ratified. A page that still lists the address resolves as before, whatever its case, unless the contact record names a person whose page is missing, which is a question. No page is created from a handle value that holds an address, under any key.
- A correction addressed by a source handle is matched against the pages as they are, not only `registry.json` (recall and `resolve-handles` still answer from `registry.json` alone, without reading pages), so a ratified one is applied on the next pass instead of being held as no longer resolving, and a later batch updates that page instead of creating a second one. Where a person page carries a company's handle too, the declared `type` picks the company page. A page a create named after its own handle takes the first `name` a correction brings; a name a person had a hand in is weighed as before, and ratifying a name as it stands records who gave it. A `name` that is blank or not text is refused for that record alone instead of stopping the phase.
- An `ingest-answers` or `ingest` answer pass over a store with many old answers is several times quicker: the pending-merges files and `athenaeum.yaml` are parsed once per text instead of once per answer, and the daily retry no longer re-judges a file refused for good (superseded, already resolved or answered, or naming a question or proposal that is not queued) while the file, the other answers for that decision and its queue block are unchanged (athenaeum#4242).
- A relative knowledge root (`--knowledge-root k`, `--path k`) works in every command; `run` had stopped with `PageReadRefusedError` since 0.36.0 (athenaeum#4277).
- Answering "discard" to a quarantine decision whose queue is in a wiki surface discards the file; it used to fail, because the surface's folder was passed where the store is expected (athenaeum#3919).
- `remember` no longer lists every indexed folder to refresh the search index: it indexes the note it wrote. Its time grew with the number of pages and notes. A change made by anyone else is picked up by the next run or `reindex` (the vector index takes the same path). Such a refresh does not count as a fresh build: the index keeps its earlier build time, and a recorded refresh failure stays.
- `ingest --if-triggered` at a reached per-day spending limit no longer skips the whole tick: answered questions and decision answers that need no model call are applied, and `held_for_spend_limit` in the summary counts what waits (athenaeum#3406).
- The owner's local work (command line, hooks, scheduled runs, a local MCP server on the machine that holds the store) is no longer refused, with or without an `access:` policy, when an access ledger cannot be opened or written; the lost rows are counted, warned about once and shown by `doctor`. A caller over HTTP, and anyone who is not the owner, is still refused (athenaeum#4160).
- A linked folder under `raw/` that `storage.intake_roots` does not declare no longer ends `ingest`; it is read and named in a warning.
- Front matter nested very deeply is now treated as unreadable front matter. It could end the process while being parsed.
- A page or raw file that cannot be read no longer makes the whole listing of its folder fail when it was changed in the last 20 ms or its modification time is ahead of the clock. A run or a command then saw an error, or no pages or intake at all. The file is listed with a version that says it is unknown, so nothing caches it or writes over it, and reading it still fails (athenaeum#4280).
- Checking whether the access audit log can be written no longer creates it, and a store writes its audit rows to the cache it was opened with, so a store left open cannot put a file into another one (athenaeum#3181).
- A classification reply about a person already on file no longer logs a false `llm-schema-mismatch` warning: the response contract now accepts the `candidate_uid` shape the prompt asks for.
- A `## ` heading from page text left unfenced in an old pending question is no longer reported as a malformed header, once per heading: the file gets one warning with a count, and a rewrite keeps the text under its question instead of dividing it off (athenaeum#4248).
- An older process that keeps writing after `access log archive` drops the head record's archive note. `verify` now names that case (exit 4), `status` and `doctor` no longer report it sealed, and `access log reseal --apply` restores the note (athenaeum#4253).
- `athenaeum access log verify` and `reseal` hash the archives before they take the append lock, so a large archive no longer holds up a writer while a lost archive note is checked (athenaeum#4253).
- The agent triage lane's default researcher now finds pages named `<uid>-<slug>.md`: pair ids are filename slugs, and it looked them up as uids, so it declined every such coordinate item (athenaeum#4155).
- For callers of `EscalationItem`: the members of a pair are read from its `members` list, not from a `Members involved:` line in the description, which can be quoted text.
- An answered old question with a heading inside its text and no answer above that heading is held with a reason instead of being archived without its answer.
- A heading is no longer taken for quoted page text when its header has `(from ` or its text has a `**Conflict type**:` line, and the warning about quoted headings names the first three (athenaeum#4248).
- Rejecting a merge proposal that has an unusable source records the rejection between two of the other sources, a source path too long to open counts as unusable, and an answer to a source that is a link changes the file it leads to instead of replacing the link.
- `decisions next` no longer hands out an item marked not offered: it takes the oldest offered one, and says so when only such items are left (`decisions next --json` then prints `{"id": null, "type": null, "not_offered": N}`). The digest counts an item's age in local days, as `decisions count` does.
- `tiers.tier4_escalate` and `tiers.reresolve_open_questions` raised `TypeError` for a proposal in a pending file whose folder is no location of the store. They now apply nothing and leave the question for a person (athenaeum#3919).
- `athenaeum serve` refused every vault read, the local owner's and a granted person's included: the store it opens at start had no vault check, and every open store is asked. It now carries the server's own per-caller check. A server over loopback HTTP with no `access:` policy verifies no caller, so it returns a vault value to any local process that asks for it, as before 0.36.0 (athenaeum#4276).
- `athenaeum repair --wiki-root <surface> --apply` writes to that surface; it used to rewrite the default `wiki/` (athenaeum#3919).
- `athenaeum repair --wiki-root <folder>` no longer creates a stray `wiki/athenaeum.yaml` (athenaeum#3919).
- A triage answer to a question with a closed answer set (a widen option, or a short-name notice answered with a page uid) is submitted without the appended `decided_by` text, which made the applier refuse or misread it (athenaeum#4155).
- A merge question shows a source's path when its title is an identifier or is shared, says when a source file is missing or unreadable, and does not print an identifier as the target's name. A question whose sources are all unreadable, or are named only by identifiers and have no text, stays listed but is not offered among the digest's daily items; the digest (`not_offered_total` and the headline), `decisions count` and `decisions list` all say so. A source found only on a surface fewer may read than the wiki shows its path alone (athenaeum#4239).
- One bad file in `raw/answers/` (invalid UTF-8, or a value of the wrong type) no
  longer stops the whole `ingest-answers` pass: it is reported as malformed and
  every other answer applies (athenaeum#4044).
- Overturning an attribution-tier audit, through `decisions answer` or
  `calibration review`, now re-files the contact value. When it cannot (the verdict
  needs an owner or a relation), the review is still recorded and you are told
  which `athenaeum attribution place` command to run (athenaeum#4044). An agent's or unknown answerer's confirmation or overturn is recorded once as a recommendation: nothing moves, calibration does not count it, and the item stays open; on an audit, a later answer that is not a person's does not supersede a person's. An overturn that files nothing says why and what to run, and the review routes refuse to file undeclared vault data as `attribution place` does.
- A retire pass no longer retires the raw memory a question names between the
  answer and `ingest-answers`. A checked block in `_pending_questions.md` with no
  `**Write-back**:` stamp counts as not applied yet (athenaeum#4044).
- With several notify commands, one that fails is sent the digest again on a later
  run; a success by another no longer counts for it (athenaeum#4044).
- A contradiction answer is no longer written to a dead page of a second wiki, and
  a direction answer that would make two pages `refines` each other is held
  (athenaeum#4044).
- Folding a page with no body no longer makes the surviving page unreadable (athenaeum#4151). Frontmatter whose closing `---` ends the file now parses. A fold ends the draft with a line break, and refuses (`fold_unreadable_frontmatter`, nothing written) a draft that opens with `---` but does not read as one frontmatter block. `decisions unfold` takes the unfolded page off the surviving page's `aliases:`, and restores the surviving page from its pre-image once every folded page is unfolded, within the undo window and only when nothing else edited it (folds made from this release on). New `athenaeum repair --stacked-frontmatter` (dry run by default) repairs pages already left with a stacked block. Every module now shares one definition of where frontmatter ends, so the maintenance passes, `decisions propose-fold` and the source label handle a page that ends at its closing `---` instead of skipping it. A fold now carries each folded page's own `aliases:` onto the surviving page, and unfold takes them back. A source label an older release stacked on such a note still verifies. A single-string `aliases:` value is carried by a fold like a one-item list, and aliases in non-Latin scripts are no longer treated as equal to each other.
- A record appended to a ledger inside a knowledge store after a cut-off write is no longer joined to the fragment and lost, such as a decision answer reported as applied that stayed pending. The writers of these ledgers now say they append whole lines (`whole_lines=True` on the storage append calls), and those start on a new line; the fragment's bytes are kept, and a plain append still adds exactly the bytes given. A third-party storage backend with its own `append` gets this only if it sets `appends_whole_lines` (athenaeum#4219).
- A batch-mode run no longer embeds every existing page name of a type each time it checks a new name of that type. With no model to confirm a match the answer was always "no match", and the work cost about a minute per new name at a few thousand pages (athenaeum#4159). The `degraded=no-confirmer` warning is no longer written by this path.
- A batch run stopped part-way through applying results no longer discards them, and counts the files it finished (athenaeum#4159).
- Releasing an expired pending-batch lease no longer drops the context a tier-3 batch needs to be applied (athenaeum#4159).
- A file whose batch request errors is no longer submitted again on every run: it waits, longer after each error in a row (one hour, doubling, up to a day), in the stuck-file ledger. Errors about the request itself (an invalid or too large request) set it aside after `librarian.stuck_file_threshold` of them, with the provider's error type as `last_error`; overload, rate-limit, server, credential and billing errors only make it wait. Editing the file makes it eligible at once, and the run summary counts the files waiting (`request_error_waiting`). When every request of one kind fails with the same type over two or more files, a warning names the type and model and a file not already failing on its own request is not set aside; after `librarian.batch_failure_report_after` such errors in a row the run summary (`request_error_needs_person`) and `athenaeum doctor` report the files (athenaeum#4222).
- Batch request errors are judged over distinct files: every request of a batch, or else every classify, create or merge request, failing alike over two or more files is taken as a configuration or provider fault, unless those files were already failing on their own requests. Expired and canceled requests make a file wait too. A file that keeps failing for a reason that is not the file is reported as needing a person, a wait longer than the cap (a clock moved back) is due, a damaged count in the stuck-file ledger no longer stops a run, and a file held for an orphaned batch no longer fires a compile on every tick.
- A second read of a partly applied batch judges its request errors over every request the batch answered, so a file left for later is not charged with a failure during an outage (athenaeum#4258).
- In batch mode a hard-bounce note now marks the contact record, as it does without batching, with no model call (athenaeum#765).
- `serve --cache-dir` now moves everything the process writes there, including the access logs of stores it opens itself, and a store keeps the cache directory it resolved at open, also when it is reopened (athenaeum#3181).
- A server given its own `--cache-dir` is separate from the jobs for reading as well as writing: the kill switch, install key, `config.env`, spend ledger with the daily limit, break-glass grants, erasure key and batch state are its own, so pausing the jobs does not pause it (athenaeum#4289).
- Files applied from an earlier run's batch are no longer left out of a batch run's totals when it also processes new files (athenaeum#4159).
- A scheduled tick that stops at its deadline after compiling something now counts as a run for the elapsed-interval and nightly triggers, so the next tick no longer fires at once; a tick that compiled nothing while files it could take are waiting leaves them overdue whatever its exit code (a tick ending cleanly or at its deadline whose only leftovers are held, backed off, leased to a batch or set aside counts), and files already leased to a batch no longer count toward the backlog-size triggers. A tick with no other trigger now fires when a pending batch is due for a poll (`trigger` is `batch-poll`); such a tick only polls and collects (new files wait for their own trigger) and does not advance the trigger stamp, so a batch still running no longer waits for the next interval (athenaeum#4192).
- A pending batch that cannot be collected is retried with a widening wait (from the second failure in a row, up to a day) instead of on every run, and after `librarian.batch_failure_report_after` failures (default 5) the run summary names it in `failing_batches` with its attempt count and reason; when that many failures in a row were about the batch itself (a 4xx other than 401, 402, 403, 408 and 429, or unreadable results), the first of them three days or more ago, the batch is retired: its files are classified again (and billed again), and the summary names it in `retired_batches`. A batch that is only still running, or an API that cannot be reached (connection errors, timeouts, 408, 429, 5xx, refused credentials), never retires one. A poll that answers "still running" clears the failed-poll flag, and the summary counts files held by an orphaned batch (`orphan_held`) (athenaeum#4189).
- A batch run builds the excluded-record index at most once, when a name first needs it, and shares it across the address and correspondent lookups of every batch it applies, instead of scanning the whole surface again for each address (athenaeum#4191).
- The first-tier merge screen reads the authority manifest from the configured path (`ATHENAEUM_AUTHORITY_MANIFEST`, then `librarian.authority_manifest_path`); folded pages are no longer dedup candidates; a pair dropped because a page became a tombstone is reported as `tombstone-dropped`, not `t1-rejected`; and a reject logged under earlier screen rules is screened once more, where it used to bind for good; until that screen gives a readable answer the old reject stands (athenaeum#4193).
- A batch run stopped at the wrong moment no longer loses paid work or leaves its cost out of the spend ledger (athenaeum#4188). The pending-batch handle is written as soon as the API accepts the submit; if it cannot be written the batch is cancelled. Each batch is booked once: the settlement record keeps the token counts, the spend row names the batch ids (`batch_ids`) under a lock on the ledger, and a later run writes a row marked `booked_late` for any batch no row names. A reservation past the batch retention window counts against no ceiling and is not listed by `athenaeum spend`.
- On a single-user install, an unwritable access-decision log is warned about once per process, naming `athenaeum access log verify`, and the count of lost decisions is reported at exit, instead of one warning per decision. Allow and deny answers are unchanged, and the log still needs recovery (athenaeum#4159, athenaeum#4160).
- A write to the access decision log that is cut off part way no longer leaves a log nothing can repair. Recording goes on from a new line, with those rows marked unsealed and one warning; `athenaeum doctor` and `verify` name the torn line; and `athenaeum access log reseal` (dry run unless `--apply`) keeps the removed bytes beside the log, removes only what is no complete row, records the repair in the chain, and re-seals. The other append-only files in the cache directory now start a new line after a fragment instead of joining the next record to it. A re-seal refuses, changing nothing, unless every row it keeps chains. A torn line among rows already sealed, or anywhere but last in a closed segment, makes `verify` and `doctor` report the log broken (athenaeum#4199).
- A line in the access decision log that is not a row and not a cut-off write no longer stops all recording: rows keep being written, unsealed, until `athenaeum access log reseal --apply` removes the line. The run summary says `damaged`, not `unwritable`, for a broken log that still records; a verdict line of the wrong shape costs one row; and `log_status` and `verify` scan the active file outside the append lock (athenaeum#4199).
- Two writers appending to one ledger at the same moment no longer leave a stray blank line: the check for a cut-off last line and the write are one step, under a lock on the file that is waited for at most two seconds. A blank line already in a decision log is now skipped by every reader (athenaeum#4199).
- `athenaeum serve` starts under an `access:` policy that grants `anyone` nothing. Its own start-up read of the wiki schema ran as an anonymous caller, so a local stdio server and an HTTP server both stopped with `AccessDenied` the moment a policy was added. That read now runs as the operator; every request still runs as its own caller.
- A grant to `person:<id>` or `service:<id>` is honoured for a caller the principals registry links to that id. The registry file lists a bare id (`ada`) and the caller was resolved to it unchanged, so it never matched the grant; and the registry itself was read as the caller being resolved, which a caller with no `anyone` grant was refused. A caller now resolves to the spelling grants use, and a server reads the registry once at start-up. A break-glass grant to a registry person matches for the same reason. A registry person whose bare id happens to be `owner` is no longer taken for the install's owner over HTTP: name that person in the policy's `operator:` instead. `athenaeum access migrate` uses the same spelling, and its read-set check now fails for a grant no registry principal resolves to.
- `remember` works for a caller granted `write`. The tool was listed for `write` but every call needed `compile`, so the caller saw the tool and was refused. Creating a new raw-intake item now needs `write`; `compile` still covers it, and changing an existing raw item or a page still needs `compile`.
- Serving one entity or a listing no longer writes rows to the access ledgers for every record it looks through. `read_entity`, `enumerate_entities` and a refused sensitive read used to check and record each page or record of a surface, so one call grew the ledgers with the size of the store. A scan is now one decision for each location, each page or record that is returned is still checked and recorded on its own, and a refused request still leaves its refusal row. The record of one entity is looked up in the persisted record index, which re-reads only the records that changed. The owner's own batch reads are still counted as before.
- The `calibration_summary` MCP tool answers again. It handed its reader a folder path where a store is expected and failed on every call.
- A look-up that finds nothing no longer writes rows for every page. `read_entity` with an unknown uid, the first read of a page whose file name lacks its uid, and `recall`'s scoring and ranking of its candidates are each one decision for a location; each page returned keeps its own row. With `own_reads: rows` or `audit_reads: true` the owner also gets one row for a scan, where there was one for each record.
- A served `read_entity` answers as before when the erasure key cannot be loaded, and never creates a key. It loads the key only after a record changed, and reads the record the index names to check its uid before using it.
- A record index cache that holds a null uid is taken as damaged and rebuilt. `read_entity` answered without the contact record, and said nothing, when its entry had one.
- The do-not-email copy reads only records that changed, stops at the run's deadline, and passes over a file it cannot read, and a folder inside the records it cannot open, with a warning; when the records folder itself cannot be read, or a folder cannot be opened and the records hold a symlink, the phase still stops. Every page of a marked entity is read again on each run, about 12 to 20 seconds for 7,000 marks. It covers every class of record, marks both pages of one uid, writes one line, replaces a page's own `false` with a log line, and a reader of the record still gets the mark's reason, date and source. The record index cache is rebuilt once. `surface-divergence --field do_not_email` names the marks that are on a page only (athenaeum#4229).
- The SessionStart hook waits a second at most for the decision log and for its own input, and no longer repeats its access notice after `/clear`.
- The SessionStart `index-check` hook now says when the access decision log is unwritable, unsealed or has stopped recording. The warning was only written to stderr, which hooks discard. It is shown once a session and never blocks it.
- Reading one entity no longer takes seconds on a large store once the record index exists. The records are examined with one `stat` each, and only the changed ones are read again, so an edit, an erasure, a move or a `git checkout` is still seen by the next read. The first read with no index still parses every record, and a surface that holds a symlink is still listed file by file (athenaeum#4229).
- The SessionStart `index-check` notice now says that a write to the access decision log was cut off, and names `athenaeum access log reseal`, when the log holds a torn line. It called such a log unsealed (athenaeum#4229).
- `recall` no longer answers a refused read as an empty result. On the command line it prints the reason and exits 1; over MCP a local caller is told the reason and a remote caller is told `not-permitted`. A search the caller may run that matches nothing still says so.
- `athenaeum access migrate` with nothing to migrate now says that a pin or allow-list passed only as `athenaeum serve` flags cannot be seen, and points at the new hand-written policy for one owner with one remote identity in `docs/guides/access-migration.md`. `docs/guides/upgrading.md` no longer says the source-ranking change needs more than one principal: any `access:` block switches it on.
- Copies of a structured page that differ only in the engine's own bookkeeping (`last_audited`, `audit_version`, `schema_version`, `audit_findings`) are classified `unambiguous`; a shared registered source-handle key is stated in the rationale; and a proposal archives the open proposals it covers, so one group has one open item (athenaeum#4153).
- The person registry takes its pages from the scan that builds the entity index instead of reading every page a second time, and `reference` page names are embedded ahead even where the schema does not declare that type (athenaeum#4190).
- A run logs how long each finalize step took, and the slow first builds of the contact-attribution context, contact index and related-page index (athenaeum#4190).
- A run with no field correction pending no longer reads every page for the correction phase (athenaeum#4190).
- The default embedding model is loaded once per process and held to two threads, instead of being loaded again for every batch of names, and a batch is padded to its longest text instead of 256 tokens, which makes embedding page names many times faster; vectors differ only in float rounding (athenaeum#4190).
- A note about a page that has no `uid:` was consumed without reaching it: a name match on such a page was skipped, and an update that could not find its page was only logged. The note is now merged into the page; with two pages of one name, or a page that cannot be found or read, it is escalated in full or its raw file is kept. Generated `auto-memory` pages take no notes from a name match. A batch result whose held record is damaged keeps the raw file. A page with an unusable `uid:` or `aliases:` stays in the index, warned about once and counted in the run summary (`pages_with_unusable_identity`), a plain-text `aliases:` is one alias, and a person registry folder that does not exist is a warning (athenaeum#4282).
- A page matched by name in a long note got only the note's first 2,000 characters, so a fact further down reached no page. Its merge now gets the whole note up to 6,000 characters, and beyond that its first 2,000 characters, the passages naming the page (a section under a heading that names it, and a person's first name after the full name), and then what is nearest to them, cut only between words; when passages naming a page still do not fit, one question for the note carries them. Requests for notes of up to 2,000 characters are unchanged (athenaeum#4292).
- More of a note no longer disappears with its raw file. A classifier answer that cannot be read, also on the retry, keeps the file, with the existing limit on repeated attempts. A create that answers only planning text, an item with no name, a refused misrouted update and a dropped person claim raise a question that carries the text. Questions carry up to 20,000 characters of a note instead of 2,000 and say where they cut it (athenaeum#4292).
- A fact about a known person past the first 4,000 characters of a note reached nothing, with no question. When a long note names a hinted person there, one more classify call per note now reads those passages, up to 8,000 characters shared among the people; what does not fit goes into the note's one question. Such a note may write a claim for each of up to 12 people instead of 5. Requests for notes of up to 4,000 characters are unchanged (athenaeum#4303).
- With batch mode on, a note carrying only source handles, a bounce verdict or a do-not-email statement was sent to the model as free text. Both transports now run the same Tier 0 steps, with no model call (athenaeum#4298).
- A person named after the twelfth in a note was merged by name match, without the check the first twelve get. Nothing is written to their pages now; the passages naming them go into the note's question (athenaeum#4307).
- `read_entity` on a class whose records are wiki pages no longer parses every page to find the one it was asked for: the page found by uid is the record. Such a read looks at every page's file time through the persisted index, not the file-name shortcut, so a second page with the uid is still seen, with its `do_not_email` mark.
- `athenaeum run --raw-root <knowledge-root>/raw/<folder>` no longer exits 1 with a `TypeError`
  (broken since 0.36.0, athenaeum#3919). A folder inside `raw/` now limits entity intake, shape
  rules, the intake audit, corrections, the retention check and the drain counts to
  the files under it (auto-memory, `raw/_stores` and rule proposals still cover all of
  `raw/`): the intake stays `<knowledge-root>/raw`, so a file keeps the ref,
  compiled-exempt manifest key and stuck-ledger key of a run over all of it. Before 0.36.0 the
  folder itself was read as the intake, so those keys were relative to the folder, and
  `raw/<source>` read only the subfolders of that source. Raw screening still covers all of
  `raw/`. `librarian.run` and `drain.run_drain` take `raw_folder` for a caller that passes the
  store. A sub-folder run leaves `wiki/_deferred_work.md` as it found it, and `run`
  and `drain` refuse a `--raw-root` inside `raw/` that is not an existing folder,
  before anything is compiled or retired.
- The MCP server starts when `_schema/types.md` is not UTF-8, names the file in a warning, and `entity_schema` reports the problem instead of failing. A typed `recall` or `--type` query keeps its results and says the type was not checked, and `enumerate` names the file in its error (athenaeum#4047).
- A field-group entry that is not a field name is named in a warning (athenaeum#4049).
- A file held because the name cache could not be written is retried at most twice, and a release no longer removes failures of other kinds (athenaeum#4190).
- Existing page names are embedded once, not again for every new name
  (athenaeum#4190). The create-name check on the synchronous transport embedded
  every page name of the candidate's type for each new name. Vectors are now
  reused for the run and kept across runs in `name-embeddings.sqlite` in the
  cache dir (names as hashes; rebuilt when missing or damaged, and not reused
  across a chromadb version change). Where numpy is installed, the comparison
  with every page is one computation instead of a Python loop. Embedding page
  names now stops at the entity phase's or the run's deadline, and at the
  per-file time limit once names have been stored, with a progress line at least
  once a minute: the file is deferred with nothing written and never treated as
  having no duplicate. A run cut with names stored logs `names stored: N of M`
  and exits `75`. When the file cannot be written, the per-file limit does not
  cut the fill, and a file cut by a deadline counts toward the stuck-file
  threshold. Match results and model requests are unchanged.
- The time spent embedding page names is no longer counted against a raw
  file's own time limit, so a file that was waiting on that work is not recorded
  as over its limit or quarantined for it (athenaeum#4190). Names are now
  embedded before the run's first classify call, so a fill cut by a deadline does
  not pay for classifying the same file again. A file held as stuck whose last
  failure was an unusable name cache is tried again once the cache takes writes.
- Approving a queued name-collision merge no longer drops the other pages' field values (athenaeum#4152). The proposal's draft is now the union of the group's frontmatter, canonical page first, with per-value sources where pages record them. Conflicting fields, and fields the draft cannot carry (a page with different `access`/`audience`/`embedded`), are named in the rationale. Every fold is now checked where it is applied, whoever queued it: a draft that would drop a field value is refused (`fold_drops_values`) and the proposal stays open, unless a person answers the new verdict `approve-drop-values`. An unedited scan draft is rewritten in place on the next scan; an edited one is left alone. Owner addresses are not unioned onto other people's pages. The qualified-name scan builds its draft with the same union, so folding the qualified page keeps its fields (tags among them).
- `athenaeum schedule install` on the cron backend now stops, writing nothing,
  when `crontab -l` fails for any reason other than "no crontab for user"; it
  used to replace the whole crontab with its one line (athenaeum#4163).
- `athenaeum repair --stacked-frontmatter` now merges a fold's stacked block when it holds more than names and the block below has no `uid`, `type` or `name`, keeps a single-value `aliases:` instead of dropping it, and reports every page it leaves alone with the reason. A block is merged only when it holds names and either nothing else or a key the block below also has, shared keys hold equal values or lists, and no value or repeated key would change in the rewrite. A page merged with a block still under its own is reported as partly merged; read the dry-run list before `--apply` (athenaeum#4198).
- `athenaeum schedule remove` on the cron backend now exits non-zero and changes nothing when the crontab cannot be read, instead of reporting that no schedule was installed; `athenaeum doctor` reports both schedule checks as unknown. A crontab write that fails is no longer reported as a removal (athenaeum#4200).
- A trigger evaluation that raises now writes its cause to stderr and exits 1,
  in both `ingest --evaluate-only` (which printed it only on stdout) and
  `ingest --if-triggered` (athenaeum#4161).
- An `ESCALATE:` reply to a section-level merge could replace a whole page with
  whatever the model put after a `---` line. That reply now never writes to the
  page; the returned text is kept in the queued question. As a last guard, any
  merge that would cut a page's text (footnote definitions not counted) from 200
  characters or more to under half is left unwritten and queued, with the raw
  note and the refused text.
- An answer's page edit that would cut the page to under half its text is now
  added to the page as a note instead.
- Two lists of the same items in different orders no longer raise a
  contradiction question when the order carries no conflict (athenaeum#4158).
  The comparator reads both lists from the pages, at the place the model
  quoted, and asks the model whether either page means the order, whether both
  order the same thing, and whether they disagree about anything else. The
  question is dropped only on an explicit answer that shows no conflict; for a
  numbered list that means the two orders are of different things. Numbered
  lists under identical text, and numbers that do not count from 1, are queued
  without asking. Flat bulleted lists are no longer dropped on their shape
  alone, so two pages ordering the steps of one procedure differently now raise
  the question. A dropped pair is compared again once either page changes. A
  conflict the model does not show is asked about at most twice for the same
  pages: one that either try stated claims for is then queued, and one neither did
  is left stale and not asked again until a page changes. A failed second call
  records nothing, automatic supersession never acts on a dropped or unlocated
  conflict, and
  `recompare --apply` records the drop instead of a contradiction.
- The wiki-page dedup pass stops between pairs once a spend ceiling is reached
  (athenaeum#4228). It reports `reason=spend-ceiling`, logs
  `librarian-run-degraded reason=spend-ceiling phase=wiki-dedup`, and leaves the
  remaining pairs for a later run.
- An engine-made `distinct` verdict is compared again once a page body changes
  (athenaeum#4226). The wiki dedup pass takes at most 50 such pairs, and 10
  second tries of conflicts the model did not show, when it reaches them: a
  quarter of each, and of the pass's call and time limits, goes to them before
  other pairs, the rest after. Pairs whose bodies are known or dated to have
  changed go first. A comparison that gives no verdict is recorded in the cache
  (`failed-comparisons.json`), and such pairs go behind the rest, at most 5 to a
  pass plus the room the other queues leave unused. Five provider failures in a
  row end the pass with `reason=provider-errors`. The run summary reports the backlog as `pairs_waiting` and pairs
  set aside for want of stated claims as `pairs_set_aside`. A row written by an
  earlier version cannot always show that a body is unchanged, so on an existing
  ledger the backlog can be large: at 50 a pass, 5,000 waiting pairs take 100
  passes.
- A pair the provider keeps refusing no longer stops the wiki dedup pass: failures
  of undecided pairs are remembered and taken last. A pair whose paid answer
  cannot be read three times on the same bodies is left alone until a body
  changes, and counted as `pairs_given_up`. A fifth of the changed pairs taken in
  a pass are ones that cannot tell whether a body changed, and each page is read
  once a pass (athenaeum#4226). A folded page's stub is no longer
  compared.
- The wiki dedup pass and `recompare --apply` read the verdict ledger once and
  then only what was added to it, not once for every pair.
- The comparator no longer drops a real contradiction because the model quoted
  several list lines as one passage without their list markers. The lines must
  still follow one another on the page (athenaeum#4158).
- A merge `ESCALATE:` is queued as `principled` only when the model quotes a
  passage of the page and one of the new observation and both are found there
  (athenaeum#4227). Any other is queued as `principled_unverified` and counted
  as `unverified_escalations` in the run summary; no call is retried. The merged
  body after an escalation now starts only at a line that is just `---`. A quote
  is a whole line or bullet, or at least 10 characters of whole words. An
  `ESCALATE:` line further down a reply is now found, and text ahead of it is
  queued instead of written. Where only the start of a raw file was compared,
  the queued block now carries the whole file. The merge
  prompts no longer ask for a merged body after an escalation. An escalation is now
  recognised however it is dressed, a line the note or the page already holds is not one,
  no reply that escalates writes to the page,
  and the raw text in a queued block is cut at 20,000 characters. An edit list with a stray item no longer crashes the merge,
  and quote lines in edits raise the question even with no new claim.
- A triggered ingest with a backlog no longer spends its whole limit on wiki scans and exits `3` having compiled nothing. The entity tier's window was counted from the start of the run while the scans ran ahead of it, so on a large store it had closed before the first file was claimed, with a third of the limit unspent; signal mining then ran well past the deadline because its loop never checked it. The `librarian-run-degraded` line now lists the seconds each phase took (`phase_secs=`) (athenaeum#4159).
- After an upgrade, `athenaeum registry` empties the old shared body-address index, and a run that compiles builds the new per-root file, and a page with unusable front matter is skipped instead of failing the build, so a server does not rebuild it on every lookup (athenaeum#4046).
- Erasing, retiring, renaming or moving a person page (`retire`, the decay sweep, `repair --tombstone-pairs`, `storage migrate-pii --rename-name-email`, `entity rename --reslug`, `storage move-type`) takes its old entry out of the body-address index in the same run, instead of at the next `athenaeum registry` (athenaeum#4241).
- `athenaeum audit` uses a model set only in `config.env` (athenaeum#4046). It picked the model before it loaded that file, so `ATHENAEUM_CLASSIFY_MODEL` there was ignored. `--model` still wins.
- `athenaeum entity --path X rename` now renames in X (athenaeum#4046). The `rename` command's own `--path` default replaced the one given before it, so the default knowledge root was changed instead.
- The viewer now reports itself as stale when it was started on an older version than the one installed (athenaeum#4046). The check compared the version of a freshly started helper process, which is always the installed one; `push-metrics liveness` takes a new `--running-version` for this.
- `athenaeum codex-context` no longer replaces a good snapshot with an empty one when the index is missing or locked (athenaeum#4046). It now keeps the snapshot, prints the reason and exits 1.
- A body-address lookup in one knowledge root no longer finds nothing because another root sharing the cache directory built its index last (athenaeum#4046). The index is now one file per root. After the upgrade a lookup rebuilds it; the old shared file is left in place.
- A page whose `valid_from` or `valid_until` is written as an unquoted YAML date
  no longer stops a verdict being recorded with `TypeError`. This stopped wiki
  dedupe, `recompare --apply` and applying a coordinate answer.
- The push guard no longer refuses a push because an unpushed commit only deletes a held path; a deletion sends no content to the remote, so a retired raw file that is back on disk unscreened no longer blocks every later push. A commit that adds or changes a held path is still refused, even when a later commit deletes it (athenaeum#4134).
- A failed refresh of the vector index is no longer treated as fresh, and no longer drops the page that changed. The session-start hook judged freshness by the index files' modification times, which a failed build also advances, so the edit stayed out of semantic recall until another page changed. Freshness now rests on a time only a successful build records (an index built before this release is rebuilt once), and the build notes which pages it is rewriting before it touches them, so a failed or killed build redoes exactly those.
- A vector refresh or query failure is now visible: `athenaeum doctor` has a `vector_health` check, `athenaeum status` reports it ahead of later hook events, and the per-prompt hook says once per session that results are keyword matches only. Recall still never blocks a prompt.
- `athenaeum ingest-answers` builds the entity index and the attribution
  context once per pass instead of once per field correction, and only when a
  correction's target needs them; they are rebuilt only after the same pass
  changes a page's identity or body, answers a fold question, or writes back
  into the wiki. A held correction no longer costs a read of the whole wiki of
  its own. Fold questions share one page listing, taken again only for a page it
  does not hold. The summary ends with a `Timing:` line, and without `--quiet` a
  progress line is printed to stderr at least once a minute (athenaeum#4184).
- `athenaeum ingest` no longer counts a raw file that no phase will compile
  as waiting. The summary counts it under `set_aside` by reason
  (`no-source-directory`, `nested-too-deep`, `compiled-exempt`,
  `unsupported-format`, `unclaimed`, `stuck`, `never-ingest`,
  `not-auto-memory`, `not-store-intake`, `policy-excluded`) and the log names it
  once; `athenaeum status` and `athenaeum doctor` show the counts. A
  `policy-excluded` file (left out by ephemeral scopes, never-ingest classes or
  the relevance policy) is counted again when one of those changes. A held
  file also leaves the backlog triggers. Auto-memory and store intake are
  recorded as handled once their phase has run, and what is still waiting is
  counted by owner under `waiting`. A waiting `*.jsonl` record now counts, so
  it cannot leave a run reading as a no-op (athenaeum#4159).
- A relevance policy that is not UTF-8 is reported as an invalid policy that names the file, instead of a `UnicodeDecodeError` traceback; the run summary's policy token is `invalid`. The same applies when the schema type or tag list it is checked against is not UTF-8 (athenaeum#4045).
- An owner note that screening refuses is reported and left as it is, and the notes after it are still bridged to the owner page. It used to stop that run and every later one at the same note (athenaeum#4045).
- `athenaeum schedule install` on macOS now XML-escapes the paths and environment values it writes, so a path containing `&`, `<` or `>` no longer produces a schedule file macOS cannot load (athenaeum#4045).
- A blank line now ends a sentence when footnote markers are attached and counted, so two paragraphs without closing punctuation no longer share one marker. Pages already marked are not re-marked (athenaeum#4047).
- With `librarian.reversible_verdict_auto_apply_enabled` on, a duplicate pair whose canonical page has a filename that is not a valid slug is queued for a person instead of being applied, which created a third page beside the two originals. This covers both automatic paths, the name-collision one and the comparator duplicate fold (athenaeum#4047).
- A raw for a different record no longer overwrites a page's field group because one field matched. A group under `librarian.field_groups` can now declare the field or fields that identify its record (`{fields: [...], identity: [...]}`); only agreement on all of them updates the record, and anything unconfirmed is reported as a misfit with the raw left on disk. Values are compared exactly, apart from surrounding space and the Unicode form of text. A group without `identity` behaves as before and is named in a warning, so add `identity` to get the protection (athenaeum#4049).
- Page recompile no longer asks a model about the same unchanged page run
  after run when the answer is unusable: after two such answers the page is
  skipped until its content or the planner changes. A provider outage does
  not count; when only the verify call got no answer, the recorded plan is
  reused and verify is retried with a growing wait (athenaeum#4159).
- `storage.facade_for` no longer raises `TypeError` for a configuration whose mapping keys mix types (YAML reads keys such as `yes` or `1` as non-strings); its retained-store fingerprint now keeps such keys apart from their string spellings (athenaeum#3919).
- A field correction addressed to a folded page is applied to the surviving page of the same
  type instead of the dead one. One addressed to a superseded or retired page, or whose fold
  names no single live page, is held (athenaeum#4196).
- The comparator no longer queues a contradiction question for a conflict that is not shown: the model is asked to state both claims and why both cannot be true and to quote each page, and the `wiki-dedup` run summary counts the pairs dropped as `conflicts_dropped`. The prompt was measured against a live model with the change to reordered lists (athenaeum#4158).
- An answered comparator question (`principled` or `ambiguous`) is now applied instead of being held as `no source ref resolved`: "no conflict" records a ruling that holds while both pages are unchanged, "A supersedes B" retires a side through the supersession path, and "A" or "B" writes `refines:`. An answer is applied only when it is one line, the quoted passages are still on their pages and neither page is pii-flagged; each applied ruling is listed in the run output. Answered coordinate blocks are archived, blocks already held are applied on the next `ingest-answers` run (or the run says why not), and a question with a source no applier knows is refused when raised (athenaeum#4158).
- An answer to a comparator direction question applies only to what was asked about. The question records each page's meaningful frontmatter and body, with spacing normalised; timestamps, bookkeeping and added aliases do not count, and a link a fold has renamed reads as the same link. If either page says something else when the answer is applied, nothing is written: the answer is kept as superseded, the question is open again, and no answer given before that (including an answer file still on disk) is applied to it. A direction question queued before this change records no page state. One still open is given it on the next pass, so its answer is about the pages as they read from that pass on, including any change made since it was queued. One already answered is applied only if the verdict ledger shows both pages unchanged since it was asked, and is otherwise asked again. An answer from an answerer of kind `agent` is recorded as the agent's, never as a human ruling: in the verdict ledger (`decided_by: agent:<id>`, also for coordinate answers), the pending-question block and its answer note, the resolved-contradiction cache (`resolved_by: agent`, so it is never auto-applied to a later conflict) and a ratified field correction's source (`agent-observed:`). The block's record of the agent is bound to the answer text, so an answer someone rewrites is theirs. An answerer of kind `unknown` is cached as `unknown`, not `human` (athenaeum#4194). An answer may hold a divider, a heading or a line that looks like the engine's own; all of it is kept, and its author with it. A page with a number or a yes/no beside its text keys no longer stops the pass. Setting a page's `status` (other than the contradiction flag) asks the question again, and keys only the engine writes do not. An answer of unknown kind is ledgered as unknown, a corrected answer rewrites the note written when it was held, and a refused old answer is reported once.
- An answer that was held, for example an approved fold whose page is missing, no longer disappears from the queue: `athenaeum decisions list` and the `list_pending_decisions` MCP tool show it with `state: held`, its reason and what to do next, and `queue_digest` counts it in `held_total`. It leaves the list once the answer is applied or rejected, or the hold is changed to `waived`. It is not offered or counted as pending work, held items are listed after every answerable one, the MCP page reports `pending` and `held` counts, the reason shown is the current one, and a fold held on dropped values is listed once, as its merge proposal, with `state: held` and the reason; it is counted as held and can still be rejected (athenaeum#4195).
- `ingest-answers` no longer drops its shared entity index after a fold answer that wrote no page (held, refused or rejected without a change), and a rebuild within a pass reads again only the pages whose file changed, both for the index and for the attribution context built from it (athenaeum#4197).
- An `ingest-answers` pass with nothing to write is much quicker and no longer reports a malformed block twice (athenaeum#4164). The fold and comparator questions of a pass share one wiki listing, the held corrections addressed to folded or superseded pages share one pointer lookup table, and which question classes are enforced is read once. A malformed block is reported in one line. The command's log lines carry timestamps, its help says it holds the run lock and how long to expect, and a test builds 1,000 blocks with 250 held answers and bounds the pass, and its growth with a tenfold raw tree.
- An answered question whose note is gone, and that names no page, is no longer held for ever: the text the question stored is re-submitted as intake with the answer, once and saying who answered, or the question is closed with the reason when there is nothing to apply. A ratified correction whose page is gone is closed the same way. Nothing is called gone until the same absence has been seen on two passes at least 24 hours apart while every place it could be still holds at least 90% of the files it did; until then the answer is held and says since when. Anything that cannot be read, or a correction that names a person rather than a page id, stays held. Closed answers are archived, listed in the digest (`not_applied`) for seven days and announced once by the notifier (athenaeum#4242).
- `athenaeum ingest` applies answered questions under the lock it holds, before it compiles, so an answer no longer waits for `ingest-answers` to get the lock. With `--if-triggered`, an answer no completed pass has seen is a trigger of its own (`answers`); held answers that have not changed do not fire, and are tried again once a day when a tick runs for another reason. The pass gets half of the run's time limit and the next one goes on where it stopped; an answer given while it runs is applied by the next; a failed pass is tried again after a wait that grows, and the run summary gains `answers` (applied, held and why, closed) (athenaeum#4242).
- An agent's or unknown answerer's answer to a question no longer goes over a person's answer that is waiting and can still apply: it is refused with `person_answer_waiting`, naming the person's file, on both the immediate and the deferred route. A person's file that is stale, older than the question, or refused when applied protects nothing. Merges and audits are unchanged (athenaeum#4259). Only the person's newest answer protects the question, and another's file supersedes it only when it was applied: one refused for a reason of its own leaves the person's to be applied. Where only the date a question was raised is known a day of slack is allowed, and a person's file that records no time is dated by its name.
- A fold question whose page is gone, by the same two-pass rule, is closed with that reason; one folded into the other is closed at once. A comparator answer in words is applied only as the bare verdict, or the verdict followed by `because` and one plain sentence; `A supersedes B` is taken bare only. Any other answer puts the question back to open once, quoting it and showing the accepted words, and is held if it comes back the same way (athenaeum#4242). A question asked again shows the refused answer and the reason in `decisions list`, `decisions next` and the MCP listings, and the direction question says what it expects. A misconfigured erasure key source holds only the answer that needs a sensitive record looked up, and an empty record or one with no front matter keeps it held.
- A pass over many answers no longer parses the whole pending-questions file once per answer, or rebuilds the decision queue after each applied one (athenaeum#4242).
- A contradiction answer no longer writes to a page of the wiki holding the question that has been folded or superseded (athenaeum#4196). An edit or note follows a fold to the surviving page. A verdict that would delete or retire a side of a folded page, and any answer whose page is superseded or retired, is held with the reason.
- A recommendation on an audit no longer counts as a decision: no resolution claim and no answered-decision budget record are written for it, so a person's later ruling is the one recorded. A claim from an agent or unknown answerer no longer says `human` (athenaeum#4044).
- A merge decided by an answerer of unknown kind is recorded as `unknown:unattributed`, not as `human:unattributed`. A decision given on the command line without naming an answerer is still recorded as a person's (athenaeum#4044).
- A ratified field correction or fold answered by an answerer of unknown kind is no longer sourced or described as the operator's (athenaeum#4044). Its source is `user:pending-question:<id>:answerer-unknown`: the value keeps a person's protection and every text says the answerer is unknown.
- Held answers are no longer easy to miss: the queue digest headline and `athenaeum decisions next` say that they need a correction. The reply to a question answer says it was recorded rather than applied, and the "already answered" refusal names the file to edit (athenaeum#4044).
- A link changed to a shared name is checked against one table of the wiki per pass rather than by reading the wiki for each answer, and a page that cannot be read holds the answer when its file name or recorded name could be the linked one, or its name cannot be read at all, and the reason names the file (athenaeum#4044).
- A correction to an answer held by an earlier version is written to intake when no earlier note is left to update (athenaeum#4044).
- The librarian's wiki-page dedup pass now has its own time limit, `librarian.wiki_dedup_runtime_share` (default `0.25` of `max_runtime`, counted from the start of that pass), so a large dedup backlog can no longer use the whole run and leave the entity and auto-memory phases skipped every night; the run summary reports `reason=phase-limit` for wiki-dedup when this limit stopped it, and `reason=deadline` only when the run deadline did (athenaeum#4135).
- The access decision log keeps recording when its head record is two or more rows behind, instead of refusing every append for good. Allow and deny are unchanged: a caller over HTTP is still refused until the log is re-sealed (athenaeum#4160).
- `athenaeum decisions list`, the `list_pending_decisions` and `queue_digest` MCP tools and everything else that builds the decision queue list the wiki directory once per resolver instead of twice per pending question, so their cost no longer grows with pending questions times wiki size (athenaeum#4162).
- The decision queue no longer asks about pages that have already been folded. `coordinate` items and comparator-raised fold and contradiction questions with no live pair are never listed, and `athenaeum decisions revalidate --apply` and the nightly run archive them with a reason naming the fold, trimming only the settled pairs from a batch that still has a live one. No merge proposal is written, screened or sampled for audit when a source is a tombstone, answering a fold question about tombstones writes nothing, and `athenaeum retire --mode tombstone` now withdraws the comparator questions that name the pages it retires (athenaeum#4154).
- Docs: the `serve --profile remote` help and the remote guide no longer suggest that `raise_decision` and `set_capture_rule` work for every signed-in caller. Under an `access:` policy both write into the wiki and need `compile`, so the single-owner recipe refuses them. No right changed.
- Docs: the access-migration guide tells a knowledge directory kept in git to ignore `principals.yaml` before creating it, because the librarian's snapshot would commit it, and says that the registry's issuer must match the token's exactly, trailing slash included.
- Eval harness: the live-API merge eval calls `tier3_merge` with a store again: it still passed the removed `wiki_root=` keyword (athenaeum#3919), so its per-type guidance cases failed with a `TypeError`. Normal CI now runs that eval's call against a fake client and checks the keywords every `-m eval` module passes to athenaeum callables, so a removed parameter no longer waits for a paid dispatch to show up. Tests only.
- Eval harness: the eval tests that passed a directory path where a store is expected now pass an opened store, and a check in the default test run fails if one under `tests/evals` does that again (athenaeum#4201).
- Eval harness: when a "changes nothing" test fails, the run prints which call stack and thread opened an access ledger during it, and the two test modules that start a lease renewal thread fail if one is left running.
- Eval harness: the check that the eval harness and the shipped per-prompt hook inject the same text no longer reports a failed model download as an unexplained difference. Each of its two arms downloaded the embedding model for itself, and a failed vector index build exits 0, so one arm could answer from FTS5 alone. Both arms now share one downloaded model copy, a build that leaves no vector index fails with the rebuild log, and a mismatch prints each arm's index state. Product recall is unchanged.
- Eval harness: `scripts/replay_push_merge.py` now takes `delivered` and `seen` as page uids, filenames or filenames with a subdirectory in its input rows, and counts and lists an id that names no page (athenaeum#4048).

### Security

- A remote caller who holds `write` and not `compile` can no longer raise a note's standing: the `sources` it declares to `remember` are recorded as a declaration and the note ranks as any remote note, source keys in the note's own frontmatter are dropped, and `explicit_request` is ignored. A caller who holds `compile`, a local caller and an install with no policy are unchanged.
- Over HTTP under an `access:` policy, every tool answers a caller who may not use it with exactly `athenaeum: not-permitted`: no location name, no path, and no difference between a caller the registry does not list and one with no grant. `read_entity` gives a remote caller paths relative to the store instead of absolute server paths.
- Over HTTP a failure nobody wrote a message for now answers every tool with one general text, and the detail, which can name a path on the server's disk, is only logged. Refusals and the tools' own messages are unchanged, and a local caller keeps the detail. A remote caller is also shown no path of the server in an ordinary answer: paths under the knowledge root are shown relative to it (`remember` replies `Saved to raw/...`), except inside what `recall`, `read_entity` and `enumerate_entities` return from the store itself; for those, a page on a surface outside the knowledge root, on an install without an `access:` policy, can still be named by its full path. A record index cache that cannot be read for a moment is no longer replaced by one without digests (athenaeum#4229).
- `list_pending_merges`, `list_pending_decisions` and `list_pending_questions` showed a remote caller absolute paths of the server when a queue held them. Under an `access:` policy the path fields of an item, and `(<path>)` in that item's text, are now shown relative to the knowledge root, or as the file name for a path outside it. Other text of an item is not rewritten (athenaeum#3919).
- Removing an identity from `principals.yaml`, or revoking it, takes effect on a running server within five seconds, with no restart. An identity link may carry `revoked_at`, which was accepted and ignored. A registry file that is deleted or stops parsing resolves nobody, with a warning.
- Identifier look-ups follow the contact-details right. A served caller without `read` on the location holding contact records gets an answer from the wiki alone for an exact address or handle, and `read_entity` says only `contact_details_withheld`. No record is looked up for such a caller. The nightly run copies a record's `do_not_email` mark onto the entity's page, without reason or source, and a mark is reported from the page. The owner's command line, hooks, nightly runs and the librarian are unchanged.
- A read during which the access decision log stops taking rows is now refused. It could answer with no results, or with fewer, because whatever was refused part way through was skipped. A list of entity classes built that way is no longer kept for the life of the server (athenaeum#4229).
- A question acts only on files of its own store: the Markdown pages and notes of the wikis, raw roots, declared surfaces and intake roots. What intake reads is what a question may act on: wiki discovery's rule under a wiki or surface (no `_` or `.` name), and under `raw/` every folder raw discovery does not skip. Names starting with `.`, answer records, sensitive locations and the store's settings are never among them. An answered question that names another file is held with that file in its reason, a merge that names one is refused (`source_outside_store`), and the re-resolve pass leaves such a question open and says why in it. Each file is compared again before it is written, and one that moved keeps the question open.
- A merge source that is not one of the store's own files is not opened, and its `problem` says so.
- Text from a note or a model reply could be read as part of the decision
  queue's own structure. It is now escaped as it is written, and text quoted in
  a question can no longer be read as the question's own fields.
- An `explicit_request` that overrides a `never` capture rule was not audited when the sender could write but not read the policy file. It is now audited (athenaeum#3919).
- `serve --audit-log` lines carry the call's request id, the one its access decision log rows carry, and a call the access policy refuses is recorded as `refused`. A refusal made before the tool ran left no line, and one made inside it was recorded as `error`.
- The remote audit log now records the page a `read_entity` returned in `page_uids`; a successful read wrote an empty list. A read that was refused, failed or found nothing names the uid asked for in `requested_uid`.
- An unwritable `--audit-log` file answers a permitted caller with a general error, and the detail, which names a path on this disk, is only logged. A record index cache that is missing or in another format is written with uids only when the erasure key cannot be loaded, so a failing key command is not run on every read.
- A call refused before its tool runs is answered `not-permitted`, with its decision-log row, when the `--audit-log` file cannot be written; it was answered as an internal error with no row. A damaged record index cache is rewritten with uids only when the erasure key cannot be loaded, so a failing key command is not run again on every read.
- With more than one principal in the `access:` policy, files that local programs drop under `raw/` were all held, and one of them ended the run. `access: drops:` now says whose they are, and a held file is left alone, counted and reported instead. A file behind a link is never labelled, so a linked folder under `raw/`, or a linked or outside extra intake root, that `access: drops:` does not give to the owner is not compiled and nothing in it is removed. An extra intake root is judged by its own name, not by `auto-memory` (athenaeum#3293, athenaeum#4305).

## [0.36.0] - 2026-12-19

**Summary.** 0.36.0 has two themes. Storage is finished: every write of
store content goes through an open store, each piece of information has one
place, and the privacy seam (pointers, vault records and the read screen) now
lives in the storage package (athenaeum#3221, athenaeum#3646, athenaeum#3523,
athenaeum#3526). Access control has one decider: the new `athenaeum.access`
module decides every read, write and act, and the mechanisms it replaces (the
audience read filter, writer-identity enforcement and asserter-grant ranking)
are removed (athenaeum#3282, athenaeum#3305). It is a MINOR release because it
adds commands (`athenaeum access migrate`, `athenaeum access break-glass`,
`athenaeum access log`, `athenaeum keys`, `athenaeum writers`,
`athenaeum resolve-handles`), a package
(`athenaeum.access`) and an `ldap` extra, and removes settings and flags.
`athenaeum.__all__` does not change. `cryptography` is now a core dependency,
because every installation makes its own Ed25519 key; the `signing` extra is
kept and adds nothing.

The store-reference rename is in progress (athenaeum#3919). Functions
converted so far take a store, and still accept a path through the
transitional `athenaeum.storage.as_store` / `resolve_store_arg` seam; a later
release removes the path form. No layering move (the settings modules split
out of `athenaeum.config`) is in this release.

For most users:

- Upgrade step you cannot skip: if `athenaeum.yaml` sets `serve.audience`,
  `librarian.writer_identity_enforced` or
  `librarian.authority_grant_implications`, or the environment sets
  `ATHENAEUM_AUDIENCE` or `ATHENAEUM_WRITER_IDENTITY_ENFORCED`, then `serve`,
  `run`, `ingest-answers`, `recall`, `resolve-handles` and `enumerate` refuse
  to run until you migrate and delete them (step 2). A deployment that can
  admit more than one principal (HTTP with an auth issuer included) also
  needs an `access:` policy and an `access.contact_details` choice, or
  `serve` refuses to start (step 3).
- Breaking changes: the entries marked **BREAKING:** under `### Changed`, and
  the removals under `### Removed`. In short: the `--audience` flag and the
  three settings above are gone and a page's `access:` / `audience:`
  frontmatter no longer withholds it; a `storage.routes` rule names one
  destination and two settings that place the same information in different
  locations are refused at load (step 4); an erasure-class write with no
  off-corpus location is refused (step 5); `--wiki-root`, `--raw-root` and
  `KNOWLEDGE_RAW_PATH` must sit inside the knowledge root (step 6); a Python
  caller that writes store content through a directory view without an open
  store gets `UnboundStoreWrite`, and a store's first write creates a minimal
  `athenaeum.yaml` at its root (step 7); the decision-queue acts
  (`resolve_question`, `resolve_merge`, `review_audit_item`) are no longer
  served over HTTP; and on a multi-principal install a remote claim of `user`
  or `witnessed` ranks as `claude`. Several internal modules are removed
  (`athenaeum.raise_supersede`, `athenaeum.asserter_authority`,
  `athenaeum.writer_registry`, `athenaeum.identity_provider`); none was in
  `athenaeum.__all__`.
- Behaviour changes: two different asserters are now equal authority, so a
  contradiction between them is queued unless a third claim corroborates it;
  when two claims have the same source rank the newer observation wins; an
  HTTP MCP server lists per caller only the tools that caller may use; and
  the removed-key notice for `librarian.scope_aware_recall_enabled` expires,
  so a config that still sets it loads silently (step 8). Vector search works
  again on a fresh `pip install "athenaeum[vector]"` (athenaeum#4012).
- Security: this release is security-relevant. Reads, writes and acts are
  decided in one place and logged to a content-free, hash-chained decision
  log; store conditions (allowed hosts, client type) are enforced over HTTP;
  separately held stores sign what they write and verify what arrives; a
  write to store content with no open store is refused instead of being
  written unscreened; and `athenaeum access migrate` refuses a migration that
  would widen a read. See `### Security`.

It also ships one measurement report and two eval-harness changes; neither
changes behaviour.

**Upgrading from 0.35.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If you set any of the three removed settings or two environment variables
   above, run `athenaeum access migrate` to see the policy it would write,
   then `athenaeum access migrate --apply`, and delete the old settings. See
   [Moving to an access policy](docs/guides/access-migration.md). Scripts that
   pass `--audience` must drop it.
3. A shared deployment (HTTP with an auth issuer, a pinned audience other
   than `owner`, or a policy that grants a right beyond the owner) adds
   `contact_details: readable` or `contact_details: {protect: <location>}` to
   its `access:` block. A configured class that `inherits: pii` and relied on
   the built-in read policy must set `read_policy.access` itself.
4. If a `storage.routes` rule lists several destinations in `to`, keep the
   first (`to: [<first>]`, the one reads already used). If `doctor` or the
   load reports a `PlacementConflictError`, keep one of the two settings it
   names.
5. If you write erasure-class content, configure an off-corpus location for
   it; such a write is refused, not kept with a warning.
6. Point `--wiki-root` and `--raw-root` inside the knowledge root (`raw/` or a
   folder in it for `--raw-root`), or drop them. Move or unset an MCP
   configuration's `KNOWLEDGE_RAW_PATH` that points outside
   `<knowledge-root>/raw`; intake kept elsewhere is linked under `raw/` and
   listed in `storage.intake_roots`.
7. Python code that writes into a knowledge root opens its store first
   (`athenaeum.storage.facade_for`, or a scoped open around the work), as the
   commands, hooks, MCP tools and librarian phases do, instead of writing
   through `storage.dir_view` or `storage.write_file` unbound.
8. Delete `librarian.scope_aware_recall_enabled` from `athenaeum.yaml` if it
   is still there; nothing warns about it any more.

### Removed

- A configuration that still sets `librarian.scope_aware_recall_enabled` no longer gets a removed-key notice from `athenaeum doctor`, `athenaeum run`, the config load or `--config-check`; the key is ignored, as it has been since 0.34.0, which removed it (athenaeum#3742). `ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED` still gets its removed-variable notice.
- The audience / access read filter is gone (athenaeum#3305): `serve.audience`, the `--audience` flag (on `serve`, `recall`, `resolve-handles` and `enumerate`) and `ATHENAEUM_AUDIENCE` are removed, and a page's `access:` / `audience:` frontmatter no longer withholds it from a read. Reads are decided by the `access:` policy in the config; `athenaeum serve --transport http --profile remote` refuses to start without one. Run `athenaeum access migrate` to draft the policy from your old settings, and see [Moving to an access policy](docs/guides/access-migration.md). `class_read_authorized` now takes `unrestricted` in place of the caller's audience.
- Storage: `athenaeum.sensitivity_routing` no longer has `route_sensitive_values`,
  `screen_intake_content` or `screen_raw_for_compile`, nor its own copies of the
  pointer, discard marker and vault record formats. Value routing on intake and the
  compile run's in-memory read screen are now the storage package's
  `athenaeum.storage.screen_note_for_intake` and `athenaeum.storage.screen_raw_for_read`,
  which take the same arguments and write the same bytes; every format is defined once,
  in `athenaeum.storage.markers`. `sensitivity_routing` keeps the classifier,
  `routed_classes_in`, `class_read_authorized`, `refuse_unrouted_value_classes` and
  `SensitivityRoutingError`. None of the removed names was in `athenaeum.__all__`
  (athenaeum#3523).
- `athenaeum.trust_graph` no longer has `ATTESTATION_STRENGTHS`,
  `NO_ATTESTATION`, `AttestedClaim`, `attestation_for` or
  `attestation_tiebreak`. Nothing called them once attestation stopped
  deciding equal-rank conflicts, and none of them was in `athenaeum.__all__`
  (athenaeum#3787).
- Storage: `athenaeum.dimensions.retire_dimension` and
  `retire_dimension_coordinate_across_wiki`, `athenaeum.config.retire_operator_dimension`,
  `athenaeum.raise_acceptance.accept_raise`, `reject_raise`, `answer_decision` and
  `consume_raw_file` (and `submit_raise`'s `source` argument, which no caller passed), and
  `athenaeum.verdicts.compact`, `CompactionResult` and `save_epoch_registry` are gone,
  with the private helpers only they used. Nothing in the package called them and none
  was in `athenaeum.__all__`; the writes they made were the unbound-view writes of
  group G19. `athenaeum.verdicts` no longer moves superseded entries to the history
  file; `read_history_entries` still reads one a past compaction left
  (athenaeum#3866).
- Storage: `athenaeum.raise_supersede` (the whole module, including `apply_supersede`)
  and `athenaeum.raise_retract.answer_retract` are gone, with the private helpers only
  they used (`athenaeum.raise_acceptance._write_text`). Nothing in the package called
  them and neither was in `athenaeum.__all__`; the writes they made were the last
  unbound-view row of group G19. A retract still applies through `handle_retract`, but a
  `raise_retract` decision for an edited copy now stays pending: nothing applies its
  answer. Federation supersede and the retract answer are rebuilt from
  `docs/design/federation-raise-retract.md` and git history if they are wired later
  (athenaeum#3952).
- Access: the `librarian.writer_identity_enforced` setting and the
  `ATHENAEUM_WRITER_IDENTITY_ENFORCED` environment variable are gone, and so are the
  asserter-grant ranking and the settings that fed it. A memory's own `asserter.grants`
  list never ranks one asserter above another now: the key is still accepted in
  frontmatter and ignored, `librarian.authority_grant_implications` is removed, and two
  different asserters are equal authority, so route (b) of auto-supersession ("strictly
  greater authority") no longer exists and the `route_b_greater_authority` condition is
  no longer reported. A contradiction between two different asserters is applied only
  when an independent third live claim corroborates it (route (c)) and is queued
  otherwise. This is more conservative than before: a memory can no longer win an
  automatic supersession by listing a grant it gave itself, and a memory whose own
  grants were lower no longer blocks route (c). `ingest-answers` records an answer as
  `resolved_by="human"`, the setting's old default. The internal modules
  `athenaeum.asserter_authority`, `athenaeum.writer_registry` and
  `athenaeum.identity_provider` are removed (the identity-provider functions now live in
  `athenaeum.access.providers.request` and are reached through `athenaeum.access`; the
  writer registry loader is `athenaeum.access.load_writer_registry`), as are
  `athenaeum.fingerprint.RESOLVED_BY_HUMAN_UNVERIFIED`, `athenaeum.config.resolve_writer_identity_enforced`,
  and `athenaeum.config.resolve_authority_grant_implications`. None of them was in
  `athenaeum.__all__` (athenaeum#3305).
- Access: a setting from before the access policy now refuses to run instead of being
  ignored. `athenaeum serve`, `athenaeum run`, `athenaeum ingest-answers`, `athenaeum recall`,
  `athenaeum resolve-handles` and `athenaeum enumerate` exit non-zero (the last three read
  the audience pin before, so ignoring it would have widened what they return),
  naming the setting and `docs/guides/access-migration.md`, while `serve.audience`,
  `librarian.writer_identity_enforced` or `librarian.authority_grant_implications` is set
  in `athenaeum.yaml`, or `ATHENAEUM_AUDIENCE` or `ATHENAEUM_WRITER_IDENTITY_ENFORCED` is
  set in the environment. `athenaeum doctor` and the deploy check (`--config-check`)
  report the three keys as failures. `athenaeum access migrate` still reads the audience pin
  and does not refuse. The new lint `tests/test_access_one_decider.py` fails on any
  authorization decision outside `src/athenaeum/access/` (athenaeum#3305).

### Changed

- Librarian contact writes: the bounce mark and a correspondent's address now ask the store where they go (athenaeum#3526), so a rule for `emails` on the person page type decides where the correspondent's contact record is written, whether or not the person's page exists yet, as `storage.mapping.pii` already did; `field_destination` takes an optional `page_type` for an entity that has no page yet; with no such rule, or with `storage.mapping.pii`, the files are the same as before. A rule that stores `emails` nowhere (`to: []`) still discards the address. The librarian no longer copies a correspondent address to a second destination.
- Contact record fold and repair: the contact-record fold, the duplicate-record fold, the page-removal settle and `repair --contact-records` / `repair --bounce-fold` now ask the store where the contact records are kept, instead of resolving the contacts directory themselves. An explicit `--contacts-root` still overrides it. The files written are unchanged; `fold_contact_record`, `fold_duplicate_record`, `settle_removed_uid_records` and `apply_contact_record_repair` also accept the store-issued destination in place of a path.
- **BREAKING:** a `storage.routes` rule now names one destination, and a config listing several is refused at load (operator ruling on athenaeum#3526: one piece of information has one place, and backups are the storage medium's job). A `to` with two or more names raises `StorageConfigError` naming the rule (`storage.routes[2]`) and printing the fix, `to: [<first>]`; reads already used only the first, so keeping it changes no read. A single name may now be written without a list (`to: vault`), and `to: []` still discards. The code that copied a write to every destination is gone from the storage package (value routing writes one vault record); `athenaeum.storage.apply_to_targets` and `StorageTargetError` stay exported. `athenaeum doctor` still reads an old multi-destination config for this release, fails `multi_target_divergence` naming the rule, and lists by path the copies left on the other destinations, marking any the kept one lacks (`only on '<location>'`). `athenaeum status` shows one destination per rule: each `storage_routes` row now has `destination` and a boolean `in_git` in place of `targets`, `target_count` and a list for `in_git`. `athenaeum.storage.legacy_multi_destination_routes` is new, for that doctor reader, and goes with it. No shipped or known configuration used several destinations (athenaeum#3526).
- **BREAKING:** two settings that place the same information in different locations are now refused at load (operator ruling on athenaeum#3526: one piece of information has one place). `storage.mapping`, `storage.routes` (a page type, fields, or a class of value), `access.contact_details: {protect: <location>}` and `off_corpus.adapter` are compiled into one placement table keyed by what is placed; a `PlacementConflictError` (a `StorageConfigError`) names both settings, both locations, and says nothing was moved. Refused: `storage.mapping.<class>` and a `sensitivity_class` rule for it at different locations; `access.contact_details.protect` and `storage.mapping.pii` or a `pii` class rule at different locations; a user-written `page_type: "*"` field rule and the default contact rule for the same field at different locations. The same location from two settings still loads. A config that sets none of these in conflict, including the usual `mapping.pii` plus a `person` field rule, loads and places exactly as before. To fix a refusal, remove one of the two settings or point both at the same location.
- Correction vault writes: a correction to a routed field is written to the one destination its route names, and the code that copied it to later destinations and healed them on a repeat run is gone. The surface record's place comes from the storage placement table, and a route that still names several locations fails the write instead of writing the first. `pii.write_record_section` and `pii.delete_record_section` take one location in `targets` and refuse a list of several with a `RecordSectionError` before anything is written; the pending and withheld correction values they hold are kept in the one vault the field's route names (athenaeum#3526).
- A field rule now wins over its page type's rule for that field, and a rule for a field on every page type (`page_type: "*"` with `fields`) sits between them: the order is the page type's own field rule, the all-types field rule, the whole-type rule, then the value stays on the page. Today's contact handling is kept as an explicit default rule (the four contact fields at the `storage.mapping.pii` location, for every page type); its field list is `athenaeum.config.DEFAULT_CONTACT_RULE_FIELDS`, and `athenaeum.storage` holds no contact field name. New: `athenaeum.storage.compile_placement` and `placement_for` (athenaeum#3526). Readers and writers now follow the table. A `page_type: "*"` field rule you write moves that field's value on every page (`route_for` obeys it); the default contact rule has the scope of engine-written values, so a value already in a page's frontmatter, a company's `emails` for one, stays on its page as it does today, and the contact writers place their values exactly where they did. `athenaeum.storage` has no contact-specific policy any more: the protect shorthand and the `person` -> `pii` read mapping compile in `athenaeum.config` (`class_shorthand_rules`, `PREVIOUS_READ_MAPPING`). New: `athenaeum.storage.field_destination`, `record_destination`, `value_class_destination` (each answers with a `Destination` the store issued, or `None` when the value stays on the page) and `put_record`, `move_record`, `remove_record`, `append_ledger` (write there); the `athenaeum.pii` contact writers accept a `Destination` as well as the path they took, and `pii.contacts_surface_root` and `excluded_surface_root` read the table. `athenaeum doctor` fails on a placement conflict (`placement_conflicts`).
- **BREAKING:** an erasure-class write with no off-corpus location configured is now refused, and nothing lands in the ordinary corpus (operator ruling on athenaeum#3526). Three writers used to keep the content with an `erasure-taint-not-routed` warning, and each now refuses it: `athenaeum.merge` for a compiled page derived from erasure-class basis (the page is skipped, logged at error level, and counted as `erasure_refused` in the run stats), `athenaeum.answers.ingest_answers` for an answer that re-ingests an off-corpus recall (the answered block stays in the pending file and is retried on the next run; `IngestAnswersReport.erasure_refused` counts it), and the decay sweep (`build_sweep_report` no longer falls back to the `valid_until` sweep for a page whose `memory_class` and `data_class` the retention pack calls erasure-class: the page is left in place, listed under `REFUSED` in `athenaeum decay-sweep` output and in `report.refused`, and never archived into git history; it does not change the command's exit code or skip the recall-index rebuild). Under the default `us-default` pack every page carrying both `memory_class` and `data_class` counts as erasure-class, but no writer stamps `data_class` today, so nothing changes for an existing store. The compile run summary names refused pages as `erasure_refused=N` and `athenaeum ingest-answers` prints the refused count. A compiled page refused or routed off-corpus is no longer handed to the retire pass, so its raw files are kept. Which location a write goes to is now decided in `athenaeum.storage.off_corpus_route`, not by the writer; `athenaeum.off_corpus` keeps its public names and delegates there. To keep such content, set `off_corpus.enabled: true` and `off_corpus.adapter` to a `storage.adapters` surface whose root lies outside the knowledge root (`docs/reference/configuration.md`, "Off-corpus store"). A deployment that stamps no `data_class` and re-ingests no off-corpus recall is unaffected (athenaeum#3526).
- The check that an off-corpus `surface_root` lies outside the knowledge root now compares file identity (symlinks and case aliases included) instead of resolved path strings, so a root that reaches the knowledge root through a symlink or a case-insensitive alias is refused as `OffCorpusConfigError`, and a path the kernel cannot resolve is refused rather than assumed outside (athenaeum#3526).
- **BREAKING:** `athenaeum repair` and `athenaeum dedupe persons` now refuse a `--wiki-root` given without `--knowledge-root` (exit 1, before any work), as `run`, `drain`, `pii-restore` and `surface-divergence` already refuse a `--wiki-root` outside the knowledge root. Without it they treated `<wiki-root>/..` as the store and would mark that directory, which can be a shared one; one store owns one wiki (athenaeum#3646).
- **BREAKING:** `athenaeum run`, `drain`, `dedupe persons`, `repair`, `pii-restore` and `surface-divergence` now exit 1 before any work when `--wiki-root` is outside the knowledge root (`--knowledge-root` / `--path`), naming both paths: one store owns one wiki, so nothing is written to a wiki the store does not own. Both paths are expanded and resolved (symlinks included) before the comparison, and a path that cannot be resolved is refused. Only an explicit `--wiki-root` is checked; the default wiki is inside the root. `repair` and `dedupe persons` also refuse a `--wiki-root` given without `--knowledge-root` (`dedupe persons` gains `--knowledge-root` / `--path` for this). To use another wiki, point `--knowledge-root` at the store that owns it (athenaeum#3646).
- **BREAKING:** `athenaeum run` and `athenaeum drain` now exit 1 before any work when `--raw-root` is not `<knowledge-root>/raw` or a folder inside it, naming both paths: a store owns its raw intake as it owns its wiki. The wiki folder, the knowledge root itself, anything else in the store outside `raw/` and anything outside the store are refused. Both paths are expanded and resolved (symlinks included) before the comparison, and a path that cannot be resolved is refused. Only an explicit `--raw-root` is checked; the default `<knowledge-root>/raw` passes. To read intake kept elsewhere, link it under `<knowledge-root>/raw` and list it in `storage.intake_roots` (read, never written) (athenaeum#3919).
- **BREAKING:** `athenaeum serve` and the Claude Code `rebuild` worker now apply the same rule to `KNOWLEDGE_RAW_PATH`: a value that is not `<knowledge-root>/raw` or a folder inside it makes `serve` exit 1 before the server starts and the rebuild exit 1 before any work, with the same error as `--raw-root`. Because the rebuild runs detached with its output discarded, the SessionStart `index-check` hook prints the refusal (and starts no background build), and the worker also writes it to `rebuild.log`. An MCP configuration that pins `KNOWLEDGE_RAW_PATH` outside the knowledge root must move it under `<knowledge-root>/raw` or unset it (athenaeum#3919).
- **BREAKING:** every write of store content now needs an open store (athenaeum#3646). A write, append, move, delete, erasure or redaction through a directory view (`storage.dir_view`, `storage.write_file` and the other single-file functions) that lands under a store's root and that no open store owns now raises `storage.local.UnboundStoreWrite` (a `LocalRefusal`) and writes nothing, where it used to store the bytes unscreened. A move is refused when either its source or its destination is store content, so a file cannot be moved out of a store unbound. A store's root is a location a store was opened on in the process, or the nearest directory holding the store's `athenaeum.yaml`, judged where symlinks and `..` lead; a path that cannot be resolved counts as inside. Code that writes into a knowledge root opens its store first (`storage.facade_for`, or a scoped open around the work), as the commands, hooks, MCP tools and librarian phases do.
- **BREAKING:** a store opened for writing now writes a minimal `athenaeum.yaml` at its knowledge root when there is none (operator ruling, 2026-12-14). It is written on the store's first allowed write, not when the store is opened, so a store used only to read (recall, a report command, an MCP read, a hook) writes nothing. The file is create-only, sets nothing (the store keeps its defaults) and marks the directory as a store's root; `athenaeum init` replaces it with the commented default configuration, the access-migration rollback leaves it in place instead of deleting it, and a failed init or create takes back a marker it wrote into a directory it created. A root that cannot be written (a read-only mount) still works, with one warning. The marker is never written at the home directory, the filesystem root or any directory that contains the home directory: a store rooted there with no `athenaeum.yaml` refuses every write with an error naming the directory, while a store whose `athenaeum.yaml` already exists there (configured by its owner) writes normally (athenaeum#3646).
- Storage: the decision-queue ledger writes (the pending questions and pending merges files, the migrated queue, the stored presentations and the budget, resolution, provenance, rename, claim and verdict ledgers) now run under the open store of the knowledge root when reached from the CLI: every `athenaeum decisions` subcommand, `ingest-merges`, `reresolve-questions`, `triage run` and `entity rename --apply` open that store before they write, so the writes are gated and screened by it instead of going to disk through an unbound view. `status` and the MCP tools already did, and a new test per entry point pins it. Output and exit codes are unchanged (athenaeum#3855).
- Docs: `tests/test_storage_move_type.py` and six other tests that list or hash a temporary repository's `.git` before and after a call now turn off git's background maintenance in it (athenaeum#3934), so a `.git/objects/maintenance.lock` that a commit's `git maintenance run --auto` leaves for a moment no longer fails the comparison intermittently. Tests only; no behaviour change.
- Storage: the page-recompile `apply` and `undo` commands now run under an open store, and the resolution-enactment writers (resolutions, rule and relevance-policy edits, page recompile apply and undo) are tested to write through a bound view from `ingest-answers`, from `decisions answer` (rule-proposal, relevance-policy and recompile answers) and from the MCP `set_capture_rule` tool (athenaeum#3856).
- Storage: the answer-path writers of `athenaeum ingest-answers` and of `athenaeum decisions answer`, `scan-retractions`, `challenge-coordinate` and `unfold --apply` now run under an open store (athenaeum#3854).
- Storage: `athenaeum dedupe persons --apply` and `athenaeum dedupe wiki-pages` now open the knowledge root's store themselves, and the librarian's wiki-page dedup phase runs its comparison pass under a store scoped to that pass. The person merge (`dedupe.py`), the verdict effects (`verdict_effects.py`), the supersession enactment (`supersession.py`) and the reasoning-tier decision log (`reasoning_tiers.py`) write through a view bound to an open store from those entry points; a test per entry point and writer pins it (athenaeum#3857). No behaviour changes.
- `athenaeum import-memory` now opens the knowledge root's store before staging, so its writes into `raw/auto-memory/` run through that store (athenaeum#3848). A bridged scope whose symlink leads to the source's own memory directory is unchanged: the destination is the source file, so nothing is written and the file is compiled and marked imported as before. A scope symlinked inside the store binds. A write that would land outside the store (a scope linked to some other outside directory) is refused: nothing is written, the file is not marked imported and does not count against the file cap, so the other scopes still stage, a stderr line names the scope and where it leads and suggests declaring it under `storage.intake_roots`, and the command exits 1.
- Storage: `athenaeum storage migrate-pii --apply` (single page and bulk, including the rename slice), `athenaeum decisions scrub-pii --apply`, `athenaeum fold-migrate --apply` and `--restore`, `athenaeum schema migrate --apply`, `athenaeum memory-class backfill --apply` and `athenaeum description backfill --apply` now open the knowledge root's store before their first write, so those writes run through it instead of through an unbound directory view. Behaviour is otherwise unchanged; a dry run opens no store (athenaeum#3853).
- The MCP server instructions, under both the local and the remote profile, no longer call `recall` and `read_entity` the one path to sensitive fields: they name `include_sensitive` as the one flag and the four tools that take it (`recall`, `read_entity`, `enumerate_entities`, `list_pending_decisions`), with what each returns (athenaeum#3795). `list_pending_decisions`'s `include_sensitive` parameter now has a description in its served input schema, and a test pins that every served `include_sensitive` parameter is described.
- Storage: the librarian's auto-apply threshold proposal phase (both its merge-dedupe and its attribution drafters), signal-mining phase, rule proposal phase and tier-movement proposal phase, and the cluster report write and rotation prune, now run their writes under an open store, scoped to the writes so the run's own git commits are gated as before. No behaviour changes: the proposal ledgers, the cluster report and the pruned rotations are written exactly as before (athenaeum#3863).
- Storage: the sync and push decision filings, the store intake phase, the nightly witness anchor, `athenaeum receipts seal` and `athenaeum receipts anchor`, and the held-page answer now run under an open store (athenaeum#3864). `answer_held_decision` into a store whose declaration does not grant this install compile is now refused with a `HeldDecisionRefused` (code `no_compile`) that names the decision and the store and says to ask the owner to grant compile; nothing is written. Before, the page was written without the store's grants being applied.
- CLI help text, MCP tool and parameter descriptions and the MCP server instructions no longer cite tracker issues or describe former command names and removed spellings, and no longer point at documents by a repository-relative path; a help string that names a document not shipped in the package gives its URL (athenaeum#3393). A new test fails on any tracker reference, the words "former" or "removed", a `docs/` or `examples/` path, an `AC<number>` label, or a history phrase ("no longer carried", "used to carry", "were renamed", "legacy ... aliases") in what the CLI or either MCP profile serves.
- Retire and erase: `athenaeum retire --apply` now acts on the one destination a route names, so it no longer erases a record from a second location, and it stops with "nothing retired" on a config that still lists several destinations for a route. Contact-record erasure takes its location from the store, and `erase_contact_record` accepts the place the store issued as well as a path (athenaeum#3526).
- `athenaeum authority convert`, `axiom promote` and `demote`, `calibration review` and `close-not-applicable`, `owner set`, `relate`, `decompose-page`, `correct-notes` and `pii-restore` now open the knowledge root's store before they write, so their page and ledger writes go through the store that owns the root instead of straight to disk (athenaeum#3849). No output or exit code changes. `drops restore` already did, and a new test per command fails if a write takes the path no store owns.
- `athenaeum doctor` and `athenaeum init` fix hints no longer print repository paths a package user does not have (athenaeum#3393). A shipped example is named at its installed location (`<site-packages>/athenaeum/examples/claude-code/...`, or a source checkout's `examples/` for an editable install), and a document not in the wheel by its URL, built from a new `Documentation` entry in the package metadata. The API-key hint now names the "Supplying an API key" section of the installed example README instead of a `README.md#supplying-an-api-key` fragment.
- Storage: the one-time move of a legacy `batch_reservations.jsonl` or `batch_reconcile.jsonl` out of the wiki directory into the cache directory now runs under the open store of the knowledge root (athenaeum#3865). Its behaviour is unchanged: where opening a store would make it fail (no ambient caller, or a cache directory inside the knowledge root) it runs as before, without one.
- Storage: `athenaeum repair ... --apply` now opens the store of the knowledge root, after taking the run lock and before the first write, for the `--tag-indent`, `--value-quoting`, `--all`, `--legacy-source-slugs`, `--trailing-prose`, `--board-retellings --flag-recompile`, `--fold-targets`, `--tombstone-status`, `--tombstone-pairs`, `--bounce-fold`, `--contact-records` and `--backfill-sources` modes, so their writes are gated and screened by it instead of going to disk through an unbound view. A dry run opens nothing and behaviour is unchanged. The exception is `--backfill-sources` with a `--projects-root` that resolves to a path inside the knowledge root: an open store refuses to read a transcript there and the pass would report it as `transcript-unavailable`, so that layout runs as before, without a store (athenaeum#3852).
- Storage: `athenaeum retire --apply` (the delete, page-less, multi-target and `--mode tombstone`/`--restore` forms) and `athenaeum attribution place` and `ack-observe-report` now open the store of the knowledge root before they write, so the tombstone edits, the contact-record retirement and its ledger, the erasure from later targets and the attribution ledger and key are gated and screened by it instead of going to disk through an unbound view. The retire cascade, output and exit codes are unchanged, and a dry run opens nothing (athenaeum#3858).
- Storage: the librarian's retire pass, the nightly audit drain, the verdict-ledger step of finalize, the stuck-file, quarantine-candidate and deferred-work manifests and the wiki index rebuild now run their writes under a scoped open store, so they are gated and screened by it instead of going to disk through an unbound view. No behaviour change (athenaeum#3859).
- Storage: the librarian's per-file compile (`process_one`), its Tier-3 result writer, the entity-tier batch run and the pending-batch collect now run their writes under a scoped open store, so the page, parked-copy, ledger, amendment-proposal and preserved-file writes they reach are gated and screened by it instead of going to disk through an unbound view. No behaviour change (athenaeum#3860).
- Storage: the librarian's field-correction phase and shape-rule phase now run their writes under a scoped open store, so the correction handoff note, the parked-corrections store, the batch retirement, the compiled-exempt manifest, the correction batch an `emit` rule writes, the shape-rule ledgers and the disposition prune are gated and screened by it instead of going to disk through an unbound view. No behaviour change (athenaeum#3862).
- Storage: the librarian's claim-kind and decay-bucket stamping passes, the raw-screening phase, the auto-memory compile and the merge-only run, and `compile_as_of` now run their writes under a scoped open store, so the stamps, screened raw rewrites, vault records and merged pages they reach are gated and screened by it instead of going to disk through an unbound view. A dry run opens nothing, and a stamping pass that the store refuses logs it and leaves that file unstamped instead of raising. A `compile_as_of` scratch directory outside the store's locations is still a plain export (athenaeum#3861).
- Storage: the librarian's attribution-escalation phase and its intake audit, and `athenaeum contact-surface-lint`, now run their writes under a scoped open store on the knowledge root, so the attribution key, memo and log, the suspect judgements, the placements and the pending questions they write are gated and screened by it. A dry run of either phase opens nothing; a failure to open the store in the attribution phase is logged and the run continues, as any failure of that phase already was. A refused unbound store write (`storage.local.UnboundStoreWrite`) is no longer softened: an attribution escalation lets it propagate instead of queueing the suspect for a human, and the reasoning-tier decision logs, which never raise, log it at WARNING and count it instead of skipping it at DEBUG. The storage contract now says that every write of store content (anything under a store's root, whatever its name) needs an open store; a store's root is a location a store was opened on, or the nearest directory holding the store's `athenaeum.yaml`, judged where symlinks lead. The refusal of an unbound write is built and tested but stays switched off until the remaining writers and their tests are migrated (athenaeum#3646).
- `examples/claude-code/settings-snippet.json` now wires only the packaged console scripts (`athenaeum-claude-lifecycle index-check`, `sidecar`, `precompact`, `session-end`, and `athenaeum-claude-hook` with and without `--session-start`), so there are no scripts to copy and no `/path/to/` to edit (athenaeum#3393). On a first session with no index, `index-check` starts a background rebuild instead of building the FTS5 index in the foreground as `session-start-recall.sh` did. The snippet's `SessionEnd` entry changes too: `rebuild-index.sh` only reindexed, whereas `athenaeum-claude-lifecycle session-end` starts a detached, change-gated, single-flight rebuild that also compiles the raw intake new since the last build (an ingest through the tiered LLM librarian), so it can call the model and incur spend. An install that wants index-only behaviour leaves `SessionEnd` out; the example README, the sidecar guide and the snippet now say so. The shell scripts still ship as a kit. Docs: the example README and the sidecar guide describe this one wiring.
- `athenaeum registry`, `recompile generic-headings --apply`, `recover-parked --apply` and `quarantine requeue|release --apply` now write through the open store of the knowledge root instead of an unowned directory view. `athenaeum test-mcp` opens a store on its scratch directory, and a `registry --out` file outside the knowledge root is written as a plain export. A file `recover-parked restore` puts back into `raw/` now carries the store's source label like any other raw item (athenaeum#3850).
- Storage: `athenaeum.storage` gains the transitional `as_store` and `as_ref`, which accept a store or a root path and a `Ref` or a path while functions move from path parameters to a store; a census and ratchet over the remaining store-path parameters guards the rename (athenaeum#3898). A storage refusal while `athenaeum run` records the intake roots now stops the run with the refusal's error instead of being logged and skipped.
- Storage: `athenaeum.storage` gains the transitional store-argument seam for the store-reference rename: `StoreArg`, `resolve_store_arg` (a path and the old parameter's kind to a store and location, matched to a store by identity rather than by text, with a detached store for a directory no store owns), the `LegacyKnowledgeRoot` / `LegacyWikiRoot` / `LegacyRawRoot` keyword types with `merge_legacy`, and the `legacy_path` reverse-path escape; `as_store` now goes through `resolve_store_arg`, and the parameter census ignores a legacy-marker parameter while a second census counts them and `legacy_path` calls (athenaeum#3940).
- Storage: the transitional store-argument seam no longer refuses the root directory of a live store as a `wiki_root` or `raw_root` (it resolves to a detached store over that directory, as with no store open), and converting a path never opens or registers a store: a `knowledge_root` no live store owns resolves to a detached store, so later writes in the process behave as before (athenaeum#3949).
- **BREAKING:** on an install with an `access:` block that has more than one
  principal, an incoming claim of `user` or `witnessed` no longer ranks at
  precedence tier 1 on its own word (athenaeum#3294). Field corrections and
  supersession rank the incoming claim by its effective token, and these rank as
  `claude` (tier 6): an item whose label names its asserter as `self` at
  authorship `declared` (whatever its token), a `user` or `witnessed` item whose
  label carries authorship `declared` (a remote agent's claim), and an
  unlabelled legacy item whose source is `user` or `witnessed`. A `user` or
  `witnessed` item at authorship `local-account` (the command line, a hook, a
  hand edit or a scheduled routine) and any other labelled token are unchanged.
  The stored source is not rewritten, so the declared claim stays in the
  record (the correction result and its id keep the source as declared). Only
  the incoming claim is re-typed, and a write that applies is stored under the
  effective token (`claude:ada`, not `user:ada`), so a remote claim of `user`
  never becomes a tier-1 incumbent. A stored value keeps the rank its own
  source token gives it: no remote claim can newly overwrite a value an operator
  already holds, and nothing already stored is rewritten. The cost: a value that
  a remote caller wrote as `user` before this change keeps tier 1 until it is
  corrected locally. The `self`-at-`declared` rule only demotes: a token already
  ranked below `claude` (`script`, `model-prior`, `unsourced`) keeps its rank. A
  single-user install with no `access:` block ranks exactly as before.
  `athenaeum.access` gains `effective_source_token` and `effective_source`;
  `athenaeum.precedence` is unchanged.
- `athenaeum subject-population --apply` now holds the knowledge root's open store for the whole command, so its page and registry writes run through that store (athenaeum#3851). The `measure` and `push-metrics` snapshot and report writes go to an operator-named path (default `docs/measurements/` or `measurements/`, or a temporary directory) that no store owns, and are unchanged.
- Contact and vault reads: a reader now asks the store for a page redacted or unredacted, and the store puts back the withheld values the caller may read, finding each record from the page's own type and uid and, for a record not yet moved, at the location older stores use (`store.vault.read_page`). Contact records are located through `athenaeum.storage.records_root_for_read` instead of each command and tool working out the location itself. What a read returns, and whom it refuses, is unchanged.
- **BREAKING:** a deployment that can admit more than one principal refuses
  to start without an `access:` policy, and without an explicit
  `access.contact_details` choice (athenaeum#3304). `athenaeum serve` counts a
  deployment as shared when it serves HTTP with an auth issuer (a single-user
  install included), when it pins an audience other than `owner`, or when its
  `access:` policy grants a right beyond the owner. Both refusals name
  `athenaeum access migrate` and the locations the configuration sends
  contact details to (read from configuration, not stored data: pages written
  earlier may still hold values). The built-in `pii` class no longer carries a read policy (it was
  `{access: personal}`); it keeps its recognisers and routes.
  `contact_details: {protect: <location>}` routes the class to that vault
  location, whose grants then decide who reads it, whether or not
  `sensitivity.routing.enabled` is on (other classes keep that switch);
  `contact_details: readable` switches routing off for the class, so new values
  stay where they are written. Either choice overrides
  `sensitivity.routing.classes.pii` and any `storage.routes` rule for `pii`. A
  `protect` location must be a known storage location outside the corpus. An
  `access:` block with no `version` is a policy error unless it is the older
  principals-only block, which counts as no policy. A single-user install is
  not refused and reads nothing differently: `serve` shows a one-time notice
  that the built-in policy was removed, and `athenaeum status` shows the
  choice on a `Contact details:` line. **Upgrading:** a shared deployment runs
  `athenaeum access migrate --apply` (if it has no `access:` block yet) and
  then adds `contact_details:` to the block; a configured class that
  `inherits: pii` and relied on the built-in read policy must now set
  `read_policy.access` itself, or the configuration is refused.
- **BREAKING:** the owner-only decision-queue tools are no longer served by any HTTP process (athenaeum#3295). `resolve_question`, `resolve_merge` and `review_audit_item` are acts (approve an answer). Each now goes through the access module, which accepts it only from a local channel (`cli`, `stdio`, `hand-edit` or `scheduled`) and only from an actor who holds `approve`. A process run with `--transport http`, or with `serve.auth` configured, does not register them, under any profile or audience; before this, an HTTP process with no remote profile still served them. `set_capture_rule` is unchanged over HTTP and under `serve.profile: remote`: it only files a relevance-policy proposal for the operator to approve (athenaeum#3691), and performs no act there. Applying a rule from stdio is the `manage-policy` act and now needs that right under an `access:` block. Local stdio, the command line and hand-edited `- [x]` checkboxes behave as before on an install with no `access:` block. Under an `access:` block, each answer the stdio tools and `athenaeum decisions answer` write records who gave it (the agent `(owner, client)` on behalf of the owner at `declared`, or the operator at `local-account`) as `acted_by` in the answer file. Scheduled `ingest-answers`, `ingest-merges` and answer-file ingestion check that recorded actor's right, never the librarian's: `approve`, except that answering a `relevance-policy-edit` item (a capture rule proposed over HTTP) applies or discards that rule and so needs `manage-policy`, at `athenaeum decisions answer` and at ingestion alike (an attribution block that is malformed, with an unrecognised channel or proof, an empty or `unattributed` id or an unknown kind, is refused, and only a file with no block at all is the operator's hand edit; the two sidecar ingestors read the config from the knowledge root themselves when none is passed). Every approve gate, the stdio tools, `athenaeum decisions answer`, `ingest-answers`, `ingest-merges` and answer-file ingestion, also refuses when the knowledge root's `athenaeum.yaml` exists but cannot be read or parsed (the loader would otherwise fall back to defaults, which reads as a single-user install), whatever config the caller holds: the librarian never holds `approve`, whatever a grant says, and a hand-edited checkbox is the operator's. A new `athenaeum.access.acts` registers each act and attributes a hand edit that arrived by sync to the installation that signed it (an unsigned or unverifiable edit marked as synced is quarantined and never applied, on any install, `access:` block or not, because a synced edit only exists in a separately held store). `approval: {mode: local-channels}` stays the only accepted `access.approval` value, and a non-string `mode` is now refused with a policy error instead of a `TypeError`.
- An HTTP MCP server now lists, per caller, only the tools that caller could use, and the decision-queue listings return item text as quoted data (athenaeum#3296). With an `access:` block, `tools/list` shows a caller a tool only when some grant that applies to it (its own id, its groups, `anyone`, within its token's scopes) gives it the right the tool needs on some store (`read` for the read tools, `write` for `remember`, `propose` for `raise_decision` and `set_capture_rule`), so an HTTP reader without a `write` grant sees no write tool while a writer on the same server does; a tool no grant could give anyone is not registered, and `serve.tools` still only narrows. Listing is not the control: a call to an unlisted tool is decided by its own check as before. A stdio server still lists every tool and refuses a call the actor holds no right for, and an install with no `access:` block lists exactly what it did. `list_pending_questions`, `list_pending_merges`, `list_pending_decisions` and `queue_digest` add `untrusted_text` (`{field: text}`) and `source_label` to each item; the existing fields keep their names and values.
- Every raw `.md` and `.jsonl` item the engine writes or adopts now carries
  an engine-written `athenaeum_source` label (athenaeum#3293). It is added by
  the command line, the hooks and every MCP tool call, as the last
  frontmatter key (the first line's JSON key for a `.jsonl`), and no other
  byte of the item changes. The core records the request id, signing time,
  store, transport, submitter, who it was on behalf of, the asserter with its
  authorship, host, device and a digest of the body. The verified remote
  principal now reaches the item, and what a caller passed as `_asserter`,
  `_on_behalf_of` or `_model` is copied under `declared`, not trusted as the
  engine's own. Authorship is `declared` for an agent, `local-account` for the
  command line, hooks and scheduled routines and `unknown` for a drop. A
  caller-supplied `athenaeum_source` is dropped, logged and named in the
  `remember` reply, whoever the caller is: the engine never trusts a label
  in the bytes it is given, because the digest is unkeyed and anyone can
  compute it. The only label that survives a rewrite is the one the store
  already holds for an item it has adopted or written: a write over such an
  item, through the facade, a transaction or a directory view, carries the
  stored core over as it was, so no routine rewrites a core (a compile run
  leaves every raw item's core byte-identical). A write over a dropped file
  that nothing has adopted yet trusts nothing in it: the write adopts the new
  bytes, stamped as a drop (a drop a multi-principal install holds is refused).
  Where no screening is configured nothing adopts a dropped file, so every
  stored raw file is read as the store's own there. A raw item a directory view creates (import-memory, the
  correction batch writer, correction handoffs, drop restore) is stamped
  too. Pages do not yet record the `request_id` of the raw items they were
  compiled from. Only the write that creates
  an item is stamped, not an append to one that exists; files starting with
  `_` and files that are not `.md` or `.jsonl` are not items. On a
  multi-principal install (an `access:` block) a dropped intake file is
  attributed to the service mapped to its intake root; the policy has no
  such mapping yet, so every dropped file is held in quarantine: adoption
  leaves it where it is, unadopted, names it in the adoption report as
  `quarantined` and logs it. A single-principal install attributes every
  drop to its owner.

- `chromadb` in the `vector` extra is now marked `python_version < "3.15"`, so
  `pip install athenaeum[vector]` succeeds on Python 3.15 (where `onnxruntime`
  has no wheel) instead of failing with `ResolutionImpossible`. Selecting
  `search_backend: vector` there now says the vector extra is not available on
  that Python yet and to use 3.13/3.14 or `fts5`, in both the fallback warning
  and the `ImportError` (athenaeum#3873; unblocking path athenaeum#3345).

- The access module is now the store's authorizer at every entry point
  (athenaeum#3292). The command line, the Claude Code and Codex hooks and
  each MCP tool call open their stores with `athenaeum.access.authorizer()`
  and run as a full request context: an HTTP call is the agent `(person,
  client id)`, a stdio call is the agent `(owner, clientInfo name)` with a
  declared proof, and the command line and hooks are the operator. With an
  `access:` block, every store call must also be allowed by the access
  decision function; without one, a single-user install keeps every right it
  has today. Each decision that the decision log's rule covers (every write,
  act and refusal, and every vault or sensitive read) is now written to the
  access decision log in the cache directory before any data is touched.
  Under an `access:` block a row that cannot be written refuses the call
  (`audit-unwritable`); a single-user install keeps its answer and logs a
  warning instead. An agent is known exactly when its person resolves: a
  client the principal registry does not list acts as its person's agent,
  and an agent of an unresolved person is an unknown principal. The
  `hand-edit` system caller (an edit of a file on the machine that holds the
  store) is the operator, as the command line is.
  Unknown system caller names are refused. `RequestContext` gains the
  fields the decision needs (`kind`, `identity_key`, `host`, `client_type`,
  `proof`, `delegation_ceiling`, `request_id`, `act_authorship`,
  `channel`), and `athenaeum.access.context` builds them for each entry
  point.
- Store conditions are now enforced (athenaeum#3297). When the `access:`
  block configures `hosts:`, an HTTP client whose OAuth client id (`azp` or
  `client_id`) no registered host lists is refused for every call with
  `host-not-allowed`. A store's `hosts` and `client_type` apply to reads and
  writes over HTTP; a public client on a `client_type: confidential` store is
  refused with `client-type`. Over stdio the client names itself, so these
  conditions are not enforced there: the decision is logged with
  `reason_ref: advisory-host-stdio`, and always written, even for a read the
  store does not audit. The command line and other local callers carry no
  client and are not asked. The refusal text says what a client id proves: a
  public one proves nothing about the software, a confidential one proves only
  that the token went to the holder of the registration secret, and neither
  says which model reads the answer. A store's `llm` is now validated as a
  provider name or a list of them.
- The storage layer now takes the undo copy itself (athenaeum#3790). Every
  replace or delete of store content through the store facade, a directory
  view (`write_file`, `remove_file`, `dir_view(...).pages.put`) or a
  transaction first files the old bytes in the shared undo area, on every
  medium, so writers outside the earlier per-site list (tier-0 and tier-3
  page updates, `dedupe`, `merge`, the fold) are restorable with
  `restore_undo` within `librarian.undo_window_days`. A copy that cannot be
  filed refuses the write with `UndoCopyError` and changes nothing. Which
  objects are exempt (ledgers, run state, vault records) is declared once in
  the artifact registry (`undo_treatment`). An erasure (`StorageFacade.erase`
  and the new `athenaeum.storage.erase_file`) or a redaction (the new
  `athenaeum.storage.redact_file`, used by `decisions scrub-pii` and
  `migrate-pii`) takes no copy and removes any earlier copy of the object.
  `resolve_merge` no longer refuses a fold with `no_git_repo` on a store with
  no git repository; the undo copies make it reversible there. New in
  `athenaeum.storage`: `undo_operation` (one copy per object for a whole
  operation), `undo_filed` (the ids filed in a block), `UndoCopyError`, `forget_undo`, `erase_file` and `redact_file`;
  on `StorageFacade`, `forget_undo`.
- When two claims have the same source rank, the newer observation now wins.
  Attestation is no longer used as a tie-break. Nothing changes when source
  trust is off.
- A claim whose witness chain is broken is no longer demoted when it
  conflicts with a claim of the same source rank (athenaeum#2334).
- A page description no longer loses dates, year ranges, record ids,
  version strings or decimal numbers. The contact-data strip that runs on
  every description now asks the sensitivity registry
  (`athenaeum.sensitivity`) what an email address or a phone number is,
  instead of keeping its own looser pattern, which removed any run of nine
  or more digits and separators. Email addresses and phone numbers are still
  removed. Recall's email-handle detection and the body-address index used
  the registry's email definition already and match exactly as before; they
  now call it instead of carrying a copy (athenaeum#3525).
- A pointer to a withheld value now becomes a value again in one place only,
  `store.vault.resolve`, applied where an entity read or the command-line
  query hands text to the caller who asked for sensitive values
  (athenaeum#3524). Recall does not reveal values: it only checks whether the
  caller may read a record. The second resolver (`resolve_pointers_in_text`,
  `resolve_sensitive_record`) and the second gate (`vault_read_gate`) are gone:
  a served request's grant on a vault is one decision of the store's authorizer,
  and the store's `access_audit` ledger is the one audit record of it, so the
  server's audit log no longer carries a separate `sensitive_read` line. A
  scheduled or compile run is never handed a value. Each revealed value is marked
  with an invisible separator, and a write refuses text that carries it, so
  revealed text cannot be stored back.
- Internal: three shared names moved down to tier-0 modules, so lower
  modules no longer import them from higher ones (athenaeum#3328).
  `content_hash` and `SYSTEM_METADATA_KEYS` moved from `athenaeum.verdicts`
  to the new `athenaeum.content_hashing`; `StructuredUpsertSpec` moved from
  `athenaeum.config` to `athenaeum.models`; `is_store_id` and
  `STORE_ID_ALPHABET` moved from `athenaeum.store_access` to the new
  `athenaeum.store_ids`. The old module paths no longer export them, and none
  was in `athenaeum.__all__`. The code is unchanged: same hashes, same checks.
- Docs: the upgrading guide and the Claude Code example README now give the
  install step for the bundled `resolve-decisions` skill (copy it from the
  installed package into `~/.claude/skills/`; the example plugin does not
  load it), and name `athenaeum decisions review` as the terminal path that
  needs no install (athenaeum#3770).
- Docs: the changelog preamble and the witness attestation readout template
  name the witness package as it is now, `athenaeum-witness` (import
  `athenaeum_witness`, ledger directory `athenaeum-witness`), instead of
  `promptwitness` (athenaeum#3785).
- Docs: a new measurement, [unbound directory-view writes](docs/measurements/unbound-view-writes-2026-12-11.md),
  lists the 178 writes that go through a directory view no open store owns,
  found by recording the full test suite and by reading the code, grouped
  into 19 per-entry-point migrations, each filed as a child of
  athenaeum#3646 (athenaeum#3846).
- Docs: the tracker-citation rule in `AGENTS.md` and `CONTRIBUTING.md`
  now says to write `Kromatic-Innovation/athenaeum#NNN` after a closing
  keyword, because GitHub does not close an issue on `athenaeum#NNN`
  (athenaeum#3876).
- Docs: documents no longer tell the reader to run a command that is not there
  or call a shipped feature unbuilt (athenaeum#3392). `docs/modules/intake.md`
  no longer names an `athenaeum remember` command (`remember` is an MCP tool);
  the two-path invariant page names `athenaeum entity` and `athenaeum enumerate`
  in place of the removed `query` group; `docs/design/field-corrections.md` says
  the feature is implemented. Every page directly under `docs/design/` now has a
  `Status:` line in its first ten lines, and tests assert that and that no
  hand-written Markdown file names `athenaeum query` or `athenaeum remember` as
  a command.
- Docs: `docs/design/access.md` now states how a directory view's append to a
  raw file the store has not adopted differs from the facade's `raw.append`:
  the view appends the chunk and adopts, stamps and refuses nothing (a held
  multi-principal drop is not refused, and stays unadopted), where the facade
  adopts the drop or refuses a held one. It also states that two concurrent view
  appends to one item can leave it reading as unadopted until the next
  adoption (athenaeum#3885).
- Attribution writes: the attribution context, the parked-suspect and verdict-log writers and `athenaeum attribution place` now take the contacts surface from the storage layer's placement answer instead of resolving a path themselves; `build_attribution_context(contacts_root=...)` accepts a destination the store issued as well as a path, and `park_suspect` and `log_attribution_verdict` take an optional `where=` of either kind. Files are written where they were before. The copy of a filed token to every later target of a multi-target rule is gone: a rule names one destination (athenaeum#3526).
- Location names resolved by the store: the record-section writers (`write_record_section`, `delete_record_section`), the access store-root lookup and `storage move-type` now open a named location through the new `athenaeum.storage.location_destination`, which issues the `Destination` for it, instead of building the path themselves. Placement is unchanged. A new test, `tests/test_no_caller_side_routing.py`, fails when code outside the storage package chooses a contacts or off-corpus location for a write (athenaeum#3526).
- `list_pending_decisions`: the tool description and its `include_sensitive` parameter now say first that on this tool the flag only shows the proposed value of a field-correction question about a sensitive field, unlike `recall` and `read_entity`, where it attaches an entity's sensitive record. The flag keeps its name (athenaeum#3930).
- Docs: the install guide now names `cryptography` as a core dependency (it
  became one for the per-installation Ed25519 key, athenaeum#3290), lists its range
  under "Supported dependency ranges", and says a platform with no prebuilt
  `cryptography` wheel needs a build toolchain to install athenaeum
  (athenaeum#4059).

### Added

- `athenaeum.pending_merges.write_pending_merge` takes an optional `store` keyword: the store whose wiki holds the ledger. With it, the write-kind classification reads the wiki through the store; without it, the call is as before (athenaeum#3919).
- Separately held stores sign what they write and check what arrives
  (`athenaeum.access.arrival`, athenaeum#3300). Only a store whose block in the local `access:`
  policy says `held: true` is affected. Such a store gets a `signed` block on every raw item it
  writes: a core of `store_id`, `signed_at`, `content_digest`, the full installation fingerprint, a
  per-store `writer_seq` and `request_id`, signed with the installation key. `sync.mode: integrate`
  checks each raw item that arrives from the remote: an unsigned or tampered one is `quarantined`,
  one signed for another store or repeating a `request_id` is `refused`, one from an installation
  that is not known is `unrecognised`; each is reported as a held `arrival` item and recorded in a
  machine-local ledger, and the file still lands in the tree. A signer is known when the principals
  registry lists it, when it is this installation, or when a signed introduction in the store is
  honoured (athenaeum#3301); a key flagged as in use in two places holds its items as
  `unrecognised`. With `access.arrival.raw_retention: keep-signed-cores`, a citation of another
  person's statement is kept only when a retained signed core backs it, and is otherwise downgraded
  to the page signer's `agent-inference` at `declared`. Holding such items out of compile is not
  part of this change.
- A store's `_store/access.yaml` that arrived by sync is no longer the declaration the sync reads
  (its mode, and the rights it answers held pages with), for every store, held or not, and with or
  without an `access:` block (athenaeum#3300). Those reads use a machine-local pin instead; other
  readers of the file (store-rights and raise paths outside the sync) still read the file in the
  tree. The pin: a working-tree file that is not a recorded arrival becomes
  the pin. An arriving deletion of the file is recorded as an arrival and keeps the pin, and every
  version in a pulled range is recorded, not only the last. A declaration both sides changed is
  never text-merged: the remote's file is taken whole and stays an arrival. Arrivals are recorded
  by `sync.mode: integrate` and by the plain `git pull --ff-only`
  before a run, which now fetches first and does not pull when the fetch fails, when an incoming
  declaration cannot be recorded, or when an incoming declaration has uncommitted local changes.
  Upgrading: a declaration already in the working tree is pinned as this install's own on first
  load; one that first arrives by sync afterwards is not authority until it is edited locally, and
  resolves as no declaration (`fast_forward`, read-only) until then.
- First-seen writers for shared stores: `athenaeum writers list|accept|remove|link` and `athenaeum.access.writers` (athenaeum#3301). A new writer is announced in `athenaeum status` with its full fingerprint, first-seen date, self-given label (marked unverified) and introducer. `writers accept SHA256:<full fingerprint> --as <person>` is a `manage-identities` act on a local channel (a prefix is refused) and writes a signed introduction to the store's `_store/introductions/`; peers honour it under `access.arrival.acceptance` (`any-member` by default, `self-only` or `{quorum: k}`), and `_store/members.yaml` is rewritten after each accept or remove as a derived view that is never read back. `writers remove` commits the removal to the store's git history (a store without history refuses): records the removed key pushed before it stay honoured, later ones are not, by commit order and never by a signer's date; revoke its push access at the host as well. Two different content digests under one `(fingerprint, writer_seq)` flag "key in use in two places" and hold new items from that key; out-of-order arrival is never flagged. A peer's answer is applied only if the local policy grants that peer `approve`, and is otherwise shown as "not honoured here". `writers link` ties two installations of one person with a countersigned statement.
- `python -m athenaeum` now works, and runs the same entry point as the
  `athenaeum` console script; the adapter contract and the example adapter
  already told users to run it (athenaeum#3392).
- Break-glass: `athenaeum access break-glass grant|list|revoke` (`athenaeum.access.admin`,
  athenaeum#3298). A holder of `break-glass`, on a local channel, gives one principal a
  read-only grant on one store that expires (`--expires 4h`; at most 30 days). The grant records the
  requester and the approver at `declared`; the reason text (`--reason-file`) is kept in
  the cache directory outside every store, and the decision log carries only its
  `reason_ref`. A read it permits logs `granted-break-glass` and is always written; it
  never permits `propose`, `write`, `compile` or any act, and an expired or revoked grant
  permits nothing. `athenaeum status` (and its JSON) lists the grants in force. The four
  administration rights (`manage-policy`, `manage-identities`, `erase`, `break-glass`) are
  checked separately. Under an `access:` block, `erase` and `break-glass` now default to
  the policy's `operator` on a store where no grant names that right; naming a holder
  replaces the default.
- `athenaeum.routing.file_note` files a note into stores with the submitter's
  rights, never the librarian's. The note lands in `intake:<submitter>`; the
  classifier is offered only the model providers that every store the
  submitter can see allows (every store they can write to, propose to or
  read; none left means rules only), and a candidate whose `llm` list
  excludes an offered provider is dropped. Automatic filing goes only into a
  non-publishing store whose `auto_file_for` names the submitter and where the
  submitter holds `write`; every other candidate becomes a private suggestion.
  A publishing store is confirmed only by the submitter or the operator
  through `cli`, `stdio` or `hand-edit` (a scheduled run counts only when it
  replays a recorded hand-edit confirmation). A submitter holding only
  `propose` gets a proposal filed. A submitter with no grants (a leaver) files
  nothing. The grants are read again at filing time by
  `athenaeum.access.filing_context`, capped at `write` and `propose`, carrying
  `replayed`, and callable only from `file_note`. A store's `publishing:` now
  also accepts `true` or `false` (athenaeum#3299).
- `athenaeum.access.xqueue` is the cross-store question queue (athenaeum#3302). When
  the deployment has an `access:` block with `detector: {read: true}`, a page pair the
  wiki dedup pass finds on two stores is queued as a question holding the two page
  references and no value, instead of being silently skipped. Only principals who can
  read both stores see it, under the stricter conditions of the two (host allow-list,
  client type, identity proof), every read is audited, and its activity goes to a log
  chain of its own. Readers of both can mark it handled. Holders of `manage-policy`
  can list the store pairs nobody can read together; the count of waiting unreadable
  questions is off unless `cross_queues: {report_unanswerable: true}`. An install with
  no `access:` block behaves exactly as before.
- `athenaeum doctor` now fails, naming the missing package and the install extra, when an enabled feature cannot import what it needs: an explicit `search_backend: vector` without `chromadb`, the witness ledger on without `athenaeum_witness`, a registered MCP server without `mcp`/`fastmcp`, or a `witness_hook_errors.jsonl` import failure newer than the last ledger write. Features that are off are skipped (athenaeum#3872).
- A CI job, `extras-resolve`, resolves each extra (`mcp`, `vector`, `witness`
  and the combined set) for Python 3.13, 3.14 and 3.15 and reports every
  (Python, extra) result in its job summary. It is not part of `CI Required`:
  a newer Python that fails is reported, not blocking. CONTRIBUTING.md and the
  install guide now state which Python each extra works on (athenaeum#3873).

- `athenaeum.access.allowed_providers(store, *more, universe=...)` returns the
  model providers a store's content may be sent to: its `llm` list, or every
  provider in `universe` when it has none, intersected across several stores.
  The librarian and every other routine that sends store content to a model
  (`_cmd_pending`, `_cmd_audit`, `_cmd_recompile`, `query_topics` and the rest)
  ask it for the store at the default location through
  `athenaeum.provider_gate.store_allowed_providers`: a step
  whose resolved provider is not allowed gets no client and is skipped, as with
  no API key, and no other provider is substituted. `build_llm_client` and
  `LLMClientCache.get_or_build` take an `allowed_providers` argument for this;
  the provider module imports no access code (athenaeum#3297).
- `athenaeum access migrate [--apply]` writes the first `access:` policy from
  today's settings without widening any read (athenaeum#3303). It reads
  `serve.audience`, each page's `access:` and `audience:`,
  `serve.auth.allowed_identities`, `serve.auth.allowed_clients` and each store's
  `_store/access.yaml`, and plans the block, the storage locations it needs and
  the page moves that fill them: each audience role becomes explicit grants to
  the mapped principals that hold it (no grant names a directory group, so the
  check can bound them), a restricted page moves to the location for its
  audience set, untagged pages in an audience-using install move to an owner-only
  `unclassified` location (never granted to an identity), open pages in an
  audience-using install move to a `shared` location so the default wiki is
  owner-only and a page compiled into it later is readable by no identity,
  emails map to registry principals only with `email_verified: true` (unmapped
  entries are reported), clients become `hosts:` (a read-only marker is not
  carried, and the plan warns when a declaration also gives a principal a right
  other than read), and store roles become grants. A storage location with `recallable: false` is granted to no
  identity and counted as unreadable today, a pin with no `allowed_identities` in the file bounds every
  declared principal, and an existing location named `main` is refused. A read-set checker proves for every known principal that the pages
  readable after are a subset of those readable before; `--apply` takes the
  run lock before it plans, refuses a plan that fails it, and re-reads the
  written config and the real page layout to check again, rolling back if any
  read widened. The audience pin is read from `athenaeum.yaml`: an
  `ATHENAEUM_AUDIENCE` naming other roles is refused, and when the file sets
  no pin but pages carry `audience:` tags or `serve.profile` is `remote`, the
  served audience is unknown, so identities are granted only the `shared`
  location and the check proves against the pages every audience reads. On a
  store with a `_store/access.yaml`, an allow-listed identity's read before
  is bounded by both the declaration and the pin, and every principal is when
  an allow-list entry could not be mapped. A `sub` maps only through
  the registry link in force now. A rollback removes an `athenaeum.yaml` the
  migration created, and the migration record is JSON. The default is
  a dry run that changes nothing. The old settings stay in place.
- Docs: the new guide `docs/guides/access-migration.md` describes the migration,
  what it maps, and what to provision afterwards (athenaeum#3303).
- `athenaeum.access.decide(ctx, right, resource)` answers an access question
  from a compiled policy and returns a `Decision` (`allowed`, `reason`,
  `grant`, `policy_version`), in the design's fixed order: policy validity,
  known and active principal, grants (before the resource is checked), agent
  intersected with its person, token-scope ceiling, store conditions (host,
  client type, `identity.min`), then acts needing a local channel. An act over
  `http` is refused with `act-channel`; an invalid policy leaves only the owner
  `read` and `manage-policy`; `no-grant` and `unknown-resource` both show as
  `not-permitted` in `Decision.public_reason`. It is a pure function and
  nothing calls it yet, so no behaviour changes (athenaeum#3289).
- Group directories resolve groups and active status from a configured source
  (athenaeum#3288). The new `athenaeum.access.directories` package has the
  built-in `static`, `oidc-claims`, `entra-graph`, `ldap` and `scim` directories
  behind `groups(key)` and `active(key)`, each returning a value or
  `DirectoryUnavailable`, selected by `access.directory.source` (`oidc` reads as
  `oidc-claims`) or the `athenaeum.group_directories` entry-point group.
  Results are cached for `cache_ttl` and a lookup fails closed once `max_offline`
  has passed; `oidc-claims` reads the token `groups` claim only when `exp - iat`
  is within `max_group_staleness` (default 15 minutes). A new
  `DirectoryConformanceTests` kit tests a third-party directory, and an optional
  `ldap` extra adds `ldap3` for the LDAP search helper. Nothing calls a
  directory yet.
- Identity providers are plug-ins selected in config (athenaeum#3287). The new
  `athenaeum.access.providers` registry holds the built-in `local` and `oidc`
  providers behind one `authenticate(evidence) -> Authenticated | None` method,
  accepts third-party providers through the `athenaeum.identity_providers`
  entry-point group or `register_provider`, and refuses to replace a built-in
  name. `access.identity.provider` picks one; unset, the choice is today's
  (`oidc` as a resource server, else `local`). `athenaeum.access.conformance`
  ships `ProviderConformanceTests`, a reusable kit a provider author subclasses.
  `athenaeum.identity_provider` stays as a shim over the registry. With no
  `access.identity` key the provider *name* chosen is unchanged. `create_server`
  now hands the provider the same loaded config that selected it (before, a
  server started without an explicit `config` gave `local` no config, so its
  `owner.asserter` fallback never saw the file).
  The `local` provider resolves to the installation identity when the
  installation has a key, so a stdio/CLI install with an installation key now
  resolves to `("install", <fingerprint>)` instead of the `owner.asserter` key.
  Selecting `local` while serving as an HTTP resource server is refused at
  startup (it ignores token claims; athenaeum#3289 tracks lifting this).
- `athenaeum resolve-handles` looks up many handles (for example email
  addresses) in one process. It reads one handle per line from `--file` or
  stdin and prints one JSON object per handle, in input order:
  `{"input": ..., "resolution": ...}`, where `resolution` is exactly what
  `athenaeum recall` prints for that handle alone, or `null` when the line is
  not handle-shaped. The contact index, the registry, the body-address sidecar
  and the entity index load once per invocation instead of once per handle.
  `--audience`, `--include-sensitive` and `--usage-class` behave as they do for
  `recall`, so withheld values stay redaction markers unless asked for. The
  library entry point is `athenaeum.identity_resolution.resolve_handles`
  (athenaeum#3786).
- `athenaeum.access.principals` evolves the writer registry into the principals
  registry, `principals.yaml` version 2: `people`, `services` (each with a required
  `owner`) and `installations` (`fingerprint`, `label`, `person`, `accepted_by`,
  `valid_from`, `revoked_at`). Identity keys add `("install", "SHA256:<base64>")` and
  `("ldap", base, uid)` to the existing `(iss, sub)` and Entra shapes. Links
  carry `valid_from`, and `PrincipalRegistry.resolve(key, at)` answers as of a time. A
  link added through `with_link` cannot start before now nor before an existing link
  for the key, so it never changes an earlier answer; a hand edit of the principals
  file is a local manage-identities act on the machine that holds the store and can
  change history. A version-1
  `writer-registry.yaml` is read and upgraded in memory; `athenaeum.writer_registry` is
  now a deprecated re-export shim. New `access.principals` config key and
  `ATHENAEUM_PRINCIPALS` env (the old writer-registry path keys still work as a
  fallback). The `iss` values `install` and `ldap` are reserved: a registry identity
  that claims one is refused at load, and a self-declared `asserter` with one never
  resolves. It labels and links only and never confers a right (athenaeum#3286).
- The access decision log (`athenaeum.access.audit`, athenaeum#3291): an append-only, hash-chained local ledger of access decisions (principal, right, resource, outcome, reason) that holds identifiers and vocabulary values only, never content. Writes, acts, refusals, break-glass, and vault and sensitive reads are always logged; other reads follow the store's `audit_reads`. A row that cannot be written raises `AuditUnwritable` so the caller denies. `athenaeum access log verify` names the seq where the chain first breaks (a row edited but left in canonical form shows at the row after it), `athenaeum access log export-head` and `export_head()` verify the chain before returning the head hash (`ChainBroken` when it does not verify), and `--chain` keeps a separate chain per cross-queue pair. Remote tool-call audit rows gain a `request_id` field.
- `athenaeum.access.compile_policy` parses and validates the deployment's
  `access:` block (schema version 2) into an immutable `Policy` with a
  `version_hash` that does not depend on key order. An invalid block raises
  `PolicyError` naming the key path; `approval.mode` accepts only
  `local-channels`. A missing block gives `Policy.single_owner()`, and
  `load_policy(config)` reads the block from the loaded config, never from a
  store. Nothing enforces it yet (athenaeum#3285).
- Every installation now has an Ed25519 key, made on first use with no configuration (`athenaeum init` creates it; a second init keeps it). Its `SHA256:` fingerprint is the installation id (athenaeum#3290). The key lives in a machine-local private file, never in a store; two first runs racing make one key. `athenaeum keys show` prints the fingerprint, `athenaeum keys rotate` writes a rotation record signed by both the old and the new key, and `athenaeum keys revoke --self` revokes the key locally. `cryptography` moves from the `signing` extra to a core dependency (the `signing` extra still installs).
- `athenaeum.access` is now a package. Its tier-0 `athenaeum.access.vocab`
  module holds the access module's closed vocabularies as string enums, each
  with a `VERSION`: `Right` (with `Right.ACTS`), `IdentityProof` (ordered by
  `rank()`), `Authorship` (unordered, with `Authorship.RESERVED`),
  `PrincipalKind`, `AsserterKind`, `Channel` and `Reason`. An unknown value
  raises `ValueError`, and no member compares with `<` or `>`. Nothing uses
  them yet. `athenaeum.access.can` is unchanged, and none of this is in
  `athenaeum.__all__` (athenaeum#3284).
- `athenaeum.sensitivity.email_matches`, `phone_matches` and
  `remove_matches`: the registry's definition of an email address and a
  phone number, for code that needs it without a class decision. A test now
  fails on an address or phone-number pattern written anywhere else in the
  package (athenaeum#3525).
- Eval harness: `scripts/replay_push_merge.py` replays frozen push rows
  through the current per-turn merge (FTS5 hits first, then vector hits) and
  through one variant that fuses the two legs with
  `reciprocal_rank_fusion` at the shipped hybrid-recall settings, then reports
  the pages each arm would push, their token counts, and the pages only one
  arm reaches. It calls no language model and writes only under its output
  directory; the live push is unchanged (athenaeum#3791).
- Eval harness: `scripts/replay_push_merge.py` now states the id form its
  input takes (`seen` and `delivered` are index filenames, not the uids most
  push-ledger ids are) and ships `build-rows`, which turns push-ledger rows into
  input rows, resolving uid, filename and subdirectory-filename ids against the
  index and counting those that match nothing or more than one page.
  `--diagnose-misses` gives each delivered page the baseline does not push again
  one of seven named reasons (`excluded_by_seen`, `cut_by_budget`,
  `cut_by_cap`, `below_floor`, `outside_window`, `absent_from_index`,
  `not_matched`) and puts the counts in `summary.json`; `--wiki` replays the
  parent names the live push puts in its bullets before the cap and budget
  (athenaeum#3838).
- Internal: `athenaeum.storage.free_or_matching_record_id(vault, base, value)`
  is the legacy routed-value writer's vault collision probe, moved into the
  storage package so that no code outside it reads a vault record. It returns
  the first record id that is free or already holds the value, never the
  stored value; record ids and written records are unchanged. It lives in the
  new `athenaeum.storage.vault_records` module with the record body parser,
  which `athenaeum.storage` now also exports as `value_from_vault_body`
  (athenaeum#3775).
- `athenaeum doctor` has a `storage_layout` row. It is a `FAIL` when
  `athenaeum storage migrate` has a pending step that finds something to move
  (a store `athenaeum run` refuses until it is migrated), and names the
  command to run. It is OK on a fresh store and on a migrated store, and it
  only reads: it never moves data or records the layout version. Before, a
  store with a legacy `_drops.jsonl` in the cache dir passed `doctor` while
  the nightly run was refused (athenaeum#3674).
- Docs: the memory-system research and design history is imported as
  historical notes under `docs/design-history/memory-strategy/`
  (athenaeum#3360), with an index page saying the documents predate the
  current design and are not maintained. One research note is omitted.
- Both deploy scripts now verify the install after every venv refresh
  (athenaeum#3871): all console scripts run on the same interpreter (compared
  after resolving symlinks, so `pip` on `bin/python3.13` and `athenaeum` on
  `bin/python` agree, and read through pip's `#!/bin/sh` exec trampoline for
  long or spaced venv paths), each module
  the configured extras provide (`mcp`, `chromadb`, `athenaeum_witness`)
  imports under it, and `athenaeum --version` runs. A failure exits non-zero
  naming the script or module. The check is shared in
  `scripts/lib/deploy-verify.sh` and also gates the interpreter-change rebuild. When the check fails after an in-place
  refresh (a kept or a fresh venv), the guard and `deploy-sync.sh` rebuild the
  venv once on the interpreter its `bin/python` runs on (the `sys._base_executable`
  that interpreter reports, else the target of the `bin/python` symlink; this
  can differ from the Python `pyvenv.cfg` names), because an in-place
  `pip install -e` never rewrites pip's own shebang or those of dependencies
  it skips; only if that rebuild fails too do they stop, with the previous
  venv put back and manual rebuild commands in the message. The check also
  requires the interpreter to be the venv's own and reads pip's unquoted
  exec trampoline (long paths without spaces).
- Docs: a new glossary, `docs/glossary.md`, picks one term for each concept the README and guides named several ways (knowledge directory, nightly run, per-turn recall), qualifies words that meant several things (compile tier, reasoning tier, sidecar file), and lists the retired synonyms. The README and guides now use those terms, and `scripts/check_glossary_terms.py` fails when a retired term comes back (athenaeum#3394).

### Fixed

- Vector search works again on a fresh `pip install athenaeum[vector]` (athenaeum#4012). `tokenizers` 1.0.0 removed `Tokenizer.enable_truncation`, which chromadb's default MiniLM embedder calls on every embed, and chromadb does not cap `tokenizers`; so a fresh install pulled 1.0.0 and every embed raised. The `vector` extra now caps `tokenizers` below 1.0.
- The field-correction phase no longer falls further behind each night (athenaeum#3995). Resolving an `email` handle, and reading a routed field's contact record by uid, each scanned the whole contacts surface once per correction record, so a near-cap batch took minutes on a large store and every later batch was carried over. The phase now builds one index per surface for the run and keeps it in step with its own writes. Batches are also ordered round-robin across `raw/<source>/` folders (oldest first within each), so one source's backlog no longer delays the others, and a WARNING prefixed `librarian-corrections-backlog-growing` names a carried-over count that has grown on three consecutive runs.
- The corrections stage now retries parked records after this run's fresh batches instead of before them. A parked email-handle retry scans the whole corpus, and run first it could use the stage's entire runtime share (`librarian.corrections.runtime_share`) on every run, so every new allowlisted batch was carried over and none applied. Batches already carried over need no manual step: they are picked up in order on the next runs, within `max_records_per_run` (athenaeum#3897).
- Approving a fold between two pages that share a name no longer tombstones the page chosen as canonical (athenaeum#4043). When a source page shared the canonical page's slug, approve folded into whichever of the two sorted first, so a source with a lower uid prefix, or a source that was the bare-slug file, was kept and the canonical page became the tombstone. `decisions propose-fold` and fold questions answered through `ingest-answers` now key such a fold on the canonical page's filename stem, and refuse when the stem does not identify it. Approving a proposal queued before this fix that would fold into one of its own sources now refuses with `fold_target_is_source` and changes nothing; reject it and propose the fold again.
- The MCP `remember` tool no longer masks a failing value-routing import with
  `UnboundLocalError` (athenaeum#3878). The import of `SensitivityRoutingError`
  sat inside the `try` whose handler named it. It now runs first, and a failure
  returns `Error: value routing unavailable, nothing was written: <reason>` and
  writes nothing. The same shape in `recall`'s off-corpus step is fixed too. A test guards `src/athenaeum/` against importing an exception
  inside the `try` that catches it.

- The configuration reference now lists `llm.provider`, `librarian.max_api_calls`, `librarian.max_files`, `librarian.batch_mode`, `librarian.cluster_threshold`, `librarian.type_gate_allowed_types`, `librarian.type_gate_excluded_keys`, `librarian.create_name_escalate_max_chars`, `decisions.notify` and `auto_recall`: each is now read through a resolver in `athenaeum.config` with its previous default and behaviour, and a test fails on a new configuration key read outside one (athenaeum#3388).
- The deploy venv refresh no longer switches a working deploy to a newer Python
  that cannot install the extras (athenaeum#3870). `scripts/deploy-guard.sh`
  and `scripts/deploy-sync.sh` keep the interpreter the venv was built with
  unless it no longer satisfies `requires-python`. A change parks the old venv
  as `.venv.old`, builds the new one at `.venv`, installs the extras and
  checks it; on any failure the old venv is put back and the script exits
  non-zero with the reason, and a `.venv.old` left by an interrupted rebuild is
  restored on the next run. Every step that changes the deploy venv (the
  guard's reconcile, install, check, stamp and metadata refresh; the rebuild;
  deploy-sync's restore and reinstall) runs under a `.venv.lock` directory
  that records each process doing the work (the script, the rebuild and every
  pip it starts) with its start time. While any of them is alive, another run
  leaves `.venv` and `.venv.old` alone and exits non-zero naming the holder
  PID and the manual remedy (`rm -rf <deploy>/.venv.lock`), so killing only
  the top-level script never lets a later run undo a rebuild still in flight.
  A lock whose recorded processes are all gone (or whose PIDs were reused) is
  cleared as stale; start times are compared as `ps` prints them under
  `LC_ALL=C TZ=UTC`, so runs under different locales or time zones agree. One
  narrow race is accepted: two runs judging the same stale lock at the same
  instant can let the later one rename away a lock the earlier one just took. During a rebuild `.venv` is the half-built tree, so hooks
  and lazy imports that run in that window can fail. `.venv.old/` and
  `.venv.lock` are git-ignored. Both install through `.venv/bin/python -m pip`,
  and no path runs `-m venv` over an existing venv. The shared logic lives in
  `scripts/lib/deploy-venv.sh`.
- A store opened for a block of writes is now closed explicitly instead of by a full garbage collection (athenaeum#4070). `open_store_scope` and the decay sweep's undo-copy step ended with `gc.collect()`, which cost about 2 seconds per librarian run in a large process and more than doubled CI time. `athenaeum.storage.close_facade(store)` removes the store from the open stores at once, also when the block raises; a closed store is gated exactly as a dropped one was, and neither step collects any more.

### Security

- One access module decides every read, write and act, and the mechanisms it replaces (the audience read filter, writer-identity enforcement, asserter-grant ranking) are removed; a lint fails on any authorization decision outside `src/athenaeum/access/` (athenaeum#3305). See the `### Removed` and `### Changed` entries.
- Acts that approve an answer (`resolve_question`, `resolve_merge`, `review_audit_item`) are accepted only from a local channel and an actor who holds `approve`, and are no longer served by any HTTP process (athenaeum#3295).
- A shared deployment refuses to start without an `access:` policy and an explicit `access.contact_details` choice (athenaeum#3304), and store conditions (allowed hosts and client type) are enforced over HTTP (athenaeum#3297).
- On a multi-principal install a remote claim of `user` or `witnessed` no longer ranks at tier 1 on its own word (athenaeum#3294), and a memory can no longer win an automatic supersession by listing a grant it gave itself (athenaeum#3305).
- A write of store content with no open store is refused with `UnboundStoreWrite` instead of being stored unscreened (athenaeum#3646), and an erasure-class write with no off-corpus location is refused instead of landing in the corpus (athenaeum#3526).
- Access decisions are written to a content-free, hash-chained local log before data returns (athenaeum#3291); separately held stores sign records on write and verify them on arrival (athenaeum#3300); and a new writer to a shared store is announced with its full fingerprint and accepted deliberately, while a key seen in use in two places has its new items held (athenaeum#3301).
- `athenaeum access migrate` now refuses an audience-using install in which one vault
  location holds sensitivity classes whose `read_policy` differs (a different
  `audience`, or `open` or no read policy against an audience), naming the location and the classes. The
  new policy grants per storage location and has no class-level read check, so deleting
  the audience pin would have made every class in that location readable by anyone
  granted it. `docs/guides/access-migration.md` says what to do before deleting the pin
  (athenaeum#4013)

## [0.35.0] - 2026-12-10

**Summary.** 0.35.0 has one theme: decisions reach you in the session.
When the decision queue holds something that needs you, a `SessionStart`
hook adds a one-line note to the session's context (read by the model, not
shown as a banner), the bundled `resolve-decisions` skill asks
the decisions in Claude Code's question UI, and the new
`athenaeum decisions review` does the same in a terminal (athenaeum#2532).
Each answer is recorded with what was shown and the channel it came through.
It is a MINOR release because it adds a command (`athenaeum decisions review`),
a hook mode (`athenaeum-claude-hook --session-start`) and a bundled skill, and
removes the old pending-questions hook script. `athenaeum.__all__` does not
change.

For most users:

- Upgrade step you cannot skip: none, unless your Claude Code `settings.json`
  wires `examples/claude-code/pending-questions-surface.sh`. That script is
  removed, so replace its `SessionStart` entry with
  `athenaeum-claude-hook --session-start` (step 2).
- Breaking changes: none to the Python API or the CLI. The example
  `pending-questions-surface.sh` hook and the repo's `resolve-questions` skill
  are removed, and the `ATHENAEUM_PQ_SNOOZE_HOURS` and
  `ATHENAEUM_PQ_HOOK_DEBUG` settings they read are no longer read by anything.
  The removed-key notices for the 15 keys removed in 0.33.0 expire, so a
  config that still sets one is no longer warned about it (step 4).
- Behaviour changes: with the new `SessionStart` entry wired (the example
  `settings-snippet.json` and the example plugin's `hooks.json` now wire it),
  a session that starts while a decision needs you gets one line of context
  naming how many, by type; otherwise nothing is added. The hook reads the
  persisted queue, makes no model call, and never blocks the session.
- Security: no change in this release affects security.

**Upgrading from 0.34.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If your `settings.json` runs `pending-questions-surface.sh`, replace that
   `SessionStart` command with
   `athenaeum-claude-hook --session-start 2>/dev/null || true` (see
   `examples/claude-code/settings-snippet.json`), and unset
   `ATHENAEUM_PQ_SNOOZE_HOURS` and `ATHENAEUM_PQ_HOOK_DEBUG`.
3. If you used the `resolve-questions` skill, use the bundled
   `resolve-decisions` skill instead. It ships inside the package under
   `athenaeum/skills/resolve-decisions/`.
4. Run `athenaeum doctor` before upgrading if you have not since 0.33.0: any
   key its `removed_config_keys` row names under 0.34.0 and that the 0.35.0
   `### Removed` list includes will be ignored silently from now on, so
   delete it from `athenaeum.yaml`.

### Removed

- The removed-key notices for the 15 configuration keys removed in 0.33.0,
  whose two-minor notice window ends with this release (CONTRIBUTING.md
  "Removed-key notices expire"): `librarian.comparator_enabled`,
  `librarian.ingestion_gate_enabled`,
  `librarian.section_scoped_merge_enabled`,
  `librarian.page_recompile.merge_near_duplicates`,
  `librarian.dimensions_registry_epoch`, `librarian.dimensions_tree_epoch`,
  `librarian.min_merge_mean_similarity`,
  `librarian.receipt_anchor.anchor_interval_minutes`,
  `librarian.verdict_epoch_batch_interval_days`,
  `librarian.compatible_recheck_days`, `librarian.compatible_recheck_writes`,
  `librarian.sibling_widening_budget`,
  `librarian.sibling_widening_min_similarity`,
  `librarian.sibling_widening_classes` and
  `librarian.policy_pack_edit_proposals_enabled`. A config that still sets one
  loads as before, but `athenaeum run`, `athenaeum doctor` and the deploy
  guard's config check no longer name it (athenaeum#3685).
- `examples/claude-code/pending-questions-surface.sh` and the repo's
  `resolve-questions` skill, which read the retired `_pending_questions.md`
  flow and a snooze file. The `ATHENAEUM_PQ_SNOOZE_HOURS` and
  `ATHENAEUM_PQ_HOOK_DEBUG` settings go with them. If your `settings.json`
  wires the script, replace it with `athenaeum-claude-hook --session-start`
  (athenaeum#2532).

### Added

- `athenaeum-claude-hook --session-start` (or a `SessionStart` payload) puts
  the decision queue's one-line headline into the session as context when a
  decision needs you, and prints nothing otherwise. It reads the persisted
  queue, makes no model call, and never blocks a session (athenaeum#2532).
- The bundled `resolve-decisions` skill, which asks the queue's actionable
  decisions in Claude Code's question UI, up to four per round with the
  recommended option first, and records each answer with what was shown and
  the channel (athenaeum#2532).
- `athenaeum decisions review`, an interactive terminal loop over the same
  decisions with numbered options, recommended first, plus skip and quit. It
  needs a terminal on stdin and exits 2 otherwise (athenaeum#2532).

### Fixed

- The example Claude Code plugin's decision-queue `SessionStart` entry now
  runs `athenaeum-claude-hook --session-start` through `hooks/launcher.sh`,
  from the same pinned release the plugin's MCP server uses. It used to look
  the command up on `PATH`, which a uv-only plugin install does not populate,
  so the decision notice never appeared (athenaeum#3768).

## [0.34.0] - 2026-12-09

**Summary.** 0.34.0 has three themes. The first is the intake contract: raw
files are the only way into athenaeum, and a producer needs no engine code to
write them (athenaeum#3314). The second is the witness split: the witness
ledger moves out of the wheel into the separate `athenaeum-witness`
distribution, with a new record format (athenaeum#3307). The third is the undo
window: every operation that removes or replaces content now keeps an undo
copy for a configurable window, on every storage medium (athenaeum#3617). For
the intake contract, the adapter contract now states the whole file shape and
versions it, the new `athenaeum intake check` says whether a producer's files
will be recognised, `athenaeum recall --json` lets a producer read back
without opening the wiki, and two standard-library example adapters show the
pattern. It is a MINOR release because it adds commands (`athenaeum intake check`,
`athenaeum fold-migrate`, `athenaeum measure push-floor-sweep`) and a
`recall --json` flag, removes the in-tree witness package, and carries four
breaking changes. `athenaeum.__all__` does not change.

For most users:

- Upgrade step you cannot skip: none for a store that does not use the
  witness ledger. If you use it, install the extra
  (`pip install "athenaeum[witness]"`) and follow step 2 below, or the
  witness features report themselves unavailable. Every store should review
  `librarian.undo_window_days` (step 5): the undo area is on by default and
  keeps a copy of removed content, including raw files a drop quarantines,
  readable in the cache dir's private `undo/` directory for 7 days.
- Breaking changes: four entries are marked `**BREAKING:**`, all in the
  witness ledger, and each has a step below. (1) The witness package is no
  longer inside the athenaeum wheel; it comes from the `witness` extra
  (athenaeum#3307). (2) It was renamed with no bridge: `import promptwitness`
  fails, the `PROMPTWITNESS_*` environment variables are no longer read, and
  an existing ledger is not moved to the new state directory. (3) RFC 3161
  timestamping is removed, and a config that lists the `rfc3161` anchor
  adapter fails to load. (4) Witness record format v2 renames the strength
  vocabulary, and `librarian.witness.keys` now enrols device keys; an entry
  with an old strength name is dropped with a warning. Six more changes can
  break a caller that relies on the old behaviour, and each has a step below:
  every on/off environment variable is read by one rule, so `AUTO_RECALL=1`
  now keeps recall on, any other unrecognised value is ignored with a
  warning, and an empty `ATHENAEUM_RECALL_HYBRID`, `ATHENAEUM_BATCH_MODE` or
  `ATHENAEUM_RESOLVE_AUTO_APPLY` now means off (step 3); a merge fold strips
  the folded page's body out of the wiki into the undo area (step 6);
  `intake check --json` reports finding `unsupported-version` in place of
  `batch-schema-version-unknown` (step 7); `librarian.scope_aware_recall_enabled`
  is no longer read, and `athenaeum push-metrics scope-passed`, which no
  release shipped, is removed with it (step 8); `athenaeum decisions` with no
  subcommand lists and exits 0 instead of exiting 2 (step 9); and a
  `push-metrics tail --json` row can now carry `record_type: skip` (step 9).
- Behaviour changes: removed and replaced content (retire, field-correction
  retire, shape-rules raw removal, processed raw files, the decay sweep,
  recompile pre-images and drop quarantine) is copied to an undo area under
  the cache dir first, kept for `librarian.undo_window_days` (default 7), and
  the "refuse without git" gates in retire and the decay sweep are gone
  (athenaeum#3618); a merge fold strips the folded page's body to that undo
  area, and the new `athenaeum fold-migrate` strips existing ones
  (athenaeum#3619); a raw file that declares an intake format version other
  than `1` is set aside instead of compiled (athenaeum#3316); every on/off
  environment variable is read by one rule, so `AUTO_RECALL=1` now keeps
  recall on and an unrecognised value is ignored with a warning
  (athenaeum#3376); with signal mining on, dimension proposals and the
  threshold drafters each need their own switch (athenaeum#3647); and
  `athenaeum decisions` with no subcommand lists instead of exiting 2
  (athenaeum#3387).
- Security-relevant: removed content now stays readable in the cache dir's
  private `undo/` directory until the undo window passes (athenaeum#3617,
  athenaeum#3618); a witness line is signed by a per-session key certified by
  an enrolled device key (athenaeum#3307); `athenaeum viewer --json` resolves
  auto-memory ids only inside their scope folder and follows a symlinked scope
  folder only when `storage.intake_roots` declares it (athenaeum#3730); and
  the exact tool list `serve --profile remote` serves is pinned by a test
  (athenaeum#3691). See `### Security`.

It also ships four measurement reports; none changes behaviour.

**Upgrading from 0.33.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If you use the witness ledger: install `pip install "athenaeum[witness]"`
   (this build pins `athenaeum-witness` 0.2.0rc1); rename every
   `PROMPTWITNESS_*` environment variable to its `ATHENAEUM_WITNESS_*` name;
   move `~/.local/state/promptwitness/` to `~/.local/state/athenaeum-witness/`
   (or under `$XDG_STATE_HOME`) by hand if you want to keep its history;
   re-enrol `librarian.witness.keys` with device keys and the new strength
   names (`none`, `file`, `keychain`, `hardware`); and delete `rfc3161` from
   `librarian.receipt_anchor.adapters` and `librarian.receipt_anchor.rfc3161_url`.
   Code that imports `promptwitness` must import `athenaeum_witness` and use
   its `__all__`.
3. Check every on/off `ATHENAEUM_*` environment variable you set (and
   `AUTO_RECALL`, `OP_TOKEN_PREFER_ENV`, `KNOWLEDGE_REBUILD_SETSID`): only
   `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off` or empty are read; any
   other value is now ignored with a warning, and `ATHENAEUM_RECALL_HYBRID`,
   `ATHENAEUM_BATCH_MODE` and `ATHENAEUM_RESOLVE_AUTO_APPLY` set to an empty
   value now mean off.
4. If signal mining is on and you want dimension proposals or the
   auto-apply and attribution threshold drafters, set
   `librarian.dimension_proposals.enabled: true` (and
   `librarian.dimension_proposals.dry_run: false` to have them written) and
   `librarian.auto_apply_proposals.enabled: true`.
5. Set `librarian.undo_window_days` (or `ATHENAEUM_UNDO_WINDOW_DAYS`) if 7
   days is not the right window for undo copies. `athenaeum drops restore` and
   `athenaeum recompile undo` restore from the undo area within it; past it,
   recover through your storage medium.
6. Run `athenaeum fold-migrate` (a dry run that prints a fingerprint), then
   `athenaeum fold-migrate --apply --fingerprint <fingerprint>` to move the
   bodies of existing folded pages and archived merge drafts into the undo
   area. Code that read a folded page's body from the wiki must read the undo
   entry or the storage medium instead.
7. If you write an adapter: drop any `athenaeum` import, check its output with
   `athenaeum intake check`, and read back through `athenaeum recall --json`
   or MCP instead of opening wiki files (see the adapter contract). A
   consumer of `intake check --json` must read finding `unsupported-version`
   in place of `batch-schema-version-unknown`.
8. Delete `librarian.scope_aware_recall_enabled` (and unset
   `ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED`), and delete a `backing_store:
   markdown` line from a `storage.adapters` entry that also sets `backend`.
9. In scripts: `athenaeum decisions` with no subcommand now lists and exits
   0, and a `push-metrics tail --json` consumer must check `record_type`,
   which can now be `skip`. The deploy scripts' default
   `ATHENAEUM_DEPLOY_EXTRAS` now includes `witness`.


### Removed

- **Scope-aware recall is removed** (athenaeum#3742). The filter that narrowed `recall` results to pages whose `claimed_scope` contained a caller's scope is gone, and recall relies on search ranking alone. No caller could reach it: the `recall` MCP tool never took a scope argument, so with the default configuration results are unchanged. `librarian.scope_aware_recall_enabled` and `ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED` are no longer read; a configuration or environment that still sets them loads as before and gets a removed-key notice. The `claimed_scope` page field, the `scope` dimension and the `refines:` edges the comparator writes are unchanged.
- The unreleased `claimed_scope_passed` push-ledger field and `athenaeum push-metrics scope-passed` are removed with it (athenaeum#3742). Ledger rows that already carry the field still read without error, and `push-metrics tail --json` still passes it through.
- **BREAKING:** the witness ledger package is no longer inside the athenaeum wheel (athenaeum#3307). It is the separate `athenaeum-witness` distribution (import `athenaeum_witness`), installed with the `witness` extra: `pip install "athenaeum[witness]"`. `witness-sign` and `witness-anchor` remain as aliases of `witness`. The `promptwitness` command is gone; the `athenaeum-witness` command now comes from that dependency. Upgrading with pip or uv removes the old in-tree `promptwitness` package (checked by the new `witness-upgrade` CI job). This build pins `athenaeum-witness` 0.2.0rc1.
- **BREAKING:** the witness package was renamed with no bridge (athenaeum#3307). `import promptwitness` fails, and the `PROMPTWITNESS_*` environment variables are no longer read: use the `ATHENAEUM_WITNESS_*` names (`ATHENAEUM_WITNESS_DIR`, `ATHENAEUM_WITNESS_KEY_PROVIDER`, `ATHENAEUM_WITNESS_OTS_BLOCK_SOURCE` and the rest). The ledger now lives under `~/.local/state/athenaeum-witness/` (or `$XDG_STATE_HOME/athenaeum-witness/`). An existing ledger under `~/.local/state/promptwitness/` is not migrated: move it there by hand to keep its history.
- **BREAKING:** RFC 3161 timestamping is removed (athenaeum#3307). `rfc3161` is no longer an accepted `librarian.receipt_anchor.adapters` entry (a config that lists it now fails with the unknown-adapter error) and `librarian.receipt_anchor.rfc3161_url` is no longer read. OpenTimestamps and the local clock remain.
- A configuration that still sets one of eleven long-removed keys no longer gets a removed-key notice from `athenaeum doctor`, `athenaeum run`, the config load or `--config-check` (athenaeum#3383); the key is ignored, as it has been since the release that removed it. They are `librarian.merge_worthiness_gate_enabled`, `librarian.deprecated_cli_surfaces_enabled`, `librarian.relatedness_writer`, `librarian.delta.enabled`, `librarian.delta.live_client`, `librarian.name_collision_scan`, `librarian.qualified_name_scan`, `librarian.retention`, `librarian.page_split_proposals.heterogeneity_threshold`, `resolve.model` and `contradiction.resolved_similarity_threshold`, all removed in 0.24.0 or earlier. A notice is now deleted two minor releases after the release that removed its key; `serve.excluded_fields`, `storage.excluded_fields`, `storage.excluded_read_mapping` and `librarian.corrections.sensitive_fields` are exempt, because ignoring a stale copy of them would silently change what a reader can see.
- Four names that only tests used are gone from where they were re-exported (athenaeum#3383): `athenaeum._retry.TRANSIENT_ERRORS` (a live view over the retry registry; `_current_transient_types()` is the function behind it), `athenaeum.librarian.AUTO_MEMORY_FILE_RE` and `athenaeum.librarian.RAW_FILE_RE` (import them from `athenaeum.intake`) and `athenaeum.tiers.DEFAULT_CLASSIFY_MODEL` (import it from `athenaeum.config`). None is in the package root's `__all__`, so no documented import changes.
- Internal definitions that nothing referenced are gone (athenaeum#3382). None is in the package root's `__all__` or has a CLI command, config key or MCP tool behind it, so no workflow changes; code that imports them from an internal module will fail on import. Functions: `ephemeral.classify_ephemeral_page`, `_lint.lint_untyped_memory_class`, `transcript_receipts.verify_seals`, `corrections.resolve_description_refs`, `corrections.save_parked_corrections`, `corrections.default_parked_corrections_path`, `note_corrections.default_note_corrections_ledger_path`, `raw_screening.history_is_none`. Classes and constants: `decision_answers.DecisionType`, `batch.RECONCILE_REASONS`, `rules.TERMINAL_DISPOSITIONS`, `intake_decision.REASONS`, `follow_through.CLASS_OPENED_WITHOUT_PUSH`, `decision_notify.DEFAULT_DAILY_AT`, `decision_framing.STATE_STALE`, `serve_auth.JWKS_SOURCES`, `retire_tombstone.MODE_ARCHIVE` and `MODE_TOMBSTONE`, `run_summary_log.REFUSAL_ALERT_PREFIX`, `models.SURFACE_TIER0_PASSTHROUGH` and `SURFACE_TIER1_PROGRAMMATIC_MATCH`, `intake.PERSON_ATTRIBUTION_JSONL_SHAPE_SAMPLE_LINES`, `tiers.UNTYPED_PAGES_ARE_KEPT`, and four private constants.

### Changed

- **BREAKING:** witness record format v2 (athenaeum#3307). A witness line is signed by a per-session key whose certificate the device key signs, and the strength it claims is the certificate's storage tier. The strength vocabulary is now `none`, `file`, `keychain`, `hardware` (was `none`, `software-file`, `os-keystore`, `hardware-nonexportable`, `hardware-presence`) in `librarian.witness.keys`, in receipts' `witness_strength` / `witness_strength_verified` and in the trust graph. `librarian.witness.keys` now enrols DEVICE keys (the key id is the device key's, the public key is its raw Ed25519 key, `strength` is the tier it was enrolled at); an entry with an old strength name is dropped with a warning. Receipts written before this release keep the old names and read as no attestation; they named the old ledger, which this release no longer reads, so they would not count anyway. A line verifies when its certificate was signed by an enrolled device key at a tier at least the one it claims.
- **Behaviour change:** every operation that removes or replaces content now copies it to the shared undo area first, on every storage medium (athenaeum#3618). That covers the retire pass, field-correction batch retire (the held-batch path included), shape-rules raw removal, the librarian's removal of a processed raw file (a raw held out of commits is copied, never committed and never refused), the decay sweep and `retire-pages`, the page-recompile apply pre-image, and drop quarantine. The "refuse without git" gates in retire and the decay sweep are gone: a git store still gets its snapshot commits, while a synced-folder or plain-directory store is no longer blocked. If the undo copy cannot be written, the content stays where it is. `athenaeum drops restore` and `athenaeum recompile undo` restore from the undo area within the window (`librarian.undo_window_days`, default 7 days). Older drops are still read from the store's quarantine and the drop ledger excerpt, and older recompile rows from git. Drop quarantine (`librarian.drop_action: quarantine`) now writes to the undo area instead of the store's quarantine; `drops restore` gained `--cache-dir`. Past the window, recovery is through the storage medium.
- A merge fold now leaves only the redirect stub in the wiki, and an archived merge block keeps no draft body (athenaeum#3619). Before the stub is written, each folded-away page is copied to the shared undo area on every storage medium (git, synced folder, plain directory); the stub keeps `status: folded`, `folded_into`, the page's other frontmatter and a new `fold_body_undo` key naming the entry, with an empty body. A fold whose undo copy cannot be written is refused with `fold_undo_unwritable` and changes nothing. `athenaeum decisions unfold PAGE --apply` writes the body back from the undo area within `librarian.undo_window_days` (default 7 days); after that it refuses, names the window and says to recover through the storage medium, and never restores an empty page. Resolved and retired merge blocks written to `_pending_merges_archive.md` lose their `**Draft**:` body; the decision fields are unchanged. The pending-questions archive holds no draft body and is unchanged. New command `athenaeum fold-migrate` migrates what already exists: a dry run (the default) lists every tombstone body and archived draft it would strip, with counts, and prints a fingerprint; `--apply --fingerprint <fingerprint>` copies each body to the undo area, then strips it, and refuses if no dry run of the store as it now is came first or if the undo area cannot be written; `--restore` writes the stripped bodies back from the undo area within the window. A source-page edit that lands during a fold is kept in a second undo copy. A fold is still refused on a store that is not a git repository (`no_git_repo`), because the canonical page overwrite and the link rewrite are still recovered through git. Code that read a folded page's body from the wiki must read the undo entry or the storage medium instead.
- A raw file that declares a format version this build does not accept is now set aside instead of compiled (athenaeum#3316). A prose `.md` may carry `intake_format: <int>` in frontmatter (absent means `1`); a corrections batch declares `schema_version` on its first line. A file of either shape whose declared version is not accepted (only `1` is) stays on disk untouched, is not compiled, is left out of the work list, the backlog count and `athenaeum status`, and is counted as `unsupported_format` (with its file name) in the run summary on every run until it is removed or rewritten. A batch with an unaccepted `schema_version` used to be compiled as prose; a batch header that fails for any other reason still is. `intake_format` is dropped from compiled pages, and no other frontmatter key is.
- `athenaeum intake check` reports a file with an unaccepted version as shape `unsupported-version`, finding `unsupported-version` (replacing `batch-schema-version-unknown`).
- Every on/off environment variable is now read by one rule (athenaeum#3376): `1`/`true`/`yes`/`on` is on, `0`/`false`/`no`/`off` or empty is off, unset uses the default, and any other value logs one warning naming the variable and is ignored (the next source, then the default, decides). Accepted values changed for these variables. `AUTO_RECALL`: was exactly `true`, so `1`, `yes` and `on` turned recall off; now they keep it on, and an unrecognized value no longer turns it off. `ATHENAEUM_WITNESS_LEDGER_ENABLED`: the hook accepted only `true` while the nightly run accepted `1` too; both now take the full rule. `ATHENAEUM_SPEND_LEDGER_ENABLED`, `ATHENAEUM_PUSH_METRICS_ENABLED`, `ATHENAEUM_PUSH_RECORD_QUERY_TERMS` and `ATHENAEUM_DROP_LOG`: any value that was not falsy used to be on (`maybe` was on); an unrecognized value is now ignored with a warning. `ATHENAEUM_ATTRIBUTION_ESCALATE`, `ATHENAEUM_REASONING_TIER_AUDITING_ENABLED`, `ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED`, `ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED`, `ATHENAEUM_PUSH_CONTEXT_CARRYOVER`, `ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH`, `ATHENAEUM_RULE_PROPOSALS_ENABLED`, `ATHENAEUM_VERDICT_LEDGER_ENABLED`, `ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED`, `ATHENAEUM_WRITER_IDENTITY_ENFORCED`, `ATHENAEUM_SIGNAL_MINING_ENABLED`, `ATHENAEUM_SIGNAL_MINING_DRY_RUN`, `ATHENAEUM_DIMENSION_PROPOSALS_ENABLED`, `ATHENAEUM_DIMENSION_PROPOSALS_DRY_RUN`, `ATHENAEUM_OFF_CORPUS_ENABLED`, `ATHENAEUM_AUTO_SUPERSESSION_ENABLED`, `ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED` and `ATHENAEUM_WITNESS_ATTESTATION_ENABLED`: an unrecognized value used to read as off and override the yaml value; it is now ignored with a warning. `ATHENAEUM_RECALL_HYBRID`, `ATHENAEUM_BATCH_MODE` and `ATHENAEUM_RESOLVE_AUTO_APPLY`: an empty value was ignored and is now off; `ATHENAEUM_RESOLVE_AUTO_APPLY` also gains `on`/`off`. The decision-provider redact-outbound variables gain `on`/`off` (still an error on an unrecognized value). `ATHENAEUM_SENSITIVITY_ROUTING_ENABLED` was exactly `true`/`false`; it now takes the full rule and still errors on an unrecognized value. `ATHENAEUM_GIT_HOOKS_AND_SIGNING` takes the same values as before and still errors on an unrecognized value; only the message text changed. `OP_TOKEN_PREFER_ENV` and `KNOWLEDGE_REBUILD_SETSID` were exactly `1`; they now take the full rule. `ATHENAEUM_DISABLED` and `ATHENAEUM_SERVE_SENSITIVE_READS` keep their own vocabularies.
- **Behaviour change for anyone with signal mining on:** each self-improvement proposal feature now needs its own switch (athenaeum#3647). `librarian.signal_mining.enabled` stays the master switch, and with it off none of the features it hosts runs. Dimension (topic) proposals were drafted whenever signal mining was on; they now also need `librarian.dimension_proposals.enabled: true` (env `ATHENAEUM_DIMENSION_PROPOSALS_ENABLED`, default off), and `librarian.dimension_proposals.dry_run` (default on) is now honoured, OR'd with the run's dry run and `librarian.signal_mining.dry_run`. The auto-apply-threshold and attribution-threshold drafters were run whenever signal mining was on; they now also need the new `librarian.auto_apply_proposals.enabled: true` (env `ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED`, default off). With a switch off, that feature's ledger is not written. To restore the old behaviour, turn both switches on and set `librarian.dimension_proposals.dry_run: false` (it defaults on, so with only the switch on, dimension proposals are listed in the run summary but not written).
- `athenaeum decisions` with no subcommand now behaves as `athenaeum decisions list` with default options and exits 0, instead of printing a usage line and exiting 2 (athenaeum#3387). An unknown subcommand is still a usage error.
- athenaeum now uses only the public API of the witness package (`athenaeum_witness.__all__`; athenaeum#3307, athenaeum#3308). The `UserPromptSubmit` hook records through `record_turn` and starts the periodic anchor through `open_ledger().spawn_anchor_if_due(...)`; SessionEnd closes the session through `close_session`. When the package is not installed, the hook logs that to `witness_hook_errors.jsonl` at most once per UTC day instead of on every prompt.
- **Receipt partitions are anchored by the nightly pass only** (athenaeum#3307). SessionEnd anchors the witness chain head and no longer anchors receipt partitions. The nightly pass timestamps each changed partition with the package's `timestamp_digest` and stores the attestations, OpenTimestamps proof included, in the receipt anchor record; it no longer writes them as witness-ledger lines or imports them from the ledger. A record written before this release names a proof file in the old ledger directory instead of carrying the proof; `AnchoringSealer.verify` reports such an attestation as `proof-not-stored` and does not count it either way. A receipt partition's pending OpenTimestamps attestation is not upgraded by this release (the witness package's public API offers no upgrade outside a ledger); the witness chain head's attestations still are.
- A `storage.adapters` entry that sets `backend` and also `backing_store: markdown` now logs a warning once per process when the configuration is read, saying the `backing_store` line is redundant and can be deleted: with `backend` set, `backing_store` already defaults to `markdown` (athenaeum#3663). athenaeum does not edit `athenaeum.yaml`. No other `backing_store` value warns: with no `backend`, the store backend is chosen when the store is opened, so there is no fixed equivalent; `wiki-markdown` names a different adapter value; and a registered implementation has no `backend` equivalent. No `storage migrate` step is added.
- The `athenaeum storage migrate` ledger steps share one append-only merge helper module, `athenaeum.migrate_ledger_merge`, instead of two copied sets of line-merge helpers (athenaeum#3679). The raise-ledger and sweep/provenance/redaction steps use it, and the drop-ledger step reuses its store-read and append pieces. No behaviour change.
- Internal refactor, no user-visible change (athenaeum#3385): the UTC-timestamp renderer and ISO parsers, the proposals-ledger id helpers, the CLI `--path`/`--json` flags, the `config.env` line parser, the classify-model lookup and the measurement-report version stamp each have one implementation instead of per-module copies. A new test fails when the same function body appears in three or more modules.
- `athenaeum storage migrate` now prints the knowledge root and the cache dir it takes data from as its first two lines, in a dry run and in `--apply` before anything moves (athenaeum#3678). The cache dir is one per machine, shared by every knowledge root, so the first root migrated takes all of its cached ledger lines and quarantined files; check both paths before `--apply` on a host with several roots. `--apply` does not refuse when `--path` is omitted. Output of the command was plain text before and stays so.
- Files that ship in the package and the public docs no longer name one particular deployment (athenaeum#3391). `examples/claude-code/AUDIT.md`, a record of one migration rather than an example, is deleted; a real person's wiki page in the auto-memory citation policy, a deployment's tool in the exit-codes reference and a deployment's assistant name in the `init` config template are replaced with invented examples; and every citation of a tracker a reader of this repository cannot open (a `<prefix>#<number>` whose prefix is not `athenaeum`, `hestia` or `PR`) is replaced by the fact it supported. A new test fails if a tracked file other than `CHANGELOG-archive.md` cites an unlisted prefix again.
- Docs, code comments and test fixtures no longer cite the external source-adapters tracker or package, which readers of this repository cannot open; each citation is replaced by a description of the behaviour it pointed at (athenaeum#3319). A new test fails if a tracked file other than `CHANGELOG-archive.md` names it again.
- The header of `docs/measurements/memory-model-measurements.md`, and the identical header the measurement commands write when they create that file, no longer cite a design document that is not in the repository; it now states the rule itself: the commands that write there never edit any other document (athenaeum#3397).
- The deploy scripts `scripts/deploy-guard.sh` and `scripts/deploy-sync.sh` now install the `witness` extra by default, so a refreshed or rebuilt deploy venv provides the `athenaeum-witness` command (athenaeum#3748). Their default `ATHENAEUM_DEPLOY_EXTRAS` is `mcp,vector,witness`, defined once in `scripts/lib/deploy-extras.sh`; setting the variable still replaces it exactly. `requirements-ci.txt` now pins what `athenaeum-witness[anchor]` adds (`opentimestamps`, `python-bitcoinlib`, `pycryptodomex`), and the CI test job installs the `witness` extra. The witness ledger stays off by default, and `witness` stays an opt-in extra for anyone installing the package.
- Docs: the docs now say recovery is within the undo window (`librarian.undo_window_days`), or through your storage medium after it (athenaeum#3620): README, the security posture (new section 2.9 on what the undo area holds and for how long), the adapter and store contracts, and the retention, shape, librarian, upgrading and data-format pages. `athenaeum doctor` and `athenaeum init --no-history` no longer say a `storage.history: none` store has no undo.
- Docs: the remote guide no longer says that behind a tunnel the server logs no client address (athenaeum#3690). The edge adds `X-Forwarded-For`, and the HTTP server underneath athenaeum trusts it from loopback by default, so each access line in the service log records the address that connected to the edge, and a client cannot forge it. The tunnel section now says so and how to drop it (`FORWARDED_ALLOW_IPS=""`, not yet checked against an authenticated server), the reverse-proxy section notes the same for a proxy that sets the header, and the Logs section says access lines share the startup stream. The public-host smoke report's finding 5 records the evidence.

### Added

- A test pins the exact tool list `athenaeum serve --profile remote` serves, and which of those tools are not read-only (athenaeum#3691), so a new tool reaches a remote host only by a deliberate edit. `set_capture_rule`, which over HTTP only files a relevance-policy proposal into the decision queue, is now named with `remember` and `raise_decision` as a tool the remote profile keeps on, in `REMOTE_PROFILE_ENABLED_MUTATORS`, the remote guide, the security posture and `serve --profile` help. What is served does not change.
- A new test, `tests/test_unreferenced_definitions.py`, driven by `scripts/count_unreferenced_definitions.py` (athenaeum#3382), fails when a top-level function, class or constant under `src/athenaeum` is referenced by nothing, or only by its own tests, unless it is allowed by rule or listed with a reason in `tests/unreferenced_definitions_allowlist.txt`.
- A shared rolling undo area (athenaeum#3617). New `athenaeum.storage.undo` (`put_undo`, `restore_undo`, `purge_undo`) keeps short-lived undo copies (the bytes, the original reference and path, the file mode, the time) in a private `undo/` directory under the cache directory, never inside a store and so never staged or committed, the same on git, synced and plain directories. One setting, `librarian.undo_window_days` (env `ATHENAEUM_UNDO_WINDOW_DAYS`, default 7), is the window for every undo area; `athenaeum run` purges older entries at the end of each real run. No existing caller uses it yet.
- `athenaeum intake check <file-or-directory>... [--path DIR] [--json]` (athenaeum#3315): a read-only command that says whether the raw files a producer wrote will be recognised. For each file it reports what the compile run will treat it as (`prose`, `corrections-batch` or `not-seen`), a name that misses the raw filename pattern, a `.jsonl` batch header the compile run refuses (so the file is compiled as prose), missing prose provenance, unknown record keys, a bad `target` or `op`, a record missing its `value`, `observed_at` or a parseable `source`, a page `type` the deployment does not declare, a corrected field off the corrections allowlist, and a supplied `correction_id` the engine ignores. Findings name keys, never values from the file. Exit 0 with no errors, 1 on an error, 2 when it cannot run; `--json` also reports the accepted format versions per shape. It takes no lock, makes no model call and writes nothing.
- `athenaeum recall <text> --json` prints a free-text query's hits as one JSON array (athenaeum#3317). Each object carries `score`, `filename`, `preview`, `uid` (null when the page has none), `type` and `uncompiled`, for the same hits as the tab-separated form after the same filters. Without the flag the output is byte-identical, a handle-shaped query prints the same JSON document as before, and `--include-sensitive` values are not joined into the array.
- Two runnable example adapters for an export you download yourself, `examples/adapters/linkedin_export.py` and `examples/adapters/slack_export.py` (athenaeum#3322). Each is one standard-library file with no `athenaeum` import, takes an unpacked directory or a `.zip`, refuses an archive path that escapes the archive root, supports `--dry-run` and `--limit N`, prints counts only, and checks every column or key before it writes, so a missing one stops the run naming it with nothing written. The LinkedIn adapter writes one raw file per connection from `Connections.csv` (and one per conversation from `messages.csv` only with `--messages`); the Slack adapter writes one per channel per month for each `--channel` and, with none given, lists channels with message counts and writes nothing. A small hash-only state file beside the output stops a re-run writing a record twice. They are examples to copy, not a supported API; tests run both through `athenaeum intake check`, a re-run, a missing-column fixture and a stubbed compile.
- The per-turn push record now says why each page was pushed and what nearly was (athenaeum#3731): items gain `score`, `rank` and `matched_terms`, and the row gains `withheld` (top 10 candidates cut by the floor, the cap or the budget, as `{id, score, reason}`) and `withheld_total`. `athenaeum viewer --json` exposes them on `last_turn` and as `push_turns` on each page. All keys are optional on read; `schema_version` and the ledger version are unchanged.
- A recall hook step that runs out of its foreground budget is now recorded per session and turn: a push-ledger skip row (`skip_reason: "budget"`, `skipped: {step, elapsed_ms, budget_ms}`), emitted by `push-metrics tail --json` as `record_type: "skip"` and exposed as `skips` in the `athenaeum viewer --json` payload (additive; `schema_version` stays 1) (athenaeum#3732). `push-metrics tail --json` now has a third `record_type`, `skip`, alongside `push` and `reference`: a consumer that treats every non-`push` row as a reference record should check the value explicitly.
- `athenaeum measure push-floor-sweep --gold-set GOLD --push-ledger LEDGER [--causes CAUSES] [--projects-root DIR] [--floor BACKEND=V,...] [--json]` (athenaeum#3738): an offline, read-only sweep of candidate push relevance floors against a recall-metrics gold set and a push-ledger file. For each backend, population (interactive or headless, from the session transcript) and floor it reports required-page coverage, the pushed-irrelevant share (by cause when a cause file is given) and pushed tokens per push, each with a session-cluster interval, and names the strictest floor that loses no gold "required" page the unfloored push delivered. Keep or drop uses the live floor's own comparison. Rows without per-item scores are counted and excluded. Output is counts, rates and floor values only, so a report can be committed as is.
- `athenaeum viewer --json` now reports session precision: `precision` (`{pushed, referenced, value}` for the `--session`, `null` until reference determination has run for it or when no session is given) and `recent_precision` (the last N ended sessions, oldest to newest, N set by the new `--recent-sessions` flag, default 20, `0` for none) (athenaeum#3733). Both keys are additive, so `schema_version` stays 1. The trend comes from a new `push-metrics tail --json --reference-only --last N`, which reads only the end of the reference ledger.
- Docs: `CONTRIBUTING.md` gains "Removed-key notices expire" (athenaeum#3383): a removed-key notice is deleted two minor releases after the one that removed its key, and a test fails the release it becomes due.
- Docs: a new walkthrough, [claude.ai to your own store](docs/guides/remote-claude-ai.md), connects claude.ai's custom connector to a store on a Mac through a Cloudflare named tunnel, Auth0 and launchd (athenaeum#3687). It records Auth0 behaviour the remote-mode guide does not: the free plan's one-tenant limit, a pasted client ID that avoids dynamic client registration, the machine-to-machine test app created with every API, Google login on by default, the setting that blocking password sign-up requires, and the issuer's trailing slash. It also says what counts as acceptance (a new audited tool call, not a handshake) and how to prove the allowlist refuses.
- Docs: the adapter contract gains a table of each raw file shape, its version key, its current and accepted versions and what changed (athenaeum#3316); a test fails if the table and the engine's accepted-version constants differ.
- Docs: the adapter contract gains a "Reading back" section showing how a producer asks whether a page already exists (handle lookup, text search, a full read by uid, and a list by type) without opening files under the wiki directory (athenaeum#3317). A test pins the handle document's `resolved`, `reason`, `uid` and `candidate_uids` keys.
- Docs: the adapter contract is rewritten around four statements (athenaeum#3318): the file shape and the deployment's vocabulary are the whole contract, spelled out with the filename pattern as a literal regular expression and every key of the prose and corrections-batch shapes; no engine import and no pinned version; test with `athenaeum intake check` (a sample of its output is shown); read back through the CLI or MCP. It states that the engine computes every `correction_id` and ignores a supplied one, and what screening a file dropped into `raw/` receives (at compile, by the deployment's rules). `examples/adapters/minimal_adapter.py` now uses only the standard library, and tests assert that and that its output passes `intake check`; the `adapter-authoring` skill and the `correction_id` row of the field-corrections design say the same.
- Docs: remote mode passed its end-to-end smoke test on a public host with a public certificate, a hosted OIDC provider (Auth0), MCP Inspector and a Claude.ai connector, with six findings against the remote deployment guide (athenaeum#2389). Report: [Remote mode public-host smoke](docs/measurements/remote-mode-public-host-smoke-2026-12-04.md).
- Docs: the remote guide's authorization-server requirements now say a provider may need a per-client grant to the API in addition to dynamic client registration, name Auth0's Resource Parameter Compatibility Profile as an example of the `resource`-to-`aud` requirement, and gain an Auth0 section on those two points and on third-party consent and logout (athenaeum#3688). Whether an Auth0 setting removes the per-client grant was not tested.
- Docs: the remote guide now says that a restart of `athenaeum serve` ends every MCP session and that a client is expected to start a new one with a fresh `initialize` (athenaeum#3689). An unknown `Mcp-Session-Id` is answered `404` with JSON-RPC error `-32600` (`Session not found`), which matches the MCP streamable HTTP transport; a new test pins it and the smoke report records the measurement.
- Docs: the upgrading guide gains a 0.33.0 section, "I want to upgrade to 0.33.0 and move my cache-dir data into the store" (athenaeum#3673): the `athenaeum storage migrate` dry run and `--apply`, the exit-2 refusal from `athenaeum run` before it, what to do when the apply stops on a private value or on an erasure key inside a store, and the `--cache-dir`, `storage.intake_roots` and `storage.git.hooks_and_signing` changes.
- Docs: a [real-session re-measure of the 0.29.0 per-turn push](docs/measurements/push-real-sessions-2026-12-07.md) (athenaeum#3068): against LLM labels the interactive session use rate is 0.114 (target at least 0.20, missed, filed as athenaeum#3743), and recall-through is 0.063 (target not below 0.036, met on the point estimate).
- Docs: a [measurement of what a prompt hook shows the person and what the model receives](docs/measurements/prompt-hook-display-vs-model-2026-12-07.md) (athenaeum#3364): on Claude Code CLI 2.1.337 on macOS, a block reason reached the screen and the model received neither the typed prompt nor the hook's text.
- Docs: a [measurement of which hosts record a prompt as `interactive` in the witness ledger](docs/measurements/witness-interactive-by-host-platform-2026-12-07.md) (athenaeum#3365): on macOS, a prompt typed by an agent through a pseudo-terminal was recorded as `interactive`/`human`, and a person typing in the desktop app was recorded as `unknown`.

### Fixed

- `athenaeum run` and `athenaeum storage migrate` with `ATHENAEUM_CACHE_DIR` inside the knowledge root now print one error line naming both paths (the cache dir must be outside the knowledge root) and exit `2`, instead of a raw `LocalRefusal` traceback; `run` still refuses to start (athenaeum#3680).
- A store transaction (`put`, `delete`, `move`) now accepts the cheaper `stat:` version token a listing reports for a file older than a few seconds, as `Meta` promises; before, its pre-commit check compared tokens as strings and refused it with `TransactionConflict` although the object was unchanged (athenaeum#3666).
- `athenaeum viewer --json` now resolves auto-memory pages: an id of the form `auto-memory/<scope>/<file>.md` maps to `<knowledge root>/raw/auto-memory/<scope>/<file>.md` and returns `resolved: true`, the `path`, and the `name` (file stem when the frontmatter has none) and `description` from its frontmatter, and the `/open` route can open it. Before, the ledger's auto-memory ids always came back unresolved. The id shape is strict (exactly two separators, no `..`), a symlinked scope folder is followed only when `storage.intake_roots` declares it, and a symlinked file leading outside its scope folder is refused; a missing file still returns `resolved: false` (athenaeum#3730). `schema_version` stays 1.

### Security

- Content that a retire, a correction batch, a shape rule, the librarian's raw-file removal, the decay sweep, a recompile or a drop quarantine removes or replaces is now copied first to a private `undo/` directory under the cache directory, outside every store, and stays readable there until `librarian.undo_window_days` (default 7) passes and `athenaeum run` purges it (athenaeum#3617, athenaeum#3618). A folded page's body moves there too (athenaeum#3619). A deployment that relies on a removal taking effect at once must shorten the window; see the entries under `### Changed` and `### Added`.
- A witness line is now signed by a per-session key whose certificate an enrolled device key signs, and verifies only when that certificate's tier is at least the strength the line claims (athenaeum#3307). Receipts written before this release read as no attestation. See the `**BREAKING:**` entry under `### Changed`.
- `athenaeum viewer --json` and its `/open` route resolve an auto-memory id only in the strict `auto-memory/<scope>/<file>.md` shape (no `..`), follow a symlinked scope folder only when `storage.intake_roots` declares it, and refuse a symlinked file that leads outside its scope folder (athenaeum#3730). See the entry under `### Fixed`.
- A test pins the exact tool list `athenaeum serve --profile remote` serves and which of those tools write, so a new tool reaches a remote host only by a deliberate edit (athenaeum#3691). See the entry under `### Added`.

## [0.33.0] - 2026-12-03

**Summary.** 0.33.0 is about one storage module: every read and write of the
knowledge store now goes through one storage facade, and the storage interface
behind it is the published extension point (athenaeum#3221). Ledgers and the
drop quarantine that older releases kept in the machine cache dir now live in
the store, so they travel with it and every write is gated, screened and
audited; a new command, `athenaeum storage migrate`, moves existing data there.
It is a MINOR release because it adds commands and a public storage
interface, removes deprecated spellings, flags and config keys, and carries
breaking changes. `athenaeum.__all__` changes (see `### Removed` and
`### Changed`). Outside the storage theme it adds `athenaeum decisions
unfold`, `athenaeum retire --mode tombstone`, `athenaeum quarantine release`,
`athenaeum storage privacy-audit` and the `athenaeum-claude-lifecycle` console
script. The `### Added` entries that open with `Internal:` describe code that
is not in `athenaeum.__all__` and can change in any release.

For most users:

- Upgrade step you cannot skip: after upgrading, `athenaeum run` refuses to
  start (exit 2) on a store that still holds data in the old form, until you
  run `athenaeum storage migrate` (a dry run that lists what would move) and
  then `athenaeum storage migrate --apply`. A fresh store, or one with nothing
  to move, is never refused.
- Breaking changes: seven entries are marked `**BREAKING:**`, and each has a
  step below. Four other changes also break existing callers or scripts
  without that marker, and the Upgrading steps cover them too: the
  `extra_roots` keyword is renamed (step 9), library calls need a caller or
  raise `NoCallerError` (step 9), `--cache-dir` is gone from `drops list`,
  `drops restore` and `provenance adapter` (step 5), and a per-day spending
  limit with the spend ledger off fails at load (step 6). (1) The whole-store protocol (`Store`, `FilesystemStore`,
  `StoreKey` and the types around them) leaves `athenaeum.__all__`; a
  third-party store implements `athenaeum.Backend` (athenaeum#3226). (2) The
  deprecated spellings the 0.31.0 notes promised to remove are gone:
  `athenaeum retire-pages`, `--with-pii`, `--include-excluded`,
  `--excluded-fields` and the MCP arguments `with_pii` and `include_excluded`
  (athenaeum#3378). (3) The decay-sweep records, the adapter provenance
  records and the redaction ledger move into the store, and
  `erasure.redaction_ledger: machine` is retired but still loads, with a
  warning (athenaeum#3662). (4) An erasure key kept in a local file inside a
  store is refused in every mode (athenaeum#3662). (5)
  `athenaeum.erasure.append_redaction_ledger` and `read_redaction_ledger` take
  a required `store=` instead of `cache_dir` (athenaeum#3662). (6) athenaeum's
  own git commands run with git hooks and commit signing off by default
  (athenaeum#3507). (7) Decision providers redact outbound text by default.
- Behaviour changes: page de-duplication is always on and
  `librarian.comparator_enabled` is removed (athenaeum#3367); a per-day
  spending limit with `spend.ledger_enabled` off now fails at load
  (athenaeum#3373); the first `athenaeum run` records the symlinked intake
  folders it finds under the new `storage.intake_roots` setting in
  `athenaeum.yaml`, and a link added later is not followed until it is listed
  (athenaeum#3506); library code that calls the store must set a caller with
  `acting_as(...)`, or the call raises `NoCallerError` (athenaeum#3225).
  `athenaeum drops list`, `athenaeum drops restore` and `athenaeum provenance
  adapter` no longer take `--cache-dir` (the last takes `--path`).
- Security-relevant: decision-provider redaction is on by default and fails
  closed on an unrecognised value, and `JEV_BASE_URL` must be `https`
  (athenaeum#3478); a symlink under `raw/` is followed only into a declared
  intake folder (athenaeum#3506, athenaeum#3513); store containment is decided
  by file identity instead of path strings (athenaeum#3505); git commands
  started by the store have a timeout and cannot prompt (athenaeum#3507); and an
  erasure key inside a store is refused (athenaeum#3662). See `### Security`.

It also ships one measurement report; it does not change behaviour.

**Upgrading from 0.32.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If `erasure.key_source.path` names a file inside a store location, move the
   file out of every store and point `erasure.key_source.path` at its new
   place, or switch to the `keychain` or `1password` key source. The setting
   `erasure.key_source` is new in 0.33.0; the `keychain` source needs
   `pip install 'athenaeum[keychain]'` (macOS only). While the key
   is inside a store, anything that resolves it raises `StorageConfigError`,
   and step 3 refuses to move redaction rows.
3. Run `athenaeum storage migrate` to see what would move from the cache dir
   into the store, then `athenaeum storage migrate --apply`. Until you do,
   `athenaeum run` (with or without `--dry-run`) exits 2 and names the command.
   The apply takes the run lock, never rewrites what the store already holds,
   deletes each cache copy only after the store copy is read back, and resumes
   without duplicates if interrupted. If it stops on a cache row holding a
   private value, remove or correct that line in the named cache file and apply
   again.
4. Delete `erasure.redaction_ledger: machine` (or unset
   `ATHENAEUM_REDACTION_LEDGER=machine`) if you set it; the ledger is now
   always in the store.
5. In scripts and schedulers, drop `--cache-dir` from `athenaeum drops list`
   and `athenaeum drops restore`, and pass `--path <knowledge dir>` instead of
   `--cache-dir` to `athenaeum provenance adapter`. Rename the removed
   spellings: `athenaeum retire` for `retire-pages`, `--include-sensitive` for
   `--with-pii` and `--include-excluded`, `--sensitive-reads` for
   `--excluded-fields`, `include_sensitive` for the MCP arguments, and
   `ATHENAEUM_SERVE_SENSITIVE_READS` for `ATHENAEUM_SERVE_EXCLUDED_FIELDS`.
6. Delete `librarian.comparator_enabled` (and unset
   `ATHENAEUM_COMPARATOR_ENABLED`). If you set a per-day spending limit, turn
   `spend.ledger_enabled` on or remove the per-day key.
7. After the first `athenaeum run`, check the `storage.intake_roots` entries it
   recorded. When you link a new intake folder under `raw/` later, add it
   there; `athenaeum doctor` names each unlisted folder with the entry to add.
8. If a remote requires signed commits, or you rely on a pre-commit or
   pre-push hook running on athenaeum's own commits, set
   `storage.git.hooks_and_signing: true` (or
   `ATHENAEUM_GIT_HOOKS_AND_SIGNING=1`). If you use an external decision
   provider and want outbound text unredacted, set `redact_outbound: false`
   explicitly.
9. Code that uses the library: implement `athenaeum.Backend` instead of
   `Store` and run `athenaeum.BackendConformanceTests`; open the store with
   `athenaeum.open_store`; run store calls inside `with acting_as(caller):`;
   pass `store=` (for example `athenaeum.storage.facade_for(knowledge_root)`)
   to the erasure, raise, drop, decay-sweep and adapter-provenance ledger
   functions that took `cache_dir`; pass `reader=` to the `athenaeum.models`
   readers; and rename the `extra_roots` keyword to `indexed_roots` (search
   helpers) or `extra_surfaces` (`open_store`).

### Removed

- **BREAKING:** the whole-store protocol is no longer part of the public surface (athenaeum#3226, part of athenaeum#3221). `Store`, `FilesystemStore`, `StoreKey` and the types around them (`ObjectMeta`, `Record`, `StoreCapabilities`, `StoreConflictError`, `StoreKeyError`, `UnknownSurfaceError`, and the file store's `Lease` and `LeaseHeldError`) are removed from `athenaeum.__all__`, and `athenaeum.Lease` and `athenaeum.LeaseHeldError` now name the backend protocol's lease and lease-held error. The code that held them stays in `athenaeum.storage` for the package's own signatures; it is not an extension point and may change in any release. The module `athenaeum.store` is removed too, so `from athenaeum.store import Store` raises `ModuleNotFoundError`; import the backend protocol with `from athenaeum import Backend` instead, and implement it (see `docs/extending/store-contract.md`). The old conformance helper `store_conformance` and the `local_path_for` escape hatch the old contract described are gone with the contract: a caller no longer receives a filesystem path for a stored object, and the suite to run is `athenaeum.BackendConformanceTests`. The `extra_roots` keyword is renamed (see `### Changed`).
- Removed the ingestion gate (athenaeum#3371): the `librarian.ingestion_gate_enabled` setting and the `ATHENAEUM_INGESTION_GATE_ENABLED` environment variable, which could hold back auto-memory compilation while push-metrics precision measurement looked unhealthy. It defaulted to off and was never switched on, so a run behaves as before; a configuration that still sets the key now prints a removed-key notice.
- Two switches whose rollout finished, and one retired value (athenaeum#3377): `librarian.section_scoped_merge_enabled` and `librarian.page_recompile.merge_near_duplicates` (with its `ATHENAEUM_PAGE_RECOMPILE_MERGE_NEAR_DUPLICATES` env var) are gone. Both defaulted on, so default behaviour is unchanged, but there is no longer a way to turn either behaviour off: section-scoped merge prompts and near-duplicate section merging are always on. `librarian.oversize_page_action: split` is no longer special-cased; it was already read as `review`. A config that still sets any of them loads and logs a notice naming what to delete.
- **BREAKING:** the deprecated spellings the 0.31.0 notes promised to remove are gone (athenaeum#3378). Each now fails with a message naming its replacement, and exits 2 where it is a command-line token: `athenaeum retire-pages` (use `athenaeum retire`); the flags `--with-pii` (`recall`, `enumerate`) and `--include-excluded` (`entity`) (use `--include-sensitive`), `athenaeum serve --excluded-fields` (use `--sensitive-reads`), and the MCP arguments `with_pii` and `include_excluded` on `recall`, `read_entity` and `enumerate_entities` (the tool call returns an error naming `include_sensitive`, and the old names are out of the tool schemas). `ATHENAEUM_SERVE_EXCLUDED_FIELDS` is no longer read as an alias: `athenaeum serve` refuses to start while it is set and names `ATHENAEUM_SERVE_SENSITIVE_READS`, as it already did for the `serve.excluded_fields` yaml key. The `deprecation_notice` key that carried the old-name notice is gone from those tools' results, and `pii.reconcile_sensitive_flag` and `pii.cli_sensitive_flag` are deleted. `athenaeum status` no longer prints the `Oversized pages (warn/flag)` line (marked "removed in 0.25.0") or the `pages_warn` and `pages_flag` keys of `--json`, and `status.scan_page_sizes` is deleted. `librarian.page_warn_bytes` and `librarian.page_flag_bytes` stay: the nightly run's oversized-page log warning and `athenaeum correct-notes` still read them. **Upgrade step:** rename each old spelling in scripts, schedulers and MCP callers.
- Config keys that nothing read (athenaeum#3380): `librarian.dimensions_registry_epoch`, `librarian.dimensions_tree_epoch`, `librarian.min_merge_mean_similarity`, `librarian.receipt_anchor.anchor_interval_minutes`, `librarian.verdict_epoch_batch_interval_days`, `librarian.compatible_recheck_days`, `librarian.compatible_recheck_writes`, `librarian.sibling_widening_budget`, `librarian.sibling_widening_min_similarity`, `librarian.sibling_widening_classes` and `librarian.policy_pack_edit_proposals_enabled`, with their `ATHENAEUM_*` environment variables where they had one. Each was documented as live but no code read it, so removing it changes no behaviour; a config file that still sets one gets the usual removed-key notice. The policy-pack-edit proposal drafter (`run_policy_pack_edit_proposal_drafting`) is gone with its switch: it had no detector and no caller. The hook's `ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES` is unchanged. A new test fails when a `resolve_*` in `config.py` has no caller under `src/`.
- Internal code left behind by commands removed in 0.24.0, and code two stale notes called temporary (athenaeum#3381): `collapse_oversize_escalation_duplicates`, `prune_shape_rule_dispositions_to_positive` (with its report class and helper), `RUN_TYPE_PASTE_CLEANUP`, the unloaded `paste_cleanup_propose.md` / `paste_cleanup_verify.md` prompts, and `reasoning_screens.t2_screen_merge_proposal` had no caller outside tests and are gone, with their tests. None was reachable from the CLI, an MCP tool or the public API; existing ledgers and pending-question files read as before.
- Dead scripts and tests that no longer test anything (athenaeum#3384): `scripts/bench_email_handle_fallback.py`, `scripts/bench_contact_index_cache.py`, the one-off corpus audits `scripts/audit_footnote_hygiene.py` and `scripts/audit_nested_frontmatter_keys.py` with their tests, the unconditionally skipped backfill eval stub and its data directory, and the test that pinned a removed template-board gate. A new test asserts every file under `scripts/` is referenced by a workflow, test, document or another script.

### Changed

- The drop ledger and the drop quarantine moved from the machine cache dir into the store (athenaeum#3661, part of athenaeum#3227). The ledger is now `wiki/_drops.jsonl` in the store's `ledgers` namespace, and a file kept by `librarian.drop_action: quarantine` is now `wiki/_quarantine/drop-quarantine/<source>/<filename>` in its `quarantine` namespace, so both travel with the store and every write is gated and audited. The store screens what it is given: with privacy screening on, a row's `excerpt` and `reason` and a quarantined file are stored as screening leaves them, and `athenaeum drops restore` re-queues that screened copy. **Upgrade step:** on an install that still has `_drops.jsonl` or a `drop-quarantine/` directory in its cache dir, `athenaeum run` refuses to start (exit 2) until you run `athenaeum storage migrate` to see what would move, then `athenaeum storage migrate --apply`. The apply appends to the store ledger the cache rows it does not already hold (in order, never rewriting what is there; a row is matched without its free-text fields, so a row the store screened is not copied twice, and a line that is not a JSON object is not carried), and copies each quarantined file into the store unless the store already holds that name. Each cache copy is deleted only after the store copy is read back and checked; a store that already holds a different file under a quarantined name stops the apply and keeps the cache file for you to compare. An interrupted apply resumes without duplicating rows or files. `athenaeum.drops` functions now take the install's store instead of `cache_dir`; `drop_ledger_path` and `quarantine_dir` are gone (`quarantine_name` gives a file's store name), `quarantine_raw_file` returns that name, and `athenaeum drops list` and `athenaeum drops restore` no longer take `--cache-dir`. The store facade gains `rewrites(ref, data)`, which says whether screening would store a write rewritten.
- The raise ledger and the raise-acceptance ledger moved from the machine cache dir into the store (athenaeum#3660, part of athenaeum#3227). They are now `wiki/_raise_ledger.jsonl` and `wiki/_raise_acceptance.jsonl` in the store's `ledgers` namespace, so they travel with the store and every write is gated and audited. **Upgrade step:** on an install that already has `_raise_ledger.jsonl` or `_raise_acceptance.jsonl` in its cache dir, `athenaeum run` refuses to start (exit 2) until you run `athenaeum storage migrate` to see what would move, then `athenaeum storage migrate --apply`. The apply appends to each store ledger the cache rows it does not already hold (in order, never rewriting what is there), reads the result back, and only then deletes the cache file; an interrupted apply resumes without duplicating rows. The cache dir is per machine, so the first store you migrate on a machine takes the files. Their readers and writers (`athenaeum.raise_ledger`, `athenaeum.raise_acceptance_ledger`, and `raise_acceptance`, `raise_retract` and `raise_supersede`) now take the install's store (`store=`) instead of `cache_dir`; `raise_ledger_path` and `acceptance_ledger_path` are gone.
- **BREAKING:** the decay-sweep records, the adapter provenance records and the redaction ledger moved from the machine cache dir into the store (athenaeum#3662, part of athenaeum#3227). They are now `wiki/_decay_sweep_records.jsonl`, `wiki/_adapter_provenance_records.jsonl` and `wiki/_redaction_ledger.jsonl` in the store's `ledgers` namespace, so they travel with the store and every write is gated, screened and audited. **Upgrade step:** on an install that has any of the three files in its cache dir, `athenaeum run` refuses to start (exit 2) until you run `athenaeum storage migrate`, then `athenaeum storage migrate --apply`. The apply appends to each store ledger the cache rows it does not already hold, in order and never rewriting what is there. For the redaction ledger, which already defaulted to the store, the cache rows are merged into the existing store ledger, matched by whole line and never by `record_id`. The apply then reads the result back and only then deletes the cache file. An interrupted apply resumes without duplicating rows. All three ledgers are screened as carrying no free text: a cache row holding a value the classifier marks private stops the apply with an error naming the ledger and the class (never the value) and keeps the cache file; remove or correct that line in the cache file and apply again. A new adapter provenance record holding such a value is not written, and the compile logs a warning and goes on. `erasure.redaction_ledger: machine` is retired: the setting (and `ATHENAEUM_REDACTION_LEDGER=machine`) still loads, but the ledger is written to the store and a warning, once per process, asks you to remove the setting. The readers and writers take the install's store: `decay_sweep.write_sweep_ledger`/`read_sweep_ledger` (and `apply_sweep`, which no longer takes `cache_dir`), `adapter_provenance.write_adapter_provenance`/`record_adapter_provenance_for_pages`/`read_adapter_provenance`/`resolve_source_for_page`, and `erasure.append_redaction_ledger`/`read_redaction_ledger` (`store=` is required; `cache_dir` is gone). `sweep_ledger_path`, `provenance_ledger_path` and `redaction_ledger_path` are gone. `athenaeum provenance adapter` takes `--path` (the knowledge directory) instead of `--cache-dir`.
- **BREAKING:** an erasure key kept in a local file inside a store location is refused whatever `erasure.redaction_ledger` says (athenaeum#3662). `machine` used to allow it, because the redaction ledger then stayed out of the store; the ledger is now always in the store, and a key beside the fingerprints it protects reaches the store's history, so purging it would no longer shred. Anything that resolves the key (erasure fingerprints, the contact index cache) raises a `StorageConfigError` naming the path, and `athenaeum storage migrate` refuses to move redaction rows into the store while the key is there. **Upgrade step:** move the key file out of every store and point `erasure.key_source.path` at it, or use the `keychain` or `1password` key source.
- **BREAKING:** `athenaeum.erasure.append_redaction_ledger` and `read_redaction_ledger` take a required keyword `store=` and no longer take `cache_dir`; `redaction_ledger_path` is removed (athenaeum#3662). **Upgrade step:** pass the install's store (`athenaeum.storage.facade_for(knowledge_root)`).
- The storage interface is the published extension point, and the package root exports it (athenaeum#3226): `Backend`, `Key`, `Meta`, `Capabilities`, `Page`, `ANY`, `BackendConformanceTests`, `open_store` (the facade's builder, which returns a `StorageFacade`), `Ref`, `Caller`, `acting_as`, the errors (`BackendError`, `BackendKeyError`, `NotFoundError`, `ConflictError`, `InvalidCursorError`, `Lease`, `LeaseHeldError`, `LeaseLostError`, `AccessDenied`, `NoCallerError`, `ScreeningError`, `CapabilityError`, `HistoryUnavailable`) and the corpus-policy queries (`CorpusPolicy`, `corpus_policy_for_class`, `is_embedded`, `is_recallable`, `is_merge_eligible`, `is_excluded`, `is_sensitive`, `location_for_class`). They resolve lazily, so `import athenaeum` is no heavier. `athenaeum.storage.open_store` is unchanged and still returns the legacy store; the root's `open_store` is `athenaeum.storage.open_facade`.
- A backend lists objects in the byte order of the UTF-8 key name, across directories (`a-b` before `a.b` before `a/b` before `ab`), on every backend (athenaeum#3226).
- A measurement report's code-revision stamp is the installed package's version, read from package metadata (`unknown` when the package is not installed), with no `git` process and no working tree (athenaeum#3226). The reports still label it `git_sha`.
- `StorageFacade.recall` runs the query over the locations the caller may read, and drops any hit whose location the caller may not read, even from an engine that ignored the list (athenaeum#3226).
- Each MCP request runs as its own principal, so the facade's authorization and audit line name the request's principal, not the process (athenaeum#3226).
- **Behaviour change for every existing install that never set `librarian.comparator_enabled`:** page de-duplication is now always on (athenaeum#3367). A librarian run compares near-duplicate wiki pages with the five-verdict comparator and queues merge proposals, where before it merged pages only on an exact or qualified name collision. The comparator makes model calls, bounded by the run-level call limit, the run deadline and the default spending limits. `librarian.comparator_enabled` and `ATHENAEUM_COMPARATOR_ENABLED` are removed: setting either, to any value, prints a one-line notice that it no longer has any effect (the removed-keys notice now also covers environment variables), `athenaeum decisions recompare` and `athenaeum dedupe wiki-pages` no longer refuse to run when it was off, and `athenaeum doctor` has a `page_dedup` row saying de-duplication runs. Delete the key or unset the variable.
- Behaviour change: a configuration that sets a per-day spending limit (`spend.max_usd_per_day`, `spend.max_tokens_per_day`, or `spend.max_pct_per_day` with `spend.weekly_token_limit`, in `athenaeum.yaml` or the environment) while `spend.ledger_enabled` is false now fails at load, naming both keys (athenaeum#3373). A per-day limit adds earlier spend from the spend ledger, so with the ledger off it counted only the current run and read stronger than it was. A per-day limit that is only the shipped default is still skipped with a notice, and a config with the ledger off and no per-day limit loads as before. `athenaeum doctor` reports the refused case as a failure and the skipped default as a notice. To keep an older config working, turn the ledger on or remove the per-day key.
- `athenaeum drain` hands its settings to each window as arguments instead of writing the process environment (athenaeum#3379). `librarian.run` gains `provider_override`, `spend_max_usd_per_run_override` and `spend_drain_budget`, which beat configuration and the environment for that one run and are gone when it ends; a caller that passes none sees the same precedence as before. The drain no longer sets `ATHENAEUM_LLM_PROVIDER`, `ATHENAEUM_SPEND_MAX_USD_PER_RUN` or the internal `ATHENAEUM_SPEND_DRAIN_BUDGET_ACTIVE` marker (removed), so one drain cannot leak into a later run or test in the same process.
- Retire and absolute extra intake roots under declared intake roots (athenaeum#3544, part of athenaeum#3221; operator ruling 2026-12-01). `athenaeum retire` now retires a compiled raw file that lives in a declared intake root (a listed `raw/auto-memory/<scope>` link): it deletes the file through that folder's own location at its real path, never through the symlink under `raw/`, and only while the link still leads to the listed folder. Before, such a member was kept as "outside knowledge_root". Every other write through a declared root (create, replace, move) is still refused. The file is not in the knowledge directory's git history, so the restore point is the folder's own medium, and the `MEMORY.md` beside it is not rewritten. Each absolute `recall.extra_intake_roots` entry is now declared as an intake root like a link, read only, with no step for existing configurations (nothing is written to `storage.intake_roots`), so it is read through the store; an entry inside the knowledge directory is not declared. An absolute entry that is missing or is not a directory now raises `StorageConfigError` naming the path when the configuration is loaded (a relative one still only warns). `athenaeum doctor` reports an unusable extra root. `IntakeRoot` gains `extra`, and `FilesBackend`/`GitBackend` `read_only_roots` entries may carry a third item, the directory of such a root. See [Which symlinks are followed](docs/guides/claude-code.md#which-symlinks-are-followed).
- A storage call with no ambient caller is refused with `NoCallerError` (athenaeum#3225), whether it goes through the facade, a directory view bound to a store, or a repository handle. The transitional `Caller.system("unattributed")` fallback, `facade.REQUIRE_CALLER` and `open_store(require_caller=...)` are removed. The CLI, each MCP request and the hooks already set a caller; library code called directly must run inside `with acting_as(caller):`, and a thread or pool worker it starts needs the caller carried with `contextvars.copy_context().run`. A write through a directory view bound to a store now gets the object's declared privacy treatment: `route` goes through the store's own screen, `verify` refuses a private value and stores nothing, `opaque` is untouched. A vault record written outside a declared vault location is `opaque`, and a note under a relative `recall.extra_intake_roots` entry is treated as a raw note. Page recompile, raise supersede and fold-into-existing now record and check the page as stored, so a screened write is not reported as a write-path defect.
- The `extra_roots` keyword of `SearchBackend.build_index`, `resolve_indexed_surfaces` and the related search, enumeration, delta and merge helpers is renamed `indexed_roots`, and `open_store`'s `extra_roots` is renamed `extra_surfaces` (athenaeum#3225).
- A tier-3 merge never leaves prose after the footnote block, and a long source record merged into a page it is not about adds only its one-claim summary (athenaeum#3539). The merge applier and the append-mode merge move new prose above the footnote definitions; the three merge prompts now say to summarise a record to the claim it makes about the page, attach workshop and session records to the page for that workshop, session or engagement, and keep a board's detail on a page that is about that board. New `athenaeum repair --trailing-prose` moves existing trailing prose above the footnotes, and `athenaeum repair --board-retellings` lists pages citing at least `--min-board-sources` board summaries and, with `--flag-recompile --apply`, marks them `needs_split` so `athenaeum recompile` condenses them. Both are dry-run by default.
- Fold tombstones that lost `status: folded` (athenaeum#3541): a page carrying `folded_into:` now counts as a tombstone whatever its `status`, so the name-collision scan, `decisions revalidate` and `uid-collision-lint` treat it as folded. The contested-page flag can no longer change a tombstone's status. New `athenaeum repair --tombstone-status` restores `status: folded`, and `--tombstone-pairs` removes the unprefixed duplicate of a same-uid pair where both files are tombstones of one page (dry run by default; live pairs and genuine collisions are reported only). A merge decision can be answered `already-merged` to archive a proposal whose sources all sit under one fold target, with no fold and no ruling.
- Generic document headings (Open Questions, Summary, Next Steps, ...) are no longer minted as entity pages or matched to existing pages by name, and a plural role or group ("Acme co-Presidents", "the team") is no longer minted as a person (athenaeum#3538). The match is the whole normalized name, so "Workshop" or "Notes App" still create; tune with `librarian.generic_heading_names` / `generic_heading_allowlist` and `librarian.plural_role_words` / `plural_role_allowlist`. `athenaeum recompile generic-headings` lists existing such pages and, with `--apply`, flags them for page recompile.
- `index-check` reads the 1Password service-account token from the macOS keychain with `/usr/bin/security find-generic-password` (5 s timeout) instead of a keyring library, so an unattended session cannot hang on a keychain prompt; any failure or an empty value leaves the environment untouched (athenaeum#3634).
- The MCP server holds one store on its knowledge root for as long as it runs (athenaeum#3486). A served process (`serve_auth` set) checks each vault read against the request's own principal, and the facade adds its own audit line next to the tool's. The internal existence and redaction listings a tool runs before it decides which values to return (the entity read's record lookup and redaction names, handle resolution, the per-store decision queue) run as the install's owner, so a caller without a grant still receives exactly the withheld output and `do_not_email` state as before, and a request principal that calls the store directly is still refused a vault read. A cache directory inside the knowledge root is refused for a machine-local kind, as it already was for a store opened by the librarian.
- `athenaeum ingest` `new_or_changed` no longer counts raw files that no compile consumes (athenaeum#3399). `raw/answers/` holds decision-answer records that are applied in place and never compiled or deleted, so they were never stamped and kept the count near 4,400 on every run, which kept the backlog trigger firing. They, and any directory listed in `librarian.non_intake_sources`, are now left out of the count and of the stamp. A second run with no new compile intake reports `new_or_changed: 0` and returns without compiling. The field is documented in the CLI reference.
- The wiki-page duplicate scan compares only the page pairs that involve a page that changed since the last run (athenaeum#3399). It used to compare every page with every other in pure Python on every run, about 8.5 single-core minutes on a store of 26,000 pages and growing with the square of the page count. The above-threshold pairs of the last run are kept in the machine-local cache file `wiki-dedupe-embeddings.sqlite`, valid per page for the same text, embedder and chunking and for the same cluster threshold; a page that is new or edited is compared with every page, and the clusters are identical to a full pass. Pairs are not kept for hashing-fallback vectors, and `--dry-run` neither reads nor writes them.
- `athenaeum ingest --cache-dir` now also sets where the wiki-page duplicate scan keeps its embedding cache (athenaeum#3399); it always used the default cache directory.
- The plan-usage figures that `athenaeum init`, the README quick start and `docs/guides/install.md` quote now also cover the 0.32.0 measurement (athenaeum#2307): about 2 to 3 model calls, 2,800 to 7,000 tokens (in plus out) and 17 to 50 s per note, and three notes in one run 7 to 9 calls, about 9,200 to 11,200 tokens and 51 to 67 s. New report: [First recall without an API key on 0.32.0](docs/measurements/first-recall-no-api-key-0.32.0-2026-12-01.md).
- `athenaeum init` checks `--templates-dest` and `--rules-dest` before it creates anything (athenaeum#3515). A destination inside the knowledge directory that is not one of its own directories now exits non-zero with the one-line message and leaves the knowledge directory uncreated; before, the directory had already been made when the copy refused. Destinations outside the knowledge directory, or in its `templates/` and `rules/` directories, behave as before.
- `athenaeum init` with git history now prints a notice, after the success line, that athenaeum's own git operations skip your git hooks and commit signing by default, naming `storage.git.hooks_and_signing` and `ATHENAEUM_GIT_HOOKS_AND_SIGNING` as the opt-in (athenaeum#3527). It is left out with `--no-history` and when the opt-in is already on. The new guide [Git hooks and commit signing](docs/guides/git-hooks-and-signing.md) explains what is affected, why, and what a remote that requires signed commits does.
- Symlinked intake folders are now declared (athenaeum#3506, part of athenaeum#3221; operator ruling "seed once, then declared"). The store follows a symlinked folder under `raw/`, such as `raw/auto-memory/<scope>` or `raw/auto-memory` itself, only when the folder it leads to is listed under the new `storage.intake_roots` setting (`link` and `target` per entry): only the link at that place is followed, and only while it leads to exactly that folder, compared by device and inode. Nothing stored inside a listed folder is followed further. The first `athenaeum run` after upgrade records the links it finds into `athenaeum.yaml`, one time, and logs them; an empty list is recorded when there are none. After that a link you add, for example a new project linked by `setup-symlinks.sh`, is refused until you list it, and `athenaeum doctor` (new `intake_roots` check) names each unlisted folder with the entry to add. A listed folder is read only: `put`, `append`, `delete`, `move` and the directory calls addressed through one raise `BackendKeyError`. A target is never used when it is or contains the home directory (the filesystem root included), or is, is inside, or contains the machine-local cache or a storage location. `StorageFacade.ref_for_path` maps a path under a listed folder to the `raw` name its link gives it. `FilesBackend` and `GitBackend` take `read_only_roots`; `athenaeum.storage` exports `record_intake_roots` and `intake_roots_status`. See [Which symlinks are followed](docs/guides/claude-code.md#which-symlinks-are-followed).
- `FilesBackend` follows a symlinked file only to a file of the key's own mount and namespace, and `append` never writes through a symlinked file (athenaeum#3513). Before, a link that stayed anywhere inside the location was followed, for writing too: a `raw` name linked to `athenaeum.yaml` appended into the configuration. Now a link from one namespace into another (a raw file to the configuration, a page to a schema file) is refused with `BackendKeyError` and left out of listings (it is named in `Page.skipped`), and `append` to any symlinked file raises `BackendKeyError`. `put` still replaces a link that leads to a file of its own namespace with a regular file.
- `FilesBackend` (athenaeum#3505): a key that differs from an existing one only by case or Unicode normalisation now addresses that same file, on filesystems that fold them, instead of a second record. A symlinked directory component is refused even when it points inside the location. Temporary files, renames and directory syncs go through the directory descriptor the key resolved to.
- Refusals that are new with the path primitive (athenaeum#3505). `FilesBackend.put` and `append` over a symlink whose target directory does not exist raise `BackendKeyError` (the link is left as it is); where such a link leads cannot be judged, so it is neither followed nor replaced. A dangling link into a directory that exists is still replaced by `put`. An operator override path containing `..` is refused when the directory it names does not exist yet, because the collapse can only be proved against a directory that is there: create the directory first, or give the path without `..`. `paths.is_within_path` raises `PathRefused` for a path the kernel cannot resolve (a symlink loop, `..` through a missing directory) whether or not the root exists; `athenaeum.storage.local` treats that as inside the store and refuses. `read_stream` and `append` raise `BackendKeyError`, not a raw `OSError`, when the record becomes a symlink while it is being opened.
- **BREAKING:** every git command the storage seam starts now goes through one runner (athenaeum#3507, part of athenaeum#3221), and athenaeum's own commits run with git hooks and commit and tag signing off by default. Before, `core.hooksPath` was pointed at nothing only for the first (seed) commit, so a snapshot, a scoped commit or a merge ran the repository's and the user's own hooks and signing; a failing pre-commit hook or an unavailable signing key could stop a nightly run. Now `core.hooksPath` is an empty directory and `commit.gpgsign`, `tag.gpgsign` and `tag.forceSignAnnotated` are false for every one of these commands, and your git configuration files are not edited. Two effects to check: a remote that requires signed commits will now reject athenaeum's pushes, and a pre-commit or pre-push secret scanner no longer runs on these commands. To get your hooks and signing back, set `storage.git.hooks_and_signing: true` in `athenaeum.yaml` (or `ATHENAEUM_GIT_HOOKS_AND_SIGNING=1`, which wins over the file). The runner also gives each command a timeout (300 seconds; 600 for fetch and push), closed standard input, no terminal, `GIT_TERMINAL_PROMPT=0` with no askpass program, and `LC_ALL=C`. A command that outruns its timeout is killed with everything it started and raises `GitTimeoutError`. Failures raise `GitCommandError`, a `subprocess.CalledProcessError` that carries the full command, so existing `except` clauses still match. Git calls outside the storage package are not migrated here and keep their old behaviour; Both `open_store` functions (`athenaeum.storage.routing` and the facade) record the setting against the store's own roots; a store opened with no config records nothing and never changes another store's setting. The runner also drops inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and the other repository-selecting variables, and turns off `push.gpgSign` with the other signing settings.
- The schema modules (`entity_schema`, `schema_text`, `schema_migrate`) now read and write wiki pages through `storage.wiki_view` instead of touching files directly (athenaeum#3474, part of athenaeum#3243); their public signatures are unchanged. One behaviour change: `athenaeum schema migrate` (and `schema_migrate.discover_wiki_pages`) now scans only pages, meaning `.md` files with no `_`- or `.`-prefixed path segment. It used to also scan, and could stamp `schema_version` into, `.md` files inside `_`-prefixed and `.`-prefixed directories such as `_schema/`, `_archive/` and `.obsidian/`; those are engine files, not entity pages, and the `scanned` count it reports drops accordingly. `memory_class_backfill` and `audit` keep their own page discovery.
- A removed config key no longer stops compiles at runtime, and `athenaeum doctor` and the deploy guard catch it before then (athenaeum#3460). A deployment whose `athenaeum.yaml` still set `librarian.corrections.sensitive_fields` failed every triggered compile with `RemovedCorrectionsConfigError` until someone read the logs. Now a compile skips its field-correction phase for that run (batches stay queued, nothing is applied, the phase summary records `skipped_reason`), warns once with the replacement `storage.routes` block, and finishes with exit 0; ratifying a field correction and `corrections-trust-dryrun` still refuse, because an operator runs those. `athenaeum doctor` now FAILs on a removed key that stops or pauses a stage (`librarian.corrections.sensitive_fields`, `storage.excluded_fields`, `storage.excluded_read_mapping`, `serve.excluded_fields`) and WARNs on one that is only ignored and on an unknown top-level section (a typo such as `libarian:`; nested keys are not checked). `load_config` logs one warning naming unknown top-level keys and carries on. `scripts/deploy-guard.sh` runs the incoming code's `python -m athenaeum.deploy_check --config-check` against the live `athenaeum.yaml` before the reset, and aborts with the key named when a refusing key is set; a check that cannot run only warns (`ATHENAEUM_GUARD_CONFIG_CHECK_CMD` overrides it). To clear a stale key, delete it from `athenaeum.yaml`: `librarian.corrections.sensitive_fields` (removed in athenaeum#3162; correction routing now follows `storage.routes`, and `athenaeum corrections-trust-dryrun` prints the block that replaces it) and `contradiction.resolved_similarity_threshold` (removed in athenaeum#2463; Tier-4 decision-log suppression always uses the built-in 0.83, so the key has had no effect since). See [Upgrading](docs/guides/upgrading.md#i-want-to-check-my-config-for-removed-or-unknown-keys-before-an-upgrade-takes-over).
- A lease holder's name now carries the host's identity (athenaeum#3452): `<kind>:<host>:<pid>:<token>@<boot id>.<pid namespace>`, the boot id from `/proc/sys/kernel/random/boot_id` (or `sysctl kern.bootsessionuuid` / `kern.boottime` on macOS) and, on Linux, the pid namespace. A plain lease is taken over at once only when the holder's identity equals this process's; two containers that share a hostname and a bind-mounted root no longer take each other's live lease for a dead one. A holder with no identity (written by an earlier version, or on a platform that cannot name one) is held until its record expires, so a crashed holder from before the upgrade now waits out its TTL (15 minutes by default). `RunLock` and `sync` are unaffected: the kernel lock still frees at once. A commit's `LeaseLostError` is documented as "outcome unknown, recovery rolls it forward", never a rollback, and threads of one process are documented as sharing one hold.
- The files backend's `list` no longer opens or hashes the files it lists (athenaeum#3444). Its versions are now `stat:mtime_ns:size:inode:ctime_ns`, built from `stat` alone; `stat` and `put` still return the `mtime_ns:size:inode:<content hash>` token, and `put(expect=...)` and `delete(expect=...)` accept either. A listed version is accepted when nothing changed, and an in-place rewrite that restores mtime is still refused because it advances ctime. Default Linux filesystems stamp times from a coarse kernel clock (1 to 4 ms), so two writes in one tick can leave the whole stat equal; `list` therefore hashes any file whose mtime or ctime is within 20 ms of now (git's racily-clean rule) and reports the strong token for it. The residual risk is a clock that steps backwards by more than that window, or timestamps coarser than it (some network and FAT-family mounts). Callers that must not lose an update (leases, fences) take tokens from `stat()` or `put()`, which are always strong. Listing 5,000 generated files went from about 1.04 s to about 0.036 s, twice a walk plus `stat` (0.018 s). A listed version is no longer equal to `stat`'s version of the same object, and an untouched file's token changes form once when it ages out of the window, so an emulated `changes` cursor issued before this change reports every object once and later ones report that aging once; `BackendConformanceTests` now checks that a listed version is accepted, refused after a rewrite, and stable across listings, instead of equal to `stat`'s.
- **BREAKING:** decision providers now redact outbound text by default.
  `llm.decision_providers.<knob>.redact_outbound` (env
  `ATHENAEUM_<KNOB>_DECISION_PROVIDER_REDACT_OUTBOUND`) defaults to `true`, in
  the resolver and in the re-resolve entry point that forwards it, where it was
  `false`. A deployment that opted into an external decision provider used to
  send decision text unredacted unless it also found and set that second key;
  choosing a provider no longer sends unredacted text on its own. To keep the
  old behaviour, set `redact_outbound: false` explicitly. What redaction removes
  is unchanged.
- `athenaeum init` writes `search_backend: fts5` into a new `athenaeum.yaml` when the `vector` extra (chromadb) is not installed (athenaeum#3431), so the first `session-end` on an `athenaeum[mcp]`-only install no longer logs a fallback warning. With the extra installed it still writes `vector`; an existing file is never rewritten.
- A storage location that is outside the corpus and purgeable (an off-corpus archive, a vault) is no longer given a new git repository by `open_store(create=True)`, whatever the global `storage.history` says (athenaeum#3239): history would defeat an erasure. A location that declares `backend:` or `history: git` itself, or already has a repository, is unchanged.
- athenaeum imports and runs without the bundled `promptwitness` package (athenaeum#3306). The witness attestation and readout modules now import it lazily, so `athenaeum.corrections` and `athenaeum.transcript_receipts` load without it. When it is missing, attestation degrades to unwitnessed: every `user-stated` claim misses with the new reason `witness-unavailable` and keeps its `user-stated` channel, nothing is reported witnessed, and one warning is logged per process. `athenaeum receipts attest-readout` counts `witness-unavailable` receipts as provenance incidents once the package imports again, so an outage stays visible after the install is repaired. While the package is still missing, the readout says so, reads no witness-side counts, carries `witness_available: false` in `--json`, does not count those receipts as incidents, and exits 0.
- `athenaeum storage move-type` keeps each moved page's file mode and modified time, and no longer discards a page edited while the move ran (athenaeum#3554). The page is read with its version and removed from the source only if that version is still current; a page written meanwhile stays where it is, and the command says how many pages it left in place (`skipped` in the move record). Before, a moved page took the mode of a newly written page and a concurrent edit was deleted with the source.
- The stuck-file and never-ingest ledgers replace only the version the run loaded (athenaeum#3554). If another process rewrote the file in between, the write is skipped with a warning and the other writer's file is kept; the next run rebuilds the entry. Public function signatures are unchanged.
- `athenaeum decompose-page` exits 1 with a one-line `error:` message, not a traceback, when `--report` points inside a store (athenaeum#3554).
- `athenaeum.models` no longer reads files (athenaeum#3486, part of athenaeum#3221). `RawFile` and `AutoMemoryFile` take a required keyword `reader`, and `EntityIndex.read_page_record`, `storage.load_entity_index`, `entity_index_cache.load_entity_index`, `load_with_stats`, `locate_entity_page`, `entity_index_for_uid` and `page_by_uid_filename` take a required keyword `reader`: a `ContentReader` (`size(path)` and a bounded `read(path, max_bytes)`), normally `store.content_reader()`. There is no default; omitting it is a `TypeError`. `intake.discover_raw_files`, `discover_auto_memory_files`, `discover_shape_rule_extra_intake_files`, `discover_raw_backlog_bytes`, `intake_audit.discover_unclaimed_shape_rule_candidates`, `wiki_dedupe.discover_wiki_dedupe_candidates`, `merge.merge_cluster_row`, `shadow_parity.materialise_members` and `intake_destination.vault_page_exists` take the same keyword, because they build those records. `load_schema_list`, `is_page_authorized_at` and `all_sources_authorized` moved from `athenaeum.models` to `athenaeum.storage` and take the reader as their first argument; `models` keeps the pure parsers `parse_schema_list` and `is_page_authorized`. `shadow_parity` now writes its per-case scratch members under `<workdir>/raw/<source>/scope-<id>/` so a store opened at the workdir classifies them.
- `Export.read` and `Export.size` in `storage.local` now refuse a path inside a store location (`LocalRefusal`), as `Export.write` already did. Reads of an operator-named file outside every store are unchanged. `athenaeum decompose-page` (`--resolutions`, `--rewrite-body`) and `athenaeum correct-notes` (the batch file) exit 1 with a one-line `error:` message, not a traceback, when that input is inside a store.
- A page the store refuses to let the entity index read now stops the build instead of silently dropping out of the index (athenaeum#3486). `EntityIndex.read_page_record` raises `PageReadRefusedError` (a `PermissionError`) naming the page and the store's reason when the read is refused (no caller, a denied location, or a path no store location classifies); a missing file, bad UTF-8 or any other `OSError` is still skipped. A process that reads a sensitive or off-corpus location outside the install's own caller (`cli`, `hook`, `scheduled`) now fails there, where it used to read the page unchecked.
- Docs: the README Quick start now says `mcp` in `athenaeum doctor` is OK only after `claude mcp add`, and the upgrading guide documents that `athenaeum doctor` already reports undeclared vault data (FAIL for an unnamed mapping, WARN for an uncovered field) before the first scheduled run (athenaeum#3431). A test now pins that `doctor` reports it, exits non-zero and writes nothing.
- Docs: `docs/extending/storage-adapter-contract.md` describes `read_versioned` and the mode-preserving move (athenaeum#3554).
- Docs: `SECURITY.md` no longer promises to acknowledge a report within 3 business days, confirm it within 10 or ship a fix within 30. It now says reports are acknowledged as soon as practical, that there is no guaranteed response or fix time, and that security fixes go to the latest release only, in a new Continuity section.

### Added

- `erasure.key_source` (athenaeum#3498, athenaeum#3477) chooses where the erasure key lives, by `type`: `local-file` (the default; an optional absolute `path` names the key file), `keychain` (the macOS login keychain, under a fixed service and account; takes no other key) or `1password` (the item that `ref`, written `op://<vault>/<item>/<field>`, names, read through the `op` command line). A type with no implementation is refused at config load, never replaced by the local file. The `keychain` source needs the new `athenaeum[keychain]` extra (`pip install 'athenaeum[keychain]'`, which installs `keyring`) and works on macOS only; without the extra it is refused with that `pip` line.
- `athenaeum storage migrate` (athenaeum#3659, part of athenaeum#3227): moves data an older release kept in a legacy form to its home in the store, one registered step at a time. Without `--apply` it lists each pending step and the locations it would move, and writes nothing. `--apply` takes the run lock, moves each location in its own transaction, then records the store's layout version in `wiki/_storage_layout.json`; an interrupted apply resumes where it stopped, and a second run reports nothing to do. `athenaeum run` (with or without `--dry-run`) refuses to start, exit 2, naming the command, only while the recorded layout version is missing or older AND a registered step finds something to move: a fresh store, or one with nothing to move, is never refused. While no step is registered the check opens no store and `run` is unchanged; each move step has its own entry under athenaeum#3227.
- A storage backend can be written against the protocol alone (athenaeum#3226): five required methods (`read`, `stat`, `list`, `put`, `delete`), with `read_many`, streaming reads, `append`, `move`, leases, fenced writes and change feeds emulated by the facade's helpers when the backend does not declare them. `docs/extending/store-contract.md` holds a worked backend with only the five methods, and `tests/test_store_contract_doc.py` runs it through `BackendConformanceTests`, so the page cannot drift from the code. The extension docs now describe the facade (`open_store`, one backend per location, files, git and memory mixed freely), the machine-local face (`athenaeum.storage.local`), history and sync as optional capabilities (`store.history(location)`, `store.sync(location)`), transactions, screening, and the order of authorization (resolve, authorize, audit, then the backend). `athenaeum run` proceeds on a store declared `storage.history: none`, with no git repository and no `git` process.
- `athenaeum decisions unfold PAGE` reverses a fold (restores a folded page, or queues a proposal when the canonical changed since) or an automatic supersession (clears `superseded_by`, `superseded_claim` and `superseded_at` and records a `reversed` entry in `wiki/_supersessions.jsonl`); dry-run unless `--apply` (athenaeum#3395).
- Reversible retirement for out-of-scope pages (athenaeum#3560): `athenaeum retire --mode tombstone --reason ...` keeps each page (`status: retired`), carries the tombstones folded into it, drops it from recall, the comparator and the entity index, and withdraws the pending merges and question/coordinate items that name it; a page may be named by filename stem. `athenaeum retire --restore` puts it back byte for byte. Both are a dry run without `--apply`.
- A `coordinate` item can be closed with the reserved verdict `dismiss`, recording the answerer and evidence without writing any coordinate. A `never` rule on a content class now also applies to auto-memory notes: the note's class is asked once through the existing reasoning-tier category call and cached, and a covered note is dropped to the drop ledger (athenaeum#3560).
- `athenaeum quarantine release --id <id> [--apply]` releases any pending quarantine record, legacy or parked by the retry schedule, under the run lock (dry run by default); `athenaeum decisions answer --type quarantine` now applies `release` or `discard` (delete the held file and close the record), with `approve`/`reject` kept as aliases; `quarantine requeue` says why it skipped each record (athenaeum#3540).
- A relevance-policy rule can exclude a declared content class: declare it in a `| Class | Description |` table and write `class:<name>` in a rule's Tag cell. A `never` rule on it drops matching facts at intake into the drop ledger, `relevance_policy` reads it back, and a short-name notice can be answered `{"verdict": "dismiss"}` to archive the parked observation without attaching it (athenaeum#3556).
- `athenaeum storage privacy-audit` (athenaeum#3522) prints what screening would change in directory-view writes, grouped by object and outcome (`would_refuse`, `would_rewrite`, `unchanged`). Until screening is switched on for those writes (athenaeum#3225), a view whose store has a classifier records each write in the machine-local `view-privacy-audit.jsonl` ledger: the time, the caller, the namespace, the object's name, its treatment, the outcome and the classes found, never a value. The bytes written are the bytes given, and a failure of the audit never fails the write. `tests/storage_wave/byte_dependent_writers.txt` records what each writer that depends on stored bytes needs before the switch.
- The Claude Code session-start, session-end and pre-compact hooks ship as a console script, `athenaeum-claude-lifecycle`, with a subcommand per hook (athenaeum#3361): `index-check` (index freshness, `config.env`, the stopword cache, credential fetch; never rebuilds in the foreground), `drift-check` (memory files not committed to the knowledge store's git, read-only), `sidecar` (wiki pages matching the working directory), `precompact` (the save reminder) and `session-end`, which starts the detached `rebuild` worker (reference determination, a change-gated, single-flight `athenaeum session-end` ingest and reindex, and the FTS5 secondary index for the vector backend). Each exits 0 on any problem except `rebuild`, which exits 1 when a rebuild aborted. A deployment registers these instead of keeping its own shell copies; the guide [Passive recall via hooks](docs/guides/sidecar.md) lists the `settings.json` entries and the variables they read. `Repository.status()` and `athenaeum.search.vector_index_count()` are new, for the drift check and the index count.
- Internal: `athenaeum.storage.repository(path)` (athenaeum#3519, part of the storage rework in athenaeum#3221): git history, sync and the sync lease for a repository named by a path, for the callers that hold a repository path and no knowledge root and for a surface mounted below its repository's top level. `repository` walks up to the containing repository and returns a `Repository` (or `None` when there is none or git is not installed); `repository_root` and `has_repository` answer the two questions on their own. The handle wraps the existing git functions (head, branch, clean and uncommitted checks, tracked and changed paths, reads and content ids at a revision, merge base, scoped commit, snapshot, restore, pin, fetch, integrate, fast-forward, push) and adds `head_info`, `is_ignored`, `first_commit`, `log` (follows renames), `added_paths` (searches every ref), `remove_paths` (`git rm`, all or nothing), `move_path`, `pull` and `push(upstream=True)`. `pull(ff_only=True, autostash=True, branch=None)` runs `git pull` against the configured upstream when no branch is named and returns `PullResult(ok, returncode, detail)` instead of raising; `push(upstream=True)` runs `git push <remote> [branch]`, so git applies `push.default` and the configured upstream; `PushResult` gains `returncode`. No push passes a force flag, and a branch argument that is a forcing or renaming refspec is refused. Pull and push follow the same git policy as every other storage git command: no prompt, a timeout, and the repository's hooks and signing only when `storage.git.hooks_and_signing` is on. There is no exception for them, so a caller that moves from a bare `git pull` or `git push` to these stops running pre-push and post-merge hooks unless the store opts in. When a live storage facade has a location at, inside or above the repository, every call on the handle first asks that facade's authorizer about each such location (`history.read`, `history.commit`, `sync.fetch`, `sync.push`); a repository no open facade owns asks nobody. The caller rule is the facade's own: a call with no ambient caller is made as `system:unattributed` and the authorizer decides, exactly as for the same operation through the facade, and it is refused outright when the store was opened with `require_caller=True`. A knowledge root holds the off-corpus location, whose reads the default authorizer grants only to an owner caller, so repository work there belongs inside `acting_as(...)` with `cli`, `hook` or `scheduled`. A handle always stands for the containing repository's top level, also when `Repository(path)` is built directly from a directory inside it, so that is what the authorizer is asked about. A path argument, absolute or relative, is resolved as the kernel would resolve it and must stay inside the repository (one that leaves through a symlink is a `ValueError`), and it names one file: it is passed to git as a literal pathspec, never as a pattern. Scoped commits, snapshots, restores and pushes honour the registered raw hold; removing or moving a held raw file is refused. `StorageFacade` gains `repository(location)`, `has_history(location)` and `release_all_leases()`, and the facade's `sync` gains `pull` and passes `upstream=` and `branch=` to `push`. `athenaeum.storage` now also exports `HistoryError` (a new base class of `GitCommandError` and `GitTimeoutError`, which stay `CalledProcessError` subclasses), `WorkingTreeNotCleanError`, `HistoryMismatchError`, `CapabilityError`, `ReadOnlySurfaceError`, `PushResult`, `PullResult`, `PushFailureReason`, `RunLock`, `LockHeld`, `run_lock`, `register_known_commands`, `release_all_leases`, `LEASE_TAKEN`, `LEASE_HELD`, `LEASE_NOT_TAKEN`, and, until athenaeum#3225 removes them, `Store`, `StoreKey`, `StoreConflictError`, `FilesystemStore`, `note_no_restore_point`, `set_raw_hold`, `has_raw_hold` and `DEFERRED_REPORT_SECONDS`. Each is the object its home module defines. Nothing calls the new handle yet, so existing behaviour does not change.
- Internal: The machine-local face of the storage package (`athenaeum.storage.local`) gains what the storage wave's lanes need (athenaeum#3518, part of athenaeum#3221). Processes: `spawn` (detached by default, never waits, same argv vetting as `run`), `run(operator_command=True)` (lifts only the `sh`/`bash`/`zsh`/`env` refusal, for an argv read from operator configuration; a test pins `decision_notify` as the only module allowed to pass it), `run(cwd=<TempArea>)`, `which(path=, executable=True)` (only what `shutil.which` finds), `package_mtime`, and the `TimeoutExpired`, `SubprocessError` and `CalledProcessError` names. Probes: `PathProbe` gains `is_file`, `size`, `mtime_ns`, `ctime_ns`, `ino`, `mtime` and, with `probe(path, listable=True)`, `listable`; `Export` gains `append`, `read_tail`, `iter_lines` and `write(private=True)`. Scratch: `TempArea.path`, `put_json`, `list` and `listen_unix` (a `0600` unix socket in the `0700` directory, refused when the path would pass the 104-byte `sun_path` limit), and `temp(prefix=, max_path_bytes=, keep=)`. Home-anchored kinds: the anchors `home`, `xdg_config`, `xdg_data`, `xdg_state` and `claude_config`, read with `host_file` and `host_dir` (`remove` never follows a link or removes a directory, `remove_if_empty` removes only the kind's own empty directory, `home=` ignores the XDG and Claude environment variables, `root=` is refused for a writable kind). `HostDir.find` is the two-level match; it is not called `glob` because the boundary lint treats that method name as a path access, and `Ledger.read_all` is not called `read_text` for the same reason. Kinds: 30 new registrations (kill switch, stopwords, context-seen markers, 10 ledgers, 4 directories, the quiesce sentinel, the schedule files under the home directory, the notify config and the Claude projects tree), keyed kinds (`{key}` in the relpath, `key=` on the accessor), a `text` accessor, `Area.put(create_only=)`, `present`, `append` and `locate` with non-private directories and one level of subdirectory, `Ledger.append_line`, `read(tolerant=)`, `read_all` and `ensure_writable`, `State.put(indent=, sort_keys=, trailing_newline=)`, `local.sqlite(read_only=, busy_timeout_ms=, fresh=)` (read-only never creates the database file or its directory; for a WAL-mode database SQLite itself may create the `-wal` and `-shm` sidecar files), `sqlite_set_aside`, `dir_info`, `Handoff.rebuild` and `sweep_stale`, and `ensure_cache_root`. Where the issue's table differed from the code that writes the file, the code won: the systemd units and the schedule state directory are at the `home` anchor (`schedule.py` ignores `XDG_CONFIG_HOME` and `XDG_STATE_HOME`). A file kind may now sit inside a directory kind that is registered for `handoff` only (`wiki_vectors_generation` inside `wiki_vectors`), and `quiesce_marker` joins `config` as a kind that may live in a store location; both are pinned by tests. `drop_quarantine` is a private kind (it holds raw intake verbatim), `Area` works on directory descriptors and refuses a symlink at its subdirectory level, `Area.list` returns nested objects as `dir/name`, `Area` no longer requires a private directory kind, `hook_degradation` is now private (its writer creates it `0600`), `topics_trace` and `pii_hazard_shadow` are private kinds because their registry rows hold personal data (their writers still create them with the umask until a lane moves them onto the kind, which then makes them `0600`), `run_summary` is overridable, and a registry row of a store file that waits for athenaeum#3227 may name its interim cache kind (`interim_kind`).
- Internal: Storage-wave lane gates (athenaeum#3602, part of athenaeum#3221): `scripts/lane_preflight.py` prints a receipt and exits non-zero on a line over 100 columns, a bare issue reference, a new import cycle, an `except OSError` that swallows a storage refusal, an edit to the frozen signatures file, a lane-scope breach, a missing eval receipt, an unpushed branch, or a test that fails only on a scratch merge with `origin/develop`. `tests/storage_wave/test_invariants.py` pins the swallowed-refusal scan and checks each machine-local kind's privacy against a catalog of its pre-storage writer's mode; `tests/storage_wave/test_seam_monkeypatch_lint.py` rejects new monkeypatches of `pathlib.Path`, `shutil` and `builtins.open` outside `tests/storage/`, with the `facade_io_counts` fixture as the replacement. A failing frozen-signature test and the lane-scope check now tell a lane not to regenerate `frozen_signatures.txt`. Docs: `CONTRIBUTING.md` names the preflight as the step a lane runs before handing back.
- Internal: `athenaeum.storage.paths` (athenaeum#3505): `resolve_beneath(root_fd, relative, *, external_roots=())`, `open_dir_beneath`, `is_within(path_or_fd, root_fd)`, `is_within_path`, `remove_empty_dirs_under(root_fd, chain)` and the leaf helpers behind them. Standard library only, directory descriptors and `O_NOFOLLOW`, macOS and Linux. `external_roots` is the parameter a later change uses for declared external intake roots; with none given every symlinked directory component is refused.
- Internal: `paths.resolve_beneath(..., stored_name=False)` returns the leaf as given and skips the lookup of the spelling the directory stores (athenaeum#3505). A macOS CI job, `storage-paths-macos` in `.github/workflows/ci.yml` (part of the `CI Required` aggregate), runs the storage suite (`tests/storage`) on a volume that folds case and Unicode normalisation, with two new environment-contract properties (`case_folding_volume`, `normalisation_folding_volume`) that make the folding tests fail there instead of skip.
- `ensure_dir` and `remove_empty_dir` (backends and facade) take a namespace's own directory: a `Ref` named `""` or `"."` (`Ref("raw", "")`, `Ref("pages", "")`) means `raw/` or `wiki/`, and on a backend a namespace name (`ensure_dir("raw")`). Only those two operations accept it; read, put, delete and stat still refuse an empty name, `remove_empty_dir` still refuses a non-empty directory, and the location root and a redirected mount (the journal) are refused. A directory of a namespace that only has files under it (`templates/`, `rules/` of `config`) is now addressable too. A directory is classified by the rule that classifies files (the owning namespace, the `wiki/` prefix and the refusal of case variants), so `config:_schema` or `queue:_verdicts` are refused rather than mapped elsewhere; the correct form is `Ref("config", "wiki/_schema")`. A reserved file name (`_index.md`, `_retired_names.yaml`, `_pending_questions.md`, ...) is never made a directory, nor is a path another namespace keeps a file at (decided by the path, prefixes included, so `config:wiki/_x.json` and `queue:_foo.yaml` are refused). `remove_empty_dir` on a file is a `ConflictError`. `open_store(namespace_modes=...)` also accepts `state`, and then applies the mode to `wiki/_index.md` only: every other state file (`registry.json`, the `_*.json` ledgers) stays `0600`. `ledgers`, `queue` and `quarantine` stay refused. Nothing changes for callers that use none of this.
- `open_store(create=True)` records the directories it made (the knowledge root and each missing ancestor, plus any surface root inside it), and `store.created_root_dirs()` lists them deepest first (athenaeum#3502, part of athenaeum#3243). `store.discard_created_root()` removes exactly those, each only if empty, never recursively: a non-empty directory stops it with `ConflictError` naming it, a directory already gone is fine, and a path that has become a symlink is refused before anything is removed. It is authorized as a `delete`. A failed `open_store(create=True)` now removes the root and ancestors it created the same way. Directories are made one level at a time and recorded as each is made, so a level a peer created meanwhile is never taken for ours and a failure part-way leaves nothing behind; paths are recorded as `normpath(absolute())`; `discard_created_root` refuses up front while the repository or anything else is still in a recorded directory, and is authorized on every location whose directories it removes. Nothing changes for an open that created nothing.
- Storage additions that `athenaeum init` needs to move onto the storage package (athenaeum#3493, part of athenaeum#3243): `open_store(..., seed_message=...)` and `GitBackend.open(..., seed_message=...)` create the repository and its first commit in one step; `StorageFacade.ensure_dir` and `remove_empty_dir` (which refuses a directory with anything in it) create and remove empty directories through the facade's authorization; `open_store(..., create_surfaces=False)` makes only the knowledge root, not `excluded/`; `open_store(..., namespace_modes=...)` sets the mode of new files per namespace (the default stays `0600`); and `HistoryUnavailable` now names the full git command (`git add .`, not `git add`) and records `identity_fallback_tried`. A failure message from `GitHistory.initialize` therefore reads `git add . failed: ...`. `GitHistory.seed(message)` makes the first commit only when HEAD has none (else returns `None`), and `GitHistory.discard_created_repository()` removes a `.git` only when `open(initialize=True)` created it; both are reachable through `store.history(location)`. `seed` leaves held (unscreened) raw files out like `snapshot` does, `seed_message` at open is refused while screening or a raw hold is configured, `discard_created_repository` refuses once commits follow the seed, and a failed `open_store(create=True)` removes any repository it created. `namespace_modes` accepts only `pages`, `raw` and `config` with plain permissions. Nothing changes for callers that pass none of the new options.
- Internal: `athenaeum.storage.local` gains `system_file_target(name)`, `which(name)` and `probe(path)` / `PathProbe` (athenaeum#3467, part of the storage rework in athenaeum#3221): a named system file resolved from a small registered table (`localtime`), an executable looked up on `PATH` (or named by an existing path), and a read-only look at an operator-supplied path (exists, is a directory, is a symlink, resolved) that reads nothing and so does not refuse a store location. `athenaeum.config` now reaches the disk only through `storage.local`: its `athenaeum.yaml` reads and writes use `read_config` / `write_config`, and no behaviour changes. The ledger override `auto_apply_threshold_ledger_override_for` moved from `athenaeum.config` to `athenaeum.calibration` with its signature and body unchanged, because `config` may not import upward; import it from there.
- Internal: `GitHistory.initialize(seed_message=...)` now returns an `InitResult(created, identity_fallback)` and, given a message, also stages everything and makes the first commit with hooks off (athenaeum#2901), setting a repo-local identity when git has none; on any failure it removes the `.git` it made and raises `HistoryUnavailable` (carrying the missing-git text from athenaeum#2778). New `storage.place_file(path, data, *, overwrite=False)` writes an operator-named file through the store that owns the path (create-only, or replacing with `overwrite`) or through `local.export` outside every store, returning `"written"` or `"skipped"`. Both are groundwork for moving `athenaeum init` onto the storage package (athenaeum#3470, part of athenaeum#3243).
- Internal: `athenaeum.storage.dir_view(root, external_roots=())` (athenaeum#3517, part of the storage rework in athenaeum#3221): the door for code that holds only a directory or file path. It generalises `wiki_view` (`wiki_view` and `WikiView` stay, as `dir_view` and `DirView`). New on the view: a `files` space for `_`-prefixed and non-`.md` files (`read`, `meta`, `stamp`, `list`, `dirs`, `put`, `append`, `delete`, `move`), `pages.delete`, `pages.meta`, `pages.list(hidden=True)`, `schema.list`, `present()`, `ensure_dir()` and `remove_empty_dir()`, plus `storage.read_file`, `write_file`, `append_file` and `remove_file` for one file path. A call that addresses a name inside a location of an open store asks that store's authorizer and writes its audit row first; a caller it denies is refused. Ownership is decided per name and by identity, so the innermost location answers (a view over the knowledge root asks the vault for a name under the vault), every open store on the path is asked, and no spelling of a path (a symlink, another case) avoids the check. When the store that owned a directory has been dropped, a view reopens it every way it was opened in this process (same configuration, authorizer and classifier) and asks them all, so dropping a store never drops or loosens its checks; when one of those can no longer be reopened, the path is refused. In a sensitive location files are `0600` and new directories `0700`. A view stores exactly the bytes it is given for now: every write passes one private privacy step that athenaeum#3225 switches on. The filesystem root, the home directory and the machine-local cache root are refused, and a symlinked directory is followed only into an `external_roots` directory the caller named.
- Internal: `athenaeum.storage.facade_for(knowledge_root, config=None)` (athenaeum#3517) returns the open store for a knowledge root, or opens one (never creating the root) and keeps the eight most recently used, one per root and configuration; a store the caller opened itself is preferred. `storage.backend: memory` makes the store facade keep the main store in memory and create nothing on disk; the legacy store refuses it. `Space.meta` and `StorageFacade.meta` are aliases of `stat`.
- Internal: `athenaeum.storage.wiki_view(wiki_root)` (athenaeum#3471, part of the storage rework in athenaeum#3221): a page view over any wiki directory, however it is named and whether or not it exists. `pages.list/read/put(expect=version)` and `schema.read(name)` (a file under `_schema/`) work on the plain files backend, `exists()` says whether the directory is there, and a view registers no store location, so it cannot make a machine-local kind refuse a path later. A missing directory lists empty and reads `None`; `put` creates it.
- Internal: `athenaeum.storage.registry`, the artifact registry (athenaeum#3240, part of the storage rework in athenaeum#3221): every store artifact and every machine-local kind in one list, 144 rows (87 store, 57 local), each with its face, namespace or kind, private, free-text and hand-edited flags, and current and target location. A store row's namespace is checked against the files layout's own classifier, a local row's kind against the `storage.local` catalog, and a test fails when a file or directory name constant in `src/athenaeum` is in neither the registry nor an explicit out-of-scope list. The raise, raise-acceptance, decay-sweep and drop ledgers and the drop quarantine target the store but keep their cache-dir location until athenaeum#3227; nothing moves on disk. `store.ARTIFACT_REGISTRY`, `ArtifactDeclaration`, `PERSISTENCE_CLASSES` and `OPERATIONAL_SCOPES` are re-exported from it with every earlier field unchanged. `tests/test_artifact_registry.py` is replaced by `tests/storage/test_registry_complete.py`, which carries every one of its assertions.
- Internal: `FilesBackend.rel_path(key)` and `FilesBackend.key_for(rel_path)` (athenaeum#3444): the mount-aware mapping between a key and its path relative to the location root, using the classifier `list` uses, plus a public `layout_for(namespace)` and a `redirects` constructor argument for a mount that lives outside the root. The git backend now uses them instead of overriding the files backend's private members; its journal still lives inside the git directory and has no repository path.
- Internal: `athenaeum.storage.local`, the local face of the storage package (athenaeum#3236): machine-local files are reached by registered kind, not by path. A kind is registered for the accessors it may be used through (each refuses any other kind), and is private or not; a private kind's files are `0600` and its directories `0700`, re-applied on every write. The module gives JSON state with compare-and-swap, append-only ledgers, logs and a log handler, secrets, SQLite connections, scratch space, a private directory of named objects, user-named export files, `athenaeum.yaml` read and write, package resources, `run` (the one way to start a subprocess; it refuses `shell=True` and `git`, `cp`, `mv`, `rm` and `tar`) and `handoff(kind).call(...)`, which replaces the `HANDOFF_PATH` sentinel with the kind's directory. It resolves the cache root exactly as `resolve_cache_dir` does, imports only the standard library and `athenaeum.clock`, and refuses a kind whose location falls inside a declared store location (the `config` kind excepted). Nothing calls it yet and no file moves.
- A byte-level storage backend protocol in `athenaeum.storage.backend`, with an in-memory backend and a plain-files backend (athenaeum#3234, part of the storage rework in athenaeum#3221). A backend has five required methods (`read`, `stat`, `list`, `put`, `delete`); `put(expect=None)` creates only, a version string is compare-and-swap, and `ANY` overwrites. Optional fast paths (`read_many`, streaming reads, `append`, `move`, leases, fenced writes, change feeds) are each emulated over the required five when a backend does not declare them. The files backend writes exactly where athenaeum writes today (every file the current code writes under a knowledge directory belongs to exactly one of seven namespaces), keeps today's file modes (new files `0600` with the umask applied, rewrites keep the existing mode), fsyncs the file and its directory, gives `stat` and `put` versions that include a content hash (a listing reports a cheaper stat-based version, athenaeum#3444), and serializes compare-and-swap between threads and processes. Nothing calls the new backends yet, so there is no change to existing behaviour. `athenaeum.storage.conformance.BackendConformanceTests` is the suite any backend can run against itself.
- A storage facade, `athenaeum.storage.facade` (athenaeum#3237, part of the storage rework in athenaeum#3221): one door to stored data over one backend per location, files, git and memory mixed freely (`storage.adapters.<name>.backend`). Every call resolves the locations it touches, asks one injected `Authorizer` about each, writes the decision to the local `access_audit` ledger first when a location is sensitive (a failed audit write fails the call), and only then calls a backend. The caller is ambient (`with acting_as(caller):`, `athenaeum.request_context.Caller`); with none set the facade acts as `Caller.system("unattributed")` and logs once until `facade.REQUIRE_CALLER` (or `open_store(require_caller=True)`) turns that into a refusal. It adds typed helpers (`pages`, `raw`, `queue`, `ledgers`, `state`, `config`, `quarantine`), `queue.answer` as its own operation, `routing.resolve` for field routing and discards, `ref_for_path` (a lexical path-to-reference map that never touches the filesystem), wrapped `history` and `sync`, `move`, `erase` with cache invalidators, and `recall`, which re-filters every hit by the location it came from. The default authorizer adapts the existing read-only, declared-compile and per-vault read checks. The CLI, each MCP request, and the hook entry points now set the caller (`cli`, the request principal, `hook`). `routing.open_store` still returns the legacy store, and nothing else calls the facade yet, so existing behaviour does not change.
- Internal: Tests that pin the wiki-dedupe embedding cache (athenaeum#3430). Each behaviour the 0.32.0 entry lists (the hash key, scoping to the knowledge root, invalidation on an embedder or chunking change, removal of entries for deleted pages, no caching of fallback vectors, rebuild of a corrupt file, no write under `--dry-run`) is asserted in `tests/test_incremental_compile_cost_3399.py::TestWikiEmbeddingCache`, and each fails when its behaviour is broken. Two new tests close gaps: a chunking-parameter change re-embeds every page end to end, and a dry run leaves an already-populated cache file byte-identical.
- Internal: `athenaeum.storage.local` can now express what the callers that will migrate onto it need (athenaeum#3445). A file kind may be registered `overridable`: its accessors take `override=`, a full file path that replaces the cache-relative location while keeping the kind's private mode and accessor binding, and a kind may name an `override_env` that `local` reads itself when no explicit override is given (explicit argument, then env var, then cache default; a blank value means unset). The `audit_log` kind carries `ATHENAEUM_SERVE_AUDIT_LOG` and the new `spend_ledger` kind carries `ATHENAEUM_SPEND_LEDGER`; callers with config pass the result of `resolve_serve_audit_log` / `resolve_spend_ledger_path`, which already folds in the CLI and yaml tiers that `local` cannot see. Parity tests pin each tier against the real resolvers.
- Internal: Store-location refusal in `athenaeum.storage.local` now runs on every write, not only when an accessor is built: state, ledger, log, secret, area, handoff, lock, a log handler's emits, `temp()` and `export()` all refuse a path inside a declared store location, and a store registered after an accessor was created is still enforced. Root-anchored kinds other than `config` are checked too. An open SQLite connection is checked when opened, not per statement.
- Internal: Every cache-side machine-local file the code writes now has a registered kind in `athenaeum.storage.local`: the spend, batch-reservation, batch-reconcile, run-summary, hook-degradation and witness-hook-error ledgers, and the pending-batch, decision-notify, push-failure, zero-yield, recovery-yield, import-memory, full-rebuild, full-compile, ingest, reasoning-trigger, FTS5, vector, spend-limit-notice, repair-debt and store-access-evidence state files. Private flags follow today's on-disk modes. The `cli_tool_bridge` socket is documented as exempt (it lives in a private temporary directory, outside any cache path, and `sun_path` is length-limited), as are the home-directory schedule logs and store-side files. A test compares the catalog with a scan of the source's file names, so a new unregistered cache file fails. Nothing calls the new kinds yet and no file moves.
- Internal: A git backend, `athenaeum.storage.backends.git` (athenaeum#3235, part of the storage rework in athenaeum#3221): the files backend plus two optional capabilities, `history` (snapshot, commit, restore, read and list at a revision, changed keys, content ids, pinned blobs, uncommitted keys, deletion messages) and `sync` (remote, fetch, integrate, push, rewritten-history check). History is declared, and `GitBackend.open` refuses when the declaration and the repository disagree. Its `journal` namespace lives inside the git directory, so it is never staged. Every whole-tree operation takes an `exclude` set: a held raw file is never committed, a restore keeps it (parked inside the git directory while the tree resets, plus whatever the registered raw hold keeps out of commits), an integrate whose changes would alter it is refused rather than reverting it, and a push is refused when an unpushed commit, merge commits included, carries it. The 39 git functions in `athenaeum.store` moved there unchanged and are re-exported under their old names, so no importer changes; a new optional `exclude` argument on the whole-tree commit and on the merge commit are the only edits to moved bodies. Nothing calls the new backend yet, so there is no change to existing behaviour.
- Transactions over compare-and-swap, fenced leases and a shared run lease in the storage package (athenaeum#3238, part of the storage rework in athenaeum#3221). `athenaeum.storage.txn` writes several objects crash-safely on any backend: `store.transaction()` stages compare-and-swap puts and deletes, writes a journal (`journal:txn/<id>`, outside history) holding its owner lease (name, holder, fence) and every step with the version it expects, then applies them in a fixed order (new vault versions, then page writes, then page deletes). A vault version is addressed by its content (`records/<page_type>/<uid>/<content_hash>`) and is never overwritten; a transaction never deletes one, because a compare-and-swap on a create-only record cannot see a new page that references the same content, so a deleted page's versions are left for `store.sweep_vault()`, which reads every reference itself, refuses when a page is unreadable, and deletes nothing younger than the grace period. Every commit, recovery and sweep runs under a short `txn` lease (`store.lease(name, wait=...)` retries a held lease with backoff; `txn` waits up to 30 seconds), so a commit never needs the `run` lease and never fails because a run is in progress. Recovery replays the journals of owners that no longer hold their lease whenever a lease is acquired fresh, applying each step by compare-and-swap and skipping any step whose object changed since; a journal that cannot be decoded or that a location refuses for good is moved to `journal:quarantine/<id>` (its page targets stay protected from the sweep, and `athenaeum doctor` lists them), while a transient failure leaves it in place for the next acquisition. `athenaeum.storage.lease` adds leases with a fence that only grows (a release expires the record instead of deleting it), renewal from a thread while held, a `lost` flag, and in-process re-entry: a `store.lease("run")` inside a `RunLock`, or a `RunLock` inside a `store.lease("run")`, joins the hold, and two distinct `RunLock` objects still exclude each other. The memory backend now declares `lease` and `fenced_writes` and refuses a stale fence atomically; on a compare-and-swap-only backend a paused holder can still write but never over a newer version. `RunLock` and `sync_lease` keep their public API and their kernel `flock` (so a crashed holder still frees the lock at once) and now also hold the shared `run` and `sync` lease records, written under `.athenaeum/journal/lease/` (inside the git directory for a repository); a lease holder whose process is gone is taken over without waiting for its TTL, and a forked child inherits no holds.
- Screening, adoption of dropped raw files and vault locations in the storage facade (athenaeum#3239, part of the storage rework in athenaeum#3221). `athenaeum.storage.screen` finds what a rule acts on through an injected `Classifier` (`classify(text, *, page_type, source) -> list[Span]`; `athenaeum.sensitivity_routing.SensitivityClassifier` implements it and `open_store` builds it from config when value routing is on). A `raw.put` (and a queue, quarantine or page put) now authorizes every location it will touch, including each vault, then writes the vault records, then calls the `SourceStamper` once on the screened bytes, then writes the screened text. A value whose class rule is `to: []` is replaced in memory and handed to nothing, so it reaches no backend, journal, history commit, snapshot or push; a class with no rule is refused. A raw file an outside program drops in `raw/` is unadopted until `store.raw.adopt()` screens it in place by compare-and-swap (stamper called once per adoption) and records it in the screened ledger, which stays at `<cache>/raw-screened/<digest>.json`, now registered as the `raw_screened` kind; unadopted files are left out of `raw.list`, `history.commit`, `history.snapshot` and `sync.push`, and the facade registers the same hold for whole-directory commits made behind it. `store.vault.read` and `store.vault.resolve` are the vault read join, authorized and audited by the facade. Off-corpus is an ordinary vault location: `erase_off_corpus_record` and `append_verdict_off_corpus` take `store=` to write through the facade at the same on-disk paths. Nothing moves on disk.
- Internal: The storage boundary lint, in report mode (athenaeum#3241, part of the storage rework in athenaeum#3221): `pytest -m storage_wave tests/storage_wave/test_storage_boundary.py` walks every module under `src/athenaeum` outside `storage/` and fails one case per module for each direct file, process or git access (eight rules: file calls, Path methods, subprocesses, the `.git` literal, imports of `store`, `atomic_io`, `runlock`, `sync_lease`, `store_conformance` or a storage submodule other than `storage.local`, `getattr` with a file-method name, a lambda or local function handed to `handoff().call`, and a caller set below tier 7). The marker is deselected by default, so `pytest` stays green while the worklist is red. `tests/storage_wave/owners.csv` assigns every test file to a wave lane (generated by `scripts/storage_wave_owners.py` from the wave issues' scopes), `done/<lane>.txt` is a ratchet that fails when a finished module regains a hit, `frozen_signatures.txt` pins the `Path`-bearing functions that other lanes import, and `scripts/storage_wave_check.py <lane>` fails when a branch touches a file outside its lane. `tests/test_import_budget.py` now budgets which heavy modules an import may load instead of pinning the exact transitive sets. Test tooling only; no hit is fixed.
- `StorageFacade.content_reader()` and `storage.content_reader_for(knowledge_root, config)` return a reader of store content for callers that hold a path: every read is classified by the path's text, checked and audited like `StorageFacade.read`, and a path no location classifies raises `UnclassifiedPathError` and is never read from the local filesystem (athenaeum#3486). `Backend.read` and `StorageFacade.read` take `max_bytes`, and a backend can declare a `size` capability (`FilesBackend` and `MemoryBackend` do) so a size check does not read the file; `StorageFacade.size(ref)` uses it. A backend written before `max_bytes` still serves an unbounded read.
- Internal: A directory view reads a file with its version (`DirView.files.read_versioned(name)` and `.pages.read_versioned(name)`, athenaeum#3554), and `files.stamp(name)` reports the file's permission bits as `mode`.

### Fixed

- `librarian.auto_supersession_enabled` now does what it documents (athenaeum#3395): with it on, an accepted supersession verdict retires the superseded page instead of only dropping the contradiction from the decision queue; if retiring fails the verdict is queued and the failure logged. Default unchanged (off), and with it off contradictions are queued as before.
- A tier-3 merge's prose now stays above the footnote block on every transport, and a new block under a footnote definition is no longer swallowed by it (athenaeum#3644). The full-echo merge (the sync and batch fallback) now moves trailing prose above the definitions like the ops and append transports; a list item, blockquote or thematic break directly under a definition ends that definition instead of continuing it, so `repair --trailing-prose` also fixes pages with such tails; and an `insert_after` anchored on a definition line is separated from it by a blank line, so a new claim is no longer glued into a citation's source text. A plain prose line directly under a definition is still a lazy continuation. `repair --board-retellings` no longer keeps listing a page that stopped qualifying while a compare-and-swap retry re-read it.
- A correction batch applied on a later calendar day than its `observed_at` no longer defers its own later fields (athenaeum#3621). The equal-rank date tie-break now compares against the page's `updated:` as it stood before the batch first wrote the page, not the stamp its first field had just left, so a multi-field batch from one writer applies every changed field. A page touched by anything else since, including an earlier batch in the same run, is still compared at its current stamp, so cross-writer arbitration and the same-day same-writer rule (athenaeum#1803) are unchanged.
- Storage path primitive (athenaeum#3505): a read that raced a delete of the same record raised `BackendKeyError` instead of `NotFoundError`; reading, statting, appending to or deleting a record on a case-insensitive volume listed its whole directory (about 110 times slower in a directory of 5000 files), and now opens the name directly, with the stored spelling read from the opened file on macOS when a write needs it; a machine-local kind under a directory that can be passed through but not listed raised `PermissionError` from every accessor; and two directory descriptors were left open when a containment check or an override path was refused.
- `GitBackend.open(initialize=True)` without a `seed_message` now raises `HistoryUnavailable` when git is missing or `git init` fails, as its docstring promised, instead of letting a `FileNotFoundError` or `CalledProcessError` escape; it shares the seeded path's code and removes the `.git` it made. `open_store(create=True)` then takes back the root it created.
- The storage-wave guards close the gaps a wave lane could pass through (athenaeum#3481, follow-up to athenaeum#3241): `scripts/storage_wave_check.py` and the done ratchet reject a `done/<lane>.txt` entry that `module_lanes.csv` assigns to another lane or to none, so a lane can no longer widen its own scope by listing a module; changed files are read with `git diff --no-renames`, so renaming a forbidden file to an allowed name is caught; and a new `Storage wave lane scope` CI job, required through `CI Required`, runs the check on every pull request whose branch resolves to a lane (`--resolve-lane` reads a lane id in the branch name, or the lane the branch's issue is assigned to). The boundary lint now also flags `builtins.open`, `io.FileIO`, `os.truncate`/`chown`/`renames`/`removedirs`, `gzip`/`tarfile`/`zipfile`/`shelve`/`dbm` opens and `logging.basicConfig(filename=...)` (R1); `os.popen`, `os.posix_spawn*`, `asyncio.create_subprocess_exec`/`_shell`, `multiprocessing.*` and a dynamic import of `subprocess` through `importlib.import_module` or `__import__` (R3); and a Path method reached through a module attribute such as `config.WIKI_ROOT.read_text()` (R2). Calls into `athenaeum.storage.local` are exempt however it is imported. No module in the tree gains a hit. Test tooling only.
- `RawFile.content` refuses an oversize raw file before reading it (athenaeum#3482, regression from athenaeum#3475): it checks `stat` first and then reads at most the limit plus one byte, so a 512 MiB sparse file against a 5 MiB limit peaks at about 1 KiB instead of 512 MiB. `storage.local`'s `export(...).read` takes an optional `max_bytes`. `load_schema_list` returns `[]` again when the schema path is a file, and the models read path no longer expands `~`. Not changed here: models still reads wiki and raw store content through `export`, and `export(...).read` still does not refuse store paths; that waits for a reader supplied by the caller (athenaeum#3244).
- A transaction whose commit succeeded no longer raises when its journal cannot be deleted afterwards (athenaeum#3452): the delete is a compare-and-swap on the journal version the commit wrote (so it cannot remove a journal an erase rewrote), a failure or a lost hold is logged and the journal is left for recovery, which counts every step as already applied. A `RunLock` polling with `--wait` while a plain `store.lease("run")` holds the record puts the lockfile's earlier metadata back and its `LockHeld` names the lease's holder, not the waiter; while it is taking the record the lockfile carries its own pid and a fresh heartbeat, so a contender never auto-breaks it on the previous holder's stale one. When a root gains a git repository, journals, quarantine and deferral records and the lease fences under `.athenaeum/journal` move into the git directory on the next lease or `RunLock` use (the higher fence wins; nothing already at the new location is overwritten). The move runs under a flock in the git directory (concurrent processes take turns), fsyncs each copy and its directory, clears staging leftovers of a killed mover, and fails closed: if anything is left behind, or a lease is still held in the old location, `JournalTransitionRefused` says so (a `RunLock` raises a `LockHeld` with that message) instead of returning a journal that is missing objects. While a move is unfinished an erase also scrubs the old location and deletes staging copies, so an erased value cannot be replayed later.
- The environment-variable check now covers every variable name read under
  `src/athenaeum`, whatever its prefix, not only `ATHENAEUM_*`; a name must be
  documented or sit on a short allow-list of host- or OS-owned names with a
  reason. `JEV_BASE_URL` (which redirects where decision text is sent) and
  `KNOWLEDGE_REBUILD_TIMEOUT` were read but documented nowhere; both are now in
  `docs/reference/environment.md`, with `KNOWLEDGE_ROOT`, `KNOWLEDGE_RAW_PATH` and
  `KNOWLEDGE_WIKI_PATH`. A stale code comment that named a script outside this
  repository is replaced by a description of the variable.
- `Meta.key` from the files backend's `stat` now names the file as its directory stores it, so on a case- or normalisation-folding volume two spellings of one lease name are one hold and one record, not two (athenaeum#3513). The leaf only: directory components keep the caller's spelling. `athenaeum.storage.lease.acquire` canonicalises the name through the backend before it keys the hold table, so `LeaseHandle.name` is the stored spelling when the lease file already exists.
- The refusal for a directory view over a root whose store can no longer be reopened now says what lifts it: opening the store again with the very same option objects (athenaeum#3554), or a process restart; before, it said only to open the store again (athenaeum#3513).

### Security

- `erasure.key_source.path` is refused at config load when it climbs out through a symlink with `..` (such as `link/../key`), because the check and the writer would name different files (athenaeum#3554). Purging a key whose path is a symlink is refused and removes nothing: unlinking the link would have left the key behind while reporting it purged.
- A symlink under `raw/` no longer decides by itself what the store reads: only folders listed under `storage.intake_roots` are followed, read only (athenaeum#3506), and a symlinked file can no longer be used to read or append to a file of another namespace (athenaeum#3513). See the two entries under Changed.
- The storage package decides "is this path inside that root" in one place, `athenaeum.storage.paths`, by comparing the device and inode of opened directories instead of path strings (athenaeum#3505, part of athenaeum#3221). Two bugs of the string approach are closed: a differently-cased spelling of a store location (`/x/KNOWLEDGE/k` under `/x/knowledge`) on a case-insensitive volume was judged outside the store, and a path through a symlink followed by `..` was checked one way and written another. `athenaeum.storage.local` now refuses an override whose `..` follows a symlink instead of collapsing it textually. `FilesBackend` refuses a symlinked directory component (a symlinked file inside the location is still read and listed) and resolves every key through one directory descriptor, so swapping a directory for a symlink between the check and the write cannot redirect the write. `StorageFacade.discard_created_root()` removes the directories `open_store(create=True)` made through no-follow directory descriptors, so a directory swapped for a symlink after its check can no longer make it remove empty directories under the link's target.
- Follow-ups to the path primitive found in review (athenaeum#3505). A store location that does not exist yet is matched the way its volume will match it once it does: a case alias or a Unicode normalisation variant of a store still to be created (`/x/KNOWLEDGE/k` before `/x/knowledge` exists) is inside it, where it was judged outside. The raw-intake hold and the per-store git hooks-and-signing setting are looked up by directory identity, so a case-aliased spelling of the repository path no longer misses the hold (held raw files were committed) or the setting. The lock file beside a `state` kind gets the same store-location check on its open directory as every other local write, and that check can no longer be left out by omitting an argument.
- A hanging or prompting git can no longer stall a run, and athenaeum's own commits no longer run repository or user hooks by default (athenaeum#3507; see the entry under `### Changed`). Every git command the storage package starts has a timeout, no standard input, no terminal and no credential prompt.
- Decision-provider redaction fails closed, and `JEV_BASE_URL` must be `https` (athenaeum#3478). `ATHENAEUM_<KNOB>_DECISION_PROVIDER_REDACT_OUTBOUND` accepts `true`/`1`/`yes` and `false`/`0`/`no`; unset or empty falls through to the next source, and any other value (`on`, `enabled`, `y`) now raises a configuration error naming the variable instead of turning redaction off. The Jev backend refuses a non-`https` base URL, so the bearer token is never sent in the clear. `docs/reference/environment.md` now says redaction covers email addresses and phone numbers only. `scripts/check_env_docs.py` now lists env reads whose name is not a constant (f-strings, parameters, aliased `os.environ`, `dict(os.environ)`) for review; it does not fail on them.
- Decision-provider payloads are redacted unless the deployment explicitly sets
  `redact_outbound: false` (see the entry under `### Changed`).
- `witness_hook_errors.jsonl` is registered as a private `storage.local` kind (`0600`, directory `0700`), because a hook error record may carry prompt fragments. Today's writer still creates it with the umask; it becomes private when it migrates onto the kind (athenaeum#3445).
- Storage transactions: erase reaches vault versions and journals, the sweep no longer starves writers, and every step is fenced (athenaeum#3453, follow-up to athenaeum#3238). `facade.erase(ref)` now also deletes, at once and ignoring the sweep's grace period, every content-addressed vault version `records/<page_type>/<uid>/*` of the page in every location that holds pages (`uid` defaults to the page name's stem; pass `uid=` to reach a ref without a `page_type`, across all types), and removes the page's steps from every pending and quarantined transaction journal: the journal is rewritten without them, or deleted when nothing else is left, so a recovery can never write the value back; a journal that cannot be parsed and names the page is deleted. Erase runs under the `txn` lease and the write barrier, fences every delete, refuses before deleting anything when a location holding a version denies `delete` or is non-purgeable, and is audited like any other call on a sensitive location. It does not undo a transaction staged before the call and committed after it, and a version history (git) keeps what it already committed. A journal step is scrubbed only for the page's own `(location, key)` and for vault versions of the uid at a location the caller may delete on, never a pending write to anywhere else, and the scrub is audited. Erase bumps `journal:erase-epoch`, so a transaction staged before it raises `TransactionConflict` instead of writing the erased bytes back; it takes the `txn` lease as a storage-internal hold, so it needs `erase`/`delete` on the locations involved, not `put` on the default location; and a page ref with neither `page_type` nor `uid=` is refused instead of reporting success. `store.sweep_vault()` scans references and candidates without the `txn` lease or the in-process barrier and re-checks only the candidates under both, in batches of 64 with a pause between batches: it re-reads pending journals and every page created or changed since the scan began, so a commit during a 36 s sweep now succeeds at once (it waited about 6.6 s for an 8 s sweep and failed after 30 s for a 36 s one). The in-process write barrier now gives up after 30 s with `WriteBarrierTimeout` (a `LeaseHeldError`) instead of waiting forever. Every transaction step, on every location, checks the lease before it writes or deletes (`fenced_put` for puts, `verify()` before deletes), so a holder taken over mid-commit writes nothing more on a non-home location either; recovery replays through the same checks. A journal that keeps failing with a permanent permission error (EACCES, EPERM, EROFS) is counted in a side record `journal:deferred/<id>` and quarantined only after five such errors spread over an hour (a flap, other errors and an authorizer refusal never quarantine); `store.requeue_journal(id)` puts a quarantined journal back for replay, the quarantine and deferral writes are fenced, and `athenaeum doctor` has a new `deferred_journals` check that warns, with id, age and attempts, about any `txn/` journal still pending after an hour.
- The storage facade's default authorizer now decides a vault read by who is asking (athenaeum#3449, part of athenaeum#3237). `system:cli`, `system:hook` and `system:scheduled` read vaults as the command line does today; `system:unattributed` (a call with no caller set, including a thread started inside a call) and `system:serve` (the server process outside any request, such as a `list_tools` call) read none; a request principal is asked of the per-caller `vault_read_allowed(caller, location)` predicate, which `athenaeum.vault_read_gate.caller_vault_read_check` builds over today's per-vault read grant and audit, and is refused when none was supplied. One facade can therefore serve many requests without sharing one request's answers. A location outside the corpus but not marked sensitive stays gated exactly as `surface_read_permitted` gates it today (kept on purpose, consistent with athenaeum#3161), and the facade's `delete` and `move` refuse a location that is neither versioned nor purgeable, as the legacy store does. An identity provider that raises now fails only the tool calls that need a principal, not every tool. `open_store(vault_read_allowed=...)` now takes `(caller, location)`; nothing else calls the facade yet, so existing behaviour does not change.
- A private value whose class has no vault now cannot reach a backend, the transaction journal or git history through the storage facade (athenaeum#3239): it is replaced before anything is written, an unscreened raw file dropped in `raw/` is kept out of `raw.list`, snapshots and pushes until it is adopted, and a push refuses commits that already hold such a path.
- Storage facade screening follow-ups (athenaeum#3457, from the review of athenaeum#3454). Ledger rows are now screened: each in-store ledger declares which fields can carry free text (`athenaeum.storage.ledger_text`), a private value in a declared field is routed or discarded like any other free text, and a private value in any other field refuses the write, so a ledger writer cannot put free text where it declared none; a test fails until a new ledger is declared. `raw.append` screens the whole resulting file (a value split across two appends is caught) and records it as screened, so the file stays in `raw.list` and is not held back from history or push; an append to a file dropped by an outside program adopts it, or refuses and leaves it held when adoption would. The vault read join now applies the class `read_policy` by default, before any location is asked, for the caller's audience (the owner `system:cli`, `hook` and `scheduled` is trusted, anyone else reads only an `access: open` class unless `open_store(caller_audience=...)` grants roles); `authorized=` can only narrow it. Facade screening now hands a recogniser the note's own frontmatter and refuses an unrouted class up front, as the legacy screen does. A push on a branch with no commits returns a `PushResult` instead of raising. `SensitivityClassifier` now calls `refuse_unrouted_value_classes` before every scan, so a class value routing would route but no rule places fails every screened write, not only a write that matches it. A private value in a ledger row's key is refused whether or not the field is declared free text.
- Store content read through `athenaeum.models` is now checked and audited by the store: the read sites that used `storage.local.export` (raw files, auto-memory files, wiki pages, schema tables, source pages of pending decisions) go through `StorageFacade`, so a sensitive location's read grant and its access audit apply, and a path outside every store location is refused instead of read (athenaeum#3486) A file in an auto-memory scope linked to a folder outside the knowledge directory is read through the store when the link is a declared intake root (`storage.intake_roots`, athenaeum#3543), and refused otherwise.
- `storage.repository(path)` now asks the same stores whether or not their facades are still alive (athenaeum#3513, follow-up to athenaeum#3519). Before, a call asked only the facades the garbage collector had not yet taken: once a store's facade was dropped and collected, every repository call on its root ran unasked, and until then a read could be refused or allowed depending on collection timing. Now every way a location was opened in this process is asked, as a directory view does it: a dropped store is reopened first, facades opened the same way are asked once, and a root whose opening can no longer be repeated (or that fails to reopen) refuses the call with `LocalRefusal`. A repository no store was opened on in this process still asks nobody. A forgotten root refuses the repositories at the place its store was, not every repository in the process: a store opened by a spelling the kernel cannot resolve (`t/new/../k` where `new` never existed) used to refuse every repository call once its description was forgotten. That place is the one the kernel resolved when the store was opened (through a symlink and `..` in the kernel's order, not the textual collapse) and is followed by directory identity if the directory is renamed; a recorded place that can no longer be resolved refuses every repository call. Separately, `tracked_paths(prefix)` and `read_path_at(path, rev)` are now authorized on the locations that hold the named path and, for a prefix, the locations below it, instead of on every location in the repository, when the path is in the working tree and no part of it is a symlink (otherwise the whole repository is asked about, as before); so reading `raw/` on a knowledge root is no longer refused because the caller may not read the off-corpus location beside it. A path inside a refused location, a prefix that covers one, and the unscoped `tracked_paths()` are still refused, never filtered. Every other call still asks about the whole repository.
- The local storage face closes its remaining reopen and write-through windows (athenaeum#3513, follow-up to athenaeum#3530). The `log_handler` stream is now built on a checked descriptor on every open, including the lazy reopen after `close()`, instead of letting `logging.FileHandler` reopen by path. `sqlite` keeps the checked descriptor open across `sqlite3.connect` and, for read-only opens too, refuses (`LocalRefusal`, connection closed) when the database `sqlite3` opened is not the file that was checked. Appends (`ledger`, `log`, `log_handler`, `Area.append`, `export().append`) refuse a file with more than one hard link, which identity containment cannot see; the module docstring now states what identity containment cannot detect (hard links, Linux bind mounts). `Area.append` on a symlinked leaf raises `LocalRefusal` like `Area.read`, and `Area.list` lists by descriptor, refusing a directory swapped for a link into a store.
- The remote MCP server's identity-refusal audit write now also swallows a `LocalRefusal` from the local face (for example a hard-linked audit log), as it already swallowed an `OSError`, so the refused request still gets a clean 401 instead of crashing the session manager. A cache override under a directory the identity check may not search takes its own parent as anchor instead of raising (athenaeum#3513).
- The write guards in `athenaeum.storage.routing` now decide containment by file identity instead of resolved path strings (athenaeum#3513, follow-up to athenaeum#3505). `read_only_surface_of`, `declared_compile_refusal_of`, `vault_for_path`, `validate_indexed_surfaces` and the wiki-overlap test of `resolve_indexed_surfaces` and `gathered_surface_mounts` use `athenaeum.storage.paths`, so a case alias or a symlinked spelling of a read-only, compile-refused or sensitive surface is that surface. A path the kernel cannot resolve is now reported as protected (and an unresolvable indexed root as overlapping) rather than raising or passing. The same change moves `local._anchor`, `local._ensure_dir` and `PageLocator.surface_of` onto the primitive.
- The storage path ratchet test counts per call site instead of per function, and now also covers `is_relative_to`, `os.path.commonpath` / `commonprefix`, `x in <expr>.parents`, path-shaped `startswith` and `realpath` / `normpath` imported by name (athenaeum#3513). A second banned call added inside an already-allowed function is caught.
- `discard_created_root` removes only the directories this open created (athenaeum#3513): each one's `(st_dev, st_ino)` is pinned when it is made, and a directory that has been renamed away and replaced by another under the same name is refused with `ConflictError`, before anything is removed and again at its own removal.
- A directory-view listing keeps the facades it reopened for its start gate alive for the whole walk (athenaeum#3513, follow-up to athenaeum#3529): with nine or more descriptions of one root, a nested location that a dropped description refuses was listed (names only).

## [0.32.0] - 2026-11-28

**Summary.** 0.32.0 has two themes. The first is that athenaeum no longer
guesses which fields are private: only fields a `storage.routes` rule names are
kept off the page, and the two older field tables are removed. The second is
safer unattended runs: API spending now has default dollar limits, the nightly
`athenaeum run` waits for a busy run lock instead of exiting, and a refused lock
names its holder. It is a MINOR release because it removes configuration keys
and built-in defaults, adds a flag and a status field, and carries two breaking
changes. `athenaeum.__all__` is unchanged.

For most users:

- Breaking changes: three entries are marked `**BREAKING:**`, and each has a step
  below. (1) The built-in private-field lists (`emails`, `phones`,
  `former_emails`, `alt_emails` for the `pii` class, and every field for any
  other class mapped outside the corpus) are gone; an install that relied on
  them has undeclared vault data, and `athenaeum run` and the contact writers
  refuse to start until a `storage.routes` rule names the fields. (2)
  `storage.excluded_fields` and `storage.excluded_read_mapping` are removed and
  refused at first use. (3) `athenaeum.config.load_config` and
  `athenaeum.models.PageLocator` are removed; import `load_config`,
  `PageLocator` and `load_entity_index` from `athenaeum.storage`.
- Behaviour changes: API spending is limited to 10 US dollars per run and 20
  US dollars per day unless you set `spend.max_usd_per_run` or
  `spend.max_usd_per_day`. A real `athenaeum run` waits up to 3600 seconds for a
  live holder of the run lock (`--wait 0` restores fail-fast). `athenaeum
  disable --compile` now also stops `ingest`, `drain` and the other model-calling
  commands, and the two model-client builders take a required `aspect`
  argument. The corrections ledger names records by ordinal, so a script reading
  the old keys needs the new ones.
- Security-relevant: a correction value rejected for an unlisted field is no
  longer written in plain text to the committed corrections ledger or the handoff
  note (see `### Security`).

**Upgrading from 0.31.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If `athenaeum.yaml` maps any class to a location outside the corpus (for
   example `pii: excluded`), run `athenaeum storage status --suggest-routes` and
   copy the printed `storage.routes` entries into `athenaeum.yaml`. They
   reproduce the previous behaviour exactly. Then delete `storage.excluded_fields`
   and `storage.excluded_read_mapping` if you set them. An install with no
   location outside the corpus in use needs neither step.
3. If a run may spend more than 10 dollars, or a day more than 20, set
   `spend.max_usd_per_run` or `spend.max_usd_per_day` in `athenaeum.yaml`. Set a
   key to `null` (or the environment variable to `none`) to turn a limit off. A
   first large import may need a higher limit.
4. If a scheduler step runs `athenaeum run` with its own timeout, make that
   timeout longer than 3600 seconds, or pass `--wait` explicitly.
5. The old read-flag names (`with_pii`, `include_excluded`, `--with-pii`,
   `--include-excluded`, `--excluded-fields`) and the `athenaeum retire-pages`
   alias still work in this release and print a notice. The 0.31.0 notes said
   they would go in the next minor release; they did not. No release is
   committed for their removal yet (athenaeum#3378 tracks it), so rename now
   (`include_sensitive`, `--sensitive-reads`, `athenaeum retire`).
6. If you run `athenaeum disable --compile` or `ATHENAEUM_DISABLED=compile`,
   note that `ingest`, `drain` and the other model-calling commands now stop
   too. Code that builds a model client outside the CLI must pass `aspect`.

### Removed

- **BREAKING:** athenaeum no longer assumes which fields are private (athenaeum#3170). A class mapped to a location outside the corpus used to get a field list nobody wrote: `emails`, `phones`, `former_emails` and `alt_emails` for the `pii` class, and every field on the record for any other class. Both defaults are gone: only fields a `storage.routes` rule names are kept off the page. An installation whose `storage.mapping` sends a class to such a location with no rule naming it now has undeclared vault data. `athenaeum run`, correction processing, the contact writers (`repair` of contact records and bounce marks, `attribution place`), `correct-notes`, `ingest-answers`, and `storage migrate-pii --apply` / `storage move-type --apply` refuse to start and write nothing. A read that asks for sensitive values raises `UndeclaredVaultDataError` instead of reporting the fields as absent. Ordinary recall, `athenaeum doctor` and `athenaeum storage status` keep running and report the condition. No record is moved, rewritten or deleted, and athenaeum never edits `athenaeum.yaml`. The inline-contact lint now warns about a frontmatter field only when a rule routes it off the page and the page still carries a value. **Upgrade step:** run `athenaeum storage status --suggest-routes` and add the printed `storage.routes` entries to `athenaeum.yaml`; they reproduce the previous behaviour exactly. For the usual `pii: excluded` mapping that is `- page_type: person`, `fields: [emails, phones, former_emails, alt_emails]`, `to: [excluded]`. Delete a field from the printed rule to keep it on the page from now on (values already stored stay in the location and the status command lists them), or move it to its own rule with `to: []` to stop storing it. The same command lists each location, field name and record count no rule covers, with no values. An installation with no location outside the corpus in use is unaffected.
- **BREAKING:** `storage.excluded_fields` and `storage.excluded_read_mapping` are removed (athenaeum#3173). A `storage.routes` rule names its page type and its fields directly, so the two tables and the surface-class indirection between them said nothing a route does not. The config resolvers for them and the built-in `person` to `pii` read mapping are deleted; `storage.route_for` reads `storage.routes` and `storage.mapping` only. A configuration that still sets either key is refused by the first command that reads or writes a routed field, with the `storage.routes` entries that reproduce what the keys did (the same entries a configuration without the keys gets from `athenaeum storage status --suggest-routes`); `athenaeum doctor` and the config-load log list the keys as removed. An empty value is not a setting. No file moves: a record written under the old keys stays where it is and is read through the route that names its location. `storage.mapping` is unchanged and stays the short form of a whole-page-type route. **Upgrade step:** start any command that reads or writes a routed field, such as `athenaeum run`, copy the printed `storage.routes` entries into `athenaeum.yaml` (merge them with any `routes:` list you already have), then delete `storage.excluded_fields` and `storage.excluded_read_mapping`. For the usual `pii: excluded` mapping with the contact fields that is `- page_type: person`, `fields: [emails, phones, former_emails, alt_emails]`, `to: [excluded]`. A page type that was its own class (`storage.mapping.<type>` plus a field list) gets a whole-page rule that replaces the mapping entry. A location that holds fields must be marked `sensitive: true`. A correction run that still sets the removed `librarian.corrections.sensitive_fields` key now prints `storage.routes` entries as its replacement. A surface class named in `storage.mapping` now reads the fields that `storage.routes` sends to the location it maps to, so a routes-only configuration no longer returns an empty `contact` for `surface_class="pii"` (athenaeum#3224).
- Two internal modules, `athenaeum.not_a_conflict` and `athenaeum.comparator_instruments`, are deleted with their tests. Neither is in `athenaeum.__all__`, so this is not a breaking change under the stability policy, and nothing in the package or its tests imported either; code that imports one directly now gets an `ImportError`.

### Changed

- `athenaeum disable --compile` (and `ATHENAEUM_DISABLED=compile`) now also stops `ingest` (including `--if-triggered`), `drain`, `dedupe wiki-pages`, `recompile plan` and `recompile apply`, `audit`, `description backfill` and `decisions recompare` (athenaeum#3374). Before, only `run` and `session-end` honoured it, so a scheduled `ingest --if-triggered` kept calling the model while compilation was supposedly off. Each now exits 0 with the same one-line JSON `noop` summary `run` prints and builds no model client; per-turn recall keeps its client. The two model-client builders, `build_llm_client` and `build_decision_client`, take a required `aspect` argument (`compile` or `recall`) and raise `athenaeum.killswitch.DisabledError` when it is disabled; a caller that builds a client outside the CLI must now pass it.
- Tier map (athenaeum#3325): 102 modules re-placed by their job rather than their imports, `tier_exceptions.txt` regenerated (58 to 34 entries), `from athenaeum import <name>` of a non-submodule is now reported, `chromadb`/`onnxruntime` are tracked with `search` as their only home, and storage-importer and stale-exception cases are report-only until athenaeum#3225.
- `athenaeum.storage` is now a package (athenaeum#3232). The module moved unchanged to `athenaeum.storage.routing`, and every name it exported, private ones included, still imports from `athenaeum.storage`, resolved on first use so importing the package does not import `athenaeum.config`. No behaviour changes. A test that patches a storage name now patches it on `athenaeum.storage.routing`, because code inside that module reads its own globals.
- **BREAKING:** config loading and entity-index loading moved into the storage package (athenaeum#3233), so `athenaeum.config` and `athenaeum.models` read no files for them and import nothing from `athenaeum.storage`. Three import paths are removed; change your imports: `athenaeum.config.load_config` is now `athenaeum.storage.load_config`, `athenaeum.models.PageLocator` is now `athenaeum.storage.PageLocator`, and `athenaeum.models.EntityIndex(wiki_root, surfaces)` is now `athenaeum.storage.load_entity_index(wiki_root, surfaces)`. `EntityIndex(wiki_root, locator)` now builds an empty index from a locator and raises `TypeError` for anything else, and `EntityIndex.from_page_records` takes the locator where it took `surfaces`. `athenaeum.config.parse_config(text, knowledge_root)` is the pure half of `load_config`. Config and index results and on-disk effects are the same. A test that patches the config loader patches `athenaeum.storage.loading.load_config`, and one that watches for a full index scan patches `athenaeum.storage.loading._read_page_records`, because code inside that module reads its own globals.
- **Behaviour change:** API spending now has default limits of 10 US dollars per run and 20 US dollars per day (athenaeum#3372). Before, every dollar limit was unset unless you set it, so a default install was bounded only by the call-count cap. The defaults apply when `spend.max_usd_per_run` and `spend.max_usd_per_day` are absent from `athenaeum.yaml`, including on an install that never set them, so a run that would spend more than 10 dollars now stops, and the message says how much was spent and names the key and environment variable to raise (and, when the limit came from the environment variable, says that variable overrides the yaml key; a window stopped by the drain's own budget says so). An install that sets `ATHENAEUM_SPEND_MAX_USD_PER_RUN` or `ATHENAEUM_SPEND_MAX_USD_PER_DAY` to zero, a negative number or a malformed value, and has no yaml key, previously had no dollar limit for that setting and now gets the default; that spelling is read as unset, not as "no limit". Non-finite values (`inf`, `1e999`, `.inf`) are malformed, not "no limit". The per-day default applies only while the spend ledger is on (`spend.ledger_enabled`, on by default), because a per-day total needs it; with the ledger off it is skipped, and both `athenaeum doctor` and the run-time notice say so. Every run that applies a default logs one line naming the limits (once per process, so once on each such run, not only on the first run ever). **To change a limit,** set the key in `athenaeum.yaml`; **to turn one off,** set it to `null` there, or set the environment variable to the word `none` or `null` (case-insensitive). A value you already set keeps its meaning, including zero or below in the environment (read as unset) and zero, negative or non-numeric in the file (no limit). The limits govern every command that checks the spend ceiling, not only the nightly run: `athenaeum run`, `audit`, each window of `athenaeum drain`, the backfill, page-description and subject-population commands, and the nightly audit drain's share of the daily limit. `athenaeum drain --max-usd` is also held to the per-day limit: the drain now warns before it starts when `--max-usd` is above it, and a drain stopped by it says so. The `librarian-run-degraded` marker line now ends in `spend=$<spent today>/$20.00` on every metered-API run that has no per-day limit of its own, where it used to omit the figure. `athenaeum doctor` and `athenaeum status` show the limits in force and whether each is a default (with a note, when the global provider is not metered per call, that the limits still apply to per-step overrides to the metered API and to `drain`), and the config file `athenaeum init` writes carries both keys with these values. A first large import may need a higher limit.
- **Default change:** a real `athenaeum run` (not `--dry-run`) now waits up to 3600 seconds for a live holder of the run lock instead of failing at once (athenaeum#3362). Before, a scheduled nightly `run` that started while another athenaeum process held `.athenaeum.lock` exited without compiling anything. `--wait SECONDS`, `ATHENAEUM_LOCK_TIMEOUT` and `librarian.lock_timeout` still override the default, and `--wait 0` (or a `0` in the env var or yaml) restores fail-fast. Every other command keeps its fail-fast default. The wait never breaks a holder whose heartbeat is fresh; the existing stale-heartbeat break (`librarian.lock_break_stale_after`) is unchanged. The wait happens before `--max-runtime` starts counting, so a scheduler step's own timeout must exceed it, or the caller should pass `--wait` explicitly. A `run` still blocked at the end of the wait exits 75, and while it waits it logs one warning naming the holder, then a progress line every 5 minutes.
- The one-line JSON summary of `athenaeum ingest` gains `phase_durations`: for each librarian phase the compile reached, `wall_s` and `cpu_s` (process-wide CPU seconds, so a multi-core phase shows a CPU figure above its wall figure), in run order. It is present on a run stopped early by its deadline (with the phases reached so far) and absent when no compile ran (a no-op or a `--dry-run` preview) and on `--raw` targeted ingests, so those lines are unchanged. Each phase also logs `phase <name> done: wall=..s cpu=..s` when it ends (athenaeum#3399).
- The corrections ledger (`wiki/_corrections_applied.jsonl`) names a record by its ordinal in the batch instead of by `correction_id`, because that id is a digest of the target, field and value. A new line carries `non_trivial_refs` and `raised_tier_refs` (lists of ordinals) and `withheld` (a list of `{ref, stored}`, `stored` being `vault` or `nowhere`) in place of `non_trivial_correction_ids`, `raised_tier_correction_ids` and `redacted_correction_payloads`; a script reading the old keys needs the new ones. The handoff note's per-record line starts `ref=<batch_id>#<ordinal>` instead of `correction_id=<id>`. A batch whose earlier ledger line uses the old keys is still recognised as already handed off, so no duplicate note is written after upgrading.
- Docs: the README quick start now runs `athenaeum decisions list` (the bare command exits with a usage error), says compilation runs nightly once `athenaeum schedule install` has been run, and no longer claims the agent has only two tools (athenaeum#3386). A new test checks every `athenaeum ...` command in the README against the real parser.
- Docs: new [team deployment scenarios](docs/team-scenarios.md) page describing a small company on one served deployment and independent people sharing one project, so a design for access, identity or federation has a deployment to be checked against. The use cases (§3, with §3.2 rewritten so that policy precedence is the deployment's to configure, and new use cases for policy layering, cross-store contradictions and source marking) and the north star (new §2.13 on where access is enforced and how an unverified source is recorded, and three additions to §3) are amended to match (athenaeum#3276).
- Docs: `scripts/backfill_github_releases.py` creates the GitHub Releases that tags cut before `release.yml`'s release job lack (athenaeum#3363). It prints a plan by default, `--apply` creates them, a tag that already has a Release is skipped, and bodies come from `CHANGELOG.md`, then `CHANGELOG-archive.md`, then the annotated tag message. `release.yml` is unchanged.
- Docs: every relative link and anchor in the tracked Markdown files now resolves (athenaeum#3389). Fourteen links into the generated configuration reference, two wrong paths and a missing section in the adapter contract, and three links in the changelog archive were repointed. New `scripts/check_doc_links.py` checks them with GitHub's heading-to-anchor rule, and CI runs it.
- Docs: new design note `docs/design/access.md` describes the access model the access epic builds (principals, the nine rights and five acts, the identity and authorship proof enums, the policy file, conditions, the engine-written source label, approvals on local channels, separately held stores, cross-store contradictions and migration), with each section marked shipped or planned; `docs/design/security-posture.md` and `docs/design/federation-store-access.md` now point to it and mark the claims it supersedes (athenaeum#3283).
- Docs: the CLI reference's `athenaeum retire-pages` entry, in the command index and its own section, now opens with "Deprecated alias of `athenaeum retire`" and gives the removal as a future minor release (athenaeum#3378, replacing the earlier "removed in the next release" wording) and links to that command instead of repeating its full description; a backticked command name in command help now renders as a link to that command's section (athenaeum#3212).
- Docs: the security posture page now says the per-turn recall hook sends the previous user message and the end of the assistant's last reply (each capped at 1,500 characters, read from the session transcript) to the topic extractor model, that this is on by default, and that `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0` turns it off (athenaeum#3213).
- Docs: the configuration reference's "Other environment variables" table now lists `ATHENAEUM_SERVE_SENSITIVE_READS` next to its deprecated alias `ATHENAEUM_SERVE_EXCLUDED_FIELDS`; the generator used to list only the alias because the first variable a resolver reads gets its own section (athenaeum#3211).
- Docs: `CONTRIBUTING.md` now describes versioning as it works (athenaeum#3390). The version number changes when a release is cut, there is no per-merge bump, and the one statement of what makes a release MINOR is in `CONTRIBUTING.md`; `AGENTS.md` and the stability guide link to it. The dependency-pin advice is the stability guide's exact version, and the sentences about a deployment directory and tool are gone. This section's headings now follow the order the changelog states.

### Added

- `athenaeum status --json` now carries the API dollar limits as fields (athenaeum#3407): `spend_limit_fields.per_run` and `spend_limit_fields.per_day`, each with `amount` (dollars, `null` for no limit), `source` (`environment`, `config`, `default`, `none` or `skipped`) and `is_default`. The display lines in `spend_limits` are unchanged.
- `athenaeum ingest --raw PATH|GLOB ...` compiles only the named raw files on demand (athenaeum#3223). Paths and globs resolve against the raw root (a path outside it is refused with a non-zero exit), the flag can repeat, and every named file gets an outcome in the output (created, updated, retained with a reason, dropped, failed, deferred, held, `not-found` or `not-entity-intake`). Any other pending raw file is left untouched and unstamped, and the corpus-wide phases (wiki-dedupe, name-collision, qualified-name, the auto-memory block, page recompile and the other late phases) are skipped; the raw-screen hold, run preconditions, budget and spend-ceiling checks, run deadline and finalize still run, and batch mode is forced off. After a real write it refreshes the search index (`athenaeum recall` finds the page straight away), sharing one helper with `athenaeum run`. With `--dry-run` it runs the compile in no-write mode and reports the same outcomes (a file that needs an LLM tier reports `would-reach-tier2-3`) with nothing written to disk.
- Docs: tests now pin both values of `librarian.scope_aware_recall_enabled` (athenaeum#3396): with it off a recall that passes a scope matches one that does not, with it on pages outside the scope drop and a general page yields to a more specific one, and an unknown scope keeps only unscoped pages. No behaviour change.
- Docs: the test suite now zeroes the per-vault page counts and per-rule discard counts before and after every test (athenaeum#3404), so a test that reaches a later phase directly no longer inherits an earlier test's counts. Tests only; no behaviour change.
- Docs: tests that copy a git working tree now go through one shared helper that skips transient `*.lock` files under `.git`, and their temporary repositories turn off git's background maintenance and auto-gc (athenaeum#3405), removing an intermittent CI failure in `test_3178_raw_screen_hold`. Tests only; no behaviour change.

### Fixed

- A spending limit with a value that is not a number no longer passes `athenaeum doctor` as ok (athenaeum#3407). `spend.max_usd_per_run: 1O` (letter O), zero, a negative number or a boolean resolved to no limit and was reported as "no limit (set explicitly)"; `doctor` now warns, naming the key and the value. `null` and the words `none` / `null` still mean no limit.
- The deferred-work manifest written when a spending ceiling stops a run now names the real config keys, `spend.max_usd_per_run`, `spend.max_usd_per_day`, `spend.max_tokens_per_run` and `spend.max_tokens_per_day` (athenaeum#3407), instead of `librarian.spend_max_usd_per_*`, which do not exist.
- `athenaeum drain` now names the per-day dollar limit when a window stops because outstanding batch reservations pushed today's total to the limit (athenaeum#3407). The stop note counted billed spend only, so that stop fell back to the generic hint.
- `athenaeum ingest --if-triggered` no longer retries on every tick once a per-day spending limit has been reached (athenaeum#3406). Before, a fired trigger still took the run lock, ran every phase, deferred every file and exited 3 with an ERROR line, on each scheduled tick until the accounting day rolled over. Now, when a trigger fired but today's spend already meets a per-day limit, the tick exits 0 without taking the lock or calling a model, and its JSON summary carries `"trigger": "per-day-spend-limit"` and a `spend_limit` field naming the limit. The first such tick in an accounting day logs one WARNING; later ticks that day log at INFO. The next accounting day runs normally.
- A refused run lock now names what holds it (athenaeum#3362). The lock record gains a `command:` line and a `label:` line (the latter only when `ATHENAEUM_RUN_TYPE` is set), and the refusal message prints both next to the PID. The command line records exactly three things: the program's basename, the first token that is a registered athenaeum top-level command (so `athenaeum --verbose run --wait 5` records `run`), and flag names matched by pattern. From a dash-leading token only a long flag name (`--[A-Za-z][A-Za-z0-9-]*`, so `--token:abc` gives `--token`) or one letter after a single dash (`-pS3cret` gives `-p`) is kept; a token that does not start with a valid flag name (`-5`, `-----BEGIN`) records nothing, and a bare `--` stops the scan. A token after a flag is judged the same way, so `--name --secret` records two flag names. It never records a flag value, a positional argument or any other word, so `python /path/script.py /path/kb token` records just `python`. Control, line-separator, bidi and zero-width characters are replaced by a space and the line is cut to 120 characters. Building the record never raises: a non-string argument is skipped, and an argument that cannot be encoded is written with a replacement character, so it cannot leave the lock file truncated while the lock is held. A lock file written by an older version has neither line and prints as before.
- Defensive exit code: a lock refusal that escapes a command handler now exits 75 (`EX_TEMPFAIL`) from `athenaeum.cli.main` instead of propagating as a traceback, and `athenaeum ingest` lets a refused lock through its generic error handler rather than reporting it as exit 1 (athenaeum#3362). Every command that takes the lock through `_acquire_or_exit` already exited 75. The code is listed in `docs/reference/exit-codes.md`.
- The wiki-page duplicate scan no longer re-embeds pages that have not changed (athenaeum#3399). It used to chunk and embed every candidate page on every run. Each page's pooled embedding is now cached in the cache directory (`wiki-dedupe-embeddings.sqlite`), keyed on a hash of exactly the embedded text plus the embedder identity and the chunking parameters, and scoped to the knowledge root so roots sharing a cache directory do not evict each other. Only new or edited pages reach the embedder; an embedder or chunking change invalidates the entries; entries for pages that no longer exist are removed; fallback-embedder vectors are never cached; a corrupt cache file is moved aside and rebuilt; and `--dry-run` does not write the cache. The effect on the run time of an incremental compile has not been measured on a real store: use the new `phase_durations` to see where its time goes.
- `enumerate_entities` (the MCP tool, `athenaeum enumerate` and `athenaeum.enumeration.enumerate_entities`) now lists entity pages whose `valid_until` is in the past (athenaeum#3321). Before, such a page was left out with no flag to bring it back, and even a `uid:eq:<uid>` predicate returned no hits. On a company or person page that date usually records when a relationship ended (a former client, a past employer), so a listing such as `--where former_client:eq:true` silently dropped exactly the ended relationships. The search index still leaves these pages out, so `recall` is unchanged. Enumeration also reads the files the index leaves out and adds the ones excluded only for their `valid_until`. Deprecated, `pii: true` and index-excluded pages are still never listed, and an expired `bucket: daily` page is listed as before. The tool description and `athenaeum enumerate --help` now say so. To list only current relationships, filter on a field.
- `athenaeum session-end` no longer attempts a full index rebuild (athenaeum#3320). When the existing index cannot be reused (an index-format change such as a metadata schema version bump, an `embedding_model` change, or a deleted index file), the rebuild re-embeds every page. On a large wiki that runs longer than the SessionEnd hook's time limit, so each attempt was killed and the next session close started it again from scratch, using CPU on every close while the index stayed on the old format. Session end now writes `full-rebuild-required.json` in the cache directory, skips the reindex (recall keeps using the existing index), reports `full_rebuild_required` in its JSON summary and exits. The nightly `athenaeum run` and `athenaeum reindex` perform the rebuild, record each attempt in the marker, and delete it when the rebuild completes; later session ends are incremental again. A new `athenaeum doctor` check, `index_rebuild`, warns while a rebuild is pending and says when three attempts in a row have failed or been killed. A first build with no index yet, and `session-end --full`, still build at session end.
- `athenaeum run` no longer refuses a store declared with no history (`athenaeum init --no-history`, `storage.history: none`). It now decides from the store's declared history instead of looking for a `.git` directory: on such a store the run proceeds and logs once that no pre-run snapshot is available for raw-file recovery. A store that declares git history but has no `.git` is still refused with the same message (athenaeum#3219).
- `list_pending_decisions(include_sensitive=True)` on a network server now applies the per-vault read grant that `recall` and `read_entity` apply, in the same order: the `serve.sensitive_reads` ceiling, then the owner condition, then the grant. A field-correction question whose value is kept in a vault the caller holds no read grant on shows the same redaction marker as a listing without `include_sensitive`, and the item is still listed. Before, any owner caller of a served process received the value. Each vault asked about is written to the sensitive-read audit log under the tool name `list_pending_decisions`. Values are now resolved only for the items on the returned page. A stdio server and the command line are unchanged (athenaeum#3220).

### Security

- A correction value rejected because its field is not on the allowed-fields list (`librarian.corrections.fields`) is no longer written to the corrections ledger or the handoff note (athenaeum#1419). Before, the ledger line in `wiki/_corrections_applied.jsonl` carried the value in plain text under `redacted_correction_payloads`, that file is committed and synced with the wiki, and the handoff note named the target even when it was an address-like handle. Now the value is stored in the target entity's vault record (section `withheld_corrections`) when the deployment has a vault configured for that entity, under the reference `<batch_id>#<ordinal>` that the note and the ledger line (`withheld`) name; when no vault is configured the value is not recorded anywhere and the note says so. The note shows the target only as an entity uid or a name, and a handle is shown as `target withheld`. Ledger lines written by earlier versions are not rewritten: to check a ledger, search `_corrections_applied.jsonl` for the key `redacted_correction_payloads` and for any entry in it whose `value` is set. New lines no longer carry that key.

## [0.31.0] - 2026-11-27

**Summary.** 0.31.0 is about where athenaeum keeps sensitive values. A
`storage.routes` table sends a page type, chosen fields or a sensitivity class
to a named location. A location can be a vault, where reading a value needs
the explicit read flag, and a rule can discard a value instead. A store can
declare that it keeps no history, and `athenaeum init --no-history` creates one
without a repository. Access principals, identity providers and per-vault read
grants decide who may read a vault's values on a served install, and one
command, `athenaeum retire`, now retires a page, a contact record or an
off-corpus record by uid. The flag that returns sensitive values is renamed
`include_sensitive` on every read. It also changes three things outside that
theme: the per-turn recall hook now sends the previous turn's text to its
extractor model, a decision answer that does not name the item's fingerprint is
held on an authority-routed item, and spend records can carry a `spend.account`
label (ledger schema 5). It is a MINOR release because it adds configuration
and a command, and it carries five breaking changes. It also ships an
eval-harness fix; that changes no behaviour. `athenaeum.__all__` is unchanged.

For most users:

- Breaking changes: five entries are marked `**BREAKING:**`, and each has a
  step below. (1) The `librarian.corrections.sensitive_fields` key is removed.
  (2) With `sensitivity.routing.enabled` on, a sensitivity class that has no
  `storage.routes` rule is refused. (3) A free-text `backing_store` value is
  refused. (4) The `serve.excluded_fields` yaml key is refused at startup, and
  the `read_entity` payload key `excluded_fields_withheld` is now
  `sensitive_reads_withheld`, with no alias. (5) A decision answer that does
  not name the item's fingerprint is held on an authority-routed item.
- Behaviour changes: a field correction goes where the storage settings put
  the field. `athenaeum retire-pages` is now `athenaeum retire`, and the old
  name still works for this release. The old read-flag names still work and
  print a notice, and are removed in the next minor release.
- The per-turn recall hook (`athenaeum-claude-hook`) now sends the previous
  turn's text (the last user message and the end of the last reply, each cut to
  1,500 characters) to the extractor model by default. Set
  `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0` to turn it off.
- Nothing is routed, discarded or restricted unless a rule says so. With no
  `storage.routes` rule and no sensitivity routing, nothing else changes.

**Upgrading from 0.30.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If `librarian.corrections.sensitive_fields` is set to a non-empty value,
   delete the key. A run that processes corrections refuses until you do, and
   prints the complete replacement `storage:` block, including the built-in
   contact fields (`emails`, `phones`, `former_emails`, `alt_emails`) for
   `pii`. Paste that block into `athenaeum.yaml` as
   `storage.excluded_fields.<class>`.
3. If `sensitivity.routing.enabled` is on, give every sensitivity class that
   has a recogniser and is not switched `off` a `storage.routes` rule, or the
   run is refused. To keep the old placement, add
   `- sensitivity_class: pii` with `to: [excluded]` (one rule per class). To
   discard the value instead, use `to: []`. A record already stored in
   `excluded` still resolves.
4. Rename the old read flags before the next minor release: `include_sensitive`
   for `with_pii` and `include_excluded` (`--include-sensitive` for
   `--with-pii` and `--include-excluded`), `serve.sensitive_reads` for
   `serve.excluded_fields`, `athenaeum serve --sensitive-reads` for
   `--excluded-fields`, and `ATHENAEUM_SERVE_SENSITIVE_READS` for
   `ATHENAEUM_SERVE_EXCLUDED_FIELDS`. The old `serve.excluded_fields` yaml key
   is already refused at startup: rename it in `athenaeum.yaml` or `athenaeum
   serve` will not start.
5. MCP clients: read `sensitive_reads_withheld` where you read
   `excluded_fields_withheld` in a `read_entity` result. There is no alias, so
   a client that still checks the old key no longer sees the withheld notice.
6. If you wrote a free-text `backing_store` such as `files` or `sqlite`,
   change it to `markdown`. Use `athenaeum retire` in place of
   `athenaeum retire-pages`, and `--force-retire` for its guard override.
7. If you write decision answer files by hand, or run `ingest-answers`
   automation: an answer on an authority-routed item (`confirmation`,
   `proposed-rule`, `auto-apply-threshold`, `dimension-proposal`,
   `relevance-policy-edit`, `page-recompile`) must now name the item's current
   `fingerprint`, or it is held with error code `held_unconfirmed` and the item
   stays in the queue. Read the `fingerprint` from `athenaeum decisions list
   --json` (or the `list_pending_decisions` tool) and answer again with it. An
   answer file already waiting on disk is held the same way on the next tick.
8. The recall hook change needs no step. To keep the old behaviour, set
   `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0`.
9. `sync.mode: integrate` users: no change.

### Removed

- **BREAKING:** `librarian.corrections.sensitive_fields` and
  `config.resolve_corrections_sensitive_fields` are removed (athenaeum#3162).
  A correction now goes where the storage settings put the field, as for every
  other writer. A configuration that still sets the key to a non-empty value is
  refused by any run that processes corrections (the correction phase of
  `athenaeum run`, `athenaeum corrections-trust-dryrun`, and ratifying an
  escalated correction), before any batch is read and with no correction
  applied. The message prints the complete replacement
  `storage.excluded_fields.<class>` list, including the built-in contact fields
  (`emails`, `phones`, `former_emails`, `alt_emails`) for `pii`, because an
  explicit list replaces the built-in one. Commands that do not process
  corrections keep running and print the removed-key notice. To upgrade:
  delete the key and paste the printed `storage:` block into `athenaeum.yaml`.

### Changed

- An escalated field correction whose field is kept in a vault no longer puts the proposed value in the question block (athenaeum#3180). The block's `Value:` line reads `vault:<ref>`, its `Correction ID:` is the same random `<ref>` (not computed from the value), and its `Target:` names the entity by uid even when the correction named an email address. The value is kept on the target's vault record under the `pending_corrections` section, written before the block, read back through the entity read when the answer is applied, and removed when the question is ratified or rejected; an unreadable value holds the answer and writes nothing. `athenaeum decisions list` and the `list_pending_decisions` tool show a redaction marker naming the field unless the caller passes `--include-sensitive` / `include_sensitive` and may read sensitive values. A field with no vault rule gets the same block as before, and blocks written earlier still parse and apply.
- **BREAKING:** The flag that returns sensitive values is named `include_sensitive` on every
  read (athenaeum#3163): the `recall`, `read_entity` and `enumerate_entities`
  MCP tools, and `athenaeum recall`, `athenaeum entity` and `athenaeum
  enumerate` (`--include-sensitive`). It replaces `with_pii` / `--with-pii` and
  `include_excluded` / `--include-excluded`, which still work and behave
  identically but print one notice naming the replacement (a
  `deprecation_notice` in the tool result, a line on stderr for the command
  line); passing an old and the new name with different values is an error.
  The served ceiling is renamed the same way: `serve.sensitive_reads: on | off`
  replaces `serve.excluded_fields` (same values, same default under each
  profile), `athenaeum serve --sensitive-reads` replaces `--excluded-fields`,
  and `ATHENAEUM_SERVE_SENSITIVE_READS` replaces
  `ATHENAEUM_SERVE_EXCLUDED_FIELDS`. The old yaml key is refused at startup
  with the replacement printed; the old flag and environment variable are
  accepted with a notice. The `read_entity` payload key
  `excluded_fields_withheld` is now `sensitive_reads_withheld`. The tool
  descriptions and the served instructions use the new name. **The old names
  (`with_pii`, `include_excluded`, `--with-pii`, `--include-excluded`,
  `--excluded-fields`, `ATHENAEUM_SERVE_EXCLUDED_FIELDS`) are removed in the
  next minor release.** With the flag set, `read_entity` and `athenaeum entity`
  now also replace a routed-value pointer (`[sensitive:<class>:<id> ...]`) in
  the page body with its value, under the class's own read policy; the
  pointer text now names that read instead of an internal function.
- **BREAKING:** with `sensitivity.routing.enabled` on, a sensitivity class that has a recogniser and is not switched `off` and has no `storage.routes` `sensitivity_class` rule (or `storage.mapping` entry) is refused at load (athenaeum#3168). A run refuses with a message naming the rule to write (`to: [<location>]` to keep the value, `to: []` to discard it). Before, such a class fell back to the built-in `excluded` location. It no longer does, and it is not discarded. Add a rule such as `- sensitivity_class: pii` with `to: [excluded]` to keep the old placement. Only writes are refused: a record already stored in `excluded` for a class with no rule still resolves.
- A field correction is written to the location `storage.route_for(page_type,
  field)` returns, and in place on the page when it returns none (athenaeum#3162).
  Default behaviour change: where contact fields are kept on a separate
  location (`storage.mapping` maps `pii` outside the corpus), a correction to
  `emails` on a person is now written to that location's record and not to the
  page, with no corrections-specific setting; previously the empty
  corrections table left it on the page. Installations that keep contact
  fields on the page are unchanged.
- With `storage.history: none`, raw retirement (`athenaeum retire`), batch
  retirement of processed correction batches and raw retirement by shape rules
  remove the file and report success instead of refusing for lack of a restore
  point (athenaeum#3164). Each logs once per run that no restore point exists.
  It follows the declared value, not whether a `.git` exists. Under `git`
  nothing changes, including the refusal when no repository is found.
  `athenaeum storage move-type --undo`, `athenaeum recover-parked restore` and
  `athenaeum pii-restore` print "no history" and exit 0 under `none`.
- The four `access:` levels are defined once (`models.ACCESS_LEVELS`) and the
  built-in contact field names once (`pii.BUILTIN_CONTACT_FIELDS`); the other
  copies are computed from them, with no behaviour change (athenaeum#3159).
- **BREAKING:** `backing_store` now names a registered store implementation (athenaeum#3165).
  `markdown` and `wiki-markdown` resolve to the filesystem implementation; any
  other value, which was previously accepted and built the same filesystem
  store, now raises `StorageConfigError` naming the known values. If you wrote
  a free-text value such as `files` or `sqlite`, change it to `markdown`.
  `storage.register_store_backend(name, factory)` registers another
  implementation, and `open_store` builds the store through that registry.
- One resolver now answers where a field or a page type is stored:
  `storage.route_for(page_type, field=None, *, config)` returns a frozen
  `RouteDecision` (`targets`, `rule`, `sensitive`) computed from the existing
  `storage.mapping`, `storage.excluded_fields`, `storage.excluded_read_mapping`
  and `librarian.corrections.sensitive_fields` keys. The excluded-field read
  path, `process_correction_record` and the free-text value-routing vault
  location read those tables through it, and a test fails the build if another
  module reads them. No behaviour change and no new configuration key
  (athenaeum#3158).
- `athenaeum retire-pages` is now `athenaeum retire` (athenaeum#3151).
  `retire-pages` still works for this release as a deprecated alias that
  prints a note, and is removed in the next one. The override for the
  command's own guards is `--force-retire`, because `--force` is the run-lock
  flag shared by every locking command.
- A relevance-policy `always` rule now also protects the pages it matches from
  removal, not only hints capture. `athenaeum retire` refuses the whole
  run when a named uid is protected (naming each uid and the rule, writing
  nothing); `--force-retire` overrides it and records the override in the retire
  commit message and in `wiki/_relevance_policy_audit.jsonl`. `athenaeum
  decay-sweep` skips protected pages and counts them. The audit never lists
  them as retirement candidates and reports `protected by policy: N`. One
  helper, `relevance_policy.protecting_rule`, decides for all three, and for the
  raise `retract` that removes a raised copy: a protected copy is kept and a
  decision asks; answering "remove" is the override, recorded in the removal commit.
  `athenaeum relevance-policy report` and the `relevance_policy` MCP tool say
  so, and the report counts the live pages each `always` rule protects. With no
  policy file nothing changes (athenaeum#3152).
- **BREAKING:** A decision answer that does not name the fingerprint of the item it
  answers is no longer applied on an authority-routed item (`confirmation`,
  `proposed-rule`, `auto-apply-threshold`, `dimension-proposal`,
  `relevance-policy-edit`, `page-recompile`). It is held with error code
  `held_unconfirmed` and the item stays in the queue; answering again with
  the item's current `fingerprint` (from `athenaeum decisions list --json` or
  `list_pending_decisions`) applies it. On a competence-routed item
  (`question`, `merge`, `audit`, `coordinate`) such an answer still applies,
  marked `unverified`. Two more refusals apply to every answer: one naming a
  fingerprint the item no longer has ends `stale` and is not applied, and
  one whose answerer is an agent is refused on an authority-routed item
  (`agent_on_authority`). The checks run when the answer is applied, so they
  cover the immediate apply, the `ingest-answers` tick and answer files
  written by hand. An answer file already waiting on disk for an authority
  item is held the same way on the next tick (athenaeum#2530).
- The per-turn recall hook (`athenaeum-claude-hook`) now gives the topic
  extractor the previous turn as well as the new message: the previous user
  message and the end of the assistant's last reply, each cut to 1,500
  characters, read from the session transcript the hook payload names. It is
  still one extractor call per turn, with about 450 more input tokens on
  average. A message under 8 characters is now searched when a previous turn
  exists; with none it still gets no push. A missing or unreadable transcript
  falls back to the message alone. On by default; set
  `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0` to turn it off. This builds the arm the
  athenaeum#3104 measurement recommended (pooled strict push coverage +.043,
  95% CI [.016, .074], over 202 tasks). athenaeum#3105
- Every compile write path that creates a page now decides its file name
  style where it resolves the page's destination, through one helper,
  `destination_for_new_entity`. A store's `opaque_filenames` choice can no
  longer be skipped by a path that resolves the destination and forgets to
  apply it. A new test fails if any module resolves a destination or sets the
  flag any other way. File names are unchanged (athenaeum#3126).
- Docs: the README `## Status` section (formerly `## Project status`) now says
  Athenaeum is a side project: development continues at an irregular cadence,
  releases ship when changes are ready, and issues are triaged best-effort. It
  is not in maintenance mode and not archived (athenaeum#3184).
- Docs: the CHANGELOG preamble adds two conventions: a change the summary
  lists as a behaviour change goes at the head of `### Changed` even when it
  also fixes a bug, and a measurement entry is one or two sentences plus a
  link to its report. The 0.30.0 section now follows both: its `recall`,
  `athenaeum run` and past-revision-read changes moved from `### Fixed` to
  `### Changed`, and its four measurement entries are shortened
  (athenaeum#3122).
- Docs: the release sections for 0.24.0 and older moved, unchanged, from
  `CHANGELOG.md` to [CHANGELOG-archive.md](CHANGELOG-archive.md), which the
  preamble links. `CHANGELOG.md` now holds only the releases its heading
  contract covers, and `tests/test_changelog_contract.py` checks that the
  split stays that way (athenaeum#3132).
- Docs: the install guide and the 0.30.0 Upgrading block now say that
  `athenaeum run` refreshes the search index after compiling, what that
  costs, and that a refresh failure does not change `run`'s exit code.
  [A new measurement](docs/measurements/run-index-refresh-cost-2026-11-22.md)
  timed it with `scripts/bench_run_index_refresh.py` (athenaeum#3124).
- Docs: the README Quick start now states the Python 3.13 floor before its
  first install command, and says what a `No matching distribution` error
  from plain `pip` on an older Python means. The sample `athenaeum doctor`
  output and the `init` git-hooks note moved to the install guide, so the
  Quick start reaches its first `remember` and `recall` round trip sooner
  (athenaeum#3123).
- Docs: the CHANGELOG preamble now says that measurement reports and
  eval-harness changes are not a release theme: a release that ships any ends
  its summary with one sentence naming them, and each eval-harness change
  gets its own `Eval harness:` entry. `tests/test_changelog_contract.py`
  checks both for releases after 0.30.0. `pyproject.toml` records that
  `docs/measurements/` ships in the sdist, which the test suite reads, and
  not in the wheel (athenaeum#3125).
- Docs: the `read_blob` docstring now states which callers must pass `path`.
  A caller that compares, merges, displays or re-commits a blob a commit holds
  must pass it, to get filtered content; only a blob written by `write_blob`
  may be read raw. Both existing callers are classified at their call sites,
  and `tests/test_read_blob_callers.py` fails on an unclassified new caller.
  The three-way-merge ancestor read in `raise_supersede` is raw, and is wrong
  under a clean/smudge filter when the ancestor was recorded at raise
  acceptance; its comment says so (athenaeum#3127).
- Docs: the README Quick start now says that the Python 3.13 floor is a
  CI-scope choice, not a technical requirement, and that there is no plan to
  test or declare 3.11 or 3.12. `AGENTS.md` now gives the same floor as
  `requires-python`, where it said 3.11 (athenaeum#3131).
- Docs: the security posture (encryption at rest) now says that sync runs
  the clean/smudge filters the store's git config defines: store reads of a
  committed file and integrate-mode writes of a merged file execute the
  selected filter command during `athenaeum run`. It also says what that means
  for a store you cloned or copied from someone else, and how to check before
  the first sync (athenaeum#3128).
- Docs: the install guide's supported dependency ranges now say which
  versions CI tests and how much of the suite each one runs: the locked
  version (full suite), the newest release on the day CI runs (smoke subset)
  and the floor (SDK subset, advisory). Every other version in a range is best
  effort, which for `anthropic` includes whole majors; the guide says how to
  find the locked `anthropic` for a release. The `anthropic` range is
  unchanged, and the `pyproject.toml` comment no longer calls the SDK pre-1.0
  (athenaeum#3130).
- Eval harness: the nightly overflow-breadcrumb eval
  (`tests/evals/test_adapter_overflow_breadcrumb_1905.py`) reads the overflow
  notice again. The push now carries a top-hit excerpt and a linked-neighbour
  block after the candidates, and the eval took the last line of either for
  the notice, which failed the nightly tier. It now stops at the first line
  after the candidates (athenaeum#3135).

### Added

- On a server reached over the network, a sensitive read returns a vault's values only to a principal that holds `read` on that vault (athenaeum#3176). The process ceiling `serve.sensitive_reads` still applies first, the check is per vault and runs before the vault is opened for values, and a caller with no principal or no grant receives the same redaction markers as with the ceiling off. The server's audit log records the principal, the vault and the outcome of each sensitive read and never a value. A local stdio server and the command line are unchanged. `docs/design/security-posture.md` states where this is a boundary and where it is not.
- `pii.write_record_section` and `pii.delete_record_section` keep engine-written entries on an entity's vault record under a named section and a key (athenaeum#3179). A section name must be registered in `pii.RECORD_SECTIONS`; an unknown name is an error, and `athenaeum status` lists the registered names. The write is idempotent, goes to every target given or raises naming the one that failed, creates a record only in a location a `storage.routes` rule names, and never creates an entity or changes a page. `read_entity` returns the entries as `sections` with the inclusion flag and, without it, one redaction marker per section (`section_redactions`) that names the section and never a key or a payload. Erasing an entity removes its sections with the rest of its vault record, in every target. Section and key are logged; a payload never is. The corrections path's surface-record reader and writer now live in `pii` (`read_surface_record`, `write_surface_record`) and are shared with this one.
- An `IdentityProvider` protocol turns a request into a principal (the identity key `access.can` takes), with two built-in providers: `local` returns the owner's key and `oidc` returns the key of an already-verified bearer token, matching `asserter_identity_key` for both the `(iss, sub)` and the Microsoft Entra tenant-scoped shapes and reading no role, group, audience or scope claim. `register_identity_provider` cannot shadow a built-in. A stdio server and the command line use `local`, the network server `oidc`, chosen at startup and never a tool parameter (athenaeum#3171).
- `pii.record_placement(knowledge_root, config, subject_uid, *, field=None, texts=(), sensitive=False, retention_action=None)` answers where an engine-written record about an entity is kept: `ordinary`, `vault` (with targets), `nowhere` or `unplaceable` (athenaeum#3177). It applies the entity's own routes from `storage.route_for` to a field, the whole page type, and free text quoting a value the subject currently holds in a routed field (read through the entity read), and `sensitive=True` sends an otherwise ordinary record to the page type's primary vault. A retention action only tightens the answer. A caller given `nowhere` or `unplaceable` writes nothing and must not substitute a fallback. Text quoting another entity's routed value, or a discarded value, is not detected. No writer uses it yet.
- `athenaeum storage status [--json]` reports what the storage configuration actually does (athenaeum#3181). Per location: name, root, sensitive, in the corpus, read-only, purgeable, inside a git working tree, whether it has a store declaration. Per rule: page type or class, fields, targets, or `discarded`; each built-in contact field with no rule is listed as kept on the page. Per vault: the principals and groups the declaration gives read (confirmed through `access.can`), or `owner only`. The declared history setting and what it means for restore and retirement. Warnings, on stderr and in the JSON `warnings` list, for each vault inside a git working tree (an erasure does not reach its history) and for raw intake (whether it is inside a git working tree, how many raw files are unscreened or held, and that anything else that commits or copies the directory can capture a raw file before it is screened); a fixed line that any process running as this account can read a vault's files directly. Read-only, exit status zero, and every row comes from the resolver, the location list or the access predicate.
- A compile run screens raw intake before its first commit, and by default holds unscreened raw files out of commits (athenaeum#3178). A screening phase runs ahead of the first snapshot of a run, the one taken before a sync included: for each raw file not yet screened it applies value routing, discard and declared-field rules, writes any vault record first, replaces the file atomically with the screened text, then marks it screened; screening a screened file changes nothing. `librarian.hold_unscreened_raw` (boolean, default `true`, a non-boolean is a configuration error) takes effect only when a routing or discard rule is configured: the whole-directory snapshots then skip a raw file that is neither screened nor processed, and the retirement snapshot commits the screened text. A file that cannot be screened without being processed (no declared page type on an installation that routes or discards a whole page type) is held until it has been processed, and held files are counted in the run summary. With the hold off the phase still runs first, the snapshots stage raw files as before, and the run summary names each file left unscreened. Shared-store raw intake, answer files and `librarian.non_intake_sources` are outside the hold. A notice (hold on) or warning (hold off, raw intake in a git working tree) prints when a rule is loaded and from the new `athenaeum storage status`; `athenaeum doctor` lists committed raw files that hold a routed or discarded value, by path and class only. The stuck-file, bound-violation and never-ingest ledgers follow a file across the rewrite. With no rule configured nothing changes and every commit is byte-identical.
- `remember` and the new `storage.write_raw_intake_screened` route or discard a value before the raw note is written (athenaeum#3175). The same screen the compile run applies (free-text value routing, and the `storage.routes` field rules for the note's declared `type`) now runs at write time: a routed value is written to its vault first and the note carries the pointer, a discarded value becomes the fixed marker, a discarded field is dropped, and a routed field's value is replaced by a pointer. A failed vault write fails the call and writes nothing; record ids are deterministic, so a retry converges. The access-label screen still runs, and with no rule that applies the file written is byte-identical to before. Not covered: a file placed in raw intake by a program that does not call athenaeum, and a value that no recogniser or declared field identifies. `write_raw_intake` stays for content that is already screened.
- `athenaeum.access.can(principal, location, right, *, config, knowledge_root)` answers whether an identity key holds `read`, `propose`, `compile` or `answer` on a named location (athenaeum#3167). It reads the location's store declaration with the existing parser and rights resolution, adds no right and no policy file, and returns a boolean. A location with no declaration belongs to the owner alone; an invalid declaration or a directory that cannot answer leaves the owner with read and nobody else. An unknown location or right raises. Resolution is held per process for any identity key, so the owner path is unchanged.
- A `storage.routes` rule with `to: []` discards what it names (athenaeum#3168): the value is stored nowhere, not on a page, in a vault, a ledger, a queue or an index. `route_for` returns empty `targets` with the rule named (`RouteDecision.discarded`), which is not the same as no rule matching. A field rule drops those fields when a page is compiled, in both the synchronous and the batch transport (one shared first-read screen, which also runs free-text value routing in batch mode), and the rest of the page is written, and the contact write writes nothing for them. A field correction to a discarded field ends with the outcome `discarded`, is never escalated, and leaves no value or value-derived id in the corrections ledger, the handoff note or a log. A `sensitivity_class` rule replaces each recognised value in free text with a fixed marker naming the class and saying the value was not stored, and writes no record. A page type rule is not captured: the intake decision drops it with a reason naming the rule. The run summary gains a `discard` phase with one counter per rule (no value, no hash). Only a rule discards. This governs what the compile run writes; a value already in a raw file is handled by the write-time screen and the screening phase.
- A `storage.routes` rule's `to` list may name several vaults (athenaeum#3169). A write goes to each target in order and succeeds only if every target accepts it; a failure raises naming the target and is never logged and skipped, and re-running completes the targets that were missed (each write is idempotent per target). Every target must be a vault (`sensitive: true`, outside the index, not `read_only`): a list that includes a location in the index is refused, and a `read_only` target raises `StorageConfigError`. The first target is the primary and the only one read; a record or value that a later target holds and the primary lacks is reported by `athenaeum doctor` (`multi_target_divergence`), not served. Removing a value and `athenaeum retire` apply to every target, and an unreachable target (one that exists but cannot be read or written) is named with a non-zero exit; a target root that does not exist yet holds no records. `athenaeum retire` applies the same store-rights check to every target before deleting anything, so one refusal refuses the run. `athenaeum status` counts targets per rule and names any target inside a git repository, where an erasure does not reach history. Nothing keeps targets in step after an out-of-band edit.
- `storage.routes`: a list of rules that each send a page type, or chosen fields of one, or a sensitivity class, to one named location (athenaeum#3166). A rule is `page_type` (or `sensitivity_class`), an optional `fields` list and `to`, a list of one location name (or none: see below). A field rule's target must be `sensitive: true`; a rule without `fields` is the long form of a `storage.mapping` entry, which stays; a `sensitivity_class` rule replaces the per-class lookup in value routing. Duplicate rules, a page type named in both `storage.routes` and `storage.mapping`, an unknown target and a non-sensitive field target raise `StorageConfigError`. Nothing is routed unless a rule says so, records already on disk are read through a rule without being moved, and `athenaeum init` writes a commented example and no active rule.
- A `storage.routes` rule that sends a whole page type to a vault now has compile write those pages there (athenaeum#3174). They stay out of the keyword and vector indexes, merge discovery and name lookup, so they are not searchable. `read_entity` returns one by uid with the read flag, and without it answers `withheld: true` with no value. A name already in the vault is an update there, a link from the main store to a vault page is refused, and the run summary counts pages per vault without logging a title. A non-indexed location that is not a vault still raises `SurfaceNotIndexedError`.
- `storage.history: git | none` (default `git`) declares whether a knowledge
  directory keeps history (athenaeum#3160). `athenaeum init --no-history`
  writes `none` into the configuration it creates and creates no repository:
  no git command runs. `StoreCapabilities` gains a declared `history` value;
  `versioned` keeps meaning "the location is in fact a git working tree".
  `storage.adapters.<name>.history` overrides the setting for one location.
  Under `none`, `Store.snapshot` returns `None` without calling git, and
  `athenaeum doctor` reports the declared value (and, under `git` with no
  repository, that destructive operations will be refused). Under `none` there
  is no restore point, no undo, and no history-based commands.
- New guide, `docs/guides/shared-page-type.md` (athenaeum#3172): share one page type
  with a second person through its own git repository. It walks the owner's side
  (repository, location with its own root, routing rule, store declaration naming one
  reader and one compiler) and the reader's read-only mount, and states what the git
  host, the declaration and `read_only` each enforce, that the location is ordinary and
  not a vault, and the limits (revoking read keeps a held copy; a second writer needs
  `sync.mode: integrate`). Its configuration blocks are checked against fixtures by
  `tests/test_shared_page_type_guide.py`, which also builds two installs around a local
  bare repository.
- A storage location can be marked `sensitive: true` (athenaeum#3161): a vault,
  where reading a value needs the explicit read flag. The built-in excluded
  location is sensitive; the wiki location cannot be. A sensitive location
  whose `corpus_policy` has any capability true is refused with
  `StorageConfigError`. `storage.is_sensitive(location, config)` is the one
  predicate. A custom location outside the corpus keeps its read behaviour
  whether or not it is marked, and `athenaeum doctor` warns for each such
  location that holds routed fields but is unmarked.
- `athenaeum retire` retires any information by uid, in whichever store holds
  it: a wiki page, a contact record or an off-corpus record (athenaeum#3151).
  A bare uid resolves to its store; `page:`, `contact:` and `off-corpus:`
  prefixes pin one. Only what the caller can access is retired: a uid on a
  store whose `_store/access.yaml` does not grant the owner `read` reads as
  unknown, and one without `compile` (or under an invalid declaration) is
  refused by name, refusing the whole run. Contact records are archived like
  pages (a provenance snapshot commit, then `git rm`) and dropped from the
  persisted contact-record index; off-corpus records are erased with both
  index shards and cannot be recovered. Retiring the only contact records of
  a live page needs `--force-retire`. `--pageless` selects every record
  `contact-surface-lint` reports as page-less, printing per uid the record
  count, each value masked, whether it also lives on a live record and the
  commit that added it. No output or commit message carries an unmasked
  address. Purging the erasure key stays out of scope.
- Decision answers now record who answered, where, and what they were shown
  (`answer_version: 2`). `athenaeum decisions answer` takes
  `--shown-fingerprint`, `--answerer-id`, `--answerer-kind`
  (`human`/`agent`/`unknown`), `--channel-host`, `--channel-surface`,
  `--evidence-strength` and `--evidence-ref`; the MCP tools
  `resolve_question`, `resolve_merge` and `review_audit_item` take
  `shown_fingerprint`, `answerer`, `channel` and `evidence`. Each surface
  records its own channel by default (`cli`/`tty` for the CLI, `mcp` with
  host `unknown` for the MCP tools), and agent triage records itself as an
  agent answerer with the fingerprint of the item it read. A field that does
  not fit is refused before anything is written (`invalid_answer_record`). A
  `merge` answer with a named answerer stamps `decided_by` as `human:<id>` or
  `agent:<id>` instead of `human:unattributed`. Each budget-ledger answer
  event now carries `channel.host` and `evidence.strength` (event version 2;
  version 1 events read as before) (athenaeum#2530).
- Spend records can now say who paid. Set `spend.account` in
  `athenaeum.yaml` (or `ATHENAEUM_SPEND_ACCOUNT`, which wins) to an opaque
  label such as `team-api-key`, and every new `spend.jsonl` record carries it
  as `account`. With no label set, records have no `account` key at all. A
  value that is not 1 to 64 letters, digits, `.`, `_` or `-` is dropped with
  a warning and the run still records its spend. The ledger schema moves to
  version 5; version 4 records read exactly as before (athenaeum#3146).
- A compile started by `athenaeum ingest --if-triggered` when a trigger fires
  now records its spend with `run_type: "librarian-triggered"`, so triggered
  spend is no longer counted as `librarian` (interactive and session-end
  runs). `ATHENAEUM_RUN_TYPE` still overrides it, and the drain advisor
  counts these rows like any other librarian run. A plain `athenaeum ingest`
  is unchanged (athenaeum#3146).
- Docs: the data-formats reference now documents the `spend.jsonl` fields an
  external reader may rely on, and the rules for reading them: only
  `billing_mode: "api"` rows carry money, `notional_usd` is never money, and
  one record is one run (athenaeum#3146).

## [0.30.0] - 2026-11-22

**Summary.** 0.30.0 has two themes. First, it acts on the 0.29.0 release
review: the README, install guide, support policy and CHANGELOG are clearer,
and the one uncapped runtime dependency is now capped. Second, it keeps
encryption at rest possible later: a store can opt in to file names that do
not reveal whose records it holds, and reads at a past revision now go
through the repository's smudge filters. It is a MINOR release because it
adds a per-store option (0.29.1 to 0.29.5 were never published).
`athenaeum.__all__` is unchanged.

For most users:

- Breaking changes: none.
- Behaviour changes: `recall` (CLI and MCP tool) drops a hit whose file no
  longer exists, and `athenaeum run` refreshes the search index for what it
  changed, so `recall` right after `run` returns the compiled page. The
  `witness-anchor` extra now requires `opentimestamps<1`. Reads at a past
  revision return what a checkout would write; with no clean/smudge filter
  configured the bytes are unchanged.
- The search index is not rebuilt by this upgrade.

Experimental: `opaque_filenames` on a `storage.adapters` entry is new and
off by default; it may change without notice. `sync.mode: integrate` stays
experimental. See `docs/guides/stability.md` for which surfaces count as
stable.

Security-relevant: opt-in `opaque_filenames` keeps the names of the people
and organisations a sensitive store holds out of its file listing, and
filtered reads at a past revision let a filter-based encryption scheme work
with `sync.mode: integrate`. athenaeum itself still encrypts nothing. Both
are listed under `### Security`.

**Upgrading from 0.29.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If you install the `witness-anchor` extra, note it now caps
   `opentimestamps` below 1.0.
3. `sync.mode: integrate` users: a page edited on both sides is now merged
   on its plaintext when a clean/smudge filter (encryption, Git LFS) is
   configured, instead of being held. With no filter configured, integrate
   runs behave as before.
4. Scheduled `athenaeum run` users: `run` now refreshes the search index
   after compiling. It embeds only the pages the run changed, on the CPU,
   with no model calls. That added about 4 s for 5 changed pages on the
   `vector` backend and under 0.2 s on `fts5`
   ([measurement](docs/measurements/run-index-refresh-cost-2026-11-22.md)).
   A refresh failure prints a warning and does not change `run`'s exit
   code. No other steps.

### Changed

- `recall` (CLI and MCP tool) now drops a hit whose file no longer exists, and `athenaeum run` refreshes the search index for what it changed, so `recall` right after `run` returns the compiled page instead of an empty `[uncompiled]` hit for the raw note `run` deleted (athenaeum#3090).
- Reads of a file at a past revision (`read_file_at_revision`, and `read_blob` when given the file's path) now return what a checkout would write, by way of `git cat-file --filters`, instead of the committed bytes. With a clean/smudge filter configured (encryption, Git LFS pointers) `sync.mode: integrate` used to fail to decode the committed bytes and hold every page edited on both sides; it now merges the plaintext, and writes the merged page back through the clean filter. With no filter configured the bytes are unchanged. Applies to `sync.mode: integrate` (athenaeum#3076).
- The `witness-anchor` extra now caps `opentimestamps` below 1.0 (`opentimestamps>=0.4,<1`), like every other runtime dependency, so a future major release cannot silently break an installed athenaeum. A new test keeps every runtime dependency and runtime extra capped (athenaeum#3080).
- Docs: the CHANGELOG preamble now says that a release which changes `sync.mode: integrate` behaviour names it in that release's Upgrading block. A new end-to-end test, `tests/test_sync_integrate_e2e.py`, drives full integrate runs across two clones of a test store and asserts both clones' final state: a page changed on both sides is held, a uid collision is renumbered, and an erasure mark propagates (athenaeum#3085).
- Docs: the CHANGELOG preamble now states four conventions for `[Unreleased]` entries: behaviour changes first and `Docs:` entries as a trailing group under each heading, no internal slice name without a gloss, no blank lines between bullets, and a one-sentence headline per theme when a release carries two. The current `[Unreleased]` section follows them; released sections are unchanged (athenaeum#3082).
- Docs: the CHANGELOG preamble now says that a change a release summary calls security-relevant also gets an entry under `### Security`, and `tests/test_changelog_contract.py` checks it for every release after 0.29.0; the 0.29.0 section is left as cut (athenaeum#3081).
- Docs: `docs/guides/stability.md` has a new "Running athenaeum in production" section: pin an exact version, read each release's Upgrading block, upgrade one minor at a time, and note that security fixes ship only in the latest release. The support policy and the CHANGELOG preamble link to it; the policy itself is unchanged (athenaeum#3083).
- Docs: the install guide now says why Python 3.13 is the floor: nothing in athenaeum or its dependencies needs a 3.13 feature; CI tests one Python version at a time and the package declares only that one (athenaeum#3084).
- Docs: the README Quick start's sample `athenaeum doctor` output now reads `running X.Y.Z; latest release is X.Y.Z` instead of naming a release, so it no longer goes stale at each release (athenaeum#3078).
- Docs: the README Quick start now says, directly after its first code block, that the later steps (`athenaeum run`) need a Claude Code login or an `ANTHROPIC_API_KEY`, and links to where that is explained (athenaeum#3079).
- Docs: [a Linux clean-container install of the Claude Code plugin, re-run after its re-sync to 0.29.0](docs/measurements/plugin-clean-install-linux-resync-0.29.0-2026-11-21.md): the server starts, `remember` and `recall` work, and a configured `knowledgePath` is used; the two install-message gaps it found are fixed under `### Fixed` (athenaeum#3053).
- Docs: [the no-API-key first recall, re-verified on the published 0.29.0](docs/measurements/first-recall-no-api-key-0.29.0-2026-11-21.md): a fact told in one session is recalled in a new one; the stale index hit after `athenaeum run` and the plan-usage figures it found are fixed under `### Changed` and `### Fixed` (athenaeum#2307).
- Docs: [the shipped 0.29.0 push on the native-memory grid](docs/measurements/combined-push-grid-2026-11-21.md): leaving native memory on beside the push costs 34% to 68% more per correct answer at 1,000 and 3,000 pages for no gain in correctness, and the agent never reads it (athenaeum#3073).
- Docs: `docs/design/security-posture.md` has a new "Encryption at rest" subsection with a threat-model table per surface (local disk with and without full-disk encryption, the local index and caches, a hosted git remote, a cloud-synced folder, remote HTTPS mode, the model provider). It states that embeddings count as plaintext, that the cache directory belongs outside synced folders and only on encrypted backups, and that no at-rest option reduces what the model provider sees (athenaeum#3076).
- Docs: [carrying conversation context into the per-turn topic extractor, rounds 1 and 2](docs/measurements/context-carryover-round1-2026-11-21.md): adding the previous turn is the only arm that clearly beats prompt-only extraction (+.043 strict push coverage over 202 tasks), so it is built ungated as athenaeum#3105 (athenaeum#3104).
- Docs: `docs/guides/claude-code.md` has a new section 8 recommending, as an opt-in, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` when the per-turn push is installed. In the combined push grid, native auto-memory on cost 30 to 70% more per correct answer at the same correctness, and the agent opened a native memory file in 0 of 330 sessions. The section names what turning it off stops (new auto-memory files for the `raw/auto-memory/` intake; files already written stay readable), what it leaves alone (the push, `recall` and `CLAUDE.md`), and how to check. No plugin or hook default changes; the plugin and hook READMEs point to it (athenaeum#3094).

### Added

- A store can opt in to opaque page file names: `opaque_filenames: true` on a `storage.adapters` entry makes every NEW page written to that surface a uid-only `<uid>.md` instead of `<uid>-<slug-of-name>.md`, so a listing of the store no longer shows whose records it holds. Default off, so existing stores are unchanged; pages already on disk keep their names, and commit messages and page bodies are untouched. Recall, compile, `read_entity`, link resolution and `uid-collision-lint` find pages by uid and work unchanged (athenaeum#3077).

### Fixed

- The Claude Code per-turn hook now reads linked notes and parent names from the configured `KNOWLEDGE_ROOT` (environment or the cache `config.env`) instead of always `~/knowledge/wiki`, so an install whose store is elsewhere no longer silently loses both (athenaeum#3096).
- The plan-usage figures that `athenaeum init`, the README quick start and `docs/guides/install.md` quote now match what compiles cost: about 2 to 3 model calls, 3,200 to 7,000 tokens (in plus out) and 18 to 50 s per note, measured on 0.28.0 (2026-11-20) and 0.29.0 (2026-11-21), and 3 notes in one run took 7 calls, 9,233 tokens and 50.8 s. The old 0.26.0 figures sat above the 0.29.0 samples and below a 0.28.0 one (athenaeum#3092).
- `athenaeum status` no longer appends the claude CLI's raw JSON output to the not-logged-in compile failure reason; the reason now ends after the `/login` fix text and the raw output goes to the debug log (athenaeum#3091).
- The Claude Code plugin's `knowledgePath` option now carries its default in its title (`Knowledge base path (default ~/knowledge)`), which `claude plugin configure` prints, and its description opens with `Optional: leave unset to use ~/knowledge.`; the plugin README explains that Claude Code's `not yet set` notice at install is expected for this optional option (athenaeum#3098).
- The Claude Code plugin's missing-`uv` message now also says that Claude Code may keep the athenaeum MCP server skipped for about 15 minutes after a failed first connect, even once `uv` is installed, and that editing the plugin config (`/plugin`, or `claude plugin configure athenaeum@athenaeum-claude-plugin`) retries at once. The plugin README gains a troubleshooting note on the wait and on what the `still preparing` line means in that case (athenaeum#3097).

### Security

- Opt-in `opaque_filenames` on a `storage.adapters` entry keeps the names of the people and organisations a sensitive store holds out of its file listing (a host's web view, notification emails, CI logs). It covers new pages only: existing file names, commit messages and page bodies still carry names, and it is not encryption (athenaeum#3077).
- Store reads at a past revision now go through the repository's smudge filters, so a filter-based encryption-at-rest scheme cannot silently make `sync.mode: integrate` hold every concurrent edit. Nothing is encrypted by athenaeum itself; confidentiality on a librarian's machine still rests on full-disk encryption plus host access control (athenaeum#3076).

## [0.29.0] - 2026-11-21

**Summary.** 0.29.0 makes the per-turn push carry more of the answer: it now
ends with an excerpt of the top match and names the pages that match links
to, so a turn that needs one passage, or a page one link away, often needs no
`recall` call. It also adds more experimental groundwork for sharing a store
between several installs: per-store intake routing, raising pages between
stores and retracting them, declared store rights, a search index separable
by store, and a safer `sync.mode: integrate`. It is a MINOR release because it
adds features (0.28.1 to 0.28.13 were never published). `athenaeum.__all__`
and the declared dependencies are unchanged.

For most users:

- Breaking changes: none.
- Behaviour changes: each per-turn push is longer. The excerpt (default 600
  characters) and up to six linked-page lines are added after the bullets,
  inside the existing push-token budget and Claude Code's 10,000-character
  hook output cap. Set `ATHENAEUM_PUSH_EXCERPT_CHARS=0` (or
  `recall.push_excerpt_chars: 0`) to turn the excerpt off. `athenaeum recall`
  now prints a line to stderr on an empty result and adds a line when the
  query names something no returned page mentions.
- The search index is rebuilt automatically on the first run after upgrading
  (FTS5 schema version 7, vector metadata schema version 4). On a large
  corpus that run takes longer than usual.

Experimental and not called by a single-store install: intake routing,
the raise ledger and retract, `athenaeum.store_intake_dispatch`,
`athenaeum.store_reviews`, the erasure mark and the integrate-mode sync
changes build on the 0.28.0 federated-store groundwork. They may change
without notice. See `docs/guides/stability.md` for which surfaces count as
stable.

Security-relevant: an install now refuses to mount a declared store whose
`_store/access.yaml` does not grant it read, and a store's declared rights
can only narrow the write guard, never widen local config. Both apply only
to a surface that carries a declaration; a surface without one behaves as
before.

**Upgrading from 0.28.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. Expect the first run to rebuild the search index. No other steps.

### Changed

- Docs and eval harness: native memory against the push at 1,000 and 3,000 pages (the native `MEMORY.md` index truncated at Claude Code's 200-line cap, verified live), and a push carrying the linked neighbours of every hit. Native memory's advantage on `unprompted_push` tasks does not survive at that size; the neighbour push answers them at every size tested (athenaeum#3066)
- Docs and eval harness: a native-memory baseline across Haiku, Sonnet and Opus (built-in auto memory against athenaeum's push and pull), and one-factor tests on Sonnet of push shape, a recall instruction line, a coding plugin and a takeover arm, with an Opus spot-check. Native memory does better than the push on tasks that never mention the stored fact; an excerpt in the push cuts cost without losing answers (athenaeum#3061)
- Docs and eval harness: a host-config measurement of the `push_breadcrumb_pull` recall rate with tools upfront, deferred behind `ToolSearch`, and with a coding plugin. Deferral does not lower the pull rate on task-shaped probes (about 0.99 in all three); on `unprompted_push` tasks the pull rate is low everywhere and lowest with the plugin. Probe sessions for the pull-family arms now run in a fresh empty working directory instead of the repository (athenaeum#3057)
- `athenaeum push-metrics pull-diagnosis` now counts a native auto-memory topic read made through any tool, not only the built-in `Read`, `Grep` and `Glob`: a call whose input names a path inside an auto-memory directory (other than the `MEMORY.md` index), in a string field or a list such as a glob list, counts too. A write-capable tool (an edit or write tool) is never counted, and a field that mentions a memory path in prose is not a read. The JSON adds `native_topic_read_builtin` and `native_topic_read_other`, which split `native_topic_read` (athenaeum#3056)
- Docs: re-ran `pull-diagnosis` on the deployment with the athenaeum#3056 reader and corrected the native topic column in `docs/measurements/pull-diagnosis-2026-11-21.md` section 5. Interactive native topic reads are 14 of 679 pushed windows (2.1%), all through a non-built-in tool, against 42 (6.2%) Athenaeum pulls, so the conclusion is unchanged (athenaeum#3059)

- Docs: `docs/measurements/pull-diagnosis-2026-11-21.md` section 5 now holds the deployment counts (athenaeum#3038). In interactive pushed windows the agent pulled from Athenaeum in 6.2% of windows and read a native auto-memory topic file in none. `recall` was deferred behind tool search in every interactive session. By the note's rule, the lever for athenaeum#3032 is to make the push carry the answer.
- `athenaeum recall` no longer ends silently on an empty result: it prints one line to stderr saying nothing matched, and points to `athenaeum doctor` when the search index is missing or empty. A raw-intake hit now carries the `[uncompiled]` marker (at the start of the preview column, so the tab-separated columns are unchanged), using the same predicate as the MCP `recall` tool. Stdout for an empty result and the exit code are unchanged (athenaeum#3043)
- The `claude` CLI not-logged-in error now leads with the fix (run `claude` then `/login`, or set `ANTHROPIC_API_KEY` and use `llm.provider: api`) and puts the CLI's own output after it as detail, cut at a word boundary with `...` when long instead of mid-token (athenaeum#3044)
- Docs: the north star states shipped behaviour for raw intake (recallable, labelled `[uncompiled]`, ranked below compiled pages, so a note is available the same day) instead of forbidding it. Three method rejections (per-source parsers, an LLM as the shape detector, a separate short-term store) move to `docs/design/method-rejections.md`. Section 2.1 says the read interface includes uncompiled hits, and section 2.12 allows the filing checks to run right after publish for a value another checked writer already filed, with a failure opening a correction and never holding the publish. `docs/use-cases.md` section 3 now says federation is being built and names the four design notes and epic athenaeum#2631 (athenaeum#2809)

- Docs: `docs/design/host-cursor.md` is corrected against the Cursor probe (athenaeum#2395). The interactive CLI does deliver a Claude-format `UserPromptSubmit` hook's `additionalContext` to the model every turn, `beforeSubmitPrompt` carries `session_id`, `type: "stdio"` is not required, and `sessionStart` injection lands for hooks that finish within about 60 seconds. Claude-format hook groups need a `matcher` key, and `--print` mode does not run the prompt hook
- Clean-machine check of the Claude Code plugin on Linux, in a throwaway container with no mounts (athenaeum#2308). The plugin installs from its private self-hosted marketplace, but its MCP server cannot start as shipped: the launcher omits the `[mcp]` extra and nothing creates the knowledge directory. With three workarounds a fact was remembered, compiled on the Claude Code login and recalled in a new session. The first-session "still preparing" message and the uninstall check pass; the `uv`-missing message is written but discarded by `2>/dev/null`. Report: `docs/measurements/plugin-clean-install-linux-2026-11-20.md`.

- First recall without an API key, measured live on 0.28.0 (athenaeum#2307): with no `ANTHROPIC_API_KEY` and a Claude Code login, a fact told through `remember` was compiled by the default `claude-cli` provider and returned by `recall` in a new session, and the no-login counter-example now names what is missing in `init`, `doctor` and the failed run. A single-note compile took 3 calls, 3,625 to 7,025 tokens and 24 to 50 s; the CLI gives no share of the plan's limit. The counts are in `docs/measurements/first-recall-no-api-key-2026-11-20.md`.
- `recall` now says so when the query names something no returned page mentions. A capitalised query word that appears on none of the pages shown (`Yusuf Adeyemi` when no page names him) adds one line after the results, telling the agent that the store most likely has no page on that name, so searching again for part of the name or another spelling will not help. It targets the abstention cost on the native-memory grid, where the verdict arm spent four `recall` calls per unknown name before saying it did not know. Over every `recall` call stored from run 44783114473, the line would have appeared on 49 of 71 abstention calls and on none of 451 others. The per-row counts and projection are in `docs/measurements/abstention-cost-2026-11-21.md` (athenaeum#3033).

- North-star grid: the oracle control now tolerates one delivered-page omission. When an enrolled class and scale has failing `oracle` rows that are all marker misses with delivery, and at most one probe is involved, that (probe, scale) pair is excluded from every arm, native arms included, for conditions 1, 2 and 3, and the report names it in an "Excluded by the oracle tolerance" table; a second failing probe, or a miss without delivery, still voids. `spend_approver_named` gains the alternative marker `requester explain` on its second page. `grader_revision` moves to `athenaeum#3029`; `corpus_digest` does not (pages are untouched). Run 44783114473's stored rows are re-read offline in `docs/measurements/native-memory-baseline-2026-11-20-regrade.md` (athenaeum#3029).

### Added

- The per-turn push now carries the linked neighbours of its hits: the pages the matched pages' `related` edges point to, pooled across every hit, deduplicated, never a page the bullets already name, the neighbours of higher-ranked hits first, at most six lines. Each line is `name — description`, under a `Linked from the matches above:` line after the excerpt, so the page that answers a task one link away from what matched is named without a `recall` call. A dangling, retired, tombstoned or superseded target is left out, and a hit with no `related` edges adds nothing. The block takes only what the push-token budget and Claude Code's 10,000-character hook output cap leave after the bullets and the excerpt; a line that does not fit is skipped, never cut. Its tokens count toward the top page's `token_cost`, and the push ledger row records how many lines were pushed (`neighbour_lines`, shown by `athenaeum push-metrics tail`). `build_context` takes `neighbour_lines` (default `0`, no block) and needs `wiki_root` to read the edges; `build_context_for_turn` passes six, so the Claude Code hook pushes it. Neighbours are not added to the session's seen list (athenaeum#3070)
- The per-turn push now ends with an excerpt of its top match: the passage of that page which matched the message, under a `Top match, excerpt of "<name>":` line after the bullets, so a turn that needs only that passage gets it without a `recall` call. Length comes from `ATHENAEUM_PUSH_EXCERPT_CHARS` or `recall.push_excerpt_chars` (default 600, at most 2000; `0` turns it off), and the excerpt is cut further to fit the push-token budget and Claude Code's 10,000-character hook output cap, or left out when too little room remains; bullets are never trimmed for it. Its tokens count toward the top page's `token_cost` in the envelope and the push ledger. An index without a `body` column pushes no excerpt. `build_context` takes `excerpt_chars` (default `0`, no excerpt) and `build_context_for_turn` resolves it, so the Claude Code adapter, `athenaeum context` and the Codex adapter push the same excerpt (athenaeum#3032)
- `examples/claude-code/CLAUDE.md.example` has a "Per-turn push" section ending with a one-line instruction: when a pushed item looks relevant, call `recall` yourself before answering. The Claude Code guide and the hook setup steps document it, and the setup steps give a command that copies that line from the shipped example into `~/.claude/CLAUDE.md` once (athenaeum#3032)
- `athenaeum push-metrics pull-diagnosis` counts, per turn window that got a proactive push, how often the agent pulled: `recall`/`read_entity` calls, reads of a native auto-memory topic file (the `MEMORY.md` index and `Bash` reads counted apart), and `ToolSearch` calls for `recall`. It also counts, per session, whether `recall` was deferred behind tool search, whether its server failed, and whether it was called. Counts and rates only; read-only, no model calls. The diagnosis note `docs/measurements/pull-diagnosis-2026-11-21.md` sets out what the published counts already settle, and leaves the deciding counts for a run of this reader on the deployment (athenaeum#3032)
- Sync: the erasure mark. `erasure.erase_pages_and_commit` deletes pages and commits the deletion with one `Athenaeum-Erasure: <uid>` line per page (a uid and nothing else, no name, path or reason). Integrate reads the history between the common ancestor and each side through the store seam (`store.deletion_commit_messages`); a page deleted on either side by a commit marked for its uid is deleted in the merge even when the other side edited it, and the merge commit records `Athenaeum-Erasure: <uid>` for it with no page line. A deletion without the mark is still an ordinary retire, contested against an edit (athenaeum#2998)
- Intake routing S3a (athenaeum#2999): the compile write path (sync and batch transports, page recompile) takes a new page's store from the intake decision (`intake_destination`), with `storage.mapping` as the default store, so every page lands where it did before. A decision naming a store this install does not hold or cannot write fails closed to the personal store and is reported.
- A retract now applies in the target (athenaeum#3003, raise S11). `raise_retract.apply_retract` finds the copy by its derived uid, follows a tombstone, and removes an untouched copy (projected payload hash equal to `raised_from.content_hash`) through `apply_retirement`, with `Athenaeum-Raise: <raise_id> seq=<n> retract` on the removal commit. An edited copy raises a remove-or-keep decision (`answer_retract`; kept sets `watch: ended`), a still-waiting raise is withdrawn, and a retract that did not come from the raise's proposer and location becomes a decision. The store raw-intake run registers it for the `retract` kind.
- A store's raw intake on its single compiling install now lives at `raw/_stores/<store_id>/` (athenaeum#3000, intake routing S15). The discovery that feeds classify skips it, so nothing there reaches the capture gates, `decide` or the member's personal classify path; the intake run hands each file to a per-store dispatcher (`athenaeum.store_intake_dispatch`, a handler registry keyed by message kind, `raise` acceptance first). A message naming another store than its directory is not applied and is recorded; a non-conforming file is raised as a decision in that store's queue; a directory that is not a valid `store_id` is reported and not read. The recall-index config check now refuses any indexed root, including a `recall.extra_intake_roots` entry, that is or contains `raw/_stores/`.
- The raise ledger (raise S4): `athenaeum.raise_ledger` defines the raiser's row (`raise_id`, `seq`, origin and target `store_id`, `source_uid`, `route`, `content_hash`, `sent_at`, `state`; ids and a hash, no page text), a parser that reports a malformed row without raising, an append-only writer, and readers that return the latest row per `raise_id` by `seq`. It is registered in the artifact registry as operational, store-durable state in the cache dir (`_raise_ledger.jsonl`). Nothing writes it yet (athenaeum#3001)
- Raise S7b: a `raise` or `raise_held` decision can be answered reject with a reason code from a fixed list (`athenaeum.raise_acceptance.reject_raise`, `answer_decision`); the ledger records the `raise_id` as rejected and the message is removed from the store's raw intake once every message in its file has a final disposition. A later message of any kind for a rejected `raise_id` is dropped by rule and recorded, with no decision. A taken uid or a failed rule check is held as a `raise_held` decision naming the uid, the reason and the waiting message, answered reject (or accept once a taken uid is free); a duplicate is recorded only (athenaeum#3002)
- An install no longer mounts a declared store it cannot read. A `storage.adapters` surface whose `_store/access.yaml` does not grant `owner.asserter` read (propose alone does not count), or whose declared `store_id` differs from the entry's new optional `store_id`, is left out of the index and of recall; the refusal is reported per store in the log and the run summary, and nothing is deleted. A store with no declaration mounts as before; an invalid declaration, or a directory that cannot answer, mounts it as a reader and says so (athenaeum#2989)
- A store's declared rights now narrow the write guard. When a surface carries `_store/access.yaml` and the owner's `owner.asserter` does not hold compile there (a reader, a proposer only, not listed, an invalid declaration, or a directory that cannot answer), every write to that surface's pages is refused with `ReadOnlySurfaceError`, whatever the adapter's `read_only` says. The declaration never widens local config, and a surface with no declaration behaves as before. Rights are resolved once at run start (or on the first write when no run started), never per write and never on the recall path (athenaeum#2988)
- The search index is now separable by surface: every FTS5 row and vector embedding records the surface it came from, and `list_surface_derived_data` / `remove_surface_derived_data` list and remove one surface's derived data without reading or rewriting another's. An existing index is rebuilt automatically on the next run (FTS5 schema version 7, vector metadata schema version 4). (athenaeum#2990)
- `athenaeum store access check`: a read-only command that compares each mounted declared store's rights with the local `read_only` setting and with this install's recorded last fetch and last real push per location (no push is made; a never-pushed install reports `push: not yet observed`), and refuses a declaration that breaks the one-writer rule, holds answer without compile on a store with no bench, or has a software-only librarian with no person holding answer. Exits 2 on any difference or refusal; `--json` gives the same report. The last fetch and push outcomes are kept in a small machine-local file in the cache dir. A principal block may now carry an optional `type` (athenaeum#2991)
- The `reviews` block of a store declaration now has meaning: `athenaeum.store_reviews` finds each review's source among the mounted stores, runs a review only when the source's own declaration grants the reviewing principal read, computes when it is due from `every` and the last run, and keeps the cursor and a run record (counts only, no source text) in the install's own state. No model is called and nothing is written to the source. (athenaeum#2992)
- `athenaeum uid-collision-lint` is a read-only check that reports each uid carried by more than one page inside a single surface, with the page paths and which pages are tombstones. It exits 2 when it finds one and offers `--json`. The same uid on two different surfaces is not reported. Both 8-hex and 16-hex uids are handled. (athenaeum#2993)
- Sync: each repository in `sync.mode: integrate` now takes a lease on a lock file inside its own git directory (`athenaeum-sync.lock`, never tracked or committed) for the integrate and push steps, inside the run lock, through the existing single-machine `flock` lease. A second process on the same clone skips the repository and reports `lease-held`; separate clones and `fast_forward` repositories are unaffected. (athenaeum#2997)
- Sync: a repository in `sync.mode: integrate` is now checked, before each integrate, for tracked machine-local files (the artifact registry's `operational` / `machine-local` entries). A finding is a `machine-local-files` row in the run summary and a log warning; the sync goes on and nothing is untracked. `athenaeum machine-local-check` runs the same check read-only and exits 2 on a finding. (athenaeum#2994)
- Integrate mode no longer blocks the whole sync when two installs minted the same page uid. A uid added on both sides with a different `type` or normalised `name` is a collision: the local, unpublished page gets a new 16-hex uid, its file is renamed, references to the old uid made in the same unpublished local commits are rewritten (a reference in anything already published is left alone), and the merge commit records `Athenaeum-Uid-Reminted: <old uid> <new uid>`; the run summary counts re-mints as `uid_reminted`. The same uid with the same `type` and name is one page merged against an empty ancestor. A uid already in the common ancestor on two pages still blocks (athenaeum#2996)
- A page that integrate mode holds because two installs changed it and the librarian could not settle it is now filed as a `held-page` decision in the owning store's own decision queue, naming the uid, the contested units, the reason codes and the base, local and remote blob ids (no page text from another store). The `Athenaeum-Page` line of the merge commit carries `decision=<id>`, the decision shows in the one decision listing, and `answer_held_decision` applies "keep the published version", "take the local version" or a supplied merged text as one ordinary new commit and closes the decision. The published version stays on the page until then; a `deferred` page is not filed and a page settled by rule files nothing; filing the same held page twice makes one decision (athenaeum#2995)

### Fixed

- Claude Code plugin (staged tree): the MCP server now starts on a clean machine. The launcher installs `athenaeum[mcp]` at the pinned version, the first `serve` creates a missing knowledge directory through `athenaeum init`, `userConfig.knowledgePath` reaches `athenaeum serve --path`, and the "install uv" message goes out as SessionStart hook JSON (`systemMessage` plus `additionalContext`) instead of being discarded by `2>/dev/null`. The install runs inside the MCP start, so a first-session race cannot become the roughly 15-minute cached failed connect. Re-syncing the plugin repo and repeating the Linux container run happen at the next release (athenaeum#3046)
- A note saved with `remember` now reaches `recall` as `[uncompiled]` before any compile, with no credential. On an install without chromadb, `remember` refreshed the vector index (which cannot build there) while `recall` reads the fts5 one, so the note stayed invisible until a manual reindex. And `session-end` now reindexes raw intake even when the compile fails, for a missing credential too, so the index is not left older than raw intake; its exit code and message are unchanged (athenaeum#3042).
- Every Claude-format hook group we ship now has a `matcher` key (`""` where no filter is wanted): `examples/claude-code/settings-snippet.json`, the staged plugin `hooks/hooks.json`, and the hook examples in `docs/guides/sidecar.md` and `docs/design/contradiction-detection.md`. Cursor's CLI silently skips a group without one, so a Cursor user got no per-turn push and no error; Claude Code accepts the key and fires every hook as before. A new test sweeps every JSON example and fenced `json` block and fails if a group lacks the key (athenaeum#3048)
- Removing one surface's derived data no longer misbehaves in two edge cases: a vector index that cannot be opened now raises instead of pruning the manifest and orphaning embeddings, and an index built before the `surface` column existed is handled by deriving the surface from the filename instead of raising. (athenaeum#2990)

- `athenaeum doctor`'s `hooks` check no longer reports a flag as a missing hook script. A hook command with an env assignment holding a command substitution (`SID=$(jq -r '.session_id // empty'); nohup bash <script>`) used to fail with `-> -r`; each simple command of a `;`, `&&`, `||`, `|` or `&`-joined command is now resolved separately, `bash <script>` resolves to the script rather than to `bash`, a word starting with `-` is never taken as the target, and a compound command whose target cannot be determined is a warning instead of a failure. (athenaeum#3021)

## [0.28.0] - 2026-11-20

**Summary.** 0.28.0 makes a fresh install pass its own health check, and gives
the per-turn push ways to stay quiet when it has nothing relevant to add. It
also adds the experimental foundations for sharing a store between several
installs. It is a MINOR release because it adds features (0.27.3 to 0.27.8
were never published). `athenaeum.__all__` is unchanged, but **the declared
dependency floors rise**, which can break an install pinned below them:
`anthropic>=0.50.0` (was `>=0.39.0`) and `fastmcp>=4.0.0` (was `>=3.4.3`).

For most users:

- A fresh `athenaeum init` now passes `athenaeum doctor`. Setup that is not
  finished yet reports `WARN` with the command that finishes it, instead of
  `FAIL`, and `athenaeum init` works under a global git commit hook.
- The per-turn push no longer fires on text the harness injected into the
  prompt. A scheduled or scripted run can switch it off for one process with
  `AUTO_RECALL=false`, which is recorded as a skip. An optional relevance floor
  for pushed pages is available and is off by default.
- The `remember` tool says so when it drops or replaces something the caller
  supplied.

Experimental and not called by a single-store install: the new
`athenaeum.store_*`, `athenaeum.sync_*`, `athenaeum.raise_*`,
`athenaeum.page_merge`, `athenaeum.record_merge` and
`athenaeum.intake_decision` modules are the groundwork for federated stores:
a store declaration, per-store decision queues, a multi-writer sync seam and
raising pages between stores. They may change without notice. See
`docs/guides/stability.md` for which surfaces count as stable.

**Upgrading from 0.27.2**

1. If you pin `anthropic` below 0.50.0 or `fastmcp` below 4.0.0, raise those
   pins first. The installer will refuse the older versions.
2. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.

### Changed

- The declared dependency floors are now ones CI actually tests: `anthropic` is `>=0.50.0` (was `>=0.39.0`; releases before 0.50.0 lack the `OverloadedError` class the retry layer classifies, so overload errors would not have been retried) and `fastmcp` is `>=4.0.0` (was `>=3.4.3`, which declares `mcp<2.0` and could not be installed alongside the required `mcp>=2.0`). A new advisory `floors` CI job installs those floors and runs the SDK- and MCP-touching tests; `docs/guides/install.md` lists which dependency versions CI tests (athenaeum#2909).
- A remote `remember` now says so when the server replaces or drops frontmatter the caller wrote: a note's own `audience:` that differs from the pinned audience, an `audience:` grant on a restricted note, or `access: open`. The reply gains a `Note:` line after `Saved to ...` and the server logs it at info level; before, the change was silent. `docs/guides/remote.md` also now states that notes saved before 0.27.2 stay untagged, that no command retags them, and that saving the note again through the remote `remember` is the one way to make it recallable by the restricted audience (athenaeum#2922).
- The `remember` MCP tool now says so when it drops a caller-supplied `source`: the reply gains a second line (`Note: the supplied \`source\` was ignored; ...`) and the server logs a warning, where before the value was discarded with nothing at warning level. Omitting `source`, or naming the transport default itself, changes nothing (athenaeum#2900).
- The README states the prerequisites (`git`, an API key or a logged-in `claude` CLI, Python 3.13+) before a single `uv tool install` line instead of repeating the install command and the Python requirement (athenaeum#2907).
- The owner-only `access:` levels (`internal`, `confidential`, `personal`) are now defined once, in `athenaeum.models`, and the remote `remember` audience stamp reads that same set, so the two can no longer drift apart (athenaeum#2924).
- `athenaeum doctor` now reports the first-run setup checks (`mcp`, `hooks`,
  `key_mode`, `search_index`) as `WARN` with "setup pending" and the command
  that finishes setup, instead of `FAIL`, so a fresh `athenaeum init` exits
  `0`. Present-but-broken state (unparseable `settings.json` or
  `.claude.json`, a hook whose script is missing, an unreadable fts5 index, an
  unrecognised `llm.provider`) is still `FAIL`. The README Quick start now runs
  `doctor` after `test-mcp` with sample output. Topic extraction also logs a
  one-time-per-process warning when it falls back to the regex extractor
  because no LLM credential is available, naming how to enable LLM extraction
  (athenaeum#2906).

- The per-turn push no longer fires on text the harness injected into the prompt
  channel (background-task notices, messages from other agents, system
  reminders). A wholly injected submission is skipped and recorded as one push
  ledger row with `skip_reason: harness_injected`; a submission mixing injected
  and user text is queried on the user text only. The Claude Code adapter
  supplies the patterns and the engine supplies the skip
  (athenaeum#2914).

- North-star grid: the oracle positive control now gates the report. When any
  condition-2-enrolled class scores below 1.000 at oracle, the decision block
  prints as void (no conditions, cutoff scale or verdict table), the marker
  matcher strips markdown emphasis (`**bold**`, `_italic_`) before matching
  (paraphrase is still not accepted), and four probe markers that named a fact
  the question did not ask for are repaired. `grader_revision` moves to
  `athenaeum#2918`; `corpus_digest` does not (pages are untouched). The 30
  failing oracle cells of run 44438673846 are classified and re-graded offline
  in `docs/measurements/north-star-oracle-control-regrade-2026-11-19.md`
  (athenaeum#2918).
- The README Quick start now opens with a three-command block (install, `athenaeum --version`, `athenaeum test-mcp`) and says it needs no API key; the nightly-cost and `page_recompile` prose moved from the README to a new guide, `docs/guides/nightly-cost.md`, linked from the README and `docs/index.md` (athenaeum#2923).

### Added

- The sidecar guide and the environment reference describe how a scheduled or
  scripted run whose prompt carries all its input skips the per-turn push:
  its launcher sets `AUTO_RECALL=false` for that run, the explicit `recall`
  tool still works, and the launcher value beats the cached config
  (athenaeum#2977).
- The per-turn push writes one skip row with reason `declared` when the
  caller turns it off with `AUTO_RECALL=false`, so a declared-off turn is
  counted as skipped rather than read as a turn the hook never saw. The row
  holds only the reason, session id and timestamp. `athenaeum push-metrics
  baseline` reports skipped turns (`skipped_turns`, `skipped_by_reason`,
  `skip_only_sessions`) separately from pushes, and a session whose only rows
  are skips gets the reference reason `push-skipped` instead of
  `no-push-records` (athenaeum#2976).
- The per-turn push applies the push-path relevance floor
  (`recall.relevance_floor.push.<backend>`, or
  `ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5`) before the count cap. FTS5 and
  vector candidates are each judged in their own direction. A dropped
  candidate is not counted in the overflow line. The floor stays off by
  default, and with no floor set the envelope is unchanged. Direct
  `build_context` callers, such as the static-refresh adapter, are not
  affected (athenaeum#2978).
- Filing checks after a raise is accepted (`athenaeum.raise_filing_checks`, athenaeum#2927, slice S21 of the federation raise and retract design). Once `accept_raise` has created a raised copy, or `apply_supersede` has replaced one, the target store runs the same three filing checks as the sync (a contact value already on another page of the store, an address whose local part names a different person, a person-shaped address on an organisation's page) on the copy, reading the target's pages at the commit that published it, and opens a `filing-check` item in the target's decision queue naming the copy for each failure. A created copy is checked whole and a replaced one on the units that changed. The checks run only after the copy is committed and its acceptance recorded: they never reject, hold or ask about a raise, never edit the copy, and a crash in them leaves the acceptance standing. The result is the new `filing` field of the returned `Outcome`. The checks themselves move to `athenaeum.filing_checks`, shared with `athenaeum.sync_filing_checks`, whose behaviour is unchanged.
- Apply a supersede in the target (`athenaeum.raise_supersede`, athenaeum#2940, slice S13 of the federation raise and retract design): `apply_supersede` finds the copy by its derived uid and decides whether it is untouched by projecting it as it stands and comparing that payload hash with `raised_from.content_hash`, never a hash of the whole page. An untouched copy is replaced by the new payload with the recorded `type` and `tags` adjustment applied again, and `content_hash` and `seq` are updated (commit line `Athenaeum-Raise: <raise_id> seq=<n> supersede`); an edited copy is merged three-way (`page_merge`) with the last accepted version, read by the blob id in the acceptance ledger, as the ancestor, and any contested unit holds the page, keeps the published version and raises a decision. A payload that changes `access` or `audience` is held for a person even when the copy is untouched, and a message with a `seq` no higher than the one applied is ignored. A successor-form supersede stamps `superseded_by` with the successor copy's name slug; when the successor's raise was rejected it is a retract with reason `superseded_at_source`, handed to a caller-supplied applier (raise S11 is not built yet) or held. The ancestor is the payload as the raiser last sent it, filed as a fresh copy would be and pinned under `refs/athenaeum/raise-accepted/` so `git gc` keeps it, so a merged copy never becomes the next ancestor and reverts the target's edits. `store` gains `read_blob` and `write_blob`, and the acceptance ledger gains the reason codes this slice records.
- Accept a raised page, asking every time (`athenaeum.raise_acceptance`, athenaeum#2939, slice S7a of the federation raise and retract design): the rule checks run before anyone is asked and a message that fails is recorded in the acceptance ledger with its reason code and raised as a decision (a duplicate is only recorded); a raise that passes becomes a `raise` decision in the target store's queue showing the payload, where the person may accept it or adjust its `type` and `tags` to something the store's `intake` rules accept. Accepting creates the copy at the uid derived from the target `store_id` and `raise_id` with the body unchanged, a `raised_from` block and an `Athenaeum-Raise: <raise_id> seq=<n> accept` commit line, and never overwrites a page already at that uid (the raise is held and a decision is raised). The compiling member's own relevance policy is never applied. `store_decisions` gains `resolve_decision` and an optional `detail` on a filed decision.
- Filing checks after a merge is published (`athenaeum.sync_filing_checks`, athenaeum#2928, slice S17 of the multi-writer sync design). Once an integrate-mode push that carried a merge has succeeded, the install runs three of the section 2.12 checks (a contact value already on another page of the store, an address whose local part names a different person, a person-shaped address on an organisation's page) on the units whose value differs from the remote's value just before the push, and opens a `filing-check` item in that store's decision queue naming the page and the unit for each failure. The pages are read at the pushed commit through the store seam and no index is consulted. The push never waits on the checks, no unit is held and nothing is reverted; a crash in the checks is a `filing-checks` row in the run summary and does not fail the sync. `PushOutcome` gains `remote_before` and `pushed`, `IntegrateResult` gains `remote_tip`, and `page_merge.page_units` names a page's units.
- Integrate mode for a store's pages (`athenaeum.sync_integrate`). A store whose
  `_store/access.yaml` declares `sync.mode: integrate` is synced by snapshot,
  fetch, one two-parent merge commit (never a rebase), compile and a push that,
  when rejected, integrates and pushes again up to three times before reporting
  `push: failed, reason: contended`. Pages merge by unit, a contested unit keeps
  the remote value, and every `_store/` file or unregistered path changed on both
  sides keeps the remote version. A merged page that has no `uid`, `type` or
  `name`, carries a conflict marker, or links from a shared surface to a private
  one is held. The merge commit records `Athenaeum-Sync: 1` and one
  `Athenaeum-Page:` line per page changed on both sides, with blob ids only. A
  store with no declaration stays fast-forward; `sync_mode: fast_forward` under
  `storage.adapters.<name>` narrows an install, and a local `integrate` on a store
  that does not declare it is ignored and reported (athenaeum#2935).
- A two-clone sync test harness (`tests/fixtures/two_clone_harness.py`): one bare
  remote and two installs, each with its own clone and configuration, that
  diverge and drive fetch, merge commit and push through the store seam over the
  local file transport, with no network and no model call (athenaeum#2932).
- A decision queue per store (`athenaeum.store_decisions`): a decision is filed
  with the one store whose page it would change, in that store's own local queue
  file. It quotes only that store's pages and records any other store's page by
  `store_id` and uid alone, filled in on display from the viewer's own mounts
  (an unreadable page is shown only as unreadable). `list_pending_decisions`
  stays one listing: every item names its `store_id` (`personal` for the existing
  queues), and a store on which the owner does not hold answer contributes
  nothing (athenaeum#2934).
- The raise acceptance ledger (athenaeum#2938, slice S5 of the federation raise and retract design): `athenaeum.raise_acceptance_ledger` defines the row shape and parser for one disposition per raise message (accepted, rejected with a fixed reason code, or held), carrying ids, the proposer's identity, the arrival location, the time, the payload hash, any type and tags adjustment, the accepted blob id and, for a fact, the page uids written. Lookups answer whether a `raise_id` is rejected and which adjustment applies to later payloads. It is registered in `ARTIFACT_REGISTRY` as `raise-acceptance-ledger`, kept in the install's cache dir, holds no page text or source page identifier, and never enters the recall index.
- `athenaeum.store` gains the write side of the multi-writer sync seam:
  `write_merge_commit` builds the merged tree and a two-parent merge commit first
  and moves the local branch last (all or nothing), and `push_branch` pushes
  without force and reports a rejection because the remote moved apart from any
  other failure. `StoreCapabilities` gains `multi_writer`, which only a store
  versioned by git with a remote can declare. Nothing rebases or rewrites a
  commit (athenaeum#2931).
- `athenaeum.record_merge.merge_records(kind, local, remote)` is a pure merge of
  a record file changed on both sides: records are read through the file's own
  parser (for the pending merges list, `parse_pending_merges_text`), keyed by
  id, unioned in a stable order and written back through its renderer. A record
  resolved on one side and open on the other takes the resolved state; one
  resolved differently on the two sides is returned as held for a person.
  `merge_derived` takes one side of a regenerated file and says to regenerate
  it. No file access, git call or model call, and nothing calls it yet
  (athenaeum#2929).

- `athenaeum.store` gains the read side of the multi-writer sync seam: fetch a
  remote branch, find the common ancestor of two revisions, read a file at a
  revision, list paths changed between two revisions, and detect rewritten
  remote history. Read-only; pull and push are unchanged (athenaeum#2930).
- The `intake` block of `_store/access.yaml` (declaration `version: 2`): a
  `default` of `accept` or `refuse` and ordered `type`/`tag` rules, last match
  wins, a tag covering its `/` children as the relevance policy matches them.
  A `subject` key, a `route` or `always` verdict, or the block in a version-1
  file is refused. `athenaeum.store_intake.intake_accepts` is the pure accept
  check; nothing applies it yet (athenaeum#2936).
- `athenaeum.store_rights`: the `DirectoryAdapter` protocol, the built-in `static`
  adapter (reads the declaration's `groups:` block) and `resolve_rights`, which
  returns the subset of read, propose, compile and answer an owner holds on a
  store, keyed by `asserter_identity_key` and never a role name. A directory that
  cannot answer resolves as a reader only. A librarian run resolves the owner's
  rights on its surfaces at start and logs one INFO line each; nothing acts on
  the result and a failure is swallowed, so no run behaves differently
  (athenaeum#2933).

- `athenaeum.raise_provenance` parses and validates the `raised_from` block of a
  raised copy, failing closed (any key outside the nine of the design note is
  refused), pins `raise:<raise_id>` as a typed source, and backs a new
  read-only command, `athenaeum raised-from-lint`, that reports a page whose
  block is malformed. `raised_from` is now left out of `content_hash`. No page
  is written or changed; the precedence rank of the `raise` source type stays
  unset (athenaeum#2626, athenaeum#2799).
- `athenaeum.raise_projection`, a pure module with no I/O: the raise
  projection of a page (`type`, `name`, `description`, `aliases`, `tags`,
  `access`, `audience` and the body with links reduced to their labels), the
  payload hash over that projection, `raise_id` / `message_id` minting and
  validators, and the derived uid of a raised copy. Nothing calls it yet, so no
  install behaves differently (athenaeum#2626, athenaeum#2798).
- `athenaeum.raise_messages`, a pure codec for the six raise protocol records
  (`raise`, `propose-fact`, `supersede`, `retract`, `lapse`, `attest`) inside the
  existing envelope-first JSONL batch, with the fixed retract reason codes and a
  refusal of any field that names the source page. A file or record that does not
  conform comes back as a fallthrough and never raises. Nothing calls it yet, so no
  install behaves differently (athenaeum#2626, athenaeum#2937).
- `athenaeum.store_access` parses and validates a store's declaration,
  `_store/access.yaml`, failing closed: a present-but-invalid file yields a result
  naming each offending key, and nothing reads it yet so no install behaves
  differently. `_store/` files are registered as `config` artifacts, and a
  `_`-prefixed directory of any surface is no longer yielded as a page by
  `PageLocator.iter_surface_pages` or the index build (athenaeum#2772).
- `athenaeum.page_merge.merge_page(base, local, remote, spec)` is a pure
  three-way merge of one page by unit (frontmatter key, H2 section, lines in
  a section) using the multi-writer sync design's rule table. It returns the
  merged text, the contested units, the held units with a reason code, and the
  rule that settled each unit. `access` and `audience` are never merged: a
  difference in either is held, and contested or held units carry the remote
  value so the result always parses. It does no file access, runs no git
  command and calls no model, and nothing calls it yet. The section and list
  helpers it shares with the structured upsert moved to `athenaeum.page_text`
  (athenaeum#2773).
- The relevance policy table gains an optional `Store` column and a `route`
  verdict. A `route` row names a `store_id` or `personal`; `RelevancePolicy.match_route`
  answers the destination question, and `match` / `resolve` still consider only
  `always` and `never` rows, so `never` beats `route` and capture is unchanged.
  The hash, read-back, `relevance_policy` tool and `set_capture_rule` (new
  `store` argument) carry the store. Nothing acts on a `route` row yet
  (athenaeum#2625).
- `athenaeum.intake_decision.decide`, one pure function giving the intake decision for a
  fact (capture, store, type, reason code), now called by the three capture gates in both
  pipeline transports. Only its capture answer is used and it is the one the gates computed
  before, so no install captures, drops or places anything differently (athenaeum#2625).
- New guide `docs/guides/stability.md` says which surfaces count as stable beyond `athenaeum.__all__` (CLI, config keys, MCP tools, file formats), which are experimental and which are internal; the README links it beside the support policy (athenaeum#2908).
- A push ledger row now records the query terms it searched on and which
  extractor produced them (`model`, `regex_fallback` or `regex_only`), so a push
  that missed can be attributed to extraction or to ranking. On by default;
  `push_metrics.record_query_terms: false` (or
  `ATHENAEUM_PUSH_RECORD_QUERY_TERMS=0`) turns it off. Older ledgers read
  unchanged, `push-metrics tail` projects the fields and `athenaeum demo` shows
  them (athenaeum#2916).
- Design record for how the per-turn push should treat self-contained programmatic prompts: a caller-declared skip, then a measured relevance floor, with build slices (athenaeum#2915).

### Fixed

- `athenaeum init` makes its seed commit with git hooks disabled, so a global `core.hooksPath` commit hook (for example a protected-branch guard) no longer aborts it with `git commit` failing on a fresh install (athenaeum#2901).

- Six vector-backend tests (in `test_doctor.py`, `test_cli.py::TestWarnIfBackendCacheMissing` and `test_indexed_surfaces.py`) now skip instead of failing under a `[dev]`-only install without chromadb (athenaeum#2905).
- `athenaeum.store_access` no longer raises on a `_store/access.yaml` whose YAML
  parses but fails to construct a value (an impossible date such as `2026-02-30`,
  a bad `!!int`, deep nesting): it returns the invalid result naming the parse
  failure. A `version` written as `1.0` is now invalid too (athenaeum#2772).

### Security

- `SECURITY.md` now states Athenaeum's exposure to the four open chromadb server advisories (it runs chromadb embedded and never starts a server) and warns against running `chroma run` over the vector index directory; a new test keeps `src/athenaeum` free of server-mode chromadb use (athenaeum#2913).

## [0.27.2] - 2026-11-19

**Summary.** 0.27.2 is a PATCH release on 0.27.0 (0.27.1 was never
published). It changes one behaviour: a note saved by a remote `remember`
(`--transport http`) under a restricted `--audience` is now stamped with the
server's pinned audience, so the writer and anyone else holding that role can
recall it. Before, every restricted audience withheld it, including the
writer's own (athenaeum#2779). It also refreshes the pinned versions in the
CI constraints file, `requirements-ci.txt`, to clear open security advisories
against those pins (athenaeum#2812). That file only constrains CI and
`-c requirements-ci.txt` installs; the dependency ranges the published package
declares are unchanged. `athenaeum.__all__` is unchanged.

**Upgrading from 0.27.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If you run the server remotely with a restricted `--audience`, notes saved
   through it from now on are visible to that whole audience without review.
   Notes saved before the upgrade stay untagged.

### Changed

- A remote `remember` (`--transport http`) under a restricted `--audience` now stamps the saved note with the server's pinned audience (`audience: [<roles>]`), so the caller that wrote it, and anyone else holding that role, can recall it. Before, the note was untagged and every restricted audience withheld it, including the writer's own. The stamp comes only from the server-side pin: it replaces any `audience:` in the note's own frontmatter, drops a note-written `access: open`, and no `remember` argument changes it. A note whose `access:` is `internal`, `confidential` or `personal` (set by intake screening or by the note) is not stamped and stays owner-only. A different restricted audience still cannot recall the note, `--audience owner` and stdio stamp nothing, and `docs/guides/remote.md` now says remote saves are visible to the caller's whole audience without review (athenaeum#2779).

### Added

- Three measurement reports under `docs/measurements/`, linked from `docs/index.md`: why pushed pages are irrelevant, the 2026-11-19 native-memory baseline re-run, and the rendered north-star grid report for that run. Documentation only; no code changes (athenaeum#2921).

### Security

- The CI constraints file `requirements-ci.txt` takes the grouped update of 13 Dependabot bumps that clears open security advisories, among them several against `aiohttp`, plus the transitive pins those updates drag along: counting those, 20 existing pins change and one new pin (`opentelemetry-exporter-otlp-common` 0.66b2) is added. Two of the moves cross a major version, `oauthlib` 3.3.1 to 4.0.1 and `filelock` 3.32.2 to 4.2.1; `fastmcp` and `fastmcp-slim` move from 4.0.11 to 4.1.2, and `aiohttp` from 3.14.3 to 3.14.4. Only CI and installs run with `-c requirements-ci.txt` see the change; the package's declared dependency ranges are unchanged (athenaeum#2812).

## [0.27.0] - 2026-11-19

**Summary.** 0.27.0 is a MINOR release on 0.26.0. It fixes the first-run path:
a note saved with `remember` is now recallable before the first compile,
`athenaeum doctor` and `athenaeum init` report a logged-out or missing `claude`
CLI instead of claiming a login, `init` exits cleanly when `git` is missing or
fails, and `athenaeum import-memory` checks the provider before reading
anything, prices a run per file and lists the files it will read. It adds the
decision-queue digest and an opt-in push notifier, and routes first-person
auto-memory notes to the owner page. The documentation and packaging fixes
asked for by the 0.25.0/0.26.0 release review are in: README quick start
order, project status and release cadence, supported dependency ranges, and
the remote-mode security notes. `athenaeum.__all__` is unchanged. One change is
breaking and data-mutating for scripted callers: answering a decision
(`athenaeum decisions answer` and the `resolve_question`, `resolve_merge` and
`review_audit_item` MCP tools) now applies the answer at once by default, where
it used to only record it (athenaeum#2531). Scripts that relied on the old
record-only behaviour must pass `--apply deferred` (MCP: `apply="deferred"`);
see upgrade step 3. The behaviour changes are listed below.

Behaviour changes an existing install will notice:

- Answering a decision (`athenaeum decisions answer`, and the
  `resolve_question`, `resolve_merge` and `review_audit_item` MCP tools) now
  applies it at once by default. Pass `--apply deferred` (MCP:
  `apply="deferred"`) for the previous record-only behaviour (athenaeum#2531).
- With an owner configured, `user`-type auto-memory notes are now bridged to
  the owner page. The entity-tier calls this adds run inside `max_api_calls`.
  Set `owner.bridge_memory_types: []` to turn it off (athenaeum#2690).
- The `remember` tool ignores a caller-supplied `source` and files the note
  under the transport default (`claude-session` under stdio, `remote-session`
  under HTTP), so `recall` sees it before compile (athenaeum#2764).
- New pages get a 16-hex page uid. Existing 8-hex uids stay valid and are never
  rewritten (athenaeum#2771).
- The `fastmcp` floor is now 3.4.3 (athenaeum#2728).
- The CI constraints file is renamed from `requirements-ci.lock` to
  `requirements-ci.txt`; contents are unchanged (athenaeum#2784).

Experimental surface (not in `athenaeum.__all__`; flags, keys, formats and
import paths may change in any minor release without a deprecation cycle): the
decision digest (`athenaeum decisions digest`, the `queue_digest` MCP tool),
decision push (`notify.yaml`) (athenaeum#2489), the `apply` option on decision answers, the
`owner.bridge_memory_types` key, the `witness_paste` receipt field, the new
`athenaeum.type_guidance` module (athenaeum#2731), and everything 0.26.0 listed as experimental.

**Upgrading from 0.26.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`. The Python floor (3.13+) is unchanged. If you pin
   `fastmcp` yourself, it must be 3.4.3 or later.
2. If you install with `-c requirements-ci.lock`, switch to
   `-c requirements-ci.txt`.
3. If you script `athenaeum decisions answer`, or call the `resolve_question`,
   `resolve_merge` or `review_audit_item` MCP tools, and rely on answers staying
   unapplied until the next `ingest-answers` tick, add `--apply deferred` (MCP:
   `apply="deferred"`) to keep the previous record-only behaviour. Without it,
   each answer mutates the knowledge base at once.
4. If you have an owner configured and do not want auto-memory notes bridged to
   the owner page, set `owner.bridge_memory_types: []`.
5. Optional: re-run `athenaeum registry` to build the
   `registry-body-emails.json` sidecar, so an email-shaped `recall` can find a
   person whose address is only in a page body. Without it, recall behaves as
   before.
6. The manual systemd stamp deletion in the 0.26.0 upgrade notes (step 2) is
   no longer needed: `schedule install` now clears a leftover stamp itself.
7. If you call the `remember` MCP tool with a `source` argument, stop: since
   0.27.0 the tool ignores it and files the note under the transport default
   (athenaeum#2764). From the release after 0.27.2 the reply also says so.
   Pass `sources` for provenance.

```bash
athenaeum --version            # expect 0.27.0
athenaeum doctor               # read-only health check; names a fix per FAIL or WARN
athenaeum test-mcp             # smoke-test remember/recall, no API key needed
```

The per-merge Changed / Added / Fixed / Security entries are in
[docs/changelog/0.27.0-build-notes.md](https://github.com/Kromatic-Innovation/athenaeum/blob/v0.27.0/docs/changelog/0.27.0-build-notes.md).
They are reference material; this section is the release.

### Changed

- Release review documentation and packaging: README quick start now comes
  first and names the first-compile prerequisite; README gains "Project
  status"; the CHANGELOG preamble and CONTRIBUTING state the release cadence;
  the install guide gains "Supported dependency ranges" and "Support policy";
  ruff targets `py313` (athenaeum#2722, athenaeum#2727, athenaeum#2728).
- `athenaeum import-memory` prices a run per file (about 2,800 tokens a file,
  measured), names the API call count, and lists the files it will read before
  asking to proceed (athenaeum#2733, athenaeum#2737).
- `athenaeum init` and the install guide state what a compile costs, measured
  on 0.26.0 (athenaeum#2766).
- Decision answers apply immediately by default, new pages get 16-hex uids,
  `remember` ignores a supplied `source`, and the CI constraints file is
  renamed, as listed above (athenaeum#2531, athenaeum#2771, athenaeum#2764,
  athenaeum#2784).

### Added

- Decision-queue digest: `athenaeum decisions digest [--json]` and the
  `queue_digest` MCP tool return what needs a decision now, with per-type caps.
  Building a digest makes no model call (athenaeum#2529).
- Decision push, off by default: a librarian run can pipe the digest to a
  user-configured command set in the per-user `notify.yaml` (athenaeum#2533).
- Owner-page routing of first-person auto-memory notes, controlled by
  `owner.bridge_memory_types` (athenaeum#2690).

### Fixed

- A note saved with `remember` is returned by `recall` before the first
  compile, labelled `[uncompiled]` (athenaeum#2764).
- `athenaeum doctor` and `athenaeum init` check `claude auth status` instead of
  treating a present `claude` binary as a login; a failing `claude` call
  reports its real cause, and `athenaeum status` shows the last failed compile
  (athenaeum#2762, athenaeum#2763).
- `athenaeum doctor` `search_index` accepts an FTS5 index on an install without
  the `[vector]` extra, and `athenaeum serve` no longer warns about a missing
  vector index there (athenaeum#2765, athenaeum#2780).
- `athenaeum init` exits with one line, and removes what it created, when `git`
  is missing or a git command fails (athenaeum#2778, athenaeum#2730).
- `athenaeum import-memory` stops before reading when the provider cannot run,
  exits non-zero when every classify call fails, finishes re-runs that a held
  cluster used to repeat, and no longer prints false-alarm warnings on a
  healthy run (athenaeum#2735, athenaeum#2734, athenaeum#2736).
- Full-echo Tier-3 merge replies with trailing prose after `ADDS_NEW_CLAIM:`
  no longer drop the observation (athenaeum#2739).
- `athenaeum schedule install` clears a leftover systemd timer stamp, so a
  fresh install no longer fires a stale compile (athenaeum#2721).
- An email-shaped `recall` falls back to registry handles and page-body
  addresses (athenaeum#2714).
- The Claude Code witness hook classifies interactive prompts, slash commands
  and launch arguments correctly, fills `harness_version`, and no longer waits
  indefinitely for the ledger lock; intake attests slash-command arguments and
  marks detected pastes (athenaeum#2161, athenaeum#2744, athenaeum#2745,
  athenaeum#2759, athenaeum#2760, athenaeum#2769, athenaeum#2770).
- The remote guide names the one outbound request `serve --transport http`
  makes at startup and how to disable it (athenaeum#2782).
- The test suite isolates git config itself and leaves the working tree clean
  (athenaeum#2729).

### Security

- Under `--transport http`, the `remember` reply names the saved file relative
  to the corpus root instead of the server's absolute path (athenaeum#2781).
- Documented that on an authenticated server bearer-token validation is the
  only DNS-rebinding defence, and listed the remote-mode checks as in scope in
  `SECURITY.md`. No behaviour change (athenaeum#2726).

## [0.26.0] - 2026-11-16

**Summary.** 0.26.0 is a MINOR release on 0.25.0. It adds per-type librarian
guidance, so an operator can tell the librarian how to write and merge one page
type, and it fixes `athenaeum schedule remove` on systemd, which left a timer
stamp behind that made a later `schedule install` fire a stale run straight
away. Nothing changes for an install that adds no guidance file. The
remote-mode hardening planned with this release already shipped in 0.25.0.
There are no breaking changes.

**Upgrading from 0.25.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`. The Python floor (3.13+) is unchanged. No configuration
   change is needed.
2. If you removed a systemd schedule with 0.25.0 or earlier and will install it
   again, first delete the stamp that removal left behind,
   `~/.local/share/systemd/timers/stamp-athenaeum-run.timer` (under
   `$XDG_DATA_HOME` if you set it). The new `schedule remove` only cleans up a
   schedule that is still installed.
3. Optional: add `wiki/_schema/_type-guidance-<type>.md` or
   `wiki/_schema/_entity-template-<type>.md` for a page type you want written
   differently. The format is in `docs/reference/data-formats.md`.

```bash
athenaeum --version            # expect 0.26.0
athenaeum doctor               # read-only health check; names a fix per FAIL or WARN
athenaeum test-mcp             # smoke-test remember/recall, no API key needed
```

The per-merge Added / Fixed entries are in
[docs/changelog/0.26.0-build-notes.md](https://github.com/Kromatic-Innovation/athenaeum/blob/v0.26.0/docs/changelog/0.26.0-build-notes.md).
They are reference material; this section is the release.

### Added

- Per-type librarian guidance, opt-in: it does nothing until configured
  (athenaeum#2590). Two optional files in
  `wiki/_schema/` steer the Tier-3 create and merge prompts for one page type:
  `_entity-template-<type>.md` replaces `_entity-template.md` for creates of
  that type, and `_type-guidance-<type>.md` adds guidance to the create and
  merge prompts, on both the synchronous and Batch API transports. Only types
  declared in `types.md` with a plain lowercase key are read. The run summary
  gains a `type_guidance=` token.
- Experimental surface (not in `athenaeum.__all__`; flags, keys, formats and
  import paths may change in any minor release without a deprecation cycle):
  - The per-type guidance file names and format, and the `type_guidance=` run
    summary token.
  - Everything 0.25.0 listed as experimental stays experimental, remote serving
    included.
  - `athenaeum.__all__` is unchanged from 0.25.0.

### Fixed

- On the systemd backend, `athenaeum schedule remove` now also clears the
  `athenaeum-run.timer` stamp: it runs `systemctl --user clean --what=state`
  (systemd 247 or later) and then deletes the stamp file if it is still there
  (athenaeum#2707). A later `athenaeum schedule install` no longer runs a
  "missed" compile at once. An install that changes no configuration will
  notice this.

### Security

- No security-relevant changes. The new guidance files are operator-authored
  prompt input: they are size-capped and defanged like the other
  `wiki/_schema/` fragments, and a fixed precedence clause stops guidance from
  overriding the librarian's rules or authorising paraphrase (athenaeum#2590).

## [0.25.0] - 2026-11-16

**Summary.** 0.25.0 is a MINOR release on 0.24.0. It enforces the relevance
policy: `always` and `never` capture rules in `wiki/_schema/relevance-policy.md`,
which 0.24.0 could only read, now decide what every intake path compiles. It
adds an owner page, so first-person facts and preferences have a page to live
on, and per-type stores, so one type's pages can live in their own git
repository or be read from a shared one. It also hardens remote mode. An
install with no policy file, no owner and no `storage:` config compiles exactly
as before. Read "Upgrading from 0.24.0" if you run `athenaeum serve --transport http`.

**Upgrading from 0.24.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`. The Python floor (3.13+) is unchanged.
2. If you run `athenaeum serve --transport http --profile remote` without an
   audience, set `serve.audience` (a role, or `owner` deliberately) before
   restarting. See `docs/guides/upgrading.md`.
3. If your remote server's issuer mints access tokens without `exp`, change the
   issuer first: those tokens are now refused.
4. If you reach an unauthenticated HTTP server by a name other than
   `localhost`, `127.0.0.1` or `::1`, switch to one of those.
5. Optional: `athenaeum owner set --name "Your Name"` to give first-person facts
   a page, and a `wiki/_schema/relevance-policy.md` to declare what is always
   or never captured (format in `docs/reference/data-formats.md`).

```bash
athenaeum --version            # expect 0.25.0
athenaeum doctor               # read-only health check; names a fix per FAIL or WARN
athenaeum test-mcp             # smoke-test remember/recall, no API key needed
athenaeum relevance-policy     # show the active capture rules, if any
```

The per-merge Added / Changed / Fixed entries are in
[docs/changelog/0.25.0-build-notes.md](https://github.com/Kromatic-Innovation/athenaeum/blob/v0.25.0/docs/changelog/0.25.0-build-notes.md).
They are reference material; this section is the release.

### Changed

- Breaking (remote mode only; stdio serving is unchanged):
  - `athenaeum serve --transport http --profile remote` refuses to start when no
    audience is configured (athenaeum#2604). Pin a role with `--audience <role>`,
    `serve.audience` or `ATHENAEUM_AUDIENCE`, or set `owner` deliberately.
  - Remote mode refuses an access token with no `exp`, a future `nbf` or `iat`
    (beyond `serve.auth.clock_leeway`, default 60 seconds), or, when the new
    `serve.auth.max_token_lifetime` is set, a lifetime over that cap
    (athenaeum#2599). An issuer that mints tokens without `exp` no longer works.
  - An unauthenticated HTTP server answers a request whose `Host` is not
    `localhost`, `127.0.0.1` or `::1` with `421`, and a foreign `Origin` with
    `403` (athenaeum#2605). Reach it through one of those names.
- Behaviour changes (an install that changes no configuration will notice these):
  - `athenaeum ingest-answers` now applies an answered `classification_failed`
    question: it writes the answer as a new raw note under `raw/question-answers/`
    for the next compile, and archives a question with nothing left to apply as
    `unrecoverable` (athenaeum#2705). Answers held under 0.24.0 are applied on the
    first run.
  - `athenaeum run` prints a `WARNING:` line for each removed config key still
    set, and `athenaeum doctor` reports them at a new `WARN` level that does not
    change its exit code (athenaeum#2686).
  - `athenaeum --help` groups its subcommands; every invocation parses as before
    (athenaeum#2686).
  - Protected resource metadata advertises `serve.auth.issuer` byte for byte,
    with no added trailing slash (athenaeum#2600).

### Added

All of these are opt-in: each does nothing until configured.

- Relevance policy enforcement (athenaeum#2644 to athenaeum#2650). A `never`
  rule drops a covered fact before any model tier runs, on the synchronous,
  batch and auto-memory paths alike, and records it in the drop ledger. Facts
  with no declared category are classified, escalated to the reasoning tier when
  the classifier is unsure, and dropped if still unsure. A covered raw note is
  kept out of the recall index. `always` rules reach the classify prompt as a
  hint. `remember(explicit_request=true)` overrides a `never` rule, with an
  audit record. The new `set_capture_rule` MCP tool records a rule from
  conversation (a proposal, not an edit, over HTTP), and
  `athenaeum relevance-policy report` lists existing pages a `never` rule covers.
- Owner page (athenaeum#2652 to athenaeum#2655). `athenaeum owner set --name NAME`
  (or `athenaeum init --owner-name NAME`) creates the owner's person page and
  records `owner.uid`. With an owner set, first-person facts and preferences
  ("I prefer...", "my team...") are filed on that page, and batch runs get
  person hints too.
- Per-type stores (athenaeum#2617 to athenaeum#2622). Compile writes a page to
  the surface its type maps to in `storage.mapping`; `read_entity`, recall and
  structured upsert find a page on any indexed surface. `storage.adapters`
  entries gain `visibility` (no merges across stores, no link from a shared page
  to a more private one, checked by `athenaeum store-link-lint`) and `read_only`
  (a shared git repository that is pulled and indexed but never written).
  `athenaeum storage move-type <type> --to <surface>` moves a type's existing
  pages, dry run by default, with `--undo`. Guide:
  `docs/guides/shared-store-reader.md`.
- Never-merge rulings survive page splits (athenaeum#2651).
- Experimental surface (not in `athenaeum.__all__`; flags, keys, formats and
  import paths may change in any minor release without a deprecation cycle):
  - Everything listed above in this section: the relevance policy file format,
    `set_capture_rule`, `explicit_request`, `athenaeum relevance-policy`,
    `athenaeum owner`, the `storage.adapters` keys `visibility` and `read_only`,
    `athenaeum storage move-type` and `athenaeum store-link-lint`.
  - Remote serving stays experimental, including the new `serve.auth.jwks_uri`,
    `serve.auth.jwks_refetch_interval`, `serve.auth.allowed_clients`,
    `serve.auth.max_token_lifetime` and `serve.auth.clock_leeway` keys.
  - `athenaeum.__all__` is unchanged from 0.24.0.

### Security

All in experimental remote mode.

- Token checks: `exp` required, `nbf` and `iat` enforced, optional lifetime cap
  (athenaeum#2599). Refusals are logged with the `sub` and a reason, never the
  token.
- A remote server can no longer serve the whole corpus by omission
  (athenaeum#2604).
- DNS-rebinding protection for unauthenticated HTTP servers (athenaeum#2605).
- `serve.auth.allowed_clients` pins which client apps may use a server and can
  make any of them read-only (athenaeum#2602).
- Signing keys are found from `serve.auth.jwks_uri` or issuer discovery, and an
  unknown `kid` refetches the key set at most once per
  `serve.auth.jwks_refetch_interval` seconds (athenaeum#2601).
- A `remember` that overrides a `never` rule is refused unless its audit record
  is written first (athenaeum#2646); a remote client cannot edit the relevance
  policy directly (athenaeum#2649).

<!-- There is no [0.27.1] link: 0.27.1 was never published (no tag, no release), so [0.27.2] compares against v0.27.0. -->
[Unreleased]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.40.1...HEAD
[0.40.1]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.40.0...v0.40.1
[0.40.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.39.1...v0.40.0
[0.39.1]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.39.0...v0.39.1
[0.39.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.38.0...v0.39.0
[0.38.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.37.0...v0.38.0
[0.37.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.36.0...v0.37.0
[0.36.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.35.0...v0.36.0
[0.35.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.34.0...v0.35.0
[0.34.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.33.0...v0.34.0
[0.33.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.32.0...v0.33.0
[0.32.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.31.0...v0.32.0
[0.31.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.30.0...v0.31.0
[0.30.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.29.0...v0.30.0
[0.29.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.27.2...v0.28.0
[0.27.2]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.27.0...v0.27.2
[0.27.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/Kromatic-Innovation/athenaeum/compare/v0.24.0...v0.25.0
