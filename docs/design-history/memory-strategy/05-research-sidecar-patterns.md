# R3: Shadow/Sidecar Memory Patterns — Deep Dive

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Researched:** 2026-04-06

## Two Patterns Found

### Pattern 1: Letta (MemGPT) — Self-Editing Memory Agent

**How it works:** The LLM manages its own memory via tool calls. Every turn starts with an inner monologue (reasoning visible only to system). Memory operations are tool calls: `memory_replace`, `memory_insert`, `memory_rethink` for core (working) memory; `archival_memory_insert/search` for long-term.

**Two-tier memory:**
- **Core memory** = named blocks ("human", "persona") injected into system prompt. Fixed-size, always in context.
- **Archival memory** = external store (vector DB). Overflow for facts that don't fit core.
- **No automatic promotion trigger** — the agent itself decides when to offload/retrieve. Memory management is delegated to LLM judgment via tool calls.

**Self-editing concretely:** Agent rewrites its own block text. Repeated mentions of a preference get compressed from specific instances into general semantic facts over time.

**Token cost:** ~1.5-3x amplification. System prompt overhead ~2-2.5K tokens. Each memory operation = extra LLM inference step. A single user message can trigger 2-5 internal reasoning steps.

**"Didn't think to recall" problem:** Partially addressed — core memory is always visible, agent can speculatively search archival. But still vulnerable: if it doesn't think to search, the memory is invisible.

**Extractability:** The pattern works outside Letta. Core idea: give the LLM tools named `memory_read/write/search`, put a summary block in system prompt, let it manage. The framework adds orchestration but the pattern is simple.

### Pattern 2: Sidecar Auto-Injection

**How it works:** A secondary process (cheap model or embedding pipeline) observes each message, extracts entities/topics, generates embedding queries, retrieves relevant context from memory store, injects into the next system prompt. The primary LLM never asks for memories — they appear automatically.

**Key implementations:**

1. **doobidoo/mcp-memory-service** — Most directly relevant to Claude Code.
   - Session-start hook queries persistent memory store
   - 4-factor relevance scoring algorithm
   - Injects top 8 memories into Claude Code session context
   - Cost: ~900 tokens injected, ~50ms latency at session start
   - Session-end hook consolidates learnings back to store
   - Runs as MCP server with REST and JSON-RPC interfaces
   - **This is a proven reference implementation for our use case**

2. **A-Mem (Agentic Memory)** — Memories autonomously generate contextual descriptions and form connections (Zettelkasten-inspired). New experiences trigger memory evolution: notes get updated, linked, merged. Living knowledge graph.

3. **MemGuide** — Intent-driven memory selection. Instead of pure semantic similarity, infers user's task intent and selects memories that fill information gaps proactively.

4. **Mem0 / Memori** — Drop-in memory layers that hook into agent lifecycles, capture durable facts after each conversation, inject relevant context into future prompts.

## Comparison

| Dimension | Letta-style (self-editing) | Sidecar (auto-injection) |
|-----------|---------------------------|--------------------------|
| Works with plaintext markdown | Yes — tools read/write .md files | Yes — index .md files, inject snippets |
| Claude Code hooks integration | Medium — needs heartbeat/loop mechanism | **Easy** — session-start/end hooks |
| Build effort | 2-3 weeks | ~1 week (doobidoo is reference impl) |
| Token cost per turn | 1.5-3x | 1.1-1.5x |
| Handles "forgot to recall" | Poorly — relies on agent initiative | **Well** — sidecar always retrieves |
| Handles nuanced "what to remember" | **Well** — agent judgment | Poorly — heuristic extraction |

## Recommendation: Hybrid

Use **both patterns together**:

1. **Sidecar hook for automatic injection** (cheap, reliable recall) — solves "I know it but didn't know I know it"
2. **Memory-write tools** so the LLM can deliberately update the knowledge base when it recognizes something important — solves "what's worth remembering"

The sidecar handles the subconscious. The tools handle the deliberate. This matches the brain: you don't consciously decide to recall your friend's name when you see them — it's automatic. But you do consciously decide to study for an exam.

## References

- [Letta Docs - MemGPT concepts](https://docs.letta.com/concepts/memgpt/)
- [Letta Docs - Memory Management](https://docs.letta.com/advanced/memory-management/)
- [MemGPT Paper](https://arxiv.org/pdf/2310.08560)
- [A-Mem: Agentic Memory](https://arxiv.org/html/2502.12110v11)
- [doobidoo/mcp-memory-service](https://github.com/doobidoo/mcp-memory-service)
- [Claude Code Memory Hooks](https://deepwiki.com/doobidoo/mcp-memory-service/5.2-claude-code-memory-hooks-system)
- [MemGuide](https://arxiv.org/html/2505.20231)
