# The source → raw-intake adapter contract

Athenaeum's raw-intake tree is the seam any external source uses to feed
data into the wiki. The rule is structural, not trust-based (see
[`docs/why-athenaeum.md`](../why-athenaeum.md)): **a source may only _append_ a
raw file to the intake tree; a separate compiler — the librarian — is the only
writer to the wiki.** An "adapter" is any script or integration that turns some
external source (an API, an export file, a message feed, a scraper) into
raw-intake files shaped so the librarian can compile them.

This document is that contract. It is deliberately narrow and stable:
athenaeum's OSS surface stops at **the on-disk raw-intake shape and the
commands that read back from it** — everything downstream (clustering, merge,
contradiction detection, retirement) is the librarian's job, not the adapter's (see
[`docs/design/provenance-shape.md`](../design/provenance-shape.md) §6, "Enricher Protocol").

## The contract in four statements

1. **The whole contract is the file shape plus the deployment's vocabulary.**
   Sections 1 to 3 below spell out both file shapes completely: the filename
   pattern as a literal regular expression, every required and optional key, and
   the version table (see "Format versions"). A producer in any language, with no
   athenaeum code, can write them. The deployment's vocabulary (the page types it
   declares and the fields its corrections allowlist accepts) is read from the
   deployment, and `athenaeum intake check` tells you which of yours it does not know.
2. **No engine import, no pinned version.** A producer does not import athenaeum
   and does not depend on an athenaeum version to write a file. Engine helpers
   exist for code that already lives inside the engine; they are not how a file is
   written, and nothing here asks a producer to call one.
3. **Test with `athenaeum intake check`** against the real configuration of the
   deployment you write to: see "Checking what you wrote".
4. **Read back through the CLI or MCP**, never by opening wiki files, and never
   write under `wiki/`: see "Reading back".

> **Want a guided walkthrough instead of a spec?** The bundled
> [`adapter-authoring`](../../skills/adapter-authoring/SKILL.md) skill teaches an
> agent (or a human) how to build a custom adapter step by step. This document
> is the reference it points at.

---

## Two intake lanes

There are two intake conventions. Pick the one that matches your source.

| | **Lane A — entity intake** | **Lane B — auto-memory intake** |
|---|---|---|
| Path | `raw/<source>/<timestamp>-<uuid8>.md` | `raw/auto-memory/<scope>/<prefix>_<slug>.md` |
| Compilation | tiered compile → entity wiki pages | cluster → merge → `wiki/auto-*.md` |
| Write path | direct file drop, or the MCP `remember` tool | direct file drop |
| Best for | **most new adapters** — any external source of facts | agent session-memory bridges (e.g. Claude Code) |

**If in doubt, use Lane A.** It is the general-purpose seam, it can be written
by a plain file write or by the MCP `remember` tool, and it flows through the full tiered
compile. Lane B is a specialised lane for bridging an agent runtime's own
first-party memory directory; it is documented end to end, with a complete
worked example, in
[`docs/guides/claude-code.md`](../guides/claude-code.md) — read that if
your "source" is really an agent's memory folder.

The rest of this document specifies **Lane A**.

A third lane exists for a specific kind of writer: one that already knows the
exact target entity, attribute, and value it wants changed (a monitor, a bulk
graph writer, an enrichment service). **Lane C — field corrections** is not a
new write path — it is a `.jsonl` file recognized by shape inside the SAME
Lane A `raw/<source>/` tree, giving that writer a conformance format to enter
the tier ladder at its cheapest, LLM-free rung. See
[`docs/design/field-corrections.md`](../design/field-corrections.md).

---

## 1. Location and filename

Write each intake file to:

```
<knowledge-root>/raw/<source>/<timestamp>-<uuid8>.md
```

- **`<source>`** is a stable, human-readable name for your adapter — it becomes
  the intake subdirectory and is carried through the pipeline so a compiled
  wiki claim can be traced back to the adapter that produced it. Keep it to
  alphanumerics plus `-`/`_` (the MCP `remember` tool sanitises to exactly that
  set). Examples: `raw/press-releases/`, `raw/crm-export/`, `raw/notes/`.
