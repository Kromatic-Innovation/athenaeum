# SPDX-License-Identifier: Apache-2.0
"""Settings for the decision queue (tier 1).

The resolvers for ``librarian.decisions_*`` and ``decisions.*``, moved out of
:mod:`athenaeum.config` (athenaeum#3337). Behaviour is unchanged: same keys,
same defaults, same errors. :mod:`athenaeum.config` imports every name here
back, so ``from athenaeum.config import resolve_decisions_page_limit`` keeps
working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

from typing import Any

from athenaeum.config_core import _resolve_positive_int_knob


def resolve_decisions_max_sources_per_merge(config: dict[str, Any] | None) -> int:
    """Resolve the decisions-view per-merge source fan-out cap (issue athenaeum#431).

    The ``decisions`` view (:func:`athenaeum.decisions.merge_to_decision`)
    rendered EVERY source of a pending merge with no cap — a merge proposal
    with a very large source list (or the pathological over-cluster shape
    athenaeum#400 targets on the write path) would blow out a single decision item's
    payload. This bounds the rendered source list to this many entries, with
    the remainder surfaced as an accurate ``sources_omitted`` count rather
    than silently dropped.

    Precedence: ``ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE`` env > yaml
    ``librarian.decisions_max_sources_per_merge`` > ``20``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_max_sources_per_merge",
        "ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE",
        20,
    )


def resolve_decisions_page_limit(config: dict[str, Any] | None) -> int:
    """Resolve the decisions-view MCP read-path page size (issue athenaeum#1431).

    The ``list_pending_decisions`` and ``list_pending_questions`` MCP tools
    returned every pending item in one unbounded JSON array — against the
    live corpus that was 11,355,998 bytes across 8,632 items, which breaks
    the MCP stdio transport (``Connection closed``). This bounds the number
    of top-level items those tools return per call, with the remainder
    reachable via ``offset``/``limit`` paging. It is the sibling cap to
    :func:`resolve_decisions_max_sources_per_merge` (athenaeum#431), which
    bounds the number of sources rendered WITHIN a single merge item; this
    one bounds the number of items in the top-level list.

    Precedence: ``ATHENAEUM_DECISIONS_PAGE_LIMIT`` env > yaml
    ``librarian.decisions_page_limit`` > ``50``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config, "decisions_page_limit", "ATHENAEUM_DECISIONS_PAGE_LIMIT", 50
    )


def resolve_decisions_max_item_context_tokens(config: dict[str, Any] | None) -> int:
    """Resolve the unified decision queue's PER-ITEM context cap (issue athenaeum#717).

    Human decision load is bounded in EFFORT, not count: an items/day budget
    alone is gameable, because batching lets a system size its own items. So
    the queue caps the context a single item may carry — about one screen —
    and :func:`athenaeum.decision_framing.frame_decision` enforces it as the
    queue's single admission gate rather than aspirationally. An item over
    cap is decomposed; one still over cap after decomposition is admitted as
    a scheduled review, never as an oversized item a human is expected to
    answer in a sitting.

    The default is the ~1,500-token one-screen figure the memory-model design
    lock states. Raising it is an operator decision with a measurable cost:
    it directly raises the p95 decision time the queue's own budget
    instrumentation reports.

    Precedence: ``ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS`` env > yaml
    ``librarian.decisions_max_item_context_tokens`` > ``1500``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_max_item_context_tokens",
        "ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS",
        1500,
    )


def resolve_decisions_budget_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the decision-budget instrumentation's rolling-window size, in
    days (issue athenaeum#1990).

    The window ``athenaeum decisions budget`` / ``athenaeum status`` average
    items/day and reconstruct the queue-depth trend over. athenaeum#717 states the
    figure as a rolling 30-day mean.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS`` env > yaml
    ``librarian.decisions_budget_window_days`` > ``30``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_window_days",
        "ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS",
        30,
    )


def resolve_decisions_budget_items_per_day_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's items/day effort bound (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 20 items/day, averaged over the rolling
    window :func:`resolve_decisions_budget_window_days` resolves. Breaching
    it is reported prominently by ``athenaeum decisions budget`` /
    ``athenaeum status`` rather than silently absorbed.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX`` env > yaml
    ``librarian.decisions_budget_items_per_day_max`` > ``20``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_items_per_day_max",
        "ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX",
        20,
    )


