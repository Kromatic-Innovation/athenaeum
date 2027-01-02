**Reference:** [sensitivity](../modules/sensitivity.md)

# Privacy rules

A privacy rule says what one kind of private information is and the one place it goes. When the
librarian compiles a page, it looks at each value a rule's detectors flag. What the rule describes
goes to its private place, and so does what nobody has decided about: **a model takes values off a
page, and only you let one stay**. `to.in` is not about matches: it applies to the named
frontmatter field of new notes. A rule with `select` is about [whole
pages](#keep-whole-pages-in-a-private-store).

## Write a rule

The rules live in your settings, so a store that had settings does not go on without them:
an empty or missing `athenaeum.yaml` stops every write, and so does a `storage:`, `privacy:`
or `access:` that is there and empty if that section held something before. If you emptied it
on purpose, delete its line. The same goes for the rules themselves: when a rule had a file
in `privacy-rules/` and no file and no setting has it any more, or when `rules:` has nothing
after it and held rules before, everything stops and the message names the rule and how to get
it back. A rule goes by its `name`, so you may rename its file or move it into
`athenaeum.yaml`; one whose `name` you change counts as removed. To remove rules on purpose, name them, or write `rules: []`:

```yaml
privacy:
  removed_rules: [health]
```

A name listed there whose rule is there again does nothing: the rule applies. Take the name out
then, or the next loss of that rule is not noticed; `athenaeum doctor` names it. One case is not
noticed: a rule file deleted and committed before the store had a record.

A file cut short in the middle of a section cannot be told from
a complete one. A store had settings when one of those three sections held
something you set. It is known from the committed
versions of the file and from the record `wiki/_store/settings-seen`, which holds the names
of those sections and of the rules in `privacy-rules/`, and nothing else. It is written with the first page written
after you upgraded and committed with that page; in a store without git history, the first
`remember` note writes it too. Limit: a file you put into `raw/` by hand writes no record; what
you committed still counts. A store with neither, such as one that never committed the file and
has written nothing since you upgraded, gets the defaults; `athenaeum doctor` warns about an
empty file there. A page that a new rule makes
private leaves the search index at the next ordinary `athenaeum reindex`.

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
| `name` | Lower-case letters, digits and hyphens, at most 64, starting with a letter. Keep it: the name is part of every pointer and of every recorded answer. After a rename only the owner can resolve the old pointers. |
| `description` | Required. What is, and is not, this kind of information. |
| `detectors` | Optional names of recognisers: `email`, `phone`, `street-address`, or one your code registers. A detector only flags. |
| `to` | Exactly one of `field` or `page_type` (or `store`, in a rule with `select`). A field that belongs on the page, such as `uid`, `type` or `name`, is refused. |
| `to.in` | For a field: the location that keeps it. It must be `sensitive: true` and outside the corpus. |

## What happens to a flagged value

A detector only flags. A company's general address on the company's page and a
person's home address look the same to a pattern, so the librarian reads the rule's
description and the page. Each value ends as one of these:

- **match**: the value is what the rule describes. It moves to the rule's private
  place, and a pointer stands where it stood:
  `[sensitive:contact-details:<id> — value withheld; read this page with
  include_sensitive=true to resolve]`. `read_entity` with `include_sensitive=true`
  shows the value to a caller who may read that place. A caller who may not gets
  `[sensitive:contact-details — value withheld]`, the same text for every value.
- **clear**: you said that it may stay, by an answer or an entry in
  `wiki/_pii-allowlist.yml`. It stays on the page.
- **unsure**: everything else, also what the librarian finds harmless. The value leaves the
  page as a match does, with a pointer, and you are asked. It stays private until you answer.
  See [When nobody is sure](#when-nobody-is-sure).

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

A known cost: the patterns also match ordinary text. Withheld as phone numbers are, among
others, order and tracking numbers and other ids of ten to fifteen digits (also with dashes,
as in `112-3456789-1234567`), times given in seconds (such as `1767225600`) and some ids
inside a web address or a line of code (`.../orders/415-555-0134`, `x = 4155550134`).
Withheld as street addresses are words such as "2024 Wall Street", or "1989 Tiananmen Square" in "the 1989 Tiananmen
Square protests". Nothing is lost: the pointer's record holds the exact text and
`include_sensitive=true` shows it. Answer [not private](#when-nobody-is-sure) once and it
goes back on that page; list it in `wiki/_pii-allowlist.yml` to keep it on every page from
then on.

The patterns also miss some values: a bare run of digits glued to a word, numbers written
as `+41 44 555 01 34`, and French numbers without `+33`. A part number made of such groups
can be withheld as a phone.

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
that stay here in its `attribution_files` row. The same row warns when git ignores files in a
location you named, because of an edited `.gitignore` block or a line of your own: it gives a
count and the ignore file, and athenaeum does not remove lines it did not write.

One value has one pointer, on every page that names it. Equal pointers would tell a reader
that two values are equal, so the MCP server shows them only to callers who may read the
value. Everybody else gets the fixed text, before a page is sorted, filtered or cut. A
rule can keep its values in more than one place; a caller then needs read access to each
of them to see its pointers.

The search engines hold the fixed text in place of each pointer: the full-text index, the
optional vector index and the keyword search. No search finds a page by a pointer's id,
the owner's included. The text that a hook adds to a turn comes from the index, so it
shows the fixed text as well. Run `athenaeum reindex` once after the upgrade, so that the
index is built in this way. That build reads every
page once and writes again only the pages with a pointer; a store without pointers
rewrites nothing.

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

A **matched** email address or number whose owner is not clear is also set aside as a suspect
(`athenaeum attribution`). The suspect names the private record and does not hold the value, so
the value is usually in one private place. It is in a second one while it is parked for somebody
other than the person whose contact record has it: when you take it off there, the suspect still
has it. The record stays while a suspect names it, also when you call the value
not private. `athenaeum attribution place` puts the value on a contact record. When that is the
one of the person it was parked for, the private record then names it, and when the value is
taken off there later, the suspect and older pointers do not lead to it any more: `athenaeum
attribution show` says so, and `place` refuses. When it is the contact record of somebody else,
the private record keeps the value. For a page that is no person, such as a company, this is
always the case, so the value then stays in two private places. If the person was merged into
another one since, `--as own` means the person who stayed, and the private record keeps the value
there too, because a merge can be undone. If a placement was a mistake, take the value off that contact
record and run `place` again with the right answer. To erase such a value for good, take it off
the contact record and also delete the private record whose name is in the `record` line of the
suspect file; `athenaeum attribution show` prints the path of that file. A contact record that a
merge, a repair or the retirement of its page put away is kept beside the others with the ending
`.retired`, with what was on it and no end date; delete that file too when a value has to go.
`athenaeum retire --uids <uid>` names these files and the other contact records that may have the
value, and changes nothing without `--apply`. With the private folder away it refuses the page,
because it cannot tell. On a git store `athenaeum retire --uids
contact:<uid> --force-retire --apply` removes the `.retired` ones from the folder, but the git
history keeps them. Changed or removed contact records also have copies in the cache for
`librarian.undo_window_days` (7 days by default). A note in `raw/` may hold the value as well.
Suspects from before are changed by the next runs, at most 500 in one run.
`athenaeum doctor` counts the ones that are left in its `attribution_files` row.

Each clear is one row in `wiki/_privacy_clears.jsonl`: the page, the rule and a keyed hash of the
value, never the value. It holds for that page only, and it goes along when the page is merged
into another or split into sub-pages. A value listed in `wiki/_pii-allowlist.yml` is cleared on
every page for as long as the entry is there, also when the librarian called it private before.
The entry counts for later notes only: a pointer that is already on a page stays, and so does the
question about it. Answer that one `not private` as well. Only a person's answer or entry makes
such a row. A row that says a model wrote it counts for nothing, and neither does one that was
changed after it was written, as [who is trusted with what](#who-is-trusted-with-what) says. If the file is damaged, no clear
in it counts until it is repaired, so values are held back, not published.

The allowlist is a YAML list. Each entry names one `value`, written as it stands in your notes,
or one `pattern`, a regular expression that must match a whole value, and a `reason`, which every
entry needs:

```yaml
- value: hello@example.com
  reason: our public desk
- value: "+1 415 555 0100"
  reason: the switchboard
- pattern: "[^@]+@example\\.invalid"
  reason: addresses of the test domain
```

An entry that cannot be used clears
nothing. `athenaeum doctor` gives its line number, and so does a run that has a flagged value to
compare with it; neither shows a value.

A command is not an address: `git@github.com`, `git@host:team/code` and `ssh deploy@host` are
not flagged. A street at the end of a sentence is flagged without the full stop.

A drop's excerpt in `wiki/_drops.jsonl` follows the privacy rules like a page does: a marker
stands for each flagged value that the allowlist does not name. `athenaeum drops restore` gets
the whole note from the copy kept for undo. A note that belongs, or may belong, in a private
place is not quoted there at all: see [Records in the wiki](#records-in-the-wiki).

Values are compared as they are written. `+1 415 555 0134`, `(415) 555-0134`, `415-555-0134` and
`4155550134` are four values: each gets its own pointer and its own question, and an answer or a
`value` entry for one does not cover the others. A `pattern` can cover them all.

The librarian makes one model call for a compiled text that has flagged values without a
decision, and none for any other. That is one call for a page.

The librarian answers "private", or that it is not sure. When it finds that the page shows a
value to be something else, such as the shop's telephone number, that counts as not sure too. It
then names the words of the page that show it, and you see them with the question. athenaeum
checks only that they are on the page, and blanks every other flagged value in them. No
setting lets a model decide that a value may stay: when that was tried, no question and no model
was good enough at it (`tests/evals/README.md` has the results).

When a merge raises a
question for you instead, the question text goes through the same step, and so does the
page text the model returned with it, each in the same way. One call covers at
most 40 values, about 8,000 characters of values and about 12,000 characters of the
page: its start and the text around each value. A value that does not fit is unsure this
time. Each call counts against the run's spend limits. Set `models.privacy` to choose
its model. Without it the call uses the built-in small model,
`claude-haiku-4-5-20251001`; `models.classify` does not change it.

This applies to pages the librarian compiles from notes, to notes that are taken in as
they are, and to auto-memory pages. A page written in any other way is not decided about,
but it is checked, as the next section says.

## Raw notes in git

In a store without a privacy rule of its own, athenaeum commits the notes in `raw/` as they were
written, before it reads them, and what is committed stays in the history of the store.

A rule you wrote yourself, in `privacy: rules:` or `privacy-rules/`, changes that, also when it
says the same as the one that ships. A note with a value that any of the rules flags is then in
no commit athenaeum makes, also when a run stops halfway and whatever
`librarian.hold_unscreened_raw` says. The note is not rewritten, and it is compiled as always. When it is
then deleted, you can bring it back only within `librarian.undo_window_days`. A sync does not take
it to your other computers. No model is asked and the allowlist is followed; a value you cleared for a page still keeps its note out. A note that
cannot be screened, because it is not UTF-8 text or a detector failed, stays out as well, and the
log of the run names it. Memory files and the lists athenaeum keeps in `raw/` are treated the
same way.

A `storage.routes` entry or `sensitivity.routing.enabled` screens what it names out of a note
before the note is committed, and a [label rule](#keep-a-stricter-note-off-a-looser-page) keeps a
stricter note out of git. To keep all raw notes out, add `raw/` to the `.gitignore` of the store.
None of this removes what is committed already, or stops a commit you make yourself.

## A page titled with a first name alone

Such a person page takes a note only where the first name stands on its own. The name is read as
part of somebody else's when it lies inside a longer name or alias athenaeum already knows, or
when a capitalised word that can be a name stands beside it on the same line, as in
`Alex Longname`. This does not catch a surname set off by punctuation, as in `Longname, Alex` or
`Alex (Longname)`, and in text written all in capitals or all in lower case only a longer name
that is already known counts. Such a note can still reach the page. The words beside a name are
mostly English.

## When nobody is sure

A flagged value that nobody has decided about is private from the same compile on. When the
librarian does not call it private, you get one question for it on each page, in the same queue as
the others (`athenaeum decisions list`). It names the page, the rule and the kind of value, never
the value; `read_entity` with `include_sensitive=true` shows that. `athenaeum decisions list
--include-sensitive` shows the value too and, when the librarian took it for something harmless,
the words that made it think so: `The page's words, chosen by a model and checked by nobody:
"..."`. They are a hint and can be wrong or put there by somebody. Who may not read the value sees
neither. The list shows both only on the computer that has the store: over HTTP the queue gives
no caller the value of such a question, whatever they may read. One who may read it is told of the
question, and gets the value from `read_entity` with `include_sensitive=true`. The answers:

- `private`: the value stays off this page and nobody asks again, also when an allowlist entry
  covers it.
- `not private`: the value goes back on this page in the place of its pointer, **at once**, and
  a note that brings the value in again keeps it. Whoever may read the page can read the value
  from then on. The answer is for this page only: on another page the same value stays behind
  its pointer until you answer for that page. See also [if you change your
  mind](#if-you-change-your-mind).

When one run finds more than three such values of one rule on one page, you get one question
for all of them. It says how many there are. `private` and `not private` are then about all of
them, and `one by one` gives you a question for each. When more values leave the same page while
the question is open, the question says the new number. An answer you gave to the old number is
then refused as `stale`, so `not private` never covers a value you were not told about.
`athenaeum decisions list --include-sensitive` shows the values of every question.

How many questions to expect: one for each flagged value that is not called private, on each page
it is on, and never more than three for one rule on one page in one run. List what you know to
be public, such as your own switchboard, in `wiki/_pii-allowlist.yml` first; it is not asked
about.

A value waits for you only while a question about it is open. When its question is gone, for
example because you deleted it from the queue, the next run asks again. An answer stands for its
value on its page: `private` is not asked about again. `athenaeum doctor` counts the values that
wait without a question, in the row `privacy_questions`; after a run there are none. You are not
asked about a page that is retired.

The questions, their text included, are read from `wiki/_pending_questions.md`, which is synced
with your store. So before `not private` or `approve` counts, athenaeum works out from its private
records and your pages what the question has to say and compares every word. If anything differs,
your answer is refused as `stale`, nothing is written down, and the question is put right; read it
again. The values and the words of the page beside a question come from the private records, not
from that file.

A `wiki/_pii-allowlist.yml` that may be there and cannot be read counts for nothing: what a rule
flags is withheld, and nothing that was cleared is taken back. A value it allowed can leave a
page that is merged into meanwhile. Answer its question to put it back. `athenaeum doctor` says
so.

Without an answer the value stays private, for good. No model is asked about it any more.
Only a person can answer `not private` or `approve`: an agent, triage and a client over HTTP
cannot. `private` needs no terminal. It makes nothing public, but it closes the question.

An answer that makes something public or adds a rule (`not private`, `approve`) is only taken
from `athenaeum decisions answer` or `athenaeum decisions review` in a terminal on this machine.
Without a terminal, for example when an agent runs the command, the answer is refused, unless the
command has `--confirmed-by-owner`. **athenaeum cannot check that flag**: a program that runs
under your account can do what you can, so do not let an agent pass it without asking you. The
record of the answer in `raw/answers/` says `tty`, `no-terminal` or `confirmed-by-owner`. A tool
that answers over MCP is told that you have to do it in a terminal, whatever it says about who
answered; only a caller the server itself identified as a person, by a token or a signature, is
an exception. An answer file in
`raw/answers/` with one of these two answers is refused too, because what it says about itself
proves nothing. Such a refusal is final: no later run applies the answer. `private` and `reject`
publish nothing, so when the caller may not use the private records they wait for the next run.

An answer you write into `wiki/_pending_questions.md` yourself is taken only when it keeps the
value private and changes no setting, because that file is synced and does not show who wrote in
it. For the others the question opens again and names the command.

The command:

    athenaeum decisions answer --type question --id <id> \
      --answer '{"verdict": "not private"}' --shown-fingerprint current

`current` stands for the question as it is now. The command prints it, with the number of values,
and with `--include-sensitive` the values too.

If the command is stopped halfway, answer again, or let the next run finish it. Once your answer
is written down, `not private` can put the value back at the next run, or it is back already. That
run then closes the question. When you answer `private` to a question that is still open after such
a stop, the value is taken off the page again; for a question about several values, every one that
the stopped answer had let back. If the page cannot be changed at that moment, the command says so
and the next run does it.

Over the network, only a caller who may read the private location of the rule is told of these
questions. For anybody else, that there is one, or how many values it is about, would tell
whether two values are equal.

`athenaeum attribution` does not list these values. It answers another question: whose an
address is, not whether it is private.

When the page is merged into another, or its text moved, the question goes along and names the
new page, and two questions about one value on one page become one. `not private` counts only
for the page the question named: given to the old wording it is refused as `stale`, nothing is
written down, and the question is open for the new page. `private` counts wherever the value is.

When no model answered, you are not asked yet. Later runs ask a model again. Only replies that
could not be used count, not failed calls or limits, and after three of them the question goes
to you. `athenaeum privacy holds` says how many values wait for a model and how many for you.

### Putting a value back

A value has one private record, however many pages point to it. When the value is back on the
last page that had the pointer, the record is removed. It stays while another page, or a
question or merge that waits, still has the pointer. A person's contact record that has the
same value is never changed: it is that person's own entry, and an address can be a company's
public contact and somebody's own at once.

The page and what the record says about it are written together. If the machine stops in
between, the next write to the store finishes it, so the value is never lost. The record goes
after all values of the answer are back. If another process changes pages at that moment, it
stays, and the next run removes it, or asks you about a page that has the pointer by then. When
something kept a value of the answer from going back, the reply says for how many and why. When the page was edited or renamed
since, the next run starts anew and the value still goes where the pointer is. When athenaeum
merged the page into another, or split it, your answer went along and the value goes back there.
Text you moved to another page yourself gets a question there. If the page or the pointer is gone,
there is no place to put the value: you are told, and the value stays in its private record.
It goes back when the page returns. The record of a deleted page stays until you
[remove it](#removing-records-nothing-points-to).

In the text of a page nothing but the pointer changes. When the pointer is in the frontmatter,
the frontmatter is written anew, as when a note is merged into the page: comments go, and a
value is written the way YAML reads it. An unquoted `0012` becomes `10`, `1_000` becomes `1000`.

When you wrote the value on the page yourself, only the record is removed. When you took the
value and its pointer out, one run says so and then nothing waits for it any more; if the pointer
is on the page again, as from an undo, the value goes back.

A record is looked for again on every run, which reads all pages once more, while only a merge
that waits, a page that is private as a whole, or a file of the wiki whose name starts with `_`
has its pointer. The pages are also read once more on every run after you took a value and its
pointer out, so that the pointer is found when you put it on another page.

An answer reads every page once, to find other places of the pointer. In a large store, of 30,000
pages, that takes up to half a minute.

Your answer waits when the page or its pointer is away, or the page could not be changed just
then. Every run tries it again, and `athenaeum privacy holds` lists each such answer by page and
rule. While it waits, no command takes it back.

### Removing records nothing points to

When the last page with a pointer is deleted, the private record stays. Nothing removes it at
that moment, and no run does: a page can be moved, restored or synced back. To remove such
records:

```bash
athenaeum privacy prune          # counts only, writes nothing
athenaeum privacy prune --apply  # marks unused records, removes those marked long enough ago
```

The first `--apply` that finds a record in no place notes the time. A later `--apply` removes it
when it is still in no place and 30 days have passed. `librarian.unused_record_days` (or
`ATHENAEUM_UNUSED_RECORD_DAYS`) changes that. The wait is never shorter than the undo window.
When the pointer is found again, the note is dropped and the wait starts anew. So does it when
the notes, kept in the cache directory, are lost.

A record counts as used when its id is anywhere in the files of the knowledge directory, of a
location or of an intake folder, even in a pointer that was cut short or wrapped over lines.
That takes in pages, private stores, raw notes, waiting questions and merges and their
archives, quarantine, suspects and logs, and also undo copies and requests of a batch that is
under way. These are kept too:

- a record that names a person's contact record which has the same value;
- a record whose value waits to go back on a page, or whose question is open.

If any file or folder cannot be read, or a location or intake folder is not there, nothing is
removed and nothing is noted, and the command exits `1`. This also holds for a compressed file,
for one that is not UTF-8 text (pictures and other known binary files aside), and for a private
folder that held files and is empty or gone. If you emptied such a folder yourself, delete
`unused-records-*.json` in the cache directory; the wait then starts anew.

The command sees this machine only. Before `--apply`, let a synced store finish syncing. The
history of the store and the undo copy of a removed record still have the value.

### If you change your mind

After `not private`, no command takes the value off again yet. By hand, in this order:

1. In `wiki/_privacy_clears.jsonl`, delete the lines that have the page's uid as `page` and
   `operator` as `by`, on every computer the store is synced to. No line shows a value. While
   such a line is there, the next note that has the value brings it back. After a merge each
   of the two pages has its own line.
2. Take the value out of the page.

A later note that brings it in again then leaves a pointer, and you get a new question. Answer
`private` to that one.

What was read, copied or synced meanwhile, the history of the store and its undo copies still
have the value.

### Names of pages

A page's name is its file name too, and it stands in the index and in links, where no pointer can.
So a flagged value is cut out of a name before a page is made, whether the librarian names it, a
note or a merge you approve brings the name, a page is split, or you rename one. The page gets a
shortened name with a mark: "Ann Reed +1 415 555 0134" becomes "Ann Reed (3f9a2c41)", and a name
that was nothing but a number "Unnamed company (3f9a2c41)". The mark is made from the page's own
id and tells nothing of the value. For a memory page, whose id is that of a group of notes, it is
made with your store's key, and the names of the note files leave the headings of that page. In
the text and the heading the value leaves a pointer, and you get the usual question. A value that
was only in the name is put at the end of the text for that. File names in links are cleaned in
the same way, unless they are those of a page that `wiki/_index.md` names, which a page with a
stricter label is not. A merge leaves a `[[link]]` or a markdown link to such a page as it is. A `uid` of digits alone is an identifier and stays; one
that a rule flags as an address, or as a phone number written with `+`, spaces, brackets, dots or
hyphens, is replaced by a made one, because it starts the file name. A later note that says the
old `uid` finds the page again, also after its rule was changed or the address was listed. A link
that uses the old `uid` does not. The made `uid` follows from the old one and the store's key, so
keep that key file, `_attribution/_key` in your private location, in your backup: without it,
notes with an address as `uid` can start a new page.

A shortened name never leads to another page: two notes that name different people "Ann Reed" and
a number get two pages, and so do two notes about the same one. No later note joins such a page by
its name, unless it says the full new name. Merge duplicates as any others. Pages you have already
keep the names they have, and notes that say such a name still reach them. So a page with an old
name and one with a shortened name can stand side by side for the same thing.

The question says when a name was shortened and what it is now. `athenaeum privacy holds` lists
those pages, also when there is no question, and `athenaeum doctor` and the summary of a run count
them. After `not private` the value is back in the text and the heading, not in the name. To have
it in the name, or when something was cut that is no address or number ("24 Hour Street Fair"),
list it in `wiki/_pii-allowlist.yml` and rename the page:

    athenaeum entity rename --uid <uid> --name "24 Hour Street Fair" --reslug --apply

Only the allowlist lets a value into a name. When you rename an old page away from a name with a
value in it, the old name stays as an alias and in the heading; add `--drop-old-name --reslug` to
leave it out there and in the file name. The command then names the pages whose links still have it.

Whoever writes a page, a value nobody cleared in a new name, `preferred_name`, summary
(`description`), alias or file name holds it, as one in the text does. What others can see on that page already
does not hold it, nor what is on the pages a merge takes together or in the undo copy you restore.
So a correction to an old page, from a submitter you allowed, can lift a value that stands in the
page's text already into its name, which lists and the index show.

### Frontmatter fields

A note that is taken in as it is, or that updates a page by sections, can bring frontmatter
fields of its own. athenaeum looks at each text and number in such a field, also inside lists
and nested values, one by one. When a rule flags something in one, the librarian decides about
it in the same model call. If it is private, or not clear, a pointer replaces that one text or
number; the other items of a list, such as the rest of `tags` or `aliases`, stay as they are.
**What no detector flags is not noticed**, whatever the name of the field says.

Not looked at are the names of fields (a question says so when a name shows the value too),
fields a setting already keeps elsewhere, and those that belong on every page (`name`,
`preferred_name`, `type`, `uid`, `access`, `linkedin`, `linkedin_url`, `google_contact`,
`google_contact_kromatic`, `handles_verified`, ...) or that athenaeum reads itself: ids, times, sources and marks. These are
`asserter`, `audience`, `audit_findings`, `audit_version`, `basis`, `bucket`, `claim_kind`,
`cluster_id`, `data_class`, `deprecated`, `disposition`, `do_not_email`, `ephemeral`,
`folded_into`, `last_audited`, `memory_type`, `merge_rejected_with`, `merged_from`,
`needs_split`, `on_behalf_of`, `originSessionId`, `originTurn`, `origin_session_id`,
`origin_turn`, `parent`, `refines`, `related`, `retired`, `retired_prior`, `source_ref`,
`source_type`, `sources`, `status`, `superseded_at`, `superseded_by`, `superseded_claim`,
`supersedes`, `valid_from`, `valid_until`.

In a field for the ids of other systems, what looks like an id is left alone: digits only, or
one word with a letter in it and without `@`, `+`, spaces or brackets. Anything else in it is
looked at. These fields are `apollo_id`, `apollo_organization_id`, `drive_folder_ids`,
`external_id`, `external_ids`, `google_contact_id`, `google_resource_name`, `hubspot_id`,
`mural_board_ids`, `raised_from`, `slack_channels`, `slack_user_ids`, `source_object_id`. **A
bare ten-digit number in one of them is taken for an id**, also when it is a phone number, and
a note can use these names too. With dashes or dots in it, it is looked at.

In a store with a privacy rule of its own, each full run of `athenaeum run` treats the fields of
the pages that are there in the same way, before it takes in notes: a private or unclear value
leaves the field and you are asked once. The librarian is asked about each such value, so the
first run after you add a rule costs more when many pages have some. When it does not answer, the
page stays as it is until the next run. In any other store the fields of pages that are there are
not looked at.

`emails`, `phones` and the other contact fields keep the settings they have.

When a setting names a private location for the values of the rule that flagged the field
(for `contact-details`, `storage.mapping.pii`), the first question about the field offers a
rule for it. Without one, or for a second page, the question is about the value only.

- `approve`: adds `privacy-rules/<field>.yaml`, which keeps the field private when a note brings
  it in, on every page type. Later notes are not asked about. All your settings are checked
  with the rule first; if they do not fit together, nothing is written and the question
  stays open. A file that is there is never changed. In a store with an `access:` block this
  needs the `manage-policy` right.
- `reject`: no rule. This value stays private.
- `not private`: no rule, and the value goes back on this page, as above.

To take a rule back, delete its file.

### Who is trusted with what

The files in `wiki/` are synced, so more than one computer or person may be able to write there.

- `wiki/_privacy_clears.jsonl`, your recorded answers: every row has a seal, made with the store's
  key from everything in it. A row that somebody changed, or wrote without the key, lets no value
  stay, and you are asked again. The same goes for every row on a computer that does not have the
  key, which is `_attribution/_key` in the private location. Somebody who can write the file can
  still delete lines. That can bring back a `not private` you took back later, and nothing else.
- `wiki/_pending_questions.md`: what is written there makes nothing public, as described above.
- **Whoever can write `wiki/_pii-allowlist.yml`, a "not PII" verdict in `wiki/_verdicts/`,
  `athenaeum.yaml` or a file in `privacy-rules/` decides like you.** An entry in the first two lets
  a value stay on pages from the next note on, and the settings say what is looked for at all.
  Give nobody write access to them whom you would not let decide.
- A program that runs under your account can read the private location and its key, and can run
  every command.

`athenaeum doctor` counts the rows without a right seal in the row `privacy_questions`. No released
version wrote such rows. If you ran an unreleased one, your answers from then do not count for
later notes, and you are asked again when a note brings such a value; what is on your pages stays.

## A page that is held

This is the net under the steps above: it catches a value that a writer did not have decided
about. Just before a page others may read is written, athenaeum checks the text under its
frontmatter once more, and its names, summary, aliases and file name. If a rule flags a value there and nobody has decided that it may
stay, the page is not written at all. Nothing is taken out or changed: the page keeps what
it had, and what it was to be written from stays where it is.

- A note stays in `raw/`. If athenaeum keeps a note out of git until it is processed
  (`librarian.hold_unscreened_raw`), a held one stays out. The run that held it exits `1` when
  the note was taken in as it is, and `0` when the librarian had written the page from it.
  Later runs leave it alone, ask no model about it and exit `0`, until something changes that
  decides about it: the note, the allowlist, a "not PII" verdict, a recorded decision about its
  page, a privacy rule or another setting, or the version of athenaeum. The next run after that
  tries it again.
- An auto-memory page works the same way, on the nightly runs.
- When a value could not be decided about because the model did not answer, the note is not
  held: the value leaves the page and is asked about again, as the section before this says.
- When a detector failed, or a recorded decision or the key could not be read, the note is
  tried again without a change too, for as long as that lasts. The time between two tries
  grows to 20 hours, so a nightly run finds it due; an auto-memory page is tried on each
  nightly run. `athenaeum privacy holds` then also names the note itself, but an auto-memory
  page not when its name may have a flagged value in it.
- When another page of the same note was written, that page gets the note again on each
  try. So a try that failed for one of these reasons is made three times at most; then the
  note is set aside as any that keeps failing, until you edit it. A change that decides
  about the held page also has the whole note taken in once more.
- An edit you make while a run is reading the note counts as a change.
- When another page of the same note was refused for a different reason, the note is tried
  again as it would be without the held page.
- An answer stays open, an approved merge is not done, and a correction keeps its batch.
- A split or a merge stops before it changes a page.
- An undo that would bring such a value back restores nothing.

A value that is already in the text of a page does not hold a later change to that page, nor a
rename that changes its file name. It does hold when the text would go to another page, as in a
split or a merge.
`athenaeum privacy settle <uid>` has the librarian decide about the values on a page that is
already there, and `athenaeum privacy settle --all` about every page. Both ask the model, and
**every flagged value that you have not cleared leaves the page**, with a question for you when
the model does not call it private. When it does not answer, the page is left as it is. With
`--dry-run` they count the values and write nothing.

A page you have had for a long time can be held in this way after an upgrade, because newer
versions find more ways to write a phone number. Nothing on the page has changed. Run
`athenaeum privacy settle --all --dry-run` to see how many of your pages have such values.

`athenaeum privacy scrub` is the other way to clean such pages, without a model. It takes
each email address and phone number off a page, also one that no rule looks for, files it
with the person or parks it for review, and leaves a plain gap, not a pointer. It does not
touch a value that you said is not private, one that
`wiki/_pii-allowlist.yml` names, the page's own name, or the frontmatter. A value whose
field is stored nowhere is left, because removing it would lose it. Without `--apply` it
only counts. When the recorded decisions or an entry of the allowlist
cannot be read it stops and changes nothing.

Neither `settle` nor `scrub` cleans earlier commits, and the next push sends them, also if nothing
was pushed before.

What `scrub` takes off is kept in the private location. A value filed with a person is on that
page's own record. A parked one is a file under `_attribution/suspects/` there, and
`athenaeum attribution show <file name without .md>` prints its value. When it is about a
person whose page is kept private, no question is put in the queue; the log of the run says how
many there are.

A page without a `uid` in its front matter is left alone, because nothing can be recorded for
it. `scrub` counts its values and names it by its place among the wiki's pages sorted by file
name, since a file name can itself be an address or a number. `settle` and `holds` name it the same way. Give the page a `uid` and run
`scrub` again, or run `athenaeum privacy settle`, which leaves pointers on it for what a rule
flags. Such a page does not make `--apply` fail: it exits 1 only when something failed.

A compile used to do this to every page it wrote. It no longer does: an
address or a number that no rule looks for stays on the page, and it stays in the questions and
merge proposals that quote such text too. Where a route sends a value's class to the private
location, a value is replaced by a pointer and recorded, where it used to leave a gap.

`athenaeum compile --as-of` writes a historical copy of the wiki to the folder you name.
That copy is not checked for private values: do not share it or sync it as it is.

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

- The other fields of the frontmatter. This check looks at the text under the frontmatter, `name`,
  `preferred_name`, `description`, the aliases and the file name. What a note brings into the
  other fields is [decided about before](#frontmatter-fields), and a store with a privacy
  rule of its own has the fields of its pages looked at in each run.
- In the list of merges, the contact fields of a draft and the names and paths of the pages. The
  rest of that list and the list of questions go through the rules, as the next section says.
- File names a detector does not know as a value. A page called `ann-example-com.md` is written.
- Pages set aside, such as the copies in `wiki/_type_rejected/`. Search does not show them.
- Pages that arrive by git, through a pull or a sync.

## Questions, the drop log and refused pages

The files of the review queue hold text from notes and pages: pending questions and their
archive, the drop log and the folders of refused pages. That text goes through the same
rules, without a model call; only the text of a question that a merge raises gets one, as
[above](#what-happens-to-a-flagged-value). A value that was cleared for the page the question is about
stays, and so does one in the allowlist. Any other flagged value is withheld with a
pointer, also when it is only unsure. If the private place cannot be written, the question
is not written and the note is tried again.

In a store with a privacy rule of its own the list of merges, `wiki/_pending_merges.md`, follows
the same rules: a value in the draft or the reason of a proposal is withheld unless it was cleared
for one of the pages. You approve or reject the proposal as before, and the merged page then has
the pointer. The draft keeps the fields that [belong on every page](#frontmatter-fields)
and the contact fields. When the private place cannot be written, the merge is not proposed in
that run. At the start of each run, before its first commit, athenaeum also withholds what it
finds in the questions, the proposals and their archives from before. It leaves an answer you
typed. When it cannot do that, because the private place cannot be written for example, these
files stay out of the commits of that run, and the log says so. In any other store the list of merges keeps the values.

`athenaeum decisions list --include-sensitive`, `athenaeum drops list --include-sensitive`
and the `include_sensitive` option of `list_pending_decisions` show the values on the
computer that has the store, to a caller who may read the private place. Over HTTP the value
behind a pointer is not shown in the queue. With `serve.sensitive_reads: on`, a signed-in caller with
a read grant on the private place gets two things there, with `include_sensitive=true`: the proposed value of a field correction, and
what the card of a [stricter note](#keep-a-stricter-note-off-a-looser-page) says. For a question they also add its `observation` and
`conflicting_claims`, which the list leaves out otherwise. `values_withheld` counts the
values an item still withholds, those two texts included. When you answer, write the
pointer where you mean the value. Text you type yourself is kept as you typed it. The
proposed value of a field correction is withheld too, and is looked up when you ratify it.

A caller who may not read private values and raises a decision gets the fixed text
`[sensitive:<rule> — value withheld]` for each value in it. Nothing is looked up and nothing
is kept, so write such a decision without the value or raise it on the computer that holds
the knowledge folder. When a remote caller lists the queue, the same text stands for every
withheld value, and `fingerprint`, `digest_id` and every count in the reply are made from it.
The part of a recommendation that was stored cut short is left out.

Some items name an address or number half masked, such as `a***@example.org`: a question about
whose an address is, a proposal to merge two pages because of one, and an audit of such a
decision. On your computer they are shown as before. A remote caller is not told of them, in no
list, count or digest, unless it signed in and may read contact details. Nor is it told of a
question whose text is kept in a private store, unless it may see such text.

A note from a caller who may not read contact details waits for your answer where it is about
an address. On your computer the listing says `the address belongs to:` and the name. Answer
`keep it` to file the statement on that person's page, say who it is when nobody has the
address, or answer `dismiss`. **After `keep it`, whoever wrote the note can see the statement
on that page, and so whose the address is.**

- When the `uid` of such a note holds a value a rule flags, no page is looked for and none is
  made: the note stays in `raw/`. Give it another `uid`, or save it as a note of your own.
- When the statement asks not to email somebody, the question says so first and is offered
  first in the digest, one at a time. `keep it` marks that person's page `do_not_email`, with
  the reason and the date. When nobody has the address, answer with the name of the person's
  page.
- A note of your own that asks this about one address marks the page with that address as its
  name or alias, or the page whose `uid` it gives. When there is none, you get the same question.
- A note that asks this and names several addresses is one question too, whoever wrote it. It
  says how many addresses there are, and the listing says whose they are, in the order of the
  note. The request may not be about all of them ("Do not email Ann, write to Bob instead"), so
  `keep it` marks nobody: answer with the name of the page of each person who is not to be
  emailed, one name on a line. When one of the names is not a page, no page is marked and the
  question stays.
- A note with one address can be about somebody else: "Do not email Ada Quill, write to
  bo.lark@example.com instead". No page is marked when the address is only where to write to,
  or when the request names somebody other than the person of the page. You get one question
  with the note, whose the address is, and the same answers as for several addresses.
- When several pages have the name you answer with, none is marked. Answer with the uid, or with
  both as the listing writes them: `Ada Quill (aaaa0001)`.
- You are not asked when the page of each address is marked already, or when the note does not say
  clearly that the request is about one of them: an address stands in the sentence with the
  request, next to it or in a list under it, or the writer speaks of himself ("do not email me")
  or of "this address". `athenaeum drops list` has a note you are not asked about, with the reason. This does not hold for a note about one address from a caller who may
  not read contact details: you are asked about each.
- Only these requests are recognised, in English: "do not", "don't", "must not", "should not" or
  "never" before "email", "be emailed", "contact ... by email" or "be contacted by email"; "stop
  emailing"; "opted out"; and "asked" before "not to be emailed", "not to be contacted", "to
  stop receiving email", "to opt out" or "to unsubscribe". The note needs an address too. Any
  other wording or language, and a request with a name alone, marks no page and is not asked
  about: the note is compiled as text. For these, set `do_not_email: true` on the person's page
  yourself, or save the request again in one of the wordings above, with the address.
- Such an answer takes up the request alone. When the note has other text, the question says
  so, and the reply to your answer names the file that keeps the note,
  `wiki/_pending_questions_archive.md`. To file the rest, save it as a new note of your own,
  without the request.
- When such a note is also stricter than the page (see [Keep a stricter note off a looser
  page](#keep-a-stricter-note-off-a-looser-page)), the question names only its card, and an
  answer marks no page. Read the card, and set `do_not_email: true` on the person's page yourself.
- Several requests not to email one address are one question, which says how many notes ask it
  and shows each different note, frontmatter included. Other statements are one question only
  when the whole note is equal. An answer is for every note that was shown: when another note
  joins, the `fingerprint` changes, and an answer that names the older one is refused as
  `stale`. An answer without a fingerprint, or typed into the file, is for the equal notes only.
- A remote caller is not told of these questions, in no list, count or digest, unless it signed
  in (`serve.auth`) and may read contact details. It has the reply it got when it saved the note.
- The page an answer names is kept in `_attribution/answered-pages.jsonl` in the private
  location. When you chose a folder of your own as that location, git does not ignore the
  file there: keep that folder out of a public repository.
- The address of a note's sender (`correspondent_email`) is recorded only after an answer.
  When such a note was about to go to the page of somebody with another name than the sender's
  (`correspondent_name`), you are asked whose page it belongs on.
- A shape rule that finds its page by an address, or sets one, leaves such a note to the
  compile.
- Such a note that `librarian.structured_upsert` would add to a page that is there is held when
  it has a private value. It stays in `raw/`: take the value out, or file the note yourself.
- A new address or number that the model gives to the person of the page is filed in the
  contact record, with a pointer on the page.
- What you listed in `wiki/_pii-allowlist.yml` is withheld and asked about too when such a
  note brings it to a page that has a withheld value. A value you called `not private` stays
  where the page shows it already.

The note's `athenaeum_source` label says what its writer could read (`may_read`). A note that an
older version saved is treated as from somebody else when its label does not say that it is
yours. Notes of your own, and of a remote caller who may read contact details, are filed as before.

A remote caller sees another `id` for every item, `rid-` and 24 letters, made with the
store's own key. Decisions are answered on the computer that holds the knowledge folder, not
by a remote caller. There `athenaeum decisions answer` and the answer tools take this id and
the stored one. Every other command takes the stored one, which local output and the files
show. An id that a remote caller noted before the upgrade is not used: list the
queue again to get the new one. Two synced computers that do not share the key show
different ids for the same item. The key is made when a run needs it, when `athenaeum serve`
starts, or when a remote caller raises a decision. Without it the ids in a remote reply are
empty.

A capture rule that a remote caller proposes with `set_capture_rule` is listed on the
computer that holds the knowledge folder, where you approve or reject it, and for a remote
caller who signed in and has the right `manage-policy`. Any other caller gets the
same reply to every proposal, and no list, count or digest it sees changes with one. In a
store without an `access:` section nobody has that right over HTTP, the owner included, so use
`athenaeum decisions list` on that computer.

A note that is not compiled yet has values nobody has decided about. Every remote caller, also
one who may read contact details, and any caller of a server with `serve.sensitive_reads: off`,
sees the fixed text for each value a rule flags in it, in `recall` and `enumerate_entities`, and
a search looks at the note as it is shown. An address from the allowlist is covered too until the
compile. A note whose file name or `uid` holds a value is left out. A note that a rule for whole
pages sends to a private store is left out too, unless the caller may read that store; without an
`access:` section nobody over HTTP is shown one. The `uid` of a compiled page is not covered:
when it is a value, give that page another `uid`. In `relevance_policy` the same
text stands for a value in a rule, and `hash` is then null.

In every text a remote caller gets, from the queue or from a page, a word or number of 12 or
more hexadecimal digits is replaced by `[id withheld]`. That also hides harmless ones, such
as a commit, and a long number in a text the caller sent, when the reply repeats it. The uid of a page stays where it is written as one: in a link, a file name, a
field for another page or after `uid`. A search by a remote caller looks at the pages as they
are shown, so such words find nothing. Run `athenaeum reindex` after an upgrade: the
search index has to be built once more for this. Otherwise the nightly `athenaeum run` does it.
Until then a remote search takes longer, and a note saved with `remember` is not found.

A text in the queue can end in the middle of a value. What is there of the value is
withheld from a remote caller when it looks like the start of an address or a number. The
first part of an address without a dot (`canary…`) looks like any other word and is shown.

**Before you run `athenaeum decisions scrub-pii --apply`:** in the drafts in
`wiki/_pending_merges.md` it deletes each email address and phone number and keeps them nowhere,
also a public address or an order number that looks like a phone number. `athenaeum storage
lint-pii` shows the values. Copy what you need first, or list what is public in
`wiki/_pii-allowlist.yml`.

The upgrade itself does not change the files that are there. `athenaeum decisions
scrub-pii` counts the values in them, and `--apply` puts pointers in their place, except in those drafts; each
question keeps its id. It can be stopped and run again. It leaves an answered question that
was not applied yet, and text it cannot read as a question. A settled pair in
`raw/_resolved_contradictions.jsonl` loses its text instead. `athenaeum doctor` warns while
these files hold values (`queue_values`).

Values can still remain in these places:

- `wiki/_corrections_parked.json`: the address, value and note of a field correction that
  waits for its page. The nightly run that tries it again may not look up a withheld value.
- `wiki/_pending_merges.md`, in a store without a privacy rule of its own: `scrub-pii` still uses
  its older check there, which finds email addresses and phone numbers only.
- `wiki/_triage_recommendations.jsonl`: what the researcher wrote.
- `wiki/_stuck_files.json`, `wiki/_quarantine.jsonl` and `wiki/_pending_retractions.jsonl`:
  rows from before the upgrade. New rows follow the rules.
- Names of notes and files, also where another file names them.
- Answers somebody typed.
- Notes set aside in `wiki/_quarantine/`, which stay whole so that they can be put back.
  Where unread notes are held out of commits, they are held out of them too.
- Git history. Cleaning files does not clean earlier commits, and the next push sends them, also if
  nothing was pushed before.

`athenaeum doctor` does not look at the parked corrections, the recommendations, those three
files, the notes set aside or git history. It counts values in typed answers but does not warn about them. A
value the detectors do not recognise is not found anywhere.

## Values that are not kept at all

A `storage.routes` entry with `to: []` stores a field nowhere. A flagged value whose field is
stored nowhere for that page is **discarded**: it is cut before the model is asked, nothing keeps
it, nobody is asked about it, and the run summary counts it. A page the librarian writes is not
held for it; one written in another way is. One such rule is enough, also when another rule that
flags the same value keeps it, and an entry for `page_type: "*"` covers pages with no `type:` too.
In this sample `badge-number` stands for a detector your own code registers. With a name that
nobody registered, athenaeum stops and names the detectors it knows.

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

## Keep whole pages in a private store

A rule with `select` picks pages by their label or their type and keeps each of them,
whole, in one private location:

```yaml
privacy:
  labels:
    key: access
  rules:
    - name: personal-pages
      select: {label: personal}
      to: {store: private-vault}

    - name: hr-pages
      select: {page_type: hr-record}
      to: {store: private-vault}
```

| Key | Meaning |
|---|---|
| `select` | Exactly one of `label` or `page_type`. Upper and lower case make no difference. A label written as a plain `yes`, `no`, `on`, `off`, `true` or `false` is read by YAML as true or false, so a rule for `yes` also picks pages labelled `on` or `true`, and one for `no` also `off` or `false`. **The label must be at the top level of the frontmatter:** with `access: personal` inside `metadata:` a note is not picked, and gets a public page. A type counts inside `metadata:` too. |
| `to.store` | The location. It must be `sensitive: true` and outside the corpus. |
| `privacy.labels.key` | The frontmatter key that holds a page's label. Without it: `access`. |

Such a rule takes no `detectors`, and needs no `description`. A label is your own setting
that picks a rule. It does not say who may read a page, and athenaeum never changes the
label of a page because of a rule. A page that a label rule and a type rule both pick
follows the label rule, and one with two labels follows the rule that is written first; the
report names the other rule when it sends the page to another location. Two rules that send
one label, or one type, to two locations are refused.

> **Look before the first run.** The first `athenaeum run` after you add a rule moves **every**
> page the rule picks, at its end, without asking. There is no undo command. Run
> `athenaeum storage move-private` first: it shows which pages would move, which would stay
> and why, which links lead to them, and any rule that picks no page (a typing mistake,
> perhaps). It changes nothing without `--apply`. `athenaeum doctor` does not check this.

What happens to a page:

- It goes to the folder `whole-pages/` of the location, with its text, name and uid
  unchanged. A new page that a rule picks is written there from the start. If a file has its
  name there already, it gets `-2` after its name; no file is ever replaced.
- It leaves `wiki/`, `wiki/_index.md` and the search index, and its undo copies are deleted.
  **There is no undo command.** To take a page back, change the rule or the label, then move
  the file from `whole-pages/` to `wiki/` yourself. Do not leave a copy: while one is in
  `whole-pages/`, no public page with its uid is started. Refused versions of the page
  (`whole-pages/_type_rejected-<page>` and the like) and its questions in
  `whole-pages/_questions.md` stay there; delete them or move them by hand.
- If you move a page out of `wiki/` by hand instead, run `athenaeum reindex --full`
  afterwards. The next index update takes the page out of every search, but its text can stay
  in the file `wiki-index.db` until the index is built anew.
- A page that had been folded into another one is only a short stub, and its text from before
  is in the undo folder. That text is kept as `whole-pages/_folded-<page>` before the undo
  copies go. `athenaeum decisions unfold <page>` then does not restore it; it says where the
  text is, on this machine only. Copy it over the stub in `whole-pages/` to have the page whole
  again there. The file is no page: nothing finds it, and a second fold of the page gets a file
  of its own (`-2`).
- A public page that had been folded into the moved page stays a stub in `wiki/` and names the
  moved page. `athenaeum decisions unfold` does not restore it. It says so on the terminal and
  puts no question into the wiki.
- If it was ever part of a merge, its file name and uid stay in `wiki/_merge_provenance.jsonl`,
  which is public, and so does the fact that the person had a contact record, if one was merged.
- A version of it that a write check had refused (`wiki/_type_rejected/`,
  `wiki/_field_constraint_rejected/`, `wiki/_store_link_rejected/`) moves with it, as
  `whole-pages/_type_rejected-<page>` and so on.
- `read_entity` with `include_sensitive=true` shows it to a caller who may read the
  location. Without that flag the same caller learns that the page exists and is withheld,
  and whether the page itself has a do-not-email mark. Anyone else gets the answer for a uid
  that no page has, **also when the page has such a mark**. The person's contact record
  keeps its own right to read, as when the page was public: a caller who may not read the
  record is told nothing it holds, not even a do-not-email mark that is only there, or how
  many addresses there are. For a caller who may read it, the contact details are shown with
  the page when they are in the same location; otherwise the answer says how many there are.
- Links to it stay on the other pages, which can still be written. The report lists them. A
  *new* link from a public page to a private one is refused, as before. If the location also
  holds contact records, a link to a person whose own page is public is not such a link.
- A question in a queue, or a proposal to merge, that names the page goes to
  `whole-pages/_questions.md`, word for word: one with its uid or file name, one that is about
  its title or an alias, and one that quotes it or is about a value taken off it. It is not
  asked any more, and an answer you had written into it is not applied. A question that asks
  about several pages moves as one. A title that a page in `wiki/` has too does not count. A
  quote is six words in a row, or the whole text of a page or field that is shorter, in a
  question that also has the page's title, an alias, its uid or its file name. A shorter quote,
  a text of one word, or a title inside the text of a question about something else is not
  found: **such a question stays in the public queue.** The report names a queue file that still
  quotes the page when the file as a whole names it. Read the queue once after a move.
- A question that comes up later and has to name a private page, such as whose the address of a
  sender is, is asked in the public queue without a name. It has a short id, and the full
  question is under that id in `whole-pages/_questions.md`. When the location is not there, the
  full question is not kept.
- When a note gives text to a private page, every question it raises is asked that way, also one
  about a public page: the question can quote the note. This works only for people and things the
  model recognised in the note. Somebody it missed can still be named in a question.

About a move, the run's log has counts only and names the file with the full report: the pages, the links and
the records that still quote a page. The file is on this machine, outside the store.

What stays behind:

- **Earlier commits.** If the wiki is in a git repository, commits made before the move
  still hold the page, and so does every copy they were pushed to. The next push sends them, also
  if nothing was pushed before. The report says so, or
  that git could not say. Nothing here changes commits.
- **Records and notes.** Run records in `wiki/` (files such as `_drops.jsonl`) that quote the
  page are listed by the report and not rewritten. Raw notes under `raw/` are not looked at.
- **Pages that cannot move** are listed with the reason: the location is read-only, is on a
  disk that is not connected or is inside `wiki/` or `raw/`; the page has no `uid`; its
  frontmatter cannot be read; `whole-pages/` already holds another version of it, for
  example after a sync; or the file is in a folder of `wiki/`, has a name that starts with a
  dot, or is a link to a file elsewhere. They stay public until you act.
- **Pages in other searchable stores.** Only pages of `wiki/` move.

A location inside the knowledge folder is committed and pushed with the rest. A location
outside it is not: another machine then sees the page leave `wiki/`, and does not have it.

A later note about a page that has moved does not change the page, and does not start a second
one: the note stays in `raw/`. A note with the page's `uid` in its frontmatter is recognised
without a model call. Any other is recognised by the name or alias the model reads in it, which
takes model calls. After three tries a note is left until you change it. A note that also changed
a public page is left after the first, so its text is not added there twice. **If you edit that
note it is tried again, and adds its public text again.** Add its private part to the private page
yourself and delete the note. `athenaeum doctor` counts the notes that are left, in live and batch
mode. A note sent out in a batch before the page moved is asked about again when it may be about
that page. A note that calls the page's subject by a name the page does not have can start a new
public page. A merge or a correction that would start a public copy is refused. With such pages,
or a rule for them, a merge that makes a new page with a `uid` can be approved only by someone who
may read every private location: anyone else gets one and the same refusal, whether there is a
private page with that `uid` or not. Someone who may add notes or approve merges can still notice
that no public page appears for a name or `uid`, and guess that there is a private one.

athenaeum does not commit a note in `raw/` that a rule may pick:

- With a rule for a label: a note with that label, and a note with no label.
- With a rule for a page type: a note with that `type:`, and a note with none.

A note with a label or a type that no rule picks is committed as usual, before athenaeum knows
which page it is about, also when that page turns out to be in the private store. A note that
is not committed is deleted once it is compiled, as every note is, and is then in no commit:
you can bring it back only within `librarian.undo_window_days`.
`librarian.hold_unscreened_raw: false` turns all of this off. A note that is stricter than
`unlabelled` under a label order (below) stays uncommitted either way.

### Records in the wiki

The files athenaeum writes about its own work, such as `wiki/_drops.jsonl`, are part of the wiki and
are committed with it. They do not name or quote a note that belongs, or may belong, in a private
place. That is each note that is not committed by the list above, for a rule, a `storage.routes`
entry or a `storage.mapping` entry that keeps whole pages elsewhere, and each one stricter than
`unlabelled` under a label order. It is also each note that gave text to a page in a private place,
whatever the note says of itself. Only the machine that made the page knows that, until its cache is
cleared.

- The drop ledger has an id such as `withheld-note:` and 24 letters in the place of the file name,
  and no text. So have the lists of slow notes, of shape rules and of adapters.
- `wiki/_deferred_work.md` counts such notes and does not name them.
- The lists of stuck, slow and refused notes keep them in the cache of this machine. So does the
  list of corrections that wait for a page nobody found yet.
- A question about files that no run takes, such as a `.txt` file, has an id for each such file and
  only the first folder of its path. `athenaeum intake unrecognised` lists the names on this
  machine, with the ids.
- A shape rule that athenaeum proposes is drafted from the names of the fields of such notes,
  without what the fields say.
- `athenaeum storage migrate` moves the lists of versions up to 0.32.0 into the wiki in the same way.
  What it leaves out stays in the cache. A row whose note is gone counts as one that may belong in a
  private place, unless the row itself shows the note's type and label.

On this machine, while the copy for undo is kept (`librarian.undo_window_days`), `athenaeum drops
restore` takes the id or the file name, and `athenaeum drops list --include-sensitive` shows the
name and the start of the text. After that, or on another computer, or when the cache was cleared,
such a dropped note can only be found in a backup of yours: the ledger has no part of its text. The
key for the ids is in the cache too. When it is lost or damaged, a new one is made, and the ids in
earlier rows lead to no note any more. For a damaged key the log says so.

`athenaeum doctor` counts the rows of `wiki/_drops.jsonl` that do name or quote such a note,
because they were written by an earlier version or before the rule was set. Delete those lines if
you do not want them in the wiki. Earlier commits keep them, and so does every copy they were
pushed to.

A question is different: it has to say what it is about. One from a note without a label or a type
can quote the note, unless the note also gave text to a private page.

### Memory files

Memory files under `raw/auto-memory/` are different, because what they say goes into pages that
have no `uid` and that no rule moves:

- A memory file that a rule picks, by its label or its type, is compiled into no page. It stays
  in `raw/`, is not committed, and `athenaeum doctor` counts it, and names those whose
  frontmatter cannot be read. `recall` still finds the file
  itself for someone who may read the private location, and for nobody else. The same goes for a
  note that waits in `raw/`. One without a label is found by everybody who may use `recall`, until
  a run finds that it is about a page in a private location, or needs one that is away: from then
  on, only by those who may read every private location. What runs find out is kept in the cache
  folder of the machine. Until a run has finished there, only those who may read every private
  location find any waiting note. A server that uses a cache folder of its own never shows them
  to anybody else. All this holds with only a rule for a label too. Once a run has found that a
  note is about a private page, a later try that fails for another reason does not change that:
  the note stays hidden until it is compiled, or until you change it and it is tried again. A
  list that is damaged counts as none.
- So that a server that has just started does not read every raw file, building or refreshing
  the search index saves, in the cache folder, which private locations each raw file belongs in.
  A file that changed since, and every file after a change of these settings, is read again.
- The label must be at the top level of the file: `access:` inside `metadata:` is not seen.
- Blank lines, a byte order mark or an HTML comment before the frontmatter do not matter. When the
  frontmatter of a note cannot be read, its label is not known: while a rule selects pages by
  label, no page is made of the note, it stays in `raw/`, outside commits, and
  `athenaeum doctor` names it. A memory file is treated in the same way. A note that starts with
  a line of `---` is text, unless what follows names `type:`, `access:` or `metadata:`, or is
  closed by a second line and starts with a field: then it is held if it cannot be read.
- A rule for `page_type: reference`, `project`, `user` or `feedback` also keeps every memory file
  of that kind out of `wiki/`.
- Every other memory file, also one without a label, is compiled and committed as without the
  rule.
- **A memory page that was written before you added the rule stays public**, with what it says
  and its name, which can come from the name of such a file. The files that no rule picks can
  get a new page beside it. `athenaeum storage move-private` (a dry run without `--apply`) and
  `athenaeum doctor` count and name these pages. Neither moves nor deletes one. Look at each
  page. If it should not be public, copy what you want to keep, then delete it: text from a file
  that is gone from `raw/` is not made again.
- A page is listed when a file it names as a source is picked, as the file is now in `raw/` or
  as a copy kept for undo has it. A file that is gone from `raw/` is also picked when a rule
  picks the kind its name starts with.
- A second list has the pages where nobody can tell: a source file is gone and no copy for undo
  is left (`librarian.undo_window_days`), or the page has text that no version of the file at
  hand says, or the page names no source file. Look at these too. A file of which only the
  label or type was changed is judged by what it says now.
- The list of memory groups that athenaeum commits, `raw/_librarian-clusters.jsonl`, does not
  name such a file. After you add a rule, the next run takes it out. A file that was removed
  from `raw/` because its page has all it says can no longer be asked for its label: its name
  goes when the list is next made from all files (`librarian.full_compile_every_days`). Older
  copies of the list (`raw/_librarian-clusters-<time>.jsonl`) and earlier commits still name
  both.
- The list `MEMORY.md` in such a folder has no label and is not committed while there is such a
  rule.

A page that is private as a whole keeps the email addresses and phone numbers in its text and
its fields. They are not set aside on contact records, and neither the model nor you are asked
about them. The whole page is shown only to a caller who may read the location. A value that was
taken off the page while it was public stays behind its pointer, and a question about it leaves
the queue with the page. When you take the page back into `wiki/`, you are asked again.

`athenaeum owner set` labels your own page `personal`. If a rule picks that label, the page is
made in the private location. Once it is there, the command records a new alias in
`athenaeum.yaml` only.

When you remove a rule, its pages stay where they are and can still be read. The notes and
memory files that waited in `raw/` are compiled and committed at the next run.

If the location is on a disk that is not connected, this machine still knows which pages are
there, and a note for one of them waits in `raw/`. So does a new page that belongs there, also
while the location is read-only. Such a
note is tried again after an hour, then after longer pauses, up to 20 hours, so after the disk is
back it can take that long until it is compiled. Until then nothing of the note is written, also not
what it says about public pages. `athenaeum doctor` counts the notes that wait.

The list is made at the end of each run and holds no names, only hashes. It is in athenaeum's
cache directory, in `storage_moves/`. If you clear the cache while the location is away, this
machine no longer knows which pages are there. As long as something else says that the location
held something, every note with a `uid` that no page here has then waits. **Without such a sign a
note can start a public page for one of them.** The next run with the location connected makes the
list again. When the list is damaged,
cannot be read, or something that is no regular file stands in its place, notes wait until every
location your rules name is there. When you have deleted the folder
`whole-pages/` for good, make an empty one, or those notes wait for ever. When the whole folder of
the location is missing or empty, nothing at all is written there; after you emptied or moved it on
purpose, run [`athenaeum storage forget-location <name>`](../reference/cli.md#athenaeum-storage-forget-location). Another machine that
never had the location has no such list.

If a run is stopped in the middle of a move, the next one finishes it, and one copy is left.
Until then the page can be in both places.

`select: {page_type: auto-memory}` is refused: those pages are built again from their notes.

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

`order`, `unlabelled` and `private_part` go together; with `key` alone this rule
is off, and the key only names the label for rules with `select: {label: ...}`. A label selects a rule. It is not access control.

A note joins a page only when the page's label is at least as strict as the
note's. A note whose label cannot be told counts as the strictest, and a page
whose label cannot be told takes no note.

A label is what stands under the key at the top level of the frontmatter a note
or page opens with, or of the records of a structured note: an array, one
object, or an object to a line, with comment lines before them passed over. With
several records the strictest counts. Invisible characters are dropped before
reading. The same key under `metadata:` counts as a label too, as `metadata.type`
counts as a type; with both, the stricter one. A label cannot be told when it is not in `order`, or when the opening
frontmatter block cannot be read, has the key twice, is followed directly by a
second block, or writes the key in another case, or when the key is in a block
below a heading. Blank lines and comments of HTML before the block do not matter.

A block that is a sentence, a list or a number is the note's own text and carries
no label. It cannot be told when a line in it begins with the key, also indented,
quoted or in a list.

Everything else is text, however much it looks like a label: a line in the body,
a key nested under any other key than `metadata`, a block in a code fence, TOML frontmatter, and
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
a note set aside. `athenaeum doctor` counts the notes waiting for it. A page that
will not take the line is another matter: the note is tried a few times and then
set aside like any note that keeps failing, and `doctor` says so. A question such a
note raises is listed only for a caller who may read `private_part.store`, and the
queue file and the drop ledger call the note by its card. Over HTTP that right is
the one a grant declared in the private location gives, the owner's too: without
such a grant there, nobody is told over HTTP that these questions exist. A page
that cannot be written because of a file error gets its own line in `doctor` and
is tried a few times in the same way; a full or read-only disk is waited out. A note set aside stays set aside when the page is writable again: edit the note to have it tried. `athenaeum drops restore` takes the card's name or the note's own, and needs the card to be readable. An answer to a question about a stricter note is never re-submitted as a new note: the question is held until you put the change on the page yourself and mark it `waived`, and `dismiss` closes it. The text of an answer is stored in `wiki/_pending_questions.md`, `raw/answers/` and the archive of questions, not in the private location, so a secret does not belong in an answer. A question names the page it is about by its title in `wiki/_pending_questions.md`, also when that page is confidential. A page
whose label, or a note whose label, changes while the note is compiled is not
written; the next run decides again.

A page that a rule with `select` picks is private as a whole, so that rule comes
first: a new page made from a stricter note gets the note's label, goes to the
rule's location with all its text, and no card is made. An existing public page
with a looser label gets the card and the pointer.

`recall` and the listing of entities also find raw files. One that stays in
`raw/` because it is stricter than `unlabelled`, because its label cannot be
told, or because it waits for the private location, is shown only to a caller who
may read `private_part.store`. Where a rule with `select` picks the file, that
rule's location decides instead.

A note stricter than `unlabelled` is not committed in `raw/`. This does not
follow `librarian.hold_unscreened_raw`: that switch is about values not yet
screened, and a label rule is your own wish. With the switch off, stricter notes
are still held and other raw files are committed. Such a note that runs over a
per-file bound is not quarantined, which would move it under `wiki/`: it stays
in `raw/` and, after a model-call or time bound, is tried again a week later.
Of a note too large to take in, only the frontmatter is read for its label (the
records, for a structured note); an ordinary one is quarantined as before.

The card is a file in the private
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
  its wording and date go to the card. Not one from a caller who may not read
  contact details: its address is not looked up, so you get a question that names
  the card. Read the card and mark the page yourself.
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

A split of a large page writes no name of a sub-page or shared page on a public page when that
page goes to a private location. The record of recompile plans, `wiki/_page_recompiles.jsonl`,
is written before the type of a new page is known, so it still holds the name, description and
file path of such a page: search it for them. Rows that pages have already are not removed.
`athenaeum status --scan` counts and
lists the pages whose `related:` names a page in a private place; take the row out by hand, and
look for the name in the page's text too. `athenaeum storage store-link-lint` does not report them.

A large page that itself belongs in a private location is not split. The nightly run says in one
line how many there are, and `athenaeum recompile candidates` names them.

## The shipped rule

athenaeum ships one rule, `contact-details`, whose detectors are `email`, `phone`
and `street-address`. It changes nothing about where contact details are placed
today: that is still `storage.mapping.pii`, `access.contact_details` and your
`storage.routes`. While a sensitivity class routes values by pattern (for example
`access.contact_details: {protect: <surface>}` with `access.version: 2`), the rule does not act on what that class finds;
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

A compile then leaves email addresses and phone numbers on the page, and
`athenaeum doctor` warns. `athenaeum privacy scrub` still takes them off when you run it.

## Routing by sensitivity class is deprecated

A `storage.routes` entry with `sensitivity_class` (with
`sensitivity.routing.enabled`) still routes as before. athenaeum now logs a warning
that names the class and prints a rule to use instead, and `athenaeum doctor` shows
the same. From 0.42.0, routing values on a pattern match is refused.

**Add the rule before you remove the class route.** The printed rule covers the places the route
covers: the text and the fields of pages, raw notes, and the lists of questions and merges. It does
so only once it stands in `privacy: rules:` or `privacy-rules/`; the rule that ships does not do it
by itself. Three things are different:

- A class route takes the value out of a raw note and commits the rest. With a rule the whole
  note stays out of git; see [Raw notes in git](#raw-notes-in-git).
- A rule asks the librarian whether a value is private, and leaves one that is not. A class route
  takes every value its pattern finds.
- For an unclear value you get a question, and for a class route you did not.

`in:` applies to the named frontmatter field.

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
