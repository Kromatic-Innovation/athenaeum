# SPDX-License-Identifier: Apache-2.0
"""Which MCP tools a server lists: those a caller could use (athenaeum#3296, epic athenaeum#3282).

A tool is listed when the context it is served to could hold the tool's required
right somewhere, and the operator's ``serve.tools`` allowlist does not exclude it
(the allowlist only ever narrows; it is applied by
:meth:`athenaeum.remote_policy.RemotePolicy.tool_enabled`). Listing is a
convenience, never the control: every call is still decided by its own check, so a
caller who names an unlisted tool is refused exactly as before.

"Could hold the right somewhere" is a question about the caller and the policy, not
about one resource: some grant that applies to THIS caller (its own id, its groups,
``everyone``, ``anyone``, ``owner``, ``operator``; the delegation ceiling, host and
identity conditions as :func:`athenaeum.access.decide` reads them) carries the right
on some store. Two layers, each only narrowing:

1. At server construction (:func:`tool_listed`): a tool no grant could give ANY
   caller is never registered. Over HTTP an act is never registered either (it needs a
   local channel). An invalid ``access:`` block is not read as a grant: only ``read``
   is obtainable.
2. Per request, over HTTP (:func:`listing_rights`): the ``tools/list`` answer is
   filtered to the rights that caller holds, so a reader with no ``write`` grant is
   not shown a write tool while a writer is.

* A single-user install (no ``access:`` block) holds every right, so every tool is
  listed exactly as before (over HTTP, minus the acts), to every caller.
* The server applies both layers over HTTP only. A local (stdio) server lists every
  tool and refuses a call the actor holds no right for.
* Over HTTP ``set_capture_rule`` only files a proposal, so it needs ``propose``;
  from a local channel it applies the rule and needs ``manage-policy``.

Layering: L3 (access). Imports the access package's own modules and the tier-0
request context.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from athenaeum.access.decision import AccessContext, decide
from athenaeum.access.policy import Policy, PolicyError
from athenaeum.access.vocab import Right

if TYPE_CHECKING:
    from athenaeum.access.authorization import AccessAuthorizer
    from athenaeum.request_context import RequestContext

__all__ = [
    "TOOL_RIGHTS",
    "listing_rights",
    "obtainable_rights",
    "required_tool_right",
    "rights_held",
    "tool_listed",
]

#: The right each MCP tool needs, by tool name. The three tools that answer a
#: queue item and ``set_capture_rule`` are acts (see ``athenaeum.access.acts``).
TOOL_RIGHTS: Mapping[str, Right] = {
    "recall": Right.READ,
    "read_entity": Right.READ,
    "enumerate_entities": Right.READ,
    "entity_schema": Right.READ,
    "relevance_policy": Right.READ,
    "list_pending_questions": Right.READ,
    "list_pending_merges": Right.READ,
    "list_pending_decisions": Right.READ,
    "queue_digest": Right.READ,
    "list_axiom_audit": Right.READ,
    "scan_retraction_cascade": Right.READ,
    "calibration_summary": Right.READ,
    "remember": Right.WRITE,
    "raise_decision": Right.PROPOSE,
    "set_capture_rule": Right.MANAGE_POLICY,
    "resolve_question": Right.APPROVE,
    "resolve_merge": Right.APPROVE,
    "review_audit_item": Right.APPROVE,
}

#: Tools that are an act from a local channel and only a proposal over HTTP.
_PROPOSAL_OVER_HTTP: Mapping[str, Right] = {"set_capture_rule": Right.PROPOSE}


def required_tool_right(name: str, *, http: bool) -> Right | None:
    """The right tool *name* needs on the given transport; ``None`` for an unknown tool."""
    if http and name in _PROPOSAL_OVER_HTTP:
        return _PROPOSAL_OVER_HTTP[name]
    return TOOL_RIGHTS.get(name)


def obtainable_rights(policy: Policy | PolicyError | None, *, http: bool) -> frozenset[Right]:
    """Every right some caller could hold on some store under *policy*.

    Over HTTP the acts are removed: nothing served over HTTP accepts one.
    """
    if policy is None:
        return frozenset()
    if isinstance(policy, PolicyError):
        rights: frozenset[Right] = frozenset({Right.READ, Right.MANAGE_POLICY})
    elif policy.is_single_owner:
        rights = frozenset(Right)
    else:
        rights = frozenset(r for grant in policy.grants for r in grant.rights)
    return rights - Right.ACTS if http else rights


def tool_listed(name: str, policy: Policy | PolicyError | None, *, http: bool) -> bool:
    """Whether a server on this transport lists tool *name* under *policy*.

    A tool with no entry in :data:`TOOL_RIGHTS` is listed: this module narrows
    the tools it knows about and never hides a tool it has no opinion on.
    """
    right = required_tool_right(name, http=http)
    if right is None:
        return True
    return right in obtainable_rights(policy, http=http)


def rights_held(ctx: AccessContext) -> frozenset[Right]:
    """Every right the caller *ctx* holds on at least one store of its policy.

    Asked of :func:`athenaeum.access.decide` once per right and store, so grantee
    matching (id, groups, ``everyone``, ``anyone``, ``owner``, ``operator``), the
    agent-for-person rule, the delegation ceiling and the store conditions are
    exactly the per-call ones. A caller the policy cannot be read for holds nothing.
    """
    policy = ctx.policy
    if not isinstance(policy, Policy):
        return frozenset()
    stores = tuple(policy.stores) or ("main",)
    return frozenset(
        right
        for right in Right
        if any(decide(ctx, right, f"store:{name}").allowed for name in stores)
    )


def listing_rights(authorizer: AccessAuthorizer, caller: RequestContext) -> frozenset[Right] | None:
    """The rights *caller* holds somewhere, or ``None`` when listing is not narrowed per caller.

    ``None`` for a single-user install (every caller sees every tool, as before) and
    for an invalid policy (the construction-time listing already left only ``read``).
    """
    if authorizer.single_user or not isinstance(authorizer.policy, Policy):
        return None
    resolved = authorizer.resolve_caller(caller)
    return frozenset() if resolved is None else rights_held(resolved.ctx)
