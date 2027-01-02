# Entity and sensitivity routing

**Reference page.** The fuller design records are
[sensitivity-value routing](../design/sensitivity-value-routing.md) and
[sensitivity class vocabulary](../design/sensitivity-class-vocabulary.md); this page is
the operational summary.

## What it does

Two independent routing decisions happen before an observation lands in the wiki.

**Entity routing** decides whether a Tier-2 classification becomes a new page or
folds into one that already exists. `tier1_programmatic_match` (`tiers.py`) matches
raw text against the wiki's name/alias index; a match that clears the junk-name
filter (`resolve_junk_match_names`), the mention-density gate, and the optional
type gate becomes a candidate for a Tier-3 merge instead of a create. On the create
path, `validate_create_name` and `gate_create_name_classifications` run a fixed
sequence of checks against every `is_new=True` classification — junk-shaped names
are rejected, ambiguous or low-specificity names are escalated to a human, and a
name that collides with an existing indexed page is either folded into that page
(when its type is known) or escalated (when it is not). A classification whose name
is a bare email address is resolved to its owning entity or declined outright,
never minted as an address-named page.

**A one-word person name inside a longer name is not a mention.**
A `person` page titled or aliased with one word is not matched or hinted (and, with no full
name, is not given long-note passages) where the word is part of another indexed person's
name, stands beside a word that reads as a name, or sits in an address or path naming someone
else. Common words are mostly English. Each skip is logged. A note with a skipped mention past
the classifier's read limit and none counted is also counted, as a rough signal.
Where the note also names such other people, the merge into the page, and the classifier for a
hinted page, are each told their names, quoted, and to leave their facts out. This applies to
any person page with a one-word name or alias.

**Sensitivity routing** decides whether a matched sensitive value is written into
the wiki at all. `screen_raw_for_read` (`storage/value_routing.py`) runs at the top
of `compile_file.process_one`, before Tier 0's passthrough write and before Tier 1/2/3
ever read `raw.content` — so a routed value never reaches an LLM prompt and never
lands in a compiled page. It scans the raw file's body against
`athenaeum.sensitivity.classify`, and every match whose class resolves to the
`route` action is written as its own record to the secret vault (the `excluded`
storage surface) and replaced in the body with a resolvable pointer:

```
[sensitive:<class>:<record_id> — value withheld; resolve via
store.vault.resolve()]
```

`store.vault.resolve` on the storage facade is the read half and the only place a
pointer becomes a value again: for each pointer it looks up the vault record and
returns the original value only if the caller's audience clears the matched class's
`read_policy` and the caller holds the vault. Only the two delivery edges call it: an
entity read that asks for sensitive values, and the command-line query. Recall never
reveals a value; it only asks whether the caller may read a record. The pipeline never
calls it, so compile, merge and index builds see pointers only. Each revealed value is
marked, and a write refuses text that carries the mark, so revealed text is never
stored back.

## What it reads

- The wiki's name/alias index (`EntityIndex`) — for Tier-1 mention matching and the
  create-path uniqueness check.
- The wiki root's `_retired_names.yaml` sidecar — names that a log-demote already
  retired are refused re-creation rather than silently re-minted.
- `sensitivity.routing.enabled` and `sensitivity.routing.classes.<name>.action`
  (`resolve_sensitivity_routing`) — the global on/off switch and the per-class
  `route`/`off` override. Both are resolved fresh per raw file.
- `sensitivity.classes.*` (`athenaeum.sensitivity.available_classes`) — the class
  vocabulary and each class's `read_policy.access`/`audience`, consumed unmodified;
  routing adds no new classification logic of its own.
- `storage.routes` (a `sensitivity_class` rule) or `storage.mapping` — to resolve a
  routed class's vault root. A class with routing on and no rule is refused at
  load, naming the rule to write; `to: []` discards the value (a fixed marker
  replaces it, no record is written). This governs what the compile run writes;
  a value already in a raw file is handled by the write-time screen and the
  screening phase.
- `librarian.junk_match_stopwords` / `junk_match_allowlist`, `librarian.type_gate_allowed_types`
  / `type_gate_excluded_keys`, and `librarian.create_name_escalate_max_chars` — the
  entity-routing tuning knobs.
