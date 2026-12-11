# Entity Page Template v2

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Status:** Revised based on discussion

## Changes from v1
- **UID:** Abstract UUID, not slug-based. Filename is human-readable convenience.
- **Trust:** Removed trust block from frontmatter. Claims cite sources via footnotes. Sources are entities. Trust lives on the source entity, not the claim.
- **Access:** Per-page only. Rule: if access is split, split the page.
- **Simplified frontmatter:** ~10 lines required, not 25.

## Template

```yaml
---
uid: e7a3b1c4                   # abstract, permanent, never changes
type: company                    # person | company | project | concept | tool | reference | source | preference | principle
name: Acme Corp
aliases: [Acme, Acme Corporation]
access: confidential             # open | internal | confidential | personal
tags: [client, fintech, active]
related:
  - uid: f2d4e6a8               # bob-smith
    role: primary-contact
  - uid: a1b2c3d4               # lean-coaching-2016
    role: project
created: 2016-03-15
updated: 2026-04-06
---

# Acme Corp

Fintech startup, Series B.[^1] Engaged for lean startup coaching 2016-2017.[^2]

## Relationship History
- **2016-02**: Initial contact via [[f2d4e6a8|Bob Smith]] at Lean Startup Conference[^2]
- **2016-03 to 2017-06**: Coaching engagement ([[a1b2c3d4|Lean Coaching 2016]])[^2]
- **2018**: Bob referred us to [[c5d6e7f8|Megacorp Inc]][^3]

## Key Outcomes
- Reduced product cycle time from 6 months to 6 weeks[^2][^3]
- Team adopted experiment-driven development[^2]

## Source Files
- Engagement notes: [drive://clients/acme/engagement-notes.docx](link)
- Final report: [drive://clients/acme/final-report.pdf](link)

## Open Questions
- [ ] Is Bob still at Newco? (last checked 2024)

[^1]: [[web-acme-about|example.com/about]] (retrieved 2026-01-15)
[^2]: [[src-owner|The owner]] engagement notes, 2016-03
[^3]: [[src-bob-smith|Bob Smith]] final review call, 2017-06
```

## Frontmatter Fields

### Required (every page)
| Field | Purpose |
|-------|---------|
| `uid` | Abstract permanent identifier. Never changes. |
| `type` | Entity type from controlled set. Determines template. |
| `name` | Human-readable display name. CAN change (rename). |
| `access` | Access classification. One of: open, internal, confidential, personal. |

### Recommended
| Field | Purpose |
|-------|---------|
| `aliases` | Alternate names. LLM checks before creating duplicates. |
| `tags` | Controlled topical vocabulary. Not access-related. |
| `related` | Typed links to other entities by UID + role. |
| `created` | When page was first created. |
| `updated` | When page was last modified. |

### NOT in frontmatter (moved to body)
| Was | Now |
|-----|-----|
| `confidence` | Implicit via source quality (footnotes) |
| `corroborated` | Visible when multiple footnotes cite independent sources |
| `sources` | Footnotes in body, linking to source entities |
| `provenance` | Git history (who changed what, when) |

## Access Classification

| Level | Who can see | Example content |
|-------|------------|----------------|
| `open` | Anyone, publishable to a public store | Blog content, public frameworks, open-source docs |
| `internal` | The owner + all personal agents | Workflow preferences, tool opinions, internal notes |
| `confidential` | The owner + specific business context | Client engagement details, pricing, strategy |
| `personal` | The owner + household tier | Home address, health, family |

**Rule:** If a page needs mixed access levels, split it into two pages and cross-link.
- `acme-corp.md` (access: open) — public info, website, what they do
- `acme-corp-engagement.md` (access: confidential) — our pricing, internal notes, strategy

## Entity Types (Controlled Set)

| Type | Description | Example |
|------|------------|---------|
| `person` | A human being | Bob Smith, a household member |
| `company` | An organization | Acme Corp, Newco Inc |
| `project` | A bounded engagement or initiative | Lean coaching 2016 |
| `concept` | A framework, method, or idea | Lean startup, Zettelkasten |
| `tool` | Software, service, or physical tool | Claude Code, Obsidian |
| `reference` | An article, book, paper, or resource | Karpathy's LLM wiki gist |
| `source` | An information source (may overlap with person) | Web article, API doc |
| `preference` | A personal preference or config | Calendar rules, communication style |
| `principle` | An axiom or guiding rule (can be revised) | "Prioritize honesty" |

## Source Entity Example

```yaml
---
uid: src-bob-smith
type: person
name: Bob Smith
access: confidential
tags: [client, contact]
---

# Bob Smith

VP Product, formerly at [[e7a3b1c4|Acme Corp]], now at [[c9d8e7f6|Newco Inc]].

## As Information Source
- Provided engagement feedback 2016-2017
- Generally reliable on product/process topics
- Tends to overstate timeline estimates
- Last verified contact info: 2024

## Contact
- email: bob@example.com (unverified since 2024)
```

When Bob is cited as `[^3]: [[src-bob-smith|Bob Smith]]`, the reader (human or LLM) can follow the link and see "tends to overstate timeline estimates" — implicit trust calibration without numeric scores.

## Trust Graph (Emergent, Not Engineered)

The footnote model builds a trust graph naturally:
- Every claim links to its source(s)
- Every source is an entity with its own page
- Source pages accumulate reputation notes over time
- An LLM can traverse: claim → source → source reputation → confidence judgment
- If a source is invalidated, `grep` finds every page citing it

No special trust infrastructure needed. The graph emerges from the wiki's own link structure. A future phase could compute trust scores programmatically by analyzing the citation graph, but it's not required — the structure supports it when we're ready.
