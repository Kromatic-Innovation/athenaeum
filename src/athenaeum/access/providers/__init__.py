# SPDX-License-Identifier: Apache-2.0
"""Identity providers as plug-ins (access epic athenaeum#3287).

Layering: tier 3, access group (imports :mod:`athenaeum.access.vocab`, tier 0).

A provider has one method, :meth:`IdentityProvider.authenticate`. It is handed
:class:`Evidence` -- claims a verifier has ALREADY checked, plus the resolved
configuration -- and returns an :class:`Authenticated` or ``None``. A provider
never sees a raw token, so it cannot be tricked into trusting an unverified one.

Registration:

* the entry-point group ``athenaeum.identity_providers`` (a third-party package
  declares ``name = "package.module:Factory"``; the factory is called with no
  arguments, or an object with ``authenticate`` is used as is);
* :func:`register_provider` for a provider registered in code.

The built-in names ``local`` and ``oidc`` can be neither registered over nor
shadowed by an entry point.

Selection (:func:`select_provider_name`): the config key
``access.identity.provider``, else today's rule -- ``oidc`` when the process
serves as a resource server, ``local`` otherwise. With no config key the rule
is exactly what it was before this module existed.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from athenaeum.access.vocab import IdentityProof

__all__ = [
    "BUILTIN_PROVIDER_NAMES",
    "ENTRY_POINT_GROUP",
    "Authenticated",
    "Evidence",
    "IdentityProvider",
    "get_provider",
    "register_provider",
    "select_provider_name",
]

#: The entry-point group a third-party package declares providers in.
ENTRY_POINT_GROUP = "athenaeum.identity_providers"

#: Names a registration or an entry point can never take over.
BUILTIN_PROVIDER_NAMES: tuple[str, ...] = ("local", "oidc")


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


_REGISTERED: dict[str, IdentityProvider] = {}


def _builtin(name: str) -> IdentityProvider | None:
    if name == "local":
        from athenaeum.access.providers.local import LocalProvider

        return LocalProvider()
    if name == "oidc":
        from athenaeum.access.providers.oidc import OidcProvider

        return OidcProvider()
    return None


_BUILTIN_CACHE: dict[str, IdentityProvider] = {}


def _entry_points() -> list[Any]:
    """The declared entry points. The seam tests replace."""
    return list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))


def _load_entry_point(name: str) -> IdentityProvider | None:
    for entry in _entry_points():
        if getattr(entry, "name", None) != name:
            continue
        loaded = entry.load()
        provider = (
            loaded if hasattr(loaded, "authenticate") and not isinstance(loaded, type) else loaded()
        )
        if not isinstance(provider, IdentityProvider):
            raise ValueError(
                f"identity provider {name!r} (entry point) has no authenticate(evidence) method"
            )
        return provider
    return None


def register_provider(name: str, provider: IdentityProvider) -> None:
    """Register *provider* under *name*.

    Raises ``ValueError`` for a built-in name or an empty one, or for an object
    with no ``authenticate`` method. Re-registering any other name replaces it.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("identity provider name must be a non-empty string")
    if name in BUILTIN_PROVIDER_NAMES:
        raise ValueError(f"identity provider {name!r} is built in and cannot be replaced")
    if not isinstance(provider, IdentityProvider):
        raise ValueError(f"identity provider {name!r} has no authenticate(evidence) method")
    _REGISTERED[name] = provider


def get_provider(name: str) -> IdentityProvider:
    """The provider built in, registered, or declared by entry point as *name*."""
    if name in BUILTIN_PROVIDER_NAMES:
        if name not in _BUILTIN_CACHE:
            built = _builtin(name)
            assert built is not None
            _BUILTIN_CACHE[name] = built
        return _BUILTIN_CACHE[name]
    provider = _REGISTERED.get(name) or _load_entry_point(name)
    if provider is None:
        known = sorted({*BUILTIN_PROVIDER_NAMES, *_REGISTERED})
        raise ValueError(f"unknown identity provider {name!r}: expected one of {', '.join(known)}")
    return provider


def select_provider_name(config: Mapping[str, Any] | None, *, resource_server: bool) -> str:
    """The provider a process uses, decided once when it starts.

    The ``access.identity.provider`` config key when set to a non-empty string,
    else ``oidc`` for a network server configured as an OAuth resource server
    and ``local`` for everything else (a stdio server and the command line).
    """
    access = config.get("access") if isinstance(config, Mapping) else None
    identity = access.get("identity") if isinstance(access, Mapping) else None
    named = identity.get("provider") if isinstance(identity, Mapping) else None
    if isinstance(named, str) and named.strip():
        return named.strip()
    return "oidc" if resource_server else "local"
