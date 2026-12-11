# Memory strategy: research and design history

These documents are **historical**. They record the research and early design thinking, from April 2026, that led to athenaeum's memory design: why a plaintext wiki rather than a vector store, why one page per entity, why footnoted sources rather than confidence scores, why intake is append-only. They were written **before the current design**, they are **not maintained**, and where they disagree with the current design docs or the code, the current docs and the code win. Product behaviour and third-party systems they describe (Claude Code's memory, mem0, Letta, Zep, Cognee and others) are as of April 2026 and have likely changed.

They came from the maintainer's private workspace notes and were scrubbed before import: personal and client names, personal data, private hostnames, local paths, credentials and private repository and tracker references were removed or generalised. Where a passage depended on one operator's data (counts of memory files, directory layouts, a particular assistant agent), it was rewritten in generic terms. Names such as "Bob Smith" and "Acme Corp" are invented examples. One research note on a third-party tool's internals is omitted.

The documents read in order, but each stands alone:

| Document | What it is |
|---|---|
| [00-context.md](00-context.md) | The problem statement: memory scopes fragmented by working directory, the consumer and trust model, design constraints, phasing |
| [01-research-r1-anthropic.md](01-research-r1-anthropic.md) | What Claude Code and the Agent SDK documented about memory at the time |
| [02-research-issues.md](02-research-issues.md) | The neighbouring workstreams and their dependency graph (tracker references removed) |
| [03-research-karpathy-wiki.md](03-research-karpathy-wiki.md) | Key ideas from Karpathy's LLM-wiki gist and how they map to this design |
| [04-research-r2-external-systems.md](04-research-r2-external-systems.md) | mem0, Letta, Zep and Cognee compared against the plaintext-store requirement |
| [05-research-sidecar-patterns.md](05-research-sidecar-patterns.md) | Self-editing memory agents versus sidecar auto-injection |
| [06-research-knowledge-organization.md](06-research-knowledge-organization.md) | Zettelkasten, PARA, Johnny Decimal, taxonomies and entity wikis compared |
| [07-research-trust-provenance.md](07-research-trust-provenance.md) | Source types, confidence levels and provenance rules |
| [08-entity-page-template.md](08-entity-page-template.md) | First draft of the entity page template, with its open questions |
| [09-entity-template-v2.md](09-entity-template-v2.md) | The revised template: opaque uid, footnoted sources, per-page access |
| [10-design-doc-draft.md](10-design-doc-draft.md) | The full design draft: alternatives, architecture, migration, risks, phases |
| [11-decision-log.md](11-decision-log.md) | Twelve decisions, each with the strongest case for the alternatives |

For the current design, start from the [documentation index](../../index.md) and its design records.
