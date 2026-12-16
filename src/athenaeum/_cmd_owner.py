# SPDX-License-Identifier: Apache-2.0
"""``athenaeum owner set`` -- record the owner (issue athenaeum#2652).

Presentation for :mod:`athenaeum.owner_page`. Non-interactive and idempotent:
creates the owner's person page and writes ``owner.uid`` plus aliases into
``athenaeum.yaml``. ``athenaeum init --owner-name`` calls the same
:func:`apply_owner_set` helper, so the two entry points cannot drift.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum import storage
from athenaeum._cli_shared import _acquire_or_exit, _add_lock_args, _resolve_knowledge_root
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import RunLock


def apply_owner_set(
    store: storage.StoreArg | None,
    name: str,
    aliases: list[str] | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> int:
    """Run :func:`athenaeum.owner_page.set_owner` and print the outcome."""
    from athenaeum.owner_page import set_owner
    from athenaeum.storage import facade_for

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    root = storage.legacy_path(res, "knowledge_root")
    facade_for(root)  # the page and config writes run under an open store
    try:
        result = set_owner(res.store, name, aliases)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not result.changed:
        print(f"Owner already set (uid {result.uid}); nothing changed.")
        return 0
    if result.page_created:
        print(f"Created owner page {result.page_path} (access: personal)")
    for alias in result.page_aliases_added:
        print(f"Added alias to owner page: {alias}")
    if result.config_changed:
        print(f"Recorded owner.uid and aliases in {root / 'athenaeum.yaml'}")
    return 0


def add_owner_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum owner`` and its ``set`` mode."""
    parser = subparsers.add_parser(
        "owner",
        help="Manage the knowledge-base owner identity. 'set' creates the owner's person page and "
        "records owner.uid.",
    )
    parser.set_defaults(func=cmd_owner)
    sub = parser.add_subparsers(dest="owner_target")
    set_p = sub.add_parser(
        "set",
        help="Create the owner's person page and record owner.uid and aliases "
        "in athenaeum.yaml. Idempotent; never asks for or writes an email or phone.",
    )
    set_p.add_argument("--name", required=True, help="The owner's full name, e.g. 'Ada Example'.")
    set_p.add_argument(
        "--alias",
        action="append",
        default=[],
        help="Additional alias for name matching (repeatable). Use full names; "
        "a single-word alias is ignored by the name matcher.",
    )
    set_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    _add_lock_args(set_p)
    set_p.set_defaults(func=cmd_owner)


def cmd_owner(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum owner set``."""
    if getattr(args, "owner_target", None) != "set":
        print("usage: athenaeum owner set --name NAME [--alias ALIAS ...]", file=sys.stderr)
        return 2
    knowledge_root = _resolve_knowledge_root(args)
    if not local.probe(knowledge_root / "wiki").is_dir:
        print(
            f"error: no wiki directory at {knowledge_root / 'wiki'}; "
            f"run 'athenaeum init --path {knowledge_root}' first.",
            file=sys.stderr,
        )
        return 1
    # athenaeum#3919: the lock and the owner write go through the root's store, not a path.
    from athenaeum.storage import facade_for

    store = facade_for(knowledge_root)
    lock: "RunLock | int" = _acquire_or_exit(store, args)
    if isinstance(lock, int):
        return lock
    try:
        return apply_owner_set(store, args.name, args.alias)
    finally:
        lock.release()
