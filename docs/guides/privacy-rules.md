**Reference:** [sensitivity](../modules/sensitivity.md)

# Privacy rules

A privacy rule says what one kind of private information is and the one place it
goes. When the librarian compiles a page, it looks at each value a rule's detectors
flag and decides whether the rule describes it. `to.in` is not about matches: it
applies to the named frontmatter field of new notes.

## Write a rule

Put rules in `athenaeum.yaml`:

```yaml
privacy:
  rules:
    - name: health
      description: |
        A person's health condition, treatment or medication. A company that
        sells health products is not this kind.
      to: {field: health_notes, in: private-vault}

    - name: client-secrets
      description: Terms a client asked us to keep confidential.
      to: {page_type: client-confidential}

storage:
  adapters:
    private-vault:
      backing_store: markdown
      surface_root: private-vault
      sensitive: true
      corpus_policy: {embedded: false, recallable: false, merge_eligible: false}
  routes:
    - {page_type: client-confidential, to: private-vault}
```

Or write one rule per file, as `privacy-rules/<any-name>.yaml` (or `.yml`) under the
knowledge directory. The file holds the rule itself (`name`, `description`, `to`,
...). A file that cannot be read, or does not hold a rule, stops athenaeum from
loading. So does any other file in that folder or in a folder inside it, such as a
`.bak`, `.orig` or `.txt` copy. Only these are ignored:

- hidden files and folders (the name starts with `.`)
- names ending in `~`, and names wrapped in `#`
- names made of digits only, such as the `4913` Vim writes
- the Finder's `Icon` file
- files named `README*`, unless they end in `.yaml` or `.yml`

| Key | Meaning |
|---|---|
| `name` | Lower-case letters, digits and hyphens, at most 64, starting with a letter. Keep it: a later release records it next to the values it files. |
| `description` | Required. What is, and is not, this kind of information. |
| `detectors` | Optional names of recognisers: `email`, `phone`, `street-address`, or one your code registers. A detector only flags. |
| `to` | Exactly one of `field` or `page_type`. A field that belongs on the page, such as `uid`, `type` or `name`, is refused. |
| `to.in` | For a field: the location that keeps it. It must be `sensitive: true` and outside the corpus. |

## What happens to a flagged value

A detector only flags. A company's general address on the company's page and a
person's home address look the same to a pattern, so the librarian reads the rule's
description and the page, and decides:

- **match**: the value is what the rule describes. It moves to the rule's private
  place, and a pointer stands where it stood:
  `[sensitive:contact-details:<id> — value withheld; read this page with
  include_sensitive=true to resolve]`. `read_entity` with `include_sensitive=true`
  shows the value to a caller who may read that place.
- **clear**: the page shows that the value is not what the rule describes. It stays on
  the page.
- **unsure**: everything else, such as a failed model call, a spend limit that was
  reached or an answer that cannot be read. The value does not stay on the page. An
  email address or phone number is set aside as before; any other value gets a pointer.
  It is asked about again when it turns up again.

When two flagged values share text, for example a line about pay that ends inside an
address, and one of them leaves the page, the other leaves with it, also when it was
clear. Only what a detector flags is decided about. When a value leaves the page, the
same text leaves the other places on the page where it stands, whether a detector
flagged it there or not. It stays where it is only a part of a longer word or number:
taking out `flu` does not harm `fluent`, nor `12 Harbour Road` the text `212 Harbour
Roadway`. It also stays inside a longer value of the same kind that was cleared: when
`12 Harbour Road` is private and `12 Harbour Road, Springfield, IL 62704` is not, the
longer address keeps its text. Another flagged value written against it does not count
as such a part. An email address or phone number leaves every place, inside a word too.
Chinese, Japanese, Thai, Korean and similar text does not show where a word ends, so
next to such a character the value leaves as well. Text that no detector flags anywhere
on the page stays, unless it lies inside something that leaves.

