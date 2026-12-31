# SPDX-License-Identifier: Apache-2.0
"""Scaffold a new knowledge directory: standard subdirs, schema files, git init.

Contract: :func:`init_knowledge_dir` is the ONE place that creates a fresh
``<knowledge_root>`` from nothing — subdirectory tree, bundled ``wiki/_schema``
files, the master index, a default ``athenaeum.yaml`` (via
:mod:`athenaeum.config`), and an initial git commit. It is idempotent: safe to
call again on an existing root without overwriting or losing data.
:func:`copy_templates` is a separate, opt-in step (``--with-templates``) that
copies user-facing entity-authoring scaffolds — distinct from the LLM-tier
``wiki/_schema`` files this module also ships.

Factoring rule: this module owns ONLY one-time scaffolding of a new/blank
root, including the text of the default ``athenaeum.yaml`` and its writer
(:func:`write_default_config`). It must not gain per-run pipeline logic (that
is :mod:`athenaeum.librarian`) or config *semantics* (defaults/resolution live
in :mod:`athenaeum.config`).

Layering: tier 6 (routines); imports :mod:`athenaeum.models` at module level.
Every file, directory and git step goes through :mod:`athenaeum.storage`
(athenaeum#3473): the facade ``open_facade`` returns for anything inside a
store, ``place_file`` and ``local`` for a destination outside one. Those
imports are function-local to avoid a module-level cycle at import time.

Non-obvious invariants: a missing git identity is handled by setting a
repo-local ``user.name``/``user.email`` on the new knowledge repo (never
global) and saying so; any other git failure becomes a clear ``SystemExit``
rather than a raw exception. A failed init rolls back exactly what it
created, never pre-existing content — a first-run UX concern. Files init
writes keep ordinary umask permissions (``0644``), not the facade's ``0600``
default (operator ruling on athenaeum#3473).
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import os
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum.models import default_model_rates

if TYPE_CHECKING:
    from athenaeum.storage import HistoryUnavailable, Ref, StorageFacade

# Schema files bundled in the package that get copied to wiki/_schema/
_SCHEMA_FILES = [
    "_entity-template.md",
    "access-levels.md",
    "observation-filter.md",
    "tags.md",
    "types.md",
]

# Entity-author templates shipped with the wheel. Copied into
# `<knowledge_root>/templates/` only when the user passes
# `athenaeum init --with-templates`. These are user-facing scaffolds
# (one per common entity type) — distinct from the LLM-tier `schema/`
# files above, which describe the wiki contract for compilation.
_TEMPLATE_FILES = [
    "person.md",
    "company.md",
    "project.md",
    "concept.md",
    "source.md",
]

# Example shape rules shipped with the wheel (issue athenaeum#901). Copied
# into `<knowledge_root>/rules/` only when the user passes
# `athenaeum init --with-rules` — the shape-rule engine
# (:mod:`athenaeum.rules`) never loads from this subpackage directly and
# never ships a rule as an engine default; see
# `athenaeum.rule_examples`'s module docstring.
_RULE_EXAMPLE_FILES = [
    "contact-bounce.yaml",
    # Issue athenaeum#902: the default contact-sync ruleset. Packaged EXAMPLES the
    # installer copies in, never engine defaults -- both ship `mode: observe`.
    "contact-sync-email-removal.yaml",
    "contact-sync-skip.yaml",
    "unrecognized-export-fallthrough.yaml",
]

# Standard subdirectories created during init
_SUBDIRS = [
    "raw",
    "raw/sessions",
    # Default auto-memory intake root (mirrors config.py's default
    # recall.extra_intake_roots) — created up front so the first
    # `athenaeum run` on a fresh root doesn't warn
    # "extra_intake_root not found".
    "raw/auto-memory",
    # Issue athenaeum#2313: the `remember` MCP tool's own write target
    # (default `source="claude-session"`). Also a `recall.extra_intake_roots`
    # default entry — created up front, same rationale as `raw/auto-memory`
    # above, so a long-running `athenaeum serve` process resolves it into
    # its extra-roots list from first start rather than only after the
    # directory happens to be created by a later `remember` call.
    "raw/claude-session",
    # Issue athenaeum#2385: the same write target for a server started with
    # `--transport http`, where the caller is not known to be Claude Code.
    # Also a `recall.extra_intake_roots` default entry, and created up front
    # for the same reason as `raw/claude-session` above.
    "raw/remote-session",
    "wiki",
    "wiki/_schema",
]

_INDEX_CONTENT = """\
---
title: Master Index
---

