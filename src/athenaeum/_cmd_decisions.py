# SPDX-License-Identifier: Apache-2.0
"""``athenaeum decisions {list,next,count}`` — the one "human decisions needed" list.

Unifies pending **questions** (contradiction detector) and pending **merges**
(resolver proposals) into a single queue (issue athenaeum#401). Each item is tagged
``type: "question" | "merge"`` and shares the common fields ``id``,
``created_at``, ``summary`` (a one-line, answerable question) and
``confidence`` (present for merges, ``null`` for questions), plus a
type-specific ``payload``.

The human doesn't think in "questions vs merges" — both are "athenaeum needs
me to decide something." One queue means one place to look, one age metric,
one briefing section, and no second surface to forget to build next time a
decision type is added.

Three modes mirror ``questions`` / ``merges``:

- ``list``   all pending decisions, oldest first, held answers last (optionally ``--limit``,
               ``--with-proposal``, ``--json``)
- ``next``   the OLDEST pending decision (one block)
- ``count``  ``N decisions pending (Q questions, M merges; oldest Xd)``

A fourth item type, ``confirmation`` (issue athenaeum#1290), is included in
all three above — an agent-raiseable "implemented X without Y, confirm?"
flag. ``raise-confirmation`` is the CLI's WRITE path for it (mirroring the
MCP ``raise_decision`` tool's ``kind="confirmation"``); resolving one is
still ``resolve_question`` (MCP) since storage-wise it is a block in
``_pending_questions.md`` like any other question.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, TextIO

from athenaeum import queue_file
from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_unusable_config,
    _resolve_knowledge_root,
    _resolve_wiki_root,
)
from athenaeum._cmd_merges import (
    _add_propose_fold_subparser,
    _add_provenance_subparser,
    _add_recompare_subparser,
    _add_revalidate_subparser,
    _add_revoke_merge_rejection_subparser,
    _add_scrub_pii_subparser,
    _add_unfold_subparser,
    _cmd_propose_fold,
    _cmd_provenance,
    _cmd_recompare,
    _cmd_revalidate,
    _cmd_revoke_merge_rejection,
    _cmd_scrub_pii,
    _cmd_unfold,
)
from athenaeum.answers import parse_pending_questions_text
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.decision_digest import held_notice
from athenaeum.decision_framing import (
    NOT_PRIVATE_VERDICT,
    PRIVACY_CONFLICT_TYPES,
    PRIVACY_VALUE_CONFLICT_TYPE,
    STATE_HELD,
    counted,
    read_privacy_verdict,
    split_answerable,
)
from athenaeum.decision_settings import (
    resolve_decisions_max_item_context_tokens,
    resolve_decisions_max_sources_per_merge,
)
from athenaeum.decisions import age_days, list_pending_decisions
from athenaeum.queue_privacy import raise_question
from athenaeum.storage import StorageFacade, facade_for, load_config, records_root_for_read
from athenaeum.triage_recommendations import printable

#: ``--shown-fingerprint`` for the item as it is now.
_AS_IT_IS_NOW = "current"


def _show_what_is_answered(
    store: StorageFacade, config: dict, item: dict, out: TextIO
) -> None:
    """Print the question an answer to ``current`` is about, with its values now."""
    from athenaeum.privacy_questions import asked_count

    queue = queue_file.read_from(store.queue, "_pending_questions.md") or ""
    question = next(q for q in parse_pending_questions_text(queue) if q.id == item["id"])
    print(f"question: {item['summary']}", file=out)
    print(f"values now: {asked_count(store, config, question)}", file=out)
    print("".join(f"{line}\n" for line in _value_lines(item)), end="", file=out)


def _value_lines(item: dict) -> list[str]:
    """The withheld values of a question, each with a model's view of it."""
    views = item.get("model_views", {})
    lines = []
    for value in item.get("withheld_values", ()):
        lines.append(f"  value: {' '.join(value.split())}")
        if value in views:
            lines.append(f"    {views[value]}")
    return lines


def _for_terminal(text: str) -> str:
    """*text* with a space for every control or format character: a queue item holds text
    that others wrote, and a terminal acts on such characters."""
    return "".join(
        c if c == "\n" or unicodedata.category(c)[0] != "C" and c not in "\u2028\u2029" else " "
        for c in text
    )


#: In front of each further line of a text somebody wrote, and of no line of ours.
_THEIRS = "    | "


def _their_lines(text: str) -> list[str]:
    """The lines of *text*, which somebody wrote, so that none looks like one of ours."""
    return [f"{_THEIRS}{line}" for line in _for_terminal(text).split("\n")]


def _entries(lines: list[str]) -> str:
    """*lines* as printed: one with a line break in it holds a text somebody wrote."""
    return "\n".join(_for_terminal(line).replace("\n", f"\n{_THEIRS}") for line in lines)


def _format_block(decision: dict) -> str:
    """Human-readable rendering for stdout (non-JSON path)."""
    conf = decision.get("confidence")
    conf_str = f", confidence {conf:.2f}" if isinstance(conf, (int, float)) else ""
    lines = [
        f"## [{decision['created_at']}] {decision['type']}{conf_str}",
        f"  id: {decision['id']}",
        f"  question: {decision['summary']}",
    ]
    lines += _value_lines(decision)
    if decision.get("hold_reason"):
        lines.append(f"  held: {decision.get('hold_reason') or ''}")
    if decision.get("not_offered"):
        lines.append(f"  not offered: {decision['not_offered']}")
    payload = decision.get("payload", {})
    if decision["type"] == "merge":
        for src in payload.get("sources", []):
            if src.get("private"):
                lines.append(f"    - {src['path']}")
                continue
            gist = f" — {src['gist']}" if src["gist"] else ""
            lines.append(f"    - {src['title']}{gist}")
        omitted = payload.get("sources_omitted", 0)
        if omitted:
            lines.append(f"    - … and {omitted} more")
    elif decision["type"] == "retraction":
        lines.append(f"  merge: {payload.get('merge_id', '')}")
        lines.append(f"  retracted source: {payload.get('retracted_ref', '')}")
        if payload.get("reason"):
            lines.append(f"  reason: {payload['reason']}")
    elif decision["type"] == "audit":
        lines.append(
            f"  tier {payload.get('tier', '')} verdict: {payload.get('verdict', '')}"
        )
        lines.append(f"  proposal: {payload.get('proposal_id', '')}")
        if payload.get("reason"):
            lines.append(f"  reason: {payload['reason']}")
    elif decision["type"] == "confirmation":
        # Issue athenaeum#1290: an agent-raised "implemented X without Y,
        # confirm?" flag — render the structured fields the MCP payload
        # carries (see ``athenaeum.decisions.confirmation_to_decision``).
        lines.append(f"  raiser: {payload.get('raiser', '')}")
        lines.append(f"  repo: {payload.get('repo', '')}")
        lines.append(f"  issue/PR: {payload.get('issue_ref', '')}")
        lines.append(f"  narrowed scope: {payload.get('narrowed_scope', '')}")
        lines.append(
            f"  implemented behaviour: {payload.get('implemented_behavior', '')}"
        )
        lines.append(f"  alternative: {payload.get('alternative', '')}")
        if payload.get("raised_at"):
            lines.append(f"  raised at: {payload['raised_at']}")
    else:
        if payload.get("description"):
            lines.append(f"  description: {payload['description']}")
        for name in ("observation", "conflicting_claims"):
            if payload.get(name):
                lines.append(f"  {name.replace('_', ' ')}:")
                lines += _their_lines(payload[name])
        if payload.get("previous_answer"):
            lines.append(f"  your last answer: {printable(payload['previous_answer'])}")
        proposal = payload.get("proposal")
        if proposal:
            lines.append("  proposal:")
            lines += _their_lines(proposal)
    if decision.get("address_belongs_to"):
        lines.append(f"  the address belongs to: {printable(decision['address_belongs_to'])}")
    if decision.get("asked_by_notes"):
        lines += _joined_notes(decision)
    if decision.get("values_withheld"):
        lines.append(f"  values withheld: {decision['values_withheld']}")
    recommendation = (decision.get("presentation") or {}).get("recommendation")
    if isinstance(recommendation, dict) and recommendation.get("confidence"):
        # Researcher and page text: one line each, no control characters.
        value = recommendation.get("value", "")
        options = decision["presentation"].get("options") or []
        does = next((f": {o['label']}" for o in options if o.get("value") == value), "")
        lines.append(
            f"  recommendation: {printable(value)}{does} "
            f"({printable(recommendation['confidence'])} confidence)"
        )
        lines.append(f"    {printable(recommendation.get('rationale', ''))}")
        for evidence in recommendation.get("evidence") or []:
            if evidence.get("quote"):
                lines.append(f"    quote: {printable(evidence['quote'])}")
    return _entries(lines)


