# SPDX-License-Identifier: Apache-2.0
"""Settings for recall and the per-turn push (tier 1).

The resolvers for ``recall.*``, ``push_metrics.*``, ``push_budget.*``,
``search_backend`` and ``person_registry.*``, moved out of
:mod:`athenaeum.config` (athenaeum#3335). Behaviour is unchanged: same keys,
same defaults, same errors. :mod:`athenaeum.config` imports every name here
back, so ``from athenaeum.config import resolve_recall_hybrid`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.config_core import _DEFAULTS, _env_number
from athenaeum.env_flags import env_bool


def resolve_push_metrics_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve whether push-precision/coverage instrumentation runs (athenaeum#711).

    ON by default: it is passive measurement — one small append-only JSONL
    row per recall push and per session-end reference determination, both
    under the cache dir, never inside the wiki corpus — and the whole point
    of the v6 memory-model epic's precision baseline is that it starts
    recording BEFORE any later slice changes what recall pushes. Precedence:
    ``ATHENAEUM_PUSH_METRICS_ENABLED`` env > ``push_metrics.enabled`` yaml >
    ``True``. Any env value other than a falsey token (``0`` / ``false`` /
    ``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231) — mirrors
    :func:`resolve_spend_ledger_enabled`'s shape exactly.
    """
    env_value = env_bool("ATHENAEUM_PUSH_METRICS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("push_metrics")
        if isinstance(cfg, dict):
            raw = cfg.get("enabled")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_push_record_query_terms(config: dict[str, Any] | None) -> bool:
    """Resolve whether a push ledger row records its extracted query terms
    and the extractor that produced them (athenaeum#2916).

    ON by default. The ledger otherwise holds only opaque page ids, a query
    hash and token counts; these terms are the one free-text-derived field it
    carries, so the default is a judgement, made for this reason: the terms
    are what separates "the extractor picked the wrong terms" from "ranking
    missed", and a measurement field that is off records nothing until
    someone has already lost the data they needed. The risk is bounded: the
    prompt itself is never stored, only the few short topic terms the
    extractor derived from it (at most 12, each cut to 64 characters), in the
    same local cache-dir ledger as the pushed-page ids, which never enters
    the wiki corpus. A deployment that treats a topic word as sensitive
    should set this ``false``: new rows then carry neither field. Precedence:
    ``ATHENAEUM_PUSH_RECORD_QUERY_TERMS`` env >
    ``push_metrics.record_query_terms`` yaml > ``True``. Any env value other
    than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
    case-insensitive) is truthy; a non-bool yaml value falls through to the
    default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_PUSH_RECORD_QUERY_TERMS", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("push_metrics")
        if isinstance(cfg, dict):
            raw = cfg.get("record_query_terms")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_push_token_budget(config: dict[str, Any] | None) -> int:
    """Resolve the unprompted push budget in tokens-per-turn (issue athenaeum#718).

    The one documented dial for how much recall pushes into a turn
    unprompted — deliberately "the entire expensive-and-noisy dial" per
    that issue's AC. Enforced at
    :func:`athenaeum.recall_service._recall_via_backend`'s ``unprompted=True``
    path: hits are greedily packed, in their existing relevance order,
    while the running token total (:func:`athenaeum.push_metrics.estimate_tokens`)
    stays within this budget — a hit that would exceed it is skipped, never
    truncated. (Issue athenaeum#1353 removed the retrieval-cost-tier
    restriction and coordinate-fit re-ranking that used to sit in front of
    this budget check, and issue athenaeum#1514 retired the tier vocabulary
    itself — selection lives in :func:`athenaeum.context._apply_budget` and
    in the per-turn recall hook.)

    Precedence: ``ATHENAEUM_PUSH_TOKEN_BUDGET`` env > ``push_budget.tokens_per_turn``
    yaml > ``1200``. A malformed env value WARNs and falls through (see
    :func:`_env_number`); a non-int / ``<= 0`` yaml value falls through to
    the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    value = _env_number("ATHENAEUM_PUSH_TOKEN_BUDGET", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("push_budget")
        if isinstance(cfg, dict):
            raw = cfg.get("tokens_per_turn")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return 1200


def resolve_recall_sub_pages_cap(config: dict[str, Any] | None) -> int:
    """Resolve how many of a parent hit's sub-pages ``recall`` names on its
    ``**Sub-pages:**`` line before folding the rest into a remainder count
    (issue athenaeum#2538).

    Precedence: ``ATHENAEUM_RECALL_SUB_PAGES_CAP`` env > ``recall.sub_pages_cap``
    yaml > ``5``. A malformed env value WARNs and falls through (see
    :func:`_env_number`); a non-int / ``<= 0`` yaml value falls through to
    the default. No seed in ``_DEFAULTS`` (issue athenaeum#231). The cap is
    applied AFTER the same read filters the hit itself passed
    through (:func:`athenaeum.recall_service._render_relation_lines`) — a
    sub-page the caller may not see is excluded before this cap, and
    therefore before the remainder count, ever sees it.
    """
    value = _env_number("ATHENAEUM_RECALL_SUB_PAGES_CAP", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("sub_pages_cap")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return 5


# Issue athenaeum#1783: the push-path relevance-bounded cap's hard CEILING --
# the most hits the UserPromptSubmit hook emits after the configured
# relevance floor has already narrowed the candidates (``resolve_recall_
# relevance_floor`` above; the ceiling and the floor are independent knobs,
# never conflated). DERIVED, never hand-picked (operator ruling on
# athenaeum#1736, 2026-09-17: "the cap is not a human decision, it falls out
# of the evals") -- ``tests/test_recall_cap.py`` parses
# ``tests/evals/data/corpus/probes/probes.yaml`` directly and asserts this
# constant equals ``max(len(expected_uids))`` over the probes whose
# ``probe_class`` is ``aggregation`` (today: 7, over three probes sized 6/7/7
# -- see that file's "aggregation" section). A second test in the same module
# parses the hook's own fallback literal and asserts it equals this same
# value. Neither test may hardcode the number 7 -- see
# ``docs/design/recall-architecture.md``'s "Push-token budget" section for
# why a hard top-k cap cannot return a set this size in one call, which is
# exactly the class this ceiling is sized against.
RECALL_CAP_CEILING_DEFAULT = 7


def resolve_recall_cap_ceiling(config: dict[str, Any] | None) -> int:
    """Resolve the push-path relevance-bounded cap's ceiling (issue athenaeum#1783).

    Precedence: ``ATHENAEUM_RECALL_CAP_CEILING`` env > ``recall.cap.ceiling``
    yaml > :data:`RECALL_CAP_CEILING_DEFAULT`, mirroring
    :func:`resolve_push_token_budget`'s own env > yaml > default shape. A
    malformed env value WARNs and falls through (see :func:`_env_number`); a
    non-int / ``<= 0`` yaml value falls through to the default. YAML shape::

        recall:
          cap:
            ceiling: 7

    This is the PUSH-PATH ceiling only -- an explicit ``recall`` MCP call
    keeps passing its own ``top_k`` (default 5, unaffected by this
    resolver) as the cap function's limit; see
    :func:`athenaeum.search.apply_relevance_cap`'s docstring for the shared
    mechanism both callers use.
    """
    value = _env_number("ATHENAEUM_RECALL_CAP_CEILING", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            cap_cfg = recall_cfg.get("cap")
            if isinstance(cap_cfg, dict):
                raw = cap_cfg.get("ceiling")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return RECALL_CAP_CEILING_DEFAULT


#: Issue athenaeum#3032: how many characters of the top hit's matching passage
#: the per-turn push carries under its bullets. 600 is the excerpt length the
#: athenaeum#3061 measurement ran (``docs/measurements/native-baseline-models-2026-11-21.md``
#: section 5, arm PE): same correctness as the bare breadcrumb, about 11-13%
#: lower cost per correct answer.
PUSH_EXCERPT_CHARS_DEFAULT = 600


#: Upper bound on :func:`resolve_push_excerpt_chars`. An override above it is
#: clamped, never honoured: the excerpt is a pointer into one page, not a copy
#: of it, and the push-token budget and the host's hook output cap still bound
#: what is actually rendered (:func:`athenaeum.context.build_context`).
PUSH_EXCERPT_CHARS_MAX = 2000


def resolve_push_excerpt_chars(config: dict[str, Any] | None) -> int:
    """Resolve the per-turn push's top-hit excerpt length in characters
    (issue athenaeum#3032).

    Precedence: ``ATHENAEUM_PUSH_EXCERPT_CHARS`` env > ``recall.push_excerpt_chars``
    yaml > :data:`PUSH_EXCERPT_CHARS_DEFAULT`. ``0`` turns the excerpt off
    (the push is then the bare breadcrumb it was before), and is honoured from
    either source. A negative or malformed env value WARNs or falls through
    (see :func:`_env_number`); a non-int / negative yaml value falls through to
    the default. A value above :data:`PUSH_EXCERPT_CHARS_MAX` is clamped to it.
    YAML shape::

        recall:
          push_excerpt_chars: 600
    """
    value = _env_number("ATHENAEUM_PUSH_EXCERPT_CHARS", int)
    if value is not None and value >= 0:
        return min(value, PUSH_EXCERPT_CHARS_MAX)
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            raw = recall_cfg.get("push_excerpt_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return min(raw, PUSH_EXCERPT_CHARS_MAX)
    return PUSH_EXCERPT_CHARS_DEFAULT


#: Default for :func:`resolve_push_context_carryover` (issue athenaeum#3105).
#: ON, because the athenaeum#3104 measurement recommends building the
#: previous-turn arm ungated: pooled strict push coverage +.043 [.016, .074]
#: over 202 tasks, for about +450 extractor input tokens per turn.
PUSH_CONTEXT_CARRYOVER_DEFAULT = True


def resolve_push_context_carryover(config: dict[str, Any] | None) -> bool:
    """Resolve whether the per-turn push carries the previous turn into topic
    extraction (issue athenaeum#3105).

    When on, the per-turn hook reads the previous user message and the end of
    the assistant's last reply from the session transcript and gives them to
    the topic extractor together with the new prompt, and a prompt under 8
    characters gets a search when such a previous turn exists. When off, the
    extractor sees the new prompt alone and short prompts are skipped, exactly
    as before this switch existed.

    Precedence: ``ATHENAEUM_PUSH_CONTEXT_CARRYOVER`` env (``1``/``true``/
    ``yes``/``on`` enable, any other value disables, case-insensitive) >
    ``recall.push_context_carryover`` yaml (a bool; anything else falls
    through) > :data:`PUSH_CONTEXT_CARRYOVER_DEFAULT`. YAML shape::

        recall:
          push_context_carryover: true

    The ``athenaeum-claude-hook`` adapter resolves this with no yaml config,
    so for the hook set the environment variable, in the hook's environment
    or in the hook cache's ``config.env`` (which the adapter loads).
    """
    env_value = env_bool("ATHENAEUM_PUSH_CONTEXT_CARRYOVER", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            raw = recall_cfg.get("push_context_carryover")
            if isinstance(raw, bool):
                return raw
    return PUSH_CONTEXT_CARRYOVER_DEFAULT


# Issue athenaeum#1492 -- kept as a tight, self-contained block (this dispatch's
# other lane, athenaeum#1418, is the primary editor of the rest of this module):
# the relevance-floor MECHANISM only. Selecting a production threshold is
# explicitly out of scope for athenaeum#1492 ("ships INACTIVE" is the acceptance
# criterion) and is deferred to a follow-up.
_RECALL_FLOOR_ENV: dict[tuple[str, bool], str] = {
    ("fts5", False): "ATHENAEUM_RECALL_MIN_SCORE_FTS5",
    ("keyword", False): "ATHENAEUM_RECALL_MIN_SCORE_KEYWORD",
    ("fts5", True): "ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5",
    ("keyword", True): "ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD",
}


def resolve_recall_relevance_floor(
    config: dict[str, Any] | None,
    backend_name: str,
    *,
    unprompted: bool = False,
) -> float | None:
    """Resolve the recall relevance floor for one (backend, call path) (athenaeum#1492).

    ``None`` — the value at every precedence level, for every backend and
    both call paths, until an operator opts in — means NO FLOOR: today's
    behavior, unchanged. That is the acceptance criterion this function
    exists to satisfy: merging it changes no existing recall output.

    This is the MECHANISM, not the tuning. Two of the issue's four open
    design questions are settled here at the mechanism-SHAPE level (not the
    value level), and recorded rather than left ambiguous:

    * absolute vs. relative-to-the-result-set threshold -> ABSOLUTE. Each
      hit's own score is compared against a fixed configured number.
    * per-backend vs. one normalized cross-backend confidence -> PER-BACKEND.
      FTS5's ``rank`` and the keyword scorer's additive score are different
      scales with different "better" directions (see
      :func:`athenaeum.search.meets_relevance_floor`), so this resolves and
      compares in each backend's own units rather than inventing a
      normalization this issue does not scope. A normalized layer could
      still be built on top later without reshaping this resolver.

    The other two open questions are genuinely NOT decided here: whether the
    push path should in practice be set stricter than explicit recall (this
    function only makes that independently *settable* via ``unprompted``,
    AC3 — it expresses no opinion on which, if either, should be stricter),
    and whether a below-floor hit should be suppressed or surfaced as
    low-confidence (:func:`athenaeum.search.meets_relevance_floor` only
    supports suppression — marking is a rendering decision for the
    follow-up).

    Precedence per (backend, path): env var > ``recall.relevance_floor``
    yaml > ``None``. Vars: ``ATHENAEUM_RECALL_MIN_SCORE_FTS5`` /
    ``ATHENAEUM_RECALL_MIN_SCORE_KEYWORD`` for an explicit ``recall_search``
    call; ``ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5`` /
    ``ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD`` for the ``unprompted=True``
    push path. YAML shape::

        recall:
          relevance_floor:
            fts5: -6.0
            keyword: 12.0
            push:
              fts5: -3.0
              keyword: 20.0

    ``"vector"`` (athenaeum#1571) is in the allowlist too, YAML-only: unlike
    ``fts5``/``keyword``, it has no corresponding entry in
    ``_RECALL_FLOOR_ENV`` (adding a vector-suffixed env var pair is not in
    athenaeum#1571's scope), so a vector floor can only be set via
    ``recall.relevance_floor.vector`` / ``...push.vector`` in yaml -- the
    env-var precedence step below is simply a no-op for it. gate 2, the
    comparison DIRECTION for a vector floor once resolved, is
    :func:`athenaeum.search.meets_relevance_floor`,
    not this function.

    A genuinely unrecognized ``backend_name`` (anything other than
    ``"fts5"``, ``"keyword"``, or ``"vector"``) always resolves to ``None``:
    no floor is applied regardless of config. A malformed env value WARNs
    and falls through to yaml/default (see :func:`_env_number`); a
    non-numeric yaml value is ignored the same way.
    """
    if backend_name not in ("fts5", "keyword", "vector"):
        return None
    env_name = _RECALL_FLOOR_ENV.get((backend_name, unprompted))
    if env_name is not None:
        env_value = _env_number(env_name, float)
        if env_value is not None:
            return env_value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            floor_cfg = recall_cfg.get("relevance_floor")
            if isinstance(floor_cfg, dict):
                scope_cfg: object = floor_cfg
                if unprompted:
                    scope_cfg = floor_cfg.get("push")
                if isinstance(scope_cfg, dict):
                    raw = scope_cfg.get(backend_name)
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                        return float(raw)
    return None


# Issue athenaeum#1825: re-pinned default, operator ruling on issue athenaeum#1736
# (2026-09-18) -- see docs/design/native-memory-baseline.md Section 7 for the
# measured basis. The docstring below is pulled verbatim into the GENERATED
# docs/reference/configuration.md by scripts/gen_config_reference.py, which
# strips every ``athenaeum#N`` token from it -- kept issue-ref-free here so the
# stripped prose still reads as complete sentences.
def resolve_search_backend(config: dict[str, Any] | None) -> str:
    """Resolve ``search_backend`` -- which backend answers a recall query.

    ``"vector"`` is the shipped default: hybrid semantic search (chromadb
    local embeddings) fused with FTS5 via reciprocal rank fusion, on by
    default -- see :func:`resolve_recall_hybrid` for that opt-out knob.
    ``"fts5"`` (SQLite FTS5, BM25 ranking, no extra dependencies) is the
    opt-out: set ``search_backend: fts5`` in the yaml config to use it
    exclusively. ``"keyword"`` (scan-on-query, zero setup) is also a valid
    value but has no dedicated resolver of its own -- callers compare this
    resolver's return value directly against the three recognized names.

    When ``"vector"`` is configured but chromadb (the ``[vector]`` extra) is
    not installed, :meth:`athenaeum.search.VectorBackend.query` degrades to
    the ``fts5`` backend for that call with one logged warning and no
    traceback -- this resolver itself reports only the CONFIGURED backend
    name, not the one that actually answered a given call.

    Precedence: yaml ``search_backend`` > code default (``"vector"``). No
    dedicated environment variable.
    """
    if config is not None:
        raw = config.get("search_backend")
        if isinstance(raw, str) and raw:
            return raw
    return str(_DEFAULTS["search_backend"])


def resolve_recall_hybrid(config: dict[str, Any] | None) -> bool:
    """Resolve ``recall.hybrid`` -- the vector-backend RRF fusion opt-out (athenaeum#1792).

    DEFAULT ON. This is the opt-OUT knob for the reciprocal-rank-fusion
    hybrid the vector dispatch path in the ``recall_search`` MCP tool
    applies by construction: fetch a second ranked list from the FTS5
    backend over the same index root, apply each backend's OWN relevance
    floor (see ``resolve_recall_relevance_floor`` and the per-backend
    direction ``meets_relevance_floor`` keeps intact) to its own list
    BEFORE fusion, then combine via reciprocal rank fusion (``k=60``) and
    truncate to ``top_k`` -- never applying a floor to the fused score
    itself. See ``recall_search``'s hybrid block for the mechanics, and see
    the athenaeum#1792 PR body for why RRF (rank-based, so it needs no
    cross-backend score normalisation) was chosen over a proper-noun boost.

    Only the ``vector`` dispatch path ever calls this. The ``fts5`` and
    ``keyword`` paths do not consult it at all -- "default off for fts5" is
    true by construction, not by a stored default here, which is what keeps
    every fts5-only caller (including the offline recall-covers-grep eval's
    fts5 half) byte-identical to before this issue.

    SIDE EFFECT WORTH NAMING (issue athenaeum#1792 review): with this on
    (the default), a ``vector``-backend call now ALSO resolves and applies
    ``recall.relevance_floor.fts5`` (and its ``push.fts5`` sibling for the
    unprompted path) to the FTS5 side list it fuses in, even though the
    caller never selected ``fts5`` as its own backend. An operator who
    configures an fts5 floor for the fts5 dispatch path only, without
    realizing a vector call now reads it too, would see that floor start
    influencing vector recall output the moment this knob is on (which it
    is, by default). Setting ``recall.hybrid: false`` is the way to opt a
    deployment back out of that coupling, in addition to opting out of
    fusion itself.

    ``recall.hybrid`` accepts TWO yaml shapes, both read here: a plain
    ``bool`` (the original shape), or a dict whose own ``enabled`` key is
    the bool (the shape :func:`resolve_recall_hybrid_fts5_weight`'s
    ``fts5_weight`` sibling key lives under) -- a dict with no ``enabled``
    key present is treated as opted-in (``True``), so adding
    ``fts5_weight:`` alone, without also repeating ``enabled: true``, does
    not silently turn hybrid off.

    Precedence: ``ATHENAEUM_RECALL_HYBRID`` env (``1``/``true``/``yes``/``on``,
    case-insensitive, and their negations for false) > ``recall.hybrid``
    yaml (``bool``, or ``dict`` with an ``enabled`` key) > default ``True``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_RECALL_HYBRID", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, dict):
                enabled = raw.get("enabled")
                if isinstance(enabled, bool):
                    return enabled
                return True
    return True


#: Defaults for the three ``recall.hybrid`` fusion knobs (issue
#: athenaeum#1800 / athenaeum#1789). Defined HERE, not in
#: :mod:`athenaeum.search`, because config is the lower layer: the search
#: module aliases these as its ``_DEFAULT_HYBRID_*`` names and carries the
#: measurement notes explaining why each value was chosen.
#:
#: ``RECALL_HYBRID_GUARD_RANK_DEFAULT`` is ``1``, not the RRF-unguarded
#: ``0`` -- the athenaeum#1800 re-sweep on the REAL embedder (the earlier
#: value was picked on a mismatched stand-in/real-model instrument; see
#: that issue) found ``guard_rank=1`` strictly reduces real-model failures
#: (6 -> 5) with no regression on any other real-model-passing case.
#: Re-measured on the athenaeum#1851-corrected, fully-offline default
#: instrument (``scale_fixture``'s vector index build previously used the
#: REAL model, hiding this knob's effect on the default suite entirely):
#: ``guard_rank=1`` still wins on failure count alone (6 vs 7 at
#: ``guard_rank=0``), but it is NOT a no-op there -- it clears
#: ``medium/portal_design_reviewer`` and ``medium/spend_approver_named``
#: while newly failing ``medium/regional_office_onboarding_lesson``. See
#: ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the full
#: accounting, including the rest of the swept grid.
#: The other two knobs stay at their pre-athenaeum#1800 no-op defaults --
#: the re-sweep found no eligible combination that improved on them.
RECALL_HYBRID_FTS5_WEIGHT_DEFAULT = 1.0


RECALL_HYBRID_GUARD_RANK_DEFAULT = 1


RECALL_HYBRID_K_DEFAULT = 60


def resolve_recall_hybrid_fts5_weight(config: dict[str, Any] | None) -> float:
    """Resolve ``recall.hybrid.fts5_weight`` (issue athenaeum#1800 / athenaeum#1789).

    The FTS5 (``secondary``) list's weight in
    :func:`athenaeum.search.reciprocal_rank_fusion`'s hybrid dispatch --
    an independent lever investigated for the cross-lane regression
    athenaeum#1789's FTS5 body-indexing PR exposed, and MEASURED NOT TO FIX
    IT without breaking far more than it fixed (see that function's own
    docstring and :data:`athenaeum.config.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s
    own comment for the swept values). Only meaningful when
    :func:`resolve_recall_hybrid` is on -- resolved and read from the SAME
    nesting.

    Default :data:`athenaeum.config.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT` (``1.0``,
    a no-op) -- see that constant's own comment for the sweep: any value
    below ``1.0`` in a ``{0.9, 0.8, 0.7, 0.6, 0.5, 0.4}`` sweep produced the
    IDENTICAL 32-failure set (28 new regressions beyond the four this issue
    targets, none of the four actually fixed) -- a uniform down-weight
    breaks the many cases that rely on a full-weight secondary-only rescue
    (the athenaeum#1792 mechanism this whole feature exists for) long before
    it weakens the specific moderately-ranked-both-list hits causing the
    four regressions.

    Re-swept directly on the real embedder for issue athenaeum#1800 (the
    stand-in sweep above predates a real-model measurement existing at
    all): at the now-shipped ``guard_rank=1``, every ``fts5_weight`` in the
    issue's grid (``{0.5, 0.75, 1.0, 1.5, 2.0, 3.0}``) produced the SAME
    real-model failure count -- this knob changes nothing at any swept
    value once ``guard_rank`` is at its own winning default, so it stays at
    ``1.0`` (closest to the tie-break's identity value) rather than moved.
    See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the full
    96-combination table.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT`` env (any float) >
    ``recall.hybrid.fts5_weight`` yaml (only read when ``recall.hybrid`` is
    the dict shape -- the plain-``bool`` shape has no sibling key to read
    from) > the search-module default. A malformed env value WARNs and
    falls through (see :func:`_env_number`); a non-numeric or out-of-range
    (``< 0`` or ``> 1``) yaml value is ignored the same way -- a weight
    outside ``[0, 1]`` would either invert the intended "at most as strong
    as primary" relationship or make the secondary list actively
    subtractive, neither of which this knob is meant to express.
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT", float)
    if env_value is not None and 0.0 <= env_value <= 1.0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                weight = raw.get("fts5_weight")
                if (
                    isinstance(weight, (int, float))
                    and not isinstance(weight, bool)
                    and 0.0 <= weight <= 1.0
                ):
                    return float(weight)
    return RECALL_HYBRID_FTS5_WEIGHT_DEFAULT


def resolve_recall_hybrid_guard_rank(config: dict[str, Any] | None) -> int:
    """Resolve ``recall.hybrid.guard_rank`` (issue athenaeum#1800 / athenaeum#1789).

    The rank-guard threshold :func:`athenaeum.search.reciprocal_rank_fusion`'s
    hybrid dispatch passes as ``guard_rank`` -- an independent lever
    investigated for the cross-lane regression athenaeum#1789's FTS5
    body-indexing PR exposed, and MEASURED NOT TO FIX IT (see that
    function's own docstring, and :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT`'s
    own comment, for the swept values and why). A hit present in only ONE
    of the vector/fts5 lists, ranked at or better than this threshold
    WITHIN that list, cannot be crowded out of the fused result by a hit
    both lists agree on only moderately.

    Default :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT` (``1``,
    issue athenaeum#1800) -- superseding the earlier ``0`` (OFF) default,
    which was picked on a mismatched stand-in/real-model instrument (see
    that issue's Motivation). Re-swept directly on the real embedder:
    ``guard_rank=1`` strictly reduces real-model failures relative to fully
    unguarded fusion, with no regression on any real-model case that
    previously passed. The original "no movement in the default (offline
    stand-in) selection's pass/xfail set" claim does NOT hold on the
    athenaeum#1851-corrected default instrument: re-measured directly,
    ``guard_rank=1`` still wins on failure count (6 vs 7 at
    ``guard_rank=0``) but changes WHICH cells fail -- see
    :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT`'s own comment
    and the committed sweep (``docs/measurements/
    recall-hybrid-fusion-sweep.md``) for the winner-selection detail.
    Values above ``1`` were re-measured on the real embedder too (the
    issue's own swept grid, ``{0, 1, 2, 3}``) and regress: ``guard_rank=2``
    or ``3`` newly crowds out the ``person_not_repo`` disambiguation guard
    at BOTH scales (ineligible under winner rule (a)) -- the same
    protect-too-much failure mode the athenaeum#1789 cross-lane-regression
    sweep found on the stand-in, now reproduced directly on the real
    model.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_GUARD_RANK`` env (a non-negative
    int; ``0`` explicitly disables guarding) > ``recall.hybrid.guard_rank``
    yaml (only read when ``recall.hybrid`` is the dict shape) > the
    search-module default. A malformed env value WARNs and falls through
    (see :func:`_env_number`); a non-int or negative yaml value is ignored
    the same way.
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_GUARD_RANK", int)
    if env_value is not None and env_value >= 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                guard = raw.get("guard_rank")
                if isinstance(guard, int) and not isinstance(guard, bool) and guard >= 0:
                    return guard
    return RECALL_HYBRID_GUARD_RANK_DEFAULT


def resolve_recall_hybrid_k(config: dict[str, Any] | None) -> int:
    """Resolve ``recall.hybrid.k`` (issue athenaeum#1800 / athenaeum#1789).

    The RRF constant :func:`athenaeum.search.reciprocal_rank_fusion`'s
    hybrid dispatch passes as ``k`` -- an independent lever investigated
    for the cross-lane regression athenaeum#1789's FTS5 body-indexing PR
    exposed, alongside ``fts5_weight`` down-weighting and rank-guarding
    (see :func:`athenaeum.search.reciprocal_rank_fusion`'s own docstring
    for the full mechanism and the swept values). A smaller ``k`` sharpens
    rank discrimination within each list -- at the extreme (``k=1``) this
    fixed ONE of the four regressions (``core/person_not_repo``'s guard)
    but not the other three, and introduced common exact-score ties
    decided by dict-insertion order rather than genuine relevance --
    measurably not a safe default.

    Default :data:`athenaeum.config.RECALL_HYBRID_K_DEFAULT` (``60``, matching
    :func:`athenaeum.search.reciprocal_rank_fusion`'s own unweighted
    default -- a no-op) -- see that constant's own comment for the sweep
    (``k`` in ``{1, 2, 3, 5, 8, 10, 15, 20, 30}`` against the four measured
    regressions) and the root-cause finding: the four regressions trace to
    the FTS5 arm's OWN ranking (or a page's absence from both candidate
    lists entirely), not to how fusion weighs two otherwise-good rankings
    -- no fusion parameter can fix that from this side.

    Re-swept directly on the real embedder for issue athenaeum#1800: at the
    now-shipped ``guard_rank=1``, every ``k`` in the issue's grid
    (``{10, 20, 30, 60}``) produced the SAME real-model failure count -- a
    four-way tie, resolved by the winner rule's tie-break (larger ``k``
    preferred among ties) in favour of ``k=60``, which is also
    :data:`athenaeum.search._DEFAULT_RRF_K` (the RRF-standard value). Kept
    equal to it rather than moved. See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for
    the full 96-combination table.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_K`` env (a positive int) >
    ``recall.hybrid.k`` yaml (only read when ``recall.hybrid`` is the dict
    shape) > the search-module default. A malformed env value WARNs and
    falls through (see :func:`_env_number`); a non-int or non-positive
    yaml value is ignored the same way (``k=0`` divides by the raw rank
    alone, which is a valid RRF variant but not one this knob is meant to
    express -- pass a real positive int).
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_K", int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                k_value = raw.get("k")
                if isinstance(k_value, int) and not isinstance(k_value, bool) and k_value > 0:
                    return k_value
    return RECALL_HYBRID_K_DEFAULT


def resolve_person_registry_root(knowledge_dir: Path, config: dict[str, Any] | None) -> Path:
    """Resolve the on-disk root :class:`athenaeum.person_registry.PersonRegistry`
    scans for ``type: person`` pages (issue athenaeum#1183).

    Default: ``<knowledge_dir>/wiki`` — the SAME directory
    :class:`athenaeum.models.EntityIndex` already scans. This is deliberate
    backward compatibility: athenaeum#1183 demotes ``type: person`` pages out of
    the general entity-index NAME keys (see
    :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`), but does not itself
    move a single file — a person page keeps living wherever it already
    lives on disk, under ``wiki/`` by default, so this resolver has to keep
    pointing there for :class:`~athenaeum.person_registry.PersonRegistry`
    to find anything. An operator who relocates person pages out of
    ``wiki/`` (a corpus-layout change this module does not perform itself)
    sets ``person_registry.root`` (relative paths resolve against
    *knowledge_dir*; an absolute path is used as-is) to repoint this
    WITHOUT a code change.

    No env override: unlike a run-level budget knob, this is a structural
    corpus-layout fact an operator sets once (if ever), not a per-invocation
    dial — so it is yaml-only.
    """
    if isinstance(config, dict):
        cfg = config.get("person_registry")
        if isinstance(cfg, dict):
            raw = cfg.get("root")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw).expanduser()
                return candidate if candidate.is_absolute() else knowledge_dir / candidate
    return knowledge_dir / "wiki"
