# SPDX-License-Identifier: Apache-2.0
"""The access module as the storage facade's authorizer (athenaeum#3282, athenaeum#3292).

:func:`authorizer` builds an :class:`AccessAuthorizer`, the object
:func:`athenaeum.storage.open_store` is given as ``authorizer=`` (directly, or
through :func:`authorizing`, which installs :func:`authorizer` as the factory for
every store opened inside an entry point). Storage never imports this module.

One check, in order
-------------------
1. The operation maps to a right (:data:`OP_RIGHTS`); an unknown operation is
   refused and, having no right to record, writes no log row.
2. The caller resolves. A system caller (``RequestContext.system(name)``) maps
   by name (:data:`SYSTEM_PRINCIPALS`): ``cli``, ``hook`` and ``hand-edit`` are
   the operator, ``scheduled`` and ``librarian`` are the store's librarian,
   ``unattributed`` and ``serve`` are anonymous, and any other name is refused.
3. Today's checks (:class:`athenaeum.storage.authz.DefaultAuthorizer`) run: a
   read-only location, a store declaration without compile, and the per-caller
   vault read grant still refuse exactly as before.
4. With an ``access:`` block, :func:`athenaeum.access.decide` must also allow
   the right on ``loc:<location>``. Without one (a single-user install) step 3
   is the whole answer, so every right is kept unchanged.
5. The decision is logged (:func:`athenaeum.access.log_decision`) before the
   answer is returned, so before any backend is touched. Under an ``access:``
   block a row that cannot be written denies (``audit-unwritable``). A
   single-user install keeps today's answer when its log is unwritable, and a
   warning names the failure: no right it holds today depends on the log.

An agent is a ``(person, host)`` pair (``docs/design/access.md``): it is known
and active exactly when its person resolves. A client the principal registry
does not list is still its person's agent and never holds more than that
person, and a policy that configures ``hosts:`` refuses an HTTP client it
does not list (athenaeum#3297). An agent whose person does not resolve is an
unknown principal.

Which decisions are logged is :func:`athenaeum.access.should_log`'s rule:
every write, act and refusal, and every read of a vault (a sensitive location
or one outside the corpus). Any other read is logged when the store's
``audit_reads`` says so; it defaults to true under an ``access:`` block and to
false for a single-user install, whose ordinary reads stay unlogged.

The module is named ``authorization`` so that its name does not shadow the
facade function ``athenaeum.access.authorizer``, which lives here.

Layering: L3 (access). Imports the storage seam, the tier-0 request context and
the access package's own modules.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.access.audit import AuditUnwritable, log_decision
from athenaeum.access.decision import AccessContext, decide
from athenaeum.access.policy import Policy, PolicyError, load_policy
from athenaeum.access.principals import PrincipalRegistry, PrincipalsError
from athenaeum.access.source import stamper
from athenaeum.access.vocab import Authorship, Channel, IdentityProof, PrincipalKind, Reason, Right
from athenaeum.request_context import RequestContext
from athenaeum.storage import AuthzDecision as Decision
from athenaeum.storage import (
    DefaultAuthorizer,
    StorageAdapter,
    available_adapters,
    using_authorizer,
    using_stamper,
)

_LOGGER = logging.getLogger(__name__)

#: ``(caller, location) -> bool``: the per-caller vault read predicate, as storage takes it.
VaultReadCheck = Callable[[RequestContext, str], bool]

__all__ = [
    "OP_RIGHTS",
    "SYSTEM_PRINCIPALS",
    "AccessAuthorizer",
    "authorizer",
    "authorizing",
]

#: The right each storage operation needs. The dotted names are the issue's
#: names for the same operations (``get`` is ``read``, ``pages.put`` is ``put``,
#: ``queue.answer`` is ``answer``); ``config.put`` is a write of the policy.
OP_RIGHTS: Mapping[str, Right] = {
    "get": Right.READ,
    "read": Right.READ,
    "list": Right.READ,
    "recall": Right.READ,
    "history.read": Right.READ,
    "sync.fetch": Right.READ,
    "put": Right.COMPILE,
    "pages.put": Right.COMPILE,
    "append": Right.COMPILE,
    "delete": Right.COMPILE,
    "move": Right.COMPILE,
    "history.commit": Right.COMPILE,
    "sync.push": Right.COMPILE,
    "answer": Right.APPROVE,
    "queue.answer": Right.APPROVE,
    "erase": Right.ERASE,
    "config.put": Right.MANAGE_POLICY,
}

#: The storage operation today's checks are asked about, for an issue-named alias.
_BASE_OP: Mapping[str, str] = {
    "get": "read",
    "pages.put": "put",
    "queue.answer": "answer",
    "config.put": "put",
}

#: What each system caller name is: the operator, the store's librarian, or anonymous.
SYSTEM_PRINCIPALS: Mapping[str, str] = {
    "cli": "operator",
    "hook": "operator",
    "hand-edit": "operator",
    "scheduled": "librarian",
    "librarian": "librarian",
    "unattributed": "anonymous",
    "serve": "anonymous",
}

#: The principal id the store's librarian is known by.
LIBRARIAN_ID = "service:librarian"
#: The principal id of the operator when the policy names none.
OWNER_ID = "owner"

_SYSTEM_CHANNEL: Mapping[str, Channel] = {
    "cli": Channel.CLI,
    "hook": Channel.CLI,
    "hand-edit": Channel.HAND_EDIT,
    "scheduled": Channel.SCHEDULED,
    "librarian": Channel.SCHEDULED,
}

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]*")
_KEY_PART = re.compile(r"[\x21-\x7e]{1,256}")


def _ident(value: object, limit: int = 128) -> str | None:
    """*value* as a decision-log identifier: kept when it is one, else a digest."""
    if value is None:
        return None
    text = re.sub(r"\[(\d+)\]", r".\1", str(value))
    if len(text) <= limit and _IDENTIFIER.fullmatch(text):
        return text
    return "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def _key(value: object) -> str | tuple[str, ...] | None:
    """*value* as a decision-log identity key: parts kept when printable, else a digest."""
    if value is None:
        return None
    parts = tuple(value) if isinstance(value, (tuple, list)) else (value,)
    out = tuple(
        p if isinstance(p, str) and _KEY_PART.fullmatch(p) else _ident(p) or "_" for p in parts[:4]
    )
    if not out:
        return None
    return out if isinstance(value, (tuple, list)) else out[0]


def _member(enum: Any, value: object, default: Any) -> Any:
    try:
        return enum(value) if value is not None else default
    except (ValueError, TypeError):
        return default


@dataclass(frozen=True)
class _Resolved:
    """A caller resolved against the policy and the principal registry."""

    ctx: AccessContext
    kind: PrincipalKind
    principal: str | tuple[str, ...] | None


class AccessAuthorizer:
    """The access module's storage ``Authorizer``. Build it with :func:`authorizer`."""

    def __init__(
        self,
        config: dict[str, Any] | None,
        knowledge_root: Path | str,
        *,
        vault_read_allowed: VaultReadCheck | None = None,
        cache_dir: Path | str | None = None,
        policy: Policy | PolicyError | None = None,
        principals: PrincipalRegistry | None = None,
    ) -> None:
        self._config = config
        self._root = Path(knowledge_root)
        self._cache_dir = cache_dir
        self._base = DefaultAuthorizer(config, self._root, vault_read_allowed=vault_read_allowed)
        self._adapters: dict[str, StorageAdapter] = available_adapters(config)
        if policy is None:
            try:
                policy = load_policy(config)
            except PolicyError as exc:
                policy = exc
        self.policy: Policy | PolicyError = policy
        self._principals = principals
        self._principals_loaded = principals is not None

    # -- the caller ----------------------------------------------------------

    @property
    def single_user(self) -> bool:
        """True when there is no ``access:`` block: today's checks are the whole answer."""
        return isinstance(self.policy, Policy) and self.policy.is_single_owner

    def _registry(self) -> PrincipalRegistry | None:
        if not self._principals_loaded:
            self._principals_loaded = True
            from athenaeum.access.principals import load_configured_principals

            try:
                self._principals = load_configured_principals(self._root, self._config)
            except (PrincipalsError, OSError):
                self._principals = None
        return self._principals

    def _operator_id(self) -> str:
        policy = self.policy
        if isinstance(policy, Policy) and policy.operator:
            return policy.operator
        return OWNER_ID

    def _lookup(self, key: tuple[str, ...] | None) -> tuple[str | None, str | None]:
        """``(principal id, kind)`` *key* resolves to in the registry, or ``(None, None)``."""
        registry = self._registry()
        if registry is None or not key:
            return None, None
        try:
            # ``_resolve_at`` is ``resolve``: the storage-boundary lint (rule R2)
            # reads any ``.resolve()`` call as a filesystem path resolution.
            found = registry._resolve_at(tuple(key))
        except (TypeError, ValueError):
            return None, None
        return (found.id, found.kind) if found is not None else (None, None)

    def _registered_host(self, caller: RequestContext) -> tuple[str | None, str | None]:
        """``(host id, client type)`` of the policy's registered host this client matches.

        The client id is the OAuth client of the token (``host_application``),
        matched against each ``hosts.<id>.client``. A client no host names gets
        ``(None, None)``: it is unregistered. A ``host`` or ``client_type`` the
        caller itself asserted is never trusted over HTTP.
        """
        policy = self.policy
        client = caller.host_application
        if not isinstance(policy, Policy) or not client:
            return None, None
        for host_id, entry in policy.hosts.items():
            if entry.get("client") == client:
                return host_id, entry.get("type")
        return None, None

    def resolve_caller(self, caller: RequestContext) -> _Resolved | None:
        """Resolve *caller*; ``None`` for a system caller whose name is unknown."""
        policy = self.policy
        name = caller.system_name if caller.transport == "system" else None
        if caller.transport == "system" and name is not None:
            what = SYSTEM_PRINCIPALS.get(name)
            if what is None:
                return None
            channel = _member(Channel, caller.channel, _SYSTEM_CHANNEL.get(name, Channel.CLI))
            if what == "anonymous":
                ctx = AccessContext(policy=policy, channel=channel)
                return _Resolved(ctx, PrincipalKind.ANONYMOUS, caller.principal)
            librarian = what == "librarian"
            kind = PrincipalKind.LIBRARIAN if librarian else PrincipalKind.PERSON
            ctx = AccessContext(
                policy=policy,
                principal_id=LIBRARIAN_ID if librarian else self._operator_id(),
                kind=kind,
                known=True,
                active=True,
                is_owner=True,
                channel=channel,
                proof=IdentityProof.LOCAL_ACCOUNT,
            )
            return _Resolved(ctx, kind, ctx.principal_id)

        # A request. A missing or unknown channel is HTTP: never a local channel.
        channel = _member(Channel, caller.channel, Channel.HTTP)
        proof = _member(IdentityProof, caller.proof, IdentityProof.NONE)
        common: dict[str, Any] = {
            "policy": policy,
            "channel": channel,
            "proof": proof,
            "host": caller.host,
            "client_type": caller.client_type,
            "scopes": caller.delegation_ceiling,
        }
        if channel is Channel.HTTP:
            common["host"], common["client_type"] = self._registered_host(caller)
        kind = _member(PrincipalKind, caller.kind, PrincipalKind.ANONYMOUS)
        person_key = caller.principal if isinstance(caller.principal, tuple) else None
        if kind is PrincipalKind.AGENT:
            if channel is Channel.STDIO:
                person_id: str | None = self._operator_id()
                person_owner = True
            else:
                person_id, _ = self._lookup(person_key)
                person_owner = person_id is not None and person_id == self._operator_id()
            own_id, _ = self._lookup(caller.identity_key)
            agent_id = own_id or "agent:" + "/".join(caller.identity_key or ("unknown",))
            # Known exactly when its person is: an unlisted client is that
            # person's agent, an agent of nobody resolved is unknown.
            known = person_id is not None
            ctx = AccessContext(
                principal_id=agent_id,
                kind=PrincipalKind.AGENT,
                known=known,
                active=known,
                person_id=person_id,
                person_known=person_id is not None,
                person_active=person_id is not None,
                person_is_owner=person_owner,
                **common,
            )
            return _Resolved(ctx, PrincipalKind.AGENT, agent_id)
        principal_id, found_kind = self._lookup(person_key or caller.identity_key)
        if principal_id is None:
            ctx = AccessContext(**common)
            return _Resolved(ctx, PrincipalKind.ANONYMOUS, caller.principal)
        resolved_kind = _member(PrincipalKind, found_kind, PrincipalKind.PERSON)
        ctx = AccessContext(
            principal_id=principal_id,
            kind=resolved_kind,
            known=True,
            active=True,
            is_owner=principal_id == self._operator_id(),
            **common,
        )
        return _Resolved(ctx, resolved_kind, principal_id)

    # -- the check -----------------------------------------------------------

    def check(self, caller: RequestContext, op: str, location: str) -> Decision:
        right = OP_RIGHTS.get(op)
        if right is None:
            return Decision.deny(f"unknown operation {op!r}")
        resolved = self.resolve_caller(caller)
        advisories: tuple[str, ...] = ()
        if resolved is None:
            decision = Decision.deny(f"unknown system caller {caller.system_name!r}")
            return self._logged(caller, None, right, location, decision, Reason.UNKNOWN_PRINCIPAL)
        resource = "policy" if op == "config.put" else f"loc:{location}"
        base = self._base.check(caller, _BASE_OP.get(op, op), location)
        grant: str | None = None
        if not base.allowed:
            reason = _base_reason(base.reason)
            decision = base
        elif self.single_user:
            reason, decision = Reason.GRANTED, base
            grant = "owner" if resolved.ctx.is_owner else None
        else:
            verdict = decide(resolved.ctx, right, resource)
            reason, grant = verdict.reason, verdict.grant
            decision = Decision.allow() if verdict.allowed else Decision.deny(verdict.message)
            advisories = verdict.advisories
        return self._logged(
            caller,
            resolved,
            right,
            location,
            decision,
            reason,
            grant,
            resource=resource,
            advisories=advisories,
        )

    def _logged(
        self,
        caller: RequestContext,
        resolved: _Resolved | None,
        right: Right,
        location: str,
        decision: Decision,
        reason: Reason,
        grant: str | None = None,
        *,
        resource: str | None = None,
        advisories: tuple[str, ...] = (),
    ) -> Decision:
        try:
            self._log(
                caller, resolved, right, location, decision, reason, grant, resource, advisories
            )
        except AuditUnwritable as exc:
            if self.single_user:
                # Today's answer stands: a single-user install keeps every right.
                _LOGGER.warning("access decision not logged: %s", exc)
                return decision
            return Decision.deny(Reason.AUDIT_UNWRITABLE.value)
        return decision

    def _store_name(self, location: str) -> str | None:
        policy = self.policy
        if not isinstance(policy, Policy):
            return None
        for name, block in policy.stores.items():
            if block.get("location") == location:
                return name
        return None

    def _audit_reads(self, store: str | None) -> bool:
        policy = self.policy
        if not isinstance(policy, Policy) or policy.is_single_owner:
            return False
        if store is not None:
            value = policy.stores[store].get("audit_reads")
            if isinstance(value, bool):
                return value
        return True

    def _log(
        self,
        caller: RequestContext,
        resolved: _Resolved | None,
        right: Right,
        location: str,
        decision: Decision,
        reason: Reason,
        grant: str | None,
        resource: str | None = None,
        advisories: tuple[str, ...] = (),
    ) -> None:
        adapter = self._adapters.get(location)
        sensitive = bool(adapter is not None and adapter.sensitive)
        vault = bool(adapter is not None and not adapter.corpus_policy.in_corpus)
        store = self._store_name(location)
        policy = self.policy
        principal = resolved.principal if resolved is not None else caller.principal
        kind = resolved.kind if resolved is not None else PrincipalKind.ANONYMOUS
        if resolved is not None:
            channel: Channel | None = resolved.ctx.channel
        else:
            channel = _member(Channel, caller.channel, None)
        log_decision(
            vault=vault,
            sensitive=sensitive,
            # a decision that carried an advisory is always written: the log is
            # where a host condition that stdio could not enforce is recorded
            audit_reads=bool(advisories) or self._audit_reads(store),
            reason_ref=advisories[0] if advisories else None,
            right=right,
            outcome="granted" if decision.allowed else "denied",
            reason=reason,
            principal=_key(principal) if isinstance(principal, tuple) else _ident(principal),
            identity_key=_key(caller.identity_key),
            kind=kind,
            on_behalf_of=_key(caller.on_behalf_of),
            host=_ident(resolved.ctx.host if resolved is not None else caller.host),
            resource=_ident(resource or f"loc:{location}", 256),
            store_id=_ident(store or location),
            request_id=_ident(caller.request_id),
            policy_version=policy.version_hash if isinstance(policy, Policy) else None,
            grant=_ident(grant),
            act_authorship=(
                _member(Authorship, caller.act_authorship, Authorship.UNKNOWN)
                if right in Right.ACTS
                else None
            ),
            channel=channel,
            cache_dir=self._cache_dir,
        )


