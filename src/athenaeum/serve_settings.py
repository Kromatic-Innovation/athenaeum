# SPDX-License-Identifier: Apache-2.0
"""Settings for ``athenaeum serve`` (tier 1).

The resolvers for the serve-time profile and tool pins (``serve.profile``,
``serve.tools``, ``serve.sensitive_reads``), the transport
(``serve.transport``, ``serve.host``, ``serve.port``), the OAuth 2.1
resource-server pins (``serve.auth.*``) and the remote audit log
(``serve.audit_log``), moved out of :mod:`athenaeum.config` (athenaeum#3341).
Behaviour is unchanged: same keys, same defaults, same errors.
:mod:`athenaeum.config` imports every resolver and constant here back, so
``from athenaeum.config import resolve_serve_auth_issuer`` keeps working.

The ``serve.auth.*`` resolvers validate against a few names that used to live
in :mod:`athenaeum.access.serve_auth` and that ``config`` imported function-locally
from there: :class:`ServeAuthError`, :func:`normalize_identities`,
:func:`parse_scope_pair` (with :data:`SCOPE_ROLES`), :func:`parse_seconds`,
:data:`DEFAULT_CLOCK_LEEWAY` and :data:`DEFAULT_JWKS_REFETCH_INTERVAL`. A
settings module may not import the access group, so they are defined here and
:mod:`athenaeum.access.serve_auth` imports them from this module (and still offers
them under its own name).

This module imports only :mod:`athenaeum.config_core` and tier 0 modules
(:mod:`athenaeum.remote_policy`, function-locally as before); it never imports
:mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from athenaeum.config_core import _REMOVED_CONFIG_KEYS, _env_number, logger

#: The two keys ``serve.auth.scopes`` accepts, and the only two. Spelled as a
#: mapping rather than an ordered pair so a swapped pair is impossible to
#: express: a two-element list would make ``[write, read]`` a silent privilege
#: inversion, which is the one direction this knob must never fail in.
SCOPE_ROLES: tuple[str, ...] = ("read", "write")


#: Default minimum interval, in seconds, between key-set fetches triggered by
#: a token whose ``kid`` is not in the cache (``serve.auth.jwks_refetch_interval``).
DEFAULT_JWKS_REFETCH_INTERVAL = 60


#: Default clock-skew allowance, in seconds, applied to ``nbf`` / ``iat`` (a
#: token minted by an issuer whose clock runs slightly ahead of this host's
#: must not be refused for it). Configurable via ``serve.auth.clock_leeway``;
#: 60 s is the conventional JWT-library default.
DEFAULT_CLOCK_LEEWAY = 60


class ServeAuthError(ValueError):
    """Raised when the ``serve.auth.*`` configuration is invalid or incomplete.

    Fail-loud, mirroring :class:`athenaeum.remote_policy.RemotePolicyError`
    and :class:`athenaeum.screening.ScreeningConfigError` — the posture every
    serve-time safety pin in this codebase takes. A half-configured resource
    server is the dangerous case, not the annoying one: an issuer with no
    audience to pin, or an audience with no issuer to trust, would otherwise
    resolve to "no auth" and lift the non-loopback bind refusal on a server
    that verifies nothing. ``athenaeum serve`` catches this and exits non-zero
    BEFORE anything binds.
    """


def parse_seconds(raw: object, source: str, *, minimum: int) -> int:
    """Validate a whole-number seconds setting, raising :class:`ServeAuthError`.

    Accepts an int or a base-10 integer string (env var spelling); refuses a
    bool (``true`` would otherwise read as ``1``), a float and anything below
    *minimum*.
    """
    value: object = raw
    if isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            value = raw
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ServeAuthError(
            f"{source}={raw!r} must be a whole number of seconds >= {minimum}."
        )
    return value


def normalize_identities(values: Iterable[object]) -> frozenset[str]:
    """Trim, case-fold and de-duplicate an identity allowlist.

    :meth:`ServeAuth.identity_of` folds the CLAIM side to match, for both
    accepted shapes. Keeping the two sides in step is the whole point: an
    earlier revision folded only the entries and the ``email`` claim, which
    meant an issuer minting a mixed-case subject identifier (Okta's user ids
    are the live example) could never be allowlisted at all — every valid
    token from it got a 401 for a reason visible nowhere in the operator's
    configuration. Caught in review of PR athenaeum#2420.

    Folding ``sub`` does make the allowlist case-INSENSITIVE for subject
    identifiers, which OIDC defines as case-sensitive, so the trade is stated
    rather than assumed: it would matter only for an issuer that mints two
    DISTINCT subjects differing solely in case, which no identity provider
    does — a subject identifier is an opaque unique string, not a name. The
    failure it prevents is real and the failure it admits is hypothetical, and
    an allowlist that silently misses on capitalisation fails by locking the
    operator out of their own server.
    """
    out: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ServeAuthError(
                f"serve.auth.allowed_identities entry {value!r} is not a string; "
                "expected a `sub` value or an email address."
            )
        folded = value.strip().casefold()
        if folded:
            out.add(folded)
    return frozenset(out)


def parse_scope_pair(raw: object, source: str) -> dict[str, str]:
    """Validate a ``serve.auth.scopes`` value into ``{"read": ..., "write": ...}``.

    Two spellings, because the setting has to survive three transports with
    very different shapes:

    - a MAPPING (``{read: ..., write: ...}``), which is what the setting looks
      like in ``athenaeum.yaml``;
    - a ``read=<name>,write=<name>`` STRING, which is what fits in a CLI flag
      and an environment variable.

    Both keys are required in both spellings. A single name is refused rather
    than applied to both roles, and an unknown key is refused rather than
    ignored — the failure a silently-dropped ``wrte=`` typo produces is a
    server where every write tool accepts the read scope.

    Args:
        raw: The value as it arrived from one tier.
        source: Which tier it arrived from, for the error message.
    """
    if isinstance(raw, Mapping):
        pairs = {str(name): value for name, value in raw.items()}
    elif isinstance(raw, str):
        pairs = {}
        for chunk in raw.split(","):
            if not chunk.strip():
                continue
            name, separator, value = chunk.partition("=")
            if not separator:
                raise ServeAuthError(
                    f"{source}={raw!r} is not a scope pair; expected "
                    f"`read=<name>,write=<name>`."
                )
            pairs[name.strip().casefold()] = value
    else:
        raise ServeAuthError(
            f"{source}={raw!r} must be a mapping with `read` and `write` keys, "
            "or a `read=<name>,write=<name>` string."
        )

    unknown = sorted(name for name in pairs if name not in SCOPE_ROLES)
    if unknown:
        raise ServeAuthError(
            f"{source} names unknown scope role(s) {unknown}; expected exactly "
            f"{list(SCOPE_ROLES)}."
        )
    out: dict[str, str] = {}
    for role in SCOPE_ROLES:
        scope_name = pairs.get(role)
        if not isinstance(scope_name, str) or not scope_name.strip():
            raise ServeAuthError(
                f"{source} must name a non-empty scope for {role!r}; both "
                f"{list(SCOPE_ROLES)} are required so neither role silently "
                "falls back to the other's name."
            )
        out[role] = scope_name.strip()
    return out


def _normalize_audience_roles(values: Any) -> set[str]:
    """Case-fold, trim, and drop empties from an iterable of names or ids."""
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {v.strip().lower() for v in values if isinstance(v, str) and v.strip()}


def resolve_serve_profile(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the serve-time profile preset (issue athenaeum#2383).

    Returns a validated :data:`athenaeum.remote_policy.VALID_SERVE_PROFILES`
    member, or ``None`` for no profile — which keeps every existing install
    unchanged. ``remote`` is the one profile today: it presets the serve-time
    tool allowlist and the excluded-fields pin for a server exposed to a
    third-party host (see :mod:`athenaeum.remote_policy`).

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --profile`` flag.
    - ``ATHENAEUM_SERVE_PROFILE`` — env var.
    - ``serve.profile`` — yaml string.
    - ``None`` — no profile.

    Raises :class:`athenaeum.remote_policy.RemotePolicyError` on an
    unrecognized value rather than warning and falling back, so
    ``athenaeum serve`` exits non-zero at startup instead of serving a WIDER
    surface than the operator asked for — the same fail-loud posture
    :func:`resolve_screening` takes for the other serve-time safety pin, and
    the documented exception to this module's warn-and-fall-back policy for
    a knob whose silent default has a safety cost. No seed in ``_DEFAULTS``
    so the code default stays reachable.
    """
    from athenaeum.remote_policy import VALID_SERVE_PROFILES, RemotePolicyError

    raw: str | None = None
    source = "serve.profile"
    if cli_value is not None:
        raw = cli_value
        source = "--profile"
    else:
        env = os.environ.get("ATHENAEUM_SERVE_PROFILE")
        if env is not None:
            raw = env
            source = "ATHENAEUM_SERVE_PROFILE"
        elif isinstance(config, dict):
            serve_cfg = config.get("serve")
            if isinstance(serve_cfg, dict):
                candidate = serve_cfg.get("profile")
                if isinstance(candidate, str):
                    raw = candidate
                elif candidate is not None:
                    # A non-string value (`serve.profile: true`, a number, a
                    # list) must not fall through to "no profile": that would
                    # serve the FULL surface on a typo, the one direction a
                    # safety pin must never fail in. Same fail-loud rule as
                    # `resolve_serve_sensitive_reads` below. (Seer review on
                    # PR athenaeum#2416.)
                    raise RemotePolicyError(
                        f"serve.profile={candidate!r} must be a string naming "
                        f"one of {sorted(VALID_SERVE_PROFILES)}."
                    )

    if raw is None or not raw.strip():
        # An explicitly EMPTY value at any tier means "no profile", matching
        # the empty-means-unset convention of the sibling serve knobs rather than
        # erroring on a blank flag.
        return None
    profile = raw.strip().lower()
    if profile not in VALID_SERVE_PROFILES:
        raise RemotePolicyError(
            f"{source}={raw!r} is not a valid serve profile; expected one of "
            f"{sorted(VALID_SERVE_PROFILES)}."
        )
    return profile


