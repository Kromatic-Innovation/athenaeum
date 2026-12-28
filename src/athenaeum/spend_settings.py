# SPDX-License-Identifier: Apache-2.0
"""Settings for spend limits, model choice and pricing (tier 1).

The resolvers for the spend ledger and its limits (``spend.*``), the model
knobs (``models.<knob>`` through :func:`resolve_model`, and the code defaults
:data:`DEFAULT_CLASSIFY_MODEL`, :data:`DEFAULT_REASONING_T2_MODEL` and
:data:`DEFAULT_VERIFY_MODEL`) and the per-MTok pricing table (``pricing:``,
with its startup preflight), moved out of :mod:`athenaeum.config`
(athenaeum#3341). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_model`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from athenaeum.config_core import (
    StorageConfigError,
    _env_number,
    _resolve_optional_positive_number,
    logger,
)
from athenaeum.env_flags import env_bool
from athenaeum.models import model_has_price
from athenaeum.storage import local


def resolve_spend_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve whether the spend ledger is written (env > yaml > True) (athenaeum#378).

    The durable LLM-spend ledger (``~/.cache/athenaeum/spend.jsonl``) is ON by
    default — it is append-only, crash-safe, and records only counts (never
    content or credentials), so the cost is negligible. Precedence:
    ``ATHENAEUM_SPEND_LEDGER_ENABLED`` env > ``spend.ledger_enabled`` yaml >
    ``True``. Any env value other than a falsey token (``0`` / ``false`` /
    ``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).

    This is a deliberate, kept-configurable default, and turning it off is a
    real tradeoff rather than a free cleanup: ``drain.run_drain``'s MANDATORY
    cumulative dollar ceiling is computed by re-reading this ledger, so
    setting this ``false`` disables the cumulative spend ceilings entirely —
    every run reports its own cost but nothing bounds the running total
    across runs. The only legitimate reason to turn it off is a deployment
    that tracks spend some other way (for example a provider-side budget
    alert) and does not want a second, redundant on-disk ledger. Every per-day
    limit (``spend.max_usd_per_day``, ``spend.max_tokens_per_day``,
    ``spend.max_pct_per_day``) needs the ledger: setting one while this is
    ``false`` is a configuration error at load (athenaeum#3373).
    """
    env_value = env_bool("ATHENAEUM_SPEND_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_spend_ledger_path(config: dict[str, Any] | None) -> Path | None:
    """Resolve an explicit spend-ledger path override (env > yaml > None) (athenaeum#378).

    ``None`` means "use the default" — ``<cache_dir>/spend.jsonl`` under
    ``~/.cache/athenaeum`` (see :func:`athenaeum.spend.default_ledger_path`).
    Precedence: ``ATHENAEUM_SPEND_LEDGER`` env > ``spend.ledger_path`` yaml >
    ``None``. Chiefly a test/relocation seam. No seed in ``_DEFAULTS`` (athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_SPEND_LEDGER")
    if env is not None and env.strip():
        return Path(env).expanduser()
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("ledger_path")
            if isinstance(raw, str) and raw.strip():
                return Path(raw).expanduser()
    return None


#: The shape a spend-ledger ``account`` label must have (athenaeum#3146): a
#: short opaque token. Anything else is dropped with a warning rather than
#: written, so a stray path or a pasted credential never lands in the ledger.
_SPEND_ACCOUNT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def resolve_spend_account(config: dict[str, Any] | None) -> str | None:
    """Resolve the spend-ledger ``account`` label (env > yaml > None) (athenaeum#3146).

    An opaque operator-chosen name for whoever pays for this installation's
    model calls, such as ``team-api-key`` or ``personal``. Every spend
    record written while it is set carries it as ``account``, so a reader of
    ``spend.jsonl`` can attribute spend when one API key or subscription is
    shared by several tools. It is a label only: athenaeum never derives it
    from, or compares it with, the key or credential in use.

    Precedence: ``ATHENAEUM_SPEND_ACCOUNT`` env > ``spend.account`` yaml >
    ``None``. ``None`` means "not configured", and the ledger then leaves the
    ``account`` key out of the record entirely (it never writes ``null``).
    A blank value falls through to the next layer. A value that is not a
    short token (``[A-Za-z0-9._-]``, 1 to 64 characters) is dropped with a
    warning and resolves to ``None``; it never fails the run. One label per
    installation: a run split across providers writes the same label on
    every row.
    """
    raw: object = None
    source = ""
    env = os.environ.get("ATHENAEUM_SPEND_ACCOUNT")
    if env is not None and env.strip():
        raw, source = env.strip(), "ATHENAEUM_SPEND_ACCOUNT"
    elif isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            value = cfg.get("account")
            if isinstance(value, str):
                if value.strip():
                    raw, source = value.strip(), "spend.account"
            elif value is not None:
                raw, source = value, "spend.account"
    if raw is None:
        return None
    if isinstance(raw, str) and _SPEND_ACCOUNT_RE.fullmatch(raw):
        return raw
    logger.warning(
        "ignoring invalid %s value: an account label must be 1-64 characters "
        "of letters, digits, '.', '_' or '-'; spend records will carry no "
        "account label",
        source,
    )
    return None


def resolve_spend_max_tokens_per_run(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-run SUBSCRIPTION token ceiling (env > yaml > None) (athenaeum#378).

    A run served by the ``claude-cli`` provider consumes subscription quota
    rather than dollars, so its ceiling is a TOKEN count. When set and the
    run-level total tokens reach it, the pass stops early and loudly (the
    remaining intake defers to the next run, exactly like the ``max_api_calls``
    budget). Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN`` env >
    ``spend.max_tokens_per_run`` yaml > ``None`` (no ceiling).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_tokens_per_run",
        "ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN",
        cast=int,
    )


def _system_local_timezone() -> tzinfo:
    """Best-effort resolve the host's local timezone as a stdlib ``tzinfo``.

    Tries ``/etc/localtime`` first — the standard Linux/macOS symlink into
    the system zoneinfo database (``/usr/share/zoneinfo/<Region>/<City>``)
    — which yields a NAMED :class:`~zoneinfo.ZoneInfo` that correctly
    observes DST transitions on either side of a day boundary. Falls back to
    ``datetime.now().astimezone().tzinfo`` — a fixed-offset ``timezone``
    object, correct for "right now" but blind to a future/past DST shift —
    when the symlink trick doesn't resolve (e.g. a container with no
    zoneinfo symlink, or a platform that lays out its tz data differently).
    Never raises: an unresolvable local zone falls all the way through to
    UTC, matching this module's "never crash a run over a config/environment
    quirk" contract for every other spend knob.

    ``$TZ`` precedence (athenaeum#2255 cause 4, recorded rather than changed --
    see that issue's "Out of scope" note; changing this is a product decision
    this fix does not have the authority to make): this function does NOT
    treat ``$TZ`` as a first-class input. The PRIMARY path above reads
    ``/etc/localtime`` via :func:`os.path.realpath` unconditionally, so
    ``TZ=America/New_York`` has no effect at all while ``/etc/localtime``
    resolves to a different zone (true on every stock Linux/macOS host).
    ``$TZ`` only gets a chance to matter in the FALLBACK branch below,
    because ``datetime.now().astimezone()`` asks the platform C library for
    the local offset, and that library's own ``localtime()`` call consults
    ``$TZ`` before ``/etc/localtime`` -- so the two reads can disagree on a
    host where ``$TZ`` is exported to something other than the system zone.
    """
    try:
        link = local.system_file_target("localtime")
        marker = "zoneinfo/"
        idx = link.find(marker)
        if idx != -1:
            return ZoneInfo(link[idx + len(marker) :])
    except (OSError, ZoneInfoNotFoundError, ValueError):
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_spend_accounting_timezone(config: dict[str, Any] | None) -> tzinfo:
    """Resolve the timezone the per-day spend ceilings account against (athenaeum#1136).

    Every per-day ceiling (:func:`resolve_spend_max_tokens_per_day`,
    :func:`resolve_spend_max_usd_per_day`, and the weekly-percent derivation
    in :func:`resolve_spend_max_pct_per_day`) is enforced by
    :func:`athenaeum.spend.ceiling_tripped` against
    :func:`athenaeum.spend.spend_today`'s "since the start of the accounting
    day" window — this is the knob that decides where that day BEGINS.

    **Why this defaults to the system's local timezone, not UTC** (issue
    athenaeum#1136): a per-day ceiling is an OPERATOR budget — "how much may be
    spent today" means the operator's today. A UTC-midnight default silently
    opens the accounting window mid-evening for any operator west of UTC:
    for an operator in US Eastern time (UTC-4/-5), UTC midnight lands at
    20:00/19:00 local — squarely inside a typical evening working session —
    so that session can exhaust the WHOLE day's ceiling before a scheduled
    job firing after local midnight (but still inside the SAME UTC calendar
    day) ever gets a fresh window. That was observed in production: a
    nightly librarian run at 02:16 local inherited a ceiling an evening
    session had already exhausted three hours earlier, and compiled zero
    entities on every observed night. Defaulting to UTC would leave this
    starvation in place until an operator discovers the config key and sets
    it themselves — exactly what makes it a bug rather than a setting. An
    operator who already runs in UTC sees zero behavior change (their local
    day already equals the UTC day).

    Precedence: ``ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE`` env >
    ``spend.accounting_timezone`` yaml > the system's local timezone (see
    :func:`_system_local_timezone`). Both the env var and the yaml key take
    an IANA zone name (e.g. ``America/New_York``). A name
    :class:`~zoneinfo.ZoneInfo` cannot resolve — a typo, or a name absent
    from the running system's tzdata — WARNs and falls back to UTC rather
    than raising: a malformed timezone string must never crash a run any
    more than a malformed number does elsewhere in this module (see
    :func:`_env_number`).
    """
    env = os.environ.get("ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE")
    name: str | None = None
    source = "env"
    if env is not None and env.strip():
        name = env.strip()
    elif isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("accounting_timezone")
            if isinstance(raw, str) and raw.strip():
                name = raw.strip()
                source = "yaml"
    if name is None:
        return _system_local_timezone()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        logger.warning(
            "spend.accounting_timezone=%r (from %s) is not a valid IANA "
            "timezone name (%s) -- falling back to UTC for per-day spend "
            "accounting (issue athenaeum#1136)",
            name,
            source,
            exc,
        )
        return timezone.utc


def resolve_spend_max_tokens_per_day(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-day SUBSCRIPTION token ceiling (env > yaml > None) (athenaeum#378).

    Summed across every ledger record on the subscription path since the
    start of the current ACCOUNTING day (issue athenaeum#1136 — see
    :func:`resolve_spend_accounting_timezone`; UTC by default only when the
    operator's own local timezone is UTC), plus the current run's accrued
    tokens. Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY`` env >
    ``spend.max_tokens_per_day`` yaml > ``None`` (no ceiling). Needs the spend
    ledger: set with ``spend.ledger_enabled: false``, the configuration is refused
    at load (athenaeum#3373).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_tokens_per_day",
        "ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY",
        cast=int,
    )


#: Shipped per-run API dollar limit, applied when ``spend.max_usd_per_run`` is
#: absent (issue athenaeum#3372). Enough for an ordinary nightly run on a
#: personal corpus, low enough that a mistake is cheap.
DEFAULT_SPEND_MAX_USD_PER_RUN = 10.0
#: Shipped per-day API dollar limit, applied when ``spend.max_usd_per_day`` is
#: absent AND the spend ledger is on (a per-day limit is computed from it).
DEFAULT_SPEND_MAX_USD_PER_DAY = 20.0

#: Where a resolved dollar limit came from, for ``doctor`` / ``status`` output.
SPEND_SOURCE_ENV = "environment"
SPEND_SOURCE_RUN = "run override"  # passed to the run by its caller (athenaeum#3379)
SPEND_SOURCE_CONFIG = "config"
SPEND_SOURCE_DEFAULT = "default"
SPEND_SOURCE_NONE = "none"  # explicitly disabled, or an unusable explicit value
SPEND_SOURCE_SKIPPED = "skipped"  # per-day default skipped: spend ledger off

_SPEND_NO_LIMIT_WORDS = ("none", "null")

#: The ``spend`` config keys the dollar and token resolvers read. Named once so
#: messages that tell the operator which key to raise (the deferred-work
#: manifest header, ``doctor``) use one spelling (issue athenaeum#3407). The
#: resolvers keep the key as a literal (a generic parity test reads it from
#: their source), so ``tests/test_3407_spend_limit_reporting.py`` pins each
#: constant to the key its resolver actually reads.
SPEND_KEY_MAX_USD_PER_RUN = "max_usd_per_run"
SPEND_KEY_MAX_USD_PER_DAY = "max_usd_per_day"
SPEND_KEY_MAX_TOKENS_PER_RUN = "max_tokens_per_run"
SPEND_KEY_MAX_TOKENS_PER_DAY = "max_tokens_per_day"


class SpendLimit(NamedTuple):
    """One resolved API dollar limit: its value (``None`` = no limit) and origin."""

    value: float | None
    source: str

    @property
    def is_default(self) -> bool:
        return self.source == SPEND_SOURCE_DEFAULT


def _resolve_spend_usd_limit(
    config: dict[str, Any] | None,
    key: str,
    env_var: str,
    default: float,
    *,
    needs_ledger: bool,
) -> SpendLimit:
    """Resolve a dollar limit with a shipped default (issue athenaeum#3372).

    Precedence: env > yaml > shipped default. The environment word ``none`` or
    ``null`` (case-insensitive, padding ignored) means "no limit" and beats
    yaml. An env number above
    zero wins; an env value of zero or below, or a malformed one, is read as
    unset (its meaning before the default existed). In yaml, an ABSENT key
    takes the default, while an explicit ``null`` means no limit; an explicit
    zero, negative, boolean or non-numeric value also keeps its pre-default
    meaning (no limit). This is the one place that tells "absent" from
    "explicit null": ``load_config`` keeps a ``null`` as ``None`` under the key.
    ``needs_ledger`` marks the per-day limit, whose default is skipped when the
    spend ledger is off (the per-day total cannot be computed without it); an
    explicitly configured per-day value still applies.
    """
    if env_var == "ATHENAEUM_SPEND_MAX_USD_PER_RUN":
        # Issue athenaeum#3379: a caller's explicit per-run limit (the drain's
        # per-window budget) beats the environment and yaml alike.
        from athenaeum import run_overrides

        held = run_overrides.active()
        if held is not None and held.spend_max_usd_per_run is not None:
            return SpendLimit(held.spend_max_usd_per_run, SPEND_SOURCE_RUN)
    raw_env = os.environ.get(env_var)
    if raw_env is not None and raw_env.strip().lower() in _SPEND_NO_LIMIT_WORDS:
        return SpendLimit(None, SPEND_SOURCE_NONE)
    value = _env_number(env_var, float)
    # ``inf`` / ``1e999`` parse as floats but are not limits: reading them as
    # "no limit" would add undocumented spellings, so they fall through like
    # any malformed value (``nan`` already does, since it is not above zero).
    if value is not None and math.isfinite(value) and value > 0:
        return SpendLimit(value, SPEND_SOURCE_ENV)

    cfg = config.get("spend") if isinstance(config, dict) else None
    if isinstance(cfg, dict) and key in cfg:
        raw = cfg[key]
        if raw is None or isinstance(raw, bool):
            return SpendLimit(None, SPEND_SOURCE_NONE)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return SpendLimit(None, SPEND_SOURCE_NONE)
        if math.isfinite(value):
            if value > 0:
                return SpendLimit(value, SPEND_SOURCE_CONFIG)
            return SpendLimit(None, SPEND_SOURCE_NONE)
        # A non-finite value (``.inf``, ``.nan``) is malformed, not "no limit":
        # fall through to the default. Only ``null`` / ``none`` disable.

    if needs_ledger and not resolve_spend_ledger_enabled(config):
        return SpendLimit(None, SPEND_SOURCE_SKIPPED)
    return SpendLimit(default, SPEND_SOURCE_DEFAULT)


def spend_usd_per_run_limit(config: dict[str, Any] | None) -> SpendLimit:
    """The per-run dollar limit in force and where it came from (athenaeum#3372)."""
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_run",
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        DEFAULT_SPEND_MAX_USD_PER_RUN,
        needs_ledger=False,
    )


def spend_usd_per_day_limit(config: dict[str, Any] | None) -> SpendLimit:
    """The per-day dollar limit in force and where it came from (athenaeum#3372)."""
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_day",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
        DEFAULT_SPEND_MAX_USD_PER_DAY,
        needs_ledger=True,
    )


def invalid_spend_usd_limit_values(
    config: dict[str, Any] | None,
) -> list[tuple[str, Any]]:
    """Dollar-limit keys present in yaml with a value that is not a usable limit.

    A usable value is a positive finite number, ``null``, or one of the
    documented no-limit words (``none`` / ``null``, case-insensitive). Anything
    else (a typo such as ``1O``, zero, a negative number, a boolean, ``.inf``)
    does not set the limit the operator meant, so ``doctor`` warns on it
    (issue athenaeum#3407). Returns ``(key, raw value)`` pairs, per-run first.
    """
    cfg = config.get("spend") if isinstance(config, dict) else None
    if not isinstance(cfg, dict):
        return []
    bad: list[tuple[str, Any]] = []
    for key in (SPEND_KEY_MAX_USD_PER_RUN, SPEND_KEY_MAX_USD_PER_DAY):
        if key not in cfg:
            continue
        raw = cfg[key]
        if raw is None:
            continue
        if isinstance(raw, str) and raw.strip().lower() in _SPEND_NO_LIMIT_WORDS:
            continue
        if not isinstance(raw, bool):
            try:
                if math.isfinite(float(raw)) and float(raw) > 0:
                    continue
            except (TypeError, ValueError):
                pass
        bad.append((key, raw))
    return bad


def spend_limit_fields(limit: SpendLimit) -> dict[str, Any]:
    """Machine-readable form of one dollar limit (issue athenaeum#3407).

    ``amount`` is dollars, or ``None`` for no limit; ``source`` is one of
    ``environment``, ``config``, ``default``, ``none`` (explicitly disabled or
    unusable value) or ``skipped`` (per-day default skipped, ledger off);
    ``is_default`` is True when the shipped default applies.
    """
    return {
        "amount": limit.value,
        "source": limit.source,
        "is_default": limit.is_default,
    }


_SPEND_SHIPPED_DEFAULTS = {
    "per-run": DEFAULT_SPEND_MAX_USD_PER_RUN,
    "per run": DEFAULT_SPEND_MAX_USD_PER_RUN,
    "per-day": DEFAULT_SPEND_MAX_USD_PER_DAY,
    "per day": DEFAULT_SPEND_MAX_USD_PER_DAY,
}


#: Qualifier ``doctor`` / ``status`` add when the GLOBAL provider is not
#: metered per call. The limit is still in force for a per-step provider
#: override to the metered API and for ``athenaeum drain``, so the value is
#: always printed (athenaeum#3372); this only says where it bites.
SPEND_NON_METERED_QUALIFIER = (
    "applies to metered API calls, which this configuration makes only for "
    "per-step overrides and drain"
)


def format_spend_limit(
    label: str, limit: SpendLimit, *, metered: bool = True
) -> str:
    """One human line for a dollar limit in force, shared by ``doctor`` and ``status``.

    Says whether the value is the shipped default, so the operator can tell a
    limit they chose from one they inherited (issue athenaeum#3372).
    """
    if limit.source == SPEND_SOURCE_SKIPPED:
        return f"{label}: no limit (default skipped: the spend ledger is off)"
    if limit.value is None:
        return f"{label}: no limit (set explicitly)"
    origin = {
        SPEND_SOURCE_DEFAULT: "default",
        SPEND_SOURCE_ENV: "set in the environment",
        SPEND_SOURCE_RUN: "set by the caller of this run",
        SPEND_SOURCE_CONFIG: "set in athenaeum.yaml",
    }[limit.source]
    shipped = _SPEND_SHIPPED_DEFAULTS.get(label)
    if limit.source != SPEND_SOURCE_DEFAULT and limit.value == shipped:
        # The ``init`` template writes the shipped values, so a fresh config
        # holds exactly the default: say so rather than hiding it as "custom".
        origin = f"default value, {origin}"
    if not metered:
        origin = f"{origin}; {SPEND_NON_METERED_QUALIFIER}"
    return f"{label}: ${limit.value:.2f} ({origin})"


def resolve_spend_max_usd_per_run(config: dict[str, Any] | None) -> float | None:
    """Resolve the per-run API DOLLAR ceiling (env > yaml > 10.0) (athenaeum#378, athenaeum#3372).

    A run served by the metered ``anthropic`` API path is constrained in real
    dollars. When set and the run's estimated USD reaches it, the pass stops
    early and loudly. Absent keys take the shipped default of 10 US dollars;
    ``null`` in yaml or the word ``none`` in the environment variable means no
    limit. Precedence: ``ATHENAEUM_SPEND_MAX_USD_PER_RUN`` env >
    ``spend.max_usd_per_run`` yaml > ``10.0``.
    """
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_run",
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        DEFAULT_SPEND_MAX_USD_PER_RUN,
        needs_ledger=False,
    ).value


