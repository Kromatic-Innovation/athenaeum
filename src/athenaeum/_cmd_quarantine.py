# SPDX-License-Identifier: Apache-2.0
"""``athenaeum quarantine requeue`` -- re-queue legacy quarantine entries once
(issue athenaeum#2075 AC5).

Operator-side, one-shot, after the retry schedule is deployed::

    athenaeum quarantine requeue            # dry run: lists what would move
    athenaeum quarantine requeue --apply    # releases them back into raw/

    athenaeum quarantine release --id <id>          # dry run for ONE record
    athenaeum quarantine release --id <id> --apply  # file back to raw/, record closed

``release`` (issue athenaeum#3540) works on ANY pending record, legacy or parked
by the retry schedule; ``requeue`` stays legacy-only and says why it skipped
each other record. A record whose file was already deleted by hand still
closes (with a warning). Ids come from ``athenaeum decisions list``.

Only pending entries parked by the pre-schedule one-shot rule (no attempt
history) and tripped on the LLM-call or wall-clock bound are eligible; an
entry that already failed the schedule is never re-queued, so a second
invocation is a no-op for those. Domain logic: :mod:`athenaeum.quarantine`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from athenaeum._cli_shared import _acquire_or_exit, _add_lock_args, _refuse_unusable_config
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import RunLock


def add_quarantine_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``quarantine``."""
    parser = subparsers.add_parser(
        "quarantine",
        help="Quarantine maintenance. 'requeue' releases legacy one-shot quarantine entries "
        "(LLM-call / wall-clock bound, no attempt history) back into raw/ so they run under "
        "the retry schedule; 'release --id <id>' releases any one pending record (legacy or "
        "scheduled). Dry-run unless --apply.",
    )
    parser.add_argument("action", choices=["requeue", "release"])
    parser.add_argument("--id", default=None, help="Quarantine record id (release only).")
    parser.add_argument("--apply", action="store_true", help="Write changes.")
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    _add_lock_args(parser)
    parser.set_defaults(func=cmd_quarantine)


def cmd_quarantine(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum quarantine``.

    Exit codes: 0 clean; 1 missing knowledge root or at least one entry failed
    to requeue; 75 the run lock is held (--apply only).
    """
    from athenaeum.quarantine import (
        list_pending_quarantine,
        release_quarantine,
        requeue_legacy_quarantine,
    )
    from athenaeum.storage import facade_for, load_config, local

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    if (unusable := _refuse_unusable_config(load_config(knowledge_root))) is not None:
        return unusable

    if args.action == "release":
        if not args.id:
            print("quarantine release needs --id <id>", file=sys.stderr)
            return 2
        pending = {str(r.get("id")): r for r in list_pending_quarantine(facade_for(knowledge_root))}
        rec = pending.get(str(args.id))
        if rec is None:
            print(f"No pending quarantine record with id {args.id!r}", file=sys.stderr)
            return 1
        kind = "retry schedule" if rec.get("attempts") else "legacy"
        print(f"=== quarantine release ({'APPLY' if args.apply else 'DRY RUN'}) ===")
        print(f"  {args.id}  {rec.get('bound')}  {rec.get('ref')}  ({kind})")
        if not args.apply:
            print(f"  would move {rec.get('quarantine_path')} -> raw/{rec.get('original_path')}")
            return 0
        config = load_config(knowledge_root)
        store = facade_for(knowledge_root, config)  # athenaeum#3850: the moves run under it
        acquired = _acquire_or_exit(store, args, config)
        if isinstance(acquired, int):
            return acquired
        try:
            release_quarantine(
                store,
                store,
                quarantine_id=str(args.id),
                note="released by operator via `athenaeum quarantine release`",
            )
        except Exception as exc:  # noqa: BLE001 - report, exit nonzero
            print(f"  error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            acquired.release()
        print("  released")
        return 0

    lock: RunLock | None = None
    # The root's store reads the folders, for a dry run too (athenaeum#3919).
    wiki_arg = raw_arg = facade_for(knowledge_root)
    if args.apply:
        config = load_config(knowledge_root)
        store = facade_for(knowledge_root, config)  # athenaeum#3850: the moves run under it
        acquired = _acquire_or_exit(store, args, config)
        if isinstance(acquired, int):
            return acquired
        lock = acquired
        wiki_arg = raw_arg = store
    try:
        rows = requeue_legacy_quarantine(wiki_arg, raw_arg, apply=args.apply)
    finally:
        if lock is not None:
            lock.release()

    print(f"=== quarantine requeue ({'APPLY' if args.apply else 'DRY RUN'}) ===")
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        if row["status"] != "skipped":
            print(f"  {row['status']:10} {row['bound']:11} {row['ref']}")
        else:
            print(f"  skipped    {row['bound']!s:11} {row['ref']}  ({row['reason']})")
    print(f"  pending entries:      {len(rows)}")
    for status, n in sorted(counts.items()):
        print(f"  {status + ':':22}{n}")
    return 1 if any(r["status"].startswith("error") for r in rows) else 0
