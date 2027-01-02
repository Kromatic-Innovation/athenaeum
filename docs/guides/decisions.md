**Reference:** [conflicts](../modules/conflicts.md) · [corrections](../modules/corrections.md)

# Answering pending decisions

When the pipeline can't confidently resolve a conflict between an incoming
observation and the existing wiki, it doesn't guess — it escalates to a
human decision queue. This guide is about clearing that queue.

## I want to see what's waiting for a decision

```bash
athenaeum decisions count            # "7 decisions pending (3 questions, 4 merges; oldest 30d)"
#   with more: "1 decision pending (0 questions, 1 merge); 2 more cannot be answered yet; oldest pending 30d"
athenaeum decisions list --json      # the whole queue, each tagged type, oldest first; held answers last
athenaeum decisions next             # the single oldest decision
```

A held item is an answer that was recorded but could not be carried out. It is
listed last with its reason and is counted as held, not pending. A fold held
because it would drop values is listed once, as its merge proposal, which you
can still reject.

A direction question records what each page said when it was asked, and an
answer is applied only while the pages still say it. A question that was already
open when this was introduced is given that record at the next
`athenaeum ingest-answers` pass, so its answer is about the pages as they read
from that pass on, including any change made since it was queued. An answer
given before that pass is refused.

Where this is unsure it asks again. An answer given in the same second as the
question was put again, or stamped earlier by a host whose clock is behind, is
refused. A change of accent, bold or an HTML comment on a page counts as a
change.

An answer changes only the files a question may change: the Markdown pages and
notes of the store's wikis, declared surfaces, raw folders and intake roots, as
discovery reads them. A question that names another file is held with the reason;
change `held` to `waived` on that line to archive it without a write. A declared
surface is trusted as a whole, so if its folder contains another athenaeum store,
questions in this store can change that store's pages too.

To see only what is worth your attention right now, ask for the digest:

```bash
athenaeum decisions digest           # "3 decisions need you — 2 audits, 1 merge"
athenaeum decisions digest --json    # the same, machine-readable
```

The digest counts everything pending and held, offers at most four decisions
at a time (`decisions.digest_batch_size`), and never offers a held decision or
one of a type that cannot yet be answered (those are counted as
`unanswerable_total`). A merge
whose source files cannot be read, or are named only by identifiers and have no
text, is not offered either: it is counted in `not_offered_total`, named in the
headline and in `decisions count`, and `decisions list` prints why. Per-type daily caps in `decisions.surface_caps` (audit
items default to three a day) limit what is offered, never what you may answer;
a cap is spent by that type's answers today. Its `digest_id` changes only when
the offered decisions change, so a host can notify only on change. The MCP tool
`queue_digest` returns the same digest.

### I want a push when something needs me

Push is off by default; the digest above is a poll. To be told, add a
`notify.yaml` to your per-user config directory (`$XDG_CONFIG_HOME/athenaeum/`,
which is `.config/athenaeum/` under your home directory when the variable is
unset). The nightly run then runs your command with the digest JSON on stdin:

```yaml
decisions:
  attention: push            # poll (default) | push | both
  notify:
    trigger: digest_change   # digest_change | daily | both
    daily_at: "09:00"        # local time, used by daily and both
    quiet_hours: "22:00-08:00"
    min_interval_minutes: 120
    payload: full            # full | counts (counts drops each item's summary)
    channels:
      - kind: command
        argv: ["/path/to/notify-script"]
```

Athenaeum ships only the `command` notifier; a phone push, chat message or
email is a script you own. The argv runs directly, never through a shell. The
payload is the digest only, never page bodies; use `payload: counts` if your
channel leaves the machine. A send is skipped when `digest_id` is unchanged
(`digest_change`), inside quiet hours (it is deferred, not dropped), or within
`min_interval_minutes` of the last attempt. A failing command is logged and not
retried for at least 15 minutes. These settings are read only from your
per-user file: a `decisions.notify` block in a knowledge directory's `athenaeum.yaml`
is refused with a warning and never run, because a shared knowledge directory must
not be able to run commands on your machine.

`athenaeum decisions` unifies the human-decision queues Athenaeum
accumulates, so there's one place to look. The two largest are **questions**
(contradiction detector) and **merges** (resolver merge proposals); the others,
such as `coordinate`, `audit` and `confirmation` items, are listed with them.
Each merge item is rendered as an answerable question: the source pages
are named by their frontmatter `name:` (not the uuid-slug) with a
one-line gist each, because cosine topic-similarity alone doesn't tell you
whether two pages *should* merge.

**`athenaeum merges` and `athenaeum questions` were removed in 0.24.0** in
favor of this unified surface; see [Upgrading](upgrading.md) for the
command-by-command mapping. The merge queue's maintenance-only modes
(`revalidate`, `recompare`, `scrub-pii`, `propose-fold`, `provenance`) live
here too, as `athenaeum decisions revalidate` / `recompare` / `scrub-pii` /
`propose-fold` / `provenance`. `athenaeum decisions
migrate` additionally materializes every
pending-merge and pending-question record (resolved and unresolved) into a
persisted unified-schema file (`wiki/_decisions_queue.jsonl`) alongside the
two legacy sidecar files, with every id and disposition carried over unchanged —
useful for anything that wants to read the whole queue in one shape without
re-deriving it from two different file formats.

## Letting the triage lane work through the queue

`athenaeum triage run` walks the queue once and looks at the items that need judgement.
Items that need your authority are always left to you. Two researchers can look at an item:

- **The default researcher** makes no model call. It answers a `coordinate` item whose
  pages already carry every value that is asked for, by repeating those values, and leaves
  everything else.
- **The page reader** is off by default. It reads the pages an item names with a model and
  **recommends** an answer to a `merge`, `question` or `coordinate` item. You still decide,
  unless you let it settle two narrow kinds of item.

