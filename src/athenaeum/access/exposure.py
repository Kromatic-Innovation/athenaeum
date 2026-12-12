# SPDX-License-Identifier: Apache-2.0
"""Which MCP tools a server lists: those a caller could use (athenaeum#3296, epic athenaeum#3282).

A tool is listed when the context it is served in could hold the tool's required
right somewhere, and the operator's ``serve.tools`` allowlist does not exclude it
(the allowlist only ever narrows; it is applied by
:meth:`athenaeum.remote_policy.RemotePolicy.tool_enabled`). A tool nobody could
use is absent from ``tools/list``: a caller cannot tell "this deployment does
not have that tool" from "you may not use it".

"Could hold the right somewhere" is a question about the policy, not about one
resource: some grant in the ``access:`` block carries the right for some grantee on
some store. The per-request decision (:func:`athenaeum.access.decide`) still
runs on every call; listing only removes tools no grant could ever allow.

* The server applies this over HTTP only. A local (stdio) server lists every tool and
  refuses a call the actor holds no right for.
* A single-user install (no ``access:`` block) holds every right, so every tool is
  listed exactly as before. Over HTTP an act is never listed (an act needs a local
  channel).
* An invalid ``access:`` block is not read as a grant: only ``read`` is obtainable
  (the owner's ``read`` and ``manage-policy``; ``manage-policy`` is an act).
* Over HTTP ``set_capture_rule`` only files a proposal, so it needs ``propose``;
  from a local channel it applies the rule and needs ``manage-policy``.

Layering: L3 (access). Imports the access package's own modules only.
"""

from __future__ import annotations

from collections.abc import Mapping

from athenaeum.access.policy import Policy, PolicyError
from athenaeum.access.vocab import Right

__all__ = ["TOOL_RIGHTS", "obtainable_rights", "required_tool_right", "tool_listed"]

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
