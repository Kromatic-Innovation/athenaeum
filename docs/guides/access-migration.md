**Reference:** [mcp](../modules/mcp.md) · [routing](../modules/routing.md)

# Moving to an access policy

Before the `access:` block existed, who could read what was decided in several
places: the audience a served process is pinned to (`serve.audience`), the
`access:` level and `audience:` roles in each page's frontmatter, the
`serve.auth.allowed_identities` and `serve.auth.allowed_clients` lists, and a
store's own `_store/access.yaml`. `athenaeum access migrate` reads all of them
and writes the one policy that says the same thing, so that nothing becomes
readable that was not readable before.

It is safe to run first: the default is a dry run that prints the plan and
changes nothing.

## I want to see what the migration would do

```bash
athenaeum access migrate --path ~/knowledge          # prints the plan
athenaeum access migrate --path ~/knowledge --json   # the same, machine-readable
```

The plan lists, in order: the locations it would create, the pages it would
move and where, the `access:` block it would write, the entries it could not
map, its notes, and the read-set check. An install with no audience, no allow-list, no client list and no store
declaration has nothing to migrate and says so.

The migration reads `athenaeum.yaml`. A pin or an allow-list that exists only as
`athenaeum serve` flags or environment variables (in a service unit, for example)
is not in the file, so the migration cannot see it and reports nothing to
migrate. If that is your install and you are its only user, write the policy by
hand: see the next section.

## Single owner, one remote identity

This is the policy for one person who uses their own store locally and also
reaches it from one remote sign-in (`athenaeum serve --transport http --profile
remote` with an OAuth issuer and one allowed identity). It is written by hand.
Do not run `access migrate` for this case: for a remote profile it plans for a
team, moves every untagged page out of the default wiki and leaves the remote
identity only the pages marked `access: open`.

Add this to `athenaeum.yaml`:

<!-- recipe:single-owner-policy -->
```yaml
access:
  version: 2
  contact_details: readable
  drops: owner
  stores:
    main:
      location: wiki-markdown-embedded
    excluded:
      location: excluded
  roles:
    full: [read, propose, write, compile, approve, manage-policy, manage-identities, erase, break-glass]
    remote: [read, propose, write]
  grants:
    - to: owner
      role: full
      "on": [main, excluded]
    - to: person:me-remote
      role: remote
      "on": [main]
```

If the knowledge directory is a git repository, add `principals.yaml` to its
`.gitignore` **before** you create the file. The librarian's snapshot commits
everything git does not ignore, so otherwise your sign-in identity goes into the
history, and from there to wherever the repository is pushed. Ignoring a file
that is already committed does not remove it: `git rm --cached principals.yaml`
stops tracking it, and the earlier commits still hold it.

```sh
echo principals.yaml >> .gitignore
```

Then add this to `principals.yaml` in the knowledge directory, with the issuer and
subject of your own sign-in:

<!-- recipe:single-owner-principals -->
```yaml
version: 2
people:
  - id: me-remote
    label: Me (remote sign-in)
    identities:
      - {iss: "https://idp.example.org/", sub: "auth0|example-subject"}
```

`iss` must be exactly the `iss` value in your issuer's tokens, character for
character, trailing slash included. `https://idp.example.org` and
`https://idp.example.org/` are two different issuers, and with the wrong one your
sign-in is refused as one the registry does not list.

What it says:

