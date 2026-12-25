# SPDX-License-Identifier: Apache-2.0
"""The cross-store question queue (access epic athenaeum#3282, athenaeum#3302).

A page in one store can contradict a page in another store. The routine that
looks for it (the detector) sees both stores, but no reader of a single store
may learn anything about the other. A *cross question* therefore lives in a
queue of its own, visible only to the principals who may read both stores.

Layering: L3 (access). Imports the standard library, the access package's own
modules and :mod:`athenaeum.storage.local` and :mod:`athenaeum.clock` (tier 0).

What a question holds
---------------------
Two ``(store, reference)`` pairs: where to look, never what is there. No page
text, fact value, title or excerpt is ever copied across stores; the item and
the per-pair log hold identifiers only.

Where it lives
--------------
* The queue is the machine-local ``access_xqueue`` area, one object per pair,
  named by the pair id. It is outside both stores, so neither store's index,
  recall results, page listing nor log view can see it.
* The pair id (:func:`pair_id`) is opaque and stable: a hash of the two
  ``(store, reference)`` pairs, sorted, so it is the same whichever store is
  named first and reveals neither name.
* Activity goes to a hash chain of its own, named by the pair id, through
  :func:`athenaeum.access.audit.append_decision`. It is read only through
  :func:`read_pair_log`, which asks the same question as the queue.

Who may read it (derived, never configured)
-------------------------------------------
:func:`decide_xqueue` asks :func:`athenaeum.access.decision.decide` for ``read``
on **both** stores and allows only when both allow. The questions inherited from
both stores are therefore the stricter of the two with no second implementation:
the host allow-list is the intersection (a host one store does not list is
refused), the client type is the intersection, the minimum identity proof is the
higher of the two, and a grant on one store alone is not enough.
:func:`inherited_conditions` states the same intersection as data, for display and
for tests. Reads are always audited, whatever either store's ``audit_reads`` says.

What a reader may do
--------------------
Mark an item ``handled`` (:func:`mark_handled`). Correcting a page is done in the
page's own store, by the person under their own name, through the ordinary propose
path; the engine never writes to a single store because of a question.

Who writes it
-------------
The detector (:func:`enqueue`), under the system principal :data:`DETECTOR_PRINCIPAL`
of kind ``detector``. It compares a pair only when the policy says
``detector: {read: true}``, and it compares a per-principal store only when some
principal holds a standing ``read`` grant on it. A pair that is not comparable is
skipped exactly as a cross-store pair is skipped today.

Unanswerable pairs
------------------
A pair of stores the detector may compare, with no principal who can read both,
can never be shown to anyone. :func:`unanswerable_pairs` lists them for a holder of
``manage-policy``. :func:`unanswerable_count` counts waiting questions nobody can
read, and answers ``None`` unless the policy says
``cross_queues: {report_unanswerable: true}``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.access.audit import append_decision
from athenaeum.access.decision import NOT_PERMITTED, AccessContext, Decision, decide
from athenaeum.access.policy import Policy, PolicyError, load_policy
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right
from athenaeum.clock import now_iso
from athenaeum.storage import local

__all__ = [
    "DETECTOR_PRINCIPAL",
    "Conditions",
    "XQueueRefused",
    "decide_xqueue",
    "derived_readers",
    "detector_can_compare",
    "enqueue",
    "enqueue_for_surfaces",
    "inherited_conditions",
    "list_items",
    "mark_handled",
    "pair_id",
    "read_pair_log",
    "store_for_surface",
    "unanswerable_count",
    "unanswerable_pairs",
]

#: The principal the detector writes under.
DETECTOR_PRINCIPAL = "system:detector"

_AREA = "access_xqueue"
_SUFFIX = ".json"
_ITEM_VERSION = 1


class XQueueRefused(PermissionError):
    """A cross-queue call was refused. ``str()`` is the public reason, never a detail."""


@dataclass(frozen=True)
class Conditions:
    """The conditions a cross question inherits from its two stores (the stricter of both).

    ``hosts`` / ``client_types`` are ``None`` when neither store restricts them, else the
    intersection (``()`` means no host qualifies). ``identity_min`` is the higher of the two
    minimum proofs (``None`` when neither sets one). ``llm`` is the intersection of the two
    ``llm`` lists (``None`` when neither lists any). ``audit_reads`` is always true.
    """

    hosts: tuple[str, ...] | None
    client_types: tuple[str, ...] | None
    identity_min: str | None
    llm: tuple[str, ...] | None
    audit_reads: bool = True


def _as_tuple(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    return (value,) if isinstance(value, str) else tuple(value)


def _intersect(a: tuple[str, ...] | None, b: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if a is None:
        return b
    if b is None:
        return a
    return tuple(x for x in a if x in b)


def _names(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def pair_id(side_a: tuple[str, str], side_b: tuple[str, str]) -> str:
    """The opaque, stable id of the pair of ``(store, reference)`` sides, whichever is first."""
    lo, hi = sorted((tuple(side_a), tuple(side_b)))
    material = "\x1f".join(("athenaeum-xqueue-v1", *lo, *hi))
    return "x-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def inherited_conditions(policy: Policy, store_a: str, store_b: str) -> Conditions:
    """The stricter of the two stores' conditions, as data (the decision: :func:`decide_xqueue`)."""
    blocks = [policy.stores.get(s, {}) for s in (store_a, store_b)]
    mins = [b["identity"]["min"] for b in blocks if "identity" in b]
    strictest = max(mins, key=lambda m: IdentityProof(m).rank()) if mins else None
    return Conditions(
        hosts=_intersect(_as_tuple(blocks[0].get("hosts")), _as_tuple(blocks[1].get("hosts"))),
        client_types=_intersect(
            _as_tuple(blocks[0].get("client_type")), _as_tuple(blocks[1].get("client_type"))
        ),
        identity_min=strictest,
        llm=_intersect(_as_tuple(blocks[0].get("llm")), _as_tuple(blocks[1].get("llm"))),
    )


