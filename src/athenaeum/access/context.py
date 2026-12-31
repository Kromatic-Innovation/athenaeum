# SPDX-License-Identifier: Apache-2.0
"""Request-context builders, one per entry point (access epic athenaeum#3282, athenaeum#3292).

Every entry point builds the caller of its work here, so each one fills the
same fields of :class:`athenaeum.request_context.RequestContext` the same way.
The authorizer (:mod:`athenaeum.access.authorization`) reads them.

============  ==========================================================  ==============
builder       who                                                         channel / proof
============  ==========================================================  ==============
``http``      an agent: ``(person, client id)``, acting for the person   http / token-verified
                                                                          (declared when no token
                                                                          was verified, none
                                                                          without a person)
``stdio``     an agent: ``(owner, clientInfo name)``, acting for the      stdio / declared
              install's owner
``cli``       the system caller ``cli``: the operator                    cli / local-account
``hook``      the system caller ``hook``: the operator                   cli / local-account
``hand_edit`` the system caller ``hand-edit``: the operator editing a     hand-edit / local-account
              queue file on the machine that holds the store
``scheduled`` the system caller ``scheduled``: the store's librarian     scheduled / local-account
``file_drop`` an anonymous caller: a file dropped into an intake folder   file-drop / none
``arrival``   an anonymous caller, unless the arriving item declares     arrival / declared
              its writer's identity key                                   (none without one)
============  ==========================================================  ==============

System callers keep ``transport="system"`` and the ``system:<name>`` principal
of :meth:`RequestContext.system`, so the storage seam's own checks treat them
exactly as before. A served MCP request keeps ``transport="mcp"`` and the
identity key its provider resolved as ``principal`` (the per-vault read grant
reads it).

An identity key part may hold whitespace (a clientInfo name such as ``My
Client``); every part is folded to one printable token here, so the decision
log, which refuses whitespace, can always record it.

Layering: L3 (access). Imports the tier-0 request context and vocabularies only.
"""

from __future__ import annotations

import re

from athenaeum.access.vocab import Authorship, Channel, IdentityProof, PrincipalKind, Right
from athenaeum.request_context import SYSTEM_PREFIX, RequestContext

__all__ = [
    "BUILDERS",
    "OWNER",
    "arrival",
    "cli",
    "file_drop",
    "hand_edit",
    "hook",
    "http",
    "scheduled",
    "serve",
    "stdio",
    "system",
    "token",
]

#: The owner of a local install, as a stdio agent acts for it.
OWNER = "owner"

_UNSAFE = re.compile(r"[^\x21-\x7e]+")


def token(value: object) -> str | None:
    """*value* as one printable ASCII token (runs of anything else become ``_``), or ``None``."""
    if value is None:
        return None
    text = _UNSAFE.sub("_", str(value)).strip("_")
    return text[:256] or None


def _key(parts: tuple[object, ...]) -> tuple[str, ...] | None:
    cleaned = tuple(t for t in (token(p) for p in parts) if t is not None)
    return cleaned or None


def _scopes(scopes: object) -> tuple[str, ...] | None:
    """The delegation ceiling of a token's *scopes*: the scopes that name a right.

    A token whose scopes name no right (``openid``, ``mcp``) sets no ceiling: its
    scopes speak another vocabulary, not a narrowing of the person's rights.
    """
    if scopes is None:
        return None
    raw = scopes.split() if isinstance(scopes, str) else [str(s) for s in scopes]  # type: ignore[attr-defined]
    rights = {r.value for r in Right}
    named = tuple(s for s in raw if s in rights)
    return named or None


def system(name: str, channel: Channel, *, request_id: str | None = None) -> RequestContext:
    """A system caller *name* arriving by *channel*: a local routine of the install."""
    # The record of a system caller, as ``RequestContext.system`` makes it. Only an
    # entry point (a surface) runs work as it, with ``acting_as``.
    return RequestContext(
        principal=f"{SYSTEM_PREFIX}{name}",
        transport="system",
        kind=(PrincipalKind.LIBRARIAN if name == "scheduled" else PrincipalKind.PERSON).value,
        channel=channel.value,
        proof=IdentityProof.LOCAL_ACCOUNT.value,
        act_authorship=Authorship.LOCAL_ACCOUNT.value,
        request_id=token(request_id),
    )


def serve() -> RequestContext:
    """A server process outside any one request: anonymous, never the owner."""
    return RequestContext(
        principal=f"{SYSTEM_PREFIX}serve",
        transport="system",
        kind=PrincipalKind.ANONYMOUS.value,
        proof=IdentityProof.NONE.value,
        act_authorship=Authorship.UNKNOWN.value,
    )


