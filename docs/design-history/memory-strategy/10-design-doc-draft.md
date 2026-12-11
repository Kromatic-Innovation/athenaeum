# Unified Knowledge Architecture for Claude Code

> Historical note: this is a design draft from April 2026, written before the current design. It is not maintained and several decisions in it were later reversed or replaced. See the [index](README.md).

**Author:** Claude (Opus 4.6), in collaboration with the maintainer
**Date:** 2026-04-06
**Status:** Posted to the tracker for discussion (draft, superseded)

---

## 1. Context & Motivation

### The Problem

Claude Code keys its auto-memory on the current working directory. Each launch directory produces a project slug, and each slug gets its own isolated memory store in a per-project directory under the Claude configuration directory. Sessions launched from different directories cannot see each other's memories.

On the author's machine, this had produced roughly **nine active memory scopes** and **seven recovered scopes** from container snapshots — more than a dozen divergent stores containing dozens of memory files that could not see each other. The user experiences this as: "I saved a memory in one session and a different session can't remember it."

This fragmentation blocks the self-improvement loop: a sandboxed autonomous session runs maintenance → emits retrospectives → retros should consolidate into memory → memory should shape future sessions. That loop cannot function while writes and reads happen in disjoint scopes.

### The Broader Vision

Beyond fixing scope fragmentation, the user needs a **personal knowledge base** that:
- Stores consulting client history, personal strategy, reference articles, CRM-like contact info, project summaries, best practices, and more
- Is accessible to Claude (host sessions), sandboxed autonomous Claude sessions, and a personal assistant agent
- Ingests knowledge from multiple sources: Claude sessions, retrospectives, a shared document drive (large existing corpus), web articles, email/calendar
- Supports selective publishing to a public knowledge store
- Protects private information through access classification
- Backs up reliably — memory loss is not acceptable

This design addresses both the narrow fix (phase 1) and the full architecture, so that phase 1 doesn't paint us into a corner.

---

## 2. Design Decisions & Alternatives Considered

*Following Daniel Dennett's approach: present the strongest case for each alternative before explaining why it was not chosen.*

### 2.1 Storage Model: Plaintext Markdown Wiki vs Vector Store vs Hybrid

**The case for a pure vector store (mem0, Zep, Cognee):**
Vector stores excel at the hardest problem — semantic retrieval. "Find everything related to fintech client coaching" works naturally with embeddings, while grep requires you to guess the right keywords. Vector stores handle fuzzy queries, synonym resolution, and conceptual similarity without manual linking. Systems like Zep add temporal awareness (what was true when?). For an AI-first knowledge base where the primary consumer is an LLM, optimizing for machine retrieval over human readability is arguably correct.

**Why we rejected it:** Every evaluated vector store (mem0, Letta, Zep, Cognee) requires its own opaque storage backend. None can use a directory of markdown files as canonical store. This means: no human readability without export, no `git diff` for change review, no simple backup (must snapshot a database), no portability (tied to specific DB engine), and a hard dependency on a running service. If the vector DB corrupts or the service dies, knowledge is inaccessible until recovery. The user values portability, git-friendliness, and low operational burden. An opaque store violates all three.

**The case for a pure plaintext wiki (no vector layer):**
Markdown files in a git repo are the most durable, portable, human-readable storage possible. They survive tool churn, work on any machine, diff cleanly, and require no running services. For the current scale (~50-100 memory files), grep and structured indexes are sufficient for retrieval. Adding a vector layer introduces complexity, operational burden, and a failure mode (index out of sync) for marginal retrieval improvement at small scale.

**Why we chose it for phase 1 but not as the final answer:** Pure plaintext fails at the user's top requirement: "relevant recall without having to explicitly ask." Claude Code's current retrieval is: load MEMORY.md index → maybe read a topic file if something triggers it. If the right keywords aren't in the index or the model doesn't think to search, knowledge is effectively lost. At hundreds of pages, this problem compounds. The "I know it but didn't know I know it" problem cannot be solved by grep alone — it requires semantic retrieval.

**Our choice: Plaintext canonical store + derived vector index (hybrid).**
Markdown files are the source of truth. A derived vector index (rebuilt from markdown on change) provides semantic retrieval. If the index dies, rebuild from git. This gives us durability of plaintext, retrieval quality of vectors, and no lock-in to any specific vector tool. The index is a cache, not the data.

### 2.2 Knowledge Organization: Entity-Centric Wiki vs Zettelkasten vs PARA vs Folders

**The case for Zettelkasten (atomic notes + links):**
Zettelkasten is the internet's darling for personal knowledge management, and for good reason. Atomic notes (one idea per note) are ideal embedding chunks for vector search. The link graph enables serendipitous discovery — you follow connections and find unexpected relationships. No rigid hierarchy means knowledge isn't forced into artificial categories. Luhmann produced 70+ books with this system. It has a proven track record spanning decades.

**Why we rejected it:** Zettelkasten's strength is also its weakness: no hierarchy means no efficient narrowing. An LLM navigating a flat bag of 1,000+ atomic notes must either read them all (impossible) or search (which requires the vector layer Zettelkasten's proponents often don't account for). The link graph must be traversed hop-by-hop, burning context window at each step. Most critically, Zettelkasten requires constant gardening — orphan notes accumulate, links rot, and without discipline the system degrades. Human Zettelkasten practitioners report this as the primary failure mode. An LLM can enforce more discipline than a human, but the fundamental structure doesn't help it navigate efficiently.

