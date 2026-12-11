# R1: Anthropic Claude Code Memory — Current State & Roadmap

> Historical note: written in April 2026, before the current design. Not maintained, and the product behaviour described here has likely changed. See the [index](README.md).

**Researched:** 2026-04-06
**Source:** Official Anthropic docs (code.claude.com, platform.claude.com)

## What Exists Today

### Claude Code Auto-Memory
- **Storage:** Project-scoped, in a per-project memory directory under the user's Claude configuration directory
- **Index:** `MEMORY.md` — first 200 lines or 25KB loaded at every session start
- **Topic files:** Additional `.md` files created by Claude on demand; NOT auto-loaded
- **Machine-local:** Not synced across machines
- **Shared across worktrees:** All worktrees of the same git repo share one auto-memory dir

### Claude Agent SDK Memory Tool
- **Separate system** from Claude Code auto-memory
- Client-side tool: app controls where data is stored (filesystem, DB, cloud, etc.)
- Operations: `view`, `create`, `str_replace`, `insert`, `delete`, `rename` on files in `/memories`
- Works with Claude Opus 4.6+
- Intended for long-running agents that need persistent knowledge across conversations

### CLAUDE.md (Static Instructions)
| Scope | Location | Loaded |
|-------|----------|--------|
| Global (User) | A `CLAUDE.md` in the user's Claude configuration directory | Full, every session |
| Project | `./CLAUDE.md` or `./.claude/CLAUDE.md` | Full, every session |
| Org (Managed) | Platform-specific | Full, enforced |

## What Does NOT Exist (Not Documented)

| Feature | Status |
|---------|--------|
| Shared memory across project scopes | Not documented |
| Cross-session semantic/embedding retrieval | Not documented |
| Memory consolidation, summarization, or decay | Not documented |
| Memory API for Claude Code (vs Agent SDK) | Not documented |
| Built-in MCP memory server | Not documented |
| Hooks for memory injection | Not documented |
| Team/workspace-scoped memory | Not documented |

## Implications for Our Design

1. **We cannot rely on Anthropic shipping shared memory.** No roadmap visibility.
2. **Claude Code's memory mechanism is simple:** MEMORY.md index (auto-loaded) + topic files (read-on-demand). Any solution must either work within this or replace it.
3. **The Agent SDK Memory Tool is architecturally separate** from Claude Code's auto-memory. They don't share storage or retrieval logic.
4. **Hooks exist** (PreToolUse, PostToolUse, etc.) but no documented pattern for memory injection. This is where we'd plug in the "subconscious" retrieval.
5. **The 200-line/25KB MEMORY.md limit** is a real constraint. A unified store with many memories will need a smarter index than a flat list — or the MCP retrieval approach bypasses this entirely.
