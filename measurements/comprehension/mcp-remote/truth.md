# Ground truth: athenaeum MCP server, remote profile

Author-written intended meaning for every tool in the `tools/list` payload that
`athenaeum serve` exposes under `serve.profile: remote` (15 tools: the local
profile's 18 without `resolve_question`, `resolve_merge` and
`review_audit_item`), plus the remote server instructions. Written and
committed for athenaeum#3896 before any reader ran. Tool sections are the local
profile's (`../mcp-stdio/truth.md`), except `list_pending_questions`,
`list_pending_merges` and `list_pending_decisions`, whose resolution tools are
not served here. Readers never see this file.

## server-instructions

Athenaeum is the operator's long-term memory of people, companies, projects,
decisions and principles. Call `recall` before answering a question the memory
may already cover; nothing arrives unasked, and an empty result means the memory
does not cover it. `recall` ranks pages and can be narrowed with `type`;
`entity_schema` reports entity kinds and queryable fields; `enumerate_entities`
returns every entity of a type matching criteria, with no query text and no
ranking; `read_entity` reads one page by uid. Sensitive fields (a person's
contact data, and anything else the operator keeps off the main corpus) are read
through one flag, `include_sensitive=True`, and exactly four tools take it:
`recall` while searching, `read_entity` when you hold a uid,
`enumerate_entities` to filter on or return the `google_contact_*` fields, and
`list_pending_decisions` to see a sensitive proposed value in a field-correction
question. Never open an excluded surface any other way. `remember` saves what was
learned to raw intake; `raise_decision` files a question for the operator. The
queue listing tools are read-only here: resolving the queue is the operator's
own action and its tools are not served on this server.

- Misreading: `include_sensitive` is a separate tool, or the four tools use
  different flag names.
- Misreading: only `recall` and `read_entity` can return sensitive values, or
  every tool accepts the flag.
- Misreading: sensitive data can be read by opening the excluded files or store
  directly.
- Misreading: this server can approve merges or answer queue questions.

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
item has a stable `id`; resolving it (`resolve_question`) is the operator's own
action and is not served on this server. Read-only. A non-positive
limit still returns one bounded page.

- Misreading: it returns every question at once.
- Misreading: it lists merge proposals.
- Misreading: on this server the items it lists can be resolved through another
  served tool (resolution is the operator's own action, not served here).

## raise_decision

Files a new item into the human decisions queue on behalf of an agent: a
`question` (needs `question` and standalone `context`) or a `confirmation` that
an agent narrowed scope or chose an implementation a human should confirm. The
item then appears in `list_pending_decisions` and the operator answers it
(the answering tool is not served on this server). It answers nothing itself.

- Misreading: it answers or resolves an existing question.
- Misreading: it searches the knowledge base.

## list_pending_merges

Lists unresolved merge proposals (memories the resolver proposes to combine),
each with its id, target name, source pages, rationale, confidence and a draft
merged body truncated to a preview. `full_body=True` returns the complete draft
body, for use right before deciding on a specific merge. Read-only.

- Misreading: it performs or approves merges.
- Misreading: on this server the items it lists can be resolved through another
  served tool (resolution is the operator's own action, not served here).

## list_pending_decisions

The unified human-decisions queue: questions, merges, confirmations, audit
items and other review items in one oldest-first paginated list, each tagged
with `type`, `id`, a one-line answerable `summary` and a type-specific
`payload`. With
`include_sensitive=True`, a field-correction question about a sensitive field
shows the value instead of a redaction marker, for an owner caller only (and on
a network server only with a read grant). Read-only.

- Misreading: `include_sensitive` here returns contact data for people in
  general, or shows items the caller could not otherwise see.
- Misreading: it is a cheap summary meant for polling (that is `queue_digest`).
- Misreading: on this server the items it lists can be resolved through another
  served tool (resolution is the operator's own action, not served here).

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