**The case for PARA (Projects / Areas / Resources / Archives):**
PARA is action-oriented and simple. Four folders, clear lifecycle semantics (active → archive). Low learning curve, widely adopted. Tiago Forte's "Building a Second Brain" has popularized it broadly.

**Why we rejected it:** PARA organizes by actionability, not by knowledge topology. A contact who appears in three projects must either be duplicated (violating single-source-of-truth) or arbitrarily placed in one folder (making them unfindable from the other two). The "Resources" folder becomes a dumping ground. PARA works for task management but fails for knowledge management. Our knowledge spans projects, timelines, and contexts — PARA cannot represent this without duplication.

**The case for project-based folders:**
The simplest possible organization. One folder per project, one folder per client. Mirrors how people think about their work. Easy to set up, easy to explain.

**Why we rejected it:** The user explicitly rejected this: project-based organization is not a good long-term solution for a mix of consulting information, personal information and a very large number of articles, which project folders alone cannot hold. Knowledge is inherently cross-cutting. An example contact (call him Bob Smith) spans three projects. A coaching framework applies to ten clients. Folders force a single hierarchy; knowledge is a graph.

**Our choice: Entity-centric wiki with LLM compilation (Karpathy-inspired).**
One canonical page per distinct entity (person, company, project, concept, tool, etc.). Cross-cutting knowledge is represented through typed links and footnoted sources. Lightweight topic indexes provide entry points without folder hierarchies. Tags (controlled vocabulary) provide faceted discovery. An LLM compilation step ingests raw sources and merges them into entity pages, enforcing consistency. This structure is optimized for both human reading and LLM navigation, scales to thousands of entities, and supports the trust/provenance model through footnoted source citations.

### 2.3 Memory Injection: Explicit Recall vs Sidecar Auto-Injection vs Full Sidecar LLM

**The case for explicit recall only (MCP memory server with `recall` tool):**
Simplest to build. The LLM calls a `recall` tool when it thinks it needs context. No background process, no hooks, minimal token overhead. The model already reasons about what it needs — trust it.

**Why it's insufficient alone:** This is exactly how Claude Code's current memory works, and it's the root of the "I know it but didn't know I know it" problem. The model must think to search. If the right keyword doesn't appear in the conversation, or the model doesn't associate the current topic with a stored memory, the memory is invisible. Explicit recall is necessary (for deliberate research) but not sufficient (for ambient awareness).

**The case for a full sidecar LLM (Letta/MemGPT-style):**
A secondary model shadows the conversation, maintains a running model of "what topics are active," and proactively manages memory (writing, searching, injecting). This is the most capable approach — it can handle nuanced decisions about what to remember and what to surface. Letta's architecture (inner/outer monologue, self-editing memory blocks) is architecturally elegant.

**Why we deferred it:** 1.5-3x token amplification per turn. Requires a running LLM process alongside every conversation. Operational complexity is high. The user explicitly values cost-consciousness. This approach is worth revisiting if the simpler sidecar proves insufficient, but it's not justified for phase 2.

**Our choice: Hook-triggered embedding sidecar + explicit memory tools.**
A lightweight process (no LLM, just embeddings) hooks into Claude Code's session lifecycle. On each turn, it embeds recent messages, queries the vector index, and injects the top-K relevant knowledge pages. Cost: ~900 tokens injected, ~50ms latency, no LLM inference. Separately, the LLM has explicit tools to read/write/search the knowledge base for deliberate operations. The sidecar handles the subconscious; the tools handle the conscious. This matches the brain: you don't consciously decide to recall your friend's name when you see them, but you do consciously decide to study for an exam.

### 2.4 Trust Model: Metadata Scores vs Footnoted Sources

**The case for per-claim trust metadata:**
Explicit `confidence: high/medium/low` fields on each page, with `corroborated` flags and provenance chains. Machine-readable, queryable, precise. An LLM can filter by confidence level before presenting information.

**Why we rejected it:** False precision. Who calibrates "medium" vs "low"? The score drifts without constant maintenance. More fundamentally, trust isn't a property of the claim — it's a property of the source in context. The same fact from Bob (reliable on product topics, unreliable on timelines) has different trust depending on what it's about. Per-claim scores can't capture this.

**Our choice: Wikipedia-style footnotes + source entities.**
Every claim cites its source(s) via footnotes. Sources are themselves entities with their own wiki pages, where reputation and reliability notes accumulate. Trust is assessed at read-time by following the citation to the source. This builds a trust graph organically — no special infrastructure, just the wiki's own link structure. If Bob is later found to be unreliable, every page citing Bob is implicitly downgraded by updating Bob's page alone.

### 2.5 Portability: Git vs Cloud Sync vs Syncthing

**The case for cloud sync (iCloud, Dropbox, Google Drive):**
Zero-effort sync. Drop files in a folder, they appear on every machine. No git knowledge required. Conflict resolution is handled (albeit imperfectly) by the provider. Already works with the user's existing setup.

**Why we rejected it:** Cloud sync services handle conflicts poorly for text files (duplicate-file-on-conflict is common). No meaningful version history beyond ~30 days. No diff/merge capability. Potential for silent data loss during conflict resolution. The user's knowledge base is too important for "hope the sync doesn't break it."