def _joined_notes(decision: dict) -> list[str]:
    """How many notes ask the question of *decision*, and what each different one says."""
    notes = decision["payload"].get("notes") or []
    lines = [f"  asked by {decision['asked_by_notes']} notes; one answer is for all"]
    for position, text in enumerate(notes, start=1):
        lines.append(f"  text {position} of {len(notes)}:")
        lines += _their_lines(text)
    return lines


def _counts(decisions: list[dict]) -> tuple[int, int, int, int, int, int, str | None]:
    """Return ``(total, questions, merges, retractions, audits, confirmations,
    oldest_created_at)``."""
    questions = sum(1 for d in decisions if d["type"] == "question")
    merges = sum(1 for d in decisions if d["type"] == "merge")
    retractions = sum(1 for d in decisions if d["type"] == "retraction")
    audits = sum(1 for d in decisions if d["type"] == "audit")
    # Issue athenaeum#1290.
    confirmations = sum(1 for d in decisions if d["type"] == "confirmation")
    # ``list_pending_decisions`` returns oldest-first, so the first item's
    # created_at is the oldest across all queues.
    oldest = decisions[0]["created_at"] if decisions else None
    return (
        len(decisions),
        questions,
        merges,
        retractions,
        audits,
        confirmations,
        oldest,
    )


def _count_line(
    answerable: list[dict], unanswerable: list[dict], held: int, oldest_age: int | None
) -> str:
    """The text of ``decisions count``: what a person can answer comes first.

    *oldest_age* is the age of the oldest pending item of any kind, the same
    value ``--json`` reports as ``oldest_age_days``.
    """
    total = len(answerable)
    line = f"{total} decision{'' if total == 1 else 's'} pending"
    age = "" if oldest_age is None else f"oldest {oldest_age}d"
    if answerable:
        by_type = Counter(d["type"] for d in answerable)
        parts = [counted(t, by_type.pop(t, 0)) for t in ("question", "merge")]
        parts += [counted(t, n) for t, n in sorted(by_type.items())]
        inside = ", ".join(parts)
        if age and not unanswerable:
            inside += f"; {age}"
        line += f" ({inside})"
    not_offered = sum(1 for d in answerable if d.get("not_offered"))
    if not_offered:
        line += f"; {not_offered} of them not offered (see `decisions list`)"
    if held:
        line += f"; {held} held answer{'' if held == 1 else 's'} to finish"
    if unanswerable:
        line += f"; {len(unanswerable)} more cannot be answered yet"
        if age:
            line += f"; {age.replace('oldest', 'oldest pending')}"
    return line


def _duplicate_decision_ids(decisions: list[dict]) -> list[str]:
    """Ids shared by more than one item in *decisions* (issue athenaeum#2517 AC3).

    A single O(n) pass over an already-built list — cheap enough to run on
    every ``decisions list`` call. A duplicate here means two in-flight
    decisions share one id: an answer keyed on that id resolves whichever
    block the resolver meets first, silently leaving (or double-answering)
    the other. The write path (``athenaeum.answers.mint_unique_block_id``)
    is what actually prevents a NEW collision; this is the read-path safety
    net for anything already on disk from before that existed, or for an
    id this function's own callers don't mint (merges, retractions, ...).
    Returns a sorted list of the colliding ids (empty when none collide).
    """
    seen: set[str] = set()
    dupes: set[str] = set()
    for d in decisions:
        did = d.get("id")
        if not did:
            continue
        if did in seen:
            dupes.add(did)
        else:
            seen.add(did)
    return sorted(dupes)


def _cmd_scan_retractions(args: argparse.Namespace) -> int:
    """Run the retraction cascade (issue athenaeum#435): flag dependent merges for review.

    Reads the merge-provenance ledger (under ``wiki/``) and the observation
    supersession log (under the contacts/excluded surface) and appends a
    review item for every completed merge that relied on a now-retracted
    source. Idempotent — a re-scan emits only newly-flagged pairs. Never
    unmerges anything.
    """
    from athenaeum.pii import PII_ENTITY_CLASS
    from athenaeum.retraction_cascade import scan_retraction_cascade

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    # athenaeum#3854: the ledger append runs under the store
    store = facade_for(knowledge_root, config)
    contacts_root = records_root_for_read(store, config, surface_class=PII_ENTITY_CLASS)
    newly = scan_retraction_cascade(store, contacts_root)
    if args.json:
        sys.stdout.write(json.dumps({"flagged": len(newly), "items": newly}) + "\n")
    elif not newly:
        print("0 merges newly flagged for retraction review")
    else:
        print(f"{len(newly)} merge(s) newly flagged for retraction review:")
        for rec in newly:
            print(
                f"  - merge {rec['merge_id']} into "
                f'"{rec["canonical_slug"]}" (retracted source {rec["retracted_ref"]})'
            )
    return 0


def _cmd_raise_confirmation(args: argparse.Namespace) -> int:
    """``athenaeum decisions raise-confirmation`` — the CLI half of AC1 (athenaeum#1290).

    The CLI counterpart to the MCP ``raise_decision`` tool's
    ``kind="confirmation"`` path — same underlying function
    (:func:`athenaeum.answers.raise_pending_question`), same validation, same
    on-disk block. Exists so an agent WITHOUT MCP access (a plain shell
    context) can still raise a durable "implemented X without Y, confirm?"
    flag, exactly per AC1's "through the MCP server and the CLI".
    """
    wiki_root = _resolve_wiki_root(args)
    pending_path = wiki_root / "_pending_questions.md"
    config = load_config(wiki_root.parent)
    result = raise_question(
        facade_for(wiki_root.parent, config),
        config,
        pending_path,
        args.question or "",
        args.context or "",
        entity=args.entity or "",
        kind="confirmation",
        raiser=args.raiser,
        repo=args.repo,
        issue_ref=args.issue_ref,
        narrowed_scope=args.narrowed_scope,
        implemented_behavior=args.implemented_behavior,
        alternative=args.alternative,
    )
    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    elif result["ok"]:
        print(f"confirmation raised: id={result['decision_id']}")
    else:
        print(f"error [{result['error_code']}]: {result['message']}", file=sys.stderr)
    return 0 if result["ok"] else 1


def _cmd_budget(args: argparse.Namespace) -> int:
    """``athenaeum decisions budget`` — the five athenaeum#717 figures (issue athenaeum#1990),
    plus the measured default-acceptance rubber-stamp rate (issue athenaeum#1996
    ratchet guard 2).

    Fetches the live queue once (:func:`list_pending_decisions`, which
    already applies :func:`athenaeum.decision_framing.frame_decision` —
    this command measures nothing a second time) and combines it with the
    answer-event ledger via :func:`athenaeum.decision_budget.budget_report`.
    """
    from athenaeum.calibration import default_acceptance_rubber_stamp_rate
    from athenaeum.decision_budget import budget_report, format_budget_report
    from athenaeum.decision_settings import (
        resolve_decisions_budget_decision_minutes_p50_max,
        resolve_decisions_budget_decision_minutes_p95_max,
        resolve_decisions_budget_item_age_p95_days_max,
        resolve_decisions_budget_items_per_day_max,
        resolve_decisions_budget_window_days,
    )

    wiki_root = _resolve_wiki_root(args)
    store = facade_for(wiki_root.parent)
    config = load_config(_resolve_knowledge_root(args))
    max_sources_per_merge = resolve_decisions_max_sources_per_merge(config)
    max_item_context_tokens = resolve_decisions_max_item_context_tokens(config)
    pending_items = list_pending_decisions(
        store,
        max_sources_per_merge=max_sources_per_merge,
        max_item_context_tokens=max_item_context_tokens,
    )
    report = budget_report(
        store,
        pending_items,
        items_per_day_max=resolve_decisions_budget_items_per_day_max(config),
        decision_minutes_p50_max=resolve_decisions_budget_decision_minutes_p50_max(config),
        decision_minutes_p95_max=resolve_decisions_budget_decision_minutes_p95_max(config),
        item_age_p95_days_max=resolve_decisions_budget_item_age_p95_days_max(config),
        window_days=resolve_decisions_budget_window_days(config),
    )
    # Issue athenaeum#1996: the SAME shared surface slice (a) built for the other
    # five figures, extended with one more -- never a third rendering (see
    # format_budget_report's own docstring).
    report["default_acceptance_rubber_stamp"] = default_acceptance_rubber_stamp_rate(store)
    if args.json:
        sys.stdout.write(json.dumps(report) + "\n")
        return 0

    print(format_budget_report(report))
    return 0


