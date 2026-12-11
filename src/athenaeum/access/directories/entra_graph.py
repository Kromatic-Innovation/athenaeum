# SPDX-License-Identifier: Apache-2.0
"""The ``entra-graph`` directory: Microsoft Graph users and group membership (athenaeum#3288).

Layering: tier 3, access group.

A thin client over an injectable ``transport(path) -> mapping`` that returns the
parsed JSON of a Graph GET. The transport raises
:class:`~athenaeum.access.directories.base.DirectoryNotFound` for a 404 and any
other exception for a failure; the client turns the latter into
:class:`~athenaeum.access.directories.base.DirectoryUnavailable`. Authentication
and HTTP belong to the transport. There is no default transport.

Identity keys are the tenant-scoped Entra form ``(iss, "entra", tid, oid)``.
The directory is configured with a ``tenant_id`` (and optionally an ``issuer``)
and answers only for keys whose tenant, and issuer when set, match; any other
key is an unknown identity (no groups, not active) and costs no transport call.

Groups are returned by group object ``id``, never ``displayName``: a display
name is neither unique nor administrator-controlled (any user may create a
group called ``admins``). Policy that names an Entra group names its object id.
Membership follows ``@odata.nextLink`` pagination; the link is handed to the
transport as the next path, but only when its scheme and host match the
configured Graph base (default ``https://graph.microsoft.com``); a link to any
other origin stops the lookup with ``DirectoryUnavailable`` and is never handed
to the transport.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from athenaeum.access.directories.base import (
    DirectoryNotFound,
    DirectoryUnavailable,
    IdentityKey,
    as_group_set,
)

__all__ = ["DEFAULT_GRAPH_BASE", "EntraGraphDirectory", "GraphTransport"]

DEFAULT_GRAPH_BASE = "https://graph.microsoft.com"
_MAX_PAGES = 1000

GraphTransport = Callable[[str], Mapping[str, Any]]


class EntraGraphDirectory:
    def __init__(
        self,
        transport: GraphTransport,
        *,
        tenant_id: str,
        issuer: str | None = None,
        graph_base: str = DEFAULT_GRAPH_BASE,
    ) -> None:
        base = urlsplit(graph_base)
        if base.scheme != "https" or not base.netloc:
            raise ValueError("entra-graph graph_base must be an https URL")
        self._origin = (base.scheme, base.netloc.lower())
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("entra-graph directory requires a non-empty tenant_id")
        self._transport = transport
        self._tenant = tenant_id
        self._issuer = issuer

    def _get(self, path: str) -> Mapping[str, Any] | None | DirectoryUnavailable:
        try:
            return self._transport(path)
        except DirectoryNotFound:
            return None
        except Exception as exc:  # noqa: BLE001 - any transport failure fails closed
            return DirectoryUnavailable(f"entra-graph: {type(exc).__name__}")

    def _oid(self, key: IdentityKey) -> str | None:
        if len(key) != 4 or key[1] != "entra" or key[2] != self._tenant or not key[3]:
            return None
        if self._issuer is not None and key[0] != self._issuer:
            return None
        return key[3]

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        oid = self._oid(tuple(identity_key))
        if oid is None:
            return frozenset()
        user = self._get(f"/users/{oid}?$select=id,accountEnabled")
        if isinstance(user, DirectoryUnavailable):
            return user
        if user is None or user.get("accountEnabled") is not True:
            return frozenset()
        found: set[str] = set()
        path: str | None = f"/users/{oid}/transitiveMemberOf/microsoft.graph.group?$select=id"
        pages = 0
        while path is not None:
            pages += 1
            if pages > _MAX_PAGES:
                return DirectoryUnavailable("entra-graph: too many membership pages")
            body = self._get(path)
            if isinstance(body, DirectoryUnavailable):
                return body
            rows = (body or {}).get("value")
            if not isinstance(rows, list):
                return DirectoryUnavailable("entra-graph: malformed membership response")
            found |= as_group_set(r.get("id") for r in rows if isinstance(r, Mapping))
            nxt = (body or {}).get("@odata.nextLink")
            path = None
            if isinstance(nxt, str) and nxt:
                link = urlsplit(nxt)
                if (link.scheme.lower(), link.netloc.lower()) != self._origin:
                    return DirectoryUnavailable("entra-graph: nextLink points at another origin")
                path = nxt
        return frozenset(found)

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        oid = self._oid(tuple(identity_key))
        if oid is None:
            return False
        user = self._get(f"/users/{oid}?$select=id,accountEnabled")
        if isinstance(user, DirectoryUnavailable):
            return user
        return user is not None and user.get("accountEnabled") is True
