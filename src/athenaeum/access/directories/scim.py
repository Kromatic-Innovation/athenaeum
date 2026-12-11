# SPDX-License-Identifier: Apache-2.0
"""The ``scim`` directory: a SCIM 2.0 ``/Users`` endpoint (athenaeum#3288).

Layering: tier 3, access group.

A thin client over an injectable ``transport(path, params) -> mapping`` that
returns the parsed JSON of a SCIM GET. Failures raise; any exception becomes
:class:`~athenaeum.access.directories.base.DirectoryUnavailable`. The user is
found by ``id``. The directory is configured with the ``issuer`` it serves and
answers only for ``(iss, sub)`` keys whose ``iss`` matches; any other key is an
unknown identity and costs no transport call. A response is accepted only when
exactly one returned resource has an ``id`` equal to the requested one: zero
matches, a server that ignored the filter and returned another user, or a
duplicate all mean "not found" (so inactive). The user's ``active`` flag and
``groups[].value`` values (the group ids, never the display names, which are
not unique or administrator-controlled) are read from the User resource. There is no
default transport.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from athenaeum.access.directories.base import DirectoryUnavailable, IdentityKey, as_group_set

__all__ = ["ScimDirectory", "ScimTransport"]

ScimTransport = Callable[[str, Mapping[str, str]], Mapping[str, Any]]


class ScimDirectory:
    def __init__(self, transport: ScimTransport, *, issuer: str) -> None:
        if not isinstance(issuer, str) or not issuer.strip():
            raise ValueError("scim directory requires a non-empty issuer")
        self._transport = transport
        self._issuer = issuer

    def _user(self, key: IdentityKey) -> Mapping[str, Any] | None | DirectoryUnavailable:
        if len(key) != 2 or key[0] != self._issuer or not key[1]:
            return None
        sub = key[1]
        uid = sub.replace("\\", "\\\\").replace('"', '\\"')
        try:
            body = self._transport("/Users", {"filter": f'id eq "{uid}"'})
        except Exception as exc:  # noqa: BLE001 - any transport failure fails closed
            return DirectoryUnavailable(f"scim: {type(exc).__name__}")
        rows = body.get("Resources") if isinstance(body, Mapping) else None
        if not isinstance(rows, list):
            return DirectoryUnavailable("scim: malformed response")
        users = [r for r in rows if isinstance(r, Mapping) and r.get("id") == sub]
        return users[0] if len(users) == 1 else None

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        user = self._user(tuple(identity_key))
        if isinstance(user, DirectoryUnavailable):
            return user
        if user is None or user.get("active") is not True:
            return frozenset()
        rows = user.get("groups")
        if not isinstance(rows, list):
            return frozenset()
        return as_group_set(r.get("value") for r in rows if isinstance(r, Mapping))

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        user = self._user(tuple(identity_key))
        if isinstance(user, DirectoryUnavailable):
            return user
        return user is not None and user.get("active") is True
