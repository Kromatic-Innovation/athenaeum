# SPDX-License-Identifier: Apache-2.0
"""Settings for field corrections, the shape-rule engine and the proposal drafters (tier 1).

The resolvers for field corrections (``librarian.corrections.*``), the
shape-rule engine (``librarian.shape_rules.*``), rule proposals
(``librarian.rule_proposals.*``), signal mining
(``librarian.signal_mining.*``), dimension proposals
(``librarian.dimension_proposals.*``), the auto-apply-threshold proposals
(``librarian.auto_apply_proposals.*``) and the tier-movement proposals
(``librarian.tier_movement_*``), moved out of :mod:`athenaeum.config`
(athenaeum#3338). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_corrections_fields`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timezone
from typing import Any

from athenaeum.config_core import _env_number, _resolve_positive_int_knob
from athenaeum.env_flags import env_bool

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Field corrections (issue athenaeum#797, docs/design/field-corrections.md §10.3)
# ---------------------------------------------------------------------------
#
# Every key lives under ``librarian.corrections``. The two structural
# (dict-shaped) keys below — ``fields`` and ``schema_slots`` — follow
# ``resolve_storage_mapping``'s precedent: no ``ATHENAEUM_*`` env override
# (a dict has no single scalar env encoding), EMPTY by default. The scalar
# bound resolvers further down follow ``resolve_delta_max_affected_clusters``'s
# precedent: each resolver's own named env var (see its docstring) wins
# over yaml, which wins over the code default.


def resolve_corrections_fields(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve ``librarian.corrections.fields`` — the attribute allowlist
    that bounds what a correction may write CHEAPLY at tier 0
    (`docs/design/field-corrections.md` §6.3).

    Maps an attribute name to ``{"shape": "scalar"|"list", "writers":
    [...], "monotone": bool}``. **Empty by default** (§10.3) — with no
    config, no attribute is allowlisted, so every correction takes the
    reasoning-tier fallthrough (§8) and nothing is written cheaply. A fresh
    deployment cannot have its wiki written by a mechanical writer until an
    operator opts in per-attribute. Malformed entries (non-string attribute
    name, non-dict definition) are dropped defensively rather than raised —
    a config typo degrades to "this attribute reasons instead of writing
    cheaply," never a crash.
    """
    if not isinstance(config, dict):
        return {}
    librarian_cfg = config.get("librarian") or {}
    if not isinstance(librarian_cfg, dict):
        return {}
    corrections_cfg = librarian_cfg.get("corrections")
    if not isinstance(corrections_cfg, dict):
        return {}
    raw = corrections_cfg.get("fields")
    if not isinstance(raw, dict):
        return {}
    fields: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        fields[name.strip()] = definition
    return fields


