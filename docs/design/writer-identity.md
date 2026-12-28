<!-- SPDX-License-Identifier: Apache-2.0 -->

# Writer identity — where authority over a fact comes from, and why self-declared identity gives none

**Status:** IMPLEMENTED. Introduced in athenaeum#2041 as an opt-in flag; athenaeum#3305 removed the flag and the grant ranking it guarded. The flag's other two effects (same-asserter route (a), the `human` label on an answer) stay as its default, off, had them.

A writer-registry entry labels a writer; it does not verify one, and it never confers authority.

## 1. Principle and scope

athenaeum#752 established the principle this document generalises: **authority
must come from a record the model did not write.** It applied the principle to
one decision (the `correct_*` delete). This document inventories every other
place the code decides that one writer's claim outranks another's, and says where
each decision's authority comes from.

Three things hold:

1. This inventory, bound to the code by `tests/test_writer_identity_inventory.py`.
2. A memory's own `asserter.grants` list never ranks one writer above another.
   The grant ranking, the map that ordered grants and the
   `librarian.writer_identity_enforced` switch no longer exist. A configuration
   that still sets them is refused with a pointer to the migration guide
   (`src/athenaeum/config_core.py:removed_access_settings`).
3. A label-only writer registry, read through the access package
   (`src/athenaeum/access/principals.py:load_writer_registry`).

Nothing here verifies a writer. Cryptographic verification (an operator-held
signing key) is tracked in athenaeum#2039 and timestamp anchoring in
athenaeum#2040.

## 2. Inventory: every authority decision about a writer

"Source of authority" is one of:

- **derived**: recomputed from a record the model did not write (a harness-written transcript);
- **self-declared**: read from a field the writer of the memory file chose;
- **channel-implied**: inferred from the channel the input arrived on, not from who spoke.