<!-- This file is the master index for the knowledge wiki. -->
"""


#: athenaeum#2778: the one-line message when no ``git`` binary is on PATH.
_GIT_MISSING_MESSAGE = (
    "athenaeum init: git is not installed or not on PATH. "
    "Install it (e.g. `apt-get install git`, `brew install git`) and retry."
)

_SEED_MESSAGE = "Initialize knowledge directory"

#: The repo-local identity the storage layer sets when git has none.
_FALLBACK_IDENTITY = ("Athenaeum", "athenaeum@localhost")

#: Files init writes get ordinary permissions: ``0666`` before the umask, so
#: ``0644`` under the usual ``022``, as they had before init went through the
#: storage layer (operator ruling on athenaeum#3473). Other writers keep ``0600``.
_FILE_MODES = {"pages": 0o666, "raw": 0o666, "config": 0o666, "state": 0o666}


def _git_failure(exc: HistoryUnavailable) -> SystemExit:
    """The short message for a git step that failed; the rollback has already run."""
    if exc.identity_fallback_tried:
        return SystemExit(
            "Git could not create the initial commit even after setting "
            "a repo-local identity. Nothing was left behind; fix git "
            "and retry: athenaeum init"
        )
    if exc.reason == _GIT_MISSING_MESSAGE:
        return SystemExit(exc.reason)
    return SystemExit(f"athenaeum init: {exc.reason}")


def _dir_ref(subdir: str) -> Ref:
    """The storage reference of one of :data:`_SUBDIRS`."""
    from athenaeum.storage import Ref

    if subdir == "raw":
        return Ref("raw", "")
    if subdir.startswith("raw/"):
        return Ref("raw", subdir.removeprefix("raw/"))
    if subdir == "wiki":
        return Ref("pages", "")
    return Ref("config", subdir)  # wiki/_schema: operator-owned policy


def _put(store: StorageFacade, ref: Ref, data: bytes, *, overwrite: bool = False) -> Ref | None:
    """Write *data* at *ref* through *store*; ``None`` when a file there was kept."""
    from athenaeum.storage import ANY, ConflictError

    try:
        store.put(ref, data, expect=ANY if overwrite else None)
    except ConflictError:
        return None
    return ref


def _rollback(store: StorageFacade, undo: list[Callable[[], object]]) -> None:
    """Remove only what this call created, newest first; never pre-existing content.

    The repository goes first (it makes the root non-empty), then each file and
    each directory (a directory only when empty), then the root and the ancestors
    the open created. Best effort: the failure being reported is never masked.
    """
    from athenaeum.storage import DEFAULT_ADAPTER_NAME

    steps: list[Callable[[], object]] = []
    if store.init_result(DEFAULT_ADAPTER_NAME) is not None:
        steps.append(store.history(DEFAULT_ADAPTER_NAME).discard_created_repository)
    steps.extend(reversed(undo))
    steps.append(store.discard_created_root)
    for step in steps:
        with contextlib.suppress(Exception):
            step()


_DEFAULT_CONFIG_CONTENT = """\
# Athenaeum sidecar configuration
# See https://github.com/Kromatic-Innovation/athenaeum for docs.

# Toggle per-turn auto-recall (UserPromptSubmit hook).
# When false, the hook exits immediately — recall is only via explicit MCP tool calls.
auto_recall: true

# Search backend for recall queries: "vector" (hybrid semantic + FTS5, the
# default) or "fts5" (keyword only, the opt-out).
# vector: Chromadb with local embeddings, fused with FTS5 via reciprocal-rank
#   fusion (recall.hybrid, default on). Requires: pip install athenaeum[vector]
#   -- a default install without it degrades to fts5 (both for recall
#   queries and for `reindex`/`session-end`) with one logged warning, no
#   traceback.
# fts5: SQLite FTS5 with BM25 ranking and porter stemming. No extra
#   dependencies. Set search_backend: fts5 to opt out of vector.
search_backend: vector

# Vector backend settings (used when search_backend: vector, or as the
# fallback-warning message's install hint when chromadb is missing)
# vector:
#   provider: chromadb
#   collection: wiki

# Reads are decided by the `access:` policy block (see
# docs/guides/access-migration.md). The old `serve.audience` pin is gone;
# `athenaeum access migrate` turns an existing one into a policy.

# Intake screening at remember() time (issue athenaeum#320). The write-side complement
# to athenaeum#312's read-time scoping: classifies sensitive raw intake and stamps a
# read-time `access:` label BEFORE the append-only write, so recall never
# surfaces regulated content to a restricted caller. UNSET / empty = no
# screening (existing installs unchanged). This first slice screens `medical`
# only. Action values: `label_restrict` (store but stamp `access:`, default
# `personal`), `off` (skip). `drop` is reserved for future pure-secret
# categories and is rejected as a config error here (medical is label-first,
# never dropped). Per-category action precedence:
# ATHENAEUM_SCREEN_MEDICAL env > this file > default (off).
# screening:
#   medical:
#     action: label_restrict   # label_restrict | off   (default: off)
#     access: personal         # access level stamped when action=label_restrict

# Dimension registry (issue athenaeum#714). Athenaeum ships the six KERNEL
# dimensions (recorded-time, observed-time, valid-time, scope, subject,
# memory-class) unconditionally — they need no config. `dimensions:` here
# declares ADDITIONAL, deployment-specific axes on top; UNSET = kernel-only
# (existing installs unchanged). See docs/reference/configuration.md's "Dimension
# registry" section for the full field reference.
# dimensions:
#   - name: engagement          # kebab-case, unique; must not collide with a
#                                # kernel dimension name
#     kind: identity             # interval | hierarchy | enum | identity
#     null_means: unknown        # universal | unknown
#     separates: true            # separator (may yield DISTINCT) vs sequencer
#     applies_to:                # selector bounding which claims carry this
#       memory_class: [entity]   # axis; {} / omitted = applies to every claim
#     state: backfill            # backfill | enforced | retired
#     origin: operator           # builtin | operator | proposed:<id>
#     since: 2026-08-01

