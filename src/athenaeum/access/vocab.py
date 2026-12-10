# SPDX-License-Identifier: Apache-2.0
"""Every closed vocabulary the access package uses (access epic athenaeum#3282).

Layering: tier 0 foundation. Imports the standard library only, so any module
may name a right, a proof level or a denial reason without pulling in policy,
storage or configuration.

Each vocabulary is a string :class:`~enum.Enum`. Parsing is the constructor:
``Right("read")`` returns the member and an unknown value raises
:class:`ValueError`. Each class carries a ``VERSION`` integer, bumped whenever
its member set changes, so a stored decision can say which vocabulary it was
made under.

None of these enums is ordered. Comparing two members with ``<``, ``<=``,
``>`` or ``>=`` raises :class:`TypeError` rather than falling back to string
order, which would rank values alphabetically. The one ordered vocabulary,
:class:`IdentityProof`, is compared through :meth:`IdentityProof.rank`.
:class:`Authorship` has no ordering at all: a condition on authorship names a
set of values.
"""

from __future__ import annotations

from enum import Enum, nonmember
from typing import Any, ClassVar, NoReturn

__all__ = [
    "AsserterKind",
    "Authorship",
    "Channel",
    "IdentityProof",
    "PrincipalKind",
    "Reason",
    "Right",
]


class _Vocab(str, Enum):
    """A closed string vocabulary: parse by value, no ordering, ``str()`` is the value."""

    def __str__(self) -> str:
        return str(self.value)

    def _unordered(self, other: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} values are not ordered")

    __lt__ = _unordered
    __le__ = _unordered
    __gt__ = _unordered
    __ge__ = _unordered


class Right(_Vocab):
    """A right a principal may hold. The last five are *acts* (:attr:`ACTS`).

    An act is accepted only through a local channel, never over HTTP.
    """

    VERSION = nonmember(1)
    #: The rights that are acts, filled in below the class.
    ACTS: ClassVar[frozenset[Right]]

    READ = "read"
    PROPOSE = "propose"
    WRITE = "write"
    COMPILE = "compile"
    APPROVE = "approve"
    MANAGE_POLICY = "manage-policy"
    MANAGE_IDENTITIES = "manage-identities"
    ERASE = "erase"
    BREAK_GLASS = "break-glass"


Right.ACTS = frozenset(
    {
        Right.APPROVE,
        Right.MANAGE_POLICY,
        Right.MANAGE_IDENTITIES,
        Right.ERASE,
        Right.BREAK_GLASS,
    }
)


class IdentityProof(_Vocab):
    """How strongly a request's principal was identified.

    Ordered by :meth:`rank`, which ``min:`` conditions use:
    ``none < declared < local-account < holder-attested < token-verified = key-signed``.
    """

    VERSION = nonmember(1)

    NONE = "none"
    DECLARED = "declared"
    LOCAL_ACCOUNT = "local-account"
    HOLDER_ATTESTED = "holder-attested"
    TOKEN_VERIFIED = "token-verified"
    KEY_SIGNED = "key-signed"

    def rank(self) -> int:
        """This proof's position; equal ranks are equally strong."""
        return _IDENTITY_RANK[self]


_IDENTITY_RANK: dict[IdentityProof, int] = {
    IdentityProof.NONE: 0,
    IdentityProof.DECLARED: 1,
    IdentityProof.LOCAL_ACCOUNT: 2,
    IdentityProof.HOLDER_ATTESTED: 3,
    IdentityProof.TOKEN_VERIFIED: 4,
    IdentityProof.KEY_SIGNED: 4,
}


class Authorship(_Vocab):
    """How the author of a record is known. Unordered: conditions name sets.

    The values in :attr:`RESERVED` are part of the vocabulary but are never
    produced yet.
    """

    VERSION = nonmember(1)
    #: Values reserved for later work, filled in below the class.
    RESERVED: ClassVar[frozenset[Authorship]]

    UNKNOWN = "unknown"
    DECLARED = "declared"
    LOCAL_ACCOUNT = "local-account"
    KEY_SIGNED = "key-signed"
    CONFIRMED = "confirmed"
    WITNESSED = "witnessed"


Authorship.RESERVED = frozenset({Authorship.KEY_SIGNED, Authorship.CONFIRMED, Authorship.WITNESSED})


class PrincipalKind(_Vocab):
    """What kind of actor a principal is."""

    VERSION = nonmember(1)

    PERSON = "person"
    AGENT = "agent"
    SERVICE = "service"
    LIBRARIAN = "librarian"
    DETECTOR = "detector"
    ANONYMOUS = "anonymous"


class AsserterKind(_Vocab):
    """Who asserted a claim, relative to its subject."""

    VERSION = nonmember(1)

    SELF = "self"
    AGENT_INFERENCE = "agent-inference"
    THIRD_PARTY = "third-party"
    UNKNOWN = "unknown"


class Channel(_Vocab):
    """The route a request arrived by."""

    VERSION = nonmember(1)

    CLI = "cli"
    STDIO = "stdio"
    HTTP = "http"
    HAND_EDIT = "hand-edit"
    SCHEDULED = "scheduled"
    FILE_DROP = "file-drop"
    ARRIVAL = "arrival"


class Reason(_Vocab):
    """Why an access decision came out as it did."""

    VERSION = nonmember(1)

    GRANTED = "granted"
    GRANTED_BREAK_GLASS = "granted-break-glass"
    NO_GRANT = "no-grant"
    UNKNOWN_PRINCIPAL = "unknown-principal"
    PRINCIPAL_INACTIVE = "principal-inactive"
    HOST_NOT_ALLOWED = "host-not-allowed"
    CLIENT_TYPE = "client-type"
    IDENTITY_TOO_WEAK = "identity-too-weak"
    ACT_CHANNEL = "act-channel"
    AGENT_EXCEEDS_PERSON = "agent-exceeds-person"
    DELEGATION_CEILING = "delegation-ceiling"
    DIRECTORY_UNAVAILABLE = "directory-unavailable"
    POLICY_INVALID = "policy-invalid"
    NO_POLICY = "no-policy"
    AUDIT_UNWRITABLE = "audit-unwritable"
    UNKNOWN_RESOURCE = "unknown-resource"
