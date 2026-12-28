# SPDX-License-Identifier: Apache-2.0
"""The oidc-claims directory: groups from the token's groups claim (athenaeum#3288).

Layering: tier 3, access group.

This REVERSES the no-groups-claim rule. :func:`athenaeum.access.serve_auth.verified_asserter`
deliberately reads no ``groups`` claim, because a claim in a long-lived token
can outlive a membership change by the token's whole lifetime. The reversal
holds ONLY under a staleness bound: a token's groups are used only when its
observed lifetime, ``exp - iat``, is at most ``max_group_staleness`` (default
15 minutes). A token with a longer lifetime, or one that lacks a numeric
``iat`` or ``exp``, contributes no groups and no active status: the directory
fails closed.

:func:`check_token_lifetime` is the refusal-to-start check: it raises
:class:`TokenLifetimeError`, naming both numbers, for a token over the bound.

Never wrap this directory in a cache: the token itself is the freshness bound,
and a ``cache_ttl`` would extend it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping

from athenaeum.access.directories.base import (
    DEFAULT_MAX_GROUP_STALENESS,
    DirectoryUnavailable,
    IdentityKey,
    as_group_set,
)
from athenaeum.access.serve_auth import verified_asserter
from athenaeum.models import asserter_identity_key

__all__ = ["OidcClaimsDirectory", "TokenLifetimeError", "check_token_lifetime", "token_lifetime"]


class TokenLifetimeError(ValueError):
    """A token lives longer than ``max_group_staleness``, so its groups cannot be trusted."""


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def token_lifetime(claims: Mapping[str, object]) -> float | None:
    """``exp - iat`` in seconds, or ``None`` when either claim is missing or not a number."""
    exp, iat = _number(claims.get("exp")), _number(claims.get("iat"))
    if exp is None or iat is None:
        return None
    return exp - iat


def check_token_lifetime(
    claims: Mapping[str, object], max_group_staleness: float = DEFAULT_MAX_GROUP_STALENESS
) -> float:
    """The token's lifetime in seconds, or raise :class:`TokenLifetimeError`.

    Refuses a token whose ``exp - iat`` exceeds *max_group_staleness*, and one
    whose lifetime cannot be read.
    """
    lifetime = token_lifetime(claims)
    if lifetime is None:
        raise TokenLifetimeError(
            "oidc-claims directory: the token has no numeric iat and exp, so its "
            "lifetime cannot be checked against max_group_staleness "
            f"({max_group_staleness:g}s)"
        )
    if lifetime > max_group_staleness:
        raise TokenLifetimeError(
            f"oidc-claims directory: token lifetime {lifetime:g}s (exp - iat) exceeds "
            f"max_group_staleness {max_group_staleness:g}s. Shorten the access-token "
            "lifetime at the identity provider, raise access.directory.max_group_staleness, "
            "or choose another access.directory.source."
        )
    return lifetime


class OidcClaimsDirectory:
    """Groups the verified tokens this process has observed, each valid until its ``exp``."""

    def __init__(
        self,
        max_group_staleness: float = DEFAULT_MAX_GROUP_STALENESS,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.max_group_staleness = float(max_group_staleness)
        self._clock = clock
        self._seen: dict[IdentityKey, tuple[float, frozenset[str]]] = {}
        self._lock = threading.Lock()

    def observe(self, claims: Mapping[str, object]) -> IdentityKey | None:
        """Record the groups of an already-verified token; return its identity key.

        Returns ``None`` and records nothing for a token over the staleness
        bound, one with no readable lifetime, or one with no identity. An
        earlier observation of the same identity is dropped in that case, so a
        long-lived token cannot leave older groups standing.
        """
        key = tuple(asserter_identity_key(verified_asserter(claims)))
        if not key:
            return None
        try:
            check_token_lifetime(claims, self.max_group_staleness)
        except TokenLifetimeError:
            with self._lock:
                self._seen.pop(key, None)
            return None
        exp = _number(claims.get("exp"))
        assert exp is not None
        raw = claims.get("groups")
        groups = (
            as_group_set(raw) if isinstance(raw, (list, tuple, set, frozenset)) else frozenset()
        )
        with self._lock:
            self._seen[key] = (exp, groups)
        return key

    def _live(self, key: IdentityKey) -> frozenset[str] | None:
        with self._lock:
            held = self._seen.get(tuple(key))
        if held is None or self._clock() >= held[0]:
            return None
        return held[1]

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        live = self._live(identity_key)
        if live is None:
            return DirectoryUnavailable("no unexpired, in-bound token observed for this identity")
        return live

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        if self._live(identity_key) is None:
            return DirectoryUnavailable("no unexpired, in-bound token observed for this identity")
        return True
