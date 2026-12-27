# Field stewards: an example trust policy

In many organisations one system and one person are responsible for a given
field. Finance is responsible for payment details, HR for job titles. This
example turns that practice into a [trust policy](../../docs/extending/trust-policy.md)
for athenaeum: a short table that names, for each field, the source that is its
**steward**, the person to ask, and, where a field has been handed over, the date
the new steward took over.

When a [field correction](../../docs/modules/corrections.md) meets an existing
value from another source:

- if one of the two sources is the field's steward, the steward's value wins;
- if neither is, a person is asked;
- if the field is not in the table, athenaeum's own rules decide.

It states a preference between two sources that conflict. **It is not a
permission.** athenaeum does not ask a policy when a field has no value yet, so a
first value from any allowed writer still applies.

This is an example. Install it from its folder, or copy it as the start of a
policy of your own. It is not published to a package index.

## The table

The table is the `stewards` list in the policy's `options`:

```yaml
stewards:
  - field: payment_details
    entity_type: company        # optional
    source: "api:finance-db"
    person: "person:dana"       # optional
  - field: payment_details      # the same field, handed over
    entity_type: company
    source: "api:billing"
    person: "person:lee"
    since: 2027-01-01           # optional
  - field: job_title
    entity_type: person
    source: "api:hr-system"
    person: "person:sam"
```

| Key | Meaning |
|---|---|
| `field` | The field, as it is named on the page. Required. |
| `source` | The steward, written `<type>:<ref>`. Required. The match is exact: no prefixes and no patterns. |
| `entity_type` | The page's `type:`. Without it the row is for any page type. A row for the page's own type is used before one for any type. |
| `person` | The person to ask about the field. |
| `since` | The day this steward took over. Without it, the row applies from the start. |

To hand a field over, keep the old row and add a second one with `since`. The
steward is the row with the latest `since` that is not in the future. The date is
read once, when a run loads the policy, so the answers do not change during a run.

A table the example cannot use is refused when it is loaded: a row without a
`field` or a `source`, a source that is not `<type>:<ref>`, a `since` that is not a
date, a key it does not know, or two rows for the same field, page type and start.

## Install it

Install the folder into the environment that runs athenaeum:

```bash
pip install ./examples/field-stewards
```

The folder is in athenaeum's repository, and in the installed package under
`athenaeum/examples/field-stewards`. The example has no dependencies.

## Try it in shadow

Select it in `athenaeum.yaml`, starting with `mode: shadow`. athenaeum then asks
the example and ignores its answers:

```yaml
trust_policy:
  provider: field-stewards
  mode: shadow
  options:
    log: /var/log/athenaeum/field-stewards.jsonl   # optional
    stewards:
      - field: job_title
        entity_type: person
        source: "api:hr-system"
        person: "person:sam"
```

Then check that it loads:

```bash
athenaeum doctor
```

The `trust_policy` row names `field-stewards`, its mode and its methods. If the
row fails, it says what to change.

## Read the difference log

With `options.log` set, the example adds one line to that file each time its
answer would have changed athenaeum's decision. Choose a path **outside the
knowledge directory**, so that the log is never taken for the store's content, in
a folder that exists. Without the option, nothing is written.

A line is a JSON object with the parts of the question and the example's
`relation`. It names the field, the page and the two sources, and never holds a
field value. Dry runs, such as `athenaeum corrections-trust-dryrun`, add nothing.
If the file cannot be written, the example logs one warning and its answers stay
the same. The example never trims the file.

After a few runs, print the summary:

```bash
python -m field_stewards /var/log/athenaeum/field-stewards.jsonl
```

```text
Records where field stewards would have changed the decision: 3

job_title: 3
  athenaeum: apply, field stewards: incomparable: 1
  athenaeum: defer, field stewards: outranks: 2

Rows with no reference, counted one each: 0
```

Read it as "what would have been different": here, two values from HR that
athenaeum turned down would have been applied, and one value it applied would have
gone to a person. athenaeum can decide a record more than once, so a record is
counted once, by its last line.

## Switch to active

When the summary shows the changes you want and no others, set `mode: active`. The
example's answers then decide, and a person who is asked sees its reason in
`_pending_questions.md`. The log goes on recording where it changed a decision.

## Which methods athenaeum asks

The example implements all three methods of the interface. This version of
athenaeum asks only the first:

| Method | What the example answers | Asked by this version |
|---|---|---|
| `compare` | Which of two sources is the field's steward. | yes |
| `recall_notes` | Beside a recalled page, up to four notes such as `Steward: job_title: api:hr-system`, for the rows that name the page's type. | not yet |
| `suggest_answerers` | For a pending question, the people in the table who may already answer it. | not yet |
