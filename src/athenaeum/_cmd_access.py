# SPDX-License-Identifier: Apache-2.0
"""``athenaeum access``: the decision log (athenaeum#3291) and the migration (athenaeum#3303).

``migrate`` writes the first ``access:`` policy from today's settings and moves the
pages the policy needs elsewhere; it prints the plan and changes nothing unless
``--apply`` is given (logic in :mod:`athenaeum.access.migrate`).

``athenaeum access log verify|export-head`` -- the access decision log (athenaeum#3291).

``verify`` walks a hash chain and exits 1, naming the ``seq`` where the walk first
breaks, when a row was edited or removed (a row edited but left in canonical form
shows at the row after it, whose ``prev`` no longer matches; the tail is checked
against the chain's saved head record);
``export-head`` verifies first, exits 1 printing nothing when the chain is broken,
and otherwise prints the head hash so it can be kept somewhere an attacker with
the cache cannot reach. Rows hold no content, so
neither command can print any. Presentation only: the chain is
:mod:`athenaeum.access.audit`'s (reached through the :mod:`athenaeum.access`
facade).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from athenaeum._cli_shared import _acquire_or_exit, _add_lock_args, _resolve_knowledge_root
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import load_config


def cmd_access(args: argparse.Namespace) -> int:
    parser: argparse.ArgumentParser = args._access_parser
    parser.print_help()
    return 1


def _chain_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--chain",
        default="main",
        help="Chain name (default: main). A cross-queue pair keeps its own chain.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or "
        "~/.cache/athenaeum).",
    )


def cmd_access_log_verify(args: argparse.Namespace) -> int:
    """Exit 0 intact; 1 names the first bad seq; 2 for a bad chain name."""
    from athenaeum.access import verify_chain

    try:
        result = verify_chain(args.chain, cache_dir=args.cache_dir, expect_head=args.expect_head)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if result.ok:
        print(f"chain {result.chain}: ok, {result.rows} row(s), head {result.head}")
        return 0
    print(
        f"chain {result.chain}: BROKEN at seq {result.bad_seq}: {result.problem}", file=sys.stderr
    )
    return 1


def cmd_access_log_export_head(args: argparse.Namespace) -> int:
    """Print the head only for an intact chain: exit 1 (nothing on stdout) when broken."""
    from athenaeum.access import ChainBroken, export_head

    try:
        head = export_head(args.chain, cache_dir=args.cache_dir)
    except ChainBroken as exc:
        result = exc.verification
        print(
            f"chain {result.chain}: BROKEN at seq {result.bad_seq}: {result.problem}; "
            "refusing to export a head for a broken chain",
            file=sys.stderr,
        )
        return 1
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(head)
    return 0


def cmd_access_migrate(args: argparse.Namespace) -> int:
    """Plan (default) or apply (``--apply``) the first access policy.

    Exit 0 when the plan passes the read-set check (or there is nothing to migrate) and,
    with ``--apply``, was applied; 1 when the check fails or the migration is refused.
    """
    from athenaeum.access.migrate import MigrationRefused, apply_migration, plan_migration

    knowledge_root = _resolve_knowledge_root(args)
    try:
        if not args.apply:
            plan = plan_migration(load_config(knowledge_root), knowledge_root)
            if args.json:
                sys.stdout.write(json.dumps(plan.to_dict(), indent=2, sort_keys=True) + "\n")
                return 0 if plan.check.ok else 1
            sys.stdout.write(plan.render())
            if plan.nothing_to_do:
                return 0
            print(
                "dry run: nothing was changed. Re-run with --apply to write the block and "
                "move the pages."
                if plan.check.ok
                else "dry run: --apply will refuse this plan."
            )
            return 0 if plan.check.ok else 1
        # The lock comes first: the config is read, the pages are listed and the check is
        # run while it is held, so a page written before the lock cannot be missed.
        lock = _acquire_or_exit(knowledge_root, args, load_config(knowledge_root))
        if isinstance(lock, int):
            return lock
        try:
            config = load_config(knowledge_root)
            plan = plan_migration(config, knowledge_root)
            sys.stdout.write(plan.render())
            if plan.nothing_to_do:
                return 0
            if not plan.check.ok:
                print("refused: the read-set check failed; nothing was changed.", file=sys.stderr)
                return 1
            from athenaeum.vault_declaration import refuse_if_undeclared

            refused = refuse_if_undeclared(config, knowledge_root)
            if refused is not None:
                return refused
            result = apply_migration(
                plan, config, knowledge_root, cache_dir=getattr(args, "cache_dir", None)
            )
        finally:
            lock.release()
    except MigrationRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(
        f"applied: wrote the access block to athenaeum.yaml and moved {result.moved} page(s). "
        f"The previous config is kept as {result.previous_config} (record {result.record_id})."
    )
    _reindex_after_migrate(knowledge_root)
    return 0


def _reindex_after_migrate(knowledge_root: Path) -> None:
    """Refresh the search index: page names in it change with the location."""
    try:
        from athenaeum.librarian import reindex

        backend_name, pages = reindex(knowledge_root, config=load_config(knowledge_root))
    except Exception as exc:  # noqa: BLE001 - the migration is done; only the index is stale
        print(
            f"warning: reindex failed ({exc}); recall will not see the new locations until "
            f"you run `athenaeum reindex --path {knowledge_root}`.",
            file=sys.stderr,
        )
        return
    print(f"reindexed ({backend_name}, {pages} page(s)).")


def add_access_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``access`` and ``access log verify|export-head`` on *subparsers*."""
    access = subparsers.add_parser(
        "access",
        help="Access decisions: 'access migrate' writes the first policy from today's "
        "settings; 'access log verify' checks the tamper-evident decision log; "
        "'access log export-head' prints its head hash.",
    )
    access.set_defaults(func=cmd_access, _access_parser=access)
    targets = access.add_subparsers(dest="access_target")
    migrate = targets.add_parser(
        "migrate",
        help="Write the first access: policy from today's settings, without widening any read.",
        description=(
            "Reads serve.audience, page access:/audience:, serve.auth.allowed_identities, "
            "serve.auth.allowed_clients and each store's _store/access.yaml, and plans an "
            "access: block, the locations it needs and the page moves that fill them. "
            "A read-set check proves that, for every known principal, nothing becomes "
            "readable that was not before; --apply is refused if it fails. The default is a "
            "dry run that prints the plan and changes nothing. Entries that cannot be mapped "
            "to a principal are reported and get no grant."
        ),
    )
    migrate.add_argument(
        "--apply",
        action="store_true",
        help="Write the block to athenaeum.yaml and move the pages (default: print the plan).",
    )
    migrate.add_argument("--json", action="store_true", help="Print the dry-run plan as JSON.")
    migrate.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    migrate.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the migration record is kept under (default: "
        "ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum).",
    )
    _add_lock_args(migrate)
    migrate.set_defaults(func=cmd_access_migrate)
    log_p = targets.add_parser("log", help="The hash-chained access decision log.")
    log_p.set_defaults(func=cmd_access, _access_parser=log_p)
    actions = log_p.add_subparsers(dest="access_log_target")
    verify = actions.add_parser(
        "verify",
        help="Walk a chain; exit 1 and name the seq where it first breaks if a row was "
        "edited or removed (a row edited in canonical form shows at the row after it).",
    )
    _chain_args(verify)
    verify.add_argument(
        "--expect-head",
        default=None,
        help="A head hash saved earlier; also fails if the tail was changed or dropped.",
    )
    verify.set_defaults(func=cmd_access_log_verify)
    head = actions.add_parser("export-head", help="Print the chain's head hash.")
    _chain_args(head)
    head.set_defaults(func=cmd_access_log_export_head)
