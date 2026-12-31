# SPDX-License-Identifier: Apache-2.0
"""Who is acting: the one caller type and the ambient caller (athenaeum#3237).

:class:`RequestContext` is a frozen record of the caller of one piece of work.
Every field is optional. The storage facade takes its caller from a
:mod:`contextvars` variable set with :func:`acting_as`, so a routine never
passes a caller down its call chain and cannot forget to.

The ambient caller lives in a :mod:`contextvars` variable, so it follows an
``await``, ``asyncio.to_thread`` and ``contextvars.copy_context().run``, but NOT a
plain ``threading.Thread`` or a ``concurrent.futures`` pool worker started inside
the block: those begin with no caller, and the facade then acts as
``system:unattributed`` (an anonymous caller that reads no vault). Hand work to
such a thread with ``contextvars.copy_context().run`` to keep the caller
(athenaeum#3449).

``RequestContext.system(name)`` names a routine started by an entry point
(``cli``, ``hook``, ``scheduled``). What a system name means is decided by the
authorizer, not here.

Layering: tier 0 foundation. Standard library only.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace

__all__ = [
    "REMOTE_CALL",
    "AccessDenied",
    "Caller",
    "RequestContext",
    "SYSTEM_PREFIX",
    "acting_as",
    "background_listing",
    "current_caller",
    "internal_listing",
]

#: A system caller's ``principal`` starts with this.
SYSTEM_PREFIX = "system:"


class AccessDenied(PermissionError):
    """The authorizer refused an operation; no backend was called."""

    def __init__(self, op: str, location: str, reason: str | None) -> None:
        detail = f": {reason}" if reason else ""
        super().__init__(f"{op} refused on location {location!r}{detail}")
        self.op = op
        self.location = location
        self.reason = reason


@dataclass(frozen=True)
class RequestContext:
    """The caller of one piece of work. No field is required.

    ``delegation_ceiling`` is ``None`` for no ceiling, else the right names a
    delegated token allows. The access module's builders
    (:mod:`athenaeum.access.context`) fill these fields for each entry point.
    """

    principal: str | tuple[str, ...] | None = None
    on_behalf_of: str | None = None
    host_application: str | None = None
    model: str | None = None
    device: str | None = None
    session: str | None = None
    transport: str | None = None
    # athenaeum#3292: what the access module needs to decide and to log. Plain
    # strings here (tier 0); the access module reads them as its own vocabularies:
    # ``kind`` a PrincipalKind value, ``proof`` an IdentityProof value,
    # ``act_authorship`` an Authorship value and ``channel`` a Channel value.
    kind: str | None = None
    identity_key: tuple[str, ...] | None = None
    host: str | None = None
    client_type: str | None = None
    proof: str | None = None
    delegation_ceiling: tuple[str, ...] | None = None
    request_id: str | None = None
    act_authorship: str | None = None
    channel: str | None = None
    #: The privacy rules whose values this caller may read, where a server says so for the
    #: note it writes (:mod:`athenaeum.note_rights`).
    may_read: tuple[str, ...] | None = None

    @classmethod
    def system(cls, name: str) -> RequestContext:
        """A routine started by an entry point, called *name*."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a system caller needs a non-empty name")
        return cls(principal=f"{SYSTEM_PREFIX}{name.strip()}", transport="system")

    @property
    def system_name(self) -> str | None:
        """The name given to :meth:`system`, or ``None`` for any other caller."""
        principal = self.principal
        if isinstance(principal, str) and principal.startswith(SYSTEM_PREFIX):
            return principal[len(SYSTEM_PREFIX) :]
        return None

    def label(self) -> str:
        """A short text for an audit line: the principal, never a value."""
        principal = self.principal
        if principal is None:
            return "anonymous"
        if isinstance(principal, tuple):
            return "/".join(principal)
        return principal


#: There is no second caller type.
Caller = RequestContext

#: Whether the tool call in progress came over HTTP.
REMOTE_CALL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "athenaeum_remote_call", default=False
)

_CALLER: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar(
    "athenaeum_caller", default=None
)


def current_caller() -> RequestContext | None:
    """The caller set by the innermost :func:`acting_as`, or ``None``."""
    return _CALLER.get()


@contextmanager
def acting_as(caller: RequestContext | None) -> Iterator[RequestContext | None]:
    """Run the block as *caller* (``None`` clears the caller for the block)."""
    token = _CALLER.set(caller)
    try:
        yield caller
    finally:
        _CALLER.reset(token)


@contextmanager
def internal_listing() -> Iterator[RequestContext]:
    """Run an internal, non-value existence or redaction listing as the install's owner.

    athenaeum#3486 disposition: a tool call runs as a request principal, and some of
    its internals list a vault (is there a record, which fields are redacted, which
    queue items exist) before the tool's own per-vault gate decides which values the
    principal may receive. Those listings ran ungated before reads went through a
    store; this keeps exactly that. Wrap ONLY the listing call, never a read that
    returns a value: the tool's gate, not this block, decides what leaves the tool.
    """
    outer = current_caller()
    listing = RequestContext.system("cli")
    if outer is not None and outer.system_name == "hook":
        listing = replace(listing, request_id="hook-request")
    elif outer is not None and outer.system_name not in ("cli", "scheduled", "librarian"):
        # athenaeum#4171: made for a request (or a hook), so it is not one of the
        # engine's own reads: the access ledgers write it as a row, not a count.
        listing = replace(listing, request_id=outer.request_id or "served-request")
    elif outer is not None and outer.request_id:
        listing = replace(listing, request_id=outer.request_id)
    with acting_as(listing) as caller:
        assert caller is not None
        yield caller


@contextmanager
def background_listing(request_id: str) -> Iterator[RequestContext]:
    """:func:`internal_listing` for work that no request asked for (athenaeum#4295).

    Where the listing would be written as rows, as on a server, the rows carry
    *request_id* rather than a request's. An engine command's own reads are unchanged
    and stay counted.
    """
    with internal_listing() as listing:
        if listing.request_id is None:
            yield listing
            return
        with acting_as(replace(listing, request_id=request_id)) as caller:
            assert caller is not None
            yield caller
