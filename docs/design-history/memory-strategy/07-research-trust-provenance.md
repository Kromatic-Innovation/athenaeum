# R5: Trust & Provenance for Personal Knowledge Wiki

> Historical note: written in April 2026, before the current design. Not maintained. See the [index](README.md).

**Researched:** 2026-04-06

## Key Insights from Existing Systems

- **PROV-O (W3C):** Boils down to: what agent produced this + how was it derived. Keep it that simple.
- **Wikidata:** Doesn't score trust numerically — lets number and diversity of references speak for itself. A claim backed by three independent sources > one backed by a single blog post.
- **PGP Web-of-Trust:** Overkill for solo system. One transferable idea: trust is transitive but decays. Fact you verified > fact from trusted source > fact from source your trusted source cited.
- **Fact-checking systems:** Flag claims with a single source, especially if that source is an LLM.

## Recommended Source Types & Default Trust

| source_type | Default confidence | Rationale |
|---|---|---|
| `personal` | high | You observed or decided this yourself |
| `observation` | medium | LLM inference from your data — plausible but unverified |
| `client` | medium | Stated by another person; may be subjective or outdated |
| `web` | low-medium | Depends on source; ranges from peer-reviewed to blog spam |
| `llm` | low | LLM generation without grounding; hallucination-prone |
| `derived` | inherit | Compiled from multiple sources; confidence = min(inputs) |

## Confidence Levels

- **high**: Personally verified or authoritative primary source. Act on this.
- **medium**: Reasonable basis, credible source, not independently confirmed. Use with caveat.
- **low**: Single unverified source or known-unreliable type. Verify before depending on it.
- **unverified**: Auto-ingested, never reviewed. A lead, not a fact.

## The `corroborated` Flag

Single highest-value trust signal. A claim appearing in two independent sources jumps in reliability regardless of individual source quality. LLM sets `corroborated: true` when same claim found from two different source_refs.

## Provenance Chain

Short — 2-3 entries max. Answers "how did this get into the wiki, and did a human ever look at it?"

## Rules for LLM Compilation

1. **Never upgrade confidence without evidence.** LLM can downgrade (flag staleness, contradictions) but only human or new corroborating source upgrades.
2. **Append, don't replace** provenance chain entries.
3. **Flag stale facts.** Surface for re-verification when `last_verified` exceeds threshold.
4. **Propagate the minimum.** Derived entity confidence = lowest input confidence unless human overrides.
5. **LLM observations default to `low`** unless grounded in a cited source (then inherit that source's level).

## What to Skip

- Numeric trust scores (0.0-1.0) — false precision, never calibrated
- Formal ontologies — overkill
- Anything requiring tooling beyond a YAML parser
