# SPDX-License-Identifier: Apache-2.0
"""Wiki-page dedup pass (issues athenaeum#290, athenaeum#715) — L4 domain/pipeline.

Contract: clusters already-COMPILED wiki pages (not raw intake) against
each other and, for every candidate PAIR inside a cluster, runs the
five-verdict comparator (:mod:`athenaeum.comparator`) and enacts whatever
it decides via :func:`athenaeum.auto_apply.enact_verdict_effect` — a
``duplicate`` verdict writes fold EVIDENCE and queues it for a human
(never a merged body, see :mod:`athenaeum.verdict_effects`'s docstring),
UNLESS it is AUTHORIZED to auto-apply (issue athenaeum#716 —
``librarian.reversible_verdict_auto_apply_enabled`` on, plus a fresh
verdict-ledger basis), in which case the fold actually executes through
:mod:`athenaeum.merge_resolution`'s real fold machinery — see
:mod:`athenaeum.auto_apply`'s own docstring for the composition and why
neither :mod:`athenaeum.verdict_effects` nor :mod:`athenaeum.merge_resolution`
imports the other. ``specialization`` writes ``refines:``, ``contradiction``
routes to supersession-or-queue, ``underdetermined``/``distinct`` are
ledger-only. Factoring rule: this module owns the WIKI-VS-WIKI clustering
pass only — it deliberately does NOT reimplement clustering (reuses
``clusters.cluster_auto_memory_files``) or verdict decision/enactment
(reuses ``comparator``/``auto_apply``); it is glue over those, not a third
implementation of any of them.

**Cut-over (issue athenaeum#715).** Before this issue, this module ran its OWN
duplicate-detection algorithm: the same complete-linkage clustering below,
followed by the ``merge_type_gate`` confidence/complete-linkage/mean-
similarity suppression gates, a deterministic-concatenation draft body
(``merge.synthesize_body``), and a direct write to
``wiki/_pending_merges.md`` (``pending_merges.write_pending_merge``) —
entirely independent of, and running in PARALLEL with, the five-verdict
comparator once it landed (PRs athenaeum#1128/athenaeum#1131). Issue athenaeum#715's own AC
forbids exactly that shape ("the old paths are removed, not left in
parallel"). That old algorithm is DELETED, not merely gated: clustering is
kept (candidate generation — "similarity's only job is proposing pairs"),
but everything downstream of it now runs through the comparator. The
CROSS-CLASS precheck (:func:`athenaeum.merge_type_gate.cross_class_precheck`)
is kept as a pre-comparator filter, NOT deleted with the rest of
``merge_type_gate``'s gates: the comparator's own ``MEMORY_CLASS`` kernel
dimension (:mod:`athenaeum.dimensions`) ships in ``LifecycleState.BACKFILL``,
not ``ENFORCED``, so Gate 1 does not yet consult it — until it does, this is
the only live defense against clustering a policy page with the records it
governs (the PII-hazard shape athenaeum#715's own comments call out).

The pass is always on (athenaeum#3367): there is no switch. There is
exactly one implementation (the comparator's), bounded by the run-level
call limit, the run deadline and the spend ceilings.

The C1-C4 auto-memory pipeline (:mod:`athenaeum.clusters`,
:mod:`athenaeum.merge`) only ever clusters ``raw/auto-memory/*.md`` intake
against itself. It never compares already-compiled entity-topic wiki pages
(``wiki/<slug>.md``) against EACH OTHER — so nothing catches the case where
the same recurring question gets answered by a brand-new standalone wiki
page every time instead of updating the existing one.

This module closes that gap for a narrow, deliberately-scoped page class:
``concept`` / ``reference`` / ``principle`` wiki pages (excludes person
wikis, ``_pending_*.md`` sidecars, and ``wiki/auto-*.md`` cluster outputs,
which already go through C1-C4). Already-resolved pages (``archived`` tag
or a ``superseded_by`` frontmatter key) are excluded — they don't need to
be re-flagged.

Design (see PR body for the full rationale):

- Reuses :func:`athenaeum.clusters.cluster_auto_memory_files` for the
  actual clustering — this module does NOT reimplement that logic, and
  MUST NOT grow a second copy of it (issue athenaeum#803). Formation is
  complete-linkage: single-linkage connected components are computed
  first as a cheap scoping step, then refined into complete-linkage
  cliques (issue athenaeum#681) so a weak bridging edge can no longer
  chain this wiki-page pass into a giant component either — the SAME
  formation routine the raw-source C1-C4 pass uses, intentionally shared
  rather than forked. See :mod:`athenaeum.clusters` module docstring for
  the formation algorithm itself; do not re-describe or re-derive it
  here. Each candidate wiki page is wrapped as an
  :class:`~athenaeum.models.AutoMemoryFile` (the dataclass already has
  exactly the shape clustering needs: ``path``, ``origin_scope``,
  ``name``, ``description``, ``content``) so the existing clustering
  code path runs unmodified.
- Embeddings are resolved directly via :func:`athenaeum.embedding.embed_texts`
  (the same chromadb MiniLM embedder the recall vector index uses) rather
  than through the raw-intake extra-root id-matching scheme in
  ``clusters._resolve_embeddings`` — wiki pages are indexed under a
  different id shape (bare filename, no root prefix) than
  ``raw/auto-memory`` extra-root entries, so that lookup path would never
  hit. ``cluster_auto_memory_files`` grew an ``embeddings=`` override
  (clusters.py) specifically so this precomputed-embeddings caller does
  not have to duplicate the cosine/complete-linkage code to route around
  that mismatch. When chromadb is unavailable, falls back to the same
  hashing-trick embedder ``clusters.py`` already uses for its own
  no-deps degradation path (imported, not duplicated). Issue athenaeum#1140:
  each page body is chunked (:func:`_chunk_page_text`) and its chunks'
  vectors mean-pooled (:func:`athenaeum.vecmath.mean_pool`) before
  reaching the clusterer -- see :func:`_resolve_wiki_embeddings` -- so
  chromadb's default embedder's 256-token truncation window no longer
  discards everything past a page's lede.
- Every pair within a candidate cluster (``itertools.combinations``) is
  compared independently — clustering only proposes candidates, the
  comparator decides each pair on its own, per athenaeum#715's "similarity is
  never a verdict input" rule.
- Idempotency is the ledger's: :func:`athenaeum.comparator.record_comparison`
  skips a pair whose verdict is already FRESH before spending an LLM call —
  this module does not re-derive that check.
- Issue athenaeum#1252 (residual over-clustering after athenaeum#1140):
  :func:`discover_wiki_dedupe_candidates` also honors an optional
  operator-configured body-length floor
  (:func:`athenaeum.merge_settings.resolve_wiki_dedupe_min_body_chars`, DEFAULT 0 =
  off). Rationale: athenaeum#1140's chunk-and-mean-pool fix only dilutes a
  structurally uniform lede's weight in a page's pooled vector when there
  is a SECOND chunk to average against it — a page short enough to fit in
  one :data:`_CHUNK_CHARS` chunk gets a mean-pool-of-one, a mathematical
  no-op versus the pre-athenaeum#1140 whole-page embed, so it is
  unprotected by that fix regardless of embedder quality. See the resolver's
  docstring for the corpus-level measurement (counts only, per athenaeum#1252's
  privacy requirement) that motivated this, and why it defaults OFF (no
  live re-measurement of the effect was possible in the environment that
  shipped it).

Out of scope (deliberate):

- Real-time re-clustering triggered by a single page edit (issue athenaeum#290
  scope).
- Retroactively re-clustering already ``archived``/``superseded_by`` pages.

  Issue athenaeum#716 note: applying/enacting a duplicate fold is no longer
  categorically out of scope — an AUTHORIZED fold (gate on, fresh verdict
  basis) now executes via :func:`athenaeum.auto_apply.enact_verdict_effect`.
  An unauthorized one still only ever produces evidence, never a merged
  page, exactly as before.

Layering (L4 domain/pipeline). ``wiki_dedupe.py`` imports
``athenaeum.comparator`` / ``athenaeum.auto_apply`` at module TOP level
— normal same-layer/downward dependencies; neither imports this module
back. After issue athenaeum#545 dissolved the librarian-centered named-8
coupling, ``wiki_dedupe.py`` is NOT part of any import SCC. ``librarian.py``
calls into this module only via its own deferred import (a one-way edge).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import sqlite3
import struct
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import access, spend, storage
from athenaeum.audit_settings import resolve_reasoning_tier_auditing_enabled
from athenaeum.authority import is_pointer_stub
from athenaeum.auto_apply import enact_verdict_effect
from athenaeum.cluster_comparator import (
    ClusterScreenContext,
    t1_pair_proposal_id,
    t1_rejects_pair_paths,
)
from athenaeum.clusters import (
    EMBEDDER_CHROMADB_DEFAULT,
    EMBEDDER_FALLBACK_HASHING,
    Cluster,
    PairReuse,
    _fallback_embeddings,
    cluster_auto_memory_files,
    resolve_cluster_threshold,
)
from athenaeum.comparator import (
    _CLAIMS_NOT_STATED,
    CONFLICT_UNSUBSTANTIATED,
    VERDICT_DUPLICATE,
    VERDICT_UNDERDETERMINED,
    ComparatorPage,
    backlog_rank,
    begin_content_relation_unavailable_tracking,
    flush_content_relation_unavailable_warning,
    ledger_outcome,
    page_from_path,
    pending_comparison,
    record_comparison,
)
from athenaeum.contact_patterns import (
    is_pii_flagged,
)
from athenaeum.content_hashing import content_hash
from athenaeum.embedding import default_embedder_id, embed_texts
from athenaeum.merge_settings import (
    resolve_wiki_dedupe_min_body_chars,
    resolve_wiki_dedupe_min_confidence,
)
from athenaeum.merge_type_gate import cross_class_precheck
from athenaeum.models import (
    AutoMemoryFile,
    ContentReader,
    TokenUsage,
    is_tombstone,
    parse_frontmatter,
    parse_merge_rejected_with,
    slugify,
    validity_bound_str,
)
from athenaeum.progress import PhaseHeartbeat
from athenaeum.run_settings import resolve_heartbeat_interval
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    RunLock,
    content_reader_for,
    dir_view,
    is_merge_eligible,
    load_config,
    local,
    read_file,
)
from athenaeum.store_boundary import locator_for, same_surface, surface_name_of
from athenaeum.tombstone_sources import tombstoned_sources
from athenaeum.vecmath import cosine, mean_pool
from athenaeum.verdict_effects import (
    CONFLICT_DROPPED_ACTION,
    FOLD_EVIDENCE_DIRNAME,
    queue_coordinate_batch,
)
from athenaeum.verdicts import LedgerIndex, make_pair_key

if TYPE_CHECKING:  # pragma: no cover - typing only
    from athenaeum.prior_rulings import PriorRuling
    from athenaeum.provider import LLMBackend

log = logging.getLogger(__name__)

# The page types this pass considers. Person wikis, ``wiki/auto-*.md``
# cluster outputs (already covered by C1-C4), and any other entity type
# are out of scope for the MVP (issue athenaeum#290 acceptance criteria).
DEDUPE_CANDIDATE_TYPES: frozenset[str] = frozenset(
    {"concept", "reference", "principle"}
)

# Marks a page's synthetic scope on the shared AutoMemoryFile shape —
# distinguishes wiki-page clusters from raw-intake clusters in log lines
# and cluster ids (``derive_topic_slug`` / ``cluster_id`` prefixing).
WIKI_ORIGIN_SCOPE = "wiki"

EmbeddingProvider = Callable[[list[str]], "list[list[float]] | None"]
#: A pair owed a model call: its cluster and two members.
_Owed = tuple[Any, AutoMemoryFile, AutoMemoryFile]

# Issue athenaeum#2132: the three ``reason`` tokens
# :func:`propose_wiki_page_merges` reports for its own exit, published
# through its ``out_stop`` output dict and rendered by the librarian's
# ``wiki-dedup`` run-profile entry. The two early-stop tokens deliberately
# reuse the SAME vocabulary every other budget-bounded phase already writes
# (``athenaeum.librarian._write_deferred_manifest``'s ``reason=``), so a
# consumer grepping ``reason=budget`` over ``run_summary.jsonl`` sees this
# phase alongside the rest rather than having to learn a fourth spelling.
STOP_REASON_COMPLETED = "completed"
STOP_REASON_BUDGET = "budget"
STOP_REASON_DEADLINE = "deadline"
STOP_REASON_SPEND = "spend-ceiling"  # athenaeum#4228
STOP_REASON_PROVIDER = "provider-errors"  # athenaeum#4226
#: athenaeum#4226: how many decided pairs one pass compares again because a page
#: changed. A large rewrite drains over several passes instead of all at once.
#: athenaeum#4226: pairs whose last comparison gave no verdict, taken after all
#: others and counted against this cap only.
FAILED_PAIRS_PER_PASS = 5
#: athenaeum#4226: the share of each queue, and of the pass's call and time
#: limits, spent on owed pairs before any other.
RESERVED_SHARE = 0.25
REOPEN_PAIRS_PER_PASS = 50
#: How many conflicts the model did not show get their second try in one pass.
#: That try can queue a question, so this bounds how many arrive at once.
RETRY_UNSHOWN_PAIRS_PER_PASS = 10

# Issue athenaeum#1032: one-time WARNING flag — ``_resolve_wiki_embeddings`` can be
# called many times across a run (once per ``find_wiki_page_clusters`` /
# ``run_shadow_linkage`` call); fires at most once per process so a run that
# repeatedly hits the no-chromadb path doesn't spam the log.
_WIKI_FALLBACK_WARNED = False

# Issue athenaeum#1243 (AC5 — the gate this comment used to name as open):
# athenaeum#1227's cut-over removed ``DEFAULT_WIKI_SUPPRESSIONS_FILENAME`` here,
# stranding athenaeum#1142's suppression ledger with no producer under the
# comparator path. It was RE-SITED as :mod:`athenaeum.wiki_dedupe_attribution`
# (one durable row per candidate pair examined); issue athenaeum#2468 then
# stopped that re-sited ledger too (nothing outside its own tests read it) —
# see that module's docstring for the archaeology. This pass no longer writes
# or reads an attribution snapshot of any kind.
#
# Issue athenaeum#1140 (AC1): chromadb's default ONNX MiniLM embedding function
# hard-codes ``tokenizer.enable_truncation(max_length=256)`` — content past
# that window is invisible to the embedder, and the corpus writes
# structurally uniform ledes, so truncation-exposed pages collapse into
# dense, unrelated cliques (full measurement trail in the issue). Chunking
# each page body into pieces no larger than ``_CHUNK_CHARS`` characters
# before embedding — then mean-pooling the per-chunk vectors
# (:func:`athenaeum.vecmath.mean_pool`) — lets body content past the first
# chunk reach the final vector instead of being silently discarded.
#
# ``_CHUNK_CHARS`` is a CHARACTER budget, deliberately NOT derived from the
# installed chromadb package's token-truncation constant (the issue's own
# "Not verified" section warns that constant was read from the installed
# package, not confirmed stable across chromadb versions, and this
# module's remedy should not assume it is). Measured against the live
# ``/knowledge`` corpus (issue athenaeum#1140 PR): the empirical char-length at
# which ~57% of eligible pages are exceeded (matching the issue's own 57%
# figure) is ~1,200 characters. 900 is chosen with a ~300-character margin
# below that measured boundary so a chunk is never truncated by the real
# tokenizer even if the exact 256-token constant drifts modestly across a
# chromadb upgrade — the fix degrades gracefully (a slightly-tighter
# tokenizer would still cut chunks well before their content is
# meaningfully lost) rather than silently reintroducing the defect. Not
# exposed as a config knob (issue athenaeum#1140's own guidance: "do not add a
# knob you cannot test") — this constant is a technical implementation
# detail of the chunking strategy, not a tunable policy like
# ``cluster_threshold``.
_CHUNK_CHARS = 900

#: Issue athenaeum#3399: machine-local cache of each page's pooled embedding.
#: Lives in the resolved cache dir beside the other index caches (never in the
#: knowledge repo). Bump :data:`_EMBED_CACHE_SCHEMA` to invalidate every entry
#: when the pooling or storage format changes.
#: The cache's behaviours are pinned by
#: ``tests/test_incremental_compile_cost_3399.py::TestWikiEmbeddingCache``.
WIKI_EMBED_CACHE_NAME = "wiki-dedupe-embeddings.sqlite"
_EMBED_CACHE_SCHEMA = "v1"


def _default_embedder_id(provider: Any) -> str:
    """Identity of the embedder behind *provider*, for the cache key.

    The real default is the chromadb ONNX MiniLM function, identified by the
    installed chromadb version (a model swap ships with a version bump). An
    injected provider is identified by its qualified name; a caller that needs
    something finer passes ``embedder_id`` explicitly.
    """
    if provider is embed_texts:
        return default_embedder_id()
    mod = getattr(provider, "__module__", "?")
    qual = getattr(provider, "__qualname__", type(provider).__qualname__)
    return f"{mod}.{qual}"


def _page_embed_key(text: str, embedder_id: str, chunk_chars: int) -> str:
    """Cache key: a hash of exactly the text embedded, the embedder and the
    chunking parameters, so changing any of them invalidates cleanly."""
    h = hashlib.sha256()
    for part in (_EMBED_CACHE_SCHEMA, embedder_id, str(chunk_chars), text):
        h.update(part.encode("utf-8", errors="surrogatepass"))
        h.update(b"\x00")
    return h.hexdigest()


def _quarantine_embed_cache(cache_dir: Path) -> None:
    """Move an unreadable cache file aside so the next open starts a fresh one."""
    # ``wiki_dedupe_embeddings`` is the kind whose file is ``WIKI_EMBED_CACHE_NAME``: it is
    # renamed to ``<name>.corrupt`` (replacing an older one), or removed when it cannot be.
    with contextlib.suppress(OSError):
        local.sqlite_set_aside("wiki_dedupe_embeddings", cache_dir=cache_dir)


def _open_embed_cache(cache_dir: Path, *, _retry: bool = True) -> sqlite3.Connection | None:
    conn: sqlite3.Connection | None = None
    try:
        conn = local.sqlite(
            "wiki_dedupe_embeddings", cache_dir=cache_dir, busy_timeout_ms=30_000
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS page_vec_v2 "
            "(root TEXT NOT NULL, path TEXT NOT NULL, key TEXT NOT NULL, "
            "vec BLOB NOT NULL, PRIMARY KEY (root, path))"
        )
        # Issue athenaeum#3399: the pairwise-comparison results of the last run, so the
        # next one compares only pages that changed (see ``_load_pair_reuse``).
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pair_scan_v1 "
            "(root TEXT NOT NULL, path TEXT NOT NULL, key TEXT NOT NULL, "
            "PRIMARY KEY (root, path))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pair_edge_v1 "
            "(root TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, sim REAL NOT NULL, "
            "PRIMARY KEY (root, a, b))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pair_meta_v1 "
            "(root TEXT PRIMARY KEY, sig TEXT NOT NULL)"
        )
        conn.execute("SELECT root, path, key, vec FROM page_vec_v2 LIMIT 1").fetchall()
        return conn
    except sqlite3.DatabaseError as exc:
        if conn is not None:
            conn.close()
        if _is_corrupt_cache_error(exc) and _retry:
            log.warning(
                "wiki-dedupe embedding cache is corrupt (%s); moving it aside and "
                "starting a fresh one",
                exc,
            )
            _quarantine_embed_cache(cache_dir)
            return _open_embed_cache(cache_dir, _retry=False)
        log.warning("wiki-dedupe embedding cache unavailable (%s); embedding all", exc)
        return None
    except (sqlite3.Error, OSError) as exc:
        if conn is not None:
            conn.close()
        log.warning("wiki-dedupe embedding cache unavailable (%s); embedding all", exc)
        return None


def _is_corrupt_cache_error(exc: sqlite3.Error) -> bool:
    """A damaged file ("not a database", "malformed"), as opposed to a busy or
    unwritable one (``OperationalError``), which must not cost the cache."""
    return isinstance(exc, sqlite3.DatabaseError) and not isinstance(
        exc, sqlite3.OperationalError
    )


def _pack_vec(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}d", *vec)


def _unpack_vec(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 8}d", blob))


def _chunk_page_text(text: str, *, chunk_chars: int = _CHUNK_CHARS) -> list[str]:
    """Split *text* into whitespace-joined chunks of at most *chunk_chars*.

    Word-based accumulation (never splits inside a word): words are packed
    into a chunk until the next word would push it over ``chunk_chars``,
    then a new chunk starts. Internal whitespace (including newlines) is
    normalized to single spaces — irrelevant for an embedding call, which
    only reads the token stream, not the page's original formatting.

    Always returns at least one chunk (``[""]`` for empty/whitespace-only
    input) so a caller can zip chunks 1:1 back to the file that produced
    them without a length mismatch. A page whose content already fits in
    one chunk returns a single-element list containing exactly that page's
    normalized full text — i.e. this is a no-op for any page short enough
    that the pre-athenaeum#1140 whole-page embedding never truncated it, which is
    exactly what keeps every existing (short-body) test fixture's stub
    embedding-provider call unaffected by this change.
    """
    words = text.split()
    if not words:
        return [""]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for word in words:
        added_len = len(word) + (1 if current else 0)
        if current and current_len + added_len > chunk_chars:
            chunks.append(" ".join(current))
            current = [word]
            current_len = len(word)
        else:
            current.append(word)
            current_len += added_len
    if current:
        chunks.append(" ".join(current))
    return chunks or [""]


def discover_wiki_dedupe_candidates(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    reader: ContentReader,
    location: str | None = None,
) -> list[AutoMemoryFile]:
    """Load ``wiki/*.md`` pages eligible for the dedup pass.

    Eligible: top-level ``wiki/<slug>.md`` files (not ``_pending_*.md``
    sidecars, not ``wiki/auto-*.md`` C1-C4 cluster outputs, not any
    subdirectory) whose frontmatter ``type`` is in
    :data:`DEDUPE_CANDIDATE_TYPES`. Excludes pages tagged ``archived`` or
    carrying a truthy ``superseded_by`` key — those are already-resolved
    and must not be re-flagged. Also excludes pages carrying a truthy
    ``pointer_stub`` flag (issue athenaeum#426) — a stub already points at its
    authoritative live source and is not merge-eligible (stub hygiene). Also
    excludes pages carrying a truthy ``pii`` flag (issue athenaeum#427) —
    belt-and-suspenders: a page an operator has hand-flagged as carrying PII
    inline is never proposed as a merge source, even when it is not (yet)
    routed to the excluded storage surface.

    Issue athenaeum#1252: also excludes a page whose stripped body is shorter
    than :func:`athenaeum.merge_settings.resolve_wiki_dedupe_min_body_chars`
    characters, when that floor is configured (DEFAULT 0 = off, so this is
    an inert no-op for every caller that does not opt in — see that
    resolver's docstring for the corpus-level rationale). This check runs
    regardless of whether *config* is explicitly passed: the resolver
    itself treats ``config=None`` as "floor unset" and returns 0, so a
    caller that never threads config through (byte-identical to every
    pre-athenaeum#1252 call site) is unaffected.

    When *config* is provided, the storage-adapter layer (athenaeum#429) is also
    consulted: a page whose entity class resolves to a surface with
    ``merge_eligible=False`` is dropped even if it sits in ``wiki/`` and its
    ``type`` is a dedup-candidate type — fail-closed defense-in-depth so a
    class an operator routed to an excluded surface can never be proposed for a
    merge. ``config=None`` (the default) skips this consult entirely, so
    behavior is byte-identical to the pre-athenaeum#429 pass for any caller that does not
    thread config through.

    Returns records sorted by filename for deterministic ordering.
    """
    wiki_root = store.directory("wiki", location=location)
    if not local.probe(wiki_root).is_dir:
        return []

    min_body_chars = resolve_wiki_dedupe_min_body_chars(config)

    view = dir_view(wiki_root)
    candidates: list[AutoMemoryFile] = []
    names = sorted(found.key.name for found in view.files.list(recursive=False, pattern="*.md"))
    for name in names:
        path = wiki_root / name
        if path.name.startswith("_"):
            continue
        if path.name.startswith("auto-"):
            continue
        try:
            raw = view.pages.read(name)
            if raw is None:
                continue
            # Universal newlines, as ``Path.read_text`` returned the text.
            text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            # The candidates found decide merge proposals: a refusal is not "skip".
            raise
        except (OSError, UnicodeDecodeError):
            continue
        meta, body = parse_frontmatter(text)
        if not isinstance(meta, dict) or not meta:
            continue
        page_type = str(meta.get("type") or "")
        if page_type not in DEDUPE_CANDIDATE_TYPES:
            continue
        # athenaeum#3560, athenaeum#4193: a tombstone (retired, or folded into
        # another page) is out of scope for every comparator pass.
        if is_tombstone(meta):
            continue
        # athenaeum#429: honor the storage-adapter corpus policy — a class routed to a
        # non-merge-eligible surface is dropped (fail-closed). No-op by default
        # (every class maps to the wiki surface, merge_eligible=True).
        if config is not None and not is_merge_eligible(page_type, config):
            continue
        # athenaeum#427: belt-and-suspenders — a hand-flagged ``pii: true`` page is
        # never a merge source, independent of the storage-adapter policy.
        if is_pii_flagged(meta):
            continue

        tags_raw = meta.get("tags") or []
        tags = [str(t).lower() for t in tags_raw] if isinstance(tags_raw, list) else []
        if "archived" in tags:
            continue
        if meta.get("superseded_by"):
            continue
        # Issue athenaeum#426: a pointer stub already points at ITS authoritative live
        # source and contributes nothing beyond that one line — it must never
        # be proposed as a merge source (stub hygiene).
        if is_pointer_stub(meta):
            continue
        # Issue athenaeum#1252: an operator-configured body-length floor
        # (default 0 = off). See resolve_wiki_dedupe_min_body_chars for why.
        if min_body_chars > 0 and len(body.strip()) < min_body_chars:
            continue

        name = str(meta.get("name") or path.stem)
        description = str(meta.get("description") or "")
        # Issue athenaeum#2546: populate merge_rejected_with so the clusterer
        # can split a rejected pair out of a raw similarity cluster BEFORE
        # it ever reaches the pairwise comparator (see
        # ``_split_rejected_pairs`` below) -- this field existed on
        # AutoMemoryFile since athenaeum#715 but was never read here, so the
        # wiki-dedupe clusterer ignored every rejection until now. Fail-open
        # on a malformed value, matching every other frontmatter read in
        # this loop.
        try:
            rejected_with = parse_merge_rejected_with(meta)
        except ValueError:
            rejected_with = []
        candidates.append(
            AutoMemoryFile(
                path=path,
                origin_scope=WIKI_ORIGIN_SCOPE,
                memory_type=page_type,
                name=name,
                description=description,
                # Issue athenaeum#308: populate temporal bounds for consistency with the
                # other AutoMemoryFile construction sites and to close a latent
                # lockstep gap should this record ever reach is_inactive().
                valid_from=validity_bound_str(meta, "valid_from"),
                valid_until=validity_bound_str(meta, "valid_until"),
                merge_rejected_with=rejected_with,
                _content=body,
                reader=reader,
            )
        )
    return candidates


def _embed_scope(files: Sequence[AutoMemoryFile]) -> str:
    """The cache scope of a candidate set: the resolved wiki directory."""
    return str(local.probe(files[0].path.parent).resolved)


def _pair_sig(threshold: float) -> str:
    return f"{_EMBED_CACHE_SCHEMA}|{threshold!r}"


def _load_pair_reuse(
    cache_dir: Path, scope: str, keys: dict[str, str], threshold: float
) -> PairReuse:
    """What the last run already compared (athenaeum#3399).

    A page is *unchanged* when the last run held it with the same embedding key
    (same text, embedder and chunking), and only if that run used the same
    threshold; the edges kept are those between two unchanged pages. An unreadable
    cache is an empty :class:`PairReuse`, i.e. every pair is compared.
    """
    conn = _open_embed_cache(cache_dir, _retry=False)
    if conn is None:
        return PairReuse()
    try:
        meta = conn.execute("SELECT sig FROM pair_meta_v1 WHERE root = ?", (scope,)).fetchone()
        if meta is None or meta[0] != _pair_sig(threshold):
            return PairReuse()
        unchanged = frozenset(
            path
            for path, key in conn.execute(
                "SELECT path, key FROM pair_scan_v1 WHERE root = ?", (scope,)
            )
            if keys.get(path) == key
        )
        edges = {
            (a, b): sim
            for a, b, sim in conn.execute(
                "SELECT a, b, sim FROM pair_edge_v1 WHERE root = ?", (scope,)
            )
            if a in unchanged and b in unchanged
        }
        return PairReuse(unchanged=unchanged, edges=edges)
    except sqlite3.Error as exc:
        log.warning("wiki-dedupe pair cache unreadable (%s); comparing every pair", exc)
        return PairReuse()
    finally:
        conn.close()


def _store_pair_reuse(
    cache_dir: Path,
    scope: str,
    keys: dict[str, str],
    threshold: float,
    edges: dict[tuple[str, str], float],
) -> None:
    """Replace this root's pair results with the run that just finished."""
    conn = _open_embed_cache(cache_dir, _retry=False)
    if conn is None:
        return
    try:
        with conn:
            for table in ("pair_scan_v1", "pair_edge_v1", "pair_meta_v1"):
                conn.execute(f"DELETE FROM {table} WHERE root = ?", (scope,))
            conn.executemany(
                "INSERT INTO pair_scan_v1 (root, path, key) VALUES (?, ?, ?)",
                [(scope, p, k) for p, k in keys.items()],
            )
            conn.executemany(
                "INSERT INTO pair_edge_v1 (root, a, b, sim) VALUES (?, ?, ?, ?)",
                [(scope, a, b, sim) for (a, b), sim in edges.items()],
            )
            conn.execute(
                "INSERT INTO pair_meta_v1 (root, sig) VALUES (?, ?)",
                (scope, _pair_sig(threshold)),
            )
    except sqlite3.Error as exc:
        log.warning("wiki-dedupe pair cache write failed (%s)", exc)
    finally:
        conn.close()


#: Pages embedded per provider call; the time limit is checked between calls.
_EMBED_BATCH_PAGES = 64


class WikiDedupOutOfTime(Exception):
    """The pass reached its time limit before its pair loop started."""


def _resolve_wiki_embeddings(
    files: Sequence[AutoMemoryFile],
    *,
    embedding_provider: EmbeddingProvider | None,
    cache_dir: Path | None = None,
    embedder_id: str | None = None,
    out_keys: dict[str, str] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[dict[str, list[float]], dict[str, str]]:
    """Embed candidate page bodies, falling back to the hashing trick.

    Pages not in the cache are embedded :data:`_EMBED_BATCH_PAGES` at a time.
    *should_stop* is asked between batches (never before the first, so a pass
    with little to embed still reports its pairs); once it returns true the
    pass raises :class:`WikiDedupOutOfTime`. Each batch is written to the cache as
    it lands, so the next pass embeds only what is still missing.

    ``embedding_provider`` defaults to :func:`athenaeum.embedding.embed_texts`
    (real MiniLM embeddings via chromadb). Tests should inject a stub —
    same convention as :func:`athenaeum.recurring_claims.group_recurring_claims`
    — so the suite never depends on chromadb being installed. When the
    provider returns ``None`` (chromadb absent / embedding call failed),
    falls back to :func:`athenaeum.clusters._fallback_embeddings` — the
    exact no-deps degradation path ``clusters.py`` already ships, reused
    here rather than reimplemented.

    Returns ``(embeddings, sources)`` (issue athenaeum#1032) — ``sources`` maps every
    key in ``embeddings`` to :data:`athenaeum.clusters.EMBEDDER_CHROMADB_DEFAULT`
    or :data:`athenaeum.clusters.EMBEDDER_FALLBACK_HASHING`, uniformly (this
    resolver is all-or-nothing: either every candidate embeds via ``provider``
    or every candidate falls back together), so
    :func:`athenaeum.clusters.cluster_auto_memory_files` can record which
    embedder produced each formed cluster's vectors.

    Issue athenaeum#1140 (AC1): each candidate's body is split into
    :data:`_CHUNK_CHARS`-sized chunks (:func:`_chunk_page_text`) BEFORE
    calling ``provider`` — a single batched call embeds every chunk from
    every candidate — and each candidate's final vector is the
    mean-pooled, re-normalized combination of its own chunks'
    vectors (:func:`athenaeum.vecmath.mean_pool`). This is scoped to the
    wiki-dedupe path only: :func:`athenaeum.embedding.embed_texts` itself is
    NOT modified, so every other caller of that shared function
    (:mod:`athenaeum.fingerprint`, :mod:`athenaeum.tiers`,
    :mod:`athenaeum.clusters`'s own raw-intake embedding resolution,
    :mod:`athenaeum._cmd_curate`) is byte-for-byte unaffected — see the PR
    body for the blast-radius survey. A page short enough to fit in one
    chunk is embedded exactly as before (one call, one vector,
    mean-pool-of-one is a re-normalize no-op), so this is a pure ADDITION
    of body content for the long-page case, not a behavior change for the
    short-page case.

    The fallback path (:func:`athenaeum.clusters._fallback_embeddings`,
    engaged when ``provider`` returns ``None``/a mismatched-length result)
    is deliberately NOT chunked — it is a hashing-trick bag-of-words
    embedder with no token window to truncate against (dead end #3 in the
    issue: 16,083/16,083 production wiki suppressions were already
    ``chromadb-default``, never ``fallback-hashing``), so chunking it would
    add cost with no defect to fix.

    Issue athenaeum#3399: when *cache_dir* is given, each page's pooled vector
    is cached there (``WIKI_EMBED_CACHE_NAME``), keyed on a hash of the exact
    embedded text plus *embedder_id* (default: derived from the provider) and
    the chunking parameters; only cache misses reach the provider, entries for
    pages no longer present are evicted, and fallback vectors are never cached.
    Vectors are stored as float64, so a cache hit is bit-identical to a fresh
    embed and the clusters are unchanged.
    """
    if not files:
        return {}, {}
    provider = embedding_provider or embed_texts

    # Issue athenaeum#3399: a page whose embedded text is unchanged since an
    # earlier run is served from the machine-local cache and is neither
    # re-chunked nor re-embedded. ``cache_dir=None`` (every caller that does not
    # opt in, and the whole existing test-suite) skips the cache entirely.
    conn = _open_embed_cache(cache_dir) if cache_dir is not None else None
    ident = embedder_id or _default_embedder_id(provider)
    keys = {str(am.path): _page_embed_key(am.content, ident, _CHUNK_CHARS) for am in files}
    if out_keys is not None:
        out_keys.update(keys)
    cached: dict[str, list[float]] = {}
    # Rows are scoped to this wiki root, so two knowledge roots sharing one
    # cache dir neither read nor evict each other's entries.
    scope = _embed_scope(files)
    if conn is not None:
        try:
            for path, key, blob in conn.execute(
                "SELECT path, key, vec FROM page_vec_v2 WHERE root = ?", (scope,)
            ):
                if keys.get(path) == key:
                    cached[path] = _unpack_vec(blob)
        except (sqlite3.Error, struct.error) as exc:
            cached = {}
            conn.close()
            conn = None
            if cache_dir is not None and (
                isinstance(exc, struct.error) or _is_corrupt_cache_error(exc)
            ):
                log.warning(
                    "wiki-dedupe embedding cache is unreadable (%s); starting a fresh one", exc
                )
                _quarantine_embed_cache(cache_dir)
                conn = _open_embed_cache(cache_dir, _retry=False)
            else:
                log.warning("wiki-dedupe embedding cache unreadable (%s); embedding all", exc)

    misses = [am for am in files if str(am.path) not in cached]
    fresh: dict[str, list[float]] = {}
    out_of_time = False
    for batch_start in range(0, len(misses), _EMBED_BATCH_PAGES):
        if batch_start and should_stop is not None and should_stop():
            out_of_time = True
            break
        batch = misses[batch_start : batch_start + _EMBED_BATCH_PAGES]
        chunk_lists = [_chunk_page_text(am.content) for am in batch]
        flat_chunks = [chunk for chunks in chunk_lists for chunk in chunks]
        vectors = provider(flat_chunks) if flat_chunks else []
        if vectors is None or len(vectors) != len(flat_chunks):
            _warn_wiki_fallback_engaged_once(len(files))
            if conn is not None:
                conn.close()
            fallback = _fallback_embeddings(files)
            sources = {str(am.path): EMBEDDER_FALLBACK_HASHING for am in files}
            return fallback, sources
        landed: dict[str, list[float]] = {}
        offset = 0
        for am, chunks in zip(batch, chunk_lists):
            n_chunks = len(chunks)
            chunk_vectors = [list(map(float, vec)) for vec in vectors[offset : offset + n_chunks]]
            offset += n_chunks
            landed[str(am.path)] = mean_pool(chunk_vectors)
        fresh.update(landed)
        if conn is not None:
            try:
                with conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO page_vec_v2 (root, path, key, vec) "
                        "VALUES (?, ?, ?, ?)",
                        [(scope, p, keys[p], _pack_vec(v)) for p, v in landed.items()],
                    )
            except sqlite3.Error as exc:
                log.warning("wiki-dedupe embedding cache write failed (%s)", exc)
                conn.close()
                conn = None

    if conn is not None:
        try:
            if not out_of_time:
                with conn:
                    stale = [
                        (scope, row[0])
                        for row in conn.execute(
                            "SELECT path FROM page_vec_v2 WHERE root = ?", (scope,)
                        )
                        if row[0] not in keys
                    ]
                    conn.executemany(
                        "DELETE FROM page_vec_v2 WHERE root = ? AND path = ?", stale
                    )
        except sqlite3.Error as exc:
            log.warning("wiki-dedupe embedding cache write failed (%s)", exc)
        finally:
            conn.close()
    if out_of_time:
        raise WikiDedupOutOfTime(f"{len(fresh)} of {len(misses)} uncached page(s) embedded")

    embeddings = {p: (cached[p] if p in cached else fresh[p]) for p in keys}
    sources = {str(am.path): EMBEDDER_CHROMADB_DEFAULT for am in files}
    return embeddings, sources


def _warn_wiki_fallback_engaged_once(n_candidates: int) -> None:
    """One-time WARNING (issue athenaeum#1032) when the wiki-dedupe pass falls back
    to the hashing-trick embedder. See ``_resolve_wiki_embeddings`` above."""
    global _WIKI_FALLBACK_WARNED
    if _WIKI_FALLBACK_WARNED:
        return
    _WIKI_FALLBACK_WARNED = True
    log.warning(
        "wiki-page dedup: embed_texts produced no usable vectors for %d "
        "candidate page(s); falling back to the fallback-hashing embedder "
        "(clusters._fallback_embeddings) to produce them (issue athenaeum#1032)",
        n_candidates,
    )


def find_wiki_page_clusters(
    store: storage.StorageFacade,
    *,
    threshold: float,
    embedding_provider: EmbeddingProvider | None = None,
    config: dict[str, Any] | None = None,
    out_embeddings: dict[str, list[float]] | None = None,
    cache_dir: Path | None = None,
    location: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    load_rulings: Callable[[], list[PriorRuling]] | None = None,
) -> list[Cluster]:
    """Cluster eligible wiki pages; returns only clusters of size >= 2.

    *should_stop* is asked between the stages of this function (after the
    candidates are read, after they are embedded, after they are clustered),
    inside the embedding stage between batches, and inside the rejected-pair
    filter before each cluster and each rejected pair (athenaeum#4399). When it
    returns true the pass raises :class:`WikiDedupOutOfTime`, so the time spent
    past a limit is at most one stage: reading the candidates, one embedding
    batch, the clustering, or one read of the prior merge rulings. A candidate
    set no larger than one embedding batch is never cut here: its work before
    the pair loop is small, and the pass still reports its pair count.

    *out_embeddings* (issue athenaeum#2080, optional out-param in the style of
    :func:`athenaeum.clusters.cluster_auto_memory_files`'s
    ``out_embedder_counts``): when given, it is filled with the
    ``{str(path): vector}`` map this call resolved, so a caller can compute a
    pair's cosine ``confidence`` without a second embedding round-trip.
    ``None`` (the default) leaves every existing caller byte-identical.

    Singletons are dropped here (unlike the raw auto-memory C2 pass,
    which returns them for a uniform report shape) — the wiki-page pass
    only ever acts on candidate duplicates, so a size-1 "cluster" carries
    no signal a caller needs.

    *load_rulings* supplies the prior merge rulings to the rejected-pair filter,
    so a caller that needs them too reads them once; ``None`` loads them here.

    *config* is threaded through to :func:`discover_wiki_dedupe_candidates` so
    the storage-adapter merge-eligibility policy (athenaeum#429) is honored; ``None``
    keeps behavior byte-identical.
    """
    wiki_path = store.directory("wiki", location=location)
    files = discover_wiki_dedupe_candidates(
        store,
        config=config,
        reader=content_reader_for(wiki_path.parent, config),
        location=location,
    )
    if len(files) < 2:
        return []

    def _between_stages(done: str) -> None:
        if len(files) > _EMBED_BATCH_PAGES and should_stop is not None and should_stop():
            raise WikiDedupOutOfTime(f"{done}, {len(files)} candidate page(s)")

    _between_stages("candidates read")
    page_keys: dict[str, str] = {}
    embeddings, embedder_sources = _resolve_wiki_embeddings(
        files,
        embedding_provider=embedding_provider,
        cache_dir=cache_dir,
        out_keys=page_keys,
        should_stop=should_stop,
    )
    if out_embeddings is not None:
        out_embeddings.update(embeddings)
    _between_stages("candidates embedded")
    # Issue athenaeum#3399: compare only the pairs a changed page is part of. Real
    # embeddings only -- hashing-trick vectors are never cached, so neither are
    # the pairs they produced.
    reuse: PairReuse | None = None
    scope = _embed_scope(files)
    if cache_dir is not None and set(embedder_sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}:
        reuse = _load_pair_reuse(cache_dir, scope, page_keys, threshold)
    clusters = cluster_auto_memory_files(
        files,
        indexed_roots=[wiki_path],
        threshold=threshold,
        embeddings=embeddings,
        embedder_sources=embedder_sources,
        pair_reuse=reuse,
    )
    if reuse is not None and cache_dir is not None:
        _store_pair_reuse(cache_dir, scope, page_keys, threshold, reuse.result_edges)
    _between_stages("candidates clustered")
    clusters = _split_rejected_pairs(
        clusters,
        files,
        store,
        config=config,
        location=location,
        load_rulings=load_rulings,
        should_stop=should_stop if len(files) > _EMBED_BATCH_PAGES else None,
    )
    return [c for c in clusters if len(c.member_paths) >= 2]


def _split_rejected_pairs(
    clusters: list[Cluster],
    files: Sequence[AutoMemoryFile],
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None,
    location: str | None = None,
    load_rulings: Callable[[], list[PriorRuling]] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[Cluster]:
    """Drop a cluster member whenever it and another member of the SAME
    cluster are linked by a still-in-force ``merge_rejected_with:`` (issue
    athenaeum#2546, "the clusterer" honouring the never-merge link).

    A pure similarity pass has no concept of a human ruling -- without
    this, a cluster containing a rejected pair {A, B} would reach the
    pairwise comparator, which DOES refuse that exact pair (Gate 1's
    declared-pair short-circuit), but a cluster {A, B, X} would still let
    A+X and B+X each propose/fold independently, uniting the rejected
    pair transitively through X. Dropping the loser of each rejected pair
    from the RAW cluster closes that hole before any pair reaches the
    comparator at all.

    Cooldown-aware (issue athenaeum#2077/#2107, pre-existing) via
    :func:`athenaeum.prior_rulings.rejection_still_binds` -- the same
    shared check the ``propose-fold`` guard and the fold-apply preflight
    in :mod:`athenaeum.merge_resolution` now also use (issue athenaeum#2546
    review finding), so all three sites decay identically: a pair with a
    queued-and-resolved rejection whose ``librarian.
    rejected_merge_cooldown_days`` has lapsed is left for the pair loop's
    own (already-existing) lapsed-rejection handling instead of being
    dropped here. A ``merge_rejected_with:`` entry with NO matching
    ``_pending_merges.md``/archive record at all (hand-authored frontmatter,
    or athenaeum#2546's own durable link with no decay) has nothing to
    expire, so it is always treated as a conflict -- this is what keeps
    the default (`rejected_merge_cooldown_days=0`, "never expires") durable.

    Iterative: dropping one member of a pair can still leave two OTHER
    members of the same cluster in conflict, so this re-scans until no
    conflicting pair remains among the survivors. A cluster that
    collapses below 2 live members is dropped entirely (mirrors this
    function's caller, which already drops every size-1 cluster for the
    same "no signal" reason).

    The rulings are loaded once, at the first rejected pair, and every pair is
    matched against that list (athenaeum#4399): loading parses the whole merge
    archive. *load_rulings* lets a caller share its own list. *should_stop* is
    asked before each cluster and before each rejected pair; when it returns
    true the filter raises :class:`WikiDedupOutOfTime`, so a cluster that was
    not filtered never reaches the comparator.
    """
    wiki_path = store.directory("wiki", location=location)
    from athenaeum.prior_rulings import load_prior_rulings, rejection_still_binds

    rulings: list[PriorRuling] | None = None
    filtered = 0

    def _check_time() -> None:
        if should_stop is not None and should_stop():
            raise WikiDedupOutOfTime(
                f"{filtered} of {len(clusters)} cluster(s) checked for rejected pairs"
            )

    def _still_binding(name_i: str, name_j: str) -> bool:
        nonlocal rulings
        _check_time()
        if rulings is None:
            rulings = (
                load_rulings()
                if load_rulings is not None
                else load_prior_rulings(store, location=location)
            )
        return rejection_still_binds(
            store, name_i, name_j, config=config, location=location, rulings=rulings
        )

    by_relpath: dict[str, AutoMemoryFile] = {}
    for am in files:
        try:
            wiki_resolved = local.probe(wiki_path).resolved
            relpath = local.probe(am.path).resolved.relative_to(wiki_resolved).as_posix()
        except ValueError:
            relpath = am.path.name
        by_relpath[relpath] = am

    out: list[Cluster] = []
    for filtered, cluster in enumerate(clusters):
        _check_time()
        members = [p for p in cluster.member_paths if p in by_relpath]
        name_slugs = {p: slugify(by_relpath[p].name or Path(p).stem) for p in members}
        rejected_slugs = {
            p: {slugify(n) for n in by_relpath[p].merge_rejected_with} for p in members
        }
        dropped: set[str] = set()
        progressed = True
        while progressed:
            progressed = False
            live = [p for p in members if p not in dropped]
            for i, p_i in enumerate(live):
                for p_j in live[i + 1 :]:
                    if not (
                        name_slugs[p_j] in rejected_slugs[p_i]
                        or name_slugs[p_i] in rejected_slugs[p_j]
                    ):
                        continue
                    if not _still_binding(Path(p_i).name, Path(p_j).name):
                        log.info(
                            "wiki-dedupe clusterer: merge_rejected_with between %s "
                            "and %s has lapsed (cooldown); leaving both in cluster "
                            "%s for a fresh comparison (athenaeum#2546/#2077)",
                            p_i,
                            p_j,
                            cluster.cluster_id,
                        )
                        continue
                    log.info(
                        "wiki-dedupe clusterer: dropping %s from cluster %s -- "
                        "merge_rejected_with links it to %s (athenaeum#2546)",
                        p_j,
                        cluster.cluster_id,
                        p_i,
                    )
                    dropped.add(p_j)
                    progressed = True
                    break
                if progressed:
                    break
        remaining = [p for p in members if p not in dropped]
        if len(remaining) >= 2:
            cluster.member_paths = remaining
            out.append(cluster)
    return out


def _group_coordinate_members_by_claim(
    members: list[dict[str, Any]]
) -> list[list[dict[str, Any]]]:
    """Group a cluster's underdetermined members by shared claim (page).

    Issue athenaeum#1991 AC1: "one answer item covers every pair that
    names the same claim/page on either side". Two members whose requests
    name a common page id (``request["sides"]["a"]["id"]`` or ``"b"``)
    belong to the SAME claim group, transitively (union-find over page
    ids) — a chain of pairs ``a-b``, ``b-c`` is one claim group covering
    ``a``, ``b``, and ``c``, not two.
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for m in members:
        sides = m["request"]["sides"]
        union(sides["a"]["id"], sides["b"]["id"])

    groups: dict[str, list[dict[str, Any]]] = {}
    for m in members:
        root = find(m["request"]["sides"]["a"]["id"])
        groups.setdefault(root, []).append(m)
    return list(groups.values())


def _coordinate_batches_for_cluster(
    members: list[dict[str, Any]]
) -> list[list[dict[str, Any]]]:
    """How many :func:`athenaeum.verdict_effects.queue_coordinate_batch`
    calls one cluster's underdetermined members become.

    Issue athenaeum#1991 AC2: when every member in the cluster names the
    exact SAME set of missing dimensions (the "are all 14 of these from
    repo X?" case), the whole cluster collapses into ONE batch regardless
    of claim boundaries — a per-cluster decision, not one per claim within
    it. Otherwise, falls back to AC1's per-claim grouping
    (:func:`_group_coordinate_members_by_claim`).
    """
    if not members:
        return []
    dimension_sets = {tuple(sorted(m["request"]["dimensions"])) for m in members}
    if len(dimension_sets) == 1:
        return [members]
    return _group_coordinate_members_by_claim(members)


def _lift_lapsed_rejection(
    page_a: ComparatorPage, page_b: ComparatorPage
) -> tuple[ComparatorPage, ComparatorPage]:
    """Hide the pair's own ``merge_rejected_with`` stamp from the comparator.

    Issue athenaeum#2107: ``resolve_merge(reject)`` stamps each page with the
    other's name and nothing clears it, so comparator Gate 1 would settle a
    pair whose rejection cooldown has LAPSED as ``distinct`` forever. The pair
    loop calls this only for a pair whose ruling is ``expired`` (it is the one
    place that knows the cooldown), so Gate 1 stays a pure function of the
    pages it is handed. Only the entry naming the counterpart is dropped, from
    the in-memory ``meta`` only: ``text`` (the ledger's basis hash) and the
    files on disk are untouched, and a rejection of a third page still holds.
    """

    def lifted(page: ComparatorPage, other: ComparatorPage) -> ComparatorPage:
        raw = page.meta.get("merge_rejected_with")
        other_slug = slugify(str(other.meta.get("name") or ""))
        if not isinstance(raw, list) or not other_slug:
            return page
        kept = [n for n in raw if slugify(str(n)) != other_slug]
        if len(kept) == len(raw):
            return page
        meta = {k: v for k, v in page.meta.items() if k != "merge_rejected_with"}
        if kept:
            meta["merge_rejected_with"] = kept
        return replace(page, meta=meta)

    return lifted(page_a, page_b), lifted(page_b, page_a)


def _t1_target_name(page: Any, path: Path) -> str:
    """Merge-target name handed to T1 for a pair: the first page's own title.

    Deterministic (``combinations`` order), supplied from the page itself,
    never synthesized (athenaeum#1257's contract for ``merge_target_name``).
    """
    name = page.meta.get("name") if isinstance(page.meta, dict) else None
    return str(name).strip() if name else path.stem


def _surface_ref(locator: Any, path: Path) -> tuple[str, str]:
    """``(surface name, path relative to that surface's root)`` for a page."""
    surface = surface_name_of(locator, path)
    root = (
        locator.wiki_root
        if surface == locator.WIKI_SURFACE
        else dict(locator.surfaces).get(surface)
    )
    try:
        return surface, Path(path).relative_to(root).as_posix()  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return surface, Path(path).name


def _queue_cross_store_question(
    locator: Any,
    config: dict[str, Any] | None,
    cache_dir: Path | None,
    path_a: Path,
    path_b: Path,
) -> None:
    """Queue a cross-store pair as a question for readers of both stores (athenaeum#3302).

    A no-op unless the deployment has an ``access:`` block naming both surfaces as
    stores and allowing the detector to read them. The question carries the two page
    references only; no value crosses the stores. Never raises: a failure to queue must
    not stop the dedup pass, which skips the pair exactly as it always did.
    """
    if not config or not config.get("access"):
        return
    try:
        surface_a, ref_a = _surface_ref(locator, path_a)
        surface_b, ref_b = _surface_ref(locator, path_b)
        access.xqueue.enqueue_for_surfaces(
            config, surface_a, ref_a, surface_b, ref_b, cache_dir=cache_dir
        )
    except Exception as exc:  # noqa: BLE001 - queueing is best-effort; the skip stands
        log.warning("wiki-page dedup: cross-store question not queued (%s)", type(exc).__name__)


#: The pairs whose last comparison gave no verdict. Retry order only, so it lives in
#: the cache: losing it costs one early second try (athenaeum#4226).
FAILED_COMPARISONS_FILENAME = "failed-comparisons.json"
#: This many provider failures in a row, not all on one page, end the pass.
PROVIDER_ERRORS_END_PASS = 5
#: athenaeum#4226: paid answers for one pair on the same two bodies that could
#: not be read, after which the pair is left alone until a body changes.
UNPARSED_TRIES = 3


def _read_failed_comparisons(cache_dir: Path | None) -> dict[str, dict[str, Any]]:
    """``pair -> {"at", "content_hashes", "unparsed"}``; empty when unreadable."""
    try:
        stored = local.state("failed_comparisons", cache_dir=cache_dir).get()
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("wiki-page dedup: %s unreadable (%s)", FAILED_COMPARISONS_FILENAME, exc)
        return {}
    value = None if stored is None else stored.value
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, dict)}


def _write_failed_comparisons(
    cache_dir: Path | None, records: dict[str, dict[str, Any]]
) -> None:
    try:
        local.state("failed_comparisons", cache_dir=cache_dir).put(records, expect=local.ANY)
    except (OSError, local.LocalRefusal) as exc:
        log.warning("wiki-page dedup: %s not written (%s)", FAILED_COMPARISONS_FILENAME, exc)


def _same_bodies(
    failure: dict[str, Any] | None, page_a: ComparatorPage, page_b: ComparatorPage
) -> bool:
    """True when *failure* was recorded on the bodies these pages hold now."""
    return failure is not None and failure.get("content_hashes") == sorted(
        (content_hash(page_a.body), content_hash(page_b.body))
    )


def _unparsed(failure: dict[str, Any] | None) -> int:
    value = (failure or {}).get("unparsed")
    return value if isinstance(value, int) else 0


def read_memory_class(path: Path) -> str | None:
    """Read a page's ``memory_class:`` frontmatter value, or ``None``.

    ``None`` covers both "file unreadable" and "no (non-empty)
    ``memory_class``" — both are the untyped/unknown case for precheck
    purposes (see module docstring's untyped-page policy). Mirrors
    :func:`athenaeum.schemas.is_untyped_memory_class`'s predicate but reads
    straight off disk (the precheck runs on member *paths*, before/without
    a validated :class:`~athenaeum.schemas.WikiBase` instance).
    """
    try:
        raw = read_file(path)
        if raw is None:
            return None
        # Universal newlines, as ``Path.read_text`` returned the text.
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (local.LocalRefusal, AccessDenied, BackendKeyError):
        # The verdict decides a merge proposal's fate: a refusal is not "untyped".
        raise
    except (OSError, UnicodeDecodeError):
        return None
    meta, _ = parse_frontmatter(text)
    if not isinstance(meta, dict):
        return None
    value = meta.get("memory_class")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


class _PageMemory:
    """Pages and their ``memory_class`` as read in this pass. Every pair reads
    both its pages; a file that changed, moved or went is read again."""

    def __init__(self) -> None:
        self._pages: dict[Path, tuple[Any, ComparatorPage]] = {}
        self._classes: dict[Path, tuple[Any, str | None]] = {}

    @staticmethod
    def _seen(path: Path) -> tuple[Any, ...]:
        found = local.probe(path)
        return (found.mtime_ns, found.ctime_ns, found.size, found.ino)

    def page(self, path: Path) -> ComparatorPage:
        seen = self._seen(path)
        held = self._pages.get(path)
        if held is None or held[0] != seen:
            held = (seen, page_from_path(path))
            self._pages[path] = held
        return held[1]

    def memory_class(self, path: Path) -> str | None:
        seen = self._seen(path)
        held = self._classes.get(path)
        if held is None or held[0] != seen:
            held = (seen, read_memory_class(path))
            self._classes[path] = held
        return held[1]


def propose_wiki_page_merges(
    store: storage.StorageFacade,
    *,
    list_pending: Callable[..., list[dict[str, Any]]],
    config: dict[str, Any] | None = None,
    threshold: float | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    dry_run: bool = False,
    client: "LLMBackend | None" = None,
    usage: TokenUsage | None = None,
    lock: RunLock | None = None,
    max_api_calls: int | None = None,
    deadline: float | None = None,
    out_stop: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    provider: str | None = None,
) -> list[dict[str, Any]]:
    """Compare candidate duplicate wiki pages via the five-verdict comparator.

    For each cluster of size >= 2 above the configured cluster-cohesion
    threshold, every PAIR within the cluster (``itertools.combinations``) is
    compared independently via :func:`athenaeum.comparator.record_comparison`
    — clustering only proposes candidates (issue athenaeum#715: "similarity's
    only job is proposing pairs"); it never decides a verdict itself. A
    decided, non-fresh verdict is enacted via
    :func:`athenaeum.auto_apply.enact_verdict_effect` (a ``duplicate``
    verdict writes fold EVIDENCE and queues it for a human, UNLESS it is
    authorized to auto-apply — issue athenaeum#716 — in which case the fold
    really executes; see that module's docstring, and
    :mod:`athenaeum.verdict_effects`'s for the other four branches).

    Args:
        knowledge_root: Root of the knowledge directory (``wiki/`` lives
            at ``knowledge_root / "wiki"``).
        list_pending: Lists the undecided questions and merges, as
            :func:`athenaeum.decisions.list_pending_decisions` does; the
            effort-budget check reads them. Required, so a caller cannot
            leave the check out by accident (athenaeum#3353).
        config: Optional resolved config dict (loaded lazily otherwise).
        threshold: Optional cosine-similarity override. Defaults to
            :func:`athenaeum.clusters.resolve_cluster_threshold` — the
            SAME threshold the raw auto-memory C2 pass uses, per the
            issue's explicit "don't invent a new threshold" scope note.
        embedding_provider: Optional embedder override — see
            :func:`_resolve_wiki_embeddings`. Tests inject a stub.
        dry_run: When True, every pair is compared via
            :func:`athenaeum.comparator.compare_pages` directly (no ledger
            write, no memoization, no enacted effect) and the WOULD-BE
            verdicts are returned for preview.
        client: Optional live LLM client for the comparator's Gate 2
            (:func:`athenaeum.comparator.content_relation`). ``None``
            degrades to Gate-1-only pairs reporting a verdict; a pair Gate 1
            cannot settle reports no verdict (never a fabricated one).
        usage: Optional run-level :class:`~athenaeum.models.TokenUsage` so
            the comparator's Gate 2 calls are threaded into the run budget.
        lock: The caller's already-acquired :class:`~athenaeum.storage.runlock.RunLock`
            — required (and used) for every non-dry-run comparison, since
            ledgering a verdict is a single-appender write. When ``None`` and
            *dry_run* is also ``False``, this pass is skipped entirely
            (logged, never raised) rather than comparing without a lock.
        max_api_calls: Optional run-level API-call ceiling (issue
            athenaeum#2132). When set alongside *usage*, the pair loop stops
            between candidate pairs as soon as ``usage.api_calls`` reaches
            it. ``None`` (the default, and every caller before this issue)
            leaves the loop unbounded, exactly as before. Unlike the
            librarian's own raw-intake budget trip this is NOT waived in a
            dry run: a dry run still routes every pair through
            :func:`athenaeum.comparator.compare_pages`, so its Gate-2 calls
            are real spend against the same ceiling.
        deadline: Optional :func:`time.monotonic` instant (issue
            athenaeum#2132) — the run-level wall-clock deadline
            (``RunContext.run_deadline``). The pair loop stops between
            candidate pairs once it is reached. ``None`` leaves the loop
            unbounded, as before. Before this issue the librarian checked
            its deadline only AFTER this whole pass returned, so a large
            dedup backlog could run hours past it and starve every
            downstream phase.
        out_stop: Optional output dict (the same idiom as
            ``find_wiki_page_clusters``'s ``out_embeddings``). Populated,
            whenever the pair loop was actually entered, with ``reason``
            (:data:`STOP_REASON_COMPLETED`, :data:`STOP_REASON_BUDGET` or
            :data:`STOP_REASON_DEADLINE`), ``pairs_examined`` and
            ``pairs_remaining`` so the caller's run-summary entry can say
            that this phase stopped early and how much it left behind. Left
            UNTOUCHED on the three paths that never enter the loop
            (comparator disabled, no ``wiki/``, no lock on a non-dry run),
            so a default run's rendered summary line is unchanged.
        cache_dir: Optional cache directory (issue athenaeum#3399) holding the
            per-page embedding cache; ``None`` (the default) embeds every page
            every call, as before.
        provider: The LLM provider *client* talks to, which picks the unit of
            the spend ceiling (athenaeum#4228); ``None`` resolves the
            ``classify`` knob. The loop stops between pairs with
            :data:`STOP_REASON_SPEND` once a ceiling is reached.

    A decided pair whose pages have changed is owed a new comparison
    (athenaeum#4226), and so is the second try of a conflict the model did not
    show. At most :data:`REOPEN_PAIRS_PER_PASS` and
    :data:`RETRY_UNSHOWN_PAIRS_PER_PASS` are taken to a pass: first those whose
    bodies are known or dated to have changed, then oldest verdict first.
    :data:`RESERVED_SHARE` of them is taken before any other pair, the rest
    after. Pairs whose last comparison of these pages gave no verdict come last,
    at most :data:`FAILED_PAIRS_PER_PASS` plus the room the other two queues left
    unused. :data:`PROVIDER_ERRORS_END_PASS` provider failures in a row end the
    pass with :data:`STOP_REASON_PROVIDER`. ``out_stop["pairs_waiting"]`` counts
    those left, and ``out_stop["pairs_set_aside"]`` the pairs neither try
    stated claims for.

    Stopping early is RESUMABLE and decides nothing by force (issue
    athenaeum#2132 AC1): the pairs not reached are simply not examined this
    run, so the next run sees them exactly as this one did. Everything the
    partial pass DID decide is still flushed by the ``finally`` below — the
    batched ``coordinate`` queue items and the comparator-unavailable
    warning — the same shape a mid-loop exception already produced.

    Issue athenaeum#2468 removed this pass's per-run attribution snapshot
    (:mod:`athenaeum.wiki_dedupe_attribution`'s ``write_attribution_report``)
    — nothing outside its own tests read it. The return value below covers
    only the DECIDED pairs.

    Returns:
        A list of dicts, one per pair this call actually decided a verdict
        for (fresh/memoized pairs are silently skipped — nothing new
        happened for them): ``pair`` (the ledger pair key), ``verdict``,
        ``action`` (the :class:`~athenaeum.verdict_effects.EffectResult`
        action token; omitted in dry-run, which never enacts anything), and
        ``sources`` (the two absolute page paths). This invariant is kept
        even for ``underdetermined`` pairs (issue athenaeum#1991): each such
        pair's own entry's ``action`` starts as ``"coordinate-pending"`` and
        is updated in place, once every cluster's pairs are examined, to the
        batched ``queue_coordinate_batch`` outcome (normally ``"queued"``)
        plus a ``batch_ref`` key naming the ONE queue item this pair's
        request ended up in — never a synthetic extra row.
    """
    knowledge_path = store.directory()
    resolved_config = config if config is not None else load_config(knowledge_path)
    wiki_root = knowledge_path / "wiki"
    # athenaeum#3919: readers of the wiki take the store, whose default wiki is
    # ``<knowledge root>/wiki``; ``wiki_root`` stays for the path uses below.
    wiki = store
    if not local.probe(wiki_root).is_dir:
        return []

    if not dry_run and lock is None:
        # athenaeum#4399: asked before any page is read, embedded or grouped,
        # because without a lock nothing that work produces can be used.
        # Start/done are still logged (athenaeum#398): the phase ran.
        heartbeat = PhaseHeartbeat(
            "wiki-dedupe", total=0, interval_s=resolve_heartbeat_interval(resolved_config)
        )
        heartbeat.start()
        log.warning(
            "wiki-page dedup: comparator pass skipped — no RunLock held and "
            "not a dry-run (ledgering a verdict requires the caller's "
            "already-acquired lock)"
        )
        heartbeat.done()
        return []

    # athenaeum#4228: the spend ceiling counts this pass's calls even when the
    # caller keeps no run-level figure of its own.
    usage = usage if usage is not None else TokenUsage()
    if provider is None:
        from athenaeum.provider import ProviderConfigError, resolve_provider

        try:
            provider = resolve_provider(resolved_config, knob="classify")
        except ProviderConfigError:
            provider = "anthropic"  # no client either way, so nothing is spent
    spend_checked_at = -1  # ``usage.api_calls`` at the last ceiling check

    resolved_threshold = (
        threshold
        if threshold is not None
        else resolve_cluster_threshold(store, resolved_config)
    )

    files = discover_wiki_dedupe_candidates(
        wiki,
        config=resolved_config,
        reader=content_reader_for(knowledge_path, resolved_config),
    )
    by_relpath: dict[str, AutoMemoryFile] = {}
    for am in files:
        try:
            wiki_resolved = local.probe(wiki_root).resolved
            relpath = local.probe(am.path).resolved.relative_to(wiki_resolved).as_posix()
        except ValueError:
            relpath = am.path.name
        by_relpath[relpath] = am

    # Issue athenaeum#2080 AC3: the cosine floor is a queue-side filter on a
    # decided ``duplicate`` -- it is read here, applied after the comparator
    # has ruled, and never reaches the comparator itself (athenaeum#715 bans
    # confidence as a verdict input).
    confidence_floor = resolve_wiki_dedupe_min_confidence(resolved_config)
    pair_embeddings: dict[str, list[float]] = {}

    def _out_of_time() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    # Issue athenaeum#2077: pairs a human already ruled on. Read at most once per
    # pass (athenaeum#4399), by whichever asks first: the rejected-pair filter
    # below or the pair loop.
    from athenaeum.prior_rulings import load_prior_rulings, match_rulings

    loaded_rulings: list[PriorRuling] | None = None

    def _load_rulings() -> list[PriorRuling]:
        nonlocal loaded_rulings
        if loaded_rulings is None:
            loaded_rulings = load_prior_rulings(wiki)
        return loaded_rulings

    # The time limit also covers the embedding before the pair loop. On a
    # large store that took minutes, and the only check sat in the loop
    # after it. Checked between embedding batches.
    try:
        clusters = find_wiki_page_clusters(
            wiki,
            threshold=resolved_threshold,
            embedding_provider=embedding_provider,
            config=resolved_config,
            out_embeddings=pair_embeddings,
            # A dry run writes nothing, and that includes the embedding cache.
            cache_dir=None if dry_run else cache_dir,
            should_stop=_out_of_time,
            load_rulings=_load_rulings,
        )
    except WikiDedupOutOfTime as exc:
        log.warning("wiki-dedupe: time limit reached before the pair loop (%s)", exc)
        if out_stop is not None:
            out_stop["reason"] = STOP_REASON_DEADLINE
            out_stop["pairs_examined"] = 0
        return []

    # Issue athenaeum#2132 (AC2): the denominator for ``pairs_remaining``, and
    # the only place the full candidate-pair count is knowable before the
    # loop starts spending on it. Mirrors the loop's own member filter
    # (``relpath in by_relpath``) and its ``len(members) < 2`` skip exactly,
    # so examined + remaining always sums to this figure.
    total_pairs = 0
    for _c in clusters:
        _n_members = sum(1 for _rp in _c.member_paths if _rp in by_relpath)
        if _n_members >= 2:
            total_pairs += _n_members * (_n_members - 1) // 2
    pairs_examined = 0
    conflicts_dropped = 0  # athenaeum#4158
    # athenaeum#4226: decided pairs owed a model call, and those given one.
    owed_pairs: set[str] = set()
    paid_pairs: set[str] = set()
    set_aside: set[str] = set()
    given_up: set[str] = set()  # athenaeum#4226: answers never read
    unshown_first_tries: set[str] = set()  # their second try is a later pass's
    stop_reason = STOP_REASON_COMPLETED

    t1_rescreen_pending = False

    def _publish_stop() -> None:
        """Issue athenaeum#2132 (AC2): hand the caller this pass's exit reason
        and what it left behind. Called from the ``finally`` below (and the
        zero-cluster early return) so a mid-loop exception still reports
        whatever was examined."""
        if out_stop is None:
            return
        out_stop["reason"] = stop_reason
        if t1_rescreen_pending:  # athenaeum#4193
            out_stop["t1_rescreen_pending"] = True
        out_stop["pairs_examined"] = pairs_examined
        out_stop["pairs_remaining"] = max(total_pairs - pairs_examined, 0)
        if conflicts_dropped:
            out_stop["conflicts_dropped"] = conflicts_dropped
        waiting = len((owed_pairs - paid_pairs) | unshown_first_tries)
        if waiting:
            out_stop["pairs_waiting"] = waiting
        if set_aside:
            out_stop["pairs_set_aside"] = len(set_aside)
        if given_up:
            out_stop["pairs_given_up"] = len(given_up)

    def _exhausted() -> str | None:
        """The run-level budget/deadline check applied BETWEEN pairs (issue
        athenaeum#2132 AC1). Returns the ``reason`` token to stop on, or
        ``None`` to keep going. Budget before deadline only so a run that
        tripped both reports the cheaper-to-act-on one; neither is advisory."""
        if (
            max_api_calls is not None
            and usage is not None
            and usage.api_calls >= max_api_calls
        ):
            return STOP_REASON_BUDGET
        if deadline is not None and time.monotonic() >= deadline:
            return STOP_REASON_DEADLINE
        # athenaeum#4228: asked again only when a call was made since the last
        # answer, so a long run of decided pairs does not re-read the ledger.
        nonlocal spend_checked_at
        if usage.api_calls != spend_checked_at:
            spend_checked_at = usage.api_calls
            ceiling = spend.ceiling_tripped(
                usage, provider=provider, config=resolved_config, store=store
            )
            if ceiling is not None:
                log.error("Spend ceiling reached (%s) — stopping early", ceiling)
                return STOP_REASON_SPEND
        return None

    # Issue athenaeum#398: this pass (athenaeum#290) is one of the post-compile dark zones —
    # a wedge examining a candidate cluster previously produced zero log
    # output. Emit start/done even with zero candidate clusters so a
    # watchdog can see the phase ran.
    heartbeat_interval = resolve_heartbeat_interval(resolved_config)
    heartbeat = PhaseHeartbeat(
        "wiki-dedupe", total=len(clusters), interval_s=heartbeat_interval
    )
    heartbeat.start()

    # ``writes_attribution`` originally also gated this pass's per-run
    # attribution snapshot (issue athenaeum#1243); issue athenaeum#2468
    # removed that snapshot (nothing outside its own tests read it). The
    # flag survives as the general "is this actually running for real"
    # gate — a dry run decides and enacts nothing, and a run skipped for
    # want of a lock examines nothing — reused below for the
    # effort-budget-breach computation.
    writes_attribution = not dry_run and lock is not None

    if not clusters:
        _publish_stop()  # issue athenaeum#2132: ran, examined zero pairs
        heartbeat.done()
        return []

    # Issue athenaeum#1996 (delegation ratchet guard 1): resolve the decision
    # queue's effort-budget breach state ONCE for this whole run, not once
    # per pair -- `enact_verdict_effect`'s auto-apply authorization check
    # needs it, but re-deriving it inside that per-pair call would mean
    # re-listing the entire pending-decisions queue for every candidate pair
    # this cluster pass examines. Only computed for a run that can actually
    # enact a fold (`writes_attribution`, the "really running" gate) -- a dry
    # run never calls `enact_verdict_effect` with auto-apply armed, so there
    # is nothing for this value to gate.
    effort_budget_breach = False
    if writes_attribution:
        try:
            from athenaeum.decision_budget import budget_report
            from athenaeum.decision_settings import (
                resolve_decisions_budget_decision_minutes_p50_max,
                resolve_decisions_budget_decision_minutes_p95_max,
                resolve_decisions_budget_item_age_p95_days_max,
                resolve_decisions_budget_items_per_day_max,
                resolve_decisions_budget_window_days,
                resolve_decisions_max_item_context_tokens,
                resolve_decisions_max_sources_per_merge,
            )

            pending_items = list_pending(
                wiki,
                max_sources_per_merge=resolve_decisions_max_sources_per_merge(
                    resolved_config
                ),
                max_item_context_tokens=resolve_decisions_max_item_context_tokens(
                    resolved_config
                ),
            )
            budget = budget_report(
                wiki,
                pending_items,
                items_per_day_max=resolve_decisions_budget_items_per_day_max(
                    resolved_config
                ),
                decision_minutes_p50_max=resolve_decisions_budget_decision_minutes_p50_max(
                    resolved_config
                ),
                decision_minutes_p95_max=resolve_decisions_budget_decision_minutes_p95_max(
                    resolved_config
                ),
                item_age_p95_days_max=resolve_decisions_budget_item_age_p95_days_max(
                    resolved_config
                ),
                window_days=resolve_decisions_budget_window_days(resolved_config),
                # The authoritative recording of overflow shapes belongs to
                # the operator-facing surfaces (`athenaeum decisions budget` /
                # `athenaeum status`, issue athenaeum#1990) that already call
                # `budget_report` for every figure, not to this dedupe pass
                # reading just the one `breach` boolean it needs.
                record_shapes=False,
            )
            effort_budget_breach = bool(budget.get("breach"))
        except Exception as exc:  # noqa: BLE001 — best-effort: a read hiccup
            # here must never take the whole dedupe pass down. Failing OPEN
            # (breach=False, i.e. no extra refusal) rather than failing
            # closed matches every other budget-instrumentation call site's
            # "must never break the pipeline" posture (see status.py) --
            # this guard only ever makes auto-apply MORE conservative, never
            # less, so a missed breach signal degrades to pre-athenaeum#1996
            # behavior rather than a new outage.
            log.warning(
                "wiki-page dedup: effort-budget breach check skipped (%s): %s",
                type(exc).__name__,
                exc,
            )

    # Issue athenaeum#2077: applied per pair below, before any comparison (and so
    # before any LLM call, ledger write or queue item) is spent on a pair
    # already answered.
    from athenaeum.merge_settings import resolve_rejected_merge_cooldown_days

    prior_rulings = _load_rulings()
    rejected_cooldown_days = resolve_rejected_merge_cooldown_days(resolved_config)

    # Issue athenaeum#2093: T1 reasoning screen, armed only by its OWN
    # default-OFF knob (a dry run never reaches the T1 call: the pair loop
    # ``continue``s before it). The
    # context is built once per run and REUSES this pass's own ``client`` (the
    # ``classify``-knob client the caller already built) -- no second client
    # construction. T1 is consulted per pair only AFTER the prior-ruling check
    # (athenaeum#2077) and the confidence floor (athenaeum#2080), see below.
    t1_screen: ClusterScreenContext | None = None
    t1_manifest: Any = None
    t1_known_rejects: set[str] = set()
    t1_old_rejects: set[str] = set()
    if resolve_reasoning_tier_auditing_enabled(resolved_config):
        from athenaeum.provider import ProviderConfigError, resolve_provider
        from athenaeum.reasoning_tiers import (
            T1_SCREEN_VERSION,
            T1_TIER_NAME,
            answers_current_screen,
            load_authority_manifest_for_pipeline,
            read_reasoning_tier_decisions,
        )

        try:
            t1_provider = resolve_provider(resolved_config, knob="reasoning_t1")
        except ProviderConfigError:
            t1_provider = ""
        t1_screen = ClusterScreenContext(
            store=store,
            provider=t1_provider,
            client=None,
            dry_run=dry_run,
        )
        t1_manifest = load_authority_manifest_for_pipeline(store, config=resolved_config)
        # A pair T1 already rejected stays a ledgered ``duplicate`` with no
        # fold evidence, so it would look "fresh and unenacted" on every run
        # and re-spend a Gate 2 redo plus a T1 call each time. The decision
        # log is the memo: skip the redo for a pair it already rejected.
        t1_log = read_reasoning_tier_decisions(wiki, tier=T1_TIER_NAME)
        # athenaeum#4193: a reject made under earlier rules is screened again,
        # and stands until that screen answers.
        t1_answered = {
            str(r.get("proposal_id")) for r in t1_log if answers_current_screen(r)
        }
        t1_known_rejects = {
            str(r.get("proposal_id"))
            for r in t1_log
            if r.get("decision") == "reject"
            and r.get("screen_version") == T1_SCREEN_VERSION
        }
        t1_old_rejects = {
            str(r.get("proposal_id")) for r in t1_log if r.get("decision") == "reject"
        } - t1_answered

    results: list[dict[str, Any]] = []

    # Issue athenaeum#1991: one shared sink for every ``underdetermined``
    # pair this run decides, across every cluster — NOT flushed per cluster.
    # ``record_comparison`` ledgers the verdict before this call site's
    # effect runs, so a pair decided this run is already "fresh" on the
    # next one; if a mid-loop exception discarded a per-cluster sink along
    # with everything after it, that pair's coordinate request would be
    # lost permanently rather than merely delayed. Flushed exactly once, in
    # the ``finally`` below, so a partial run still queues whatever it
    # decided.
    coordinate_members: list[dict[str, Any]] = []

    # Issue athenaeum#1245 (QA review finding 2): reset this pass's own
    # content_relation-unavailable count/latch before the loop starts, so this
    # pass reports its OWN occurrences even if an earlier pass already flushed
    # in this same process.
    begin_content_relation_unavailable_tracking()
    # athenaeum#2619: a merge never crosses a surface, so a pair whose two pages
    # live on different surfaces is never proposed.
    surface_locator = locator_for(wiki, config)

    def _members(cluster: Any) -> list[AutoMemoryFile]:
        return [by_relpath[rp] for rp in cluster.member_paths if rp in by_relpath]

    ledger = LedgerIndex(store)
    failed_before = {} if dry_run else _read_failed_comparisons(cache_dir)
    provider_failures: list[set[str]] = []  # the pages of each, since the last answer
    memory = _PageMemory()
    deferred: list[tuple[tuple[str, str], _Owed]] = []  # undecided, failed before
    in_tail = False
    room = 0  # places the owed queues left unused

    def _owed_queues() -> tuple[list[_Owed], list[_Owed], list[_Owed]]:
        """Second tries, changed pairs, and those that failed before: each in
        the order to take them, cut to its cap for this pass. Nothing is called."""
        read: dict[Path, ComparatorPage | None] = {}

        def _page(path: Path) -> ComparatorPage | None:
            if path not in read:
                try:
                    read[path] = memory.page(path)
                except (OSError, UnicodeDecodeError):
                    read[path] = None  # the pair loop reports it
            return read[path]

        found: dict[str, list[tuple[tuple[Any, ...], _Owed]]] = {
            "retry": [],
            "changed": [],
            "failed": [],
        }
        for cluster in clusters:
            for am_a, am_b in combinations(_members(cluster), 2):
                if _out_of_time():
                    break
                path_a = local.probe(am_a.path).resolved
                path_b = local.probe(am_b.path).resolved
                sources = [str(path_a), str(path_b)]
                page_a, page_b = _page(path_a), _page(path_b)
                if page_a is None or page_b is None:
                    continue
                if is_tombstone(page_a.meta) or is_tombstone(page_b.meta):
                    continue
                key = make_pair_key(page_a.id, page_b.id)
                previous = ledger.lookup(key)
                if previous is None or key in owed_pairs:
                    continue
                # What the pair loop would skip is never owed a call.
                matched = match_rulings(
                    prior_rulings, sources, cooldown_days=rejected_cooldown_days
                )
                if (
                    (
                        surface_locator.surfaces
                        and not same_surface(surface_locator, path_a, path_b)
                    )
                    or cross_class_precheck(sources, read_class=memory.memory_class)
                    is not None
                    or matched.in_force is not None
                ):
                    continue
                if matched.expired is not None:
                    page_a, page_b = _lift_lapsed_rejection(page_a, page_b)
                why = pending_comparison(previous, page_a, page_b)
                if not why:
                    continue
                failure = failed_before.get(key)
                if _same_bodies(failure, page_a, page_b) and _unparsed(failure) >= UNPARSED_TRIES:
                    given_up.add(key)
                    continue
                owed_pairs.add(key)
                if failure is not None and _same_bodies(failure, page_a, page_b):
                    order_failed = (str(failure.get("at")), key)
                    found["failed"].append((order_failed, (cluster, am_a, am_b)))
                    continue
                order = (backlog_rank(previous, page_a, page_b), previous.at, key)
                found[why].append((order, (cluster, am_a, am_b)))
        retry, changed, failed = (
            [owed for _, owed in sorted(found[name], key=lambda item: item[0])]
            for name in ("retry", "changed", "failed")
        )
        retry = retry[:RETRY_UNSHOWN_PAIRS_PER_PASS]
        # A row that cannot tell whether a body moved would otherwise wait for
        # as long as rows that can keep arriving: it has a fifth of the places.
        ranked = sorted(found["changed"], key=lambda item: item[0])
        known = [owed for order, owed in ranked if order[0] == 0]
        unsure = [owed for order, owed in ranked if order[0] != 0]
        unsure = unsure[: max(REOPEN_PAIRS_PER_PASS // 5, REOPEN_PAIRS_PER_PASS - len(known))]
        known = known[: REOPEN_PAIRS_PER_PASS - len(unsure)]
        changed = []
        while known or unsure:  # one in five, so a pass cut short takes some too
            changed += known[:4] + unsure[:1]
            known, unsure = known[4:], unsure[1:]
        # Pairs that failed also get the room the untried queues leave unused,
        # so they come back quickly once a provider outage ends.
        unused = (RETRY_UNSHOWN_PAIRS_PER_PASS - len(retry)) + (
            REOPEN_PAIRS_PER_PASS - len(changed)
        )
        nonlocal room
        room = max(0, unused - max(0, len(failed) - FAILED_PAIRS_PER_PASS))
        return retry, changed, failed[: FAILED_PAIRS_PER_PASS + unused]

    def _work() -> Iterator[tuple[Any, Any, bool]]:
        retry, changed, failed = ([], [], []) if dry_run else _owed_queues()
        # athenaeum#4226: a share of the pass goes to owed pairs before any
        # other, so new pairs that fill every limit cannot hold them back.
        first: list[_Owed] = []
        later: list[_Owed] = []
        for queue in (retry, changed):
            share = math.ceil(len(queue) * RESERVED_SHARE)
            first += queue[:share]
            later += queue[share:]
        calls_then = usage.api_calls
        call_limit = None
        if max_api_calls is not None:
            left = max_api_calls - calls_then
            call_limit = calls_then + (max(1, int(left * RESERVED_SHARE)) if left > 1 else 0)
        time_limit = None
        if deadline is not None:
            now = time.monotonic()
            time_limit = now + (deadline - now) * RESERVED_SHARE
        for position, (cluster, am_a, am_b) in enumerate(first):
            if (call_limit is not None and usage.api_calls >= call_limit) or (
                time_limit is not None and time.monotonic() >= time_limit
            ):
                later = first[position:] + later
                break
            yield cluster, [(am_a, am_b)], True
        for cluster in clusters:
            heartbeat.tick(cluster.cluster_id)
            members = _members(cluster)
            if len(members) >= 2:
                yield cluster, combinations(members, 2), False
        for cluster, am_a, am_b in later:
            yield cluster, [(am_a, am_b)], True
        nonlocal in_tail
        in_tail = True  # from here on every pair is known to have failed before
        again = [owed for _, owed in sorted(deferred, key=lambda item: item[0])]
        for cluster, am_a, am_b in failed + again[: FAILED_PAIRS_PER_PASS + room]:
            yield cluster, [(am_a, am_b)], True

    try:
        for cluster, pairs, reopening in _work():
            for am_a, am_b in pairs:
                # Issue athenaeum#2132 (AC1): the run-level API-call budget and
                # the run wall-clock deadline, checked BETWEEN candidate
                # pairs and BEFORE anything is spent on this one — so a
                # caller that arrives already at its cap examines zero
                # pairs rather than one more. Both caps were advisory for
                # this phase before this issue: a single run made 3980
                # Gate-2 calls against a cap of 150 and spent 16,386s
                # against a 3600s deadline, because the only check was the
                # caller's, after this whole pass returned.
                _trip = _exhausted()
                if _trip is not None:
                    stop_reason = _trip
                    log.warning(
                        "wiki-page dedup: stopping early (reason=%s) after %d "
                        "of %d candidate pair(s) — the remaining %d pair(s) "
                        "are left for the next run, undecided",
                        stop_reason,
                        pairs_examined,
                        total_pairs,
                        max(total_pairs - pairs_examined, 0),
                    )
                    break
                if not reopening:
                    pairs_examined += 1

                path_a = local.probe(am_a.path).resolved
                path_b = local.probe(am_b.path).resolved
                sources = [str(path_a), str(path_b)]
                # Issue athenaeum#2080 AC3: this pair's embedding cosine,
                # recorded on every decided result. ``None`` only when
                # a vector is missing, which clustering makes unreachable.
                vec_a = pair_embeddings.get(str(am_a.path))
                vec_b = pair_embeddings.get(str(am_b.path))
                pair_confidence: float | None = (
                    round(cosine(vec_a, vec_b), 4)
                    if vec_a is not None and vec_b is not None
                    else None
                )

                # Issue athenaeum#433: type-compatibility precheck, kept as a
                # pre-comparator filter (see module docstring) since the
                # comparator's own MEMORY_CLASS dimension is not yet ENFORCED.
                # A cross-class pair is skipped entirely — no proposal, no
                # ledger entry, no LLM call.
                if surface_locator.surfaces and not same_surface(
                    surface_locator, path_a, path_b
                ):
                    # athenaeum#3302: with an access policy configured, the pair
                    # becomes a question only readers of both stores can see
                    # (references, never values). Everything else is skipped as before.
                    if not dry_run:
                        _queue_cross_store_question(
                            surface_locator, config, cache_dir, path_a, path_b
                        )
                    log.info(
                        "wiki-page dedup: cross-store pair skipped: %s / %s",
                        path_a,
                        path_b,
                    )
                    continue

                rejection = cross_class_precheck(sources, read_class=memory.memory_class)
                if rejection is not None:
                    log.info(
                        "wiki-page dedup: cross-class pair skipped (%s): %s / %s",
                        rejection.reason,
                        path_a,
                        path_b,
                    )
                    continue

                matched = match_rulings(
                    prior_rulings, sources, cooldown_days=rejected_cooldown_days
                )
                ruling = matched.in_force
                if ruling is not None:
                    log.info(
                        "wiki-page dedup: pair not re-proposed (%s): %s / %s",
                        ruling.describe(),
                        path_a,
                        path_b,
                    )
                    continue

                # Issue athenaeum#2094 (AC2): the cooldown lapsed, so this pair is
                # a fresh question -- but ``enact_verdict_effect`` below still
                # gets told about the earlier rejection (issue athenaeum#2101).
                earlier_ruling = (
                    f"Earlier ruling on this pair ({matched.expired.merge_id}): "
                    f"{matched.expired.describe()}; the rejection cooldown has "
                    "since lapsed."
                    if matched.expired is not None
                    else ""
                )

                try:
                    page_a = memory.page(path_a)
                    page_b = memory.page(path_b)
                except (OSError, UnicodeDecodeError) as exc:
                    log.warning(
                        "wiki-page dedup: could not read pair for comparison "
                        "(%s / %s): %s",
                        path_a,
                        path_b,
                        exc,
                    )
                    continue

                if is_tombstone(page_a.meta) or is_tombstone(page_b.meta):
                    # A folded page is a stub: comparing it costs a call for nothing.
                    log.info("wiki-page dedup: folded pair skipped: %s / %s", path_a, path_b)
                    continue

                if matched.expired is not None:
                    page_a, page_b = _lift_lapsed_rejection(page_a, page_b)

                if dry_run:
                    from athenaeum.comparator import compare_pages

                    dry_outcome = compare_pages(
                        page_a, page_b, client=client, config=resolved_config, usage=usage
                    )
                    if dry_outcome.verdict is not None:
                        results.append(
                            {
                                "pair": "|".join(sorted((page_a.id, page_b.id))),
                                "verdict": dry_outcome.verdict,
                                "confidence": pair_confidence,
                                "sources": sources,
                            }
                        )
                    continue

                assert lock is not None  # guarded above
                key = make_pair_key(page_a.id, page_b.id)
                failure = failed_before.get(key)
                if failure is not None and client is not None and not reopening:
                    held = ledger.lookup(key)
                    if _same_bodies(failure, page_a, page_b) and (held is None or held.stale):
                        if _unparsed(failure) >= UNPARSED_TRIES:
                            given_up.add(key)
                        else:
                            owed_pairs.add(key)
                            order = (str(failure.get("at")), key)
                            deferred.append((order, (cluster, am_a, am_b)))
                        continue
                calls_before = usage.api_calls
                record = record_comparison(
                    store,
                    page_a,
                    page_b,
                    client=client,
                    config=resolved_config,
                    usage=usage,
                    lock=lock,
                    reopen_declared_rejection=matched.expired is not None,
                    may_reopen_changed=reopening,
                    may_retry_unshown=reopening,
                    index=ledger,
                )
                if client is not None:
                    reason = str(record.get("reason") or "")
                    unparsed = reason.startswith("detector-")
                    if not record["ok"] and (unparsed or reason == "llm-unavailable"):
                        tries = _unparsed(failure) if _same_bodies(failure, page_a, page_b) else 0
                        failed_before[key] = {
                            "at": datetime.now(timezone.utc).isoformat(),
                            "content_hashes": sorted(
                                (content_hash(page_a.body), content_hash(page_b.body))
                            ),
                            "unparsed": tries + unparsed,
                        }
                        _write_failed_comparisons(cache_dir, failed_before)
                        if tries + unparsed >= UNPARSED_TRIES:
                            given_up.add(key)
                            owed_pairs.discard(key)
                    elif (
                        record["ok"]
                        and record.get("skipped") is None
                        and failed_before.pop(key, None) is not None
                    ):
                        _write_failed_comparisons(cache_dir, failed_before)
                if client is not None and record.get("reason") == "llm-unavailable":
                    provider_failures.append({page_a.id, page_b.id})
                    recent = provider_failures[-PROVIDER_ERRORS_END_PASS:]
                    if in_tail:
                        continue  # only pairs already known to fail are left
                    # Failures that all involve one page say nothing about the provider.
                    if len(recent) >= PROVIDER_ERRORS_END_PASS and not set.intersection(
                        *recent
                    ):
                        stop_reason = STOP_REASON_PROVIDER
                        log.error(
                            "wiki-page dedup: %d comparisons in a row got no answer from "
                            "the provider — stopping early; the rest wait for the next run",
                            len(recent),
                        )
                        break
                elif usage.api_calls > calls_before:
                    provider_failures.clear()
                if record.get("skipped") == "waiting":
                    if record["pair"] not in given_up:
                        owed_pairs.add(record["pair"])
                    continue
                if record.get("skipped") == "unstated" or (
                    record.get("outcome") is not None
                    and record["outcome"].dropped_conflict == _CLAIMS_NOT_STATED
                ):
                    set_aside.add(record["pair"])
                if (
                    record.get("outcome") is not None
                    and record["outcome"].dropped_conflict == CONFLICT_UNSUBSTANTIATED
                ):
                    unshown_first_tries.add(record["pair"])
                if reopening and record["ok"]:
                    paid_pairs.add(record["pair"])
                elif record["pair"] in paid_pairs:
                    continue  # decided earlier in this pass
                if not record["ok"]:
                    # ``record_comparison``'s own docstring says "nothing
                    # ledgered" here: Gate 2 unavailable, or Gate 1 could not
                    # settle the pair.
                    continue
                # Issue athenaeum#2080 AC3 (review fix): the confidence floor is a
                # QUEUE-side gate over a DURABLE verdict (athenaeum#715 bans
                # confidence as a verdict input), so it must be re-applied to a
                # memoized-fresh ``duplicate`` too -- otherwise a pair archived
                # under a high floor stays "fresh" and a later lowered floor can
                # never resurface it. "Archived, not yet enacted" is read off the
                # absence of the pair's fold-evidence file (the first thing
                # ``_apply_duplicate`` writes).
                below_floor = bool(
                    pair_confidence is not None
                    and confidence_floor > 0.0
                    and cluster.embedder == EMBEDDER_CHROMADB_DEFAULT
                    and pair_confidence < confidence_floor
                )
                t1_target = _t1_target_name(page_a, path_a)
                fresh_unenacted_duplicate = (
                    record.get("skipped") == "fresh"
                    and record.get("verdict") == VERDICT_DUPLICATE
                    and (
                        t1_screen is None
                        or t1_pair_proposal_id(sources, t1_target) not in t1_known_rejects
                    )
                    and not local.probe(
                        wiki_root / FOLD_EVIDENCE_DIRNAME / f"{record['pair']}.md"
                    ).exists
                )
                if fresh_unenacted_duplicate and not below_floor:
                    # Floor now passes (lowered, or the pair's cosine rose): the
                    # memoized verdict carries no CompareOutcome, so recompute
                    # it WITHOUT re-ledgering and enact only if it is still a
                    # duplicate.
                    from athenaeum.comparator import compare_pages

                    redo = compare_pages(
                        page_a,
                        page_b,
                        client=client,
                        config=resolved_config,
                        usage=usage,
                    )
                    if redo.verdict == VERDICT_DUPLICATE:
                        record["outcome"] = redo
                        record["skipped"] = None
                    elif redo.verdict is not None:
                        # Issue athenaeum#2095: the redo disagrees. Ledger it
                        # (newest entry wins) and enact it as the fresh
                        # decision it is, so the pair stops being a
                        # memoized-unenacted ``duplicate`` and the next run
                        # does not spend another Gate 2 call on it. The
                        # verdict is the comparator's; confidence stays out
                        # (athenaeum#715). ``verdict is None`` (Gate 2
                        # unavailable) makes no call worth memoizing and
                        # stays retryable.
                        record["verdict"] = ledger_outcome(
                            store, page_a, page_b, redo, lock=lock
                        )
                        # A folded tombstone must not be re-flagged live by
                        # enacting a queue effect (review finding): ledger
                        # only, and fall through as memoized-fresh.
                        if not (is_tombstone(page_a.meta) or is_tombstone(page_b.meta)):
                            record["outcome"] = redo
                            record["skipped"] = None
                # Still below the floor: fall past the fresh branch so the
                # archive row is re-recorded below.
                if record.get("skipped") == "fresh" and not (
                    fresh_unenacted_duplicate and below_floor
                ):
                    # Decided on a PRIOR run and still fresh, so this run
                    # deliberately did not re-decide it.
                    continue
                # Issue athenaeum#2080 AC3: a ``duplicate`` (fresh-decided or memoized) whose
                # pair cosine is below the configured floor is ARCHIVED, not
                # enacted -- no fold evidence, no queue item, and (crucially) no
                # auto-apply authorization to evaluate. Only the real embedder's
                # cosines are gated on: the hashing-trick fallback embedder's
                # scores are on a different scale, so a floor calibrated on
                # MiniLM vectors would be meaningless against them.
                if record["verdict"] == VERDICT_DUPLICATE and below_floor:
                    results.append(
                        {
                            "pair": record["pair"],
                            "verdict": record["verdict"],
                            "action": "archived-below-confidence-floor",
                            "confidence": pair_confidence,
                            "sources": sources,
                        }
                    )
                    log.info(
                        "wiki-page dedup: duplicate %s archived, below_confidence_floor "
                        "(%.4f < %.4f)",
                        record["pair"],
                        pair_confidence,
                        confidence_floor,
                    )
                    continue
                outcome = record.get("outcome")
                if outcome is None:
                    # Defensive: ``ok=True`` and not fresh should always carry
                    # an outcome. If that contract ever breaks, skip the pair
                    # rather than mishandling it.
                    continue
                # Issue athenaeum#2093: T1 screens a ``duplicate`` verdict that
                # survived BOTH the prior-ruling check (athenaeum#2077, above)
                # and the confidence floor (athenaeum#2080, above), so it spends
                # a call only on a pair that would otherwise reach the queue.
                # ADVISORY and suppress-only: a confident reject skips the
                # fold-evidence write and queue item (the verdict stays
                # ledgered); a pass-up or any degradation proceeds to the
                # normal enact below. T1 never approves or applies anything.
                t1_rejected = False
                if t1_screen is not None and record["verdict"] == VERDICT_DUPLICATE:
                    try:
                        t1_rejected = t1_rejects_pair_paths(
                            sources,
                            cluster_id=cluster.cluster_id,
                            config=resolved_config,
                            usage=usage,
                            screen=replace(t1_screen, merge_target_name=t1_target),
                            authority_manifest=t1_manifest,
                            fallback_client=client,
                        )
                    except Exception as exc:  # noqa: BLE001 - T1 is advisory
                        # A provider/transient error must never abort the pass
                        # or drop later pairs: proceed as if unscreened.
                        log.warning(
                            "wiki-page dedup: T1 screen failed for %s (%s: %s); "
                            "proceeding unscreened",
                            record["pair"],
                            type(exc).__name__,
                            exc,
                        )
                if (
                    t1_screen is not None
                    and not t1_rejected
                    and fresh_unenacted_duplicate
                    and t1_pair_proposal_id(sources, t1_target) in t1_old_rejects
                    and not any(
                        answers_current_screen(r)
                        and str(r.get("proposal_id"))
                        == t1_pair_proposal_id(sources, t1_target)
                        for r in read_reasoning_tier_decisions(wiki, tier=T1_TIER_NAME)
                    )
                ):
                    # No answer (a failed call, the spend ceiling): keep the old
                    # reject and screen again on a later run.
                    t1_rescreen_pending = True
                    continue
                if t1_rejected:
                    results.append(
                        {
                            "pair": record["pair"],
                            "verdict": record["verdict"],
                            # athenaeum#4193: a page folded since discovery is
                            # dropped by the screen before any model call.
                            "action": "tombstone-dropped"
                            if tombstoned_sources(sources)
                            else "t1-rejected",
                            "confidence": pair_confidence,
                            "sources": sources,
                        }
                    )
                    continue
                # Issue athenaeum#716: enact_verdict_effect is apply_verdict_effect
                # plus the authorized-duplicate auto-fold execution (see
                # athenaeum.auto_apply's module docstring) -- same shape,
                # same return type, for every verdict this call site already
                # handles. cache_dir/search_backend/embedding_model are left
                # at their defaults (None): resolve_merge's own docstring
                # calls the vector-purge hygiene they gate "opportunistic,
                # never a hard dependency of resolving a merge", and this
                # call site does not otherwise thread a search backend
                # through this function today.
                # Issue athenaeum#1991: ``coordinate_sink`` defers an
                # ``underdetermined`` pair's queueing to the shared
                # ``coordinate_members`` sink (flushed once, batched, in the
                # ``finally`` below) instead of letting this call site queue
                # one item per pair_key, exactly the path this issue
                # replaces. Every other verdict ignores the sink.
                effect = enact_verdict_effect(
                    page_a,
                    page_b,
                    outcome,
                    store=wiki,
                    path_a=path_a,
                    path_b=path_b,
                    config=resolved_config,
                    coordinate_sink=coordinate_members,
                    effort_budget_breach=effort_budget_breach,
                    # Issue athenaeum#2101: the human reviewing the queued
                    # fold sees the earlier rejection too.
                    earlier_ruling=earlier_ruling,
                )
                if effect.action == CONFLICT_DROPPED_ACTION:
                    # athenaeum#4158: ``ledger_outcome`` already wrote the pair
                    # as the drop, not as a contradiction nobody showed.
                    conflicts_dropped += 1
                if effect.action == "coordinate-pending" and coordinate_members:
                    coordinate_members[-1]["cluster_id"] = cluster.cluster_id
                results.append(
                    {
                        "pair": record["pair"],
                        "verdict": record["verdict"],
                        "action": effect.action,
                        "confidence": pair_confidence,
                        "sources": sources,
                    }
                )
                log.info(
                    "wiki-page dedup: comparator verdict=%s action=%s%s for %s",
                    record["verdict"],
                    effect.action,
                    f" dropped={outcome.dropped_conflict}" if outcome.dropped_conflict else "",
                    record["pair"],
                )

            # Issue athenaeum#2132 (AC1): the inner ``break`` above only leaves
            # THIS cluster's pair loop; carry the stop out to the cluster
            # loop too, or an exhausted run would keep walking every
            # remaining cluster one wasted pair at a time.
            if stop_reason != STOP_REASON_COMPLETED:
                break
    finally:
        # Issue athenaeum#1245 (QA review finding 1): in a `finally` so a
        # mid-loop exception (e.g. record_comparison's ledger I/O) still gets a
        # summary WARNING of whatever this partial pass accumulated, instead of
        # silently discarding the count along with the exception.
        flush_content_relation_unavailable_warning()
        # Issue athenaeum#1991: flush every ``underdetermined`` pair this run
        # decided into one or more BATCHED queue items — never one per
        # pair_key, for the same reason: ``record_comparison`` already
        # ledgered these pairs' verdicts, so a mid-loop exception must not
        # drop their coordinate requests along with it (they would read as
        # "fresh" and be silently skipped on the next run otherwise).
        # Grouped by cluster first (each cluster's members never mix with
        # another cluster's in one batch), then by
        # ``_coordinate_batches_for_cluster``'s per-claim/per-cluster rule.
        #
        # This never appends a synthetic extra row to ``results`` — the
        # per-pair entry each ``underdetermined`` pair already got in the
        # main loop above (``action="coordinate-pending"``) is updated IN
        # PLACE with the batch's real action and a ``batch_ref``, keeping
        # this function's documented "one entry per decided pair" contract
        # exactly as it was before this issue.
        #
        # Wrapped in try/except: a failure here must not swallow a real
        # exception already propagating out of the main loop, nor skip the
        # ``_publish_stop()`` / ``heartbeat.done()`` that still need to run.
        if coordinate_members:
            try:
                pair_to_result = {
                    r["pair"]: r for r in results if r.get("verdict") == VERDICT_UNDERDETERMINED
                }
                by_cluster: dict[str, list[dict[str, Any]]] = {}
                for member in coordinate_members:
                    by_cluster.setdefault(member.get("cluster_id", ""), []).append(member)
                for cluster_members in by_cluster.values():
                    for batch in _coordinate_batches_for_cluster(cluster_members):
                        batch_effect = queue_coordinate_batch(
                            batch, store=wiki, config=resolved_config
                        )
                        batch_ref = batch_effect.details.get("batch_ref")
                        for member in batch:
                            r = pair_to_result.get(member["pair_key"])
                            if r is not None:
                                r["action"] = batch_effect.action
                                r["batch_ref"] = batch_ref
            except Exception:
                log.exception(
                    "wiki-page dedup: failed to flush %d pending coordinate "
                    "request(s) into a batched queue item — their pairs are "
                    "already ledgered (verdict=underdetermined) and will "
                    "read as fresh on the next run; pairs affected: %s",
                    len(coordinate_members),
                    sorted({m["pair_key"] for m in coordinate_members}),
                )
        # Issue athenaeum#2132 (AC2): in the SAME ``finally``, for the same
        # reason — a mid-loop exception still reports what this partial pass
        # examined instead of discarding the count along with the exception.
        _publish_stop()
        heartbeat.done()
    return results
