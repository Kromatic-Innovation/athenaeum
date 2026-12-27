<!-- SPDX-License-Identifier: Apache-2.0 -->

# The access model: principals, rights, proof and the two team topologies

**Status:** DESIGN, mostly not built. Issue athenaeum#3283, a child of the access
epic athenaeum#3282. Every section below is marked **shipped** or **planned**.
A section marked *planned* describes a child of the epic that has not merged;
nothing in it is behaviour you can rely on yet. This note is rewritten to
describe shipped behaviour only when the epic closes.

## 0. Summary and what exists today

Authorization is decided in about ten places today, in five overlapping
vocabularies: the process-wide `serve.audience` pin and page `access:` and
`audience:` fields, identity and client allowlists and OAuth scopes, tool
profiles, owner-only checks in the MCP server, per-store rights in
`_store/access.yaml`, the vault read gate, and sensitivity `read_policy`. The
epic replaces them with one decider, so that one module says whether a person,
an agent or an automated writer may read, write or decide anything, and records
why.

What exists at this commit, and nothing more:

- `src/athenaeum/access.py`, a single module with one function, `can(principal,
  location, right, *, config, knowledge_root)`. It answers from one store's
  declaration and returns a boolean. It knows four rights (`read`, `propose`,
  `compile`, `answer`), no agents, no conditions and no acts. It is described
  in [federation-store-access.md](federation-store-access.md) section 16.
- The identity provider protocol and the `local` and `oidc` providers
  ([security-posture.md](security-posture.md) section 2.7).
- The per-process audience pin, the owner-only MCP tool checks, the remote
  profile and the vault read gate
  ([security-posture.md](security-posture.md) sections 2.1 and 2.8).

What does **not** exist yet, all of it **planned**: the `src/athenaeum/access/`
package, `src/athenaeum/request_context.py`, the `access:` policy block, the
nine rights, the proof enums, the engine-written source label, installation
keys, arrival checks and the migration command. Wherever this note says
"is", read "will be" unless the section says *shipped*.

### Design reference (access epic athenaeum#3282)

*Planned.* These are the fixed points the rest of the note refers to.

- **One package decides.** `src/athenaeum/access/` decides every read, write
  and act. Code outside it imports only the facade `athenaeum.access` and the
  tier-0 module `athenaeum.request_context`. (Today `access` is a plain module;
  the package replaces it and the old module becomes a shim until the removal
  child lands.)
