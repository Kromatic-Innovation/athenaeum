# SPDX-License-Identifier: Apache-2.0
"""Settings for intake: raw files, quarantine, drops and preserved logs (tier 1).

The resolvers for the intake classifier (``librarian.ephemeral_scopes``,
``librarian.operational_markers``, ``librarian.non_intake_sources``), the
preserved-log area (``librarian.preserved_log_dir``,
``librarian.preserved_log_adapter``), the intake runtime floor
(``librarian.intake_runtime_floor``), raw retention
(``librarian.raw_retention.*``), the per-raw-file bounds
(``librarian.raw_file_*``), quarantine (``librarian.quarantine_*``) and drops
(``librarian.drop_log``, ``librarian.drop_action``), moved out of
:mod:`athenaeum.config` (athenaeum#3339). Behaviour is unchanged: same keys,
same defaults, same errors. :mod:`athenaeum.config` imports every name here
back, so ``from athenaeum.config import resolve_drop_action`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import math
import os
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum.config_core import _env_number, _resolve_positive_int_knob, logger
from athenaeum.env_flags import env_bool

# Default glob patterns for inherently-throwaway auto-memory scope dirs
# (issue athenaeum#278). These live in the CONFIG LAYER on purpose: the discover /
# prune pipeline logic carries no host-specific scope literals, it only asks
# this resolver for the active glob set. An operator overrides or extends the
# set via ``athenaeum.yaml`` ``librarian.ephemeral_scopes``. Patterns are
# matched against the scope DIRECTORY NAME with :func:`fnmatch.fnmatch`.
# No seed in ``_DEFAULTS`` (issue athenaeum#231) -- the default lives here so it stays
# reachable and a user-set key is treated as authoritative.
_DEFAULT_EPHEMERAL_SCOPES: tuple[str, ...] = (
    "*hestia-routine*",
    "*var-folders*",
    "*private-tmp*",
    # Anchored to the hyphenated throwaway form (`...-cctest-...`) on purpose:
    # a bare ``*cctest*`` would also catch a legitimately-named project dir
    # such as ``-Users-alice-Code-cctest-harness``.
    "*-cctest-*",
)


def resolve_ephemeral_scopes(config: dict[str, Any] | None) -> list[str]:
    """Resolve glob patterns for throwaway auto-memory scope dirs (issue athenaeum#278).

    Returns the operator's ``librarian.ephemeral_scopes`` list when set
    (authoritative -- it REPLACES the defaults so an operator owns the full
    set), else the built-in :data:`_DEFAULT_EPHEMERAL_SCOPES`. A present-but-
    empty list disables scope-based ephemeral classification entirely.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict) and "ephemeral_scopes" in cfg:
            raw = cfg.get("ephemeral_scopes")
            if isinstance(raw, list):
                return [str(g).strip() for g in raw if isinstance(g, str) and str(g).strip()]
    return list(_DEFAULT_EPHEMERAL_SCOPES)


