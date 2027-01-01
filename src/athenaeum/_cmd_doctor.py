# SPDX-License-Identifier: Apache-2.0
"""``athenaeum doctor`` — read-only install health check (issue athenaeum#2298).

Thin CLI dispatcher over :mod:`athenaeum.doctor`, mirroring
``athenaeum contact-surface-lint``'s shape (no detection logic of its own —
see ``_cmd_contact_surface_lint.py``'s module docstring for the same
"factoring rule" note). Every check — package version, interpreter version,
MCP registration, hooks, LLM key mode, search index, last compile time,
schedule state (issue athenaeum#2304) —
lives in :mod:`athenaeum.doctor`; this module only builds the argparse
surface, calls :func:`athenaeum.doctor.run_checks`, prints the report, and
returns the exit code.

**Deliberately does NOT take the run lock (no ``_acquire_or_exit`` call).**
This command makes no writes at all (issue athenaeum#2298 AC5) — not even
the append-only writes ``contact-surface-lint``'s ``--attribution`` mode can
make — so it never contends with a compile run.

Exit codes (issue athenaeum#2298 AC2):

    0 -- every check is "ok" or "skip" (the package-version check offline).
    1 -- at least one check is "fail".

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.

Layering: L5.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT


def add_doctor_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``doctor``."""
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Read-only health check of an athenaeum install — package "
        "version, interpreter, MCP registration, hooks, LLM key mode, "
        "search index, last compile time, and (storage_layout) whether "
        "`athenaeum storage migrate` has data to move before `athenaeum run` "
        "will start. Exits non-zero on any failed check.",
    )
    doctor_parser.add_argument(
        "--scan",
        action="store_true",
        help="Also run the checks that read every page. Without it they report "
        "their last measurement, with its time.",
    )
    doctor_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    doctor_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory (default: ATHENAEUM_CACHE_DIR env, else "
        "~/.cache/athenaeum)",
    )
    doctor_parser.add_argument(
        "--claude-config-dir",
        type=Path,
        default=None,
        help="Claude Code config directory holding settings.json/"
        ".claude.json (default: CLAUDE_CONFIG_DIR env, else ~/.claude)",
    )
    doctor_parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Home directory to check the `athenaeum schedule` state under, and to search for a "
        "home-level .claude.json MCP registration; default: the real home directory.",
    )
    doctor_parser.add_argument(
        "--all-names",
        action="store_true",
        help="Name every file whose frontmatter cannot be read or whose type is kept in a "
        "private place. Without it a row names the first 20 and counts the rest.",
    )
    doctor_parser.set_defaults(func=cmd_doctor)


def _wants_git_history(config: dict[str, Any]) -> bool:
    """Whether *config* asks for git history; an invalid setting does not."""
    from athenaeum.storage import StorageConfigError
    from athenaeum.storage_settings import resolve_storage_history

    try:
        return resolve_storage_history(config) == "git"
    except StorageConfigError:
        return False


def cmd_doctor(args: argparse.Namespace) -> int:
    from athenaeum.pass_memo import one_pass, only_looking

    # Several checks load the configuration; in one pass it is parsed, and its
    # notices are logged, once (athenaeum#4430).
    from athenaeum.storage import offline_git

    # athenaeum#4508: doctor only looks, so no git it starts may fetch.
    # athenaeum#4575: and it reads a contact record, or a page, once for all checks.
    with one_pass(), only_looking(), offline_git():
        return _doctor(args)


def _say(line: str) -> None:
    """To stderr at once: the report on stdout comes at the end."""
    print(line, file=sys.stderr, flush=True)


def _doctor(args: argparse.Namespace) -> int:
    from athenaeum import doctor, storage
    from athenaeum.storage import local

    knowledge_root = local.probe(args.path.expanduser()).resolved
    options: dict[str, Any] = {
        "cache_dir": args.cache_dir,
        "claude_config_dir": args.claude_config_dir,
        "home": args.home,
        "cli_parser": getattr(args, "full_parser", None),
    }
    # athenaeum#3919: the root's store, opened from its settings (athenaeum#4109). A
    # store that cannot be opened is itself a finding, not a traceback.
    config = None
    try:
        config = storage.load_config(knowledge_root, enforce_spend_ledger=False)
        store = storage.facade_for(knowledge_root, config)
    except Exception as exc:  # noqa: BLE001 -- doctor reports, whatever the reason
        # The advice follows what failed, not only what the root looks like: a
        # settings error keeps the settings advice.
        if isinstance(exc, storage.HistoryError):
            if (
                config is not None
                and _wants_git_history(config)
                and not storage.has_repository(knowledge_root)
            ):
                options["fix"] = (
                    f"run `git init` in {knowledge_root}, or set storage.history: none "
                    "in athenaeum.yaml to keep plain files"
                )
            else:
                options["fix"] = f"repair the git repository at {knowledge_root}"
        results = doctor._checks_without_store(
            str(exc), config, wiki_folder=knowledge_root / "wiki", **options
        )
    else:
        with doctor.naming_all(bool(getattr(args, "all_names", False))):
            results = doctor.run_checks(
                store, scan=bool(getattr(args, "scan", False)), before_long=_say, **options
            )
    print(doctor.format_report(results))
    return doctor.exit_code(results)
