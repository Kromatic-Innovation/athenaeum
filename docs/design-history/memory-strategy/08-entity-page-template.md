# Entity Page Template — Draft for Discussion

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Status:** Proposal — not final

## Full Template

```yaml
---
# Identity
id: acme-corp                    # permanent, never changes
type: company                    # person | company | project | concept | tool | reference | preference
name: Acme Corp
aliases: [Acme, Acme Corporation]  # prevents duplicate creation

# Classification
access: confidential             # open | internal | confidential | personal
tags: [client, fintech, active]  # controlled vocabulary, small set

# Trust & Provenance
confidence: medium
corroborated: true
last_verified: 2026-04-01
sources:
  - type: personal
    ref: "engagement contract 2016"
    date: 2016-03-15
  - type: client
    ref: "Bob Smith, initial call"
    date: 2016-02-20
provenance:
  - agent: owner
    action: created from engagement notes
    date: 2016-03-15
  - agent: claude
    action: compiled from drive summary + session notes
    date: 2026-04-06

# Relationships (typed links)
related:
  - id: bob-smith
    role: primary-contact
  - id: lean-coaching-engagement-2016
    role: project
  - id: fintech-industry
    role: domain

# Metadata
created: 2016-03-15
updated: 2026-04-06
---

# Acme Corp

Fintech startup, Series B. Engaged for lean startup coaching 2016-2017.

## Relationship History
- **2016-02**: Initial contact via [[bob-smith]] at Lean Startup Conference
- **2016-03 to 2017-06**: Coaching engagement ([[lean-coaching-engagement-2016]])
- **2018**: [[bob-smith]] referred us to [[megacorp-inc]]
- **2024**: Bob moved to [[newco-inc]], potential re-engagement

## Key Outcomes
- Reduced product cycle time from 6 months to 6 weeks
- Team adopted experiment-driven development

## Source Files
- Engagement notes: [drive://clients/acme/engagement-notes.docx](link)
- Final report: [drive://clients/acme/final-report.pdf](link)

## Open Questions
- [ ] Is Bob still at Newco? (last verified 2024)
```

## Field-by-Field Rationale

### Identity block
- `id`: Permanent slug. Used in links, filenames, references. Never changes even if name does.
- `type`: Small controlled set. Determines which template fields apply. One per entity.
- `aliases`: Prevents duplicates. LLM checks aliases before creating a new page.

### Classification block
- `access`: 4-level scheme (the consumer model is in [00-context.md](00-context.md)). Determines who/what can surface this in output.
  - `open` — anyone, publishable
  - `internal` — the owner + all personal agents (reasoning context)
  - `confidential` — the owner + specific business contexts (client details, pricing, strategy)
  - `personal` — the owner + household tier (home address, health, family)
- `tags`: Controlled vocabulary, enforced by LLM during compilation. NOT access-related — purely topical/functional. Examples: `client`, `prospect`, `tool`, `framework`, `active`, `archived`.

### Trust block
- `confidence`: high/medium/low/unverified. See [07-research-trust-provenance.md](07-research-trust-provenance.md) for semantics.
- `corroborated`: Did two independent sources confirm this?
- `sources`: Where claims come from. List, not single value. Each has type + ref + date.
- `provenance`: Chain of who touched this page and how. Append-only.

### Relationships block
- Typed links. Not just "related to" but "primary-contact of" / "project within" / "domain of."
- Enables graph traversal: "find all contacts of all active clients."

## Questions for Discussion

### 1. Is this too heavy?
The full template has ~25 lines of frontmatter. For a contact it's fine. For a quick reference note ("useful article about X"), it's a lot. Options:
- **Required minimum** (id, type, name, access, confidence) + everything else optional
- **Type-specific templates** that only include relevant fields (a `reference` type doesn't need `related` roles)

### 2. Should `access` be per-page or per-claim?
Current proposal: per-page. Simpler. But a company page might have public info (name, website) and confidential info (our pricing for them). Options:
- Per-page (simpler, some info gets over-classified)
- Per-section markers within the page (`<!-- access: confidential -->` blocks)
- Split into separate pages (public profile + confidential notes)

### 3. Controlled tag vocabulary — who manages it?
Proposal: a `_schema/tags.md` file listing all valid tags with definitions. LLM checks against this during compilation. New tags proposed by LLM require human approval (or at least flagging).

### 4. How many entity types?
Current proposal: person, company, project, concept, tool, reference, preference (7 types).
Could be fewer (everything is just an "entity") or more (add: event, place, principle, skill...).
More types = richer templates but more schema to maintain.

### 5. Relationship roles — controlled or free-form?
Free-form is flexible but drifts. Controlled is rigid but consistent.
Proposal: small controlled set (contact, project, domain, parent, child, reference) + free-form `note` field for context.
