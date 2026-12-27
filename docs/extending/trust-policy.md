# Trust policy

A **trust policy** is a small object that answers questions about sources. When
two sources disagree about a field, which one should win, or should a person
decide? athenaeum's own rules (the source ladder, and any configured
`librarian.source_trust_edges`) are the **built-in policy**. You can install
another policy as a Python package and select it by name.

> **This version asks one question, `compare`,** when a
> [field correction](../modules/corrections.md) meets an existing value. See
> [When `compare` is asked](#when-compare-is-asked). `recall_notes` and
> `suggest_answerers` are not asked yet.

The examples on this page come from one policy, **field stewards**: a table that
says which source, and which person, is responsible for a field. Finance is
responsible for payment details, HR for job titles. It is a complete, installable
package in [`examples/field-stewards`](../../examples/field-stewards/README.md):
copy it as the start of your own.

## The three questions

A policy has an `interface_version` and up to three methods. **Each method is
optional.** Implement the ones you have an opinion on. A missing method, a `None`
answer, an empty mapping and an empty sequence all mean "no opinion", and
athenaeum's own rule stands.

| Method | Question | Answer |
|---|---|---|
| `compare(q)` | `SourceQuestion`: how do these two sources compare? | `SourceAnswer` or `None` |
| `recall_notes(q)` | `RecallQuestion`: what should be shown beside these recalled pages? | a mapping from page uid to a sequence of `Note` |
| `suggest_answerers(q)` | `AnswererQuestion`: who could answer this pending question? | a sequence of names |

The shapes are frozen dataclasses in `athenaeum.trust_policy`. **Answers are read
by attribute name**, so a policy imports nothing from athenaeum: any object with
the right attributes will do.

```python
from types import SimpleNamespace


class FieldStewards:
    interface_version = 1

    def __init__(self, stewards):
        self._stewards = {row["field"]: row["source"] for row in stewards}

    def compare(self, q):
        steward = self._stewards.get(q.field)
        if steward is None or q.incoming == q.existing:
            return None  # no opinion
        reason = f"field steward: {steward} is the steward of {q.field}"
        if q.incoming == steward:
            return SimpleNamespace(relation="outranks", reason=reason[:200])
        if q.existing == steward:
            return SimpleNamespace(relation="outranked", reason=reason[:200])
        reason = f"field steward: neither source is the steward of {q.field}"
        return SimpleNamespace(relation="incomparable", reason=reason[:200])


def factory(options):
    return FieldStewards(options.get("stewards", []))
```

This sketch matches a source only when it is written as text. The
[full example](../../examples/field-stewards/README.md) also handles the mapping form
described next, page types and handovers.

### `SourceQuestion`

| Field | Meaning |
|---|---|
| `incoming` | The source of the new value. |
| `existing` | The source of the value on the page, or `None` if it has none. |
| `entity_type` | The page's `type:`, or `None`. |
| `field` | The field being corrected, such as `job_title`. |
| `evidence_kind` | The kind of evidence behind the new value. `"unknown"` for now. |
| `operation` | `"set"` (change a value) or `"remove"` (take a value out of a list). |
| `page_uid` | The page, or `None`. |
| `reference` | athenaeum's own name for this record, `<batch_id>#<ordinal>`, or `None` when its position is not known. |
| `engine_outcome` | athenaeum's own decision: `"apply"`, `"defer"` or `"escalate"`. |
| `dry_run` | `True` when nothing will be written. |

- **Sources** (`incoming`, `existing` and `RecallHit.source`) come in either of two
  forms: the text `"<type>:<ref>"`, or a mapping with the keys `type` and `ref`.
  Handle both. You get copies, so changing one changes nothing in athenaeum.
- **There is no field value and no correction id in the question.** A value may be
  one the deployment keeps out of tracked files, and the id would let a reader
  confirm a guess at it.

#### `engine_outcome`, `reference` and `dry_run`

Field stewards can keep a small log of the records where its answer would have
changed athenaeum's decision. An author reads that log before relying on the
policy ([how to read it](../../examples/field-stewards/README.md#read-the-difference-log)).
The log needs all three fields:

- **`engine_outcome`** says what athenaeum decided on its own. athenaeum reaches
  its decision before it asks. If athenaeum chose `defer` and the steward's source
  is the incoming one, the answer `outranks` would have changed the decision, and
  the log gets a row. If athenaeum chose `apply`, nothing would have changed, and it
  gets none.
- **`reference`** tells repeats apart. **Questions are not one per record.** A
  record is decided again when its page changed underneath, and each time can add a
  row. The log's summary counts a `reference` once, by its last row. Rows whose
  `reference` is `None` cannot be matched to each other, so it counts them one each
  and says how many there were.
- **`dry_run`** marks a question asked when nothing will be written.
  `athenaeum corrections-trust-dryrun` reads every batch twice and writes nothing,
  so the log leaves dry runs out.

### `SourceAnswer`

- `relation` is read from the **incoming** source's side, and is one of:
  - `outranks`: the incoming source outranks the existing one;
  - `outranked`: the existing source outranks the incoming one;
  - `equal`: neither outranks the other;
  - `incomparable`: the policy cannot say, and a person should.
- `reason` is one line of at most 200 characters. athenaeum cuts anything longer.
  It is shown to the person who answers an escalation, and it is stored in
  `_pending_questions.md`. **It must not contain a field value.** Field stewards
  names only the field and the source.

### `RecallQuestion` and `Note`

- `hits` is a tuple of `RecallHit`: `page_uid`, `entity_type`, `source` and
  `updated`. All but `page_uid` may be `None`.
- `deadline` is a `time.monotonic()` value. Recall must stay fast, so an answer
  that arrives later is not used.
- The answer maps page uids **from the question** to notes. A `Note` has a `label`
  of at most 30 characters and a `value` of at most 80, each one line. A page gets
  at most 4 notes. Field stewards adds the label `Steward` with the value
  `job_title: api:hr-system`.

### `AnswererQuestion`

- `item_id`, `item_type`, `store_id` and `page_uids` name the pending item.
- `candidates` are the principals already allowed to answer it.
- The answer is some of `candidates`, each once, in your order of preference. It
  never changes who may answer or who sees the item. Field stewards suggests the
  person responsible for the field.

## Install and select a policy

Declare a factory in the entry-point group `athenaeum.trust_policies`
(`ENTRY_POINT_GROUP`), in your package's `pyproject.toml`:

```toml
[project.entry-points."athenaeum.trust_policies"]
field-stewards = "field_stewards:factory"
```

Install the package into the environment that runs athenaeum, then select it in
`athenaeum.yaml`:

```yaml
trust_policy:
  provider: field-stewards   # builtin (the default), or an installed name
  mode: shadow               # the default for a named policy
  options:                   # handed to the factory
    stewards:
      - field: job_title
        source: "api:hr-system"
```

- With no section, no `provider`, or `provider: builtin`, athenaeum uses its own
  rules. Nothing is loaded, and `mode` and `options` are not read.
- The factory is called once with a copy of the `options` mapping, and returns the
  policy.
- The configuration can only **name** something already installed. A store's
  `athenaeum.yaml` can be cloned with the store, so it never holds a module path, a
  file path or a command.
- The name `builtin` is reserved. An entry point with that name is never loaded.
- No environment variable overrides these keys.
- One policy is selected at a time. A policy that is not ready to answer one of the
  questions returns no opinion for it.

### Shadow and active

- **`shadow`**: athenaeum asks and ignores the answer. athenaeum's own rules
  decide.
- **`active`**: the policy's answers decide.

The model-based resolver, which proposes a winner when two pages contradict each
other, still reads `librarian.source_trust_edges` from the configuration whichever
policy is selected.

## When `compare` is asked

The corrections applier compares two sources in two places, and asks there:

1. a correction that changes an existing value (`set`);
2. a correction that removes a value from a list (`remove`).

athenaeum reaches its own decision first (configured edges, then the source
ladder), puts it in `engine_outcome`, and then asks. The policy is **not** asked
when:

- the provider is `builtin`, or there is no `trust_policy` section;
- the correction changes nothing: the value is identical, already present or
  already absent;
- the field has no existing value, or a value is being added to a list;
- the field is a one-way (`monotone`) flag;
- the value replaced is a placeholder `name`, one that is still the page's own handle;
- a person has already ruled on the correction, as when an escalated one is
  approved;
- a rule compiled the correction and the existing value came from a person
  (`user:` or `witnessed:`);
- the record was refused before any comparison, for example by the field or
  writer allowlist.

## What each answer does

In `active` mode:

| Answer | `set` | `remove` |
|---|---|---|
| `outranks` | applied | applied |
| `outranked` | deferred | deferred |
| `incomparable` | a person is asked | a person is asked |
| `equal` | athenaeum's date tie-break | applied |
| `None`, or no `compare` method | athenaeum's own decision | athenaeum's own decision |

The result's reason is then `trust policy: <your reason>`. A person who is asked
finds it on the `Reason:` line in `_pending_questions.md`. The per-run escalation
cap (`librarian.corrections.max_escalations_per_run`) applies as usual.

## When a call fails

A call fails when it raises, returns an invalid answer (a `relation` that is not
one of the four, or a `reason` that is not text), or takes longer than 2 seconds.

- In `active` mode, if athenaeum would have applied the correction, a person is
  asked instead, with the reason `trust policy failed: <error type>`. A failed
  policy gave no comparison, and sources that cannot be compared are never
  silently decided. Otherwise athenaeum's own decision stands.
- In `shadow` mode the failure is logged and counted, and nothing else changes.

`compare` should be local work, with no network or model call. Each call runs on
its own thread. athenaeum cannot stop a late one, so it drops the answer. While
that call still runs, no new one starts, and each comparison counts as failed.
After three late calls in one run, the policy is not asked again in that run.

The run's correction summary counts the calls made (`asked`), the comparisons
that got no usable answer (`failed`) and the calls that were late (`late`).

## When a policy cannot be loaded

The policy is loaded once per run, before the corrections phase writes anything.
If it cannot be loaded and `mode` is `shadow` or absent, the run logs one warning
and uses athenaeum's own rules. Any other refusal stops the phase before any
write: a refusal under `mode: active`, a `mode` athenaeum does not know, or a
`trust_policy` value that is not a mapping.

`athenaeum doctor` has a `trust_policy` row. For a policy that loads, it gives the
name, the mode, the interface version, the methods the policy implements and the
questions this version asks. To do that it imports the package and calls the
factory, but asks nothing. The row fails, and says what to change, when:

- `trust_policy` is not a mapping, or `provider` is not a non-empty string;
- `mode` is neither `shadow` nor `active`, or `options` is not a mapping;
- no installed package declares the name. The message lists the names that are
  installed;
- the package cannot be imported, its factory raises, or reading the policy's
  attributes raises. The message gives the type of the exception;
- the policy has no integer `interface_version`, or one this athenaeum does not
  support;
- the policy implements none of the three methods. The usual cause is a misspelt
  method name.

In code, `load_trust_policy(config)` returns `None` for `builtin`, returns a
`LoadedTrustPolicy` for a policy that loads, and raises `TrustPolicyLoadError` (a
`ValueError`) otherwise. The error's `mode` is the configured mode.

## Versions

A policy states the `interface_version` it was written for. This page describes
version 1 (`INTERFACE_VERSION`). A policy whose version is not in
`SUPPORTED_INTERFACE_VERSIONS` is not loaded.

- A new optional method, or a new question field with a default, keeps the number.
- Any other change raises it: a changed meaning, a removed field, or a new required
  answer. The change is announced in the CHANGELOG.
- athenaeum ignores methods it does not know.

## Check your policy

`TrustPolicyConformanceTests` is this contract as tests. It imports no pytest (the
checks are plain `assert` statements), so any runner collects it. Subclass it and
supply `make_policy`. A policy usually has opinions only on its own fields, so also
override `source_questions` to ask about those:

```python
import dataclasses

from athenaeum.trust_policy_conformance import TrustPolicyConformanceTests
from field_stewards import factory


class TestFieldStewards(TrustPolicyConformanceTests):
    def make_policy(self):
        return factory({"stewards": [{"field": "job_title", "source": "api:hr-system"}]})

    def source_questions(self):
        questions = super().source_questions()
        steward = [dataclasses.replace(q, incoming="api:hr-system") for q in questions]
        return [*questions, *steward]
```

It checks that:

1. `interface_version` is a supported integer;
2. at least one method is present;
3. `compare` returns `None`, or one of the four relations with a one-line reason of
   at most 200 characters;
4. `compare` gives the same answer to the same question twice;
5. `compare` leaves the question's `incoming` and `existing` as they were;
6. `recall_notes` keeps the note limits and uses only page uids from the question;
7. `suggest_answerers` names only candidates, each once.