- `drops: owner` says that a file another program puts under `raw/` (an
  assistant's memory folder, an importer) is yours. Without it such files are
  left where they are and not compiled, because a server with more than one
  principal cannot tell who wrote them. To give one folder to somebody else,
  write a mapping: `drops: {default: owner, partner-export: "service:partner"}`.
  With `drops: owner` (or a mapping whose every value is `owner`, with a
  `default`) your own notes from before they were labelled also keep their rank.
  Once one folder is given to somebody else, an unlabelled note cannot be told
  apart from theirs and a `user` claim in it ranks as `claude`.
  "Left where they are" means not compiled: the text of a held file can still be
  found by search.
  A file behind a link is never labelled. So a linked folder under `raw/`, or a
  linked extra intake root, that is not yours is not compiled and nothing in it
  is removed, whether `storage.intake_roots` lists it or not. In a linked folder
  of your own, a compiled note is removed as it is in `raw/`, after a copy to
  the undo area. An extra intake root given by an absolute path outside the
  knowledge directory counts as linked, and `drops:` names it
  `_extra-intake/<folder>-<digest>`; the warning that leaves it prints the name.
- `owner` is you on the machine that holds the store: the command line, hooks,
  nightly runs and a local MCP server. It holds every right on the wiki and on
  the `excluded` location, where contact details and other sensitive values live.
- `person:me-remote` is your remote sign-in. The registry file lists the bare id
  (`me-remote`); a grant names it `person:me-remote`. It reads the wiki, and
  `remember` works for it, because `remember` needs `write`. It holds nothing
  on `excluded`, and it cannot answer a decision queue or change the policy: those
  are acts, accepted only from the machine that holds the store.
- Nothing is granted to `anyone`. A caller the issuer signs in but the registry
  does not list is refused.
- `contact_details: readable` only turns off routing by pattern. The privacy rule that
  ships still takes email addresses, phone numbers and street addresses that you have not
  cleared off a page when it is compiled: see
  [The shipped rule](privacy-rules.md#the-shipped-rule). Keep
  `--sensitive-reads off` on the server (the `remote` profile sets it), so no
  sensitive value reaches a remote caller.

To end the remote sign-in, remove its entry from `identities:` or add
`revoked_at:` with a past time to it. A running server looks at
`principals.yaml` again at most every five seconds and reads it again when it
has changed, so the identity stops resolving within that time, with no restart.
If the file is deleted or no longer parses, nobody resolves until it is fixed,
and the server log says so. An identity whose `valid_from:` is in the future
does not resolve yet.

### What the remote sign-in can and cannot do with `write`

`write` lets it add notes with `remember`. It does not let it say how much a
note should be believed. Whatever `sources` it declares (`user`, `witnessed`, an
API or a site) is recorded as its declaration and the note ranks as any remote
note does; `explicit_request`, which exempts a note from your `never` capture
rules, is ignored. Both need `compile`. This recipe does not give the remote
sign-in `compile`, on purpose: `compile` lets a caller change pages.

For the same reason `raise_decision` and `set_capture_rule` are refused to the
remote sign-in under this recipe, although `serve --profile remote` registers
them. Both write into the wiki (a new pending question, a rule proposal), and
that needs `compile`; `propose` alone is not enough.

### If you want the remote sign-in to be you

Set `operator:` in the policy to the registry id, written either way:

```yaml
access:
  operator: me-remote        # or: person:me-remote
```

A caller signed in as that registry person is then the install's owner over
HTTP and holds everything `owner` is granted there, including `compile`. Acts
(answering a decision queue, changing the policy) are still accepted only from
the machine that holds the store. With no `operator:` line the owner is the
local account only, whatever ids the registry uses. `athenaeum doctor` shows who
the operator resolves to in its `access_operator` row.

What changes locally once the file has an `access:` block, even though you are
still the only user:

- **The decision log is kept.** Every write, every act, every refusal and every
  read of a sensitive location is recorded in the access decision log. Ordinary
  reads are recorded too, unless a store sets `audit_reads: false`.
- **Your own batch reads are counted, not listed.** The reads the command line, a
  scheduled job and the nightly run make for themselves are written as a count per
  location and operation. Your remote sign-in, hooks, a local MCP client, every
  refusal and every write get a row each. A look through many pages or records
  to find the ones to answer with is one row, and each one returned has its own.
  To have rows for your own reads too, in place of counts, set `access_ledgers: {own_reads: rows}`, or write
  `audit_reads: true` on a store.
- **Your own local work does not depend on that log.** If a row cannot be written,
  the owner working from this machine keeps the answer and a warning says so
  once. A remote caller is refused until the log is writable again; run
  `athenaeum access log verify` to see what is wrong.
- **Sources are ranked as on a shared install.** A remote `remember` that claims
  `user` ranks as `claude`. See "why remote claims of `user` no longer outrank
  other sources" in [Upgrading](upgrading.md).
- **The server needs the policy to start.** `athenaeum serve --profile remote`
  over HTTP refuses to start without one.

To check it, sign in from the remote client and call `recall`; then call it with a
second account the registry does not list, which must answer `not-permitted`.
That is the whole answer a remote caller gets from any tool it may not use: it
names no location and no path, and it does not say whether the registry lists
the caller.

## How today's settings map

| Today | After |
|---|---|
| A role in `serve.audience` or a page's `audience:` | Explicit grants to the people and services that hold that role today, on the locations that hold pages tagged with it. No grant names a directory group, so the check can bound exactly who reads what |
| A page tagged for one or more roles | Moved to the location named for that set of roles, for example `aud-ops` or `aud-finance+ops` |
| A page with `access: open` | Audience-using installs: moved to the `shared` location, which every allow-listed identity reads. Other installs: stays where it is |
| A page marked `internal`, `confidential` or `personal` with no `audience:` | Audience-using installs: moved to the owner-only `owner-only` location. Other installs: stays where it is |
| A page with no tag, or with a tag the reader does not recognise | Moved to the owner-only `unclassified` location (audience-using installs only) |
| An entry in `serve.auth.allowed_identities` | A `person:<id>` or `service:<id>` grant to the registry principal it maps to |
| `serve.auth.allowed_clients` | `hosts:` entries |
| A role in a store's `_store/access.yaml` | Grants on that store's location, with the rights the role held, except `answer`, which the engine does not have and the plan drops with a note |

In an audience-using install a page you did not tag lands in `unclassified` because the safe reading of "no
tag" is "owner only". Once you have looked at what is there, tag the pages and
move them to the location they belong in.

An install counts as *audience-using* when `serve.audience` is set in
`athenaeum.yaml`, any page carries an `audience:` list, or `serve.profile` is
`remote`. An install that is not audience-using moves no pages: the plan only adds
the policy.

## Where the audience pin is read from

Earlier releases took a served process's audience from `--audience`, then
`ATHENAEUM_AUDIENCE`, then `serve.audience` in `athenaeum.yaml`; the server no longer
reads any of them, and `--audience` no longer exists. The migration still reads the
old settings so it can write the equivalent policy. It writes a policy that has to
hold for the server, so it reads the pin from the file, and:

- If `ATHENAEUM_AUDIENCE` is set where you run the migration and names roles other
  than the file's, the migration refuses. Write the audience the server runs with
  to `serve.audience` and run it again.
- If the file sets no pin but pages carry `audience:` tags, or `serve.profile` is
  `remote` (which will not start without a pin), a pin is set somewhere the
  migration cannot see, so it does not know which audience the server uses.
  Identities are then granted only `shared`, the pages every audience reads, and
  no audience location. The plan says so. Write the pin to `serve.audience` and run
  it again to grant the audience locations.
- On a store with its own `_store/access.yaml`, a served identity reads today only
  the pages both the declaration and the audience pin allow. If the declaration
  would grant it a page the pin hides, the check fails and nothing is applied:
  narrow the declaration or move that page first.
- The allow-list can also be set outside the file (the environment or a flag). If
  there is a pin and a declared store but the file has no
  `serve.auth.allowed_identities`, any principal a declaration names may be a
  served one, so the pin bounds every principal on a declared store, as for an
  entry that cannot be mapped (see below). The plan says so.
- If nothing suggests a pin, the plan takes it that the server serves the whole
  corpus. A pin passed only as `--audience`, or set in the server's own
  environment, cannot be seen: write it to `serve.audience` before you migrate.

## Who is a known principal

An entry in `serve.auth.allowed_identities` is either a `sub` value or an email.
The migration maps it to a person or service in your principals registry
(`principals.yaml`):

- A **`sub`** value maps through the identity link `(serve.auth.issuer, sub)`
  that is in force now: a link whose `valid_from` is still ahead, or one a later
  link for the same identity has replaced, names nobody. Without
  `serve.auth.issuer` it cannot be mapped.
- An **email** maps only to a registry person who lists it with
  `email_verified: true`:

  ```yaml
  people:
    - id: ada
      label: Ada Example
      email: ada@example.org
      email_verified: true
      identities:
        - {iss: https://idp.example.org, sub: u-ada}
  ```

  An email listed without `email_verified: true`, listed by no one, or listed by
  more than one person is not mapped.

Every entry that cannot be mapped is reported in the plan and receives no grant,
so after `--apply` that identity reads nothing until you add a grant for it by
hand. Fix the registry and plan again before you apply: once applied, a second
`access migrate` refuses, and the policy is changed by editing it.

Under an audience pin, an entry that cannot be mapped may be any principal a
store's `_store/access.yaml` names. The pin then bounds every principal on a
declared store, so a declared grant on a page the pin hides fails the check.

## Names the migration will not overwrite

The policy names the default wiki's store `main`. If a storage location is already
named `main`, the migration refuses. It also refuses when a location it would
create (`shared`, `unclassified`, `owner-only` or an `aud-*` name) is already taken.
Rename the existing location first.

## The read-set check

For every known principal (the owner, each person or service an allow-list
entry mapped to, a stranger who is in no list, and a member of every group the
policy mentions that holds no grant of its own) the migration works out which pages that principal could read
before, using today's rules, and which pages it could read after, by asking the
new policy about each page's location. It then requires that the pages readable
after are a subset of the pages readable before. A page that becomes readable
fails the check and `--apply` refuses the plan. A page that stops being readable
is allowed: the migration may narrow a read and never widens one.

`--apply` takes the run lock before it reads the configuration and lists the pages,
so a page written earlier is planned too. When the move is done it reads back the
config it wrote, lists every page that is now present with the location it really
sits on, and runs the check again against today's rules; if any page widened it
puts everything back.

## I want to apply it

```bash
athenaeum access migrate --path ~/knowledge --apply
```

`--apply` takes the run lock, snapshots the store when it is under git, writes
the `access:` block (and the storage locations it needs) to `athenaeum.yaml`,
moves the pages, checks the result, and refreshes the search index. The text of
the `athenaeum.yaml` it replaced is kept in the cache directory, in the
`storage_moves` folder, as `access-migrate-<id>.athenaeum.yaml.before`. When the
file already has a `storage:` section the file is rewritten to merge into it, and
comments in it are not kept; otherwise the new blocks are appended.

A migration is not run twice: once the file has a versioned `access:` block,
`access migrate` refuses, and the policy is changed by editing it.

## What you still have to do

- **New pages land owner-only until routed.** In an audience-using install the
  default wiki (`main`) is owner-only: the pages everyone reads moved to `shared`,
  so a page compiled into `main` later is readable by no allow-listed identity until
  you route it to a location. An install with no audience serves the whole corpus
  today, so there identities keep their read on `main`; that is not a widening.
- **A class's read audience is not carried; the vault location's grant is the
  only gate.** A served process pinned to an audience used to apply a second,
  class-level check to values in a vault: a caller read a class's values only if
  the class's `read_policy` was `open` or its `audience` overlapped the pin. The
  new policy grants per storage location and has no class-level rule, so a vault
  location holding classes with different `read_policy.audience` values would
  become readable in full by anyone granted that location. In an audience-using
  install `access migrate` refuses while one vault location holds such classes,
  and names the location and each class with its audience (`open` where the class
  is open). A class with no `read_policy` counts as open, because every caller
  read its values. Route the classes to separate vault locations (`storage.mapping` /
  `storage.routes`) and run the migration again. Before you delete the pin, check
  that each vault location is granted only to the people its classes' audience
  allowed. An install with no pin and no audience-tagged pages is not affected:
  it served every class to every caller before.
- **New people are granted by name.** The policy names each mapped person, not a
  directory group, so someone added to a group later reads nothing new until you
  add a grant for them.
- **The owner-only locations stay owner-only.** `unclassified` and `owner-only`
  exist only in an audience-using install, and are granted to no one but the
  owner. Grant them by hand once the pages are triaged. An install that is not
  audience-using never creates them.
- **Attach hosts by hand.** `allowed_clients` becomes `hosts:`, registered as
  public clients, but is not attached to any store: a store's host condition
  applies to every caller, including the command line, which names no host.
  Attach a `hosts:` list to a store once you know which clients must reach it.
- **Allow-list grants are read-only.** An allow-listed identity could call
  write tools through a served process. The grant the migration makes for an
  allow-list entry gives it the `read` right only; add `propose` or `write`
  where you want it. A person named in a store's `_store/access.yaml` also holds
  the rights that declaration gives them (`read`, `propose`, `compile`), as a
  grant on that store.
- **A read-only client is not carried.** A client in `allowed_clients` marked
  read-only becomes a plain `public` host: the marker is dropped, and the
  read-set check looks only at reading, so it cannot see the difference. When
  such a client is listed and a declaration gives a principal a right other than
  `read`, the plan carries a `WARNING` note naming that principal and the rights.
  Nothing is refused and nothing widens; look at those grants before you apply.
- **Pages on other surfaces stay put.** A page already on a surface of its own
  is not moved. In an audience-using install (a pin in the file, or an unknown
  pin as above) no allow-listed identity is granted that surface's location
  unless its own `_store/access.yaml` says otherwise. In an install that is not
  audience-using, the served process shows every surface whose storage
  adapter is recallable to every allow-listed identity today, so those
  identities are granted read on each such surface. A surface whose adapter has
  `corpus_policy.recallable: false` is dropped from every served recall: it is
  granted to no identity, its pages are not counted as readable today, a `read`
  right a declaration gives on it is dropped, and the plan says so.
- **Delete the audience pin.** The migration leaves `serve.audience` in
  `athenaeum.yaml` (it is how it knew what to migrate), but `athenaeum serve`,
  `athenaeum run`, `athenaeum ingest-answers`, `athenaeum recall`,
  `athenaeum resolve-handles` and `athenaeum enumerate` refuse to run while it is set, as
  they do for the other settings listed under "Settings that are removed" below.
  Delete it once the policy is applied. The allow-lists are left in place.

## Undoing it

Restore the saved `athenaeum.yaml.before` over `athenaeum.yaml`, then move the
pages back out of `locations/<name>/` into `wiki/`. If the store is under git,
reset to the snapshot commit the apply took first. Page bytes are never changed,
so their uids and content are the same after the move.

## Settings that are removed

These settings no longer do anything. A command that used to honour one refuses
to run while it is set, names the setting and points here, because ignoring a
stale copy would silently change who can see or decide what. `athenaeum doctor`
and the deploy check report a removed key in `athenaeum.yaml` as a failure and a
removed environment variable as a warning. `athenaeum access migrate` is the
one command that still reads the audience pin, so that it can turn it into
grants.

| Removed setting | What replaces it |
|---|---|
| `serve.audience` in `athenaeum.yaml`, the `ATHENAEUM_AUDIENCE` environment variable | The `access:` policy. Run `athenaeum access migrate` to turn the pin into grants on locations, then delete the setting |
| `librarian.writer_identity_enforced`, the `ATHENAEUM_WRITER_IDENTITY_ENFORCED` environment variable | Nothing to switch on. A memory's own `asserter` block never ranks one writer above another, and an answer given through `ingest-answers` is recorded as `human`, as it was with the flag off |
| `librarian.authority_grant_implications` | Nothing. The `grants` a memory lists in its own `asserter` block are accepted and ignored: two different asserters are equal authority, and a contradiction between them is queued unless an independent third claim corroborates. Who may act is decided by the `access:` policy |

Removing the grant ranking is more conservative than before: a memory can no
longer win an automatic supersession by listing a grant it gave itself.

To clear a refusal, delete the key from `athenaeum.yaml` and unset the
environment variable where the command runs (a service unit or shell profile),
then run the command again.