- `librarian.classify_note_chars` — how much of a note the classifier reads, 4,000 to
  20,000 characters. Above the default of 4,000, what a longer note holds past the limit goes
  into the note's question, unless no page gets anything from the note. For a note whose
  `access` is stricter than `internal` the question says only how much was not read.
- `librarian.generic_heading_names` / `generic_heading_allowlist` and
  `librarian.plural_role_words` / `plural_role_allowlist` — the generic-heading and
  plural-role create gates.

## What it writes

- A vault record per routed sensitive value, under `<excluded-root>/sensitivity/<class>/<record_id>.md`,
  keyed by a `uuid5` derived from `(raw_ref, class, span)` — never from the matched
  value itself, so a value that appears in two different raw files or twice in one
  file mints two separate vault records with no way to recognize they are the same
  secret.
- The redacted raw body, spliced back onto the file's untouched frontmatter
  preamble, in memory for the rest of the sweep — `raw/` itself is never rewritten.
- On the entity side, an `EscalationItem` for every declined or escalated
  classification (ambiguous address, escalated short name, unknown-type collision,
  demoted-name re-mint attempt) so the underlying observation is not silently lost
  when its page is not.

## One destination per rule

A `storage.routes` rule names exactly one location in `to`, written `to: vault` or
`to: [vault]`; `to: []` discards. One piece of information has one place, so the
same value is never copied to several stores; backups are the storage medium's job.

- **A `to` that lists two or more locations is refused at load.** The error names the
  rule (`storage.routes[2]`) and prints the fix: keep one, `to: [<first>]`. Reads
  already used the first, so keeping it changes no read.
- **Multi-destination routes were removed in 0.36.0.** Nothing relied on them. Every
  write now goes to the one destination.
- **`athenaeum doctor` still reads an old multi-destination config for one release**
  (`multi_target_divergence`): it fails, names the rule, and counts the records left on
  the other destinations, without their file names; the fix gives the command that lists
  them (`diff -rqs <kept> <other>`, which also names identical copies). A record, or a
  value of a named field, that the kept destination lacks is counted as
  `only on '<location>'`: copy it into the kept destination before deleting the
  leftover. Records that could not be read are counted too.
- **`athenaeum status`** shows the destination of each rule and warns when it is inside
  a git repository, where an erasure does not reach history.

## Whole pages in a vault

A `storage.routes` rule with a `page_type`, no `fields`, and a vault as its
`to` destination sends every new page of that type to the vault, not to `wiki/`, whatever
starts the page: compile (entity creation, batch apply, page recompile and structured notes)
and `athenaeum owner set` write it there. A correction or a merge answer that would have to
start such a page is refused.
Some records are sensitive as a whole, not field by field.

```yaml
storage:
  routes:
    - page_type: reference
      to: [vault]
```

- **Pages in a vault are not searchable.** They are outside the keyword and
  vector indexes, outside merge discovery and outside name lookup in the main
  store. Searching inside a vault is not supported.
- **Read one by uid.** `read_entity` finds the page by its uid in the vault. With
  the read flag set (`include_sensitive`) it returns the page; without it the
  answer says a page exists and is withheld (`withheld: true`) and carries no field
  value, no body and no file name. A caller over HTTP who may not read the vault gets the
  answer for a uid that no page has, with the flag and without it.
- **An update finds its page inside the vault only.** A name that matches a page
  in the main store is not a match, and a vault page's name never matches in the
  main store. A page whose name the vault already holds is not written a second
  time; the raw note is kept. A structured note is matched by its `uid`: when a page of the
  vault has it, the note is kept in `raw/`, whatever type the note gives.
- **When the vault cannot take a page, the note stays in `raw/`** and the log says why: the
  vault is read-only, for example, or the note has a `uid` and no name. No page is started in
  `wiki/` instead. A note that waits for the vault is tried again by itself; one that is itself
  at fault is tried three times and then left until you change it. `athenaeum doctor` counts
  both.
- **A private folder that cannot be written holds only what needs it.** When the store's key
  has not been made yet and athenaeum may not write where it belongs, the log names the folder.
  The notes that need the key stay in `raw/`, the others are compiled, and the run ends with an
  error. Give the user that runs athenaeum the right to write in the folder. A batch run then
  compiles the notes; a live run may first pause, and `athenaeum status` says until when.
