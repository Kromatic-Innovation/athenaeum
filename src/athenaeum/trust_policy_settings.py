# SPDX-License-Identifier: Apache-2.0
"""Settings for the trust policy (tier 1).

The resolvers for the ``trust_policy`` section of ``athenaeum.yaml``. They read
the configuration only: nothing here looks up or loads a policy, which is
:func:`athenaeum.trust_policy.load_trust_policy`. No environment variable
overrides these keys.

Import these from this module. :mod:`athenaeum.config` does not offer them.

This module imports nothing from athenaeum.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

#: The provider that means "athenaeum's own rules, and nothing is asked".
BUILTIN_TRUST_POLICY = "builtin"

#: The mode of a named policy when the ``mode`` key is absent.
DEFAULT_TRUST_POLICY_MODE = "shadow"


def _trust_policy_section(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The ``trust_policy`` mapping; empty when the section is absent or blank."""
    section = config.get("trust_policy") if isinstance(config, Mapping) else None
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ValueError(
            f"trust_policy must be a mapping with provider, mode and options, "
            f"not {type(section).__name__}"
        )
    return section


def configured_trust_policy_mode(config: Mapping[str, Any] | None) -> str | None:
    """The ``mode`` text as configured, accepted or not, for an error to carry.

    ``shadow`` when the key is absent. ``None`` when there is no text to report:
    the section is not a mapping, or ``mode`` is not a string. Never raises.
    """
    try:
        mode = _trust_policy_section(config).get("mode", DEFAULT_TRUST_POLICY_MODE)
    except ValueError:
        return None
    return mode if isinstance(mode, str) else None


def resolve_trust_policy_provider(config: Mapping[str, Any] | None) -> str:
    """Resolve ``trust_policy.provider``: which trust policy is selected.

    ``builtin`` means athenaeum's own rules, and nothing is asked. Any other
    value is the name of an installed entry point in the group
    ``athenaeum.trust_policies``. The setting can only name a policy that is
    already installed: a module path, a file path or a command is not accepted.

    An absent section or key means ``builtin``. A section that is not a mapping,
    or a value that is not a non-empty string, raises ``ValueError``.
    """
    provider = _trust_policy_section(config).get("provider", BUILTIN_TRUST_POLICY)
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(
            f"trust_policy.provider must be a non-empty string: 'builtin' or the name "
            f"of an installed trust policy, not {provider!r}"
        )
    return provider.strip()


def resolve_trust_policy_mode(config: Mapping[str, Any] | None) -> str:
    """Resolve ``trust_policy.mode``: what athenaeum does with a policy's answers.

    ``shadow``, the default, is the only value this version accepts for a named
    policy: athenaeum's own rules decide. ``active``, and any value that is not
    known, raise ``ValueError``. This version does not ask a policy yet, so it
    refuses ``active`` instead of ignoring it.

    The key is not read when the provider is ``builtin``.
    """
    if resolve_trust_policy_provider(config) == BUILTIN_TRUST_POLICY:
        return DEFAULT_TRUST_POLICY_MODE
    mode = _trust_policy_section(config).get("mode", DEFAULT_TRUST_POLICY_MODE)
    if mode == "active":
        raise ValueError(
            "trust_policy.mode 'active' is not accepted: this version of athenaeum does "
            "not ask a trust policy yet, so an active policy would decide nothing. "
            "'mode: shadow' is accepted"
        )
    if mode != "shadow":
        raise ValueError(f"trust_policy.mode must be 'shadow' or 'active', not {mode!r}")
    return "shadow"


def resolve_trust_policy_options(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Resolve ``trust_policy.options``: the settings of the selected policy.

    athenaeum hands the mapping to the policy's factory and does not interpret
    it. The factory gets a copy, so a policy that changes it changes nothing in
    the configuration. An absent or blank key means no options. A value that is
    not a mapping raises ``ValueError``.

    The key is not read when the provider is ``builtin``.
    """
    if resolve_trust_policy_provider(config) == BUILTIN_TRUST_POLICY:
        return {}
    options = _trust_policy_section(config).get("options")
    if options is None:
        return {}
    if not isinstance(options, Mapping):
        raise ValueError(f"trust_policy.options must be a mapping, not {type(options).__name__}")
    return copy.deepcopy(dict(options))
