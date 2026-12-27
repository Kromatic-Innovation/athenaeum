# SPDX-License-Identifier: Apache-2.0
"""``athenaeum triage {run,report}`` — agent triage lane CLI (issue athenaeum#1995).

- ``run``     one pass over the unified decision queue
              (:func:`athenaeum.triage.run_triage`): authority items are
              prepared (never answered), competence ``question`` items are
              offered to the default researcher and submitted through the
              same ``athenaeum decisions answer`` interface when resolved.
              ``--dry-run`` reports what WOULD happen without submitting or
              sampling anything. With ``triage.researcher: page-reader`` (or
              ``--researcher``) a model also reads the pages of the items left
              and recommends an answer (athenaeum#4355).
- ``report``  read-only summary of the agent-triage calibration channel:
              per the SAME ``calibration summary`` shape
              (:func:`athenaeum.calibration.calibration_summary`), plus the
              confirmed-wrong-in-a-rolling-quarter threshold state
              (:func:`athenaeum.calibration.triage_confirmed_wrong_count` /
              :func:`~athenaeum.calibration.triage_confirmed_wrong_threshold_breached`).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import
cost down.
"""

from __future__ import annotations

import argparse
import json
import sys
from functools import partial
from pathlib import Path
from typing import Any

from athenaeum._cli_shared import _resolve_knowledge_root, _resolve_wiki_root
from athenaeum.calibration import (
    CONFIRMED_WRONG_QUARTER_THRESHOLD,
    TRIAGE_TIER_NAME,
    calibration_summary,
    triage_confirmed_wrong_count,
    triage_confirmed_wrong_threshold_breached,
    triage_summary_by_kind,
)
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT, resolve_model_rates
from athenaeum.storage import facade_for, load_config
from athenaeum.triage import coordinate_request_researcher, run_triage
from athenaeum.triage_recommendations import PageMap
from athenaeum.triage_settings import (
    RESEARCHER_PAGE_READER,
    TRIAGE_RESEARCHERS,
    resolve_triage_max_items_per_run,
    resolve_triage_max_usd_per_run,
    resolve_triage_researcher,
)


def _page_reader(args: argparse.Namespace, store: Any, config: Any) -> Any:
    """The page reader when it is turned on and can be used, else ``None``."""
    chosen = args.researcher or resolve_triage_researcher(config)
    if chosen != RESEARCHER_PAGE_READER:
        return None
    limit = args.limit
    if limit is None:
        limit = resolve_triage_max_items_per_run(config)
    max_usd = resolve_triage_max_usd_per_run(config)

    from athenaeum._cmd_audit import _load_cache_config_env
    from athenaeum.models import configure_model_rates
    from athenaeum.triage_researcher import PageReaderUnavailable, build_page_reader

    _load_cache_config_env()  # a model or key set only there counts
    configure_model_rates(resolve_model_rates(config))
    pages = PageMap(store)
    try:
        return build_page_reader(
            store,
            first=partial(coordinate_request_researcher, pages=pages),
            config=config,
            max_items=limit,
            max_usd=max_usd,
            dry_run=args.dry_run,
            pages=pages,
        )
    except PageReaderUnavailable as exc:
        print(
            f"triage: the page reader cannot run: {exc}. "
            "Using the deterministic researcher.",
            file=sys.stderr,
        )
        return None


