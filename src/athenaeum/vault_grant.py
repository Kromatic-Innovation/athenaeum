# SPDX-License-Identifier: Apache-2.0
"""The per-vault read grant the storage facade's authorizer is given (athenaeum#3524).

Layering: L3 (imports :mod:`athenaeum.access`, L3, and :mod:`athenaeum.request_context`,
L0).

Design: ``docs/design/security-posture.md`` ("A read grant on the vault for a sensitive
read").

The storage facade imports no access module. A served process builds this predicate and
passes it to ``open_store(vault_read_allowed=...)``; the facade's authorizer asks it as one
part of its single decision for a read of a vault, and the facade writes the one audit row
(``access_audit``). This module audits nothing and holds no cache: it is the grant, not a
gate.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from athenaeum import storage
from athenaeum.access import can
from athenaeum.request_context import RequestContext

__all__ = ["caller_vault_read_check"]


def caller_vault_read_check(
    *,
    enforce: bool,
    config: dict[str, Any] | None,
    store: storage.StorageFacade | Callable[[], storage.StorageFacade],
) -> Callable[[RequestContext, str], bool]:
    """The per-caller vault grant: ``(caller, vault) -> bool``.

    Each answer is made for the principal of the caller it is handed and nothing is cached
    between calls: one facade serves many requests and a grant one request held never
    answers another. No principal holds nothing, and a vault the configuration cannot name
    is refused. ``enforce=False`` -- a process that is not a resource server -- allows
    every vault read.

    *store* is the store whose locations the grant reads, or a function of no arguments
    that returns it, for a caller that hands this check to the store it is still opening
    (``open_store(vault_read_allowed=...)``): the function is called per check, once the
    store exists (athenaeum#3919).
    """

    def check(caller: RequestContext, vault: str) -> bool:
        if not enforce:
            return True
        principal = caller.principal if isinstance(caller.principal, tuple) else None
        try:
            held = store if isinstance(store, storage.StorageFacade) else store()
            return can(principal, vault, "read", config=config, store=held)
        except ValueError:
            return False

    return check
