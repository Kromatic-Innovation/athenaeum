# SPDX-License-Identifier: Apache-2.0
"""The T1 reasoning-tier merge screen (issue athenaeum#1257) — L4 domain/pipeline.

Home of :func:`t1_screen_rejects_merge_proposal` (issue athenaeum#518) — a pure
boolean gate over a candidate proposal's ``member_paths`` +
``merge_target_name``. A confident ``reject`` drops the proposal before
it reaches the human queue; every other outcome (disabled, dry-run, no
client, no members, a tripped spend ceiling, a pass-up) returns
``False`` and the caller writes the proposal exactly as it would with
no screen at all.

It is domain-agnostic: it reads nothing C4-specific. It is sited here —
below :mod:`athenaeum.cluster_comparator` — so the cluster-domain
comparator adapter reaches T1 without importing :mod:`athenaeum.merge`.

**T1 is wired into the cluster-domain lane.**
:func:`athenaeum.cluster_comparator.run_cluster_comparator` produces
:class:`~athenaeum.comparator.CompareOutcome` objects. It does not call
:func:`athenaeum.pending_merges.write_pending_merge` and it fabricates
neither a ``confidence`` scalar nor a ``draft_merged_body``, which T1
does not need either. Inventing them at the comparator seam is exactly the
anti-pattern athenaeum#658 finding D2 recorded and athenaeum#715 banned ("no
confidence thresholds anywhere — the two highest-confidence historical
merge proposals were both wrong").

Layering: L4 (domain/pipeline). Imports :mod:`athenaeum.pending_merges`
(L4) for the proposal id / write / resolve surface, plus
:mod:`athenaeum.calibration` (L3), :mod:`athenaeum.spend` (L3),
:mod:`athenaeum.models` (L1), :mod:`athenaeum.provider` (L3),
:mod:`athenaeum.reasoning_tiers` and :mod:`athenaeum.t1_census` (L0, issue
athenaeum#1620 — the run-scoped screened/unscreened counter). It imports nothing from
:mod:`athenaeum.merge` or :mod:`athenaeum.cluster_comparator` — both of
those import THIS module, and neither back-edge exists, so no cycle is
introduced (``tests/test_import_graph_acyclic.py`` stays pinned at
``[]``).
"""

from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING, Any

from athenaeum import spend, storage
from athenaeum.calibration import sample_tier_decision
from athenaeum.models import TokenUsage, is_tombstone
from athenaeum.pending_merges import _make_id
from athenaeum.reasoning_tiers import (
    BoundedSourceView,
    ReasoningProposal,
    bounded_views_for,
    run_reasoning_pipeline,
    run_t1_tier,
)
from athenaeum.t1_census import (
    T1_SKIP_CEILING,
    T1_SKIP_DISABLED,
    T1_SKIP_DRY_RUN,
    T1_SKIP_NO_CLIENT,
    T1_SKIP_NO_MEMBERS,
    get_t1_census,
)
from athenaeum.tombstone_sources import tombstoned_sources

if TYPE_CHECKING:
    from athenaeum.provider import LLMBackend

__all__ = [
    "t1_screen_rejects_merge_proposal",
]

log = logging.getLogger(__name__)


def _t1_pretier_skip_reason(
    *,
    enabled: bool,
    client: "LLMBackend | None",
    dry_run: bool,
    member_paths: list[str],
) -> str | None:
    """Which of the four pre-tier gates (if any) stops T1 from running.

    Issue athenaeum#1620 AC1: before this helper existed, all four collapsed into
    one silent ``if not (enabled and client is not None and not dry_run and
    member_paths): return False`` — a caller had to INFER which condition
    fired; nothing recorded or logged which one it actually was. Checked in
    the same left-to-right order the original boolean short-circuited in, so
    this refactor changes only what is observable, never which input
    combinations return early: ``enabled`` first, then ``client``, then
    ``dry_run``, then ``member_paths``. Returns ``None`` when none of the
    four gates fires, i.e. the screen should actually run (the caller still
    has its own separate spend-ceiling gate to check after this).
    """
    if not enabled:
        return T1_SKIP_DISABLED
    if client is None:
        return T1_SKIP_NO_CLIENT
    if dry_run:
        return T1_SKIP_DRY_RUN
    if not member_paths:
        return T1_SKIP_NO_MEMBERS
    return None


def _source_states(views: "tuple[BoundedSourceView, ...]") -> list[dict[str, Any]]:
    """What the audit record keeps about each screened source (athenaeum#4156)."""
    return [
        {
            "path": view.path,
            "uid": str(view.frontmatter.get("uid") or "") or None,
            "tombstone": is_tombstone(view.frontmatter) if view.readable else None,
        }
        for view in views
    ]


