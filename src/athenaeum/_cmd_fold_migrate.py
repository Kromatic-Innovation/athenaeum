# SPDX-License-Identifier: Apache-2.0
"""``athenaeum fold-migrate`` — one-time migration of existing fold tombstones and archived
merge blocks to the stub-only shape (athenaeum#3619).

Thin dispatcher over :mod:`athenaeum.fold_migrate`. Dry run is the default and changes
nothing; ``--apply`` needs the fingerprint a dry run printed; ``--restore`` writes the
stripped bodies back from the undo area within the undo window.

Exit codes: ``0`` done (or a dry run); ``2`` a guard refused, nothing changed; ``75``
the run lock is held (``--apply`` and ``--restore`` take it).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum._cli_shared import _acquire_or_exit, _resolve_wiki_root
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.fold_migrate import (
    MigrationRefused,
    apply_migration,
    plan_migration,
    restore_migration,
)
from athenaeum.storage import facade_for, load_config

EXIT_REFUSED = 2


def cmd_fold_migrate(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum fold-migrate``."""
    wiki_root = _resolve_wiki_root(args)

    def emit(payload: dict, text: str, code: int = 0) -> int:
        if args.json:
            sys.stdout.write(json.dumps(payload) + "\n")
        else:
            print(text, file=sys.stderr if code else sys.stdout)
        return code

    if args.restore or args.apply:
        # Both modes rewrite pages and the archive: hold the run lock so a nightly run
        # cannot write between this command's reads and its writes.
        lock = _acquire_or_exit(wiki_root.parent, args)
        if isinstance(lock, int):
            return lock
        try:
            # Open the store of the knowledge root so the page and archive writes are
            # gated by it (athenaeum#3853).
            facade_for(wiki_root.parent, load_config(wiki_root.parent))
            return _mutate(args, wiki_root, emit)
        finally:
            lock.release()

    return _dry_run(wiki_root, emit)


def _mutate(
    args: argparse.Namespace,
    store: storage.StoreArg,
    emit: Any,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> int:
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    wiki_arg = res.store if res.location in (None, storage.DEFAULT_ADAPTER_NAME) else wiki_path
    if args.restore:
        report = restore_migration(wiki_arg)
        return emit(
            {
                "mode": "restore",
                "tombstones_restored": report.tombstones_restored,
                "archive_blocks_restored": report.archive_blocks_restored,
                "aged_out": report.aged_out,
                "unmatched_blocks": report.unmatched_blocks,
            },
            f"restored {report.tombstones_restored} tombstone body(ies) and "
            f"{report.archive_blocks_restored} archived draft(s) from the undo area"
            + (
                f"; {len(report.aged_out)} aged out of the undo window (recover those "
                "through your storage medium): " + ", ".join(report.aged_out)
                if report.aged_out
                else ""
            ),
        )

    if args.apply:
        try:
            applied = apply_migration(wiki_arg, fingerprint=args.fingerprint)
        except MigrationRefused as exc:
            return emit({"ok": False, "error": str(exc)}, f"error: {exc}", EXIT_REFUSED)
        return emit(
            {
                "mode": "apply",
                "tombstones_stripped": applied.tombstones_stripped,
                "archive_blocks_stripped": applied.archive_blocks_stripped,
                "skipped_changed": applied.skipped_changed,
            },
            f"stripped {applied.tombstones_stripped} tombstone body(ies) and "
            f"{applied.archive_blocks_stripped} archived draft(s); each was copied to the "
            "undo area first. `athenaeum fold-migrate --restore` brings them back within "
            "the undo window."
            + (
                f" Changed since the plan, left alone: {applied.skipped_changed}"
                if applied.skipped_changed
                else ""
            ),
        )

    raise AssertionError("unreachable: _mutate runs only for --apply or --restore")


def _dry_run(
    store: storage.StoreArg, emit: Any, *, wiki_root: storage.LegacyWikiRoot = None
) -> int:
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    wiki_arg = res.store if res.location in (None, storage.DEFAULT_ADAPTER_NAME) else wiki_path
    plan = plan_migration(wiki_arg)
    lines = [
        f"dry run: {len(plan.tombstones)} tombstone(s) with a body, "
        f"{len(plan.archive_blocks)} archived merge block(s) with a draft body",
    ]
    lines += [f"  tombstone: {name}" for name in plan.tombstones]
    lines += [f"  archive block: {header}" for header in plan.archive_blocks]
    lines.append(f"fingerprint: {plan.fingerprint}")
    if plan.total:
        lines.append(
            "Nothing was changed. To apply: "
            f"athenaeum fold-migrate --apply --fingerprint {plan.fingerprint}"
        )
    else:
        lines.append("Nothing to migrate.")
    return emit(
        {
            "mode": "dry-run",
            "tombstones": plan.tombstones,
            "archive_blocks": plan.archive_blocks,
            "tombstone_count": len(plan.tombstones),
            "archive_block_count": len(plan.archive_blocks),
            "fingerprint": plan.fingerprint,
        },
        "\n".join(lines),
    )


def add_fold_migrate_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum fold-migrate`` on *subparsers*."""
    parser = subparsers.add_parser(
        "fold-migrate",
        help=(
            "One-time migration: move the bodies of existing fold tombstones and the "
            "draft bodies of archived merge blocks into the undo area, leaving the "
            "redirect stub and the decision record. Dry run by default."
        ),
    )
    parser.set_defaults(func=cmd_fold_migrate)
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="List every tombstone and archive block that would change, with counts, and "
        "print the fingerprint --apply needs. Changes nothing (the default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Copy each body to the undo area, then strip it. Needs --fingerprint from a "
        "dry run of this store as it is now; refuses if the undo area cannot be written.",
    )
    mode.add_argument(
        "--restore",
        action="store_true",
        help="Within the undo window, write every body the migration stripped back from "
        "the undo area.",
    )
    parser.add_argument(
        "--fingerprint",
        default=None,
        help="The fingerprint a dry run printed (required with --apply).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
