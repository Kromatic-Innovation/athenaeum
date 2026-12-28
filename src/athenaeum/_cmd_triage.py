# SPDX-License-Identifier: Apache-2.0
"""``athenaeum triage {run,report,...}`` — agent triage lane CLI (issue athenaeum#1995).

- ``run``     one pass over the unified decision queue
              (:func:`athenaeum.triage.run_triage`): authority items are
              prepared (never answered), competence ``coordinate`` items the
              default researcher resolves are submitted through the
              same ``athenaeum decisions answer`` interface.
              ``--dry-run`` reports what WOULD happen without submitting or
              sampling anything. With ``triage.researcher: page-reader`` (or
              ``--researcher``) a model also reads the pages of the items left
              and recommends an answer (athenaeum#4355); what
              ``triage.auto_settle`` allows is submitted (athenaeum#4361).
- ``report``  read-only summary of the agent-triage calibration channel:
              per the SAME ``calibration summary`` shape
              (:func:`athenaeum.calibration.calibration_summary`), plus the
              confirmed-wrong-in-a-rolling-quarter threshold state
              (:func:`athenaeum.calibration.triage_confirmed_wrong_count` /
              :func:`~athenaeum.calibration.triage_confirmed_wrong_threshold_breached`),
              and the measured agreement with the operator
              (:func:`athenaeum.triage_agreement.agreement_report`).
- ``labels``  the items open in an earlier copy of the store that a person has
              answered since, for the operator to read and prune (athenaeum#4360).
- ``accept-version`` and ``place-audit`` record a person's word on the figures:
              that a new researcher version may count answers an earlier one was
              measured on, and what an overturned audit was about
              (athenaeum#4361).
- ``measure`` runs the page reader on those items against that copy and stores
              how its answers compare (:mod:`athenaeum.triage_measure`).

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
import re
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
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.coordinate_record import page_meta
from athenaeum.decision_answers import settled_verdicts
from athenaeum.spend_settings import resolve_model_rates
from athenaeum.storage import facade_for, load_config, local
from athenaeum.triage import (
    DETERMINISTIC_REF,
    coordinate_request_researcher,
    run_triage,
    settling_now,
)
from athenaeum.triage_agreement import (
    acceptance_row,
    agreement_report,
    append_agreement,
    placement_row,
    read_evidence,
)
from athenaeum.triage_kinds import KIND_MERGE, KINDS
from athenaeum.triage_recommendations import PageMap
from athenaeum.triage_settings import (
    RESEARCHER_PAGE_READER,
    TRIAGE_RESEARCHERS,
    resolve_triage_auto_settle,
    resolve_triage_max_items_per_run,
    resolve_triage_max_usd_per_run,
    resolve_triage_researcher,
)
from athenaeum.triage_settled import OVERTURNED, append_confirmed, held_answers


def _build_reader(
    args: argparse.Namespace, store: Any, config: Any, pages: PageMap, **options: Any
) -> Any:
    """The page reader over *store*, within the limits of *args* and *config*."""
    limit = args.limit
    if limit is None:
        limit = resolve_triage_max_items_per_run(config)
    max_usd = resolve_triage_max_usd_per_run(config)

    from athenaeum._cmd_audit import _load_cache_config_env
    from athenaeum.models import configure_model_rates
    from athenaeum.triage_researcher import build_page_reader

    _load_cache_config_env()  # a model or key set only there counts
    configure_model_rates(resolve_model_rates(config))
    return build_page_reader(
        store,
        first=partial(coordinate_request_researcher, pages=pages),
        config=config,
        max_items=limit,
        max_usd=max_usd,
        pages=pages,
        **options,
    )


def _page_reader(args: argparse.Namespace, store: Any, config: Any) -> Any:
    """The page reader when it is turned on and can be used, else ``None``."""
    chosen = args.researcher or resolve_triage_researcher(config)
    if chosen != RESEARCHER_PAGE_READER:
        return None
    from athenaeum.triage_researcher import PageReaderUnavailable

    try:
        return _build_reader(args, store, config, PageMap(store), dry_run=args.dry_run)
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
        resolve_triage_auto_settle(config)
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
    if report.settling:
        would = "would be settled" if args.dry_run else "settled"
        print(f"without a person: {report.competence_settled} {would}")
        for kind, count in report.settled_by_kind.items():
            print(f"  {kind}: {count}")
        _print_settling([entry for entry in report.settling if entry["why_not"]])
        for reason, count in sorted(report.not_settled.items()):
            print(f"  left to you, {_words(reason)}: {count}")
    if not args.dry_run and (report.competence_absorbed or report.competence_settled):
        print("Run `athenaeum ingest-answers` to apply the absorbed answer(s).")
    return 0


def _print_settling(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        why = f"is not settled now: {_words(entry['why_not'])}" if entry["why_not"] else "may be"
        print(
            f"  {entry['kind']} {entry['answer_class']} {why}; {entry['agreed']} of "
            f"{entry['counted']} answers agree"
        )


def _words(code: str) -> str:
    return code.replace("_", " ")


def _fail(message: object) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _cmd_labels(args: argparse.Namespace) -> int:
    from athenaeum.triage_measure import SnapshotRefused, collect_labels, open_snapshot

    knowledge_root = _resolve_knowledge_root(args)
    live = facade_for(knowledge_root, load_config(knowledge_root))
    try:
        with open_snapshot(args.snapshot.expanduser(), live) as snapshot:
            found = collect_labels(live, snapshot)
            # Never over an existing file: that may be the list already pruned.
            local.export(args.out.expanduser()).create_only(found.text(), private=True)
    except SnapshotRefused as exc:
        return _fail(exc)
    except local.VersionConflict:
        return _fail(f"{args.out} is there already; name a new file")
    except local.LocalRefusal:
        return _fail("--out must be outside the live store and the snapshot")
    unnamed = sum(not label.names_a_person for label in found.labels)
    if args.json:
        summary = {
            "listed": len(found.labels),
            "names_no_person": unnamed,
            "not_listed": found.skipped,
        }
        sys.stdout.write(json.dumps(summary) + "\n")
        return 0
    print(f"{len(found.labels)} answered item(s) listed in {args.out}")
    for reason, count in found.skipped.items():
        print(f"  not listed, {reason.replace('_', ' ')}: {count}")
    print(
        f"{unnamed} of the listed answers name no person; each line says through which "
        "channel the answer came. Read the file and delete every "
        "answer that you did not give yourself, or gave after seeing a recommendation. "
        "What is left counts as yours."
    )
    return 0


def _cmd_measure(args: argparse.Namespace) -> int:
    from athenaeum._cmd_audit import _load_cache_config_env
    from athenaeum.triage_measure import measure, open_snapshot
    from athenaeum.triage_researcher import PageReaderUnavailable, configured_version

    knowledge_root = _resolve_knowledge_root(args)
    # The live store's settings: a model or a limit in the snapshot does not count.
    config = load_config(knowledge_root)
    live = facade_for(knowledge_root, config)
    _load_cache_config_env()  # a model set only there counts
    try:
        with open_snapshot(args.snapshot.expanduser(), live) as snapshot:
            labels_text = local.export(args.labels.expanduser()).read().decode("utf-8")
            report = measure(
                live,
                snapshot,
                labels_text,
                build_reader=lambda pages: _build_reader(
                    args, snapshot, config, pages, spend_store=live
                ),
                researcher_version=configured_version(config),
                config=config,
            )
    except PageReaderUnavailable as exc:
        return _fail(f"the page reader cannot run: {exc}")
    except (ValueError, local.LocalRefusal, FileNotFoundError, IsADirectoryError) as exc:
        return _fail(exc)

    if args.json:
        sys.stdout.write(json.dumps(report.to_dict()) + "\n")
        return 0
    counts = report.to_dict()
    print(
        f"measured: {counts['agree']} agree, {counts['disagree']} differ, "
        f"{counts['declined']} declined, {counts['not_measurable']} not measurable, "
        f"{report.failed} failed, {report.not_reached} not reached; "
        f"{report.already_measured} of {report.listed} measured before"
    )
    print(
        f"labels: {report.refused_lines} line(s) refused, not the store's own record; "
        f"{report.deleted_lines} of the store's own answers deleted from the file"
    )
    print(f"live answers compared: {report.live_rows} new row(s)")
    notional = " at API prices, not billed" if report.cost_billed is False else ""
    print(f"page reader: {report.items_read} read, cost ${report.cost_usd:.4f}{notional}")
    if report.not_reached or report.failed:
        print("Run the same command again to go on with the rest.")
    return 0


def _agreement(store: Any, config: Any) -> dict[str, Any]:
    """The agreement figures of the researcher as it is set up now. Writes nothing."""
    from athenaeum._cmd_audit import _load_cache_config_env
    from athenaeum.triage_measure import live_comparison
    from athenaeum.triage_researcher import configured_version

    _load_cache_config_env()  # a model set only there counts
    evidence = read_evidence(store, unsaved=live_comparison(store, config=config))
    return agreement_report(evidence, researcher_version=configured_version(config), config=config)


def _print_agreement(figures: dict[str, Any]) -> None:
    share, answers = figures["min_agreement"], figures["min_answers"]
    print(
        f"agreement with the operator, {figures['researcher_version']} "
        f"(bar: {share:.0%} of at least {answers} answers)"
    )
    if not figures["figures"] and not figures["kinds"]:
        print("  nothing measured")

    _print_version(figures)
    for other in figures["other_versions"]:
        accepted = ", accepted" if other["accepted"] else ""
        print(f"another version, {other['researcher_version'] or 'unknown'}{accepted}:")
        _print_version(other)
    for audit_id in figures["audits_to_place"]:
        print(
            f"  overturned audit {audit_id} does not say what it was about, so no bar is met; "
            f"settle it with `athenaeum triage place-audit {audit_id}`"
        )
    if figures["damaged_lines"]:
        print(
            f"  {figures['damaged_lines']} ledger line(s) cannot be read; no bar is met "
            "until they are repaired or removed"
        )


def _print_version(figures: dict[str, Any]) -> None:
    """The figures of one researcher version."""

    def bar(entry: dict[str, Any]) -> str:
        met = "bar met" if entry["met"] else "bar not met"
        held = entry["agreed_but_measured_before"]
        more = f" ({held} more agree, but another version was measured on them first)"
        return f"{entry['agreed']} of {entry['counted']} agree, {met}{more if held else ''}"

    for entry in figures["figures"]:
        name = " ".join(
            entry[key] or "unknown" for key in ("kind", "answer_class", "confidence")
        )
        print(
            f"  {name}: {bar(entry)}; {entry['seen_before_answering']} seen before "
            f"answering, {entry['names_no_person']} name no person"
        )
        if "small_and_safe" in entry:
            print(f"    small and safe: {bar(entry['small_and_safe'])}")
        for reason, count in entry["withdrawn"].items():
            print(f"    {count} agreement(s) withdrawn: {_words(reason)}")
    for kind, counts in figures["kinds"].items():
        print(
            f"  {kind}: {counts['declined']} declined, "
            f"{counts['not_measurable']} not measurable, "
            f"{counts['unmeasured']} not measured yet, "
            f"{counts['left_out']} left out of the labels file"
        )


def _typed(prompt: str) -> str:
    """What a person types at a terminal, or ``""``."""
    print(prompt, end="", flush=True)
    try:
        return input().strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _needs_a_terminal() -> int:
    print("error: this takes a person's word, so it needs a terminal on stdin", file=sys.stderr)
    return 2


def _cmd_accept_version(args: argparse.Namespace) -> int:
    """Show the results of the present version and of every other, then take its name."""
    if not sys.stdin.isatty():
        return _needs_a_terminal()
    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    store = facade_for(knowledge_root, config)
    try:
        figures = _agreement(store, config)
    except ValueError as exc:
        return _fail(exc)
    version = figures["researcher_version"]
    if args.version != version:
        return _fail(f"{args.version!r} is not the version set up now, which is {version!r}")
    if not figures["figures"]:
        return _fail("nothing was measured with this version; run `triage measure` first")
    _print_agreement(figures)
    print(
        "Accepting this version lets it count the answers above that another version was "
        "measured on first. It covers what is measured so far, and nothing measured later."
    )
    if _typed(f"Type {version} to accept it: ") != version:
        return _fail("not accepted")
    if _agreement(store, config) != figures:
        return _fail("the figures changed in the meantime; look at them again")
    append_agreement(store, acceptance_row(version))
    print("accepted")
    return 0


def _held_pages(store: Any) -> list[dict[str, Any]]:
    """The answers settled without a person that hold pages, with the names of those."""
    held = held_answers(store)
    names: dict[str, str] = {}
    if held:
        pages = PageMap(store)
        for name in pages.names():
            meta = page_meta(store.pages.read(name).decode("utf-8", errors="replace"))
            names.setdefault(str(meta.get("uid") or ""), name)
    return [
        {
            "id": answer.id,
            "kind": answer.kind,
            "since": answer.at,
            "review": said or "not reviewed",
            "pages": sorted(
                {names[uid] for uid in (*answer.pages, *answer.kept_uids) if uid in names}
                | {f"{name}.md" for name in answer.kept_names}
            ),
        }
        for answer, said in held
    ]


def _held_or_why(store: Any) -> tuple[list[dict[str, Any]] | None, str]:
    """:func:`_held_pages`, or ``None`` and why it cannot be told."""
    try:
        return _held_pages(store), ""
    except (ValueError, KeyError, TypeError) as exc:
        return None, str(exc)


def _cmd_confirm_settled(args: argparse.Namespace) -> int:
    """Take a person's word that an answer triage settled is right."""
    if not sys.stdin.isatty():
        return _needs_a_terminal()
    knowledge_root = _resolve_knowledge_root(args)
    store = facade_for(knowledge_root, load_config(knowledge_root))
    try:
        entry = next((e for e in _held_pages(store) if e["id"] == args.answer_id), None)
    except ValueError as exc:
        return _fail(f"the ledger of settled answers cannot be read: {exc}")
    if entry is None:
        return _fail(f"{args.answer_id!r} is no settled answer that waits to be confirmed")
    if entry["review"] == OVERTURNED and entry["kind"] == KIND_MERGE:
        return _fail(
            "you found this merge wrong; take it back with `athenaeum decisions unfold "
            "<the folded page> --apply`, which also frees the pages once each is restored"
        )
    if entry["review"] == OVERTURNED:
        return _fail(
            "you found this answer wrong; take it back with "
            f"`athenaeum decisions challenge-coordinate {args.answer_id}`, which also names "
            "what is left of it and frees the pages once nothing is"
        )
    print(f"answer {entry['id']}, settled {entry['since'][:10]}, about {', '.join(entry['pages'])}")
    for said in settled_verdicts(store, args.answer_id):
        print(f"  it says: {said}")
    if _typed("Type yes if it is right: ") != "yes":
        return _fail("nothing was recorded")
    append_confirmed(store, args.answer_id)
    print("confirmed; its pages may be folded automatically again")
    return 0


