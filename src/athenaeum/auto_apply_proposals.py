# SPDX-License-Identifier: Apache-2.0
"""Auto-apply-threshold proposal drafter (issue athenaeum#2018, athenaeum#719
Plan step 6).

The self-tuning loop applied to a fourth trigger source: the tier
audit-sampling lane (:mod:`athenaeum.calibration`, issue athenaeum#438)
already measures, for each reasoning tier, how often a human REVIEWER
overturns the tier's own watched verdict (a T1 reject, a T2 approve —
see :data:`athenaeum.calibration._WATCHED_VERDICT`). A high overturn rate
on T1's reject direction means T1 is being too strict — rejecting pairs a
human would have approved — which is exactly the signal that argues for
WIDENING (lowering) the corresponding auto-apply confidence floor
(:func:`athenaeum.resolutions.resolve_auto_apply_threshold_for`) so fewer
borderline cases need a human at all. This module drafts that proposal on
the SAME drafter/ledger/decision-type rail
:mod:`athenaeum.dimension_proposals` (issue athenaeum#2015) and
:mod:`athenaeum.rule_proposals` (issue athenaeum#905) already built.

**Fully deterministic — no LLM, no client, no prompt.** Every field is
derived mechanically from :func:`athenaeum.calibration.calibration_summary`'s
counts and the configured step size
(:func:`athenaeum.config.resolve_auto_apply_proposals_widen_step`); this
module never asks a model anything.

**Never narrows.** A draft is only emitted when the proposed threshold is
STRICTLY LOWER (more permissive — "wider") than the resolver action's
CURRENT resolved threshold; see :func:`draft_auto_apply_threshold_proposal`.
A never-auto-apply action (:func:`athenaeum.resolutions.
resolve_auto_apply_threshold_for` returning ``None``) is never drafted for
either — there is no floor to widen.

**Proposal-only — approving only widens config, never bypasses in-flight
decisions.** Approving a drafted proposal
(:func:`approve_auto_apply_threshold_proposal`) appends an ``approve``
record to this module's OWN ledger; :func:`athenaeum.calibration.
auto_apply_threshold_ledger_override_for` reads that ledger back as a
new, lower-precedence-than-explicit-config layer inside
:func:`athenaeum.resolutions.resolve_auto_apply_threshold_for`.
``resolutions.py``'s and ``verdict_effects.py``'s auto-apply gates decide
auto-apply AT THE MOMENT a verdict is FIRST produced, never by re-sweeping
``_pending_questions.md``/``_pending_merges.md`` to retroactively flip an
ALREADY-DECIDED ``[x]``/``[ ]`` verdict — so far so simple. One gate does
re-visit the queue, though: :func:`athenaeum.tiers.reresolve_open_questions`
re-verdicts open, PROPOSAL-LESS blocks (ones that never got a verdict at
all — a deterministic fallback, an offline run, a budget-exhausted skip)
on a later pass. For THAT gate, "decides at the moment a verdict is first
produced" means the ledger override (issue athenaeum#2032) is only honored
when the approval predates the block's own raise time — see that
function's ``as_of`` threading and
:func:`athenaeum.calibration.auto_apply_threshold_ledger_override_for`'s
``as_of`` contract for the mechanism. Net effect is the same guarantee
either way: a decision already escalated to (and sitting in)
``_pending_questions.md``/``_pending_merges.md`` before a proposal was even
drafted, let alone approved, is never auto-finalized by a later-widened
threshold it predates. See ``tests/test_auto_apply_proposals.py`` and
``tests/test_tiers_auto_apply_threshold_gating.py`` for the regressions
proving this.

**Id is the (action, current, proposed) triple.** :func:`proposal_item_id`
hashes all three — not the action alone — so rejecting one proposed widen
step does not permanently suppress every future proposal for that action;
a later pass computing a DIFFERENT proposed value gets a fresh id.

**A second drafter, same rail, both directions** (issue athenaeum#2219,
design §8.3 §12.3-adjacent): :func:`draft_attribution_threshold_proposal`
targets the ATTRIBUTION calibration tier's per-question-class thresholds
(:func:`athenaeum.pii_attribution.threshold_for_class`) rather than a
merge-dedupe resolver action, with its own ``action`` ids
(:func:`athenaeum.calibration.attribution_threshold_action_id`, one per
question class) on the SAME ledger. Unlike the merge-dedupe drafter above,
it drafts in EITHER direction: WIDEN (lower the bar) when audited overturns
stay below the class's target error rate
(``1 - librarian.attribution.accuracy_floor``), NARROW (raise the bar) when
they exceed it. Approving either kind of proposal is handled by the SAME
:func:`approve_auto_apply_threshold_proposal` (it only ever reads the
proposal's own ``action``/``proposed_threshold`` back, generic over which
drafter wrote them); :func:`athenaeum.pii_attribution.threshold_for_class`
reads the approved override back through
:func:`athenaeum.calibration.auto_apply_threshold_ledger_override_for`, BELOW
its own explicit-config layer.

Layering: L4 domain/pipeline module, a peer of
:mod:`athenaeum.dimension_proposals` and :mod:`athenaeum.rule_proposals`.
Imports :mod:`athenaeum.calibration` (L3, for
:func:`~athenaeum.calibration.calibration_summary` and the attribution
tier/action-id constants), :mod:`athenaeum.pii_attribution` (L3, for
:func:`~athenaeum.pii_attribution.threshold_for_class` — a downward L4->L3
edge, not an inversion), :mod:`athenaeum.resolutions` (for
:func:`~athenaeum.resolutions.resolve_auto_apply_threshold_for` /
:data:`~athenaeum.resolutions.DEFAULT_AUTO_APPLY_THRESHOLD_PER_ACTION`),
:mod:`athenaeum.config` (L2), and :mod:`athenaeum.storage.filestore` (L3).
:mod:`athenaeum.decisions` imports this module for its mapper; this module
never imports ``decisions`` back, so no cycle.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.calibration import (
    ATTRIBUTION_TIER_NAME,
    attribution_threshold_action_id,
    calibration_summary,
)
from athenaeum.clock import now_iso
from athenaeum.config import (
    resolve_attribution_accuracy_floor,
    resolve_attribution_thresholds,
    resolve_auto_apply_proposals_disagreement_trigger,
    resolve_auto_apply_proposals_widen_step,
)
from athenaeum.ledger_records import kind_ids as _kind_ids
from athenaeum.ledger_records import resolved_ids as _resolved_ids
from athenaeum.pii_attribution import threshold_for_class
from athenaeum.resolutions import resolve_auto_apply_threshold_for
from athenaeum.storage import local as _local_storage

log = logging.getLogger(__name__)

#: Schema version stamped on every ledger record.
AUTO_APPLY_PROPOSALS_LEDGER_VERSION = 1

#: Sidecar filename under ``wiki_root``. Consulted directly (as plain
#: JSONL, not through this module) by :func:`athenaeum.calibration.
#: auto_apply_threshold_ledger_override_for` -- keep the literal in
#: sync if this ever changes.
AUTO_APPLY_PROPOSALS_LEDGER_FILENAME = "_auto_apply_proposals.jsonl"

#: Record kinds. Mirrors :mod:`athenaeum.dimension_proposals` exactly.
PROPOSAL_KIND = "proposal"
APPROVE_KIND = "approve"
REJECT_KIND = "reject"

#: Tiers :func:`athenaeum.calibration.calibration_summary` tracks whose
#: overturn direction argues for WIDENING an auto-apply floor. Only T1
#: (false-reject risk) widens the per-action floor this module targets —
#: see module docstring. T2's watched verdict is "approve" (false-approve
#: risk), the opposite direction: a high T2 overturn rate argues for a
#: NARROWER floor, which this module never drafts (see "Never narrows").
_WIDENING_TIER = "T1"


def _wiki_arg(res: storage.Resolved, wiki_dir: Any) -> Any:
    """What a function that resolved its wiki to *res* hands the next store-taking function
    (athenaeum#3919): the store when *res* names the default wiki, so the call crosses no
    path seam; a surface's root (*wiki_dir*) stays a path, because the store alone would
    drop it."""
    if res.location in (None, storage.DEFAULT_ADAPTER_NAME):
        return res.store
    return wiki_dir


def default_auto_apply_proposals_ledger_path(
    store: storage.StoreArg | None = None,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> Path:
    """Default ledger path: ``<wiki_root>/_auto_apply_proposals.jsonl``."""
    wiki_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root), "wiki_root"
    )
    return Path(wiki_dir) / AUTO_APPLY_PROPOSALS_LEDGER_FILENAME


def proposal_item_id(action: str, current_threshold: float, proposed_threshold: float) -> str:
    """Deterministic id for the ``(action, current, proposed)`` triple.

    Deliberately NOT keyed on ``action`` alone (see module docstring): a
    rejected widen-by-0.05 proposal must not suppress a later, differently
    sized widen proposal for the same action.
    """
    payload = json.dumps(
        {
            "action": action,
            "current_threshold": round(current_threshold, 6),
            "proposed_threshold": round(proposed_threshold, 6),
        },
        sort_keys=True,
    )
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return digest[:16]


def _append_jsonl_line(path: Path, line: str) -> None:
    storage.append_file(path, line.encode("utf-8"))


def read_auto_apply_proposals_ledger(
    store: storage.StoreArg | None = None,
    *,
    ledger_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[dict[str, Any]]:
    """Read every well-formed ledger record, tolerating a torn trailing line.

    Same tolerant-reader contract as
    :func:`athenaeum.dimension_proposals.read_dimension_proposals_ledger`.
    """
    target = (
        ledger_path
        if ledger_path is not None
        else default_auto_apply_proposals_ledger_path(store, wiki_root=wiki_root)
    )
    try:
        raw_bytes = storage.read_file(target)
    except (OSError, _local_storage.LocalRefusal, storage.BackendKeyError):
        return []
    if raw_bytes is None:
        return []
    raw_text = raw_bytes.decode("utf-8")
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def list_pending_auto_apply_threshold_proposals(
    store: storage.StoreArg | None = None,
    *,
    ledger_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[dict[str, Any]]:
    """Drafted auto-apply-threshold proposals awaiting ratification."""
    records = read_auto_apply_proposals_ledger(store, ledger_path=ledger_path, wiki_root=wiki_root)
    resolved = _resolved_ids(records)
    return [
        r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in resolved
    ]


# ---------------------------------------------------------------------------
# Detection + drafting
# ---------------------------------------------------------------------------


def disagreement_rate(
    store: storage.StoreArg | None = None,
    *,
    tier: str = _WIDENING_TIER,
    wiki_root: storage.LegacyWikiRoot = None,
) -> float | None:
    """The reviewed-but-overturned rate for *tier* (default ``"T1"``).

    ``None`` when nothing has been reviewed yet for *tier* — an unreviewed
    sample asserts nothing about accuracy, mirrors
    :func:`athenaeum.calibration.default_acceptance_rubber_stamp_rate`'s
    own ``None``-until-reviewed contract.
    """
    bucket = calibration_summary(store, wiki_root=wiki_root).get(tier)
    if not bucket or bucket.get("reviewed", 0) <= 0:
        return None
    return bucket["overturned"] / bucket["reviewed"]


@dataclass(frozen=True)
class AutoApplyThresholdProposalDraft:
    """One drafted proposal: widen one resolver action's auto-apply floor."""

    id: str
    action: str
    tier: str
    current_threshold: float
    proposed_threshold: float
    step: float
    disagreement_rate_value: float
    trigger: float
    sampled: int
    reviewed: int
    overturned: int

    def to_ledger_record(self, *, now: datetime | None = None) -> dict[str, Any]:
        return {
            "v": AUTO_APPLY_PROPOSALS_LEDGER_VERSION,
            "kind": PROPOSAL_KIND,
            "id": self.id,
            "created_at": now_iso(now),
            "action": self.action,
            "tier": self.tier,
            "current_threshold": self.current_threshold,
            "proposed_threshold": self.proposed_threshold,
            "step": self.step,
            "disagreement_rate": self.disagreement_rate_value,
            "trigger": self.trigger,
            "sampled": self.sampled,
            "reviewed": self.reviewed,
            "overturned": self.overturned,
        }


def draft_auto_apply_threshold_proposal(
    action: str,
    *,
    store: storage.StoreArg | None = None,
    config: dict[str, Any] | None = None,
    tier: str = _WIDENING_TIER,
    wiki_root: storage.LegacyWikiRoot = None,
) -> AutoApplyThresholdProposalDraft | None:
    """Draft one widen proposal for *action*, or ``None`` if not warranted.

    ``None`` when: the tier's disagreement rate is unavailable or below
    :func:`athenaeum.config.resolve_auto_apply_proposals_disagreement_trigger`;
    *action* never auto-applies (:func:`athenaeum.resolutions.
    resolve_auto_apply_threshold_for` returns ``None``); or the computed
    step would not actually widen the floor (clamped to ``0.0`` and
    already at or below it) — see module docstring's "Never narrows".
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_dir = storage.legacy_path(res, "wiki_root")
    wiki = _wiki_arg(res, wiki_dir)
    rate = disagreement_rate(wiki, tier=tier)
    trigger = resolve_auto_apply_proposals_disagreement_trigger(config)
    if rate is None or rate < trigger:
        return None

    current = resolve_auto_apply_threshold_for(config, action, wiki_root=wiki)
    if current is None:
        return None

    step = resolve_auto_apply_proposals_widen_step(config)
    proposed = max(0.0, round(current - step, 6))
    if proposed >= current:
        return None

    bucket = calibration_summary(wiki).get(tier, {})
    item_id = proposal_item_id(action, current, proposed)
    return AutoApplyThresholdProposalDraft(
        id=item_id,
        action=action,
        tier=tier,
        current_threshold=current,
        proposed_threshold=proposed,
        step=step,
        disagreement_rate_value=rate,
        trigger=trigger,
        sampled=bucket.get("sampled", 0),
        reviewed=bucket.get("reviewed", 0),
        overturned=bucket.get("overturned", 0),
    )


@dataclass
class AutoApplyProposalRunSummary:
    """Outcome of one :func:`run_auto_apply_proposal_detection` pass."""

    actions_seen: int = 0
    not_warranted: int = 0
    proposed: int = 0
    skipped_pending: int = 0
    skipped_suppressed: int = 0
    #: Issue athenaeum#2219 (Seer finding A, PR athenaeum#2269): a question
    #: class whose threshold is PINNED by explicit
    #: ``librarian.attribution.thresholds.<class>`` config -- an approved
    #: proposal for it could never take effect (AC5's own precedence: the
    #: explicit-config layer always wins over the ledger override), so
    #: :func:`run_attribution_threshold_proposal_detection` never even drafts
    #: one. Counted SEPARATELY from ``not_warranted`` (no signal yet) so an
    #: operator reading this summary can tell "nothing to propose" apart
    #: from "something to propose, but it would be structurally inert" --
    #: always ``0`` for the merge-dedupe rail
    #: (:func:`run_auto_apply_proposal_detection`), which has no
    #: per-action equivalent of this config layer.
    skipped_pinned_by_config: int = 0
    #: Issue athenaeum#2219: shared with
    #: :func:`run_attribution_threshold_proposal_detection`, whose drafts are
    #: :class:`AttributionThresholdProposalDraft` rather than
    #: :class:`AutoApplyThresholdProposalDraft` -- both carry a ``to_ledger_record``
    #: and an ``id``, which is all this dataclass's own callers need.
    drafts: list[AutoApplyThresholdProposalDraft | AttributionThresholdProposalDraft] = field(
        default_factory=list
    )


def run_auto_apply_proposal_detection(
    actions: list[str],
    *,
    store: storage.StoreArg | None = None,
    config: dict[str, Any] | None = None,
    tier: str = _WIDENING_TIER,
    ledger_path: Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> AutoApplyProposalRunSummary:
    """Detect + draft: for each resolver action in *actions*, draft a widen
    proposal if warranted.

    Idempotent per ``(action, current, proposed)`` id: a pending or
    rejected proposal for the SAME triple is never re-drafted, mirroring
    :func:`athenaeum.dimension_proposals.run_dimension_proposal_drafting`.

    *dry_run* (default ``False``): when true, drafts are computed and
    returned in the summary but NOT appended to the ledger.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_dir = storage.legacy_path(res, "wiki_root")
    wiki = _wiki_arg(res, wiki_dir)
    summary = AutoApplyProposalRunSummary()
    summary.actions_seen = len(actions)
    if not actions:
        return summary

    records = read_auto_apply_proposals_ledger(wiki, ledger_path=ledger_path)
    resolved_ids = _resolved_ids(records)
    rejected_ids = _kind_ids(records, REJECT_KIND)
    pending_ids = {
        str(r.get("id"))
        for r in records
        if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in resolved_ids
    }

    target = (
        ledger_path
        if ledger_path is not None
        else default_auto_apply_proposals_ledger_path(wiki)
    )

    for action in actions:
        draft = draft_auto_apply_threshold_proposal(
            action, store=wiki, config=config, tier=tier
        )
        if draft is None:
            summary.not_warranted += 1
            continue

        if draft.id in rejected_ids:
            summary.skipped_suppressed += 1
            continue
        if draft.id in pending_ids:
            summary.skipped_pending += 1
            continue

        summary.drafts.append(draft)
        if dry_run:
            continue

        _append_jsonl_line(
            target, json.dumps(draft.to_ledger_record(now=now), sort_keys=True) + "\n"
        )
        pending_ids.add(draft.id)
        summary.proposed += 1

    return summary


# ---------------------------------------------------------------------------
# Attribution-threshold drafting, EITHER direction (issue athenaeum#2219,
# design §8.3)
# ---------------------------------------------------------------------------
#
# A second drafter on the SAME ledger/action-triple/approve-reject rail as
# the merge-dedupe one above, targeting
# :func:`athenaeum.pii_attribution.threshold_for_class`'s per-question-class
# threshold instead of :func:`athenaeum.resolutions.
# resolve_auto_apply_threshold_for`'s per-resolver-action one. Unlike that
# drafter, this one proposes in BOTH directions -- see
# :func:`draft_attribution_threshold_proposal`.


def attribution_overturn_rate(
    store: storage.StoreArg,
    question_class: str,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> float | None:
    """The reviewed-but-overturned rate for one attribution *question_class*.

    Reads :func:`athenaeum.calibration.calibration_summary`'s
    ``by_class`` breakdown for :data:`athenaeum.calibration.
    ATTRIBUTION_TIER_NAME`. ``None`` when nothing has been reviewed yet for
    this class — mirrors :func:`disagreement_rate`'s own
    None-until-reviewed contract (an unreviewed sample asserts nothing
    about accuracy).
    """
    bucket = (
        calibration_summary(store, wiki_root=wiki_root)
        .get(ATTRIBUTION_TIER_NAME, {})
        .get("by_class", {})
        .get(question_class)
    )
    if not bucket or bucket.get("reviewed", 0) <= 0:
        return None
    return bucket["overturned"] / bucket["reviewed"]


@dataclass(frozen=True)
class AttributionThresholdProposalDraft:
    """One drafted proposal: widen OR narrow one question class's
    attribution threshold (issue athenaeum#2219)."""

    id: str
    action: str
    question_class: str
    direction: str  # "widen" | "narrow"
    current_threshold: float
    proposed_threshold: float
    step: float
    overturn_rate_value: float
    target_error_rate: float
    sampled: int
    reviewed: int
    overturned: int

    def to_ledger_record(self, *, now: datetime | None = None) -> dict[str, Any]:
        return {
            "v": AUTO_APPLY_PROPOSALS_LEDGER_VERSION,
            "kind": PROPOSAL_KIND,
            "id": self.id,
            "created_at": now_iso(now),
            "action": self.action,
            "tier": ATTRIBUTION_TIER_NAME,
            "question_class": self.question_class,
            "direction": self.direction,
            "current_threshold": self.current_threshold,
            "proposed_threshold": self.proposed_threshold,
            "step": self.step,
            "overturn_rate": self.overturn_rate_value,
            "target_error_rate": self.target_error_rate,
            "sampled": self.sampled,
            "reviewed": self.reviewed,
            "overturned": self.overturned,
        }


def _attribution_threshold_is_pinned_by_config(
    question_class: str, config: dict[str, Any] | None
) -> bool:
    """Whether *question_class* has an explicit
    ``librarian.attribution.thresholds.<class>`` override set (issue
    athenaeum#2219, Seer finding A / PR athenaeum#2269).

    That layer wins UNCONDITIONALLY over any ledger override
    (:func:`athenaeum.pii_attribution.threshold_for_class`'s own
    precedence, AC5), so an approved attribution-threshold proposal for a
    PINNED class could never take effect: ``current`` is this same
    explicit value on every run (the ledger override is never even
    consulted while it is set), so a later run's draft recomputes the
    IDENTICAL ``(action, current, proposed)`` triple -- the same id
    :func:`proposal_item_id` hashes -- as an already-APPROVED one.
    :func:`run_auto_apply_proposal_detection`'s generic suppression only
    tracks PENDING and REJECTED ids (:func:`list_pending_auto_apply_threshold_proposals`
    / ``_kind_ids(..., REJECT_KIND)``), never approved ones, so without
    this guard the SAME proposal re-drafts (and re-appends to the ledger)
    on every single run forever -- confirmed empirically by running the
    real phase twice over one store before this fix landed.
    """
    return resolve_attribution_thresholds(config).get(question_class) is not None


def draft_attribution_threshold_proposal(
    question_class: str,
    *,
    store: storage.StoreArg | None = None,
    config: dict[str, Any] | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> AttributionThresholdProposalDraft | None:
    """Draft one widen-or-narrow proposal for *question_class*, or ``None``.

    ``None`` when: the class's threshold is PINNED by explicit
    ``librarian.attribution.thresholds.<class>`` config
    (:func:`_attribution_threshold_is_pinned_by_config` -- an approved
    proposal could never take effect there, so drafting one would be pure
    noise; :func:`run_attribution_threshold_proposal_detection` counts this
    case SEPARATELY, as ``skipped_pinned_by_config``, rather than folding
    it into ``not_warranted``); the class's overturn rate is unavailable
    (nothing reviewed yet); the class has no current threshold at all
    (:func:`athenaeum.pii_attribution.threshold_for_class` returns
    ``None`` — no valid calibration, so there is no floor to move); the
    overturn rate sits exactly AT the target error rate (no change
    warranted either direction); or the computed step would not actually
    move the floor (clamped to ``[0.0, 1.0]`` and already there).

    Direction (design §8.3): WIDEN (lower the bar, ``current - step``) when
    the overturn rate stays BELOW the class's target error rate (``1 -``
    :func:`athenaeum.config.resolve_attribution_accuracy_floor`\\ ``(config)``);
    NARROW (raise the bar, ``current + step``) when it EXCEEDS that rate.
    Reuses :func:`athenaeum.config.resolve_auto_apply_proposals_widen_step`
    for the step size in both directions — issue athenaeum#2219 adds no
    second step knob; design §8.3 names only the rate/direction logic, not
    a distinct magnitude.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_dir = storage.legacy_path(res, "wiki_root")
    wiki = _wiki_arg(res, wiki_dir)
    if _attribution_threshold_is_pinned_by_config(question_class, config):
        return None
    rate = attribution_overturn_rate(wiki, question_class)
    if rate is None:
        return None
    current = threshold_for_class(question_class, config, store=wiki)
    if current is None:
        return None

    target_error_rate = round(1.0 - resolve_attribution_accuracy_floor(config), 6)
    step = resolve_auto_apply_proposals_widen_step(config)
    if rate < target_error_rate:
        direction = "widen"
        proposed = max(0.0, round(current - step, 6))
        if proposed >= current:
            return None
    elif rate > target_error_rate:
        direction = "narrow"
        proposed = min(1.0, round(current + step, 6))
        if proposed <= current:
            return None
    else:
        return None  # exactly at the target: no change warranted

    bucket = (
        calibration_summary(wiki)
        .get(ATTRIBUTION_TIER_NAME, {})
        .get("by_class", {})
        .get(question_class, {})
    )
    action = attribution_threshold_action_id(question_class)
    item_id = proposal_item_id(action, current, proposed)
    return AttributionThresholdProposalDraft(
        id=item_id,
        action=action,
        question_class=question_class,
        direction=direction,
        current_threshold=current,
        proposed_threshold=proposed,
        step=step,
        overturn_rate_value=rate,
        target_error_rate=target_error_rate,
        sampled=bucket.get("sampled", 0),
        reviewed=bucket.get("reviewed", 0),
        overturned=bucket.get("overturned", 0),
    )


def run_attribution_threshold_proposal_detection(
    question_classes: list[str],
    *,
    store: storage.StoreArg | None = None,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> AutoApplyProposalRunSummary:
    """Detect + draft: for each question class in *question_classes*, draft
    a widen-or-narrow attribution-threshold proposal if warranted.

    Shares :class:`AutoApplyProposalRunSummary` and the SAME
    idempotent-per-id / pending-skip / suppressed-skip logic as
    :func:`run_auto_apply_proposal_detection` — see that function's
    docstring; the only difference is which drafter is called per item.

    **A class PINNED by explicit config is never even handed to the
    drafter** (issue athenaeum#2219, Seer finding A / PR athenaeum#2269):
    the generic pending/rejected suppression above tracks nothing for an
    APPROVED id, so a class whose ``current`` threshold can never move
    (explicit config always wins — AC5) would otherwise re-draft the
    identical ``(action, current, proposed)`` triple, and get re-appended
    to the ledger, on every single run forever — confirmed empirically
    before this guard existed. Counted as ``skipped_pinned_by_config``,
    distinct from ``not_warranted`` (which means "no signal yet", not
    "the signal is structurally unactionable").
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_dir = storage.legacy_path(res, "wiki_root")
    wiki = _wiki_arg(res, wiki_dir)
    summary = AutoApplyProposalRunSummary()
    summary.actions_seen = len(question_classes)
    if not question_classes:
        return summary

    records = read_auto_apply_proposals_ledger(wiki, ledger_path=ledger_path)
    resolved_ids = _resolved_ids(records)
    rejected_ids = _kind_ids(records, REJECT_KIND)
    pending_ids = {
        str(r.get("id"))
        for r in records
        if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in resolved_ids
    }

    target = (
        ledger_path
        if ledger_path is not None
        else default_auto_apply_proposals_ledger_path(wiki)
    )

    for question_class in question_classes:
        if _attribution_threshold_is_pinned_by_config(question_class, config):
            summary.skipped_pinned_by_config += 1
            continue

        draft = draft_attribution_threshold_proposal(
            question_class, store=wiki, config=config
        )
        if draft is None:
            summary.not_warranted += 1
            continue

        if draft.id in rejected_ids:
            summary.skipped_suppressed += 1
            continue
        if draft.id in pending_ids:
            summary.skipped_pending += 1
            continue

        summary.drafts.append(draft)
        if dry_run:
            continue

        _append_jsonl_line(
            target, json.dumps(draft.to_ledger_record(now=now), sort_keys=True) + "\n"
        )
        pending_ids.add(draft.id)
        summary.proposed += 1

    return summary


# ---------------------------------------------------------------------------
# Resolution: approve (widens config only) / reject
# ---------------------------------------------------------------------------


def approve_auto_apply_threshold_proposal(
    store: storage.StoreArg | None = None,
    *,
    proposal_id: str,
    note: str = "",
    ledger_path: Path | None = None,
    now: datetime | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> dict[str, Any]:
    """Approve one pending proposal.

    **Widens config only — never bypasses in-flight decisions** (see
    module docstring). This appends an ``approve`` record carrying the
    proposal's own ``action``/``proposed_threshold``; that record is what
    :func:`athenaeum.calibration.auto_apply_threshold_ledger_override_for`
    reads back as the new floor. It never touches
    ``_pending_questions.md``, ``_pending_merges.md``, or any ALREADY
    DECIDED verdict — those were finalized at the moment the verdict was
    produced, not by a later sweep this ledger could retroactively affect.

    Raises :class:`ValueError` for an unknown or already-resolved
    *proposal_id*.
    """
    records = read_auto_apply_proposals_ledger(store, ledger_path=ledger_path, wiki_root=wiki_root)
    proposal = next(
        (r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) == proposal_id),
        None,
    )
    if proposal is None:
        raise ValueError(f"unknown auto-apply-threshold proposal id: {proposal_id!r}")
    if proposal_id in _resolved_ids(records):
        raise ValueError(f"auto-apply-threshold proposal already resolved: {proposal_id!r}")

    record = {
        "v": AUTO_APPLY_PROPOSALS_LEDGER_VERSION,
        "kind": APPROVE_KIND,
        "id": proposal_id,
        "created_at": now_iso(now),
        "answered_at": now_iso(now),
        "action": proposal.get("action"),
        "proposed_threshold": proposal.get("proposed_threshold"),
        "note": note,
    }
    target = (
        ledger_path
        if ledger_path is not None
        else default_auto_apply_proposals_ledger_path(store, wiki_root=wiki_root)
    )
    _append_jsonl_line(target, json.dumps(record, sort_keys=True) + "\n")
    log.info(
        "athenaeum#2018: approved auto-apply-threshold proposal %s (action=%s -> %s)",
        proposal_id,
        proposal.get("action"),
        proposal.get("proposed_threshold"),
    )
    return record


def reject_auto_apply_threshold_proposal(
    store: storage.StoreArg | None = None,
    *,
    proposal_id: str,
    note: str = "",
    ledger_path: Path | None = None,
    now: datetime | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> dict[str, Any]:
    """Reject one pending proposal: records the rejection, which permanently
    suppresses the underlying ``(action, current, proposed)`` triple.

    Raises :class:`ValueError` for an unknown or already-resolved
    *proposal_id*.
    """
    records = read_auto_apply_proposals_ledger(store, ledger_path=ledger_path, wiki_root=wiki_root)
    proposal = next(
        (r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) == proposal_id),
        None,
    )
    if proposal is None:
        raise ValueError(f"unknown auto-apply-threshold proposal id: {proposal_id!r}")
    if proposal_id in _resolved_ids(records):
        raise ValueError(f"auto-apply-threshold proposal already resolved: {proposal_id!r}")

    record = {
        "v": AUTO_APPLY_PROPOSALS_LEDGER_VERSION,
        "kind": REJECT_KIND,
        "id": proposal_id,
        "created_at": now_iso(now),
        "answered_at": now_iso(now),
        "note": note,
    }
    target = (
        ledger_path
        if ledger_path is not None
        else default_auto_apply_proposals_ledger_path(store, wiki_root=wiki_root)
    )
    _append_jsonl_line(target, json.dumps(record, sort_keys=True) + "\n")
    log.info("athenaeum#2018: rejected auto-apply-threshold proposal %s", proposal_id)
    return record


__all__ = [
    "AUTO_APPLY_PROPOSALS_LEDGER_VERSION",
    "AUTO_APPLY_PROPOSALS_LEDGER_FILENAME",
    "PROPOSAL_KIND",
    "APPROVE_KIND",
    "REJECT_KIND",
    "default_auto_apply_proposals_ledger_path",
    "proposal_item_id",
    "read_auto_apply_proposals_ledger",
    "list_pending_auto_apply_threshold_proposals",
    "disagreement_rate",
    "AutoApplyThresholdProposalDraft",
    "draft_auto_apply_threshold_proposal",
    "AutoApplyProposalRunSummary",
    "run_auto_apply_proposal_detection",
    "attribution_overturn_rate",
    "AttributionThresholdProposalDraft",
    "draft_attribution_threshold_proposal",
    "run_attribution_threshold_proposal_detection",
    "approve_auto_apply_threshold_proposal",
    "reject_auto_apply_threshold_proposal",
]