- **`<timestamp>`** is UTC, formatted `YYYYMMDDTHHMMSSZ`.
- **`<uuid8>`** is 8 lowercase hexadecimal characters, random per file (in
  Python `secrets.token_hex(4)`; in a shell `openssl rand -hex 4`). It is not a
  page uid: page uids are 16 characters and the filename pattern does not accept them.

The filename pattern, as a literal regular expression, matched
case-insensitively:

```
^(\d{8}T\d{6}Z?)-([0-9a-f]{8})\.(?:md|jsonl)$
```

The first group is the timestamp, the second the uuid8. A test keeps this literal
equal to the engine's own pattern. A file whose name does not match is still
discovered (with an empty timestamp and uuid), but the canonical name is what
tooling expects and what keeps files naturally time-ordered; `athenaeum intake
check` warns about it. The extension is `.md` for the prose shape (section 2) and
`.jsonl` for the batch-correction shape (section 3).

**Reserved names.** `raw/answers/` is skipped by discovery — it holds
resolution *output*, not new intake — as is any `.gitkeep`. Do not write your
adapter's files there. `raw/auto-memory/` is Lane B's tree; keep Lane A adapters
in their own `raw/<source>/` subdirectory.

`athenaeum init` scaffolds `raw/` (and `raw/sessions/`, `raw/auto-memory/`) so a
fresh knowledge root is ready to receive intake.

---

## 2. Prose shape (`.md`)

A prose raw-intake file is **YAML frontmatter + a markdown body**:

```markdown
---
name: "acme-widget-launch"
description: "Acme announced the Widget on 2026-01-15."
source: "external:https://example.com/press/widget-launch"
---

# Acme Widget launch

Acme announced the Widget on 2026-01-15. Every claim in the body should be
traceable to the declared `source`.
```

The frontmatter is a YAML mapping between two `---` lines at the very start of
the file. Quote every string value (a JSON string such as `"a: b # c"` is a valid
YAML double-quoted scalar), because an unquoted colon, `#` or leading `-` changes
what the value means. A frontmatter block that does not parse is compiled as
if it were absent, and `athenaeum intake check` warns about it. The schema is
intentionally **open** — unknown keys round-trip cleanly (tier-0 passthrough
preserves them byte-for-byte), so you can carry adapter-specific metadata without
breaking the compiler.

The keys the compiler reads:

| Field | Required | Purpose |
|---|---|---|
| `source` | **strongly recommended** | Provenance. Scalar `<type>:<ref>` (e.g. `external:<url>`, `api:<vendor>:<date>`, `document:<path>`). Declares the *ultimate* origin of the fact. A file without it is compiled without provenance and `intake check` warns. |
| `name` | optional | Short slug for the entity/topic; helps the compiler place and title the entry. |
| `description` | optional | One-line summary. |
| `type` | optional | A page type the deployment declares (its `types.md`, else the built-in list). An undeclared type is warned about by `intake check`. |
| `uid` | optional | A page uid, only for a file that is already a complete wiki page (`uid`, `type` and `name` all present); such a file is promoted verbatim. Leave it out otherwise. |
| `field_sources` | optional | Per-field / per-value attribution (see [`docs/design/provenance-shape.md`](../design/provenance-shape.md) §2). |
| `access` | optional | Read-time audience label. |
| `intake_format` | optional | The prose format version; absent means `1` (see "Format versions"). |

The body is markdown, free-form. Every claim in it should trace to `source`.

**Cite the ultimate source, never the raw file.** A `source:` of
`raw/notes/…​.md` is wrong — cite the URL, API, document, or person the fact
actually came from. The provenance grammar and the full `source_type`
vocabulary (`external`, `document`, `api:*`, `user-stated`, `agent-observed`,
`model-prior`, …) are specified in
[`docs/design/provenance-shape.md`](../design/provenance-shape.md) §10 and
[`policies/auto-memory-citation.md`](../../policies/auto-memory-citation.md).

