# SPDX-License-Identifier: Apache-2.0
"""Settings for wiki pages: size limits, page recompile and field groups (tier 1).

The resolvers for the page-size and oversize limits
(``librarian.page_warn_bytes``, ``librarian.page_flag_bytes``,
``librarian.page_size_threshold_chars``,
``librarian.oversize_hard_ceiling_chars``), the uncited-sentence ratio
(``unmarked_sentence_max_ratio``), page recompile
(``librarian.page_recompile.*``), the per-type field groups
(``librarian.field_groups``) and the shared-content page type
(``librarian.shared_content_page_type``), moved out of :mod:`athenaeum.config`
(athenaeum#3339). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_page_recompile_mode`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from typing import Any

from athenaeum.config_core import (
    _resolve_positive_int_knob,
    _resolve_sample_rate,
    _structured_upsert_str_list,
    logger,
)


def resolve_unmarked_sentence_max_ratio(config: dict[str, Any] | None) -> float:
    """Resolve the tolerated share of UNCITED prose sentences on a page (athenaeum#1730).

    A compiled page is itself a source for the level above
    (``docs/use-cases.md`` §3.5), so an agent following breadcrumbs needs the
    sentence it is reading to resolve to its own source. The deterministic
    post-check in :mod:`athenaeum.footnote_markers` counts prose sentences
    carrying no inline ``[^src-N]`` marker; a page whose ratio EXCEEDS this is
    surfaced in ``athenaeum status``.

    Warn-only, exactly like the page-size guardrail (``docs/why-athenaeum.md``
    §5) — nothing is ever blocked, rewritten, or refused on this number.

    Env ``ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO`` > yaml
    ``librarian.unmarked_sentence_max_ratio`` > default ``0.5``. Clamped to
    ``[0.0, 1.0]``; ``1.0`` tolerates an entirely uncited page and is the
    off switch. The default is deliberately loose: most of the corpus predates
    inline markers, and a guardrail that flags every page on the day it ships
    is one an operator learns to ignore.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO",
        key="unmarked_sentence_max_ratio",
        default=0.5,
    )