def resolve_spend_max_usd_per_day(config: dict[str, Any] | None) -> float | None:
    """Resolve the per-day API DOLLAR ceiling (env > yaml > 20.0) (athenaeum#378, athenaeum#3372).

    Summed across every ledger record on the metered API path since the
    start of the current ACCOUNTING day (issue athenaeum#1136 — see
    :func:`resolve_spend_accounting_timezone`; UTC by default only when the
    operator's own local timezone is UTC), plus the current run's accrued
    USD. An absent key takes the shipped default of 20 US dollars, but only
    while the spend ledger is on; ``null`` in yaml or the word ``none`` in the
    environment variable means no limit. Precedence:
    ``ATHENAEUM_SPEND_MAX_USD_PER_DAY`` env > ``spend.max_usd_per_day`` yaml >
    ``20.0`` (ledger on) or ``None`` (ledger off). Needs the spend ledger: set
    explicitly with ``spend.ledger_enabled: false``, the configuration is refused
    at load (athenaeum#3373); only the default is skipped.
    """
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_day",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
        DEFAULT_SPEND_MAX_USD_PER_DAY,
        needs_ledger=True,
    ).value


def resolve_spend_weekly_token_limit(config: dict[str, Any] | None) -> int | None:
    """Resolve the operator-declared SUBSCRIPTION weekly token limit (athenaeum#785).

    Claude Code subscription limits are rolling-window and are not exposed to
    athenaeum as a readable quota, so there is no denominator to derive a
    percentage ceiling from until the operator states one. This value is that
    denominator — combined with :func:`resolve_spend_max_pct_per_day` it
    produces an effective daily subscription token ceiling of
    ``weekly_token_limit / 7 * (max_pct_per_day / 100)`` (see
    :func:`athenaeum.spend.ceiling_tripped`). On its own (the other knob
    unset) it does nothing — strictly opt-in, like the subscription token
    ceilings. (The API dollar limits are the exception: they ship defaults.)
    Precedence: ``ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT`` env >
    ``spend.weekly_token_limit`` yaml > ``None`` (no ceiling).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "weekly_token_limit",
        "ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT",
        cast=int,
    )


def resolve_spend_max_pct_per_day(config: dict[str, Any] | None) -> float | None:
    """Resolve the max-percent-of-weekly-allowance-per-day knob (athenaeum#785).

    Paired with :func:`resolve_spend_weekly_token_limit`: this is the percentage
    taken OF that weekly figure to produce a daily subscription token ceiling.
    On its own (the weekly limit unset) it does nothing — there is no
    denominator to apply a percentage to, so setting only one of the two knobs
    leaves behavior unchanged, exactly like every other ceiling's opt-in
    contract. Precedence: ``ATHENAEUM_SPEND_MAX_PCT_PER_DAY`` env >
    ``spend.max_pct_per_day`` yaml > ``None`` (no ceiling). Needs the spend
    ledger: paired with a weekly limit and ``spend.ledger_enabled: false``, the
    configuration is refused at load (athenaeum#3373).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_pct_per_day",
        "ATHENAEUM_SPEND_MAX_PCT_PER_DAY",
        cast=float,
    )


def spend_per_day_limits_without_ledger(config: dict[str, Any] | None) -> list[str]:
    """Per-day limits the operator SET while the spend ledger is off (athenaeum#3373).

    A per-day limit adds earlier spend from the spend ledger. With the ledger
    off there is none, so the limit would count only the current run and read
    stronger than it is. Returns one label per such limit, empty when the ledger
    is on or no per-day limit was set.

    "Set" means chosen by the operator, in ``athenaeum.yaml`` or in the
    environment (both beat the default, as in every resolver): a usable
    ``max_usd_per_day`` or ``max_tokens_per_day``, or a ``max_pct_per_day``
    together with a ``weekly_token_limit`` (the pair that makes the percentage a
    ceiling; one alone limits nothing). A limit that is only the shipped default
    is not listed: it is skipped with a notice instead (athenaeum#3372). An
    explicit ``null`` / ``none`` or an unusable value sets no limit and is not
    listed. The ledger's own state is read through
    :func:`resolve_spend_ledger_enabled`, so the environment counts there too.
    """
    if resolve_spend_ledger_enabled(config):
        return []
    found: list[str] = []
    day_usd = spend_usd_per_day_limit(config)
    if day_usd.value is not None and day_usd.source in (SPEND_SOURCE_ENV, SPEND_SOURCE_CONFIG):
        found.append(f"spend.{SPEND_KEY_MAX_USD_PER_DAY}")
    if resolve_spend_max_tokens_per_day(config) is not None:
        found.append(f"spend.{SPEND_KEY_MAX_TOKENS_PER_DAY}")
    if (
        resolve_spend_max_pct_per_day(config) is not None
        and resolve_spend_weekly_token_limit(config) is not None
    ):
        found.append("spend.max_pct_per_day")
    return found


def spend_per_day_ledger_message(limits: list[str]) -> str:
    """The configuration error for *limits* from :func:`spend_per_day_limits_without_ledger`."""
    return (
        f"{', '.join(limits)} set while spend.ledger_enabled is false: a per-day limit "
        "adds up earlier spend from the spend ledger, so with the ledger off it would "
        "count only the current run. Turn the ledger back on (spend.ledger_enabled: true, "
        "or unset ATHENAEUM_SPEND_LEDGER_ENABLED), or remove the per-day limit"
    )


def check_spend_per_day_needs_ledger(config: dict[str, Any] | None) -> None:
    """Refuse a per-day spending limit set while the spend ledger is off (athenaeum#3373).

    Raises :class:`StorageConfigError` naming the limit key(s) and
    ``spend.ledger_enabled``, so a limit that reads as a daily cap but counts only
    one run stops at configuration load. A per-day default is not refused: it is
    skipped (:func:`spend_usd_per_day_limit`). See
    :func:`spend_per_day_limits_without_ledger` for what counts as set.
    """
    limits = spend_per_day_limits_without_ledger(config)
    if limits:
        raise StorageConfigError(spend_per_day_ledger_message(limits))


#: Default headroom-warning threshold (issue athenaeum#926): a run that ends at
#: or above this percentage of EITHER API dollar ceiling
#: (:func:`resolve_spend_max_usd_per_run` / :func:`resolve_spend_max_usd_per_day`)
#: gets a warning before the ceiling itself trips. See
#: :func:`resolve_spend_warning_threshold_pct`.
DEFAULT_SPEND_WARNING_THRESHOLD_PCT = 75.0


def resolve_spend_warning_threshold_pct(config: dict[str, Any] | None) -> float:
    """Resolve the spend-headroom warning threshold, as a percent of either
    API dollar cap (issue athenaeum#926).

    Unlike the ceilings above, this knob is NOT opt-in — it always resolves to
    a usable value (:data:`DEFAULT_SPEND_WARNING_THRESHOLD_PCT` when unset),
    because the warning it gates is meant to fire by default the first time a
    run gets close to a dollar limit in force (the shipped defaults count);
    there is nothing to warn about only when both ``max_usd_per_run`` and
    ``max_usd_per_day`` are switched off (see :func:`athenaeum.spend.spend_headroom`,
    which reports a distinct "not configured" state for that case rather than
    reading as 0% or 100% consumed). Precedence:
    ``ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT`` env > ``spend.warning_threshold_pct``
    yaml > ``75.0``. A ``bool`` / non-numeric / ``<= 0`` value (env or yaml)
    falls through to the default — a zero/negative threshold would warn on
    every run, including one that spent nothing. No seed in ``_DEFAULTS``
    (issue athenaeum#231), matching every other spend knob in this module.
    """
    value = _env_number("ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT", float)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("warning_threshold_pct")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_SPEND_WARNING_THRESHOLD_PCT


#: Code default for the classify-model knob (env ``ATHENAEUM_CLASSIFY_MODEL`` >
#: yaml ``models.classify`` > this literal, via :func:`resolve_model`).
#: Single-sourced HERE (issue athenaeum#640) rather than in :mod:`athenaeum.tiers`:
#: ``contradictions``, ``reasoning_tiers``, ``query_topics`` and ``claim_kind``
#: all read it, and importing it top-level from the L4 ``tiers`` hub was the
#: ``contradictions`` -> ``tiers`` back-edge that pinned the
#: ``{answers, contradictions, resolutions, tiers}`` residual import SCC (athenaeum#545
#: audit M8). ``config`` is a low leaf every reader can depend on acyclically.
DEFAULT_CLASSIFY_MODEL = "claude-haiku-4-5-20251001"

#: Code default for the ``reasoning_t2`` model knob (athenaeum#2647). Lives here, not
#: in ``reasoning_tiers``, so :mod:`athenaeum.relevance_classify` (reached from
#: ``batch``) can resolve the reasoning tier's model without importing the
#: module whose import graph would close a cycle through ``batch``.
#: ``reasoning_tiers.DEFAULT_T2_MODEL`` is this same value.
DEFAULT_REASONING_T2_MODEL = "claude-opus-4-8"  # Opus 4.8 (was 4.1, retiring; athenaeum#633)

#: Code default for the verify-model knob (issue athenaeum#1717's proposer/
#: verifier split): a stronger model re-checks a sample of the cheap
#: classify-knob model's proposals. Same env>yaml>literal resolution via
#: :func:`resolve_model`, knob name ``"verify"``.
DEFAULT_VERIFY_MODEL = "claude-sonnet-5"


def resolve_model(
    knob: str,
    env_var: str,
    default: str,
    config: dict[str, Any] | None = None,
) -> str:
    """Resolve a model id from env > yaml ``models.<knob>`` > code default.

    Issue athenaeum#232. Mirrors :func:`athenaeum.run_settings.librarian_max_api_calls`:
    the env var wins over the yaml key so an operator can swap a model for a
    single run without editing config, and the yaml key is read only when
    the operator actually set it — no seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-string or blank yaml values fall through to *default*. The
    contradiction-resolver model routes through here too, via
    :func:`athenaeum.resolutions._get_model` (knob ``resolve``), passing
    :data:`athenaeum.resolutions.DEFAULT_RESOLVE_MODEL` straight through as
    *default* -- the legacy ``resolve.model`` yaml key it used to thread in
    below ``models.resolve`` was removed in athenaeum#2463.
    """
    env = os.environ.get(env_var)
    if env:
        return env
    if isinstance(config, dict):
        models = config.get("models")
        if isinstance(models, dict):
            raw = models.get(knob)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return default


def get_classify_model(config: dict[str, Any] | None = None) -> str:
    """The ``classify`` knob's model: env ``ATHENAEUM_CLASSIFY_MODEL`` > yaml
    ``models.classify`` > :data:`DEFAULT_CLASSIFY_MODEL` (issue athenaeum#232).

    The one definition behind ``tiers``, ``claim_kind`` and ``decay_bucket``'s
    ``_get_classify_model`` (athenaeum#3385)."""
    return resolve_model("classify", "ATHENAEUM_CLASSIFY_MODEL", DEFAULT_CLASSIFY_MODEL, config)


def resolve_model_rates(
    config: dict[str, Any] | None,
) -> dict[str, tuple[float, float]]:
    """Resolve the per-MTok pricing table from ``athenaeum.yaml``'s ``pricing:``
    section (issue athenaeum#783).

    ``pricing.<prefix>: [input_usd_per_mtok, output_usd_per_mtok]`` — the SAME
    longest-prefix-match convention :func:`athenaeum.models._rates_for_model`
    already uses for the code-default table (issue athenaeum#247), so a dated model id
    (``claude-sonnet-4-6-20260301``) still resolves via the shortest prefix
    that matches. Only a yaml layer exists for this knob — no env-var
    override (a whole pricing TABLE is not the single scalar the existing
    ``ATHENAEUM_*`` env convention fits) and, deliberately, no per-prefix code
    default merged in HERE: this function returns EXACTLY what
    ``athenaeum.yaml`` says, nothing more. See
    :func:`athenaeum.models.configure_model_rates` for what an empty return
    does at the call site (falls back to the code-default table WHOLESALE,
    not per missing prefix) and the athenaeum#783 issue's "Design decision" for why a
    per-prefix merge (yaml overlaying the code table, which stays the floor
    for anything yaml omits) was rejected: an omission in yaml would keep
    silently reading the code default — the invisible second source of truth
    the athenaeum#783 startup preflight (:func:`preflight_model_rates`) exists to kill
    for a model a run actually resolves to.

    Schema contract (athenaeum#783 "Schema note for the implementer"): **one rate per
    prefix, no mode dimension.** A prefix key cannot express a time-boxed
    promo rate (Sonnet 5's introductory $2/$10 through 2026-08-31 — Occam
    decision 2026-07-31, deliberately not encoded: a prefix-keyed rate cannot
    expire, so a promo would go silently wrong the day it ends) or a
    per-request-mode rate (Opus 5's ``speed: "fast"`` $10/$50 — athenaeum does
    not use fast mode). Both are explicitly out of scope for athenaeum#783; if either is
    ever needed, it is a schema change here (e.g. a mode-keyed sub-block), not
    a workaround layered on top of this function.

    Malformed entries WARN and are REJECTED (excluded from the returned
    dict — treated as unset for that prefix), mirroring
    :func:`athenaeum.provider.resolve_max_tokens`'s malformed-override
    convention rather than inventing a new one: wrong arity (not exactly 2
    elements), a non-numeric element, a ``bool`` element (``bool`` is an
    ``int`` subclass — ``[true, false]`` must not silently become
    ``[1.0, 0.0]``), or a negative rate.
    """
    rates: dict[str, tuple[float, float]] = {}
    if not isinstance(config, dict):
        return rates
    pricing_cfg = config.get("pricing")
    if not isinstance(pricing_cfg, dict):
        return rates
    for prefix, raw in pricing_cfg.items():
        if not isinstance(prefix, str) or not prefix.strip():
            continue
        if (
            not isinstance(raw, list)
            or len(raw) != 2
            or any(isinstance(v, bool) for v in raw)
            or not all(isinstance(v, (int, float)) for v in raw)
        ):
            logger.warning(
                "Ignoring malformed pricing entry for %r: expected "
                "[input_usd_per_mtok, output_usd_per_mtok], got %r",
                prefix,
                raw,
            )
            continue
        input_rate, output_rate = float(raw[0]), float(raw[1])
        if input_rate < 0 or output_rate < 0:
            logger.warning(
                "Ignoring pricing entry for %r with a negative rate: %r",
                prefix,
                raw,
            )
            continue
        rates[prefix.strip()] = (input_rate, output_rate)
    return rates


def preflight_model_rates(resolved_models: Iterable[tuple[str, str]]) -> str | None:
    """Return a startup error message if any RESOLVED model has no per-MTok
    price, else ``None`` (issue athenaeum#783).

    Mirrors :func:`athenaeum.provider.preflight_provider`'s pattern: validate
    at startup and fail LOUDLY (rc 1) rather than letting an unpriced model
    silently resolve to the blended fallback at cost-calculation time — the
    direction that errs DOWNWARD and disarms a spend ceiling (the athenaeum#777
    Fable/Mythos incident under-reported spend 6.67x this exact way, before it
    was caught and fixed by hand).

    *resolved_models* is ``(knob, model_id)`` pairs — e.g.
    ``[("classify", "claude-haiku-4-5-20251001"), ("write", "claude-sonnet-5"),
    ...]`` — the model id each LLM-serving knob resolves to for THIS run,
    via that knob's own env > yaml > default precedence, unchanged. The
    CALLER assembles this list (this module must not import the L3+
    knob-resolver modules — ``tiers``, ``contradictions``, ``query_topics``,
    ``resolutions``, ``reasoning_tiers`` — per the module docstring's
    layering rule; see :func:`athenaeum.librarian._resolve_run_models`),
    normally right after calling :func:`athenaeum.models.configure_model_rates`
    so this check runs against the table the run will actually price against.

    Checks :func:`athenaeum.models.model_has_price` — a real longest-prefix
    match against the ACTIVE table with NO blended fallback — the same test
    a miss would otherwise (silently) fail at cost-calculation time.
    """
    unpriced = [
        (knob, model) for knob, model in resolved_models if model and not model_has_price(model)
    ]
    if not unpriced:
        return None
    detail = "; ".join(
        f"knob {knob!r} resolved to model {model!r} — set pricing.{model} "
        "(or a shorter matching prefix) in athenaeum.yaml"
        for knob, model in unpriced
    )
    return (
        "the following resolved model(s) have no per-MTok price and would "
        f"silently under-report spend via the blended fallback: {detail}. "
        "Refusing to start (issue athenaeum#783)."
    )