def resolve_operational_markers(config: dict[str, Any] | None) -> list[str]:
    """Resolve content markers for operational auto-memory families (issue athenaeum#278).

    These are lower-cased substrings; the classifier requires a MULTI-SIGNAL
    match (>= 2 distinct markers present) before it will drop an intake on
    markers alone, so a single incidental word can never clobber a legit
    architecture note. DEFAULT-EMPTY: a fresh install never classifies on
    markers -- only the operator opts in via ``librarian.operational_markers``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("operational_markers")
            if isinstance(raw, list):
                return [
                    str(m).strip().lower() for m in raw if isinstance(m, str) and str(m).strip()
                ]
    return []


def resolve_non_intake_sources(config: dict[str, Any] | None) -> set[str]:
    """Resolve `raw/<source>/` dirs excluded from entity intake, from
    ``librarian.non_intake_sources`` (issue athenaeum#843).

    A source directory named here is skipped WHOLE by
    :func:`athenaeum.intake.discover_raw_files` — none of its files become
    entity intake. This is for a tool that writes its own OPERATIONAL
    artifacts into ``raw/<source>/`` (the same tree ``remember()``-authored
    content uses): action logs, launchd logs, state dumps. Those match the
    ``*.md`` / ``*.jsonl`` glob and are not correction-batch envelopes, so
    without this knob they enter ``tier2_classify`` → ``tier3_derive_actions`` as if
    they were memory content, and a multi-megabyte log gets read whole and
    handed to the classifier.

    Generalizes the hardcoded ``source == "answers"`` skip (issue
    athenaeum#414), which stays as-is: this is a SECOND, operator-controlled
    mechanism alongside it, so the next occurrence is a config change rather
    than another patch to ``discover_raw_files``.

    Matched against ``source_dir.name`` exactly (no globbing, no case folding
    — a directory name on disk is what it is). DEFAULT-EMPTY: a fresh install
    excludes nothing, so unconfigured discovery is byte-identical to
    pre-athenaeum#843 behaviour. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("non_intake_sources")
            if isinstance(raw, list):
                return {s.strip() for s in raw if isinstance(s, str) and s.strip()}
    return set()


def resolve_preserved_log_dir(config: dict[str, Any] | None) -> str | None:
    """Resolve the preserved-log area from ``librarian.preserved_log_dir`` (issue athenaeum#837).

    A **preserved log is a source document, not intake.** The operator names a
    folder under the knowledge root here — e.g. ``preserved_log_dir: logs`` —
    and declares that its contents are artifacts to be kept whole, referenced
    as provenance, and never compiled into wiki prose. The `preserve`
    disposition (:mod:`athenaeum.rules`) MOVES a matching raw file into it.

    Why a directory OUTSIDE ``raw/`` rather than another flag on a file that
    stays put. `retain` (athenaeum#903) already covers "mark it exempt where it
    lies", and that is the weaker guarantee: the file remains in the intake
    tree, so every future mechanism that walks ``raw/`` must remember to
    consult the exempt manifest, and a manifest that fails open (by design —
    see :mod:`athenaeum.compiled_exempt`) silently re-offers it. Moving the
    file makes the guarantee structural instead of advisory: a preserved log
    is not skipped by discovery, it is *not discoverable*, because
    :func:`athenaeum.intake.discover_raw_files` only ever walks ``raw/``.

    Returns the operator's value as a **relative POSIX path string**, or
    ``None`` when unset or unusable. Rejected (with a ``log.warning``, never a
    raise — an unusable value must not take the nightly run down): an absolute
    path, and any value escaping the knowledge root via ``..``.

    This key is deliberately scoped to the LOCAL, in-repo case only — an
    operator who needs a preserved artifact to land outside the knowledge
    root uses ``librarian.preserved_log_adapter`` instead (see
    :func:`resolve_preserved_log_adapter`, issue athenaeum#1132), which routes
    through a registered :mod:`athenaeum.storage` adapter whose resolved root
    may be absolute. Before athenaeum#1132 the absolute/escaping rejection here was
    reasoned as a blanket prohibition — "outside the repo it is neither
    versioned nor recoverable" — but S3 (issue athenaeum#978) replaced the old
    ``.git``-existence gate with a declared, per-store
    ``Store.capabilities.versioned``/recoverability capability that a
    non-git surface can satisfy on its own terms. "Outside the repo" is
    therefore no longer categorically unrecoverable, it is a property of
    whichever store an artifact is routed through — checked there, not
    assumed impossible here. This resolver still refuses an absolute or
    escaping value, but now simply because THIS key's contract is "a
    directory under the knowledge root": a scoping rule, not a
    recoverability argument.

    DEFAULT-NONE: a fresh install has no preserved area, so a `preserve` rule
    is inert until an operator configures one (the feature is opt-in twice
    over — the area AND a rule). No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return None
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("preserved_log_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = raw.strip()
    if PurePosixPath(candidate).is_absolute() or Path(candidate).is_absolute():
        logger.warning(
            "librarian.preserved_log_dir %r is an absolute path — this key is "
            "scoped to the local, in-repo preserved area; use "
            "librarian.preserved_log_adapter (issue athenaeum#1132) to route "
            "outside the knowledge root. Ignoring (issue athenaeum#837).",
            candidate,
        )
        return None
    parts = PurePosixPath(candidate).parts
    if any(p == ".." for p in parts):
        logger.warning(
            "librarian.preserved_log_dir %r escapes the knowledge root via "
            "'..' — ignoring (issue athenaeum#837).",
            candidate,
        )
        return None
    normalized = PurePosixPath(candidate).as_posix().strip("/")
    return normalized or None


def resolve_preserved_log_adapter(config: dict[str, Any] | None) -> str | None:
    """Resolve the preserved-log routing adapter from
    ``librarian.preserved_log_adapter`` (issue athenaeum#1132).

    Names a registered ``storage.adapters.<name>`` (see
    :mod:`athenaeum.storage`) that the `preserve` disposition
    (:mod:`athenaeum.rules`) should route through INSTEAD of the local,
    in-repo area :func:`resolve_preserved_log_dir` names — the seam that lets
    a preserved log land outside the knowledge git repo (a different
    filesystem, a mounted corpus, an operator-defined adapter whose
    ``surface_root`` is absolute), which ``preserved_log_dir`` structurally
    cannot do. When both keys are set, the adapter wins and the rules engine
    logs a warning that it shadows ``preserved_log_dir`` — see
    :mod:`athenaeum.rules`'s `preserve` branch.

    This resolver only reads the operator's raw string; it does **not**
    validate that the named adapter actually exists — that check belongs to
    :mod:`athenaeum.storage` (:func:`athenaeum.storage.available_adapters`),
    which this L2 config module must not import (it would cycle back:
    ``storage.py`` already imports ``config.py`` to resolve its own adapter
    definitions). The caller resolving an unknown adapter name raises
    :class:`athenaeum.storage.StorageConfigError` loudly rather than
    silently falling back to the local directory.

    Returns ``None`` when unset or blank — DEFAULT-NONE, matching
    :func:`resolve_preserved_log_dir`: a fresh install has no adapter
    override configured. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return None
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("preserved_log_adapter")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip()


def resolve_intake_runtime_floor(config: dict[str, Any] | None) -> float:
    """Resolve ``librarian.intake_runtime_floor`` (issue athenaeum#1102).

    Reserves a MINIMUM share of ``max_runtime`` for the intake path that
    feeds C4 (auto-memory C2 cluster / C3 merge / C4 contradiction-detect /
    resolve) — the phase :func:`athenaeum.run_settings.librarian_entity_runtime_share`
    (athenaeum#440) *caps* the entity phase against, but never itself
    *guarantees* anything to the phases after it. athenaeum#608 needs an
    honest per-contract LLM schema-mismatch rate and cannot compute one: the
    resolution contract had 7 observations because the resolver made ~1 call
    on the 2026-08-06 run, and the entity phase's wall-clock overrun (93.6%
    of a 3944s window on 3 files) is why. This floor is the lever an operator
    can arm to reserve intake a guaranteed minimum of the SAME wall-clock
    window ``entity_runtime_share`` already caps the entity phase against —
    :func:`athenaeum.librarian._arm_run_deadline` combines the two by taking
    the EARLIER (tighter) of the two candidate entity deadlines, so whichever
    constraint binds actually wins.

    **Unit (deliberate choice, athenaeum#1102):** a fraction of ``max_runtime``
    WALL-CLOCK, mirroring ``entity_runtime_share`` exactly — not an LLM-call
    count, even though calls are the resource athenaeum#608 ultimately counts.
    The nightly window itself is wall-clock, the athenaeum#1102 motivating
    data (entity consuming 93.6% of wall-clock while nowhere near
    ``max_api_calls``) is a wall-clock-shaped failure, and the entity phase
    already stops independently on the run-level call ceiling
    (``ctx.usage.api_calls >= ctx.max_api_calls``) regardless of this floor —
    a calls-based floor would duplicate a cap that already exists. What nothing
    guarantees today is that the entity phase leaves intake any WALL-CLOCK
    TIME to spend its own calls in; that is exactly what this floor reserves.

    DEFAULT 0.0 (OFF, issue athenaeum#1102 AC4): arming this needs a value
    chosen against measured figures (athenaeum#608's own review) — an operator
    decision, out of scope for this issue. No seed in ``_DEFAULTS`` (athenaeum#231)
    so the code default stays reachable. With the key unset, phase scheduling
    is byte-for-byte identical to before this issue.

    Only ``0 < floor < 1`` reserves anything (AC6: a non-positive or malformed
    value falls through to disabled, matching :func:`resolve_max_merge_sources`'s
    own "0 disables" convention — env authoritative including a parsed zero or
    negative value, via :func:`_env_number`, which WARNs on a genuinely
    malformed value rather than swallowing it silently). AC7: a floor ``>= 1.0``
    (reserving the WHOLE window or more) is REFUSED, not clamped — it falls
    through to disabled exactly like any other out-of-range value, mirroring
    :func:`athenaeum.run_settings.librarian_entity_runtime_share`'s own
    ``0 < share < 1`` guard. Refusing (rather than clamping to some
    less-than-1 ceiling) means a misconfigured floor can never invert the
    starvation this issue fixes by starving the ENTITY phase instead — the
    reserve simply does not arm, which is the same as never having set the
    key.

    Env ``ATHENAEUM_INTAKE_RUNTIME_FLOOR`` > yaml
    ``librarian.intake_runtime_floor`` > this default (``0.0``).
    """
    default = 0.0

    def _in_range(value: float) -> float:
        return value if 0.0 < value < 1.0 else default

    env_value = _env_number("ATHENAEUM_INTAKE_RUNTIME_FLOOR", float)
    if env_value is not None:
        return _in_range(env_value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("intake_runtime_floor")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                yaml_value = float(raw)
            except (TypeError, ValueError):
                return default
            return _in_range(yaml_value)
    return default


# ---------------------------------------------------------------------------
# Raw-intake retention limits (issue athenaeum#1269): configurable per-file and
# per-source-tree aggregate size ceilings on `raw/<source>/`. The knowledge
# root is a git repository -- its value is being small, diffable and
# reviewable -- and neither ceiling is a shape-rule match key (`shape-
# rules.md` §3 only matches `source`/`format`/`filename_glob`/
# `key_fingerprint`/`fields`/`unclaimed`). Both resolvers below are
# DEFAULT-NONE, no seed in ``_DEFAULTS`` (issue athenaeum#231): a fresh install
# imposes no limit at all, and an operator opts in to either or both
# independently. Crossing a threshold this arms is DETECTED AND REPORTED
# ONLY by :func:`athenaeum.intake.check_raw_retention` -- it never blocks
# intake, moves a file, or writes an exempt row.
# ---------------------------------------------------------------------------


def resolve_raw_retention_max_file_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-file raw-intake size ceiling in bytes (issue athenaeum#1269)
    from ``librarian.raw_retention.max_file_bytes``.

    A single file anywhere under `raw/<source>/` at or above this many bytes
    is reported as an oversize file (`raw-oversize-file`, see
    :func:`athenaeum.intake.check_raw_retention`) — the file is never
    blocked, moved, or exempted, only named in the run summary. ``None``
    (the default — key unset) DISABLES this check entirely, matching a
    fresh install imposing no limit (issue athenaeum#231).

    Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES`` env >
    ``librarian.raw_retention.max_file_bytes`` yaml > disabled. A malformed
    env value WARNs and falls through (see :func:`_env_number`); ``bool``
    (an ``int`` subclass) and non-int / non-positive values — env OR yaml —
    fall through to disabled, same as an unset key.
    """
    value = _env_number("ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES", int)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            retention_cfg = cfg.get("raw_retention")
            if isinstance(retention_cfg, dict):
                raw = retention_cfg.get("max_file_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_raw_retention_max_source_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-source aggregate raw-intake size ceiling in bytes
    (issue athenaeum#1269) from ``librarian.raw_retention.max_source_bytes``.

    The SUM of every file's on-disk size anywhere under one
    `raw/<source>/` tree, at or above this many bytes, is reported as an
    oversize source (`raw-oversize-source`, see
    :func:`athenaeum.intake.check_raw_retention`) — nothing is blocked,
    moved, or exempted. This is the dimension a per-file-only limit cannot
    substitute for: it is what catches many individually-small files
    aggregating past a ceiling (the corpus that motivated this issue was
    943 MB across 2,247 files, ~420 KB average — a per-file threshold sized
    for git hygiene would not have fired on a single one of them).
    ``None`` (the default — key unset) DISABLES this check entirely (issue
    athenaeum#231).

    Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES`` env >
    ``librarian.raw_retention.max_source_bytes`` yaml > disabled. Same
    malformed-env / bool-rejection / non-positive-falls-through-to-disabled
    contract as :func:`resolve_raw_retention_max_file_bytes`.
    """
    value = _env_number("ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES", int)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            retention_cfg = cfg.get("raw_retention")
            if isinstance(retention_cfg, dict):
                raw = retention_cfg.get("max_source_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_raw_file_max_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file byte bound in bytes (issue athenaeum#898).

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_BYTES`` env > ``librarian.raw_file_max_bytes``
    yaml > ``5242880`` (5 MiB). Enforced by :attr:`athenaeum.models.RawFile.content`
    — a raw intake file over this is refused BEFORE it is read into memory or
    handed to the classifier (:class:`~athenaeum.models.RawFileTooLargeError`).
    The default sits comfortably below the 9.7MB dry-run artifact that
    motivated this bound (it accounted for 93% of timed entity-phase LLM
    calls for roughly three months) while staying generous for a legitimately
    large note or document dump — ordinary `remember()`-authored intake is KB-
    sized. See :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config, "raw_file_max_bytes", "ATHENAEUM_RAW_FILE_MAX_BYTES", 5 * 1024 * 1024
    )


def resolve_raw_file_max_api_calls(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file LLM-call bound (issue athenaeum#898, recalibrated athenaeum#994).

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_API_CALLS`` env >
    ``librarian.raw_file_max_api_calls`` yaml > ``60``. Checked
    INCREMENTALLY by :func:`athenaeum.tiers.tier3_derive_actions`, after each
    entity action a raw file drives, against the running count of LLM calls
    THAT ONE FILE has consumed so far (``usage.api_calls`` before the file
    started vs. now) — see :class:`~athenaeum.models.RawFileOverBudgetError`'s
    docstring for why the check moved from "once, after the whole file" to
    "after every action".

    The original ``8`` default assumed an ordinary file costs roughly 1-3
    calls (tier-2 classify plus one tier-3 action or two). Measured reality
    on the live deployment (2026-08-15/16 nightly logs, api provider) put an
    ordinary file at **20-46 calls** — un-batched ``tier3_derive_actions`` spends one
    call per entity action, and a file with several entities easily clears a
    dozen — so ``8`` sat 3-6x below the median file and rejected normal
    input rather than catching loopers. ``60`` covers the measured
    distribution with headroom while still catching a file whose action set
    genuinely loops. See :func:`_resolve_positive_int_knob` for the coercion
    contract.
    """
    return _resolve_positive_int_knob(
        config, "raw_file_max_api_calls", "ATHENAEUM_RAW_FILE_MAX_API_CALLS", 60
    )


def resolve_raw_file_max_runtime_seconds(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file wall-clock bound, in seconds.

    Issue athenaeum#898, recalibrated athenaeum#994.

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS`` env >
    ``librarian.raw_file_max_runtime_seconds`` yaml > ``900``. Checked
    alongside :func:`resolve_raw_file_max_api_calls`, incrementally, after
    each entity action — the wall-clock spent inside ONE file's processing
    so far, compared against this bound.

    The original ``120`` default assumed a single file's tier-2/tier-3
    round trip(s) stayed well under it. Measured reality on the live
    deployment (2026-08-15/16 nightly logs, api provider) put an ordinary
    file at **300-690 seconds** — in line with the same un-batched
    per-action call pattern that drove the call-count recalibration above —
    so ``120`` rejected normal input long before it caught anything
    pathological. ``900`` covers the measured distribution with headroom
    while still catching a file that genuinely hangs or loops. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_max_runtime_seconds",
        "ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS",
        900,
    )


def resolve_raw_file_llm_calls_chunk_chars(config: dict[str, Any] | None) -> int:
    """Resolve the size step of the size-aware per-file LLM-call bound (athenaeum#2075).

    Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS`` env >
    ``librarian.raw_file_llm_calls_chunk_chars`` yaml > ``2000``. The per-file
    LLM-call bound is a SIZE proxy, not a failure signal: a large multi-entity
    retro legitimately spends more calls than a one-line note. The effective
    bound for a file is ``base + (len(content) // chunk_chars) *
    raw_file_llm_calls_per_chunk``, where ``base`` is
    ``librarian.raw_file_max_api_calls_by_source[<source>]`` when that source is
    listed, else ``raw_file_max_api_calls`` (see
    :func:`resolve_raw_file_max_api_calls`). Each retry of a quarantined file
    then relaxes the result by ``librarian.quarantine_bound_relax_factor`` (see
    :func:`resolve_quarantine_bound_relax_factor`). See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_llm_calls_chunk_chars",
        "ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS",
        2000,
    )


def resolve_raw_file_llm_calls_per_chunk(config: dict[str, Any] | None) -> int:
    """Resolve the LLM calls allowed per size step (athenaeum#2075).

    Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK`` env >
    ``librarian.raw_file_llm_calls_per_chunk`` yaml > ``1``. The call allowance
    added to the per-file bound for every
    ``librarian.raw_file_llm_calls_chunk_chars`` characters of raw content; see
    :func:`resolve_raw_file_llm_calls_chunk_chars` for the formula. To switch
    the size scaling off, set ``raw_file_llm_calls_chunk_chars`` very large.
    See :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_llm_calls_per_chunk",
        "ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK",
        1,
    )


def resolve_raw_file_max_api_calls_by_source(
    config: dict[str, Any] | None,
) -> dict[str, int]:
    """Resolve the per-source base LLM-call bound overrides (athenaeum#2075).

    Precedence: ``librarian.raw_file_max_api_calls_by_source`` yaml > empty
    (no env var; a mapping does not fit one). A ``source: calls`` mapping, for
    example ``{retros: 120}``: a raw file from a listed source uses that value
    as the BASE of its size-aware LLM-call bound instead of
    ``raw_file_max_api_calls``. Entries that are not a positive int (``bool``,
    zero, negative, non-numeric) are dropped individually.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("raw_file_max_api_calls_by_source")
            if isinstance(raw, dict):
                return {
                    str(k): v
                    for k, v in raw.items()
                    if isinstance(v, int) and not isinstance(v, bool) and v > 0
                }
    return {}


def resolve_quarantine_max_attempts(config: dict[str, Any] | None) -> int:
    """Resolve how many tripped attempts precede a human-parked quarantine (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_MAX_ATTEMPTS`` env >
    ``librarian.quarantine_max_attempts`` yaml > ``3``. A raw file that trips
    its LLM-call or wall-clock bound is retried on the backoff schedule of
    :func:`resolve_quarantine_retry_delays_days`, each retry with the bound
    relaxed one step, and is only quarantined for a human after this many
    tripped attempts. ``1`` restores the old park-on-first-trip behaviour. The
    byte-size bound is deterministic and keeps the plain
    ``librarian.quarantine_threshold`` consecutive-run rule. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config, "quarantine_max_attempts", "ATHENAEUM_QUARANTINE_MAX_ATTEMPTS", 3
    )


def resolve_quarantine_retry_delays_days(config: dict[str, Any] | None) -> list[int]:
    """Resolve the days to wait after each tripped attempt (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS`` env (comma-separated
    ints) > ``librarian.quarantine_retry_delays_days`` yaml (list of ints) >
    ``[3, 4]``. Entry ``i`` is the wait after tripped attempt ``i + 1`` before
    the next attempt; the last entry repeats when
    ``quarantine_max_attempts`` needs more. The default spreads the default 3
    attempts over seven days. During the wait the file stays in ``raw/`` and is
    skipped by the entity phase without spending an LLM call. Invalid entries
    (non-int, bool, ``< 0``) make the whole value fall through.
    """

    def _valid(seq: Any) -> list[int] | None:
        if not isinstance(seq, (list, tuple)) or not seq:
            return None
        out: list[int] = []
        for v in seq:
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return None
            out.append(v)
        return out

    env = os.environ.get("ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS")
    if env is not None:
        try:
            parsed = _valid([int(p) for p in env.split(",") if p.strip()])
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            parsed = _valid(cfg.get("quarantine_retry_delays_days"))
            if parsed is not None:
                return parsed
    return [3, 4]


def resolve_quarantine_bound_relax_factor(config: dict[str, Any] | None) -> float:
    """Resolve the per-retry relaxation of the LLM-call and wall-clock bounds (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR`` env >
    ``librarian.quarantine_bound_relax_factor`` yaml > ``1.5``. A file on its
    ``n``-th retry (``n`` = tripped attempts so far) is allowed
    ``factor ** n`` times its normal LLM-call and wall-clock bound. Must be
    ``>= 1.0``; anything lower, non-numeric or ``bool`` falls through.
    """
    value = _env_number("ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR", float)
    if value is not None and value >= 1.0:
        return value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("quarantine_bound_relax_factor")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 1.0:
                return float(raw)
    return 1.5


def effective_raw_file_llm_call_limit(
    config: dict[str, Any] | None, *, source: str, chars: int, attempts: int = 0
) -> int:
    """Size-aware LLM-call bound for one raw file (athenaeum#2075 AC1/AC2).

    ``base(source) + (chars // chunk_chars) * per_chunk``, relaxed by
    ``relax_factor ** attempts``. Not a ``resolve_*`` function: it combines
    several documented knobs and takes per-file arguments.
    """
    base = resolve_raw_file_max_api_calls_by_source(config).get(
        source, resolve_raw_file_max_api_calls(config)
    )
    allowance = (max(chars, 0) // resolve_raw_file_llm_calls_chunk_chars(config)) * (
        resolve_raw_file_llm_calls_per_chunk(config)
    )
    factor = resolve_quarantine_bound_relax_factor(config) ** max(attempts, 0)
    return int(math.ceil((base + allowance) * factor))


def effective_raw_file_runtime_limit(
    config: dict[str, Any] | None, *, attempts: int = 0
) -> int:
    """Wall-clock bound for one raw file, relaxed per retry (athenaeum#2075 AC2)."""
    factor = resolve_quarantine_bound_relax_factor(config) ** max(attempts, 0)
    return int(math.ceil(resolve_raw_file_max_runtime_seconds(config) * factor))


#: Values :func:`resolve_drop_action` accepts for ``librarian.drop_action``
#: (issue athenaeum#2609).
VALID_DROP_ACTIONS = ("delete", "quarantine")


def resolve_drop_log(config: dict[str, Any] | None) -> bool:
    """Resolve the drop-ledger off switch (issue athenaeum#2609).

    Every raw file the entity loop consumes without creating or updating
    anything (a Tier-2 classify response that dropped every entity, an
    observation-filter-shaped empty classify, a never-ingest refusal, or any
    other all-skip outcome) gets one row in the drop ledger
    (:mod:`athenaeum.drops`) by default — ON, because a silent drop with no
    record at all is exactly the gap this issue closes. Precedence:
    ``ATHENAEUM_DROP_LOG`` env > ``librarian.drop_log`` yaml > ``True``. Any
    env value other than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
    case-insensitive) is truthy; a non-bool yaml value falls through to the
    default. No seed in ``_DEFAULTS`` (issue athenaeum#231).

    When this resolves ``False``, the entity loop writes NO drop rows at
    all this run, and the run summary's ``drops=`` token renders the literal
    ``disabled`` instead of a count (see
    :func:`athenaeum.librarian._render_run_summary`'s entity-phase fields) —
    deliberately never ``drops=0``, which would read as "nothing was
    dropped" rather than "nobody was watching".
    """
    env_value = env_bool("ATHENAEUM_DROP_LOG", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drop_log")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_drop_action(config: dict[str, Any] | None) -> str:
    """Resolve what happens to a dropped raw file's bytes on disk (issue
    athenaeum#2609) from ``librarian.drop_action``.

    One of :data:`VALID_DROP_ACTIONS`: ``"delete"`` (today's behaviour, and
    the DEFAULT — unlinked exactly as before this issue) or ``"quarantine"``
    (copied into the shared undo area before the raw file is removed, so the
    whole file — not just the drop ledger's capped excerpt — survives for
    ``athenaeum drops restore`` to recover within the undo window,
    ``librarian.undo_window_days``; after it, recovery is through the storage
    medium). This key does not
    change WHETHER a drop ledger row is written — only what happens to the
    file; see :func:`resolve_drop_log` for the separate off switch.

    No env override (only the off switch above gets one; this is a local
    disk-hygiene choice an operator makes once, not something a CI/cron
    invocation needs to flip per-run). A non-string or out-of-vocabulary
    yaml value RAISES :class:`ValueError` rather than silently falling back
    — mirroring :func:`resolve_screening`'s posture for its own closed
    ``action`` vocabulary — so a typo'd ``librarian.drop_action: qurantine``
    is loud, not a silent no-op that only surfaces the next time something
    needs restoring. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drop_action")
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip().lower()
                if candidate not in VALID_DROP_ACTIONS:
                    raise ValueError(
                        f"librarian.drop_action={raw!r} is invalid; expected "
                        f"one of {VALID_DROP_ACTIONS}."
                    )
                return candidate
    return "delete"
