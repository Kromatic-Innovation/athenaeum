# SPDX-License-Identifier: Apache-2.0
"""The ``ldap`` directory: users and group membership from an LDAP server (athenaeum#3288).

Layering: tier 3, access group.

A thin client over an injectable ``search(base, filter, attributes) -> entries``
callable, where each entry is a mapping of attribute name to a list of string
values. Any exception from it becomes
:class:`~athenaeum.access.directories.base.DirectoryUnavailable`.

Identity keys are ``("ldap", base, uid)``. The directory is configured with a
``base_dn`` and answers only for keys whose base equals it (compared exactly);
any other key is an unknown identity and costs no search call.

Groups are named by an administrator-controlled identifier, never a display
name: here, the full ``memberOf`` DN exactly as the server returned it, with
only surrounding whitespace stripped. Two groups with the same ``cn`` in
different OUs therefore stay distinct. Policy that names an LDAP group names
its DN. An entry whose ``nsAccountLock`` is ``true`` is inactive.

:func:`ldap3_search` builds a ``search`` from the optional ``ldap3`` package
(``pip install athenaeum[ldap]``), imported only when it is called. It requires
TLS with certificate validation: ``ldaps://``, or ``ldap://`` with
``start_tls=True``. Anything else is refused with ``ValueError`` before any
connection is made, so the bind password is never sent in the clear.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from athenaeum.access.directories.base import DirectoryUnavailable, IdentityKey, as_group_set

__all__ = ["LdapDirectory", "LdapSearch", "check_ldap_url", "ldap3_search"]

LdapSearch = Callable[[str, str, Sequence[str]], Sequence[Mapping[str, Sequence[str]]]]

_ATTRIBUTES = ("memberOf", "nsAccountLock")


def _escape_filter(value: str) -> str:
    """RFC 4515 escaping of a filter value."""
    out = []
    for ch in value:
        out.append(f"\\{ord(ch):02x}" if ch in "\\*()\x00" else ch)
    return "".join(out)


class LdapDirectory:
    def __init__(self, search: LdapSearch, *, base_dn: str) -> None:
        if not isinstance(base_dn, str) or not base_dn.strip():
            raise ValueError("ldap directory requires a non-empty base_dn")
        self._search = search
        self._base = base_dn

    def _entry(self, key: IdentityKey) -> Mapping[str, Sequence[str]] | None | DirectoryUnavailable:
        if len(key) != 3 or key[0] != "ldap" or key[1] != self._base or not key[2]:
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
        return as_group_set(str(dn).strip() for dn in entry.get("memberOf", ()))

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        entry = self._entry(tuple(identity_key))
        if isinstance(entry, DirectoryUnavailable):
            return entry
        return entry is not None and not self._locked(entry)


def check_ldap_url(url: str, *, start_tls: bool = False) -> bool:
    """Whether *url* is ``ldaps://``; raise ``ValueError`` unless the link will be encrypted.

    ``ldaps://`` is accepted. ``ldap://`` is accepted only with ``start_tls``.
    Any other scheme, or a plain ``ldap://`` without StartTLS, is refused.
    """
    scheme = url.split("://", 1)[0].lower() if isinstance(url, str) and "://" in url else ""
    if scheme == "ldaps":
        return True
    if scheme == "ldap" and start_tls:
        return False
    raise ValueError(
        f"refusing LDAP url {url!r}: use ldaps://, or ldap:// with start_tls=True; "
        "a bind password must never be sent unencrypted"
    )


def ldap3_search(  # pragma: no cover - needs a live server
    url: str,
    bind_dn: str,
    password: str,
    *,
    start_tls: bool = False,
    ca_file: str | None = None,
) -> LdapSearch:
    """A ``search`` over the optional ``ldap3`` package, over validated TLS only.

    Raises ``ValueError`` (before connecting) for a URL that is not ``ldaps://``
    or ``ldap://`` with *start_tls*, and ``ImportError`` without ``ldap3``.
    Server certificates are always validated (``CERT_REQUIRED``), against
    *ca_file* when given, else the system trust store.
    """
    use_ssl = check_ldap_url(url, start_tls=start_tls)
    import ssl

    import ldap3  # type: ignore[import-not-found,unused-ignore]

    tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=ca_file)
    server = ldap3.Server(url, use_ssl=use_ssl, tls=tls)

    def search(base: str, flt: str, attributes: Sequence[str]) -> list[dict[str, Any]]:
        # StartTLS runs before the bind, so the password never crosses in the clear.
        mode = ldap3.AUTO_BIND_TLS_BEFORE_BIND if start_tls else ldap3.AUTO_BIND_NO_TLS
        conn = ldap3.Connection(
            server, user=bind_dn, password=password, auto_bind=mode, raise_exceptions=True
        )
        try:
            conn.search(base, flt, attributes=list(attributes))
            return [
                {
                    k: [str(v) for v in (vals if isinstance(vals, list) else [vals])]
                    for k, vals in e["attributes"].items()
                }
                for e in conn.response
                if e.get("type") == "searchResEntry"
            ]
        finally:
            conn.unbind()

    return search
