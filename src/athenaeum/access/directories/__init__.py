# SPDX-License-Identifier: Apache-2.0
"""Group directories as plug-ins (access epic athenaeum#3288).

Layering: tier 3, access group.

A directory resolves an identity key to its groups and its active status (see
:mod:`athenaeum.access.directories.base`). Built in: ``static``,
``oidc-claims``, ``entra-graph``, ``ldap`` and ``scim``. ``oidc`` is accepted
in ``access.directory.source`` as an alias for ``oidc-claims``.

Registration mirrors :mod:`athenaeum.access.providers`: the entry-point group
``athenaeum.group_directories`` (``name = "package.module:Factory"``) or
:func:`register_directory`. A factory is called with the keyword arguments
:func:`get_directory` is given. The built-in names can be neither registered
over nor shadowed by an entry point.

:func:`build_directory` selects from ``access.directory`` config and adds the
``cache_ttl`` / ``max_offline`` cache, except for ``oidc-claims``, whose token
lifetime is its own freshness bound.
"""

from __future__ import annotations

import importlib.metadata
import time
from collections.abc import Callable, Mapping
from typing import Any

from athenaeum.access.directories.base import (
    DEFAULT_CACHE_TTL,
    DEFAULT_MAX_GROUP_STALENESS,
    DEFAULT_MAX_OFFLINE,
    CachingDirectory,
    DirectoryNotFound,
    DirectoryUnavailable,
    GroupDirectory,
    denial_for,
    parse_duration,
)

__all__ = [
    "BUILTIN_DIRECTORY_NAMES",
    "ENTRY_POINT_GROUP",
    "CachingDirectory",
    "DirectoryNotFound",
    "DirectoryUnavailable",
    "GroupDirectory",
    "build_directory",
    "denial_for",
    "get_directory",
    "register_directory",
    "select_directory_name",
]

ENTRY_POINT_GROUP = "athenaeum.group_directories"

BUILTIN_DIRECTORY_NAMES: tuple[str, ...] = ("static", "oidc-claims", "entra-graph", "ldap", "scim")

_ALIASES = {"oidc": "oidc-claims"}

_REGISTERED: dict[str, Callable[..., GroupDirectory]] = {}


def _builtin(name: str) -> Callable[..., GroupDirectory] | None:
    if name == "static":
        from athenaeum.access.directories.static import StaticDirectory

        return StaticDirectory
    if name == "oidc-claims":
        from athenaeum.access.directories.oidc_claims import OidcClaimsDirectory

        return OidcClaimsDirectory
    if name == "entra-graph":
        from athenaeum.access.directories.entra_graph import EntraGraphDirectory

        return EntraGraphDirectory
    if name == "ldap":
        from athenaeum.access.directories.ldap import LdapDirectory

        return LdapDirectory
    if name == "scim":
        from athenaeum.access.directories.scim import ScimDirectory

        return ScimDirectory
    return None


def _entry_points() -> list[Any]:
    """The declared entry points. The seam tests replace."""
    return list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))


def _load_entry_point(name: str) -> Callable[..., GroupDirectory] | None:
    for entry in _entry_points():
        if getattr(entry, "name", None) == name:
            loaded = entry.load()
            if not callable(loaded):
                raise ValueError(f"group directory {name!r} (entry point) is not callable")
            return loaded
    return None


def register_directory(name: str, factory: Callable[..., GroupDirectory]) -> None:
    """Register a directory *factory* under *name*.

    Raises ``ValueError`` for a built-in name (or the ``oidc`` alias), an empty
    name, or a non-callable factory.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("group directory name must be a non-empty string")
    if name in BUILTIN_DIRECTORY_NAMES or name in _ALIASES:
        raise ValueError(f"group directory {name!r} is built in and cannot be replaced")
    if not callable(factory):
        raise ValueError(f"group directory {name!r} factory is not callable")
    _REGISTERED[name] = factory


def get_directory(name: str, **kwargs: Any) -> GroupDirectory:
    """Build the directory named *name* (built in, registered or entry point)."""
    name = _ALIASES.get(name, name)
    factory = _builtin(name) or _REGISTERED.get(name) or _load_entry_point(name)
    if factory is None:
        known = sorted({*BUILTIN_DIRECTORY_NAMES, *_REGISTERED})
        raise ValueError(f"unknown group directory {name!r}: expected one of {', '.join(known)}")
    built = factory(**kwargs)
    if not isinstance(built, GroupDirectory):
        raise ValueError(f"group directory {name!r} has no groups()/active() methods")
    return built


def _directory_block(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    access = config.get("access") if isinstance(config, Mapping) else None
    block = access.get("directory") if isinstance(access, Mapping) else None
    return block if isinstance(block, Mapping) else {}


def select_directory_name(config: Mapping[str, Any] | None) -> str:
    """``access.directory.source`` (``oidc`` read as ``oidc-claims``), else ``static``."""
    named = _directory_block(config).get("source")
    chosen = named.strip() if isinstance(named, str) and named.strip() else "static"
    return _ALIASES.get(chosen, chosen)


def build_directory(
    config: Mapping[str, Any] | None,
    *,
    clock: Callable[[], float] = time.time,
    **kwargs: Any,
) -> GroupDirectory:
    """The configured directory with the configured ``cache_ttl`` / ``max_offline``.

    Raises ``ValueError`` for an unknown source or a bad duration. ``kwargs``
    go to the directory factory (a transport, a mapping of members).
    """
    block = _directory_block(config)
    name = select_directory_name(config)

    def seconds(key: str, default: float) -> float:
        return parse_duration(block[key]) if key in block else default

    if name == "oidc-claims":
        staleness = seconds("max_group_staleness", DEFAULT_MAX_GROUP_STALENESS)
        return get_directory(name, max_group_staleness=staleness, clock=clock, **kwargs)
    inner = get_directory(name, **kwargs)
    cache_ttl = seconds("cache_ttl", DEFAULT_CACHE_TTL)
    # The default offline allowance never undercuts a longer configured cache_ttl.
    max_offline = seconds("max_offline", max(DEFAULT_MAX_OFFLINE, cache_ttl))
    return CachingDirectory(
        inner,
        cache_ttl=cache_ttl,
        max_offline=max_offline,
        clock=clock,
    )
