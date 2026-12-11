# R4: Knowledge Organization Structures — Comparative Research

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Researched:** 2026-04-06

## Approaches Evaluated

### 1. Zettelkasten (Atomic Notes + Links)
- **Origin:** Niklas Luhmann, ~90,000 index cards, 70+ books
- **Core idea:** One idea per note, permanent IDs, links over folders, structure emerges from graph
- **Strengths:** Cross-cutting knowledge is natural; atomic notes are ideal embedding chunks
- **Weaknesses:** LLM must traverse links hop-by-hop (expensive); orphan notes accumulate; unnavigable past ~2,000 notes without search tooling; high maintenance (gardening)

### 2. PARA (Projects / Areas / Resources / Archives)
- **Origin:** Tiago Forte, "Building a Second Brain"
- **Core idea:** Four lifecycle folders. Action-oriented, not knowledge-topology-oriented.
- **Strengths:** Simple mental model, low learning curve
- **Weaknesses:** Poor for cross-cutting knowledge (contact spanning 3 projects must be duplicated or arbitrarily placed); Resources folder becomes a dump; breaks down past ~500 items; inconsistent note sizes hurt vector search

### 3. Johnny Decimal (Hierarchical Numbering)
- **Core idea:** 10 areas × 10 categories = 100 buckets max. Strict constraint.
- **Strengths:** Machine-readable IDs, prevents over-proliferation, low maintenance
- **Weaknesses:** Hard ceiling by design; strictly hierarchical (entity must live in one place); not designed for growing knowledge bases

### 4. Ontology / Taxonomy (Library Science)
- **Core idea:** Faceted classification with controlled vocabularies. Each item gets multiple independent tags.
- **Strengths:** Excellent cross-cutting; controlled vocab prevents synonym sprawl; facet metadata enables precise vector search pre-filtering; proven to millions of items
- **Weaknesses:** High upfront design cost; taxonomy governance needed as it grows

### 5. Entity-Centric Wiki (One Page Per Entity)
- **Core idea:** Every distinct thing (person, company, concept, tool, project) gets one canonical page with typed relationships.
- **Strengths:** Cross-cutting is natural (entity IS the node); "one page per entity" is clear and enforceable; LLM-friendly (typed links, structured frontmatter); scales to ~5,000 entities
- **Weaknesses:** Needs indexing beyond ~5K; keeping relationships current is ongoing work

### 6. Topic-Based (Wikipedia Categories)
- **Core idea:** Subject-area organization with category trees.
- **Strengths:** Proven at Wikipedia scale; natural for LLMs trained on this structure
- **Weaknesses:** Topic overlap creates duplication pressure ("K8s security" → Security or K8s?)

### 7. Karpathy Hybrid (LLM-Compiled Wiki)
- **Core idea:** Three layers: `raw/` (unprocessed dumps), `wiki/` (LLM-compiled entity/topic pages with backlinks and indexes), active LLM maintenance ("linting" for inconsistencies)
- **Strengths:** Excellent on all dimensions; LLM does the gardening humans won't; compiled pages are clean embedding targets; tested at ~100 articles / 400K words
- **Weaknesses:** Unproven past ~10K articles; depends on LLM quality for compilation

## Summary Matrix

| Criterion | Zettelkasten | PARA | Johnny Decimal | Ontology | Entity Wiki | Topic-Based | Karpathy Hybrid |
|---|---|---|---|---|---|---|---|
| Cross-cutting | ++ | -- | -- | ++ | ++ | + | ++ |
| Dedup prevention | + | -- | + | ++ | ++ | + | ++ |
| LLM navigation | - | + | + | ++ | ++ | + | ++ |
| Scale (10K+) | - | -- | -- | ++ | + | ++ | + |
| Maintenance burden | -- | + | ++ | - | + | + | ++ |
| Vector search compat | ++ | - | 0 | ++ | + | + | ++ |

## Recommendation: Entity-Centric Wiki with LLM Compilation

Combine entity-centric wiki structure with Karpathy-style LLM maintenance:

1. **Entity pages** — one markdown file per person, company, project, concept, or tool. YAML frontmatter for typed metadata (`type: contact`, `tags: [fintech, strategy]`).

2. **Lightweight topic indexes** — a handful of index files (`_index_clients.md`, `_index_concepts.md`) the LLM can scan to orient. Replaces folder hierarchy.

3. **`raw/` intake folder** — dump unprocessed notes, clippings, transcripts. LLM compiles into wiki, merging into existing entities or creating new ones.

4. **Controlled tags, not folders** — `[client:acme, domain:fintech, status:active]` — findable from any angle.

5. **LLM maintenance** — periodic lint: orphan pages, stale info, missing backlinks, terminology drift.

6. **Vector search at ~1,000+ pages** — supplementary, not replacement for structure.

## Sources

- Karpathy's llm-wiki gist + multiple analysis articles (VentureBeat, DAIR.AI, techbuddies.io, Pebblous)
- Obsidian Forum: PARA + Zettelkasten coexistence discussion
- NotePlan: Johnny Decimal + PARA combined approach
- A Pragmatic Mind: Zettelkasten method guide
