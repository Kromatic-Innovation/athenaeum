# SPDX-License-Identifier: Apache-2.0
"""Poll surface for the decision queue: the digest (athenaeum#2529).

Design athenaeum#2489 section 3. :func:`queue_digest` answers "what needs the
operator right now?" in one small, host-agnostic dict, so every surface (CLI,
MCP, a hook) reads the same thing and a host can notify only when
``digest_id`` changes.

What it is and is not:

* **No model, no framing.** The queue is read through
  :func:`athenaeum.decisions.collect_unframed_decisions` (the pre-framing half
  of the unified read) and ranked with deterministic arithmetic. It never
  calls :func:`athenaeum.decision_framing.frame_decision`; the persisted
  presentation store is only consulted to say whether an offered item already
  has stored framing (``framed``).
* **Actionable = ``state: pending`` AND ``answerable``.** Held items are
  counted in ``held_total`` and never offered. Items no applier can take
  (``retraction``, ``quarantine``, ...) are counted in ``pending_total`` /
  ``by_type`` and ``unanswerable_total`` and never offered.
* **Items that still need thought come first.** An item with no triage
  recommendation, or a low-confidence one, ranks ahead of one with a medium or
  high one, whatever their priority scores (athenaeum#4155).
* **Caps limit what is offered, never what may be answered.** Per-type caps
  come from ``decisions.surface_caps`` (see
  :func:`athenaeum.decision_settings.resolve_decisions_surface_caps`). Nothing in this
  module touches the answer path.
* **``surfaced_today`` is the type's answered-today count.** There is no
  surfacing ledger: the budget ledger records answers only, and a digest
  that wrote one on every poll would let a second host's poll spend the
  first host's cap and would make the digest impure. So a cap reads as "this
  many of this type per day get through the operator's attention": once the
  day's answers reach the cap, no more of that type are offered until the
  next UTC day. ``remaining = max(0, cap - surfaced_today)``.
* **``digest_id`` hashes the actionable set only** (each offered item's id
  and state digest), never ``generated_at`` or ages, so it changes iff the
  offered set changes.
* **``backlog`` carries non-decision backlog counts.** ``backlog.page_recompile``
  is the number of oversized pages awaiting a recompile plan (the same figure
  ``athenaeum status`` reports as the recompile backlog). Pages already
  awaiting approval are decision items and appear in ``by_type`` instead.
* **``by_routing`` is type-level.** Routing is read from the per-type table;
  an item that framing would reclassify as ``scheduled-review`` because its
  context overflows the per-item cap is only reclassified once framed.

Layering: L4 domain module. Imports :mod:`athenaeum.decisions`,
:mod:`athenaeum.decision_framing`, :mod:`athenaeum.decision_budget` and
:mod:`athenaeum.decision_presentations` (all L4) plus :mod:`athenaeum.decision_settings`.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from athenaeum import storage
from athenaeum.answers_closed import recent
from athenaeum.clock import now_iso
from athenaeum.decision_budget import read_decision_budget_events
from athenaeum.decision_framing import (
    ROUTING_CLASSES,
    STATE_HELD,
    STATE_PENDING,
    answerable_as,
    counted,
    framing_type,
    is_opt_out,
    priority_for,
    reversibility_for,
    routing_for,
    split_answerable,
    state_digest_for,
)
from athenaeum.decision_presentations import load_presentations
from athenaeum.decision_settings import (
    resolve_decisions_digest_batch_size,
    resolve_decisions_max_sources_per_merge,
    resolve_decisions_surface_caps,
)
from athenaeum.decisions import (
    QueueView,
    age_days,
    collect_unframed_decisions,
    presentations_shown,
    stored_framing,
)
from athenaeum.queue_access import RULE_PROPOSAL
from athenaeum.triage_recommendations import CONFIDENCE_HIGH, CONFIDENCE_MEDIUM

log = logging.getLogger(__name__)

#: ``contract_version`` of the digest (design athenaeum#2489 section 3).
DIGEST_CONTRACT_VERSION = 1


def _budget_key(decision_type: str) -> str:
    """Type a budget-ledger event and a queue item share.

    The ledger records the applier's type (a confirmation is answered as a
    ``question``), so both sides are normalised through
    :func:`athenaeum.decision_framing.answerable_as`.
    """
    return answerable_as(decision_type) or decision_type


def _answered_today(
    store: storage.StorageFacade,
    today: str,
    *,
    location: str | None = None,
    left_out: Callable[[dict[str, Any]], bool] | None = None,
) -> Counter[str]:
    counts: Counter[str] = Counter()
    for event in read_decision_budget_events(store, location=location):
        answered_at = event.get("answered_at")
        if isinstance(answered_at, str) and answered_at[:10] == today:
            named = {"type": event.get("decision_type"), "id": event.get("decision_id")}
            if left_out is not None and left_out(named):
                continue
            counts[_budget_key(str(event.get("decision_type") or ""))] += 1
    return counts


def _is_remote_rule(item: dict[str, Any]) -> bool:
    """Whether *item* is a capture rule that somebody proposed over HTTP."""
    payload = item.get("payload")
    return (
        item.get("type") == RULE_PROPOSAL
        and isinstance(payload, dict)
        and payload.get("transport") == "http"
    )


def _page_recompile_backlog(
    store: storage.StorageFacade, config: dict[str, Any] | None, location: str | None
) -> int | None:
    try:
        from athenaeum.page_recompile import find_recompile_candidates

        scan = find_recompile_candidates(store, config, location=location)
        return len(scan.candidates)
    except Exception as exc:  # noqa: BLE001 - a digest must not fail on a backlog count
        log.warning("decision digest: page-recompile backlog unavailable: %s", exc)
        return None


def held_notice(held_total: int) -> str:
    """One line saying held answers wait for a correction; ``""`` for none."""
    if not held_total:
        return ""
    noun = "answer needs" if held_total == 1 else "answers need"
    return f"{held_total} held {noun} a correction (`athenaeum decisions list`)"


def _headline(
    actionable: list[dict[str, Any]], held_total: int = 0, not_offered: int = 0
) -> str:
    # athenaeum#4239: an item left out of the daily ones is never left out quietly.
    left_out = f"{not_offered} not offered (see `decisions list`)" if not_offered else ""
    notes = [note for note in (held_notice(held_total), left_out) if note]
    if not actionable:
        if not held_total:
            notes.insert(0, "No decisions need you")
        return "; ".join(notes)
    counts = Counter(str(item["type"]) for item in actionable)
    parts = [
        counted(t, n) for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    total = len(actionable)
    noun = "decision needs" if total == 1 else "decisions need"
    return "; ".join([f"{total} {noun} you — {', '.join(parts)}", *notes])


def _with_closed(headline: str, closed: int) -> str:
    """*headline*, saying how many answers were closed unapplied (athenaeum#4242)."""
    if not closed:
        return headline
    noun = "answer" if closed == 1 else "answers"
    return f"{headline}; {closed} {noun} could not be applied"


def queue_digest(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
    location: str | None = None,
    view: QueueView | None = None,
    shown_as: Callable[[Any], Any] | None = None,
    shows_rule: Callable[[str], bool] | None = None,
    left_out: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """The decision-queue digest.

    *view* is the caller of the server the digest is for
    (:func:`athenaeum.decisions.collect_unframed_decisions`). One who may not read every
    page is told of the items they are shown and nothing else: no answer counts and no
    page backlog, which are about all pages. *shown_as* is what an item is to a remote
    caller, so ``digest_id`` is made from what they see. An item, an answer and a closed
    answer that *left_out* is true for is in no field. *shows_rule* says which questions
    about withheld values a caller without sensitive reads is told of.

    ``config`` is the loaded ``athenaeum.yaml`` mapping (caps, batch size,
    recompile thresholds); ``None`` uses the built-in defaults. ``now`` is
    injectable for tests. See the module docstring for the semantics of each
    field. ``location`` names a surface wiki of ``store`` (``None`` is its own wiki).
    """
    when = now or datetime.now(timezone.utc)
    # Ages count local days, as ``decisions count`` does; the daily budget is by UTC day.
    today = when.astimezone().date()
    budget_day = when.astimezone(timezone.utc).date()
    caps = resolve_decisions_surface_caps(config)
    batch_size = resolve_decisions_digest_batch_size(config)

    stats: dict[str, Any] = {}
    items = collect_unframed_decisions(
        store,
        include_held=True,
        stats=stats,
        location=location,
        max_sources_per_merge=resolve_decisions_max_sources_per_merge(config),
        view=view,
        shown_as=shown_as,
        shows_rule=shows_rule,
        left_out=left_out,
    )
    narrowed = view is not None and not view.reads_everything
    stored = {} if narrowed else load_presentations(store, location=location)
    known_as_shown = (
        presentations_shown(
            store,
            stored,
            shown_as,
            location=location,
            max_sources_per_merge=resolve_decisions_max_sources_per_merge(config),
        )
        if shown_as is not None
        else {}
    )

    def framing_of(item: dict[str, Any]) -> dict[str, Any] | None:
        if shown_as is not None:
            return known_as_shown.get(str(item.get("id")))
        return stored_framing(stored, item)

    pending: list[dict[str, Any]] = []
    held_total = 0
    for item in items:
        state = item.get("state") or STATE_PENDING
        if state == STATE_HELD:
            held_total += 1
        elif state == STATE_PENDING:
            pending.append(item)

    by_type: Counter[str] = Counter(str(i.get("type") or "") for i in pending)
    by_routing: dict[str, int] = {r: 0 for r in ROUTING_CLASSES}
    for item in pending:
        route = routing_for(framing_type(item))
        by_routing[route] = by_routing.get(route, 0) + 1
    answerable, unanswerable = split_answerable(pending)
    unanswerable_total = len(unanswerable)
    not_offered_total = sum(1 for item in answerable if item.get("not_offered"))

    all_ages = (age_days(str(i.get("created_at") or ""), today=today) for i in pending)
    ages = [a for a in all_ages if a is not None]

    answered: Counter[str] = (
        Counter()
        if narrowed
        else _answered_today(
            store, budget_day.isoformat(), location=location, left_out=left_out
        )
    )
    per_type_daily = {
        t: {
            "cap": cap,
            "surfaced_today": answered[_budget_key(t)],
            "remaining": max(0, cap - answered[_budget_key(t)]),
        }
        for t, cap in sorted(caps.items())
    }

    requests = [item for item in pending if is_opt_out(item)]
    first_request = min(
        requests, key=lambda d: (str(d.get("created_at") or ""), str(d.get("id"))), default=None
    )
    ranked: list[tuple[bool, float, str, str, dict[str, Any], dict[str, Any]]] = []
    for item in pending:
        dtype = str(item.get("type") or "")
        # athenaeum#4239: listed, but never one of the few offered.
        if answerable_as(dtype) is None or item.get("not_offered"):
            continue
        prio = priority_for(
            item,
            routing=routing_for(framing_type(item)),
            today=today,
            urgent=item is first_request,
        )
        created = str(item.get("created_at") or "")
        presentation = framing_of(item)
        recommendation = (presentation or {}).get("recommendation")
        confident = isinstance(recommendation, dict) and recommendation.get("confidence") in (
            CONFIDENCE_HIGH,
            CONFIDENCE_MEDIUM,
        )
        ranked.append((confident, -prio["score"], created, str(item.get("id")), item, prio))
    ranked.sort(key=lambda r: r[:4])

    remaining = {t: v["remaining"] for t, v in per_type_daily.items()}
    remote_rule_offered = False
    actionable: list[dict[str, Any]] = []
    digest_basis: list[list[str]] = []
    for _confident, _neg, _created, _iid, item, prio in ranked:
        if len(actionable) >= batch_size:
            break
        dtype = str(item.get("type") or "")
        if _is_remote_rule(item):
            if remote_rule_offered:
                continue  # one a digest, so that they leave room for the other items
            remote_rule_offered = True
        if dtype in remaining:
            if remaining[dtype] <= 0:
                continue
            remaining[dtype] -= 1
        digest = state_digest_for(item)
        digest_basis.append([str(item.get("id")), digest])
        actionable.append(
            {
                "id": item.get("id"),
                "type": dtype,
                "summary": item.get("summary"),
                "age_days": age_days(str(item.get("created_at") or ""), today=today),
                "reversibility": reversibility_for(framing_type(item)),
                "priority": prio,
                "framed": framing_of(item) is not None,
            }
        )

    digest_id = "sha256:" + hashlib.sha256(
        json.dumps(sorted(digest_basis), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    closed = recent(stats.get("not_applied", []), now=when)
    if left_out is not None:
        closed = [c for c in closed if not left_out({"type": "question", "id": c.get("id")})]
    if shown_as is not None:
        closed = shown_as(closed)

    backlog: dict[str, int] = {}
    count = None if narrowed else _page_recompile_backlog(store, config, location)
    if count is not None:
        backlog["page_recompile"] = count

    return {
        "contract_version": DIGEST_CONTRACT_VERSION,
        "digest_id": digest_id,
        "generated_at": now_iso(when),
        "pending_total": len(pending),
        "held_total": held_total,
        "hidden_total": stats.get("hidden_total", 0),
        "unanswerable_total": unanswerable_total,
        "not_offered_total": not_offered_total,
        "by_type": dict(sorted(by_type.items())),
        "by_routing": by_routing,
        "backlog": backlog,
        "budget": {"per_type_daily": per_type_daily, "answered_today": sum(answered.values())},
        "actionable_now": actionable,
        "oldest_age_days": max(ages) if ages else 0,
        "headline": _with_closed(
            _headline(actionable, held_total, not_offered_total), len(closed)
        ),
        "not_applied": closed,
    }


__all__ = ["DIGEST_CONTRACT_VERSION", "queue_digest"]
