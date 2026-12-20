# SPDX-License-Identifier: Apache-2.0
"""``athenaeum decay-sweep`` — deterministic sweep for expired ``bucket: daily``
wiki pages (issue athenaeum#904, AC6).

Mirrors ``athenaeum auto-memory prune``'s CLI shape exactly (dry-run default,
``--apply`` git-archives the kill-list and rebuilds the recall index) — see
``athenaeum.decay_sweep`` for why this convention rather than a new one.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _iso_date,
    read_store,
    rebuild_recall_index,
)
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT


def add_decay_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``decay-sweep``."""

    parser = subparsers.add_parser(
        "decay-sweep",
        help="Archive expired bucket:daily wiki pages. Default is dry-run (prints kill-list + "
        "retained-list); --apply git-archives the kill-list in a two-commit pair and rebuilds "
        "the recall index.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Git-archive the kill-list (two-commit: provenance snapshot, "
        "then git rm) and rebuild the recall index. Without this flag the "
        "command is a dry-run.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    parser.add_argument(
        "--as-of",
        type=_iso_date,
        default=None,
        help="Rewind the expiry check to this date (YYYY-MM-DD) instead of "
        "today. Dry-run only in practice, but accepted by --apply too.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for the recall index rebuild "
        "(default: ~/.cache/athenaeum). --apply only.",
    )
    parser.add_argument(
        "--backend",
        choices=["fts5", "vector"],
        default=None,
        help="Override the recall index backend for the rebuild "
        "(default: read from athenaeum.yaml). --apply only.",
    )
    _add_lock_args(parser)
    parser.set_defaults(func=cmd_decay_sweep)


def cmd_decay_sweep(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum decay-sweep``.

    Exit codes (mirroring ``auto-memory prune`` / ``repair``):
        0 - clean run (nothing to sweep, OR ``--apply`` succeeded with no
            errors).
        1 - errors encountered (apply without git, unreadable pages, ...).
        2 - dry-run found pages that WOULD be archived (CI / sign-off signal).
    """
    from athenaeum.decay_sweep import apply_sweep, build_sweep_report
    from athenaeum.storage import as_store, facade_for, load_config, local

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    cfg = load_config(knowledge_root)
    # The report is read-only: with an invalid storage configuration it still reads the
    # paths (``None`` here), as before (athenaeum#3919).
    opened = read_store(lambda: facade_for(knowledge_root, cfg), None)
    # No store is opened to read it when the configuration is invalid: a detached one.
    store = opened if opened is not None else as_store(knowledge_root)
    report = build_sweep_report(store, as_of=args.as_of, config=cfg)

    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"=== decay sweep ({mode}) ===")
    print(f"  scanned:         {report.scanned}")
    print(f"  kill:            {len(report.kill)}")
    # Issue athenaeum#1116 AC3: pages the active retention pack claims
    # authoritatively (routed off-corpus instead of archived).
    print(f"  routed off-corpus: {len(report.routed_off_corpus)}")
    print(f"  retained:        {len(report.retained)}")
    print(f"  protected by policy: {len(report.protected)}")
    print(f"  refused (no off-corpus surface): {len(report.refused)}")

    if report.kill:
        print("\n  KILL-LIST:")
        for cand in report.kill:
            print(f"    {cand.path.name}: {cand.reason}")
    if report.routed_off_corpus:
        print("\n  ROUTED OFF-CORPUS:")
        for cand in report.routed_off_corpus:
            print(f"    {cand.path.name}: {cand.reason}")
    if report.protected:
        print("\n  PROTECTED BY POLICY (skipped):")
        for path, why in report.protected:
            print(f"    {path.name}: {why}")
    if report.refused:
        print("\n  REFUSED (erasure-class, no off-corpus surface configured; left in place):")
        for path, why in report.refused:
            print(f"    {path.name}: {why}")
    if report.retained:
        print("\n  RETAINED:")
        for path, reason in report.retained:
            print(f"    {path.name}: {reason}")

    if not args.apply:
        for err in report.errors:
            print(f"  ERR {err}", file=sys.stderr)
        if report.errors:
            return 1
        return 2 if (report.kill or report.routed_off_corpus) else 0

    # --apply (mutating): acquire the single-machine run lock (issue athenaeum#309).
    lock_store = opened if opened is not None else as_store(knowledge_root)
    lock = _acquire_or_exit(lock_store, args, cfg)
    if isinstance(lock, int):
        return lock
    try:
        report = apply_sweep(facade_for(knowledge_root, cfg), report, config=cfg)
        for err in report.errors:
            print(f"  ERR {err}", file=sys.stderr)
        if report.errors:
            return 1

        if report.committed:
            print(
                f"\n  archived {len(report.kill)} page(s), routed "
                f"{len(report.routed_off_corpus)} page(s) off-corpus; committed."
            )
            rebuild_recall_index(lock_store, cfg, args)
        else:
            print("\n  nothing archived or routed.")
        return 0
    finally:
        lock.release()
