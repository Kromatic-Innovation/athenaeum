# Ground truth: athenaeum MCP server, local stdio profile

Author-written intended meaning for every tool in the `tools/list` payload that
`athenaeum serve` exposes over local stdio with the default profile, plus the
server instructions. Written and committed before any reader ran
(athenaeum#3194), for the agent comprehension test that athenaeum#3163's
`include_sensitive` rename requires. Readers never see this file.

Revised 2026-12-12 for athenaeum#3896, before any reader of that run: the
server-instructions section now states the meaning of the athenaeum#3795 copy,
which names all four tools that take `include_sensitive`. No other section
changed.

Revised 2026-12-26 for athenaeum#4032, before any reader of that run, from the
served behavior at develop `4f635b81`: `list_pending_decisions` (what the flag
does on this tool and how that differs from `recall` / `read_entity`; the owner
condition no longer applies on a stdio server, where the flag alone decides;
held items), the server-instructions sentence about a second, remote connector,
`resolve_question`'s `answerer`, and the attribution-tier effect of
`review_audit_item`.

## server-instructions

Athenaeum is a knowledge memory server, and this one runs on the user's own
computer: when a remote athenaeum connector serving the same knowledge (or a
synced copy) is also connected, use this server and do not ask both. `remember` saves a note to raw intake,
which is compiled into the wiki later; `recall` searches the compiled wiki and
can be narrowed to one entity class with `type`. `entity_schema` tells you which
entity classes and fields this deployment has, so call it before narrowing by
type when you do not know them. `enumerate_entities` lists every entity of a
type that matches field criteria, with no query text and no ranking. The queue
tools triage things that need a human: `list_pending_questions` /
`resolve_question` for contradictions, `list_pending_merges` / `resolve_merge`
for proposed merges, and `list_pending_decisions` for both in one queue.
Sensitive fields (a person's contact data, and anything else the operator keeps
off the main corpus) are read through one flag, `include_sensitive=True`, and
exactly four tools take it: `recall` when you are searching, `read_entity` when
you already hold the entity's uid, `enumerate_entities` when you filter on or
return the `google_contact_*` fields, and `list_pending_decisions` to see a
sensitive proposed value in a field-correction question. Never open the excluded
storage directly.

- Misreading: `include_sensitive` is a separate tool, or the four tools use
  different flag names.
- Misreading: only `recall` and `read_entity` can return sensitive values, or
  every tool accepts the flag.
- Misreading: sensitive data can be read by opening the excluded files or store
  directly.
- Misreading: `remember` writes straight into the compiled wiki.

## recall

Ranked search of the compiled wiki for pages relevant to a query (keywords,
names, topics, or natural language under the vector backend). Returns up to
`top_k` hits (default 5). `type` narrows to one entity class; `history=True` is
for questions about the past and turns off the demotion of expired daily pages.
A query that is an address or registry handle is answered by exact reverse
lookup instead (who the address belongs to, plus its fact fields).
`include_sensitive=True` additionally attaches each hit's sensitive fields
(for example a person's email or phone) to the hits the search already
returned. It does not make sensitive values searchable and cannot show a page
the caller is not allowed to see; a withheld field comes back as a redaction
marker, never silently missing. Read-only. Unset, it scans no sensitive
storage at all.

- Misreading: `include_sensitive` searches inside sensitive values (for example
  finding a person by their phone number via the flag), or unlocks pages the
  caller cannot otherwise see.
- Misreading: `recall` returns every entity of a type; it is a ranked search
  with a result cap.
- Misreading: `recall` writes or saves anything.

## entity_schema

Reports the entity classes this deployment declares and/or observes in its
corpus, with each class's page count and field names. It is the authoritative
live list of classes; call it before using `type` on `recall` or
`enumerate_entities` when you do not know the classes. Read-only, no inputs.
Counts exclude split-created sub-pages.

- Misreading: it edits or adds entity classes.
- Misreading: it returns page content or search results.

## relevance_policy

Reads back the operator's relevance-policy rules: what the knowledge base is set
to always remember, never remember, or route to another store, in evaluation
order (last matching rule wins). An `always` rule also protects matching pages
from retirement. Read-only; rules are changed with `set_capture_rule` or by
editing the policy file.

- Misreading: it scores or ranks search relevance for a query.
- Misreading: it changes the policy.

## set_capture_rule

Records a standing rule about what the knowledge base should keep, as policy
rather than as a fact: `verdict` (`always`, `never` or `route`) plus at least
one of `type`, `tag`, `subject_uid` (and `store` for `route`). Use it when the
user states a lasting preference such as "never keep anything tagged
personal". The calling model translates the user's words into the structured
rule. It saves no content and does not change existing pages. Over local stdio
the rule is applied at once and audit-logged; over HTTP it becomes a proposal
for the operator to approve.

- Misreading: it saves the fact itself (that is `remember`).
- Misreading: it deletes or rewrites existing pages that match the rule.

## enumerate_entities

Lists every entity of one entity class that matches field predicates
(AND-combined; `eq`, `ne`, `substring`, `regex`), sorted by a field, paginated
with an opaque cursor. Takes no query text and never ranks: use it for "every
company whose industry is X", not for a topic search. Includes pages whose
relationship ended (past `valid_until`); never lists deprecated pages, `pii:
true` pages or index-excluded pages. `include_sensitive=True` is required to
filter on or return the sensitive `google_contact_*` fields; it is the same
flag, with the same name, as on `recall` and `read_entity`. Read-only.
Split-created sub-pages are excluded unless `include_split=True`.

- Misreading: it is a ranked or keyword search that takes query text.
- Misreading: `include_sensitive` makes it list `pii: true` pages or pages the
  caller cannot see.

## remember

Saves a note (markdown) to raw intake as an append-only file; it is compiled
into the wiki on the next pipeline run. Optional `sources` carries per-claim
provenance, `bucket` a decay class (`daily`/`weekly`/`durable`), `valid_until` a
suggested expiry. Set `explicit_request=true` only when the user explicitly
asked to remember this; that exempts the fact from `never` capture rules and is
audit-logged. Leave `source` out; it is ignored.

- Misreading: it writes or edits a compiled wiki page directly, immediately.
- Misreading: `explicit_request` should be set whenever the agent decides to
  save something.

## list_pending_questions

Lists unanswered contradiction questions flagged by athenaeum's detectors, one
page at a time (oldest first, with `offset`/`limit` and `next_offset`). Each
item has a stable `id` to pass to `resolve_question`. Read-only. A non-positive
limit still returns one bounded page.

- Misreading: it returns every question at once.
- Misreading: it lists merge proposals.

## resolve_question

Records a human's answer to one pending question (or confirmation item) by its
`id`, as an answer record in raw intake. An agent answering for itself must say
so with `answerer`; an answer without one is recorded as a person's. By default (`apply="immediate"`) the
answer is applied right away; `apply="deferred"` leaves it for the next
`ingest-answers` run. An unknown or already-answered id fails without writing
anything. Passing the item's `shown_fingerprint` lets the server refuse an
answer to an item that changed since it was shown.

- Misreading: it resolves merge proposals (that is `resolve_merge`).
- Misreading: it creates a new question (that is `raise_decision`).

## raise_decision

Files a new item into the human decisions queue on behalf of an agent: a
`question` (needs `question` and standalone `context`) or a `confirmation` that
an agent narrowed scope or chose an implementation a human should confirm. The
item then appears in `list_pending_decisions` and is answered with
`resolve_question`. It answers nothing itself.

- Misreading: it answers or resolves an existing question.
- Misreading: it searches the knowledge base.

## list_pending_merges

Lists unresolved merge proposals (memories the resolver proposes to combine),
each with its id, target name, source pages, rationale, confidence and a draft
merged body truncated to a preview. `full_body=True` returns the complete draft
body, for use right before deciding on a specific merge. Read-only.

- Misreading: it performs or approves merges.

## list_pending_decisions

The unified human-decisions queue: questions, merges, confirmations, audit
items and other review items in one paginated list, each tagged with `type`,
`id`, a one-line answerable `summary` and a type-specific `payload`. Items that
still need an answer come first, oldest first; then `held` items, which were
answered but whose answer could not be applied (`hold_reason` says why) and
which cannot be answered again. Resolve questions and confirmations with
`resolve_question`, merges with `resolve_merge`, audits with
`review_audit_item`. Read-only.

`include_sensitive=True` has one narrow effect on this tool: a field-correction
question about a sensitive field shows the proposed value instead of a
redaction marker. Every other item is the same with or without the flag, and no
item appears or disappears because of it. This differs from `recall` and
`read_entity`, where the same flag attaches an entity's sensitive record. On
this local stdio server the flag alone decides; a server started with sensitive
reads off never shows the value, and a network server also checks the caller's
read right first.

- Misreading: `include_sensitive` here does what it does on `recall` or
  `read_entity`: it returns a person's or entity's contact data or sensitive
  record.
- Misreading: `include_sensitive` adds hidden items to the queue, or without it
  sensitive questions are left out of the list.
- Misreading: `include_sensitive` reveals sensitive content in every kind of
  item, such as merges and confirmations.
- Misreading: it is a cheap summary meant for polling (that is `queue_digest`).

## queue_digest

A small, cheap summary of the decision queue for polling at session start or on
a timer: counts by type and routing, a few actionable items, the oldest age, a
one-line headline, and a `digest_id` that changes only when the offered set
changes. Read-only, no model call. Fetch full items with
`list_pending_decisions`.

- Misreading: it returns every full item with its options.
- Misreading: it answers or clears items.

## read_entity

Reads one entity's wiki page by its `uid`, for any entity class. Sensitive
fields come back as redaction markers (naming the field and that a value
exists) unless `include_sensitive=True`, which returns the actual values the
caller is authorized to read. `entity_class` selects which sensitive storage is
consulted. Also returns footnote sources and each value's usage
classification; `usage_classes` filters values by class (for example only
`observed`). Read-only. Use `recall` instead when you are searching rather than
holding a uid.

- Misreading: it searches by name or keyword.
- Misreading: `include_sensitive` bypasses the caller's access scope.

## list_axiom_audit

Reports every axiom slug's current status (active or not) and its full
promote/demote history (who, when, why). Read-only. Promoting or demoting an
axiom is a human-only command-line action; no MCP tool does it.

- Misreading: it promotes or demotes axioms.

## scan_retraction_cascade

Scans for completed merges that relied on a source observation that has since
been retracted, and adds a `retraction` review item to the decisions queue for
each newly found pair. It never undoes a merge. Idempotent: a re-scan adds only
new pairs. Returns the count and the newly added items.

- Misreading: it automatically unmerges or deletes affected pages.
- Misreading: it is purely read-only (it adds queue items).

## calibration_summary

Returns, per reasoning tier (T1, T2), how many audit samples were drawn,
reviewed and overturned: the calibration signal for the tiered merge reasoning.
Read-only.

- Misreading: it changes tier thresholds or re-runs merges.

## review_audit_item

Records a human's confirm or overturn verdict on one sampled audit item (`id`
from `list_pending_decisions`, type `audit`). Confirm leaves the original
decision; overturn is recorded as a calibration signal, and no merge is
executed or undone (an overturn in the attribution tier also re-files the
contact value). Applied immediately by default, or deferred.

- Misreading: an overturn reverses the original merge decision.

## resolve_merge

Records approve or reject on one pending merge proposal by its `id`. Approving
applies the merge (writes the merged page or folds into the existing page,
rewrites links, retires the sources), immediately by default or on the next
`ingest-answers` run with `apply="deferred"`. An invalid decision or unknown id
fails without writing anything.

- Misreading: it answers contradiction questions (that is `resolve_question`).
- Misreading: approving only marks the proposal and changes no pages.
