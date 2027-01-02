# SPDX-License-Identifier: Apache-2.0
"""Auto-memory merge pass (issue athenaeum#197, C3) — L4 domain/pipeline.

Consumes the JSONL cluster report produced by C2
(:mod:`athenaeum.clusters`) and emits ONE canonical wiki entry per
cluster at ``wiki/auto-<topic-slug>.md``. Every member's content is
concatenated into a synthesized body; every member's ``sources[]`` is
unioned into a single deduped cited list. **Issue athenaeum#1256 retired
the C4 contradiction-detection lane from this module**: this pass no
longer calls any LLM, runs no detector/resolver, and writes no
escalation. The tiered reasoning-pass screens (T1/T2) it used to drive at
the merge-proposal seam already moved OUT of this module under issue
athenaeum#1257 specifically so this retirement could not orphan them — they
survive in :mod:`athenaeum.reasoning_screens` with their own callers, and
this module neither defines nor names either of them any more.

SCC membership (L4 domain/pipeline). ``merge.py`` is imported at TOP level by
``librarian.py``, ``retire.py``, and ``wiki_dedupe.py`` (normal downward
dependencies from their side). Issue athenaeum#545 hoisted ``discover_auto_memory_files``
to the :mod:`athenaeum.intake` leaf, so this module now imports it from
``intake`` at TOP level and the former deferred ``from athenaeum.librarian
import discover_auto_memory_files`` back-edge (the librarian<->merge cycle) is
GONE.

(A local import in ``merge_clusters_to_wiki`` — ``from athenaeum.clusters
import DEFAULT_CACHE_DIR`` — is unrelated to any cycle: :mod:`athenaeum.clusters`
is an L3 service module that does not import this module back; deferred for
cost/ordering, not cycle-breaking.)

``merge.py`` was formerly in a PRE-EXISTING residual SCC that athenaeum#545 did NOT
target (out of its named scope): ``{merge, pending_merges, calibration,
reasoning_tiers}``. ``pending_merges.revalidate_pending_merges`` function-
locally imported ``_merge_proposal_suppression_reason`` FROM this module while
this module imports ``write_pending_merge`` FROM ``pending_merges`` at top level
— a ``pending_merges`` <-> ``merge`` back-edge. Issue athenaeum#640 dissolved that cycle
by hoisting ``_merge_proposal_suppression_reason`` DOWN to the
:mod:`athenaeum.merge_type_gate` gate leaf (which both this module and
``pending_merges`` already sit above), so ``pending_merges`` no longer reaches
up into this hub. Issue athenaeum#1256 removed this module's own
``write_pending_merge`` import along with the C4 merge-proposal lane, so the
``merge`` -> ``pending_merges`` edge is gone from this side too and the former
SCC is fully dissolved.

Scope for this module (kept narrow on purpose — see issue athenaeum#197):

- Input: canonical cluster JSONL path + knowledge root.
- Output: ``wiki/auto-<topic-slug>.md`` per cluster.
- Dedupe key for ``sources[]``: ``(session, turn)``. Two turns in the
  same session stay distinct; duplicate citations of the same turn are
  collapsed. ``(session, date)`` is explicitly NOT used.
- ``origin_scope`` is propagated from C1's record onto every source
  entry.
- Singletons ARE emitted (size-1 clusters → size-1 source list). There
  is no minimum-cluster-size filter; the wiki read path wants a uniform
  surface.
- Contradiction flag: ``contradictions_detected`` is written to
  frontmatter but this module never sets it true — the C4 lane that used
  to set it was retired by issue athenaeum#1256. Real contradiction
  detection is the cluster-domain comparator lane's job now
  (:mod:`athenaeum.cluster_comparator` and the verdict-effects lane it
  feeds); the field and its frontmatter projection are retained so a
  comparator-sourced verdict can still populate them.

Out of scope (deliberate — later lanes):

- LLM-based body synthesis. C3's strategy is deterministic:
  concatenate member bodies, drop identical paragraphs, prefix each
  block with a scope/filename header. Rich paraphrase is a follow-up.
- Contradiction detection. Issue athenaeum#1256 retired the C4 lane from
  this module; the comparator lane owns it now.
- Rewrites to ``raw/auto-memory/*`` — raw is append-only; the wiki is
  the compiled view.
- A cross-scope ``wiki/MEMORY.md`` — Phase B explicitly removed it and
  this module does NOT recreate it.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

from athenaeum import storage
from athenaeum._lint import (
    _strip_self_reference,
    _strip_self_reference_merge_rejected_with,
)
from athenaeum.audit_settings import resolve_decay_horizon_days
from athenaeum.clusters import resolve_cluster_output_path
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.ephemeral import classify_ephemeral
from athenaeum.footnote_markers import attach_markers, marker_label
from athenaeum.intake import (
    RAW_FILE_RE,
    discover_auto_memory_files,
    memory_is_picked,
)
from athenaeum.intake_settings import (
    resolve_ephemeral_scopes,
    resolve_operational_markers,
)
from athenaeum.merge_settings import (
    resolve_min_cluster_cohesion,
    resolve_min_cluster_cohesion_scopes,
)
from athenaeum.metrics import local_day
from athenaeum.models import (
    BUCKET_DURABILITY,
    DEFAULT_SOURCE_TYPE,
    AutoMemoryFile,
    ContentReader,
    ContradictionResult,
    coerce_source_type,
    parse_bucket,
    parse_deprecated,
    parse_frontmatter,
    parse_merge_rejected_with,
    parse_refines,
    parse_superseded_by,
    parse_supersedes,
    parse_valid_until,
    render_frontmatter,
    safe_source_ref,
    slugify,
    validity_bound_str,
)
from athenaeum.page_names import (
    PublicName,
    name_mark,
    public_name,
    repeatable_id,
    with_cut_values,
)
from athenaeum.page_text import (
    FENCE_RE,
    advance_fence,
    member_refs,
    member_sections,
    open_fence,
)
from athenaeum.pii_attribution import AttributionContext, build_attribution_context
from athenaeum.privacy_decide import (
    UndecidedText,
    held_memory,
    remember_held,
    settle_parts,
    starting,
    undecided,
)
from athenaeum.progress import PhaseHeartbeat
from athenaeum.run_settings import resolve_heartbeat_interval
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    content_reader_for,
    dir_view,
    load_config,
    local,
    placeholder_spans,
    raw_hold,
    read_file,
    require_writable_paths,
)
from athenaeum.stricter_note import (
    keep_label_and_pointers,
    label_rule,
    note_fits_unlabelled,
    refuses_rewrite,
)

log = logging.getLogger(__name__)

# A storage refusal is a decision, not an I/O failure: a read whose result decides what is
# written never mistakes one for "unreadable" or "absent".
_REFUSALS = (local.LocalRefusal, AccessDenied, BackendKeyError)


def _read_member_text(path: Path) -> str:
    """The text of the file at *path*, as ``Path.read_text(encoding="utf-8")`` returned it.

    Universal newlines. :class:`FileNotFoundError` when there is no such file.
    """
    raw = read_file(path)
    if raw is None:
        raise FileNotFoundError(f"[Errno 2] No such file or directory: {str(path)!r}")
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")



class RunDeadlineExceeded(Exception):
    """Raised inside the merge pass when the run-level wall-clock deadline trips.

    Issue athenaeum#396. The merge/detect loops are the post-compile phase where the
    athenaeum#396 incident wedged (a hung ``claude -p`` merge subprocess). When
    :func:`merge_clusters_to_wiki` is armed with a ``deadline`` (an absolute
    :func:`time.monotonic` value) it checks it at each cluster/chunk boundary
    and raises this so the caller (:func:`athenaeum.librarian.run`) can commit
    the partial progress and exit non-zero (resumable), mirroring the athenaeum#337
    interrupt-checkpoint path. ``phase`` names where the trip occurred for the
    commit message and the run log.
    """

    def __init__(self, phase: str) -> None:
        super().__init__(f"run-level wall-clock deadline exceeded during {phase}")
        self.phase = phase


# Frontmatter marker written when the detector finds a contradiction. When
# the detector returns ``detected=False`` the key is OMITTED entirely (not
# rendered as ``status: clean``) -- absence is the clean signal. This
# mirrors C3's treatment of the old ``contradictions_detected`` flag on
# cohesive clusters and keeps ``wiki/auto-*.md`` frontmatter minimal.
CONTRADICTION_STATUS_FLAGGED = "contradiction-flagged"


# Filesystem prefix that distinguishes auto-memory wiki entries from
# entity-schema entries (``<uid>-<kebab>.md``). Callers reading the
# wiki directory can branch on this prefix without parsing frontmatter.
AUTO_WIKI_PREFIX = "auto-"

# Stopword-ish tokens dropped when deriving a topic slug from member
# filenames — these carry no semantic weight and would otherwise win
# the frequency contest on naturally-clustered files (``feedback_`` is
# the dominant prefix across memories, for example).
_SLUG_BORING_TOKENS: frozenset[str] = frozenset(
    {
        "feedback",
        "project",
        "reference",
        "user",
        "recall",
        "auto",
        "memory",
        "note",
        "the",
        "and",
        "for",
        "with",
        "file",
        "files",
        "md",
    }
)


@dataclass(frozen=True)
class ExpiryNote:
    """One member's say in when its page ends."""

    header: str  # the line that introduces the member on the page
    until: str  # the date it declares or is stamped with, or "" for an undated one


@dataclass
class MergedWikiEntry:
    """In-memory shape of one consolidated wiki entry.

    ``contradictions_detected`` is retained on the dataclass for backwards
    compatibility with the C3 wire (tests + callers that read it). Issue
    athenaeum#1256 retired the C4 detector that used to set both this and
    ``contradiction`` from a real :class:`ContradictionResult`: the merge
    pass (:func:`merge_clusters_to_wiki`) no longer populates either field,
    so they are ``False``/``None`` in practice from this lane.
    ``contradictions_detected`` stays RETAINED and is still unconditionally
    projected into frontmatter by :func:`render_merged_entry`, because
    existing pages and ``mcp_server`` readers key on its presence.
    ``contradiction`` is retained on the dataclass too, but issue
    athenaeum#2435 removed the dead ``status``/``contradiction_type``
    frontmatter branch that used to read it in :func:`render_merged_entry`
    — real contradiction flagging is the cluster-domain comparator /
    verdict-effects lane's job now (see :mod:`athenaeum.verdict_effects`).
    """

    topic_slug: str
    cluster_id: str
    cluster_centroid_score: float
    contradictions_detected: bool
    # Issue athenaeum#421: minimum pairwise cosine among cluster members (complete-
    # linkage coherence). Carried from the cluster JSONL row; 1.0 for
    # singletons and pre-athenaeum#421 rows without the field. The merge-proposal gate
    # suppresses a proposal whose min pairwise falls below the cluster
    # threshold (a single-linkage chain, not a complete-linkage clique).
    min_pairwise_score: float = 1.0
    origin_scopes: list[str] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    body: str = ""
    member_paths: list[str] = field(default_factory=list)
    contradiction: ContradictionResult | None = None
    # Issue athenaeum#261 (slice B of athenaeum#259): set by the move-then-retire pass when the
    # cluster's raw intake has been MOVED into this wiki entry (long-term
    # memory) and the raw files retired (git rm). Rendered as ``retired: true``
    # in frontmatter so a reader can tell the fact now lives here permanently
    # rather than in the expiring intake queue. Default False keeps every
    # non-retire write byte-identical to the pre-athenaeum#261 output.
    retired: bool = False
    # Issue athenaeum#904: page-level decay classification, one of
    # ``athenaeum.models.MEMORY_BUCKETS`` or ``""`` (unset — the default,
    # behaves exactly as before this field existed). Unlike ``valid_from``/
    # ``valid_until`` (per-CLAIM, carried per-source — see
    # ``_stamp_member_validity``), ``bucket`` is a per-PAGE decay policy: a
    # compiled page is either "daily churn" or it isn't, not per-citation.
    # Computed by :func:`merge_cluster_row` from the ACTIVE resolved members
    # by a MOST-DURABLE-WINS fold (issue athenaeum#1840, superseding athenaeum#904's
    # first-non-empty-member-wins rule — see :func:`_fold_bucket` for why the
    # direction matters); ties keep the first member at the winning level, so
    # a cluster whose members all agree is unaffected.
    bucket: str = ""
    # Issue athenaeum#1840: page-level ``valid_until`` DERIVED from
    # :attr:`bucket` (never a second validity concept — the value lands in
    # the same ``valid_until:`` key ``athenaeum.models.valid_until_expired``
    # has always read, which is what lets ``athenaeum.decay_sweep`` and
    # ``recall_service._is_deprioritized_for_currency`` act on a compiled page at
    # all). ``""`` (unset) for a ``durable``/unbucketed page, and for a
    # bucketed one whose winning member declares no window and yields no
    # anchor. Computed by :func:`merge_cluster_row` from the SAME member that
    # won the bucket fold, so the bucket and its horizon can never come from
    # two different members. Rendered next to ``bucket`` by
    # :func:`render_merged_entry`, omitted entirely at the default.
    valid_until: str = ""
    # athenaeum#4538, athenaeum#4541: what ``valid_until`` was derived from, so the
    # page on disk can be taken into account (:func:`_settle_expiry`). One
    # :class:`ExpiryNote` for each member that has a say; none for a page that no
    # bucket puts an end to.
    expiry_notes: list[ExpiryNote] = field(default_factory=list)
    expiry_horizon: int = 0
    # A member with no bucket and no expiry of its own: the page has no end.
    expiry_open: bool = False
    # Page frontmatter: the ``valid_until`` this pass last wrote, "" for none (a
    # different one on the page is the owner's). ``None``: nothing is recorded.
    valid_until_derived: str | None = None
    # Resolved :class:`AutoMemoryFile` records backing this cluster. Populated
    # by :func:`merge_cluster_row` so the outer orchestrator does not need to
    # re-resolve filesystem paths to run the C4 contradiction detector.
    # Not rendered into wiki frontmatter; kept off the public docstring in
    # render_merged_entry by only touching ``sources``/``origin_scopes``.
    resolved_members: list[AutoMemoryFile] = field(default_factory=list)
    #: The names of members that are not shown, because a flagged value is in them.
    hidden_names: frozenset[str] = frozenset()
    #: The cluster id its page shows, when it is not :attr:`cluster_id`. That one is a hash of
    #: the paths of its notes, so a guess of what is in a path could be checked with it.
    shown_id: str = ""
    #: Whether a detector failed on its names, so that it cannot be written now.
    names_unread: bool = False

    @property
    def filename(self) -> str:
        return f"{AUTO_WIKI_PREFIX}{self.topic_slug}.md"

    @property
    def member_names(self) -> list[str]:
        """Original per-member ``name:`` values, in member order, deduped.

        Issue athenaeum#1596: ``topic_slug`` (the compiled page's own
        ``name:``) is synthesized from token frequency across ALL member
        filenames — for a fused cluster it matches none of the individual
        members' written names. This property recovers the name each
        member's author actually wrote (``AutoMemoryFile.name``, falling
        back to the file's stem when a legacy member never carried one) so
        :func:`render_merged_entry` can preserve them as ``aliases:``. A
        singleton cluster's one member typically already equals
        ``topic_slug`` — the caller filters that case out.
        """
        seen: set[str] = set()
        names: list[str] = []
        for am in self.resolved_members:
            name = (am.name or am.path.stem).strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names


