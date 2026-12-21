# SPDX-License-Identifier: Apache-2.0
"""``athenaeum measure {shadow-linkage,backlog-price,ordinary-night,
shadow-parity,coordinate-coverage,push-floor-sweep}`` — issues athenaeum#713,
athenaeum#1333, athenaeum#1944, athenaeum#3738.

Six read-only measurement-pack subcommands. The first three are one per
artifact the v6 comparator slice (child of athenaeum#709) is gated on:

- ``shadow-linkage``    :mod:`athenaeum.shadow_linkage` — shadow-mode
                         complete-linkage cluster population, zero LLM calls.
- ``backlog-price``     :mod:`athenaeum.backlog_price_sheet` — backlog price
                         sheet + decision-inflow sensitivity table.
- ``ordinary-night``    :mod:`athenaeum.ordinary_night_table` — ordinary-night
                         steady-state table, closes-or-not verdict.

All three of the above: read-only against the live store (no wiki write, no
``_pending_merges.md`` mutation, no reindex), write/append their dated
snapshot into ``docs/measurements/memory-model-measurements.md`` unless ``--dry-run`` was
passed, and print a machine-readable summary with ``--json``.

The fourth is a DIFFERENT shape (issue athenaeum#1333, C4-retirement gate
athenaeum#1256), so it does not go through :func:`_add_common`:

- ``shadow-parity``     :mod:`athenaeum.shadow_parity` — runs the C4 detector
                         and the cluster comparator over the SAME corpus and
                         reports their verdict agreement + call multiplier.
                         Takes ``--cases`` (a corpus YAML, repeatable) rather
                         than the live ``--path`` knowledge root — the
                         live-corpus route is a SEPARATE issue (athenaeum#1258)
                         and is not wired here. Writes its dated report under
                         ``measurements/``, not ``docs/``. Unless ``--dry-run``
                         is passed, it makes real paid LLM calls (both lanes),
                         so it also takes ``--max-usd``.

The fifth is also a different shape (issue athenaeum#1944, the athenaeum#1256
coverage gate's zero-spend measurement): it writes nothing (no
``docs/measurements/`` snapshot, no ``measurements/`` report) and always
builds no LLM client:

- ``coordinate-coverage`` :mod:`athenaeum.coordinate_coverage` — per-type
                         ``subject``/``claimed_scope``/``valid_from``/
                         ``valid_until`` coverage counts over ``--path/wiki``,
                         plus an optional Gate 1 ``subject`` relation
                         distribution over a subject-population report's
                         pairs (``--pairs-from-report``) and/or a raw
                         auto-memory clusters file's within-cluster pairs
                         (``--clusters``). Output is counts only — no page
                         names or uids.

The sixth (athenaeum#3738, slice S4 of the push design) also writes nothing
and builds no LLM client:

- ``push-floor-sweep``  :mod:`athenaeum.push_floor_sweep` — replays a
                         push-ledger file under a grid of candidate relevance
                         floors against a recall-metrics gold set and reports
                         coverage, pushed-irrelevant share and pushed tokens
                         per backend, population and floor. Counts, rates and
                         floor values only.

Factoring rule (L5 presentation): mirrors :mod:`athenaeum._cmd_push_metrics`'s
shape exactly — one ``_cmd_measure.py`` for the whole small command family,
registering via ``add_measure_subparser``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from athenaeum._cli_shared import read_store
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import content_reader_for, dir_view, facade_for
from athenaeum.storage import local as _local_storage


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    parser.add_argument(
        "--docs-path",
        type=Path,
        default=Path("docs/measurements/memory-model-measurements.md"),
        help="Where the snapshot section is written/appended "
        "(default: docs/measurements/memory-model-measurements.md).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and display the measurement without writing to --docs-path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )


def _add_cache_dir(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the spend ledger "
        "(default: ATHENAEUM_CACHE_DIR env or ~/.cache/athenaeum)",
    )


def _add_summary_log(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--summary-log",
        type=Path,
        default=None,
        help="Path to a nightly log file containing 'librarian-run-summary' "
        "lines, used to derive wall-clock/file. Omit to report wall-clock "
        "figures as not-yet-measurable (no fabricated figure).",
    )


def _add_override_arg(
    parser: argparse.ArgumentParser,
    flag: str,
    *,
    arg_type: type,
    quantity: str,
    rederive_from: str,
    source_field: str,
) -> None:
    """Add one operator-supplied-override CLI flag (issue athenaeum#1285).

    Every override in the ``measure`` family shares this exact shape: a
    nullable value the operator may supply directly; when omitted, the
    underlying artifact module (:mod:`athenaeum.backlog_price_sheet` /
    :mod:`athenaeum.ordinary_night_table`) re-derives it and records the
    provenance in ``<source_field>``; when supplied, the snapshot records
    ``<source_field>=operator-supplied``. Declared once here instead of once
    per subcommand.
    """
    parser.add_argument(
        flag,
        type=arg_type,
        default=None,
        help=(
            f"Operator-supplied override for {quantity}. Omit to re-derive it "
            f"from {rederive_from} (default). "
            f"When supplied, the snapshot records {source_field}=operator-supplied."
        ),
    )


def _read_summary_log(path: Path | None) -> list:
    if path is None:
        return []
    from athenaeum.run_summary_log import parse_run_summary_log

    return parse_run_summary_log(path)


def cmd_shadow_linkage(args: argparse.Namespace) -> int:
    from athenaeum import shadow_linkage

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    result = shadow_linkage.run_shadow_linkage(facade_for(knowledge_root))

    docs_path = _local_storage.probe(args.docs_path.expanduser()).resolved
    written = False
    if not args.dry_run:
        try:
            shadow_linkage.write_snapshot(result, docs_path=docs_path)
            written = True
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.json:
        payload = result.to_dict()
        payload["dry_run"] = args.dry_run
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        line = (
            "dry run: no snapshot written (pass without --dry-run to write)"
            if args.dry_run
            else f"snapshot written to: {docs_path}"
        )
        print(
            f"candidate_file_count: {result.candidate_file_count}\n"
            f"threshold: {result.threshold:.4f}\n"
            f"complete-linkage clusters: {result.complete_linkage.cluster_count} "
            f"(pairs: {result.complete_linkage.comparator_pair_count})\n"
            f"single-linkage components: {result.single_linkage.cluster_count} "
            f"(pairs: {result.single_linkage.comparator_pair_count})\n"
            f"{line}"
        )
    return 0 if (written or args.dry_run) else 1


def cmd_backlog_price(args: argparse.Namespace) -> int:
    from athenaeum import backlog_price_sheet

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    summary_records = _read_summary_log(args.summary_log)

    result = backlog_price_sheet.build_price_sheet(
        facade_for(knowledge_root),
        cache_dir=args.cache_dir,
        summary_log_records=summary_records,
        prefilter_excluded_fraction=args.prefilter_excluded_fraction,
        human_daily_budget=args.human_daily_budget,
        six_month_days=args.six_month_days,
        backlog_count=args.backlog_count,
        calls_per_file=args.calls_per_file,
        wall_clock_per_file_seconds=args.wall_clock_per_file_seconds,
    )

    docs_path = _local_storage.probe(args.docs_path.expanduser()).resolved
    written = False
    if not args.dry_run:
        try:
            backlog_price_sheet.write_snapshot(result, docs_path=docs_path)
            written = True
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.json:
        payload = result.to_dict()
        payload["dry_run"] = args.dry_run
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        line = (
            "dry run: no snapshot written (pass without --dry-run to write)"
            if args.dry_run
            else f"snapshot written to: {docs_path}"
        )
        print(
            f"backlog_count: {result.backlog_count}\n"
            f"cost_without_prefilter_usd: ${result.cost_without_prefilter_usd:.2f}\n"
            f"calls_per_file: {result.calls_per_file} [{result.calls_per_file_source}]\n"
            f"wall_clock_per_file_seconds: {result.wall_clock_per_file_seconds} "
            f"[{result.wall_clock_source}]\n"
            f"{line}"
        )
    return 0 if (written or args.dry_run) else 1


def cmd_ordinary_night(args: argparse.Namespace) -> int:
    from athenaeum import ordinary_night_table as ont

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    summary_records = _read_summary_log(args.summary_log)

    comparator_pairs_per_night = args.comparator_pairs_per_night
    if (
        comparator_pairs_per_night is None
        and args.comparator_pair_count is not None
        and args.comparator_amortization_nights > 0
    ):
        comparator_pairs_per_night = (
            args.comparator_pair_count / args.comparator_amortization_nights
        )
    if comparator_pairs_per_night is None:
        comparator_pairs_per_night = 0.0

    amortized = ont.AmortizedLoadAssumptions(
        comparator_pairs_per_night=comparator_pairs_per_night,
        comparator_calls_per_pair=args.comparator_calls_per_pair,
        comparator_seconds_per_pair=args.comparator_seconds_per_pair,
        ttl_recheck_calls_per_night=args.ttl_recheck_calls_per_night,
        ttl_recheck_seconds_per_night=args.ttl_recheck_seconds_per_night,
        invalidation_wave_calls_per_night=args.invalidation_wave_calls_per_night,
        invalidation_wave_seconds_per_night=args.invalidation_wave_seconds_per_night,
        audit_sampling_calls_per_night=args.audit_sampling_calls_per_night,
        audit_sampling_seconds_per_night=args.audit_sampling_seconds_per_night,
    )

    result = ont.build_ordinary_night_table(
        facade_for(knowledge_root),
        cache_dir=args.cache_dir,
        summary_log_records=summary_records,
        amortized=amortized,
        nights_in_wave=args.nights_in_wave,
        total_nights=args.total_nights,
        intake_window_days=args.intake_window_days,
        calls_per_file=args.calls_per_file,
        files_per_day=args.files_per_day,
        wall_clock_per_file_seconds=args.wall_clock_per_file_seconds,
    )

    docs_path = _local_storage.probe(args.docs_path.expanduser()).resolved
    if not args.dry_run:
        ont.write_snapshot(result, docs_path=docs_path)

    if args.json:
        payload = result.to_dict()
        payload["dry_run"] = args.dry_run
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        line = (
            "dry run: no snapshot written (pass without --dry-run to write)"
            if args.dry_run
            else f"snapshot written to: {docs_path}"
        )
        print(
            f"verdict: {result.verdict}\n"
            f"files_per_day: {result.files_per_day:.3f}\n"
            f"nightly_calls_total: {result.nightly_calls_total} "
            f"vs budget {result.nightly_call_budget}\n"
            f"nightly_seconds_total: {result.nightly_seconds_total} "
            f"vs window {result.nightly_window_seconds}\n"
            f"{line}"
        )
    return 0


def cmd_shadow_parity(args: argparse.Namespace) -> int:
    """``athenaeum measure shadow-parity`` (issue athenaeum#1333).

    Unlike the three subcommands above, this one is NOT a live-corpus
    measurement yet: ``--cases`` (a corpus YAML, repeatable) is the only
    supported input. ``--path`` is reserved for the live-corpus route,
    which is a separate issue (athenaeum#1258) and is deliberately not wired
    here — faking it would hide that gap instead of naming it.
    """
    if not args.cases:
        print(
            "error: --cases is required — the live-corpus route (--path) is "
            "athenaeum#1258 and is not wired here",
            file=sys.stderr,
        )
        return 2

    from athenaeum import shadow_parity

    cases: list[shadow_parity.ParityCase] = []
    for cases_path in args.cases:
        resolved = _local_storage.probe(cases_path.expanduser()).resolved
        cases.extend(shadow_parity.load_parity_cases(resolved))

    with _local_storage.temp(prefix="athenaeum-shadow-parity-") as scratch:
        workdir = scratch.path

        if args.dry_run:
            projection = shadow_parity.project_shadow_parity(
                cases, workdir=workdir, reader=content_reader_for(workdir)
            )
            if args.json:
                sys.stdout.write(json.dumps(projection.to_dict()) + "\n")
            else:
                mult = (
                    f"{projection.projected_multiplier:.3f}"
                    if projection.projected_multiplier is not None
                    else "n/a"
                )
                print(
                    f"projected_detector_calls: {projection.projected_detector_calls}\n"
                    f"projected_comparator_calls: {projection.projected_comparator_calls}\n"
                    f"projected_multiplier: {mult}\n"
                    f"projected_cost_usd: ${projection.projected_cost_usd_lower:.4f} - "
                    f"${projection.projected_cost_usd_upper:.4f}\n"
                    "dry run: nothing written (pass without --dry-run to run for real)"
                )
            return 0

        from athenaeum.provider import build_llm_client

        # Two SEPARATE client seams (issue athenaeum#1333) -- each call
        # constructs its own client instance so the detector and comparator
        # lanes stay independently stubbable/swappable, matching
        # run_shadow_parity's own two-argument contract.
        detector_client = build_llm_client(None, aspect="compile")
        comparator_client = build_llm_client(None, aspect="compile")

        report = shadow_parity.run_shadow_parity(
            cases,
            detector_client=detector_client,
            comparator_client=comparator_client,
            max_usd=args.max_usd,
            workdir=dir_view(workdir),
        )

    out_dir = _local_storage.probe(args.out.expanduser()).resolved
    written_path = shadow_parity.write_report(report, out_dir=out_dir)

    if args.json:
        payload = report.to_dict()
        payload["written_to"] = str(written_path)
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        banner = f"PARTIAL — {report.abort_reason}\n" if report.aborted else ""
        mult = f"{report.call_multiplier:.3f}" if report.call_multiplier is not None else "n/a"
        rate = report.matrix.agreement_rate
        rate_str = f"{rate:.3f}" if rate is not None else "n/a"
        print(
            f"{banner}"
            f"detector_calls: {report.detector_calls}\n"
            f"comparator_calls: {report.comparator_calls}\n"
            f"call_multiplier: {mult}\n"
            f"agreement_rate: {rate_str}\n"
            f"cost_usd: ${report.cost_usd:.4f}\n"
            f"report written to: {written_path}"
        )
    return 1 if report.aborted else 0


def cmd_coordinate_coverage(args: argparse.Namespace) -> int:
    """``athenaeum measure coordinate-coverage`` (issue athenaeum#1944).

    Read-only, zero-spend, builds no LLM client. Per-type dimension
    coverage over ``--path/wiki`` always; the two Gate 1 ``subject``
    relation-distribution measurements are each computed only when their
    own flag is passed (``--pairs-from-report`` / ``--clusters``).
    """
    from athenaeum.coordinate_coverage import (
        measure_coordinate_coverage,
        raw_member_subject_coverage_from_clusters,
        subject_relation_counts_from_clusters,
        subject_relation_counts_from_report,
    )

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    # An invalid storage config stopped no read-only command before: the readers get a
    # store over the default layout (an empty configuration) rather than none.
    store = read_store(lambda: facade_for(knowledge_root), None)
    if store is None:
        store = facade_for(knowledge_root, {})

    report = measure_coordinate_coverage(store)

    if args.pairs_from_report is not None:
        report.pair_relation_counts = subject_relation_counts_from_report(
            store, _local_storage.probe(args.pairs_from_report.expanduser()).resolved
        )

    if args.clusters is not False:
        clusters_path = (
            _local_storage.probe(args.clusters.expanduser()).resolved
            if isinstance(args.clusters, Path)
            else None
        )
        report.cluster_relation_counts = subject_relation_counts_from_clusters(
            store, clusters_path
        )
        # Issue athenaeum#1946 AC1: raw-member subject coverage (present/
        # undeterminable/absent), the same --clusters flag.
        report.raw_member_subject_coverage = raw_member_subject_coverage_from_clusters(
            store, clusters_path
        )

    if args.json:
        sys.stdout.write(json.dumps(report.to_dict()) + "\n")
    else:
        totals = report.all_pages_total()
        print(f"all: {totals.pages} page(s)")
        print(
            f"  subject: real={totals.subject_real} "
            f"undeterminable={totals.subject_undeterminable} "
            f"absent={totals.subject_absent}"
        )
        print(
            f"  claimed_scope={totals.claimed_scope} "
            f"valid_from={totals.valid_from} valid_until={totals.valid_until}"
        )
        print(f"no_frontmatter: {report.no_frontmatter}")
        for type_name in sorted(report.by_type):
            cov = report.by_type[type_name]
            print(
                f"{type_name}: {cov.pages} page(s), subject real="
                f"{cov.subject_real} undeterminable={cov.subject_undeterminable} "
                f"absent={cov.subject_absent}, claimed_scope={cov.claimed_scope}, "
                f"valid_from={cov.valid_from}, valid_until={cov.valid_until}"
            )
        if report.pair_relation_counts is not None:
            print(f"pair_relation_counts (subject): {report.pair_relation_counts}")
        if report.cluster_relation_counts is not None:
            print(f"cluster_relation_counts (subject): {report.cluster_relation_counts}")
        if report.raw_member_subject_coverage is not None:
            print(f"raw_member_subject_coverage: {report.raw_member_subject_coverage}")
    return 0


def cmd_push_floor_sweep(args: argparse.Namespace) -> int:
    """``athenaeum measure push-floor-sweep`` (athenaeum#3738). Read-only."""
    import yaml

    from athenaeum import push_floor_sweep, recall_metrics

    try:
        gold = recall_metrics.load_gold_set(args.gold_set)
        rows = push_floor_sweep.read_ledger_file(args.push_ledger)
        causes = (
            push_floor_sweep.load_cause_labels(args.causes) if args.causes is not None else None
        )
        grids = push_floor_sweep.parse_floor_specs(args.floor or [])
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"athenaeum measure push-floor-sweep: {exc}", file=sys.stderr)
        return 2
    populations = push_floor_sweep.populations_from_transcripts(
        gold, projects_root=args.projects_root
    )
    report = push_floor_sweep.sweep_push_floors(
        gold,
        rows,
        causes=causes,
        populations=populations,
        grids=grids,
        resamples=args.resamples,
        seed=args.seed,
    ).to_dict()
    if args.json:
        sys.stdout.write(json.dumps(report, separators=(",", ":")) + "\n")
    else:
        sys.stdout.write(push_floor_sweep.render_markdown(report))
    return 0


def add_measure_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum measure`` and its five subcommands on ``subparsers``."""
    m_parser = subparsers.add_parser(
        "measure",
        help="v6 memory-model measurement pack: shadow-mode complete-linkage population, backlog "
        "price sheet, ordinary-night steady-state table, C4-vs-comparator shadow parity, "
        "coordinate-coverage.",
    )
    m_parser.set_defaults(func=lambda args: _dispatch(args))
    m_sub = m_parser.add_subparsers(dest="measure_target")

    shadow_p = m_sub.add_parser(
        "shadow-linkage",
        help="Shadow-mode complete-linkage cluster population over the live "
        "wiki store: embeddings only, zero LLM calls, read-only.",
    )
    _add_common(shadow_p)
    shadow_p.set_defaults(func=cmd_shadow_linkage)

    price_p = m_sub.add_parser(
        "backlog-price",
        help="Backlog price sheet with a decision-inflow sensitivity table.",
    )
    _add_common(price_p)
    _add_cache_dir(price_p)
    _add_summary_log(price_p)
    price_p.add_argument(
        "--prefilter-excluded-fraction",
        type=float,
        default=None,
        help="Fraction of the backlog a write-refusal/retention-pack "
        "pre-filter would exclude (that classifier does not exist yet in "
        "this codebase — omit to report the 'with prefilter' column as n/a).",
    )
    from athenaeum.backlog_price_sheet import (
        DEFAULT_HUMAN_DAILY_BUDGET,
        DEFAULT_SIX_MONTH_DAYS,
    )

    price_p.add_argument(
        "--human-daily-budget",
        type=int,
        default=DEFAULT_HUMAN_DAILY_BUDGET,
        help="Human decisions/day the sensitivity table paces against "
        "(default: 20, per the issue's stated budget).",
    )
    price_p.add_argument(
        "--six-month-days",
        type=int,
        default=DEFAULT_SIX_MONTH_DAYS,
        help="Day count marking the 6-month horizon a sensitivity row can "
        "breach (default: 182).",
    )
    _add_override_arg(
        price_p,
        "--backlog-count",
        arg_type=int,
        quantity="the backlog file count",
        rederive_from="the live raw/ tree",
        source_field="backlog_count_source",
    )
    _add_override_arg(
        price_p,
        "--calls-per-file",
        arg_type=float,
        quantity="calls/file",
        rederive_from="the spend ledger",
        source_field="calls_per_file_source",
    )
    _add_override_arg(
        price_p,
        "--wall-clock-per-file-seconds",
        arg_type=float,
        quantity="wall-clock/file",
        rederive_from="--summary-log",
        source_field="wall_clock_source",
    )
    price_p.set_defaults(func=cmd_backlog_price)

    night_p = m_sub.add_parser(
        "ordinary-night",
        help="Ordinary-night steady-state table: measured load + amortized "
        "comparator-regime assumptions vs the nightly call/wall-clock budgets.",
    )
    _add_common(night_p)
    _add_cache_dir(night_p)
    _add_summary_log(night_p)
    night_p.add_argument(
        "--intake-window-days",
        type=int,
        default=14,
        help="Trailing window (days) files/day-of-intake is measured over (default: 14).",
    )
    night_p.add_argument(
        "--comparator-pair-count",
        type=int,
        default=None,
        help="Artifact 1's measured comparator_pair_count (complete-linkage), "
        "amortized over --comparator-amortization-nights to derive "
        "comparator-pairs-per-night. Overridden by --comparator-pairs-per-night "
        "if both are given.",
    )
    night_p.add_argument("--comparator-amortization-nights", type=int, default=7)
    night_p.add_argument("--comparator-pairs-per-night", type=float, default=None)
    night_p.add_argument("--comparator-calls-per-pair", type=float, default=1.0)
    night_p.add_argument("--comparator-seconds-per-pair", type=float, default=0.0)
    night_p.add_argument("--ttl-recheck-calls-per-night", type=float, default=0.0)
    night_p.add_argument("--ttl-recheck-seconds-per-night", type=float, default=0.0)
    night_p.add_argument("--invalidation-wave-calls-per-night", type=float, default=0.0)
    night_p.add_argument("--invalidation-wave-seconds-per-night", type=float, default=0.0)
    night_p.add_argument("--audit-sampling-calls-per-night", type=float, default=0.0)
    night_p.add_argument("--audit-sampling-seconds-per-night", type=float, default=0.0)
    night_p.add_argument("--nights-in-wave", type=int, default=None)
    night_p.add_argument("--total-nights", type=int, default=None)
    _add_override_arg(
        night_p,
        "--calls-per-file",
        arg_type=float,
        quantity="calls/file",
        rederive_from="the spend ledger",
        source_field="calls_per_file_source",
    )
    _add_override_arg(
        night_p,
        "--files-per-day",
        arg_type=float,
        quantity="files/day of ordinary intake",
        rederive_from="the trailing --intake-window-days scan of raw/",
        source_field="files_per_day_source",
    )
    _add_override_arg(
        night_p,
        "--wall-clock-per-file-seconds",
        arg_type=float,
        quantity="wall-clock/file",
        rederive_from="--summary-log",
        source_field="wall_clock_source",
    )
    night_p.set_defaults(func=cmd_ordinary_night)

    from athenaeum.shadow_parity import DEFAULT_MEASUREMENTS_DIR

    parity_p = m_sub.add_parser(
        "shadow-parity",
        help="Run the C4 detector and the cluster comparator over the SAME corpus and report their "
        "verdict agreement matrix + call multiplier.",
    )
    parity_p.add_argument(
        "--cases",
        type=Path,
        action="append",
        default=None,
        help="A corpus YAML in the eval case shape (repeatable). Required — the live-corpus route "
        "(--path) is not wired here.",
    )
    parity_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Reserved for the live-corpus run; unused until then.",
    )
    parity_p.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_MEASUREMENTS_DIR,
        help="Output directory the dated shadow-parity report is written to "
        "(default: measurements).",
    )
    parity_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Projection only: zero paid calls, nothing written.",
    )
    parity_p.add_argument(
        "--max-usd",
        type=float,
        default=None,
        help="Hard cost ceiling in USD — aborts before the run starts if the "
        "projected lower-bound cost already exceeds it, or mid-run as soon as "
        "observed spend crosses it (partial report is still written).",
    )
    parity_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    parity_p.set_defaults(func=cmd_shadow_parity)

    coverage_p = m_sub.add_parser(
        "coordinate-coverage",
        help="Read-only, zero-spend per-type dimension-coverage counts "
        "(subject/claimed_scope/valid_from/valid_until), plus an optional Gate 1 subject "
        "relation distribution over a subject-population report's pairs and/or a raw "
        "auto-memory clusters file's within-cluster pairs. Builds no LLM client.",
    )
    coverage_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    coverage_p.add_argument(
        "--pairs-from-report",
        type=Path,
        default=None,
        metavar="PATH",
        help="A subject-population JSONL report (see `athenaeum "
        "subject-population`). When given, also reports the Gate 1 "
        "subject relation distribution (EQUAL/UNKNOWN/DISJOINT) over the "
        "report's (candidate, top-k) pairs, against CURRENT page "
        "frontmatter.",
    )
    coverage_p.add_argument(
        "--clusters",
        type=Path,
        nargs="?",
        default=False,
        const=None,
        metavar="PATH",
        help="Also report the Gate 1 subject relation distribution over "
        "one raw auto-memory clusters JSONL file's within-cluster member "
        "pairs. With no PATH, uses the newest "
        "raw/_librarian-clusters-*.jsonl under --path.",
    )
    coverage_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text. Counts "
        "only -- no page names or uids in either format.",
    )
    coverage_p.set_defaults(func=cmd_coordinate_coverage)

    sweep_p = m_sub.add_parser(
        "push-floor-sweep",
        help="Read-only, zero-spend offline sweep of candidate push relevance floors against a "
        "recall-metrics gold set and a push-ledger file. For each backend, population "
        "(interactive/headless, from the session transcript's entrypoint) and floor it "
        "reports required-page coverage, pushed-irrelevant share (by cause with --causes) and "
        "pushed tokens per push, each with a session-cluster interval, and names the "
        "strictest floor that loses no gold 'required' page the unfloored push delivered. "
        "Output is counts, rates and floor values only.",
    )
    sweep_p.add_argument(
        "--gold-set",
        type=Path,
        required=True,
        metavar="PATH",
        help="Recall-metrics gold-set YAML (format: "
        "https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/design/recall-metrics.md"
        "); "
        "tasks are joined to ledger rows by session_id.",
    )
    sweep_p.add_argument(
        "--push-ledger",
        type=Path,
        required=True,
        metavar="PATH",
        help="Push-ledger JSONL file (_push_records.jsonl). Rows without "
        "per-item scores are counted and excluded.",
    )
    sweep_p.add_argument(
        "--causes",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional cause-label YAML: 'version: 1' and 'labels', a mapping "
        "of page id to cause. Without it the pushed-irrelevant share is one "
        "bucket.",
    )
    sweep_p.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Claude Code transcript root, read only for each gold session's "
        "entrypoint (default: CLAUDE_CONFIG_DIR env's `projects` dir, else "
        "~/.claude/projects). A session without a transcript is 'unknown'.",
    )
    sweep_p.add_argument(
        "--floor",
        action="append",
        default=None,
        metavar="BACKEND=V[,V...]",
        help="Floors to try for one backend (fts5, keyword or vector). "
        "Repeatable. Default: deciles of that backend's observed scores. "
        "The exact score of the weakest delivered required page is always added.",
    )
    sweep_p.add_argument(
        "--resamples",
        type=int,
        default=2000,
        help="Bootstrap resamples for the session-cluster intervals (default: 2000).",
    )
    sweep_p.add_argument(
        "--seed",
        type=int,
        default=2611,
        help="Bootstrap seed, so a report is reproducible (default: 2611).",
    )
    sweep_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of Markdown.",
    )
    sweep_p.set_defaults(func=cmd_push_floor_sweep)


def _dispatch(args: argparse.Namespace) -> int:
    print(
        "usage: athenaeum measure "
        "{shadow-linkage,backlog-price,ordinary-night,shadow-parity,"
        "coordinate-coverage,push-floor-sweep} [...]",
        file=sys.stderr,
    )
    return 2