**The case for Syncthing (P2P):**
No cloud dependency. Encrypted. No vendor lock-in. Real-time sync between machines. Open source.

**Why we deferred it:** Operational burden (must run on both machines, manage device pairing). Conflict resolution is still file-level, not line-level. Worth considering later for real-time sync, but git covers the durability need today.

**Our choice for phase 2: Git repo (explicit commits).**
The knowledge root is a git repo backed by a private remote repository. The user (or an automation) commits and pushes changes. This gives us: full version history, line-level diffs, branch-based conflict resolution, pull-request workflow for reviewing LLM-generated changes, and backup to a remote. The user already lives in git. The knowledge base should too. Automated sync (hooks that auto-commit on change) is a phase 3 convenience, not a phase 1 requirement.

### 2.6 Access Control: Repo-Level vs Tag-Level vs Per-Page

**The case for separate repos (private repo + public repo):**
Hard separation. Private knowledge physically cannot leak to the public store because it's in a different repository with different access controls. Simple mental model.

**Why we rejected it as the primary mechanism:** Access isn't binary public/private — it's a spectrum (open, internal, confidential, personal). Four repos would be unwieldy. More importantly, the user's insight was that agents often need to *read* confidential information to *reason* correctly, even when they shouldn't *output* it. A repo boundary blocks both reading and writing. The access control we need is on *output*, not on *storage*.

**Our choice: Per-page `access` tag + output filtering.**
Every wiki page carries an `access` field (open, internal, confidential, personal). All agents can *read* everything they need. Output filtering rules determine what each agent can *say* based on the conversation context. When publishing to a public store, only `open`-tagged pages are eligible. This is security-clearance + need-to-know + "don't say it out loud."

Rule: if a page needs mixed access levels, split it into two pages and cross-link them.

---

## 3. Recommended Architecture

### 3.1 Physical Layout

```
<knowledge root>/                     # git repo, private remote backup
├── wiki/                             # compiled entity pages (the brain)
│   ├── _index.md                     # master index by entity type
│   ├── _index_contacts.md            # people index
│   ├── _index_projects.md            # projects index
│   ├── _index_concepts.md            # concepts/frameworks index
│   ├── _schema/                      # controlled vocabularies
│   │   ├── types.md                  # entity type registry (extensible)
│   │   ├── tags.md                   # valid tags with definitions
│   │   └── access-levels.md          # access classification definitions
│   ├── {uid}-{slug}.md               # entity pages (e.g., e7a3b1c4-acme-corp.md)
│   └── ...
├── raw/                              # unprocessed intake (staging area)
│   ├── sessions/                     # raw memory files from Claude sessions
│   ├── retros/                       # retrospective entries
│   ├── drive/                        # summaries from document-drive ingest
│   └── ...
├── assets/                           # images, PDFs referenced by wiki pages
└── .git/
```

### 3.2 Entity Page Format

Every entity page has minimal required frontmatter (uid, type, name, access) with optional fields (aliases, tags, related, created, updated). Claims in the body are footnoted with source citations linking to source entities. See [09-entity-template-v2.md](09-entity-template-v2.md) for the full template.

**Entity types** are an extensible registry, not a fixed enum. The initial set (person, company, project, concept, tool, reference, source, preference, principle) covers current needs. New types are added to `_schema/types.md` when a cluster of entities doesn't fit existing types. The rule: don't create a type for one entity, but do create one when three or more entities are awkwardly forced into an existing type.

**Tags** are a controlled vocabulary maintained in `_schema/tags.md`. The LLM compilation step maps free-text labels to canonical tags. New tags require either human approval or LLM proposal-with-justification.

### 3.3 How Project Scopes Resolve to It

**Phase 1 (symlinks):** Every Claude Code per-project memory directory is symlinked to the wiki directory. All sessions, regardless of working directory, read and write the same store. Claude Code's existing MEMORY.md + typed-file mechanism works unchanged — it just points to a shared location.

**Phase 2 (MCP server):** An MCP memory server provides semantic retrieval. Claude Code sessions query it via tool calls and receive relevant context. The symlinks remain for backward compatibility with Claude Code's auto-load of MEMORY.md.

**Symlink brittleness note:** Symlinks are not portable across machines. When setting up a new machine, the symlink creation step must be re-run. This should be scripted so it's a one-liner, not a manual process. The setup script should also verify symlinks are healthy and repair broken ones. A session-start hook can detect a broken symlink and warn the user. Symlinks may also break if Anthropic changes how Claude Code resolves project memory paths — monitor for this across updates.

### 3.4 How the Sandboxed Session Discovers It

The sandboxed autonomous session runs inside a container. With a scoped workspace mount, it has read-only access to most of the code root and read-write access to the launch subtree.

The knowledge root is mounted separately into the container (not dependent on the workspace mount):
- **Read access** to `wiki/` (the compiled knowledge base) — read-only
- **Write access** to `raw/` (intake area) — append-only
- A container-side symlink points Claude Code's per-project memory directory at the wiki mount (for Claude Code's auto-load of MEMORY.md)
- The sandboxed session, the assistant agent, and host Claude all write to `raw/` — never directly to `wiki/`
- Only the librarian (compilation job) writes to `wiki/`