def _readers(policy: Policy, store: str) -> frozenset[str]:
    return frozenset(g.to for g in policy.grants if store in g.on and Right.READ in g.rights)


def _meet(a: str, b: str) -> str | None:
    """The narrower of two grantee words when one covers the other, else ``None``.

    ``anyone`` covers every grantee, ``everyone`` covers every known grantee. Two
    different named grantees (a person and a group, say) are not assumed to overlap: group
    membership is a directory question, so the derived list errs towards fewer readers.
    """
    if a == b:
        return a
    for wide in ("anyone", "everyone"):
        if a == wide:
            return b
        if b == wide:
            return a
    return None


def derived_readers(policy: Policy, store_a: str, store_b: str) -> tuple[str, ...]:
    """The grantees that read both stores: the intersection of their current readers."""
    out: set[str] = set()
    for ga in _readers(policy, store_a):
        for gb in _readers(policy, store_b):
            met = _meet(ga, gb)
            if met is not None:
                out.add(met)
    return tuple(sorted(out))


def detector_can_compare(policy: Policy | PolicyError | None, store_a: str, store_b: str) -> bool:
    """Whether the detector may read both stores to compare them.

    Needs a configured policy with ``detector: {read: true}``. A per-principal store is
    compared only when some principal holds a standing ``read`` grant on it.
    """
    if not isinstance(policy, Policy) or policy.is_single_owner or store_a == store_b:
        return False
    detector = policy.data.get("detector")
    if not (isinstance(detector, Mapping) and detector.get("read") is True):
        return False
    for store in (store_a, store_b):
        block = policy.stores.get(store)
        if block is None:
            return False
        if block.get("per_principal") is True and not _readers(policy, store):
            return False
    return True


def decide_xqueue(ctx: AccessContext, stores: tuple[str, str]) -> Decision:
    """May *ctx* read a question between *stores*? Allowed only when both stores allow read.

    Every condition of each store applies, so the answer is the stricter of the two. A
    refusal for lack of a grant on either store is ``no-grant``, so a refused caller
    learns nothing about the other store.
    """
    first = decide(ctx, Right.READ, f"store:{stores[0]}")
    second = decide(ctx, Right.READ, f"store:{stores[1]}")
    if first.allowed and second.allowed:
        grant = f"{first.grant}+{second.grant}"
        return Decision(
            True,
            Reason.GRANTED,
            grant,
            first.policy_version,
            tuple(dict.fromkeys((*first.advisories, *second.advisories))),
        )
    denied = [d for d in (first, second) if not d.allowed]
    for d in denied:
        if d.reason in (Reason.NO_GRANT, Reason.UNKNOWN_RESOURCE):
            return d
    return denied[0]


def _area(cache_dir: Path | str | None) -> local.Area:
    return local.area(_AREA, cache_dir=cache_dir)


def _name(pair: str) -> str:
    return pair + _SUFFIX


