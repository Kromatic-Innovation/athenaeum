# Data formats

**Reference page.** The on-disk shapes: what raw intake looks like, what a compiled wiki
page looks like, and what a run leaves behind.


**Raw intake** lives in `raw/{source}/*.md` with the naming convention
`{timestamp}-{uuid8}.md` (e.g., `20240406T120000Z-aabb0011.md`). Each file is
a plain markdown document containing observations, notes, or session
transcripts. The `{source}` directory identifies the origin (e.g.,
`sessions`, `imports`).

**Raw intake frontmatter.** A raw file may optionally open with a YAML
frontmatter block of its own, separate from (and read before) whatever a
compiled wiki page ends up carrying. Two keys in that block change how the
librarian resolves the file's merge target:

- **`uid`** — a binding key. When present and it matches an existing wiki
  page's own `uid`, the librarian merges this file's content onto that
  page directly and skips name/alias resolution entirely — a page whose
  own `name`/`aliases` no longer match the file's text (or that several
  other pages share a name with) is still reached unambiguously. A `uid`
  that matches no existing page falls back to ordinary name resolution. A
  `uid` that resolves to a page whose `name` differs from the file's own
  is still honored — the binding wins, the mismatch is only counted.
  Writers that set `uid` today: a pre-structured seed carrying `type` +
  `name` (the shape `tier0_passthrough`/the handle-upsert path promote
  verbatim), and an enrichment/observation adapter that already knows the
  uid of the page its draft is about.
- **`name`** — the subject's display name, read alongside `uid` above and
  used as a fallback label when the bound page itself is missing one.

Neither key is required; the overwhelming majority of raw intake (free-form
notes and session transcripts) carries no frontmatter at all and is
classified by the LLM tiers exactly as before.

**Wiki entity pages** live in `wiki/` with YAML frontmatter:

```yaml
---
uid: a1b2c3d4
type: person
name: Alice Zhang
aliases: [Alice]
access: internal
tags: [active]
created: '2024-04-06'
updated: '2024-04-06'
---
```

Entities are indexed in `wiki/_index.md` grouped by type. Conflicts requiring
human review are appended to `wiki/_pending_questions.md`. Each run logs
token usage and estimated costs at the end.

**Parent/child page relation.** A page may be the sub-page of exactly one
other page, up to two levels deep (a page that already has a parent cannot
itself gain children, and vice versa). The child carries a top-level
`parent:` key naming the parent's `uid`; the parent carries one `related`
row per child:

```yaml
# child page
---
uid: b2c3d4e5
type: reference
name: Acme client-count figures
parent: a1b2c3d4
---
```

```yaml
# parent page
---
uid: a1b2c3d4
type: company
name: Acme Corp
related:
  - uid: b2c3d4e5
    role: child
    via: manual
---
```

`via` records how the relation was set: `split` (a by-product of the
oversize-page split, `tiers.py`), `attach`/`fold` (a recompile or fold
decision), or `manual` (`athenaeum relate`, below). A page split before
this relation existed still reads as `via: split` — its `related` rows use
the older `split-into`/`split-from` roles, which are read-compatible but
never written going forward.

The writer (`src/athenaeum/page_relations.py`) renders the relation into
both bodies: a "Sub-pages" section on the parent listing each child as a
wikilink with its one-line `description:`, and a first-line breadcrumb on
the child linking back to the parent. Set or remove the relation by hand
with:

```bash
athenaeum relate --child <uid> --parent <uid>   # attach (via: manual)
athenaeum relate --child <uid> --detach         # remove
```

`athenaeum doctor` reports the count of one-sided pairs — a `parent:` key
with no matching `related` row on the named parent, or the reverse.

**Degraded runs.** When a run exhausts its API call budget (see
`ATHENAEUM_MAX_API_CALLS` above), it writes a `wiki/_deferred_work.md`
manifest itemizing the raw files it did not process and ends with a
warning-level `Done (DEGRADED — budget exhausted)` summary line — the
machine-greppable signal that intake was deferred rather than completed.
The deferred files stay on disk and are picked up automatically by the
next run. The manifest is overwritten on every budget-tripped run and
cleared by the next clean run (full, merge-only, or cluster-only).
The cap is enforced at the entity-tier loop; merge-phase and re-resolve
calls count toward the budget but do not themselves stop the run, so a
merge-heavy run can overshoot the cap before enforcement kicks in.
A degraded run still exits `0` by default; pass `athenaeum run
--strict-budget` to make a budget-tripped run exit nonzero instead —
opt-in, for exit-code-based alerting.

## Relevance policy (`wiki/_schema/relevance-policy.md`)