A known cost: a street-address pattern also matches ordinary text. "The 1989 Tiananmen
Square protests" loses "1989 Tiananmen Square" to a pointer while nobody can decide about
it, for example in a run without a model. Nothing is lost: the pointer's record holds the
exact text, and `include_sensitive=true` shows it. This version does not put such text
back on the page by itself.

A matched email address or phone number is filed on the person's contact record when a
setting keeps that field off the page and it is clear whose it is. In every other case
it is kept in a record of its own. The place is that of the value's own field: the
`emails` of `contact_details` for an address, `phones` for a number, and the rule's
field or page type for any other rule. A street address flagged by `contact-details` has
no field of its own. It goes where the store keeps its contact details, the location
`storage.mapping.pii` names. For another rule with `to: {field: contact_details}` it
goes where that rule's fields are. A value that none of these gives a private place goes
to the built-in `excluded` location.

When no setting names a place for a rule, the values it withholds are in `excluded` only for
want of a place, and they stay on this machine: no commit athenaeum makes includes them, and
`excluded/.gitignore` lists them for commits you make by hand. A route for one page type,
such as the `emails` of `person`, names no place for the rule, because a withheld value has
one record for all pages. The pointers are committed, so on another machine they do not
resolve. Back the folder up, or name a private location for the values. A location you name,
`excluded` included, is committed like any other folder of the store, from the next run on.
Your own files in these folders are committed as before. `athenaeum doctor` counts the values
that stay here in its `attribution_files` row.

A pointer keeps working when the contact record is renamed or the value moves to another
contact field, such as `former_emails`. When you take a value off a contact record, older
pointers to it stop resolving and stay that way. If a note brings the value in again, it is
kept in a record of its own and gets a new pointer; it is not put back on the contact record.

Text around a pointer can be withheld later, for example a whole line about pay that names
a person's address. The new pointer's record then holds the line with the older pointer in
it, and `include_sensitive=true` shows both values. When you remove or rename a rule, its
pointers stay on the pages, and only the owner of the install can still resolve them.

A pointer inside a withheld value is followed as well, at most 100 of them for one page;
the rest stay pointers.

A record that is not text is passed over with a warning that names its file, and is left
as it is. A contact record that is not text is passed over in the same way when a run files
values. If a new contact record is then made, a warning says that one of the unread files
may be for the same person. Do-not-email and bounce marks in such a file are not applied, so
a read that could say whether somebody may be contacted stops with an error until the
file is repaired.

An email address or number whose owner is not clear is also set aside as a suspect, as
before, so for now it is stored in two private places.

Each clear is one row in `wiki/_privacy_clears.jsonl`: the page, the rule and a keyed
hash of the value, never the value. It holds for that page only, and it goes along when
the page is merged into another or split into sub-pages. The question comes back when you
change the rule's description or detectors. A value listed in `wiki/_pii-allowlist.yml`
is cleared on every page for as long as the entry is there, also when the librarian
decided otherwise before. A pointer that is already on a page stays; the value is kept
when a note brings it in again. If the file is damaged, no
clear in it counts until it is repaired, so values are held back, not published.

The librarian makes one model call for a compiled text that has flagged values without a
decision, and none for any other. That is one call for a page. When a merge raises a
question for you instead, the question text goes through the same step, and so does the
page text the model returned with it, with at most one call each. A sentence that was
clear and lost a private value inside it is asked about once more. One call covers at
most 40 values, about 8,000 characters of values and about 12,000 characters of the
page: its start and the text around each value. A value that does not fit is unsure this
time. Each call counts against the run's spend limits. Set `models.privacy` to choose
its model. Without it the call uses the built-in small model,
`claude-haiku-4-5-20251001`; `models.classify` does not change it.

This applies to pages the librarian compiles from notes, to notes that are taken in as
they are, and to auto-memory pages. A page written in any other way is not decided about,
but it is checked, as the next section says.

## A page that is held

Just before a page others may read is written, athenaeum checks the text under its
frontmatter once more. If a rule flags a value there and nobody has decided that it may
stay, the page is not written at all. Nothing is taken out or changed: the page keeps what
it had, and what it was to be written from stays where it is.

