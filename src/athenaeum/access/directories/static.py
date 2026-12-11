# SPDX-License-Identifier: Apache-2.0
"""The ``static`` directory: groups and active status from a fixed mapping (athenaeum#3288).

Layering: tier 3, access group.

The settings are constructor arguments, not ``access.directory`` keys, because
that block is a closed schema of the four timing keys and ``source``. A caller
that reads members from its own file builds the mapping and passes it in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from athenaeum.access.directories.base import DirectoryUnavailable, IdentityKey

__all__ = ["StaticDirectory"]


class StaticDirectory:
    """``members`` maps a group name to the identity keys in it.

    ``inactive`` lists identity keys known but switched off. An identity that
    appears in neither is unknown: no groups, not active.
    """

    def __init__(
        self,
        members: Mapping[str, Iterable[IdentityKey]] | None = None,
        *,
        inactive: Iterable[IdentityKey] = (),
    ) -> None:
        self._groups: dict[IdentityKey, set[str]] = {}
        for group, keys in (members or {}).items():
            for key in keys:
                self._groups.setdefault(tuple(key), set()).add(group)
        self._inactive = {tuple(key) for key in inactive}

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        key = tuple(identity_key)
        if key in self._inactive:
            return frozenset()
        return frozenset(self._groups.get(key, ()))

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        key = tuple(identity_key)
        return key in self._groups and key not in self._inactive
