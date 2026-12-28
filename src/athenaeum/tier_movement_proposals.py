# SPDX-License-Identifier: Apache-2.0
"""Tier-movement proposal drafter (issue athenaeum#2019, athenaeum#719 Plan step 6).

The self-tuning loop applied to a usage-metric threshold: when
:func:`athenaeum.usage_report.compute_usage_report` shows a claim pushed at
least ``pushed_min`` times while being referenced at most ``referenced_max``
times in the trailing ``window_days`` window, this module drafts a queue
item a human ratifies — never an automatic mutation.

**Advisory only — there is no tier left to move a claim into.**
athenaeum#1514 retired the ``memory_tier`` vocabulary (``hot``/``warm``/``cold``/
``refused``) and the promote-on-use sweep that moved claims between them;
``athenaeum.memory_tiers`` no longer exists (see ``CHANGELOG.md``'s
"Removed" entry for that issue). ``cold``/``refused`` survive as the
unrelated, already-enforced ``storage.is_embedded`` and
:mod:`athenaeum.never_ingest` mechanisms, neither of which this module
touches. A drafted proposal here therefore carries
:data:`PROPOSED_ACTION_ADVISORY_REVIEW` — a flag that a human should look at
this claim's usage pattern — and NOTHING ELSE; there is no executor, and
approving one today only records the human's call, exactly like
``dimension-proposal``'s pre-ratification-child state
(:mod:`athenaeum.dimension_proposals`). **No ledger record this module
writes may ever carry the retired ``hot``/``warm``/``cold``/``refused``
tokens** — see ``tests/test_tier_movement_proposals.py``'s
``test_ledger_record_never_carries_retired_tier_vocabulary`` for the
regression this encodes.

**`tiers.py` holds nothing for this trigger.** That module is the intake
pipeline's tier1-tier4 classify/escalate machinery (name collision with the
retired retrieval-cost tier vocabulary, unrelated concepts) and has no usage
metrics at all. :func:`athenaeum.usage_report.compute_usage_report` — the
ONE documented interface for this signal (see that module's own "interface
athenaeum#718 consumes" note, which this module obeys identically, and
:mod:`athenaeum.audit_queue`'s re-audit queue, the only other live
consumer) — is this drafter's entire trigger source.

**Deterministic — no LLM, no client.** Every field of a drafted proposal is
read straight off a :class:`~athenaeum.usage_report.ClaimUsage` plus the
static action constant; mirrors :mod:`athenaeum.dimension_proposals`'s own
"fully deterministic" posture.

**A report, not a queue item (athenaeum#4238).** Nothing can answer these
advisories yet, so the drafter writes them to ``wiki/_tier_movement_report.json``,
a snapshot rewritten on every pass with at most one row per claim. Proposals an
earlier release appended to ``wiki/_tier_movement_proposals.jsonl`` are marked
withdrawn by :func:`withdraw_unanswerable_tier_movement_proposals`; while the
type has no answer path :mod:`athenaeum.decisions` lists none of them. Nothing
here ever mutates a claim's storage state.

Layering: L4 domain/pipeline module, a peer of
:mod:`athenaeum.dimension_proposals`. Imports :mod:`athenaeum.usage_report`
(L3) and :mod:`athenaeum.storage.filestore` (L3, for the shared durable-append/now_iso
primitives); :mod:`athenaeum.corrections_settings` is imported function-locally in
:func:`run_tier_movement_proposal_drafting` only, mirroring
:mod:`athenaeum.dimension_proposals`'s module-level import of the same
config resolver (no cycle risk either way, but keeping the import local here
matches this module's own test fixtures, which construct drafts directly
without ever needing config).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.decision_framing import answerable_as
from athenaeum.ledger_records import kind_ids as _kind_ids
from athenaeum.ledger_records import resolved_ids as _resolved_ids
from athenaeum.storage import local as _local_storage
from athenaeum.usage_report import ClaimUsage, compute_usage_report

if TYPE_CHECKING:  # pragma: no cover - typing only
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Schema version stamped on every ledger record.
TIER_MOVEMENT_PROPOSALS_LEDGER_VERSION = 1

#: Sidecar filename under ``wiki_root``, alongside ``_dimension_proposals.jsonl``.
TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME = "_tier_movement_proposals.jsonl"

#: The report of the latest pass, under ``wiki_root`` (athenaeum#4238).
TIER_MOVEMENT_REPORT_FILENAME = "_tier_movement_report.json"

#: The queue item type these proposals would be listed as.
TIER_MOVEMENT_ITEM_TYPE = "tier-movement-proposal"

#: Record kinds. Only ``withdraw`` is still written by this module.
PROPOSAL_KIND = "proposal"
APPROVE_KIND = "approve"
REJECT_KIND = "reject"
WITHDRAW_KIND = "withdraw"

#: Why a pending proposal is withdrawn.
WITHDRAW_REASON = (
    "nothing can answer a tier-movement proposal yet; it is reported in "
    f"{TIER_MOVEMENT_REPORT_FILENAME} instead"
)

#: The one action this drafter may ever propose. See module docstring —
#: NEVER a retired tier-vocabulary token.
PROPOSED_ACTION_ADVISORY_REVIEW = "advisory-review"

#: Retired vocabulary (athenaeum#1514) that must never appear in a record this
#: module writes. Checked by this module's own regression test.
_RETIRED_TIER_TOKENS: frozenset[str] = frozenset({"hot", "warm", "cold", "refused"})


def default_tier_movement_proposals_ledger_path(
    store: StorageFacade, *, location: str | None = None
) -> Path:
    """Default ledger path: ``<store's wiki>/_tier_movement_proposals.jsonl``."""
    return store.directory("wiki", location=location) / TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME


def proposal_item_id(usage: ClaimUsage, *, window_days: int) -> str:
    """Deterministic id for one ``(claim id, usage snapshot, window)`` triple.

    NOT per-event — mirrors :func:`athenaeum.dimension_proposals.proposal_item_id`:
    a re-drafted proposal for the SAME claim with the SAME usage counts and
    window is the same id, so a rejected one stays suppressed by
    set-membership alone.
    """
    payload = json.dumps(
        {
            "id": usage.id,
            "pushed_count": usage.pushed_count,
            "referenced_count": usage.referenced_count,
            "window_days": window_days,
        },
        sort_keys=True,
    )
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return digest[:16]


def _append_jsonl_line(path: Path, line: str) -> None:
    storage.append_file(path, line.encode("utf-8"), whole_lines=True)


def read_tier_movement_proposals_ledger(
    store: StorageFacade,
    *,
    ledger_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Read every well-formed ledger record, tolerating a torn trailing line."""
    target = (
        ledger_path
        if ledger_path is not None
        else default_tier_movement_proposals_ledger_path(store)
    )
    try:
        raw_bytes = storage.read_file(target)
    except (OSError, _local_storage.LocalRefusal, storage.BackendKeyError):
        return []
    if raw_bytes is None:
        return []
    # One bad byte spoils its own line, not the ledger.
    raw_text = raw_bytes.decode("utf-8", errors="replace")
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


def list_pending_tier_movement_proposals(
    store: StorageFacade,
    *,
    ledger_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Drafted tier-movement proposals awaiting ratification."""
    records = read_tier_movement_proposals_ledger(store, ledger_path=ledger_path)
    closed = _resolved_ids(records) | _kind_ids(records, WITHDRAW_KIND)
    return [
        r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in closed
    ]


def withdraw_unanswerable_tier_movement_proposals(
    *,
    store: StorageFacade,
    ledger_path: Path | None = None,
    location: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """Mark every pending proposal withdrawn; return how many (athenaeum#4238).

    One append for the whole batch, one record per id, and nothing on a second
    pass. Does nothing once the type has an answer path. *dry_run* counts only.
    """
    if answerable_as(TIER_MOVEMENT_ITEM_TYPE) is not None:
        return 0
    target = (
        ledger_path
        if ledger_path is not None
        else default_tier_movement_proposals_ledger_path(store, location=location)
    )
    ids = list(
        dict.fromkeys(
            str(r.get("id"))
            for r in list_pending_tier_movement_proposals(store, ledger_path=target)
        )
    )
    if ids and not dry_run:
        stamp = now_iso(now)
        _append_jsonl_line(
            target,
            "".join(
                json.dumps(
                    {
                        "v": TIER_MOVEMENT_PROPOSALS_LEDGER_VERSION,
                        "kind": WITHDRAW_KIND,
                        "id": item_id,
                        "created_at": stamp,
                        "reason": WITHDRAW_REASON,
                    },
                    sort_keys=True,
                )
                + "\n"
                for item_id in ids
            ),
        )
    return len(ids)


def _reported_rows(wiki_dir: Path) -> list[dict[str, Any]] | None:
    """The claim rows of the previous report; ``None`` when there is none to read."""
    try:
        raw = storage.read_file(wiki_dir / TIER_MOVEMENT_REPORT_FILENAME)
        rows = json.loads(raw.decode("utf-8"))["claims"] if raw is not None else None
        return None if rows is None else [{**row, "claim_id": str(row["claim_id"])} for row in rows]
    except (storage.AccessDenied, _local_storage.LocalRefusal, storage.BackendKeyError):
        raise
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _claims_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*rows* without the time each was drafted, to tell whether they changed."""
    return [{k: v for k, v in row.items() if k != "created_at"} for row in rows]


@dataclass(frozen=True)
class TierMovementProposalDraft:
    """One drafted proposal: a claim's usage snapshot + the advisory action."""

    id: str
    claim_id: str
    pushed_count: int
    referenced_count: int
    window_days: int
    pushed_min: int
    referenced_max: int
    proposed_action: str
    rationale: str

    def to_ledger_record(self, *, now: datetime | None = None) -> dict[str, Any]:
        return {
            "v": TIER_MOVEMENT_PROPOSALS_LEDGER_VERSION,
            "kind": PROPOSAL_KIND,
            "id": self.id,
            "created_at": now_iso(now),
            "claim_id": self.claim_id,
            "pushed_count": self.pushed_count,
            "referenced_count": self.referenced_count,
            "window_days": self.window_days,
            "pushed_min": self.pushed_min,
            "referenced_max": self.referenced_max,
            "proposed_action": self.proposed_action,
            "rationale": self.rationale,
        }


def draft_tier_movement_proposal(
    usage: ClaimUsage,
    *,
    window_days: int,
    pushed_min: int,
    referenced_max: int,
) -> TierMovementProposalDraft:
    """Draft one advisory proposal out of *usage*'s crossed threshold.

    Deterministic — every field is derived from *usage* and the static
    defaults below; no LLM call, no client, no randomness. See module
    docstring for why :data:`PROPOSED_ACTION_ADVISORY_REVIEW` is the only
    action this ever proposes.
    """
    item_id = proposal_item_id(usage, window_days=window_days)
    rationale = (
        f"Pushed {usage.pushed_count} time(s) but referenced "
        f"{usage.referenced_count} time(s) in the trailing {window_days}d "
        f"window (threshold: pushed >= {pushed_min}, referenced <= "
        f"{referenced_max}). No automatic tier exists to move this claim "
        f"into (athenaeum#1514 retired the memory-tier vocabulary and its "
        f"promote-on-use sweep) -- this is a human review flag only."
    )
    return TierMovementProposalDraft(
        id=item_id,
        claim_id=usage.id,
        pushed_count=usage.pushed_count,
        referenced_count=usage.referenced_count,
        window_days=window_days,
        pushed_min=pushed_min,
        referenced_max=referenced_max,
        proposed_action=PROPOSED_ACTION_ADVISORY_REVIEW,
        rationale=rationale,
    )


@dataclass
class TierMovementProposalRunSummary:
    """Outcome of one :func:`run_tier_movement_proposal_drafting` pass."""

    candidates_seen: int = 0
    proposed: int = 0
    skipped_pending: int = 0
    skipped_suppressed: int = 0
    skipped_below_threshold: int = 0
    drafts: list[TierMovementProposalDraft] = field(default_factory=list)


def run_tier_movement_proposal_drafting(
    *,
    store: StorageFacade,
    cache_dir: Path | None = None,
    config: dict[str, Any] | None = None,
    usages: dict[str, ClaimUsage] | None = None,
    ledger_path: Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    location: str | None = None,
) -> TierMovementProposalRunSummary:
    """Detect + draft: usage records crossing the configured threshold ->
    the report of this pass (athenaeum#4238).

    Gated by :func:`athenaeum.corrections_settings.resolve_tier_movement_proposals_enabled`
    (default OFF, per athenaeum#719's DoD: a self-tuning trigger lands dark
    behind a documented config key until the operator opts in). Returns an
    empty summary, doing no I/O at all, when the key is off.

    *usages*, optional: a pre-computed ``{id: ClaimUsage}`` map (mainly for
    tests). ``None`` (the default) computes it via
    :func:`athenaeum.usage_report.compute_usage_report` over the resolved
    window — the ONE sanctioned read of the push-metrics ledgers (see module
    docstring).

    The report is written whole, and only when its claims changed, so a claim
    has at most one row and one that no longer crosses the threshold drops out.
    ``proposed`` counts claims the previous report did not have, ``skipped_pending`` those it did. A
    rejected (claim, usage snapshot, window) triple is left out.

    *dry_run* (default ``False``): drafts are computed and returned in the
    summary but the report is NOT written.

    *location*: the surface whose wiki the run drafts for (``None``: the store's
    default wiki). A surface keeps its ledger and report at its own root.
    """
    wiki_dir = store.directory("wiki", location=location)
    from athenaeum.corrections_settings import (
        resolve_tier_movement_proposals_enabled,
        resolve_tier_movement_pushed_min,
        resolve_tier_movement_referenced_max,
        resolve_tier_movement_window_days,
    )

    summary = TierMovementProposalRunSummary()
    if not resolve_tier_movement_proposals_enabled(config):
        return summary

    window_days = resolve_tier_movement_window_days(config)
    pushed_min = resolve_tier_movement_pushed_min(config)
    referenced_max = resolve_tier_movement_referenced_max(config)

    if usages is None:
        reference_now = now or datetime.now(timezone.utc)
        since = reference_now - timedelta(days=window_days)
        usages = compute_usage_report(cache_dir=cache_dir, since=since, store=store)

    target = (
        ledger_path
        if ledger_path is not None
        else wiki_dir / TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME
    )
    records = read_tier_movement_proposals_ledger(store, ledger_path=target)
    rejected_ids = _kind_ids(records, REJECT_KIND)
    previous = _reported_rows(wiki_dir)
    reported = {row["claim_id"] for row in previous or []}

    for usage in usages.values():
        summary.candidates_seen += 1
        if usage.pushed_count < pushed_min or usage.referenced_count > referenced_max:
            summary.skipped_below_threshold += 1
            continue

        if proposal_item_id(usage, window_days=window_days) in rejected_ids:
            summary.skipped_suppressed += 1
            continue

        draft = draft_tier_movement_proposal(
            usage,
            window_days=window_days,
            pushed_min=pushed_min,
            referenced_max=referenced_max,
        )
        summary.drafts.append(draft)

        if draft.claim_id in reported:
            summary.skipped_pending += 1
        elif not dry_run:
            summary.proposed += 1

    if not dry_run:
        ordered = sorted(summary.drafts, key=lambda d: d.claim_id)
        rows = [d.to_ledger_record(now=now) for d in ordered]
        # The file is committed to git: an unchanged report is left alone.
        if previous is not None and _claims_of(previous) == _claims_of(rows):
            return summary
        report = {"generated_at": now_iso(now), "claims": rows}
        storage.dir_view(wiki_dir).files.put(
            TIER_MOVEMENT_REPORT_FILENAME,
            (json.dumps(report, indent=1, sort_keys=True) + "\n").encode("utf-8"),
        )

    return summary


__all__ = [
    "TIER_MOVEMENT_PROPOSALS_LEDGER_VERSION",
    "TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME",
    "TIER_MOVEMENT_REPORT_FILENAME",
    "TIER_MOVEMENT_ITEM_TYPE",
    "PROPOSAL_KIND",
    "APPROVE_KIND",
    "REJECT_KIND",
    "WITHDRAW_KIND",
    "WITHDRAW_REASON",
    "PROPOSED_ACTION_ADVISORY_REVIEW",
    "default_tier_movement_proposals_ledger_path",
    "proposal_item_id",
    "read_tier_movement_proposals_ledger",
    "list_pending_tier_movement_proposals",
    "withdraw_unanswerable_tier_movement_proposals",
    "TierMovementProposalDraft",
    "draft_tier_movement_proposal",
    "TierMovementProposalRunSummary",
    "run_tier_movement_proposal_drafting",
]