An operator-owned file in the `wiki/_schema/` family (alongside
`observation-filter.md`, `types.md` and `tags.md`) that declares what this
deployment should and should not remember. It is **optional and not created by
`athenaeum init`**: when the file is absent the policy is empty and nothing
changes. This release only defines, validates and reports the policy
(athenaeum#2643, part of athenaeum#2598); no write path enforces it yet.

Rules are one markdown table, read top to bottom:

```markdown
| Verdict | Type | Tag | Subject |
|---------|------|-----|---------|
| never   |      | personal | |
| always  |      | personal/travel | |
```

- **Verdict** — `always` or `never` (capture), or `route` (destination).
- **Type** / **Tag** — a value from `types.md` / `tags.md`. Blank or `-` means
  "any". A Tag rule also covers its `/`-separated descendants, so `personal`
  covers `personal/travel`. The tag must itself be listed in `tags.md`.
- **Subject** — optional entity uid; blank or `-` means any subject.
- A rule needs at least one of Type, Tag or Subject; naming several means all
  must match.
- **Store** (optional fifth column) — where a `route` rule sends matching
  facts: a `store_id` (`st_` plus 12 lowercase base32 characters) or the
  reserved word `personal`. Never an adapter name. Required on a `route` row,
  blank on `always` / `never`. A table without the column is valid and has no
  routes.

**`route` verdict.** A `route` row records a destination, and nothing acts on
it yet: capture behaves exactly as without it. Capture is the last matching
`always` / `never` row; destination is the last matching `route` row; neither
kind of row affects the other's answer, so `never` still wins over `route`.
A `route` row's tag is not offered to the classifier as a category.

```markdown
| Verdict | Type | Tag | Subject | Store |
|---------|------|-----|---------|-------|
| never   |      | personal | | |
| route   |      | hr | | st_h4r5n2kd6wq3 |
| route   |      | hr/health | | personal |
```

The `Store` cell is part of the policy hash, so changing a destination changes
the `relevance_policy=` token. A `Store` that is not `personal`, is not shaped
like a `store_id`, or (when the caller knows the install's stores) names a
store the install does not map fails validation, naming the rule by number and
line.

**Order matters: the last matching rule wins.** Put a general rule first and
its exceptions after it: in the example every `personal` fact is `never`
except `personal/travel`, which resolves to `always`. A fact no rule matches
has no policy and behaves as before.

An unknown verdict, type or tag, or a rule with no key, fails validation with a
message naming the rule by number and line. `athenaeum relevance-policy`
(add `--json` for machine output) and the read-only `relevance_policy` MCP tool
list the effective rules in order. When the file exists the librarian run
summary reports `relevance_policy=<8-hex hash>` next to `schema_fragments=`
(`invalid` if the file fails validation).

**Two effects of `always`.** An `always` row is (1) a capture hint: the
classifier is told this deployment wants matching facts kept; and (2)
**protection from removal**: a wiki page whose last matching rule is `always`
(same `type` / `tag` / `subject` matching, last match wins) is exempt from
every command that removes pages. To protect every `person` page carrying a
tag:

```markdown
| Verdict | Type | Tag | Subject |
|---------|------|-----|---------|
| always  | person | some/tag | |
```

- `athenaeum retire` refuses the whole run when any named uid is
  protected, naming each protected uid and the rule, and writes nothing (a dry
  run reports it too). `--force-retire` retires them anyway; the override is recorded
  in the retire commit message and as a `removal-override` record in
  `wiki/_relevance_policy_audit.jsonl`.
- `athenaeum decay-sweep` skips a protected page and counts it in its
  `protected by policy` line.
- A raise `retract` never removes a protected copy by rule: the copy is kept and a
  decision asks. Answering "remove" is the override and is recorded in the removal
  commit message.
- The audit (`athenaeum audit`) never lists a protected page as a retirement
  candidate and reports `protected by policy: N` in its summary.

With no policy file every removal command behaves as before. A policy file that
fails validation stops `retire` and `decay-sweep`. `athenaeum
relevance-policy report` also lists how many live pages each `always` rule
protects.

**Enforcement of `never`.** Before any tier runs (including the deterministic
passthrough and structured-upsert paths), the librarian, the batch transport
and the auto-memory phase check each fact's *declared* `type`, `tags` and
`uid` frontmatter against the policy. A fact whose last matching rule is
`never` is not compiled; it is recorded in the drop ledger (`athenaeum drops
list`, stage `other`, reason `relevance-policy: <verdict> <keys> (rule N, line
L)`), and the raw note is deleted on processing like any other consumed raw.
A raw that mixes items (a `.jsonl` file's records, or several concatenated
`---` frontmatter documents) is judged per item: only the covered items are
dropped. Auto-memory files are never deleted: a covered one is skipped each
run. With no policy file nothing changes. A policy file that fails validation
stops the run before any raw is touched rather than silently ignoring a `never`
rule. The policy applies forward only.

**The search index and `never`.** A raw intake note with any fact marked
`never` is left out of the search index, so `recall` cannot return it before
compile drops it. When the policy changes, the next rebuild checks the indexed
raw notes again, removes what is now `never` and brings back what no longer is.
The first rebuild after an upgrade or a policy change reads each indexed raw note
once per index (twice with the vector backend).
If the policy file exists and cannot be read (it fails validation, is not UTF-8
text, cannot be opened or is a folder), no raw intake note is indexed until it is
fixed, because which notes it marks is unknown. Compiled pages are indexed as usual.
`athenaeum reindex` prints this, and `athenaeum doctor` fails on it
(`relevance_policy`). A Python caller that builds an index over raw intake
folders must set a caller (`acting_as`); without one the build raises
`NoCallerError`. A removed note's text can remain in the index file's bytes until
`athenaeum reindex --full`, and a leftover `_asof/<date>` index in the cache
directory keeps the note until that `recall --as-of` query runs again or the file
is deleted.

**Facts that declare nothing.** Most facts carry no `type` or `tags`, so a `never`
rule keyed on a tag is also enforced after Tier-2 classify. When the policy has
a `never` rule that names a tag, the classify prompt lists the policy's tags as
*categories* and asks for a `category` and a `confidence` (`high` / `low`) per
entity. A `never` match the classifier is sure about is dropped. A match it is
unsure about (a `low` or missing confidence) is sent to the existing reasoning
tier (the `reasoning_t2` model knob; no new knob), which picks one category
from the policy's list or none. If the reasoning tier is also unsure, the fact
is **dropped, not held**, with drop-ledger reason `relevance-unsure: <verdict>
<keys> (rule N, line L)`. A reasoning-tier call that fails outright is not
"unsure": the raw stays on disk and the run retries it. A fact that would land
on an existing page is judged by that page's own `type`, `tags` and `uid`
before Tier-3 runs, so a covered fact is caught on an update as well as on a
create. A raw carrying `explicit_remember: true` is exempt from all of this.
The synchronous and Batch API transports share one decision for each step.

**Content classes.** A rule can exclude a whole *kind* of content that has no
type, tag or page of its own (for example agent and tooling governance notes
that already live in a registry or skill file). Declare the class in a second
table, with a short description of what belongs in it, then name it in a rule's
`Tag` cell as `class:<name>`:

```markdown
| Class | Description |
|-------|-------------|
| agent-governance | Which repository belongs to which family, promotion or auto-merge grants, and how a named agent skill should behave. |

| Verdict | Type | Tag | Subject |
|---------|------|-----|---------|
| never   |      | class:agent-governance | |
```

- A class name is lowercase letters, digits, `-` or `_`, declared once, with a
  non-empty description. A rule naming an undeclared class fails validation. A
  `route` rule cannot name a class. Class names and tag names are separate
  namespaces, so a class never needs a `tags.md` entry.
- **How a fact gets a class.** There is no new classifier and no new prompt
  text. The Tier-2 classifier already returns one `category` per fact from the
  list of tags the policy names; each declared class a rule names is added to
  that same list as `class:<name> - <description>`, so the classifier can
  choose it. The same confident-or-escalate rule applies: an unsure match goes
  to the `reasoning_t2` tier, and an unresolved one is dropped with reason
  `relevance-unsure`. A raw (or an item of one) that declares `class: <name>` in
  its own frontmatter is matched deterministically, before any tier runs.
- **Effect.** A `never` rule on a class drops matching facts at intake exactly
  like any other `never` rule: last match wins, `explicit_remember: true`
  exempts, the drop is written to the drop ledger (`athenaeum drops list`,
  reason `relevance-policy: never tag=class:agent-governance (rule N, line L)`)
  and can be restored from there. The policy applies forward only.
- **Read-back.** `athenaeum relevance-policy` and the `relevance_policy` MCP
  tool return each rule's `class` and a `classes` list (`name`, `description`,
  `line`). `set_capture_rule` accepts `tag: "class:<name>"` for a class
  already declared in the file; declaring a class is a hand edit of the file.
- A top-level `class:` key in a raw's or wiki page's frontmatter is read as a
  class tag. The page-removal protection (`always`) and `relevance-policy
  report` read pages the same way, so a page declaring `class: <name>` is
  matched by that class's rules there too.
- **Auto-memory notes.** An auto-memory note declares no class and never reaches
  the post-classify gate, so when a `never` rule names a class the run asks the
  same `reasoning_t2` category call (the same prompt) which declared class the
  note belongs to, and judges the answer with the same decision. A covered note
  is excluded from compilation and written to the drop ledger, with reason
  `relevance-policy: never tag=class:<name> (rule N, line L)`; the note itself is
  never deleted or edited. An unsure answer keeps the note. Answers are cached
  per note content and class list, so a note costs one call until it or the class
  list changes. A note that declares its own `class:` or `explicit_remember:
  true` is not asked. With no `never` rule on a class, nothing is asked or
  changed.
- **Example: agent coding-workflow rules.** An operator who keeps these rules in
  their agents' instruction files, and does not want a wiki copy of them, can
  declare a class and exclude it. History, incidents and dated decisions about
  such rules are a different thing and stay in the wiki, which is what the
  description says:

  ```markdown
  | Class | Description |
  |-------|-------------|
  | coding-workflow | Standing rules for how a coding agent works: when to commit leftover work, when to merge a passing change, branch and stash handling, testing before pushing. Not the history of those rules, or incidents and dated decisions about them. |

  | Verdict | Type | Tag | Subject |
  |---------|------|-----|---------|
  | never   |      | class:coding-workflow | |
  ```

- A class table may sit before or after the rules table; the rules header row
  ends an adjacent class table.
- A policy that declares no class hashes, renders and classifies exactly as
  before.

**Dismissing a `coordinate` item.** A `coordinate` item asks for separator
values (`subject`, `scope`, ...) for the pairs it lists. When the pages are out
of scope, answer it with the same reserved verdict, `dismiss`, instead of
inventing values:

```bash
athenaeum decisions answer --type coordinate --id <id> \
  --answer '{"verdict": "dismiss", "note": "both pages are out of scope"}'
```

The item is closed with the answerer and evidence recorded like any answer
(`--answerer-id`, `--evidence-strength`), and no coordinate is written to any page. It is
refused when the item is unknown or already answered. Any other verdict must
still be the JSON answer payload described by the item's `response_schema`.

**Retiring pages reversibly.** `athenaeum retire --mode tombstone --reason
"<why>" --uids <uid-or-filename-stem> ... --apply` takes wiki pages out of
the corpus without deleting them. Each page keeps its file and history and gains
`status: retired`, `embedded: false`, `retired_reason`, `retired_at` and
`retired_prior` (the exact `status:` and `embedded:` lines it had). Every page
folded into a named page, however deep the chain, is retired with it, so
`fold-lint` finds no dangling target. Retired pages are skipped everywhere a
fold tombstone is: recall, the comparator and name-collision proposals,
`uid-collision-lint` and the entity index. Pending merges naming a retired page
are withdrawn, and so are question and `coordinate` items whose every pair names
one; a `coordinate` item that also names a live pair is left and listed. A page
with no `uid:` is named by filename stem. `athenaeum retire --restore --uids
<uid-or-stem> ... --apply` puts the pages back byte for byte (a named fold
canonical restores the pages carried with it). Withdrawn items are not
re-raised by the restore; the next compile raises them again if they still
apply. A `coordinate` batch that names one retired page and one live pair is
left pending, and the dry run lists it under `LEFT PENDING`; answer it, or
dismiss it, by hand. Restoring a fold canonical restores every page folded into
it that is still retired, including a tombstone retired by an earlier,
separate run. A retired page is never edited by later passes (a contested flag
is not written to it), so the restore stays exact. Without `--apply` both commands are a dry run.

**Fold tombstones are redirect stubs.** A page folded into another by a merge keeps
only its frontmatter: `status: folded`, `folded_into: <canonical file stem>`,
`embedded: false`, the page's own other keys, and `fold_body_undo: <id>`, the entry
in the shared undo area (the `undo/` directory under the cache dir) that holds the
page as it was before the fold. The body is empty. Entries older than the undo window
(`librarian.undo_window_days`) are purged; `athenaeum decisions unfold` restores from the
entry while it exists and otherwise refuses. A stub written by `athenaeum fold-migrate`
also carries `fold_body_migrated: true`. Recall, the comparator, name-collision
proposals, `fold-lint` and the entity index read only the frontmatter, so a stub and a
tombstone that still holds a body behave the same. Archived merge blocks in
`wiki/_pending_merges_archive.md` have no `**Draft**:` field; a block that
`athenaeum fold-migrate` stripped has a `**Draft stripped**: undo <id>` line where it was.

**Dismissing a short-name notice.** A parked short-name-collision notice
(`short_name_escalated`) is normally answered with the uid of a page to attach
the observation to. When the observation is simply out of scope, answer it with
the reserved verdict `dismiss`:

```bash
athenaeum decisions answer --type question --id <id> \
  --answer '{"verdict": "dismiss", "note": "agent governance; lives in the registry"}'
```

The parked observation is archived with the item, nothing is attached to any
page, and no uid is named. The answer is recorded like any other: the answerer
and evidence ride on the answer file, and the `note` is kept as the resolution
text.

**`always` is a hint, not a guarantee.** When the policy has an `always` rule,
the classify prompt carries a short "Relevance hints" block, placed beside the
observation filter, that lists those rules and tells the classifier a fact fitting
one leans toward being kept. It is advice to the classifier and nothing more:
the classifier may still leave a matching fact out, and an `always` rule
exempts nothing. A fact an `always` rule covers is still subject to the
ephemeral-detail filter in `observation-filter.md`, to decay, and to pruning.
With no `always` rule the prompt is unchanged. (Where an `always` rule is a
more specific exception to a `never` rule, it also stays a choosable category
for the `never` check above.)

**Stale `observation-filter.md` on older installs.** `athenaeum init` copies the
bundled `observation-filter.md` into `wiki/_schema/` once and never overwrites
it. An install created before the filter was last revised may therefore carry an
older copy, and `always` hints sit beside whatever that file says. If the
classifier is keeping or dropping things you do not expect, compare your
`wiki/_schema/observation-filter.md` with the bundled one.

**Existing pages: `athenaeum relevance-policy report`.** A new `never` rule
applies forward only: it never touches a page that is already in the wiki. To
see which existing pages a rule would have covered, run `athenaeum
relevance-policy report` (add `--json` for machine output). For every
top-level `wiki/*.md` page it reads the frontmatter `type`, `tags` and `uid`,
matches them the way the gate matches a raw note, and lists each page whose
deciding rule is a `never` rule, grouped by rule. A page that a later `always`
exception rescues is not listed. The command is read-only: it writes nothing and
needs no run lock. What to do about a listed page is your call. The same
report also lists the existing pages each `always` rule protects from
retirement, with a per-rule count (`protected` and `protected_counts` in the
`--json` output).

## Per-type librarian guidance (`wiki/_schema/_type-guidance-<type>.md`)

Two optional, operator-written files in `wiki/_schema/` tell the librarian how
to write and merge pages of one type. Neither is created by `athenaeum init`;
with neither present nothing changes and every prompt is byte-identical to a
wiki without them.

- **`_entity-template-<type>.md`** replaces `_entity-template.md` when the
  librarian creates a page of `<type>`. It is not layered on top: the create
  prompt carries one template. Without it, the global template is used.
- **`_type-guidance-<type>.md`** is free-text guidance added to the create
  prompt and to every merge prompt for pages of `<type>`, including the
  full-echo and append fallbacks.

A merge picks the guidance by the `type:` of the page being merged into, not by
the type the new observation was classified as. `<type>` must be listed in
`types.md` and be lowercase letters, digits, `-` and `_`. A file for any other
type is ignored with a warning. Each file is capped at 8,192 characters
(truncated with a warning) and has `<user_document>` fence markers neutralised,
the same as `observation-filter.md`.

For example, an invented household wiki that declares `recipe` and `preference`
in `types.md` could hold:

```markdown
<!-- wiki/_schema/_type-guidance-preference.md -->
Keep each stated rule in the owner's own words. "Dice the shallots very fine"
stays as written; never generalise it to "likes small pieces".
If an observation is about a different person's preferences, escalate rather
than adding it here.
```

```markdown
<!-- wiki/_schema/_entity-template-recipe.md -->
## Ingredients

## Oven method

## Stovetop method
```

**Scope.** Only unstructured raws that go through Tier-2 classify and then a
Tier-3 create or merge, on both the synchronous and Batch API transports. The
guidance does not reach the Tier-2 classify prompt (`observation-filter.md` is
still the only classify fragment), raws written verbatim by passthrough or
structured upsert, the auto-memory cluster merge, or page recompile. Guidance
cannot change which page an observation is merged into; that is decided before
any merge prompt runs. At most it can lead the model to escalate.

**Content boundary.** The prompt places a fixed precedence clause, shipped with
the package, ahead of the guidance. It tells the model the guidance may say
where content goes, what to keep apart, what to preserve and when to refuse,
but cannot override the librarian's own rules: keep existing content, copy
anchors verbatim, cite with footnotes, and follow the `ESCALATE:` and
`ADDS_NEW_CLAIM` contracts. It can never authorise rewording, summarising or
paraphrasing source text. Write guidance that stays inside that boundary;
anything outside it is ignored.

**Attribution.** When any such file is in use, the `librarian-run-summary` line
carries `type_guidance=<type>:<8-hex hash>,...`, one entry per declared type
with a file. The hash covers both files for that type, so an edit to either
shows up in the run log. The token is omitted when no file exists.

## Data lifecycle and upgrade impact

> **Upgrade impact (0.10.0) — `athenaeum run` now MOVES and DELETES raw
> auto-memory by default.** `raw/auto-memory/` is an *expiring intake queue*,
> not a permanent store. As of 0.10.0, once the librarian has compiled a
> cluster into its canonical `wiki/auto-<topic>.md` entry and the
> contradiction detector has run clean, the move-then-retire pass (issue )
> **moves** each non-contradictory raw fact into the wiki entry (as an
> origin-traced footnote) and **`git rm`s the raw file** so it no longer
> re-enters the nightly loop. This is on by default. If you upgrade and run
> without reading this, your raw auto-memory files will start disappearing
> from the working tree — recoverable within the undo window (`librarian.undo_window_days`), or
through your storage medium after it.

**What is moved vs. held.** Only non-contradictory clusters are retired.
A cluster is **held** in the queue (never deleted) when the detector flags a
contradiction, when the detection degraded (offline / API error / unparseable
response), or when a member is referenced by an open entry in
`_pending_questions.md` / `_pending_merges.md`. When in doubt, the pass keeps
the raw.

**Recovery is within the undo window, or through the storage medium after it.**
Before the pass removes a raw file it copies the file into the shared undo area
(`<cache dir>/undo/`, never inside the knowledge directory) on every kind of
store, for `librarian.undo_window_days` days (default 7); a file whose undo copy
cannot be written is kept. A file the raw hold keeps out of commits is copied
and removed the same way and is never committed. After the window, recovery is
what the medium keeps. On a git repository each retirement also lands as two
commits in your knowledge repo:

- **Commit A — provenance snapshot.** The raw intake about to be retired is
  committed first (scoped `git add` of exactly those files) so every deleted
  file is recoverable from history.
- **Commit B — move + delete together.** The wiki updates (new footnotes,
  `retired: true` marker) and the raw `git rm`s land in a single commit, so the
  fact is never simultaneously absent from both the raw file and the wiki.

To recover a retired raw file after the undo window, find commit B (or A) in
your knowledge repo and `git show`/`git checkout` the path. **Warning:** after
the window, recovery depends on the storage medium; on git, anything that
rewrites or discards that history can lose retired raw permanently — `git gc`
pruning unreachable objects, a squash/rebase that collapses the snapshot
commits, or simply never committing (running on a dirty repo) / never pushing to
a backup remote. If you rely on retired-raw recovery beyond the window, keep the
medium's history intact and backed up.

**Pushing after every run (opt-in, issue ).** A scheduled nightly run
commits locally, but does not push by default — so origin silently drifts and
the git-only recovery story only holds on the machine that ran the librarian.
Two ways to turn on a post-run push so origin stays current:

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
invokes `git push` (using the operator's ambient git auth — credential helper
/ SSH; no tokens or secrets are handled by athenaeum) after a successful run
that produced at least one commit. `--dry-run` never pushes; a run with no
new commits never pushes. A push failure is reported as a non-fatal warning
(distinct log line `athenaeum-push-failed:`) — commits remain local and the
next run retries (`git push` is idempotent).

**`--dry-run`** computes the exact same plan and logs a structured report
without moving, deleting, or committing anything — use it to preview what a
run would retire.

**Disabling it.** Move-then-retire stays on by default, but you can turn it
off two ways:

```bash
athenaeum run --no-retire          # one run: skip the retire pass entirely
```

```yaml
# athenaeum.yaml — persistent opt-out
librarian:
  retire: false
```

The `--no-retire` CLI flag overrides the yaml toggle. When disabled, raw
auto-memory is neither moved into the wiki nor `git rm`'d; it stays in the
intake queue and is re-examined on every run.


## Spend ledger (`spend.jsonl`)

Every pipeline run that made model calls appends one JSON line to
`spend.jsonl` in the cache directory (`~/.cache/athenaeum/spend.jsonl` by
default; `ATHENAEUM_SPEND_LEDGER` or `spend.ledger_path` relocates it). Each
line is written whole, with `O_APPEND` and an `fsync`, so a reader can tail the
file while athenaeum writes to it. A reader should skip a torn last line rather
than fail on it.

The file is athenaeum's own usage ledger. Another tool that wants athenaeum's
spend, such as a scheduler's cost report, should read this file at report time.
Athenaeum writes nothing to any other ledger.

**Fields an external reader may rely on.** These names are stable across
schema versions. Any other field in a record is internal detail and may change
without notice.

| Field | Meaning |
|---|---|
| `ts` | When the run's record was written (ISO-8601, UTC). |
| `v` | Schema version of the record. The current version is 5. |
| `provider` | Transport that served the run: `anthropic` (metered API), `claude-cli` (subscription) or `jev`. |
| `billing_mode` | `api` or `subscription`. Decides what `estimated_cost_usd` means (see the rules below). |
| `run_type` | Which kind of run spent it: `librarian` (interactive and session-end compiles), `librarian-nightly` (a scheduled nightly), `librarian-triggered` (`athenaeum ingest --if-triggered` when a trigger fired), `answers`, `query-topics`, `triage` (the triage page reader), and others. Every value starting `librarian` belongs to the librarian compile. |
| `models` | Sorted list of the model ids the run used. |
| `api_calls` | Number of model calls the run made. |
| `input_tokens` | Uncached input tokens. |
| `output_tokens` | Output tokens. |
| `cache_read_input_tokens` | Input tokens read from the prompt cache. |
| `cache_creation_input_tokens` | Input tokens written to the prompt cache. |
| `tokens_by_model` | The same token counts split per model id, so a row can be repriced per model. |
| `estimated_cost_usd` | Dollar cost of the run. Money only on `billing_mode: "api"` rows; always `0.0` on subscription rows. |
| `notional_usd` | What the same tokens would cost at API rates. Never money. |
| `account` | Optional, from schema v5. The operator's label for who paid (see below). Absent when no label is configured. |

**Rules a reader must follow.**

- `estimated_cost_usd` is money **only** on rows with `billing_mode: "api"`.
  Sum it across those rows to get dollars spent.
- Subscription rows (`billing_mode: "subscription"`) measure volume, not
  money. Their `notional_usd` is a counterfactual price for that volume and is
  **never** money. Never add it to a dollar total.
- One record is one **run**, not one model call. `api_calls` carries the call
  count. A run that mixed providers writes one record per provider, and the
  run's call count sits on one of those records only, so summing `api_calls`
  over every record still gives the true total.
- Records written before schema v5 have no `account` key. Treat a missing
  `account` as "not labelled", never as a particular account.
- A batch-mode run that stopped before writing its own record has its batch
  cost written by a later run, as a record with `booked_late: true` (internal
  detail, like `batch_ids`, which names the batches a record includes). Its
  `ts` is when the results were collected, not when the record was written, so
  it can sit out of time order in the file. It is real spend; count it.

**Labelling who paid.** Several tools can share one API key or one
subscription, and then the provider's per-key usage page cannot separate
athenaeum's spend from theirs. Set an account label and every new record
carries it:

```yaml
# athenaeum.yaml
spend:
  account: team-api-key
```

`ATHENAEUM_SPEND_ACCOUNT` sets the same label from the environment and wins
over the yaml key. The label is an opaque name you choose. Athenaeum never
derives it from the key or credential. It must be 1 to 64 letters, digits,
`.`, `_` or `-`; any other value is dropped with a warning, and the run still
records its spend without a label. One label covers the whole installation.
Existing records are not relabelled.

## Push-record ledger: why a page was pushed (`_push_records.jsonl`)

Each push is one JSON line. Beside `query_terms`, `backend` and `items[]`
(`id`, `tier`, `scope`, `token_cost`), a row written by the per-turn push can
say why each page was pushed and what nearly was. Every key below is optional
on read: a row written before it existed lacks the key, and a reader must not
treat absence as zero or as "none withheld". The ledger `v` is unchanged.

| Key | Where | Type | Meaning |
|---|---|---|---|
| `score` | `items[]` | number | The ranking path's own relevance score, rounded to 4 significant figures, in the backend's native scale. `fts5`: the BM25 rank, more negative is better. `vector`: cosine distance, lower is better. The two are not comparable. |
| `rank` | `items[]` | integer | 1-based position of the page in this push. |
| `matched_terms` | `items[]` | array of strings | The subset of the row's `query_terms` found as whole words in the page's name or description. Written only for pages answered by the `fts5` backend. A stemmed match is not attributed, so the list is a lower bound. Omitted for a `vector` hit, where nothing is attributable, when no term matched, and when query-term recording is off (`ATHENAEUM_PUSH_RECORD_QUERY_TERMS=0` or `push_metrics.record_query_terms: false`), since these are prompt terms. |
| `withheld` | row | array | Up to 10 candidates the push did not carry, best-ranked first: those cut by the cap or the token budget in rank order, then those below the relevance floor. Each is `{id, score, reason}`; `id` is the same opaque id as a pushed item's, never a name or snippet. `reason` is `below_floor`, `cap` or `budget`. `[]` means the writer knew and nothing was withheld. |
| `withheld_total` | row | integer | How many candidates were withheld, including those past the 10 listed. It counts only the candidates the push fetched, so it is a lower bound when the candidate window was full. |

Only the per-turn sidecar push (`athenaeum context`, the Claude Code adapter)
writes these keys. The MCP `recall` path and rows reported through
`push-metrics record` carry none of them. `athenaeum push-metrics tail --json`
passes all of the keys through when present.

### Retired key: `claimed_scope_passed`

Some MCP `recall` rows written by a development build of athenaeum carry
`claimed_scope_passed`, a yes/no flag for whether the caller passed a scope.
Nothing writes it any more, and no command counts it. Readers accept rows that
carry it, and `push-metrics tail --json` still passes it through when present.

## Viewer payload (`athenaeum viewer --json`)

The recall viewer's data, as one JSON object. `athenaeum viewer --json
[--session ID] [--path DIR] [--cache-dir DIR]` prints it once to stdout and
exits 0. It binds no port and opens no browser. It is the same object the
running viewer serves at `/data.json` for the same `--session`, `--path` and
`--cache-dir`. Use it instead of importing `athenaeum._cmd_viewer`, which is
not an interface.

It is a sibling of the `athenaeum push-metrics tail --json` NDJSON stream: that
stream carries page ids and token costs only, and this object adds the page
names, the six-state classification, the last turn's topics and the server's
liveness state.

**Failure.** If the ledger read fails (`push-metrics tail --json` exits
non-zero or emits a line that is not JSON), the command exits 1, writes the
reason to stderr and writes nothing to stdout, so a reader never parses a
partial object. An empty or missing ledger is not a failure: the object comes
back with empty lists. A caller built against an older athenaeum sees argparse
exit 2 with `unrecognized arguments: --json`.

**Versioning.** `schema_version` is an integer, currently `1`. Adding a key
does not change it. Removing or re-typing a documented key does. Read it before
anything else and refuse a version you do not know. Keys not listed below are
internal and may change without notice.

Top-level keys:

| Key | Type | Meaning |
|---|---|---|
| `schema_version` | integer | The payload version, `1`. |
| `session_id` | string | The `--session` the view is scoped to, or `""` when none was given (every session in the ledger is then included). |
| `has_reference_determination` | boolean | Whether a session-end reference determination record exists in the scope. |
| `pages` | array of page rows | One row per distinct page id seen in the scope, whichever way it arrived. The main list. Sorted by classification (`pulled-cold`, `pushed-recalled`, `breadcrumb`, `pushed`, `unknown-provenance`, `pulled-no-edges`), then by name. |
| `last_turn` | object | The most recent unbidden push (see below). |
| `server_state` | object | Whether the running sidecar server is older than the installed code (see below). |
| `pushed_unbidden` | array of ledger rows | Pages the passive path pushed without being asked (hook or sidecar source). |
| `pulled_deliberately` | array of ledger rows | Pages an explicit `recall` pulled, from records written once the `source` field existed. |
| `overlap` | array of ledger rows | Pages in both of the two lists above. |
| `unknown_provenance` | array of ledger rows | Pages whose only record predates the `source` field, so pushed versus pulled cannot be told. Never counted in the three lists above. |
| `skips` | array of skip objects | Hook budget skips in the scope (see "Hook budget skips" below). `[]` when none. |

The four ledger-row lists are kept for older readers. New readers should use
`pages`.

**Ledger row** (the four lists above): `id`, `tier`, `scope`, `token_cost`
(integer, estimated tokens) and `referenced`.

**Page row** (`pages`): `id`, `tier`, `scope`, `token_cost`, `referenced`,
`classification`, and four fields read from the local wiki: `resolved`
(boolean, false when no page carries the id any more), `name`, `description`
and `path` (absolute path of the page, `""` when unresolved). A row from a
ledger written before the retrieval-cost vocabulary was retired may also carry
`memory_tier`.

`referenced` is `true` or `false` once the session-end reference determination
has run, saying whether the session went on to use the page. It is `null` until
then. That determination runs once, at session end, so on a live session every
row has `referenced: null`. `null` means "not determined yet", never "no".

`classification` is one of six values, tested in this order:

| Value | Meaning |
|---|---|
| `pushed-recalled` | The sidecar pushed the page and the session also pulled it with `recall`. |
| `pushed` | The sidecar pushed the page and the session did not pull it. An unused offer is the system working as designed, not a failure. |
| `unknown-provenance` | Every record naming the page predates the `source` field, so whether it was pushed or pulled cannot be known. A page with any later record is classified from that record instead. |
| `breadcrumb` | Pulled, not pushed, and named in the `related:` edges of a page pushed this session. The push started the thread the session followed. |
| `pulled-no-edges` | Pulled, not pushed, not a breadcrumb, and none of the pages pushed this session carry any `related:` edge. There was nothing to follow, so this says nothing about the pull. |
| `pulled-cold` | Pulled, not pushed, not a breadcrumb, although edges did exist among the pushed pages. The session found it alone. |

"Pulled" means an explicit `recall` call landed on the page. It is not the
reference determination.

**`last_turn`**: `{"present": false}` when the scope has no unbidden push.
Otherwise `present` (true), `ts`, `backend`, `query_hash`, `token_cost`,
`items` (page rows without `referenced`), `topics` (array of strings, or
`null`), `topics_status` (`"ok"` or `"not_instrumented"`, the latter exactly
when `topics` is `null`) and `extractor` (string, `""` when not recorded).

**Why pushed / why not.** Additive keys, so `schema_version` stays `1`. Each
`last_turn.items[]` entry carries `score`, `rank` and `matched_terms` when the
push record had them (see the push-record ledger section above for scales and
for which backends attribute terms). `last_turn.withheld` (array of
`{id, score, reason}`) and `last_turn.withheld_total` (integer) are present only
when the push record carried them. Each `pages[]` entry carries `push_turns`:
one `{ts, score, rank, matched_terms}` object per push record in scope that
pushed the page, oldest first. A field the record lacked is `null`; a page
that was only pulled has `push_turns: []`.

**`server_state`**: `state` is `current`, `stale-server` (the running server
is older than the installed code) or `unknown` (liveness could not be read),
with `running_version` (string) and `installed_version` (string or `null`).

**Auto-memory ids**: a page id of the form `auto-memory/<scope>/<file>.md` (the
shape the push ledger records for auto-memory pages) resolves to the raw memory
file at `<knowledge root>/raw/auto-memory/<scope>/<file>.md`: `resolved` is
`true`, `path` is that file, and `name` and `description` come from its
frontmatter (`name` falls back to the file stem). The id must have exactly two
separators, no `..`, and a `<scope>` made only of letters, digits, `.`, `_` and
`-`. A scope folder (or `raw/auto-memory` itself) that is a symlink is followed
only when `storage.intake_roots` declares it, and a symlinked `raw/` is never
followed; a file that is a symlink leading outside its scope folder is refused. An id whose file is missing or refused
stays `resolved: false` with empty `name`, `description` and `path`. No key is
added, removed or retyped, so `schema_version` stays `1`.

**Hook budget skips (`skips`).** Each element is `{"ts", "step", "elapsed_ms",
"budget_ms"}`, oldest first: `ts` is when the skip was recorded, `step` names
the hook that ran out of its foreground budget (`"user-prompt"` for the
per-turn recall hook), `elapsed_ms` is the wall time spent before the alarm
fired and `budget_ms` the resolved foreground budget in milliseconds. The key
is additive: `schema_version` stays `1`. The per-turn hook writes one skip row
for each timed-out turn, into the same push ledger as a record with
`pushed_count: 0`, `"skip_reason": "budget"` and
`"skipped": {"step", "elapsed_ms", "budget_ms"}`. Like every skip row it holds
no prompt text and no query hash, and nothing is written while the recall kill
switch is on. `push-metrics tail --json` emits it as a
`record_type: "skip"` object (`session_id`, `ts`, `skip_reason`, `step`,
`elapsed_ms`, `budget_ms`), the only skip reason the tail emits; the viewer reads
it from there. The shell session-start hook does not write skip rows (it has no
session id at that point); its budget skips remain in `athenaeum status` only.
The budget alarm can fire after the turn's push row has already been written
but before its text is rendered; that turn then has both a push row and a
`budget` skip row, so the same turn can count as pushed and as skipped.

**Session precision (`precision`, `recent_precision`)**. Two additive keys
built from the session-end reference determination records.

| Key | Type | Meaning |
|---|---|---|
| `precision` | object or `null` | `{"pushed": int, "referenced": int, "value": number or null}` for the `--session`, from its latest reference record. `null` until reference determination has run for that session, and always `null` when no `--session` was given. `value` is the recorded precision (referenced divided by pushed), or `null` when nothing was pushed. |
| `recent_precision` | array | One object per recently ended session: `session_id`, `ts`, `pushed`, `referenced`, `value` (as above). An "ended" session is one with a reference record; a session with several keeps only its latest. **Ordered oldest to newest**, so it plots as a trend line. At most N entries; N is `--recent-sessions` (default 20, `0` gives `[]`). Independent of `--session`. |

`recent_precision` reads only the end of the reference ledger through
`athenaeum push-metrics tail --json --reference-only --last N` (the latest
reference record of each of the last N distinct sessions, oldest first), so
its cost does not grow with the ledger. It is auxiliary: if that call fails the
list is `[]` and the rest of the payload is unaffected.

## See also

- [Intake](../modules/intake.md) — what may be written to `raw/`, and what is refused.
- [Librarian](../modules/librarian.md) — how raw becomes a wiki page.
- [Shape](../modules/shape.md) — the rules a claim must satisfy.
- [Upgrading](../guides/upgrading.md) — what a version bump does to an existing wiki.
