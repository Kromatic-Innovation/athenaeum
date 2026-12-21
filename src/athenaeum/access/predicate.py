# SPDX-License-Identifier: Apache-2.0
"""One predicate for whether a principal holds a right on a location.

Reached as ``athenaeum.access.can`` through the package facade
(:mod:`athenaeum.access`); this module was ``athenaeum/access.py`` until the
access package was created (athenaeum#3284).

Layering: L3 (imports :mod:`athenaeum.store_rights`, :mod:`athenaeum.store_access`
and :mod:`athenaeum.config`, L2, and :mod:`athenaeum.storage` and
:mod:`athenaeum.models`, L1).

Design: ``docs/design/federation-store-access.md`` §16.

:func:`can` answers from the location's store declaration with the existing
parser and rights resolution. It adds no right and reads no policy file. It
returns a boolean, never a role name, and nothing here keys on a role.

* A valid declaration: the union of the rights of every role that lists the
  principal directly or through a group.
* No declaration: the install's owner (the identity key of ``owner.asserter``)
  holds every right; everyone else holds none.
* An invalid declaration, or a directory that cannot answer: nobody but the
  owner holds read, and the owner holds read only. Failure narrows.

Resolution is held per process by :mod:`athenaeum.store_rights`. Do not call
:func:`can` from the recall query path.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import resolve_owner_asserter
from athenaeum.models import asserter_identity_key
from athenaeum.storage import available_adapters
from athenaeum.store_access import RIGHTS
from athenaeum.store_rights import READER_ONLY, _held_rights

__all__ = ["can"]


def held_identity_rights(
    surface_root: Path,
    identity: tuple[str, ...] | None,
) -> tuple[frozenset[str] | None, bool]:
    """``(rights, narrowed)`` held for *identity* on *surface_root*: resolved once.

    ``rights`` is ``None`` when the surface has no declaration. ``narrowed`` is
    true when the declaration is invalid, the directory cannot answer, or
    resolution raised; ``rights`` is then :data:`~athenaeum.store_rights.READER_ONLY`.
    The answer is held in the per-process table :mod:`athenaeum.store_rights`
    keeps for the owner's rights, for any identity key.
    """
    return _held_rights(surface_root, identity)


def can(
    principal: Sequence[str] | None,
    location: str,
    right: str,
    *,
    config: dict[str, Any] | None,
    store: storage.StoreArg,
) -> bool:
    """Whether the identity key *principal* holds *right* on the named *location*.

    Raises ``ValueError`` for a right outside ``read, propose, compile, answer``
    and for a location the configuration does not name. An empty principal is
    ``False``.
    """
    if right not in RIGHTS:
        raise ValueError(f"unknown right {right!r}: expected one of {', '.join(RIGHTS)}")
    adapters = available_adapters(config)
    if location not in adapters:
        raise ValueError(f"unknown location {location!r}")
    if not principal or isinstance(principal, str):
        return False
    identity = tuple(principal)
    res = storage.resolve_store_arg(store, "knowledge_root")
    root = adapters[location].resolve_root(res.store.directory())
    owner = tuple(asserter_identity_key(resolve_owner_asserter(config)))
    is_owner = bool(owner) and identity == owner

    rights, narrowed = held_identity_rights(root, identity)
    if rights is None:
        return is_owner
    if narrowed:
        return is_owner and right in READER_ONLY
    return right in rights