# ---------------------------------------------------------------------------
# Cluster JSONL reader
# ---------------------------------------------------------------------------


def read_cluster_rows(jsonl_path: Path) -> list[dict[str, Any]]:
    """Read the canonical cluster JSONL; return rows in file order.

    The canonical file is always the latest run (C2 atomically replaces
    it). Timestamped siblings (``<stem>-<iso>.jsonl``) are NOT read —
    historical runs are for auditing, not for merging.
    """
    raw = read_file(jsonl_path)
    if raw is None:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            log.warning(
                "skipping malformed cluster row in %s: %s",
                jsonl_path,
                exc,
            )
    return rows


# ---------------------------------------------------------------------------
# Member-path resolution
# ---------------------------------------------------------------------------


def resolve_member_path(
    member_ref: str,
    indexed_roots: list[Path],
) -> Path | None:
    """Resolve a cluster row's ``member_paths`` entry to an absolute file.

    C2 writes each member_path as a POSIX path relative to the FIRST
    configured extra intake root (i.e. ``<scope>/<filename>.md`` under
    ``raw/auto-memory/``). If a member_path is already absolute (stale
    fallback from a reloaded-config path), it is returned as-is. Otherwise
    we try each configured extra root in order and return the first hit.
    """
    candidate = Path(member_ref)
    if candidate.is_absolute():
        return candidate if local.probe(candidate).is_file else None
    for root in indexed_roots:
        found = local.probe(root / candidate)
        if found.is_file:
            return found.resolved
    return None


# ---------------------------------------------------------------------------
# Topic-slug derivation
# ---------------------------------------------------------------------------


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _slug_tokens_from_filename(filename: str) -> list[str]:
    stem = filename.lower()
    if stem.endswith(".md"):
        stem = stem[:-3]
    # Split on non-alnum so ``project_foo_bar`` → foo, bar.
    return [t for t in _TOKEN_RE.findall(stem) if t not in _SLUG_BORING_TOKENS]


def _make_names_public(
    entry: MergedWikiEntry,
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    named: bool,
) -> None:
    """Take the flagged values nobody cleared out of the names *entry* shows (athenaeum#4000):
    the names of its members, and, unless it is *named* already, its own, which is made of
    the names of their files. When there is one, the id of the cluster the page shows is made
    with the key of the store, and the names of those files leave its headings."""

    def public(name: str) -> PublicName:
        return public_name(
            name, page_id="", store=store, config=config, page_type="auto-memory"
        )

    names = {name: public(name) for name in entry.member_names}
    files = {path: public(Path(path).stem.replace("_", " ")) for path in entry.member_paths}
    own = public(entry.topic_slug)
    entry.hidden_names = frozenset(name for name, clean in names.items() if clean.count)
    cleaned = [clean for clean in (*names.values(), *files.values(), own) if clean.count]
    if not cleaned:
        return
    scope = entry.cluster_id.rpartition("-")[0] or "unscoped"
    entry.shown_id = f"{scope}-{repeatable_id(store, config, 'cluster', entry.cluster_id)[:8]}"
    for path, clean in files.items():
        if clean.count:
            entry.body = entry.body.replace(f"/{Path(path).name}`", "`")
            entry.expiry_notes = [
                ExpiryNote(note.header.replace(f"/{Path(path).name}`", "`"), note.until)
                for note in entry.expiry_notes
            ]
    if not named and (own.count or any(clean.count for clean in files.values())):
        left = [f"{clean.left}.md" if clean.count else path for path, clean in files.items()]
        slug = public(derive_topic_slug(left, entry.shown_id)).left
        entry.topic_slug = slugify(f"{slug} {name_mark(entry.shown_id)}")
    cut = [value for clean in cleaned for value in clean.cut]
    entry.body = with_cut_values(entry.body, cut, config=config, page_type="auto-memory")


def derive_topic_slug(
    member_paths: list[str],
    cluster_id: str,
) -> str:
    """Derive a filesystem-safe topic slug from cluster member filenames.

    Strategy (intentionally simple — see PR body for rationale):

    1. Tokenize each member's filename (drop ``.md``, split on non-alnum,
       drop boring prefixes like ``feedback_``/``project_`` and words
       shorter than 3 chars).
    2. Rank tokens by member-frequency (in how many files the token
       appears), break ties by total-frequency, then alphabetical.
    3. Take up to 3 top-ranked tokens, join with ``-``.
    4. If no usable tokens (every member is pure boring-prefix), fall
       back to ``cluster_id`` sanitized to slug form.

    Rationale vs. LLM-picked slug: the cheap heuristic gets the
    regression fixture right (the near-duplicate slug from five
    near-duplicate files) while staying deterministic and
    testable without network. LLM polish can ride on top in C4+.
    """
    member_freq: dict[str, int] = {}
    total_freq: dict[str, int] = {}
    for mp in member_paths:
        filename = Path(mp).name
        seen_in_file: set[str] = set()
        for tok in _slug_tokens_from_filename(filename):
            if len(tok) < 3:
                continue
            total_freq[tok] = total_freq.get(tok, 0) + 1
            if tok not in seen_in_file:
                member_freq[tok] = member_freq.get(tok, 0) + 1
                seen_in_file.add(tok)

    if member_freq:
        ranked = sorted(
            member_freq.items(),
            key=lambda kv: (-kv[1], -total_freq.get(kv[0], 0), kv[0]),
        )
        top = [tok for tok, _ in ranked[:3]]
        slug = "-".join(top)
        if slug:
            return slug

    # Fallback: sanitize cluster_id to slug form. cluster_id format is
    # ``<scope_hint>-<seq>`` from clusters.py — already slug-ish.
    fallback = re.sub(r"[^a-z0-9]+", "-", cluster_id.lower()).strip("-")
    return fallback or "unknown"


# ---------------------------------------------------------------------------
# Source parsing + dedupe
# ---------------------------------------------------------------------------


def _default_source_ref(entry: dict[str, Any]) -> str:
    """Best-effort ``source_ref`` from session+turn — NEVER the raw filename.

    Issue athenaeum#260: when a source carries no explicit ``source_ref``, we
    synthesize one from ``session`` (+ ``turn`` when present) so the
    citation always points at the originating session, never at the raw
    ``auto-memory/...`` file. Returns ``""`` only when there is no session
    to cite.
    """
    session = entry.get("session")
    if not session:
        return ""
    turn = entry.get("turn")
    if turn is not None:
        return f"{session}#turn{turn}"
    return str(session)


def _parse_one_source(raw: Any, fallback_scope: str) -> dict[str, Any] | None:
    """Normalize one ``sources[]`` entry into a plain dict + origin_scope.

    Accepts dict (the shape defined in
    ``policies/auto-memory-citation.md``) or raw string (legacy bare
    session UUID). Returns ``None`` for unparseable input.

    Issue athenaeum#260 (slice A of athenaeum#259): every parsed source carries an
    origin-traced ``source_type`` (one of :data:`SOURCE_TYPES`, default
    ``inferred``) and a ``source_ref`` — the ULTIMATE reference
    (session-id+turn / URL / document path), back-filled from session+turn
    when not explicitly supplied. ``source_ref`` is NEVER the raw
    ``auto-memory/...`` filename. Legacy sources without these keys still
    parse cleanly (missing ``source_type`` => ``inferred``).
    """
    if isinstance(raw, dict):
        entry: dict[str, Any] = {}
        session = raw.get("session")
        if session is None:
            return None
        entry["session"] = str(session)
        turn = raw.get("turn")
        if turn is not None:
            try:
                entry["turn"] = int(turn)
            except (TypeError, ValueError):
                entry["turn"] = turn
        date = raw.get("date")
        if date is not None:
            entry["date"] = str(date)
        excerpt = raw.get("excerpt")
        if excerpt is not None:
            entry["excerpt"] = str(excerpt)
        entry["origin_scope"] = str(raw.get("origin_scope", fallback_scope))
        entry["source_type"] = coerce_source_type(raw.get("source_type"))
        # Guard the EXPLICIT path too: a producer that stamps a raw filename
        # into source_ref is rejected and back-filled from session+turn.
        entry["source_ref"] = safe_source_ref(
            raw.get("source_ref"), _default_source_ref(entry)
        )
        # Issue athenaeum#262 (slice C of athenaeum#259): carry the granular diff target. When a
        # fact is moved into a wiki entry, ``retire.py`` stamps the atomic
        # ``claim`` text (and a resolved ``verdict``/disposition when one
        # exists) onto the source so a future memory has a footnote-level
        # thing to diff against. Both are OPTIONAL — sources written before
        # slice C carry neither and still round-trip unchanged.
        claim = raw.get("claim")
        if claim is not None and str(claim).strip():
            entry["claim"] = str(claim)
        verdict = raw.get("verdict")
        if verdict is not None and str(verdict).strip():
            entry["verdict"] = str(verdict)
        # Issue athenaeum#308 (slice 4): carry per-claim temporal validity through the
        # compiled source record so a claim's window round-trips byte-for-byte
        # through a render + reparse (same contract as claim/verdict above).
        # Bounds are normalized to ``YYYY-MM-DD`` via ``validity_bound_str``;
        # an unparseable value coerces to ``""`` (dropped — open bound).
        vf = validity_bound_str(raw, "valid_from")
        if vf:
            entry["valid_from"] = vf
        vu = validity_bound_str(raw, "valid_until")
        if vu:
            entry["valid_until"] = vu
        return entry
    if isinstance(raw, str):
        return {
            "session": raw,
            "origin_scope": fallback_scope,
            "source_type": DEFAULT_SOURCE_TYPE,
            # The legacy bare-UUID ref is the session id itself — a valid
            # ultimate ref, never a filename (no better fallback exists for
            # a bare string, so it passes through as the session ref).
            "source_ref": raw,
        }
    return None


def _am_as_implicit_source(am: AutoMemoryFile) -> dict[str, Any] | None:
    """Fallback source entry when an auto-memory file has no sources[].

    If the file carries ``originSessionId`` + ``originTurn`` we emit a
    synthetic source citing the original write. This preserves the
    AC that every consolidated entry can cite every member — even
    members written before the citation policy landed (Phase A).
    """
    if am.origin_session_id is None:
        return None
    entry: dict[str, Any] = {
        "session": am.origin_session_id,
        "origin_scope": am.origin_scope,
    }
    if am.origin_turn is not None:
        entry["turn"] = int(am.origin_turn)
    # Issue athenaeum#260: carry origin-traced provenance. An implicit source recovered
    # from originSessionId/turn is unverified at this layer, so honor the
    # file's own declared source_type (default ``inferred``) and back-fill a
    # session+turn ref — never the raw filename. The guard also rejects a
    # filename-shaped source_ref the file may carry.
    entry["source_type"] = coerce_source_type(am.source_type)
    entry["source_ref"] = safe_source_ref(am.source_ref, _default_source_ref(entry))
    return entry


def _stamp_member_validity(src: dict[str, Any], am: AutoMemoryFile) -> None:
    """Stamp a member's temporal validity window onto its compiled source (athenaeum#308 slice 4).

    Per-claim (vs per-page) compiled validity: each raw member IS one claim,
    and its ``valid_from`` / ``valid_until`` window travels WITH the claim into
    the compiled entry's per-source record — rather than the whole compiled
    page being a single valid/invalid unit. All sources a member cites share
    the member's window (the window belongs to the claim, applied to each of
    its citations).

    Only-fill-never-override: a bound the source ALREADY declares (a future
    explicit per-source window) is left untouched; the member value fills only
    an absent bound. ``am.valid_from`` / ``am.valid_until`` are already the
    normalized ``YYYY-MM-DD`` strings (``validity_bound_str`` at construction),
    ``""`` for an open/malformed bound — which is skipped, adding no key.
    """
    if am.valid_from and not src.get("valid_from"):
        src["valid_from"] = am.valid_from
    if am.valid_until and not src.get("valid_until"):
        src["valid_until"] = am.valid_until


