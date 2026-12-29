**Reference:** [sensitivity](../modules/sensitivity.md)

# Privacy rules

A privacy rule says what one kind of private information is and the one place it
goes. This release reads and checks the rules, and reports which detectors match a
text. It does not yet act on a match: no value is moved or removed because a
detector found it. `to.in` is not about matches: it already applies to the named
frontmatter field of new notes.

## Write a rule

Put rules in `athenaeum.yaml`:

```yaml
privacy:
  rules:
    - name: health
      description: |
        A person's health condition, treatment or medication. A company that
        sells health products is not this kind.
      to: {field: health_notes, in: private-vault}

    - name: client-secrets
      description: Terms a client asked us to keep confidential.
      to: {page_type: client-confidential}

storage:
  adapters:
    private-vault:
      backing_store: markdown
      surface_root: private-vault
      sensitive: true
      corpus_policy: {embedded: false, recallable: false, merge_eligible: false}
  routes:
    - {page_type: client-confidential, to: private-vault}
```

Or write one rule per file, as `privacy-rules/<any-name>.yaml` (or `.yml`) under the
knowledge directory. The file holds the rule itself (`name`, `description`, `to`,
...). A file that cannot be read, or does not hold a rule, stops athenaeum from
loading. So does any other file in that folder or in a folder inside it, such as a
`.bak`, `.orig` or `.txt` copy. Only these are ignored:

- hidden files and folders (the name starts with `.`)
- names ending in `~`, and names wrapped in `#`
- names made of digits only, such as the `4913` Vim writes
- the Finder's `Icon` file
- files named `README*`, unless they end in `.yaml` or `.yml`

| Key | Meaning |
|---|---|
| `name` | Lower-case letters, digits and hyphens, at most 64, starting with a letter. Keep it: a later release records it next to the values it files. |
| `description` | Required. What is, and is not, this kind of information. |
| `detectors` | Optional names of recognisers: `email`, `phone`, `street-address`, or one your code registers. A detector only flags. |
| `to` | Exactly one of `field` or `page_type`. A field that belongs on the page, such as `uid`, `type` or `name`, is refused. |
| `to.in` | For a field: the location that keeps it. It must be `sensitive: true` and outside the corpus. |

## Where a field goes

- `to: {field: F, in: L}` keeps the frontmatter field `F` of every page type in `L`.
  All rules and `storage.routes` entries that keep fields for every page type must
  name the same location. A new note that has `F` is taken in with the value
  withheld. Adding the rule and opening the store does not rewrite existing
  pages, and writing a page directly keeps the field on it.
- `to: {field: F}` needs another setting that keeps `F` off the page on every page
  type, such as a `storage.routes` rule with `page_type: "*"`.
- `to: {field: contact_details, in: L}` stands for the fields `emails`, `phones`,
  `former_emails` and `alt_emails`.
- `to: {page_type: T}` needs `T` to be routed to a private location.

A rule whose matches could stay public is refused, with the fix in the message.

Whole-page rules (`select`, `to: {store: ...}`) and `privacy.labels` are not
supported yet and are refused.

## The shipped rule

athenaeum ships one rule, `contact-details`, whose detectors are `email`, `phone`
and `street-address`. It changes nothing about where contact details are placed
today: that is still `storage.mapping.pii`, `access.contact_details` and your
`storage.routes`.

`access.contact_details: readable` does not turn this rule off. It only stops
values being routed by pattern. To turn the rule off, write a rule with the same
name:

```yaml
privacy:
  rules:
    - name: contact-details
      description: Contact details are not treated as private here.
      detectors: []
      to: {field: contact_details}
```

## Routing by sensitivity class is deprecated

A `storage.routes` entry with `sensitivity_class` (with
`sensitivity.routing.enabled`) still routes as before. athenaeum now logs a warning
that names the class and prints a rule to use instead, and `athenaeum doctor` shows
the same. From 0.42.0, routing values on a pattern match is refused.

**Do not remove a class route yet.** A detector match moves nothing yet, so a rule
in place of the route would leave a value found in text on the page. Keep the route
until a release says rules act on matches. `in:` already applies to the named
frontmatter field of new notes.

When you switch, set the class's action to `"off"`, with the quotes. Without them
YAML reads `off` as false, which is refused:

```yaml
sensitivity:
  routing:
    classes:
      pii: {action: "off"}
```

For contact details (`pii`), merge the printed rule and its `storage.mapping.pii`
entry into your existing `privacy` and `storage` sections, then remove the route:
values already stored are found through the mapping. For any other class, write a
description in the printed rule and keep the route: switched off, it only says
where values already stored are.

A class that only `storage.mapping` places has no route: keep its mapping entry
instead.
