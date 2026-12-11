# R2: External Memory Systems — Comparative Assessment

> Historical note: written in April 2026, before the current design. Not maintained; the systems compared here have almost certainly changed since. See the [index](README.md).

**Researched:** 2026-04-06

## Comparison Table

| Dimension | **mem0** | **Letta (MemGPT)** | **Zep** | **Cognee** |
|---|---|---|---|---|
| Core idea | Universal memory layer; add/search by user/session/agent | Stateful agent with self-editing memory blocks (working + archival) | Context-engineering with temporal knowledge graphs | Knowledge engine: vector + graph DB for agent memory |
| STM vs LTM | Implicit via session scoping; no architectural split | **Explicit:** working memory (in-context) vs archival (vector store) | Temporal facts with valid_at/invalid_at | Multiple layers but no explicit STM |
| Consolidation | Not documented; memories stored as-is | Agent self-edits memory blocks; recursive summarization | Graph edges updated over time; no user-facing loop | Implicit via graph construction |
| Retrieval vs grep | Semantic vector search; better fuzzy, worse exact | Vector + direct memory block read | Graph RAG; strong for entity/relationship queries | Hybrid vector + graph; strongest for relationships |
| Local operation | **Yes** — pip install | **Yes** — CLI, fully local | **No** — cloud-only (community edition deprecated) | **Yes** — local Docker |
| Plaintext layer | **No** — requires vector store | **No** — SQLite/Postgres + vector | **No** — proprietary graph store | **No** — vector DB + graph DB |
| Multi-machine | Shared vector DB or hosted platform | Letta server API | Cloud-managed only | Shared DB backend |
| License | Apache 2.0 | Apache 2.0 | Apache 2.0 (repo); cloud commercial | Apache 2.0 |
| Operational burden | Low | Medium (LLM calls for memory mgmt) | Low if cloud; self-host dead | High (vector + graph DB) |

## Key Findings

### None can layer on plaintext markdown
All four systems require their own opaque storage. None can use a directory of `.md` files as its canonical store. This is a dealbreaker for our requirements (git-friendly, human-readable, portable).

### Letta is architecturally closest to our vision
Its agent-driven memory curation (decide what to keep, what to archive, what to update) maps to Karpathy's wiki model. But it's tightly coupled to the Letta framework — not a composable memory layer.

### Zep is disqualified
Cloud-only, community edition deprecated. Lock-in incompatible with local-first.

### mem0 is the simplest semantic search layer
Could potentially be used as a derived index on top of plaintext files — `add()` when a markdown file changes, `search()` for retrieval. But it doesn't provide consolidation intelligence.

### Cognee is interesting for later
Graph + vector retrieval would be valuable for the relationship-heavy knowledge (clients, projects, people). High operational burden. Worth revisiting for phase 3+ (compiling a shared document drive into knowledge).

## Bottom Line

**None of these systems should be our primary store.** They can't replace plaintext markdown for our requirements. However:

- **mem0 or a similar lightweight embedding layer** could serve as the derived vector index in the hybrid model (phase 2)
- **Cognee's approach** (graph + vector) may be relevant when we get to document-drive knowledge compilation (phase 3+)
- **Letta's self-editing memory concept** is what our consolidation job should emulate — but built on our own plaintext substrate, not the Letta framework

The Karpathy wiki pattern + optional local search indexing remains the best fit:
- Plaintext markdown in a git repo (canonical store)
- BM25 + vector search as derived index (retrieval enhancement)
- LLM-driven consolidation (the wiki maintenance loop)
- Lowest operational burden, highest portability