def _validity_window_phrase(src: dict[str, Any]) -> str:
    """Human-readable validity window for a compiled source, or ``""`` (athenaeum#308 slice 4).

    Renders the per-claim window carried on the source dict:

    - both bounds  => ``"2026-04-01 to 2026-12-31"``
    - lower only   => ``"from 2026-04-01"``
    - upper only   => ``"until 2026-12-31"``
    - neither      => ``""`` (open interval — the footnote omits the clause)
    """
    vf = str(src.get("valid_from") or "").strip()
    vu = str(src.get("valid_until") or "").strip()
    if vf and vu:
        return f"{vf} to {vu}"
    if vf:
        return f"from {vf}"
    if vu:
        return f"until {vu}"
    return ""


def source_dedupe_key(entry: dict[str, Any]) -> tuple[str, Any]:
    """The ``(session, turn)`` identity two source citations collapse on.

    Extracted from :func:`dedupe_sources` (issue athenaeum#1730) because a
    SECOND caller now needs the same identity: to attach a compiled page's
    ``[^src-N]`` marker to the sentences of the member that cited it,
    :func:`merge_cluster_row` has to find each member source's position in the
    deduped list. Deriving that key independently would let the marker index
    and the dedupe disagree — a marker pointing at the wrong footnote is worse
    than no marker, so there is exactly one definition.
    """
    return (str(entry.get("session", "")), entry.get("turn"))


