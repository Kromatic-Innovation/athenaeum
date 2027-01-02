# SPDX-License-Identifier: Apache-2.0
"""``athenaeum intake check`` — say whether raw intake files will be recognised (athenaeum#3315).

Thin CLI dispatcher over :mod:`athenaeum.intake_check`. Read-only: takes no run
lock, makes no model call, writes nothing.

Exit codes: ``0`` no errors (warnings allowed); ``1`` at least one error;
``2`` the command could not run (no knowledge directory, unreadable
configuration or path).

Factoring rule (L5 presentation): see ``cli.py``'s module docstring.

Layering: L8.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from athenaeum._cli_shared import _resolve_knowledge_root
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

EXIT_COULD_NOT_RUN = 2


def add_intake_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum intake`` and its ``check`` subcommand."""
    intake_parser = subparsers.add_parser(
        "intake",
        help="Read-only checks on raw intake files. Modes: check, unrecognised.",
    )
    intake_parser.set_defaults(func=cmd_intake)
    sub = intake_parser.add_subparsers(dest="intake_target")
    check = sub.add_parser(
        "check",
        help="Say whether the raw files a producer wrote will be recognised by "
        "the compile run, and which of their page types and fields this "
        "deployment does not know. Exit 1 on any error, 2 if it cannot run.",
    )
    check.add_argument(
        "targets",
        nargs="+",
        type=Path,
        metavar="file-or-directory",
        help="Raw file(s), or directories holding them, to check.",
    )
    check.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    check.add_argument(
        "--json",
        action="store_true",
        help="Emit one machine-readable JSON object instead of plain text.",
    )
    check.set_defaults(func=cmd_intake_check)
    listed = sub.add_parser(
        "unrecognised",
        help="List the raw files that no compile run takes, with their names. A question about "
        "them has an id for each one that belongs, or may belong, in a private place.",
    )
    listed.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    listed.set_defaults(func=cmd_intake_unrecognised)


def cmd_intake(args: argparse.Namespace) -> int:
    print(
        "usage: athenaeum intake check <file-or-directory>... [--path DIR] [--json]\n"
        "       athenaeum intake unrecognised [--path DIR]",
        file=sys.stderr,
    )
    return EXIT_COULD_NOT_RUN


def cmd_intake_unrecognised(args: argparse.Namespace) -> int:
    from athenaeum import intake_audit, storage
    from athenaeum.note_names import is_note_id
    from athenaeum.storage import local

    knowledge_root = _resolve_knowledge_root(args)
    try:
        config = storage.load_config(knowledge_root)
        store = storage.facade_for(knowledge_root, config)
        found = intake_audit.find_unclaimed_raw_files(store, store, config)
        raw_dir = knowledge_root / "raw"
        refs = [each.path.relative_to(raw_dir).as_posix() for each in found]
        names = intake_audit.public_names(store, storage.dir_view(raw_dir).files, refs)
    except (
        OSError,
        ValueError,
        local.LocalRefusal,
        storage.StorageConfigError,
        storage.BackendKeyError,
    ) as exc:
        print(f"intake unrecognised: could not run ({type(exc).__name__})", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    for each, ref, name in zip(found, refs, names, strict=True):
        also = f"  {name}" if is_note_id(name) else ""
        print(f"raw/{ref}  {each.reason}{also}")
    print(f"{len(found)} file(s) that no compile run takes.")
    return 0


def cmd_intake_check(args: argparse.Namespace) -> int:
    from athenaeum import intake_check, storage
    from athenaeum.storage import local

    knowledge_root = _resolve_knowledge_root(args)
    try:
        if not storage.dir_view(knowledge_root).present():
            raise intake_check.IntakeCheckError("the knowledge directory does not exist")
        config = storage.load_config(knowledge_root)
        report = intake_check.check_paths(args.targets, storage.facade_for(knowledge_root), config)
    except intake_check.IntakeCheckError as exc:
        print(f"intake check: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    except (
        OSError,
        ValueError,
        local.LocalRefusal,
        storage.StorageConfigError,
        storage.BackendKeyError,
    ) as exc:
        # unreadable configuration or a storage refusal
        print(f"intake check: could not run ({type(exc).__name__})", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(intake_check.format_text(report))
    return report.exit_code()
