# SPDX-License-Identifier: Apache-2.0
"""The ``entra-graph`` directory: Microsoft Graph users and group membership (athenaeum#3288).

Layering: tier 3, access group.

A thin client over an injectable ``transport(path) -> mapping`` that returns the
parsed JSON of a Graph GET. The transport raises
:class:`~athenaeum.access.directories.base.DirectoryNotFound` for a 404 and any
other exception for a failure; the client turns the latter into
:class:`~athenaeum.access.directories.base.DirectoryUnavailable`. Authentication
and HTTP belong to the transport. There is no default transport.

Identity keys are the tenant-scoped Entra form ``(iss, "entra", tid, oid)``;
the object id (the last part) is looked up.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from athenaeum.access.directories.base import (
    DirectoryNotFound,
    DirectoryUnavailable,
    IdentityKey,
    as_group_set,
)

__all__ = ["EntraGraphDirectory", "GraphTransport"]

GraphTransport = Callable[[str], Mapping[str, Any]]


class EntraGraphDirectory:
    def __init__(self, transport: GraphTransport) -> None:
        self._transport = transport

    def _get(self, path: str) -> Mapping[str, Any] | None | DirectoryUnavailable:
        try:
            return self._transport(path)
        except DirectoryNotFound:
            return None
        except Exception as exc:  # noqa: BLE001 - any transport failure fails closed
            return DirectoryUnavailable(f"entra-graph: {type(exc).__name__}")

    @staticmethod
    def _oid(key: IdentityKey) -> str | None:
        return key[-1] if len(key) == 4 and key[1] == "entra" and key[-1] else None

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        oid = self._oid(tuple(identity_key))
        if oid is None:
            return frozenset()
        user = self._get(f"/users/{oid}?$select=id,accountEnabled")
        if isinstance(user, DirectoryUnavailable):
            return user
        if user is None or user.get("accountEnabled") is not True:
            return frozenset()
        body = self._get(
            f"/users/{oid}/transitiveMemberOf/microsoft.graph.group?$select=displayName"
        )
        if isinstance(body, DirectoryUnavailable):
            return body
        rows = (body or {}).get("value")
        if not isinstance(rows, list):
            return DirectoryUnavailable("entra-graph: malformed membership response")
        return as_group_set(r.get("displayName") for r in rows if isinstance(r, Mapping))

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        oid = self._oid(tuple(identity_key))
        if oid is None:
            return False
        user = self._get(f"/users/{oid}?$select=id,accountEnabled")
        if isinstance(user, DirectoryUnavailable):
            return user
        return user is not None and user.get("accountEnabled") is True