def _format_digest(digest: dict) -> str:
    """Plain-text rendering of :func:`athenaeum.decision_digest.queue_digest`."""
    lines = [
        digest["headline"],
        f"  pending {digest['pending_total']}  held {digest['held_total']}  "
        f"unanswerable {digest['unanswerable_total']}  "
        f"oldest {digest['oldest_age_days']}d  answered today "
        f"{digest['budget']['answered_today']}",
    ]
    if digest["by_type"]:
        lines.append("  by type: " + ", ".join(f"{t} {n}" for t, n in digest["by_type"].items()))
    for t, b in digest["budget"]["per_type_daily"].items():
        lines.append(
            f"  cap {t}: {b['surfaced_today']}/{b['cap']} today, {b['remaining']} remaining"
        )
    for name, n in digest.get("backlog", {}).items():
        lines.append(f"  backlog {name}: {n}")
    for row in digest.get("not_applied", []):
        lines.append(f"  not applied: {row['id']} ({row['entity']}): {row['reason']}")
    for item in digest["actionable_now"]:
        lines.append(f"  - [{item['type']}] {item['id']} ({item['age_days']}d): {item['summary']}")
    return _entries(lines)


def _cmd_digest(args: argparse.Namespace) -> int:
    """``athenaeum decisions digest`` -- the poll surface (issue athenaeum#2529).

    One cheap read of the queue: counts, per-type surfacing budget and the
    few items worth the operator's attention now. No model call.
    """
    from athenaeum.decision_digest import queue_digest

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    # Read-only: the dispatcher already opened this root's store; ``facade_for`` finds it.
    digest = queue_digest(facade_for(knowledge_root), config=config)
    if args.json:
        sys.stdout.write(json.dumps(digest) + "\n")
        return 0
    print(_format_digest(digest))
    return 0


def _cmd_challenge_coordinate(args: argparse.Namespace) -> int:
    """``athenaeum decisions challenge-coordinate`` — take back a coordinate answer.

    Puts back the values the answer replaced and removes the ones it added
    (:func:`athenaeum.coordinate_undo.challenge_answer`, athenaeum#4359), then
    stale-marks every live verdict whose ``basis.coord_origins`` names the answer
    (athenaeum#1994), so the next comparison decides the pair afresh. The output names
    pages and fields, never a value. Whatever is left is named with the reason, and the
    exit code is then 1, so that nobody takes the answer for undone; the same command goes
    on from there.
    """
    from athenaeum.coordinate_undo import (
        ChallengeNotPossible,
        challenge_answer,
        release_settled,
    )
    from athenaeum.dimension_proposals import mark_proposals_stale_for_decision
    from athenaeum.triage_kinds import KIND_MERGE
    from athenaeum.triage_measure import count_taken_back
    from athenaeum.triage_settled import settled_kind, still_settled, was_settled

    knowledge_root = _resolve_knowledge_root(args)
    cfg = load_config(knowledge_root)
    store = facade_for(knowledge_root, cfg)  # athenaeum#3854: every write runs under it
    if settled_kind(store, args.answer_id) == KIND_MERGE:
        print(
            f"{args.answer_id!r} is a merge, which this command cannot take back. If it was "
            "applied, run `athenaeum decisions unfold <the folded page> --apply`; if it was "
            "not, answer the merge yourself, and your answer goes first",
            file=sys.stderr,
        )
        return 1
    lock = _acquire_or_exit(facade_for(knowledge_root), args, cfg)
    if isinstance(lock, int):
        return lock
    try:
        result = challenge_answer(store, args.answer_id, lock=lock, config=cfg)
        mark_proposals_stale_for_decision(
            store, args.answer_id, reason="coordinate answer challenged"
        )
        # athenaeum#4361: a person has to look at whatever is left of such an answer.
        count_taken_back(store, args.answer_id)
        held = still_settled(store, args.answer_id)
        before = not held and was_settled(store, args.answer_id)
        unfinished, left = release_settled(store, args.answer_id, result, cfg)
        if (held or before) and not unfinished:
            result["ok"] = True  # what is left stands on no page in use
    except ChallengeNotPossible as exc:
        print(f"{exc}; run the command again", file=sys.stderr)
        return 1
    finally:
        lock.release()

    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        for line in _challenge_lines(args.answer_id, result):
            print(line)
        if unfinished:
            print(
                f"answer {args.answer_id!r} was given by triage without a person and is not "
                "taken back in full, so its pages are not folded or superseded without a "
                "person. Remove or replace what is named here, then run it again"
            )
            for item in left:
                print(f"  still there: {item}")
        elif held:
            print("nothing of it is left on a page in use, and its pages are no longer held")
        elif before:
            print("taken back before, and nothing of it is left on a page in use")
    return 0 if result["ok"] and not unfinished else 1


def _challenge_lines(answer_id: str, result: dict[str, Any]) -> list[str]:
    """The plain-text report of ``decisions challenge-coordinate``."""
    values = result["values"]
    lines: list[str] = []
    if values["status"] == "already-challenged":
        lines.append(f"answer {answer_id!r} was already challenged; no page was changed")
    elif values["status"] == "partial":
        lines.append(
            f"the challenge of answer {answer_id!r} is not complete: {values['left']} thing(s) "
            "left, named below; run the command again when that is settled"
        )
    elif values["status"] == "nothing-written":
        lines.append(f"answer {answer_id!r} was a dismissal: it wrote no value to take back")
    elif values["status"] == "not-recorded":
        lines.append(
            f"the values that answer {answer_id!r} wrote were not restored: it was applied "
            "before they were recorded, so check the pages by hand"
        )
    for outcome, text in (
        ("restored", "earlier value restored"),
        ("removed", "removed (there was no value before)"),
        ("unchanged", "already as it was before the answer"),
        ("kept", "NOT restored"),
    ):
        for item in values[outcome]:
            if "question" in item:
                lines.append(f"question {item['question']}: NOT withdrawn: {item['reason']}")
                continue
            page = item["page"] + (f" (now {item['now']})" if "now" in item else "")
            reason = f": {item['reason']}" if "reason" in item else ""
            field = ", ".join(item["fields"]) + (f" ({item['of']})" if "of" in item else "")
            lines.append(f"{page}: {field}: {text}{reason}")
    for item in values["withdrawn"]:
        lines.append(f"question {item['question']}: withdrawn (about {item['pair']})")
    pairs = ", ".join(result["pairs"])
    if result["marked_stale"]:
        lines.append(
            f"{result['marked_stale']} verdict(s) stale-marked for challenged "
            f"answer {answer_id!r}: {pairs}"
        )
    elif result["pairs"]:
        # athenaeum#2010: 0 marked does not mean "no match"; they may all be stale already.
        lines.append(
            f"{len(result['pairs'])} verdict(s) already stale for challenged "
            f"answer {answer_id!r} (nothing new to mark): {pairs}"
        )
    else:
        lines.append(f"no live verdict names answer {answer_id!r} in coord_origins")
    return lines


def _cmd_migrate(args: argparse.Namespace) -> int:
    """``athenaeum decisions migrate`` — materialize the legacy queues (issue athenaeum#1992).

    Migrates every ``_pending_merges.md`` / ``_pending_questions.md`` record
    (resolved and unresolved alike), and every calibration-sampled audit
    item (reviewed and unreviewed alike), into the unified-schema store
    :func:`athenaeum.decisions.migrate_legacy_queues` writes — the SAME
    store :func:`athenaeum.decisions.list_pending_decisions` reads back
    from on every call, preserving every record's id and disposition
    unchanged. Idempotent — safe to run by hand, on a cron, or implicitly
    (every ``decisions list``/``next``/``count``/``budget`` call already
    does this). Never touches any legacy store/ledger and never
    approves/rejects/answers/reviews anything.
    """
    from athenaeum.decisions import migrate_legacy_queues

    knowledge_root = _resolve_knowledge_root(args)
    # The ``decisions`` dispatcher already opened the root's store; ``facade_for`` finds it.
    report = migrate_legacy_queues(facade_for(knowledge_root, load_config(knowledge_root)))
    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "path": str(report.path),
                    "merge_count": report.merge_count,
                    "question_count": report.question_count,
                    "audit_count": report.audit_count,
                    "total": len(report.by_id),
                }
            )
            + "\n"
        )
    else:
        print(
            f"migrated {report.merge_count} merge(s) + {report.question_count} "
            f"question(s)/confirmation(s) + {report.audit_count} audit item(s) "
            f"-> {report.path}"
        )
    return 0