# Workspace owner identity (issue athenaeum#263). Designates the single canonical
# person this knowledge base belongs to so the librarian keeps the owner a
# singleton instead of fragmenting across commit-authorship / footnote
# fragments and a parallel ``user_*`` alias family. ENTIRELY OPTIONAL — when
# unset, every owner-aware behavior (person auto-bind, owner dedup join keys,
# ``user_*`` reference routing) is inert. Set no personal identity in source;
# only the operator's athenaeum.yaml carries it.
#   uid: canonical owner person UID. Owner fragments auto-bind (merge) into
#     this page rather than persisting standalone.
#   google_contact: owner Google contact id; two person pages sharing it are
#     treated as duplicates.
#   aliases: optional name/handle aliases (display names, git author emails,
#     ``user_*`` handles). Pages whose name/handle/process-context author
#     matches an alias auto-bind to the owner. The ``user_*`` namespace is
#     always treated as an owner alias when an owner is configured. Name
#     aliases must be FULL names (>=2 tokens) — a single-token alias is
#     ignored for name matching so it cannot absorb every same-named stranger.
#   emails: optional list of the owner's OWN mailbox addresses. NOT a match
#     signal — it is an exclusion list. The person merge refuses to union one
#     of these onto a page that is not the owner's, so a contaminated import
#     fragment cannot attribute the operator's mailbox to an unrelated
#     contact (issue athenaeum#1739).
#   bridge_memory_types: auto-memory ``memory_type`` values whose notes are
#     also routed to the owner's page (default ["user"]; [] disables). A
#     routed note is bridged into the entity tier once per content and only
#     the owner's page can be edited from it. Needs ``uid``.
# owner:
#   uid: <owner-person-uid>
#   google_contact: people/<google-contact-id>
#   aliases:
#     - <your_user_handle>
#     - <Your Name>
#   emails:
#     - <you@example.com>

# Person dedup join keys (issue athenaeum#269). `dedupe persons` always compares the
# generic ``google_contact`` field. Operators whose contacts carry the
# same Google contact id under additional namespace-specific field names
# can list those EXTRA field names here: --find then compares each with the same
# field on other pages, and the merge keeps them.
# Unset = dedup on ``google_contact`` only. Keep no personal contact
# namespace literal in source; only the operator's athenaeum.yaml carries it.
# dedupe:
#   google_contact_keys:
#     - google_contact_<namespace>

# Recall configuration.
# extra_intake_roots: additional directories (resolved relative to the
# knowledge root, or absolute) that the index build will scan recursively alongside
# wiki/. Intended for agent-written raw memory trees. An absolute entry must be an
# existing directory, or loading this file fails; it is read through the store, read
# only. Set to [] to
# disable and restrict recall to the compiled wiki only.
# recall:
#   extra_intake_roots:
#     - raw/auto-memory

