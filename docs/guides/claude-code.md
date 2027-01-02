# Claude Code auto-memory integration

**Reference:** [MCP surface](../modules/mcp.md) · [Intake](../modules/intake.md) · [Recall](../modules/recall.md)

Claude Code ships a first-party "auto-memory" feature: the agent can write
durable notes to `~/.claude/projects/<scope>/memory/` and load them back on
future sessions. This works well inside a single agent but has two gaps when
you run a team or a mix of agents:

1. The notes are scoped to Claude Code — other tools (search, MCP clients, a
   second agent runtime) can't read them.
2. There is no compilation step. Notes accumulate as a flat pile of markdown
   with no entity consolidation, no deduplication, and no conflict surfacing.

Athenaeum fills both gaps. Wire Claude Code's auto-memory directory into
Athenaeum's `raw/` intake tree via symlink, and the existing librarian
pipeline picks the files up, clusters near-duplicates, merges them into
entity wiki pages, and flags contradictions for review. Claude Code keeps
writing the same files it always did; Athenaeum reads them as another intake
source.

This guide is the generic, adopter-facing setup. If you also want a shell-hook
setup (per-turn recall, pre-compact save), see
[`examples/claude-code/README.md`](../../examples/claude-code/README.md).
The two are complementary and can be run together.

## 1. Directory layout

Two trees, one bridged by a symlink per scope:

```
~/.claude/projects/<scope>/memory/       (Claude Code writes here)
    my_first_note.md
    another_note.md
    ...

                 │
                 │  symlink per scope
                 ▼

~/knowledge/raw/auto-memory/<scope>/     (Athenaeum reads here)
    my_first_note.md        -> ../../../.claude/projects/<scope>/memory/my_first_note.md
    another_note.md         -> ...
```

`<scope>` is whatever Claude Code calls the project — typically the
flattened working-directory path (e.g. `-Users-you-Code` for work started
in `/Users/<you>/Code`). You can have many scopes; symlink each
independently.

Athenaeum discovers auto-memory files under any `raw/auto-memory/<scope>/`
directory (see `athenaeum.librarian.discover_auto_memory_files`). The scope
name is propagated through the pipeline as `origin_scope` on each
source entry so you can trace a consolidated wiki claim back to the
project it came from.

## 2. Symlink setup

Copy [`examples/claude-code/setup-symlinks.sh`](../../examples/claude-code/setup-symlinks.sh)
or paste the inline version below. It is idempotent and supports a dry run.

```bash
#!/usr/bin/env bash
# setup-symlinks.sh — bridge ~/.claude/projects/*/memory into Athenaeum raw/
set -euo pipefail

KNOWLEDGE_ROOT="${KNOWLEDGE_ROOT:-$HOME/knowledge}"
CLAUDE_PROJECTS="${CLAUDE_PROJECTS:-$HOME/.claude/projects}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      echo "Usage: $0 [--dry-run]"
      echo "  KNOWLEDGE_ROOT  (default: \$HOME/knowledge)"
      echo "  CLAUDE_PROJECTS (default: \$HOME/.claude/projects)"
      exit 0
      ;;
  esac
done

run() { [ "$DRY_RUN" -eq 1 ] && echo "DRY: $*" || "$@"; }

AUTO_ROOT="$KNOWLEDGE_ROOT/raw/auto-memory"
run mkdir -p "$AUTO_ROOT"

[ -d "$CLAUDE_PROJECTS" ] || { echo "No $CLAUDE_PROJECTS — skipping."; exit 0; }

for project_dir in "$CLAUDE_PROJECTS"/*/; do
  scope="$(basename "$project_dir")"
  src="$project_dir/memory"
  dest="$AUTO_ROOT/$scope"
  [ -d "$src" ] || continue
  if [ -L "$dest" ]; then
    current="$(readlink "$dest")"
    [ "$current" = "$src" ] && continue
    echo "WARN: $dest points at $current, expected $src — skipping"
    continue
  fi
  if [ -e "$dest" ]; then
    echo "WARN: $dest exists and is not a symlink — skipping"
    continue
  fi
  run ln -s "$src" "$dest"
  echo "linked $scope"
done
```

