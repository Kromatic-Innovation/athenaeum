# Related Workstreams — Context

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md). The original page was a summary of seven private tracker items; it is kept here as a description of the workstreams, with the tracker references removed.

**Researched:** 2026-04-06

## Memory architecture: shared store, portability, short/long-term consolidation
**Status then:** open

The root workstream. Claude Code's working-directory-keyed memory creates divergent stores. Two or more stores were discovered on the author's machine (one for host sessions launched from the home directory, a larger one for sandboxed sessions), plus unmapped scopes destroyed by container cleanup. Goal: a single shared store visible from every session, portable across machines, with consolidation. It blocks the sandbox-containment and retro-consolidation work. Triggered by a memory-loss incident in which a saved memory could not be found by a later session.

## Sandbox containment: per-subdirectory workspace mount
**Status then:** shipped

The container launcher was bind-mounting the whole code root read-write. Fix: scope the mount to the caller's working directory plus an allowlist of shared config/memory mounts. Depended on the memory architecture for an independent memory mount.

## Retro consolidation: close the self-improvement loop
**Status then:** open

Retrospectives accumulate without consolidation. No canonical storage location, no periodic consolidation job, no review queue. Needs: a canonical location, a dedup/cluster job (both ad-hoc and scheduled), idempotent. **Depends on the memory architecture** (retros live in or next to the shared memory store). Feeds skill-change proposals.

## Sandbox self-improvement: skill-change PRs
**Status then:** open

The sandbox's skills directory is read-only by design. Recommended approach: the sandbox creates pull requests against the workspace configuration repo for skill changes, and a daily retro reviews them. **Depends on retro consolidation** (the source of skill-change proposals) and on containment.

## Container cleanup: dump unmapped memories instead of silently destroying them
**Status then:** merged

Tactical hot-patch. The old cleanup only synced narrowly-matched scopes and deleted the rest. Fix: walk all project scopes, dump unmapped files to stdout, preserve the snapshot on failure. A recovery scan found about thirty distinct memory files across several unmapped scopes spanning one week.

## Sandbox sync: tighten the mapped-scope check
**Status then:** open

Follow-up bug from the cleanup fix: the mapped-scope classifier checks directory existence but not whether the memory subdirectory is active. Stale project directories pass, causing files to land in scopes no session reads from. The memory-loss incident was confirmed to have landed in an orphan scope this way. **Would be fully replaced by the memory architecture.**

## Dependency Graph

```
memory architecture
 ├── blocks retro consolidation
 │    └── blocks skill-change PRs
 ├── obsoletes the scope-classifier tightening
 └── cleanup fix (merged stopgap) — tactical predecessor
containment — shipped
scoped mount — merged, constrains the memory architecture's container story
```
