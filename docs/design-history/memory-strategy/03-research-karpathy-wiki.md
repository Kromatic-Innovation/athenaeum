# R2a: Karpathy LLM Wiki — Key Ideas

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Source:** https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f
**Researched:** 2026-04-06

## Core Model: Three-Tier Knowledge Architecture

1. **Raw Sources** — Immutable reference material (articles, papers, data). LLM reads, never modifies.
2. **Wiki Layer** — LLM-generated markdown files. Processed understanding, actively maintained with cross-references and synthesis. The persistent, compounding artifact.
3. **Schema Layer** — Configuration specifying how the wiki should be structured and maintained.

## Key Ideas

### Compilation, not retrieval
The gist's framing, paraphrased: the LLM does not merely index material for later lookup; it reads it, extracts the key information and integrates it into the existing wiki. Knowledge compounds incrementally. Cross-references are pre-built. Contradictions are pre-flagged.

### Progressive disclosure for retrieval
- **index.md** (~200 tokens): Content catalog, read first to identify relevant pages
- **Specific wiki pages**: Retrieved only when index indicates relevance
- A commenter added explicit token budgets: L0 (~200 tokens, project context, every session), L1 (~1-2K, the index), L2 (~2-5K, search results), L3 (5-20K, full articles)

### Entity typing
One template per entity type, not one generic template, per the gist. A person page needs different sections than an event page. (This maps to Claude Code's typed memory files — user, feedback, project, reference — but could be richer.)

### Source provenance
Track which source files produced each proposition and their content hashes. Validate freshness on query.

### Structural auditing / maintenance
Periodic "lint" operations: detect orphan pages, stale claims, missing cross-references, contradictions between pages, knowledge gaps. LLMs maintain coherence automatically — the maintenance cost that kills human wikis approaches zero for LLMs.

### Feedback loop
Good answers from queries can be filed back into the wiki as new pages. Working interactions feed long-term storage.

## How This Maps to Our Design

| Karpathy concept | Our equivalent |
|-----------------|----------------|
| Raw Sources | Retro entries, session observations, raw ingest |
| Wiki Layer | Canonical memory store (markdown files) |
| Schema Layer | Memory type definitions (frontmatter schema), CLAUDE.md instructions |
| index.md | MEMORY.md — but needs to be smarter than a flat list |
| Progressive disclosure | L0 = MEMORY.md auto-loaded; L1 = index query; L2 = topic file read; L3 = full deep read |
| Entity typing | Already have user/feedback/project/reference types. Could expand. |
| Compilation/synthesis | Consolidation job — retros + raw memories → compiled wiki pages |
| Structural auditing | Periodic maintenance (scheduled by an assistant agent, or a sandboxed session on exit) |
| Source provenance | Frontmatter metadata: `source_session`, `source_date`, `confidence` |

## Key Insight for Architecture

**The wiki model argues against pure vector retrieval as the primary mechanism.** A well-maintained, pre-compiled wiki with a good index outperforms RAG (re-deriving knowledge each query) because:
- Cross-references already exist
- Contradictions already flagged
- Knowledge is synthesized, not fragmented

Vector search is still valuable as a **fallback retrieval mechanism** (finding things the index doesn't surface), but the primary path should be structured wiki + progressive disclosure index. This aligns with the hybrid storage model: plaintext wiki is canonical, vector index is derived and supplementary.