def resolve_corrections_schema_slots(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve ``librarian.corrections.schema_slots`` — the §7.2 schema-
    evolution table (`docs/design/field-corrections.md` §7.2) for attributes that
    ARE on the :func:`resolve_corrections_fields` allowlist but that the
    deployment's schema has no dedicated slot for.

    Maps an attribute name to one of three shapes deciding which §7.2
    disposition an allowlisted-but-slot-less attribute takes:

    - ``{"alias_of": "<other-field>"}`` — a slot exists under a different
      name; the write is transparently redirected there.
    - ``{"propose_amendment": true}`` — no slot, and the deployment wants a
      human-decision schema-amendment proposal (``held-schema-proposal``,
      recorded on `_pending_questions.md`).
    - ``{"prose": true}`` — no slot, one-off; recorded as body prose on the
      entity (``recorded-as-prose``).

    An allowlisted attribute with NO entry here writes directly as ordinary
    frontmatter (schemas.py's per-type models already tolerate unknown keys
    via ``extra="allow"``, the same mechanism source-handle keys use) — §7.2
    only fires when the deployment explicitly asks for non-default routing.
    Empty by default: a deployment opts in per attribute.
    """
    if not isinstance(config, dict):
        return {}
    librarian_cfg = config.get("librarian") or {}
    if not isinstance(librarian_cfg, dict):
        return {}
    corrections_cfg = librarian_cfg.get("corrections")
    if not isinstance(corrections_cfg, dict):
        return {}
    raw = corrections_cfg.get("schema_slots")
    if not isinstance(raw, dict):
        return {}
    slots: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        slots[name.strip()] = definition
    return slots


def _resolve_corrections_int(
    config: dict[str, Any] | None,
    env_var: str,
    section: str,
    subsection: str,
    yaml_key: str,
    default: int,
) -> int:
    """Shared body for the four §10.2 integer volume bounds below.

    ``section``/``subsection`` are always ``"librarian"``/``"corrections"``
    in practice — passed as explicit literal arguments (not hard-coded in
    this helper's own body) so that
    ``tests/test_config_resolver_parity_generic.py``'s static discovery
    (which walks string-literal call arguments AT EACH RESOLVER'S OWN CALL
    SITE, in source order) sees the full ``env_var`` -> ``librarian`` ->
    ``corrections`` -> ``<key>`` chain from a single call, in the correct
    parent-to-leaf order — a three-level nesting the generic sentinel
    battery cannot otherwise synthesize from a delegated helper's own body.
    """
    value = _env_number(env_var, int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        section_cfg = config.get(section) or {}
        if isinstance(section_cfg, dict):
            subsection_cfg = section_cfg.get(subsection)
            if isinstance(subsection_cfg, dict):
                raw = subsection_cfg.get(yaml_key)
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_corrections_max_records_per_batch(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_records_per_batch`` (default 5,000).

    Caps how many records :func:`athenaeum.corrections.run_correction_phase`
    reads out of a single correction batch file in one pass; the remainder
    is carried over to a later run rather than processed in the same pass.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_BATCH",
        "librarian",
        "corrections",
        "max_records_per_batch",
        5000,
    )


def resolve_corrections_max_records_per_run(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_records_per_run`` (default 50,000).

    Caps how many correction records :func:`athenaeum.corrections.run_correction_phase`
    applies across ALL batch files in one run; once the cap is hit, every
    remaining batch is left untouched and carried over to the next run.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_RUN",
        "librarian",
        "corrections",
        "max_records_per_run",
        50000,
    )


def resolve_corrections_retry_days(config: dict[str, Any] | None) -> int:
    """§8.2 ``librarian.corrections.retry_days`` (default 30, issue athenaeum#1988).

    How long a parked ``email-handle-no-match`` correction
    (`athenaeum.corrections.run_correction_phase`'s parked-corrections store)
    is retried before it falls through to the ordinary §8.1 handoff.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_RETRY_DAYS",
        "librarian",
        "corrections",
        "retry_days",
        30,
    )


def resolve_corrections_max_batch_bytes(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_batch_bytes`` (default 32 MiB).

    Caps the on-disk size of a single correction batch file
    :func:`athenaeum.corrections.run_correction_phase` will process in one
    pass; an oversize batch is carried over rather than read in full.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_BATCH_BYTES",
        "librarian",
        "corrections",
        "max_batch_bytes",
        32 * 1024 * 1024,
    )


def resolve_corrections_max_escalations_per_run(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_escalations_per_run`` (default 50).

    Caps how many correction conflicts the librarian's escalation phase may
    push onto ``_pending_questions.md`` in a single run, tracked per
    (submitter, field) so the operator sees which target tripped the flood
    guard rather than an undifferentiated count.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_ESCALATIONS_PER_RUN",
        "librarian",
        "corrections",
        "max_escalations_per_run",
        50,
    )


def resolve_corrections_runtime_share(config: dict[str, Any] | None) -> float:
    """§10.2 ``librarian.corrections.runtime_share`` (default 0.05).

    Mirrors :func:`athenaeum.run_settings.librarian_entity_runtime_share`'s
    coercion rules: only ``0 < share < 1`` reserves anything; a bool
    (int-subclass guard), non-numeric, or out-of-range value falls back to
    the default rather than disabling the reserve — unlike the entity
    share, an operator who sets this key at all almost certainly wants SOME
    reserve, so a malformed value should not silently zero it out.
    """
    default = 0.05

    def _coerce(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else None

    env = os.environ.get("ATHENAEUM_CORRECTIONS_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian") or {}
        if isinstance(librarian_cfg, dict):
            corrections_cfg = librarian_cfg.get("corrections")
            if isinstance(corrections_cfg, dict):
                resolved = _coerce(corrections_cfg.get("runtime_share"))
                if resolved is not None:
                    return resolved
    return default


# ---------------------------------------------------------------------------
# Shape-rule engine (issue athenaeum#901, docs/design/field-corrections.md)
# ---------------------------------------------------------------------------
#
# The shape-rule engine compiles recognized foreign record shapes into
# `docs/design/field-corrections.md`-conformant correction batches (`emit`) or
# leaves them for the reasoning tiers (`fallthrough`). It runs in the same
# deterministic phase slot as the field-correction fast path above, and its
# per-run volume bound deliberately MIRRORS `librarian.corrections.
# max_records_per_run` / `runtime_share` (same key names, own
# `librarian.shape_rules` namespace) rather than sharing the corrections
# budget outright — the two phases cost different things (rule matching vs.
# applying an already-compiled batch) and a shared cap would let one starve
# the other silently.


def resolve_shape_rules_max_records_per_run(config: dict[str, Any] | None) -> int:
    """``librarian.shape_rules.max_records_per_run`` (default 50,000).

    Run-level cap on candidate raw files the engine evaluates against rules
    in one run. Mirrors ``librarian.corrections.max_records_per_run``
    (§10.2) — once the cap is hit, remaining candidates are left untouched
    for the next run (never dropped, never partially processed).
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SHAPE_RULES_MAX_RECORDS_PER_RUN",
        "librarian",
        "shape_rules",
        "max_records_per_run",
        50000,
    )


def resolve_shape_rules_log_no_match(config: dict[str, Any] | None) -> bool:
    """``librarian.shape_rules.log_no_match`` (default False). DEFAULT OFF.

    Issue athenaeum#1274: whether the shape-rules pass writes a per-record
    ``disposition: "no-match"`` row to ``wiki/_shape_rule_dispositions.jsonl``
    for every candidate no rule claimed. On a real deployment those rows were
    99.8% of a 341 MB ledger (1,485,942 of 1,488,689 rows over 9 days) --
    a negative result, regenerated on every nightly pass and re-derivable at
    any time by re-running the phase, sitting inside a git repo whose stated
    value is being small and diffable.

    **Default OFF is safe only because the sole consumer is also off by
    default.** ``no-match`` rows carry ``tier: None``, which is exactly what
    :func:`athenaeum.rule_proposals._grouped_deferred_rows` reads for
    athenaeum#905's shape-frequency detector -- so these rows are NOT inert.
    But that detector is reached only through
    ``librarian._run_rule_proposal_phase``, itself gated on
    :func:`resolve_rule_proposals_enabled` (also default False), which
    returns before any disposition-ledger read when off. With both at their
    defaults, suppressing the write loses nothing.

    **An operator turning on ``librarian.rule_proposals.enabled`` must turn
    this on too**, and must then wait
    :func:`resolve_rule_proposals_window_days` (default 30 days) for the
    detector to accumulate enough history to propose anything -- the ledger
    holds no ``no-match`` history from the period this was off. That coupling
    is deliberately NOT expressed as a derived default: every resolver in
    this module resolves to a literal, and a config value whose default is
    another config value would make "enable detection" quietly mean "wait a
    month" with nothing in config to show for it.

    Mirrors :func:`resolve_rule_proposals_enabled`'s shape: env
    ``ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.shape_rules.log_no_match`` > default
    ``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            sr_cfg = librarian_cfg.get("shape_rules")
            if isinstance(sr_cfg, dict):
                raw = sr_cfg.get("log_no_match")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_shape_rules_dispositions_retention_days(config: dict[str, Any] | None) -> int:
    """``librarian.shape_rules.dispositions_retention_days`` (default 30).

    How many days of ``wiki/_shape_rule_dispositions.jsonl`` rows
    :func:`athenaeum.rules.prune_shape_rule_dispositions` keeps at the tail of
    every shape-rules phase -- the ledger's retention policy, and what gives
    it a bounded steady state instead of monotonic growth.

    Issue athenaeum#1274 split this out of
    :func:`resolve_rule_proposals_window_days`, which athenaeum#1229 had
    doing double duty. Those are two different questions: ``window_days`` is
    a READ window (how far back the athenaeum#905 detector counts), this is a
    RETENTION policy (how much history the file physically carries). Coupled,
    narrowing the detector's window silently deleted ledger history, and an
    operator who disabled ``librarian.rule_proposals`` outright still had
    retention governed by a key belonging to a phase they had turned off.
    The default matches athenaeum#1229's effective behaviour (``window_days``
    also defaults to 30), so this split is a no-op for existing deployments.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SHAPE_RULES_DISPOSITIONS_RETENTION_DAYS",
        "librarian",
        "shape_rules",
        "dispositions_retention_days",
        30,
    )


def resolve_shape_rules_runtime_share(config: dict[str, Any] | None) -> float:
    """``librarian.shape_rules.runtime_share`` (default 0.05).

    Fraction of ``librarian.max_runtime`` the shape-rule phase may spend,
    mirroring :func:`resolve_corrections_runtime_share`'s mechanism exactly
    (own env var, own yaml key, same coercion rules: only ``0 < share < 1``
    reserves anything).
    """
    default = 0.05

    def _coerce(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else None

    env = os.environ.get("ATHENAEUM_SHAPE_RULES_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian") or {}
        if isinstance(librarian_cfg, dict):
            shape_rules_cfg = librarian_cfg.get("shape_rules")
            if isinstance(shape_rules_cfg, dict):
                resolved = _coerce(shape_rules_cfg.get("runtime_share"))
                if resolved is not None:
                    return resolved
    return default


def resolve_rule_proposals_threshold(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.threshold`` (default 50).

    Issue athenaeum#905 AC1/AC2, respecified by issue athenaeum#1229 part 2: the
    count of DISTINCT RECORDS (by ``source_ref``, never disposition ROWS --
    see :func:`athenaeum.rule_proposals._distinct_record_count`, the single
    function that makes this concrete) -- grouped by ``(source,
    key_fingerprint)``, restricted to rows the shape-rules pass deferred to
    the reasoning ladder (``tier is None`` in
    ``_shape_rule_dispositions.jsonl``; see :mod:`athenaeum.rule_proposals`)
    -- that must be crossed within :func:`resolve_rule_proposals_window_days`
    before the librarian drafts a candidate rule for that shape.

    Counting rows instead of records is a real, ~9.5x-consequential
    difference in practice: before the ledger deduped re-evaluations at
    write time (issue athenaeum#1229 part 1), a handful of records
    re-evaluated on every nightly run alone crossed a threshold of 50 by
    row count while their DISTINCT record count stayed far below it (57 of
    66 shapes crossed by row count vs. 6 by distinct record on the
    deployment that motivated athenaeum#1229). This docstring's "record count"
    was always the intent; :mod:`athenaeum.rule_proposals` now measures it,
    not rows.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_THRESHOLD",
        "librarian",
        "rule_proposals",
        "threshold",
        50,
    )


def resolve_rule_proposals_window_days(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.window_days`` (default 30).

    Issue athenaeum#905's "configurable window": the detector only counts
    ``_shape_rule_dispositions.jsonl`` rows whose ``at`` timestamp falls
    within this many days of "now".
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_WINDOW_DAYS",
        "librarian",
        "rule_proposals",
        "window_days",
        30,
    )


def resolve_rule_proposals_exemplar_count(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.exemplar_count`` (default 5).

    Issue athenaeum#905 AC2's "K exemplars" -- how many readable raw records
    of a detected shape are embedded in the one drafting call.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_EXEMPLAR_COUNT",
        "librarian",
        "rule_proposals",
        "exemplar_count",
        5,
    )


#: What :func:`resolve_rule_proposals_max_usd` returns for a value that is set
#: but unusable. It is below zero, so it can never be read as "no ceiling".
RULE_PROPOSALS_MAX_USD_UNUSABLE = -1.0


def _rule_proposals_value(
    config: dict[str, Any] | None, section: str, subsection: str, key: str
) -> Any:
    """The raw yaml value of ``<section>.<subsection>.<key>``, or ``None``.

    The path is passed whole so the generic resolver-parity test can read it at
    each call site, as with :func:`_resolve_corrections_int`.
    """
    node: Any = config
    for part in (section, subsection, key):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def resolve_rule_proposals_max_usd(config: dict[str, Any] | None) -> float | None:
    """``librarian.rule_proposals.max_usd`` (default: unset, no ceiling of its own).

    A dollar ceiling on what rule proposals have spent. Before each drafting
    call the recorded ``rule_proposals`` spend, plus this run's own, plus an
    upper estimate of the call, is compared with it; when the sum passes the
    ceiling no call is made and the shape waits for a later run. The counted
    spend is every ``rule_proposals`` record in the spend ledger, or those from
    ``librarian.rule_proposals.max_usd_since`` on. It is priced from the
    recorded tokens at the current rates. ``spend.max_usd_per_run`` and
    ``spend.max_usd_per_day`` still apply on top.

    No call is made when the ledger cannot be read or written (or is turned
    off), or the model has no price. The estimate counts the full prompt, the
    whole ``max_tokens`` budget and every retry, so it is far above a normal
    call's cost: a ceiling below one estimate allows no call at all. Like the
    other dollar limits it bounds metered API dollars only; the ``claude-cli``
    subscription provider bills none, so it is not limited by this.

    Env ``ATHENAEUM_RULE_PROPOSALS_MAX_USD`` > yaml. ``none`` or ``null`` (or a
    yaml ``null``) means no ceiling, and ``0`` allows no call. Any other value
    that is not a finite number of zero or more (:data:`RULE_PROPOSALS_MAX_USD_UNUSABLE`)
    also allows no call, so a typo never removes the ceiling.
    """
    raw: Any = os.environ.get("ATHENAEUM_RULE_PROPOSALS_MAX_USD")
    if raw is None or not raw.strip():
        raw = _rule_proposals_value(config, "librarian", "rule_proposals", "max_usd")
    if raw is None or (isinstance(raw, str) and raw.strip().lower() in ("none", "null")):
        return None
    if not isinstance(raw, bool):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            pass
        else:
            if math.isfinite(value) and value >= 0:
                return value
    return RULE_PROPOSALS_MAX_USD_UNUSABLE


def resolve_rule_proposals_max_usd_since(
    config: dict[str, Any] | None,
) -> datetime | None:
    """``librarian.rule_proposals.max_usd_since`` (default: unset).

    The ISO date or date-time (UTC when it names no zone) from which spend
    counts against ``librarian.rule_proposals.max_usd``. Unset counts all
    recorded ``rule_proposals`` spend, which is everything since the feature was
    first switched on. Env ``ATHENAEUM_RULE_PROPOSALS_MAX_USD_SINCE`` > yaml.
    A value that is not a date logs a warning and counts all recorded spend, the
    stricter reading.
    """
    raw: Any = os.environ.get("ATHENAEUM_RULE_PROPOSALS_MAX_USD_SINCE")
    if raw is None or not raw.strip():
        raw = _rule_proposals_value(config, "librarian", "rule_proposals", "max_usd_since")
    if raw is None:
        return None
    try:
        # ``str`` also covers the date objects yaml builds from a bare date.
        value = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        log.warning(
            "librarian.rule_proposals.max_usd_since=%r is not an ISO date; "
            "counting all recorded rule_proposals spend",
            raw,
        )
        return datetime.min.replace(tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def resolve_rule_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.rule_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#1063: gates the wiring of
    :func:`athenaeum.rule_proposals.run_rule_proposal_detection` into the
    nightly ``athenaeum run`` loop (``librarian._run_rule_proposal_phase``).
    With this off (the default), the phase returns immediately -- zero LLM
    calls, no client constructed, no disposition-ledger read.

    Mirrors :func:`resolve_verdict_ledger_enabled`'s shape: env
    ``ATHENAEUM_RULE_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.rule_proposals.enabled`` > default
    ``False``. Default OFF is deliberate: this wiring adds a NEW unattended
    language-model call to the nightly run -- real recurring spend an
    operator must opt into rather than discover behind a detector issue (see
    athenaeum#1063's own text). Set ``librarian.rule_proposals.enabled: true``
    (or the env var) to turn it on. Non-bool yaml values and unrecognized env strings log a warning
    and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_RULE_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            rp_cfg = librarian_cfg.get("rule_proposals")
            if isinstance(rp_cfg, dict):
                raw = rp_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_signal_mining_threshold(config: dict[str, Any] | None) -> int:
    """``librarian.signal_mining.threshold`` (default 5).

    Issue athenaeum#719 AC1: the self-tuning loop's shape-mining pass groups
    the verdict ledger's ``underdetermined`` entries by typed shape (missing
    dimensions + memory class + scope pattern — see
    :mod:`athenaeum.signal_mining`). A shape recurring across at least this
    many DISTINCT pairs within :func:`resolve_signal_mining_window_days` is
    the trigger for a dimension proposal. Deliberately a small default: the
    loop's own convergence-reporting AC requires this to be low enough that
    real recurrence is visible quickly, not tuned only after a huge backlog
    accumulates.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SIGNAL_MINING_THRESHOLD",
        "librarian",
        "signal_mining",
        "threshold",
        5,
    )


def resolve_signal_mining_window_days(config: dict[str, Any] | None) -> int:
    """``librarian.signal_mining.window_days`` (default 30).

    Issue athenaeum#719 AC1's "configurable window": the shape-mining pass
    only counts verdict-ledger entries whose ``at`` timestamp falls within
    this many days of "now".
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SIGNAL_MINING_WINDOW_DAYS",
        "librarian",
        "signal_mining",
        "window_days",
        30,
    )


def resolve_signal_mining_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.signal_mining.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#719's self-tuning loop (mining -> dimension proposals ->
    ratification -> convergence reporting): with this off, the nightly
    librarian's mining phase is not invoked at all and nothing about an
    existing deployment's behavior changes. Mirrors
    :func:`resolve_verdict_ledger_enabled`'s shape exactly: env
    ``ATHENAEUM_SIGNAL_MINING_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.signal_mining.enabled`` > default
    ``False``. An operator enables this deliberately, after seeing what the
    loop would have proposed via :func:`resolve_signal_mining_dry_run`.
    """
    env_value = env_bool("ATHENAEUM_SIGNAL_MINING_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("signal_mining")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_signal_mining_dry_run(config: dict[str, Any] | None) -> bool:
    """``librarian.signal_mining.dry_run`` (default True).

    Issue athenaeum#719's wiring AC: "Provide a dry-run mode that lists
    proposals without queueing them." Consulted only when
    :func:`resolve_signal_mining_enabled` is True. Defaulting to True means
    the first time an operator flips the master switch on, the loop lists
    what it would have proposed rather than immediately queueing anything —
    the operator must take a second, explicit step
    (``librarian.signal_mining.dry_run: false``) to let proposals reach the
    queue. Mirrors :func:`resolve_signal_mining_enabled`'s env/yaml/default
    precedence.
    """
    env_value = env_bool("ATHENAEUM_SIGNAL_MINING_DRY_RUN", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("signal_mining")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("dry_run")
                if isinstance(raw, bool):
                    return raw
    return True


def resolve_dimension_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.dimension_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#2015 (athenaeum#719 Plan step 3), wired by athenaeum#3647:
    with this off the signal-mining phase drafts no dimension proposal and
    writes nothing to ``_dimension_proposals.jsonl``. Needs
    ``librarian.signal_mining.enabled`` on as well (signal mining stays the
    master switch). Mirrors :func:`resolve_signal_mining_enabled`'s shape exactly:
    env ``ATHENAEUM_DIMENSION_PROPOSALS_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.dimension_proposals.enabled`` > default ``False``.
    """
    env_value = env_bool("ATHENAEUM_DIMENSION_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("dimension_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_dimension_proposals_dry_run(config: dict[str, Any] | None) -> bool:
    """``librarian.dimension_proposals.dry_run`` (default True).

    Issue athenaeum#2015's dry-run-listing AC (athenaeum#719 Plan step 2's
    remaining half): drafted proposals are computed and reported but never
    appended to ``_dimension_proposals.jsonl`` while this is true; OR'd with the
    run's own dry run and ``librarian.signal_mining.dry_run`` (athenaeum#3647).
    Consulted only when :func:`resolve_dimension_proposals_enabled` is True. Mirrors
    :func:`resolve_signal_mining_dry_run`'s env/yaml/default precedence.
    """
    env_value = env_bool("ATHENAEUM_DIMENSION_PROPOSALS_DRY_RUN", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("dimension_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("dry_run")
                if isinstance(raw, bool):
                    return raw
    return True


def resolve_auto_apply_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.auto_apply_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#3647: the switch for the auto-apply-threshold drafter and
    the attribution-threshold drafter that the nightly
    ``auto_apply_proposals`` phase runs. Needs ``librarian.signal_mining.enabled``
    on as well (signal mining stays the master switch); with either off, neither
    drafter runs, and the only write is the withdrawal of pending proposals
    drafted under an old evidence rule. Env
    ``ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.auto_apply_proposals.enabled`` >
    default ``False``.
    """
    env_value = env_bool("ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("auto_apply_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def _resolve_nested_rate(
    config: dict[str, Any] | None,
    *,
    env_var: str,
    section: str,
    subsection: str,
    yaml_key: str,
    default: float,
) -> float:
    """Shared body for a TWO-level-nested ``<section>.<subsection>.<yaml_key>``
    rate knob -- the float equivalent of :func:`_resolve_corrections_int`'s
    nesting, for a ``[0.0, 1.0]``-clamped value rather than a positive int.
    ``section``/``subsection``/``yaml_key`` are always passed as explicit
    literal arguments AT EACH CALLER'S OWN CALL SITE (mirroring
    :func:`_resolve_corrections_int`'s own docstring rationale exactly) so
    ``tests/test_config_resolver_parity_generic.py``'s static discovery
    sees the full chain in the correct parent-to-leaf order from a single
    call, rather than only the leaf (with the parent/section literals
    hidden inside this helper's own body, where discovery still finds them
    but in the wrong order).
    """

    def _clamp(value: float) -> float:
        return max(0.0, min(1.0, value))

    value = _env_number(env_var, float)
    if value is not None:
        return _clamp(value)
    if isinstance(config, dict):
        section_cfg = config.get(section)
        if isinstance(section_cfg, dict):
            subsection_cfg = section_cfg.get(subsection)
            if isinstance(subsection_cfg, dict):
                raw = subsection_cfg.get(yaml_key)
                if raw is not None and not isinstance(raw, bool):
                    try:
                        return _clamp(float(raw))
                    except (TypeError, ValueError):
                        pass
    return default


def resolve_auto_apply_proposals_widen_step(config: dict[str, Any] | None) -> float:
    """``librarian.auto_apply_proposals.widen_step`` (default 0.05).

    Issue athenaeum#2018 (athenaeum#719 Plan step 6): how far a single
    auto-apply-threshold proposal widens (LOWERS) the resolver action's
    current :func:`athenaeum.resolutions.resolve_auto_apply_threshold_for`
    floor. Deliberately small and additive, never multiplicative: a single
    approved proposal moves the floor one conservative step, and the next
    detection pass proposes the next step if the evidence still supports it.
    Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_nested_rate(
        config,
        env_var="ATHENAEUM_AUTO_APPLY_PROPOSALS_WIDEN_STEP",
        section="librarian",
        subsection="auto_apply_proposals",
        yaml_key="widen_step",
        default=0.05,
    )


def resolve_auto_apply_proposals_max_overturn_rate(config: dict[str, Any] | None) -> float:
    """``librarian.auto_apply_proposals.max_overturn_rate`` (default 0.05).

    The highest share of a resolver action's reviewed verdicts that may be
    overturned for a proposal to lower that action's auto-apply floor. Env
    ``ATHENAEUM_AUTO_APPLY_PROPOSALS_MAX_OVERTURN_RATE`` > yaml > default.
    Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_nested_rate(
        config,
        env_var="ATHENAEUM_AUTO_APPLY_PROPOSALS_MAX_OVERTURN_RATE",
        section="librarian",
        subsection="auto_apply_proposals",
        yaml_key="max_overturn_rate",
        default=0.05,
    )


def resolve_auto_apply_proposals_min_reviewed(config: dict[str, Any] | None) -> int:
    """``librarian.auto_apply_proposals.min_reviewed`` (default 20).

    How many of a resolver action's verdicts from the evidence period must be
    reviewed before a proposal is drafted for it (athenaeum#4376). Env
    ``ATHENAEUM_AUTO_APPLY_PROPOSALS_MIN_REVIEWED`` > yaml > default. A value
    that is not a positive integer is ignored.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_AUTO_APPLY_PROPOSALS_MIN_REVIEWED",
        "librarian",
        "auto_apply_proposals",
        "min_reviewed",
        20,
    )


def resolve_auto_apply_proposals_evidence_days(config: dict[str, Any] | None) -> int:
    """``librarian.auto_apply_proposals.evidence_days`` (default 90).

    Only a resolver action's verdicts sampled in this many past days are
    evidence for a proposal (athenaeum#4376). Env
    ``ATHENAEUM_AUTO_APPLY_PROPOSALS_EVIDENCE_DAYS`` > yaml > default. A value
    that is not a positive integer is ignored.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_AUTO_APPLY_PROPOSALS_EVIDENCE_DAYS",
        "librarian",
        "auto_apply_proposals",
        "evidence_days",
        90,
    )


# ---------------------------------------------------------------------------
# Tier-movement + policy-pack-edit proposals (issue athenaeum#2019, athenaeum#719 Plan step 6)
# ---------------------------------------------------------------------------


def resolve_tier_movement_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the tier-movement proposal drafter's opt-in (issue athenaeum#2019).
    DEFAULT OFF.

    Gates :func:`athenaeum.tier_movement_proposals.run_tier_movement_proposal_drafting`
    entirely — with this off, that function does no I/O at all (not even a
    read of the push-metrics ledgers). athenaeum#719's own DoD requires a
    self-tuning trigger to land dark behind a documented config key the
    operator enables deliberately, mirroring
    :func:`resolve_auto_supersession_enabled`'s shape exactly.

    Precedence: ``ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED`` env
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.tier_movement_proposals_enabled`` > default ``False``. No
    seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("tier_movement_proposals_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_tier_movement_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's usage-window size, in
    days (issue athenaeum#2019).

    The trailing window :func:`athenaeum.usage_report.compute_usage_report`
    is queried over when deciding whether a claim's usage crosses the
    drafter's threshold. Precedence:
    ``ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS`` env > yaml
    ``librarian.tier_movement_window_days`` > ``30``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "tier_movement_window_days",
        "ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS",
        30,
    )


def resolve_tier_movement_pushed_min(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's minimum push count
    (issue athenaeum#2019).

    A claim pushed at least this many times in the window
    (:func:`resolve_tier_movement_window_days`) is a candidate for the
    "referenced at most X times" half of the threshold
    (:func:`resolve_tier_movement_referenced_max`) — both conditions must
    hold. Precedence: ``ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN`` env > yaml
    ``librarian.tier_movement_pushed_min`` > ``5``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "tier_movement_pushed_min",
        "ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN",
        5,
    )


def resolve_tier_movement_referenced_max(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's maximum referenced count
    (issue athenaeum#2019).

    A claim referenced AT MOST this many times (zero, by default — never
    actually used after being pushed) in the window is the "low value"
    half of the threshold. Precedence:
    ``ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX`` env > yaml
    ``librarian.tier_movement_referenced_max`` > ``0``. Unlike
    :func:`_resolve_positive_int_knob`'s siblings, ``0`` is the intended
    default and a valid operator override (an unused-but-pushed claim is
    EXACTLY the ``referenced_count == 0`` case), so this resolver accepts
    any non-negative int rather than rejecting ``<= 0``; a negative or
    non-int value (env or yaml) falls through to the default.
    """
    env = _env_number("ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX", int)
    if env is not None and env >= 0:
        return env
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("tier_movement_referenced_max")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return 0