def _load(cache_dir: Path | str | None, pair: str) -> dict[str, Any] | None:
    try:
        raw = _area(cache_dir).read(_name(pair))
    except (FileNotFoundError, local.LocalRefusal, ValueError):
        return None
    try:
        item = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(item, dict) or item.get("pair") != pair:
        return None
    stores = item.get("stores")
    if not (
        isinstance(stores, list) and len(stores) == 2 and all(isinstance(s, str) for s in stores)
    ):
        return None
    return item


def _store(item: Mapping[str, Any]) -> tuple[str, str]:
    a, b = item["stores"]
    return str(a), str(b)


def _log(
    pair: str,
    right: Right,
    decision: Decision | None,
    *,
    ctx: AccessContext | None,
    reason_ref: str | None,
    cache_dir: Path | str | None,
) -> None:
    """Append one row to the pair's own chain (an unwritable log raises ``AuditUnwritable``)."""
    if ctx is None:
        who: dict[str, Any] = {
            "principal": DETECTOR_PRINCIPAL,
            "kind": PrincipalKind.DETECTOR,
            "channel": Channel.SCHEDULED,
        }
    else:
        who = {
            "principal": ctx.principal_id,
            "kind": ctx.kind,
            "channel": ctx.channel,
            "host": ctx.host,
        }
    append_decision(
        right=right,
        outcome="granted",
        reason=Reason.GRANTED,
        resource=f"xqueue:{pair}",
        policy_version=None if decision is None else decision.policy_version,
        reason_ref=reason_ref,
        chain=pair,
        cache_dir=cache_dir,
        **who,
    )


def _refuse(
    ctx: AccessContext, pair: str, decision: Decision | None, cache_dir: Path | str | None
) -> XQueueRefused:
    """Log the refusal on the main chain (never the pair's) and build the public error."""
    reason = Reason.NO_GRANT if decision is None else decision.reason
    append_decision(
        right=Right.READ,
        outcome="denied",
        reason=reason,
        principal=ctx.principal_id,
        kind=ctx.kind,
        host=ctx.host,
        channel=ctx.channel,
        resource=f"xqueue:{pair}",
        cache_dir=cache_dir,
    )
    return XQueueRefused(NOT_PERMITTED if decision is None else decision.message)


def enqueue(
    policy: Policy | PolicyError | None,
    side_a: tuple[str, str],
    side_b: tuple[str, str],
    *,
    cache_dir: Path | str | None = None,
) -> str | None:
    """Queue a question about two ``(store, reference)`` sides as the detector.

    Returns the pair id when a new question was queued, ``None`` when the detector may not
    compare these stores or the pair is already queued (handled or not; a handled pair is
    not asked again). The item holds the two stores and two references and nothing else.
    """
    if not isinstance(policy, Policy) or not detector_can_compare(policy, side_a[0], side_b[0]):
        return None
    for ref in (side_a[1], side_b[1]):
        if not ref or not ref.strip():
            return None
    pair = pair_id(side_a, side_b)
    area = _area(cache_dir)
    if area.present(_name(pair)):
        return None
    lo, hi = sorted((tuple(side_a), tuple(side_b)))
    item = {
        "version": _ITEM_VERSION,
        "pair": pair,
        "stores": [lo[0], hi[0]],
        "refs": [lo[1], hi[1]],
        "kind": "possible-contradiction",
        "status": "open",
        "created": now_iso(),
    }
    _log(pair, Right.WRITE, None, ctx=None, reason_ref="enqueued", cache_dir=cache_dir)
    try:
        area.put(_name(pair), json.dumps(item, sort_keys=True).encode("utf-8"), create_only=True)
    except local.VersionConflict:
        return None
    return pair


def list_items(
    ctx: AccessContext, *, cache_dir: Path | str | None = None, include_handled: bool = False
) -> list[dict[str, Any]]:
    """The questions *ctx* may read. Each one returned is audited. Others are not shown."""
    out: list[dict[str, Any]] = []
    for name in sorted(_area(cache_dir).list()):
        if not name.endswith(_SUFFIX):
            continue
        item = _load(cache_dir, name[: -len(_SUFFIX)])
        if item is None or (item.get("status") != "open" and not include_handled):
            continue
        decision = decide_xqueue(ctx, _store(item))
        if not decision.allowed:
            continue
        _log(item["pair"], Right.READ, decision, ctx=ctx, reason_ref="listed", cache_dir=cache_dir)
        out.append(item)
    return out


