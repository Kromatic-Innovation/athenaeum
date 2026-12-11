# SPDX-License-Identifier: Apache-2.0
"""The access decision function (access epic athenaeum#3282, athenaeum#3289).

Layering: L3 (access). Imports the standard library and the access package's
own :mod:`~athenaeum.access.vocab` and :mod:`~athenaeum.access.policy`. It
reads no configuration, file or network: :func:`decide` is a pure function of an
:class:`AccessContext` (everything the caller resolved about the request), a
right, a resource name and the compiled policy inside the context. Nothing
calls it from storage yet.

Decision order
--------------
1. The policy is valid. ``None`` gives ``no-policy``; a
   :class:`~athenaeum.access.policy.PolicyError` gives ``policy-invalid``, and
   the owner keeps exactly ``read`` and ``manage-policy``.
2. The principal is known and active. An inactive one is denied
   (``principal-inactive``). An unknown one (including an anonymous caller) is
   evaluated against ``anyone`` grants only and otherwise denied
   (``unknown-principal``).
3. Grants are evaluated *before* the resource is checked for existence.
4. An agent is intersected with its person.
5. The delegation ceiling (token scopes) applies.
6. The store's conditions apply: host allow-list, client type, ``identity.min``.
7. An act needs a local channel (``act-channel``).

Semantics chosen here
---------------------
* Grantees. ``person:<id>`` / ``service:<id>`` match the principal id;
  ``group:<id>`` matches a group in ``ctx.groups``; ``everyone`` is any known,
  active principal; ``anyone`` is any caller, including an unknown or anonymous
  one; ``owner`` matches ``ctx.is_owner``; ``operator`` matches the principal id
  equal to the policy's ``operator``. If ``ctx.groups`` is ``None`` (the
  directory could not answer) the decision fails closed with
  ``directory-unavailable`` whenever a group grant for the store would matter.
* Resources. ``store:<name>`` names a policy store and ``loc:<location>`` the
  store whose ``location`` equals it. ``queue:``, ``xqueue:``, ``intake:``,
  ``audit:`` and ``op:`` (each with a non-empty name), ``policy`` and
  ``principals`` are valid names that no grant can cover, because grants name
  stores; they end in ``no-grant``. Anything else is malformed. Whether a
  resource exists is looked at only once the grants have been looked at.
* Single-owner policy (no ``access:`` block): the owner holds every right on
  every resource, as today; everyone else has no grant.
* Public result. :attr:`Decision.public_reason` collapses ``no-grant`` and
  ``unknown-resource`` to ``not-permitted``; :attr:`Decision.reason` keeps the
  precise code for the decision log.
* Agents. An agent's own grants (through its groups, ``everyone``, ``anyone``;
  the grant grammar has no ``agent:`` grantee) must each also be held by its
  person; a right the agent holds that its person lacks is refused with
  ``agent-exceeds-person`` (refused, not silently narrowed, so the log shows the
  misconfiguration).
* Local channels, for acts: ``cli``, ``stdio``, ``hand-edit``, ``scheduled``.
  ``http``, ``file-drop`` and ``arrival`` are not local.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from typing import Any

from athenaeum.access.policy import Grant, Policy, PolicyError
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right

__all__ = ["LOCAL_CHANNELS", "NOT_PERMITTED", "AccessContext", "Decision", "decide"]

#: The public reason that ``no-grant`` and ``unknown-resource`` both collapse to.
NOT_PERMITTED = "not-permitted"

#: Channels an act may arrive by.
LOCAL_CHANNELS = frozenset({Channel.CLI, Channel.STDIO, Channel.HAND_EDIT, Channel.SCHEDULED})

_COLLAPSED = frozenset({Reason.NO_GRANT, Reason.UNKNOWN_RESOURCE})
_UNCOVERED_PREFIXES = ("queue:", "xqueue:", "intake:", "audit:", "op:")
_UNCOVERED_BARE = frozenset({"policy", "principals"})


@dataclass(frozen=True)
class AccessContext:
    """Everything :func:`decide` needs to know about one request.

    ``policy`` is the compiled policy, a :class:`PolicyError` when it failed
    to compile, or ``None`` when there is none. ``principal_id`` is e.g.
    ``person:bram``, ``service:ci-bot`` or ``agent:notes`` (``None`` for an
    anonymous caller). ``groups`` holds group ids (``staff`` or ``group:staff``),
    or ``None`` when the directory is unavailable. ``scopes`` is ``None`` for no
    delegation ceiling, else the right names a token allows. ``person_*`` fields
    describe the person an agent acts for.
    """

    policy: Policy | PolicyError | None
    principal_id: str | None = None
    kind: PrincipalKind = PrincipalKind.ANONYMOUS
    known: bool = False
    active: bool = False
    groups: tuple[str, ...] | None = ()
    is_owner: bool = False
    channel: Channel = Channel.CLI
    scopes: tuple[str, ...] | None = None
    host: str | None = None
    client_type: str | None = None
    proof: IdentityProof = IdentityProof.NONE
    person_id: str | None = None
    person_known: bool = True
    person_active: bool = True
    person_groups: tuple[str, ...] | None = ()
    person_is_owner: bool = False


@dataclass(frozen=True)
class Decision:
    """The outcome: ``reason`` is precise, ``public_reason`` is what a caller sees."""

    allowed: bool
    reason: Reason
    grant: str | None
    policy_version: str | None

    @property
    def public_reason(self) -> str:
        """``reason`` with ``no-grant`` and ``unknown-resource`` collapsed to ``not-permitted``."""
        return NOT_PERMITTED if self.reason in _COLLAPSED else self.reason.value


def _deny(reason: Reason, version: str | None) -> Decision:
    return Decision(False, reason, None, version)


def _group_ids(groups: tuple[str, ...]) -> frozenset[str]:
    return frozenset(g if g.startswith("group:") else f"group:{g}" for g in groups)


def _store_name(policy: Policy, resource: str) -> str | None:
    """The policy store *resource* names, or ``None`` (also for non-store resources)."""
    kind, sep, name = resource.partition(":")
    if sep and kind == "store":
        return name if name in policy.stores else None
    if sep and kind == "loc":
        for store, block in policy.stores.items():
            if block.get("location") == name:
                return store
    return None


def _well_formed(resource: str) -> bool:
    if resource in _UNCOVERED_BARE:
        return True
    kind, sep, name = resource.partition(":")
    return bool(sep and name.strip() and f"{kind}:" in (*_UNCOVERED_PREFIXES, "store:", "loc:"))


def _matching_store_name(resource: str) -> str | None:
    """The store name a grant would have to name for *resource* (before existence is known)."""
    kind, _, name = resource.partition(":")
    return name if kind == "store" else None


def _grantees(
    policy: Policy,
    principal_id: str | None,
    known_active: bool,
    groups: frozenset[str],
    is_owner: bool,
    *,
    anyone_only: bool,
) -> frozenset[str]:
    out = {"anyone"}
    if anyone_only:
        return frozenset(out)
    if principal_id:
        out.add(principal_id)
    out |= groups
    if known_active:
        out.add("everyone")
    if is_owner:
        out.add("owner")
    if principal_id and policy.operator and principal_id == policy.operator:
        out.add("operator")
    return frozenset(out)


def _held(
    policy: Policy, grantees: frozenset[str], store: str | None, right: Right
) -> tuple[bool, str | None, bool]:
    """``(held, grant label, a group grant was among those considered)``."""
    if store is None:
        return False, None, False
    group_seen = False
    label: str | None = None
    for i, grant in enumerate(policy.grants):
        if store not in grant.on:
            continue
        if grant.to.startswith("group:"):
            group_seen = True
        if grant.to in grantees and right in grant.rights and label is None:
            label = _label(i, grant)
    return label is not None, label, group_seen


def _label(index: int, grant: Grant) -> str:
    return f"grants[{index}]:{grant.to}"


def _conditions(policy: Policy, store: str, ctx: AccessContext) -> Reason | None:
    block = policy.stores[store]
    hosts = block.get("hosts")
    if hosts is not None:
        allowed = (hosts,) if isinstance(hosts, str) else tuple(hosts)
        if ctx.host not in allowed:
            return Reason.HOST_NOT_ALLOWED
    ctypes = block.get("client_type")
    if ctypes is not None:
        allowed_types = (ctypes,) if isinstance(ctypes, str) else tuple(ctypes)
        if ctx.client_type not in allowed_types:
            return Reason.CLIENT_TYPE
    ident = block.get("identity")
    if ident is not None and ctx.proof.rank() < IdentityProof(ident["min"]).rank():
        return Reason.IDENTITY_TOO_WEAK
    return None


def _owner_rights(policy: Policy) -> frozenset[Right]:
    return frozenset(Right) if policy.is_single_owner else frozenset()


def decide(
    ctx: AccessContext, right: Right, resource: str, attrs: dict[str, str] | None = None
) -> Decision:
    """Decide whether *ctx* may exercise *right* on *resource*. Pure; never raises on bad input.

    ``attrs`` is reserved for attribute-based conditions and not read yet.
    """
    del attrs
    policy = ctx.policy
    if policy is None:
        return _deny(Reason.NO_POLICY, None)
    local = ctx.channel in LOCAL_CHANNELS

    # 1. policy validity
    if isinstance(policy, PolicyError):
        if ctx.is_owner and ctx.known and ctx.active and right in (Right.READ, Right.MANAGE_POLICY):
            if right in Right.ACTS and not local:
                return _deny(Reason.ACT_CHANNEL, None)
            return Decision(True, Reason.GRANTED, "owner", None)
        return _deny(Reason.POLICY_INVALID, None)
    version = policy.version_hash

    # 2. principal known and active
    if ctx.known and not ctx.active:
        return _deny(Reason.PRINCIPAL_INACTIVE, version)
    known_active = ctx.known and ctx.active

    # 3. grants, before the resource is looked at
    def _evaluate(
        groups: tuple[str, ...] | None, is_owner: bool, principal_id: str | None, anyone_only: bool
    ) -> tuple[bool, str | None, Reason | None]:
        if groups is None:
            # directory unavailable: a group grant on the store would matter
            name = _matching_store_name(resource) or _store_name(policy, resource)
            _, _, group_seen = _held(policy, frozenset(), name, right)
            if group_seen and not anyone_only:
                return False, None, Reason.DIRECTORY_UNAVAILABLE
            groups = ()
        grantees = _grantees(
            policy,
            principal_id,
            known_active,
            _group_ids(groups),
            is_owner,
            anyone_only=anyone_only,
        )
        name = _matching_store_name(resource) or _store_name(policy, resource)
        if policy.is_single_owner:
            owns = is_owner and known_active and right in _owner_rights(policy)
            return owns, "owner" if owns else None, None
        held, label, _ = _held(policy, grantees, name, right)
        return held, label, None

    held, label, failure = _evaluate(ctx.groups, ctx.is_owner, ctx.principal_id, not known_active)
    if failure is not None:
        return _deny(failure, version)
    if not held:
        if not known_active:
            return _deny(Reason.UNKNOWN_PRINCIPAL, version)
        exists = _well_formed(resource) and (
            _store_name(policy, resource) is not None
            or resource in _UNCOVERED_BARE
            or resource.partition(":")[0] in ("queue", "xqueue", "intake", "audit", "op")
        )
        return _deny(Reason.NO_GRANT if exists else Reason.UNKNOWN_RESOURCE, version)

    # the resource has to exist now that a grant would allow
    store = _store_name(policy, resource)
    if store is None and not (policy.is_single_owner and _well_formed(resource)):
        return _deny(Reason.UNKNOWN_RESOURCE, version)

    # 4. an agent never exceeds its person
    if ctx.kind is PrincipalKind.AGENT:
        if not (ctx.person_known and ctx.person_active):
            return _deny(Reason.PRINCIPAL_INACTIVE, version)
        person_held, _, person_fail = _evaluate(
            ctx.person_groups, ctx.person_is_owner, ctx.person_id, False
        )
        if person_fail is not None:
            return _deny(person_fail, version)
        if not person_held:
            return _deny(Reason.AGENT_EXCEEDS_PERSON, version)

    # 5. delegation ceiling
    if ctx.scopes is not None and right.value not in ctx.scopes:
        return _deny(Reason.DELEGATION_CEILING, version)

    # 6. store conditions
    if store is not None:
        failed = _conditions(policy, store, ctx)
        if failed is not None:
            return _deny(failed, version)

    # 7. acts need a local channel
    if right in Right.ACTS and not local:
        return _deny(Reason.ACT_CHANNEL, version)
    return Decision(True, Reason.GRANTED, label, version)


class _CallableModule(types.ModuleType):
    """Make this module callable as :func:`decide`.

    ``athenaeum.access.decide`` names both this submodule and the facade's
    function. Importing a submodule rebinds it on its package, so without this
    ``access.decide(...)`` would depend on import order.
    """

    def __call__(self, *args: Any, **kwargs: Any) -> Decision:
        return decide(*args, **kwargs)


sys.modules[__name__].__class__ = _CallableModule