### 3.5 Write Model: Append-Only Intake

**All agents write to `raw/`, never to `wiki/`.** This is a critical architectural decision.

| Agent | Reads from | Writes to | Direct wiki access |
|-------|-----------|-----------|-------------------|
| Claude (host) | `wiki/` | `raw/sessions/` | Read only |
| Sandboxed session | `wiki/` | `raw/sessions/` | Read only |
| Assistant agent | `wiki/` | `raw/<agent>/` | Read only |
| Librarian (compilation job) | `raw/` + `wiki/` | `wiki/` | Read-write |

**Why append-only intake:**
1. **Safety:** Even a trusted-because-constrained agent shouldn't overwrite the knowledge base. If the sandboxed session is compromised or hallucinates, it can only pollute `raw/` — the librarian reviews before anything reaches `wiki/`.
2. **Contradiction resolution:** Two sessions might produce contradictory facts ("the user lives in city A" vs "the user lives in city B"). If both write directly to wiki, you get silent overwrites. With intake, the librarian sees both claims and can surface the question: "perhaps the user moved — let's check the dates."
3. **Auditability:** Every write is a raw input. The librarian's git commit shows exactly what changed in wiki and why.
4. **Reversibility:** Raw inputs are preserved in git history even after processing. If the librarian makes a bad compilation, roll back the wiki commit; the raw input is still there.

**Librarian workflow:**
1. Git commit (snapshot before processing)
2. Read new files in `raw/`
3. For each: identify entities → update/create wiki pages → footnote sources → enforce vocabulary
4. Flag contradictions (factual → auto-resolve; contextual → capture both; principled → queue question)
5. Delete processed raw files
6. Git commit (snapshot after processing)
7. Queue any unresolved questions for next interactive session

Questions that the librarian can't resolve are surfaced via a `wiki/_pending_questions.md` file (or a session-start hook that checks for pending items). The next interactive Claude session sees them and can ask the user.

### 3.6 Read Path (End-to-End)

