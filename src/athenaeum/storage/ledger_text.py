# SPDX-License-Identifier: Apache-2.0
"""Which fields of an in-store ledger may carry free text (athenaeum#3457).

A ledger append is screened (:meth:`athenaeum.storage.facade.StorageFacade.append`)
like any other write, but a ledger row is structured: most of its fields are ids,
hashes, enums and timestamps, and a few can carry text copied from a note or typed
by an operator or a model. This module declares, per ledger, which fields those
are. The facade screens a declared field as free text (a private value is routed to
its vault or discarded) and **refuses** a row that carries a private value in any
other field: a writer that puts free text where it declared none has broken its
own declaration, and an unscreened value must never reach history.

``*`` stands for "every field" and is used where a row's shape is not fixed (a plan,
a queue of decisions). A ledger named in :data:`LEDGERS_WITHOUT_FREE_TEXT` carries
none. A ledger in neither table is treated as carrying none, so an undeclared
writer is refused the moment it stores a private value, and
``tests/storage/test_screening_followups.py`` fails until its author declares it.

The tables moved to :mod:`athenaeum.storage.registry` (athenaeum#3521), where every
artifact's privacy treatment is declared; this module re-exports them and keeps
:func:`free_text_fields` as a thin reader of that declaration.

Layering: the storage seam (tier 3). Imports only the registry.
"""

from __future__ import annotations

from athenaeum.storage.registry import (
    ALL,
    LEDGER_FREE_TEXT,
    LEDGERS_WITHOUT_FREE_TEXT,
    OUT_OF_STORE_LEDGERS,
    canonical_ledger,
)

__all__ = [
    "ALL",
    "LEDGERS_WITHOUT_FREE_TEXT",
    "LEDGER_FREE_TEXT",
    "OUT_OF_STORE_LEDGERS",
    "canonical",
    "free_text_fields",
]


def canonical(name: str) -> str:
    """The declaration key of ledger object *name* (``wiki/``-relative or root-relative)."""
    return canonical_ledger(name)


def free_text_fields(name: str) -> frozenset[str]:
    """The fields of ledger *name* that may carry free text; empty when it carries none."""
    return LEDGER_FREE_TEXT.get(canonical_ledger(name), frozenset())