Provenance validation is **fail-open**: a malformed or unknown `source_type`
downgrades to `inferred` with a breadcrumb rather than crashing the nightly
compile. Aim to get it right, but a typo will never wedge the pipeline.

---

## 3. Corrections batch shape (`.jsonl`)

A writer that already knows the exact entity, attribute and value it wants
changed (a monitor, a bulk graph writer, an enrichment service) writes a
**corrections batch** instead of prose: a `.jsonl` file in the same
`raw/<source>/` tree, named as in section 1. Each line is one JSON object. Line 1
is the batch header; every later line is one correction. Design and rationale:
[`docs/design/field-corrections.md`](../design/field-corrections.md).

```jsonl
{"record":"batch","schema_version":1,"submitter":"delivery-monitor","batch_id":"20260806T140211Z-9f3ac1d2","created_at":"2026-08-06T14:02:11Z","defaults":{"source":"script:delivery-monitor","observed_at":"2026-08-06T14:02:11Z"}}
{"record":"correction","target":{"type":"person","handle":{"email":"sam@example.org"}},"op":"set","field":"bounced","value":"2026-08-06","note":"permanent delivery failure"}
```

**Batch header (line 1).** The file is a batch only if line 1 parses as JSON,
`record` is `"batch"`, `schema_version` is an integer the engine accepts, and
`batch_id` and `created_at` are non-empty.

| Key | Required | Meaning |
|---|---|---|
| `record` | yes | The literal `"batch"`. |
| `schema_version` | yes | Integer, `1` today (see "Format versions"). |
| `submitter` | yes | Stable name of the writing system; conventionally the `<source>` directory. |
| `batch_id` | yes | Unique; conventionally `<timestamp>-<uuid8>`. |
| `created_at` | yes | RFC 3339 UTC timestamp. |
| `defaults` | optional | Values hoisted into every record: only `source`, `observed_at`, `op` and `field` are read. A record's own key wins. |

**Correction record (lines 2 and later).**

| Key | Required | Meaning |
|---|---|---|
| `record` | yes | The literal `"correction"`. |
| `target` | yes | A non-empty object naming the entity: `{"uid": "…"}`, `{"type": "…", "name": "…"}`, or `{"type": "…", "handle": {"<key>": "<value>"}}`. A proposal the engine resolves; it may refuse it. |
| `op` | yes, or from `defaults` | `set`, `add` or `remove`. |
| `field` | yes, or from `defaults` | The attribute. It must be on the deployment's corrections allowlist; otherwise the record is raised to a higher tier instead of applied. |
| `value` | yes | A scalar, or an object for list-of-object attributes. |
| `source` | yes, or from `defaults` | Provenance, `<type>:<ref>`, as in section 2. |
| `observed_at` | yes, or from `defaults` | RFC 3339 UTC: when you observed the fact. |
| `note` | optional | Free text carried into the audit trail. |
| `usage_class` | optional | A contact-identifier usage class; valid only for an `add` onto a contact-identifier field. |
| `bucket` | optional | `daily`, `weekly` or `durable`: the decay bucket of the target page. |
| `valid_until` | optional | An ISO 8601 date, a suggested expiry for the target page. |
| `correction_id` | optional, ignored | See below. |

Any other key makes the record non-conformant: it is raised to a higher tier
rather than silently dropped, and `intake check` reports it as an error. (The
engine also accepts a few keys it writes itself when it compiles shape rules; a
producer has no use for them.)

**The engine computes every `correction_id`.** It hashes the effective record
(after `defaults` are applied): the schema version, the target, the op, the field
and the value, so `source` and `observed_at` are not part of it. A `correction_id`
you supply is ignored, never trusted and never compared. The consequence is that a
repeated correction is recognised by its content: submitting the same change
again, in the same batch or a later one, is the same correction, and the engine's
own checks decide whether it still changes anything. Leave `correction_id` out.
(`intake check` notes it when you send one.)

---

## 4. Idempotency

Idempotency comes from **convention**, not from a shared dedupe helper an
adapter must call:

- **Write-once, unique filenames.** Each `<timestamp>-<uuid8>.md` is unique per
  write, so an adapter never overwrites a prior intake file. Re-running your
  adapter appends new files; it does not mutate old ones.
