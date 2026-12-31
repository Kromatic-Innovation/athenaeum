# SPDX-License-Identifier: Apache-2.0
"""Resolved-contradiction fingerprint cache (issue athenaeum#198).

The contradiction detector compares passage PAIRS per page, so an
already-adjudicated claim re-escalates as a brand-new pending question on
every new page that carries it. This module gives a settled claim-pair a
stable, page-independent fingerprint and a small append-only cache so the
escalation pass can suppress conflicts that a human (or the auto-apply lane)
already resolved.

Two pieces:

- :func:`claim_pair_fingerprint` — an ORDER-INDEPENDENT, normalization-stable
  hash over the two conflicting claim texts plus the conflict type. It reuses
  the ``sha1`` notion from :func:`athenaeum.answers._make_id` and the
  issue-athenaeum#157 source-memory-pair grouping (sort-then-hash) rather than
  inventing an unrelated id scheme. A *cosmetic* edit (whitespace, case) does
  NOT change the fingerprint; a *material* edit to either claim DOES — which
  is exactly the desired re-escalation trigger.

- The JSONL cache helpers (:func:`record_resolution`,
  :func:`load_resolved_records`) over ``raw/_resolved_contradictions.jsonl``.
  One JSON object per line, appended on every resolution (human OR auto).
  The ``resolved_by`` field ("human" | "agent" | "auto") is load-bearing for sibling
  athenaeum#199 (only human verdicts auto-apply there) — record it accurately.

The module deliberately has NO heavy imports so both the escalation path
(:mod:`athenaeum.tiers`) and the resolution path (:mod:`athenaeum.answer_ingest`,
auto-apply in :mod:`athenaeum.tiers`) can import it without a cycle.

**Layering:** L3 service. Module scope imports only stdlib. The
``from athenaeum.embedding import ...`` import inside :func:`find_resolved_record`
(below) is function-local for IMPORT COST, NOT to break a cycle:
:mod:`athenaeum.embedding` imports nothing from the package, so no cycle
exists either way. It is deferred so a caller who never reaches the
embedding-similarity strategy (fingerprint / member-key matches resolve
first) never pays the optional ``chromadb`` import cost just to use
this module's cheap hashing/JSONL helpers. The sibling
``from athenaeum.vecmath import cosine`` import in the same function is ALSO
function-local (for locality with the strategy-3 block it serves), but
:mod:`athenaeum.vecmath` is dependency-free (pure stdlib), so it carries none
of the optional-``chromadb``-extra import cost the ``embedding`` deferral exists
to avoid.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

from athenaeum import storage
from athenaeum.storage import local

log = logging.getLogger(__name__)

# Cache file lives under the knowledge root's ``raw/`` tree, beside the
# answers intake. It is append-only JSONL.
RESOLVED_CONTRADICTIONS_RELPATH = ("raw", "_resolved_contradictions.jsonl")

_WS_RE = re.compile(r"\s+")


def _normalize_claim(text: str) -> str:
    """Normalize a claim/passage for stable, cosmetic-churn-proof hashing.

    Trims, collapses internal whitespace runs to a single space, and
    casefolds. A cosmetic change (extra spaces, capitalization) maps to the
    same normalized string; a material wording change does not. Mirrors the
    sort-then-hash normalization the athenaeum#157 dedup key applies to passages.
    """
    return _WS_RE.sub(" ", (text or "").strip()).casefold()


def normalize_side(text: str) -> str:
    """Public alias for the per-side claim normalization (issue athenaeum#199).

    ``claim_pair_fingerprint`` applies :func:`_normalize_claim` to each side
    before sorting+hashing. The athenaeum#199 orientation-reconciliation path needs the
    SAME normalization to compare a new conflict's per-side text against the
    stored ``side_a_norm`` / ``side_b_norm`` anchors. Exposing one helper keeps
    record-time and match-time normalization identical by construction.
    """
    return _normalize_claim(text)


def claim_pair_fingerprint(text_a: str, text_b: str, conflict_type: str | None) -> str:
    """Return a stable, order-independent fingerprint for a claim pair.

    The fingerprint is a 16-hex-char SHA-1 prefix over the two normalized
    claim texts (SORTED so ``(X, Y)`` and ``(Y, X)`` hash identically) joined
    with the normalized ``conflict_type``. Guarantees:

    - ORDER-INDEPENDENT: the same pair surfaced on different pages, in either
      a/b order, yields one fingerprint.
    - NORMALIZATION-STABLE: whitespace/case churn does not change it.
    - MATERIAL-CHANGE-SENSITIVE: editing the substance of either claim
      changes the normalized text, hence the fingerprint — so the edited
      claim is NOT found in the cache and re-escalates normally.

    ``conflict_type`` is part of the input so the same two texts flagged as
    ``factual`` vs ``prescriptive`` are treated as distinct adjudications.
    """
    norm = sorted((_normalize_claim(text_a), _normalize_claim(text_b)))
    ctype = _normalize_claim(conflict_type or "")
    payload = f"{norm[0]}\n##\n{norm[1]}\n##type##\n{ctype}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:16]


def _cache_path(store: storage.StorageFacade) -> Path:
    return store.directory().joinpath(*RESOLVED_CONTRADICTIONS_RELPATH)


def knowledge_root_from_pending(pending_path: Path) -> Path:
    """Derive the knowledge root from a ``wiki/_pending_questions.md`` path.

    Production layout is ``<root>/wiki/_pending_questions.md`` (every caller
    passes ``wiki_root / "_pending_questions.md"``), so the knowledge root is
    the grandparent — that's where the ``raw/`` cache tree lives.

    Fallback: when the immediate parent is NOT named ``wiki`` (legacy/test
    callers that drop the pending file at an arbitrary path), use the parent
    directory itself as the root. This keeps the cache co-located with the
    pending file and, crucially, isolated per directory — otherwise sibling
    pytest ``tmp_path`` directories would share a grandparent and cross-
    contaminate the cache.
    """
    if pending_path.parent.name == "wiki":
        return pending_path.parent.parent
    return pending_path.parent


def record_resolution(
    store: storage.StorageFacade,
    *,
    fingerprint: str,
    verdict: str,
    resolved_by: str,
    source_verdict_id: str | None = None,
    resolved_at: str | None = None,
    side_a_norm: str | None = None,
    side_b_norm: str | None = None,
    member_key: str | None = None,
    pair_text: str | None = None,
) -> None:
    """Append one resolved-contradiction record to the JSONL cache.

    Best-effort: a write failure is logged and swallowed — recording the
    fingerprint must never block the human-answer or auto-apply path. The
    ``resolved_by`` value MUST be ``"human"``, ``"agent"`` (athenaeum#4194; read
    as not human) or ``"auto"``
    (load-bearing for sibling athenaeum#199). A record an older release wrote as
    ``"human-unverified"`` is read as it always was: not ``"human"``, so not
    auto-applied.

    ``side_a_norm`` / ``side_b_norm`` (issue athenaeum#199) persist the per-side
    NORMALIZED claim text in the verdict's ORIGINAL a/b orientation. The
    fingerprint is order-independent, but enacting verdicts
    (``correct_a``/``correct_b``/``keep_a``/``keep_b``/``forget_a``/``forget_b``)
    are orientation-DEPENDENT, so the auto-apply lane needs these anchors to
    decide whether a new conflict's a/b order matches the stored verdict's or
    is reversed (and the action must be flipped). Callers SHOULD pass the
    output of :func:`normalize_side` so record-time and match-time
    normalization are identical. Omitted -> stored as ``None`` (orientation
    unknown; the consumer falls back to safe escalation).

    ``member_key`` (issue athenaeum#211) is the sorted-tuple member-pair joined with
    ``"||"`` (see :func:`_member_key_str`).  When present, the decision-log
    matcher can suppress re-detected contradictions that share the same
    member pair even when the passage text drifted (different fingerprint).

    ``pair_text`` (issue athenaeum#211) is the canonical normalized pair-text string
    (``"{norm_side0}\\n##\\n{norm_side1}"`` from :func:`_pair_text_from_passages`).
    Persisted so the embedding similarity path can embed it at match time
    without re-running the detector.  Old records lacking this field are
    still matched by exact fingerprint.
    """
    if not fingerprint:
        return
    # Deferred import (module scope stays stdlib-only, per this module's own
    # docstring) — mirrors the existing deferred ``athenaeum.embedding`` import
    # in :func:`find_resolved_record`. :func:`athenaeum.clock.now_iso` is the
    # single shared rendering of the UTC-ISO timestamp rule (issue
    # athenaeum#1348).
    from athenaeum.clock import now_iso

    record = {
        "fingerprint": fingerprint,
        # ``action`` is the single authoritative key (issue athenaeum#207). Consumers
        # (load_resolved_records / the athenaeum#199 auto-apply path) read ``action``;
        # the ``verdict`` parameter is the value, not a second stored key.
        "action": verdict,
        "resolved_by": resolved_by,
        "source_verdict_id": source_verdict_id,
        "resolved_at": resolved_at or now_iso(),
        "side_a_norm": side_a_norm,
        "side_b_norm": side_b_norm,
        "member_key": member_key,
        "pair_text": pair_text,
    }
    try:
        path = _cache_path(store)
        # Byte-exact append on the directory view: a facade append would screen ``note``.
        storage.dir_view(path.parent).files.append(
            path.name, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        , whole_lines=True)
    except OSError as exc:  # pragma: no cover - filesystem edge
        log.warning(
            "fingerprint: failed to record resolved contradiction %s (%s)",
            fingerprint,
            exc,
        )


def load_resolved_records(store: storage.StorageFacade) -> dict[str, dict]:
    """Return a ``fingerprint -> record`` map collapsed by precedence (athenaeum#199).

    The auto-apply lane (athenaeum#199) needs the
    full record per fingerprint — ``resolved_by`` (only ``"human"`` verdicts
    auto-apply), ``action`` (the authoritative verdict to enact; a legacy or
    external ``verdict``-only record is tolerated as a read-time fallback),
    and ``source_verdict_id`` (for the audit log).

    Precedence when a fingerprint appears multiple times in the append-only
    cache: a HUMAN record always wins over an AUTO record (a human
    ratification supersedes a prior auto-resolution). Among records of the
    same ``resolved_by`` class, the LAST one wins (most-recent append). This
    is the operative "human verdict wins" rule — no pre-existing page-level
    do-not-edit/locked flag exists in the codebase, so the ordering guardrail
    reduces to human authority.

    Missing file -> empty map. Malformed lines are skipped.
    """
    path = _cache_path(store)
    records: dict[str, dict] = {}
    try:
        raw = storage.dir_view(path.parent).files.read(path.name)
    except (OSError, local.LocalRefusal, storage.BackendKeyError) as exc:  # pragma: no cover
        log.warning("fingerprint: failed to read resolved cache (%s)", exc)
        return records
    if raw is None:
        return records
    # Decoded line by line: a write cut inside a character must not raise for the
    # whole file (athenaeum#4219). Split on bytes, which leaves U+2028 inside a line.
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        fp = obj.get("fingerprint")
        if not (isinstance(fp, str) and fp):
            continue
        prior = records.get(fp)
        # Human supersedes auto; otherwise last-write-wins within a class.
        if (
            prior is not None
            and prior.get("resolved_by") == "human"
            and obj.get("resolved_by") != "human"
        ):
            continue
        records[fp] = obj
    return records


def extract_passages(description: str) -> list[str]:
    """Return the ``Passage N:`` blobs from an escalation description.

    Mirrors the passage extraction in
    :func:`athenaeum.tiers._pair_key_from_description` so the fingerprint is
    computed over the SAME two texts the athenaeum#157 dedup key groups on.
    """
    passages: list[str] = []
    for raw in (description or "").splitlines():
        stripped = raw.strip()
        if stripped.startswith("Passage ") and ":" in stripped:
            _, _, body = stripped.partition(":")
            body = body.strip()
            if body:
                passages.append(body)
    return passages


def fingerprint_from_description(
    description: str, conflict_type: str | None
) -> str | None:
    """Compute the claim-pair fingerprint from an escalation description.

    Returns ``None`` when fewer than two passages can be recovered (no stable
    pair to fingerprint — caller should NOT suppress).
    """
    passages = extract_passages(description)
    if len(passages) < 2:
        return None
    return claim_pair_fingerprint(passages[0], passages[1], conflict_type)


# ---------------------------------------------------------------------------
# Resolved-similarity threshold (issue athenaeum#211)
# ---------------------------------------------------------------------------
#
# This knob existed ONLY to babysit the permanent-raw design: it suppressed
# re-detection of the same raw atoms. With retire-on-move (athenaeum#261) the raw
# atom is gone after a fact lands in the wiki, and with footnote-targeting
# (athenaeum#262) re-detection compares NEW intake against the wiki footnote — not
# the raw corpus — so the same atom is never re-swept. The knob was therefore
# moot; it was deprecated (tolerated with a warning) in athenaeum#262 and the
# ``contradiction.resolved_similarity_threshold`` yaml key plus the env-var
# override were removed outright in athenaeum#2463. Tier-4 decision-log matching
# (see :mod:`athenaeum.tiers`) now always uses this code default.

_DEFAULT_RESOLVED_SIMILARITY_THRESHOLD = 0.83


# ---------------------------------------------------------------------------
# Semantic matching (issue athenaeum#211)
# ---------------------------------------------------------------------------


def _member_key_str(member_paths: list[str] | tuple[str, ...]) -> str | None:
    """Return a stable string key from a list/tuple of member paths.

    Sorts and deduplicates the paths, joins with ``"||"`` so the result is
    unambiguous and safe to compare by equality.  Returns ``None`` for
    empty / single-element inputs.
    """
    deduped = sorted(set(str(p).strip() for p in member_paths if str(p).strip()))
    if len(deduped) < 2:
        return None
    return "||".join(deduped)


def _pair_text_from_passages(passage_a: str, passage_b: str) -> str:
    """Return the canonical pair-text string for two normalized passages.

    Uses the SAME sorted+normalized ordering that ``claim_pair_fingerprint``
    applies, so the pair_text is recoverable and embeddable at match time
    independent of a/b order.
    """
    norm = sorted((_normalize_claim(passage_a), _normalize_claim(passage_b)))
    return f"{norm[0]}\n##\n{norm[1]}"


def _without_values(text: str) -> str:
    return storage.value_mark_pattern().sub(" ", text)


def _same_values(one: str, other: str) -> bool:
    """Whether two texts name the same private values. A value without a pointer is not
    known to be the same as any other."""
    mark = storage.value_mark_pattern()
    found = [{m.groups() for m in mark.finditer(text)} for text in (one, other)]
    return found[0] == found[1] and all(ref for _, ref in found[0])


def find_resolved_record(
    store: storage.StorageFacade,
    *,
    fingerprint: str | None,
    member_key: str | None,
    pair_text: str | None,
    threshold: float,
    embedder: Callable[[list[str]], list[list[float]] | None] | None = None,
) -> dict[str, Any] | None:
    """Find the best matching resolved record for a re-detected contradiction.

    Tries three strategies in order; returns the first match:

    1. **Exact fingerprint** — fast path, backward-compatible.
    2. **Member-pair key** — deterministic. Matches when both the stored
       record and the new item carry a ``member_key`` referencing the same
       sorted set of member file paths.  This collapses the live drift cases
       (same pair, drifting passages) even when chromadb is absent.
       Unused today: the caller takes the key from
       :attr:`~athenaeum.models.EscalationItem.members`, which nothing in the
       package fills, and never from the description's text.
    3. **Embedding cosine similarity** — general fuzzy fix.  Uses ``embedder``
       (defaults to :func:`athenaeum.embedding.embed_texts`) to embed the new
       item's ``pair_text`` and every stored record's ``pair_text``.  Picks the
       record with the highest cosine above ``threshold``.  Skipped silently
       when ``embedder`` returns ``None`` (chromadb absent).

    The records are loaded once via :func:`load_resolved_records` (human
    supersedes auto, last-write-wins within a class).  Old records lacking
    ``member_key`` / ``pair_text`` fall through to the embedding strategy (or
    are skipped there too when embedding is unavailable) — they are still
    matched by the exact fingerprint path.

    ``embedder`` is an injectable callable ``list[str] -> list[list[float]] | None``
    so tests can supply a deterministic stub without real chromadb.
    """
    records = load_resolved_records(store)
    if not records:
        return None

    # Strategy 1: exact fingerprint
    if fingerprint:
        rec = records.get(fingerprint)
        if rec is not None:
            return rec

    # Strategy 2: member-pair key
    if member_key:
        for rec in records.values():
            stored_mk = rec.get("member_key")
            if isinstance(stored_mk, str) and stored_mk == member_key:
                return rec

    # Strategy 3: embedding cosine similarity
    if not pair_text:
        return None

    # Deferred for IMPORT COST, not a cycle: athenaeum.embedding imports
    # nothing from the package, so there is nothing to break either way. embed_texts pulls
    # in chromadb (an optional [vector] extra) on first real use — deferring
    # here means a caller that never reaches this embedding-similarity
    # strategy (an exact fingerprint or member-key match resolved above) never
    # pays that cost merely by importing athenaeum.fingerprint.
    if embedder is None:
        try:
            from athenaeum.embedding import embed_texts

            embedder = embed_texts
        except ImportError:
            return None

    # Collect stored records that have pair_text for embedding comparison.
    candidates: list[tuple[float, dict[str, Any]]] = []
    stored_pair_texts = [rec.get("pair_text") for rec in records.values()]
    # We need to embed the new pair_text plus all stored ones in one batch.
    # Every pointer has the same words in it, which would make texts about different
    # values alike, so the words around the pointers are compared.
    texts_to_embed = [_without_values(pair_text)] + [
        _without_values(pt) for pt in stored_pair_texts if isinstance(pt, str) and pt
    ]
    if len(texts_to_embed) < 2:
        return None  # no stored pair_texts to compare against

    vecs = embedder(texts_to_embed)
    if vecs is None or len(vecs) < 2:
        return None

    # Local for locality with this block; athenaeum.vecmath is dependency-free
    # (pure stdlib) so this import carries none of the chromadb-extra cost the
    # ``embedding`` deferral above exists to avoid — see the module docstring.
    from athenaeum.vecmath import cosine

    new_vec = vecs[0]
    stored_recs_with_pt = [
        rec
        for rec in records.values()
        if isinstance(rec.get("pair_text"), str) and rec["pair_text"]
    ]
    for idx, rec in enumerate(stored_recs_with_pt):
        stored_vec = vecs[idx + 1]
        sim = cosine(new_vec, stored_vec)
        if sim >= threshold and _same_values(pair_text, rec["pair_text"]):
            candidates.append((sim, rec))

    if not candidates:
        return None

    # Return the record with the highest similarity.
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]