def _item_for(
    ctx: AccessContext, pair: str, cache_dir: Path | str | None
) -> tuple[dict[str, Any], Decision]:
    item = _load(cache_dir, pair)
    decision = None if item is None else decide_xqueue(ctx, _store(item))
    if item is None or decision is None or not decision.allowed:
        raise _refuse(ctx, pair, decision, cache_dir)
    return item, decision


def mark_handled(
    ctx: AccessContext, pair: str, *, cache_dir: Path | str | None = None
) -> dict[str, Any]:
    """Mark a question ``handled``. Any reader of both stores may. Logged on the pair's chain.

    Nothing is written to either store. An unknown pair and a refused caller get the same
    :class:`XQueueRefused`.
    """
    item, decision = _item_for(ctx, pair, cache_dir)
    _log(pair, Right.WRITE, decision, ctx=ctx, reason_ref="handled", cache_dir=cache_dir)
    item = {**item, "status": "handled", "handled_at": now_iso(), "handled_by": ctx.principal_id}
    _area(cache_dir).put(_name(pair), json.dumps(item, sort_keys=True).encode("utf-8"))
    return item


def read_pair_log(
    ctx: AccessContext, pair: str, *, cache_dir: Path | str | None = None
) -> list[dict[str, Any]]:
    """The pair's activity rows, for a reader of both stores. The read is itself logged."""
    _, decision = _item_for(ctx, pair, cache_dir)
    _log(pair, Right.READ, decision, ctx=ctx, reason_ref="log", cache_dir=cache_dir)
    log = local.ledger("access_decision_log", cache_dir=cache_dir, key=pair)
    return list(log.read(tolerant=True))


def unanswerable_pairs(
    ctx: AccessContext, policy: Policy | PolicyError | None
) -> list[tuple[str, str]]:
    """The covered store pairs nobody can read together, for a holder of ``manage-policy``.

    Policy-derived, so it needs no queue: every pair the detector may compare whose derived
    readers are empty. Anyone else is refused (:class:`XQueueRefused`).
    """
    if not isinstance(policy, Policy) or not any(
        decide(ctx, Right.MANAGE_POLICY, f"store:{s}").allowed for s in policy.stores
    ):
        raise XQueueRefused(NOT_PERMITTED)
    names = sorted(policy.stores)
    return [
        (a, b)
        for i, a in enumerate(names)
        for b in names[i + 1 :]
        if detector_can_compare(policy, a, b) and not derived_readers(policy, a, b)
    ]


def unanswerable_count(
    policy: Policy | PolicyError | None, *, cache_dir: Path | str | None = None
) -> int | None:
    """How many waiting questions nobody can read, or ``None`` (the default) when not reporting.

    Reporting is off unless the policy sets ``cross_queues: {report_unanswerable: true}``,
    because a count of waiting questions is itself a fact about two stores.
    """
    if not isinstance(policy, Policy):
        return None
    block = policy.data.get("cross_queues")
    if not (isinstance(block, Mapping) and block.get("report_unanswerable") is True):
        return None
    total = 0
    for name in _area(cache_dir).list():
        item = _load(cache_dir, name[: -len(_SUFFIX)]) if name.endswith(_SUFFIX) else None
        if item is not None and item.get("status") == "open":
            if not derived_readers(policy, *_store(item)):
                total += 1
    return total


def store_for_surface(policy: Policy | PolicyError | None, surface: str) -> str | None:
    """The policy store a page surface is: a store named *surface*, or one at that location."""
    if not isinstance(policy, Policy):
        return None
    if surface in policy.stores:
        return surface
    for name, block in policy.stores.items():
        if block.get("location") == surface:
            return name
    return None


def enqueue_for_surfaces(
    config: Mapping[str, Any] | None,
    surface_a: str,
    ref_a: str,
    surface_b: str,
    ref_b: str,
    *,
    cache_dir: Path | str | None = None,
) -> str | None:
    """The detector's entry point: queue a question between two pages on two surfaces.

    Returns the pair id when a question was queued and ``None`` for every case where the
    pair is skipped as before: no ``access:`` block, an invalid policy, a surface the policy
    does not name, or a pair the detector may not compare.
    """
    try:
        policy = load_policy(config)
    except PolicyError:
        return None
    store_a, store_b = store_for_surface(policy, surface_a), store_for_surface(policy, surface_b)
    if store_a is None or store_b is None:
        return None
    return enqueue(policy, (store_a, ref_a), (store_b, ref_b), cache_dir=cache_dir)