# Librarian pipeline configuration.
# cluster_threshold: cosine cutoff for auto-memory clustering (C2,
#   issue athenaeum#196). Higher = tighter clusters; 0.55 is tuned against the
#   near-duplicate clustering fixture.
# cluster_output: canonical JSONL output path (relative to knowledge
#   root). Each run also writes a timestamped sibling and atomically
#   replaces this path.
# rotation_retention: number of timestamped cluster-report rotations to
#   keep; older ones are pruned after each run (issue athenaeum#311). Rotations are
#   debugging artifacts, not recovery-critical (recovery is git-based).
#   Precedence: ATHENAEUM_ROTATION_RETENTION env, then this key, then 30.
#   0 (or negative) disables pruning (keep all).
# max_files: per-run intake batch size — stop after processing this many
#   raw files (issue athenaeum#232). Precedence: --max-files CLI flag, then
#   ATHENAEUM_MAX_FILES env, then this key, then 50.
# batch_mode: submit tier-2/tier-3 LLM calls via the Anthropic Messages
#   Batch API at a 50% token discount (issue athenaeum#236). Latency-tolerant:
#   most batches finish within an hour, 24h worst case — intended for the
#   nightly run. Precedence: --batch-mode CLI flag, then
#   ATHENAEUM_BATCH_MODE env, then this key, then off.
# batch: PER-KNOB batch selection (issue athenaeum#1175), under this
#   `librarian:` parent — deliberately NOT a new `llm.batch`, because batch
#   is a property of how the librarian RUN is executed, not of the LLM
#   routing layer, and it must fall back to `librarian.batch_mode`.
#     librarian:
#       batch:
#         classify: false
#         write: true
#   Only `classify` and `write` are ever batched. An absent knob key falls
#   back to the resolved `batch_mode`, so a config that sets only
#   `batch_mode` is unchanged. A knob set here turns the run into a batch run
#   even when `batch_mode` is off — but `--no-batch-mode` remains a hard off
#   that no yaml key can defeat. Setting a NON-batchable knob to true is a
#   config error (the run refuses), not a silent no-op.
# retire: move-then-retire of raw auto-memory (issue athenaeum#261). DEFAULT ON.
#   When on, `athenaeum run` MOVES non-contradictory raw/auto-memory facts
#   into their wiki entry and `git rm`s the raw (recovery is git-only).
#   Set false to disable; the --no-retire CLI flag overrides to off. See
#   README "Data lifecycle & upgrade impact".
# ephemeral_scopes: glob patterns (matched against the auto-memory scope
#   DIRECTORY NAME) for inherently-throwaway operational scopes whose
#   intake must NEVER become a durable wiki/auto-*.md page (issue athenaeum#278).
#   A raw file in a matching scope -- or one carrying an explicit
#   `ephemeral: true` frontmatter flag -- is dropped before clustering.
#   Setting this key REPLACES the built-in defaults
#   (*hestia-routine*, *var-folders*, *private-tmp*, *-cctest-*); an empty
#   list disables scope-based dropping. Same set drives `athenaeum
#   auto-memory prune`.
# operational_markers: optional lower-cased content substrings for
#   operational families (issue athenaeum#278). CONSERVATIVE: the classifier drops
#   an intake on markers ONLY when >= 2 distinct markers are present, so a
#   single incidental word never clobbers a legit note. DEFAULT-EMPTY.
#   Markers are SUBSTRING-matched: avoid <=3-char markers (e.g. "ci" would
#   match "decision"/"specific") -- prefer distinctive multi-word phrases.
# min_cluster_cohesion: cohesion floor that suppresses low-cohesion
#   cross-scope OVER-CLUSTERS (issue athenaeum#278). A cluster whose
#   cluster_centroid_score (mean intra-cluster cosine) is strictly below
#   this value AND which spans >= min_cluster_cohesion_scopes distinct
#   origin scopes is NOT materialized into wiki/auto-*.md; its raw members
#   stay in place (not retired) for a coherent cluster to absorb later.
#   DEFAULT 0.0 (OFF) -- the ~0.47 gap that separates over-clusters
#   (<=0.46) from coherent pages (>=0.5) is corpus-specific, so a baked-in
#   floor could mis-suppress on a different corpus. Recommended opt-in for
#   the reference corpus: 0.47.
# min_cluster_cohesion_scopes: minimum distinct origin_scopes a cluster
#   must span for the cohesion floor to apply (issue athenaeum#278). DEFAULT 4 --
#   observed over-clusters span 8-17 scopes, legitimate pages 1-3, so 4
#   sits in the clean margin and a low-cohesion single-/few-scope cluster
#   is never suppressed.
# max_merge_sources: merge-PROPOSAL fan-in cap (athenaeum#400, tightened athenaeum#421).
#   A propose_merge folding more than this many sources is suppressed before
#   it reaches wiki/_pending_merges.md (a merge proposal is a pairwise /
#   small-group refinement, not a mega-fold). DEFAULT 5 (active); env
#   ATHENAEUM_MAX_MERGE_SOURCES > this key > default; 0/negative disables.
# min_merge_confidence: optional merge-PROPOSAL resolver-confidence floor
#   (athenaeum#400). DEFAULT 0.0 (OFF); opt-in. env ATHENAEUM_MIN_MERGE_CONFIDENCE >
#   this key > default.
# wiki_dedupe_min_confidence: pair-cosine floor for wiki-dedupe `duplicate`
#   proposals (athenaeum#2080). DEFAULT 0.75. A duplicate verdict whose pair
#   cosine is below it is archived (`below_confidence_floor` in the dedupe
#   attribution snapshot) instead of queued. 0 disables. env
#   ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE > this key > default.
# page_warn_bytes: DEPRECATED (athenaeum#2536). Soft byte threshold for the
#   oversized-page bucketing the nightly run logs (athenaeum#310). Warn-only --
#   nothing is blocked or modified. `athenaeum status` no longer reports it
#   (athenaeum#3378). Precedence: ATHENAEUM_PAGE_WARN_BYTES env, then this
#   key, then 8192. Superseded by page_size_threshold_chars, which the split
#   machinery itself acts on; read the page-recompile backlog block in
#   `athenaeum status` instead.
# page_flag_bytes: DEPRECATED (athenaeum#2536). Louder byte threshold above
#   which a page is logged as a non-fatal WARNING during `athenaeum run`
#   (athenaeum#310) and reported by `athenaeum correct-notes`. Still warn-only
#   (the tier-3 merge body cap is separate and unchanged). Precedence:
#   ATHENAEUM_PAGE_FLAG_BYTES env, then this key, then 16384. Superseded by
#   oversize_hard_ceiling_chars; see page_warn_bytes.
# drain_warn_days: backlog-drain ETA threshold in days (issue athenaeum#470). At the
#   end of any run that leaves raw intake undrained (and in `athenaeum
#   status`), the advisor projects time-to-drain from OBSERVED throughput
#   (the athenaeum#378 spend ledger) and emits a WARNING naming the `athenaeum drain`
#   remedy only when the projection EXCEEDS this many days; below it stays
#   silent. Precedence: this key, then 3. bool/non-positive fall through.
# name_collision_automerge: auto-merge the UNAMBIGUOUS subset of collisions
#   the nightly name-collision scan finds (issue athenaeum#1170). DEFAULT FALSE, deliberately --
#   issue athenaeum#1170 was split from the one-time destructive repair sweep
#   over collisions ALREADY PRESENT in the operator's live corpus (issue
#   athenaeum#1246, ~operator-gated and blocked by this issue); shipping
#   auto-merge on by default would make the very next nightly run perform
#   that unattended sweep, defeating the split. An operator who sets this
#   true gets auto-merge of the unambiguous subset only -- an ambiguous
#   collision always queues for human review regardless -- and every
#   auto-merge is reversible via git by construction. See
#   resolve_name_collision_automerge_enabled. bool values only; anything
#   else falls through to false.
# librarian:
#   cluster_threshold: 0.55
#   cluster_output: raw/_librarian-clusters.jsonl
#   rotation_retention: 30
#   max_files: 50
#   batch_mode: false
#   batch:
#     classify: false
#     write: false
#   retire: true
#   live_session_guard: true
#   live_session_guard_quiet_window_seconds: 1800
#   ephemeral_scopes:
#     - "*hestia-routine*"
#     - "*var-folders*"
#     - "*private-tmp*"
#     - "*-cctest-*"
#   operational_markers: []
#   min_cluster_cohesion: 0.0
#   min_cluster_cohesion_scopes: 4
#   max_merge_sources: 5
#   min_merge_confidence: 0.0
#   unmarked_sentence_max_ratio: 0.5
#   page_warn_bytes: 8192
#   page_flag_bytes: 16384
#   drain_warn_days: 3
#   name_collision_automerge: false

