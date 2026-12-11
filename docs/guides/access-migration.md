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
move and where, the `access:` block it would write, the directory memberships
you will need to provision, the entries it could not map, and the read-set
check. An install with no audience, no allow-list, no client list and no store
declaration has nothing to migrate and says so.

## How today's settings map

| Today | After |
|---|---|
| A role in `serve.audience` or a page's `audience:` | A `group:<role>` grant on the locations that hold pages tagged with it |
| A page tagged for one or more roles | Moved to the location named for that set of roles, for example `aud-ops` or `aud-finance+ops` |
| A page with `access: open` | Stays where it is; every allow-listed identity reads it |
| A page marked `internal`, `confidential` or `personal` with no `audience:` | Moved to the owner-only `owner-only` location |
| A page with no tag, or with a tag the reader does not recognise | Moved to the owner-only `unclassified` location (audience-using installs only) |
| An entry in `serve.auth.allowed_identities` | A `person:<id>` or `service:<id>` grant to the registry principal it maps to |
| `serve.auth.allowed_clients` | `hosts:` entries |
| A role in a store's `_store/access.yaml` | Grants on that store's location, with the rights the role held |

A page you did not tag lands in `unclassified` because the safe reading of "no
tag" is "owner only". Once you have looked at what is there, tag the pages and
move them to the location they belong in.

An install counts as *audience-using* when `serve.audience` is set in
`athenaeum.yaml` or any page carries an `audience:` list. An install that is not
audience-using moves no pages: the plan only adds the policy.

## Who is a known principal

An entry in `serve.auth.allowed_identities` is either a `sub` value or an email.
The migration maps it to a person or service in your principals registry
(`principals.yaml`):

- A **`sub`** value maps through the identity link `(serve.auth.issuer, sub)`.
  Without `serve.auth.issuer` it cannot be mapped.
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

Every entry that cannot be mapped is reported in the plan and receives no grant.
Nobody loses a right they should keep by being reported: fix the registry and run
the plan again.

## The read-set check

For every known principal (the owner, and each person or service an allow-list
entry mapped to) the migration works out which pages that principal could read
before, using today's rules, and which pages it could read after, by asking the
new policy about each page's location. It then requires that the pages readable
after are a subset of the pages readable before. A page that becomes readable
fails the check and `--apply` refuses the plan. A page that stops being readable
is allowed: the migration may narrow a read and never widens one.

`--apply` runs the check again on the layout the move really produced, and puts
everything back if it fails.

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

- **Provision the directory.** The policy grants the roles as groups, but the
  groups hold no one until your directory says so. The plan prints, per person,
  the groups they have to be in to read what they read before. Until then they
  read the open pages and nothing more.
- **Attach hosts by hand.** `allowed_clients` becomes `hosts:`, registered as
  public clients, but is not attached to any store: a store's host condition
  applies to every caller, including the command line, which names no host.
  Attach a `hosts:` list to a store once you know which clients must reach it.
- **Grants are read-only for identities.** An allow-listed identity could call
  write tools through a served process. The migrated grant gives it the read
  right only; add `propose` or `write` where you want it.
- **Pages on other surfaces stay put.** A page already on a surface of its own
  is not moved, and that surface's location becomes owner-only unless its own
  `_store/access.yaml` says otherwise.
- **Old settings stay.** The audience pin and the allow-lists are left in
  `athenaeum.yaml`; the migration does not remove them.

## Undoing it

Restore the saved `athenaeum.yaml.before` over `athenaeum.yaml`, then move the
pages back out of `locations/<name>/` into `wiki/`. If the store is under git,
reset to the snapshot commit the apply took first. Page bytes are never changed,
so their uids and content are the same after the move.