def _cmd_place_audit(args: argparse.Namespace) -> int:
    """Record what an overturned audit was about, when its sample does not say."""
    if not sys.stdin.isatty():
        return _needs_a_terminal()
    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    store = facade_for(knowledge_root, config)
    evidence = read_evidence(store)
    sample = evidence.unplaced.get(args.audit_id)
    if sample is None:
        return _fail(f"{args.audit_id!r} is not an overturned audit that waits to be placed")
    named = re.match(r"decided_by: agent:([^;\s]+)", str(sample.get("reason") or ""))
    kind = str(sample.get("item_kind") or args.kind or "")
    version = str(
        sample.get("researcher_version") or args.researcher or (named.group(1) if named else "")
    )
    if not kind or not version:
        return _fail("the sample does not say it; give --kind and --researcher")
    known = {str(r["researcher_version"]) for r in evidence.rows} | {
        _agreement(store, config)["researcher_version"],
        DETERMINISTIC_REF,
    }
    if version not in known:
        return _fail(f"{version!r} is no known researcher; known: {', '.join(sorted(known))}")
    if named and named.group(1) in known and named.group(1) != version:
        return _fail(f"the sample says that {named.group(1)!r} gave the answer")
    print(f"overturned audit {args.audit_id}, about item {sample.get('proposal_id', 'unknown')}")
    print(f"  it will count as a disagreement of {version} on {kind}, in every class")
    if _typed("Type yes to record that: ") != "yes":
        return _fail("nothing was recorded")
    append_agreement(store, placement_row(args.audit_id, kind=kind, researcher_version=version))
    print("recorded")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    wiki_root = _resolve_wiki_root(args)
    # A read-only report over the root's store (athenaeum#3919).
    config = load_config(wiki_root.parent)
    store = facade_for(wiki_root.parent, config)
    summary = calibration_summary(store)
    triage_bucket = summary.get(TRIAGE_TIER_NAME, {})
    confirmed_wrong = triage_confirmed_wrong_count(store)
    breached = triage_confirmed_wrong_threshold_breached(store)
    by_kind = triage_summary_by_kind(store)
    try:
        figures = _agreement(store, config)
        held, unreadable = _held_or_why(store)
        settling = settling_now(
            store, config, measured=resolve_triage_researcher(config) == RESEARCHER_PAGE_READER
        )
    except ValueError as exc:  # an unusable setting
        return _fail(exc)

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
                    "agreement": figures,
                    "settling": settling,
                    "held": held,
                    **({"held_error": unreadable} if unreadable else {}),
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
    _print_agreement(figures)
    print(f"without a person: {'' if settling else 'nothing, triage.auto_settle is empty'}")
    _print_settling(settling)
    if unreadable:
        print(
            f"held pages: {unreadable}. Until that is repaired every page is held from "
            "automatic folds"
        )
    if held:
        print("held from automatic folds until you confirm or take back the answer:")
    for entry in held or ():
        print(
            f"  answer {entry['id']}, since {entry['since'][:10]}, {entry['review']}: "
            + ", ".join(entry["pages"])
        )
    return 0


