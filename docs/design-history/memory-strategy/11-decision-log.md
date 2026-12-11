# Decision Log — Knowledge Architecture

> Historical note: written in April 2026, before the current design. Not maintained; some decisions here were later reversed or replaced. See the [index](README.md).

**Purpose:** Document why we made each decision and what alternatives we considered, for future reference and potential blog publication. Follows Daniel Dennett's approach: present the strongest possible case for each alternative before explaining why it was rejected.

## Decision 1: Plaintext Wiki as Canonical Store

**Chosen:** Markdown files in git repo, with derived vector index

**Alternatives considered:**
- Pure vector store (mem0, Zep, Cognee)
- Pure plaintext (no vector layer)
- Database-backed (SQLite, Postgres)

**Steelman for vector store:** Semantic retrieval is the hardest problem and the user's top requirement. Vector stores solve it natively. Grep cannot find "everything related to fintech coaching" without exact keyword matches. An AI-first system should optimize for machine retrieval.

**Why rejected:** Every evaluated system (mem0, Letta, Zep, Cognee) requires an opaque storage backend. No git diff, no human readability, hard dependency on a running service, no simple backup. If the DB corrupts, knowledge is inaccessible. The user values portability and low operational burden above all.

**Steelman for pure plaintext:** Most durable format possible. Survives tool churn, works on any machine, zero dependencies. At current scale (~100 files), grep + good indexes is sufficient.

**Why insufficient:** Fails at "relevant recall without asking." Claude Code's current model (load MEMORY.md, maybe grep) misses knowledge the model doesn't think to search for. At hundreds of pages, this compounds fatally.

**Why our choice:** Plaintext gives durability and portability. Derived vector index gives semantic retrieval. If the index dies, rebuild from git in minutes. No lock-in to any vector tool — the markdown is always the source of truth.

## Decision 2: Entity-Centric Organization

**Chosen:** One page per entity (person, company, concept, etc.), linked by UID, with footnoted sources

**Alternatives considered:**
- Zettelkasten (atomic notes + links)
- PARA (Projects / Areas / Resources / Archives)
- Project-based folders
- Topic-based (Wikipedia categories)

**Steelman for Zettelkasten:** Atomic notes are ideal embedding chunks. The link graph enables serendipitous discovery. No rigid hierarchy means no forcing knowledge into artificial categories. Proven track record (Luhmann: 90,000 notes, 70+ books, 30+ years).

**Why rejected:** No hierarchy means no efficient narrowing for an LLM. A flat bag of 1,000+ notes requires exhaustive search or a vector layer that Zettelkasten proponents rarely account for. Link traversal burns context window hop-by-hop. Orphan notes accumulate without constant gardening — the primary failure mode practitioners report.

**Steelman for PARA:** Simple, action-oriented, widely adopted. Clear lifecycle (active → archive). Low learning curve.

**Why rejected:** Organizes by actionability, not knowledge topology. A contact spanning three projects must be duplicated or arbitrarily placed. The "Resources" folder becomes a dump. Fails for knowledge that spans projects, timelines, and contexts.

**Why entity-centric:** The entity IS the cross-cutting node. Bob Smith doesn't live in a folder — he's a page linked to everything he's relevant to. One canonical page per thing prevents duplication by design. Typed links and footnoted sources make the knowledge graph explicit. The LLM can navigate efficiently: read index → find entity → follow typed links.

## Decision 3: Wikipedia-Style Footnotes for Trust

**Chosen:** Claims cite sources via footnotes; sources are entities with their own pages

**Alternatives considered:**
- Per-claim trust metadata (confidence scores in frontmatter)
- No trust tracking (just store facts)
- Formal provenance ontology (PROV-O)

**Steelman for confidence scores:** Machine-readable, queryable. An LLM can filter by confidence level. Explicit corroboration flags. Seems more rigorous.

**Why rejected:** False precision. Who calibrates "medium" vs "low"? Trust isn't a property of the claim — it's a property of the source in context. Bob is reliable on product topics and unreliable on timelines. A per-claim score can't capture this.

**Steelman for no trust tracking:** Simpler. Most personal wikis don't track provenance. Just store the fact and move on.

**Why rejected:** The user has multiple information sources of varying reliability (personal observation, LLM inference, client statements, web articles). Without provenance, a fact from a hallucinating LLM looks identical to a fact the user personally verified. At scale, this makes the wiki unreliable.

**Why footnotes + source entities:** Same model Wikipedia uses at massive scale. Trust assessment is decentralized — the reader follows the citation. Source reputation accumulates naturally on source entity pages. If a source is invalidated, grep finds every citation. Builds a trust graph without special infrastructure.

## Decision 4: Sidecar Auto-Injection (Not Full LLM Sidecar)

**Chosen:** Embedding-based hook that auto-injects relevant context each turn