- A note stays in `raw/`. If athenaeum keeps a note out of git until it is processed
  (`librarian.hold_unscreened_raw`), a held one stays out. The run that held it exits `1` when
  the note was taken in as it is, and `0` when the librarian had written the page from it.
  Later runs leave it alone, ask no model about it and exit `0`, until something changes that
  decides about it: the note, the allowlist, a "not PII" verdict, a recorded decision about its page, a privacy rule or
  another setting, or the version of athenaeum. The next run after that tries it again.
- An auto-memory page works the same way, on the nightly runs.
- When the model could not be asked, or its reply could not be read, that is no answer: the
  note is tried again without a change. After three replies in a row that could not be read
  it waits for one.
- When a detector failed, or a recorded decision or the key could not be read, the note is
  tried again without a change too, for as long as that lasts. The time between two tries
  grows to 20 hours, so a nightly run finds it due; an auto-memory page is tried on each
  nightly run. `athenaeum privacy holds` then also names the note itself, but an auto-memory
  page not when its name may have a flagged value in it.
- When the librarian decided and the decision could not be written down, it is asked twice
  more, and after that once every 20 hours or more. The log and `athenaeum privacy holds`
  (`decision-not-recorded`) say so.
- When another page of the same note was written, that page gets the note again on each
  try. So a try that failed for one of these reasons is made three times at most; then the
  note is set aside as any that keeps failing, until you edit it. A change that decides
  about the held page also has the whole note taken in once more.
- An edit you make while a run is reading the note counts as a change.
- When another page of the same note was refused for a different reason, the note is tried
  again as it would be without the held page.
- An answer stays open, an approved merge is not done, and a correction keeps its batch.
- A rename, a split or a merge stops before it changes a page.
- An undo that would bring such a value back restores nothing.

A value that is already in the text of a page does not hold a later change to that page.
It does hold the page when its text would go to a new page, as in a rename that changes the
file name. `athenaeum privacy settle <uid>` has the librarian decide about the values on a
page that is already there, and `athenaeum privacy settle --all` about every page. Both ask
the model. With `--dry-run` they count the values and write nothing.

A page you have had for a long time can be held in this way after an upgrade, because newer
versions find more ways to write a phone number. Nothing on the page has changed. Run
`athenaeum privacy settle --all --dry-run` to see how many of your pages have such values.

`athenaeum privacy holds` lists the held pages by page, rule and detector. The run summary
counts them as `privacy-holds`, and `athenaeum doctor` warns about those of the last week.
None of them shows a value. When you know that a value may be public, list it in
`wiki/_pii-allowlist.yml`; your entry counts for more than what the librarian decided.

When athenaeum cannot tell what was decided, because `wiki/_privacy_clears.jsonl` or its key
is damaged or missing, it holds each page that has a new flagged value and writes the others.
The check never makes a key. When `athenaeum.yaml` itself cannot be used, no page is written
at all, and that is reported as an error in the file and not as a held page.
There is no setting that turns the check off. A rule whose `detectors` list is empty flags
nothing, so it holds nothing: such a rule is in effect a switch that turns the check off for
what the rule is about.

What is not checked:

- The frontmatter, and the lists of questions and merges. Only the text under the
  frontmatter is.
- File names. A page called `ann-example-com.md` is written.
- An address or a number that is the page's own name. It may also stand in the text of that
  page, because its name shows it already.
- Pages set aside, such as the copies in `wiki/_type_rejected/`. Search does not show them.
- Pages that arrive by git, through a pull or a sync.

## Values that are not kept at all

A `storage.routes` entry with `to: []` stores a field nowhere. A flagged value whose field is
stored nowhere for that page is **discarded**: it is cut before the model is asked,
nothing keeps it, nobody is asked about it, and the run summary counts it. A page the
librarian writes is not held for it; one written in another way is. One such rule is enough, also when another rule that flags the
same value keeps it, and an entry for `page_type: "*"` covers pages with no `type:` too.