#: Per-type daily surfacing caps applied when ``decisions.surface_caps`` does
#: not name the type. Audit items are a sampling exercise, so the prior
#: ruling is three offered per day; every other type is uncapped.
_DEFAULT_DECISIONS_SURFACE_CAPS: dict[str, int] = {"audit": 3}


def resolve_decisions_surface_caps(config: dict[str, Any] | None) -> dict[str, int]:
    """Resolve the digest's per-type daily surfacing caps (issue athenaeum#2529).

    Read from ``decisions.surface_caps``, a mapping of decision item type to
    the number of items of that type the digest will OFFER per day. A cap
    limits what is offered, never what may be answered. Entries override the
    built-in default (``audit: 3``); a type with no entry is uncapped, and
    ``0`` offers none of that type. Non-integer, negative and boolean values
    are ignored (the built-in default for that type applies, if any).
    """
    caps = dict(_DEFAULT_DECISIONS_SURFACE_CAPS)
    if isinstance(config, dict):
        section = config.get("decisions")
        raw = section.get("surface_caps") if isinstance(section, dict) else None
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool):
                    if value >= 0:
                        caps[key] = value
    return caps


def resolve_decisions_digest_batch_size(config: dict[str, Any] | None) -> int:
    """Resolve how many items the digest's ``actionable_now`` offers at once (issue athenaeum#2529).

    Read from ``decisions.digest_batch_size``. The default of ``4`` matches
    the most options a single host question prompt can carry. Boolean,
    non-integer and ``<= 0`` values fall through to the default.
    """
    if isinstance(config, dict):
        section = config.get("decisions")
        raw = section.get("digest_batch_size") if isinstance(section, dict) else None
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return 4


def resolve_decisions_budget_decision_minutes_p50_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p50 decision-time effort bound, in
    minutes (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 30 min/day at p50. This metric measures
    QUEUE WAIT TIME (``answered_at`` minus ``raised_at``/``created_at``),
    not the human-effort-per-day athenaeum#717's own prose names — the two are not
    the same measurement, and this issue's PR description states that
    mismatch rather than silently comparing wait time against an effort
    bound. See :func:`athenaeum.metrics.minutes_between`.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX`` env >
    yaml ``librarian.decisions_budget_decision_minutes_p50_max`` > ``30``.
    See :func:`_resolve_positive_int_knob` for the coercion contract
    (``bool`` / non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_decision_minutes_p50_max",
        "ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX",
        30,
    )


def resolve_decisions_budget_decision_minutes_p95_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p95 decision-time effort bound, in
    minutes (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 60 min/day at p95 — see
    :func:`resolve_decisions_budget_decision_minutes_p50_max` for the same
    queue-wait-time-vs-effort caveat, which applies identically here.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX`` env >
    yaml ``librarian.decisions_budget_decision_minutes_p95_max`` > ``60``.
    See :func:`_resolve_positive_int_knob` for the coercion contract
    (``bool`` / non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_decision_minutes_p95_max",
        "ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX",
        60,
    )


def resolve_decisions_budget_item_age_p95_days_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p95 item-age effort bound, in days
    (issue athenaeum#1990).

    athenaeum#717 states this bound as p95 item age <= 7 days.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX`` env >
    yaml ``librarian.decisions_budget_item_age_p95_days_max`` > ``7``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_item_age_p95_days_max",
        "ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX",
        7,
    )


def resolve_decisions_notify(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve ``decisions.notify`` -- the decision-queue push notifier block.

    Read from the per-user ``notify.yaml`` in the user's config directory, never
    from the corpus ``athenaeum.yaml``: a command named in a shared corpus would
    run on every clone, so a ``decisions.notify`` block found in the corpus
    config is refused with a warning. The block holds ``trigger``, ``payload``,
    ``daily_at``, ``quiet_hours``, ``min_interval_minutes`` and ``channels``;
    pass the loaded ``notify.yaml`` mapping. Returns the block, or an empty
    mapping when it is absent or not a mapping (push stays off).

    Precedence: per-user ``notify.yaml`` ``decisions.notify`` > code default (empty).
    """
    section = config.get("decisions") if isinstance(config, dict) else None
    block = section.get("notify") if isinstance(section, dict) else None
    return block if isinstance(block, dict) else {}