- **Do not dedupe against prior intake before writing.** Near-duplicate
  collapsing happens at *compile* time — the librarian clusters near-identical
  files by similarity and merges them into a single wiki entry — so an adapter
  can safely re-emit a fact it has emitted before. The compiler absorbs it.
- **Prefer append over rewrite for corroboration.** If your source re-confirms a
  fact, write a new intake file (or, for list-valued provenance, append a new
  entry to `sources[]`) rather than rewriting an existing file. Rewrites destroy
  provenance; the merge pass dedupes corroborating sources by identity, so
  duplicate appends are harmless.
- **Write atomically.** Write to a same-directory temp file and `os.replace` it
  into place. A crash mid-write must never leave the librarian a half-written
  `---` block to parse. (The MCP `remember` tool writes brand-new unique files,
  so a plain write suffices there; a direct-drop adapter should still prefer the
  atomic pattern shown in the example.)
- **Stay inside `raw/`.** Resolve your target path and verify it is inside the
  `raw/` tree (in Python `Path.is_relative_to`, not a string prefix compare) and never
  under `wiki/`. The wiki has exactly one writer — the librarian.

---

## 5. Compilation reconciliation

Once files are in `raw/<source>/`, a single `athenaeum run` reconciles them.
An adapter does **not** perform any of these steps — it only needs to know they
happen so it can shape its writes sensibly:

1. **Discover** — `discover_raw_files` walks `raw/<source>/` and returns
   `RawFile` records (path, source, timestamp, uuid, content).
2. **Compile** — the tiered pipeline classifies each raw file and creates or
   updates the corresponding entity wiki page. Tier-0 passthrough preserves
   frontmatter byte-for-byte for already-shaped files.
3. **Dedupe / merge** — near-duplicate claims are coalesced; `source` and
   `field_sources` are carried forward and merged (canonical wins per key,
   absorbed-only keys retained) — see
   [`docs/design/conflict-resolution.md`](../design/conflict-resolution.md).
4. **Detect contradictions** — when a new claim disagrees with an existing one,
   the pair surfaces in `wiki/_pending_questions.md` for review rather than
   silently overwriting.
5. **Retire (expiry).** Raw intake is an *expiring queue*, not a permanent
   store: once a fact is folded into the compiled wiki (and is not
   contradiction-flagged or still referenced by an open question), the raw file
   may be retired. Retirement copies the file into the shared undo area, then
   removes it (on a git store also a provenance-snapshot commit and `git rm`): the
   file is recoverable within the undo window (`librarian.undo_window_days`), or
   through your storage medium after it.

The whole pipeline is idempotent: a second `athenaeum run` with no new intake is
a no-op.

---

## Format versions

Each raw file shape carries a version, so the shapes can change without a producer
breaking silently. A file of either shape that declares a version this build does not
accept is **set aside**: it stays where it is (never moved, deleted or modified), it is
not compiled, it does not count toward the backlog or `athenaeum status`, and the run
summary counts it as `unsupported_format` and names it. It is counted again on every
run until the producer or you removes or rewrites it. `athenaeum intake check`
reports the same file as `unsupported-version` and prints the accepted versions.

| Shape | Version key | Current version | Accepted versions | What changed |
|-------|-------------|-----------------|-------------------|--------------|
| Prose (`.md`) | `intake_format` in frontmatter; absent means `1` | `1` | `1` | Version 1 is the shape described in section 2. The key is the engine's own: it is read and never copied onto a compiled page. |
| Corrections batch (`.jsonl`) | `schema_version` on the first line | `1` | `1` | Version 1 is the shape described in section 3. |

For a batch, "declares" means the first line is a JSON object with `"record": "batch"`
and a `schema_version` key whose value is not accepted. A `.jsonl` file whose first
line is not a batch header is ordinary intake, whatever keys it carries. A batch header that fails for any other reason
(for example a missing `batch_id`) is still compiled as ordinary prose.

---

## 6. How to write intake files

There are two supported mechanisms.

### 6a. Direct file drop

