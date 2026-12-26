# SPDX-License-Identifier: Apache-2.0
"""``athenaeum drain`` — one-command supervised API+batch backlog drain (issue athenaeum#470).

A thin CLI wrapper over :func:`athenaeum.drain.run_drain`: it runs the pre-flight
guards (API key present, no finite deadline, cost confirmation), prints an
up-front cost ESTIMATE, acquires the run lock, and loops intake windows through
the forced API+batch path until the raw backlog empties or the cumulative
``--max-usd`` ceiling trips. The orchestration logic (and all estimators) live
in :mod:`athenaeum.drain`; this module only parses args and gates on them.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from athenaeum._cli_shared import exit_when_compile_disabled
from athenaeum.storage import local as _local_storage


def _positive_float(value: str) -> float:
    """Argparse type for ``--max-usd``: a strictly positive dollar amount."""
    try:
        fvalue = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid positive number: {value!r}"
        ) from None
    if fvalue <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number (got {value!r})")
    return fvalue


def add_drain_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum drain`` and its flags on *subparsers* (issue athenaeum#470)."""
    from athenaeum._cli_shared import _add_lock_args, _positive_int

    parser = subparsers.add_parser(
        "drain",
        help="Supervised API+batch drain of the raw-intake backlog (cost-guarded)",
        description=(
            "Loop intake windows through the API + Batch path (50% token discount) until the raw "
            "backlog empties or the cumulative --max-usd ceiling trips. Forces provider=api, batch "
            "mode, and an unbounded run (batch block-polls; a finite deadline kills the run "
            "mid-batch). Requires ANTHROPIC_API_KEY in the environment (athenaeum performs no "
            "credential handling)."
        ),
    )
    parser.add_argument(
        "--max-usd",
        type=_positive_float,
        required=True,
        metavar="N",
        help="Mandatory cost ceiling in USD applied CUMULATIVELY across the whole drain (not per "
        "window). Maps onto the spend.max_usd_per_run ceiling for each window as the "
        "remaining budget. The per-day dollar limit (spend.max_usd_per_day, default 20) still "
        "applies to every window, so a --max-usd above it stops at the per-day limit; the "
        "drain warns when that is so, and ATHENAEUM_SPEND_MAX_USD_PER_DAY raises it for this "
        "drain.",
    )
    parser.add_argument(
        "--max-files",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Intake window size — files compiled per window (default: "
        "librarian.max_files / 50). The drain loops windows until the backlog "
        "empties or the cost ceiling trips.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Proceed without the interactive cost confirmation (required to run "
        "non-interactively — the drain incurs real API spend).",
    )
    parser.add_argument(
        "--knowledge-root",
        "--path",
        type=Path,
        default=None,
        dest="knowledge_root",
        help="Knowledge directory (default: ~/knowledge).",
    )
    parser.add_argument(
        "--raw-root",
        type=Path,
        default=None,
        help="Raw intake directory: <knowledge-root>/raw or a folder inside it (the default).",
    )
    parser.add_argument(
        "--wiki-root",
        type=Path,
        default=None,
        help="Wiki directory (default: <knowledge-root>/wiki).",
    )
    _add_lock_args(parser)
    parser.set_defaults(func=cmd_drain)


@exit_when_compile_disabled("drain")
def cmd_drain(args: argparse.Namespace) -> int:
    """Handle ``athenaeum drain`` (issue athenaeum#470). Returns a process exit code."""
    from athenaeum import drain, drain_advisor, spend
    from athenaeum._cli_shared import (
        _acquire_or_exit,
        _refuse_external_raw_root,
        _refuse_external_wiki_root,
        compile_wiki_location,
        linked_wiki_refused,
    )
    from athenaeum.librarian import DEFAULT_KNOWLEDGE_ROOT, discover_raw_files
    from athenaeum.storage import (
        DEFAULT_ADAPTER_NAME,
        content_reader_for,
        facade_for,
        load_config,
        location_of,
    )

    knowledge_root = (args.knowledge_root or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    raw_root = (args.raw_root or (knowledge_root / "raw")).expanduser()
    wiki_root = (args.wiki_root or (knowledge_root / "wiki")).expanduser()

    # athenaeum#3646: one store owns one wiki; refuse before any probe, lock or write.
    refused_wiki = _refuse_external_wiki_root("drain", args.wiki_root, knowledge_root)
    if refused_wiki is not None:
        return refused_wiki
    # athenaeum#3919: a store owns its raw intake as it owns its wiki.
    refused_raw = _refuse_external_raw_root("drain", args.raw_root, knowledge_root)
    if refused_raw is not None:
        return refused_raw
    if args.wiki_root is None and linked_wiki_refused("drain", knowledge_root / "wiki"):
        return 1

    if not _local_storage.probe(knowledge_root).exists:
        print(f"Knowledge directory not found: {knowledge_root}", file=sys.stderr)
        print(
            f"Run 'athenaeum init --path {knowledge_root}' first, then retry.",
            file=sys.stderr,
        )
        return 1

    config = load_config(knowledge_root)
    # athenaeum#3919: a --wiki-root names a location of the knowledge store, checked
    # before anything is spent.
    wiki_location: str | None = None
    if args.wiki_root is not None:
        wiki_location = compile_wiki_location(
            "drain", facade_for(knowledge_root, config), wiki_root
        )
        if wiki_location is None:
            return 1

    # Pre-flight guard 1: the API key is required — athenaeum handles no creds.
    err = drain.check_api_key()
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 1

    # Pre-flight guard 2: batch mode + a finite deadline wastes the submitted batch.
    runtime = drain.resolve_drain_runtime(config)
    err = drain.check_batch_deadline(max_runtime=runtime)
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 1

    # Backlog + up-front cost estimate.
    # athenaeum#3919: the store's own raw namespace when --raw-root is the default one.
    # A folder inside raw/ limits the drain to it; the intake stays <knowledge-root>/raw.
    raw_folder = _local_storage.subfolder_of(raw_root, knowledge_root / "raw")
    if raw_folder is None:
        # Not a folder inside raw/: only raw/ itself may mean all of the intake.
        # _refuse_external_raw_root above already refused any folder outside raw/, so
        # another location of the store is refused here too, never drained as raw/.
        try:
            location = location_of(facade_for(knowledge_root, config), raw_root, "raw")
        except TypeError as exc:
            print(f"error: `drain` --raw-root: {exc}", file=sys.stderr)
            return 1
        if location != DEFAULT_ADAPTER_NAME:
            print(
                f"error: `drain` --raw-root {raw_root} is raw location {location!r}, "
                "not the store's raw/ folder or a folder inside it",
                file=sys.stderr,
            )
            return 1
    backlog = len(
        discover_raw_files(
            facade_for(knowledge_root, config),
            config,
            reader=content_reader_for(knowledge_root, config),
            raw_folder=raw_folder,
        )
    )
    if backlog == 0:
        under = "" if raw_folder is None else f" under raw/{raw_folder}"
        print(f"Raw backlog{under} is empty — nothing to drain.")
        return 0

    records = spend.read_ledger(spend.resolve_ledger_path(config))
    tokens = drain_advisor.observed_tokens_per_file(records)
    if tokens is None:
        avg_input = drain_advisor.DEFAULT_AVG_INPUT_TOKENS_PER_FILE
        avg_output = drain_advisor.DEFAULT_AVG_OUTPUT_TOKENS_PER_FILE
        rate_note = "no ledger history — coarse token defaults"
    else:
        avg_input, avg_output = tokens
        rate_note = "observed ledger tokens/file"
    estimate = drain_advisor.estimate_drain_cost_usd(
        backlog=backlog,
        avg_input_per_file=avg_input,
        avg_output_per_file=avg_output,
        config=config,
        batch=True,
    )

    print("athenaeum drain — supervised API+batch backlog drain")
    print(f"  raw backlog:      {backlog} file(s)")
    print(f"  estimated cost:   ~${estimate:.2f} (API+batch; {rate_note})")
    print(f"  cost ceiling:     ${args.max_usd:g} (cumulative across the whole drain)")
    if estimate > args.max_usd:
        print(
            f"  NOTE: the estimate exceeds the ceiling — the drain will stop at "
            f"${args.max_usd:g} before the backlog is fully drained."
        )

    day_warning = drain.per_day_limit_warning(args.max_usd, config)
    if day_warning:
        print(day_warning, file=sys.stderr)

    # Pre-flight guard 3: cost confirmation. --yes proceeds; otherwise prompt on
    # a TTY, and refuse loudly when neither is available.
    if not args.yes:
        if sys.stdin.isatty():
            reply = input("Proceed with the drain? [y/N] ").strip().lower()
            if reply not in ("y", "yes"):
                print("Aborted.")
                return 1
        else:
            print(
                "error: refusing to start a cost-incurring drain "
                "non-interactively without --yes (pass --yes to confirm the "
                "estimated cost).",
                file=sys.stderr,
            )
            return 1

    knowledge_store = facade_for(knowledge_root)
    # athenaeum#3919: the raw intake and wiki are the knowledge store's own; a --raw-root
    # is a folder of that intake and a --wiki-root one of the store's wiki locations
    # (both resolved above).
    lock = _acquire_or_exit(knowledge_store, args, config)
    if isinstance(lock, int):
        return lock
    try:
        return drain.run_drain(
            store=knowledge_store,
            raw_folder=raw_folder,
            wiki_location=wiki_location,
            max_usd=args.max_usd,
            max_files=args.max_files,
            config=config,
            # Issue athenaeum#1230: an unbounded (max_runtime=0), block-polling
            # batch drain is the run-lock holder most likely to actually
            # exceed break_stale_after's 6h default — see run_drain's
            # docstring. One lock is held across every window of the whole
            # drain, so it must heartbeat.
            heartbeat=lock.heartbeat,
        )
    finally:
        lock.release()