def _cmd_triage_dispatch(args: argparse.Namespace) -> int:
    target = getattr(args, "triage_target", None)
    if target == "run":
        return _cmd_run(args)
    if target == "report":
        return _cmd_report(args)
    if target == "labels":
        return _cmd_labels(args)
    if target == "measure":
        return _cmd_measure(args)
    if target == "accept-version":
        return _cmd_accept_version(args)
    if target == "place-audit":
        return _cmd_place_audit(args)
    if target == "confirm-settled":
        return _cmd_confirm_settled(args)
    print(
        "usage: athenaeum triage "
        "{run,report,labels,measure,accept-version,place-audit,confirm-settled} [...]",
        file=sys.stderr,
    )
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
            "answer` interface. Modes: run, report, labels, measure, accept-version, "
            "place-audit, confirm-settled."
        ),
    )
    t_parser.set_defaults(func=_cmd_triage_dispatch)
    t_sub = t_parser.add_subparsers(dest="triage_target")

    run_p = t_sub.add_parser(
        "run",
        help=(
            "Walk the pending-decisions queue once: prepare authority "
            "items for the human, submit whatever the default researcher "
            "resolves and what triage.auto_settle allows, and store what a "
            "researcher only recommends."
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
            "confirmed-wrong-in-a-rolling-quarter threshold state and how often the page "
            "reader matched your own answers, per kind of item."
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

    labels_p = t_sub.add_parser(
        "labels",
        help=(
            "List the items that are open in an earlier copy of the store and that a person "
            "has answered since, one JSON object per line, for `triage measure`. An answer "
            "whose record names no person is listed and marked. Reading the file and deleting "
            "every answer you did not give yourself is your job: what is left counts as "
            "yours. Makes no model call and writes only the output file."
        ),
    )
    measure_p = t_sub.add_parser(
        "measure",
        help=(
            "Run the page reader on the items of a labels file against the earlier copy, and "
            "store how its answers compare with yours. Reading and pruning the labels file "
            "first is your job: every line left counts as your own answer. Calls a model "
            "under the same limits as `triage run`; run it again to go on after a limit."
        ),
    )
    for parser in (labels_p, measure_p):
        parser.add_argument(
            "--path",
            type=Path,
            default=DEFAULT_KNOWLEDGE_ROOT,
            help="Knowledge directory of the live store (default: ~/knowledge)",
        )
        parser.add_argument(
            "--snapshot",
            type=Path,
            required=True,
            metavar="ROOT",
            help=(
                "An earlier copy of the store, from before the items were answered. Opened "
                "read-only."
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON instead of plain text.",
        )
    labels_p.add_argument(
        "--out",
        type=Path,
        required=True,
        metavar="FILE",
        help=(
            "The file to write, readable by you alone, since it holds your answers. It must "
            "not exist, and must lie outside both stores."
        ),
    )
    labels_p.set_defaults(func=_cmd_labels)
    measure_p.add_argument(
        "--labels",
        type=Path,
        required=True,
        metavar="FILE",
        help=(
            "The file `triage labels` wrote, after you have deleted lines from it. A line "
            "that was added or changed is refused and counted."
        ),
    )
    measure_p.add_argument(
        "--limit",
        type=_count,
        metavar="N",
        help="Most items the page reader reads, in place of triage.max_items_per_run.",
    )
    measure_p.set_defaults(func=_cmd_measure)

    accept_p = t_sub.add_parser(
        "accept-version",
        help=(
            "Accept the page reader's present version after seeing its results next to those "
            "of every other version. Until then, answers that another version was measured on "
            "first do not count for it. Needs a terminal, and asks for the version by name."
        ),
    )
    accept_p.add_argument(
        "version", help="The version set up now, as `triage report` names it."
    )
    accept_p.set_defaults(func=_cmd_accept_version)
    place_p = t_sub.add_parser(
        "place-audit",
        help=(
            "Say what an overturned triage audit was about when its sample does not. While "
            "one is open, no bar is met; `triage report` names it. It then counts as a "
            "disagreement for that kind and researcher. Needs a terminal."
        ),
    )
    place_p.add_argument("audit_id", help="The audit, as `triage report` names it.")
    place_p.add_argument("--kind", choices=KINDS, help="The kind of item it was about.")
    place_p.add_argument(
        "--researcher",
        metavar="VERSION",
        help="Who gave the answer, when the sample does not say.",
    )
    place_p.set_defaults(func=_cmd_place_audit)
    confirm_p = t_sub.add_parser(
        "confirm-settled",
        help=(
            "Confirm an answer that triage settled without a person and that was not sampled. "
            "Its pages may then be folded automatically again. `triage report` lists such "
            "answers. Shows the answer first, and needs a terminal."
        ),
    )
    confirm_p.add_argument("answer_id", help="The answer, as `triage report` names it.")
    confirm_p.set_defaults(func=_cmd_confirm_settled)
    for parser in (accept_p, place_p, confirm_p):
        parser.add_argument(
            "--path",
            type=Path,
            default=DEFAULT_KNOWLEDGE_ROOT,
            help="Knowledge directory (default: ~/knowledge)",
        )


__all__ = ["add_triage_subparser"]