**Alternatives considered:**
- Explicit recall only (LLM calls a tool when it thinks it needs to)
- Full sidecar LLM (Letta/MemGPT-style, secondary model manages memory)

**Steelman for explicit recall:** Simplest. No background process. The model already reasons about what it needs. Trusting the model's judgment is appropriate.

**Why insufficient:** This IS the current system, and it's the root of the problem. The model must think to search. If it doesn't associate the current topic with a stored memory, the memory is invisible.

**Steelman for full LLM sidecar:** Most capable approach. Can make nuanced decisions about what to remember and what to surface. Handles complex multi-step reasoning about memory management. Letta's self-editing memory blocks are architecturally elegant.

**Why deferred:** 1.5-3x token amplification per turn. Requires a running LLM process. High operational cost. The user explicitly values cost-consciousness. A proven reference implementation (doobidoo/mcp-memory-service) shows embedding-based sidecar is sufficient for the immediate need.

**Why embedding sidecar:** ~900 tokens injected, ~50ms latency, no LLM inference cost. Proven on Claude Code. Solves the "subconscious recall" problem. Paired with explicit memory tools for deliberate operations, this covers both automatic and intentional memory access.

## Decision 5: Per-Page Access Classification

**Chosen:** Four-level access tag on each page (open, internal, confidential, personal)

**Alternatives considered:**
- Separate repositories per access level
- Per-claim access markers
- No access control (everything private, manual publish)

**Steelman for separate repos:** Hard physical separation. Confidential content physically cannot leak because it's in a different repo with different permissions. Simplest security model.

**Why rejected:** Access isn't binary. It's a spectrum. Four repos is unwieldy. More critically, agents need to READ confidential info to REASON correctly even when they shouldn't OUTPUT it. A repo boundary blocks both reading and writing.

**Why per-page tags:** Agents read everything for reasoning. Output filtering rules determine what each agent can say. When publishing, only `open` pages are eligible. Split rule (if access is mixed, split the page) keeps it simple and enforceable.

## Decision 6: Trust is Contextual (Agent Trust Model)

**Chosen:** Trust is a function of (agent + constraints + context), not a fixed property

**Key insight from the user:** A sandboxed autonomous session has HIGH trust BECAUSE it is constrained (permissionless, sandboxed). An unconstrained host session has more power and therefore more risk. The question is: who do you trust with what knowledge in what context.

**Impact on architecture:** The sandboxed session gets direct write access to the knowledge store (not a staging queue) because its blast radius is bounded. The personal assistant agent's write access depends on how well its behavior is characterized. (Decision 8 later superseded direct writes with append-only intake.) The architecture doesn't encode trust levels — it encodes constraints, and trust is derived.

## Decision 7: Build for Replacement — The Vendor May Ship

**Chosen:** Assume the model vendor ships native hybrid retrieval, cross-agent memory sharing and background consolidation soon. Don't build anything expensive that duplicates what they are building. DO build the knowledge layer they are unlikely to build. (The original entry named specific unreleased vendor features; those details are omitted from this import.)

**Key insight from the user:** don't build something that is a waste of time if the vendor is going to build it, unless it can be done cheaply.

**What the vendor is likely to build:** Hybrid retrieval, cross-agent memory sharing, an autonomous daemon mode, consolidation improvements.

**What the vendor is unlikely to build:** Entity-centric wiki structure, footnoted trust model, access classification for personal knowledge, document-drive knowledge compilation, controlled vocabulary enforcement. This is our unique layer.

**Strategy:**
- Phase 1 (symlink unification): cheap, necessary regardless. Do it.
- Sidecar hook: buildable quickly from existing patterns (doobidoo reference). Do it.
- Full MCP memory server: design as replaceable bridge. Build lightweight, swap when a native feature ships.
- Wiki structure + compilation: our unique value-add. Build it, publish it, potentially influence vendor designs.
- **Publish quickly** — if our entity-centric format is good, it could influence vendor-native design choices.

**On provenance:** Git gives us a changelog for free. Combined with footnoted sources, we get two layers of "why we changed our mind" — git history (when/who changed it) and source citations (why the original claim was made and why it was revised).

## Decision 8: Append-Only Intake — All Agents Write to raw/, Only Librarian Writes to wiki/

**Chosen:** Every agent (Claude, a sandboxed session, a personal assistant agent) writes only to `raw/` intake area. A librarian compilation job is the sole writer to `wiki/`.

**The case for direct wiki access:** The sandboxed session is trusted-because-constrained. If it can read the wiki, why not write to it? Eliminates the librarian bottleneck. Faster knowledge capture.