def t1_screen_rejects_merge_proposal(
    *,
    member_paths: list[str],
    merge_target_name: str,
    cluster_id: str,
    client: "LLMBackend | None",
    usage: TokenUsage | None,
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    provider: str,
    authority_manifest: Any,
    enabled: bool,
    dry_run: bool,
    location: str | None = None,
) -> bool:
    """Run the T1 reasoning tier over one merge proposal (issue athenaeum#518).

    Returns ``True`` when the proposal should be DROPPED before the human queue
    — i.e. the tier returned a confident ``reject``. Returns ``False`` (write
    the proposal to ``_pending_merges.md`` as usual) in every other case:
    disabled, dry-run, no client, no members, a tripped spend ceiling (athenaeum#568 —
    degrade to an unscreened write rather than block the queue), or a pass-up.

    On a reject it also surfaces the decision for the human-audit calibration
    loop via :func:`athenaeum.calibration.sample_tier_decision` (a no-op below
    the configured sample rate), so the governance loop actually fires. The
    ``proposal_id`` is derived with the SAME :func:`_make_id` that
    :func:`write_pending_merge` uses, so the tier log / audit sample correlate
    with the human-facing :class:`~athenaeum.pending_merges.PendingMerge`.

    Issue athenaeum#1620 AC1/AC3: every early return below now names its reason
    (one of :data:`~athenaeum.t1_census.T1_SKIP_DISABLED` /
    ``T1_SKIP_NO_CLIENT`` / ``T1_SKIP_DRY_RUN`` / ``T1_SKIP_NO_MEMBERS`` /
    ``T1_SKIP_CEILING``) both in a log line and in the process-global
    :func:`~athenaeum.t1_census.get_t1_census` counter, and a call that
    actually reaches :func:`run_reasoning_pipeline` records itself as
    ``screened`` — closing the gap where a silent skip could previously only
    be inferred, never read.
    """
    if tombstoned_sources(member_paths):
        # athenaeum#4154: dropped before any screen or audit sample.
        get_t1_census().record_unscreened("tombstoned-source-dropped")
        log.info("resolutions: cluster %s names a tombstoned page; dropped", cluster_id)
        return True

    skip_reason = _t1_pretier_skip_reason(
        enabled=enabled, client=client, dry_run=dry_run, member_paths=member_paths
    )
    if skip_reason is not None:
        get_t1_census().record_unscreened(skip_reason)
        log.info(
            "resolutions: T1 reasoning screen not run for cluster %s (%s); "
            "writing proposal unscreened",
            cluster_id,
            skip_reason,
        )
        return False

    # Issue athenaeum#568: the reasoning screen adds LLM calls to the merge phase, so it
    # participates in the spend ceiling. A tripped budget degrades to today's
    # unscreened write — it must never block the merge queue.
    if usage is not None:
        ceiling = spend.ceiling_tripped(usage, provider=provider, config=config)
        if ceiling is not None:
            get_t1_census().record_unscreened(T1_SKIP_CEILING)
            log.warning(
                "resolutions: spend ceiling reached (%s) — skipping T1 reasoning "
                "screen for cluster %s; writing proposal unscreened",
                ceiling,
                cluster_id,
            )
            return False

    get_t1_census().record_screened()
    proposal = ReasoningProposal(
        proposal_id=_make_id(member_paths, merge_target_name),
        merge_target_name=merge_target_name,
        sources=tuple(member_paths),
    )
    # Count the attempt against the run budget, mirroring the Opus-resolver
    # convention in _maybe_propose (run_t1_tier itself only adds token counts
    # via usage.add, not api_calls).
    if usage is not None:
        usage.api_calls += 1
    # Read once, before the model call: the audit record must describe what was
    # screened, not what the pages hold afterwards.
    views = bounded_views_for(proposal)
    tier_chain = (
        functools.partial(
            run_t1_tier,
            client=client,
            config=config,
            usage=usage,
            authority_manifest=authority_manifest,
            views=views,
        ),
    )
    result = run_reasoning_pipeline(
        proposal, tier_chain=tier_chain, store=store, location=location
    )
    if result.rejected and result.rejecting_decision is not None:
        decision = result.rejecting_decision
        sample_tier_decision(
            store,
            tier=decision.tier,
            verdict=decision.verdict,
            proposal_id=decision.proposal_id,
            reason=decision.reason,
            config=config,
            cluster_id=cluster_id,
            sources=member_paths,
            source_states=_source_states(views),
            location=location,
        )
        log.info(
            "resolutions: T1 reasoning tier REJECTED merge proposal for cluster "
            "%s (%s: %s); dropped before the human queue",
            cluster_id,
            decision.reason_code or "reject",
            decision.reason,
        )
        return True
    return False
