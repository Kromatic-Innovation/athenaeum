# SPDX-License-Identifier: Apache-2.0
"""``athenaeum convergence`` — issue athenaeum#2020 (athenaeum#719 Plan steps 7-8).

The CLI surface for :mod:`athenaeum.convergence`'s quarterly supply/demand
report. Always available and read-only, regardless of whether the self-
tuning loop's own nightly mining/drafting phase
(``librarian._run_signal_mining_phase``, gated by
:func:`athenaeum.config.resolve_signal_mining_enabled`) is turned on — an
operator must be able to check what the registry's history looks like even
while the automated loop stays off, the same "viewing is free, automating
costs an opt-in" split :mod:`athenaeum._cmd_decisions` already draws between
listing pending decisions and anything that spends.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from athenaeum._cli_shared import read_store
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import as_store, facade_for, load_config
from athenaeum.storage import local as _local_storage


def cmd_convergence(args: argparse.Namespace) -> int:
    from athenaeum.convergence import compute_convergence_report

    chosen = (args.path or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    knowledge_root = _local_storage.probe(chosen).resolved
    config = load_config(knowledge_root)
    # athenaeum#3919: hand the report the store, not a path to its wiki.
    store = read_store(lambda: facade_for(knowledge_root, config), as_store(knowledge_root))
    report = compute_convergence_report(store, config=config)

    if args.json:
        sys.stdout.write(json.dumps(report.to_dict()) + "\n")
        return 0

    print(f"convergence report: {report.reading}")
    print(f"  {report.explanation}")
    if report.quarters:
        print(f"  quarters: {', '.join(report.quarters)}")
        print(f"  supply (approve resolutions):  {report.supply}  [{report.supply_trend}]")
        print(f"  demand (unregistered-dim signal): {report.demand}  [{report.demand_trend}]")
    else:
        print("  no completed-quarter history yet")
    return 0


def add_convergence_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum convergence``."""
    parser = subparsers.add_parser(
        "convergence",
        help=(
            "Quarterly self-tuning-loop convergence report: supply (dimension-proposal approvals) "
            "vs. demand (unregistered-dimension signal), labelled "
            "convergence/abandonment/cyc_failure_mode/insufficient_data."
        ),
    )
    parser.set_defaults(func=cmd_convergence)
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