def resolve_page_warn_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-page soft-warn size threshold in bytes (issue athenaeum#310).

    Precedence: ``ATHENAEUM_PAGE_WARN_BYTES`` env > ``librarian.page_warn_bytes``
    yaml > ``8192``. A page whose UTF-8 size (frontmatter + body) exceeds this
    is surfaced in ``status`` as a warn-level oversized page — a nudge to split,
    never a block. See :func:`_resolve_positive_int_knob` for the coercion
    contract.

    DEPRECATED (issue athenaeum#2536): the byte vocabulary disagrees with
    the split machinery, which measures BODY chars against
    ``librarian.page_size_threshold_chars`` /
    ``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
    Read ``athenaeum status``'s chars-based page-recompile backlog block
    (``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
    longer prints the ``Oversized pages (warn/flag)`` line or the
    ``pages_warn`` / ``pages_flag`` keys (athenaeum#3378); the nightly run's
    log warning and ``correct-notes`` still read this knob.
    """
    return _resolve_positive_int_knob(config, "page_warn_bytes", "ATHENAEUM_PAGE_WARN_BYTES", 8192)


def resolve_page_flag_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-page flag-for-split size threshold in bytes (issue athenaeum#310).

    Precedence: ``ATHENAEUM_PAGE_FLAG_BYTES`` env > ``librarian.page_flag_bytes``
    yaml > ``16384``. A page over this is flagged more loudly (and logged during
    ``athenaeum run``) as one that should be broken into linked sub-entities.
    Kept comfortably below the tier-3 merge body cap so flagging precedes any
    hard merge-budget pressure. See :func:`_resolve_positive_int_knob`.

    DEPRECATED (issue athenaeum#2536): the byte vocabulary disagrees with
    the split machinery, which measures BODY chars against
    ``librarian.page_size_threshold_chars`` /
    ``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
    Read ``athenaeum status``'s chars-based page-recompile backlog block
    (``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
    longer prints the ``Oversized pages (warn/flag)`` line or the
    ``pages_warn`` / ``pages_flag`` keys (athenaeum#3378); the nightly run's
    log warning and ``correct-notes`` still read this knob.
    """
    return _resolve_positive_int_knob(config, "page_flag_bytes", "ATHENAEUM_PAGE_FLAG_BYTES", 16384)


#: The page-size invariant's threshold (issue athenaeum#1182). Atomic pages must
#: not be merged into indefinitely. Corpus shape (23,534 pages,
#: non-``_``-prefixed ``*.md``, re-measured 2026-08-30): median 1,544 bytes,
#: p75 1,751, p90 2,061, p99 8,468 -- only 84 pages (0.36%) exceed the
#: 20,000-char merge-input window (:data:`athenaeum.tiers._MAX_EXISTING_
#: BODY_CHARS`). That shape is an atomic-page corpus with 84 anomalies, not
#: a corpus with a legitimate large-document tail, so the threshold below is
#: picked from the DISTRIBUTION, not from the model's context window: well
#: under 20,000 AND comfortably above p99, so it catches genuine
#: unbounded-accretion anomalies without false-positiving on the ordinary
#: corpus. 10,000 sits ~18% above p99 (8,468 -> some headroom for ordinary
#: variance in the top percentile) and at exactly half of the 20,000
#: merge-input window, so a future change to the window does not have to
#: chase this threshold, or vice versa.
#:
#: Single-sourced HERE (issue athenaeum#1657) rather than in
#: :mod:`athenaeum.tiers`, its original issue athenaeum#1182 home: both
#: :mod:`athenaeum.tiers` (``check_page_size_gate`` and friends) and
#: :mod:`athenaeum.name_structure`
#: (``merged_body_within_page_size_threshold``, issue athenaeum#1657's own new
#: production caller for it) need this resolver, and ``name_structure`` has
#: its own pre-existing (issue athenaeum#1577) reason it must never be
#: imported BY ``tiers`` -- so the resolver had to move rather than either
#: side importing the other, the SAME ``DEFAULT_CLASSIFY_MODEL`` /
#: issue athenaeum#640 precedent :mod:`athenaeum.config` carries.
#: Re-imported into :mod:`athenaeum.tiers` and stays reachable as
#: ``athenaeum.tiers.DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`` for backwards
#: compatibility.
DEFAULT_PAGE_SIZE_THRESHOLD_CHARS = 10_000


def resolve_page_size_threshold_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_size_threshold_chars`` (issue athenaeum#1182).

    Mirrors :func:`athenaeum.tiers.resolve_mention_density_min_occurrences`'s
    validation contract exactly: must be ``>= 1`` (bool rejected as an int
    subclass, so ``page_size_threshold_chars: yes`` in yaml cannot silently
    become a threshold of 1); non-numeric, non-positive, missing, or bool
    values fall back to :data:`DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("page_size_threshold_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_PAGE_SIZE_THRESHOLD_CHARS


#: Issue athenaeum#2078 AC3: the body size above which a page-recompile
#: candidate is treated as most urgent -- ordered first
#: (:func:`athenaeum.page_recompile._candidate_sort_key`) and, while any
#: candidate remains over this ceiling, given the larger
#: ``opening_max_pages_per_run`` nightly budget instead of the steady-state
#: ``max_pages_per_run`` one (:func:`athenaeum.page_recompile_nightly.page_budget`,
#: issue athenaeum#2525's operator ruling). Originally the threshold
#: ``athenaeum split-oversize --auto`` (retired by issue athenaeum#2550)
#: split past WITHOUT per-page operator approval -- this knob outlived
#: that command. Four times :data:`DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`: a
#: page this far past the 10,000-char invariant has outgrown any plausible
#: atomic form, whereas one just over it is a judgement call.
DEFAULT_OVERSIZE_HARD_CEILING_CHARS = 40_000


def resolve_oversize_hard_ceiling_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.oversize_hard_ceiling_chars`` (issue athenaeum#2078).

    The body size above which a page-recompile candidate is treated as
    most urgent -- see :data:`DEFAULT_OVERSIZE_HARD_CEILING_CHARS`'s own
    comment for the current consumers. Same validation contract as
    :func:`resolve_page_size_threshold_chars`: must be ``>= 1`` (bool
    rejected as an int subclass); anything else falls back to
    :data:`DEFAULT_OVERSIZE_HARD_CEILING_CHARS`.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("oversize_hard_ceiling_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_OVERSIZE_HARD_CEILING_CHARS


#: Issue athenaeum#2540 AC3: the recompile applier refuses a structure-only
#: plan that would leave the parent page's own prose (its cited summary plus
#: every ``parent``-disposed unit, BEFORE the generated Sub-pages link list)
#: under this many characters — a parent reduced to "nothing but links" is
#: exactly the link-hub degradation athenaeum#2525's operator ruling forbids.
#: 200 chars is roughly one short paragraph: enough to require genuine prose
#: beyond a bare list of ``- [[uid|name]]`` rows, small enough that a
#: legitimately thin parent (a short cited summary, no ``parent`` units left)
#: still clears it.
DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS = 200


def resolve_page_recompile_min_parent_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.min_parent_chars`` (issue athenaeum#2540 AC3).

    Only a yaml layer (no ``ATHENAEUM_*`` env override) — this is a per-corpus
    editorial judgement call, not a cost/behavior toggle an operator needs to
    flip from a shell one-off. Must be a non-negative, non-bool int; anything
    else (missing key/section, wrong type, negative) falls back to
    :data:`DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                raw = section.get("min_parent_chars")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                    return raw
    return DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS


#: Issue athenaeum#2540 AC12: the fraction of ``page_size_threshold_chars``
#: above which ``name_structure`` must NOT propose folding a split-created
#: sub-page back into its parent. 0.5 -- a sub-page that, combined with its
#: parent, would already spend half the page-size budget is clearly not the
#: "one entity written down twice" shape ``name_structure``'s qualified-name
#: scan exists to catch; proposing that merge would just have the oversize
#: gate split it right back apart (the same oscillation
#: :func:`athenaeum.name_structure.merged_body_within_page_size_threshold`'s
#: own docstring already names as the thing to avoid).
DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION = 0.5


def resolve_page_recompile_rejoin_fraction(config: dict[str, Any] | None = None) -> float:
    """Resolve ``librarian.page_recompile.rejoin_fraction`` (issue athenaeum#2540 AC12).

    Only a yaml layer, same rationale as
    :func:`resolve_page_recompile_min_parent_chars`. Must be a positive,
    non-bool number ``<= 1.0``; anything else falls back to
    :data:`DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                raw = section.get("rejoin_fraction")
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    value = float(raw)
                    if 0.0 < value <= 1.0:
                        return value
    return DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION


# ---------------------------------------------------------------------------
# The nightly page-recompile phase's own knobs (issue athenaeum#2547, slice
# S6 of athenaeum#2525). The phase is ON by default; every knob below is how
# an operator bounds, narrows or switches it off. The TRIGGER threshold is
# NOT here -- it is the existing ``librarian.page_size_threshold_chars``
# (:func:`resolve_page_size_threshold_chars`), which is what decides whether
# a page is a candidate at all; these knobs only decide what the nightly
# phase does with the candidates that threshold already produced.
# ---------------------------------------------------------------------------

#: The nightly page-recompile phase's mode (issue athenaeum#2547 AC2), in
#: order of increasing effect:
#:
#: * ``off`` -- the phase returns immediately: no client is built and no
#:   model call is made. THE off switch for the whole pass.
#: * ``shadow`` -- plans are drafted and recorded in
#:   ``wiki/_page_recompiles.jsonl``, but no page is written and no decision
#:   item is raised.
#: * ``queue`` -- plans are drafted AND raised as ``page-recompile`` decision
#:   items for an operator to approve, partly approve or reject.
#: * ``auto`` -- THE DEFAULT (issue athenaeum#2549). A plan that is
#:   ``structure-only`` (:data:`athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY`)
#:   and passes every validation is applied in the nightly phase with no
#:   decision item, when :data:`PAGE_RECOMPILE_AUTO_APPLY_CLASSES`'
#:   ``auto_apply_class`` is ``structure-only`` (also the default). A
#:   cross-page plan is never auto-applied -- it is always queued, in every
#:   mode, the same interlock athenaeum#2548 built. With ``auto_apply_class:
#:   none``, ``auto`` queues everything, same as ``queue``.
PAGE_RECOMPILE_MODES: tuple[str, ...] = ("off", "shadow", "queue", "auto")

#: Issue athenaeum#2549: ``auto`` -- the operator ruling on athenaeum#2525 made
#: unattended structure-only recompiles the default install behaviour, relying
#: on the undo path rather than an operator's answer. ``queue`` (ask before
#: every write) and ``off`` are both still one yaml line away.
DEFAULT_PAGE_RECOMPILE_MODE = "auto"


def resolve_page_recompile_mode(config: dict[str, Any] | None = None) -> str:
    """Resolve ``librarian.page_recompile.mode`` (issues athenaeum#2547 AC2,
    athenaeum#2549 AC1).

    One of :data:`PAGE_RECOMPILE_MODES`. Env
    ``ATHENAEUM_PAGE_RECOMPILE_MODE`` > yaml
    ``librarian.page_recompile.mode`` > default
    :data:`DEFAULT_PAGE_RECOMPILE_MODE`.

    **An unknown value falls back to the default and logs a WARNING** (the
    AC asks for exactly this). Deliberately not a hard error: a typo in one
    optional key must not take the whole nightly run down. The fallback is
    the DEFAULT mode, not necessarily the most conservative one -- as of
    athenaeum#2549 that is ``auto``, which the operator ruling on
    athenaeum#2525 made the safe-by-construction choice: it only ever writes
    a ``structure-only`` plan that passed every validation, and every write
    is reversible with ``athenaeum recompile undo``. Case- and
    whitespace-insensitive, so ``Queue`` and `` queue `` resolve rather than
    warning.
    """
    raw: Any = os.environ.get("ATHENAEUM_PAGE_RECOMPILE_MODE")
    origin = "ATHENAEUM_PAGE_RECOMPILE_MODE"
    if raw is None:
        origin = "librarian.page_recompile.mode"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                section = librarian_cfg.get("page_recompile")
                if isinstance(section, dict):
                    raw = section.get("mode")
    if raw is None:
        return DEFAULT_PAGE_RECOMPILE_MODE
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in PAGE_RECOMPILE_MODES:
            return candidate
    logger.warning(
        "%s: unknown page-recompile mode %r; falling back to %r (valid: %s)",
        origin,
        raw,
        DEFAULT_PAGE_RECOMPILE_MODE,
        ", ".join(PAGE_RECOMPILE_MODES),
    )
    return DEFAULT_PAGE_RECOMPILE_MODE


#: The plan scopes the nightly phase may apply WITHOUT an operator answer
#: (issue athenaeum#2547 AC3). ``none`` applies nothing unattended;
#: ``structure-only`` (issue athenaeum#2549, the default) authorises the
#: phase to apply a validated ``structure-only`` plan itself, with no
#: decision item. A ``cross-page`` plan is never a member of either class's
#: authorisation -- see :mod:`athenaeum.page_recompile_apply`'s approval
#: interlock, which this knob never bypasses.
PAGE_RECOMPILE_AUTO_APPLY_CLASSES: tuple[str, ...] = ("none", "structure-only")

#: Issue athenaeum#2549: ``structure-only``. The operator ruling on
#: athenaeum#2525 draws the unattended-write line at "touches no other
#: page" -- exactly the scope :func:`athenaeum.page_recompile_plan.classify_plan_scope`
#: already computes, and exactly the scope the applier already lets apply
#: with no verdict at all (see ``write_apply``'s own docstring). ``none``
#: still switches every plan back to the queue.
DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS = "structure-only"


def resolve_page_recompile_auto_apply_class(config: dict[str, Any] | None = None) -> str:
    """Resolve ``librarian.page_recompile.auto_apply_class`` (issues
    athenaeum#2547 AC3, athenaeum#2549 AC1).

    One of :data:`PAGE_RECOMPILE_AUTO_APPLY_CLASSES`. Same env > yaml >
    default precedence and same warn-and-fall-back-to-the-default contract
    as :func:`resolve_page_recompile_mode`.

    **Read AND acted on, as of athenaeum#2549**: in mode ``auto``
    (:func:`resolve_page_recompile_mode`), :mod:`athenaeum.page_recompile_nightly`
    applies a plan unattended only when this resolves to ``structure-only``
    AND the plan's own :attr:`~athenaeum.page_recompile_plan.RecompilePlan.scope`
    is :data:`~athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` -- this
    knob narrows which plans the phase MAY apply; it never widens what a
    plan's own scope already permits, and a ``cross-page`` plan is queued
    regardless of its value.
    """
    raw: Any = os.environ.get("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS")
    origin = "ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS"
    if raw is None:
        origin = "librarian.page_recompile.auto_apply_class"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                section = librarian_cfg.get("page_recompile")
                if isinstance(section, dict):
                    raw = section.get("auto_apply_class")
    if raw is None:
        return DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in PAGE_RECOMPILE_AUTO_APPLY_CLASSES:
            return candidate
    logger.warning(
        "%s: unknown page-recompile auto-apply class %r; falling back to %r "
        "(valid: %s)",
        origin,
        raw,
        DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS,
        ", ".join(PAGE_RECOMPILE_AUTO_APPLY_CLASSES),
    )
    return DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS


def _page_recompile_budget_value(raw: Any, default: int) -> int:
    """*raw* as a positive int, else *default*.

    The ONE validation contract every athenaeum#2547 budget key shares, and
    deliberately the SAME one :func:`resolve_page_size_threshold_chars`
    uses (that AC's own wording: "each validated like
    ``librarian.page_size_threshold_chars``"): must be an ``int`` that is
    not a ``bool`` -- ``max_pages_per_run: yes`` in yaml must not silently
    become a budget of 1 -- and must be ``>= 1``. Anything else (``None``
    for a missing key, wrong type, zero, negative) falls back to *default*.

    Takes the already-looked-up VALUE, not the config dict and a key name.
    Each of the five resolvers below therefore spells its own
    ``librarian`` / ``page_recompile`` / leaf lookup out in its own body,
    the way the three ``page_recompile`` resolvers directly above already
    do, and only the validation is shared. That is not duplication for its
    own sake: ``tests/test_config_resolver_parity_generic.py`` reconstructs
    a resolver's yaml nesting from the string literals in its OWN body
    (following a private helper only one level, and then only as a flat
    literal list whose order it has to guess), so a resolver that hides its
    section literals behind a delegating helper reads to that gate as a
    resolver whose yaml key is dead.

    Note that ``0`` is NOT how the pass is disabled -- it falls back to the
    default like any other invalid value. ``mode: off``
    (:func:`resolve_page_recompile_mode`) is the off switch.
    """
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return default


#: Issue athenaeum#2547 AC4: the STEADY per-run page budget -- 3, the figure
#: the operator ruling on athenaeum#2525 names for a corpus whose
#: over-ceiling backlog has been cleared.
DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN = 3


def resolve_page_recompile_max_pages_per_run(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.max_pages_per_run`` (issue
    athenaeum#2547 AC4): how many pages the nightly phase may PLAN in one
    run once no candidate is over the hard ceiling.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_pages_per_run"), DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN


#: Issue athenaeum#2547 AC4: the OPENING per-run page budget -- 10, larger
#: than the steady 3 for exactly as long as the corpus still holds a
#: candidate over ``librarian.oversize_hard_ceiling_chars`` (the operator
#: ruling on athenaeum#2525: "the budget is larger at first until the
#: over-ceiling backlog is cleared and then 3 pages a run, both
#: configurable").
DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN = 10


def resolve_page_recompile_opening_max_pages_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.opening_max_pages_per_run`` (issue
    athenaeum#2547 AC4): the per-run page budget used while ANY candidate is
    over the hard ceiling.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN`. Once no
    over-ceiling candidate remains, the steady
    :func:`resolve_page_recompile_max_pages_per_run` applies instead -- the
    switch is a property of the corpus, not a second knob.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("opening_max_pages_per_run"),
                    DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN


#: Issue athenaeum#2547 AC4: the per-run ceiling on how many characters of
#: PAGE BODY the phase may feed to a model. 200,000 -- the steady 3-page
#: budget with every page at the default hard ceiling of 40,000 chars is
#: 120,000, so this clears the documented steady worst case with headroom
#: for a corpus whose ceiling is set higher, while still refusing a
#: pathological run. The issue fixes no figure for this key, so this is a
#: reversible default: lower it to spend less per night, raise it to let
#: the opening budget run at full width.
DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN = 200_000


def resolve_page_recompile_max_input_chars_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_input_chars_per_run`` (issue
    athenaeum#2547 AC4): the per-run total of candidate page-body characters
    the phase may plan over.

    Checked BEFORE each page's first model call, against that page's own
    body size, so it is a real pre-spend gate rather than an after-the-fact
    report. A page that does not fit the remaining allowance is counted
    ``skipped_budget`` and costs nothing.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_input_chars_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN


#: Issue athenaeum#2547 AC4: the per-run ceiling on the phase's OWN model
#: calls, counted against the run-level ``librarian.max_api_calls`` budget
#: (the phase increments the same run-level ``TokenUsage``, so its calls are
#: never invisible to the run's own ceiling). 40 -- one page at the default
#: hard ceiling costs at most ~4 calls (two labelling chunks of eight units,
#: one plan, one verify), so 40 covers the opening 10-page budget at full
#: width. The issue fixes no figure for this key either, so this too is a
#: reversible default.
DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN = 40


def resolve_page_recompile_max_api_calls_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_api_calls_per_run`` (issue
    athenaeum#2547 AC4): how many model calls the nightly page-recompile
    phase may make in one run.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_api_calls_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN


#: Issue athenaeum#2547 AC4: how many UNANSWERED ``page-recompile`` decision
#: items may stand before the phase stops raising new ones -- 5. A queue an
#: operator is not keeping up with must not keep growing: drafting a plan
#: nobody will read is spend with no outcome, so the phase makes no model
#: call at all once the cap is reached.
DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS = 5


def resolve_page_recompile_max_open_items(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.max_open_items`` (issue
    athenaeum#2547 AC4).

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_open_items"), DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS


#: Issue athenaeum#2549 AC5: how many plans the ``auto`` phase may APPLY
#: unattended in one run -- separate from :data:`DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN`
#: (how many it may PLAN), because an operator who wants the pass to keep
#: drafting at the usual rate while applying more cautiously needs the two
#: to move independently. Defaults to the SAME figure as the steady per-run
#: page budget rather than a second hand-picked number: the operator ruling
#: on athenaeum#2525 names no distinct figure for this knob, and "as many
#: unattended writes as pages planned, by default" is the reading that adds
#: no new behaviour of its own on an unconfigured install.
DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN = DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN


def resolve_page_recompile_max_auto_applies_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_auto_applies_per_run`` (issue
    athenaeum#2549 AC5): how many plans the nightly phase may APPLY
    unattended in one run, in mode ``auto``.

    A structure-only plan that would otherwise auto-apply but finds this
    bound already spent in the current run is neither applied nor queued
    (:data:`~athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` plans under
    ``auto_apply_class: structure-only`` are never queued, by the same
    reasoning :func:`resolve_page_recompile_auto_apply_class` gives) -- it
    waits for a later run, when the bound resets.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_auto_applies_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN


#: Issue athenaeum#2549 AC8: no page ``type:`` is exempted from unattended
#: apply by default -- an operator opts a type OUT explicitly, rather than
#: having to opt every type IN.
DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES: tuple[str, ...] = ()


def resolve_page_recompile_never_auto_types(
    config: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve ``librarian.page_recompile.never_auto_types`` (issue
    athenaeum#2549 AC8): page ``type:`` values (:func:`athenaeum.models.resolve_page_type`)
    whose plans always go to the queue, never the unattended applier,
    regardless of ``mode``/``auto_apply_class`` or the plan's own scope.

    Yaml only, like :func:`resolve_model_rates` and
    :func:`resolve_storage_routes` -- a whole list of operator-named
    types is not the single scalar the ``ATHENAEUM_*`` env convention fits.
    A non-list value, or a non-dict ``page_recompile`` section, resolves to
    :data:`DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES`; a non-string or blank
    entry within an otherwise-valid list is dropped rather than rejecting
    the whole list, the same per-entry tolerance
    :func:`resolve_storage_routes` already applies to its own list values.
    """
    if not isinstance(config, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    librarian_cfg = config.get("librarian")
    if not isinstance(librarian_cfg, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    section = librarian_cfg.get("page_recompile")
    if not isinstance(section, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    raw = section.get("never_auto_types")
    if not isinstance(raw, list):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    return tuple(
        entry.strip() for entry in raw if isinstance(entry, str) and entry.strip()
    )


# ---------------------------------------------------------------------------
# Issue athenaeum#2197 -- `librarian.field_groups.<page_type>`. First
# appended at the end of `athenaeum.config`, per that file's convention of
# giving a concurrently-landing lane's resolver its own append point so two
# lanes' diffs don't collide on the same hunk; moved here with the other
# page settings (athenaeum#3339).
# ---------------------------------------------------------------------------


def resolve_page_type_field_groups(
    config: dict[str, Any] | None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Resolve ``librarian.field_groups`` -- per page type, the declared
    single-valued field groups a misfit can fire against
    (``librarian.field_groups.<page_type>.<group_name>``: a list of field
    names, or a mapping with ``fields`` and ``identity``). Returns the fields
    of each group.

    A field group names a set of frontmatter fields that, together, hold
    ONE record's worth of data for a page -- a second, distinct record's
    values competing for the same fields is a misfit the structured-upsert
    merge (:mod:`athenaeum.structured_upsert`) must not silently overwrite,
    interleave, or drop (see that module's ``field_group_misfits`` output;
    issue athenaeum#2197).

    Example -- a CRM importer flattens each person's deals onto `crm_*`
    fields, and a person page also holds one current job::

        librarian:
          field_groups:
            person:
              deal:
                fields: [crm_deal_name, crm_deal_amount, crm_deal_stage]
                identity: [crm_deal_name]
              job:
                fields: [employer, job_title, start_date]
                identity: [employer, job_title]

    **Which record a raw belongs to (athenaeum#4049).** With ``identity``
    declared (one field or several), a raw updates the record already on the
    page only when every identity field is in the group, has a value on both
    the raw and the page, and the two values are equal. An identity field that
    differs is a misfit. Otherwise (an identity field is missing on either
    side, or is not one of the group's ``fields``, or ``identity`` lists no
    usable name) the record is not confirmed, and a raw that would change any
    field of a group the page already holds is a misfit; a group the page
    holds nothing of takes the raw's values. A misfit refuses the whole raw,
    which stays on disk.

    A group that declares no ``identity`` (the plain list form) keeps the
    older rule, and is named in a warning: a differing value is a misfit only
    when no other field of the group agrees, so one shared low-variety value
    such as a deal stage lets a second record overwrite the first.

    **Declared groups only -- there is no built-in grouping heuristic.** An
    importer-prefix default was considered and explicitly dropped as
    deployment policy (operator ruling 2026-11-13). A page type absent from
    this config -- or present with no groups -- has NO field groups, however
    related its field names look; the misfit path in
    :mod:`athenaeum.structured_upsert` never fires for it. Only fields also
    listed under that type's ``librarian.structured_upsert.<type>.set_keys``
    (:func:`resolve_structured_upsert`) are eligible: a field group names
    scalar, single-valued slots, not the list-valued ``union_keys`` this
    module's structured-upsert merge unions instead of overwriting.

    Validation never raises: a non-dict ``field_groups``/page-type/group
    entry, a non-string page type or group name, or a group with no
    non-empty string field names is dropped (logged at WARNING) rather than
    half-applied. Missing or malformed config returns an empty mapping, so
    every existing deployment is unaffected.
    """
    return {
        page_type: {group: fields for group, (fields, _entry) in groups.items()}
        for page_type, groups in _field_group_entries(config).items()
    }


def _field_group_entries(
    config: dict[str, Any] | None,
) -> dict[str, dict[str, tuple[tuple[str, ...], object]]]:
    """``{page_type: {group: (field names, the group's config entry)}}``.

    The one reading of ``librarian.field_groups``, so a group's fields and its
    ``identity`` always come from the same entry, also when two spellings of a
    page type or group are declared (the last one with a usable group wins).
    """
    out: dict[str, dict[str, tuple[tuple[str, ...], object]]] = {}
    if not isinstance(config, dict):
        return out
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return out
    section = lib.get("field_groups")
    if not isinstance(section, dict):
        return out
    for page_type, groups in section.items():
        if not isinstance(page_type, str) or not page_type.strip() or not isinstance(groups, dict):
            logger.warning(
                "librarian.field_groups: ignoring malformed entry %r "
                "(want a non-empty page type mapping to a dict of groups)",
                page_type,
            )
            continue
        type_groups: dict[str, tuple[tuple[str, ...], object]] = {}
        for group_name, entry in groups.items():
            fields = entry.get("fields") if isinstance(entry, dict) else entry
            if not isinstance(group_name, str) or not group_name.strip():
                logger.warning(
                    "librarian.field_groups.%s: ignoring group with a "
                    "non-string or empty name: %r",
                    page_type.strip(),
                    group_name,
                )
                continue
            field_tuple = _structured_upsert_str_list(fields)
            if field_tuple and isinstance(fields, list):
                unused = [f for f in fields if not (isinstance(f, str) and f.strip())]
                if unused:
                    logger.warning(
                        "librarian.field_groups.%s.%s: ignoring entries that are not "
                        "field names, so they are NOT protected: %r",
                        page_type.strip(),
                        group_name.strip(),
                        unused,
                    )
            if not field_tuple:
                logger.warning(
                    "librarian.field_groups.%s.%s: ignoring group with no "
                    "non-empty field names under `fields` (or as a plain list), "
                    "so this group is NOT protected",
                    page_type.strip(),
                    group_name.strip(),
                )
                continue
            type_groups[group_name.strip()] = (field_tuple, entry)
        if type_groups:
            out[page_type.strip()] = type_groups
    return out


#: ``(page_type, group, problem)`` already warned about, so a warning about a
#: group's identity is not repeated for every raw of a run.
_FIELD_GROUP_WARNED: set[tuple[str, str, str]] = set()


def _warn_field_group(page_type: str, group: str, problem: str) -> None:
    if (page_type, group, problem) in _FIELD_GROUP_WARNED:
        return
    _FIELD_GROUP_WARNED.add((page_type, group, problem))
    logger.warning("librarian.field_groups.%s.%s: %s", page_type, group, problem)


def _field_group_identities(
    config: dict[str, Any] | None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Per page type and group, the declared ``identity`` fields (athenaeum#4049).

    A group with no ``identity`` key is left out (and warned about). A declared
    ``identity`` with any entry that is not a field name, or with none, is kept
    as ``()``, which no raw can confirm: a mistake in it never falls back to the
    rule that overwrites, nor to the rest of the list.
    """
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for page_type, groups in _field_group_entries(config).items():
        for group, (fields, entry) in groups.items():
            if not isinstance(entry, dict) or "identity" not in entry:
                _warn_field_group(
                    page_type,
                    group,
                    "no identity field declared, so one matching field lets a "
                    "raw for another record overwrite this group; add "
                    "`identity: [<field>]` to the group",
                )
                continue
            value = entry["identity"]
            listed = [value] if isinstance(value, str) else value
            names: tuple[str, ...] = ()
            if (
                isinstance(listed, list)
                and listed
                and all(isinstance(name, str) and name.strip() for name in listed)
            ):
                names = tuple(name.strip() for name in listed)
            outside = [name for name in names if name not in fields]
            if not names:
                _warn_field_group(
                    page_type,
                    group,
                    "`identity` must be a field name or a list of them, so no raw "
                    "can update a record already held here",
                )
            elif outside:
                _warn_field_group(
                    page_type,
                    group,
                    f"identity field(s) {outside} are not in the group's fields, so "
                    "no raw can update a record already held here",
                )
            out.setdefault(page_type, {})[group] = names
    return out


# ---------------------------------------------------------------------------
# Issue athenaeum#2589 -- `librarian.shared_content_page_type`. First
# appended at the end of `athenaeum.config`, under the same convention as
# `resolve_page_type_field_groups` above; moved here with the other page
# settings (athenaeum#3339).
# ---------------------------------------------------------------------------


def resolve_shared_content_page_type(config: dict[str, Any] | None) -> str:
    """Resolve ``librarian.shared_content_page_type`` -- the ONE page type,
    if any, a fold or recompile plan may mint a shared-content page as
    (issue athenaeum#2589 AC2).

    **Mechanism, not policy.** This resolver does not decide WHEN content is
    shared by two or more distinct subjects -- that judgement is made in
    code, elsewhere (:mod:`athenaeum.page_recompile_apply`'s handling of a
    ``shared:<group>`` disposition); this resolver only answers WHICH page
    type, if any, a deployment has opted a shared page into. **With nothing
    declared, the value is the empty string, and every caller treats that
    as "the mechanism is off": no shared page is ever minted, and a
    ``shared:<group>`` disposition downgrades to a plain ``child:<group>``
    instead** -- the same "re-planned without it" downgrade a
    ``shared:<group>`` disposition gets. Example::

        librarian:
          shared_content_page_type: relationship

    Validation never raises: a non-dict ``librarian`` section, a non-dict
    value nested there, or a non-string / empty
    ``shared_content_page_type``, all resolve to ``""`` rather than
    half-applying a malformed value -- the same fail-to-off posture every
    other knob in this module takes.
    """
    if not isinstance(config, dict):
        return ""
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return ""
    raw = lib.get("shared_content_page_type")
    if not isinstance(raw, str):
        return ""
    return raw.strip()