**Phase 1:**
1. Claude Code session starts from any working directory
2. Claude Code reads the per-project `MEMORY.md` (symlinked to the wiki's `MEMORY.md`)
3. First 200 lines / 25KB of MEMORY.md loaded into context
4. On-demand: Claude reads specific wiki pages via file read tools
5. Session-start hook checks `wiki/_pending_questions.md` and surfaces any unresolved items

**Phase 2 (adds semantic retrieval):**
1. Session-start hook triggers MCP memory server: query for relevant context → inject top-K relevant pages (~900 tokens)
2. Explicit `recall` tool available for deliberate search via MCP
3. MEMORY.md still loaded as baseline (backward compatible)

### 3.7 Write Path (End-to-End)

**All phases — append-only intake:**
1. Claude, the sandboxed session or the assistant agent decides to save a memory or observation
2. Writes to `raw/<source>/` (sessions, assistant, drive, etc.)
3. File lands in intake area, never directly in wiki
4. Format: whatever the source produces (Claude Code frontmatter, plain notes, drive summaries)

**Phase 1 (manual or triggered compilation):**
1. The user or a scheduled job triggers the librarian — a standalone Python script, not a Claude Code session. Runs on the host via cron, or via the assistant agent if interactive contradiction resolution is needed later. *(Historical draft. The scheduling described here was later implemented differently.)*
2. Librarian: git commit → read `raw/` → compile into `wiki/` entity pages → delete processed raw → git commit
3. Unresolved questions written to `wiki/_pending_questions.md`
4. Credentials are resolved by the caller from a secret manager at invocation time and passed to the script through its environment, never stored in the repo.

**Phase 3 (adds external ingest, parallel with phase 1):**
1. The assistant agent reads the shared document drive → writes summaries to `raw/drive/`
2. Same librarian pipeline processes drive summaries into wiki pages
3. Source files stay in the drive — wiki pages reference them, don't copy them

**Note on Claude Code's auto-memory:** In phase 1, Claude Code's built-in memory writes go to the per-project memory directory, which is symlinked to the wiki. This means auto-memory writes initially land directly in wiki — acceptable as a transitional state. In phase 2, a PostToolUse hook will intercept auto-memory writes and redirect them to `raw/sessions/`, making the model fully consistent: all agents write to intake, only the librarian writes to wiki.

### 3.8 Trust Model

Claims cite sources via Wikipedia-style footnotes. Sources are entities with their own pages where reliability notes accumulate. Trust is assessed at read-time by following citations. The trust graph emerges from the wiki's link structure. See section 2.4 for full rationale.

### 3.9 What to Remember — Configurable Observation Filter

**The problem:** Claude's current "what to save" logic is pure prompted judgment — unreliable, misses most knowledge, and has no way to learn what matters to this specific user.

**Solution: A configurable observation filter** stored in `_schema/observation-filter.md` that guides both real-time capture and session-end sweeps.

**How it works:**
- The filter is a prompt fragment that tells the observing agent what categories of information to watch for
- Both the user and the librarian can update it
- User says "remember my favorite fish restaurant" → the system saves the restaurant AND asks: why does the user want this remembered? Is this a pattern (foodie, event planning, CRM)? → updates the filter to "watch for food/restaurant preferences proactively"
- The librarian updates the filter during consolidation by analyzing patterns in `raw/` intake: "The last 10 memories are all about client communication preferences → add 'communication style observations' to the filter"

**Example filter content:**
```markdown
# Observation Filter
## Always capture
- People: names, roles, contact info, communication preferences
- Decisions: what was decided, why, what alternatives were rejected
- Corrections: when the user corrects an assumption or approach
- Preferences: expressed likes/dislikes with context (why, situational?)

## Currently watching for (updated by librarian)
- Food/restaurant preferences (user pattern detected 2026-04-06)
- Client scheduling constraints (active project context)

## Short-term (decay after 30 days unless reinforced)
- Party planning details for a family member's birthday (2026-05-15)
```

**Four observation mechanisms (layered):**

1. **Explicit:** User says "remember this." Free. Always on.
2. **Prompted judgment (configurable):** During conversation, Claude uses the observation filter to decide what to capture via `remember` tool. The filter makes judgment better over time.
3. **Session-end sweep:** Hook at session end prompts a cheap LLM (Haiku) to review the conversation through the lens of the observation filter and extract anything missed. One call per session.
4. **Continuous sidecar extraction (phase 2, investigate cost):** The sidecar that handles recall injection also runs observation extraction — on each turn, checks "did anything matching the filter just happen?" Build into the sidecar; strip out if token cost is prohibitive. Cost question: if it's piggy-backing on the injection query (same embedding call, just also checks for save-worthy content), marginal cost may be near zero.

**The filter evolves:** The librarian reviews the filter during each consolidation run. Patterns in incoming raw data suggest new categories. Short-term items that haven't been reinforced get pruned. The filter itself is version-controlled in git — you can see how your observation priorities change over time.

### 3.10 Contradiction Handling

Three types of contradiction require different handling:

1. **Factual contradiction** (error): "Gold's atomic weight is X" vs "Gold's atomic weight is Y." Resolve by checking sources, keep the correct one, flag the error source.
2. **Contextual opinion** (both valid): "Favorite color is blue" vs "Favorite color is red." Capture the context — preferences are situational. Don't force a single answer.
3. **Principled tension** (axiom revision): "Never lie" vs "I lied to save someone's life." Flag for human review. Propose axiom revision rather than silently holding both.

The compilation job classifies contradictions by type and handles accordingly: auto-resolve factual errors, capture context for opinions, escalate principled tensions.

---

## 4. Portability

**Recommended approach:** Private Git repository on a hosted remote.

- The knowledge root is a git repo
- Remote: a private repo (backup + cross-machine sync)
- User commits and pushes explicitly (or automated via post-compilation hook)
- Conflict resolution: standard git merge (line-level diffs on markdown)
- Cross-machine: clone the repo on the new machine, re-run symlink setup

**Security:** The repo is private. No secrets should be stored in wiki pages (API keys, passwords). The `personal` access level covers sensitive personal information — this is protected by the remote's access controls, not encryption. If encryption-at-rest becomes necessary, git-crypt or age can be layered on later without architectural changes.

**What about the vector index?** The index is derived and not committed to git. Each machine rebuilds it from the markdown source. This avoids committing large binary files and ensures the index is always consistent with the current state of the wiki.

---

## 5. Short-Term / Long-Term / Consolidation

### Memory Tiers

| Tier | System equivalent | Persistence |
|------|-------------------|-------------|
| Sensory/working | Context window | Session only |
| Short-term | `raw/` intake folder | Until compiled |
| Long-term | `wiki/` compiled pages | Permanent (git-backed) |

### Consolidation

**What it does:** Reads raw inputs (session memories, retros, drive summaries) → identifies entities mentioned → updates existing wiki pages or creates new ones → updates indexes → flags contradictions → enforces controlled vocabulary.

**Who runs it:** A standalone Python script using the Anthropic SDK directly — not a Claude Code session. This is a one-shot batch process: it processes all pending raw files and exits. Credentials are resolved from a secret manager at invocation time. If future phases require interactive contradiction resolution (the librarian pausing to ask "is this the same Bob Smith?"), the assistant agent with a resumable runner would be the right execution model. *(Historical; the scheduling and runner details described here were later replaced.)*

**When it runs:** Scheduled nightly (via host cron or a Claude Code scheduled trigger). Also on-demand via manual invocation. The script is idempotent — second run with no new raw files is a no-op.

**Idempotency via git:** Git commits before and after every librarian run. Processed raw files are deleted (not moved — they're in git history if we need them). If the librarian runs twice, the second run finds nothing new in `raw/` and is a no-op. If something goes wrong, `git revert` the librarian's commit. No need for a separate `.processed/` staging area — git IS the staging area.

**Relationship to retro consolidation:** Retros are one input source to the consolidation pipeline. They land in `raw/retros/` and are compiled into wiki pages like any other raw source. Retro consolidation becomes "hook retro output into `raw/retros/`" — a simple routing change, not a separate system.

### Long-Term Maintenance

The wiki requires periodic reorganization as it grows:

- **Entity type review:** When entities are awkwardly forced into existing types, propose a new type. Rule of three: don't create a type for one entity.
- **Tag vocabulary review:** Quarterly (or when tag count exceeds a threshold). Merge synonyms, retire unused tags.
- **Stale page detection:** Flag pages where `updated` is older than a threshold and no recent citations exist.
- **Orphan detection:** Find pages with no inbound links (not cited by anything).
- **Contradiction scan:** LLM reads all pages in a topic cluster and flags inconsistencies.

These maintenance tasks are part of the consolidation job — not a separate system.

### Consolidation Is Phase 2, Not Phase 1

**Justification:** Phase 1 unifies scopes. Consolidation requires the wiki structure, entity types, compilation logic, and index maintenance to exist first. Building consolidation before the canonical store exists would mean consolidating into nothing. Phase 1 establishes the store; phase 2 populates and maintains it.

However, phase 3 (drive ingest) can start in parallel with phase 2 because processing real files will inform the consolidation logic. Learning by doing.

---

## 6. Migration Plan

### From Current State to Unified Store

**Step 1: Create the knowledge root structure.** A git repo containing `wiki/`, `raw/` (with `sessions/`, `retros/`, `drive/`), `assets/` and `wiki/_schema/`.

**Step 2: Inventory all existing memory scopes.** Enumerate all files across all active and recovered scopes. Sample content to identify duplicates.

**Step 3: Deduplicate.** Strategy: content-hash each file. Files with identical content across scopes → keep one copy. Files with similar names but different content → merge manually (or flag for human review).

**Step 4: Migrate unique files to `wiki/`.** Move each unique memory file, adapting frontmatter to the new schema (add uid, map type, set access). Files that don't fit the entity model go to `raw/sessions/` for later compilation.

**Step 5: Merge MEMORY.md indexes.** Read all per-scope MEMORY.md files. Merge entries into a single `wiki/MEMORY.md`. Deduplicate entries. This becomes the master index until the `_index.md` system replaces it.

**Step 6: Create symlinks.** For every existing per-project memory directory, replace it with a symlink to the wiki directory.

**Step 7: Container update.** Mount the knowledge root into the sandbox container and symlink the container-side memory scope to the wiki mount.

**Step 8: Verify**
- Start a Claude Code session from the home directory → confirm it reads the unified MEMORY.md
- Start a session from the code root → confirm the same MEMORY.md
- Start a sandboxed session → confirm the same MEMORY.md
- Save a memory from one session → confirm it's visible from another

### Rollback Plan
Before migration, snapshot the current state by archiving every per-project memory directory into a dated tarball. To roll back: remove the symlinks, restore from the tarball.

### Recovered Memories
The recovered files from the container snapshots are migrated as part of steps 2-4. After successful migration and verification, the recovered-memories directory can be archived (tarball) and removed.

### Container Snapshots
After migration and verification, these can be deleted. They were only preserved as a safety net during the memory-loss incident. The knowledge base in git replaces this safety net.

---

## 7. Risk Register

| Risk | Blast radius | Likelihood | Mitigation |
|------|-------------|------------|------------|
| Symlink broken by Claude Code update | All sessions lose memory access | Medium — Anthropic could change memory dir resolution | Detection: session-start hook verifies symlink. Recovery: re-run the symlink setup script. Not portable across machines — must re-run on new machine setup. |
| Compilation job corrupts wiki pages | Compiled pages have wrong content | Low-medium — LLM can mismerge | Git commit before and after every compilation run. Instant rollback via `git revert`. No human review gate needed — volume too high. Questions queued to `_pending_questions.md`. |
| Entity deduplication failure | Same entity gets two pages with divergent info | Medium — alias matching isn't perfect | Periodic dedup scan. Aliases field catches known variants. |
| Sandboxed session writes to wrong scope (symlink misbehaves in container) | Memory written to orphan location | Medium — this is the current bug | Phase 1 fix: explicit mount + explicit symlink. Verification test in CI. |
| Git conflicts on cross-machine sync | Merge conflicts in wiki pages | Negligible (single user) | Markdown merges cleanly. If multi-machine becomes real, create a librarian hierarchy: tier-1 processes intake → tier-2 resolves cross-machine conflicts. |
| Access classification leak (confidential info published as open) | Private info exposed publicly | Low — publish is an explicit action | Publish pipeline checks `access` field. Human review gate before any public push. |
| MEMORY.md exceeds 200-line limit | Claude Code truncates, loses index entries | Medium — will happen as wiki grows | MEMORY.md should be understood as **short-term / session context memory** — what's relevant to today's work and what should be injected into every session. It is NOT a comprehensive index of long-term knowledge. Phase 2: MCP server handles long-term recall. MEMORY.md stays small and curated. |
| Vector index out of sync with wiki | Retrieval returns stale results | Low — index rebuilds from source | Rebuild trigger on git commit. Health check compares file count. |

---

## 8. Implementation Phases

**Guiding principle:** Assume the model vendor ships native hybrid retrieval and cross-agent memory sharing soon. Don't build expensive infrastructure they'll ship for free. DO build the knowledge layer they won't build. Design everything as replaceable.

**On parallelism:** Knowledge consolidation will take a long time and many tokens. It should run in parallel with everything else via overnight sandboxed sessions, not block other phases.

**On estimation:** Effort estimates in this doc are directional, not calibrated. A separate Fermi-style decomposition of each phase into concrete tasks was planned, estimating token cost, agent execution time, and human review time separately. LLM-trained "days/weeks" estimates are calibrated to human developers and are unreliable for agent-assisted work.

### Phase 1: Scope Unification + Wiki Bootstrapping + MCP Write Gate
**Goal:** All Claude Code sessions (host + sandboxed) read the same store. Append-only write constraint enforced at the API level via MCP. Wiki structure established. Existing memories migrated.

**Acceptance criteria:**
- [ ] The knowledge root exists as a git repo with `wiki/`, `raw/`, `assets/`, `wiki/_schema/` dirs
- [ ] All existing memory files migrated and deduplicated into `wiki/`
- [ ] Symlinks from all active project scopes to `wiki/` (read path for MEMORY.md auto-load)
- [ ] **MCP memory server** with `remember` tool — append-only writes to `raw/`, no update, no delete, no wiki access (~50 lines). This is the only write interface for agents.
- [ ] The container launcher mounts `wiki/` as read-only and `raw/` as read-write in the sandbox
- [ ] The container init step creates the container-side symlink for the MEMORY.md read path
- [ ] Pre-commit hook on the knowledge root warns on direct writes to `wiki/` by non-librarian (belt-and-suspenders)
- [ ] Verification: `remember` tool from host writes to `raw/`; the sandbox can read `wiki/` but cannot write to it directly
- [ ] MEMORY.md merged into single index
- [ ] `_schema/types.md` and `_schema/tags.md` created with initial controlled vocabularies
- [ ] Entity page template documented in `_schema/template.md`
- [ ] Backup: initial commit pushed to a private remote repo
- [ ] Rollback tarball created before migration

### Phase 2: Recall + Sidecar Hook (Extend Phase 1 MCP Server)
**Goal:** "I know it but didn't know I know it" problem solved. Add `recall` tool and auto-injection hook to the MCP server established in phase 1.

**Acceptance criteria:**
- [ ] `recall` tool added to existing MCP server — keyword + optional embedding search over `wiki/`
- [ ] Optional lightweight local embeddings (BM25, or Ollama/sentence-transformers) for semantic search
- [ ] Session-start hook queries `recall`, injects top-N relevant snippets (~900 tokens)
- [ ] Hook to redirect Claude Code auto-memory writes to `raw/` (PostToolUse intercept)
- [ ] `_index.md` + type-specific indexes for structured navigation
- [ ] Open-sourceable as a standalone "personal knowledge MCP server"

**Replaceable by:** a vendor-native hybrid retrieval feature, if one ships. When it does, evaluate and swap if better. The wiki structure is compatible with any tool that reads plain markdown. Building our own is cheap enough that it's not wasted effort even if replaced — we learn from the build, and the wiki is the real value.

### Phase 3: Knowledge Compilation (Starts As Soon As Phase 1 Wiki Structure Exists)
**Goal:** Raw sources compiled into wiki entities. Learn by doing. This is the long-running workstream that runs in parallel with phase 2.

**Dependency:** Requires the knowledge root directory structure from phase 1 (specifically `wiki/`, `raw/`, and `_schema/`). Does NOT require symlinks or container updates to be complete — the librarian can run on the host against the local directory.

**Acceptance criteria:**
- [ ] Librarian compilation prompt that runs in overnight sandboxed sessions
- [ ] Workflow: git commit → process `raw/` → update `wiki/` → delete processed raw → git commit → queue questions
- [ ] Processes `raw/sessions/` (migrated Claude memories), `raw/retros/`, `raw/drive/`
- [ ] Creates/updates entity pages with proper frontmatter and footnotes
- [ ] Enforces controlled vocabulary via `_schema/` files
- [ ] Flags contradictions by type (factual → auto-resolve, contextual → capture both, principled → queue for human)
- [ ] Unresolved questions written to `wiki/_pending_questions.md`
- [ ] Document-drive first pass: the assistant agent reads the drive → writes summaries to `raw/drive/` → librarian processes into wiki pages. Source files stay in the drive, wiki pages reference them.
- [ ] Runs incrementally — processes a batch each night, not everything at once

**Token budget note:** This will be expensive in aggregate. Budget for it. Overnight sandboxed sessions are the right execution model — constrained, autonomous, interruptible.

### Phase 4: Publishing (Out of Scope — Future, Optional)
**Goal:** Selective publishing of `open`-tagged knowledge to a public store.

Not designed in detail. The architecture supports it: filter wiki pages by `access: open`, export to a public ingest pipeline. Human review gate before any publish. **Explicitly deferred** — don't architect into a box, but don't overreach.

---

## 9. Relationship to Other Workstreams

### Retro consolidation — UNBLOCKED by Phase 1
Once the unified store exists, retro consolidation is simple routing: hook retro output into `raw/retros/`. The compilation pipeline (phase 2-3) processes them into wiki pages. It becomes a configuration task, not an architectural one.

### Skill-change PRs — UNBLOCKED by retro consolidation
Retro insights land in the wiki. The compilation job can identify patterns that suggest skill changes. PR creation follows the existing pattern.

### Mapped-scope classifier tightening — OBSOLETED by Phase 1
Phase 1 eliminates the scope classification problem entirely. All scopes point to the same store. There is nothing to classify. The tightening work can be closed as obsolete once phase 1 ships.

### Scoped workspace mount — EXTENDED, NOT CHANGED
Phase 1 adds a knowledge-root mount to the container alongside the existing workspace mount. The mount's containment behaviour (read-only full tree, read-write on the launch subtree) is unchanged. The knowledge mount is separate and independent.

---

## 10. Vendor-Native Memory Features — Integration Opportunity

The original draft of this section analysed unreleased memory features of the model vendor's own tooling, derived from material that is not public. That analysis is omitted from this import (see the [index](README.md)). What survives is the design conclusion, which does not depend on those details:

- **Be compatible with vendor-native consolidation, not a replacement for it.** If the vendor's tooling consolidates memory files within one project scope, unifying scopes (phase 1) is what lets that consolidation work across all sessions.
- **Supplement, don't replace, vendor memory selection.** Semantic retrieval (phase 2) adds recall that heuristic file selection does not provide.
- **Extend consolidation with structure.** Wiki compilation (phase 3) adds entity-centric organisation, contradiction classification and controlled-vocabulary enforcement on top of whatever the vendor ships.
- **Memory poisoning is a known concern.** Vendors have added safeguards against memory writes acting as unauthorized permission grants. This validates the trust-is-contextual model: a constrained sandboxed session's trust comes from its constraints.

### 10.2 Hybrid Retrieval — Strategy If the Vendor Ships It

**Our strategy: build phase 1 now, design phase 2 to be replaceable.**
- Phase 1 (symlink unification) is urgent and independent of any vendor roadmap
- Phase 2 (MCP server + vector index) should be a thin wrapper that can be swapped for a vendor-native retrieval feature if one ships
- The plaintext wiki structure is compatible with any tool that reads plain markdown
- If a native feature ships before phase 2 is complete, adopt it instead of building our own
- If it is delayed indefinitely, our MCP server fills the gap

A vendor-native autonomous daemon mode, if one ships, would validate the overnight-maintenance architecture; the scheduled consolidation runs could migrate to it, while the knowledge store and compilation logic stay the same.

---

## 11. Open Questions (Resolved)

1. **MEMORY.md format during phase 1:** ~~Should the merged MEMORY.md adopt entity-page format immediately?~~ **RESOLVED: Keep Claude Code's current format.** Anthropic will likely change theirs; don't create conflicts. MEMORY.md is short-term session context, not the long-term index.

2. **Compilation review workflow:** ~~Branch + PR for human review?~~ **RESOLVED: Direct commit.** The volume of compilation work exceeds human review capacity. Workflow: git commit (before) → process → delete raw → git commit (after). Everything is reversible via git. Unresolved questions go to `_pending_questions.md` for the next interactive session to surface. A session-start hook or scheduled reminder checks for pending questions.

3. **Vector embedding model:** Deferred to phase 2 implementation. Architecture is model-agnostic — swappable. Will evaluate `nomic-embed-text` (Ollama) vs `all-MiniLM-L6-v2` (sentence-transformers) based on quality/speed/resource tradeoffs at build time.

4. **doobidoo/mcp-memory-service:** **RESOLVED: Fork and adapt.** It's small, proven on Claude Code, and gives us a head start. Open to building our own if the fork proves too constraining, but starting from existing code is faster.

5. **Blog post / open source:** **RESOLVED: Yes.** Target a quick turnaround if implementation moves fast. The hybrid architecture (plaintext wiki + append-only intake + librarian compilation + footnote trust + sidecar auto-injection) is novel and publishable, and could influence vendor-native designs.

## 12. Remaining Open Questions

1. **Claude Code auto-memory vs intake model tension:** ~~Coexist or redirect?~~ **RESOLVED: Hook auto-memory writes to `raw/` for consistency.** Claude Code's built-in memory writes currently land directly in wiki via symlink. A PostToolUse hook can intercept memory writes and redirect them to `raw/sessions/` instead. This keeps the model consistent: all agents write to intake, only the librarian writes to wiki. Phase 2 implementation item.

2. **Librarian prompt design:** The compilation prompt is complex. **RESOLVED: Use a tiered model (like a cost-optimising runner).** Not one monolithic prompt:
   - **Programmatic:** Search existing wiki pages for matching entities (grep, alias check). No LLM needed.
   - **Cheap LLM (Haiku):** Basic classification — is this a new entity or an update? What type? Which tags apply?
   - **Reasoning LLM (Sonnet/Opus):** Merge content, resolve non-obvious contradictions, rewrite wiki pages.
   - **Escalate to human:** Clear contradictions or principled tensions → `_pending_questions.md`.

   This keeps token costs down (most intake is routine classification, not deep reasoning) and reserves expensive LLM calls for the hard cases.

3. **Bayesian trust reasoning:** ~~Complex infrastructure needed?~~ **RESOLVED: It's a prompt, not a system.** The librarian prompt includes instructions like: "When you encounter contradictory claims, reason through them like a Bayesian. Check sources. Consider whether the claims are actually contradictory before assuming they are. Three claims from three independent sources outweigh one claim from one blog. A government website outweighs a social media post. A photograph outweighs a verbal claim. But popular consensus doesn't override evidence — update priors, don't replace them."

   Example: "The user lives in city A" and "The user lives in city B." The librarian should reason: Are these contradictory? Not necessarily — the claims may date from different times, or the user may keep two residences. What are the sources and their dates? A dated lease or utility bill is stronger evidence than a passing remark. Resolution: record both with dates and sources, marking the most recent as current, not "pick one and delete the other."

   No Bayesian inference engine needed. Just clear instructions to think before resolving.