# LLM provider selection (issue athenaeum#330). Chooses the backend the librarian
# compile path (tiers, contradiction detector, resolver) talks to.
#   api (default): the Anthropic SDK. Requires ANTHROPIC_API_KEY; params
#     (incl. prompt caching and the Batch API) pass through unchanged.
#   claude-cli: the operator's ambient Claude Code SUBSCRIPTION login, via
#     `claude -p --system-prompt ... --output-format json`. No API key and no
#     credential handling (same ambient-auth stance as the git-push path).
#     cache_control is stripped; batch mode is NOT supported (loud error);
#     token counts are recorded but estimated_cost_usd reports $0
#     (subscription-covered). Precedence: env ATHENAEUM_LLM_PROVIDER > this
#     key > api. See docs/reference/configuration.md "LLM provider selection".
# llm:
#   provider: api

# Model selection (issue athenaeum#232). Per knob: env var wins over the yaml key,
# which wins over the built-in default. Values are free-form model id
# strings passed to the Anthropic SDK.
# classify: Tier-2 classifier + C4 contradiction detector
#   (env: ATHENAEUM_CLASSIFY_MODEL).
# write: Tier-3 writer (env: ATHENAEUM_WRITE_MODEL).
# topic: recall query-topic extraction (env: ATHENAEUM_TOPIC_MODEL).
# resolve: contradiction resolver (env: ATHENAEUM_RESOLVE_MODEL).
# models:
#   classify: claude-haiku-4-5-20251001
#   write: claude-sonnet-5
#   topic: claude-haiku-4-5-20251001
#   resolve: claude-opus-5

# Per-MTok pricing table (issue athenaeum#783). UNLIKE the sections above, this
# block is ACTIVE (not commented out): athenaeum.yaml is the authoritative
# source for model pricing, and an unpriced model a run resolves to is a
# LOUD startup failure (exits non-zero, naming the model and this key) rather
# than a silent fall-through to the blended average — so a fresh install must
# ship priced correctly out of the box. Seeded here from the current
# athenaeum.models._MODEL_RATES_USD_PER_MTOK table (edit that constant, not
# this file, when a vendor price changes — this block is regenerated by
# write_default_config() from that single update site, never hand-copied).
# Each entry is ``<model-id-prefix>: [input_usd_per_mtok, output_usd_per_mtok]``,
# matched by LONGEST prefix so a dated id (e.g. claude-haiku-4-5-20251001)
# resolves to the right family. Schema contract: ONE rate per prefix, no mode
# dimension — a time-boxed promo rate or a per-request-mode rate (e.g.
# Opus 5 "fast" mode) cannot be expressed here by design; both are out of
# scope for athenaeum#783. Malformed entries (wrong arity, non-numeric, negative) warn
# and are ignored, same as every other yaml knob.
{{PRICING_YAML_BLOCK}}

# API spending limits (issue athenaeum#3372). A run stops when its estimated
# cost reaches max_usd_per_run, or when today's total reaches max_usd_per_day
# (the per-day limit needs the spend ledger, which is on by default). These
# are the shipped defaults; raise them if a first large import needs more.
# Set a key to null for no limit (ATHENAEUM_SPEND_MAX_USD_PER_RUN / _PER_DAY
# accept the word none or null in the environment).
spend:
  max_usd_per_run: 10.0
  max_usd_per_day: 20.0

# Opus-backed resolver caps (issue athenaeum#126).
# resolve_max_per_run: cap on resolver calls per ingest. Surplus contradictions
#   are escalated without a proposal (degraded mode). Default raised from
#   50 to 250 in issue athenaeum#187. Env override: ATHENAEUM_RESOLVE_MAX_PER_RUN.
# contradiction:
#   resolve_max_per_run: 250  # raised from 50 in athenaeum#187

# Contradiction resolver (issue athenaeum#126). See docs/design/auto-resolve.md for the
# full knob set (auto_apply, auto_apply_threshold, full_body_token_cap). The
# model used to propose a winner once Haiku flags a contradiction reads
# ``models.resolve`` (see the model block above); env override:
# ATHENAEUM_RESOLVE_MODEL.

