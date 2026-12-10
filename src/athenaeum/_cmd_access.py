# SPDX-License-Identifier: Apache-2.0
"""``athenaeum access log verify|export-head`` -- the access decision log (athenaeum#3291).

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
import sys
from pathlib import Path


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


def add_access_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``access`` and ``access log verify|export-head`` on *subparsers*."""
    access = subparsers.add_parser(
        "access",
        help="Access decisions: 'access log verify' checks the tamper-evident decision log; "
        "'access log export-head' prints its head hash.",
    )
    access.set_defaults(func=cmd_access, _access_parser=access)
    log_p = access.add_subparsers(dest="access_target").add_parser(
        "log", help="The hash-chained access decision log."
    )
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