```yaml
privacy:
  rules:
    - name: badge-numbers
      description: The number on a visitor's badge.
      detectors: [badge-number]
      to: {field: badge_numbers}

storage:
  routes:
    - {page_type: "*", fields: [badge_numbers], to: []}
```

**Everything the detectors of such a rule flag is lost for good, look-alikes included.** The
rule's description is not used, because no model reads it, and there is no pointer to
follow. Use a precise detector: a loose one deletes ordinary text from your pages. To have
each value decided first, give the field a private location instead.

A pointer inside discarded text stays on the page, because the value it leads to was kept by
another decision.

## Where a field goes

- `to: {field: F, in: L}` keeps the frontmatter field `F` of every page type in `L`.
  All rules and `storage.routes` entries that keep fields for every page type must
  name the same location. A new note that has `F` is taken in with the value
  withheld. Adding the rule and opening the store does not rewrite existing
  pages, and writing a page directly keeps the field on it.
- `to: {field: F}` needs another setting that keeps `F` off the page on every page
  type, such as a `storage.routes` rule with `page_type: "*"`.
- `to: {field: contact_details, in: L}` stands for the fields `emails`, `phones`,
  `former_emails` and `alt_emails`.
- `to: {page_type: T}` needs `T` to be routed to a private location.

A rule whose matches could stay public is refused, with the fix in the message.

Whole-page rules (`select`, `to: {store: ...}`) are not supported yet and are
refused.

## Keep a stricter note off a looser page

`privacy.labels` says which frontmatter key holds a page's label, the order of
the labels, and where a note goes that is too strict for its page:

```yaml
storage:
  adapters:
    vault:
      backing_store: markdown
      surface_root: vault
      sensitive: true
      corpus_policy: {embedded: false, recallable: false, merge_eligible: false}
privacy:
  labels:
    key: access                              # the default
    order: [open, internal, confidential, personal]    # least strict first
    unlabelled: internal                     # what a page or note with no label counts as
    private_part: {store: vault}
```

`order`, `unlabelled` and `private_part` go together; with `key` alone the rule
is off. A label selects a rule. It is not access control.

A note joins a page only when the page's label is at least as strict as the
note's. A note whose label cannot be told counts as the strictest, and a page
whose label cannot be told takes no note.

A label is what stands under the key at the top level of the frontmatter a note
or page opens with, or of the records of a structured note: an array, one
object, or an object to a line, with comment lines before them passed over. With
several records the strictest counts. Invisible characters are dropped before
reading. A label cannot be told when it is not in `order`, or when the opening
frontmatter block cannot be read, has the key twice, follows blank lines, is
followed directly by a second block, or writes the key in another case.

Everything else is text, however much it looks like a label: a line in the body,
a key nested under another key, a block in a code fence, TOML frontmatter, and
frontmatter quoted with `>`. No part of athenaeum reads those as fields.

`athenaeum doctor` names the raw notes held because their label cannot be read.

Athenaeum writes `internal`, `confidential` and `personal` itself. Keep them in
`order`, or a page labelled with a missing one takes no note. Loading a rule that
leaves one out logs a warning.

When a page may not take a note, the note is not sent to the model for that
page. The whole note is kept on a card in the `private_part` location, and the
page gets one line that points to it
(`[sensitive:stricter-note:<id> — ...]`), which `include_sensitive=true`
resolves for a caller who may read that location. Each note has its own card,
under a random id. A note still waiting in `raw/` that is added to keeps its
card; one that is otherwise edited, or a new note with the same file name, gets
another, and no card is replaced by other text. Before a raw file is removed its
card is read back; if it does not hold the note's text, the note stays. No
page's label changes. A new page made from a note
gets a label at least as strict as the note's. If the card or the pointer cannot
be written, the note stays in `raw/` and is tried again later, each time after a
longer wait, for as long as it takes: a private location that is away never gets
a note set aside. `athenaeum doctor` counts the notes waiting for it. A page whose label, or a note whose label, changes while the note is
compiled is not written; the next run decides again.

