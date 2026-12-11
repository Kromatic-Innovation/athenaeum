# Memory Architecture — Context & Problem Statement

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Date started:** 2026-04-05
**Scope:** Layered — a narrow first phase ships local unification of memory stores; the design doc sketches the full target architecture so phase 1 does not paint the project into a corner.

## The Problem

Claude Code keys auto-memory on the working directory. Each launch directory produces a project slug, each slug gets its own per-project memory directory with its own `MEMORY.md` index. Sessions launched from different directories cannot see each other's memory.

### Current divergent stores (inventoried 2026-04-06)

On the machine this was written for, the same person's sessions had produced:

- **Roughly nine active project scopes**, one per directory the person had launched Claude Code from (the home directory, the code root, several individual project checkouts, and an orphan scope created by a sandboxed container).
- **Roughly seven recovered scopes**, rescued from container snapshots after a cleanup step had deleted them.

**Net effect:** "I saved a memory in one session and a different session can't remember it."

### What this blocks

A continuous loop where a sandboxed autonomous Claude session runs maintenance → emits retrospectives → retrospectives consolidate into memory → memory shapes future sessions. That loop cannot function while writes and reads happen in disjoint scopes.

## Consumer Access Model

**Trust is contextual.** Trust is a function of (agent + constraints + context), not a fixed property of the agent. A sandboxed autonomous session is HIGH trust BECAUSE it is constrained (permissionless, sandboxed) — safe to run overnight autonomously. An unconstrained host session has more power and therefore more risk. The question is always: who do you trust with what knowledge and why.

| Consumer | Constraints | Trust (in context) | Reads | Writes | Output filter |
|----------|------------|-------------------|-------|--------|--------------|
| Claude (host, interactive) | User-supervised, full system access | High (watched) but unconstrained | Everything relevant to task | Direct to canonical store | None — user is watching |
| Sandboxed autonomous session | Permissionless, sandboxed, bounded blast radius | High (because constrained) | Everything relevant to task | Direct to knowledge store (safe because sandboxed) | None (no external output) |
| Personal assistant agent (talking to the user) | Container, behavior still being characterized | Medium (long-term behavior unclear) | Everything | TBD | None — user is the audience |
| Personal assistant agent (talking to an external party) | Container + external-facing | Medium | Everything (needs context to reason) | Staging | **Output filter**: knows private, must not disclose |
| Assistant agent → sandboxed session | Sandboxed within sandboxed | High (double-constrained) | Task-scoped subset | Direct (within sandbox) | N/A |

**Key insight:** Read access is roughly the same for everyone (full knowledge needed for good reasoning). Differentiation is on **write access** (direct vs staging based on constraint level) and **output filtering** (what gets said externally). This is security-clearance + need-to-know + "don't say it out loud" — not repo-level ACL.

## Design Constraints

1. **Phase 1:** Unify local stores. No semantic recall yet, but architecture must not block it.
2. **Phase 2:** Vector index + MCP memory server for semantic recall + hook-triggered "subconscious" injection.
3. **Phase 3 (parallel with 2):** Wiki structure + knowledge compilation from a shared document drive and other sources. Learn by doing — processing files will inform the architecture.
4. **Phase 4 (out of scope, optional):** Selective publish to a public knowledge store. Don't architect into a box, but don't overreach.
5. **Encryption at rest:** Nice-to-have, not required. Access control is the main thing.
6. **Portability:** Cross-machine eventually, not phase 1.
7. **Backup:** Required. Memory loss is not acceptable.
8. **Canonical location:** a dedicated knowledge directory — NOT inside the code root. Code is code. Knowledge, memories and docs are a different concern, like personal finance documents living in a documents folder.
9. **Consolidation runner:** Sandboxed permissionless overnight sessions, NOT scoped to a single assistant agent. That agent's behavior on large sessions is uncharacterized.

## Key Features (Prioritized)

1. **Relevant recall without having to explicitly ask** — the critical feature. Currently broken by scope fragmentation AND by the "I didn't know to look" problem.
2. **Ease of use** — reframed as "hard to write carelessly, easy to recall reliably."
3. **Security** — don't share private info; output filtering on external-facing agents.
4. **Backup** — don't lose the data.

## Brain Analogy Mapping

| Brain concept | System equivalent |
|---------------|-------------------|
| Sensory/working memory | Context window (already fine) |
| Long-term memory | Markdown files on disk (canonical store) |
| Associative recall | Vector index + MCP retrieval (phase 2) |
| Sleep-time consolidation | Scheduled job: read raw memories → cluster → summarize → rewrite → rebuild index |
| Subconscious priming | Hook-triggered injection: embed recent messages → query top-K similar memories → inject if above threshold |

## "Subconscious" Memory Injection — Candidate Approaches

1. **MCP memory server with explicit `recall` tool.** Claude or the assistant agent calls it deliberately. Cheapest. Fails on "I didn't know I needed to look."
2. **Hook-triggered injection (recommended for phase 2).** Claude Code hooks watch conversation, extract topics, query memory store, inject relevant context before each turn. No extra LLM cost — just embedding calls. Degrades gracefully.
3. **Full sidecar LLM.** Cheap model shadows conversation, maintains "active topics" state, proactively pushes memories. Most capable, most operational burden. Worth considering later for the output-filter problem.

## Related Workstreams

The draft was written against a set of neighbouring tracker items, summarised here without their numbers:

| Workstream | Status then | Relationship |
|-------|-------------|--------------|
| Unified memory architecture | Open | **This document** |
| Sandbox containment | Shipped | Scoped the container's workspace mount |
| Retro consolidation | Open, blocked on this work | Retrospectives need a shared store to consolidate into |
| Sandbox-opens-PRs-for-skill-edits | Open, blocked on retro consolidation | Downstream of this work |
| Container cleanup that dumps unmapped memories | Merged | Stopgap that stopped silent deletion |
| Scoped workspace mount | Merged | Read-only full tree, read-write on the launch subtree |
| Tightening the stopgap's scope classifier | Open, deferred | Would be fully replaced by this work |

## Additional Context: a Shared Document Drive as Knowledge Corpus

The author's organisation has a large body of knowledge in a shared document drive — client history, best practices, docs, operational knowledge — that needs systematic processing into structured markdown summaries. An assistant agent's drive integration existed, but no ingest action had been taken yet.

This maps directly to the Karpathy wiki model's **Raw Sources layer**: the drive is the raw corpus, the memory wiki is the compiled output. The ingestion pipeline (agent reads drive → extracts key info → writes/updates wiki pages) is a major future workstream but validates the architecture decision: the wiki layer needs to handle both "memories from Claude sessions" and "compiled knowledge from external sources."

## External References

- Karpathy gist on AI memory: https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f
- An existing simple file-ingest pipeline in one of the author's products (details omitted).
- A minimal assistant-agent memory module existed but was not committed to.
