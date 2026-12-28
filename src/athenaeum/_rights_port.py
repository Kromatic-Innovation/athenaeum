# SPDX-License-Identifier: Apache-2.0
"""Where the storage seam gets the declared rights of a store from.

The write guard and the index gather (:mod:`athenaeum.storage.routing`) are
authorization checks, and the rules they ask belong to the access seam, which
storage must not import. So the package root installs a provider of them here, and
storage reads it here: both import downward. The root runs before any
``athenaeum.*`` module, so every command, server and library user has the provider.
The provider imports the access module only when it is called.

With no provider the checks fail closed: :func:`store_rights_resolver` raises, so a
missing provider is never read as "no declaration". The slot takes one provider: a
second, different one is refused, so nothing swaps the rules behind the checks unseen.

A plain module-level slot, not a context variable: it must hold in every thread.

Layering: foundation. It loads with ``import athenaeum``, so it imports only
annotation names from the standard library.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

__all__ = [
    "RightsAlreadyInstalledError",
    "RightsNotInstalledError",
    "install_store_rights",
    "store_rights_resolver",
]


class RightsNotInstalledError(RuntimeError):
    """No provider of declared store rights is installed; the check cannot be made."""


class RightsAlreadyInstalledError(RuntimeError):
    """A different provider of declared store rights is already installed."""


#: Returns the object with ``declared_surface_rights`` and ``declared_mount_state``.
_provider: Callable[[], Any] | None = None


def install_store_rights(provider: Callable[[], Any]) -> None:
    """Install *provider*, called at each check. The package root calls this once.

    Installing the same function again is allowed, because reloading the package root
    does that; "the same" is its module and qualified name.

    Raises:
        RightsAlreadyInstalledError: a different provider is installed. It is kept.
    """
    global _provider
    if _provider is not None and _identity(_provider) != _identity(provider):
        raise RightsAlreadyInstalledError(
            "a provider of declared store rights is already installed; refusing to replace it"
        )
    _provider = provider


def _identity(provider: Callable[[], Any]) -> tuple[object, object]:
    return getattr(provider, "__module__", None), getattr(provider, "__qualname__", provider)


def store_rights_resolver() -> Any:
    """The resolver of declared store rights, looked up at call time.

    Raises:
        RightsNotInstalledError: no provider is installed.
    """
    if _provider is None:
        raise RightsNotInstalledError(
            "no provider of declared store rights is installed (the athenaeum package "
            "root installs one); refusing rather than skipping the check"
        )
    return _provider()