# The ``decisions list`` parser, kept so a bare ``decisions`` can borrow its defaults.
_LIST_PARSER: argparse.ArgumentParser | None = None


#: ``channel`` an answer given through :func:`_cmd_review` records (issue
#: athenaeum#2532): the terminal this command runs in.
_REVIEW_CHANNEL_HOST = "cli"
_REVIEW_CHANNEL_SURFACE = "tty"
#: What ``decisions answer`` records when it was not run in a terminal, and when it was told
#: that the owner agreed (``--confirmed-by-owner``).
_NO_TERMINAL, _CONFIRMED = "no-terminal", "confirmed-by-owner"


def _at_a_terminal(args: argparse.Namespace) -> bool:
    """Whether somebody can type at this command. ``decisions review`` has looked already."""
    known = getattr(args, "at_a_terminal", None)
    if known is not None:
        return bool(known)
    return sys.stdin is not None and sys.stdin.isatty()


def _given_at(args: argparse.Namespace) -> str:
    """The surface an answer is recorded with. What a caller says of itself counts, but not
    that there was a terminal."""
    said = str(getattr(args, "channel_surface", "") or "").strip()
    if _at_a_terminal(args):
        return said or _REVIEW_CHANNEL_SURFACE
    if said and said != _REVIEW_CHANNEL_SURFACE:
        return said
    return _CONFIRMED if getattr(args, "confirmed_by_owner", False) else _NO_TERMINAL


def _review_ordered_options(presentation: dict) -> list[dict]:
    """The presentation's options with the recommended one first."""
    options = [o for o in (presentation.get("options") or []) if isinstance(o, dict)]
    recommendation = presentation.get("recommendation")
    rec_value = recommendation.get("value") if isinstance(recommendation, dict) else None
    options.sort(key=lambda o: o.get("value") != rec_value)  # stable: False sorts first
    return options


def _review_render(item: dict, position: int, total: int) -> list[dict]:
    """Print one item's presentation; return its options, recommended first."""
    presentation = item.get("presentation") or {}
    options = _review_ordered_options(presentation)
    recommendation = presentation.get("recommendation")
    rec_value = recommendation.get("value") if isinstance(recommendation, dict) else None
    print()
    print(f"[{position}/{total}] {item.get('type')}  {item.get('id')}")
    print("\n".join(_their_lines(presentation.get("context") or item.get("summary") or "")))
    if item.get("asked_by_notes"):
        print("\n".join(_joined_notes(item)))
    if presentation.get("job"):
        print(f"Decision: {presentation['job']}")
    for number, option in enumerate(options, start=1):
        tag = " (recommended)" if option.get("value") == rec_value else ""
        # The word that is recorded stands beside what it does.
        key = f" [{option['value']}]" if option.get("label") else ""
        print(f"  {number}. {option.get('label') or option.get('value')}{key}{tag}")
        for pro in option.get("pros") or []:
            print(_entries([f"       + {pro}"]))
        for con in option.get("cons") or []:
            print(_entries([f"       - {con}"]))
    if isinstance(recommendation, dict) and recommendation.get("rationale"):
        print(f"Recommended because: {printable(recommendation['rationale'])}")
    return options


def _review_prompt(
    options: list[dict], input_fn: Any, *, triage_audit: bool = False
) -> tuple[str, str]:
    """Ask for one answer. Returns ``(action, verdict)``; action is
    ``answer`` | ``skip`` | ``quit``. EOF and Ctrl-C quit. An unrecognised
    reply re-prompts. On a triage audit the two words may be typed, and a
    refusal names them (athenaeum#4358)."""
    while True:
        if options:
            question = f"Choose 1-{len(options)}, [s]kip, [q]uit: "
        else:
            question = "Type your answer (Enter = skip, /q = quit): "
        try:
            reply = input_fn(question).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return "quit", ""
        if options:
            lowered = reply.lower()
            if lowered in ("q", "quit"):
                return "quit", ""
            if lowered in ("s", "skip"):
                return "skip", ""
            if reply.isdigit() and 1 <= int(reply) <= len(options):
                return "answer", str(options[int(reply) - 1]["value"])
            if triage_audit:
                from athenaeum.calibration import AuditVerdictRefused, triage_review_word

                try:
                    return "answer", triage_review_word(reply)
                except AuditVerdictRefused as exc:
                    print(f"  refused ({exc.error_code}): {exc.message}", file=sys.stderr)
                    continue
            print(f"  not an option: {reply!r}", file=sys.stderr)
            continue
        if reply == "/q":
            return "quit", ""
        if not reply:
            return "skip", ""
        return "answer", reply