def _cmd_run(args: argparse.Namespace) -> int:
    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    # athenaeum#3855: the queue, answer and budget ledger writes run under the store.
    store = facade_for(knowledge_root, config)
    try:
        researcher = _page_reader(args, store, config)
    except ValueError as exc:  # an unusable setting, or an unknown provider
        print(f"error: {exc}", file=sys.stderr)
        return 1
    report = run_triage(store, config=config, researcher=researcher, dry_run=args.dry_run)

    if args.json:
        sys.stdout.write(json.dumps(report.to_dict()) + "\n")
        return 0

    print(
        f"triage pass: {report.authority_prepared} prepared for human "
        f"(authority), {report.competence_absorbed} absorbed, "
        f"{report.competence_escalated} escalated to human (competence), "
        f"{report.refused} refused, {report.competence_recommended} recommended, "
        f"{report.competence_failed} failed, {report.competence_skipped} skipped "
        f"({report.answer_check_failed} unreadable answers), "
        f"{report.quotes_dropped} quotes dropped"
        + (" [dry-run]" if args.dry_run else "")
    )
    read = "would be read" if args.dry_run else "read"
    notional = " at API prices, not billed" if report.cost_billed is False else ""
    print(
        f"page reader: {report.items_read} {read}, "
        f"{report.competence_recommended} recommended, "
        f"{report.competence_declined} declined, {report.competence_failed} failed, "
        f"{report.competence_absorbed} resolved, "
        f"{report.competence_not_reached} not reached, "
        f"cost ${report.cost_usd:.4f}{notional}"
    )
    if not args.dry_run and report.competence_absorbed:
        print("Run `athenaeum ingest-answers` to apply the absorbed answer(s).")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    wiki_root = _resolve_wiki_root(args)
    # A read-only report over the root's store (athenaeum#3919).
    store = facade_for(wiki_root.parent)
    summary = calibration_summary(store)
    triage_bucket = summary.get(TRIAGE_TIER_NAME, {})
    confirmed_wrong = triage_confirmed_wrong_count(store)
    breached = triage_confirmed_wrong_threshold_breached(store)
    by_kind = triage_summary_by_kind(store)

    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "tier": TRIAGE_TIER_NAME,
                    **triage_bucket,
                    "by_kind": by_kind,
                    "confirmed_wrong_rolling_quarter": confirmed_wrong,
                    "confirmed_wrong_threshold": CONFIRMED_WRONG_QUARTER_THRESHOLD,
                    "confirmed_wrong_threshold_breached": breached,
                }
            )
            + "\n"
        )
        return 0

    print(
        f"agent-triage calibration: sampled={triage_bucket.get('sampled', 0)} "
        f"reviewed={triage_bucket.get('reviewed', 0)} "
        f"overturned={triage_bucket.get('overturned', 0)}"
    )
    for kind, counts in sorted(by_kind.items()):
        print(
            f"  {kind}: sampled={counts['sampled']} "
            f"reviewed={counts['reviewed']} overturned={counts['overturned']}"
        )
    flag = " — REVIEW TRIPPED" if breached else ""
    print(
        f"confirmed-wrong (rolling quarter): {confirmed_wrong} / "
        f"{CONFIRMED_WRONG_QUARTER_THRESHOLD}{flag}"
    )
    return 0


def _cmd_triage_dispatch(args: argparse.Namespace) -> int:
    target = getattr(args, "triage_target", None)
    if target == "run":
        return _cmd_run(args)
    if target == "report":
        return _cmd_report(args)
    print("usage: athenaeum triage {run,report} [...]", file=sys.stderr)
    return 2


def _count(text: str) -> int:
    """Argparse type for a whole number of zero or more."""
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def add_triage_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum triage`` and its subcommands on *subparsers*."""
    t_parser = subparsers.add_parser(
        "triage",
        help=(
            "Agent triage lane over the unified decision queue: prepares authority items for the "
            "human, absorbs research-resolvable competence items through the same `decisions "
            "answer` interface. Modes: run, report."
        ),
    )
    t_parser.set_defaults(func=_cmd_triage_dispatch)
    t_sub = t_parser.add_subparsers(dest="triage_target")

    run_p = t_sub.add_parser(
        "run",
        help=(
            "Walk the pending-decisions queue once: prepare authority "
            "items for the human, submit whatever the default researcher "
            "resolves, and store what a researcher only recommends."
        ),
    )
    run_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    run_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Report what would happen without submitting, sampling or storing anything, "
            "and without calling a model."
        ),
    )
    run_p.add_argument(
        "--researcher",
        choices=TRIAGE_RESEARCHERS,
        help="Who to ask, in place of the triage.researcher setting.",
    )
    run_p.add_argument(
        "--limit",
        type=_count,
        metavar="N",
        help="Most items the page reader reads, in place of triage.max_items_per_run.",
    )
    run_p.set_defaults(func=_cmd_run)

    report_p = t_sub.add_parser(
        "report",
        help=(
            "Read-only agent-triage calibration summary, including the "
            "confirmed-wrong-in-a-rolling-quarter threshold state."
        ),
    )
    report_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    report_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    report_p.set_defaults(func=_cmd_report)


__all__ = ["add_triage_subparser"]