Run it:

```bash
bash examples/claude-code/setup-symlinks.sh --dry-run   # preview
bash examples/claude-code/setup-symlinks.sh             # apply
```

Safe to re-run after new Claude Code projects appear; existing valid symlinks
are left alone.

### Which symlinks are followed

The store follows a symlinked folder under `raw/` only when the folder it leads
to is listed under `storage.intake_roots` in `athenaeum.yaml`:

```yaml
storage:
  intake_roots:
    - link: raw/auto-memory/my-project        # the symlink, relative to the knowledge directory
      target: /path/to/my-project/memory      # the folder it leads to (absolute; ~ is expanded)
```

- **Recorded once.** The first `athenaeum run` after you upgrade writes this list
  for you from the links it finds at each intake root (`raw/auto-memory` by
  default) and one level below it, and logs each one. It does that one time. If
  it finds none it writes an empty list. Read the list it wrote: every folder on
  it will be read, so delete an entry you did not expect.
- **Then only what is listed.** A link you add later, for example by re-running
  the script above for a new project, is refused until you add its entry.
  `athenaeum doctor` names every linked folder that is not listed, with the
  `link` and `target` to paste.
- **One place, one folder.** Only the link at the listed `link` place is
  followed, and only while it leads to exactly the listed folder, judged by
  device and inode, not by the path text. Another link to the same folder is
  refused, and so is a link into a subfolder of it. Pointing the link somewhere
  else, or replacing the folder with another one at the same path, closes it
  until the store is reopened with the list corrected. `raw/auto-memory` itself
  may be the link.