# Pluggable storage-surface layer (issue athenaeum#429). Maps each entity class (the
# wiki frontmatter `type`) onto a STORAGE ADAPTER — a backing store + a corpus
# policy (embedded / recallable / merge_eligible). UNSET = every class uses the
# built-in `wiki-markdown-embedded` surface (the flat wiki/, full corpus
# participation) — byte-identical to pre-athenaeum#429 behavior. Two adapters ship built
# in and need no definition here: `wiki-markdown-embedded` (default) and
# `excluded` (a surface OUTSIDE wiki/, no embed/recall/merge — what athenaeum#427's PII
# surface consumes). Adding a surface is config + a mapping, no core change.
# NOTE: this is a STORAGE-surface adapter, NOT the source→raw-intake adapter of
# docs/extending/adapter-contract.md — different concept, opposite ends of the pipeline.
#
#   adapters:                      # custom adapters (built-ins are implicit)
#     contacts-excluded:
#       backing_store: markdown    # required
#       surface_root: contacts     # required; relative to knowledge root,
#                                  #   or absolute. Keep OUTSIDE wiki/ to be
#                                  #   excluded by construction.
#       corpus_policy:             # each key FAILS CLOSED (omitted => false)
#         embedded: false
#         recallable: false
#         merge_eligible: false
#   mapping:                       # entity `type` -> adapter name
#     pii: excluded                # route the pii class to the built-in surface.
#                                  #   It is not indexed or recalled, but it is inside
#                                  #   the store: athenaeum's files there, with the key to
#                                  #   hashed contact values, are committed and pushed. To
#                                  #   keep them out of this repository, name an adapter
#                                  #   with an absolute surface_root somewhere else.
#   # routes: nothing is routed unless a rule says so. One rule per page type
#   # (or per page type + fields, or per sensitivity class); `to` is ONE location.
#   # A field rule's target must be a location marked `sensitive: true`.
#   #   routes:
#   #     - page_type: person            # fields omitted = the whole page type
#   #       to: [shared-notes]
#   #     - page_type: person
#   #       fields: [email, phone]       # these fields only, kept in a vault
#   #       to: [contacts-vault]
#   #     - sensitivity_class: secret    # where free-text values of this class go
#   #       to: [contacts-vault]
# storage:
#   history: git                   # git (default) | none: plain files, no repository
#                                  #   (`athenaeum init --no-history`); no restore point,
#                                  #   no undo, no history-based commands
#   git:
#     hooks_and_signing: false     # false (default): athenaeum's own git commands run with
#                                  #   hooks and commit/tag signing off; true: your own git
#                                  #   hooks and signing configuration applies
#   intake_roots:                  # outside folders a symlink under raw/ may lead to. Read
#     - link: raw/auto-memory/my-project   # only. Every other symlinked folder is refused.
#       target: /path/to/project/memory    # The first `athenaeum run` records the links it
#                                  #   finds, once; after that only listed ones are read
#                                  #   (`athenaeum doctor` names any that are not listed).
#   mapping:
#     pii: excluded                # files there are committed and pushed with the store

