# SPDX-License-Identifier: Apache-2.0
"""Where storage gets the declared rights of a store from, without importing the access seam.

The write guard and the index gather (:mod:`athenaeum.storage.routing`) are
authorization checks, and the rules they ask belong to the access seam, which
storage must not import. The composition root, :mod:`athenaeum` itself, holds a
provider of them; it runs before any ``athenaeum.*`` module, so every command,
server and library user has it. This module adopts that provider when it is
imported. The provider imports the access module only when it is called.

With no provider the checks fail closed: :func:`store_rights_resolver` raises,
so a missing provider is never read as "no declaration".

A plain module-level slot, not a context variable: it must hold in every thread.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import athenaeum

__all__ = ["RightsNotInstalledError", "store_rights_resolver"]


class RightsNotInstalledError(RuntimeError):
    """No provider of declared store rights is installed; the check cannot be made."""


#: Returns the object with ``declared_surface_rights`` and ``declared_mount_state``.
_provider: Callable[[], Any] | None = getattr(athenaeum, "_store_rights_provider", None)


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