- **A vault on a disk that is not connected is not made anew.** athenaeum remembers, in its cache
  on this computer, that a location named in the settings held something. While its folder is then
  missing, or empty as an unmounted disk leaves it, nothing is written there, by no command: no page,
  contact record, withheld value or key. The notes that need it stay in `raw/`, the others are
  compiled, and the log and `athenaeum doctor` (`private_locations`) name the location. Without that
  memory, as after the cache was cleared, the git history of the folder, recorded decisions, undo
  copies, folded contact records or a pointer on a page tell the same. A location that never held
  anything is made with its first file.
  On a second computer, where git or your sync tool leaves the private folder out, the pages have
  such pointers and this computer does not have the private folder. Nothing is written there then
  either, because a second key would be worse than a note that waits. Copy the folder here, compile on the computer that has it, or start with an empty one
  (`forget-location`, below).
- **A note about a page on the missing disk waits**, whatever type it gives. Each run notes which
  pages a rule in `storage.routes` or a privacy rule keeps in a location, in the cache of this
  computer and as hashes of their `uid`s. Without that list, as after the cache was cleared or on
  another computer, each note with a `uid` that no page here has waits while the location is known to
  have held something. A note without a `uid` is placed by the type the model reads in it, as when the
  disk is there.
- **After you emptied or moved a location on purpose** run
  `athenaeum storage forget-location <name>`, which says what it found, and again with `--apply`. It
  removes no file; the location counts as new, and a new key is made if the store's key was in it. It
  is not needed when you deleted the files and left the folder.
- **When you choose another location or folder in the settings, move the files yourself.** As long as
  the store's key, or the files of the location, are still in the old folder, nothing is written to
  the new one and no second key is made. The log and `athenaeum doctor` say where the files are and
  give the command that moves them.
