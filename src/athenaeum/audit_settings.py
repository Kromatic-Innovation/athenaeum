# SPDX-License-Identifier: Apache-2.0
"""Settings for the audit samplers, reasoning-tier screens, stale-page re-audit and decay (tier 1).

The resolvers for the tier-audit sample rates (``librarian.audit_sample_rate_*``,
``librarian.audit_max_per_cluster``,
``librarian.default_acceptance_audit_sample_rate``), the reasoning-tier
screen opt-ins (``librarian.reasoning_tier_auditing_enabled``,
``librarian.reasoning_tier_t2_auto_apply_enabled``), the stale-page review
queue and bounded nightly re-audit (``audit.*``), the decay horizons
(``decay.*``) and the audit-on-touch freshness window
(``librarian.audit_on_touch_freshness_hours``), moved out of
:mod:`athenaeum.config` (athenaeum#3338). Behaviour is unchanged: same keys,
same defaults, same errors. :mod:`athenaeum.config` imports every name here
back, so ``from athenaeum.config import resolve_audit_stale_after_days`` keeps
working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from typing import Any

from athenaeum.config_core import (
    _env_number,
    _resolve_optional_positive_number,
    _resolve_sample_rate,
)
from athenaeum.env_flags import env_bool


def resolve_audit_sample_rate_t2_approvals(config: dict[str, Any] | None) -> float:
    """Resolve the share of T2 approvals sampled for human audit (athenaeum#438).

    The calibration loop catches false-APPROVES: a random share of T2's
    approve verdicts is surfaced for a human to confirm or overturn. Env
    ``ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS`` > yaml
    ``librarian.audit_sample_rate_t2_approvals`` > default ``0.075`` (7.5%,
    the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS",
        key="audit_sample_rate_t2_approvals",
        default=0.075,
    )


def resolve_audit_sample_rate_t1_rejects(config: dict[str, Any] | None) -> float:
    """Resolve the share of T1 rejects sampled for human audit (athenaeum#438).

    The calibration loop catches false-REJECTS: a random share of T1's reject
    verdicts is surfaced for a human to confirm or overturn. Env
    ``ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS`` > yaml
    ``librarian.audit_sample_rate_t1_rejects`` > default ``0.075`` (7.5%,
    the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS",
        key="audit_sample_rate_t1_rejects",
        default=0.075,
    )


def resolve_audit_sample_rate_attribution(config: dict[str, Any] | None) -> float:
    """Resolve the share of above-threshold ATTRIBUTION placements sampled
    for human audit (issue athenaeum#2219, design
    ``docs/design/attribution-verification.md`` §8.3).

    A third calibration-sampling channel alongside the T1/T2 ones above,
    watching :func:`athenaeum.pii.place_contact_value`'s ``own`` /
    ``other-known`` / ``alias`` verdicts (:data:`athenaeum.calibration.
    ATTRIBUTION_TIER_NAME`) through the SAME :func:`athenaeum.calibration.
    sample_tier_decision` / ``should_sample`` primitives, not a new
    mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION`` > yaml
    ``librarian.audit_sample_rate_attribution`` > default ``0.1`` (10%, the
    design's own stated default). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION",
        key="audit_sample_rate_attribution",
        default=0.1,
    )


#: Default per-cluster cap on calibration audit items (issue athenaeum#2521).
DEFAULT_AUDIT_MAX_PER_CLUSTER = 5


def resolve_audit_max_per_cluster(config: dict[str, Any] | None) -> int:
    """Resolve the per-``cluster_id`` cap on calibration audit items (athenaeum#2521).

    :func:`athenaeum.calibration.sample_tier_decision` draws each ``(tier,
    proposal_id)`` independently at a flat rate
    (:func:`resolve_audit_sample_rate_t1_rejects` etc.) — a uniform per-item
    rate still lets one abnormally LARGE ``cluster_id`` dominate the sample
    purely by volume: every pairwise T1/T2 screen generated from one
    near-duplicate-page burst shares the same ``cluster_id``
    (:func:`athenaeum.cluster_comparator.t1_rejects_pair_paths` /
    :mod:`athenaeum.wiki_dedupe`), so a single oversized burst draws many
    more independent samples than a normal, small cluster at the identical
    rate. Observed live: 140+ of 158 human-reviewed T1-reject audit samples
    came from one such burst family (athenaeum#2521).

    This caps how many ``kind: "audit"`` records any one ``cluster_id`` may
    contribute to the calibration ledger; once a cluster has already
    reached the cap, further draws from it are skipped outright — the
    sample for that run is simply smaller, never backfilled from another
    cluster (a smaller, more representative sample is the point; silently
    reallocating the skipped slot would just move the skew elsewhere).
    Callers that have no ``cluster_id`` to offer (e.g. the ATTRIBUTION
    tier) are unaffected — the cap only applies when a caller supplies one.

    Env ``ATHENAEUM_AUDIT_MAX_PER_CLUSTER`` > yaml
    ``librarian.audit_max_per_cluster`` > :data:`DEFAULT_AUDIT_MAX_PER_CLUSTER`.
    ``<= 0`` disables the cap (every draw is kept, pre-athenaeum#2521 behavior).
    """
    value = _env_number("ATHENAEUM_AUDIT_MAX_PER_CLUSTER", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            raw = librarian_cfg.get("audit_max_per_cluster")
            if raw is not None and not isinstance(raw, bool):
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return DEFAULT_AUDIT_MAX_PER_CLUSTER
    return DEFAULT_AUDIT_MAX_PER_CLUSTER


def resolve_default_acceptance_audit_sample_rate(config: dict[str, Any] | None) -> float:
    """Resolve the share of human DEFAULT-ACCEPTANCES sampled for second
    review (issue athenaeum#1996 ratchet guard 2).

    A "default acceptance" is a human answer to a queue item that accepts
    the item's ``proposed_default`` unmodified (see
    :func:`athenaeum.decision_framing.is_default_acceptance`) rather than
    overriding it. This population is RETIRED: an acceptance that originated
    from a human ``decision_answer`` is never sampled (reviewing your own
    ruling is circular), and every answer file reaches the sampler carrying
    that source, so in practice nothing is sampled. The knob and the sampling
    code path are kept; ``athenaeum calibration close-not-applicable`` closes
    any leftover pending audit items.
    This is the rubber-stamp-rate measurement's own sample
    rate -- deliberately a SEPARATE knob from
    :func:`resolve_audit_sample_rate_t1_rejects` /
    :func:`resolve_audit_sample_rate_t2_approvals`, even though all three
    resolve through the same :func:`athenaeum.calibration.should_sample`
    primitive, because this measures a different population (human
    default-acceptances, not T1/T2 tier verdicts) and an operator may
    reasonably want to sample it at a different rate.

    Env ``ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE`` > yaml
    ``librarian.default_acceptance_audit_sample_rate`` > default ``0.1``
    (10% -- a looser default than the T1/T2 7.5%: this population is
    expected to be smaller per the effort-budget bounds, so a
    slightly higher rate still keeps the absolute review volume small).
    Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE",
        key="default_acceptance_audit_sample_rate",
        default=0.1,
    )


def resolve_audit_sample_rate_agent_triage(config: dict[str, Any] | None) -> float:
    """Resolve the share of agent-triage resolutions sampled for human audit (athenaeum#1995).

    A second calibration-sampling channel alongside the T1/T2 ones above,
    for :mod:`athenaeum.triage`'s research-resolved ``decisions answer``
    submissions — reusing the SAME ``should_sample`` primitive
    (:func:`athenaeum.calibration.sample_triage_decision`) against the SAME
    ledger, keyed to a distinct tier name
    (:data:`athenaeum.calibration.TRIAGE_TIER_NAME`) rather than a new
    mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE`` > yaml
    ``librarian.audit_sample_rate_agent_triage`` > default ``0.15`` (15%,
    roughly double the settled T1/T2 band — this is a brand-new automated
    channel with no track record yet, so a higher initial sampling share is
    the conservative choice until the confirmed-wrong rate
    (:func:`athenaeum.calibration.triage_confirmed_wrong_threshold_breached`)
    says otherwise). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE",
        key="audit_sample_rate_agent_triage",
        default=0.15,
    )


def resolve_reasoning_tier_auditing_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the T1 reasoning-tier screen's opt-in (issue athenaeum#518). DEFAULT OFF.

    **Re-read as T1-ONLY as of issue athenaeum#1200.** Before athenaeum#1200 this single
    key gated BOTH the harmless T1 screen (reject-or-pass-up, no write
    authority) and T2's UNREVIEWED AUTO-APPLY (safe-class merges written to
    the wiki with no human review) together — one key arming two very
    different blast radii. athenaeum#1200 split them: this key now gates ONLY

    - the T1 reasoning screen in the merge path
      (:func:`athenaeum.merge.merge_clusters_to_wiki`) — a confident T1 reject
      drops a merge proposal before it reaches the human queue.

    T2's auto-apply authority now requires its OWN, separate, explicit
    opt-in — see :func:`resolve_reasoning_tier_t2_auto_apply_enabled`, which
    defaults OFF independent of this key's value (issue athenaeum#1200 AC3). The
    calibration display surface (``athenaeum calibration summary`` / the
    ``calibration_summary`` MCP tool) checks BOTH keys via
    :func:`resolve_reasoning_tier_any_screen_enabled`, not this function
    alone, so it stays accurate for a (T1 off, T2 on) config too.

    **Migration note for an existing config (issue athenaeum#1200 AC4/AC5):** a
    config that already sets ``librarian.reasoning_tier_auditing_enabled:
    true`` keeps its T1 screen exactly as before, but as of this change no
    longer also arms T2's auto-apply — T2 now requires the new key below to
    be set as well. This is a change in what the EXISTING key's value means,
    and it changes it in the safe direction only: it can only ever REMOVE
    auto-apply authority an old config previously had, never grant new
    authority a config didn't already have. To restore the exact
    pre-athenaeum#1200 combined behavior, add ONE line:
    ``librarian.reasoning_tier_t2_auto_apply_enabled: true``. See
    ``docs/reference/configuration.md``'s "Reasoning-tier screening" section for the
    full migration story.

    Env ``ATHENAEUM_REASONING_TIER_AUDITING_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.reasoning_tier_auditing_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231). Default OFF is
    deliberate: wiring the T1 screen changes what reaches the human merge
    queue, so it stays opt-in until an operator turns it on — production merge
    behavior is byte-identical to today until then. Non-bool yaml values and
    unrecognized env strings log a warning and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reasoning_tier_auditing_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_reasoning_tier_t2_auto_apply_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve T2's unreviewed-auto-apply opt-in (issue athenaeum#1200). DEFAULT OFF.

    Split out of :func:`resolve_reasoning_tier_auditing_enabled` (issue
    athenaeum#1200): T1 (a harmless reject-or-pass-up screen with no write
    authority) and T2 (which can auto-apply a safe-class merge into the wiki
    with NO human review, via ``merge_resolution.resolve_merge(...,
    auto_applied=True)``) used to share one flag. This key is T2's OWN,
    independent opt-in — resolved separately from, and NOT implied by,
    :func:`resolve_reasoning_tier_auditing_enabled` (T1's key). A config can
    set either key alone, both, or neither; T1 being on does not turn T2 on,
    and T2 being on does not require T1 (see
    :func:`athenaeum.merge.merge_clusters_to_wiki` — T2's screen call is
    gated by this value directly, exactly as T1's is gated by its own).

    Env ``ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.reasoning_tier_t2_auto_apply_enabled`` > default ``False``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231). **Default OFF regardless of
    the T1 key's value (issue athenaeum#1200 AC3)** — an operator who already
    has ``reasoning_tier_auditing_enabled: true`` in a live config does NOT
    get T2 auto-apply for free; it must be armed explicitly. Non-bool yaml
    values and unrecognized env strings log a warning and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reasoning_tier_t2_auto_apply_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_reasoning_tier_any_screen_enabled(config: dict[str, Any] | None) -> bool:
    """Whether EITHER reasoning-tier screen is armed (issue athenaeum#1200).

    ``resolve_reasoning_tier_auditing_enabled(config) or
    resolve_reasoning_tier_t2_auto_apply_enabled(config)`` — the calibration
    display surface (``athenaeum calibration summary``, the
    ``calibration_summary`` / ``review_audit_item`` MCP tools) uses this
    rather than the T1 key alone, so a (T1 off, T2 on) config — unusual, but
    not forbidden — still shows T2's sampled audit items instead of a
    misleading "tier auditing not enabled" that would hide an ACTIVELY
    auto-applying tier from the one loop meant to catch it being wrong.
    """
    return resolve_reasoning_tier_auditing_enabled(
        config
    ) or resolve_reasoning_tier_t2_auto_apply_enabled(config)


# ---------------------------------------------------------------------------
# Stale-page review queue + bounded nightly re-audit (issue athenaeum#1630)
# ---------------------------------------------------------------------------

#: Default staleness age, in days, for :func:`resolve_audit_stale_after_days`.
DEFAULT_AUDIT_STALE_AFTER_DAYS = 90

#: Default share of :func:`resolve_spend_max_usd_per_day` the nightly drain
#: (issue athenaeum#1630) may spend, for :func:`resolve_audit_nightly_spend_share`.
DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE = 0.5


def resolve_audit_stale_after_days(config: dict[str, Any] | None) -> int:
    """Resolve the stale-page age threshold, in days (issue athenaeum#1630).

    A page whose ``last_audited`` is missing, or older than this many days,
    is stale (see :mod:`athenaeum.audit_queue`). NOT opt-in — always
    resolves to a usable value (:data:`DEFAULT_AUDIT_STALE_AFTER_DAYS` when
    unset), mirroring :func:`resolve_spend_warning_threshold_pct`'s "always
    resolves" shape rather than the ceilings' "unset means off" shape,
    because the stale-page REPORT itself is always on (only the nightly
    drain phase is opt-in — see :func:`resolve_audit_nightly_max_pages`).
    Precedence: ``ATHENAEUM_AUDIT_STALE_AFTER_DAYS`` env > ``audit.stale_after_days``
    yaml > ``90``. A ``bool`` / non-int / ``<= 0`` value (env or yaml) falls
    through to the default — a zero/negative age would mark every page
    stale unconditionally.
    """
    value = _env_number("ATHENAEUM_AUDIT_STALE_AFTER_DAYS", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("stale_after_days")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_AUDIT_STALE_AFTER_DAYS


#: Default date-fill mode for :func:`resolve_audit_date_fill` (issue athenaeum#1667
#: Decision 1, option A): only a stated role/event/effective date may fill
#: ``valid_from``/``valid_until``; contact/ingestion metadata is excluded
#: in code (see :func:`athenaeum.audit._excluded_date_values`). ``off`` is
#: the documented fallback (option B): date filling is disabled entirely.
DEFAULT_AUDIT_DATE_FILL = "constrained"


def resolve_audit_date_fill(config: dict[str, Any] | None) -> str:
    """Resolve the audit date-fill mode (issue athenaeum#1667 Decision 1).

    Precedence: ``ATHENAEUM_AUDIT_DATE_FILL`` env > ``audit.date_fill`` yaml
    > ``"constrained"``. Only ``"constrained"`` and ``"off"`` are valid
    values (case-insensitive); anything else -- malformed env override,
    unrecognised yaml value, missing config -- falls back to
    :data:`DEFAULT_AUDIT_DATE_FILL`, the safer default that still routes
    every fill through :func:`athenaeum.audit._excluded_date_values`
    rather than silently accepting every model-proposed date.
    """
    env = os.environ.get("ATHENAEUM_AUDIT_DATE_FILL")
    if isinstance(env, str) and env.strip().lower() in ("constrained", "off"):
        return env.strip().lower()
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("date_fill")
            if isinstance(raw, str) and raw.strip().lower() in ("constrained", "off"):
                return raw.strip().lower()
    return DEFAULT_AUDIT_DATE_FILL


#: Default decay horizon, in days, for a page the audit pass classifies
#: into one of the operator-named transitory classes (issue athenaeum#1713 —
#: decision recorded on athenaeum#1626, 2026-09-16: an incident record, a
#: deployment-status page, an operational source note, or a reference page
#: mirroring a GitHub issue) whose own body states no end date. Used as the
#: horizon added to the page's ``last_audited`` date to produce
#: ``valid_until`` — see :func:`athenaeum.audit._apply_transitory_class`.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_audit_transitory_horizon_days`)
#: — 90 days is this issue's own recommendation: long enough that a
#: normal-cadence status/source page is still current when read, short
#: enough that it visibly decays within a quarter.
DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS = 90


def resolve_audit_transitory_horizon_days(config: dict[str, Any] | None) -> int:
    """Resolve the transitory-class default decay horizon, in days (issue athenaeum#1713).

    Precedence: ``ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS`` env >
    ``audit.transitory_horizon_days`` yaml > :data:`DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS`
    — mirrors :func:`resolve_audit_date_fill`'s precedence shape, placed
    alongside it per this issue's own plan. A non-positive, non-numeric, or
    ``bool`` override (env or yaml) falls back to the default rather than
    producing a zero-or-negative (or immediately-expired) window.
    """
    env_value = _env_number("ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS", int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("transitory_horizon_days")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS


#: Default decay horizon, in days, for a ``bucket: daily`` page whose own
#: frontmatter declares no ``valid_until`` (issue athenaeum#1840). One day is
#: the literal meaning of the bucket name — a daily-churn page written today
#: is still current tomorrow and no longer current the day after.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_decay_horizon_days`).
DEFAULT_DECAY_DAILY_HORIZON_DAYS = 1

#: Default decay horizon, in days, for a ``bucket: weekly`` page whose own
#: frontmatter declares no ``valid_until`` (issue athenaeum#1840). Seven days,
#: for the same reason the daily default is one.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_decay_horizon_days`).
DEFAULT_DECAY_WEEKLY_HORIZON_DAYS = 7


def resolve_decay_horizon_days(bucket: str, config: dict[str, Any] | None = None) -> int:
    """Resolve the decay horizon, in days, for a memory *bucket* (issue athenaeum#1840).

    Precedence per bucket, mirroring
    :func:`resolve_audit_transitory_horizon_days` exactly — env > yaml >
    code default:

    - ``daily``  => ``ATHENAEUM_DECAY_DAILY_HORIZON_DAYS`` env >
      ``decay.daily_horizon_days`` yaml > :data:`DEFAULT_DECAY_DAILY_HORIZON_DAYS`
    - ``weekly`` => ``ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS`` env >
      ``decay.weekly_horizon_days`` yaml > :data:`DEFAULT_DECAY_WEEKLY_HORIZON_DAYS`

    Every OTHER value — ``durable``, the unset ``""``, or anything outside
    :data:`athenaeum.models.MEMORY_BUCKETS` — resolves to ``0``, which callers
    read as "this bucket has NO horizon; derive no ``valid_until`` at all".
    ``durable`` is the load-bearing case: a durable page must never acquire a
    derived expiry, so there is deliberately no ``decay.durable_horizon_days``
    knob for an operator to set one with.

    A non-positive, non-numeric, or ``bool`` override (env or yaml) falls back
    to the default rather than producing a zero-or-negative (i.e.
    immediately-expired) window — same posture as
    :func:`resolve_audit_transitory_horizon_days`, and the reason this
    resolver can never turn a live page into an already-expired one by
    accident.

    ``bucket``-first signature: the bucket is the knob SELECTOR (which of the
    two horizon families to resolve), not a value read out of *config*.
    """
    if bucket == "daily":
        return _resolve_decay_horizon_knob(
            config, "daily_horizon_days", "ATHENAEUM_DECAY_DAILY_HORIZON_DAYS",
            DEFAULT_DECAY_DAILY_HORIZON_DAYS,
        )
    if bucket == "weekly":
        return _resolve_decay_horizon_knob(
            config, "weekly_horizon_days", "ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS",
            DEFAULT_DECAY_WEEKLY_HORIZON_DAYS,
        )
    return 0


def _resolve_decay_horizon_knob(
    config: dict[str, Any] | None, yaml_key: str, env_var: str, default: int
) -> int:
    """One bucket's ``decay.<yaml_key>`` knob: env > yaml > *default*.

    Factored out so :func:`resolve_decay_horizon_days`' two branches cannot
    drift apart in precedence or in malformed-value posture.
    """
    env_value = _env_number(env_var, int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("decay")
        if isinstance(cfg, dict):
            raw = cfg.get(yaml_key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return default


def resolve_audit_nightly_max_pages(config: dict[str, Any] | None) -> int | None:
    """Resolve the nightly re-audit drain's per-run page cap (issue athenaeum#1630).

    Strictly opt-in, like the subscription token ceilings this module resolves
    (:func:`_resolve_optional_positive_number`; the API dollar limits are the
    exception, they ship defaults): unset means ``None``, and
    :func:`athenaeum.audit_queue.run_nightly_drain` treats ``None`` as "the
    phase does not run at all" — the librarian's nightly re-audit phase
    (``athenaeum.librarian._run_audit_nightly_drain_phase``) is OFF by
    default and only wires in once an operator sets this key. Precedence:
    ``ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES`` env > ``audit.nightly_max_pages``
    yaml > ``None`` (disabled).
    """
    return _resolve_optional_positive_number(
        config,
        "audit",
        "nightly_max_pages",
        "ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES",
        cast=int,
    )


def resolve_audit_nightly_spend_share(config: dict[str, Any] | None) -> float:
    """Resolve the nightly drain's share of the daily spend ceiling (athenaeum#1630).

    The fraction of :func:`resolve_spend_max_usd_per_day` the nightly
    re-audit drain (issue athenaeum#1630) may spend before it stops
    submitting further pages this run and records the remainder of its
    page window as skipped for budget — see
    :func:`athenaeum.audit_queue.run_nightly_drain`. This knob NEVER changes
    the underlying daily USD ceiling itself, via yaml or otherwise (out of
    scope for athenaeum#1630); it only narrows how much of that
    ceiling the nightly drain, specifically, may claim on top of whatever
    else has already spent today. The daily ceiling now ships a default
    (20 US dollars while the spend ledger is on), so this share applies on a
    default install too. Only when the daily limit is switched off (``null`` /
    ``none``, or the ledger is off so the default is skipped) does this knob
    do nothing — the drain is then bounded only by
    :func:`resolve_audit_nightly_max_pages`. NOT opt-in itself — always
    resolves to a usable fraction (:data:`DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE`
    when unset). Precedence: ``ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE`` env >
    ``audit.nightly_spend_share`` yaml > ``0.5``. A ``bool`` / non-numeric /
    value outside ``(0, 1]`` (env or yaml) falls through to the default.
    """
    value = _env_number("ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE", float)
    if value is not None and 0.0 < value <= 1.0:
        return value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("nightly_spend_share")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and 0.0 < value <= 1.0:
                    return value
    return DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE


def resolve_audit_on_touch_freshness_hours(config: dict[str, Any] | None) -> float:
    """Resolve the audit-on-touch freshness window in hours (issue athenaeum#1627).

    A page whose ``last_audited`` falls inside this window of "now" is
    skipped by :func:`athenaeum.audit_on_touch.audit_on_touch` (counted
    ``audit_on_touch.skipped_fresh``) rather than re-audited before the
    librarian touches it again — the plan's "a page touched repeatedly in
    one run is audited once" rule, generalized to any window an operator
    configures, not just a single run.

    Precedence: ``ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS`` env > yaml
    ``librarian.audit_on_touch_freshness_hours`` > the issue's suggested
    default, ``24.0``. A non-positive value (env or yaml) falls through to
    the default — mirrors :func:`_resolve_positive_int_knob`'s "cannot
    silently disable the guardrail" reasoning: a zero/negative window would
    make every touch re-audit, defeating the freshness gate this knob
    configures. No seed in ``_DEFAULTS`` (issue athenaeum#231). This default
    (``24.0``) intentionally mirrors :data:`athenaeum.audit_on_touch.
    DEFAULT_FRESHNESS_HOURS` — kept as a separate literal rather than an
    import since this module (L2) may not import that one (L4, issue
    athenaeum#1280 layering).
    """
    default = 24.0

    value = _env_number("ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS", float)
    if value is not None and value > 0:
        return value

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("audit_on_touch_freshness_hours")
            if raw is not None and not isinstance(raw, bool):
                try:
                    yaml_value = float(raw)
                except (TypeError, ValueError):
                    return default
                if yaml_value > 0:
                    return yaml_value
    return default