def _base_reason(text: str | None) -> Reason:
    """The decision-log reason for a refusal by today's checks."""
    if text == "unknown location":
        return Reason.UNKNOWN_RESOURCE
    if text and text.startswith("unknown system caller"):
        return Reason.UNKNOWN_PRINCIPAL
    return Reason.NO_GRANT


def authorizer(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    *,
    vault_read_allowed: VaultReadCheck | None = None,
    cache_dir: Path | str | None = None,
) -> AccessAuthorizer:
    """The authorizer to pass to ``open_store(authorizer=...)`` for *config* and its root."""
    return AccessAuthorizer(
        config, knowledge_root, vault_read_allowed=vault_read_allowed, cache_dir=cache_dir
    )


@contextmanager
def authorizing() -> Iterator[None]:
    """Give every store opened in the block, unless given ``authorizer=``, :func:`authorizer`.

    The same stores get :func:`athenaeum.access.source.stamper` unless given
    ``stamper=``, so every raw item they write or adopt carries the engine-written
    source label (athenaeum#3293).

    An entry point runs its work as ``with acting_as(caller), access.authorizing():``;
    the caller comes from :mod:`athenaeum.access.context`. Running as a caller stays
    in the entry point (a surface), never in the access package.
    """
    with using_authorizer(authorizer), using_stamper(stamper):
        yield
