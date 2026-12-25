# SPDX-License-Identifier: Apache-2.0
"""The access decision function (access epic athenaeum#3282, athenaeum#3289).

The module is named ``decision`` so that its name does not shadow the facade
function ``athenaeum.access.decide``, which lives here.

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
   The host allow-list and client type are enforced over HTTP only (see below).
7. An act needs a local channel (``act-channel``).

The librarian never holds ``approve``: whatever the grants say, a librarian
caller is refused it (``no-grant``), so scheduled ingestion has to check the
recorded actor of an answer instead (athenaeum#3295).

Step 1b runs before any grant: when the policy configures ``hosts:`` at all,
an HTTP caller whose client is not registered there is refused for every call
(``host-not-allowed``).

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
* Agents act for their person. If the person holds a right (through the person's
  id, the person's groups, ``everyone``, ``anyone``, ``owner`` or ``operator``)
  the agent holds it, with no grant of its own. If the person lacks it but the
  agent's own grants (its groups, ``everyone``, ``anyone``; the grant grammar has
  no ``agent:`` grantee) would give it, the agent is refused with
  ``agent-exceeds-person`` (refused, not silently narrowed, so the log shows the
  misconfiguration). Otherwise ``no-grant``. An agent of an unknown or inactive
  person is refused with ``principal-inactive``. The delegation ceiling,
  conditions and act channel then apply as for anyone.
* Host conditions. ``ctx.host`` is the id of the registered host the caller's
  OAuth client matched (``None`` when it matched none) and ``ctx.client_type``
  the registration's type; the authorizer fills both from the policy's
  ``hosts:`` block. They are enforced for ``http`` requests, reads and writes
  alike. Over ``stdio`` the client names itself (``clientInfo``), so they are
  not enforced: the decision carries an advisory instead
  (:data:`ADVISORY_STDIO_HOST`) for the decision log. Local channels carry no
  client at all and are not asked.
* Local channels, for acts: ``cli``, ``stdio``, ``hand-edit``, ``scheduled``.
  ``http``, ``file-drop`` and ``arrival`` are not local.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from athenaeum.access.policy import Grant, Policy, PolicyError, load_policy
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right

__all__ = [
    "ADVISORY_STDIO_HOST",
    "BREAK_GLASS_LABEL",
    "LOCAL_CHANNELS",
    "NOT_PERMITTED",
    "OPERATOR_DEFAULT_LABEL",
    "OPERATOR_DEFAULT_RIGHTS",
    "AccessContext",
    "Decision",
    "allowed_providers",
    "decide",
    "names_operator",
]

#: The advisory a decision carries when a host condition exists but the channel
#: (stdio) cannot enforce it, because the client's name is self-reported.
ADVISORY_STDIO_HOST = "advisory-host-stdio"

#: The public reason that ``no-grant`` and ``unknown-resource`` both collapse to.
NOT_PERMITTED = "not-permitted"

#: Channels an act may arrive by.
LOCAL_CHANNELS = frozenset({Channel.CLI, Channel.STDIO, Channel.HAND_EDIT, Channel.SCHEDULED})

#: Rights held by the policy's operator on a store that no grant names the right on.
OPERATOR_DEFAULT_RIGHTS = frozenset({Right.ERASE, Right.BREAK_GLASS})

#: The grant label of the operator's default hold.
OPERATOR_DEFAULT_LABEL = "default:operator"

#: The grant label prefix of a read permitted by a break-glass grant.
BREAK_GLASS_LABEL = "break-glass:"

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
    #: ``(store, grant id)`` of each break-glass grant in force for the principal (for an
    #: agent, its person), resolved by the authorizer at decision time against its clock.
    #: A grant is read-only: it is consulted for ``read`` and for nothing else.
    break_glass: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Decision:
    """The outcome: ``reason`` is precise, ``public_reason`` is what a caller sees."""

    allowed: bool
    reason: Reason
    grant: str | None
    policy_version: str | None
    #: Conditions that exist but were not enforced on this channel (for the log).
    advisories: tuple[str, ...] = ()

    @property
    def public_reason(self) -> str:
        """``reason`` with ``no-grant`` and ``unknown-resource`` collapsed to ``not-permitted``."""
        return NOT_PERMITTED if self.reason in _COLLAPSED else self.reason.value

    @property
    def message(self) -> str:
        """What a refused caller is told: :attr:`public_reason`, plus what a client id proves.

        A host or client-type refusal says what the registration does and does
        not establish, so nobody reads it as a statement about software.
        """
        extra = _CLIENT_PROOF.get(self.reason)
        return f"{self.public_reason}: {extra}" if extra else self.public_reason


#: What a client id proves, said in the refusal for the two client conditions.
CLIENT_PROOF_SENTENCE = (
    "a public client id proves nothing about the software presenting it; a "
    "confidential client id proves only that the token went to whoever holds "
    "that registration's secret; neither says which model reads the answer"
)

_CLIENT_PROOF = {
    Reason.HOST_NOT_ALLOWED: "this client is not an allowed registered host. "
    + CLIENT_PROOF_SENTENCE,
    Reason.CLIENT_TYPE: "this store needs a confidential client. " + CLIENT_PROOF_SENTENCE,
}


def _deny(reason: Reason, version: str | None, advisories: tuple[str, ...] = ()) -> Decision:
    return Decision(False, reason, None, version, advisories)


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
    if policy.operator and names_operator(principal_id, policy.operator):
        out.add("operator")
    return frozenset(out)


def names_operator(principal_id: str | None, operator: str) -> bool:
    """Whether *operator*, as a policy spells it, names the principal *principal_id*.

    A policy may write its operator as a grant names a principal (``person:me``,
    ``service:bot``) or as the principals file lists it (``me``). Both name the
    same registry principal, so a bare spelling matches that id under either
    kind. Registry ids are unique across people and services.
    """
    if not principal_id:
        return False
    if principal_id == operator:
        return True
    return ":" not in operator and principal_id in (f"person:{operator}", f"service:{operator}")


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


def _host_advisory(policy: Policy, store: str | None, ctx: AccessContext) -> tuple[str, ...]:
    """The advisory for a host condition that exists but stdio cannot enforce."""
    if ctx.channel is not Channel.STDIO:
        return ()
    block = policy.stores[store] if store is not None else {}
    if policy.hosts or block.get("hosts") is not None or block.get("client_type") is not None:
        return (ADVISORY_STDIO_HOST,)
    return ()


def _conditions(policy: Policy, store: str, ctx: AccessContext) -> Reason | None:
    block = policy.stores[store]
    if ctx.channel is Channel.HTTP:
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

    # 1b. with a host allow-list configured, an HTTP client it does not list is
    # refused for every call, whatever it asks for
    if policy.hosts and ctx.channel is Channel.HTTP and ctx.host not in policy.hosts:
        return _deny(Reason.HOST_NOT_ALLOWED, version)

    # 2. principal known and active
    if ctx.known and not ctx.active:
        return _deny(Reason.PRINCIPAL_INACTIVE, version)
    known_active = ctx.known and ctx.active
    is_agent = ctx.kind is PrincipalKind.AGENT and known_active

    # 2b. the librarian runs scheduled work; it never approves anything. An answer
    # is authorised by the actor recorded on it (athenaeum#3295), never by a
    # grant that happens to name the librarian (or ``owner``, which it matches).
    if ctx.kind is PrincipalKind.LIBRARIAN and right is Right.APPROVE:
        return _deny(Reason.NO_GRANT, version)

    # 3. grants, before the resource is looked at
    def _evaluate(
        groups: tuple[str, ...] | None,
        is_owner: bool,
        principal_id: str | None,
        active: bool,
    ) -> tuple[bool, str | None, Reason | None]:
        name = _matching_store_name(resource) or _store_name(policy, resource)
        if groups is None:
            # directory unavailable: a group grant on the store would matter
            _, _, group_seen = _held(policy, frozenset(), name, right)
            if group_seen and active:
                return False, None, Reason.DIRECTORY_UNAVAILABLE
            groups = ()
        grantees = _grantees(
            policy, principal_id, active, _group_ids(groups), is_owner, anyone_only=not active
        )
        if policy.is_single_owner:
            owns = is_owner and active and right in _owner_rights(policy)
            return owns, "owner" if owns else None, None
        held, label, _ = _held(policy, grantees, name, right)
        if held or not active or name is None or name not in policy.stores:
            return held, label, None
        # ``erase`` and ``break-glass`` default to the operator, for a store no grant
        # names the right on: naming a holder replaces the default.
        if (
            right in OPERATOR_DEFAULT_RIGHTS
            and is_owner
            and not any(name in g.on and right in g.rights for g in policy.grants)
        ):
            return True, OPERATOR_DEFAULT_LABEL, None
        # A break-glass grant permits a read of its store and nothing else.
        if right is Right.READ:
            for store, grant_id in ctx.break_glass:
                if store == name:
                    return True, f"{BREAK_GLASS_LABEL}{grant_id}", None
        return False, None, None

    # 4. an agent acts for its person: the person's rights are the agent's
    exceeds = False
    if is_agent:
        if not (ctx.person_known and ctx.person_active):
            return _deny(Reason.PRINCIPAL_INACTIVE, version)
        held, label, failure = _evaluate(
            ctx.person_groups, ctx.person_is_owner, ctx.person_id, True
        )
        if failure is None and not held:
            own_held, _, failure = _evaluate(ctx.groups, False, ctx.principal_id, True)
            exceeds = own_held
    else:
        held, label, failure = _evaluate(ctx.groups, ctx.is_owner, ctx.principal_id, known_active)
    if failure is not None:
        return _deny(failure, version)
    if exceeds:
        return _deny(Reason.AGENT_EXCEEDS_PERSON, version)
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

    # 5. delegation ceiling
    if ctx.scopes is not None and right.value not in ctx.scopes:
        return _deny(Reason.DELEGATION_CEILING, version)

    # 6. store conditions
    advisories = _host_advisory(policy, store, ctx)
    if store is not None:
        failed = _conditions(policy, store, ctx)
        if failed is not None:
            return _deny(failed, version, advisories)

    # 7. acts need a local channel
    if right in Right.ACTS and not local:
        return _deny(Reason.ACT_CHANNEL, version, advisories)
    if label is not None and label.startswith(BREAK_GLASS_LABEL):
        return Decision(True, Reason.GRANTED_BREAK_GLASS, label, version, advisories)
    return Decision(True, Reason.GRANTED, label, version, advisories)


def _llm_names(block: Mapping[str, Any]) -> tuple[str, ...] | None:
    value = block.get("llm")
    if value is None:
        return None
    raw = (value,) if isinstance(value, str) else tuple(value)
    return tuple(v.strip().lower() for v in raw)


def allowed_providers(
    store: str,
    *more: str,
    universe: Sequence[str],
    config: Mapping[str, Any] | None = None,
    policy: Policy | PolicyError | None = None,
) -> tuple[str, ...]:
    """The model providers that may receive the content of *store* (and of *more*).

    A store's ``llm`` list names the providers allowed; a store with no ``llm``
    allows every provider in *universe* (the providers the caller can use; the
    provider module is not imported here, so the caller passes them). With
    several stores, the answer is the intersection: a comparison that spans two
    stores may send content only to a provider both allow. The result keeps
    *universe*'s order. ``()`` means no provider is allowed, so the routine skips
    its LLM steps for that store.

    A store is a policy store name, ``store:<name>`` or ``loc:<location>``. A
    ``store:`` name the policy does not have allows nothing (a typo must not
    open a store to every provider); a ``loc:`` location no store claims
    carries no ``llm`` condition. A policy that failed to compile allows nothing.
    An install with no ``access:`` block allows every provider in *universe*.

    The policy comes from *policy* when given, else from *config*.
    """
    if policy is None:
        try:
            policy = load_policy(config)
        except PolicyError as exc:
            policy = exc
    if isinstance(policy, PolicyError):
        return ()
    allowed = [p.strip().lower() for p in universe]
    for name in (store, *more):
        resource = name if ":" in name else f"store:{name}"
        found = _store_name(policy, resource)
        if found is None:
            if policy.is_single_owner or resource.startswith("loc:"):
                continue
            return ()
        listed = _llm_names(policy.stores[found])
        if listed is not None:
            allowed = [p for p in allowed if p in listed]
    return tuple(allowed)