**Why we rejected direct writes:** Even trusted agents can produce contradictory information across sessions. "The user lives in city A" in one session, "the user lives in city B" in another. With direct writes, one silently overwrites the other. With append-only intake, the librarian sees both claims and can reason about them ("perhaps the user moved — let's check the dates"). Additionally, if any agent is compromised or hallucinating badly, the blast radius is limited to polluting `raw/` — the wiki itself is untouched until the librarian runs.

**Why this matters philosophically:** This is how we move from "LLM makes the same errors as humans at scale" toward genuinely smarter-than-human knowledge management. An LLM without a source of truth just reflects consensus — if most of its training sources repeat a popular but wrong claim, that becomes its reality. A knowledge base with sourced claims and contradiction detection can be **Bayesian**: popular claims update priors but don't overwhelm them. This is the foundation for a system that holds no unsupported contradictory views — something current LLMs do constantly.

## Decision 9: Tiered Librarian — Don't Use Opus for Grep Work

**Chosen:** Librarian uses a tiered execution model: programmatic → cheap LLM → reasoning LLM → human escalation.

**The case for a single monolithic prompt:** Simpler. One prompt, one LLM call per raw input. The LLM handles everything from entity matching to contradiction resolution.

**Why we rejected it:** Most intake is routine — "this is a new fact about an existing entity, file it." Using Opus to do what grep + Haiku can handle is burning money. The hard cases (genuine contradictions, principled tensions) are rare and deserve expensive reasoning. The routine cases don't.

**The tiers:**
1. Programmatic: grep/alias search for existing entities. Zero LLM cost.
2. Cheap LLM (Haiku): classify type, assign tags, identify target entity. Cents.
3. Reasoning LLM (Sonnet/Opus): merge content, resolve contradictions, rewrite pages. Dollars.
4. Human: principled tensions, unclear contradictions → `_pending_questions.md`.

This is the same pattern as a cost-optimising task runner. Apply the cheapest tool that can handle the job. Escalate only when necessary.

## Decision 10: Bayesian Reasoning Is a Prompt, Not Infrastructure

**Chosen:** The librarian prompt includes Bayesian reasoning instructions. No inference engine needed.

**The case for a formal Bayesian model:** Rigorous. Explicit prior/posterior tracking. Reproducible confidence scores. Publishable methodology.

**Why we rejected it:** Over-engineered for current scale. An LLM prompted to "reason like a Bayesian" already does this better than a naive Bayes classifier for the kinds of contradictions we encounter. "The user lives in city A" + "the user lives in city B" doesn't need probability math — it needs the reasoning that the claims may date from different times and that a dated lease is stronger evidence than a passing remark.

**The prompt approach:** "When you encounter contradictory claims, first ask: are these actually contradictory? Then: what are the sources, and how reliable is each? Then: can all claims be simultaneously true? Only declare a contradiction when you've exhausted reconciliation." This is Bayesian in spirit (update beliefs based on evidence strength) without being Bayesian in implementation.

**Future evolution:** If the knowledge base grows to thousands of entities with complex interconnected claims, a formal trust propagation model may become worthwhile. The footnote/source-entity structure supports it — the data is there when we're ready.

## Decision 11: Configurable Observation Filter — Meta-Memory

**Chosen:** A configurable prompt fragment (`_schema/observation-filter.md`) that guides what the system notices and saves. Updated by both the user and the librarian.

**The case for fixed observation rules:** Simpler. "Always save people, decisions, corrections, preferences." No need for the filter to evolve. Less moving parts.

**Why we rejected fixed rules:** What matters is user-specific and changes over time. "Remember my favorite restaurant" is a signal that food preferences matter to this user — but a fixed rule set wouldn't know that. The filter needs to learn.

**The insight:** The "why" behind a memory request is more valuable than the memory itself. "Remember restaurant X" → why? → "user cares about food" → now proactively capture all food-related mentions. The filter is a meta-memory: a memory about what's worth remembering.

**Implementation:** The observation filter is itself a wiki file, version-controlled, editable by the user and updated by the librarian during consolidation. The librarian analyzes patterns in incoming raw data ("last 10 memories are all about client communication styles") and proposes filter additions. Short-term filter items decay unless reinforced.

**Why this is blog-worthy:** This is a self-improving attention mechanism. Most AI memory systems treat "what to save" as a static prompt. Making it a learnable, evolving filter that responds to user behavior is genuinely novel. It's the difference between a notebook and a personal assistant who learns what you care about.

## Decision 12: Flexible Entity Types

**Chosen:** Extensible registry in `_schema/types.md`, not a fixed enum

**Why not fixed:** The user explicitly flagged doubt that the taxonomy of entity types would hold over time. Strategy docs might be `concept` today and `strategy` tomorrow. A fixed set would force increasingly awkward categorization.

**Rule of three:** Don't create a type for one entity. Do create one when three or more entities are awkwardly forced into an existing type. The LLM can propose new types; human approval required.
