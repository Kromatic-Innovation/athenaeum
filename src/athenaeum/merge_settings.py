# SPDX-License-Identifier: Apache-2.0
"""Settings for merge, dedupe, the comparator and supersession (tier 1).

The resolvers for dedupe (``dedupe.google_contact_keys``,
``dedupe.strong_identifier_keys``, ``librarian.wiki_dedupe_*``), the merge
pass (``librarian.min_cluster_cohesion``, ``librarian.min_cluster_cohesion_scopes``,
``librarian.max_merge_sources``, ``librarian.min_merge_confidence``,
``librarian.merge_body_preview_chars``, ``librarian.rejected_merge_cooldown_days``,
``librarian.name_collision_automerge``), entity resolution
(``entity_resolution.name_similarity_threshold``), the five-verdict comparator
(``librarian.reversible_verdict_auto_apply_enabled``,
``librarian.verdict_ledger_enabled``), supersession
(``librarian.auto_supersession_enabled``, ``librarian.standing_state_claim_kinds``,
``librarian.supersession_*``), the trust-graph source edges
(``librarian.source_trust_*``) and structured upsert
(``librarian.structured_upsert``), moved out of :mod:`athenaeum.config`
(athenaeum#3340). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_structured_upsert`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from typing import Any

from athenaeum.config_core import (
    _env_number,
    _resolve_positive_int_knob,
    _structured_upsert_str_list,
    logger,
)
from athenaeum.env_flags import env_bool
from athenaeum.models import StructuredUpsertSpec


def resolve_google_contact_keys(config: dict[str, Any] | None) -> list[str]:
    """Resolve extra Google-contact dedup join-key field-names (issue athenaeum#269).

    ``dedupe persons`` always compares the generic ``google_contact``
    frontmatter field, and the merge keeps it. Some operators carry the same Google contact id
    under additional namespace-specific field names (e.g. a separate field per
    Google Workspace account). Those EXTRA field names are operator-specific
    and must never be hardcoded in shipped source -- they come entirely from
    ``athenaeum.yaml``::

        dedupe:
          google_contact_keys:
            - google_contact_<namespace>

    ``dedupe persons --find`` compares each listed field with the same field on
    other pages, never one account's field with another's or with the generic
    one, and names the ``google_contact_*`` fields it saw that are not listed.
    ``--apply`` keeps the listed fields on the merged page.

    Returns the configured list of extra field names (the base
    ``google_contact`` key is implicit and not included here). Returns an
    empty list when unset -- a fresh install dedups on the generic
    ``google_contact`` key only, with no personal namespace literal in source.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return []
    section = config.get("dedupe")
    if not isinstance(section, dict):
        return []
    raw = section.get("google_contact_keys")
    if not isinstance(raw, list):
        return []
    return [k.strip() for k in raw if isinstance(k, str) and k.strip()]


def resolve_min_cluster_cohesion(config: dict[str, Any] | None) -> float:
    """Resolve the cluster-cohesion floor from ``librarian.min_cluster_cohesion`` (athenaeum#278).

    The cross-scope ``similarity`` clustering path over-clusters: single-linkage
    chains a coherent source doc together with vaguely-similar operational
    session-notes from many OTHER scopes into one LOW-COHESION blend page. The
    floor lets the merge pass refuse to materialize such a cluster into a
    durable ``wiki/auto-*.md`` page: a cluster whose ``cluster_centroid_score``
    (mean intra-cluster cosine) is strictly BELOW this floor AND which spans at
    least :func:`resolve_min_cluster_cohesion_scopes` distinct origin scopes is
    suppressed. Its raw members stay in place (not retired) for a coherent
    cluster to pick up later.

    DEFAULT 0.0 (OFF): athenaeum ships to PyPI, and the clean ~0.47 cohesion gap
    is specific to one corpus -- a baked-in non-zero floor could suppress
    legitimate clusters in a corpus with a different cohesion distribution.
    Operators opt in via ``athenaeum.yaml``. No seed in ``_DEFAULTS`` (athenaeum#231) so
    the code default stays reachable. ``bool`` (an ``int`` subclass) and
    non-numeric / negative yaml values fall through to 0.0 (off).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_cluster_cohesion")
            if raw is None or isinstance(raw, bool):
                return 0.0
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return 0.0
            if value > 0.0:
                return value
    return 0.0


def resolve_min_cluster_cohesion_scopes(config: dict[str, Any] | None) -> int:
    """Resolve the distinct-origin-scope floor for the cohesion gate (athenaeum#278).

    The cohesion floor (:func:`resolve_min_cluster_cohesion`) only suppresses a
    cluster that ALSO spans at least this many distinct ``origin_scopes`` -- the
    cross-scope over-cluster signature. Gating on scope count too prevents
    false-suppression of a low-cohesion SINGLE-scope cluster (legitimately
    diverse intake from one project) or a small 2-3 scope coherent cluster.

    DEFAULT 4: observed over-clusters span 8-17 origin scopes while legitimate
    auto-memory pages span 1-3, so a floor of 4 sits in the clean margin. No
    seed in ``_DEFAULTS`` (athenaeum#231). ``bool`` and non-int / ``< 2`` yaml values
    fall through to the default.
    """
    default = 4
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_cluster_cohesion_scopes")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 2:
                return raw
    return default


def resolve_wiki_dedupe_min_body_chars(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-dedupe eligibility body-length floor from
    ``librarian.wiki_dedupe_min_body_chars`` (issue athenaeum#1252).

    ``athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`` excludes a
    candidate page whose body (post-frontmatter, stripped) is shorter than
    this many characters. Rationale, from athenaeum#1252's corpus-level
    characterization (counts only, see the issue and the module docstring
    of ``wiki_dedupe.py`` for the full measurement): issue athenaeum#1140's
    chunk-and-mean-pool fix only DILUTES a structurally uniform lede's
    contribution to a page's pooled vector when there is a SECOND chunk to
    average it against. A page short enough to fit in one
    :data:`athenaeum.wiki_dedupe._CHUNK_CHARS`-sized chunk gets a mean-pool
    of exactly one vector -- a mathematical no-op, byte-identical to the
    pre-athenaeum#1140 whole-page embedding -- so athenaeum#1140 provides it
    ZERO protection against boilerplate-lede dominance. A two-chunk page
    (one lede chunk + one body chunk, the modal shape in the operator's
    live corpus) gets only 50% dilution, the weakest non-zero case. This
    floor lets an operator exclude that short end of the eligible
    population from vector-similarity candidacy entirely -- a
    deterministic, LLM-free gate -- rather than trust a similarity score
    computed over one or two chunks where the boilerplate signal
    dominates.

    DEFAULT 0 (OFF): whether a given corpus's short pages are actually
    driving over-clustering is corpus-specific and was NOT re-measured
    against the live embedder (blocked in the environment that produced
    this fix -- see the issue). Shipping a non-zero default would silently
    change which pages are eligible for merge/dedup comparison across the
    operator's whole corpus without a live re-measurement to justify a
    specific cutoff. Operators opt in via ``athenaeum.yaml`` once they can
    re-measure cluster composition at a chosen floor. No seed in
    ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable.
    ``bool`` (an ``int`` subclass) and non-int / ``<= 0`` yaml values fall
    through to 0 (off) -- mirrors :func:`resolve_min_cluster_cohesion`'s
    coercion contract.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("wiki_dedupe_min_body_chars")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    return 0
                if value > 0:
                    return value
    return 0


def resolve_max_merge_sources(config: dict[str, Any] | None) -> int:
    """Resolve the resolver merge-proposal source-count cap (athenaeum#400).

    The resolver's merge-proposal path (``propose_merge`` → ``_pending_merges.md``)
    had no size cap, so a degenerate over-cluster — 1,600+ source memories folded
    into one proposed page at ~0.33 confidence — was emitted (and re-emitted every
    run) to the human queue. A merge above this many sources is by definition not
    the pairwise / small-group refinement a merge proposal is for, so it is
    suppressed before it reaches ``_pending_merges.md`` (neither proposed nor
    escalated as a pending question).

    DEFAULT 5 (active) — tightened from 25 (athenaeum#421, settled design). A merge
    PROPOSAL is a pairwise / small-group refinement; a fold of more than ~5
    sources is not that shape, and complete-linkage (athenaeum#421) means the members of
    a genuine small merge are mutually similar, so 5 sits well inside the
    legitimate-merge margin while excluding the observed 1,600-1,700-source
    degenerates decisively. (The pooled contradiction-cluster path that the
    wider size-25 cap used to govern was retired along with the C4 detector;
    this cap is specifically the merge-PROPOSAL fan-in.)
    Env ``ATHENAEUM_MAX_MERGE_SOURCES`` > yaml ``librarian.max_merge_sources`` >
    this default; ``0`` (or negative) disables the cap. No seed in ``_DEFAULTS``
    (athenaeum#231) so the code default stays reachable. ``bool`` and non-numeric yaml
    values fall through to the default.
    """
    default = 5
    # Issue athenaeum#524 (M2): a parsed env value is authoritative (0/negative disables
    # the cap); a malformed value now logs a WARNING instead of silently
    # falling back to the default.
    value = _env_number("ATHENAEUM_MAX_MERGE_SOURCES", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("max_merge_sources")
            if isinstance(raw, int) and not isinstance(raw, bool):
                return raw
    return default


def resolve_min_merge_confidence(config: dict[str, Any] | None) -> float:
    """Resolve the resolver merge-proposal confidence floor (athenaeum#400).

    A second, opt-in gate on the merge-proposal path: a proposal whose resolver
    confidence is strictly below this floor is suppressed before it reaches
    ``_pending_merges.md``. Complements :func:`resolve_max_merge_sources` — the
    size cap catches the degenerate over-clusters by shape, this lets an operator
    additionally keep low-confidence small merges out of the human queue.

    DEFAULT 0.0 (OFF): a baked-in confidence floor is a corpus-specific product
    call (what confidence a human wants to review is deployment-dependent), so it
    ships disabled and is opt-in via ``athenaeum.yaml`` — mirroring
    :func:`resolve_min_cluster_cohesion`. Env ``ATHENAEUM_MIN_MERGE_CONFIDENCE`` >
    yaml ``librarian.min_merge_confidence`` > this default. No seed in
    ``_DEFAULTS`` (athenaeum#231). Issue athenaeum#524 (M1): a parsed env value is authoritative
    over yaml — ``ATHENAEUM_MIN_MERGE_CONFIDENCE=0`` (or negative) disables the
    floor even when yaml sets one, instead of silently falling through. A
    malformed env value logs a WARNING (M2, via :func:`_env_number`) and falls
    back to yaml. A ``bool`` / non-numeric / ``<= 0`` yaml value falls through
    to 0.0 (off).
    """
    value = _env_number("ATHENAEUM_MIN_MERGE_CONFIDENCE", float)
    if value is not None:
        # Issue athenaeum#524 (M1): the parsed env value is authoritative over yaml.
        # ATHENAEUM_MIN_MERGE_CONFIDENCE=0 disables the floor even when yaml
        # sets one — an emergency override that previously failed the `> 0.0`
        # guard and silently fell through to the yaml value. A negative value
        # clamps to 0.0 (off). This reconciles the knob with its neighbour
        # resolve_max_merge_sources, where 0 already disables authoritatively.
        return max(0.0, value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_merge_confidence")
            if raw is None or isinstance(raw, bool):
                return 0.0
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return 0.0
            if value > 0.0:
                return value
    return 0.0


#: Default for :func:`resolve_wiki_dedupe_min_confidence` -- the pair-cosine
#: floor below which the wiki-dedupe pass archives a ``duplicate`` proposal
#: instead of queueing it. Set from the operator-labeled 60-item eval in
#: athenaeum#2080: 0 of 35 proposals below 0.70 and 1 of 40 below 0.75 were
#: real duplicates, while 11 of 20 at 0.75+ were.
DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE = 0.75


def resolve_wiki_dedupe_min_confidence(config: dict[str, Any] | None) -> float:
    """Resolve the wiki-dedupe proposal cosine-confidence floor (athenaeum#2080).

    The wiki-dedupe pass records each candidate pair's embedding cosine as its
    ``confidence``. A pair the comparator rules ``duplicate`` whose confidence
    is strictly below this floor is NOT queued for a human: it is archived with
    a ``below_confidence_floor`` outcome in the dedupe attribution snapshot
    (the verdict itself is still ledgered). The floor is a queue-side filter,
    never a verdict input -- the comparator never sees it. It is only applied
    to cosines from the real embedder; the hashing-trick fallback embedder's
    scores are on a different scale and are recorded but never gated on.

    DEFAULT 0.75. Env ``ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE`` > yaml
    ``librarian.wiki_dedupe_min_confidence`` > this default. A parsed env value
    is authoritative over yaml (``0`` or negative disables the floor); a
    malformed env value logs a WARNING and falls back to yaml. A ``bool`` or
    non-numeric yaml value falls back to the default; ``0`` or negative yaml
    disables the floor.
    """
    value = _env_number("ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE", float)
    if value is not None:
        return max(0.0, value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("wiki_dedupe_min_confidence")
            if raw is not None and not isinstance(raw, bool):
                try:
                    return max(0.0, float(raw))
                except (TypeError, ValueError):
                    pass
    return DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE


def resolve_reversible_verdict_auto_apply_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the five-verdict comparator's reversible-operation auto-apply
    opt-in (issue athenaeum#716). DEFAULT OFF.

    Gates whether :func:`athenaeum.verdict_effects.apply_verdict_effect` may
    ENACT a reversible operation automatically — today that means: the
    ``duplicate`` branch folding a pair into an existing canonical page
    (tombstoning the source, rewriting inbound links, recording a reversible
    merge-provenance entry) instead of only writing fold EVIDENCE and queuing
    it for a human. It does NOT gate :mod:`athenaeum.verdict_effects`'s
    pre-existing ``specialization`` -> ``refines:`` write (that write has been
    unconditional since issue athenaeum#715 shipped the comparator and is
    retained unchanged — see
    ``tests/test_verdict_effects.py::TestEF6SpecializationWritesRefines``),
    and it does not gate :mod:`athenaeum.supersession`'s own auto-apply
    decision for the ``contradiction`` branch (issue athenaeum#715's own
    conditions own that call entirely; this module only records what
    supersession decided).
    Every operation this key *can* arm is required by issue athenaeum#716 to
    be REVERSIBLE (see :mod:`athenaeum.unfold`) and to additionally require a
    FRESH verdict basis (:func:`athenaeum.verdicts.can_authorize_auto_operation`
    — a verdict marked stale by issue athenaeum#712's invalidation waves cannot
    authorize a NEW automatic fold even while this key is on; an operation
    already applied under an earlier, then-fresh verdict is unaffected either
    way). Anything irreversible (a ``contradiction`` that supersession could
    not decide, ``distinct``, ``underdetermined``) never reaches this gate at
    all — see :data:`athenaeum.verdict_effects.AUTO_APPLY_OPERATIONS` for the
    enumerated allowlist and its accompanying refusal test.

    Env ``ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.reversible_verdict_auto_apply_enabled`` > default ``False``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231). **Default OFF for the first
    release**, mirroring :func:`resolve_reasoning_tier_t2_auto_apply_enabled`'s
    own rationale: flipping this changes what reaches the live corpus with no
    human in the loop, so it stays opt-in until an operator has watched the
    evidence/queue path's proposals for a while and decides to arm it
    deliberately — production behavior is byte-identical to pre-athenaeum#716
    until then. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reversible_verdict_auto_apply_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_name_similarity_threshold(config: dict[str, Any] | None) -> float:
    """Resolve the embedding cosine-similarity threshold for entity NAME
    resolution (athenaeum#1615).

    Gates :func:`athenaeum.entity_resolution.resolve_same_subject`'s
    candidate-generation stage: a normalized-name embedding must score at or
    above this threshold to even reach the tier-2 confirmation step. Below
    it, the candidate is never surfaced and the create path proceeds as
    today (`NoMatch`).

    Deliberately its OWN key — issue athenaeum#1615 AC6 is explicit that no
    code path may reuse `athenaeum.fingerprint._DEFAULT_RESOLVED_SIMILARITY_THRESHOLD`'s
    0.83, which was tuned for claim-pair resolution
    (matching two DESCRIPTIONS of a fact), not short entity names. A wrong
    merge here welds two real people/companies/projects together and is
    hard to detect, so this ships HIGHER than the claim-pair value: 0.90.
    Two independent normalized-name variants of the same subject (e.g.
    "Bryan Went" vs. "Bryan Went \U0001f981", which normalize identically
    via :func:`athenaeum.entity_resolution.normalize_name`) score at or near
    1.0, comfortably above 0.90; two DIFFERENT people who merely share a
    surname or a common given name sit well below it. No seed in
    ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable. Env
    ``ATHENAEUM_NAME_SIMILARITY_THRESHOLD`` > yaml
    ``entity_resolution.name_similarity_threshold`` > this default. A
    malformed env value logs a WARNING (via :func:`_env_number`) and falls
    back to yaml/default; a ``bool``/non-numeric yaml value falls back to
    the default.
    """
    default = 0.90
    value = _env_number("ATHENAEUM_NAME_SIMILARITY_THRESHOLD", float)
    if value is not None:
        return value
    if isinstance(config, dict):
        cfg = config.get("entity_resolution")
        if isinstance(cfg, dict):
            raw = cfg.get("name_similarity_threshold")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default
    return default


def resolve_merge_body_preview_chars(config: dict[str, Any] | None) -> int:
    """Resolve the ``list_pending_merges`` draft-body preview cap (issue athenaeum#431).

    Complements the write-path suppression in :func:`resolve_max_merge_sources`
    (athenaeum#400): that gate keeps a degenerate over-cluster from ever reaching
    ``_pending_merges.md``, but a single legitimate-looking proposal can still
    carry an oversized ``draft_merged_body`` (the withdrawn runaway that
    prompted this issue had a ~878 KB draft). The raw MCP tool returned that
    body in full, unbounded, on every ``list_pending_merges`` call — this caps
    it to a bounded preview by default. The full body stays retrievable via
    ``list_pending_merges(full_body=True)`` for a caller that actually needs it
    (e.g. immediately before ``resolve_merge`` writes it to disk).

    Precedence: ``ATHENAEUM_MERGE_BODY_PREVIEW_CHARS`` env > yaml
    ``librarian.merge_body_preview_chars`` > ``2000``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "merge_body_preview_chars",
        "ATHENAEUM_MERGE_BODY_PREVIEW_CHARS",
        2000,
    )


def resolve_verdict_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the verdict-ledger opt-in (issue athenaeum#712). DEFAULT OFF.

    Gates the ENTIRE verdict-ledger subsystem (:mod:`athenaeum.verdicts`):
    with this off, ``athenaeum run`` never touches ``wiki/_verdicts/`` (no
    new file, no new run-summary phase, no exit-code change — byte-identical
    to before athenaeum#712), and a merge approve/reject via ``athenaeum
    ingest-answers`` never writes a verdict entry. Mirrors
    :func:`resolve_reasoning_tier_auditing_enabled`'s shape exactly: env
    ``ATHENAEUM_VERDICT_LEDGER_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.verdict_ledger_enabled`` > default
    ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231). Default OFF is
    deliberate — the comparator that would populate the ledger with real
    verdicts does not exist yet (a separate, future child of athenaeum#709);
    turning this on before then only exercises the store/schema/epoch
    machinery via the merge approve/reject decisions the pipeline already
    makes. Non-bool yaml values and unrecognized env strings log a warning and fall through to the
    next source.
    """
    env_value = env_bool("ATHENAEUM_VERDICT_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("verdict_ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_rejected_merge_cooldown_days(config: dict[str, Any] | None) -> int:
    """Resolve how long a HUMAN merge rejection suppresses re-proposal (issue athenaeum#2077).

    The merge proposers (:func:`athenaeum.name_structure.propose_qualified_name_merges`
    and :func:`athenaeum.wiki_dedupe.propose_wiki_page_merges`) skip any
    source set a human rejected in ``_pending_merges.md`` /
    ``_pending_merges_archive.md``.
    ``librarian.rejected_merge_cooldown_days`` is the decay: after this many
    days since the rejection the pair may be proposed again (the new
    proposal's rationale names the earlier rejection). ``0`` (the default)
    means a rejection never expires. An approved-then-folded source set is
    never re-proposed regardless of this value.

    Precedence: yaml ``librarian.rejected_merge_cooldown_days`` (a
    non-negative ``int``) > default ``0``. Negative, non-integer and
    boolean values fall through to the default. No seed in ``_DEFAULTS``
    (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("rejected_merge_cooldown_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return 0


def resolve_name_collision_automerge_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the name-collision auto-merge opt-in (issue athenaeum#1170). DEFAULT OFF.

    Gates only the UNAMBIGUOUS-collision auto-merge branch of
    :func:`athenaeum.name_collisions.resolve_name_collisions` — with this
    off (the default), every collision the nightly scan finds still writes
    a proposal block to ``_pending_merges.md``, it just never self-approves.

    This default is a deliberate, reasoned choice, not an oversight: issue
    athenaeum#1170 was split on 2026-08-31 from the one-time destructive
    repair sweep over collisions ALREADY PRESENT in the operator's live
    corpus, which is issue athenaeum#1246 — ``~operator``-gated and blocked
    by this issue. Shipping auto-merge ON by default here would make the
    very next nightly run perform exactly that unattended sweep, defeating
    the split athenaeum#1170 -> athenaeum#1246 was meant to create. So the
    auto-merge path is fully built and fully tested (see
    :mod:`athenaeum.name_collisions` and its test suite) and ships OFF: an
    operator who explicitly sets ``librarian.name_collision_automerge:
    true`` gets auto-merge of the unambiguous subset only (an ambiguous
    collision always queues for human review regardless of this flag), and
    every auto-merge is reversible via ``git revert``/``git show`` by
    construction (the same ``fold-into-existing`` write path issue athenaeum#947
    already made recoverable).

    Precedence: yaml ``librarian.name_collision_automerge`` (a plain
    ``bool``) overrides the ``False`` default; anything else (missing,
    non-bool) falls through to ``False``.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("name_collision_automerge")
            if isinstance(raw, bool):
                return raw
    return False


# ---------------------------------------------------------------------------
# Five-verdict comparator, phase 2 (issue athenaeum#715) -- auto-supersession,
# its rate limits, and the two instruments. Every knob here is inert unless
# the comparator subsystem is the only caller. See ``docs/reference/configuration.md``.
# ---------------------------------------------------------------------------


def resolve_auto_supersession_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the auto-supersession opt-in (issue athenaeum#715). DEFAULT OFF.

    Auto-supersession RETIRES a claim -- the one genuinely destructive effect
    in the comparator's verdict set -- so it ships behind its own switch
    *inside* the always-on comparator rather than riding on it. An operator who wants the
    comparator's verdicts without any automatic retirement turns this off and every contradiction
    routes to the decision queue instead.

    Env ``ATHENAEUM_AUTO_SUPERSESSION_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.auto_supersession_enabled`` > default ``False``. No seed in
    ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_AUTO_SUPERSESSION_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("auto_supersession_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_standing_state_claim_kinds(config: dict[str, Any] | None) -> frozenset[str]:
    """Resolve which :data:`athenaeum.models.CLAIM_KINDS` count as STANDING STATE.

    Issue athenaeum#715's first auto-supersession precondition is "it is a
    standing-state fact" -- a claim about a state that holds until something
    changes it, so that a later claim about the same coordinates genuinely
    REPLACES it. The default set is ``fact``, ``decision``, ``policy``.

    The three excluded kinds are excluded on purpose, and an operator
    widening this set should know why:

    - ``observation`` is a point-in-time event. A later observation does not
      retire an earlier one; both happened.
    - ``opinion`` is evaluative -- two asserters may hold different, both-valid
      opinions. athenaeum#327 already routes an opinion pair to ``attribute_both``
      rather than a precedence winner; auto-retiring one would contradict that.
    - ``definition`` is timeless.

    An UNCLASSIFIED claim (``claim_kind`` absent -- the fail-open ``""`` of
    :func:`athenaeum.models.parse_claim_kind`) is never standing-state here.
    That is deliberate fail-CLOSED behaviour for a destructive action: the
    rest of the codebase fails open on an unclassified claim because the
    consequence is only a missed optimisation, whereas here the consequence
    is retiring a claim nobody classified.

    Env ``ATHENAEUM_STANDING_STATE_CLAIM_KINDS`` (comma-separated) > yaml
    ``librarian.standing_state_claim_kinds`` (a list) > the default set.
    Values outside :data:`athenaeum.models.CLAIM_KINDS` are dropped; an empty
    result falls through to the default rather than disabling every
    precondition silently.
    """
    from athenaeum.models import CLAIM_KINDS

    default = frozenset({"fact", "decision", "policy"})
    raw_values: list[str] = []
    env = os.environ.get("ATHENAEUM_STANDING_STATE_CLAIM_KINDS")
    if env is not None:
        raw_values = [part.strip() for part in env.split(",")]
    elif isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("standing_state_claim_kinds")
            if isinstance(raw, (list, tuple)):
                raw_values = [str(part).strip() for part in raw if isinstance(part, str)]
    resolved = frozenset(value for value in raw_values if value in CLAIM_KINDS)
    return resolved or default


def resolve_supersession_self_revision_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the PER-CLAIM self-revision rate-limit window, in days (athenaeum#715).

    "The third auto-supersession of the same claim by the same asserter
    within 90 days queue-flags instead of auto-applying" -- this is the 90.
    Per-claim limits catch OSCILLATION (one asserter flip-flopping a single
    fact); the per-asserter limit
    (:func:`resolve_supersession_asserter_weekly_max`) catches diffuse drift.

    Env ``ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS`` > yaml
    ``librarian.supersession_self_revision_window_days`` > ``90``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_self_revision_window_days",
        "ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS",
        90,
    )


def resolve_supersession_claim_window_max(config: dict[str, Any] | None) -> int:
    """Resolve the PER-CLAIM self-revision cap inside the window (athenaeum#715).

    The ORDINAL of the auto-supersession that must queue-flag rather than
    auto-apply: at the default ``3``, the first two same-asserter
    self-revisions of one claim inside
    :func:`resolve_supersession_self_revision_window_days` auto-apply and the
    third does not. Counting is over the audit trail
    (:mod:`athenaeum.supersession`'s ledger), not over frontmatter.

    Env ``ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX`` > yaml
    ``librarian.supersession_claim_window_max`` > ``3``.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_claim_window_max",
        "ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX",
        3,
    )


def resolve_supersession_asserter_weekly_max(config: dict[str, Any] | None) -> int:
    """Resolve the PER-ASSERTER weekly self-revision cap (issue athenaeum#715).

    "An asserter whose same-asserter auto-supersessions of single-source
    facts exceed 10/week corpus-wide has condition (a) suspended pending
    review" -- this is the 10. Unlike the per-claim limit, exceeding this
    suspends condition (a) for that asserter ENTIRELY (every claim), because
    the failure it catches is one sloppy or compromised writer drifting the
    corpus a little in many places rather than oscillating in one.

    Env ``ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX`` > yaml
    ``librarian.supersession_asserter_weekly_max`` > ``10``.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_asserter_weekly_max",
        "ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX",
        10,
    )


# ---------------------------------------------------------------------------
# Issue athenaeum#2330 (TG2): config surface for the trust-graph pairwise
# source-override edges `athenaeum.trust_graph.compare_sources` consults.
# No caller is wired in this slice (TG3/`corrections.py`, TG4/`resolutions.py`
# are later slices, per the issue's "Out of scope") -- these two resolvers
# exist so the knobs have a documented, discoverable home ahead of that
# wiring, the same "resolver lands before its caller" shape the six
# `receipt_anchor` resolvers (now in `athenaeum.receipt_settings`) have ahead
# of athenaeum#2040. The block was first appended at the end of
# `athenaeum.config` under that file's end-of-file convention (a shared
# append point lets concurrent lanes' diffs merge without conflict;
# athenaeum#2158 made the same point for its own block), and moved here with
# the other merge settings (athenaeum#3340).
#
# `athenaeum.trust_graph` is imported lazily, inside
# `resolve_source_trust_edges` (the only one of the two that needs it),
# rather than at module scope. In `athenaeum.config` a new top-level import
# would have meant editing the shared import block at the head of that file
# instead of only appending; the move to this module kept the import lazy.
# ---------------------------------------------------------------------------


def resolve_source_trust_enabled(config: dict[str, Any] | None) -> bool:
    """Experimental: may change or be removed without a deprecation cycle; the
    trust-graph design is under reconsideration. Do not build on it.

    Resolve the trust-graph pairwise-override feature flag (issue
    athenaeum#2330). DEFAULT ``False``.

    ``librarian.source_trust_enabled``. Yaml only, no env override -- an
    operator overriding source precedence for a domain is a deliberate,
    reviewed change to evidence ranking, not an emergency knob. Non-bool
    yaml values fall back to the default, same policy as
    :func:`resolve_witness_attestation_enabled`. No seed in ``_DEFAULTS``
    (issue athenaeum#231). This is the flag the (not-yet-wired) TG3/TG4
    callers will gate on before consulting `source_trust_edges` at all --
    this slice adds no caller, so the flag currently has no effect on any
    existing behaviour.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("source_trust_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_source_trust_edges(config: dict[str, Any] | None) -> tuple[Any, ...]:
    """Experimental: may change or be removed without a deprecation cycle; the
    trust-graph design is under reconsideration. Do not build on it.

    Resolve the operator-declared pairwise source-trust edges (issue
    athenaeum#2330) that `athenaeum.trust_graph.compare_sources` consults.
    DEFAULT ``()`` (empty tuple).

    ``librarian.source_trust_edges`` -- a list of mappings, each shaped::

        domain: {entity_type: ..., field: ..., evidence_kind: ...}
        over: "<type>[:<ref>]"
        under: "<type>[:<ref>]"
        note: "<optional operator commentary>"

    Each returned element is an ``athenaeum.trust_graph.SourceTrustEdge``.

    Yaml only. Defensive at the TOP level only: a missing or non-list
    ``librarian.source_trust_edges`` silently resolves to the empty tuple,
    the same policy every other resolver in this module uses for an absent
    knob. Each PRESENT entry, by contrast, is FAIL-LOUD: it is parsed by
    :func:`athenaeum.trust_graph.parse_edge`, which raises
    :class:`athenaeum.trust_graph.TrustGraphConfigError` (a ``ValueError``
    subclass) on a malformed edge -- a non-dict entry, an ``api`` selector
    with no ``:ref``, or a ``domain.evidence_kind`` outside
    :data:`athenaeum.trust_graph.EVIDENCE_KINDS` -- exactly the "never
    silently drop a typo in an evidence-ranking knob" policy
    :class:`ReceiptAnchorConfigError` states above for anchoring adapters.
    This resolver deliberately does NOT catch that exception: an operator
    error here changes which source wins a conflict, so it must surface
    loudly at config load, never get swallowed into "as if the edge were
    never declared".

    Also runs the load-time lint the issue requires: once every entry
    parses, :func:`athenaeum.trust_graph.find_contradictory_edges` finds
    any two edges that contradict each other (``A over B`` and ``B over A``)
    in an overlapping domain, and this resolver logs one ``logger.warning``
    per contradictory pair, naming both edges' positions and descriptions.
    The lint only warns -- it never raises and never drops an edge;
    ``compare_sources`` itself is what resolves a live contradiction to
    ``incomparable`` at comparison time (the actual correctness guarantee),
    so this warning is purely an early, load-time heads-up for the
    operator who wrote the contradiction. No seed in ``_DEFAULTS`` (issue
    athenaeum#231).
    """
    from athenaeum import trust_graph

    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            raw = _librarian.get("source_trust_edges")
    if not isinstance(raw, list):
        return ()
    edges = tuple(trust_graph.parse_edge(entry) for entry in raw)
    for i, j in trust_graph.find_contradictory_edges(edges):
        logger.warning(
            "librarian.source_trust_edges: edge[%d] (%s) contradicts edge[%d] "
            "(%s) in an overlapping domain -- compare_sources will resolve "
            "any claim both apply to as 'incomparable'",
            i,
            edges[i].describe(),
            j,
            edges[j].describe(),
        )
    return edges


#: Frontmatter keys a ``structured_upsert`` entry may never name: they are the
#: page's identity and access envelope, and the upsert contract is that none of
#: them ever changes (issue athenaeum#2360). ``updated`` is excluded too: the
#: upsert stamps it itself, and only when something actually changed.
STRUCTURED_UPSERT_PROTECTED_KEYS = frozenset({"uid", "type", "created", "access", "updated"})

#: Provenance keys the ``remember`` MCP tool itself stamps onto a write's
#: frontmatter when its caller omits ``sources`` (issue athenaeum#2587):
#: ``source`` is the wiki-level scalar default
#: (``remember.DEFAULT_INFERRED_SOURCE`` / ``mcp_server._REMOTE_INFERRED_SOURCE``),
#: and ``model``/``originSessionId`` are the extras
#: ``remember._default_inferred_extras`` adds alongside it. A pre-structured
#: raw that arrives this way (the common, caller-unchanged path) carries all
#: three whether or not the type's own config declares them, so every
#: structured-upsert type accepts them unconditionally rather than requiring
#: every deployment config to repeat the same three-key boilerplate. They are
#: never merged onto the page (the page's own ``created``/``access``/``uid``
#: already carry the page's provenance) -- accepted and silently dropped,
#: exactly like a declared ``keep_keys`` entry with no page value to keep.
STRUCTURED_UPSERT_PROVENANCE_KEYS = frozenset({"model", "originSessionId", "source"})


def resolve_structured_upsert(
    config: dict[str, Any] | None = None,
) -> dict[str, StructuredUpsertSpec]:
    """Resolve ``librarian.structured_upsert`` (issue athenaeum#2360).

    Maps an entity ``type`` to the deterministic merge rules the tier-0
    structured upsert applies when a pre-structured raw of that type names a
    uid that already exists in the wiki. A type that is not listed here is
    untouched: every other path behaves exactly as before.

    Per type, all keys optional: ``sections`` (canonical H2 order),
    ``replace_sections`` (replaced when the raw's section is non-empty),
    ``append_sections`` (raw lines not already present are appended),
    ``drop_sections`` (section replace/drop rules, below), ``union_keys``
    (list-valued frontmatter keys, set-unioned), ``set_keys`` (scalar
    frontmatter keys, overwritten when the raw's value is non-empty),
    ``ordered_keys`` (key to a low-to-high value list; a value never moves
    down the list), and ``keep_keys`` (keys whose raw value is deliberately
    ignored: the page's value always wins, for example a first-seen date
    that must never be overwritten).

    ``drop_sections`` is a list of ``{when_any: [...], drop: [...]}`` rules:
    when the raw carries non-empty content for any section named in
    ``when_any`` (each must also be listed in ``sections`` -- it is a
    destination the new layout writes to), every section named in ``drop``
    is removed from the page outright, even one not listed in ``sections``
    at all (it is naming an OLD layout being retired, not a destination the
    new layout still writes to). This is what lets a page's section layout
    actually CHANGE shape on upsert, rather than only ever gain sections
    alongside whatever was already there.

    A raw whose frontmatter carries a key outside the identity keys, the
    provenance keys the ``remember`` MCP tool itself stamps (``model``,
    ``originSessionId``, ``source`` -- accepted on every type, unconditionally,
    and never merged onto the page), and these configured lists is refused
    rather than having the key silently dropped, so every OTHER key a
    producer writes must be named in one of the lists.

    Validation never raises: a non-dict entry, a type name that is not a
    non-empty string, a ``replace_sections``/``append_sections`` name absent
    from ``sections``, or a malformed/empty ``drop_sections`` rule (not a
    dict, no ``when_any`` section actually listed in ``sections``, or no
    ``drop`` section named) is dropped (logged at WARNING) rather than
    half-applied. The identity keys ``uid``, ``type``, ``created``, ``access``
    and ``updated`` are stripped from every key list, so no config can make
    the upsert rewrite them. Missing or malformed config returns an empty
    mapping.

    Worked example -- converting a recipe page from an ``Ingredients``/
    ``Steps`` layout to a household ``Shopping``/``Prep``/``Cooking``/``Serve``
    layout, the deployment config an operator applies after this lands (the
    exact shape this repo's engine stays agnostic to; nothing here knows the
    word "recipe")::

        librarian:
          structured_upsert:
            recipe:
              sections: [Shopping, "Check pantry", Prep, Cooking, Serve, Notes, Source]
              append_sections: [Notes, Source]
              drop_sections:
                - when_any: [Shopping, "Check pantry", Prep, Cooking, Serve]
                  drop: [Ingredients, Steps]
              set_keys: [recipe_format]
    """
    out: dict[str, StructuredUpsertSpec] = {}
    if not isinstance(config, dict):
        return out
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return out
    section = lib.get("structured_upsert")
    if not isinstance(section, dict):
        return out
    for etype, entry in section.items():
        if not isinstance(etype, str) or not etype.strip() or not isinstance(entry, dict):
            logger.warning(
                "librarian.structured_upsert: ignoring malformed entry %r "
                "(want a non-empty type name mapping to a dict)",
                etype,
            )
            continue
        sections = _structured_upsert_str_list(entry.get("sections"))
        folded = {s.casefold() for s in sections}
        replace = _structured_upsert_str_list(entry.get("replace_sections"))
        append = _structured_upsert_str_list(entry.get("append_sections"))
        stray = [s for s in (*replace, *append) if s.casefold() not in folded]
        if stray:
            logger.warning(
                "librarian.structured_upsert.%s: ignoring replace/append "
                "section(s) %s not listed in `sections`",
                etype.strip(),
                stray,
            )
        drop_rules: list[tuple[frozenset[str], frozenset[str]]] = []
        raw_drop_rules = entry.get("drop_sections")
        if isinstance(raw_drop_rules, list):
            for rule in raw_drop_rules:
                if not isinstance(rule, dict):
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "entry %r (want a dict with `when_any` and `drop`)",
                        etype.strip(),
                        rule,
                    )
                    continue
                when_any = _structured_upsert_str_list(rule.get("when_any"))
                drop = _structured_upsert_str_list(rule.get("drop"))
                stray_trigger = [s for s in when_any if s.casefold() not in folded]
                if stray_trigger:
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "`when_any` section(s) %s not listed in `sections`",
                        etype.strip(),
                        stray_trigger,
                    )
                trigger = frozenset(s.casefold() for s in when_any if s.casefold() in folded)
                if not trigger or not drop:
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "entry %r (needs at least one `when_any` section listed "
                        "in `sections` and at least one `drop` section)",
                        etype.strip(),
                        rule,
                    )
                    continue
                drop_rules.append((trigger, frozenset(s.casefold() for s in drop)))
        elif raw_drop_rules is not None:
            logger.warning(
                "librarian.structured_upsert.%s: ignoring `drop_sections` (want a list)",
                etype.strip(),
            )
        ordered: list[tuple[str, tuple[str, ...]]] = []
        raw_ordered = entry.get("ordered_keys")
        if isinstance(raw_ordered, dict):
            for key, ranks in raw_ordered.items():
                rank_tuple = _structured_upsert_str_list(ranks)
                if (
                    isinstance(key, str)
                    and key.strip()
                    and key.strip() not in STRUCTURED_UPSERT_PROTECTED_KEYS
                    and rank_tuple
                ):
                    ordered.append((key.strip(), rank_tuple))

        def _keys(name: str, _entry: dict[str, Any] = entry) -> tuple[str, ...]:
            return tuple(
                k
                for k in _structured_upsert_str_list(_entry.get(name))
                if k not in STRUCTURED_UPSERT_PROTECTED_KEYS
            )

        out[etype.strip()] = StructuredUpsertSpec(
            sections=sections,
            replace_sections=frozenset(s.casefold() for s in replace if s.casefold() in folded),
            append_sections=frozenset(s.casefold() for s in append if s.casefold() in folded),
            drop_sections=tuple(drop_rules),
            union_keys=_keys("union_keys"),
            set_keys=_keys("set_keys"),
            ordered_keys=tuple(ordered),
            keep_keys=_keys("keep_keys"),
        )
    return out


# ---------------------------------------------------------------------------
# Issue athenaeum#2472 -- `dedupe.strong_identifier_keys`. First appended at
# the end of `athenaeum.config`, per that file's convention of giving a
# concurrently-landing lane's resolver its own append point so two lanes'
# diffs don't collide on the same hunk; moved here with the other merge
# settings (athenaeum#3340).
# ---------------------------------------------------------------------------


def resolve_strong_identifier_keys(config: dict[str, Any] | None) -> list[str] | None:
    """Resolve ``dedupe.strong_identifier_keys`` -- person-dedupe's
    strong-identifier + coalesced-namespace field names (issue athenaeum#2472).

    Person dedupe's HIGH-confidence vendor-enrichment signal hard-coded
    which frontmatter fields it treated as a strong identifier and which
    namespace fields it coalesced on merge. Which enrichment vendor a
    deployment uses is deployment policy, not engine behaviour, so those
    field names are supplied entirely through ``athenaeum.yaml``::

        dedupe:
          strong_identifier_keys:
            - apollo_id
            - apollo_headline
            - apollo_location
            - apollo_employment_history
            - current_title
            - current_company

    This is a deliberate, PERMANENT configurable default, not a temporary
    flag: the current Apollo fields above are the shipped default and
    documented example -- an unconfigured install reproduces today's
    behaviour exactly (see
    :data:`athenaeum.dedupe._DEFAULT_STRONG_IDENTIFIER_KEYS`, the one place
    that default list lives; this module does not import it, so it stays
    out of ``athenaeum.config``'s own import surface). The FIRST entry is
    the field :func:`athenaeum.dedupe.find_duplicate_persons` matches two
    pages on; every entry (including the first) is coalesced onto the
    canonical page in :func:`athenaeum.dedupe.merge_duplicate_persons`.

    Returns ``None`` when unset (key absent, ``dedupe`` missing or not a
    mapping, or the value is not a list) so the caller applies its OWN
    default -- unlike :func:`resolve_google_contact_keys`'s always-empty
    default, this knob's shipped default is non-empty, so "unset" and
    "explicitly emptied" must stay distinguishable here. An explicit empty
    list (``strong_identifier_keys: []``) resolves to ``[]``, which the
    caller takes literally: vendor strong-identifier matching and
    namespace coalescing are both disabled, with no error.
    """
    if not isinstance(config, dict):
        return None
    section = config.get("dedupe")
    if not isinstance(section, dict):
        return None
    raw = section.get("strong_identifier_keys")
    if not isinstance(raw, list):
        return None
    return [k.strip() for k in raw if isinstance(k, str) and k.strip()]