def resolve_serve_tools(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> frozenset[str] | None:
    """Resolve the serve-time tool ALLOWLIST (issue athenaeum#2383).

    Returns the set of MCP tool names this server process may register, or
    ``None`` for no allowlist (every tool, the existing behaviour). A tool
    outside a non-``None`` allowlist is never registered, so it is ABSENT
    from ``tools/list`` rather than present and refusing — see
    :mod:`athenaeum.remote_policy`.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --tools`` flag's comma-separated
      value.
    - ``ATHENAEUM_SERVE_TOOLS`` — comma-separated env var.
    - ``serve.tools`` — a yaml list (or comma string).
    - ``None`` — no allowlist.

    Names are trimmed and case-folded but NOT validated here: whether a name
    is a real tool is only knowable from what ``create_server`` actually
    registers, so that check lives at startup in
    :meth:`athenaeum.remote_policy.RemotePolicy.validate_tool_names` rather
    than against a constant in this module that could drift. An explicitly
    EMPTY value resolves to ``None`` (no allowlist) for the same reason
    the sibling serve knobs treat a blank flag as unset — to narrow the
    served surface you must name at least one tool. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        names = _normalize_audience_roles(cli_value.split(","))
        return frozenset(names) or None

    env = os.environ.get("ATHENAEUM_SERVE_TOOLS")
    if env is not None:
        names = _normalize_audience_roles(env.split(","))
        return frozenset(names) or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            raw = serve_cfg.get("tools")
            if isinstance(raw, str):
                return frozenset(_normalize_audience_roles(raw.split(","))) or None
            if raw is not None and not isinstance(raw, (list, tuple, set)):
                # Fail loud rather than fall through to "no allowlist": a
                # `serve.tools: recall` typo'd as a scalar non-string, or a
                # mapping, would otherwise serve the FULL tool set. Same rule
                # as `resolve_serve_profile`. An EMPTY list stays "unset" --
                # that is this knob's documented convention, not a typo.
                from athenaeum.remote_policy import RemotePolicyError

                raise RemotePolicyError(
                    f"serve.tools={raw!r} must be a list of tool names or a "
                    "comma-separated string."
                )
            return frozenset(_normalize_audience_roles(raw)) or None
    return None


def resolve_serve_sensitive_reads(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> bool | None:
    """Resolve the serve-time sensitive-reads pin (issues athenaeum#2383, athenaeum#3163).

    Returns ``True`` (sensitive values are resolvable, the historical
    behaviour), ``False`` (withheld), or ``None`` for "not set" — which lets
    :func:`athenaeum.remote_policy.build_remote_policy` fall back to the
    active profile's default (``off`` under ``remote``) and keeps a server
    with no serve-time pins at all unchanged. A plain ``bool`` could not
    express that third state.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --sensitive-reads`` flag.
    - ``ATHENAEUM_SERVE_SENSITIVE_READS`` — env var.
    - ``serve.sensitive_reads`` — yaml string.
    - ``None`` — not set.

    The names this setting had before its rename are removed and each is
    refused with the replacement named: the ``ATHENAEUM_SERVE_EXCLUDED_FIELDS``
    env var and the ``serve.excluded_fields`` yaml key (see
    ``_REMOVED_CONFIG_KEYS``). The ``--excluded-fields`` flag is refused by
    ``cli.main`` before any parser runs (athenaeum#3378).

    The vocabulary is the words ``off`` / ``on``
    (:data:`athenaeum.remote_policy.VALID_SENSITIVE_READS_VALUES`), not a
    bool, so YAML's permissive truthiness cannot quietly pick a side on a
    PII-egress boundary; anything else raises
    :class:`athenaeum.remote_policy.RemotePolicyError` and
    ``athenaeum serve`` exits non-zero, exactly as
    :func:`resolve_serve_profile` does. No seed in ``_DEFAULTS``.
    """
    from athenaeum.remote_policy import (
        VALID_SENSITIVE_READS_VALUES,
        RemotePolicyError,
    )

    if isinstance(config, dict):
        legacy_serve_cfg = config.get("serve")
        if isinstance(legacy_serve_cfg, dict) and "excluded_fields" in legacy_serve_cfg:
            raise RemotePolicyError(
                _REMOVED_CONFIG_KEYS["serve.excluded_fields"]
            )

    legacy_env = os.environ.get("ATHENAEUM_SERVE_EXCLUDED_FIELDS")
    if legacy_env is not None:
        raise RemotePolicyError(
            "ATHENAEUM_SERVE_EXCLUDED_FIELDS was removed in 0.33.0; use "
            "ATHENAEUM_SERVE_SENSITIVE_READS (same values)."
        )

    raw: str | None = None
    source = "serve.sensitive_reads"
    if cli_value is not None:
        raw = cli_value
        source = "--sensitive-reads"
    else:
        env = os.environ.get("ATHENAEUM_SERVE_SENSITIVE_READS")
        if env is not None:
            raw = env
            source = "ATHENAEUM_SERVE_SENSITIVE_READS"
        elif isinstance(config, dict):
            serve_cfg = config.get("serve")
            if isinstance(serve_cfg, dict):
                candidate = serve_cfg.get("sensitive_reads")
                if isinstance(candidate, str):
                    raw = candidate
                elif candidate is not None:
                    # A bare `serve.sensitive_reads: false` is YAML's bool, not
                    # this knob's vocabulary. Reject it rather than guessing
                    # which of off/on the operator meant -- a wrong guess here
                    # is a PII egress.
                    raise RemotePolicyError(
                        f"serve.sensitive_reads={candidate!r} must be one of "
                        f"{list(VALID_SENSITIVE_READS_VALUES)} (as a quoted "
                        "string), not a YAML boolean."
                    )

    if raw is None or not raw.strip():
        # An explicitly EMPTY value at any tier means "not set", matching
        # `resolve_serve_profile` rather than erroring
        # on the `ATHENAEUM_SERVE_SENSITIVE_READS=` unset idiom.
        return None
    value = raw.strip().lower()
    if value not in VALID_SENSITIVE_READS_VALUES:
        raise RemotePolicyError(
            f"{source}={raw!r} is not a valid sensitive-reads setting; "
            f"expected one of {list(VALID_SENSITIVE_READS_VALUES)}."
        )
    return value == "on"


# Issue athenaeum#2382: the `athenaeum serve` transport knobs. Appended at EOF
# per this module's own convention, and each reads its nested yaml path INLINE
# (`config.get("serve")` then `.get("<leaf>")`) rather than through a shared
# helper, so the path is discoverable from each resolver's own source.
# `stdio` stays the shipped default, so an install that sets none of these
# three keys resolves exactly the behaviour that predates the HTTP transport.


#: The closed vocabulary ``serve.transport`` / ``ATHENAEUM_SERVE_TRANSPORT``
#: accept (issue athenaeum#2382). ``stdio`` is the historical transport (one
#: server process per client, spoken over the process's own stdin/stdout);
#: ``http`` is FastMCP's streamable-HTTP transport, which BINDS A SOCKET and
#: is therefore opt-in. Deliberately NOT the wider set FastMCP itself accepts
#: (``sse``, and ``streamable-http`` as a second spelling of ``http``): the
#: deprecated SSE transport is not supported, and a duplicate spelling would
#: only widen the surface the loopback guard has to cover.
SERVE_TRANSPORTS: tuple[str, ...] = ("stdio", "http")

#: Default serve transport (issue athenaeum#2382) — what an install that names
#: no transport gets. ``stdio`` binds nothing and is reachable only by its own
#: parent process, which is why it, and not ``http``, is the default.
DEFAULT_SERVE_TRANSPORT = "stdio"

#: Default HTTP bind address (issue athenaeum#2382): the IPv4 loopback
#: address. A default of ``0.0.0.0`` would make a bare ``--transport http``
#: publish an unauthenticated knowledge store on every interface, so the
#: default is the narrowest address that still works — and widening it is
#: refused outright until an auth issuer is configured, by the loopback bind
#: guard in ``athenaeum serve`` itself.
DEFAULT_SERVE_HOST = "127.0.0.1"

#: Default HTTP port (issue athenaeum#2382). 8000 is FastMCP's own default, so
#: an operator who has read FastMCP's documentation sees the port they expect;
#: athenaeum resolves it here rather than leaving it unset for FastMCP to
#: default, so the value is reportable, and overridable in ``athenaeum.yaml``,
#: before anything binds.
DEFAULT_SERVE_PORT = 8000


def resolve_serve_transport(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str:
    """Resolve the ``athenaeum serve`` transport (issue athenaeum#2382).

    Precedence follows the repo convention CLI > env > yaml > default — the
    same shape the sibling ``serve`` knobs use:

    - ``cli_value`` — the ``--transport`` flag.
    - ``ATHENAEUM_SERVE_TRANSPORT`` — env var.
    - ``serve.transport`` — yaml.
    - :data:`DEFAULT_SERVE_TRANSPORT` (``stdio``).

    The value is filtered against the closed vocabulary
    :data:`SERVE_TRANSPORTS` (case-insensitive, whitespace-trimmed). An
    out-of-vocabulary value at any tier WARNs and falls through to the next
    tier, per this module's malformed-value policy (see
    :func:`_env_number`). The fallback direction is the safe one here:
    every rejected value eventually lands on ``stdio``, which binds no
    socket, so a typo cannot start a listener.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("transport")
    for tier, raw in (
        ("--transport", cli_value),
        ("ATHENAEUM_SERVE_TRANSPORT", os.environ.get("ATHENAEUM_SERVE_TRANSPORT")),
        ("serve.transport", yaml_value),
    ):
        if raw is None:
            continue
        if isinstance(raw, str) and raw.strip().lower() in SERVE_TRANSPORTS:
            return raw.strip().lower()
        logger.warning(
            "Ignoring %s=%r (expected one of %s); falling back.",
            tier,
            raw,
            ", ".join(SERVE_TRANSPORTS),
        )
    return DEFAULT_SERVE_TRANSPORT


def resolve_serve_host(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str:
    """Resolve the HTTP-transport bind address (issue athenaeum#2382).

    Precedence CLI > env > yaml > default, matching
    :func:`resolve_serve_transport`:

    - ``cli_value`` — the ``--host`` flag.
    - ``ATHENAEUM_SERVE_HOST`` — env var.
    - ``serve.host`` — yaml.
    - :data:`DEFAULT_SERVE_HOST` (``127.0.0.1``).

    The value is returned verbatim (whitespace-trimmed) and is deliberately
    NOT validated here. This resolver answers only "which address did the
    operator ask for"; whether that address may be bound with no auth issuer
    configured is a separate, security-bearing decision, made by the loopback
    bind guard in the ``serve`` command itself. Keeping the two
    apart is what stops a mistyped or hostile address from falling back to
    the loopback default and binding something nobody asked for — a resolver
    that "corrected" it would make the refusal unreachable. Ignored entirely
    under the ``stdio`` transport, which binds nothing.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("host")
    for raw in (
        cli_value,
        os.environ.get("ATHENAEUM_SERVE_HOST"),
        yaml_value,
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return DEFAULT_SERVE_HOST


def resolve_serve_port(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the HTTP-transport TCP port (issue athenaeum#2382).

    Precedence CLI > env > yaml > default, matching
    :func:`resolve_serve_transport`:

    - ``cli_value`` — the ``--port`` flag.
    - ``ATHENAEUM_SERVE_PORT`` — env var.
    - ``serve.port`` — yaml.
    - :data:`DEFAULT_SERVE_PORT` (``8000``).

    Only a port in the usable TCP range 1-65535 is accepted; a non-numeric,
    ``bool``, or out-of-range value at any tier WARNs and falls through to
    the next, per this module's malformed-value policy. Port 0 — which asks
    the kernel for an arbitrary free port — is deliberately NOT accepted:
    nobody can connect to a port they were never told, so a server whose
    address changes on every restart is not something configuration should
    be able to express. Ignored entirely under the ``stdio`` transport,
    which binds nothing.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("port")
    for tier, raw in (
        ("--port", cli_value),
        ("ATHENAEUM_SERVE_PORT", _env_number("ATHENAEUM_SERVE_PORT", int)),
        ("serve.port", yaml_value),
    ):
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, int):
            logger.warning("Ignoring %s=%r (expected an integer port); falling back.", tier, raw)
            continue
        if not 1 <= raw <= 65535:
            logger.warning("Ignoring %s=%r (expected a port in 1-65535); falling back.", tier, raw)
            continue
        return raw
    return DEFAULT_SERVE_PORT


# Issue athenaeum#2384: the four `athenaeum serve` OAuth 2.1 resource-server
# knobs. Appended at EOF per this module's own convention, next to the
# athenaeum#2382 transport knobs above. Every key here is THREE segments deep
# (`serve.auth.<leaf>`), and each resolver spells all three out INLINE in its
# own body -- `config.get("serve", {})`, then `.get("auth", {})`, then the
# leaf -- rather than sharing an outer-section helper.
# `tests/test_config_resolver_parity_generic.py::test_yaml_key_is_actually_read`
# discovers a resolver's yaml path from the string literals in that resolver's
# OWN source, so a shared helper holding the outer two segments would leave no
# resolver naming `serve` or `auth` and the discovered yaml path would be a
# bare leaf -- read as dead. The repetition is what the gate is for.
#
# `None` from all four is the shipped default: no auth, and the transport
# child's non-loopback bind refusal stays unconditional.


def resolve_serve_auth_issuer(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the OAuth authorization server issuer (issue athenaeum#2384).

    Returns the issuer identifier whose signatures this resource server
    trusts -- the value a bearer token's ``iss`` claim must carry, and the
    base the JSON Web Key Set URI is derived from
    (:data:`athenaeum.access.serve_auth.JWKS_PATH`). ``None`` means no auth is
    configured, which is the shipped default and keeps
    ``athenaeum serve --transport http`` refusing every non-loopback bind.

    athenaeum never issues a token. Setting this names someone ELSE's
    authorization server; see ``docs/modules/mcp.md``.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --auth-issuer`` flag.
    - ``ATHENAEUM_SERVE_AUTH_ISSUER`` -- env var.
    - ``serve.auth.issuer`` -- yaml string.
    - ``None`` -- no auth.

    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml
    value rather than falling through to ``None``. Falling through is the
    unsafe direction for this one knob specifically: ``None`` here is what
    LIFTS nothing and keeps the loopback-only refusal, but a half-read issuer
    next to a configured resource would make the whole block look unset. The
    URL itself is validated once, with the resource, by
    :func:`athenaeum.access.serve_auth.build_serve_auth`. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_ISSUER")
    if env is not None:
        return env.strip() or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("issuer")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.issuer={candidate!r} must be a string "
                        "naming the authorization server's issuer URL."
                    )
    return None


def resolve_serve_auth_resource(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve this server's canonical public resource URL (issue athenaeum#2384).

    Returns the URL that IS this process's audience: the value every bearer
    token's ``aud`` claim must carry, the ``resource`` advertised in RFC 9728
    protected resource metadata, and the identifier a client passes as the
    ``resource`` parameter when it asks the authorization server for a token.
    One process serves exactly one audience (decision D3), which is why this
    is a serve-time pin and not a per-request value.

    It is NEVER read back from a token claim or a request parameter. A token
    that carries an audience-like claim naming something broader is still
    served this process's pin -- see
    :mod:`athenaeum.access.serve_auth`'s module docstring.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --auth-resource`` flag.
    - ``ATHENAEUM_SERVE_AUTH_RESOURCE`` -- env var.
    - ``serve.auth.resource`` -- yaml string.
    - ``None`` -- no auth.

    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml
    value, for the same reason :func:`resolve_serve_auth_issuer` does. No seed
    in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_RESOURCE")
    if env is not None:
        return env.strip() or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("resource")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.resource={candidate!r} must be a string "
                        "naming this server's canonical public URL."
                    )
    return None


def resolve_serve_auth_allowed_identities(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> frozenset[str] | None:
    """Resolve the identity allowlist (issue athenaeum#2384).

    Returns the set of ``sub`` values and issuer-verified email addresses
    permitted to use this server, case-folded and de-duplicated, or ``None``
    when nothing is configured. A verified token whose identity is not in the
    set is refused with the same 401 an invalid token gets, so the endpoint is
    not an oracle for the allowlist.

    An EMPTY value resolves to ``None``, not to the empty set: the two would
    be indistinguishable here, and the distinction is drawn one level up --
    :func:`athenaeum.access.serve_auth.build_serve_auth` refuses an empty allowlist
    outright when any other ``serve.auth.*`` pin IS set, rather than reading
    it as "every identity the issuer vouches for". That is the one reading a
    typo produces, and on a public authorization server it means everyone who
    can sign up.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``--auth-allowed-identities`` flag's
      comma-separated value.
    - ``ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES`` -- comma-separated env var.
    - ``serve.auth.allowed_identities`` -- a yaml list (or comma string).
    - ``None`` -- no allowlist configured.

    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on a yaml value that
    is neither a list nor a string, and on a list entry that is not a string.
    No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return normalize_identities(cli_value.split(",")) or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES")
    if env is not None:
        return normalize_identities(env.split(",")) or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("allowed_identities")
                if isinstance(raw, str):
                    return normalize_identities(raw.split(",")) or None
                if isinstance(raw, (list, tuple, set)):
                    return normalize_identities(raw) or None
                if raw is not None:
                    raise ServeAuthError(
                        f"serve.auth.allowed_identities={raw!r} must be a list "
                        "of `sub` values / email addresses, or a "
                        "comma-separated string."
                    )
    return None


def resolve_serve_auth_allowed_clients(
    config: dict[str, Any] | None,
) -> list[object] | None:
    """Resolve the optional client allowlist (issue athenaeum#2602).

    Returns the raw ``serve.auth.allowed_clients`` entries, or ``None`` when
    the key is absent. ``None`` means the client is not consulted at all --
    the behaviour before this setting existed. When it is set, a verified
    token must name a listed client in its ``azp`` or ``client_id`` claim or
    it is refused with the same 401 an invalid token gets; a token naming
    neither (or two different ones) is refused too, so the allowlist fails
    closed. Client ids are matched exactly, without case folding.

    Each entry is a client id string, or a mapping
    ``{id: <client id>, read_only: true}``. A ``read_only`` client has the
    write scope withheld even when its token carries it, so it can call read
    tools only, and the write tools are left out of its ``tools/list``. The
    cap only narrows: it never grants a scope the token lacks.

    yaml only: a list of entries, or a comma-separated string of ids (all
    with full access). There is no environment variable and no flag, because
    neither has a shape for the per-client ``read_only`` cap.

    Entries are validated, and an empty list refused, by
    :func:`athenaeum.access.serve_auth.build_serve_auth`. Raises
    :class:`athenaeum.access.serve_auth.ServeAuthError` here on a value that is
    neither a list nor a string. No seed in ``_DEFAULTS``.
    """
    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("allowed_clients")
                if isinstance(raw, str):
                    return [part.strip() for part in raw.split(",") if part.strip()]
                if isinstance(raw, (list, tuple)):
                    return list(raw)
                if raw is not None:
                    raise ServeAuthError(
                        f"serve.auth.allowed_clients={raw!r} must be a list of "
                        "client ids (or `{id: ..., read_only: true}` mappings), "
                        "or a comma-separated string."
                    )
    return None


def resolve_serve_auth_scopes(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> dict[str, str] | None:
    """Resolve the read/write scope names (issue athenaeum#2384).

    Returns ``{"read": <name>, "write": <name>}`` -- the OAuth scope a caller
    must hold to invoke a read tool and a write tool respectively -- or
    ``None`` to take :data:`athenaeum.access.serve_auth.DEFAULT_READ_SCOPE` /
    :data:`athenaeum.access.serve_auth.DEFAULT_WRITE_SCOPE`. The read/write class of
    each tool is NOT configurable: it is read off the tool's own MCP
    ``readOnlyHint`` annotation at registration, so it cannot drift from what
    the server actually serves.

    A mapping is the yaml spelling; a ``read=<name>,write=<name>`` string is
    the CLI/env spelling. Both roles are required in both spellings --
    :func:`athenaeum.access.serve_auth.parse_scope_pair` refuses a single name rather
    than applying it to both roles, because that would make the read scope
    sufficient for every write tool.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``--auth-scopes`` flag.
    - ``ATHENAEUM_SERVE_AUTH_SCOPES`` -- env var, same ``read=,write=`` form.
    - ``serve.auth.scopes`` -- a yaml mapping (or the same string form).
    - ``None`` -- the default pair.

    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on anything it cannot
    read as a complete pair, rather than falling back to the defaults: a
    deployment that renamed its scopes and typo'd the rename would otherwise
    silently enforce ``athenaeum:read``/``athenaeum:write``, which its
    authorization server never issues, and every tool call would fail for a
    reason the operator cannot see from the configuration. No seed in
    ``_DEFAULTS``.
    """
    if cli_value is not None:
        return parse_scope_pair(cli_value, "--auth-scopes") if cli_value.strip() else None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_SCOPES")
    if env is not None:
        return parse_scope_pair(env, "ATHENAEUM_SERVE_AUTH_SCOPES") if env.strip() else None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("scopes")
                if raw is not None:
                    return parse_scope_pair(raw, "serve.auth.scopes")
    return None


def resolve_serve_auth_max_token_lifetime(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int | None:
    """Resolve the optional access-token lifetime ceiling (issue athenaeum#2599).

    Seconds, positive. When set, a token whose ``exp - iat`` exceeds it is
    refused, and so is one with no ``iat`` whose ``exp`` is further than this
    from now. ``None`` (the default) sets no ceiling.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME``, ``serve.auth.max_token_lifetime``.
    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on a non-positive or
    non-integer value rather than ignoring it. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-max-token-lifetime", minimum=1)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME", minimum=1)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("max_token_lifetime")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.max_token_lifetime", minimum=1)
    return None


def resolve_serve_auth_clock_leeway(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the ``nbf`` / ``iat`` clock-skew leeway in seconds (issue athenaeum#2599).

    A token whose ``nbf`` or ``iat`` is later than now plus this is refused.
    Non-negative; ``0`` means no tolerance. Default
    :data:`athenaeum.access.serve_auth.DEFAULT_CLOCK_LEEWAY` (60). It does not widen
    ``exp``: an expired token is refused regardless.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY``, ``serve.auth.clock_leeway``.
    Raises :class:`athenaeum.access.serve_auth.ServeAuthError` on a negative or
    non-integer value. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-clock-leeway", minimum=0)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY", minimum=0)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("clock_leeway")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.clock_leeway", minimum=0)
    return DEFAULT_CLOCK_LEEWAY


def resolve_serve_auth_jwks_uri(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the optional explicit JSON Web Key Set URL (issue athenaeum#2601).

    When set it is used verbatim, with no discovery. ``None`` (the default)
    means: discover ``jwks_uri`` from the issuer's metadata, else derive
    :data:`athenaeum.access.serve_auth.JWKS_PATH` under the issuer. The URL is
    validated as an absolute http(s) URL by
    :func:`athenaeum.access.serve_auth.build_serve_auth`.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_JWKS_URI``, ``serve.auth.jwks_uri``. Raises
    :class:`athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml value.
    No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_JWKS_URI")
    if env is not None and env.strip():
        return env.strip()

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("jwks_uri")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.jwks_uri={candidate!r} must be a string "
                        "holding an absolute http(s) URL."
                    )
    return None


def resolve_serve_auth_jwks_refetch_interval(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the minimum seconds between unknown-``kid`` key-set fetches (issue athenaeum#2601).

    A token whose ``kid`` is not in the cached key set triggers a fetch; at
    most one such fetch happens per interval, and further unknown-``kid``
    tokens inside it are refused without one. Non-negative (``0`` disables the
    throttle); default
    :data:`athenaeum.access.serve_auth.DEFAULT_JWKS_REFETCH_INTERVAL` (60).

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL``,
    ``serve.auth.jwks_refetch_interval``. Raises
    :class:`athenaeum.access.serve_auth.ServeAuthError` on a negative or non-integer
    value. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-jwks-refetch-interval", minimum=0)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL", minimum=0)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("jwks_refetch_interval")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.jwks_refetch_interval", minimum=0)
    return DEFAULT_JWKS_REFETCH_INTERVAL


# ---------------------------------------------------------------------------
# Issue athenaeum#2603 -- `serve.audit_log`. Appended at the end of what was
# then `config.py`, per that module's convention (see the
# `dedupe.strong_identifier_keys` block, now in `merge_settings`) of giving a
# concurrently landing lane's resolver its own append point so two lanes'
# diffs don't collide on the same hunk.
#
# One segment deep (`serve.audit_log`), same shape as `resolve_serve_profile`
# / `resolve_serve_tools` above -- `config.get("serve")` then `.get(...)` is
# spelled out INLINE in this resolver's own body, not through a shared
# "outer section" helper, for the same `test_yaml_key_is_actually_read`
# reason those two document.
# ---------------------------------------------------------------------------


def resolve_serve_audit_log(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> Path | None:
    """Resolve an explicit per-call remote-audit-log path override (issue athenaeum#2603).

    Returns the operator's override, or ``None`` to take the default --
    ``<cache_dir>/remote-audit.jsonl`` (see
    :func:`athenaeum.access.audit_log.default_audit_log_path`). This resolver only
    ever returns an explicit override or ``None``; folding ``None`` with the
    resolved cache directory is :func:`athenaeum.access.audit_log.resolve_audit_log_file`'s
    job, the same split :func:`resolve_spend_ledger_path` /
    :func:`athenaeum.spend.resolve_ledger_path` already use for the spend
    ledger, because the cache directory itself is not known inside this
    module's resolvers.

    One JSON line is appended per remote tool call -- a UTC timestamp, the
    verified caller's identity, the tool name, a digest of its arguments
    (never the argument text), the outcome, and which page uids came back
    (never page text). Only written under ``--transport http`` with
    ``serve.auth.*`` configured; stdio and an unauthenticated HTTP server
    write nothing here, as there is no verified caller to attribute a line
    to. See ``docs/guides/remote.md``.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --audit-log`` flag.
    - ``ATHENAEUM_SERVE_AUDIT_LOG`` -- env var.
    - ``serve.audit_log`` -- yaml string.
    - ``None`` -- the default location under the cache directory.

    An empty string at any tier means "use the default", matching
    :func:`resolve_serve_profile`'s empty-means-unset convention, rather than
    resolving to a literal empty path.
    """
    if cli_value is not None:
        return Path(cli_value).expanduser() if cli_value.strip() else None

    env = os.environ.get("ATHENAEUM_SERVE_AUDIT_LOG")
    if env is not None:
        return Path(env).expanduser() if env.strip() else None

    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            candidate = serve_cfg.get("audit_log")
            if isinstance(candidate, str) and candidate.strip():
                return Path(candidate).expanduser()
    return None
