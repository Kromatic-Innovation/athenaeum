# SPDX-License-Identifier: Apache-2.0
"""The ``ldap`` directory: users and group membership from an LDAP server (athenaeum#3288).

Layering: tier 3, access group.

A thin client over an injectable ``search(base, filter, attributes) -> entries``
callable, where each entry is a mapping of attribute name to a list of string
values. Any exception from it becomes
:class:`~athenaeum.access.directories.base.DirectoryUnavailable`.

Identity keys are ``("ldap", base, uid)``. Groups are the ``cn`` of each
``memberOf`` DN. An entry whose ``nsAccountLock`` is ``true`` is inactive.

:func:`ldap3_search` builds a ``search`` from the optional ``ldap3`` package
(``pip install athenaeum[ldap]``), imported only when it is called.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from athenaeum.access.directories.base import DirectoryUnavailable, IdentityKey, as_group_set

__all__ = ["LdapDirectory", "LdapSearch", "ldap3_search"]

LdapSearch = Callable[[str, str, Sequence[str]], Sequence[Mapping[str, Sequence[str]]]]

_ATTRIBUTES = ("memberOf", "nsAccountLock")
_CN = re.compile(r"(?:^|,)\s*cn=([^,]+)", re.IGNORECASE)


def _escape_filter(value: str) -> str:
    """RFC 4515 escaping of a filter value."""
    out = []
    for ch in value:
        out.append(f"\\{ord(ch):02x}" if ch in "\\*()\x00" else ch)
    return "".join(out)


class LdapDirectory:
    def __init__(self, search: LdapSearch) -> None:
        self._search = search

    def _entry(self, key: IdentityKey) -> Mapping[str, Sequence[str]] | None | DirectoryUnavailable:
        if len(key) != 3 or key[0] != "ldap" or not key[1] or not key[2]:
            return None
        try:
            entries = self._search(key[1], f"(uid={_escape_filter(key[2])})", _ATTRIBUTES)
        except Exception as exc:  # noqa: BLE001 - any transport failure fails closed
            return DirectoryUnavailable(f"ldap: {type(exc).__name__}")
        entries = list(entries)
        return entries[0] if len(entries) == 1 else None

    @staticmethod
    def _locked(entry: Mapping[str, Sequence[str]]) -> bool:
        return any(str(v).lower() == "true" for v in entry.get("nsAccountLock", ()))

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        entry = self._entry(tuple(identity_key))
        if isinstance(entry, DirectoryUnavailable):
            return entry
        if entry is None or self._locked(entry):
            return frozenset()
        names = []
        for dn in entry.get("memberOf", ()):
            found = _CN.search(str(dn))
            if found:
                names.append(found.group(1).strip())
        return as_group_set(names)

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        entry = self._entry(tuple(identity_key))
        if isinstance(entry, DirectoryUnavailable):
            return entry
        return entry is not None and not self._locked(entry)


def ldap3_search(  # pragma: no cover - needs a live server
    url: str, bind_dn: str, password: str
) -> LdapSearch:
    """A ``search`` over the optional ``ldap3`` package. Raises ``ImportError`` without it."""
    import ldap3  # type: ignore[import-not-found,unused-ignore]

    def search(base: str, flt: str, attributes: Sequence[str]) -> list[dict[str, Any]]:
        with ldap3.Connection(
            ldap3.Server(url), user=bind_dn, password=password, auto_bind=True
        ) as conn:
            conn.search(base, flt, attributes=list(attributes))
            return [
                {
                    k: [str(v) for v in (vals if isinstance(vals, list) else [vals])]
                    for k, vals in e["attributes"].items()
                }
                for e in conn.response
                if e.get("type") == "searchResEntry"
            ]

    return search