def dedupe_sources(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe on ``(session, turn)``. First occurrence wins.

    ``(session, turn)`` is the Phase-A granularity lock — two turns
    within the same session are distinct memories. Two citations of
    the same (session, turn) are merged (first wins, stable order).
    Entries missing a turn fall back to ``(session, None)`` and only
    collapse among themselves.

    Provenance note (athenaeum#260): the dedupe key is ``(session, turn)`` ONLY — it
    ignores ``source_type`` / ``source_ref``. So two entries citing the same
    (session, turn) with *different* provenance collapse to the FIRST one
    (input order). Callers that want the verified provenance to win must
    order the verified entry first before deduping.

    This first-wins rule extends to the athenaeum#308-slice-4 ``valid_from`` /
    ``valid_until`` window: two citations of the same (session, turn) keep the
    first entry's window. In practice both come from the same raw member and
    carry the same window, so the collapse is loss-free.
    """
    seen: set[tuple[str, Any]] = set()
    out: list[dict[str, Any]] = []
    for entry in entries:
        key = source_dedupe_key(entry)
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Body synthesis (deterministic concatenate-with-dedupe)
# ---------------------------------------------------------------------------


def synthesize_body(
    member_bodies: list[tuple[str, str, str]],
    member_labels: Sequence[Sequence[str]] | None = None,
) -> str:
    """Concatenate member bodies, dropping paragraphs seen verbatim before.

    Args:
        member_bodies: list of ``(scope, filename, body)`` triples, in
            cluster input order. Scope + filename become the section
            header so readers can trace a paragraph back to its origin
            raw file without hunting.
        member_labels: issue athenaeum#1730 — optional per-member footnote
            labels, index-aligned with *member_bodies*. When given, every
            prose sentence a member contributes is stamped with THAT
            member's own ``[^src-N]`` markers
            (:func:`athenaeum.footnote_markers.attach_markers`), so a
            sentence resolves to the source of the claim it came from
            instead of to the page-level union of every member's sources.
            Omitted (the default) the body is concatenated exactly as
            before — every existing caller keeps its current output.

    The dedupe is exact-match paragraph level (whitespace-trimmed). Two
    files saying "X causes Y" with identical wording contribute that
    paragraph once; variant phrasings are kept. This is the deliberately
    simple strategy documented in the PR body — LLM paraphrase/merge is
    a follow-up in C4+.

    Dedupe runs on the UNMARKED paragraph text, before markers are
    attached: two members wording a claim identically must still collapse
    to one paragraph, and stamping first would make their markers differ
    and defeat the exact-match compare. The surviving copy therefore
    carries the FIRST citing member's markers only — the same first-wins
    rule :func:`dedupe_sources` applies to the sources themselves.
    """
    seen_paragraphs: set[str] = set()
    sections: list[str] = []
    for index, (scope, filename, body) in enumerate(member_bodies):
        labels: Sequence[str] = ()
        if member_labels is not None and index < len(member_labels):
            labels = member_labels[index]
        kept_paragraphs: list[str] = []
        for para in re.split(r"\n\s*\n", body):
            canonical = " ".join(para.split())
            if not canonical:
                continue
            if canonical in seen_paragraphs:
                continue
            seen_paragraphs.add(canonical)
            kept_paragraphs.append(attach_markers(para.strip(), labels))
        if not kept_paragraphs:
            continue
        header = f"## From `{scope}/{filename}`"
        # A code block left open would take in the headings and footnotes behind it.
        if closer := open_fence("\n\n".join(kept_paragraphs)):
            kept_paragraphs.append(closer)
        sections.append(header + "\n\n" + "\n\n".join(kept_paragraphs))
    return "\n\n".join(sections) + ("\n" if sections else "")


# ---------------------------------------------------------------------------
# Top-level merge orchestration
# ---------------------------------------------------------------------------


def _collect_am_by_path(
    auto_memory_files: Iterable[AutoMemoryFile],
) -> dict[str, AutoMemoryFile]:
    """Index :class:`AutoMemoryFile` records by resolved absolute-path string."""
    by_path: dict[str, AutoMemoryFile] = {}
    for am in auto_memory_files:
        by_path[str(local.probe(am.path).resolved)] = am
    return by_path


# ---------------------------------------------------------------------------
# Issue athenaeum#1840: bucket -> page-level ``valid_until``
# ---------------------------------------------------------------------------

def _fold_bucket(members: list[tuple[str, AutoMemoryFile]]) -> AutoMemoryFile | None:
    """Return the member whose ``bucket`` wins the cluster fold, or ``None``.

    Most-durable-wins over :data:`BUCKET_DURABILITY` (issue athenaeum#1840),
    replacing the first-non-empty-member-wins rule athenaeum#904 shipped.
    Ties are broken by member order — the STRICT ``>`` below keeps the first
    member at the winning durability level, so a cluster whose members all
    agree folds to exactly the member the old rule picked and every
    single-bucket cluster's output is unchanged.

    Returns the winning MEMBER (not just its bucket string) because the
    page's derived ``valid_until`` must be anchored on the SAME member that
    supplied the bucket — otherwise a ``{daily, weekly}`` cluster could take
    ``weekly`` from one member and a 7-day horizon from another member's
    date. Members with no bucket at all are skipped; ``None`` means the
    cluster is unbucketed, exactly as before this issue.
    """
    winner: AutoMemoryFile | None = None
    for _mp, am in members:
        if not am.bucket:
            continue
        if winner is None or BUCKET_DURABILITY.get(am.bucket, 0) > BUCKET_DURABILITY.get(
            winner.bucket, 0
        ):
            winner = am
    return winner


def _raw_filename_stamp(path: Path) -> str:
    """A raw-intake filename stamp as an ISO UTC timestamp, or ``""``.

    Raw intake is named ``<YYYYMMDDTHHMMSSZ>-<uuid8>.md``
    (:data:`athenaeum.intake.RAW_FILE_RE`), so the file's own name records
    when the memory was written. Any other naming convention (auto-memory's
    ``<type>_<slug>.md``, a hand-written page) returns ``""``.
    """
    m = RAW_FILE_RE.match(path.name)
    if m is None:
        return ""
    d = m.group(1)
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}T{d[9:11]}:{d[11:13]}:{d[13:15]}Z"


def _raw_filename_anchor_date(path: Path) -> date | None:
    """The local day of the raw-intake filename stamp, or ``None``.

    ``None`` too for eight digits that are no calendar date (a hand-renamed
    ``20261399T...`` file): one malformed name must not abort a compile.
    """
    return local_day(_raw_filename_stamp(path))


def _declared_start(am: AutoMemoryFile) -> date | None:
    try:
        return date.fromisoformat(am.valid_from) if am.valid_from else None
    except ValueError:
        return None


def _decay_anchor_date(am: AutoMemoryFile, *, today: date | None = None) -> date:
    """The date a member's decay horizon is measured FROM (issue athenaeum#1840).

    Precedence: the member's declared ``valid_from`` > its raw-filename
    stamp (:func:`_raw_filename_anchor_date`, the local day) > *today*.
    Anchoring on the memory's OWN date rather than the compile date is the
    point: a ``daily`` memory written on 2026-05-10 expired on 2026-05-11, and
    a compile run in September must derive exactly that. A member with neither
    is dated from *today* when its page is first written, and the page keeps
    that bound on later runs (:func:`_settle_expiry`).
    """
    day = _declared_start(am) or _raw_filename_anchor_date(am.path)
    if day is not None:
        return day
    return today if today is not None else date.today()


def _expiry_note(am: AutoMemoryFile, *, config: dict[str, Any] | None = None) -> ExpiryNote:
    """*am*'s say: its declared expiry, one derived from its start date, or undated."""
    until = am.valid_until
    if not until and (_declared_start(am) or _raw_filename_anchor_date(am.path)):
        until = _derive_page_valid_until(am, config=config)
    return ExpiryNote(header=f"## From `{am.origin_scope}/{am.path.name}`", until=until)


def _latest_until(notes: Iterable[ExpiryNote], horizon: int, today: date) -> str:
    """The latest date any of *notes* lasts to; an undated one counts from *today*."""
    undated = (today + timedelta(days=horizon)).isoformat()
    return max((note.until or undated for note in notes), default="")


_VALUE_HINT_RE = re.compile(r"[\d@]")  # a number, a street, an address
_VALUE_MAX = 80
_SENTENCE_END_RE = re.compile(r"[.!?]\s+[A-Z]")  # no value goes on past one


_FOOTNOTE_RE = re.compile(r"(?m)^\[\^[^\[\]\n]*\]:.*$|\[\^[^\[\]\n]*\]")
#: Where the footnotes begin that :func:`render_source_footnotes` puts behind the last section.
_SOURCES_RE = re.compile(r"(?m)^\[\^src-1\]: \*\*Source:\*\* ")
_HEADING_RE = re.compile(r"(?m)^#.*$")


def _said(text: str) -> str:
    """*text* of a section without its headings, comments and footnotes.

    A code block keeps its ``#`` lines and comments. One that is never closed goes on to
    the end and keeps the ``#`` lines alone: what a page adds behind the notes follows it.
    One pass over the lines; no mark is looked for twice.
    """
    lines = text.splitlines(keepends=True)
    # The longest run that closes a fence of each kind, at a line or behind it.
    closes = [{"`": 0, "~": 0}]
    for line in reversed(lines):
        runs = closes[-1]
        mark = FENCE_RE.match(line.rstrip("\r\n"))
        if mark is not None and not mark[2].strip() and len(mark[1]) > runs[mark[1][0]]:
            runs = {**runs, mark[1][0]: len(mark[1])}
        closes.append(runs)
    closes.reverse()
    ends = [at for at, line in enumerate(lines) if "-->" in line]
    last_end = ends[-1] if ends else -1

    out: list[str] = []
    prose: list[str] = []
    fence: tuple[str, int] | None = None
    closed = commented = False
    for at, line in enumerate(lines):
        if fence is None or not closed:
            line, commented = _without_comments(line, commented, more=last_end > at)
        was = fence
        if not commented:
            fence = advance_fence(line, fence)
        if was is None and fence is not None:
            closed = closes[at + 1][fence[0]] >= fence[1]
        if was is None and fence is None:
            prose.append(line)
            continue
        out += [_HEADING_RE.sub("", "".join(prose)), line]
        prose = []
    return _FOOTNOTE_RE.sub("", "".join([*out, _HEADING_RE.sub("", "".join(prose))]))


def _without_comments(line: str, commented: bool, *, more: bool) -> tuple[str, bool]:
    """*line* without the comments in it, and whether one goes on behind it. *commented*: one
    was open before it. *more*: a later line ends a comment; one that nothing ends is text."""
    kept: list[str] = []
    at = 0
    while True:
        if commented:
            end = line.find("-->", at)
            if end < 0:
                return "".join(kept), True
            at, commented = end + 3, False
        start = line.find("<!--", at)
        if start < 0 or (line.find("-->", start + 4) < 0 and not more):
            return "".join([*kept, line[at:]]), False
        kept.append(line[at:start])
        at, commented = start + 4, True


def _page_sections(body: str) -> dict[str, list[str]]:
    """The paragraphs of each member's section of *body*, by the section's header."""
    sections: dict[str, list[str]] = {}
    for chunk in member_sections(body)[1:]:
        header, _, text = chunk.partition("\n")
        paragraphs = (" ".join(p.split()) for p in re.split(r"\n\s*\n", _said(text)))
        # Memories whose file names were cut out share one heading.
        sections.setdefault(header.rstrip(), []).extend(p for p in paragraphs if p)
    return sections


def _split_at_stand_ins(text: str) -> list[str]:
    """*text* cut where a privacy rule took a value out: at its pointers and markers."""
    pieces, end = [], 0
    for start, stop, _name in placeholder_spans(text):
        pieces.append(text[end:start])
        end = stop
    return [*pieces, text[end:]]


def _is_filled(pieces: list[str], plain: str) -> bool:
    """Whether *plain* is *pieces* with a short value in each place between them.

    The pieces are looked for one after the other, never going back.
    """
    if not plain.startswith(pieces[0]):
        return False
    end = len(pieces[0])
    last = len(plain) - len(pieces[-1])
    for index, piece in enumerate(pieces[1:], 1):
        if index == len(pieces) - 1:
            at = last if plain.endswith(piece) else -1
        else:
            at = plain.find(piece, end + 1, end + 1 + _VALUE_MAX + len(piece))
        gap = plain[end : max(at, end)]
        if not (0 < len(gap) <= _VALUE_MAX and _VALUE_HINT_RE.search(gap)):
            return False
        if _SENTENCE_END_RE.search(gap):
            return False
        end = at + len(piece)
    return True


#: So many times the length of the texts are read to pair them; then they count as changed.
_PAIRING_READS = 20


def _whole_words(pieces: list[str]) -> list[str]:
    """The words of *pieces* no value can be a part of."""
    words: list[str] = []
    for at, piece in enumerate(pieces):
        found = piece.split()
        if at and not piece[:1].isspace():
            found = found[1:]
        if at < len(pieces) - 1 and not piece[-1:].isspace():
            found = found[:-1]
        words += found
    return words


def _pairs(marked: dict[str, list[str]], plain: list[str]) -> dict[str, str]:
    """For each text, one of the other side that is the same with values put in as pointers.

    *marked* are the texts with pointers, with their pieces. A text with none is left out.
    Each is looked up by the word of it that the fewest texts of *plain* have. The reading is
    bounded (:data:`_PAIRING_READS`), so texts made of the same words can be left out too.
    """
    having: dict[str, list[str]] = {"": plain}
    for text in plain:
        for word in dict.fromkeys(text.split()):
            having.setdefault(word, []).append(text)
    left = _PAIRING_READS * sum(map(len, [*marked, *plain]))
    found: dict[str, str] = {}
    by_word: dict[str, list[str]] = {}
    for text, pieces in marked.items():
        word = min(_whole_words(pieces), key=lambda w: len(having.get(w, ())), default="")
        by_word.setdefault(word, []).append(text)
        for other in having.get(word, ()):
            left -= len(other)
            if left < 0:
                return found
            if _is_filled(pieces, other):
                found[text] = other
                found.setdefault(other, text)
                break
    for text in plain:
        candidates = () if text in found else ("", *dict.fromkeys(text.split()))
        for other in (t for word in candidates for t in by_word.get(word, ())):
            left -= len(text)
            if left < 0:
                return found
            if _is_filled(marked[other], text):
                found[text] = other
                break
    return found


def _paired(ones: Iterable[str], others: Iterable[str]) -> dict[str, str]:
    """For each text of *ones* and *others*, the text of the other side that is the same with
    values put in as pointers, or back. Two texts that both have pointers are no pair."""
    found: dict[str, str] = {}
    sides = [
        {text: _split_at_stand_ins(text) for text in dict.fromkeys(texts)}
        for texts in (ones, others)
    ]
    for with_marks, without in (sides, sides[::-1]):
        marked = {text: pieces for text, pieces in with_marks.items() if len(pieces) > 1}
        plain = [text for text, pieces in without.items() if len(pieces) == 1]
        if marked and plain:
            found.update(_pairs(marked, plain))
    return found


def _edited_sections(old: str, new: str) -> set[str]:
    """The headers in *new* whose section has text that is new to the page, or lost some.

    A paragraph that only moved is no edit, so neither is a section under another name
    whose text was all on the page. A pointer stands for a value only where the same
    section lost one paragraph and gained the other.
    """
    before, after = _page_sections(old), _page_sections(new)
    all_before = {p for paragraphs in before.values() for p in paragraphs}
    all_after = {p for paragraphs in after.values() for p in paragraphs}
    renamed = _paired((h for h in before if h not in after), (h for h in after if h not in before))
    edited = set()
    for header, paragraphs in after.items():
        shown = header if header in before else renamed.get(header, "")
        gone = [p for p in before.get(shown, ()) if p not in all_after]
        come = [p for p in paragraphs if p not in all_before]
        same = _paired(gone, come) if gone and come else {}
        if (not shown and not paragraphs) or any(p not in same for p in (*gone, *come)):
            edited.add(header)  # with no paragraph there is only the heading to go by
    return edited


# ---------------------------------------------------------------------------
# The page a cluster already has (athenaeum#4582)
# ---------------------------------------------------------------------------

#: Heads the text of a page that no memory says, kept when the page takes more memories.
_KEPT_HEADING = "## Kept from the earlier page"
#: What :func:`note_compiled` keeps in the cache of this machine.
_COMPILED_LIST = "_memory_pages.json"
_NUMBERED_NOTE_RE = re.compile(r"(?m)^\[\^src-\d+\]: .*$")


def _row_refs(row: dict[str, Any]) -> set[str]:
    """The members of a cluster row as a page heading names them."""
    return {f"{Path(str(m)).parent.name}/{Path(str(m)).name}" for m in row.get("member_paths", [])}


def _paragraphs_of(ref: str, indexed_roots: list[Path], rows: list[dict[str, Any]]) -> set[str]:
    """The paragraphs a page section has from the member *ref* of one of *rows*."""
    for row in rows:
        for member in map(str, row.get("member_paths", [])):
            if f"{Path(member).parent.name}/{Path(member).name}" != ref:
                continue
            path = resolve_member_path(member, indexed_roots)
            if path is None:
                return set()
            try:
                _, body = parse_frontmatter(_read_member_text(path))
            except (*_REFUSALS, OSError, UnicodeDecodeError):
                return set()
            said = _page_sections(synthesize_body([(ref.partition("/")[0], path.name, body)]))
            return {p for paragraphs in said.values() for p in paragraphs}
    return set()


def _is_said(paragraph: str, said: set[str]) -> bool:
    """Whether *paragraph* is in *said*, also with values where it has pointers."""
    if paragraph in said:
        return True
    pieces = _split_at_stand_ins(paragraph)
    return len(pieces) > 1 and any(_is_filled(pieces, own) for own in said)


def _heading_ref(header: str) -> str:
    """What the heading of a page section names; see :func:`~athenaeum.page_text.member_refs`."""
    return (member_refs(f"{header}\n") or [""])[0]


class _Pages:
    """What the ``wiki/auto-*.md`` pages record about their members, read when first asked."""

    def __init__(
        self, view: storage.DirView, rows: list[dict[str, Any]], indexed_roots: list[Path]
    ) -> None:
        self.view = view
        self.rows = rows
        self.indexed_roots = indexed_roots
        self.clusters = [_row_refs(row) for row in rows]
        self.refs = set().union(*self.clusters)
        self._read: dict[str, tuple[dict[str, Any], dict[str, list[str]]] | None] = {}
        self._said: dict[str, set[str]] = {}

    def read(self, name: str) -> tuple[dict[str, Any], str] | None:
        """Frontmatter and body of the page *name*, ``None`` for none or one not readable."""
        if self.view.files.meta(name) is None:
            return None
        try:
            data = self.view.pages.read(name)
        except (*_REFUSALS, OSError):
            return None
        if data is None:
            return None
        meta, body = parse_frontmatter(data.decode("utf-8", errors="replace"))
        return meta if isinstance(meta, dict) else {}, body

    def members(self, name: str) -> tuple[dict[str, Any], dict[str, list[str]]] | None:
        """Frontmatter and member sections of the page *name*."""
        if name not in self._read:
            page = self.read(name)
            self._read[name] = None if page is None else (page[0], _page_sections(page[1]))
        return self._read[name]

    @functools.cached_property
    def by_member(self) -> dict[str, set[str]]:
        """Memory pages by what a heading of theirs names."""
        found: dict[str, set[str]] = {}
        if not self.view.present():
            return found
        pattern = f"{AUTO_WIKI_PREFIX}*.md"
        for each in self.view.files.list("", recursive=False, pattern=pattern):
            page = self.members(each.key.name)
            if page is None or page[0].get("type") != "auto-memory":
                continue
            if page[0].get("superseded_by") or page[0].get("deprecated"):
                continue
            for header in page[1]:
                found.setdefault(_heading_ref(header), set()).add(each.key.name)
        return found

    def said(self, ref: str) -> set[str]:
        if ref not in self._said:
            self._said[ref] = _paragraphs_of(ref, self.indexed_roots, self.rows)
        return self._said[ref]

    def recorded(
        self, sections: dict[str, list[str]], mine: set[str]
    ) -> tuple[set[str], set[str]]:
        """The members of *mine* that a page with *sections* records, and the others it does.

        A heading without a file name stands for a member of that scope that says one of its
        paragraphs. One that a member of another cluster says too is something else.
        """
        found: set[str] = set()
        other: set[str] = set()
        for header, paragraphs in sections.items():
            ref = _heading_ref(header)
            if "/" in ref:
                (found if ref in mine else other).add(ref)
                continue
            for paragraph in paragraphs:
                saying = {
                    m
                    for m in self.refs
                    if m.startswith(f"{ref}/") and _is_said(paragraph, self.said(m))
                }
                found |= saying & mine
                other |= saying - mine
        return found, other

    def own_page(self, entry: MergedWikiEntry, mine: set[str]) -> str:
        """The name, without ``auto-``, of the one page that is this cluster's own, or ``""``.

        A memory page is when it records members of *mine* and nothing else. With several,
        the one that records all that the others do. The page at the name the cluster's
        files give stays in the running when it records something else too.
        """
        derived = self.members(entry.filename)
        if derived and self.recorded(derived[1], mine) == (mine, set()):
            return entry.topic_slug
        index = self.by_member
        keys = mine | {m.partition("/")[0] for m in mine}
        pool: dict[str, set[str]] = {}
        for name in sorted(set().union(*(index.get(key, set()) for key in keys))):
            page = self.members(name)
            assert page is not None  # the index holds pages that were read
            found, other = self.recorded(page[1], mine)
            if found and (not other or name == entry.filename):
                pool[name] = found
        best = [name for name, found in pool.items() if all(found >= o for o in pool.values())]
        if len(best) != 1:
            best = [entry.filename] if entry.filename in pool else []
        return best[0][len(AUTO_WIKI_PREFIX) : -len(".md")] if best else ""

    def may_write(self, entry: MergedWikiEntry, mine: set[str]) -> bool:
        """Whether *entry* may replace the page at its name: there is none that names a
        member, the page is of the very same cluster, or it records more members of *mine*
        than of any other cluster."""
        page = self.members(entry.filename)
        if page is None or not page[1]:
            return True
        meta, sections = page
        if meta.get("cluster_id") in (entry.cluster_id, entry.shown_id or entry.cluster_id):
            return True
        found, other = self.recorded(sections, mine)
        return bool(found) and all(len(other & theirs) < len(found) for theirs in self.clusters)


def _kept_text(
    entry: MergedWikiEntry,
    meta: dict[str, Any],
    body: str,
    said: set[str] | None,
    refs: set[str],
) -> str:
    """The text of a page's *body* that *entry*, which replaces it, has to keep, or ``""``.

    What is under :data:`_KEPT_HEADING` stays. With *said*, what the members of the cluster
    say, every other block that neither they nor *entry* say is kept too, but for those in
    the section of a memory that is gone: its text goes with it.
    """
    body = body.replace("\r\n", "\n")
    footnotes = render_source_footnotes(list(meta.get("sources") or []))
    if footnotes:
        body = body.replace(footnotes.rstrip("\n"), "\n")
    first, *sections = member_sections(body)
    first, marked, kept = f"\n{first}".partition(f"\n{_KEPT_HEADING}\n")
    blocks = [kept.strip("\n")] if marked else []
    if said is not None:
        said = said.union(*_page_sections(entry.body).values())
        rest = [first]
        for section in sections:
            header, _, text = section.partition("\n")
            ref = _heading_ref(header)
            of_it = next(iter(_page_sections(section).values()), [])
            # A heading without its file name is of a memory that says some of the section.
            if ref in refs if "/" in ref else any(_is_said(p, said) for p in of_it):
                rest.append(text)
        for text in rest:
            for block in _blocks(_NUMBERED_NOTE_RE.sub("", text)):
                plain = _FOOTNOTE_RE.sub("", block)
                paragraphs = (" ".join(p.split()) for p in re.split(r"\n\s*\n", _said(plain)))
                if all(_is_said(p, said) for p in paragraphs if p):
                    continue
                if plain.strip() not in blocks:
                    blocks.append(plain.strip("\n"))
    text = "\n\n".join(b for b in blocks if b)
    if closer := open_fence(text):
        text = f"{text}\n{closer}"
    return text


def _blocks(text: str) -> list[str]:
    """*text* cut at its blank lines, a code block kept whole."""
    blocks: list[list[str]] = [[]]
    fence: tuple[str, int] | None = None
    for line in text.split("\n"):
        if fence is None and not line.strip():
            blocks.append([])
            continue
        fence = advance_fence(line, fence)
        blocks[-1].append(line)
    return ["\n".join(block) for block in blocks if block]


def _settle_expiry(entry: MergedWikiEntry, view: Any, config: dict[str, Any] | None) -> None:
    """Set ``valid_until`` of *entry* with the page it replaces taken into account.

    - An undated note counts from the compile that first gives it a section on the
      page, or changes the text of that section, never from a file time
      (athenaeum#4538). Otherwise the page's own date stands for it: the page keeps
      only the date the compile wrote. *entry* must hold the text as it will be written.
    - A date on the page that this pass did not write is the owner's. It stays, and only
      a note that is new to the page or edited can move it later.
    - A page with a member that has no end loses a date this pass wrote.
    """
    if not entry.expiry_horizon:
        return
    today = date.today()
    horizon = entry.expiry_horizon
    raw = view.pages.read(entry.filename)
    meta, body = parse_frontmatter((raw or b"").decode("utf-8", errors="replace"))
    written = str(meta.get("valid_until_derived") or "")
    kept = parse_valid_until(meta)
    # A page from before the record was kept.
    unrecorded = raw is not None and "valid_until_derived" not in meta
    # Behind the last section the page has its sources, which *entry* does not hold yet. An
    # excerpt can have several lines. The last match: a note can quote such a line itself.
    sources = [match.start() for match in _SOURCES_RE.finditer(body)]
    edited = _edited_sections(body[: sources[-1]] if sources else body, entry.body)
    new = [note for note in entry.expiry_notes if note.header in edited]

    latest = _latest_until(entry.expiry_notes, horizon, today)
    fresh = _latest_until(new, horizon, today)
    declared = _latest_until([n for n in entry.expiry_notes if n.until], horizon, today)
    dated = all(note.until for note in entry.expiry_notes)
    owned = False
    if raw is None:
        until = latest
    elif unrecorded:
        # Nothing says who wrote the date: one past what a compile today could give
        # was not derived.
        owned = kept is not None and kept > today + timedelta(days=horizon)
        if kept is None:
            until = latest
        elif not dated:
            until = max(kept.isoformat(), fresh)
        else:
            # Kept when a day apart: a stamped name used to give the written day.
            moved = latest > (kept + timedelta(days=1)).isoformat()
            until = latest if moved else kept.isoformat()
    elif kept is None:
        # One written here and gone was removed by the owner: only a new note sets
        # another. With none ever written, the members say.
        until = fresh if written else latest
    else:
        owned = kept.isoformat() != written
        if owned:
            until = max(kept.isoformat(), fresh)
        elif dated:
            until = latest  # corrected where the member declares it
        else:
            # A bucket that now lasts longer gives its extra days.
            before = resolve_decay_horizon_days(parse_bucket(meta), config)
            longer = kept + timedelta(days=max(horizon - before, 0) if before else 0)
            until = max(longer.isoformat(), declared, fresh)
    if entry.expiry_open:
        until = kept.isoformat() if owned and kept else ""

    entry.valid_until = until
    if unrecorded and dated and not entry.expiry_open:
        entry.valid_until_derived = latest
    elif (owned and kept and until == kept.isoformat()) or (kept is None and not until):
        entry.valid_until_derived = written  # still not ours, or still removed
    else:
        entry.valid_until_derived = until


def _derive_page_valid_until(
    am: AutoMemoryFile | None,
    *,
    config: dict[str, Any] | None = None,
    today: date | None = None,
) -> str:
    """Page-level ``valid_until`` for the fold-winning member *am*, or ``""``.

    ``""`` — i.e. NO ``valid_until`` key at any layer — whenever:

    - there is no bucketed member (*am* is ``None``), or
    - the winning bucket is ``durable``. A durable page must never acquire a
      derived expiry, and :func:`athenaeum.audit_settings.resolve_decay_horizon_days`
      has no knob that could give it one (it returns ``0`` for every bucket
      but ``daily``/``weekly``), so this is enforced in two places rather
      than one.

    Only-fill-never-override: a member that ALREADY declares ``valid_until``
    keeps its own bound verbatim — the derivation fills an absent bound and
    never rewrites a declared one, the same posture
    :func:`_stamp_member_validity` takes at the per-source layer.
    """
    if am is None or not am.bucket:
        return ""
    # The durable gate comes FIRST, before the only-fill-never-override branch
    # below: a member carrying BOTH ``bucket: durable`` and its own
    # ``valid_until:`` must still compile to a page with no bound at all.
    # "No ``valid_until`` at any layer" is a property of the DURABLE bucket,
    # not merely of the derivation — so inheriting a declared bound here would
    # hand a durable page an expiry and make it sweepable. The per-source
    # record keeps its declared bound byte-identical either way; only the
    # page-level key is suppressed.
    horizon = resolve_decay_horizon_days(am.bucket, config)
    if horizon <= 0:
        return ""
    if am.valid_until:
        return am.valid_until
    return (_decay_anchor_date(am, today=today) + timedelta(days=horizon)).isoformat()


def merge_cluster_row(
    row: dict[str, Any],
    *,
    indexed_roots: list[Path],
    am_by_path: dict[str, AutoMemoryFile],
    ephemeral_scopes: list[str] | None = None,
    operational_markers: list[str] | None = None,
    as_of: date | None = None,
    config: dict[str, Any] | None = None,
    reader: ContentReader,
) -> MergedWikiEntry | None:
    """Build one :class:`MergedWikiEntry` from a cluster JSONL row.

    Returns ``None`` when every member path fails to resolve to a live
    file on disk — C2's rotated reports may reference files that have
    been removed between runs, and we prefer to skip such rows with a
    log line rather than crash the whole merge pass.

    ``as_of`` (issue athenaeum#359, compile-as-of) rewinds the per-member active
    predicate: a member is excluded when ``is_inactive(as_of)`` — its
    ``valid_until`` had already passed on ``as_of`` OR it carries a
    tombstone. Left ``None`` (the default) the predicate keys on today,
    matching the live compile. This is VALID-time, not transaction-time:
    a member ingested after ``as_of`` but whose validity window covers
    ``as_of`` is still blended (see :func:`compile_as_of`).

    ``config`` (issue athenaeum#1840) is read for ONE thing only: the
    operator-adjustable decay horizons behind the derived page-level
    ``valid_until`` (:func:`athenaeum.audit_settings.resolve_decay_horizon_days`).
    Left ``None`` the code defaults apply, so every existing caller's output
    is unchanged.

    C4 (athenaeum#198): contradiction detection is NOT performed here — the caller
    (:func:`merge_clusters_to_wiki`) runs it against the resolved member
    list and sets ``contradictions_detected`` + ``contradiction`` on the
    return value before rendering. This keeps ``merge_cluster_row`` a pure
    function over the JSONL row and member bodies.
    """
    cluster_id = str(row.get("cluster_id", ""))
    member_paths_raw: list[str] = [str(m) for m in row.get("member_paths", [])]
    centroid_score_raw = row.get("centroid_score", 1.0)
    try:
        centroid_score = float(centroid_score_raw)
    except (TypeError, ValueError):
        centroid_score = 1.0
    # Issue athenaeum#421: complete-linkage coherence metric. Pre-athenaeum#421 rows lack the
    # field; default 1.0 (treated as a clique — nothing to suppress).
    min_pairwise_raw = row.get("min_pairwise_score", 1.0)
    try:
        min_pairwise_score = float(min_pairwise_raw)
    except (TypeError, ValueError):
        min_pairwise_score = 1.0

    members: list[tuple[str, AutoMemoryFile]] = []
    resolved_member_paths: list[str] = []
    rule = label_rule(config)
    stricter = int(row.get("stricter_members", 0) or 0)  # left out of the report
    for mp in member_paths_raw:
        resolved = resolve_member_path(mp, indexed_roots)
        if resolved is None:
            log.warning(
                "cluster %s: member %s did not resolve; skipping that member",
                cluster_id,
                mp,
            )
            continue
        if not note_fits_unlabelled(resolved, rule):  # athenaeum#4490
            stricter += 1
            continue
        key = str(resolved)
        am = am_by_path.get(key)
        if am is None:
            # The clusters file referenced a real file that C1 didn't
            # discover (e.g. intermediate edits mid-run). Build a minimal
            # shim so we can still read its body + frontmatter — this
            # keeps C3 resilient to discovery skew.
            try:
                text = _read_member_text(resolved)
            except _REFUSALS:
                raise
            except (OSError, UnicodeDecodeError):
                log.warning(
                    "cluster %s: %s unreadable; skipping that member",
                    cluster_id,
                    resolved,
                )
                continue
            meta, _ = parse_frontmatter(text)
            if memory_is_picked(config, resolved.name, meta, text):
                continue  # athenaeum#4486: discovery leaves it in raw/, and says so
            scope_guess = resolved.parent.name
            origin_session_id = meta.get("originSessionId") if meta else None
            origin_turn_raw = meta.get("originTurn") if meta else None
            try:
                origin_turn = (
                    int(cast(Any, origin_turn_raw)) if origin_turn_raw is not None else None
                )
            except (TypeError, ValueError):
                origin_turn = None
            sources_raw = meta.get("sources") if meta else None
            if isinstance(sources_raw, list):
                sources = [str(s) for s in sources_raw if isinstance(s, str)]
            else:
                sources = []
            try:
                shim_refines = parse_refines(meta if meta else None)
                shim_supersedes = parse_supersedes(meta if meta else None)
                shim_merge_rejected_with = parse_merge_rejected_with(
                    meta if meta else None
                )
            except ValueError as exc:
                log.warning(
                    "cluster %s shim: invalid refines/supersedes/merge_rejected_with "
                    "on %s (%s); treating as empty",
                    cluster_id,
                    resolved,
                    exc,
                )
                shim_refines = []
                shim_supersedes = []
                shim_merge_rejected_with = []
            # Issue athenaeum#181: same self-reference lint as discover_auto_memory_files.
            shim_name = str(meta.get("name", "")) if meta else ""
            shim_refines, shim_supersedes = _strip_self_reference(
                shim_name, shim_refines, shim_supersedes, resolved
            )
            shim_merge_rejected_with = _strip_self_reference_merge_rejected_with(
                shim_name, shim_merge_rejected_with, resolved
            )
            am = AutoMemoryFile(
                path=resolved,
                origin_scope=scope_guess,
                memory_type="unknown",
                name=shim_name,
                description=str(meta.get("description", "")) if meta else "",
                origin_session_id=(
                    str(origin_session_id) if origin_session_id is not None else None
                ),
                origin_turn=origin_turn,
                sources=sources,
                refines=shim_refines,
                supersedes=shim_supersedes,
                merge_rejected_with=shim_merge_rejected_with,
                # Issue athenaeum#191: non-destructive inactive markers.
                superseded_by=parse_superseded_by(meta if meta else None),
                deprecated=parse_deprecated(meta if meta else None),
                # Issue athenaeum#308: claim-level temporal validity bounds.
                valid_from=validity_bound_str(meta if meta else None, "valid_from"),
                valid_until=validity_bound_str(meta if meta else None, "valid_until"),
                reader=reader,
                # Issue athenaeum#904: optional decay bucket.
                bucket=parse_bucket(meta if meta else None),
            )
        # Issue athenaeum#278: secondary ephemeral guard. discover_auto_memory_files
        # already drops ephemeral intake, so the only way one reaches here is
        # a STALE cluster JSONL row referencing a file C1 no longer discovers
        # (the shim path above). Re-classify every resolved member so such a
        # stray can never materialize a durable page. Reads the member's own
        # frontmatter + body when the C1 record (which has no body) is the
        # shim; the strong scope-glob / ``ephemeral:true`` signals fire either
        # way. No-op when no patterns are configured.
        if ephemeral_scopes or operational_markers:
            try:
                _mtext = _read_member_text(am.path)
                _mmeta, _mbody = parse_frontmatter(_mtext)
            except _REFUSALS:
                raise
            except (OSError, UnicodeDecodeError):
                _mmeta, _mbody = {}, ""
            eph_reason = classify_ephemeral(
                am.origin_scope,
                _mmeta,
                _mbody,
                ephemeral_scopes=ephemeral_scopes or [],
                operational_markers=operational_markers or [],
            )
            if eph_reason is not None:
                log.info(
                    "cluster %s: member %s is ephemeral (%s); excluding from compile",
                    cluster_id,
                    mp,
                    eph_reason,
                )
                continue
        # Issue athenaeum#191: skip members marked inactive (superseded_by / deprecated)
        # so their bodies are never composed into the wiki entry and they do
        # not contribute sources. Inactive files stay on disk for audit.
        # Issue athenaeum#359: ``as_of`` rewinds this member predicate for compile-as-of.
        if am.is_inactive(as_of):
            log.info(
                "cluster %s: member %s is inactive (superseded/deprecated); excluding from compile",
                cluster_id,
                mp,
            )
            continue
        members.append((mp, am))
        resolved_member_paths.append(mp)

    if stricter:
        log.warning(
            "cluster %s: %d member(s) have a label stricter than a compiled page takes "
            "(privacy.labels); left out and kept in raw/",
            cluster_id,
            stricter,
        )

    if not members:
        # Either no members resolved, or every resolved member is inactive
        # (athenaeum#191) — skip the row entirely; there is no live claim to compile.
        log.info("cluster %s: no active members; skipping row", cluster_id)
        return None

    topic_slug = derive_topic_slug(resolved_member_paths, cluster_id)
    origin_scopes_set: list[str] = []
    for _mp, am in members:
        if am.origin_scope not in origin_scopes_set:
            origin_scopes_set.append(am.origin_scope)

    # Issue athenaeum#904 / athenaeum#1840: page-level decay bucket, folded
    # MOST-DURABLE-WINS over the ACTIVE members (deterministic — ``members``
    # is already filtered to active-only, in cluster-row order; ties keep the
    # first member at the winning level). athenaeum#904 shipped
    # first-non-empty-member-wins, which let one transient member mark a
    # cluster that also holds a durable claim ``daily`` purely by being
    # earlier in the row. The page-level ``valid_until`` is derived from the
    # SAME winning member so bucket and horizon can never disagree.
    bucket_member = _fold_bucket(members)
    bucket = bucket_member.bucket if bucket_member is not None else ""
    horizon = resolve_decay_horizon_days(bucket, config) if bucket else 0
    # athenaeum#4541: a member with no bucket and no expiry has no end, so neither
    # has the page.
    expiry_open = bool(horizon) and any(
        not am.bucket and not am.valid_until for _mp, am in members
    )

    # Sources: parse each member's sources[] from frontmatter (source of
    # truth), plus a synthetic entry from originSessionId/turn when a
    # member has no sources[] at all.
    raw_sources: list[dict[str, Any]] = []
    # Issue athenaeum#1730: the SAME sources, kept partitioned by the member
    # that cited them. The flat ``raw_sources`` list is what dedupes into the
    # page's footnote definitions; this parallel list is what lets each
    # member's own sentences cite its own sources instead of the page-level
    # union. Index-aligned with ``members``.
    member_sources: list[list[dict[str, Any]]] = []
    for _mp, am in members:
        try:
            text = _read_member_text(am.path)
        except _REFUSALS:
            raise
        except (OSError, UnicodeDecodeError):
            text = ""
        meta, _ = parse_frontmatter(text) if text else ({}, "")
        sources_raw = meta.get("sources") if meta else None
        own: list[dict[str, Any]] = []
        if isinstance(sources_raw, list) and sources_raw:
            for s in sources_raw:
                parsed = _parse_one_source(s, am.origin_scope)
                if parsed is not None:
                    # Issue athenaeum#308 (slice 4): the member's temporal validity window
                    # travels with each claim it cites into the compiled entry.
                    _stamp_member_validity(parsed, am)
                    raw_sources.append(parsed)
                    own.append(parsed)
        else:
            implicit = _am_as_implicit_source(am)
            if implicit is not None:
                _stamp_member_validity(implicit, am)
                raw_sources.append(implicit)
                own.append(implicit)
        member_sources.append(own)

    deduped = dedupe_sources(raw_sources)

    # Issue athenaeum#1730: resolve each member's sources to the ``[^src-N]``
    # labels ``render_source_footnotes`` will define for them. The label is
    # the source's 1-based position in ``deduped``, found through the SAME
    # ``(session, turn)`` identity the dedupe collapsed on
    # (:func:`source_dedupe_key`) — so a member whose citation was deduped
    # away against an earlier member's still marks its sentences with the
    # surviving footnote rather than losing its citation.
    label_by_key: dict[tuple[str, Any], str] = {}
    for position, source in enumerate(deduped, 1):
        label_by_key.setdefault(source_dedupe_key(source), marker_label(position))
    member_labels: list[list[str]] = []
    for own in member_sources:
        labels: list[str] = []
        for source in own:
            label = label_by_key.get(source_dedupe_key(source))
            if label is not None and label not in labels:
                labels.append(label)
        member_labels.append(labels)

    # Body: concatenate member bodies (minus frontmatter) with a scope/
    # filename header and paragraph-level dedupe, each member's prose stamped
    # with that member's own footnote markers.
    member_bodies: list[tuple[str, str, str]] = []
    body_labels: list[list[str]] = []
    expiry_notes: list[ExpiryNote] = []
    for index, (_mp, am) in enumerate(members):
        try:
            text = _read_member_text(am.path)
        except _REFUSALS:
            raise
        except (OSError, UnicodeDecodeError):
            continue
        _, body = parse_frontmatter(text)
        member_bodies.append((am.origin_scope, am.path.name, body))
        body_labels.append(member_labels[index])
        # The members of the winning bucket, and any other that declares its end.
        if horizon and (am.bucket == bucket or (not am.bucket and am.valid_until)):
            expiry_notes.append(_expiry_note(am, config=config))

    body = synthesize_body(member_bodies, body_labels)
    valid_until = ""
    if not expiry_open:
        today = as_of if as_of is not None else date.today()
        valid_until = _latest_until(expiry_notes, horizon, today)

    return MergedWikiEntry(
        topic_slug=topic_slug,
        cluster_id=cluster_id,
        cluster_centroid_score=centroid_score,
        min_pairwise_score=min_pairwise_score,
        # Always False: issue athenaeum#1256 retired the C4 detector that used
        # to set this; nothing in this module ever overrides it now.
        contradictions_detected=False,
        origin_scopes=origin_scopes_set,
        sources=deduped,
        body=body,
        member_paths=resolved_member_paths,
        resolved_members=[am for _mp, am in members],
        bucket=bucket,
        valid_until=valid_until,
        expiry_notes=expiry_notes,
        expiry_horizon=horizon,
        expiry_open=expiry_open,
    )


def _is_low_cohesion_cross_scope(
    entry: MergedWikiEntry,
    *,
    floor: float,
    min_scopes: int,
) -> bool:
    """True when *entry* matches the low-cohesion cross-scope over-cluster signature.

    Issue athenaeum#278. The cross-scope ``similarity`` clustering path over-clusters:
    single-linkage chains a coherent source doc with vaguely-similar
    operational notes from many scopes into one low-cohesion blend page. The
    gate fires only when ALL hold:

    * the floor is active (``floor > 0`` -- the feature is opt-in);
    * the cluster's mean intra-cohesion is STRICTLY below the floor
      (``cluster_centroid_score < floor`` -- a cluster sitting exactly at the
      floor materializes; the boundary is inclusive-keep); and
    * the cluster spans at least *min_scopes* distinct origin scopes (the
      cross-scope signature).

    Gating on BOTH low cohesion AND multi-scope origin is deliberate: a
    low-cohesion SINGLE-scope cluster (legitimately diverse intake from one
    project) and a small coherent cluster must NOT be suppressed. Singletons
    (``cluster_centroid_score == 1.0``, one scope) never trip either arm.
    """
    if floor <= 0.0:
        return False
    if entry.cluster_centroid_score >= floor:
        return False
    return len(entry.origin_scopes) >= min_scopes


def render_source_footnotes(sources: list[dict[str, Any]]) -> str:
    """Render ``[^name]: **Source:** ...`` footnotes for a source list (athenaeum#260).

    Each origin-traced source becomes one Markdown footnote definition
    carrying its ``source_type`` + ``source_ref``, matching the worked
    example's ``[^name]: **Source:** ...`` style
    (``wiki/0a1b2c3d-ada-lovelace.md``). Labels are stable (``src-1``,
    ``src-2``, ...) over the deterministic deduped source order.

    The ULTIMATE-source rule is preserved here: the rendered ref is the
    source's ``source_ref`` (session+turn / URL / document path), back-filled
    from session+turn when absent — never the raw ``auto-memory/...``
    filename. Returns ``""`` for an empty source list.

    Issue athenaeum#262 (slice C of athenaeum#259): when a source carries the granular
    ``claim`` text moved into this entry (and a resolved ``verdict`` /
    disposition, when one exists), they are appended to the footnote so the
    wiki fact keeps a footnote-level diff target for future intake — the
    contradiction engine now compares new memories against THIS, not the
    retired raw atom. Both are optional; pre-slice-C sources render exactly
    as before.

    Issue athenaeum#308 (slice 4): when a source carries a per-claim temporal validity
    window (``valid_from`` / ``valid_until``, stamped from the contributing
    member), a ``— **Valid:** <window>`` clause is appended. Optional — a
    source with no window (open interval) renders exactly as before.
    """
    lines: list[str] = []
    for i, src in enumerate(sources, 1):
        source_type = coerce_source_type(src.get("source_type"))
        source_ref = src.get("source_ref") or _default_source_ref(src)
        text = f"**Source:** {source_type}"
        if source_ref:
            text += f" — `{source_ref}`"
        scope = src.get("origin_scope")
        if scope:
            text += f" (origin scope `{scope}`)"
        excerpt = src.get("excerpt")
        if excerpt:
            text += f': "{excerpt}"'
        claim = src.get("claim")
        if claim is not None and str(claim).strip():
            text += f' — **Claim:** "{str(claim).strip()}"'
        verdict = src.get("verdict")
        if verdict is not None and str(verdict).strip():
            text += f" — **Verdict:** {str(verdict).strip()}"
        # Issue athenaeum#308 (slice 4): per-claim compiled validity window. Optional —
        # a source with no window (open interval) renders exactly as before.
        window = _validity_window_phrase(src)
        if window:
            text += f" — **Valid:** {window}"
        lines.append(f"[^src-{i}]: {text}")
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def render_merged_entry(entry: MergedWikiEntry) -> str:
    """Render a :class:`MergedWikiEntry` as a full wiki markdown file.

    Frontmatter shape:
    - Always present: ``name``, ``type``, ``cluster_id``,
      ``cluster_centroid_score``, ``contradictions_detected``,
      ``origin_scopes``, ``sources``. ``contradictions_detected`` is always
      ``False`` from this lane (issue athenaeum#1256 retired the C4 detector
      that used to set it) and this function no longer derives a ``status``
      key from it — issue athenaeum#2435 removed that dead branch, since
      nothing reaches it through :class:`MergedWikiEntry` any more; a
      contested page's ``status: contradiction-flagged`` key is written
      directly by the comparator / verdict-effects lane instead (see
      :mod:`athenaeum.verdict_effects`), never through this renderer.
    - ``aliases``: issue athenaeum#1596. A fused cluster's own ``name`` is a
      synthesized slug (:func:`derive_topic_slug`) that matches none of the
      individual members' written names — the addressability harm the issue
      describes. Every member name from :attr:`MergedWikiEntry.member_names`
      OTHER than the chosen ``topic_slug`` itself is preserved here, so the
      page stays findable under every name a caller originally wrote it
      under (FTS5/keyword backends already index ``aliases:`` — see
      ``search.py``'s ``_row_for`` / ``_extract_frontmatter_fields``).
      Omitted entirely when empty (a singleton cluster, or a fused cluster
      whose members all happened to share one name) — same omit-at-default
      convention every optional field in this dict follows.
    """
    meta: dict[str, Any] = {
        "name": entry.topic_slug,
        "type": "auto-memory",
        "cluster_id": entry.shown_id or entry.cluster_id,
        "cluster_centroid_score": round(entry.cluster_centroid_score, 4),
        "contradictions_detected": bool(entry.contradictions_detected),
        "origin_scopes": list(entry.origin_scopes),
        "sources": list(entry.sources),
    }
    aliases = [
        n for n in entry.member_names if n != entry.topic_slug and n not in entry.hidden_names
    ]
    if aliases:
        meta["aliases"] = aliases
    # Issue athenaeum#261: mark the entry as a retired-on-move long-term memory.
    if entry.retired:
        meta["retired"] = True
    # Issue athenaeum#904: page-level decay bucket, alongside the existing
    # ``valid_from``/``valid_until`` validity fields (athenaeum#308, per-source —
    # see ``render_source_footnotes``). Omitted entirely when unset, same
    # omit-at-default rule every optional field in this dict follows.
    if entry.bucket:
        meta["bucket"] = entry.bucket
    # Issue athenaeum#1840: the bucket's DERIVED horizon, rendered immediately
    # next to the bucket it came from. This is the existing athenaeum#308
    # ``valid_until`` key, not a parallel one — which is precisely what makes
    # the compiled page legible to ``athenaeum.decay_sweep`` and to
    # ``recall_service._is_deprioritized_for_currency``, both of which already
    # key on ``models.valid_until_expired``. Omitted entirely when unset
    # (always, for a ``durable`` or unbucketed page).
    if entry.valid_until:
        meta["valid_until"] = entry.valid_until
    if entry.valid_until_derived is not None:
        meta["valid_until_derived"] = entry.valid_until_derived
    # Issue athenaeum#260: append origin-traced source footnotes to the BODY (sources
    # already render to frontmatter above; the footnotes give the human-
    # readable, ultimate-source citation the worked example used).
    body = entry.body
    footnotes = render_source_footnotes(entry.sources)
    if footnotes:
        sep = "" if body.endswith("\n") or not body else "\n"
        body = f"{body}{sep}\n{footnotes}"
    return render_frontmatter(meta) + "\n" + body


def _text_digest(body: str) -> str:
    return raw_hold.sha(body.replace("\r\n", "\n").strip().encode("utf-8"))


def _compiled_digests(store: storage.StorageFacade) -> dict[str, str]:
    """The digest of the text a compile last wrote for each memory page, by file name.

    In the cache of this machine and not on the page, where a reader who is refused a value
    could check a guess at it. A page that is not in it may have been edited."""
    try:
        area, name = raw_hold.own_list(store, _COMPILED_LIST)
        found = json.loads(area.read(name))
    except (OSError, ValueError, local.LocalRefusal):
        return {}
    return found if isinstance(found, dict) else {}


def note_compiled(store: storage.StorageFacade, pages: dict[str, str]) -> None:
    """Record the text of *pages*, file name to whole page, as what a compile wrote."""
    if not pages:
        return
    digests = {name: _text_digest(parse_frontmatter(text)[1]) for name, text in pages.items()}
    try:
        area, name = raw_hold.own_list(store, _COMPILED_LIST)
        area.put(name, json.dumps({**_compiled_digests(store), **digests}).encode("utf-8"))
    except (OSError, local.LocalRefusal) as exc:
        log.warning("merge: what was compiled is not recorded (%s)", type(exc).__name__)


#: The texts of a source that its footnote shows on the page.
_SHOWN_SOURCE_FIELDS = ("claim", "excerpt", "source_ref", "verdict")


def _shown_texts(entry: MergedWikiEntry) -> list[tuple[dict[str, Any], str]]:
    """The source fields a page shows, as ``(source, field)``."""
    return [
        (source, name)
        for source in entry.sources
        for name in _SHOWN_SOURCE_FIELDS
        if isinstance(source.get(name), str)
    ]


def _settled_from(entry: MergedWikiEntry) -> bytes:
    """The texts :func:`settle_entry` decides about, before it does."""
    shown = [source[name] for source, name in _shown_texts(entry)]
    return json.dumps([entry.topic_slug, entry.body, *shown]).encode("utf-8")


def settle_entry(
    entry: MergedWikiEntry,
    store: storage.StorageFacade,
    context: Callable[[], AttributionContext] | None = None,
) -> None:
    """Let the librarian decide about the flagged values of *entry* (athenaeum#4002).

    A matched value is replaced by a pointer in the body and in the sources, which the page
    shows as footnotes and has in its frontmatter. An undecided one stays, and the store
    then holds the page.

    Raises:
        UndecidedText: the entry may not be written.
    """
    shown = _shown_texts(entry)
    entry.body, *texts = settle_parts(
        [entry.body, *(source[name] for source, name in shown)],
        store=store,
        page=storage.clear_page_ref("", entry.filename.removesuffix(".md")),
        page_type="auto-memory",
        page_name=entry.topic_slug,
        source_ref=f"cluster:{entry.cluster_id}",
        context=context,
    )
    for (source, name), text in zip(shown, texts, strict=True):
        source[name] = text


def _off_corpus_erasure_class_slugs(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> set[str]:
    """Slugs already present in the off-corpus store (issue athenaeum#1116 AC1).

    :mod:`athenaeum.erasure`'s ``classify_inference_taint`` needs the set of
    slugs that are ALREADY erasure-class to decide whether a compiled
    ``## Inference`` block's basis taints its page. This module has no
    page-level ``data_class`` classification of its own to consult (that is
    :mod:`athenaeum.erasure`'s territory, out of scope here) — the live
    signal a wired system actually has is off-corpus STORE MEMBERSHIP
    itself: a page already routed off-corpus (by this same routing, by the
    answers lane's re-ingestion classification, or by an operator) is
    exactly what "erasure-class content" cashes out to once a real
    off-corpus surface exists. Empty when off-corpus is not configured (the
    common case today) — see :func:`_route_merged_entry_write`'s docstring
    for the off-corpus-absent posture that follows from that.
    """
    knowledge_path = store.directory()
    slugs: set[str] = set()
    for stem in storage.off_corpus_page_stems(config, knowledge_path):
        slugs.add(stem)
        if stem.startswith(AUTO_WIKI_PREFIX):
            slugs.add(stem[len(AUTO_WIKI_PREFIX) :])
    return slugs


def _route_merged_entry_write(
    entry: MergedWikiEntry,
    text: str,
    *,
    store: storage.StorageFacade,
    wiki_view: storage.DirView,
    config: dict[str, Any] | None,
    erasure_class_slugs: set[str],
) -> Path | None:
    """Write one compiled entry, routing a derivation-tainted page off-corpus
    instead of the ordinary git-tracked corpus (issue athenaeum#1116 AC1).

    A page is tainted when one of its ``## Inference`` blocks' ``**Basis**``
    cites a slug in *erasure_class_slugs*
    (:func:`athenaeum.erasure.classify_inference_taint`) — "a paraphrase in
    git is the same leak as a quote" (that function's docstring).

    **Refusal (operator ruling, athenaeum#3526).** When off-corpus IS configured,
    a tainted page is written there instead of under *wiki_view*'s folder and this
    function returns ``None`` -- nothing lands in the ordinary corpus. When it is
    NOT configured the page is refused: the storage seam raises
    :class:`athenaeum.storage.ErasureRouteRefused`, nothing is written, and the
    caller reports it. The earlier fallback (write to the ordinary corpus with an
    ``erasure-taint-not-routed`` warning) is removed. The choice of location is the
    seam's (:func:`athenaeum.storage.route_erasure_class_write`), not this writer's.

    Returns the path written under *wiki_view*'s folder, or ``None`` when the page
    was routed off-corpus instead (so callers can log accordingly). Raises
    :class:`athenaeum.storage.ErasureRouteRefused` for a tainted page with
    off-corpus unconfigured.
    """
    from athenaeum.erasure import classify_inference_taint

    # The store is the knowledge root's. *wiki_view* is a view over a folder: a compile-as-of
    # write goes to a scratch directory that may lie inside the store, which a wiki_root
    # conversion would refuse (transition seam rule 5).
    knowledge_path = store.directory()
    tainted = classify_inference_taint(text, erasure_class_slugs=erasure_class_slugs)
    if tainted:
        basis_slugs = sorted({basis for block in tainted for basis in block.basis})
        storage.route_erasure_class_write(
            config,
            knowledge_path,
            entry.filename,
            text.encode("utf-8"),
            subject=f"compiled page {entry.filename} (erasure-class basis {basis_slugs})",
        )
        # Propagate within this same run: a later entry's basis may cite
        # THIS entry, and it must see it as erasure-class too.
        erasure_class_slugs.add(entry.topic_slug)
        log.info(
            "merge: routed %s off-corpus (athenaeum#1116 AC1 - %d inference "
            "block(s) derived from erasure-class basis %s)",
            entry.filename,
            len(tainted),
            basis_slugs,
        )
        return None

    page_path = wiki_view.root / entry.filename
    # Issue athenaeum#2621: a compiled entry never lands on a read-only surface.
    require_writable_paths([page_path], knowledge_path, config, op="merge")
    wiki_view.pages.put(entry.filename, text.encode("utf-8"))
    return page_path


def merge_clusters_to_wiki(
    store: storage.StorageFacade,
    *,
    auto_memory_files: Iterable[AutoMemoryFile] | None = None,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
    as_of: date | None = None,
    out_wiki_root: Path | None = None,
    only_cluster_ids: set[str] | None = None,
    deadline: float | None = None,
    out_stats: dict | None = None,
    projects_root: Path | None = None,
) -> list[MergedWikiEntry]:
    """Read the canonical cluster JSONL and emit one wiki entry per cluster.

    Args:
        store: The knowledge store (where ``wiki/``, ``raw/``, and
            ``athenaeum.yaml`` live).
        auto_memory_files: Optional pre-discovered list of
            :class:`AutoMemoryFile` records (pass the exact list C1's
            discovery returned in the same run to avoid double-scanning).
            When ``None``, this function lazily imports and calls
            :func:`athenaeum.librarian.discover_auto_memory_files`.
        config: Optional resolved config dict.
        dry_run: If True, build the entries in memory but do NOT write
            to ``wiki/``. Returns the entries for caller inspection.
        as_of: Issue athenaeum#359 (compile-as-of). Rewinds the per-member active
            predicate (``is_inactive(as_of)``) so the deterministic C3 blend
            re-derives each entry from only the members valid on ``as_of`` —
            a member expired now but valid then is RE-INCLUDED. ``None`` (the
            default) keys on today, matching the live compile. Distinct from
            slice 3's read-time ``--as-of`` filter, which only hides
            already-compiled pages and cannot resurrect a dropped member's
            content. See :func:`compile_as_of`.
        out_wiki_root: Issue athenaeum#359. Redirect the wiki write target (and the
            ``_pending_*`` sidecars) to this directory instead of
            ``knowledge_root / "wiki"``. Used by compile-as-of to write a
            recompiled snapshot into a scratch dir WITHOUT mutating the live
            wiki. ``None`` (the default) writes to the live wiki.
        only_cluster_ids: Issue athenaeum#370 PR2 (delta compile). When set, ONLY the
            cluster rows whose ``cluster_id`` is in this set are merged and
            written — every unaffected ``wiki/auto-*.md`` is left untouched. The
            caller (:func:`athenaeum.librarian.run`) guarantees these ids do
            not slug-collide with any unaffected entry before scoping the
            merge. ``None`` (the default) merges every cluster — today's
            whole-corpus behaviour, byte-for-byte.
        out_stats: Issue athenaeum#464 (slice E of athenaeum#460). Optional mutable out-param
            (mirrors :func:`athenaeum.memory_passes.compile_auto_memory`'s
            ``out_delta_taken`` convention). When given, populated immediately
            before return with ``entries_merged`` (the entries written under the wiki
            root; every entry on a dry run) so the
            run-level profile summary (athenaeum#464) can thread this counter up
            without recomputing it. Issue athenaeum#1256 retired the other nine
            keys this used to carry (``haiku_calls``, ``resolve_calls``,
            ``chunks_run``, ``pairs_added_via_similarity``,
            ``escalations_written``, ``c4_swept_full``, and friends) along
            with the C4 detector/resolver they described.
        projects_root: Issue athenaeum#1452. Claude Code transcript/memory home,
            forwarded to :func:`~athenaeum.intake.discover_auto_memory_files`
            so a member written by Claude Code's NATIVE memory writer — which
            emits neither ``sources[]`` nor ``originSessionId`` — can have its
            originating session recovered from the scope's own transcripts.
            Without it :func:`_am_as_implicit_source` returns ``None`` for
            every such member and the page compiles with ``sources: []``.
            Ignored when ``auto_memory_files`` is supplied (that list was
            already discovered, recovery and all). Defaults to
            ``~/.claude/projects``; inject a temp dir in tests.

    Returns:
        The list of :class:`MergedWikiEntry` records in cluster-file order. A real run
        returns only the entries written under the wiki root: one refused, or routed
        off-corpus, because it derives from erasure-class basis (athenaeum#3526) is not
        in the wiki, so the retire pass that takes this list never moves its raw into
        ``wiki/``. ``out_stats`` counts them (``erasure_refused``,
        ``erasure_routed_off_corpus``). A dry run returns every entry it would build.
    """
    knowledge_path = store.directory()
    resolved_config = config if config is not None else load_config(knowledge_path)
    # Issue athenaeum#398: resolved once and threaded into the merge-write
    # PhaseHeartbeat below so an operator can tune the tick cadence via
    # ATHENAEUM_HEARTBEAT_INTERVAL / yaml without touching call sites.
    heartbeat_interval = resolve_heartbeat_interval(resolved_config)
    cluster_path = resolve_cluster_output_path(store, config=resolved_config)
    rows = read_cluster_rows(cluster_path)
    if not rows:
        log.info("merge pass: no clusters at %s — nothing to merge", cluster_path)
        return []

    all_rows = rows  # which members another cluster has (athenaeum#4582)
    # Issue athenaeum#370 PR2: delta-scoped merge. Filter to the affected cluster rows
    # BEFORE building any entry so unaffected entries are neither rebuilt nor
    # rewritten (proving the "untouched entries stay byte + mtime identical"
    # equivalence property). Order among the surviving rows is preserved.
    if only_cluster_ids is not None:
        rows = [r for r in rows if str(r.get("cluster_id", "")) in only_cluster_ids]
        if not rows:
            log.info(
                "merge pass: delta scope matched no cluster rows — nothing to merge"
            )
            return []

    indexed_roots = resolve_extra_intake_roots(knowledge_path, config=resolved_config)
    reader = content_reader_for(knowledge_path, resolved_config)

    if auto_memory_files is not None and projects_root is not None:
        # Issue athenaeum#1452: the caller supplied BOTH a pre-discovered member
        # list and a transcript root. The list was already discovered — with
        # whatever recovery its own discovery call did or did not do — so this
        # ``projects_root`` reaches nothing. Say so: a silent no-op here is
        # indistinguishable from "recovery ran and resolved nothing", which is
        # exactly the confusion that would hide a mis-wired caller.
        log.debug(
            "merge pass: projects_root ignored — auto_memory_files was supplied, "
            "so origin-session recovery belongs to that discovery call"
        )

    if auto_memory_files is None:
        auto_memory_files = discover_auto_memory_files(
            store,
            reader=reader,
            config=resolved_config,
            # Issue athenaeum#1452: this is the discovery whose records feed
            # ``_am_as_implicit_source`` below, so the origin-session recovery
            # has to reach THIS call — a memory whose session is recovered only
            # in C1's discovery would still compile with ``sources: []`` here.
            projects_root=projects_root,
        )

    am_by_path = _collect_am_by_path(auto_memory_files)

    # Issue athenaeum#278: resolve the secondary ephemeral guard inputs once.
    ephemeral_scopes = resolve_ephemeral_scopes(resolved_config)
    operational_markers = resolve_operational_markers(resolved_config)

    entries: list[MergedWikiEntry] = []
    members_of: dict[str, set[str]] = {}
    for row in rows:
        # Issue athenaeum#396: wall-clock deadline check at the C3 cluster-merge
        # boundary. Cheap (a monotonic read) and only active when the run
        # armed a deadline; keeps a stalled/slow merge pass from running past
        # the run-level cap. Raised so run() commits partial + exits
        # EXIT_GRACEFUL_PARTIAL (75, issue athenaeum#897).
        if deadline is not None and time.monotonic() >= deadline:
            raise RunDeadlineExceeded("C3 cluster merge")
        entry = merge_cluster_row(
            row,
            indexed_roots=indexed_roots,
            am_by_path=am_by_path,
            ephemeral_scopes=ephemeral_scopes,
            operational_markers=operational_markers,
            as_of=as_of,
            config=resolved_config,
            reader=reader,
        )
        if entry is None:
            continue
        members_of[entry.cluster_id] = _row_refs(row)
        entries.append(entry)

    # Issue athenaeum#278: cluster-cohesion floor. Refuse to materialize a low-cohesion
    # cross-scope OVER-CLUSTER -- a single-linkage chain that blends a coherent
    # source doc with vaguely-similar operational notes from many scopes -- into
    # a durable wiki page. Suppressed entries are dropped from ``entries`` here,
    # BEFORE the write loop, and so never reach the returned list the retire
    # pass walks: their raw members are left in place (NOT retired, NOT lost)
    # for a coherent cluster to absorb on a later run. They remain in
    # ``auto_memory_files``. (Issue athenaeum#1256 retired the C4 detector and
    # its cross-scope similarity sweep, so the old note here about which
    # cross-scope mode would re-examine a suppressed member no longer applies;
    # contradiction detection over these members is the comparator lane's
    # concern now.) The gate is default-off (floor 0.0) -- when off this loop
    # is a no-op pass-through.
    cohesion_floor = resolve_min_cluster_cohesion(resolved_config)
    cohesion_min_scopes = resolve_min_cluster_cohesion_scopes(resolved_config)
    if cohesion_floor > 0.0:
        kept: list[MergedWikiEntry] = []
        for entry in entries:
            if _is_low_cohesion_cross_scope(
                entry, floor=cohesion_floor, min_scopes=cohesion_min_scopes
            ):
                log.info(
                    "merge: SUPPRESSED low-cohesion cross-scope cluster %s "
                    "(centroid=%.4f < floor=%.4f, scopes=%d >= %d); leaving raw "
                    "members in place (not materialized, not retired)",
                    entry.cluster_id,
                    entry.cluster_centroid_score,
                    cohesion_floor,
                    len(entry.origin_scopes),
                    cohesion_min_scopes,
                )
                continue
            kept.append(entry)
        entries = kept

    wiki_root = out_wiki_root if out_wiki_root is not None else knowledge_path / "wiki"
    existing_pages = dir_view(wiki_root)
    pages = _Pages(existing_pages, all_rows, indexed_roots)
    for entry in entries:
        mine = members_of[entry.cluster_id]
        # athenaeum#4582: a cluster that has a page keeps its name, and links to it hold.
        entry.topic_slug = pages.own_page(entry, mine) or entry.topic_slug
        # A page that exists keeps its name, a new one gets one without a flagged value.
        try:
            _make_names_public(
                entry,
                store,
                resolved_config,
                named=existing_pages.files.meta(entry.filename) is not None
                and pages.may_write(entry, mine),
            )
        except UndecidedText:
            entry.names_unread = True
        # athenaeum#4582: a page that records other members only is not written over.
        if not pages.may_write(entry, mine):
            shown = entry.shown_id or entry.cluster_id
            entry.topic_slug = f"{entry.topic_slug}-{slugify(shown)}"

    # Topic-slug collisions: if two clusters derive the same slug, suffix
    # each after the first with a short cluster_id tail so filenames stay
    # distinct. Rare but possible when two clusters share dominant tokens.
    slug_counts: dict[str, int] = {}
    for entry in entries:
        base = entry.topic_slug
        if base in slug_counts:
            slug_counts[base] += 1
            shown = entry.shown_id or entry.cluster_id
            suffix = re.sub(r"[^a-z0-9]+", "-", shown.lower()).strip("-")
            entry.topic_slug = (
                f"{base}-{suffix}" if suffix else f"{base}-{slug_counts[base]}"
            )
        else:
            slug_counts[base] = 1

    # athenaeum#4582: what the page being replaced holds and no memory says.
    compiled = _compiled_digests(store) if out_wiki_root is None else {}
    for entry in entries:
        page = pages.read(entry.filename)
        if page is None:
            continue
        meta, body = page
        said: set[str] | None = None
        if meta.get("cluster_id") not in (entry.cluster_id, entry.shown_id):
            mine = members_of[entry.cluster_id]
            found, other = pages.recorded(_page_sections(body), mine)
            # A page nobody edited holds only what memories said, and one that was changed
            # since may say less now on purpose.
            if compiled.get(entry.filename) != _text_digest(body):
                said = set().union(*map(pages.said, mine | found | (other & pages.refs)))
        if carried := _kept_text(entry, meta, body, said, pages.refs):
            entry.body = f"{_KEPT_HEADING}\n\n{carried}\n\n{entry.body}"

    # Issue athenaeum#462 / athenaeum#1256: write the deterministic C3 merge
    # output to disk. This used to be the FIRST of two writes -- the page was
    # written unflagged here, then possibly re-written once the (now-retired)
    # C4 contradiction detector decided whether to flag it. Issue athenaeum#1256
    # retired that write-before-detect / re-write pairing along with the
    # detector itself, so this is now simply THE write.
    #
    # C3 stays ATOMIC: the build loop + cohesion floor + run-global slug
    # resolution all complete before this pass, so no page is written
    # mid-build with a not-yet-final slug.
    if not dry_run:
        write_heartbeat = PhaseHeartbeat(
            "merge-write", total=len(entries), interval_s=heartbeat_interval
        )
        write_heartbeat.start()
        wiki_view = dir_view(wiki_root)
        wiki_view.ensure_dir()
        # Issue athenaeum#1116 AC1: the set of slugs a tainted ``## Inference``
        # basis is checked against, seeded from current off-corpus store
        # membership and grown in-run as entries get routed off-corpus below.
        erasure_class_slugs = _off_corpus_erasure_class_slugs(resolved_config, store)
        refused = 0
        # Only the entries now under ``wiki_root``: a refused or off-corpus-routed entry is
        # not in the wiki, and the retire pass moves a cluster's raw into the entry it is
        # handed, so handing it one that was not written would put that page into ``wiki/``.
        written: list[MergedWikiEntry] = []
        texts_written: dict[str, str] = {}
        held = 0
        kept_raw = 0
        held_members: list[Path] = []

        @functools.cache
        def attribution() -> AttributionContext:
            return build_attribution_context(store, resolved_config)

        held_before = held_memory(store, resolved_config) if out_wiki_root is None else None
        for entry in entries:
            starting()
            if wiki_view.files.meta(entry.filename) is None:
                try:
                    storage.place_of_new_page(
                        store,
                        resolved_config,
                        parse_frontmatter(render_merged_entry(entry))[0] or {},
                    )
                except storage.ReadOnlySurfaceError as exc:
                    # Its type goes to a private location, which cannot take it. The notes
                    # stay in raw/ and no public page is started.
                    kept_raw += 1
                    held_members += [am.path for am in entry.resolved_members]
                    log.error(
                        "merge: a page of %d note(s) is not written: %s", len(entry.sources), exc
                    )
                    write_heartbeat.tick(entry.cluster_id or entry.topic_slug, error=1)
                    continue
            given = _settled_from(entry)
            digest = hashlib.sha256(given).hexdigest()
            known = held_before.held(entry.filename, lambda: given) if held_before else None
            if known is not None:
                # athenaeum#4002: nothing that decides about it has changed, so nobody is
                # asked again.
                held += 1
                held_members += [am.path for am in entry.resolved_members]
                for page, on_it in known:
                    storage.record_hold(page, on_it, writer="librarian", cache_dir=None)
                write_heartbeat.tick(entry.cluster_id or "held", error=1)
                continue
            existing = wiki_view.root / entry.filename
            if refuses_rewrite(existing, label_rule(resolved_config)):
                # athenaeum#4490: a rewrite would give the page text its label does not
                # take, and drop the label. Left as it is.
                held += 1
                held_members += [am.path for am in entry.resolved_members]
                log.warning(
                    "merge: %s has a label a compiled page cannot keep (privacy.labels); "
                    "not rewritten",
                    entry.filename,
                )
                write_heartbeat.tick(entry.cluster_id or entry.topic_slug, error=1)
                continue
            try:
                if out_wiki_root is None:
                    settle_entry(entry, store, attribution)
                if entry.names_unread:
                    raise undecided("a privacy detector failed on a name, so it was not written")
                if as_of is None:  # a rewound compile derives its own dates
                    _settle_expiry(entry, existing_pages, resolved_config)
                # athenaeum#4490: a rewrite keeps the page's label and its pointers.
                text = keep_label_and_pointers(
                    existing, render_merged_entry(entry), label_rule(resolved_config)
                )
                page_path = _route_merged_entry_write(
                    entry,
                    text,
                    store=store,
                    wiki_view=wiki_view,
                    config=resolved_config,
                    erasure_class_slugs=erasure_class_slugs,
                )
            except storage.ErasureRouteRefused as exc:
                # Refused per page (athenaeum#3526): nothing was written for it, the rest
                # of the run goes on, and the refusal is counted and logged.
                refused += 1
                # A later entry that cites this one is derived from it too.
                erasure_class_slugs.add(entry.topic_slug)
                log.error("merge: %s: %s", entry.filename, exc)
                write_heartbeat.tick(entry.cluster_id or entry.topic_slug, error=1)
                continue
            except (storage.HeldPublicWrite, UndecidedText) as exc:
                # athenaeum#4002: not written, so its raw is kept and tried again.
                held += 1
                held_members += [am.path for am in entry.resolved_members]
                if held_before is not None:
                    remember_held(held_before, subject=entry.filename, digest=digest)
                log.warning("merge: cluster %s is held: %s", entry.cluster_id, exc)
                write_heartbeat.tick(entry.cluster_id or "held", error=1)
                continue
            if page_path is not None:
                written.append(entry)
                texts_written[entry.filename] = text
            log.info(
                "merge: wrote %s (cluster %s, %d source(s)) "
                "[write-before-detect retired, athenaeum#1256]",
                page_path if page_path is not None else f"{entry.filename} (off-corpus)",
                entry.cluster_id,
                len(entry.sources),
            )
            write_heartbeat.tick(entry.cluster_id or entry.topic_slug, compiled=1)
        write_heartbeat.done()
        if out_wiki_root is None:
            note_compiled(store, texts_written)
        if out_stats is not None:
            out_stats["erasure_refused"] = refused
            out_stats["erasure_routed_off_corpus"] = (
                len(entries) - len(written) - refused - held - kept_raw
            )
            out_stats["held_for_privacy"] = held
            # A caller that remembers which files it compiled must leave these out.
            out_stats["held_members"] = held_members

    if dry_run:
        for entry in entries:
            if as_of is None:
                _settle_expiry(entry, existing_pages, resolved_config)
            log.info(
                "  [DRY RUN] merge %s → wiki/%s (%d source(s))",
                entry.cluster_id,
                entry.filename,
                len(entry.sources),
            )
        if out_stats is not None:
            out_stats.update({"entries_merged": len(entries)})
        return entries

    if out_stats is not None:
        # Pages written under the wiki root: a refused or off-corpus-routed page is not one.
        out_stats.update({"entries_merged": len(written)})

    return written


def compile_as_of(
    store: storage.StorageFacade,
    as_of: date,
    out_view: storage.DirView,
    *,
    config: dict[str, Any] | None = None,
) -> list[MergedWikiEntry]:
    """Recompile a historical wiki snapshot as it would have stood on ``as_of``.

    Issue athenaeum#359 (§8.7). This is the COMPILE-as-of capability, distinct from
    slice 3's read-time ``--as-of`` filter:

    - **Slice 3** (``recall --as-of`` / ``reindex --as-of``) filters the
      ALREADY-compiled live wiki at read/index time. It can only HIDE
      compiled pages whose frontmatter falls outside the as-of window; it
      cannot resurrect a member's content that the live compile already
      dropped (an expired member is not in any compiled page for a read
      filter to reveal).
    - **compile-as-of** RE-RUNS the deterministic C3 blend
      (:func:`merge_clusters_to_wiki`) with ``as_of`` threaded into the
      per-member ``is_inactive`` predicate, so a member expired now but
      valid on ``as_of`` is RE-INCLUDED and the merged prose / fields /
      sources are re-derived as they would have compiled on that date. The
      result is written to ``out_dir`` — the live wiki and raw tree are
      never touched.

    Safety and scope:

    - No LLM calls: issue athenaeum#1256 retired :func:`merge_clusters_to_wiki`'s
      contradiction detector/resolver entirely, so there is no API spend and
      no escalation is written on ANY call, this one included. The blend is
      fully deterministic over the current cluster assignments.
    - Raw members are never retired or mutated (retire is a separate
      librarian pass, not part of the merge).
    - It reuses the CURRENT cluster JSONL (C1 output); clusters are not
      re-derived as-of ``as_of``. The rewind is over which members within
      each cluster contribute.
    - The rewind is **valid-time**, not transaction-time. Raw members carry
      no reliable ingestion timestamp (only ``valid_from`` / ``valid_until``
      real-world validity + dated ``valid_until`` supersession closes), so
      compile-as-of cannot exclude a claim merely because it was *ingested*
      after ``as_of``, nor un-apply an undated ``superseded_by`` tombstone.
      A temporally-superseded loser (slice-2 dated ``valid_until`` close)
      DOES correctly reappear when ``as_of`` precedes the close.

    Args:
        knowledge_root: Root of the knowledge directory.
        as_of: The historical date to recompile as of (inclusive upper bound).
        out_view: View over the scratch directory to write the recompiled wiki into
            (``storage.dir_view(path)``). The directory MUST NOT
            be the live ``wiki/`` directory — a :class:`ValueError` is raised
            if it is.
        config: Optional resolved config dict.

    Returns:
        The list of :class:`MergedWikiEntry` records written to ``out_dir``.
    """
    knowledge_root = store.directory()
    resolved_config = config if config is not None else load_config(knowledge_root)
    out_dir = local.probe(out_view.root.expanduser()).resolved
    live_wiki = local.probe((knowledge_root / "wiki").expanduser()).resolved
    if out_dir == live_wiki:
        raise ValueError(
            "compile_as_of: out_dir must not be the live wiki directory "
            f"({live_wiki}); point --out at a scratch path"
        )
    from athenaeum.store_decisions import open_store_scope

    # The scratch directory and the recompiled pages are gated by the open store when
    # the directory lies inside its locations; one outside them is a plain export
    # (athenaeum#3861).
    with open_store_scope(knowledge_root, resolved_config):
        dir_view(out_dir).ensure_dir()
        return merge_clusters_to_wiki(
            store,
            config=resolved_config,
            as_of=as_of,
            out_wiki_root=out_dir,
        )
