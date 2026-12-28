# SPDX-License-Identifier: Apache-2.0
"""Settings for contact attribution (tier 1).

The resolvers for ``librarian.attribution.*``, moved out of
:mod:`athenaeum.config` (athenaeum#3336). Behaviour is unchanged: same keys,
same defaults, same errors. :mod:`athenaeum.config` imports every name here
back, so ``from athenaeum.config import resolve_attribution_mode`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from typing import Any

from athenaeum.config_core import _env_number, logger
from athenaeum.env_flags import env_bool


def resolve_relay_local_prefixes(config: dict[str, Any] | None) -> frozenset[str]:
    """Operator-extended local-part relay/notification prefixes (issue athenaeum#2210).

    Read from ``librarian.attribution.relay_local_prefixes``. Layered onto
    :data:`athenaeum.pii_attribution.BUILTIN_RELAY_LOCAL_PREFIXES` by
    :func:`athenaeum.pii_attribution.build_attribution_context` — this
    resolver returns only the operator's additions, matching every other
    ``resolve_*`` knob's DEFAULT-EMPTY convention (issue athenaeum#231); the
    built-in set is this module's business to merge, not config's.

    Deliberately NOT delegated through a shared per-key helper (unlike most
    of this module's other list-valued resolvers): this function, and its
    two siblings below, each inline the full ``librarian`` ->
    ``attribution`` -> ``<key>`` chain so
    ``tests/test_config_resolver_parity_generic.py`` — which discovers a
    resolver's yaml nesting by scanning ITS OWN source for string literals
    in outer-to-inner order — finds all three literals in the right order.
    A shared helper taking the leaf key as a parameter would discover that
    leaf-key literal at the CALL SITE, ahead of "librarian"/"attribution"
    found inside the helper, which is backwards for this nesting.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("relay_local_prefixes")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_operator_mailer_domains(config: dict[str, Any] | None) -> frozenset[str]:
    """The operator's mailer domains for D1-narrow (issue athenaeum#2210).

    Read from ``librarian.attribution.operator_mailer_domains``. An address
    at one of these domains, on a page that is not the configured owner's
    own, is a non-personal identifier enforced from day one (design
    ``docs/design/attribution-verification.md`` §5.1, D1-narrow). DEFAULT-
    EMPTY: unconfigured, this check never fires. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("operator_mailer_domains")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_relay_domains(config: dict[str, Any] | None) -> frozenset[str]:
    """Whole-domain relay entries for D1-domain (issue athenaeum#2210).

    Read from ``librarian.attribution.relay_domains``. Logged as
    ``non-personal`` but OBSERVE-ONLY (design §5.1, D1-domain) — a
    whole-domain entry over-denies that domain's real employees, so unlike
    :func:`resolve_relay_local_prefixes`
    and :func:`resolve_operator_mailer_domains` this set is never enforced in
    this issue. DEFAULT-EMPTY: unconfigured, this check never fires. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("relay_domains")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


#: Default for :func:`resolve_attribution_accuracy_floor` (issue athenaeum#2211,
#: design §12.3): the Wilson-lower-bound accuracy a question class's held-out
#: split must clear, at or above its calibrated threshold, to recommend a
#: tier at all. One floor for every outcome -- confirming a value as the
#: target's own and re-attributing it to someone else are held to the same
#: bar (design §17, decision 2).
DEFAULT_ATTRIBUTION_ACCURACY_FLOOR = 0.95


def resolve_attribution_accuracy_floor(config: dict[str, Any] | None) -> float:
    """Resolve the contact-attribution calibration's accuracy floor (athenaeum#2211).

    Read from ``librarian.attribution.accuracy_floor``. DEFAULT 0.95 (design
    §12.3). Env ``ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR`` > yaml
    ``librarian.attribution.accuracy_floor`` > this default. A parsed env
    value is authoritative over yaml (mirroring
    :func:`resolve_min_merge_confidence`'s M1 precedent); a malformed env
    value logs a WARNING (via :func:`_env_number`) and falls back to yaml. A
    ``bool``/non-numeric/out-of-``[0, 1]`` yaml value falls through to the
    default — an accuracy floor outside ``[0, 1]`` is never a usable bar.
    """
    value = _env_number("ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR", float)
    if value is not None:
        if 0.0 <= value <= 1.0:
            return value
        logger.warning(
            "Ignoring out-of-range ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR=%r "
            "(expected a value in [0, 1]); falling back to yaml/default.",
            value,
        )
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("accuracy_floor")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        parsed = float(raw)
                    except (TypeError, ValueError):
                        return DEFAULT_ATTRIBUTION_ACCURACY_FLOOR
                    if 0.0 <= parsed <= 1.0:
                        return parsed
    return DEFAULT_ATTRIBUTION_ACCURACY_FLOOR


def resolve_attribution_context_labels(config: dict[str, Any] | None) -> frozenset[str]:
    """Operator-extended C3 attribution-label phrases (issue athenaeum#2215).

    Read from ``librarian.attribution.context_labels``. Layered onto
    :data:`athenaeum.pii_attribution.BUILTIN_CONTEXT_LABELS` by
    :func:`athenaeum.pii_attribution.build_attribution_context` -- this
    resolver returns only the operator's additions, matching every other
    ``resolve_*`` knob's DEFAULT-EMPTY convention (issue athenaeum#231); the
    built-in list is that module's business to merge, not config's. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("context_labels")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_attribution_context_window_chars(config: dict[str, Any] | None) -> int:
    """C3's source-context proximity window, in characters each side of a
    value occurrence (issue athenaeum#2215).

    Read from ``librarian.attribution.context_window_chars``. Design
    ``docs/design/attribution-verification.md`` §5.1 (C3) calls for "a short
    window" around a value's occurrence in its cited source but states no
    number -- tuning the figure against a real store is explicitly out of
    scope for this issue (the issue's own "Out of scope" section: deployment
    calibration is operator-side). ``200`` is this issue's chosen starting
    default: wide enough to catch a same-paragraph "Referred by ..." / "cc
    ..." line near a signature block, narrow enough to stay a SHORT window
    rather than scanning the whole source. An operator who finds it too wide
    or too narrow for their store tunes it here with no code change. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper (the
    nested path also rules out :func:`_resolve_positive_int_knob`, which only
    reads one level, ``librarian.<key>``).

    Malformed (non-int, bool, or ``<= 0``) yaml values fall through to the
    default rather than silently disabling or widening the window
    unexpectedly.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("context_window_chars")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        value = int(raw)
                    except (TypeError, ValueError):
                        value = None
                    if value is not None and value > 0:
                        return value
    return 200


def resolve_attribution_thresholds(config: dict[str, Any] | None) -> dict[str, float]:
    """Per-question-class calibrated-probability thresholds (issue athenaeum#2212).

    Read from ``librarian.attribution.thresholds``, a mapping of question
    class to the CALIBRATED probability an escalation must reach before its
    placement is filed (design ``docs/design/attribution-verification.md``
    §8.2: "A deployment can override them in
    ``librarian.attribution.thresholds.<class>``. A threshold is a calibrated
    probability, not a raw score"). DEFAULT-EMPTY: unconfigured, every class
    falls back to the shipped calibration record's own threshold
    (:func:`athenaeum.pii_attribution.threshold_for_class`).

    SINGLE-ARGUMENT by design: this returns the WHOLE mapping and the caller
    selects its class, rather than taking a class parameter. A two-argument
    ``resolve_*`` cannot be exercised by
    ``tests/test_config_resolver_parity_generic.py``'s prober (which only
    ever calls ``fn(config)``) and would have to be excluded from it.

    Keys are NOT filtered against the question-class vocabulary: an unknown
    key is simply never looked up by the one caller, so dropping it here
    would buy nothing and would hide a typo behind a silent empty result
    instead of leaving it visible in the returned mapping. VALUES are
    validated: a non-numeric value, a ``bool`` (``int`` subclass guard), or
    one outside ``[0, 1]`` is logged at WARNING and omitted rather than
    raising — a malformed threshold must not take a run down, and omitting it
    falls back to the calibration record, which is the safe direction (design
    §8.1 sends an item with no valid threshold to a human).

    See :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian`` -> ``attribution`` -> ``thresholds`` chain rather than
    sharing a helper.
    """
    resolved: dict[str, float] = {}
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("thresholds")
                if isinstance(raw, dict):
                    for key, value in raw.items():
                        name = str(key).strip()
                        if not name:
                            continue
                        if isinstance(value, bool) or not isinstance(value, (int, float)):
                            logger.warning(
                                "Ignoring non-numeric attribution threshold for "
                                "question class %r: %r",
                                name,
                                value,
                            )
                            continue
                        parsed = float(value)
                        if not 0.0 <= parsed <= 1.0:
                            logger.warning(
                                "Ignoring out-of-range attribution threshold for "
                                "question class %r: %r (expected a calibrated "
                                "probability in [0, 1])",
                                name,
                                parsed,
                            )
                            continue
                        resolved[name] = parsed
    return resolved


def resolve_attribution_escalate(config: dict[str, Any] | None) -> bool:
    """``librarian.attribution.escalate`` (default False). DEFAULT OFF.

    Issue athenaeum#2212: gates the librarian's shadow-escalation phase
    (``librarian._run_attribution_shadow_phase``), which escalates already-
    parked SHADOW attribution suspects to the measured tier and logs the
    placement it would have made. With this off (the default), that phase
    returns immediately — no client constructed, no suspect directory read,
    no model call, and no change to any writer's output.

    DEFAULT OFF is deliberate, for the same reason
    :func:`resolve_rule_proposals_enabled` is: this wiring adds a NEW
    unattended model call to the nightly run. It is also the design's own
    staging (§9.1): until the mode knob lands, "the code observes", and an
    operator opts into even the observe-mode model spend.

    Mirrors :func:`resolve_rule_proposals_enabled`'s shape: env
    ``ATHENAEUM_ATTRIBUTION_ESCALATE`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.attribution.escalate`` > default
    ``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_ATTRIBUTION_ESCALATE", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("escalate")
                if isinstance(raw, bool):
                    return raw
    return False


#: Default for :func:`resolve_attribution_max_escalations_per_run` (issue
#: athenaeum#2212): how many parked shadow suspects one run may escalate.
#: There is no pre-existing per-run cap this phase could reuse — the
#: librarian's ``max_api_calls`` is a run-wide ceiling the entity tier has
#: usually already spent by the time this phase runs, so it bounds nothing
#: here. 25 is chosen as the design's own cost unit: §13 prices one
#: escalation at roughly 250 output tokens, so a capped run adds a small,
#: predictable, bounded increment rather than a cost proportional to however
#: many suspects a backlog happens to hold.
DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN = 25


def resolve_attribution_max_escalations_per_run(config: dict[str, Any] | None) -> int:
    """``librarian.attribution.max_escalations_per_run`` (default 25).

    Issue athenaeum#2212: caps how many parked SHADOW suspects the
    librarian's shadow-escalation phase escalates in one run, so a store
    with a large parked backlog pays a bounded increment per run instead of
    one model call per suspect. ``<= 0`` disables the phase entirely (the
    same "a non-positive value means off" escape hatch
    :func:`athenaeum.run_settings.librarian_max_runtime` uses for its own
    deadline).

    Env ``ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`` > yaml
    ``librarian.attribution.max_escalations_per_run`` >
    :data:`DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`. A malformed env
    value logs a WARNING (via :func:`_env_number`) and falls back to yaml; a
    ``bool`` or non-integer yaml value falls through to the default. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    value = _env_number("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("max_escalations_per_run")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        return int(raw)
                    except (TypeError, ValueError):
                        return DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN
    return DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN


class AttributionModeConfigError(ValueError):
    """Raised by :func:`resolve_attribution_mode` on an unknown mode.

    Mirrors :class:`PiiHazardClassifierConfigError` /
    :class:`SensitivityRoutingConfigError` / ``ScreeningConfigError`` /
    ``StorageConfigError``: a misrouted knob must be unconfigurable, not
    silently broken (issue athenaeum#2220).
    """


#: Mode vocabulary :func:`resolve_attribution_mode` resolves to (issue
#: athenaeum#2220, design §9.1). Any value outside this tuple raises
#: :class:`AttributionModeConfigError` naming the key.
_ATTRIBUTION_VALID_MODES = ("observe", "enforce", "auto")

#: Default for :func:`resolve_attribution_mode` (issue athenaeum#2220, design
#: §9.1): ``"auto"`` is the shipped default once this issue lands. A fresh
#: install (no valid calibration record, no acknowledged observe report)
#: therefore still OBSERVES every question class -- ``auto`` only enforces a
#: class once both of decision 1's measurements exist for it.
DEFAULT_ATTRIBUTION_MODE = "auto"


def resolve_attribution_mode(config: dict[str, Any] | None) -> str:
    """``librarian.attribution.mode`` (env ``ATHENAEUM_ATTRIBUTION_MODE``,
    default ``"auto"``).

    Issue athenaeum#2220 (design §9.1): governs how a contact-value writer
    acts on :func:`athenaeum.pii_attribution.check_contact_attribution`'s
    verdict, per question class:

    - ``"observe"`` -- every writer logs the verdict and behaves exactly as
      it does today. Suspects are parked as shadow entries.
    - ``"enforce"`` -- a ``suspect`` value is parked and not written to its
      target; a ``non-personal`` value is not written to its target;
      escalation places what it can and sends the rest to the human queue.
    - ``"auto"`` (the default) -- enforces a question class only when BOTH
      hold (design §17, decision 1): a valid calibration record exists for
      the model and prompt that class resolves to, AND the operator has
      acknowledged a clean observe report for this deployment covering that
      class under the same model and prompt sha. Otherwise that class
      observes. A fresh install therefore observes every class.

    An unrecognized value raises :class:`AttributionModeConfigError` naming
    the key -- env beats yaml beats default, mirroring
    :func:`resolve_pii_hazard_classifier_mode`. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    env = os.environ.get("ATHENAEUM_ATTRIBUTION_MODE")
    if env is not None and env.strip():
        mode = env.strip().lower()
        source = "env ATHENAEUM_ATTRIBUTION_MODE"
    else:
        mode = DEFAULT_ATTRIBUTION_MODE
        source = "default"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                attribution_cfg = librarian_cfg.get("attribution")
                if isinstance(attribution_cfg, dict):
                    raw_mode = attribution_cfg.get("mode")
                    if isinstance(raw_mode, str) and raw_mode.strip():
                        mode = raw_mode.strip().lower()
                        source = "yaml librarian.attribution.mode"
    if mode not in _ATTRIBUTION_VALID_MODES:
        raise AttributionModeConfigError(
            f"unknown librarian.attribution.mode {mode!r} (from {source}); "
            f"valid values are: {', '.join(_ATTRIBUTION_VALID_MODES)}"
        )
    return mode