def cli(*, request_id: str | None = None) -> RequestContext:
    """The command line: the operator, on this machine."""
    return system("cli", Channel.CLI, request_id=request_id)


def hook(*, request_id: str | None = None) -> RequestContext:
    """An agent-host hook (Claude Code, Codex) run on this machine: the operator."""
    return system("hook", Channel.CLI, request_id=request_id)


def hand_edit(*, request_id: str | None = None) -> RequestContext:
    """A hand edit of a queue file on the machine that holds the store: the operator."""
    return system("hand-edit", Channel.HAND_EDIT, request_id=request_id)


def scheduled(*, request_id: str | None = None) -> RequestContext:
    """A scheduled job (ingestion, the nightly run): the store's librarian."""
    return system("scheduled", Channel.SCHEDULED, request_id=request_id)


def http(
    person: tuple[str, ...] | None,
    client_id: str | None,
    *,
    host: str | None = None,
    client_type: str | None = None,
    scopes: object = None,
    request_id: str | None = None,
    session: str | None = None,
    verified: bool = True,
) -> RequestContext:
    """A served HTTP request: the agent ``(person, client id)`` acting for *person*.

    *person* is the identity key the identity provider resolved (``None``: no
    person, an anonymous request). *verified* says whether it came from a token
    the server verified: only then is the proof ``token-verified``; otherwise the
    person is merely ``declared``. *scopes* are the token's scopes, the
    delegation ceiling (``None``: no ceiling).
    """
    person_key = _key(tuple(person)) if person else None
    client = token(client_id)
    identity_key = _key((*person_key, client)) if person_key and client else person_key
    return RequestContext(
        principal=tuple(person) if person else None,
        on_behalf_of="/".join(person_key) if person_key else None,
        host_application=client,
        transport="mcp",
        session=token(session),
        kind=(PrincipalKind.AGENT if person_key else PrincipalKind.ANONYMOUS).value,
        identity_key=identity_key,
        host=token(host),
        client_type=token(client_type),
        proof=(
            IdentityProof.NONE
            if not person_key
            else IdentityProof.TOKEN_VERIFIED
            if verified
            else IdentityProof.DECLARED
        ).value,
        delegation_ceiling=_scopes(scopes),
        request_id=token(request_id),
        act_authorship=(Authorship.DECLARED if person_key else Authorship.UNKNOWN).value,
        channel=Channel.HTTP.value,
    )


def stdio(
    client_name: str | None,
    *,
    principal: tuple[str, ...] | None = None,
    request_id: str | None = None,
    session: str | None = None,
) -> RequestContext:
    """A local stdio MCP call: the agent ``(owner, clientInfo name)`` acting for the owner.

    The client names itself, so the host proof is ``declared``. *principal* is
    whatever identity key the server's provider resolved (usually ``None`` on
    stdio); it is kept for the per-vault read grant.
    """
    client = token(client_name) or "unknown-client"
    return RequestContext(
        principal=principal,
        on_behalf_of=OWNER,
        host_application=client,
        transport="mcp",
        session=token(session),
        kind=PrincipalKind.AGENT.value,
        identity_key=(OWNER, client),
        proof=IdentityProof.DECLARED.value,
        request_id=token(request_id),
        act_authorship=Authorship.LOCAL_ACCOUNT.value,
        channel=Channel.STDIO.value,
    )


def file_drop(*, source: str | None = None, request_id: str | None = None) -> RequestContext:
    """A file dropped into an intake folder: nobody is known to have written it."""
    return RequestContext(
        transport="file-drop",
        device=token(source),
        kind=PrincipalKind.ANONYMOUS.value,
        proof=IdentityProof.NONE.value,
        request_id=token(request_id),
        act_authorship=Authorship.UNKNOWN.value,
        channel=Channel.FILE_DROP.value,
    )


def arrival(
    identity_key: tuple[str, ...] | None = None, *, request_id: str | None = None
) -> RequestContext:
    """An item arriving from another store; *identity_key* is the writer it declares, if any."""
    key = _key(tuple(identity_key)) if identity_key else None
    return RequestContext(
        transport="arrival",
        kind=PrincipalKind.ANONYMOUS.value,
        identity_key=key,
        proof=(IdentityProof.DECLARED if key else IdentityProof.NONE).value,
        request_id=token(request_id),
        act_authorship=(Authorship.DECLARED if key else Authorship.UNKNOWN).value,
        channel=Channel.ARRIVAL.value,
    )


#: Every builder, by the entry point it serves.
BUILDERS = {
    "http": http,
    "stdio": stdio,
    "cli": cli,
    "hook": hook,
    "hand-edit": hand_edit,
    "scheduled": scheduled,
    "file-drop": file_drop,
    "arrival": arrival,
}
