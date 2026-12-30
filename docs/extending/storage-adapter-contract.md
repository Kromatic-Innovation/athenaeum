# Storage-adapter layer (entity class → surface + corpus policy)

> **Status:** the routing seam is importable from `athenaeum.storage` and is not
> on the stable `__all__` surface; signatures may change between minor releases.
> The corpus-policy queries (`CorpusPolicy`, `corpus_policy_for_class`,
> `is_embedded`, `is_recallable`, `is_merge_eligible`, `is_excluded`, `is_sensitive`,
> `location_for_class`) are on the stable surface, as `athenaeum.CorpusPolicy` and
> the rest.
>
> **Scope note.** This page covers the *routing* layer: an entity class resolves
> to a *surface* (a root plus a corpus policy). It does not say how bytes are read
> and written. That is the storage interface, published in
> [`docs/extending/store-contract.md`](store-contract.md): a caller opens a store
> with `open_store`, reads and writes by key through the facade, and a backend
> implements five methods. This layer decides *which location* an object lives in;
> the facade and its backend do the reading and writing. Do not do filesystem
> arithmetic against a surface root.

Athenaeum persists every compiled entity as a markdown page in a flat `wiki/`
tree, and every corpus consumer — the embedder, `recall`, and the wiki-dedup
merge engine — scans that tree. That single hardcoded decision is fine until a
class of entity should live *somewhere else with a different corpus policy*:
archival contact data that must stay out of recall (athenaeum#427), or skill files that
want an athenaeum-like sync without joining the recalled corpus (athenaeum#426,
deferred).

The **storage-adapter layer** makes that decision a **configuration choice,
changeable later**. Each entity class resolves to a **storage surface**:

```
entity class  ──►  storage adapter  ──►  { backing_store, corpus_policy }
   (type:)          (named surface)        where it lives + what it joins
```

## Not to be confused with intake adapters

This is a **storage-surface adapter**, a different concept from the
source → raw-intake **adapter** in [`adapter-contract.md`](adapter-contract.md)
and the bundled `adapter-authoring` skill:

| | Intake adapter (`adapter-contract.md`) | Storage adapter (this doc) |
|---|---|---|
| Turns | an external source → `raw/` files | an entity **class** → a persisted **surface** |
| Governs | how data *enters* the pipeline | where a compiled class *lives* + its corpus policy |
| End of pipeline | upstream (before compile) | downstream (persistence) |

They never collide. If you are feeding a new external source in, you want an
*intake* adapter. If you want a class of pages to live off the recalled corpus,
you want a *storage* adapter.

## The three corpus capabilities

A surface's `corpus_policy` declares participation in three **orthogonal**
capabilities. Each is **enforced** — a class routed to a surface that opts out
of a capability is dropped from it, even for a page that physically sits inside
`wiki/` (issue athenaeum#532). The enforcement point per capability:

| Capability | Meaning | Enforced at |
|---|---|---|
| `embedded` | pages are indexed into the FTS5 / vector store | index **build** — a non-`embedded` class is dropped by the scan (`search._scan_indexed_records`), the same way a `pii:`-flagged page is (athenaeum#427). No persisted index for the keyword backend, so it is inert there. |
| `recallable` | pages are eligible to be returned by `recall` | recall **render** — a non-`recallable` class is dropped against fresh on-disk frontmatter (`recall_service._recall_via_backend`, and the `athenaeum recall` CLI), the same fail-closed re-check the audience predicate uses (athenaeum#312 Layer C). Applies to every backend. |
| `merge_eligible` | pages may be proposed for wiki-dedup consolidation | candidate discovery — a non-`merge_eligible` class is dropped from merge candidates (`wiki_dedupe.discover_wiki_dedupe_candidates`). |

All three are **defense-in-depth on top of the by-construction path exclusion**
(a restricted surface lives outside `wiki/`, so its pages are never scanned):
they additionally cover the case where a page of a restricted class happens to
sit inside `wiki/`. All three are a **strict no-op for the default,
unconfigured knowledge base** — every class maps to the all-true
`wiki-markdown-embedded` surface, so nothing is ever dropped.

## Built-in adapters

Two adapters ship built in and need no configuration:

### `wiki-markdown-embedded` (the default)

Backing store: the flat `wiki/` markdown tree. Corpus policy: **all-true**.
**Every entity class maps here unless config says otherwise**, so a knowledge
base with no `storage:` config behaves byte-for-byte as it did before this
layer existed. "The wiki is just the default adapter."

### `excluded`

Backing store: markdown on a surface **outside `wiki/`** (default `excluded/`).
Corpus policy: **all-false** — nothing on it is embedded, recalled, or merged.
This is what athenaeum#427's PII / archival-contact surface consumes.

**Exclusion is by construction.** An excluded surface's root lives outside the
corpus scanners' search set (`wiki/` plus the configured
`recall.extra_intake_roots`), so its pages are excluded from embed / recall /
merge *without any change to those scanners* — the fail-closed property athenaeum#427
requires. A `pii: true` flag would fail *open* (one unflagged page leaks); a
separate path fails *closed* (a new page under the excluded root is invisible to
the corpus by default).

## Configuration

Everything lives under the `storage:` key in `athenaeum.yaml`. Unset = every
class on the default wiki surface.

```yaml
storage:
  # Route entity classes (the wiki `type:`) onto adapters.
  mapping:
    pii: excluded            # send the pii class to the built-in excluded surface; its
                             # files are inside the store, so they are committed and pushed

  # Optionally define custom adapters (built-ins are always available).
  adapters:
    contacts-excluded:
      backing_store: markdown
      surface_root: contacts   # relative to the knowledge root, or absolute;
                               # keep OUTSIDE wiki/ to be excluded by construction
      corpus_policy:
        embedded: false
        recallable: false
        merge_eligible: false

  # Name the fields of a page type that are kept off the page, and where.
  # A route names its page type and its fields directly; there is no
  # surface-class indirection. A field rule's target must be a vault
  # (`sensitive: true`, outside the corpus).
  routes:
    - page_type: person
      fields: [emails, phones, former_emails, alt_emails]
      to: [excluded]
```

### Routes name page types

`mapping` routes a whole entity class onto a storage *adapter*; it stays as the
short form of a whole-page-type route. `routes` answers the narrower question a
read has to ask: given a hit whose page says `type: person`, which fields are
withheld, and in which location are they held? The rule names the page type and
the fields, so no second table is needed to say which excluded surface holds a
person's withheld fields.

Absent a rule the page type has no withheld fields, and a read of it performs no
join and returns nothing, never an error. `storage.is_excluded` gates every join:
a class whose location is not outside the corpus would otherwise read the corpus
back as though it were the excluded store.

`storage.excluded_fields` and `storage.excluded_read_mapping` were removed
(athenaeum#3173). A configuration that still sets either is refused by the first
command that reads or writes a routed field, with the `storage.routes` entries that
reproduce what the keys did. Nothing moves on disk: a record written under the old
keys sits in its location's root and is read through the route that names that
location.

### Which fields on an excluded record are data

An excluded record carries both data and its own bookkeeping (`uid`, `type`,
`pii`, the bounce/classification marks). A read of that record has to know
which is which. Only declared fields are data: the fields a `storage.routes`
rule names for a page type. A page type with no rule has no data fields. There is no built-in
list (athenaeum#3170).

Earlier releases supplied one: `emails`, `phones`, `former_emails` and
`alt_emails` for `pii`, and every frontmatter field on the record minus the
bookkeeping keys for any other class. An installation that relied on it has
*undeclared vault data*: a `storage.mapping` entry to a location outside the
corpus with no rule naming that location, or a record there holding a field
no rule covers. With the first, every command that writes pages or records
refuses to start, and a read that asks for sensitive values raises
`athenaeum.storage.UndeclaredVaultDataError` rather than reporting the fields
as absent. `athenaeum storage status --suggest-routes` prints the
`storage.routes` entries that reproduce the previous behaviour, and lists each
location, field name and record count no rule covers (no values). Ordinary
recall, `athenaeum doctor` and `athenaeum storage status` keep running and
report the condition.

### Fail-closed policy defaults

Each `corpus_policy` key **fails closed**: an omitted (or malformed) capability
defaults to `false`. A custom surface participates in the corpus only where it
*explicitly* opts in, so a half-written policy excludes — it never leaks a
surface into recall. Only the built-in `wiki-markdown-embedded` adapter is
all-true.

### Loud on misconfiguration

A `mapping` that names an adapter that does not exist, a custom adapter that
reuses a built-in name, an adapter definition missing `backing_store` /
`surface_root`, or a `backing_store` that names no registered store implementation
(see [`store-contract.md`](store-contract.md)) raises `StorageConfigError` at resolution time. The layer never
silently falls back to the default surface — that would route a class the
operator meant to *exclude* straight into the corpus.

## Extending: add a surface with no core change

Adding a new surface is **config + an adapter**, with no change to the
embed / recall / merge core:

- **From config** — define it under `storage.adapters` and map a class to it
  under `storage.mapping` (as above).
- **From code** — call `athenaeum.storage.register_adapter(...)` at import time
  (the seam athenaeum#426's deferred skill-file-sync surface would use):

  ```python
  from athenaeum.storage import StorageAdapter, CorpusPolicy, register_adapter

  register_adapter(
      StorageAdapter(
          name="skill-sync",
          backing_store="markdown",
          surface_root="skills",
          corpus_policy=CorpusPolicy.none(),
      )
  )
  # then map a class to it in athenaeum.yaml:  storage.mapping.skill: skill-sync
  ```

A code-registered adapter can never shadow a built-in, and a config-defined
adapter of the same name overrides a code-registered one (config wins).

## Consumer / writer API

`athenaeum.storage` exposes the resolution helpers a writer or a corpus
consumer needs:

| Function | Returns |
|---|---|
| `resolve_adapter_for_class(cls, config)` | the resolved `StorageAdapter` |
| `location_for_class(cls, config)` | the name of the location the class is held in; the facade resolves it to a backend |
| `is_embedded / is_recallable / is_merge_eligible(cls, config)` | the individual policy bits |
| `is_excluded(cls, config)` | `True` when the class joins no corpus capability |

Every corpus consumer honors the matching policy bit (issue athenaeum#532):

- The embedder drops a non-`embedded` class at index build
  (`search._scan_indexed_records`).
- `recall` drops a non-`recallable` class at render
  (`recall_service._recall_via_backend`, and the `athenaeum recall` CLI).
- The wiki-dedup merge pass drops a non-`merge_eligible` class from candidates
  (`wiki_dedupe.discover_wiki_dedupe_candidates`).

Each is fail-closed defense-in-depth on top of the by-construction path
exclusion, and each is a no-op for the default all-true wiki surface.

## Read-modify-write on a directory view, and the mode-preserving move

Code that holds only a directory path reaches its pages and files through
`athenaeum.storage.dir_view(root)` (`.pages` for `.md` pages, `.files` for any
relative name). A caller that reads a file, changes it and writes it back must not
replace a version it never saw:

- `read_versioned(name)` returns `(bytes, version)`, or `None` when the file is
  absent. The version is read *before* the bytes, so a write that lands between the
  two steps leaves the version older than the bytes and the next step fails rather
  than losing that write. Versions are opaque tokens, compared for equality only.
- `put(name, data, expect=version)` replaces only that version; `delete(name,
  expect=version)` removes only it. A mismatch raises `ConflictError` and changes
  nothing. `expect=None` creates only, and `expect=ANY` (the default) writes
  unconditionally.
- `files.stamp(name)` returns the file's size, times, inode and `mode` (its
  permission bits). `files.put(name, data, mode=..., modified=...)` writes a new file
  with that mode and sets its modified time, so a copy can keep both.

`athenaeum storage move-type` uses these: each page is read with `read_versioned`,
written to the target store with its source mode and modified time (create-only, so a
page that appeared there is never overwritten), then removed from the source with
`delete(expect=version)`. If the source page was written after the move read it, that
write is kept: the copy on the target is taken back, the page stays where it was, and
the run reports it as left in place (`skipped` in the move record). The stuck-file
ledger (`athenaeum.stuck_ledger`) follows the same rule on its load/write pair: a write
replaces only the version the matching load read, and is skipped with a warning when
the file changed since.

## Extension point: supported (with a contract test)

The in-process extension point (`register_adapter`, `resolve_adapter_for_class`,
`available_adapters`, and the `StorageAdapter` / `CorpusPolicy` dataclasses) is
**intentional, supported API of this routing seam**. It is importable from
`athenaeum.storage`. It is not on the stable `__all__` surface, so signatures may
change between minor releases, but a contract test,
`tests/test_storage_enforcement.py::TestAdapterExtensionPointContract`, drives a
code-registered custom adapter through resolve, index and recall.

What the seam does **not** let you do is supply your own bytes-level backend from
configuration. A location's backend is `files`, `git` or `memory`
(`storage.adapters.<name>.backend`); the backend protocol, and the suite that
proves an implementation of it, are in [`store-contract.md`](store-contract.md).