# Authority manifest (issue athenaeum#426). Maps authoritative LIVE sources (skill
# files, code paths, config) to the topics/slugs they own, so a memory that
# merely duplicates content a live source already owns can be detected and
# converted to a one-line pointer stub instead of persisting a full copy.
# Precedence: ATHENAEUM_AUTHORITY_MANIFEST env > this key > default
# `<knowledge_root>/authority-manifest.yaml`. See docs/extending/authority-manifest.md
# and `athenaeum authority --help`.
# librarian:
#   authority_manifest_path: authority-manifest.yaml
"""


def _render_pricing_yaml_block() -> str:
    """Render the code-default rate table as an active ``pricing:`` yaml
    block (issue athenaeum#783), for :func:`write_default_config`.

    Generated from :func:`athenaeum.models.default_model_rates` — the SAME
    literal a maintainer edits when a vendor price changes — never a
    hand-copied second list, so ``_DEFAULT_CONFIG_CONTENT``'s static
    surrounding prose stays the only thing anyone edits by hand.
    """
    lines = ["pricing:"]
    for prefix, (input_rate, output_rate) in default_model_rates().items():
        lines.append(f"  {prefix}: [{input_rate}, {output_rate}]")
    return "\n".join(lines)


def default_llm_provider_for_new_config() -> str:
    """One-time decision for a BRAND-NEW ``athenaeum.yaml`` (issue athenaeum#2367):
    which ``llm.provider`` a freshly-created config should select.

    Called ONLY by :func:`write_default_config`, at the moment a knowledge
    root is first scaffolded. An EXISTING config is never consulted by this
    function and never rewritten by its caller (``write_default_config``'s
    own ``config_path.exists()`` guard, unchanged) — every subsequent read
    of ``llm.provider`` goes through :func:`athenaeum.provider.resolve_provider`
    as always, which this function does not touch or duplicate.

    Deliberately NOT named ``resolve_*``: it reads no yaml key (there is no
    config file yet to read), so it would read as a dead-literal resolver to
    ``tests/test_config_resolver_parity_generic.py``'s generic enumeration —
    this is a one-time default-content DECISION, not a knob resolution.

    ``ANTHROPIC_API_KEY`` set -> ``"api"`` (today's default, unchanged — the
    2026-11-05 athenaeum#2307 ruling only changes the KEYLESS case). Unset AND
    a usable ``claude`` binary is already on ``PATH`` -> ``"claude-cli"``, so
    a brand-new user's first ``remember``/``recall`` works with zero setup.
    Neither a key nor a usable binary -> ``"api"`` (unchanged); ``athenaeum
    init`` and ``athenaeum doctor`` name the missing credential and its fix
    instead of this function raising or guessing (athenaeum#2367 AC5).

    The binary-presence check below DUPLICATES
    :func:`athenaeum.provider.preflight_provider`'s ``"claude-cli"`` branch
    byte-for-byte on purpose, rather than importing and calling it.
    ``local.which`` (``shutil.which`` / ``os.path.exists``) is a plain lookup
    either copy makes directly, so both read the SAME live state — there is no
    drift risk the way a cached/memoized value would carry one.
    """
    from athenaeum.storage import local

    if os.environ.get("ANTHROPIC_API_KEY"):
        return "api"
    binary = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
    if local.which(binary) is not None:
        return "claude-cli"
    return "api"


def write_default_config(knowledge_dir: Path, *, history: str = "git") -> Path:
    """Write the default config file if it doesn't exist. Returns the path.

    ``history="none"`` (``athenaeum init --no-history``, athenaeum#3160) also
    writes an active ``storage.history: none`` block into the file it creates.
    An existing file is never touched, except the minimal marker a store opening writes
    (:data:`athenaeum.storage.local.STORE_MARKER_CONFIG`), which is replaced.
    """
    from athenaeum.storage import local

    config_path = knowledge_dir / "athenaeum.yaml"
    if not local.probe(knowledge_dir).is_dir:
        # ``write_config`` creates missing parents; this function never has
        # (it used ``Path.write_text``), so a missing root still fails loudly.
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(config_path))
    # The marker a store opening writes (athenaeum#3646) sets nothing: it is replaced.
    if not local.probe(config_path).exists or local.is_config_marker(knowledge_dir):
        content = _DEFAULT_CONFIG_CONTENT.replace(
            "{{PRICING_YAML_BLOCK}}", _render_pricing_yaml_block()
        )
        if default_llm_provider_for_new_config() == "claude-cli":
            # Flip the shipped-commented-out example into an ACTIVE selection
            # (issue athenaeum#2367) -- the surrounding prose block (explaining
            # both values) stays exactly as written just above this literal.
            content = content.replace(
                "# llm:\n#   provider: api",
                "llm:\n  provider: claude-cli",
            )
        if importlib.util.find_spec("chromadb") is None:
            # athenaeum#3431: no `vector` extra, so write the backend that
            # works rather than one whose first `session-end` logs a fallback
            # warning. The yaml default (and an existing file) stay `vector`.
            content = content.replace(
                "\nsearch_backend: vector\n",
                "\n# Written as fts5 because the `vector` extra (chromadb) was not installed\n"
                "# when this file was created. After `pip install athenaeum[vector]`,\n"
                "# change it to `vector` for semantic search.\n"
                "search_backend: fts5\n",
                1,
            )
        if history == "none":
            content = content.rstrip("\n") + "\n\nstorage:\n  history: none\n"
        local.write_config(knowledge_dir, content)
    return config_path


def init_knowledge_dir(path: Path, *, history: str = "git") -> Path:
    """Create and initialize a knowledge directory at *path*.

    The function is **idempotent**: calling it twice on the same directory
    will not overwrite existing files or lose data.

    If git has no identity, a repo-local ``user.name``/``user.email`` is set on
    the new knowledge repo only (never ``--global``) and a notice is printed to
    stderr. If init fails for any reason, everything this call created is
    removed (a pre-existing directory's content is never touched), so a retry
    starts clean.

    ``history="none"`` (``athenaeum init --no-history``, athenaeum#3160) writes
    ``storage.history: none`` into the new configuration and creates no
    repository: no git command runs at all.

    Returns the resolved *path* for convenience.
    """
    from athenaeum.storage import (
        HistoryUnavailable,
        local,
        open_facade,
        require_usable_config_file,
    )

    path = local.probe(path.expanduser()).resolved
    if local.probe(path).is_dir:
        # refused before anything is made, such as a repository (athenaeum#4552)
        require_usable_config_file(path)
    try:
        # Opening creates the root and, under history=git, an empty repository when
        # there is none. A failure here (no git binary) has already been undone.
        store = open_facade(
            None if history == "git" else {"storage": {"history": "none"}},
            path,
            create=True,
            create_surfaces=False,
            namespace_modes=_FILE_MODES,
        )
    except HistoryUnavailable as exc:
        raise _git_failure(exc) from exc
    undo: list[Callable[[], object]] = []
    try:
        _scaffold(store, path, undo, history=history)
    except BaseException as exc:
        _rollback(store, undo)
        if isinstance(exc, HistoryUnavailable):
            raise _git_failure(exc) from exc
        raise
    return path


def _scaffold(
    store: StorageFacade,
    path: Path,
    undo: list[Callable[[], object]],
    *,
    history: str = "git",
) -> None:
    """Do the init work, appending the undo of everything this call creates to *undo*."""
    from athenaeum.storage import DEFAULT_ADAPTER_NAME, local

    # 1. Create directory tree (parents come first in _SUBDIRS)
    for subdir in _SUBDIRS:
        ref = _dir_ref(subdir)
        if store.ensure_dir(ref):
            undo.append(partial(store.remove_empty_dir, ref))

    # 2. Copy bundled schema files, 3. create master index (skip if already present).
    # Named by the store's namespaces, not by path (athenaeum#3919): the schema files
    # are config under ``wiki/_schema/``, the master index is state.
    scaffold = [
        (store.config.ref(f"wiki/_schema/{fname}"), local.resource("athenaeum.schema", fname))
        for fname in _SCHEMA_FILES
    ]
    scaffold.append((store.state.ref("_index.md"), _INDEX_CONTENT.encode("utf-8")))
    for target, data in scaffold:
        written = _put(store, target, data)
        if written is not None:
            undo.append(partial(store.delete, written))

    # 4. Create default config (skip if already present)
    config_file = path / "athenaeum.yaml"
    if not local.probe(config_file).exists or local.is_config_marker(path):
        # Opening the store wrote its marker (athenaeum#3646); the default replaces it,
        # and a failed init takes the file away with the rest of what it made.
        undo.append(partial(store.delete, store.config.ref(config_file.name)))
    write_default_config(path, history=history)

    # 5. Make the initial commit, only in a repository this call created (none
    # under history=none). Hooks are off for it (athenaeum#2901): a global
    # ``core.hooksPath`` commit hook (e.g. a protected-branch guard) would
    # otherwise abort the seed commit of a repo the user has just created.
    opened = store.init_result(DEFAULT_ADAPTER_NAME)
    if opened is None or not opened.created:
        return
    seeded = store.history(DEFAULT_ADAPTER_NAME).seed(_SEED_MESSAGE)
    if seeded is not None and seeded.identity_fallback:
        # No git identity anywhere: a REPO-LOCAL one was set on this new repo
        # only, so a fresh machine needs no unlisted prerequisite.
        name, email = _FALLBACK_IDENTITY
        print(
            "No git identity is configured, so a repo-local one was set on "
            f"the knowledge repo only ({name} <{email}>). Change it with:\n"
            f"  git -C {path} config user.name 'Your Name'\n"
            f"  git -C {path} config user.email 'you@example.com'",
            file=sys.stderr,
        )


def _owning_store(dest: Path) -> StorageFacade | None:
    """A facade over the open store location *dest* is inside, or ``None`` outside any.

    A store's files are written only through its facade, so a destination inside
    one (``<knowledge_root>/templates`` right after ``athenaeum init``) needs it.
    """
    from athenaeum.storage import load_config, local, open_facade

    roots = [root for root in local.store_locations() if dest.is_relative_to(root)]
    if not roots:
        return None
    root = min(roots, key=lambda r: len(r.parts))  # a surface root sits inside its store
    return open_facade(load_config(root), root, namespace_modes=_FILE_MODES)


def _refuse_unaddressable(store: StorageFacade, dest: Path, names: list[str], what: str) -> None:
    """Exit with one line when *store* has no namespace for the files *names* under *dest*.

    Such a directory (``<knowledge_root>/my-templates``, ``<knowledge_root>/.git/x``)
    is inside the store but nothing in it is the store's to write.
    """
    from athenaeum.storage import owns_path

    if not all(owns_path(store, dest / fname) for fname in names):
        raise SystemExit(
            f"athenaeum init: {what} destination must be outside the knowledge directory "
            f"or under its templates/ or rules/ directory: {dest}"
        )


def check_copy_destination(
    dest: Path,
    knowledge_dir: Path,
    *,
    what: str = "templates",
) -> None:
    """Refuse a templates or rules destination the knowledge directory cannot hold.

    For a caller to run BEFORE :func:`init_knowledge_dir`: nothing is read from or
    written to disk, so a refused destination leaves nothing behind. *knowledge_dir* is
    the folder ``init`` is about to make a store of, so it is a folder and not a store
    (athenaeum#3919): no store exists over it yet. A destination outside it is always
    accepted. *what* names the destination in the message (``"templates"`` or
    ``"rules"``).
    """
    from athenaeum.storage import local, open_facade

    root = local.probe(Path(knowledge_dir).expanduser()).resolved
    dest = local.probe(dest.expanduser()).resolved
    if not dest.is_relative_to(root):
        return
    names = _RULE_EXAMPLE_FILES if what == "rules" else _TEMPLATE_FILES
    _refuse_unaddressable(open_facade(None, root), dest, names, what)


def _copy_bundled(
    package: str, names: list[str], dest: Path, *, force: bool, what: str
) -> tuple[list[str], list[str]]:
    """Copy the resources *names* of *package* into *dest*: ``(written, skipped)``."""
    from athenaeum.storage import local, place_file

    dest = local.probe(dest.expanduser()).resolved
    store = _owning_store(dest)
    if store is not None:
        _refuse_unaddressable(store, dest, names, what)  # before anything is written
    written: list[str] = []
    skipped: list[str] = []
    for fname in names:
        data = local.resource(package, fname)
        placed = place_file(dest / fname, data, overwrite=force, store=store) == "written"
        (written if placed else skipped).append(fname)
    return written, skipped


def copy_templates(dest: Path, *, force: bool = False) -> tuple[list[str], list[str]]:
    """Copy bundled entity templates into *dest*.

    Returns ``(written, skipped)`` lists of filenames. Without ``force``,
    pre-existing destination files are skipped (not overwritten). With
    ``force``, existing files are overwritten. A *dest* inside an open knowledge
    directory that is not one of its own directories (``templates/``, ``rules/``)
    is refused with a one-line ``SystemExit`` before anything is copied.
    """
    return _copy_bundled(
        "athenaeum.templates", _TEMPLATE_FILES, dest, force=force, what="templates"
    )


def copy_example_rules(dest: Path, *, force: bool = False) -> tuple[list[str], list[str]]:
    """Copy bundled EXAMPLE shape rules into *dest* (issue athenaeum#901).

    Returns ``(written, skipped)`` lists of filenames. Without ``force``,
    pre-existing destination files are skipped (not overwritten). With
    ``force``, existing files are overwritten. Mirrors :func:`copy_templates`
    exactly — same opt-in-copy shape, same idempotence contract. Every
    copied example ships ``mode: observe`` (`docs/design/shape-rules.md` §5); this
    function only copies bytes, it never activates anything.
    """
    return _copy_bundled(
        "athenaeum.rule_examples", _RULE_EXAMPLE_FILES, dest, force=force, what="rules"
    )