- **The type a note gives counts, for all of the note.** The model reads a note without a
  `uid` and chooses the type of each page. When the note's frontmatter has a `type:` that is
  kept in the vault, only a new page of that type is made of the note, and it goes to the vault.
  When the note is also about something else, the whole note is kept on a card in the vault, as
  [a stricter note](../guides/privacy-rules.md#keep-a-stricter-note-off-a-looser-page) is, with
  or without a rule for labels. A page in `wiki/` that it is about gets one line that points to
  the card, and nothing of the text. A page of another type that would have been new is not
  made: you are asked once, and the question points to the card, which names the page. Write a
  note of its own if that part may be public. When no page of the type comes of the note, or it
  could not be made, the note stays in `raw/`, is tried three times and is then
  counted by `athenaeum doctor`. So does a note that is also about something else when the
  location is not marked `sensitive: true`, because it takes no cards. A note with no `type:`
  goes where the model's type says, page by page.
- **How the type may be written.** Letter case does not matter, in a note or in a rule, nor do
  full-width letters and invisible characters. A list, or a text with commas, other marks or the
  word "and" or "or" between the types, counts when one of its values is such a type; so do `entity_type`, `metadata.type`, a `type` in any
  record of a note in JSON, and the start of an auto-memory file's name. When the frontmatter or
  a record cannot be read, the note is kept, except when its block has one `type:` line in all, at
  the start of a line and with one plain word, and nothing else in it could give another type: then
  that word counts. A letter of
  another alphabet that looks the same is another letter: such a type is not recognised. Two
  rules for one type in two spellings are refused when they name different places.
- **A kept note is only in `raw/`.** Nothing is written from it, or from a page for a private
  location that could not be made, and athenaeum does not commit the note while it is there. While
  `wiki/` holds a page of such a type, or one whose frontmatter and type cannot be read, every new
  note waits to be committed until it is compiled, because it may be about that page. Compiled notes
  then leave `raw/` without having been in git, and only the undo folder of the cache has a copy
  for a time. `athenaeum doctor` names these pages, and says which need their frontmatter
  corrected. To find such a page a run looks at every page once, and after that only at those that
  changed: the cache keeps the names of the others, with their times, size and inode. On a disk that
  keeps no change time of its own, as with ExFAT or FAT, every run looks at all of them. It knows
  such a disk by every page there having its modified time as its change time. The list of notes
  that failed (`wiki/_stuck_files.json`) does
  not name such a note; that is kept in the cache of this machine. A note over a size, call or time
  limit is not moved to `wiki/_quarantine/` when it has such a type or none: it stays in
  `raw/` and is tried again after a week.
- **Contact details stay in the page.** A page kept whole in a vault keeps the email addresses
  and phone numbers in its text, and the model is not asked about them.
- **Auto-memory files** with such a type are compiled into no page. They stay in `raw/`, and
  `athenaeum doctor` counts them.
- **Every other auto-memory file is screened before it is compiled**, also one that gives no
  page type, such as one with only `metadata: type: feedback`.
- **`recall` shows nobody a raw file that says it is of such a type.** One that says so in another
  way, such as the kind in a memory file's name, `recall` and `enumerate_entities` show only to a
  caller who may read the location its page belongs in. One whose frontmatter cannot be
  read, and tells nothing, is shown only to those who may read every such location.
- **Pages made of auto-memory notes are not kept in a vault.** With a rule for
  `page_type: auto-memory` no new one is written, and the notes stay in `raw/`.
- **A rule places new pages only.** A page of the type that is in `wiki/` stays there, and
  compile adds nothing to it: a note about it waits in `raw/`, and is tried again by itself
  once the page has moved or the setting has changed (after an hour at first, later after up to
  20 hours). Once the page is in the vault compile cannot add to it, so a note about it stays in
  `raw/`, and `athenaeum doctor` says what to do with it. To move such pages, add a
  [privacy rule](../guides/privacy-rules.md#keep-whole-pages-in-a-private-store) with
  `select: {page_type: ...}` and the same location: `athenaeum storage move-private` lists
  them, and moves them with `--apply`. `athenaeum doctor` counts them, from the figures
  `athenaeum run` and `athenaeum status --scan` keep (row `pages_kept_elsewhere`): by type, or
  by the label a privacy rule selects. A type written in another way, such as `[person]`, is
  counted as "perhaps": correct the `type:` line, and `move-private` names the pages. It does
  not see files whose name starts with `_`, or ends in something else than `.md`. After a change of these settings, or a move, run
  `athenaeum status --scan` for new figures. After a run the figures take at most 15 minutes:
  `athenaeum status` names those that were not reached, and the next run begins with them. Commits made
  before the move still hold them, and the next push sends them, also if nothing was pushed
  before. When the vault already has a page with the same `uid`,
  both files are kept there, and `read_entity` returns the one that was moved: join them by
  hand.
- **Look once for what is outside the vault**, after you add such a rule and after an upgrade.
  Nothing is moved by itself. `athenaeum doctor` counts the first four of these places; the
  others are for you to look through:
  - pages of the type in `wiki/` (row `pages_kept_elsewhere`);
  - notes that went over a limit, in `wiki/_quarantine/`, and their entries in
    `wiki/_quarantine.jsonl`;
  - memory pages made of such a file, `wiki/auto-*.md`;
  - such notes under `raw/` in the last commit (row `raw_values_in_history`);
  - text such a note added to pages of other types, for example that of a company it names;
  - facts and notes that were left out, in `wiki/_drops.jsonl` (`athenaeum doctor` counts them,
    too: row `drop_ledger_private_notes`);
  - questions and merges, open or answered, in `wiki/_pending_questions.md`,
    `wiki/_pending_merges.md` and their archives;
  - names of notes, in `wiki/_stuck_files.json`, `wiki/_quarantine_candidates.json` and
    `wiki/_index.md`;
  - all of these in earlier commits, and in every copy they were pushed to.
- **A link from the main store to a vault page is refused.** The write is parked
  and logged by uid, as any other refused link. A page inside a vault may link
  anywhere.
- **The run summary counts pages written per vault** (`vault-pages`), and
  logs neither a title nor any body text for them.
- **Other routes.** A page type sent to another location in the index, by a rule or by
  `storage.mapping`, stays indexed and searchable; structured notes and corrections start its
  pages there too. A merge answer, a duplicate merge and `athenaeum owner set` still write to
  `wiki/`. A location that is outside the index but not a vault takes no page: compile refuses
  it with `SurfaceNotIndexedError`, and a structured note stays in `raw/`.

## What it refuses

Sensitivity routing fails closed — `storage/value_routing.py` raises
`SensitivityRoutingError` rather than ever returning a partially redacted or
silently unredacted string:

| Condition | Behavior |
|---|---|
| `sensitivity.routing.enabled` unset or `false` | Text returned completely unchanged — dark by default, no behavior change for an unopted-in deployment. |
| A class's resolved action is `"off"` | That class's matches are never routed even while the global switch is on. |
| Two matches share or overlap a character span | Deterministic precedence: sorted by `(span start, class name)`, first-sorted match wins, a later overlapping match is dropped — never left un-redacted. |
| A match has no character span (a hypothetical frontmatter-field match) | `SensitivityRoutingError` — field-based routing is not implemented, and this stage refuses to guess a substitution point. |
| `storage.mapping` routes a class to an adapter that participates in the corpus | `SensitivityRoutingError` — routing a value onto an in-corpus surface is the exact leak this mechanism exists to prevent. |
| Any exception while writing a vault record (disk full, permission error, …) | `SensitivityRoutingError` — the file is left untouched, retried on the next sweep, same as any other Tier-processing failure. |
| A malformed `sensitivity.*` config | `SensitivityRoutingError`, not the lower-level config-error type — every failure in this stage is one exception family. |

`store.vault.read` (the read path) answers every failure mode below with `None`,
and `resolve` leaves the pointer in place, indistinguishably from every other one,
so a caller can never probe the vault by distinguishing "wrong class" from "doesn't
exist" from "not authorized". The one exception fails closed rather than open: when
the authorizer's `access_audit` row for a sensitive vault cannot be written, the read
raises and no value is returned, because a read that cannot be audited is not made.

| Condition | Result |
|---|---|
| Malformed `record_id` (not exactly 32 lowercase hex chars) or `sensitivity_class` (outside the identifier charset) | `None`. |
| Class not found in `available_classes` | `None`. |
| The class's `read_policy.access` is not `open` and the store does not skip the class check (the served store skips it; its own access decision is the gate) | `None` — checked before any record file is even read. |
| The caller holds no grant on the vault, or is a pipeline caller | `None` — the authorizer's one decision, audited in `access_audit`. |
| A record path outside the vault location | Cannot occur: the key is built from the validated class and id, a storage `Key` refuses an empty, `.` or `..` segment, and the files backend resolves the path beneath the location's root one `O_NOFOLLOW` component at a time and refuses a key that reaches outside it. This replaces the old resolver's `Path.is_relative_to` containment check. |
| Record file missing, unreadable, or its stored `sensitivity_class` doesn't match the class the pointer named | `None`. |

Entity routing refuses on a separate set of name-quality and collision gates:

| Condition | Outcome |
|---|---|
| Name is bare issue-reference shaped (`#NNN`, digits only) | Rejected outright — logged, never escalated; unambiguous junk. |
| Name is a single, all-lowercase, whitespace-free token at or under `create_name_escalate_max_chars` (default 7) | Escalated to `_pending_questions.md` rather than minted or dropped silently. |
| Name resolves to a page a prior log-demote retired (`_retired_names.yaml`) | Escalated — the page's content is preserved off-wiki, but nothing is re-minted under the retired name. |
| Name collides with an existing indexed page (by name or alias) whose type is known | Disambiguated — the classification is rewritten to update the existing page instead of minting a duplicate. |
| Name collides with an existing indexed page whose type is unknown | Escalated — folding into an untyped page is not treated as a safe disambiguation. |
| Classification names a bare email address matching two or more tokens | Declined as `"ambiguous-subject"` — no single address to resolve. |
| Classification's bare-email subject does not resolve to an existing entity | Declined with the underlying `resolve_handle_query` reason (`no-match`, `record-without-uid`, `ambiguous`, `orphan-uid`) — never used to mint an address-named page. |
| Name is filename/path-shaped with a known code/config extension | Never becomes an entity at all — the code-artifact gate applies before either routing check runs. |

There is a third sense of "routing" in this codebase — `athenaeum explain-routing`
and `docs/design/routing.md` — that resolves LLM **provider/model/batch** per
prompt knob. It shares the word but not the mechanism with anything on this page;
see that design doc for it.

## See also

- Guides — [Daily operation](../guides/daily-operation.md) · [Answering decisions](../guides/decisions.md)
- Modules — [corrections](corrections.md) · [retention](retention.md) · [MCP surface](mcp.md)
- Design — [sensitivity-value routing](../design/sensitivity-value-routing.md) · [sensitivity class vocabulary](../design/sensitivity-class-vocabulary.md) · [security posture](../design/security-posture.md)
- Reference — [configuration](../reference/configuration.md)