def _cmd_review(args: argparse.Namespace, *, input_fn: Any = None) -> int:
    """``athenaeum decisions review`` -- answer the digest's actionable items
    at the terminal (issue athenaeum#2532).

    Walks the same few items ``decisions digest`` offers now. Each is shown
    from its stored ``presentation`` (recommended option first), and an
    answer goes through :func:`_cmd_answer` -- the one write path
    ``decisions answer`` uses -- with the item's ``fingerprint`` as the shown
    fingerprint and channel ``{host: cli, surface: tty}``. The answerer is
    left at that command's default (unattributed): a terminal does not
    prove who is typing.

    An item with no options takes typed text as its verdict. ``s`` skips an
    item, ``q`` / EOF / Ctrl-C stops. Exit codes: ``0`` done (including
    quitting and an empty queue), ``1`` an answer was refused, ``2`` stdin
    is not a terminal. Nothing is read or written before the TTY check.
    """
    if input_fn is None:
        if not sys.stdin.isatty():
            print(
                "error: `athenaeum decisions review` is interactive and needs a "
                "terminal on stdin; use `decisions answer` to answer from a script.",
                file=sys.stderr,
            )
            return 2
        input_fn = input

    from athenaeum.calibration import TRIAGE_TIER_NAME
    from athenaeum.decision_digest import queue_digest

    knowledge_root = _resolve_knowledge_root(args)
    store = facade_for(knowledge_root)
    config = load_config(knowledge_root)
    digest = queue_digest(store, config=config)
    actionable_ids = [str(i["id"]) for i in digest["actionable_now"]]
    if not actionable_ids:
        print(digest["headline"])
        return 0
    by_id = {
        str(d.get("id")): d
        for d in list_pending_decisions(
            store,
            max_sources_per_merge=resolve_decisions_max_sources_per_merge(config),
            max_item_context_tokens=resolve_decisions_max_item_context_tokens(config),
        )
    }
    items = [by_id[i] for i in actionable_ids if i in by_id]

    answered = skipped = refused = 0
    for position, item in enumerate(items, start=1):
        options = _review_render(item, position, len(items))
        triage_audit = item.get("type") == "audit" and (
            (item.get("payload") or {}).get("tier") == TRIAGE_TIER_NAME
        )
        action, verdict = _review_prompt(options, input_fn, triage_audit=triage_audit)
        if action == "quit":
            break
        if action == "skip":
            skipped += 1
            continue
        answer: dict[str, str] = {"verdict": verdict}
        if verdict == "rename":
            # The approve/rename/reject schema requires ``name`` with ``rename``.
            try:
                new_name = input_fn("New name (Enter = skip): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not new_name:
                skipped += 1
                continue
            answer["name"] = new_name
        answer_args = argparse.Namespace(
            path=args.path,
            json=False,
            id=item["id"],
            type=item["type"],
            answer=json.dumps(answer),
            apply="immediate",
            wait=None,
            refuse_on_pending_conflict=False,
            shown_fingerprint=item.get("fingerprint") or "",
            answerer_id="",
            answerer_kind=None,
            channel_host=_REVIEW_CHANNEL_HOST,
            channel_surface=_REVIEW_CHANNEL_SURFACE,
            at_a_terminal=True,
            evidence_strength=None,
            evidence_ref=None,
        )
        if _cmd_answer(answer_args) == 0:
            answered += 1
        else:
            refused += 1
    print(f"\nreviewed: {answered} answered, {skipped} skipped, {refused} refused")
    return 1 if refused else 0


def cmd_decisions(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum decisions {list,next,count}``.

    Never raises on missing/empty sidecars: count returns zeros, list/next
    print nothing (or ``null`` JSON for ``next``) and exit 0.

    Issue athenaeum#2456: ``revalidate``/``recompare``/``scrub-pii``/
    ``propose-fold``/``provenance`` delegate to the handler functions in
    :mod:`athenaeum._cmd_merges`, which the removed ``athenaeum merges``
    surface dispatched to before issue athenaeum#2457 — same flags, output
    and exit codes, now reached only through this surface.
    """
    sub = getattr(args, "decisions_target", None)
    if sub is None and _LIST_PARSER is not None:
        # Issue athenaeum#3387: bare ``athenaeum decisions`` is ``decisions list``.
        # Re-parse an empty ``list`` argv so every ``list`` default (path, json,
        # with_proposal, include_sensitive, limit) is applied exactly once.
        for key, value in vars(_LIST_PARSER.parse_args([])).items():
            if not hasattr(args, key):
                setattr(args, key, value)
        sub = args.decisions_target = "list"
    if sub not in (
        "list",
        "next",
        "count",
        "scan-retractions",
        "raise-confirmation",
        "answer",
        "pending-answers",
        "budget",
        "digest",
        "review",
        "challenge-coordinate",
        "migrate",
        "revalidate",
        "recompare",
        "scrub-pii",
        "propose-fold",
        "revoke-merge-rejection",
        "provenance",
        "unfold",
    ):
        print(
            "usage: athenaeum decisions "
            "{list,next,count,scan-retractions,raise-confirmation,answer,"
            "pending-answers,budget,digest,review,"
            "challenge-coordinate,migrate,revalidate,recompare,scrub-pii,"
            "propose-fold,revoke-merge-rejection,provenance,unfold} [...]",
            file=sys.stderr,
        )
        return 2

    # athenaeum#3855: every subcommand below can write a decision-queue ledger (the
    # pending files, the migrated queue, the stored presentations, the budget and
    # resolution ledgers) through a directory view, so open the store of the
    # knowledge root first and those writes go through it. A read-only subcommand
    # already opened one for its first read (``content_reader_for``); this makes
    # that explicit. ``facade_for`` never creates the root.
    knowledge_root = _resolve_knowledge_root(args)
    settings = load_config(knowledge_root)
    if sub in ("scan-retractions", "revalidate", "recompare", "scrub-pii"):
        unusable = _refuse_unusable_config(settings, as_json=args.json)
        if unusable is not None:
            return unusable
    store = facade_for(knowledge_root, settings)

    if sub == "scan-retractions":
        return _cmd_scan_retractions(args)

    if sub == "raise-confirmation":
        return _cmd_raise_confirmation(args)

    if sub == "challenge-coordinate":
        return _cmd_challenge_coordinate(args)

    if sub == "answer":
        return _cmd_answer(args)

    if sub == "pending-answers":
        return _cmd_pending_answers(args)

    if sub == "budget":
        return _cmd_budget(args)
    if sub == "digest":
        return _cmd_digest(args)
    if sub == "review":
        return _cmd_review(args)

    if sub == "migrate":
        return _cmd_migrate(args)

    if sub == "revalidate":
        return _cmd_revalidate(args)

    if sub == "recompare":
        return _cmd_recompare(args)

    if sub == "scrub-pii":
        return _cmd_scrub_pii(args)

    if sub == "propose-fold":
        return _cmd_propose_fold(args)

    if sub == "revoke-merge-rejection":
        return _cmd_revoke_merge_rejection(args)

    if sub == "provenance":
        return _cmd_provenance(args)

    if sub == "unfold":
        return _cmd_unfold(args)

    with_proposal = getattr(args, "with_proposal", False)
    config = load_config(_resolve_knowledge_root(args))
    max_sources_per_merge = resolve_decisions_max_sources_per_merge(config)
    max_item_context_tokens = resolve_decisions_max_item_context_tokens(config)
    stats: dict[str, int] = {}
    decisions = list_pending_decisions(
        store,
        stats=stats,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        max_item_context_tokens=max_item_context_tokens,
        include_sensitive=bool(getattr(args, "include_sensitive", False)),
        # athenaeum#4195: only the listing shows held answers; ``next`` and
        # ``count`` count them.
        include_held=sub in ("list", "next", "count"),
    )
    held = not_offered = 0
    if sub == "next":
        open_ones = [d for d in decisions if d.get("state") != STATE_HELD]
        held = len(decisions) - len(open_ones)
        # athenaeum#4239: an item not offered is listed, never handed out.
        decisions = [d for d in open_ones if not d.get("not_offered")]
        not_offered = len(open_ones) - len(decisions)

    if sub == "count":
        # athenaeum#4238: held answers are counted apart, so ``count`` and
        # ``oldest`` keep meaning the pending ones.
        held = sum(d.get("state") == STATE_HELD for d in decisions)
        decisions = [d for d in decisions if d.get("state") != STATE_HELD]
        total, questions, merges, retractions, audits, confirmations, oldest = _counts(
            decisions
        )
        oldest_age = age_days(oldest) if oldest else None
        answerable, unanswerable = split_answerable(decisions)
        if args.json:
            sys.stdout.write(
                json.dumps(
                    {
                        "count": total,
                        "answerable": len(answerable),
                        "unanswerable": len(unanswerable),
                        "not_offered": sum(1 for d in answerable if d.get("not_offered")),
                        "held": held,
                        "by_type": dict(sorted(Counter(d["type"] for d in decisions).items())),
                        "questions": questions,
                        "merges": merges,
                        "retractions": retractions,
                        "audits": audits,
                        "confirmations": confirmations,
                        "oldest": oldest,
                        "oldest_age_days": oldest_age,
                        "hidden": stats.get("hidden_total", 0),
                    }
                )
                + "\n"
            )
        else:
            print(_count_line(answerable, unanswerable, held, oldest_age))
        return 0

    if sub == "next":
        if not decisions:
            if args.json:
                # athenaeum#4044: nothing to answer is not the same as nothing held.
                left = {"held": held} if held else {}
                if not_offered:
                    left["not_offered"] = not_offered
                empty = {"id": None, "type": None, **left} if left else None
                sys.stdout.write(json.dumps(empty) + "\n")
                return 0
            if not_offered:
                print(
                    f"No decision to offer: {not_offered} pending, not offered "
                    "(see `decisions list`)."
                )
            if held:
                print(held_notice(held))
            return 0
        decision = decisions[0]
        if held and args.json:
            decision = {**decision, "held": held}
        if args.json:
            sys.stdout.write(json.dumps(decision) + "\n")
        else:
            print(_format_block(decision))
            if held:
                print(held_notice(held))
        return 0

    # sub == "list"
    # Issue athenaeum#2517 AC3: warn on the FULL unified list, before any
    # `--limit` slice hides a duplicate off the tail of a short page.
    # Printed to stderr so it never corrupts `--json`'s stdout payload.
    dup_ids = _duplicate_decision_ids(decisions)
    if dup_ids:
        print(
            "[warn] duplicate decision id(s) in queue, athenaeum#2517 "
            "(two pending items share one id -- an answer keyed on it "
            f"resolves only one of them): {', '.join(dup_ids)}",
            file=sys.stderr,
        )

    # athenaeum#4154: ``list --json`` is a bare array, so the count of items left
    # out goes to stderr beside it.
    if stats.get("hidden_total"):
        print(
            f"{stats['hidden_total']} item(s) not listed: their pages are folded, gone or "
            "retired (`athenaeum decisions revalidate --apply` archives them)",
            file=sys.stderr,
        )

    limit = getattr(args, "limit", 0) or 0
    if limit > 0:
        decisions = decisions[:limit]

    if args.json:
        sys.stdout.write(json.dumps(decisions) + "\n")
        return 0

    if not decisions:
        print("0 decisions pending")
        return 0

    for idx, decision in enumerate(decisions):
        if idx > 0:
            print()
        print(_format_block(decision))
    return 0


def _cmd_answer(args: argparse.Namespace) -> int:
    """Answer one queue item, validated against its published response schema.

    Issue athenaeum#717: the unified queue is an INTERFACE, so that a human
    can answer directly or hand the same interface to an agent they trust to
    act on their behalf. That only works if an answer is machine-checkable,
    which is what the item's ``response_schema`` is for — this command is the
    CLI half of that contract (the MCP mutators are the other half).

    The answer arrives as a JSON object, so unlike the typed MCP tools it can
    genuinely be the wrong shape; validation here is therefore load-bearing
    rather than decorative. A schema-invalid answer is REFUSED before
    anything is written, so nothing half-lands: the decision-answer file is
    only created once the answer is known to satisfy the schema, and it is
    then applied by the existing ``athenaeum ingest-answers`` tick exactly
    like any other answer file.

    Issue athenaeum#2544: for ``--type coordinate``, that schema check used
    to be the ONLY one run here — everything else (JSON-decoding the
    verdict, pair/page/dimension membership) was deferred to the next
    ``ingest-answers`` tick, refusing the whole batch hours later. Those
    checks now also run here, before anything is written, via the SAME
    :func:`athenaeum.decision_answers.validate_coordinate_answer` the
    applier itself calls (:func:`athenaeum.decision_answers.write_decision_answer`
    raises :class:`athenaeum.decision_answers.CoordinateAnswerRefused`,
    caught below).

    Issue athenaeum#2544 AC3: before writing ANY type, reports whether an
    unapplied answer file already exists for this id (and, for ``merge``,
    for another proposal whose sources overlap) — warns by default;
    ``--refuse-on-pending-conflict`` makes it a refusal instead.
    """
    from athenaeum.calibration import AuditVerdictRefused
    from athenaeum.decision_answers import (
        AnswerRecordInvalid,
        CoordinateAnswerRefused,
        check_pending_conflicts,
        normalize_answer_record_fields,
        surface_channel,
        write_and_apply_decision_answer,
    )
    from athenaeum.decision_framing import (
        ANSWERABLE_AS,
        answerable_as,
        response_schema_for,
        validate_answer,
    )
    from athenaeum.decision_ids import stored_id

    as_json = getattr(args, "json", False)
    decision_type = args.type
    raw = args.answer
    args.id = stored_id(facade_for(_resolve_knowledge_root(args)), None, args.id)

    # The outbound view tags seven types; the inbound applier registers four.
    # Translate, and refuse cleanly on a type that has no applier — passing one
    # through raises a bare ValueError out of the render step, which is both an
    # unhandled traceback and (because argparse dispatch swallows the code) an
    # exit 0, so a caller reads a hard failure as success.
    applier_type = answerable_as(decision_type)
    if applier_type is None:
        answerable = ", ".join(sorted(ANSWERABLE_AS))
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code="type_not_answerable",
            headline="names a decision type this interface cannot route",
            errors=[
                f"decision type {decision_type!r} has no inbound applier yet — "
                f"answerable types are: {answerable}"
            ],
        )

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            errors=[f"--answer is not valid JSON: {exc}"],
        )
    if not isinstance(parsed, dict):
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            errors=["--answer must be a JSON object"],
        )

    errors = validate_answer(decision_type, parsed)
    if errors:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            errors=errors,
            schema=response_schema_for(decision_type),
        )

    # Issue athenaeum#2530: the section 4 fields, checked before anything is
    # written. The channel defaults to this command (host cli, surface tty).
    answerer_id = (getattr(args, "answerer_id", "") or "").strip()
    answerer_kind = getattr(args, "answerer_kind", None)
    if answerer_kind and not answerer_id:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code="invalid_answer_record",
            headline="has answer-record fields that do not fit",
            errors=["--answerer-kind needs --answerer-id"],
        )
    evidence_strength = getattr(args, "evidence_strength", None)
    evidence_ref = getattr(args, "evidence_ref", None)
    if evidence_ref and not evidence_strength:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code="invalid_answer_record",
            headline="has answer-record fields that do not fit",
            errors=["--evidence-ref needs --evidence-strength"],
        )
    shown_fingerprint = getattr(args, "shown_fingerprint", "") or ""
    if shown_fingerprint == _AS_IT_IS_NOW:
        now = facade_for(_resolve_knowledge_root(args))
        with_values = bool(getattr(args, "include_sensitive", False))
        listed = list_pending_decisions(now, include_sensitive=with_values)
        item = next((d for d in listed if d["id"] == args.id), None)
        payload = {} if item is None else item.get("payload") or {}
        if item is not None and payload.get("conflict_type") not in PRIVACY_CONFLICT_TYPES:
            return _answer_refusal(
                as_json=as_json,
                decision_id=args.id,
                decision_type=decision_type,
                error_code="invalid_answer_record",
                headline="has answer-record fields that do not fit",
                errors=[
                    "--shown-fingerprint current is only for a question about a withheld "
                    "value; give the fingerprint that `decisions list --json` shows"
                ],
            )
        shown_fingerprint = "" if item is None else str(item.get("fingerprint") or "")
        if item is not None:
            settings = load_config(_resolve_knowledge_root(args))
            _show_what_is_answered(now, settings, item, sys.stderr if as_json else sys.stdout)
    record_kwargs: dict[str, Any] = {
        "shown_fingerprint": shown_fingerprint,
        "answerer": (
            {"id": answerer_id, "kind": answerer_kind or "unknown"} if answerer_id else None
        ),
        "channel": surface_channel(
            {
                "host": getattr(args, "channel_host", "") or "",
                "surface": _given_at(args),
            },
            host="cli",
            surface="tty",
            adapter="athenaeum-cli",
        ),
        "evidence": (
            {"strength": evidence_strength, "ref": evidence_ref} if evidence_strength else None
        ),
    }
    try:
        normalize_answer_record_fields(**record_kwargs)
    except AnswerRecordInvalid as exc:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code="invalid_answer_record",
            headline="has answer-record fields that do not fit",
            errors=[str(exc)],
        )
    if not answerer_id or answerer_kind != "human":
        # Issue athenaeum#2523's placeholder. Dropped only for a named human
        # answerer, whose id becomes the actor: an answerer of unknown kind
        # keeps it, so a merge it decides is stamped `unknown:unattributed`
        # (athenaeum#4044) rather than as a pipeline decision.
        record_kwargs["actor"] = "unattributed"

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    store = facade_for(knowledge_root, config)  # athenaeum#3854: the answer writes run under it

    # athenaeum#3295: answering is an `approve` act (a `relevance-policy-edit` item is
    # `manage-policy`: its answer applies or discards a capture rule). The command
    # line is a local channel and records the operator at `local-account`; a policy
    # that does not give the operator that right refuses it. A single-user install
    # is unchanged (no attribution is written).
    from athenaeum import access

    act_verdict = access.acts.authorize(
        "decisions answer",
        access.context.cli(),
        config=config,
        store=store,
        decision_type=applier_type,
    )
    if not act_verdict.allowed:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code="forbidden",
            headline="is not permitted",
            errors=[f"this act is not permitted ({act_verdict.message})"],
        )
    if access.acts.needs_attribution(config):
        record_kwargs["acted_by"] = access.acts.attribution(act_verdict)

    refuse_on_conflict = getattr(args, "refuse_on_pending_conflict", False)
    skipped: list[str] = []
    try:
        conflicts = check_pending_conflicts(
            store, decision_id=args.id, decision_type=applier_type, skipped=skipped
        )
    except Exception as exc:  # noqa: BLE001 - best-effort visibility only (issue
        # athenaeum#2544): a failed lookup must never take down an otherwise-valid
        # answer for THIS id.
        conflicts = []
        print(
            f"warning: pending-conflict scan skipped ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
    for reason in skipped:
        print(f"warning: pending-conflict scan skipped a file: {reason}", file=sys.stderr)
    if conflicts:
        conflict_descriptions = [
            f"{c.decision_type} answer at {c.path} ({c.resolved_at}): {c.verdict!r}"
            for c in conflicts
        ]
        if refuse_on_conflict:
            return _answer_refusal(
                as_json=as_json,
                decision_id=args.id,
                decision_type=decision_type,
                error_code="pending_conflict",
                headline="has an unapplied answer already waiting for the same item",
                errors=conflict_descriptions,
            )
        for description in conflict_descriptions:
            print(
                f"warning: unapplied pending answer already on disk: {description}",
                file=sys.stderr,
            )

    said = read_privacy_verdict(PRIVACY_VALUE_CONFLICT_TYPE, str(parsed["verdict"]))
    if said == NOT_PRIVATE_VERDICT and (
        _at_a_terminal(args) or getattr(args, "confirmed_by_owner", False)
    ):
        print(
            "Reading every page before the value goes back. In a large store this takes up to "
            "half a minute.",
            file=sys.stderr,
            flush=True,
        )
    try:
        result = write_and_apply_decision_answer(
            store,
            apply=getattr(args, "apply", "immediate"),
            wait=getattr(args, "wait", None),
            client_factory=lambda: _answer_classify_client(config),
            decision_id=args.id,
            decision_type=applier_type,
            verdict=str(parsed["verdict"]),
            note=str(parsed.get("note", "")),
            # Issue athenaeum#1996: preserve the ORIGINAL outbound-queue type
            # (e.g. "confirmation") alongside the applier type (e.g. "question")
            # — they diverge exactly here, the one call site that does the
            # answerable_as translation. See render_decision_answer's docstring.
            origin_decision_type=decision_type,
            # Issue athenaeum#2016: forward a "rename" answer's human-chosen
            # dimension name. Absent for every other type/verdict (validate_answer
            # above already refused a "name" the schema does not declare).
            name=str(parsed.get("name", "")),
            # Issue athenaeum#2523/athenaeum#2530: the answerer (or the
            # "unattributed" placeholder when none is named), the channel,
            # the shown fingerprint and the evidence -- built above.
            **record_kwargs,
            # A program that runs under the owner's account can start this command too.
            owner_said=_at_a_terminal(args) or bool(getattr(args, "confirmed_by_owner", False)),
            config=config,
        )
    except CoordinateAnswerRefused as exc:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code=exc.error_code,
            headline="fails a coordinate applier check (issue athenaeum#2544)",
            errors=[exc.message],
        )
    except AuditVerdictRefused as exc:
        return _answer_refusal(
            as_json=as_json,
            decision_id=args.id,
            decision_type=decision_type,
            error_code=exc.error_code,
            headline="is not an answer to a triage audit",
            errors=[exc.message],
        )

    path = result.path
    ok = result.status != "refused"
    if as_json:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": ok,
                    "decision_id": args.id,
                    "decision_type": decision_type,
                    "answer_file": str(path),
                    # Issue athenaeum#2531: the applier's outcome, synchronously.
                    "apply_status": result.status,
                    "applied": result.status == "applied",
                    "deferred": result.deferred,
                    "pending_write": bool(result.outcome and result.outcome.pending_write),
                    "error_code": result.error_code,
                    "message": result.message,
                }
            )
            + "\n"
        )
    else:
        print(f"answer recorded for {args.id} ({decision_type}): {path}")
        if result.status == "applied":
            pending = result.outcome is not None and result.outcome.pending_write
            if result.message.startswith("recorded as "):
                print(result.message)  # athenaeum#4044: nothing was applied
            else:
                print(f"{'recorded' if pending else 'applied'}: {result.message}")
        elif result.status == "refused":
            print(
                f"refused by the applier ({result.error_code}): {result.message}",
                file=sys.stderr,
            )
        elif result.status == "deferred":
            print("Run `athenaeum ingest-answers` to apply it.")
        else:
            print(f"not applied now ({result.status}): {result.message}")
    return 0 if ok else 1


def _answer_classify_client(config: dict):
    """Best-effort ``classify``-knob client for an immediate coordinate answer
    (issue athenaeum#2531) -- built the way ``ingest-answers`` builds its own
    (fail open to ``None``, so the scope-sameness judge is deterministically
    unavailable rather than the answer failing)."""
    from athenaeum.provider import build_llm_client
    from athenaeum.provider_gate import store_allowed_providers

    try:
        return build_llm_client(
            config,
            aspect="compile",
            knob="classify",
            allowed_providers=store_allowed_providers(config),
        )
    except Exception:  # noqa: BLE001 - same offline fallback as ingest-answers
        return None


def _cmd_pending_answers(args: argparse.Namespace) -> int:
    """``athenaeum decisions pending-answers --id <id> | --page <page_id>``.

    Issue athenaeum#2544 AC4: read-only visibility into answer files
    already on disk under ``raw/answers/`` that have NOT yet applied —
    the same scan :func:`_cmd_answer` runs on every write
    (:func:`athenaeum.decision_answers.check_pending_conflicts`), exposed
    directly so a caller can check BEFORE deciding to answer anything, not
    just be warned after the fact. Never mutates.
    """
    from athenaeum.decision_answers import scan_unapplied_answers

    knowledge_root = _resolve_knowledge_root(args)
    as_json = getattr(args, "json", False)

    # The ``decisions`` dispatcher already opened the root's store; ``facade_for`` finds
    # it by identity, as the old path argument did.
    store = facade_for(knowledge_root)
    records = scan_unapplied_answers(store, decision_id=args.id, page_id=args.page)

    if as_json:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "id": args.id,
                    "page": args.page,
                    "answers": [
                        {
                            "decision_id": r.decision_id,
                            "decision_type": r.decision_type,
                            "resolved_at": r.resolved_at,
                            "verdict": r.verdict,
                            "path": str(r.path),
                        }
                        for r in records
                    ],
                }
            )
            + "\n"
        )
        return 0

    if not records:
        print("No unapplied answer files found.")
        return 0
    for r in records:
        print(f"{r.resolved_at}  {r.decision_type:<12}  {r.decision_id}  {r.path}")
        print(f"  verdict: {r.verdict}")
    return 0


def _answer_refusal(
    *,
    as_json: bool,
    decision_id: str,
    decision_type: str,
    errors: list[str],
    error_code: str = "schema_invalid",
    headline: str = "does not satisfy its response schema",
    schema: dict | None = None,
) -> int:
    """Report a refused answer and return the exit code. Writes nothing.

    ``error_code``/``headline`` are the caller's, because the refusals are not
    all the same kind: an unroutable decision TYPE is not a schema violation,
    and reporting it as one sends the reader looking for a malformed answer
    they did not write.
    """
    if as_json:
        payload: dict = {
            "ok": False,
            "decision_id": decision_id,
            "decision_type": decision_type,
            "error_code": error_code,
            "errors": errors,
        }
        if schema is not None:
            payload["response_schema"] = schema
        # Issue athenaeum#2544 AC5: single-line, matching the success path
        # below and `propose-fold --json` — never `indent=2`.
        print(json.dumps(payload), file=sys.stderr)
    else:
        print(
            f"refused: answer for {decision_id} ({decision_type}) {headline}:",
            file=sys.stderr,
        )
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        if schema is not None:
            print(
                "expected shape: " + json.dumps(schema, sort_keys=True),
                file=sys.stderr,
            )
    return 1


def add_decisions_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum decisions`` and its subcommands on ``subparsers``."""
    d_parser = subparsers.add_parser(
        "decisions",
        help=(
            "One unified 'human decisions needed' list — pending questions "
            "AND merges, each tagged by type, every item framed with its "
            "reversibility class, proposed default and response schema. "
            "Modes: list, next, count, scan-retractions, raise-confirmation, "
            "answer, budget, digest, review, challenge-coordinate, migrate, revalidate, "
            "recompare, scrub-pii, propose-fold, provenance, unfold."
        ),
    )
    d_parser.set_defaults(func=cmd_decisions)
    d_parser.description = (
        "With no subcommand, behaves as `athenaeum decisions list` with default options."
    )
    d_sub = d_parser.add_subparsers(dest="decisions_target")

    def _add_common(parser: argparse.ArgumentParser, *, with_proposal: bool) -> None:
        parser.add_argument(
            "--path",
            type=Path,
            default=DEFAULT_KNOWLEDGE_ROOT,
            help="Knowledge directory (default: ~/knowledge)",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON instead of plain text.",
        )
        if with_proposal:
            parser.add_argument(
                "--with-proposal",
                action="store_true",
                help=(
                    "Include the (optional) `**Proposed resolution**` block on question items."
                ),
            )
            parser.add_argument(
                "--include-sensitive",
                action="store_true",
                help=(
                    "Show the proposed value of a field-correction question whose "
                    "field is kept in a vault (default: a redaction marker), and the values "
                    "a privacy question is about (default: left out)."
                ),
            )

    list_p = d_sub.add_parser("list", help="List pending decisions, oldest first; held ones last.")
    _add_common(list_p, with_proposal=True)
    list_p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Truncate to first N (default: 0 = unlimited).",
    )
    global _LIST_PARSER
    _LIST_PARSER = list_p

    next_p = d_sub.add_parser(
        "next", help="Show the oldest pending decision (single block)."
    )
    _add_common(next_p, with_proposal=True)

    count_p = d_sub.add_parser(
        "count",
        help=(
            "Print the decisions a person can answer (`N decisions pending (Q questions, "
            "M merges; oldest Xd)`), then any not offered, held or unanswerable."
        ),
    )
    _add_common(count_p, with_proposal=False)

    scan_p = d_sub.add_parser(
        "scan-retractions",
        help=(
            "Flag any completed merge that relied on a now-retracted source for human review. "
            "Idempotent; never unmerges."
        ),
    )
    _add_common(scan_p, with_proposal=False)

    answer_p = d_sub.add_parser(
        "answer",
        help=(
            "Answer one queue item with a JSON object, validated against that item's published "
            "response_schema. Refuses a schema-invalid answer without writing anything."
        ),
    )
    answer_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    answer_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    answer_p.add_argument("--id", required=True, help="The decision id being answered.")
    answer_p.add_argument(
        "--type",
        required=True,
        help=(
            "The item's decision type, as reported by `athenaeum decisions "
            "list` — it selects the response schema the answer is checked "
            "against."
        ),
    )
    answer_p.add_argument(
        "--answer",
        required=True,
        help=(
            'The answer as a JSON object, e.g. \'{"verdict": "approve"}\'. '
            "Must satisfy the item's response_schema."
        ),
    )
    answer_p.add_argument(
        "--apply",
        choices=("immediate", "deferred"),
        default="immediate",
        help=(
            "immediate (default): after writing the answer record, apply ONLY that one answer file "
            "now and report the outcome (applied / refused with an error code / held). deferred: "
            "only write the record; the next `athenaeum ingest-answers` tick applies it."
        ),
    )
    answer_p.add_argument(
        "--wait",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "For an immediate answer that needs the run lock (coordinate): "
            "block up to SECONDS for it, like `ingest-answers --wait`. If "
            "the lock is still held the answer falls back to deferred and "
            "says so. Default: ATHENAEUM_LOCK_TIMEOUT env, then "
            "librarian.lock_timeout, then 0 (fail fast)."
        ),
    )
    answer_p.add_argument(
        "--refuse-on-pending-conflict",
        action="store_true",
        help=(
            "By default, an unapplied answer file already on disk for this id (or, for a merge, "
            "for another proposal whose sources overlap) is reported as a warning and the new "
            "answer is still written. Pass this to refuse instead — nothing is written."
        ),
    )

    # Issue athenaeum#2530 (design athenaeum#2489 section 4): the answer
    # record's who / where / what-was-shown fields.
    answer_p.add_argument(
        "--shown-fingerprint",
        default="",
        metavar="SHA256",
        help=(
            "The item's `fingerprint` as `athenaeum decisions list --json` "
            "showed it. Makes the record answer_version 2. An answer naming "
            "a fingerprint the item no longer has is refused as `stale`. "
            "Without it the answer applies as unverified on a "
            "competence-routed item and is held for re-confirmation on an "
            "authority-routed one. For a question about a withheld value, `current` "
            "stands for the question as it is now, and prints it."
        ),
    )
    answer_p.add_argument(
        "--include-sensitive",
        action="store_true",
        help="With --shown-fingerprint current, also print the withheld values.",
    )
    answer_p.add_argument(
        "--confirmed-by-owner",
        action="store_true",
        help=(
            "For a script or an agent that runs without a terminal: the owner of the store has "
            "seen this question about a withheld value and has given this answer. Without a "
            "terminal, `not private` and `approve` to such a question are refused unless this is "
            "passed. Never pass it without asking the owner."
        ),
    )
    answer_p.add_argument(
        "--answerer-id",
        default="",
        help="Who decided, e.g. a user name or an agent's name.",
    )
    answer_p.add_argument(
        "--answerer-kind",
        choices=("human", "agent", "unknown"),
        default=None,
        help=(
            "Whether the answerer is a human or an agent (default: unknown). "
            "Needs --answerer-id. An agent answer on an authority-routed "
            "item is refused."
        ),
    )
    answer_p.add_argument(
        "--channel-host",
        default="",
        help="Where the answer was given (default: cli).",
    )
    answer_p.add_argument(
        "--channel-surface",
        default="",
        help=(
            "The surface on that host. Default: `tty` in a terminal, else `no-terminal`, or "
            "`confirmed-by-owner` with that flag. `tty` counts only when there is a terminal."
        ),
    )
    answer_p.add_argument(
        "--evidence-strength",
        choices=("unverified", "asserted", "verified"),
        default=None,
        help="How well the answer is evidenced. Above unverified needs --shown-fingerprint.",
    )
    answer_p.add_argument(
        "--evidence-ref",
        default=None,
        help="A reference for the evidence (needs --evidence-strength).",
    )

    pending_answers_p = d_sub.add_parser(
        "pending-answers",
        help=(
            "Read-only: list unapplied answer files already on disk for a decision id or a page, "
            "with timestamp and verdict. Never mutates."
        ),
    )
    pending_answers_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    pending_answers_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    pending_answers_group = pending_answers_p.add_mutually_exclusive_group(required=True)
    pending_answers_group.add_argument(
        "--id", help="A decision id — list unapplied answer files for this id."
    )
    pending_answers_group.add_argument(
        "--page",
        help=(
            "A wiki page id (comparator id) — list unapplied coordinate/merge "
            "answer files naming this page."
        ),
    )

    budget_p = d_sub.add_parser(
        "budget",
        help=(
            "Report the five effort-budget figures (items/day, per-item context size distribution, "
            "decision time p50/p95, p95 item age, queue depth trend) and flag a sustained breach "
            "prominently."
        ),
    )
    _add_common(budget_p, with_proposal=False)

    digest_p = d_sub.add_parser(
        "digest",
        help=(
            "One-screen poll surface: pending/held counts, per-type surfacing caps and the few "
            "decisions worth answering now. Makes no model call."
        ),
    )
    _add_common(digest_p, with_proposal=False)

    review_p = d_sub.add_parser(
        "review",
        help=(
            "Interactive terminal loop over the digest's actionable decisions: numbered options, "
            "recommended first, skip/quit; answers are recorded with channel cli/tty and the shown "
            "fingerprint. Needs a TTY on stdin (exit 2 otherwise)."
        ),
    )
    review_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )

    challenge_p = d_sub.add_parser(
        "challenge-coordinate",
        help=(
            "Take back a previously answered coordinate decision: puts back the values the answer "
            "replaced, removes the ones it added, reopens every verdict that read them, and takes "
            "back what those verdicts wrote. What somebody changed since is left alone and named. "
            "Exits with 1 when something is left to undo; run it again then."
        ),
    )
    challenge_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    challenge_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    challenge_p.add_argument(
        "answer_id",
        help=(
            "The coordinate decision's id (the same id recorded into "
            "every affected verdict's basis.coord_origins)."
        ),
    )
    _add_lock_args(challenge_p)

    raise_p = d_sub.add_parser(
        "raise-confirmation",
        help=(
            "File a NEW agent-raised 'implemented X without Y, confirm?' item into the "
            "pending-decisions queue — the CLI counterpart of the MCP raise_decision tool's "
            'kind="confirmation" path.'
        ),
    )
    raise_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    raise_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    raise_p.add_argument(
        "--raiser", required=True, help="Who/what narrowed scope (agent name, lane id, ...)."
    )
    raise_p.add_argument("--repo", required=True, help="The owner/repo narrowed in.")
    raise_p.add_argument(
        "--issue-ref",
        dest="issue_ref",
        required=True,
        help="The issue or PR the narrowing relates to.",
    )
    raise_p.add_argument(
        "--narrowed-scope",
        dest="narrowed_scope",
        required=True,
        help="What was narrowed — the scope NOT covered.",
    )
    raise_p.add_argument(
        "--implemented-behavior",
        dest="implemented_behavior",
        required=True,
        help="What was actually built instead.",
    )
    raise_p.add_argument(
        "--alternative",
        required=True,
        help="The road not taken — what a human might have wanted instead.",
    )
    raise_p.add_argument(
        "--question",
        default="",
        help=(
            "Optional checkbox question text. Auto-phrased from the "
            "structured fields above when omitted."
        ),
    )
    raise_p.add_argument(
        "--context",
        default="",
        help=(
            "Optional standalone context. Auto-phrased from the structured "
            "fields above when omitted."
        ),
    )
    raise_p.add_argument(
        "--entity",
        default="",
        help="Optional short human-readable header label. Cosmetic only.",
    )

    migrate_p = d_sub.add_parser(
        "migrate",
        help=(
            "Materialize every pending-merge and pending-question record (resolved and unresolved "
            "alike) into the unified-schema mirror, id and disposition unchanged. Idempotent; "
            "never touches the legacy files or approves/rejects/answers anything."
        ),
    )
    _add_common(migrate_p, with_proposal=False)

    # Issue athenaeum#2456: revalidate/recompare/scrub-pii/propose-fold/
    # provenance moved here from `athenaeum merges`, which had no replacement
    # for these five under `decisions` until then — a straight re-registration
    # of the same subparser-building functions in `_cmd_merges`, onto THIS
    # surface's `d_sub`. Issue athenaeum#2457 then removed the `merges` noun
    # outright, so `d_sub` is now their only registrar. Same flags, same
    # dispatch target functions (see `cmd_decisions` above).
    _add_revalidate_subparser(d_sub)
    _add_recompare_subparser(d_sub)
    _add_scrub_pii_subparser(d_sub)
    _add_propose_fold_subparser(d_sub)
    _add_revoke_merge_rejection_subparser(d_sub)
    _add_provenance_subparser(d_sub)
    _add_unfold_subparser(d_sub)