| Question | Where |
|---|---|
| How do I turn it on? | [Turning on the page reader](#turning-on-the-page-reader) |
| What does it cost? | [What the page reader costs](#what-the-page-reader-costs) |
| What may it answer alone? | [Letting triage settle an item without you](#letting-triage-settle-an-item-without-you): nothing by default |
| How is agreement with me measured? | [Measuring how often the page reader agrees with you](#measuring-how-often-the-page-reader-agrees-with-you) |
| How do I reverse an answer? | [Taking back an answer that triage gave](#taking-back-an-answer-that-triage-gave) |

An answer that triage gives reaches the pages at the next `athenaeum ingest-answers`. A
`coordinate` answer re-runs the comparator there. Triage never answers a `question` item or
an `audit` item, and answers a `merge` item only with the
[approval of a small merge](#approving-small-merges-without-you).

### What a recommendation holds

A recommendation is a value, a confidence band (`high`, `medium` or `low`), a rationale
and quotes from the pages it rests on.

- `decisions list` and `decisions review` show a recommendation, and the digest
  offers items with none, or a `low` one, first. A `--with-proposal` view of a
  question that carries a proposed resolution does not show it.
- Storing one changes the item's fingerprint, so list the item again before
  answering it. A later listing does not change it again.
- While an answer that could still apply is waiting, nothing is stored or
  withdrawn. An answer file `ingest-answers` would refuse does not count.
- It is withdrawn on the next `triage run` after the item or a page it rests on
  changes. Renaming an entity rewrites its page, so it counts as a change.
- No page text is stored. A quote is kept as a position in the page plus the
  page's content hash, and is read from the live page when listed; a changed,
  folded or removed page shows no quote. A quote that is not verbatim page text
  is dropped. The value and rationale are the researcher's own words and are
  kept in `wiki/_decision_presentations.jsonl` and
  `wiki/_triage_recommendations.jsonl`. What each option does is not read from these
  files: athenaeum writes it, beside the word of the option (`[approve]`).

A researcher may also **decline**: it looked and will not recommend. The
decline is kept in `wiki/_triage_recommendations.jsonl` as a short reason code
and the pages it read, is shown nowhere, and counts the item as escalated. A
reason that is not a lowercase code is stored as `other`. A researcher that
returns nothing at all stores nothing.

A stored recommendation or decline is reused until the item, a page it rests
on, or the researcher's version changes. Each new row also records the kind of
item (such as `merge` or `question-contradiction`), the class of the answer
(such as `reject`, `supersedes` or `apart`) and that version. Older rows read
with these empty.

### Turning on the page reader

Set the researcher in `athenaeum.yaml`:

```yaml
triage:
  researcher: page-reader    # default: deterministic
  max_items_per_run: 50      # default
  max_usd_per_run: 1.00      # default
```

`athenaeum triage run --researcher page-reader` turns it on for one run, and
`--limit N` replaces the item limit. `--dry-run` calls no model and says how many
items would be read, so `--dry-run --researcher page-reader` previews a run.

**What it reads.** The default researcher still goes first, and the model is
asked only about what it leaves: `merge`, `coordinate` and `question` items. It
never sees an item that needs your authority, one set aside for a scheduled
review, or an `audit` item. An item with a page that is gone, retired, marked as
personal data or otherwise unusable is declined without a model call. The page
text is sent to the provider as fenced data.

**What the report says.** Items read, recommended, declined, failed, resolved
and not reached, and the cost. An item not reached because of a limit stores
nothing and is read by the next run. A failed call, an empty reply or a reply
that is not valid counts as a failure for that item, stores nothing and is tried
again next run.

**When it runs.** Only when you run `athenaeum triage run`, not from the nightly
run. A change of model or prompt makes its stored results stale.

### What the page reader costs

Up to one model call per item. The model is the `triage` knob
(`models.triage` or `ATHENAEUM_TRIAGE_MODEL`). It defaults to `claude-sonnet-5`
and does not follow `models.write`. The limits `triage.max_items_per_run` and
`triage.max_usd_per_run` are checked before each call, so a run can pass the
dollar limit by the cost of one call. The usual per-run and per-day
[spend limits](../reference/configuration.md) apply too. With `claude-cli`,
which bills nothing, the dollar limit counts what the same tokens would cost at
API prices. Each run that calls a model writes one spend-ledger row with run
type `triage`. A model with no price, or no usable client, means the run says so
and uses the default researcher.

### Measuring how often the page reader agrees with you

Before an agent may settle a kind of item without you, its recommendations have
to match your own answers: at least 95% of at least 40 answers for that kind of
item. Two commands measure that.

```bash
athenaeum triage labels --snapshot old-copy --out labels.jsonl
# read labels.jsonl and delete the lines that do not belong
athenaeum triage measure --snapshot old-copy --labels labels.jsonl
athenaeum triage report
```

**Why a snapshot is needed.** The pages change after you answer: a folded page
says what the answer was. So the page reader is shown the pages as they were
before, in an earlier copy of the whole store in which the items are still open.
A checkout of an older commit or a backup will do. Take one from shortly before
you gave the answers: a page edited in between is judged as it was, and the tool
cannot tell. The copy must lie outside the live store. It is opened read-only,
nothing in it changes, and no page outside it is read. The model and the limits
come from the live store's settings, not from the copy's. If the copy's own
`athenaeum.yaml` names a page folder outside the copy, remove that entry first.

**The labels file** has one line per item that is open in the copy and that a
person has answered in the live store since: the item id, the kind, your answer,
when you gave it, whether the record names a person, and the channel it came
through, such as `cli/tty`. It calls no model. An answer recorded as an agent's,
or as given by an unknown answerer, is never listed. Neither is one that came
through a tool, such as the MCP server, unless its record names a person: an
agent holds that tool, so nothing shows that you decided. The command counts
these. Nor is an item where it is not certain which answer was applied, or
whose question has changed since the copy; the command counts those.

**Reading and pruning the file is your job.** `decisions answer`, `decisions
review` and the bundled resolve-decisions skill record no answerer, so an answer
an agent gave there looks like yours, whatever the channel says. Delete every line that you did not decide yourself, that you
decided after an agent suggested the answer, or that you have since taken back
with `decisions unfold` or `decisions challenge-coordinate`. Every line you
leave counts as your own judgement. You can delete lines but not add or change
them: a line that does not match the live store's own record is refused and
counted. The file holds your answers, so only you can read it; delete it when
you are done.

**What `measure` does.** It asks the page reader about each item, under the same
limits, spend ledger and prompt as `triage run`, and stores one row per item in
`wiki/_triage_agreement.jsonl`. A run stopped by a limit goes on when you repeat
it, and an item already measured with the same version is not paid for again. The
version covers the model, the prompt, the provider, the thinking and token
settings and the other settings that shape an answer. The ledger holds ids, kinds, classes, versions, flags and dates, and no
text.

**What was not measured is shown.** `measure` says how many of the store's own
answers were deleted from the file, and `triage report` how many are not measured
yet and how many were left out, per kind. A figure from a run that stopped early,
or from a pruned file, is only as good as the answers it covers.

**How answers are compared.** By the class of the answer and, where a class
leaves the choice open, by the choice too: `A supersedes B` does not agree with
`B supersedes A`, nor one page or value with another. For a `coordinate` item,
both answers must find the same pages the same, or different, in every dimension
of every pair, and outside `subject` the values must match too, whatever their
case and spacing. A free-text question is never scored.

**What counts toward the bar.** Answers from a labels file that you gave before
any recommendation existed, and overturned audits, which are disagreements. An
answer given after a recommendation was stored is marked as seen before
answering. It never counts as agreement, and counts as a disagreement when it
differs. A confirmed audit is reported and does not count. Each item counts once.
The figures are kept apart by version, kind, class of the recommended
answer and confidence, and for merges also for small and safe ones alone: at most
three live pages, with no email address or phone number on the pages or in the
draft, no page marked as personal data, no lost value and no source left out.
Other personal data is not looked for.

The ledger is a plain file. Anyone who can write to the store can add rows to it,
so the figures are only as trustworthy as those who can write there.

`triage report` shows all of this, also with `--json`. `triage.min_agreement` and
`triage.min_answers` raise the bar; a value below the default is raised to it.
The bar decides whether triage may
[settle an item without you](#letting-triage-settle-an-item-without-you).

**Measuring again does not improve a figure.** Every setting in the version starts
a new figure. An answer that another version was measured on first does not count
as agreement with the new one, though a disagreement does. The report shows the
results of every version it has seen, and how many agreements it leaves out for
this reason. If you have looked at both results and want the new version to count
those answers, accept it by name:

```bash
athenaeum triage accept-version page-reader:0123456789ab:model-name
```

It shows the results again, asks you to type the name, and needs a terminal. It
covers what is measured so far, and nothing measured later.

**Agreements that were withdrawn.** When the answer behind an agreement no longer
stands, because you answered again or it turned out not to have been applied, the
agreement is withdrawn for good. The report says how many, and why.

**An overturned audit that does not say what it was about** keeps every bar unmet,
because it could belong to any figure. Samples from before the kind and the
version were recorded are like that. The report names each one. Say what it was
about with:

```bash
athenaeum triage place-audit <audit id> --kind coordinate --researcher <version>
```

It then counts as a disagreement with that researcher for that kind of item. What
the sample itself says cannot be changed. The command needs a terminal. Do not
edit `wiki/_calibration.jsonl` by hand.

### Letting triage settle an item without you

Off by default. With the page reader on and measured, you can list the kinds of
item it may settle by itself:

```yaml
triage:
  researcher: page-reader
  auto_settle: [coordinate]    # default: empty; or [coordinate, merge]
```

Only `coordinate` and [`merge`](#approving-small-merges-without-you) can be listed. Any
other kind stops the run with a message. `triage run` then submits a recommendation of
the page reader, instead of only storing it, when all of this holds for that item at that
moment (for a merge, the first and the fifth point are replaced by what is said there):

- The answer says that the pages of every pair are about different things
  (`apart`), and every value in it keeps them apart. Values that differ only in case,
  spacing, punctuation or accents written another way count as the same, and an empty
  value, a list or a word such as `unknown` as none. An answer that gives two pages of
  the item the same subject is never settled, because the pages could later be compared
  as duplicates and folded.
- The confidence is `high`.
- The measured agreement for this kind, class, confidence and version meets the
  bar, counted from the ledger for each item.
- Fewer than two triage answers were overturned in the last quarter, of whatever
  kind.
- The answer only adds values and replaces none, to pages that have a `uid` and are
  not marked as personal data.
- The item and its pages have not changed since they were read, you have not
  answered it, triage has not settled it before, and nobody has taken back an
  answer about the pair.

Otherwise the recommendation is stored for you, as before. The run says once for
each listed kind when it cannot be settled now, with the reason and the counts, how many
items of each kind it settled, and how many it left to you and why. `--dry-run` shows what would be settled.

The default researcher does not need the bar. It makes no judgement: it only
repeats values that both pages already carry. Triage works its answer out again
rather than trust another researcher that claims to pass it on. An answer from any
other researcher that is plugged in has to meet the conditions above.

**Applying it.** A settled answer is an ordinary answer file, recorded as given by
the agent `athenaeum-triage`. `ingest-answers` checks the conditions again before it
writes. So the answer is not applied if the agreement has fallen since, a second
answer was overturned, you took the kind off the list, a page changed, or you
answered the item yourself. Your answer always goes first, whichever is newer, also
when its file cannot be read. The item then stays open for you, and triage does not
try it a second time. If an answer about several pairs has to stop half way, the pairs
already written are taken back.

**When agreement falls, it stops by itself.** So does a change of the model, the
prompt or any other setting in the version, until the new version is measured.
You change no setting for that.

**Checking what it did.** Each settled answer is offered to the
[audit sampler](#reviewing-a-sampled-triage-answer). Until you have confirmed the
sample of an answer, none of its pages is folded or superseded without a person,
not by an automatic merge and not by an agent's answer. You can always do it
yourself, and the page you keep is then held as well, because it takes on the
values. That is recorded before the fold; if it cannot be, nothing is folded and the
proposal waits. If a ledger behind this is damaged, `ingest-answers` names the
file and the line, says how to repair it, and ends with exit code 1. `triage report` lists the held pages, with the answer and since when.

Until you have confirmed 20 answers of a kind, every settled answer comes back to
you as an audit item; after that, a share does
(`librarian.audit_sample_rate_agent_triage`). `triage.confirm_first` raises the 20
and cannot lower it. Confirm an answer that was not sampled with:

```bash
athenaeum triage confirm-settled <answer id>
```

It shows what the answer says and needs a terminal. It does not lift an overturn:
[take such an answer back](#taking-back-an-answer-that-triage-gave) instead.
Settled answers never count as your own answers in the agreement figures.

#### Approving small merges without you

With `merge` in `triage.auto_settle`, triage may approve a small merge. It is the only
answer to a merge it ever gives: a rejection, `attach-as-subpage`, `already-merged` and an
approval that gives up a value stay recommendations. The conditions above hold here too,
except the two about the values of a `coordinate` answer. Instead, the merge has to be
small and safe, which is decided exactly as in the
[agreement figures](#measuring-how-often-the-page-reader-agrees-with-you):

- at most three pages in all, the one they are folded into included, every one of them
  live and none left out of the item;
- no email address or phone number on the pages or in the draft, and no page marked as
  personal data. Other personal data is not looked for;
- the merged page loses no value.

And, so that it can be undone:

- it folds the pages into one that exists. A merge that writes a new page is left to you;
- each page has a `uid` of its own, and no contact record outside the wiki;
- no other unconfirmed answer of triage is about one of the pages, and you have not
  unfolded a merge of two of them.

The bar is counted over approvals of small and safe merges alone. How often the page
reader agrees with you on rejections, or on larger merges, does not help.

The pages are checked before the approval is submitted and again just before it is
applied. If one was edited in between, the merge stays open for you. Until you answer it,
its pages are held from automatic folds. Your own answer to the merge goes first and
frees them.

To undo such a merge, see
[Taking back an answer that triage gave](#taking-back-an-answer-that-triage-gave).
To stop approving merges, take `merge` out of `triage.auto_settle`; approvals that wait
are then not applied.

An approval by any agent, or by an answerer whose kind is not known, is recorded as not
given by a person (`auto_applied` in `athenaeum decisions provenance`). A fold that only a
person may widen, for example of two pages with different subjects, is refused to it and
stays in the queue for you.

### Reviewing a sampled triage answer

A share of the answers the lane submits comes back to you as an `audit` item
(`librarian.audit_sample_rate_agent_triage`). Answer it with one of two words:
`confirm` if the answer was right, `overturn` if it was wrong. Case and
surrounding space are ignored; any other text is refused with
`invalid_audit_verdict` and the item stays open.

```bash
athenaeum decisions answer --id <id> --type audit --answer '{"verdict": "confirm"}'
athenaeum calibration review --id <id> --verdict overturn
```

`decisions review` offers the same two choices. An agent's answer is stored as a
recommendation, not a review. An overturn is counted but does not undo the
applied answer: [take it back](#taking-back-an-answer-that-triage-gave) as well.
The item names the pages the answer was about that are still on disk.

`athenaeum triage report` shows sampled, reviewed and overturned in total and
for each kind of item; a sample with no recorded kind counts as `unknown`. Two
overturns in a quarter are flagged there, and stop triage from
[settling anything without you](#letting-triage-settle-an-item-without-you).

Audit items from other sources are answered differently: there, only the item's
own verdict confirms.

### Taking back an answer that triage gave

**A `coordinate` answer that triage settled** is challenged:

```bash
athenaeum decisions challenge-coordinate <item id>
```

[I want to take back an answer about where a page belongs](#i-want-to-take-back-an-answer-about-where-a-page-belongs)
says what the command does and what can be left. Run it on the machine that applied the
answer: the record of what was written can be read only there. It is done when the command ends with exit code 0: nothing of the
answer is left, and its pages may be folded automatically again. If anything is left,
for example a field somebody has changed since, the command names it, ends with exit
code 1, and the pages stay protected; run it again once that is settled. If a page of
the answer was folded, the page that was kept counts instead: the command names each
value of the answer it still has, also where the fold kept one as an alias. Once you
have removed or replaced those, run it again and the page is free. A kept page that is
not found keeps the hold. Before the answer is applied, the command cancels it.

A challenge puts back every field and the text of a page, not the bytes of its
frontmatter: comments, quotes and the layout may differ, as after any change
athenaeum makes to a page. The answer you take back counts as a disagreement in the
agreement figures. Triage leaves the question about that pair to you from then on.

An answer of the default researcher is challenged with the same command. It only repeated
values that the pages already had, so a wrong value stays: correct the page as well.

**A merge that triage approved** is unfolded, one folded page at a time:

```bash
athenaeum decisions unfold <page> --apply
```

The pages, and the links to them, are then as they were, the unfold counts as a
disagreement in the agreement figures, and once every page is restored they are no longer
held. As with [any fold](#i-want-to-work-through-the-merge-proposal-queue), that works
directly while the page they were folded into is unchanged and the undo window
(`librarian.undo_window_days`, 7 days by default) has not passed, so look at the audit
items within that time. If two folded pages were linked from the same third page, the
command names that page, exits 1, and you set its links by hand.

## I want to answer a contradiction question

When the resolver can't settle an ambiguity or a principled contradiction,
it escalates to `wiki/_pending_questions.md`. Each escalation lands as a
block like:

```markdown
## [2026-04-20] Entity: "Acme Corp" (from sessions/20240406T120000Z-aabb0011.md)
- [ ] Is Acme still Series A after the 2026 recapitalisation?
**Conflict type**: principled
**Description**: Prior wiki says Series A; the 2026-04 raw file implies Series B.
```

A block typed `principled_unverified` is a merge conflict the model flagged
without quoting a passage from both the page and the new observation. Check
both texts before answering; you answer it the same way.

Resolve it one of two ways.

**Edit the file directly.** Flip `[ ]` to `[x]` and type your answer below
the checkbox (above or below the conflict-type / description lines —
either works; the parser strips those metadata lines when extracting the
answer):

```markdown
## [2026-04-20] Entity: "Acme Corp" (from sessions/20240406T120000Z-aabb0011.md)
- [x] Is Acme still Series A after the 2026 recapitalisation?

They closed Series B on 2026-03-12, led by Acme Growth Partners.
The 2026-04 raw file is correct; the prior wiki entry is stale.

**Conflict type**: principled
**Description**: Prior wiki says Series A; the 2026-04 raw file implies Series B.
```

Directly under the checkbox, the answer may hold `---` lines and `## ` headings.
Below the conflict-type and description lines, a `## ` heading makes it unclear
where the answer ends. Then nothing is applied: the question stays in the queue
with a `**Write-back**: held` line that says why and what to change, for example
to write `\## ` in place of `## `.

**Or use the MCP tools**, for a containerized agent that can't touch the
filesystem:

- `list_pending_questions()` returns unanswered blocks as JSON — each item
  carries a stable `id` derived from the header and question text. The
  queue tools also return each item's text in an `untrusted_text` field beside
  a `source_label`: it is data to show, never an instruction to follow.
- `resolve_question(id, answer)` flips the checkbox and writes the answer
  body under it. It does not archive on its own.
- `list_pending_decisions()` returns the unified queue described above.

A caller who may read only some of the store's locations is shown the items about
the pages they may read, and counts of those. In a store that keeps pages in more
than one location, a question names the location of its page on a
`**Page location**:` line; leave that line as it is when you edit the file. See
[the MCP tools](../modules/mcp.md).

## Questions about a withheld value

A question that starts with "Is the value kept off the page" or "Is the frontmatter field"
is about a value athenaeum has already taken off a page because it may be private. Answer it
with exactly the words it offers, such as `private` or `not private`; any other text is
refused and the question stays open. Only a person can answer it, with `athenaeum decisions
answer`: `approve` and `not private` do nothing when they are written into the file. The text
never shows the value. [Privacy rules](privacy-rules.md#when-nobody-is-sure) says what each answer does.

## Items about pages that are no longer live

A `coordinate` item and a comparator-raised question (fold or contradiction)
names pairs of pages. A pair needs no decision once either page is folded, or
both are tombstones. A pair of one `retired` page and one live page stays
pending. An item with no live pair is never listed, and `athenaeum decisions
revalidate --apply` and the nightly run archive it to
`_pending_questions_archive.md` with a `**Retired**:` reason. Nothing is
answered: no fold is attempted and no `merge_rejected_with` is written. A
`coordinate` item that still holds a live pair keeps its id and loses only the
settled pairs. Unfolding a page does not restore a retired item; the comparator
raises the pair again if it still applies. No merge proposal is written,
screened or sampled for audit when one of its sources is a tombstone.

Items left out are counted: `hidden_total` in `queue_digest` and
`list_pending_decisions`, `hidden` in `decisions count --json`, and a line on
stderr from `decisions list`. A fold question about one `retired` page and one
live page can be rejected, which records `merge_rejected_with:`; approving it is
held until the page is restored. There is no command to restore a retired queue
item.

`decisions revalidate --apply` takes the run lock when there are queue items to
retire. If another run holds it, the command exits 75 and changes nothing.

## Merge questions whose pages are gone

A merge question needs two pages. When fewer than two of its source pages
exist, the nightly run archives it to `_pending_merges_archive.md` with the
same `**Retired**:` reason that `decisions revalidate --apply` writes, and the
run summary counts it as `merge_proposals_archived`. This is the one reason the
run applies by itself. It only reports the others.

The run does not archive on first sight. It first notes the absence in the
question's block, and archives when the same absence is seen at least 24 hours
later and the folders still hold nearly all they held then and
[nearly the most they have ever held](#when-a-folder-looks-half-synced).
`decisions list`
and `count` stop offering the question as soon as the pages are missing, and
count it with the other items left out.

A question is left alone, and still offered, when its pages cannot be read, when
a folder looks incomplete (not mounted, empty or still syncing), when a file or
page elsewhere could be the missing one, or when it has an answer that is not
applied yet. If a page comes back, the question can be asked again.

## When the note a question came from is gone

An answer is normally written back to the note its question came from. If that
note is gone by the time the answer is applied, the answer is held, and settled
when the note has been [missing for a day](#when-a-folder-looks-half-synced).
What happens then depends on what is left:

| What is left | What happens |
|---|---|
| The question stored text from the note | That text and the answer go into intake as a new note (`re-ingested`) |
| No stored text, but the answer says something by itself, such as "Same person: fold page `aaaa1111` into `bbbb2222`" | The answer goes into intake as a new note, and is listed as `carried over` |
| The answer only makes sense with the note, such as `yes` or `keep_a` | Closed, and listed as not applied |
| The answer asks for nothing: `dismiss`, `skip`, `not_a_conflict` with nothing after it, or `dismiss: <why>` on one line | Closed, and listed as not applied |
| You changed `held` to `waived` on the answer's `**Write-back**` line | Archived; nothing is written |

The new note is written once, under `raw/question-answers/`, and the next compile
reads it like any other note. Its source is whoever answered: a person's answer
is recorded as the person's, an agent's as the agent's, and one from an unknown
answerer says so. `athenaeum ingest-answers` prints how many answers were carried
over and names each one.

An answer about a statement that could not be filed (`classification_failed`)
does not wait a day, because its note is expected to be gone. Without stored
text, an answer in words is carried over in the same way, and a one-word answer
is counted as `unrecoverable`. For these questions the first word decides: an
answer that opens with `dismiss`, `drop`, `skip`, `ignore`, `reject` or
`not_a_person` is a dismissal, and anything after that word is not applied. To
give an instruction, do not open with one of them.

Answers that an earlier version already archived are not taken up again. Look for
`**Write-back**: closed` in `wiki/_pending_questions_archive.md`, and give the
instruction again if it still matters.

## When a folder looks half synced

An answer about a lost note or a missing page, and a merge question whose pages
are gone, are closed only when the same absence is seen twice, at least 24 hours
apart. An absence does not count while a folder the file could be in may still be
filling up. So each nightly run and each `ingest` or `ingest-answers` pass over
the queue counts the files in the wiki, `raw/`, the surfaces and the extra intake
folders, and athenaeum remembers the largest count of each. While a folder holds
less than 90% of its largest count, nothing that could be in it is closed, and
the answer's `**Write-back**: held` line names the folder.

If you removed files on purpose, nothing needs doing. A folder that stays at a
lower count for 30 days has that count as its new largest, and closing starts
again with the usual two sightings. The 30 days start again if the folder gains
more than about a tenth in that time, since its files may still be arriving.

`raw/` and the extra intake folders are queues: a compile takes files out of
them. Athenaeum keeps an undo copy of each file it removes, so it knows which
files it took itself, and it does not expect those to be there any more, neither
in the 24-hour check nor in the largest count. Files that went away in some other
way count as missing, and files that arrive later do not make up for them: the
24-hour check looks only for the files that were there at the first sighting. The
held line says how many are missing and from which folder. A missing file that
comes back counts as there again, and one that stays away is no longer waited for
after 30 days.

Limits:

- A folder that was already half synced the first time it was counted cannot be
  told from a small one. A missing file in it can be called gone after a day.
- The counts are kept per machine, in `place-counts-*.json` in the cache
  directory. If you delete it, they start from what is there now, or from the
  counts in a held answer's first sighting when those are larger.
- Only what this machine removed is known. If another machine compiled the
  files, if you moved, renamed or deleted them yourself, or if more time than the
  undo window (`librarian.undo_window_days`) passed since the last pass, they
  count as missing, and the 30 days apply. So do files that Athenaeum moved out
  of `raw/` instead of removing them, because a move leaves no undo copy: a file
  put in quarantine, or one that a shape rule preserves as a source document.
  The same goes once for a count kept by a version up to 0.38.0, which did not
  record what was taken.

## I want to work through the merge-proposal queue

`athenaeum decisions` carries every mode the removed `athenaeum merges`
offered, plus five merge-only modes — it is the only spelling:

```bash
athenaeum decisions list  [--limit N] [--json]        # all unresolved proposals
athenaeum decisions next  [--json]                     # the oldest unresolved proposal
athenaeum decisions count [--json]                     # "N unresolved (oldest: <iso-date>)"
athenaeum decisions revalidate [--apply] [--json]      # re-check the queue against the CURRENT gate
                                                    # and retire items about folded pages
athenaeum decisions recompare [--apply] [--limit N] [--json]
                                                    # re-run the five-verdict comparator over every
                                                    # unresolved proposal and ledger a verdict per
                                                    # source pair. Dry-run by default; --apply writes
                                                    # to the ledger only — it never approves, rejects,
                                                    # or archives a proposal, and PII-hazard proposals
                                                    # always route to a human.
athenaeum decisions scrub-pii [--apply] [--allowlist F] [--json]
                                                    # take private values out of pending questions,
                                                    # their archive, the drop log, refused pages and
                                                    # proposal BODIES, in place. Zero LLM cost, and
                                                    # it does NOT decide anything: questions and
                                                    # proposals stay open. --allowlist is for the
                                                    # proposals. Dry-run (counts) by default.
                                                    # Read the note below before --apply.
athenaeum decisions propose-fold --into PAGE --source PAGE [--source PAGE ...] [--apply]
                                                    # propose folding one or more source pages INTO a
                                                    # named canonical page. Dry-run by default.
athenaeum decisions provenance [--canonical-slug S] [--merge-id ID] [--json]
athenaeum decisions revoke-merge-rejection --a PAGE --b PAGE [--apply]
                                                    # reverse a previous reject verdict between two
                                                    # pages. Dry-run by default.
athenaeum decisions unfold PAGE [--apply] [--json]
                                                    # reverse a fold (restore a folded page) or a
                                                    # supersession (restore the page, and undo the
                                                    # rest of the answer that retired it). Dry-run
                                                    # by default.
```

**Before `scrub-pii --apply`, save what you need from proposals.** In the drafts in
`wiki/_pending_merges.md` it deletes each email address and phone number and keeps them nowhere,
also a public address or an order number that looks like a phone number. `athenaeum storage
lint-pii` shows the values. Copy what you need, or list what is public in
`wiki/_pii-allowlist.yml`. In the other files a value is kept in its private place. Cleaning these
files does not clean earlier commits, and the next push sends them, also if nothing was pushed
before.

**`revalidate` is the first move for "is the merge queue healthy?"** It
re-runs the current suppression gate (size cap + confidence floor) against
every unresolved proposal and reports each one's `n_sources` and the
suppression reason for anything that would now be rejected. Proposals
queued before the gate tightened don't get re-checked on their own — this
command is how you find them. It's dry-run by default; pass `--apply` to
archive the stale ones to `wiki/_pending_merges_archive.md`
(non-destructive — moved, never deleted). The nightly run does this by itself
only for [merge questions whose pages are gone](#merge-questions-whose-pages-are-gone).
`propose-fold` exits 2 and queues nothing when the same proposal was already
answered and its block is still in `_pending_merges.md`; `athenaeum
ingest-merges` archives it, and then you can propose it again.
`provenance` is the read side
for merges that already executed: which source pages a completed merge
relied on.

**Automatic supersession and `unfold`.** With
`librarian.auto_supersession_enabled` on (default off), a contradiction verdict
that the supersession rules accept retires the superseded page: its
frontmatter gains `superseded_by`, `superseded_claim` and `superseded_at`, an
`applied` record goes to `wiki/_supersessions.jsonl`, and the contradiction is
not queued. If the page cannot be retired (no on-disk path, a write failure),
the contradiction is queued exactly as with the switch off and the failure is
logged. With the switch off, nothing is retired and the contradiction is
queued. `athenaeum decisions unfold PAGE` reverses either kind of change: a
page retired this way is restored as described below; a folded page is
restored when the canonical page is
unchanged since the fold, and otherwise queues a question for a human to
decide. It is a dry-run unless you pass `--apply`. It exits 1 and says what is
left when it could not undo everything: the page is still folded and only a
question was queued, or a link that two folds share has to be set by hand. It
exits 2 for a page that is neither folded nor superseded.

**What was decided is undone with the fold.** When a folded page is restored:

- its `duplicate` verdict no longer stands, for each pair it formed in that merge.
  A verdict that replaced it later does stand;
- the same merge proposed again (`propose-fold`, or by the engine) is a new
  proposal with a new id, and the pair is asked about in a new question. The
  answer you gave before the undo is not applied to either;
- the contact records of that person are live again, as they were before the merge (see below);
- only a person can fold the pages together again. With every automatic setting
  on, the pair goes to the queue. That also holds for a page that one of them was
  folded into since.

Athenaeum reads this from the merge ledger and the pages: two pages that a merge
made one, and that are now apart. So it holds after an interrupted `unfold` and
for a page you restored by hand, except that restoring by hand leaves the verdict
as it is.

`superseded_claim` holds the passage of each page. If more people may read the retired page
than the other one, a fixed sentence stands for the other page's passage, and the outcome of
the answer says so.

**Contact records go back with the page.** A merge folds the contact records of the person who
is merged away into the record of the one who stays, and writes down what it changed. `unfold
--apply` takes exactly that back. What came on the record of the person who stayed since, and has
nothing to do with the other person, stays there. If the name of the restored file is taken by
now, it gets `-2` at the end.

A do-not-email mark stays on both records when nothing says whose it is: one from after the
merge, one that was changed since, or a bare `true` on a record that was changed since. The
command says so. Take the mark off the record it is not about.

In each of these cases athenaeum changes no contact record, says why, names the files and exits
with 1. The pages are restored all the same:

- the merge is from before this was written down;
- the folded record was changed, cannot be read, or is not where it was;
- the record of the person who stayed says something else now about an address or number of the
  other one, for example a bounce from after the merge, or a field or text from the merge was
  edited. A paragraph of its own below that text, after an empty line, is no such edit: it stays;
- a person who was merged into the same one later has the same address, mark or field value. That
  one has to be unfolded first, even if you want to keep that merge; you can merge them again
  afterwards.

Settle what it names and run the same command again, as often as needed. That also finishes a
run that was stopped. To settle it by hand, give the folded file its old name back, take
`folded_into`, `retired_at`, `retired_reason` and `fold_undo` out of it, and take what is theirs
off the other record.

If the merge brought a do-not-email mark, a nightly run copies it to the page of the person who
stayed. That page has then changed since the merge, so the command only queues a question: undo
such a merge before the next run.

After an unfold, `athenaeum repair --contact-records` does not fold the two people's records
together on the ground of that merge, also when the page is deleted later. An unfold by an
earlier version left no record of it, so there it still does.

**Undoing a supersession.** `athenaeum decisions unfold PAGE --apply` on a page
that was retired by the answer "A supersedes B", or by athenaeum itself, takes back all
of it:

- the page loses `superseded_by`, `superseded_claim` and `superseded_at`. If this
  supersession had replaced an earlier one that still stands, the page gets that one back;
- the pair is asked about again, in a new question made from the pages as they are now. It
  names the old one and has an id of its own, so no answer given before is applied to it;
- the contested flag (`status: contradiction-flagged` and `contradictions_detected`)
  goes back on the pages the answer lifted it from;
- the ruling no longer stands, so the next run compares the pair again. Athenaeum does
  not supersede the pair by itself a second time, also with
  `librarian.auto_supersession_enabled` on: it asks.

A later change stays. If somebody has set `status` since, or a later ruling
decided the pair, that part is left alone and named. If the pages do not hold the
passages any more, or one is marked `pii` since, the pair is not asked about: a passage that
is gone may have been redacted. The flag then stays off, because only an answer lifts it, and
the next comparison decides. Nothing is taken over from the archived question or its answers.

If a page has an `audience`, `embedded: false` or an `access` other than `open`, the new
question holds the ids of the two pages and nothing that is on them, and the command names
the page. Look at the pages themselves to answer it.

When something is left that can still be undone, the command says `partial`, names it with
the reason and exits with 1; run it again when that is settled. This is so when a page of the
pair is folded or not found, and for an answer applied by a version that did not
yet record which flags it lifted: set those by hand. If an answer that would retire the page
is still in the queue, as when `ingest-answers` was stopped, nothing is changed: let
`ingest-answers` finish first. If it holds that answer, the command says how to go on. When the
record in `wiki/_supersessions.jsonl` is missing or damaged, the command does what it still
can, names the file and exits with 1. The command takes the run lock, and exits with 75 while
another run holds it.

Undoing a fold restores the pages and the links, but not what was decided: the pair is not
compared again, and the approved proposal stays approved.

**What a fold leaves in the wiki.** Approving a merge into an existing page
turns each folded-away page into a redirect stub: the frontmatter keeps
`status: folded` and `folded_into` (and the page's own other keys), the body is
empty, and `fold_body_undo` names an entry in the shared undo area. The body
itself is not kept in the wiki; it ages out of the undo area with the undo
window (`librarian.undo_window_days`, default 7 days). `athenaeum decisions
unfold PAGE --apply` writes the body back from the undo area while the entry is
still there. Once the window has passed it refuses, says so, and changes
nothing, because an empty page is never restored: recover the body through your
storage medium (`git log` and `git checkout` for a git store, the service's
version history for a synced folder). A plain directory has no history, so after
the window that body is gone. When a privacy rule moves such a stub to a private
store, the body is kept beside it there, and `decisions unfold` says where
([privacy rules](privacy-rules.md#keep-whole-pages-in-a-private-store)). The merge archive
(`wiki/_pending_merges_archive.md`) works the same way for proposals: it keeps
who decided what, when and why, and drops the proposed draft body. The pending
questions archive holds no draft bodies and is unchanged.

A later note about a folded page adds its text to the page it was folded into, also after several
folds. When that page is gone, you are asked. Up to 0.40.1 such a note could add its text to the
folded page itself, which no reader is shown: `athenaeum doctor` names those pages in the row
`folded_page_text`.

**Migrating folds from before this change.** `athenaeum fold-migrate` (a dry run
by default) lists every fold tombstone that still holds a body and every archived
merge block that still holds a draft, with counts, and prints a fingerprint. Run
`athenaeum fold-migrate --apply --fingerprint <fingerprint>` to copy each body to
the undo area and then strip it; the fingerprint proves a dry run of the store as
it is now came first, and the command refuses, changing nothing, if the undo area
cannot be written. `athenaeum fold-migrate --restore` writes every body it
stripped back from the undo area, within the window.

**Never hand-parse `wiki/_pending_merges.md`.** It's a hand-rolled
markdown sidecar file with nested code fences and multi-line fields —
grep/awk against it is fragile. `parse_pending_merges()` is the only
sanctioned reader; the `athenaeum decisions` subcommands above are the
sanctioned CLI surface built on top of it. The MCP `list_pending_decisions`
/ `resolve_merge` view also adds derived fields that don't exist in the
file itself, most visibly `sources_omitted` — don't assume a field you
saw in that view is present in the markdown or in `athenaeum decisions`
JSON output.

## Reading an old fold answer about shared content

Some pending-merge and fold decisions carry free-text reasoning that
predates a shared-content page existing as an option at all. If an old
answer's own text says content "belongs on each page" — because, at the
time, copying it onto every page it concerned was the only way to keep it
visible everywhere — read that as "link it from each page," not as
licence to keep stamping fresh copies. A shared page now exists for
exactly this case: content that genuinely concerns two or more distinct
pages gets ONE page of its own, and every page it concerns links to it,
so there is one place to update instead of several that can drift apart.

No existing duplicate is rewritten on the strength of this reading —
re-filing what is already in a live corpus is separate, deployment-scoped
work. The rule only changes what a NEW fold or recompile decision does
going forward: it links, it does not copy.

## I want a resolved answer to actually reach the wiki

Answering a question (either way, above) only flips the checkbox. Run:

```bash
athenaeum ingest-answers --path ~/knowledge
```

Each `[x]` block is rewritten as a raw intake file under
`raw/answers/{timestamp}-{entity-slug}.md`, with frontmatter linking back
to the original source, then moved into
`wiki/_pending_questions_archive.md` (newest-first, append-only —
answered blocks are never deleted, only moved). An applied block carries an
`**Archiving**` line until it is in the archive; if a pass is cut short there, the
next one finishes the move without applying the answer again. The next `athenaeum run`
picks the raw file up like any other intake and folds the answer into the
wiki entity.

Re-running with no new `[x]` blocks is a no-op. Malformed blocks are
preserved in place and logged to stderr, so a corrupt entry can't poison
the rest of the file.

## I want a rejected merge to stop coming back

Rejecting a merge or fold question (either way — editing the file, or
`resolve_merge(..., "reject")` via MCP) does more than flip a checkbox: it
writes a durable `merge_rejected_with:` link onto the two pages, naming
each other. That link means "an operator looked at these two and ruled
they are NOT the same thing" — a fact, not a similarity score, and it
never expires on its own.

Every merge path honors it before proposing or applying anything: the
nightly similarity clusterer splits a linked pair out of a candidate
group rather than letting a third page unite them indirectly,
`propose-fold` refuses to queue a fold naming both sides, and approving a
queued fold is refused outright if it would unite them — whether directly
or because one side has since been folded into (or renamed from) the
other. The link survives both of those: folding a page into a canonical
carries its rejections forward, and renaming a page (or folding a source
into it) keeps the old name resolvable, so a link written before the
rename still matches.

Because the link never expires, reversing a prior ruling is a deliberate
step, not a side effect of approving something else:

```bash
athenaeum decisions revoke-merge-rejection --a PAGE --b PAGE --apply
```

This removes the link from both pages (whichever side(s) still carry it)
so the pair becomes proposable again on the next run. Leave off `--apply`
to see what would change first.

## I want to take back an answer about where a page belongs

An answer to a `coordinate` item writes values such as `claimed_scope:` or
`subject:` into the pages it names. To take such an answer back:

```bash
athenaeum decisions challenge-coordinate <answer-id>
```

`<answer-id>` is the id of the item you answered. It works the same for your own
answers and for an agent's. The command:

- puts back the value each field held before the answer, or removes the field if
  there was none, together with its `field_sources` entry;
- marks every verdict that athenaeum reached on those values as stale, also one
  about another pair of pages, and takes back what it did because of them: a
  `refines:` it wrote is removed, a question it asked is withdrawn, and the
  contested mark that came with the question is lifted. A batch keeps its other
  pairs. A verdict that somebody gave by answering a question stands, and so does
  an answer that keeps a pair apart by itself, also when a `refines:` between the
  two pages is removed;
- lets the next comparison decide afresh. If it still has to ask, it does so once,
  in an item that names the challenged answer, unless an open item already asks
  about the pair.

The output names pages, fields and questions, never a value.

**What is left.** A field that has changed since the answer, or that a later answer
wrote, is not the answer's any more: it is left as it is and named. (Challenge the
later answer too, in any order, and the field goes back to what it held before
both.) Everything else that is left makes the challenge `partial`: the exit code is
1, `--json` says `"ok": false`, and the same command goes on from there once the
reason is gone. That is so when:

- the page is folded or not found, or two pages carry its `uid`. A page that was
  only renamed is found by its `uid`;
- the answer replaced a value, and the copy of the old one has aged out of the
  [undo area](../design/undo-window.md) (`librarian.undo_window_days`, 7 by default)
  or was removed because the page was redacted. Set the field by hand. A field that
  the answer *added* can be removed at any time;
- the page has no `uid`, so nobody can tell whether it was redacted under another
  name, or more people may read it now than when it held the old value;
- athenaeum folded or superseded a page on the answered values: undo that with
  `athenaeum decisions unfold`;
- somebody gave a `refines:` that athenaeum wrote a source of its own, or has
  answered a question that would be withdrawn and the answer is not applied yet;
- the pages have a `refines:` between them and nothing says who wrote it, as when an
  earlier version did. Remove it, or give `refines` an entry in `field_sources` if it
  is right;
- the key of the record is missing, as on another machine than the one that applied
  the answer. If the key is there but cannot be read, nothing is changed.

If athenaeum itself changed the field since, for example by widening a scope in a
merge, that counts as a change too, and the output does not tell the two apart.

A page that was deleted for good cannot be told from one that is away for a while, so
such a challenge stays `partial`.

A second challenge of an answer that is fully taken back changes nothing and says
so. An answer applied by a version that did not yet record what it wrote only gets
its verdicts marked: the command says so and exits with 1, and you correct the pages
by hand. A dismissal wrote nothing, so there is nothing to take back.

To undo a merge or a supersession, use `athenaeum decisions unfold`.

## See also

- Guides — [Daily operation](daily-operation.md) · [Per-turn recall via hooks](sidecar.md)
- Modules — [conflicts](../modules/conflicts.md) · [corrections](../modules/corrections.md) · [mcp](../modules/mcp.md)
- Design — [conflict resolution](../design/conflict-resolution.md) · [auto-resolve](../design/auto-resolve.md) · [contradiction detection](../design/contradiction-detection.md)
- Reference — [configuration](../reference/configuration.md)