Write the file following sections 1 to 4. This works from any language, a cron
job or a shell script, and needs no athenaeum installation. A minimal, synthetic,
runnable example lives at
[`examples/adapters/minimal_adapter.py`](../../examples/adapters/minimal_adapter.py):
it uses only the Python standard library (a test asserts it imports nothing from
`athenaeum`), renders its frontmatter by hand, writes atomically, path-guards, and
declares provenance. Copy it as a starting point.

```bash
python -m athenaeum init --path /tmp/kb            # scaffold raw/ + wiki/
python examples/adapters/minimal_adapter.py /tmp/kb --source press-releases
athenaeum intake check --path /tmp/kb /tmp/kb/raw/press-releases   # accepted?
python -m athenaeum run --path /tmp/kb             # compile raw → wiki
```

Two longer examples read an export you download yourself, a LinkedIn data export and
a Slack workspace export; see [`examples/adapters/README.md`](../../examples/adapters/README.md).

### 6b. The MCP `remember` tool

If your integration can speak the MCP protocol, the `remember` tool exposed by
`athenaeum serve` (see the [MCP memory server](../../README.md#quick-start)
section of the README) is a convenience that writes the file for you. It:

- writes to `raw/<source>/<timestamp>-<uuid8>.md`,
- path-guards the write (stays in `raw/`, never `wiki/`),
- screens content for sensitive material and stamps an `access:` label,
- routes or discards values a rule names before the raw file exists (see
  "Screening" below),
- injects/merges the `source` / `field_sources` provenance frontmatter.

```text
remember(
  content="Acme announced the Widget on 2026-01-15.",
  source="press-releases",
  sources="external:https://example.com/press/widget-launch",
)
```

The `sources=` argument grammar (scalar shorthand, `_source`,
`_field_sources`, and the channel-split extras `_source_type` / `_source_ref` /
`_model` / `_on_behalf_of` / `_asserter`) is specified in
[`docs/design/provenance-shape.md`](../design/provenance-shape.md) §4 and §10.4.

### Screening

A file you drop straight into `raw/` is **not** screened when you write it. It
is screened by the compile run, by the deployment's rules:

- **At the start of each `athenaeum run`**, before the run's first commit, the
  run applies the deployment's `sensitivity.routing` and `storage.routes` rules
  to every raw file it has not yet screened: free-text values and declared
  frontmatter fields are routed to a vault or discarded. The vault record is
  written first, then the raw file is replaced atomically with the screened text.
- **While compiling** a file, the run routes free-text values and drops
  discarded fields again in memory before any tier reads them, so a value a rule
  names does not reach a wiki page.
- **Until then**, the file is on disk as you wrote it, and anything that reads the
  directory sees it: a knowledge directory that is a git repository may commit it,
  a synced folder copies it, and the recall index may pick it up. With at least
  one routing or discard rule configured, the default
  `librarian.hold_unscreened_raw` keeps athenaeum's own whole-directory commits
  from including a raw file that has not yet been screened or processed.
- With no rule that applies, screening changes nothing: the file stays exactly
  as written.

So a producer needs no write helper to be safe: write the file, and the
deployment's rules are applied at compile. What this does not cover: a value that
no recogniser and no declared field identifies is written as given, since a rule
can only act on what it can recognise. The `remember` tool screens earlier, at
write time, so a value is routed before the raw file exists; use it where that
matters more than writing a plain file.

---

## Checking what you wrote

`athenaeum intake check` says, ahead of a compile run, how the engine will treat
each file you wrote, against the real configuration of the deployment you write
to. It is read-only: it takes no lock, makes no model call and writes nothing, and
it never prints a value from your file, only the name of a key.

```sh
athenaeum intake check --path <knowledge-directory> <file-or-directory>...
```

A directory argument means the files raw discovery would look at in it. Add
`--json` for one machine-readable object (`files`, `summary` and `contract`, the
accepted versions). The exit code is `0` when there is no error (warnings and
notes do not fail the check), `1` on any error, and `2` if the check could not run.

For each file it prints the shape the compile run will treat it as (`prose`,
`corrections-batch`, `unsupported-version`, or `not-seen` for a file discovery
ignores), then one line per finding with a severity (`error`, `warning` or
`note`), a stable code and, for a batch, the record ordinal. A prose file the
engine accepts:

```text
raw/notes/20261204T001956Z-677e9efe.md: prose (ordinary intake)
1 file(s): 0 error(s), 0 warning(s), 0 note(s)
```

A batch whose `field` is not on this deployment's corrections allowlist, and that
carries a `correction_id`:

```text
raw/crm/20260806T140211Z-9f3ac1d2.jsonl: corrections-batch (first line is a valid batch header)
  error field-not-allowlisted record 0: `field` is not on this deployment's corrections allowlist, so the record is raised to a higher tier instead of applied
  note correction-id-ignored record 0: the engine computes the correction id itself and ignores the supplied one
1 file(s): 1 error(s), 0 warning(s), 1 note(s)
```

Run it on a sample of what your adapter writes before you point the adapter at a
real knowledge directory, and in your adapter's own tests.

---

## Reading back

A producer often needs to know whether a page already exists for an address or
handle before it writes, or to find pages by text. It asks athenaeum through
the commands below. **A producer never opens files under the wiki directory**:
the layout is not part of this contract, and the commands apply the read scope
(`--audience`) and withhold sensitive values that a file read would not.

Look up a handle (an email address or another exact identifier) with
`recall`. A handle-shaped query is answered by exact reverse lookup and printed
as one JSON document, with or without `--json`:

```sh
athenaeum recall sam@example.org
```

The keys to rely on are `resolved` (true when exactly one page matches),
`uid` (that page's uid, else null), `reason` (null when resolved; otherwise
`no-match`, `ambiguous` and so on) and `candidate_uids` (every uid that
matched when `reason` is `ambiguous`). Under an `--audience` that cannot read
the page the answer is `resolved: false` with `reason: no-match`. Sensitive
values are withheld unless `--include-sensitive` is given.

Search by text with `--json`, which prints an array with one object per hit:

```sh
athenaeum recall "zephyr gauges" --json
```

Each object has `score`, `filename`, `preview`, `uid` (null when the page has
none), `type` and `uncompiled` (true for raw intake the librarian has not yet
compiled). Without `--json` the same hits print as tab-separated lines.

Read one entity in full by uid, using the `uid` from either call above (add
`--class <type>` for a class other than `person`):

```sh
athenaeum entity --uid sam
```

List the entities of a type, with no query text:

```sh
athenaeum enumerate --type person --limit 20
```

All four accept `--path` for the knowledge directory, and `recall` and
`enumerate` accept `--audience`; see
[`docs/reference/cli.md`](../reference/cli.md) for every flag.

---

## See also

- [`skills/adapter-authoring/SKILL.md`](../../skills/adapter-authoring/SKILL.md) — the bundled, user-invocable adapter-authoring skill (the guided version of this contract).
- [`examples/adapters/minimal_adapter.py`](../../examples/adapters/minimal_adapter.py) — the synthetic worked example (Lane A, direct drop, standard library only).
- [`docs/guides/claude-code.md`](../guides/claude-code.md) — a complete worked adapter for Lane B (auto-memory), including the frontmatter/citation contract.
- [`docs/design/field-corrections.md`](../design/field-corrections.md) — "Lane C": a conformance format a writer that already knows the target entity, attribute, and value MAY use to arrive with the work already done, entering the tier ladder at its cheapest (LLM-free) rung instead of paying prose compilation per fact. Same `raw/<source>/<timestamp>-<uuid8>` tree as Lane A — no reserved subtree, recognized by shape (`.jsonl` + a `record: "batch"` first line), not by a separate write path.
- [`docs/design/provenance-shape.md`](../design/provenance-shape.md) — the design lock for on-disk provenance shape and the MCP `remember` API.
- [`docs/why-athenaeum.md`](../why-athenaeum.md) — why the append-only-intake / single-compiler split exists.
- [`policies/auto-memory-citation.md`](../../policies/auto-memory-citation.md) — "cite the ultimate source, never the raw file."
