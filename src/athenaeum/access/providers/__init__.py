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
is exactly what it was before this module existed. Naming ``local`` while the
process serves as a resource server is refused (see :func:`select_provider_name`).
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from typing import Any

from athenaeum.access.providers.base import (
    Authenticated,
    Evidence,
    IdentityProvider,
)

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

    Raises ``ValueError`` when the config names ``local`` and *resource_server*
    is true: ``local`` ignores token claims, so every network caller would get
    the owner/installation identity. athenaeum#3289 tracks lifting this.
    """
    access = config.get("access") if isinstance(config, Mapping) else None
    identity = access.get("identity") if isinstance(access, Mapping) else None
    named = identity.get("provider") if isinstance(identity, Mapping) else None
    if isinstance(named, str) and named.strip():
        chosen = named.strip()
        if chosen == "local" and resource_server:
            raise ValueError(
                "access.identity.provider 'local' cannot be selected while serving as an "
                "HTTP resource server: the local provider ignores token claims and would "
                "give every network caller the owner/installation identity. Remove the "
                "setting (a resource server then uses 'oidc') or name another provider; "
                "athenaeum#3289 tracks lifting this restriction."
            )
        return chosen
    return "oidc" if resource_server else "local"