| Decision | Code | Source of authority |
|---|---|---|
| `correct_a` / `correct_b` destructive delete | `src/athenaeum/resolutions.py:_transcript_authorizes_correct`, which calls `src/athenaeum/transcript_receipts.py:classify_for_correct_gate` | **derived**: the originating session transcript, or a receipt of it. `source_type` is never read. |
| Auto-supersession, route (a) same asserter | `src/athenaeum/supersession.py:decide_supersession` calls `src/athenaeum/models.py:compare_asserters` | **self-declared**: the identity key is `src/athenaeum/models.py:asserter_identity_key` over the frontmatter `asserter` block, carried through intake verbatim. Rate limits bound how often one asserter can revise its own claim. |
| Auto-supersession, route (c) corroboration scan | `src/athenaeum/supersession.py:_third_party_signals` calls `src/athenaeum/models.py:compare_asserters` | **self-declared**, but only to count an independent third claim; it never ranks the two asserters. |
| Escalation answer recorded as human | `src/athenaeum/answer_ingest.py:ingest_answers` calls `src/athenaeum/fingerprint.py:record_resolution` with `resolved_by=` | **channel-implied**: `resolve_question` in `src/athenaeum/mcp_server.py` accepts any caller the access policy lets act, which on a single-user install is every local MCP session. The label records the channel, not the speaker. |
| Auto-apply of a prior human verdict | `src/athenaeum/tiers.py:tier4_escalate` (the `record.get("resolved_by") == "human"` branch) over `src/athenaeum/fingerprint.py:load_resolved_records` | channel-implied, via the stored label |
| Auto-apply of the resolver's own verdict | `src/athenaeum/tiers.py:_record_auto` calls `src/athenaeum/fingerprint.py:record_resolution` with `resolved_by="auto"` | not an identity claim; the label says "a machine decided" |
| Decay of suppression records | `src/athenaeum/fingerprint.py:is_stale_auto_suppression` | label-based. Unreachable from any `src/` caller today: the confirmation pass it was built to feed depends on the retired C4 detector (athenaeum#1256). |

There is no authority ranking between two different asserters: they are equal,
so route (b) of the original design, "strictly greater authority", does not
exist. A pair of different asserters is applied only when an independent third
live claim corroborates (route (c)), and is queued otherwise. This is more
conservative than the grant ranking it replaced, which let a memory that named
`grants: [admin]` in its own frontmatter win.

Also classified, but not an authority decision about a writer:
`src/athenaeum/resolutions.py:_stance_attribution_verdict` calls
`compare_asserters` on opinion attribution. It decides keep-both versus
precedence for evaluative claims, and `"unknown"` is already its safe fallback.

## 3. Failure classes the identity model must survive

1. **A model writing the frontmatter it wants.** `asserter`, `asserter.grants`
   and `source_type` are plain YAML in a file the model can author. The grants
   confer no authority; `correct_*` never trusted `source_type`.
2. **A model answering the escalation queue as courier.** Claude relays the
   queue, so its answer arrives on the same wire a human's would. The label
   `human` records the channel, not the speaker.
3. **A filesystem-level forger.** A process with write access can edit a
   transcript, a registry file, or the resolved-contradictions cache. Nothing in
   this issue defends against that; only signing (athenaeum#2039) would.
4. **A rolled-off transcript.** The `correct_*` gate refuses (`unavailable`)
   rather than guessing; receipts (athenaeum#753) capture the claim earlier
   when opted in.
5. **An IdP `sub` that is pairwise per application.** The Entra case.
   `src/athenaeum/models.py:asserter_identity_key` keys on the tenant-scoped
   object id and ignores `sub`; the registry reuses that function and derives no
   key of its own.

## 4. Rejected alternatives

- **Keep the opt-in flag.** The flag defaulted off, so the default configuration
  still let a memory rank itself above another by naming grants. Self-declared
  grants are removed outright instead (athenaeum#3305).
- **A registry that grants authority to listed writers.** A name anyone with
  filesystem access can add to a YAML file is as self-declared as the
  frontmatter block it labels. The registry therefore labels only.
- **Sign human approval now.** The goal is that an agent cannot fake human
  approval, and signing is how. It needs a key custodian and an anchoring
  story that do not exist yet (athenaeum#2039).
- **Fold the registry into the authority manifest.** See the boundary below.

## 5. Boundaries

- **`src/athenaeum/authority.py` and `athenaeum authority` (athenaeum#426)** are
  the *live-source* manifest: which skill or code file owns a topic. That
  answers "which source owns this subject", not "which writer owns this fact".
  The two share the word "authority" and nothing else; the writer registry is
  read by the access package (`src/athenaeum/access/principals.py`) from a
  separate file.
- **Who may read a page** is decided by the access policy
  (`src/athenaeum/access/decision.py:decide`). This document concerns who may
  *write* a fact with authority; it neither widens nor narrows read scope.

## 6. The writer registry

`src/athenaeum/access/principals.py:load_writer_registry` follows the
`src/athenaeum/authority.py` manifest-loader shape: YAML, `version: 1`, a
malformed file raising `WriterRegistryError` that names the defect, a missing
file meaning an empty registry. The path resolves through
`src/athenaeum/receipt_settings.py:resolve_writer_registry_path` (env
`ATHENAEUM_WRITER_REGISTRY` > yaml `librarian.writer_registry_path` >
`<knowledge_root>/writer-registry.yaml`).

An entry has a `label`, a `type` drawn from `src/athenaeum/models.py:ASSERTER_TYPES`
(`person` / `software_agent` / `organization`) and the identity fields that
`src/athenaeum/models.py:asserter_identity_key` reads. It is not a second key
derivation.

The registry is a label and grants nothing, which is what "labels, does not
verify, never confers authority" means in practice.

## 7. Known limits

No path can *verify* a named writer. The
limits in [Conflict resolution](conflict-resolution.md) (the user typed these
words, which is not the user authorizing this; the in-session forgery window;
the transcript is not immutable) all still stand.