A note stricter than `unlabelled` is not committed in `raw/`. This does not
follow `librarian.hold_unscreened_raw`: that switch is about values not yet
screened, and a label rule is your own wish. With the switch off, stricter notes
are still held and other raw files are committed. Such a note that runs over a
per-file bound is not quarantined, which would move it under `wiki/`: it stays
in `raw/` and, after a model-call or time bound, is tried again a week later.
Of a note too large to take in, only the frontmatter is read for its label (the
records, for a structured note); an ordinary one is quarantined as before. The card is a file in the private
location. When that location lies inside the repository and git does not ignore
it, the card is committed like any other file there: put the location outside the
repository, or ignore it, if the private part must not be in history.

The cluster report under `raw/` is committed, and a file name can say what a note
is about. A memory stricter than `unlabelled` is left out of it; a cluster it was
in keeps a count (`stricter_members`), and the log gives the total. An answer that
lets one page supersede another does not copy the passage of a stricter page onto
a looser one, and changes neither label.

The same labels also limit other writes:

- Two pages with different labels are not merged, and the question stays open.
- Content is not moved from one page to a looser one.
- An answer or a correction is not written onto a page looser than
  `unlabelled`, or one whose label is unknown.
- A question raised by a note stricter than `unlabelled` does not repeat the
  note's text. Its page, kind and claims are on the card, and listing the
  decisions with `include_sensitive` shows them.
- An opt-out in a stricter note still sets `do_not_email: true` on the page;
  its wording and date go to the card.
- A memory stricter than `unlabelled` is left out of the page compiled from its
  cluster, and stays in `raw/`. A warning gives the count. A compiled page that
  is written again keeps its label and its pointers.
- A memory copied into intake, such as by the owner bridge, keeps its label, and
  so does a note saved with `remember`.
- A shape rule does not apply to a note stricter than `unlabelled`; the note is
  compiled as usual.

The files a run keeps for itself do not name a stricter note: the list of failed
notes and the ledgers of refused writes use the raw file's ref, and `_index.md`
leaves out a page stricter than `unlabelled`. A refused new page from such a
note is not copied aside; the note stays in `raw/`. The log on this machine can
name the pages a note is about.

Pages compiled before you added the rule are not changed or split, and
questions already open keep their text.

## The shipped rule

athenaeum ships one rule, `contact-details`, whose detectors are `email`, `phone`
and `street-address`. It changes nothing about where contact details are placed
today: that is still `storage.mapping.pii`, `access.contact_details` and your
`storage.routes`. While a sensitivity class routes values by pattern (for example
`access.contact_details: protect`), the rule does not act on what that class finds;
`athenaeum doctor` says so.

`access.contact_details: readable` does not turn this rule off. It only stops
values being routed by pattern. To turn the rule off, write a rule with the same
name:

```yaml
privacy:
  rules:
    - name: contact-details
      description: Contact details are not treated as private here.
      detectors: []
      to: {field: contact_details}
```

## Routing by sensitivity class is deprecated

A `storage.routes` entry with `sensitivity_class` (with
`sensitivity.routing.enabled`) still routes as before. athenaeum now logs a warning
that names the class and prints a rule to use instead, and `athenaeum doctor` shows
the same. From 0.42.0, routing values on a pattern match is refused.

**Do not remove a class route yet.** Rules act only on the text of pages so far. A class
route also covers other frontmatter fields, raw notes and the lists of questions and
merges. Keep the route until a release says rules cover those too. `in:` already applies to
the named frontmatter field of new notes.

When you switch, set the class's action to `"off"`, with the quotes. Without them
YAML reads `off` as false, which is refused:

```yaml
sensitivity:
  routing:
    classes:
      pii: {action: "off"}
```

For contact details (`pii`), merge the printed rule and its `storage.mapping.pii`
entry into your existing `privacy` and `storage` sections, then remove the route:
values already stored are found through the mapping. For any other class, write a
description in the printed rule and keep the route: switched off, it only says
where values already stored are.

A class that only `storage.mapping` places has no route: keep its mapping entry
instead.
