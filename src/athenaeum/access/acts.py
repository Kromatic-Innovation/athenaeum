# SPDX-License-Identifier: Apache-2.0
"""The registry of acts and the rule that governs them (access epic athenaeum#3282, athenaeum#3295).

An *act* is a call that changes who may do what, or what is decided: approving an
answer, editing policy or identities, erasing, breaking glass. Every act goes
through the access module, and the rule is one sentence: **an act is accepted
when the actor holds the right and the channel is local** (``cli``, ``stdio``,
``hand-edit`` or ``scheduled``). Nothing served over HTTP lists or accepts an act,
under any profile or audience.

The registry (:data:`ACTS`) names each act this install has, the right it needs and
the surface it arrives by. A surface that has no act today (``erase``) has no entry; the
right exists in the vocabulary and no surface yet carries it. ``manage-identities`` has
the ``writers_*`` acts (``athenaeum writers``). ``manage-policy`` has
``set_capture_rule`` (and answering a ``relevance-policy-edit`` item), ``break-glass`` has
``athenaeum access break-glass``, and ``approve`` has the queue answers.

Attribution
-----------
==============================  ===========================================  ==============
route                           recorded actor                               proof
==============================  ===========================================  ==============
stdio MCP                       the agent ``(owner, client)``, on behalf of   declared
                                the owner
CLI, hand edit                  the operator                                 local-account
scheduled ingestion             the recorded actor of the edit, never the    as recorded
                                librarian: the librarian holds no ``approve``
a hand edit that arrived by     the installation that signed it, resolved    key-signed
sync in a separately held       through the principals registry; unsigned
store                           (or signed by an unknown or revoked key) is
                                quarantined, never applied
==============================  ===========================================  ==============

:func:`attribution` is the mapping a written answer carries; :func:`authorize_recorded`
reads one back at ingestion and asks for *that* actor's right.

Single-user installs (no ``access:`` block) keep today's answers: the owner holds every
right, an answer file carries no attribution and :func:`needs_attribution` is false.

The module is named ``acts`` and the facade has no function of that name, so
``athenaeum.access.acts`` always resolves to this module.

Layering: L3 (access). Imports the access package's own modules and the tier-0
request context.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.access.authorization import AccessAuthorizer, ActVerdict, authorizer
from athenaeum.access.decision import LOCAL_CHANNELS
from athenaeum.access.policy import PolicyError, load_policy
from athenaeum.access.vocab import Channel, IdentityProof, Right
from athenaeum.pass_memo import once
from athenaeum.request_context import RequestContext

log = logging.getLogger(__name__)

__all__ = [
    "ACTS",
    "LOCAL_ACT_CHANNELS",
    "PROPOSAL_ONLY_OVER_HTTP",
    "TOOL_ACTS",
    "Act",
    "SyncedEdit",
    "act_named",
    "attribute_synced_edit",
    "attribution",
    "authorize",
    "authorize_recorded",
    "DECISION_TYPE_RIGHTS",
    "config_unusable",
    "edit_permitted",
    "load_gate_config",
    "needs_attribution",
    "required_right",
    "serves_over_http",
]

#: The channels an act is accepted from.
LOCAL_ACT_CHANNELS = LOCAL_CHANNELS


@dataclass(frozen=True)
class Act:
    """One act: the right it needs and the surface it arrives by.

    ``surface`` is ``mcp`` (a served tool), ``cli`` (an ``athenaeum`` command) or
    ``ingest`` (scheduled ingestion of an edit made elsewhere).
    """

    name: str
    right: Right
    surface: str
    summary: str
    #: True when the tool performs no act over HTTP, only files a proposal that a
    #: local operator later approves (``set_capture_rule``, athenaeum#3691). It is
    #: still listed over HTTP; applying a rule is the act, and arrives only locally.
    http_proposal_only: bool = False
    #: True for an act that answers a queue item of any decision type. The right it
    #: needs then depends on the item (:data:`DECISION_TYPE_RIGHTS`), ``right`` otherwise.
    by_decision_type: bool = False


def _acts(*acts: Act) -> Mapping[str, Act]:
    return {a.name: a for a in acts}


#: Every act this install has, by name.
ACTS: Mapping[str, Act] = _acts(
    Act("resolve_question", Right.APPROVE, "mcp", "answer a pending question"),
    Act("resolve_merge", Right.APPROVE, "mcp", "approve or reject a proposed merge"),
    Act("review_audit_item", Right.APPROVE, "mcp", "rule on a tier-audit item"),
    Act(
        "set_capture_rule",
        Right.MANAGE_POLICY,
        "mcp",
        "edit the relevance policy (over HTTP: file a proposal only)",
        http_proposal_only=True,
    ),
    Act(
        "access break-glass",
        Right.BREAK_GLASS,
        "cli",
        "grant, list or revoke an emergency read grant (athenaeum.access.admin)",
    ),
    Act(
        "decisions answer",
        Right.APPROVE,
        "cli",
        "answer a queue item from the command line",
        by_decision_type=True,
    ),
    Act(
        "ingest-answers",
        Right.APPROVE,
        "ingest",
        "apply answers recorded in a queue sidecar",
        by_decision_type=True,
    ),
    Act(
        "privacy put-back",
        Right.APPROVE,
        "cli",
        "put withheld values back on their pages (athenaeum privacy put-back)",
    ),
    Act("ingest-merges", Right.APPROVE, "ingest", "apply merge answers recorded in a sidecar"),
    Act(
        "writers_accept",
        Right.MANAGE_IDENTITIES,
        "cli",
        "accept a writer installation in a shared store (athenaeum writers accept)",
    ),
    Act(
        "writers_remove",
        Right.MANAGE_IDENTITIES,
        "cli",
        "remove a writer installation from a shared store (athenaeum writers remove)",
    ),
    Act(
        "writers_link",
        Right.MANAGE_IDENTITIES,
        "cli",
        "link two installations of one person (athenaeum writers link)",
    ),
)

#: The MCP tools that are acts over every channel. No HTTP process lists or accepts one.
TOOL_ACTS: frozenset[str] = frozenset(
    name for name, a in ACTS.items() if a.surface == "mcp" and not a.http_proposal_only
)

#: MCP tools that are an act locally and only a proposal over HTTP.
PROPOSAL_ONLY_OVER_HTTP: frozenset[str] = frozenset(
    name for name, a in ACTS.items() if a.http_proposal_only
)


#: Queue items whose answer is not an ``approve`` act. Answering a
#: ``relevance-policy-edit`` item (a capture rule proposed over HTTP through
#: ``set_capture_rule``) applies or discards that rule, which is the ``manage-policy``
#: act: the same right a direct local ``set_capture_rule`` needs. Every other decision
#: type is ``approve``.
DECISION_TYPE_RIGHTS: Mapping[str, Right] = {
    "relevance-policy-edit": Right.MANAGE_POLICY,
    # Not a type of its own in the queue: a question whose answer ``approve`` writes a
    # privacy rule (athenaeum#4000). Whoever applies that answer asks for this right.
    "privacy-rule": Right.MANAGE_POLICY,
}


def required_right(name: str, decision_type: str | None = None) -> Right | None:
    """The right the act *name* needs for an item of *decision_type*; ``None`` if unregistered.

    *decision_type* matters only for an act that answers queue items
    (``decisions answer``, ``ingest-answers``); it is ignored for every other act.
    """
    act = ACTS.get(name)
    if act is None:
        return None
    if act.by_decision_type and decision_type is not None:
        return DECISION_TYPE_RIGHTS.get(decision_type, act.right)
    return act.right


def act_named(name: str) -> Act | None:
    """The registered act called *name*, or ``None``."""
    return ACTS.get(name)


def serves_over_http(name: str) -> bool:
    """Whether a tool called *name* may be served by an HTTP process: never, for an act.

    A proposal-only tool (``set_capture_rule``) is served: over HTTP it files a proposal.
    """
    return name not in TOOL_ACTS


def needs_attribution(config: Mapping[str, Any] | None) -> bool:
    """Whether answers carry a recorded actor: only under an ``access:`` block.

    A single-user install writes exactly the answer files it always has.
    """
    try:
        policy = load_policy(dict(config) if config is not None else None)
    except PolicyError:
        return True
    return not policy.is_single_owner


def config_unusable(store: storage.StorageFacade | None) -> str | None:
    """Why the ``athenaeum.yaml`` of the store *store* names cannot be trusted, or ``None``.

    :func:`athenaeum.storage.load_config` falls back to defaults on a file it cannot
    read or parse, which would read as a single-user install. Every gate that decides
    an act asks this first: an ``athenaeum.yaml`` that is there but unreadable, not
    valid YAML or not a mapping is a reason to refuse, whatever config the caller
    already holds. A missing file is fine (no config is a single-user install).
    """
    if store is None:
        return None
    import yaml

    from athenaeum.storage import read_file

    config_file = store.directory() / "athenaeum.yaml"
    try:
        raw = read_file(config_file)
        if raw is None:
            return None
        data = once(("config yaml", raw), lambda: yaml.safe_load(raw.decode("utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if data is not None and not isinstance(data, dict):
        return "athenaeum.yaml is not a mapping"
    return None


def load_gate_config(store: storage.StorageFacade) -> dict[str, Any]:
    """The config of the store *store* names, for an approve gate; raises when unusable.

    Raises :class:`ValueError` with the :func:`config_unusable` reason; the caller
    applies nothing.
    """
    from athenaeum.storage import load_config

    reason = config_unusable(store)
    if reason is not None:
        raise ValueError(reason)
    return load_config(store.directory())


def _refused_unusable_config(reason: str) -> ActVerdict:
    from athenaeum.access.vocab import Reason

    log.warning("access: config cannot be trusted (%s); the act is refused", reason)
    return ActVerdict(False, Reason.POLICY_INVALID, "not-permitted")


def _authorizer(
    config: Mapping[str, Any] | None,
    store: storage.StorageFacade | None,
    cache_dir: Path | str | None,
) -> AccessAuthorizer:
    root = (
        store.directory()
        if store is not None
        else "."
    )
    return authorizer(dict(config) if config is not None else None, root, cache_dir=cache_dir)


def authorize(
    name: str,
    caller: RequestContext,
    *,
    config: Mapping[str, Any] | None,
    store: storage.StorageFacade | None = None,
    cache_dir: Path | str | None = None,
    decision_type: str | None = None,
) -> ActVerdict:
    """Decide whether *caller* may perform the registered act *name*.

    An unregistered name is refused. The channel the caller arrived by must be
    local, whatever the policy says. For an act that answers a queue item, the
    right checked follows the item's *decision_type* (:func:`required_right`).
    The decision is written to the access decision log; a refusal because the
    ``athenaeum.yaml`` cannot be trusted goes to the Python logger only, since the
    decision log is configured from that same file.
    """
    right = required_right(name, decision_type)
    if right is None:
        from athenaeum.access.vocab import Reason

        return ActVerdict(False, Reason.NO_GRANT, "not-permitted")
    unusable = config_unusable(store)
    if unusable is not None:
        return _refused_unusable_config(unusable)
    return _authorizer(config, store, cache_dir).check_act(caller, right)


def attribution(verdict: ActVerdict) -> dict[str, str]:
    """The recorded actor an answer carries: who it is attributed to, how sure, by what route."""
    out = {
        "id": verdict.actor or "unattributed",
        "kind": verdict.kind or "person",
        "proof": verdict.proof or IdentityProof.NONE.value,
        "channel": verdict.channel or Channel.CLI.value,
    }
    if verdict.on_behalf_of:
        out["on_behalf_of"] = verdict.on_behalf_of
    return out


def authorize_recorded(
    name: str,
    actor: Mapping[str, Any] | None,
    *,
    config: Mapping[str, Any] | None,
    store: storage.StorageFacade | None = None,
    cache_dir: Path | str | None = None,
    decision_type: str | None = None,
) -> ActVerdict:
    """At ingestion: the right of the *recorded* actor of an edit, never the librarian's.

    *actor* is the attribution :func:`attribution` wrote, or ``None`` for an edit
    that carries none (a hand edit), which is the operator at ``local-account``.
    For an act that answers a queue item, the right checked follows the item's
    *decision_type* (:func:`required_right`). Logging is as for :func:`authorize`.
    """
    right = required_right(name, decision_type)
    if right is None:
        from athenaeum.access.vocab import Reason

        return ActVerdict(False, Reason.NO_GRANT, "not-permitted")
    unusable = config_unusable(store)
    if unusable is not None:
        return _refused_unusable_config(unusable)
    return _authorizer(config, store, cache_dir).check_recorded(actor, right)


@dataclass(frozen=True)
class SyncedEdit:
    """Who a hand edit that arrived by sync is attributed to.

    ``quarantined`` is true for an edit that must not be applied: it carried no
    signature, the signature did not verify, or the signing installation is not
    one the principals registry knows (or has revoked). ``actor`` is the
    attribution to record otherwise.
    """

    quarantined: bool
    reason: str
    actor: dict[str, str] | None = None


def attribute_synced_edit(
    payload: bytes,
    *,
    fingerprint: str | None,
    public_key: bytes | None,
    signature: bytes | None,
    config: Mapping[str, Any] | None,
    store: storage.StorageFacade,
) -> SyncedEdit:
    """Attribute a hand edit that arrived by sync in a separately held store.

    The edit is attributed to the installation that signed *payload* with its
    installation key (:mod:`athenaeum.access.install_key`), resolved through the
    principals registry to the person who accepted that installation. An unsigned
    edit, a bad signature, an installation the registry does not list and a revoked
    one are all quarantined. The recorded channel is ``hand-edit`` and the proof
    ``key-signed``: the right checked later is the signing person's.
    """
    from athenaeum.access import install_key
    from athenaeum.access.principals import PrincipalsError, load_configured_principals

    if not fingerprint or public_key is None or not signature:
        return SyncedEdit(True, "unsigned")
    if not install_key.verify(fingerprint, public_key, payload, signature):
        return SyncedEdit(True, "bad-signature")
    try:
        registry = load_configured_principals(store, dict(config or {}))
    except (PrincipalsError, OSError):
        return SyncedEdit(True, "registry-unavailable")
    person = registry._resolve_at(("install", fingerprint))  # not `.resolve`: lint R2
    if person is None:
        return SyncedEdit(True, "unknown-installation")
    return SyncedEdit(
        False,
        "signed",
        {
            "id": person.id,
            "kind": "person",
            "proof": IdentityProof.KEY_SIGNED.value,
            "channel": Channel.HAND_EDIT.value,
            "installation": fingerprint,
        },
    )


def edit_permitted(
    name: str,
    edit: SyncedEdit | None = None,
    *,
    config: Mapping[str, Any] | None,
    store: storage.StorageFacade | None = None,
    cache_dir: Path | str | None = None,
) -> bool:
    """Whether scheduled ingestion may apply the answers a queue sidecar's edit recorded.

    A hand edit on the machine that holds the store carries no actor of its own
    (*edit* is ``None``): it is the operator's, at ``local-account``. An edit that
    arrived by sync is attributed to the installation that signed it
    (:func:`attribute_synced_edit`), and a quarantined one is never applied. Either
    way the right checked is that actor's, never the librarian's. A single-user
    install is not asked about a local edit, but a quarantined synced edit is never applied.
    """
    unusable = config_unusable(store)
    if unusable is not None:
        _refused_unusable_config(unusable)
        return False
    if edit is not None and edit.quarantined:
        # A synced edit exists only in a separately held store, so quarantine holds
        # on every install, an `access:` block or not.
        return False
    if not needs_attribution(config):
        return True
    actor = edit.actor if edit is not None else None
    return authorize_recorded(name, actor, config=config, store=store, cache_dir=cache_dir).allowed