- **Storage never imports access.** The storage facade receives `authorizer=`
  and `stamper=` when a store is opened with `open_store` (athenaeum#3237,
  athenaeum#3239). Access imports storage, config and tier-0 modules only, so
  the dependency runs one way and storage stays usable without a policy.
- **Nine rights, five of them acts.** `read`, `propose`, `write`, `compile`,
  `approve`, `manage-policy`, `manage-identities`, `erase`, `break-glass`. The
  last five are *acts* (section 3).
- **Two closed proof enums** (section 2).
- **Grants before existence.** Grants are evaluated before the resource is
  checked to exist. An unknown resource and a denied one both answer
  `not-permitted`, so a caller cannot probe for what it may not read.
- **Zero-config default.** A single-user install with no `access:` block
  behaves exactly as today, plus the engine-written source label (section 6).

### The two team topologies

*Planned.* The single-user local install stays the zero-config default. Two
topologies serve teams, and they protect different things.

**Served deployment.** One server holds the stores and enforces every call.
Every caller reaches data through that server, so the server's decision is the
only door. What this protects: a person sees only the stores their grants name,
an agent never exceeds the person it acts for, and the decision log on the
server is the record of every call. What it does not protect: anyone with a
shell on the server, or with the server's storage, bypasses the decision
(section 8 states the limit for acts).

**Separately held stores.** There is no server. Each store lives in a place
that enforces access for itself, such as a git host with per-repository
permissions, and each installation fetches only what that place lets it fetch.
The place holding the store is the enforcement point for who may read or push.
Each installation then verifies what arrives (section 9), because the place
that holds the store can tell who pushed a commit but not who authored a
statement. What this protects: a reader without the right never holds the
bytes, so there is nothing to filter. What it does not protect: a member who
may push can still write false statements under their own installation key, and
a stolen or copied installation key writes as its owner (section 9).

## 1. Principals

*Planned* (athenaeum#3284 vocabulary, athenaeum#3286 registry,
athenaeum#3290 installation key).

A principal is the party a decision is about. The closed kinds are:

| Kind | What it is |
|---|---|
| `person` | A human, named by an identity key. |
| `agent` | A `(person, host)` pair: a person's assistant running in a named host such as an editor or a chat client. An agent never holds more than its person. |
| `service` | An automated writer. Every service has an `owner` (a person); a service without one is rejected. |
| `librarian` | The engine's own scheduled routines. The librarian's grants never authorise an answer to a question (section 8). |
| `detector` | A narrow principal for cross-store comparison (section 10). |
| `anonymous` | A caller that carries no identity. |

The **installation** is the device element. Each installation creates an
Ed25519 key on first run, with no configuration; the sha256 fingerprint is the
installation id, written `("install", "SHA256:<base64>")`. The key lives in the
machine-local secret location of the storage local face, never in a store.
Requests carry the installation id as their `device`. Identity keys keep the
existing shapes `(iss, sub)` and the tenant-scoped Entra form, and gain
`("install", fingerprint)` and `("ldap", base, uid)`.

The **principals registry** (`principals.yaml`, version 2) evolves today's
label-only writer registry. It lists `people`, `services` (each with an
`owner`) and `installations` (fingerprint, label, person, who accepted it,
`valid_from`, `revoked_at`). It holds labels and links only. It is never a
grant: appearing in it confers no right.

## 2. The two proof enums, and what each value does not prove

*Planned* (athenaeum#3284). Both enums are closed, string-valued and carry a
`VERSION`.

**Identity proof** says how strongly the engine knows who is calling. In rank
order: `none < declared < local-account < holder-attested < token-verified =
key-signed`. Conditions use the rank through a `min:` threshold.

| Value | Means | Does **not** prove |
|---|---|---|
| `none` | No identity at all. | Anything. |
| `declared` | The caller said who it is, for example a stdio client's self-reported `clientInfo` name. | That the caller is that party; anyone can type any name. |
| `local-account` | The call came through an operating-system account on the machine that holds the store (the CLI, a hook). | Which human sits at that account, or that no other process runs under it. |
| `holder-attested` | The holder of the store attests to the caller. | That the holder checked anything beyond their own say-so. |
| `token-verified` | A bearer token passed signature, issuer, audience and expiry checks. | Which software presented the token, or which model reads the answer. The token proves the identity provider issued it to that client. |
| `key-signed` | The request carries a signature from an installation key. | That the key's owner is the person named; a copied key signs as its owner (section 9). |

**Authorship proof** says how strongly the engine knows who *wrote* a
statement, as distinct from who submitted it. Shipped values: `unknown`,
`declared` (an agent's or caller's own claim) and `local-account` (a CLI or
hook write). The values `key-signed`, `confirmed` and `witnessed` are
**reserved and never produced** in this epic. Proven human authorship needs a
signing witness that does not exist yet and is out of scope. Conditions name
sets of authorship values, not a rank.

What authorship does not prove, today and under this epic: that a human
reviewed or meant the statement. An agent claim stays `declared`.

The other closed vocabularies are `PrincipalKind` (the table above),
`AsserterKind` (`self`, `agent-inference`, `third-party`, `unknown`), `Channel`
(`cli`, `stdio`, `http`, `hand-edit`, `scheduled`, `file-drop`, `arrival`) and
`Reason`, the closed set of decision reason codes.

## 3. Resources and rights

*Planned* (athenaeum#3284 vocabulary, athenaeum#3289 decision function).

**Resources** are named with a prefix: `store:`, `loc:` (a location),
`queue:`, `xqueue:` (a cross-store queue), `intake:`, `policy`, `principals`,
`audit:` and `op:` names.

**Rights.** The first four are exercised on data; the last five are acts.

| Right | Lets the holder | Kind |
|---|---|---|
| `read` | Read a store's content through recall and the read tools. | data |
| `propose` | Submit a record for the store's compiler to consider. | data |
| `write` | Write raw intake to the store. | data |
| `compile` | Run the compile that turns raw intake into pages. | data |
| `approve` | Answer a decision queue (questions, merges, audit items). | act |
| `manage-policy` | Change the policy, including capture rules. | act |
| `manage-identities` | Change the principals registry and accept new writers. | act |
| `erase` | Erase content. | act |
| `break-glass` | Grant an emergency, time-boxed read. | act |

An **act** is accepted only through a local channel (section 8), never over
HTTP, even by a principal that holds the right.

**Decision order.** `decide(ctx, right, resource, attrs)` returns a `Decision`
with `allowed`, `reason`, `grant` and `policy_version`:

1. The policy is valid, else `policy-invalid`. On a single-owner install the
   owner keeps `read` and `manage-policy`, so a broken policy never locks the
   operator out.
2. The principal is known and active.
3. Grants for the principal, its groups, `everyone`, `anyone`, `owner` and
   `operator` are evaluated **before** checking that the resource exists.
4. An agent is intersected with its person.
5. The delegation ceiling (token scopes) applies.
6. Store conditions apply (section 5).
7. Acts need a local channel, else `act-channel`.

The public result collapses `unknown-resource` and `no-grant` into one
`not-permitted`; the internal reason stays in the decision log.

**Single-principal installs.** An install with no `access:` block compiles to a
single-owner policy: the owner holds every right, everyone else holds none.
This is also what shipped `can` does for a store with no declaration.

## 4. The policy file: where it lives per topology, and who can change it

*Planned* (athenaeum#3285).

The policy is the `access:` block, schema `version: 2`. It is read through the
configuration loader from `<knowledge_root>/athenaeum.yaml`, never from inside
a store. That placement matters: today a store's declaration is a file inside
the store (`_store/access.yaml`), so anyone who may push to a shared store can
rewrite it and grant themselves rights. The new policy is not in any store
for the receiver to trust.

The block's keys: `operator`; `identity` (provider, provider settings,
admission); `directory` (source, cache and staleness bounds); `principals`;
`contact_details` (`protect: <location>` or `readable`); `approval`
(`mode: local-channels`, the only accepted value); `hosts`; `stores`
(scope, location, held, conditions, `auto_file_for`, `propose`); `roles` and
`grants`; `break_glass`; `detector`; `cross_queues`; `arrival`.

| Topology | Where the policy lives | Who can change it |
|---|---|---|
| Single user | Optional. No block means a single-owner policy. | The owner, by editing their config. |
| Served deployment | On the server, in its configuration. | A holder of `manage-policy`, through a local channel on the server. Not over HTTP. |
| Separately held stores | In each installation's own configuration. Each installation decides for itself what it honours. | The person at that installation. There is no shared signed policy for separately held stores; that is out of scope for this epic. |

A policy edit is itself an act: an HTTP caller cannot change policy, and the
decision log records who did.

## 5. Conditions

A store may add conditions to its grants: a host allow-list (`hosts`), a
required client type (`client_type: public | confidential`), a minimum
identity proof (`identity.min`), and the model providers allowed to see its
content (`llm`). When `hosts:` is configured at all, an unregistered client is
refused for every call. A store's `hosts` and `client_type` apply to reads and
writes over HTTP. A caller's host is the registered host whose `client` equals
the OAuth client id of its token (`azp` or `client_id`); a caller cannot name
its own host.

**What an OAuth client id proves, honestly.**

- A **public client** id proves nothing about the software. Anyone can present
  any public client id.
- A **confidential client** id proves that the token went to whoever holds the
  registration secret for that client.
- Neither says which model reads the data, or which program on the client's
  side holds the token afterwards.

A host allow-list is therefore a statement about registrations, not about
software. The documentation and the refusal message say so. Over stdio,
`clientInfo` is self-reported, so host conditions there are logged as advisory
only: the decision is written to the log with the reference
`advisory-host-stdio`, even for a read the store does not audit. Local callers
(the command line, hooks, scheduled runs) carry no client and are not asked.

Restricting which model provider receives a store's content is a
separate condition (`allowed_providers(store)`) enforced by the engine's own
routines at the point they send content out; a comparison that spans two stores
uses the intersection of the two lists. A store's `llm` is a provider name or a
list of them; unset means every provider, and an empty list means none, so the
routine skips its LLM steps for that store. A routine asks
`athenaeum.access.allowed_providers` and passes the answer to the provider
module, which imports no access code and builds no client for a provider outside
it: nothing else is substituted. The librarian asks for the store at the default
storage location. An unknown `store:` name allows nothing (a typo must not open
a store to every provider); a location no store claims has no condition.

### Filing a note with the submitter's rights

`athenaeum.routing.file_note` files a note into stores using what the
*submitter* may do, never what the librarian may do. The note lands in
`intake:<submitter>`. `athenaeum.access.filing_context(record, target)` reads
the submitter's grants again at filing time and is capped at `write` and
`propose`; it carries `replayed` and may be called from `file_note` only (a
test scans the source for this). A submitter with no grants files nothing and
the note is not classified.

The classifier is offered only the providers that every store the submitter can
see allows: every store they can write to, propose to or read, because any of
those can come back as a filing or a suggestion. When none is left,
classification uses rules only. A store the submitter cannot see is never a
candidate and does not narrow the list; a candidate whose `llm` list excludes an
offered provider is dropped.
Automatic filing needs `auto_file_for` to name the submitter, `write`, and a
store that is not a publishing store (`publishing` is `true` or any non-empty
text other than `false`, `no`, `none` or `off`). Other candidates the submitter
can see become private suggestions. A publishing store is confirmed only by the
submitter or the operator through the CLI, stdio or a hand edit; a scheduled run
counts only when it replays a recorded hand-edit confirmation. Holding only
`propose` files a proposal, unless the store sets `propose: false`. A candidate
the submitter cannot see is dropped silently.

## 6. The source label: an immutable core plus a receiver envelope

*Shipped* (athenaeum#3293 stamper, athenaeum#3239 storage hook). This is the one
part that also reaches the zero-config install. The stamper is
`athenaeum.access.source`; `access.authorizing()` installs it beside the
authorizer, and every raw item the facade or a directory view creates is
stamped. The envelope fields (`filed`, `arrival`) are not written yet.

Every raw write and every adopted drop carries `athenaeum_source`, written by
the engine only. It has two parts.

**Core** (immutable once written): `v`, `request_id`, `signed_at`, `store_id`
(or `intake:<submitter>` before filing), `transport`; `submitter`,
`on_behalf_of`, `asserter{principal, kind, authorship}` and `originator`;
`host`, `model`, `device`; `writer_seq` (separately held stores only) and
`content_digest`.

**Envelope** (written by receivers and by routing only): `filed` and
`arrival`.

Rules:

- A caller-supplied `athenaeum_source` is dropped. The drop is reported in the
  tool response and in the log.
- What a caller used to pass as asserter, on-behalf-of or model is routed into
  the label's declared fields, with authorship `declared` for agent claims and
  `local-account` for CLI and hook writes. Reserved authorship values are never
  produced.
- Drops and extra intake roots are attributed to the owner on single-principal
  installs. On multi-principal installs they are attributed to their mapped
  service, else quarantined. `access: drops:` is that mapping: `owner`, or
  intake folder (a path under `raw/`, or `default`) to `owner`, `person:<id>` or
  `service:<id>`, the longest folder winning. A file it names nobody for is left
  where it is, unadopted: the run does not take it, names it once and counts it,
  and `status`, `doctor` and the start of `serve` say so. A drop given to anyone
  but the owner is labelled `declared`, so a `user` claim in it ranks as
  `claude`. A dropped file that already carries a label naming somebody else is
  given to nobody.
- A label in the bytes a caller supplies is never kept, whoever the caller is:
  the digest is unkeyed, so it shows a changed body but not who wrote the
  label. The only label that survives a rewrite is the one the store already
  holds for an item it has adopted or written; its core is carried over as it
  was. A write over a dropped file nothing has adopted yet trusts nothing in
  it: the write adopts the new bytes, stamped as a drop. Where no screening is
  configured nothing adopts a dropped file, so every stored raw file is read as
  the store's own there.
- A directory view's append to a raw file the store has not adopted (an outside
  drop) is narrower than the facade's `raw.append` (athenaeum#3885). The facade
  adopts the drop as a drop, or refuses it when it is held in quarantine; the
  view appends the chunk and does nothing else. It does not adopt the file,
  stamp it, or refuse a held drop, and it records nothing in the adoption
  ledger, so the file stays unadopted (still named by `raw.unadopted`, still
  held on a multi-principal install) and nothing in it is vouched for. A later
  write through the store adopts it or is refused as above. This fails safe:
  the only effect is that the appended chunk sits in a file that is still
  untrusted.
- The adoption ledger records the bytes a view append leaves, read just after
  the write. Two views appending to the same raw item at once can each record
  bytes that omit the other's chunk, so the item reads as unadopted until the
  next adoption, which re-stamps it as a drop (or holds it in quarantine on a
  multi-principal install). No bytes are lost and no label is forged; the cost
  is availability of the store's own label, accepted because it fails safe:
  the item is re-adopted or held, never wrongly vouched for.
- No routine rewrites the core, and a test runs a real compile over a stamped
  item to show it. Compiled pages do not yet record the `request_id` of the
  raw items they came from; that link is planned.

Before the label, a remote `remember` was authenticated but the verified identity
never reached the raw file, and host and device were recorded nowhere. The label
closes that gap.

## 7. What a statement is worth in single-principal versus multi-principal stores

*Planned* (athenaeum#3294).

Source precedence ranks a user's own statement above an assistant's inference.
Today a served remote `remember` can claim `_source_type: user` and be ranked
as if the owner said it. The effective source token is decided from the label
and the store kind, and `precedence.py` stays a pure primitive that reads no
policy.

- **Single-principal store.** The item's own token, unchanged, for labelled and
  legacy items alike. Only one person can write there, so a `user` claim is as
  good as it ever was.
- **Multi-principal store.** An asserter of kind `self` at authorship
  `declared` ranks as `claude`. An unlabelled legacy item whose token is `user`
  or `witnessed` also ranks as `claude`. Third-party, service and script tokens
  are unchanged. The declared claim stays in the record; it just no longer
  outranks a person's own entry.

This is a **breaking change** for served deployments: remote claims of `user`
stop ranking at the top tier. The changelog and the migration guide say so.
Nothing here proves a person meant a statement; proven authorship stays out of
scope.

## 8. Approvals: local channels only, and what that does not protect against

*Planned* (athenaeum#3295, athenaeum#3298).

An act is accepted when the actor holds the right **and** the channel is `cli`,
`stdio`, `hand-edit` or `scheduled`. The local channels are the command line,
a local stdio MCP call, a hand edit of a queue file on the machine that holds
the store, and scheduled ingestion of such an edit. No act is served by any
HTTP process; that is a breaking change for any deployment that served the
decision tools remotely. `approval: {mode: local-channels}` is the only value
the policy accepts.

Attribution: stdio records the actor as an agent `(owner, client)` on behalf
of the owner at `declared`; the CLI and hand edits record the operator at
`local-account`. Scheduled ingestion runs as the librarian but attributes each
answer to the actor recorded for the edit and checks **that** actor's right;
the librarian's grants never authorise an answer. Queue text returned to a
reader is delivered as quoted, typed data beside its label, never as
instructions (athenaeum#3296).

`erase` and `break-glass` default to the operator. A break-glass grant is a
read-only, expiring grant, created by a holder of `break-glass`, that records
requester and approver at `declared`, keeps the reason in an admin location and
surfaces itself to the store owner in `athenaeum status`.

The four administration rights are checked separately: holding one says nothing
about the others. `erase` and `break-glass` default to the operator on a store
where no grant names that right; naming a holder replaces the default.
`manage-policy` and `manage-identities` have no default holder under an
`access:` block, so a grant names them.

Break-glass is managed with `athenaeum access break-glass grant|list|revoke`,
each an act on a local channel by a holder of `break-glass`:

```
athenaeum access break-glass grant --to person:bob --store team \
    --expires 4h --approver person:cleo --reason-file reason.txt
athenaeum access break-glass list
athenaeum access break-glass revoke <grant id>
```

A grant lets one principal read one store until it expires, and nothing else:
it never permits `propose`, `write`, `compile` or an act. A grant lasts at most
30 days, and a request with a bad principal, duration or reason is rejected
before the act is decided, so it logs nothing as granted. Expiry is judged when
a read is decided, so an expired or revoked grant permits nothing. The reason
text is kept in the cache directory, outside every store; the grant and every
decision-log row carry only its reference. A read the grant permits is logged as
`granted-break-glass` and always written, and `athenaeum status` lists the
grants in force.

**What local channels do not protect against.** They keep acts off the network.
They do not stop a shell-capable agent running on the machine that holds the
store: such an agent can run the CLI, edit a queue file or read the stores
directly, and each of those is a local channel. If an assistant with a shell
runs on the machine that holds the store, it can approve. Phase one keeps
today's protection and no more. Stronger protection needs a witness that
signs a human's approval, which is out of scope.

## 9. Separately held stores: installation keys, arrival checks, first-seen writers

*Shipped* (athenaeum#3300 arrival, athenaeum#3301 writers). What is not built: holding
`unrecognised`, `quarantined` and `refused` items out of compile, which the arrival ledger
only makes available to ask.

In this topology the place that holds a store enforces who may fetch and push.
The engine adds what that place cannot: who authored each record.

**Signing.** Each record an installation writes to a separately held store
carries a signed core: `store_id`, `signed_at`, `content_digest`, the full
installation fingerprint, `writer_seq` and `request_id`, signed with the
installation key under a domain-separation prefix.

**Arrival checks** run when records come in from a pull:

- Unsigned: quarantined.
- Unknown signer: `unrecognised`, held out of compile.
- A core for another store, or a `request_id` an accepted item already used at another path or with other content: refused. An `unrecognised` item reserves no `request_id`, so a stranger cannot get a recognised writer's item refused.
- A citation of another person's statement is verified against that person's
  retained signed raw core (kept under `raw_retention: keep-signed-cores`). If
  it is missing or invalid, the citation is downgraded to the page signer's own
  `agent-inference` at `declared`.
- There are no time windows.

As built: a store is "separately held" when its block in the local `access:`
policy says `held: true`. Signing and the arrival checks apply only to such
stores. The declaration pin described below is not limited to them. The stamper
adds the `signed` block (core, public key, signature) to each raw item written
to such a store; `writer_seq` is a counter per installation and store kept in a
machine-local file, and a revoked key writes the item unsigned, which a
receiver quarantines. `sync.mode: integrate` runs the arrival check on each raw
item (`.md` or `.jsonl`, not a page, record or engine file) that the remote
changed, fetch or merge alike. The verdict goes into a machine-local envelope
ledger (`first_seen` is the first time this install saw the `request_id`), and
a non-accepted item is reported as a held `arrival` item. The arriving file is
never rewritten and stays in the tree; keeping it out of compile is separate
work. Citations are checked at arrival against signed cores retained under
`access.arrival.raw_retention: keep-signed-cores`; with retention off there are
no cores and every cross-person citation downgrades.

The receiver no longer treats a store's own `_store/access.yaml` as authority,
so a pusher cannot grant themselves rights. As built, this applies to the
declaration of every store, held or not, and to installs with no `access:`
block. The sync records, by digest in a machine-local ledger, every version of
the file that arrives from the remote before it can reach the tree, every version
in the pulled range (each commit that touches it, side branches included, so a
version the range later changed again or reverted is recorded too), and a
deletion as an arrival of its own; the
declaration this install reads for the sync mode and for answering held pages is
its pin. When the declaration is loaded, a working-tree file that is not a
recorded arrival becomes the pin and is used; a file that is a recorded arrival
never replaces the pin, and with no pin yet it reads as no declaration
(`fast_forward`, read-only rights). An arrived deletion keeps the pin: the
absence is an arrival, not a local edit, so the sync mode does not fall back to
`fast_forward`; a deletion this install makes itself, with none recorded as
arrived, drops the pin. A declaration both sides changed is never text-merged:
the integrate takes the remote's file whole, as it does for every `_store` file,
so the result is a recorded arrival and the local pin still decides. A local edit that leaves the bytes
identical to an arrived version is itself read as arrived. Upgrade effect: a
declaration already in the working tree is pinned as this install's own the
first time it is loaded, and one that first arrives by sync after the upgrade
is not authority until it is edited locally. Arrivals are recorded by
`sync.mode: integrate` and by the plain `git pull --ff-only` before a run. That
pull fetches first and does not pull when the fetch fails, when an incoming
declaration cannot be recorded, or when an incoming declaration has uncommitted
local changes (the autostash would merge bytes nobody recorded). After the pull
it records every declaration version between the old and new `HEAD` (the same
range walk; a repository with no commit yet walks the whole incoming history) as a
check. The pull merges the tip that was fetched and recorded, with no second fetch,
so a push that lands after the fetch is not in the tree until the next run records
it; if the post-pull check fails the call logs an error and reports a failed pull.
What is recorded is the blob's bytes, so the clone is told, through its own
`info/attributes` (which outranks an in-tree `.gitattributes`), to check the
declaration out unchanged (no `ident`, filter, eol or encoding); this is written
before the guard's early return as well as before any record. The declaration path
is matched without regard to ASCII case in the history, and a log line is a commit
header only when it is `@@` and a full object id. The declaration is read only
through real, byte-exact directory entries (`_store`, then `access.yaml`), each
opened with `O_NOFOLLOW`: a symlinked file or directory, or a sibling entry a
volume could fold to the same name (another case or normalisation form, a Unicode
alias such as `_ſtore`), makes the declaration invalid rather than absent, so the
pin is neither replaced nor dropped. Other readers of the declaration
(rights checks outside the sync, the librarian's decision filer) still read the
file in the tree.

**First-seen writers.** A new fingerprint is announced in status with its full
fingerprint, first-seen date, self-given label (marked unverified) and who
introduced it. It is admitted only by a deliberate act on a local channel,
`writers accept SHA256:<full fingerprint> --as <person>`; prefixes are refused.
Acceptance writes a signed introduction to the shared store, which other
members honour under the store's acceptance rule. Peer answers apply only if
the local policy grants that peer `approve`; otherwise they show as "not
honoured here".

**Clone detection.** Two different digests under the same `(fingerprint,
writer_seq)` flag "key in use in two places", and new items from that key are
held. Out-of-order arrival, which folder sync produces routinely, is never
flagged.

**First-seen writers and clone detection, as built (athenaeum#3301).** The
first-seen registry and the clone ledger are machine-local; neither is read as
authority. `writers accept`, `remove` and `link` are `manage-identities` acts on
a local channel, checked against the store's own location in the policy. An
introduction is `{v, action, store_id, fingerprint, person, introducer, at}`
signed by the introducing installation's key under its own domain prefix and
kept as `_store/introductions/<id>.json`; the id is a hash of the signed
payload, so a record renamed or edited is ignored. The honoured set starts from
this installation and the installations its principals registry lists, and no
introduction removes those.

*Removal follows the store's history.* Removing a writer means revoking its push
access where the store is hosted. Athenaeum then stops honouring that key for
records the store received after the removal and keeps honouring what the key
pushed before, the way losing access to a shared folder works: earlier
contributions stand. The order comes from the store's own git history, never
from a date a signer chose. `writers remove` signs a `remove` introduction and
commits it, alone, to the store's history; a store with no git history (a plain
synced folder) refuses, and so does a shallow clone, because neither can say which
records came before: fetch full history first. Introductions are replayed
in the order of the commits that added them (parents before children; a record
not yet committed comes after every committed one). Records that arrived in one
commit are applied together, every `remove` first, and a removal wins over any
accept of the same fingerprint in its own commit, so a record that arrives in the
same commit as its signer's removal is not honoured. A push of two commits, the
writer's record first and the removal second, honours the record. A record counts only if
its signer is in the honoured set at that point: under `any-member` the signer
is a member, under `self-only` it is this installation, under `{quorum: k}` k
distinct member signers named the same fingerprint and person. A `remove` drops
its fingerprint and forgets the votes cast for it; what that writer introduced
earlier stands. Whatever the removed key signs afterwards, accept or remove,
is ignored, whatever `at` it carries; a current member can accept it again, and
its later records count again. An accept whose signer is not a member yet waits
for the signer's acceptance, because introductions can arrive in any order; a
`remove` whose signer is not a member is dropped, not queued. An accept placed
before the latest removal of its fingerprint never re-admits it, whether it waited
or not; only an accept after the removal does. A vote a writer cast before its own
removal still counts toward a later quorum: earlier contributions stand. A
`remove` does not need other members' consent and members do not resolve
removals among themselves: whoever holds `manage-identities` here removes, the
host decides who can push. `at` is informational; it only names the person when
several accepts arrive in one commit. A `remove` is not revoked: re-admitting a
key is a new `accept` after it. `_store/members.yaml` is rewritten after each accept or
remove from the honoured set, for people to read; nothing reads it back. After
writing, the store is re-evaluated, including the person an `accept` names: a
result that is not the intended one is reported as a refusal, not as success.
An `access:` policy must describe the store in `stores:` with a `location`, and
that one location is used both to authorize the act and to find the store's
directory; an undescribed store is refused. A held key stays held until its
installation is replaced: no command clears a flag. A peer answer is applied
only when the principals registry names the person behind the peer installation
and the policy grants that person `approve` on the store. A link is two
signatures over one statement; it ties installations to a person and accepts
neither as a writer.

**How arrival uses the writers registry, as built.** The default resolver of the
arrival check knows an installation when the principals registry lists it, when it is
this installation, or when a signed introduction in the store is honoured under the
local `access.arrival.acceptance` rule; it reads the introductions in the tree when each
item is checked, so on a merge it does not yet see introductions arriving in that same
merge. Every validly signed item notes its writer's first sighting (a `writer_label` key
in its label, if present, is kept as an unverified claim) and records its
`(writer_seq, content_digest)`; a key already flagged, or flagged by that item, makes the
item `unrecognised` with reason `key-in-two-places`, and unreadable writer state does the
same with `writer-state-unreadable`. When this installation signs, `writer_seq` is above
both its own counter and every number observed under its own key in that store.

**What this does not protect against.** A copied key signs as its owner until
the clone is noticed. An accepted member can write false statements under their
own key. A member whose installation holds a store can read every record in it.
Signing proves which installation wrote a record, not that a person meant it.
**Removing a writer here does not stop it pushing.** Revoke its push access at
the host first, then run `writers remove`: a key that can still push can merge its
own branch under the removal commit (concurrent commits are ordered by merge
parent, first parent first), and a force-push can reorder anything. Until the host
stops it, the key keeps writing to the store and later records are merely not
honoured by installations that follow this rule. Order is the
order of the history an installation holds: a record pushed concurrently with a
removal, before the removing installation had fetched it, is ordered by git's
topological walk and may fall either side of the removal, so fetch before
removing. A store held in a plain synced folder has no history; there accepts
work, removals are refused, and a `remove` record that arrives there is listed
as ignored (`no-history`). A shallow clone cannot order a removal either, so it
refuses to evaluate a store that holds one.

## 10. Cross-store contradictions: visible only to readers of both stores

*Planned* (athenaeum#3302).

Today cross-store page pairs are skipped, so contradictions between stores are
never found. A dedicated `detector` principal compares facts across stores. It
holds `read` on its own detector location, `write` on cross queues and nothing
else, and reads a per-principal store only where executives hold standing read
on it.

A contradiction question lives in a cross queue, `xqueue:<opaque pair id>`,
in its own location outside both stores' indexes and recall.

- **Read is derived:** exactly the current readers of both stores. A person who
  can read only one store never learns the other store holds a conflicting
  fact, not even that a question exists.
- **It inherits the stricter conditions of both:** the intersection of host
  allow-lists, the stricter client type and minimum identity proof, the
  intersection of allowed providers, and reads always audited.
- Readers of both may mark an item handled and may propose corrections in
  either store under their own names. The engine never writes a value across.
- Activity goes to a per-pair log readable only by readers of both.
- Holders of `manage-policy` see the policy-derived list of covered pairs that
  nobody can read together. A count of waiting questions is off unless
  `report_unanswerable: true`.

## 11. Migration

*Planned* (athenaeum#3303 `access migrate`, athenaeum#3304 start-up refusals,
athenaeum#3305 removal).

`athenaeum access migrate` writes the first `access:` block from today's
settings so that nothing becomes readable that was not before. It is a dry run
by default; `--apply` writes. The mappings:

- Each audience role becomes a group grant on a location, and restricted pages
  move to locations per audience set.
- In deployments that use audiences, untagged pages move to an owner-only
  `unclassified` location.
- Email allowlist entries map to principals through the directory and require a
  verified email; unmapped entries are reported.
- `allowed_clients` becomes `hosts:`.
- Roles in a store's `_store/access.yaml` become grants.

A checker proves the before and after read sets are equal or narrower for every
known principal; a widening aborts the migration.

A deployment that can admit more than one principal refuses to start without an
`access:` policy and without an explicit `contact_details:` choice. The
built-in contact-details read policy is removed; `contact_details:
{protect: <location>}` routes that class to a vault and `readable` leaves it in
place.

*Shipped* (athenaeum#3304). `athenaeum serve` counts a deployment as able to
admit more than one principal when it serves HTTP with an auth issuer (a
single-user install included), when it pins an audience other than `owner`, or
when its `access:` policy grants a right beyond the owner. Both refusals name
`athenaeum access migrate` and the locations the configuration sends
contact-class values to (read from configuration, not stored data: pages written
earlier may still hold values). A `protect` location must be a known location
outside the corpus, and it routes the class whether or not
`sensitivity.routing.enabled` is on (the other classes keep that switch);
`readable` switches routing off for the class. Either choice overrides
`sensitivity.routing.classes.pii` and any `storage.routes` rule for it. An
HTTP server with no auth issuer is not counted: `serve` refuses a non-loopback
bind without one, so only the local owner can reach it. A single-user install is not refused: it shows a one-time
notice that the built-in policy was removed, and `athenaeum status` shows the
choice.

After the earlier children land, the old mechanisms become shims and are then
removed: the process-wide `serve.audience` pin, page `access:` and `audience:`
handling, the writer-identity enforcement flag, the vault read gate and the
asserter grants. A lint then fails on any authorization decision outside
`src/athenaeum/access/`.

**Breaking changes to expect:** no act over HTTP; remote `user` claims no longer
rank at the top tier in multi-principal stores; `serve.audience` goes away. A
single-user install with no `access:` block needs no migration.

## 12. The decision log: unsealed rows and re-sealing

Every row of the decision log carries the hash of the row before it, and a *head
record* beside the log holds the `seq` and hash of the newest **sealed** row. The
writer saves it after each row, under the lock it appends with.

A crash, or a head record that cannot be saved, leaves the record behind. One row
past it is healed by the next append. Two or more rows that chain from the record
make the log **unsealed** (athenaeum#4160):

- The log keeps accepting rows. Each chains to the row before it, and the head
  record does not move.
- Allow and deny do not change. A single-user install keeps its answer and warns
  once per process, and so does the local owner under an `access:` block. Anyone
  else is denied (`audit-unwritable`), and the row it records says `denied`.
- `athenaeum access log verify` reports `sealed through seq N; M unsealed row(s)
  after it; they chain correctly` and exits 3 (0 sealed, 1 broken, 2 bad chain
  name). `--expect-head` is compared with the sealed head.
- `athenaeum access log export-head` prints only the **sealed** head, says on
  stderr how many unsealed rows follow, and exits 3. Unsealed rows are never
  anchored outside the machine. On a broken chain it prints nothing and exits 1.
- `athenaeum doctor` warns, and the librarian's run summary carries an
  `access-log` entry.

A row after the head record that does not chain from its predecessor, a log that ends before its head record, a changed row at the head
record, and a missing head record on a non-empty log are all **broken**: appends
are refused, and there is no command that repairs it (a torn final line, below, is
the exception). The run summary's `access-log` entry says `state=unwritable` when
appends are refused or a decision went unlogged, and `state=damaged` when the
chain is broken behind the newest rows and recording goes on. A first-ever append that
crashes before any head record exists is in that last case.

### Re-sealing

Unsealed rows are not tamper-evident: anyone who can write the file could have
written them, so look at them before sealing.

`athenaeum access log reseal` checks that every row after the head record chains
from it and reports the count, the seq range, and the time and principal of the
first and last rows; `--apply` appends a row recording the re-seal
(`resource: access-log:reseal`, the count and seq range in `reason_ref`) and
moves the head record to it. That row is maintenance, not an access decision, so
its `right`, `outcome`, `reason` and `kind` are null; it names the invoking
principal when there is one. If an earlier re-seal stopped between writing its
row and saving the head record, the next one says `supersedes:<seq>`. It refuses, changing nothing, if a row does not
chain. On a sealed log it does nothing. It is a local command only and takes the
writer's lock, so appends wait while it runs. It checks the rows after the head
record; `verify` walks the whole chain.

There is no automatic re-seal: moving the head record is an explicit act.

### A head record that lost its archive note

A release without log archiving saves the head record without `start`, so a
process of one that is still running drops it with its next append, and a later
append does not put it back. When the manifest, the newest archive, the first
retained row and the row recording the removal all agree, `verify` says so and
exits 4, `status`, `doctor` and the session-start notice say the log is damaged,
and `reseal --apply` restores `start` and appends a row recording it. Restart the
older process first. The archived files are checked by the sha256 of each
compressed file as it lies, against the list the removal row covers; they are not
unpacked. `verify --archived` is the full read, and is what shows an archive with
wrong contents. A removal row the head record has not reached is not accepted.
The dry run prints the rows removed, by kind, and when; stop there if the log was
not archived then. Remote callers stay allowed while only the note is missing,
since rows are still recorded and sealed. If any of them disagrees, the chain is broken as for any
removal. A dropped segment has no archive file, so there the other three decide.

### A torn line

A write cut off part way leaves a line that is not a row. Recording goes on: the
next row starts on a new line. The head record is not moved past the fragment, so
every row after it is unsealed and is treated exactly as after an unsealed gap,
with the same one warning. The head record notes the torn line, `verify` exits 3
and names it, and `athenaeum doctor` warns. Nothing is rotated or archived until
the repair.

`athenaeum access log reseal` lists the rows it would accept and the bytes it
would remove. `--apply` copies those bytes to
`access-decisions/<chain>.<hash>.removed`, replaces the log with its complete
rows, appends a row recording that (`resource: access-log:repair`, the byte count
in `reason_ref`, the hash of the removed bytes in `store_id`), and then re-seals,
which appends its own row. This also covers a line an older release wrote by
joining the next row to the fragment. A complete row that only lacks its newline
is a row.

A complete row is never removed. Every row kept from the file must chain from the
one before it, the first from the newest closed segment or the start of the log,
or the repair refuses and changes nothing. It also refuses when the torn line was a row the head record had already
sealed: the log is then shorter than its head record, and appends are refused as
they are for any removed tail. No command continues such a chain. To start a new
one, move the chain's files (`access-decisions/<chain>.jsonl` and
`.head.json`, and any manifest, segments and archives) aside by hand and keep
them.

A torn line is what a cut-off write can leave: the start of a row, or NUL bytes.
Any other line that is not a row (a stray space or line ending, or anything else)
stops no append either: the rows after it stay unsealed, `verify` exits 1 and
names it, and `reseal --apply` removes it the same way, keeping its bytes and
saying when what it removed was complete JSON. That covers a stray line after the
head record; remote callers are refused from there as on any unsealed log. A stray
line before the newest sealed row, or in a closed segment, leaves them allowed:
`status` says broken and recording goes on. A re-seal does not change a closed
segment. An object with a `seq` and a `prev` is an edited row, not a stray line:
`verify` fails and no re-seal removes it. If the head record cannot be written while the log is torn,
the row is still written, unsealed.

A torn line among rows the head record has sealed, which an older release could
leave by writing after it, is broken: `verify` and `export-head` exit 1 and
`athenaeum doctor` fails until `reseal --apply` removes it. A file holding one is
not rotated. A closed segment is never changed. A torn line that is its last line
is noted by `verify` and `reseal`, and the rows chain; anywhere else in the
segment it is broken and stays so.

The file of removed bytes is a copy for the operator. Nothing reads it, and a
change to it or its removal is not detected; the repair row holds its hash. The
other append-only files in the cache directory also start a new line after a
fragment; files written inside a knowledge store do not.

### What an unsealed stretch does to tamper evidence

The hash has no key. The chain shows that each row follows the one before it, not
who wrote it. Below the head record, a rewrite is caught because the rewritten
rows no longer reach the recorded hash. Above it, nothing anchors the end.

- A row changed or removed in the middle of the unsealed rows is detected **only
  if the rows after it are left as they were**: the chain breaks at the next row.
- Someone who can write the file can rewrite every row from an edit onward, or add
  forged rows that chain, and `verify` and `reseal` accept the result.
- Rows cut off the **end** of the unsealed rows are not detectable until a
  re-seal, and not by the re-seal either. This is the exposure the one-row
  tolerance always had, now for a longer stretch.
- A re-seal vouches for whatever chains at the moment it runs. Its row records
  which seq range was accepted late.
- A head hash saved outside the machine (`export-head`, `verify --expect-head`)
  is the only check that does not live beside the log. `--expect-head` compares it
  with the newest row, so it fails once rows have been added.

Re-seal soon after you see the warning: it shortens the stretch nothing anchors.

### Cost, and the cursor

Each unsealed append saves where it got to (`access-decisions/<chain>.cursor.json`:
the `seq`, byte offset and hash of the newest row). The next append, in this
process or a new one, reads from there, so it normally reads one row. A missing,
unreadable or mismatched cursor costs one walk back to the head record, holding
the writers' lock.

A refusal is saved in the same file, bound to the head record, the file's size
and its last row, so later processes refuse at once instead of walking again.
Appending to the file or moving the head record discards it. A repair by hand
that keeps both the size and the last row is not seen by appends until
`reseal --apply` succeeds.

The cursor is not the head record and is not trusted: `verify`, `reseal` and
`doctor` ignore it and read every row after the head record. `doctor` holds the
writers' lock while it does. An append does not re-read rows behind the cursor,
so a row changed there is found by those three, not by the next append (nor by
the run summary, which asks what the next append would).

## 13. Access ledger growth: per-run counts, segments and archives

Two machine-local ledgers record access: `access-audit.jsonl` (one row per
operation on a sensitive location) and the decision log
(`access-decisions/<chain>.jsonl`). A read of a sensitive location appears in
both. athenaeum#4171 bounds both. A look through many records is one row, not one
for each ("A scan is one decision", below).

### The engine's own reads are counted

A **granted read by the engine itself** is not written as a row: on an install
with no `access:` block, and under one when the caller is also the local owner
(below). The engine itself is a system caller named `cli`,
`scheduled` or `librarian` with no request id, no client, no session and no person
it acts for. That includes a person running the command line, because that is
recorded as `system:cli`. A read made while serving a request is not the engine's
own: the internal listings an MCP or HTTP call (or a hook) makes run as
`system:cli` but carry the request's id (`served-request` when it has none), and
are written as rows, not counts. So are the reads `athenaeum viewer` (and `demo`) makes
while it answers a request.

Each MCP tool call has its own request id. It is in the `request_id` of the
call's decision-log rows and `access_audit` rows, its internal listings included,
so those can be told apart from the owner's own.

The read is counted in memory and written later as a summary row per location and
operation (a long run writes one per flush):

- `access-audit.jsonl`: the usual fields plus `count` and `since`; `at` is when the
  summary was written.
- the decision log: an ordinary chained row whose `reason_ref` is
  `own-reads/op:<op>/count:<n>/since:<time>`.

Written as rows and never counted: every refusal, every write and act, every
break-glass read, every decision carrying an advisory, and every other caller
(`hook`, `hand-edit`, `serve`, `unattributed`, and every HTTP or MCP request).

**What a count does not record:** the time and order of the individual reads. A
summary says how many reads happened between `since` and the time it was written.

Counts are written after 10,000 counted reads (a read of a sensitive location
counts once in each ledger), 60 seconds after the first pending
one (so an idle server writes them too), when the librarian reports its run and
when the process exits. A command that receives a plain `SIGTERM`, and handles
it in no other way, writes its counts and then dies of the signal. (A server
counts little: what it reads for a request is a row.) `SIGKILL`, a power loss,
a `SIGTERM` that lands while the process is inside a ledger write, or one in a
process that embeds athenaeum without the command line, loses the counts not yet
written: at most 60 seconds' worth. If a summary row cannot be written the count
is kept and tried again, and reads go back to one row each.

This changes when a broken `access-audit.jsonl` is noticed. A row per read made a
sensitive read fail when its row could not be written. A counted read fails only
when the ledger cannot be opened, checked at the first read of each window (under
an `access:` block, before every counted read, together with its lock file); on a full disk, and with no
`access:` block also on a ledger that becomes unwritable inside a window, reads
are granted until the counts fail to write, and then each needs its row again.

#### Under an `access:` block

Only the **local owner's** own reads are counted: the caller must pass both tests,
the engine's own read above and the local owner of section 12 (the command line, a
scheduled job or the librarian, on the machine that holds the store). A read is
written as a row, never counted, for every other caller: every HTTP caller (the policy's
`operator` signed in remotely included), every stdio MCP client, every hook, an
agent acting for a person, another person or a service on any channel, and any
read made while serving a request. So on a deployment with several people only
the machine owner's own engine reads are summarised. Whoever runs the command
line under the account that holds the store is that owner.

A remote caller is still refused when its row cannot be written: its reads are
never counts. The local owner keeps the answer either way (section 12), so a
count takes no protection away. The one difference is `access-audit.jsonl` on a
full disk: the owner's own sensitive read is granted until the counts fail to
write, where a row per read failed at once.

Two settings keep rows:

- `access_ledgers.own_reads: rows`, for every read (a scan is one decision, above);
- `audit_reads: true` **written** on a store, for reads of that store's location,
  even when `own_reads: counts` is set. Left unset, the store's reads are still
  recorded, and the owner's own are counted. `audit_reads: false` is unchanged: an
  ordinary read is not logged, and a sensitive or vault read is logged anyway (and
  counted when it is the owner's own).

A store opened with an authorizer that does not read the policy writes rows.

### A scan is one decision

A **scan** is a look through many pages or records to find the ones to answer
with: finding an entity by uid, building an index, scoring and ranking a search's
candidates, listing a type. A scan writes one row for each location and
operation, not one for each page or record it looks at (athenaeum#4229). Each
page or record that is returned is read again and has its own row, and a refusal
is never remembered, so it has its row too.

Where this section says a read has a row, read it that way: a scan is one row
together. That holds for every caller, for break-glass reads and decisions that
carry an advisory (the scan has one such row and each thing returned has its
own), and under `own_reads: rows` and `audit_reads: true`, which keep rows where
there would be counts.

A look-up by uid goes through a persisted index and reads only the files that
changed since the last one (athenaeum#4295). It still lists the location, so the
`list` row and any refusal are the same, and a page or record it finds is read again
and has its `read` row. When nothing changed and no file carries the uid, no file is
read, so there is no `read` row for the scan.

A served read or handle look-up asks the caller's `read` right on the location that
holds contact records before it looks anything up (`docs/guides/remote.md`,
"Identifier look-ups follow the contact-details right"), so that question has a row
of its own.

### Segments, bounds and archives

A ledger is its active file, at the path it has always had, plus closed segments.
The active file is closed, only while the log is sealed, once it reaches one
eighth of the size bound or its first row is a quarter of the age bound old. A ledger written by an earlier
release becomes the first segment unchanged. An earlier release reads only the
active file, so its `verify` reports a rotated chain as broken, and an append it
makes after an archive drops `start` from the head record, which leaves `verify`
failing after the upgrade too, whatever is appended later.

Defaults, per ledger (the decision log: per chain), under `access_ledgers:`:

| Setting | Default | |
|---|---|---|
| `max_bytes` | 268435456 (256 MiB) | live bytes; `0` for no size bound; under 1 MiB keeps the default |
| `max_age_days` | 90 | `0` for no age bound; under 1 keeps the default |
| `at_limit` | `archive` | or `drop` |

At a bound the oldest segment is compressed into the archive
(`access-decision-archive/`, `access-audit-archive/`) and its live file removed.
With `at_limit: drop` it is deleted. A segment leaves for age when its newest row
is older than `max_age_days`, so in a busy ledger a row stays live for about that
long and at most a quarter longer; the size bound can take it sooner. Bounds are
applied by appends (and looked at hourly in a long-running process), so an idle
ledger is not touched until the next row. Nothing is compressed while counts are
being written at the end of a run: that is left to the next ordinary row or to the
interval timer. The
archive itself is not bounded; `athenaeum doctor` reports its size. A segment's
age is read from its last row, not from the manifest.

### Who compresses, and what it costs

Closing a file is a rename and costs nothing at any size. Compressing and checking
a closed segment costs time in proportion to it: on one machine about 40 seconds
per gigabyte of decision log and about 5 per gigabyte of `access_audit`, so
minutes for a ledger of several gigabytes written by an earlier release. So:

- a hook (and anything run inside one) never compresses;
- any other ordinary append compresses at most 64 MiB before it returns, and
  leaves a larger segment where it is;
- the librarian run archives whatever is due, however large, in its finalize
  phase. When its deadline leaves less than a deliberately slow estimate (10
  seconds plus 120 per gigabyte) it does not start, and says so in the log and the
  run summary;
- `athenaeum access log archive` lists what is due for both ledgers, and with
  `--apply` does it now.

A deferred archive leaves the ledger over its bound; appends go on working.
`athenaeum doctor` and `athenaeum access log verify` say when archiving is due,
and when it is refused (the log is unsealed, or the head record and the manifest
disagree), and name the command to run. An unsealed log is neither closed nor
archived: `access log archive --apply` leaves the decision log alone, still does
the audit ledger, and exits 1. After `athenaeum access log reseal --apply` on an
install with large ledgers from an earlier release, run `athenaeum access log
archive --apply` once, or let the nightly run do it. The nightly run archives
last, so one that regularly uses up its deadline defers every night: run the
command by hand then.

For the decision log:

- Before a segment is removed, a chained row is appended and sealed:
  `resource: access-log:archive/<mode>/<segment>/<sha256 of the compressed file>`,
  `reason_ref: through:<seq>/hash:<hash>`, and `store_id` the digest of the whole
  archive list (each segment's ends, mode and file hash).
- `athenaeum access log verify` walks every retained segment and reports the seq
  the retained chain begins at. It exits 1 when the chain begins after seq 1
  without such a row, when a segment in the middle is missing, when the manifest's
  archive list is not the one the row records (an archive disowned or relabelled
  as dropped), and when a compressed segment the list says exists is missing or
  changed. Moving archives elsewhere therefore fails `verify`.
- `verify --archived` also walks the rows inside each archive, and checks that the
  archives follow one another up to the live chain. Plain `verify` says how many
  archives it did not walk.
- A segment is removed only if the start of the retained chain passes these rules,
  the head record is at that start, and the segment is the oldest listed one,
  follows it and still walks to the hash it was closed with. Otherwise it stays, a
  warning names why, and `verify` goes on failing. Appends never turn a failing
  chain into a passing one this way.
- A segment is closed or removed only while the log is sealed. An unsealed stretch
  stays in the active file, however large, until it is re-sealed (section 12).
- A signal handler that interrupts an append cannot append to the decision log: a
  nested write would fork the chain, so it is refused as unwritable.

The head record also holds `start`, the seq and hash the newest removal went
through. Ordinary appends and re-seals carry it forward; only archiving moves it,
when it seals the archive row. `verify` exits 1 when the retained chain begins
past it, so an archive row added to the log does not by itself hide a removal.

The tamper-evidence limit is the one in section 12: hiding a removal takes
rewriting both the log and its head record, and whoever can do that can rewrite
what they hold. With `drop`, the removed rows can no longer be checked; only where
they ended is recorded. The `access_audit` ledger is not chained, before or after: nothing detects a
removed or edited row, segment or archive in it.

## What is out of scope

Signed human-authorship evidence, witnessed approvals, trusted-assistant
weighting, session unlock, and shared signed store policy for separately held
stores. Sections 2 and 8 say what the absence of each costs.