- **Read only, except one delete.** The store reads and lists files under a listed
  folder. It never creates, replaces or moves anything there. The one exception is
  `athenaeum retire`: when a raw file there has been compiled into a wiki page, the
  retire pass deletes that file. The delete is addressed to the folder's own
  location at its real path, never through the symlink under `raw/`, and only while
  the symlink still leads to the listed folder. Without `--apply` it only reports.
  The files in that folder are not in your knowledge directory's git history. Each one
  is copied to the undo area before it is deleted, so it can be restored within the undo
  window (`librarian.undo_window_days`); after that the restore point is the folder's own
  medium (a backup, a snapshot, the sync service's trash). The `MEMORY.md` beside a retired file is left as it is, so it can keep a
  pointer to a file that is gone.
- **Never followed:** a symlinked folder that is not listed, any symlink stored
  inside a listed folder (it cannot be listed either: link that folder from
  `raw/` directly), a symlinked file that leads into a listed folder, and a
  symlinked folder anywhere outside `raw/`.
- **Never used as a target:** your home directory or any folder that contains it
  (the filesystem root included), and any folder that is, is inside, or contains
  the machine-local cache, the knowledge directory or another storage location.
- **`athenaeum doctor`** also names a listed entry that no link leads to, and a
  link stored inside a listed folder.

### Folders named in `recall.extra_intake_roots` by absolute path

An entry of `recall.extra_intake_roots` that is an absolute path (a `~` is
expanded) names a folder with no link under `raw/`. It is declared by being
configured: you add nothing to `storage.intake_roots`, and a configuration that
already names one keeps working after an upgrade. The store reads it exactly as
it reads a listed link, read only and with the same one delete for `athenaeum
retire`, and it is judged by device and inode, so replacing the folder with
another one at the same path closes it.

An absolute entry that is missing, or is not a folder, stops the configuration
load with a message naming the path, so a typo or an unmounted drive is not read
as an empty intake. A relative entry that does not exist yet is still only
warned about. An entry inside the knowledge directory is ordinary store content
and is not declared. The same refusals as for a listed target apply (your home
directory, the cache, the knowledge directory). `athenaeum doctor` names any
configured entry that is not used and why.
- A symlinked *file* is followed only to a file of the same kind in the same
  directory tree (a raw file to a raw file, a page to a page), and nothing is
  appended through one.

## 3. Citation policy (optional but recommended)

Athenaeum can ingest auto-memory files with any content. But if you want the
consolidated wiki to cite back to the original Claude Code turn that
produced each fact, add YAML frontmatter with `sources[]` entries to your
auto-memory files. The librarian's merge pass propagates these citations
verbatim into the consolidated wiki entry.

> **Claude Code's native writer emits four keys by default** — `name`,
> `description`, `metadata.type`, and (2.1.214+) `modified` — and nothing in
> that set carries provenance. Left alone, a natively-written memory therefore
> reaches the librarian with neither `sources[]` nor `originSessionId`, which
> is the gap origin-session recovery exists to close.
>
> **Those four keys are a prompt convention, not a writer-enforced schema.**
> Memory files are authored with the ordinary `Write` tool rather than
> serialized through a fixed struct, so additional frontmatter keys can be
> written and they persist verbatim into `raw/auto-memory/`. A project or user
> `CLAUDE.md` can therefore instruct the writer to stamp `originSessionId`
> (and the other fields in the table below), and a natively-written memory
> *can* opt into this path. Verified end-to-end: a memory written with
> `originSessionId`, `claim_kind` and `sources[]` was claimed by discovery,
> compiled, and retired into a wiki entry carrying a populated `sources[]`
> where the native default would have left it empty.
>
> Prefer this to recovery where you can get it — `intake` gates recovery on
> `origin_session_id is None and not sources`, so a declared session id wins,
> and unlike recovery it never depends on file mtimes surviving the operator's
> sync method. But treat it as an *optimization over* recovery, never a
> replacement: compliance is best-effort per session, and whether the extra
> keys survive a Claude Code rewrite is not established — it stamps a
> `modified` timestamp (2.1.214+), which implies it does touch frontmatter on
> files that have it. Recovery remains the backstop for every file the
> convention missed.
>
> Stamp only keys this path actually reads (see the field reference below).
> Extra keys are harmless but inert — they persist in `raw/` and are discarded
> at compile.
>
> Provenance for natively-written memories comes from **origin-session
> recovery at intake** instead, which needs nothing from the memory file. Athenaeum resolves the session that wrote it from the
> scope's own transcripts — exactly, when a transcript shows a writing
> tool-use naming the file; otherwise from a unique write-time window — and
> feeds the recovered session into the same `_am_as_implicit_source` fallback
> the `sources[]` path falls back to. When neither resolves unambiguously
> (transcript rolled off, or two concurrent sessions in one project) the
> memory keeps `sources: []` rather than being attributed to a guess.
>
> Recovery supplies an **origin, not a verdict**: the claim keeps the honest
> `inferred` `source_type` until `transcript_verify.verify_user_stated`
> confirms it against the transcript itself.
>
> **Intake back-fills the recovered `originSessionId` onto the file itself**,
> not only into the in-memory record discovery returns. Before this, a
> successful recovery helped only the SAME run's
> merge/compile pass — the file on disk still declared no session, so the
> `correct_*` provenance gate (which reads a member's own frontmatter, not a
> recomputed recovery) refused it with "no origin session recorded" on every
> later run, even while the originating transcript still existed. Now, the
> first run that recovers a session for a file also writes
> `originSessionId: <id>` into that file's frontmatter — a plain textual
> insertion that touches no other key or body byte, so a file already
> carrying the key is never rewritten (idempotent) and a run that resolves
> nothing writes nothing. The write only happens under the caller's own
> already-held `RunLock` (never dry-run), mirroring the single-appender
> guard `athenaeum.verdicts` already enforces.

Required/recommended fields:

| Field             | Required | Description                                                                 |
|-------------------|----------|-----------------------------------------------------------------------------|
| `name`            | yes      | Short memory slug, e.g. `project_acme_corp`                                 |
| `description`     | yes      | One-line summary                                                            |
| `type`            | no       | One of `project`, `reference`, `feedback`, `user` (matches file prefix)     |
| `originSessionId` | yes (strict) | Claude Code session UUID that produced this memory                      |
| `originTurn`      | yes (strict) | Turn index within that session                                          |
| `sources[]`       | append-only | List of source maps with `session`, `turn`, optional `excerpt`          |

### Full field reference

Every frontmatter key read off an auto-memory file by
`intake.discover_auto_memory_files` — the keys that reach an `AutoMemoryFile`
and act somewhere in the compile, whether during clustering, merge, resolution,
or on the rendered page. (Most do their work upstream and never appear in the
compiled entry's own frontmatter.) All are optional unless the table above
marks them required, and **all fail open**: an unrecognized value is logged at
debug and discarded, the compile continues, so a guessed value is worse than an
omitted key.

> **This is the auto-memory path only.** Athenaeum has a second, separate
> intake path for entity-schema pages (`tier0_handle_upsert` → `WikiEntity`),
> which reads a different key set with different defaults — including `access`,
> `tags` and `aliases`, whose vocabularies each operator defines in their own
> `wiki/_schema/`. **None of those three is read off an auto-memory file**, so
> stamping them on a memory does nothing. Don't carry a key across from one
> table to the other, and read your own store's vocabularies via the
> `entity_schema` MCP tool rather than copying another deployment's.

The vocabularies below are core-code constants, identical in every deployment.

| Field | Vocabulary / shape | Absent or invalid |
|---|---|---|
| `metadata.type` | `feedback` \| `project` \| `reference` \| `user` \| `recall`. **Only a fallback**: the primary claim path is the filename (`<type>_<slug>.md`, `AUTO_MEMORY_FILE_RE`), and frontmatter is consulted only when the filename misses — which is the normal case for Claude Code, whose writer names files `<kebab-slug>.md`. A top-level `memory_type` is read as a further fallback, and a scalar `metadata: feedback` is tolerated. | With neither a conforming filename nor a recognized declared type, the file is **silently skipped** — not routed anywhere else. It becomes invisible to every discovery path. This is the one field whose absence loses the memory outright. |
| `originSessionId` | Claude Code session UUID — the basename of the scope's `~/.claude/projects/<scope>/<uuid>.jsonl` transcript. | Origin-session recovery runs instead, resolving from the scope's transcripts and the file's mtime. |
| `originTurn` | Integer turn index within that session. | Omitted from the synthesized source ref; the session alone still resolves. |
| `sources[]` | List of maps: `session`, optional `turn`, optional `excerpt`, plus `source_type` / `source_ref`. Deduped on `(session, turn)`. | Falls back to a synthetic source built from `originSessionId`, then to recovery. Empty at every stage ⇒ `sources: []` on the compiled page. |
| `source_type` | `user-stated` \| `agent-observed` \| `external` \| `document` \| `inferred` \| `model-prior`. `agent-observed`, `inferred` and `model-prior` are the AI-attributed channels and should carry `model:`. | Defaults to `inferred` — the honest fallback for an origin that cannot be established. Never silently promoted to `user-stated`. |
| `source_ref` | Free-form ref: a URL, an issue ref, or a `<session>#turn<N>`. Never the raw `auto-memory/...` filename — that shape is rejected. | Back-filled from session + turn. |
| `claim_kind` | `fact` \| `observation` \| `opinion` \| `decision` \| `policy` \| `definition`. Drives the resolver's stance short-circuit; `opinion` routes a conflicting pair to `attribute_both` rather than picking a winner. **An author-supplied value is never overwritten and skips the classifier's LLM call entirely** (`memory_passes.stamp_unclassified_claim_kinds`). | The nightly run classifies it in one cheap LLM call and stamps it once. On failure, `""` (unclassified) — the resolver's LLM path decides as before. An out-of-vocabulary value logs a debug breadcrumb and is discarded. |
| `valid_from` / `valid_until` | ISO dates bounding the claim's validity. Travel with the claim into each compiled source record, so validity is per-claim rather than per-page. | Unbounded. |
| `model` | The model that produced the claim. Expected on the AI-attributed `source_type` channels; validation is fail-open, so it is not enforced. | `""`. |
| `on_behalf_of` | Who the claim was made for. | `""`. |
| `asserter` | Structured asserter annotation. | `{}`. |
| `bucket` | `daily` \| `weekly` \| `durable` — the decay bucket, set at intake and carried onto the compiled page (first non-empty active member wins). | `""`, discarded fail-open like the rest. (An invalid bucket *is* rejected outright — but only on the `remember()` MCP write and correction records, which is a different path from the memory files this section is about.) |
| `supersedes` / `superseded_by` / `refines` | Ref to another memory or entity. | Unset; no supersession edge is drawn. |
| `deprecated` | Truthy marker. | Not deprecated. |
| `ephemeral` | `true` \| `1` \| `yes` \| `on`. **Drops the file from intake entirely**, before clustering — the documented way to write a memory you do not want ingested. | Not ephemeral. Note the file can still be dropped without this flag: two or more configured operational markers co-occurring in `name`/`description`/body classify it as ephemeral too (that path is deployment-configured). |
| `modified` | ISO timestamp. Claude Code's native writer stamps it automatically (2.1.214+); read as the write-time signal feeding origin-session recovery. | Recovery falls back to the file's mtime. |

**Read on the entity path only, *not* here:** `observed_at`, `access`, `tags`,
`aliases`, `created`, `updated`. Stamping any of them on an auto-memory file is
a no-op the compile discards.

A `CLAUDE.md` convention that stamps `originSessionId` and `claim_kind`
captures most of the available value in two lines. What each one buys:

- `claim_kind` — **saves one LLM call per memory, once ever.** The nightly run
  otherwise classifies each unclassified file in a cheap Haiku call and stamps
  the result back into the file; a valid author-supplied value is skipped
  outright, and the run-loop wrapper short-circuits before even re-reading the
  frontmatter.
- `originSessionId` — saves transcript-scanning I/O, not tokens
  (`session_recovery` makes no LLM call), and beats recovery on accuracy
  wherever mtimes stop reflecting write time.

Add `originTurn` too if the writer can determine it reliably — the Section 4
validator checks for it alongside `originSessionId`, and it sharpens the
synthesized `<session>#turn<N>` ref. A *wrong* turn index is worse than an
absent one, though, so omit it rather than guess (and trim the template's check
if your writer cannot supply it).

Hand-authoring `sources[]` is **not** recommended: choosing `source_type`
correctly means checking the claim against the transcript, which is
`transcript_verify.verify_user_stated`'s job, and a confidently-wrong
`external` is worse than a recovered `inferred`.

Example file (see also
[`examples/claude-code/auto-memory-frontmatter.example.md`](../../examples/claude-code/auto-memory-frontmatter.example.md)):

```markdown
---
name: project_acme_corp
description: Acme Corp is a Series B logistics platform led by Priya Shah.
type: project
originSessionId: 01JZ8X6P4Q2K7N1F8V4S9W3R0T
originTurn: 12
sources:
  - session: 01JZ8X6P4Q2K7N1F8V4S9W3R0T
    turn: 12
    excerpt: "Priya confirmed the Series B closed 2026-03-12."
---

Acme Corp is a Series B logistics platform. Priya Shah is the CEO;
she confirmed the Series B close date in session turn 12.
```

**Citation-strict vs. permissive.** Athenaeum ingests uncited files fine —
they just land in the consolidated wiki, relying on origin-session recovery
(above) for provenance. If you want to enforce "every fact carries a source"
for the intake you *do* control, run the stop-hook validator (Section 4) to
warn when auto-memory files lack `originSessionId`/`originTurn`. The
validator can be made blocking or non-blocking; start non-blocking while you
bootstrap the habit. Point it at your adapter's or your own output —
running it blocking over `*/memory/*.md` fails on every natively-written
file by construction, for a field that writer cannot emit.

**Append-only `sources[]`.** When Claude Code later adds a corroborating
turn to an existing memory, append a new entry to `sources[]` rather than
rewriting the list. The merge pass dedupes by `(session, turn)` so duplicate
appends are harmless, but rewrites destroy provenance.

## 4. Stop-hook validator template

A Claude Code `Stop` hook can check auto-memory frontmatter at session end
and warn (or fail) on missing citation fields. Generic template in
[`examples/claude-code/stop-hook-validate.sh`](../../examples/claude-code/stop-hook-validate.sh):

```bash
#!/usr/bin/env bash
# stop-hook-validate.sh — warn when auto-memory files lack citation fields
set -euo pipefail

CLAUDE_PROJECTS="${CLAUDE_PROJECTS:-$HOME/.claude/projects}"
MODE="${VALIDATE_MODE:-warn}"   # warn | block

bad=0
while IFS= read -r -d '' file; do
  fm="$(awk '/^---$/{c++; next} c==1' "$file" 2>/dev/null || true)"
  for field in originSessionId originTurn; do
    if ! grep -qE "^${field}:" <<<"$fm"; then
      echo "WARN: $file missing $field" >&2
      bad=$((bad + 1))
    fi
  done
done < <(find "$CLAUDE_PROJECTS" -path '*/memory/*.md' -print0 2>/dev/null)

if [ "$bad" -gt 0 ] && [ "$MODE" = "block" ]; then
  echo "Citation policy: $bad violation(s); set VALIDATE_MODE=warn to downgrade." >&2
  exit 2
fi
exit 0
```

Wire it into `~/.claude/settings.json` as a `Stop` hook. Start with
`VALIDATE_MODE=warn`; promote to `block` once your memories are citing
consistently.

## 5. How the librarian ingests and consolidates

Once the symlinks are in place, the normal `athenaeum run` pipeline handles
the rest. Five steps, all existing code:

1. **Discover.** `athenaeum.librarian.discover_auto_memory_files` walks
   `raw/auto-memory/<scope>/` and returns parsed `AutoMemoryFile` records
   (frontmatter + body + computed slug).
2. **Cluster.** `athenaeum.clusters.cluster_auto_memory_files` embeds each
   record with the vector backend and groups near-duplicates using a
   tunable cosine threshold. Output: a cluster JSONL you can inspect with
   `athenaeum run --cluster-only`.
3. **Merge.** `athenaeum.merge.merge_clusters_to_wiki` writes one
   consolidated wiki entry per cluster at `wiki/auto-<topic-slug>.md`,
   propagating `origin_scope` per source and union-ing `sources[]` with
   `(session, turn)` dedupe. Size-1 clusters still produce an entry.
   Source frontmatter stays untouched. A cluster that already has a page
   keeps that page's file name when memories join it. A page under another
   name counts as the cluster's own only when every member its headings
   record is in the cluster. The page at the name the cluster's files give
   is also rewritten when it records more members of this cluster than of
   any other. Any other page is not written over.
   When the members change, text you added to the page is kept under
   `## Kept from the earlier page`. A list in the cache of the machine
   that compiles tells whether somebody edited the page: on a page nobody
   edited, what a memory no longer says goes, and so does the text of a
   memory that is gone. When you edited the page and a memory changed as
   well, or when another machine compiled it last, the old wording of that
   memory is kept too: remove it under that heading. Text you add inside the section of
   a memory goes when that memory is deleted.
4. **Detect contradictions.** `athenaeum.contradictions.detect_contradictions`
   (C4) flags clusters where the consolidated wiki makes claims that
   disagree with one or more source files. Flagged clusters surface in
   `wiki/_pending_questions.md` and carry a `contradictions_detected: true`
   marker on the wiki entry.
5. **Answer escalations.** Unresolved contradictions and ambiguities wait
   in `wiki/_pending_questions.md`. You resolve them by editing the file
   directly, or via the `resolve_question` MCP tool (which records the
   answer as a decision-answer file under `raw/answers/`, see
   [`docs/design/contradiction-detection.md`](../design/contradiction-detection.md#decision-answer-files-unified-decision-resolution-as-intake-athenaeum908));
   `athenaeum ingest-answers` then applies it deterministically and folds
   the resolution back into the wiki.

All five steps run from a single `athenaeum run`. You can inspect any stage
in isolation with `--cluster-only` or `--merge-only`.

**Which provider runs the compile.** `athenaeum init` picks (and prints) the
LLM provider a fresh knowledge directory compiles against: with no
`ANTHROPIC_API_KEY` set, it selects the Claude Code subscription login
(`llm.provider: claude-cli`) when a logged-in `claude` binary is already on
`PATH`, so step 5 below draws on your Claude Code plan's usage limits
instead of a metered API bill — no key to manage for a first compile. With
`ANTHROPIC_API_KEY` set, compiles use the Anthropic API and bill against
that key as before. See
[Installing Athenaeum](install.md#i-want-a-knowledge-directory-to-start-from) for
the full three-way selection (including the case where neither is
available, and what `athenaeum doctor` reports then).

## 6. Quick start

```bash
# 1. Install Athenaeum (see docs/guides/install.md) and initialise a
#    knowledge base
athenaeum init --path ~/knowledge

# 2. Bridge Claude Code auto-memory into raw/
bash examples/claude-code/setup-symlinks.sh --dry-run   # preview
bash examples/claude-code/setup-symlinks.sh             # apply

# 3. (Optional) Add the citation validator as a Claude Code Stop hook
#    Edit ~/.claude/settings.json — add a hook entry pointing at
#    examples/claude-code/stop-hook-validate.sh

# 4. Use Claude Code normally. Each memory write lands in
#    ~/.claude/projects/<scope>/memory/ and is immediately visible under
#    ~/knowledge/raw/auto-memory/<scope>/ via the symlink.

# 5. Compile raw → wiki
athenaeum run --path ~/knowledge

# 6. Inspect the consolidated entities
ls ~/knowledge/wiki/auto-*.md
```

Run step 5 on whatever cadence suits you: manually between sessions, via
cron/launchd, or as a post-session hook. The pipeline is idempotent — files
already consolidated are skipped on re-runs.

## 7. Per-turn push and the recall instruction line

If you also run the per-turn recall hook (`athenaeum-claude-hook`, see
[Per-turn recall via hooks](sidecar.md)), each message starts with a
`[Knowledge context]` block. It lists the matching wiki pages as
`name — description` bullets and ends with an excerpt of the top match: the
passage of that page which matched the message, under a
`Top match, excerpt of "<name>":` line. A message whose answer is in that
passage needs no further lookup.

The excerpt is bounded three ways:

- its length, `ATHENAEUM_PUSH_EXCERPT_CHARS` or `recall.push_excerpt_chars`
  in `athenaeum.yaml` (default `600`, at most `2000`; `0` turns it off);
- the per-turn token budget, which the bullets fill first;
- Claude Code's 10,000-character cap on a hook's injected context. Past that
  cap Claude Code would show the agent only a file path and a preview, so the
  excerpt is shortened, or left out, to stay under it.

After the excerpt comes a short block of linked pages, under a
`Linked from the matches above:` line: the pages the matched pages'
`related` links point to, as `name — description` lines. The answer to a task
is often one link away from what the message matched, so these name it
without a lookup. The block lists at most six pages, never one the bullets
already name, and the links of the best match come first. A store whose pages
carry no `related` links gets no block. It takes only the room the token budget
and the 10,000-character cap leave after the bullets and the excerpt.

**The previous turn.** The hook picks the pages by extracting search topics
from your message. A follow-up such as "close it" or "what about the second
one?" names nothing to search for on its own, so the extractor is also given
the previous turn: your previous message and the end of the assistant's last
reply, each cut to 1,500 characters, read from the session transcript Claude
Code passes to the hook. It is one extractor call per turn, as before, with
about 450 more input tokens on average. A message under 8 characters, which
used to get no push at all, is now searched when a previous turn exists. Only
the one previous turn is carried, never a running list of earlier topics.
When the transcript is missing or cannot be read, the hook falls back to your
message alone and the prompt is never held up. In
[the measurement](../measurements/context-carryover-round1-2026-11-21.md)
this raised the share of relevant pages the push surfaced, with no measurable
harm on turns that change subject.

It is on by default. Turn it off with `ATHENAEUM_PUSH_CONTEXT_CARRYOVER=0`,
set in the environment the hook runs in or in the hook cache's `config.env`
(the hook does not read `athenaeum.yaml` for this switch). Off, the extractor
sees your message alone and messages under 8 characters get no push, exactly
as before. The extractor is a model call, so this previous turn is also
what reaches the model provider; the
[security posture](../design/security-posture.md) page lists it.

The push gives the agent a pointer; the agent still has to follow it when the
excerpt is not enough. Add this line to your instruction file
(`~/.claude/CLAUDE.md` for every project, or a project's own `CLAUDE.md`):

```text
When a `[Knowledge context]` item pushed into your turn looks relevant, call `recall` yourself with its name or the task's key terms before you answer, and read what it returns.
```

It is in `examples/claude-code/CLAUDE.md.example`, which the setup steps in
[Per-turn recall via hooks](sidecar.md) have you copy. It costs one line of
context per session. In testing it never lowered accuracy, and it helped most
on tasks that never mention memory.

## 8. Optional: turn off native auto-memory beside the push

With athenaeum's per-turn push installed (section 7), Claude Code's own
auto-memory is a cost without a measured benefit. In the
[combined push grid](../measurements/combined-push-grid-2026-11-21.md),
leaving native auto-memory on beside the shipped push cost 30 to 70% more per
correct answer, at both corpus sizes and on both models, with the same
correctness within noise. The agent opened a native memory file in 0 of 330
sessions with it on, while the memory index was loaded into every one of them.

This is a recommendation, not a default: neither the plugin nor the hook
scripts change it, and native auto-memory stays on unless you turn it off.

**How to turn it off.** Set the environment variable
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` for Claude Code. Either export it in the
shell that starts `claude`, or put it in the `env` block of a Claude Code
settings file such as `~/.claude/settings.json` (the `env` block is a standard
Claude Code settings key, see
[Claude Code settings](https://code.claude.com/docs/en/settings)):

```json
{
  "env": {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"
  }
}
```

To turn it back on, remove the variable.

**What it stops.** Claude Code loads no auto memory, and new auto-memory topic
files stop accruing. Those files are what section 2 bridges
into `raw/auto-memory/<scope>/`, so the librarian stops receiving new files
from that source. Files already written stay on disk and stay readable, and the
librarian keeps ingesting them. The grid measured no benefit from reading native
memory beside the push; it did not measure the value of the intake, so whether
that intake is worth the extra cost is your call. If you rely on it, leave
native auto-memory on.

**What it leaves alone.** The setting is about native auto-memory only. The
per-turn push, the `recall` tool and your existing `CLAUDE.md` files are
separate mechanisms and keep working.

**Evidence that it leaves them alone.** The grid's `SOFF` arm was defined as
the real hook's push, with the "Per-turn push" section of
`examples/claude-code/CLAUDE.md.example` as the working directory's
`CLAUDE.md`, `recall` available, and native auto-memory disabled. The report
records that no `SOFF` session loaded any auto memory, and that every `SOFF`
session called `recall` (36 of 36 in the 1,000- and 3,000-page cells, in
sequences of a `ToolSearch` followed by one to three `recall` calls), so the
push, `recall` and the `CLAUDE.md` instruction line all took effect with the
setting on.

**How to check on your own install.** Start a session with the variable set and
send a message that names something in your knowledge directory:

- The reply's context should still begin with the `[Knowledge context]` block
  from the hook (section 7), so the push is unaffected.
- The agent should still be able to call `recall`.
- Your `CLAUDE.md` instructions should still apply; ask the agent what the
  `CLAUDE.md` in the working directory says.
- The session should not show a loaded memory index, and no new files should
  appear under `~/.claude/projects/<scope>/memory/` afterwards.

## See also

- [`examples/claude-code/README.md`](../../examples/claude-code/README.md) — per-turn recall hooks (complementary to this guide)
- [`docs/design/recall-architecture.md`](../design/recall-architecture.md) — hybrid FTS5 + vector recall details
- [`docs/why-athenaeum.md`](../why-athenaeum.md) — design rationale for the intake/compile split
