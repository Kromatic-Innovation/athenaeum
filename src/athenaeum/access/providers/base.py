# SPDX-License-Identifier: Apache-2.0
"""The provider types: evidence in, an authenticated identity out (athenaeum#3287).

Layering: tier 3, access group (imports :mod:`athenaeum.access.vocab`, tier 0).

Kept apart from the registry in :mod:`athenaeum.access.providers` so the
built-in providers can import these types without importing the registry that
loads them (which would make the package and its built-ins an import cycle).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from athenaeum.access.vocab import IdentityProof

__all__ = ["Authenticated", "Evidence", "IdentityProvider"]


@dataclass(frozen=True)
class Evidence:
    """What a provider may look at.

    ``claims`` are the claims of a token that passed verification, or ``None``
    when the request carries none. ``config`` is the resolved configuration
    mapping, which ``local`` reads the owner from.
    """

    claims: Mapping[str, object] | None = None
    config: dict[str, Any] | None = None


@dataclass(frozen=True)
class Authenticated:
    """Who a provider says the request is, and how strongly it knows."""

    identity_key: tuple[str, ...]
    identity_proof: IdentityProof
    client_id: str | None = None
    client_type: str | None = None
    scopes: tuple[str, ...] = ()
    expires_at: float | None = None


@runtime_checkable
class IdentityProvider(Protocol):
    """One method: authenticate verified evidence, or return ``None``."""

    def authenticate(self, evidence: Evidence) -> Authenticated | None: ...


class _Principal:
    """Mixin giving a built-in the older ``principal(context)`` method."""

    def authenticate(self, evidence: Evidence) -> Authenticated | None:  # pragma: no cover
        raise NotImplementedError

    def principal(self, context: Evidence) -> tuple[str, ...] | None:
        found = self.authenticate(context)
        return found.identity_key if found is not None else None
