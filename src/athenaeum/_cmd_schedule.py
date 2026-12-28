# SPDX-License-Identifier: Apache-2.0
"""``athenaeum schedule {install,remove}`` — recurring `athenaeum run`
schedule management (issue athenaeum#2304), with ``--interval`` for the periodic
``ingest --if-triggered`` unit (athenaeum#4163, :mod:`athenaeum.schedule_interval`).

Thin CLI dispatcher over :mod:`athenaeum.schedule`, mirroring
``athenaeum receipts``'s shape (multiple verbs on one subcommand, each
``set_defaults(func=...)``-bound to its own handler) — no generation,
key-resolution or loader logic of its own; see :mod:`athenaeum.schedule`'s
module docstring for the real contract.

**Deliberately does NOT take the run lock (no ``_acquire_or_exit`` call).**
Neither verb touches the knowledge root's git state — ``install``/
``remove`` only read/write the unit file(s) under ``--home`` and shell out
to the platform loader — so neither contends with a compile run, and
neither is named in ``docs/reference/exit-codes.md``'s ``EXIT_LOCK_HELD``
producer list. (The schedule's own generated unit invoking ``athenaeum
run`` IS what takes the lock, at its own scheduled tick.)

Exit codes:

    0 -- success.
    1 -- ``install`` refused (no key source, issue athenaeum#2304 AC3, or an
         unsupported platform), the crontab could not be read (athenaeum#4200),
         OR the platform loader reported a non-zero exit.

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


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory the generated unit runs `athenaeum run` "
        "against (default: ~/knowledge)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory to read a cached ANTHROPIC_API_KEY from "
        "(default: ATHENAEUM_CACHE_DIR env, else ~/.cache/athenaeum). "
        "When it is not the default, `install` also sets ATHENAEUM_CACHE_DIR "
        "in the generated unit, so the scheduled run uses this same cache "
        "directory.",
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Home directory the unit is written under / read from "
        "(default: the real home directory). Mainly for testing an "
        "unusual HOME layout.",
    )
    parser.add_argument(
        "--backend",
        choices=("launchd", "systemd", "cron"),
        default=None,
        help="Force a backend instead of auto-detecting from the platform "
        "(macOS is always launchd; Linux auto-detects systemd when "
        "`systemctl` is on PATH, else cron).",
    )


def add_schedule_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum schedule`` and its ``install``/``remove``
    subcommands on *subparsers*."""
    parser = subparsers.add_parser(
        "schedule",
        help="Install or remove a recurring `athenaeum run` schedule, and "
        "optionally a periodic `ingest --if-triggered` one: a launchd plist on "
        "macOS, or a systemd user timer or crontab entry on Linux, with absolute "
        "paths and the key source resolved without a login shell.",
    )
    parser.set_defaults(func=_cmd_schedule_dispatch)
    sub = parser.add_subparsers(dest="schedule_target")

    install_p = sub.add_parser(
        "install",
        help="Generate the platform's unit, write it, and load it. "
        "Refuses (exit 1) if no LLM key source is available, rather than "
        "installing a schedule that would fail every night.",
    )
    _add_common(install_p)
    install_p.add_argument(
        "--hour",
        type=int,
        default=None,
        help="Hour (0-23, local time) to run at (default: 3).",
    )
    install_p.add_argument(
        "--minute",
        type=int,
        default=None,
        help="Minute (0-59) to run at (default: 0).",
    )
    interval_group = install_p.add_argument_group(
        "interval unit (athenaeum#4163)",
        "A second unit that runs `athenaeum ingest --if-triggered`. It leaves the "
        "nightly unit alone.",
    )
    interval_group.add_argument(
        "--interval",
        action="store_true",
        help="Install the periodic triggered-ingest unit instead of the nightly one.",
    )
    interval_group.add_argument(
        "--every-minutes",
        type=int,
        default=None,
        help="Minutes between ticks (default: 30).",
    )
    interval_group.add_argument(
        "--unit-name",
        default=None,
        help="launchd label, or systemd/cron unit name (default: "
        "com.athenaeum.ingest on macOS, athenaeum-ingest elsewhere). A unit file "
        "of this name that athenaeum did not install is refused.",
    )
    interval_group.add_argument(
        "--key-command",
        default=None,
        metavar="COMMAND",
        help="Command whose output is the API key, run without a shell by a tick "
        "that compiles. The unit stores the command, never the key.",
    )
    interval_group.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Deadline for a tick's ingest (default: 2700, below the hour the "
        "nightly run waits for the lock). 0 leaves it to the configuration.",
    )
    install_p.set_defaults(func=_cmd_install)

    remove_p = sub.add_parser(
        "remove",
        help="Unload and delete everything `install` wrote, plus the run "
        "log(s) the schedule created (and, on Linux, the log directory when "
        "empty and a crontab athenaeum itself created). A no-op "
        "(exit 0) when nothing is installed.",
    )
    _add_common(remove_p)
    remove_p.add_argument(
        "--keep-logs",
        action="store_true",
        help="Keep the scheduled run's log file(s) instead of deleting them.",
    )
    remove_p.add_argument(
        "--interval",
        action="store_true",
        help="Remove only the interval unit; the default removes both.",
    )
    remove_p.set_defaults(func=_cmd_remove)


def _cmd_schedule_dispatch(args: argparse.Namespace) -> int:
    print("usage: athenaeum schedule {install,remove} [...]", file=sys.stderr)
    return 2


def _cmd_install(args: argparse.Namespace) -> int:
    from athenaeum import schedule
    from athenaeum.storage import facade_for, load_config, local

    knowledge_root = local.probe(args.path.expanduser()).resolved
    config = load_config(knowledge_root)
    interval_only = {
        "--every-minutes": args.every_minutes,
        "--unit-name": args.unit_name,
        "--key-command": args.key_command,
        "--max-runtime": args.max_runtime,
    }
    nightly_only = {"--hour": args.hour, "--minute": args.minute}
    wrong = nightly_only if args.interval else interval_only
    given = [flag for flag, value in wrong.items() if value is not None]
    if given:
        need = "does not apply with" if args.interval else "requires"
        print(
            f"athenaeum schedule install: error: {', '.join(given)} {need} --interval",
            file=sys.stderr,
        )
        return 1
    if args.interval:
        return _install_interval(args, facade_for(knowledge_root, config), config)
    hour = args.hour if args.hour is not None else schedule.DEFAULT_HOUR
    minute = args.minute if args.minute is not None else schedule.DEFAULT_MINUTE

    try:
        result = schedule.install(
            facade_for(knowledge_root, config),
            config=config,
            cache_dir=args.cache_dir,
            home=args.home,
            hour=hour,
            minute=minute,
            platform_override=args.backend,
        )
    except (
        schedule.NoKeySourceError,
        schedule.UnsupportedPlatformError,
        schedule.CrontabReadError,
    ) as exc:
        print(f"athenaeum schedule install: error: {exc}", file=sys.stderr)
        return 1

    where = ", ".join(str(p) for p in result.paths) or "crontab"
    print(f"athenaeum schedule install: {result.platform} schedule installed ({where})")
    print(f"  athenaeum binary: {result.athenaeum_bin}")
    if result.cleared_stamp is not None:
        print(f"  cleared orphaned timer stamp: {result.cleared_stamp}")
    if result.loader_returncode != 0:
        print(
            f"  WARN loader exited {result.loader_returncode}: {result.loader_output}",
            file=sys.stderr,
        )
        return 1
    return 0


def _install_interval(args: argparse.Namespace, store: Any, config: dict[str, Any]) -> int:
    from athenaeum import schedule, schedule_interval

    every = args.every_minutes
    runtime = args.max_runtime
    try:
        result = schedule_interval.install(
            store,
            config=config,
            cache_dir=args.cache_dir,
            home=args.home,
            every_minutes=(
                schedule_interval.DEFAULT_EVERY_MINUTES if every is None else every
            ),
            name=args.unit_name,
            key_command=args.key_command,
            max_runtime=(
                schedule_interval.DEFAULT_MAX_RUNTIME_SECONDS if runtime is None else runtime
            ),
            platform_override=args.backend,
        )
    except (
        schedule.NoKeySourceError,
        schedule.UnsupportedPlatformError,
        schedule.CrontabReadError,
        schedule_interval.IntervalScheduleError,
    ) as exc:
        print(f"athenaeum schedule install: error: {exc}", file=sys.stderr)
        return 1

    where = ", ".join(str(p) for p in result.paths) or "crontab"
    print(
        f"athenaeum schedule install: {result.platform} interval schedule "
        f"{result.name} installed ({where})"
    )
    print(f"  athenaeum binary: {result.athenaeum_bin}")
    if result.key_embedded:
        print("  the API key from this environment is written into the unit")
    if result.loader_returncode != 0:
        print(
            f"  WARN loader exited {result.loader_returncode}: {result.loader_output}",
            file=sys.stderr,
        )
        return 1
    return 0


def _print_write_failure(result: Any) -> None:
    print(
        "athenaeum schedule remove: error: the crontab could not be written "
        f"(exit {result.loader_returncode}): {result.loader_output}",
        file=sys.stderr,
    )


def _cmd_remove(args: argparse.Namespace) -> int:
    from athenaeum import schedule, schedule_interval

    interval_rc = 0
    interval = None
    try:
        interval = schedule_interval.remove(home=args.home, keep_logs=args.keep_logs)
    except (schedule.CrontabReadError, schedule_interval.IntervalScheduleError) as exc:
        print(f"athenaeum schedule remove: error: {exc}", file=sys.stderr)
        interval_rc = 1
    if interval is not None and interval.platform == "cron" and interval.loader_returncode:
        _print_write_failure(interval)
        interval_rc = 1
    elif interval is not None:
        print(f"athenaeum schedule remove: {interval.platform} interval schedule removed")
        for path in (*interval.removed_paths, *interval.removed_logs):
            print(f"  deleted {path}")
        if interval.loader_returncode != 0:
            print(
                f"  WARN loader exited {interval.loader_returncode}: "
                f"{interval.loader_output}",
                file=sys.stderr,
            )
            interval_rc = 1
    elif args.interval and not interval_rc:
        print("athenaeum schedule remove: no interval schedule was installed")
    if args.interval:
        return interval_rc

    try:
        result = schedule.remove(
            home=args.home,
            platform_override=args.backend,
            keep_logs=args.keep_logs,
        )
    except (schedule.UnsupportedPlatformError, schedule.CrontabReadError) as exc:
        print(f"athenaeum schedule remove: error: {exc}", file=sys.stderr)
        return 1

    if not result.had_schedule:
        if interval is None and not interval_rc:
            print(f"athenaeum schedule remove: no {result.platform} schedule was installed")
        return interval_rc

    if result.platform == "cron" and result.loader_returncode:
        _print_write_failure(result)
        return 1

    where = ", ".join(str(p) for p in result.removed_paths) or "crontab entry"
    print(f"athenaeum schedule remove: {result.platform} schedule removed ({where})")
    if result.crontab_deleted:
        print("  deleted the now-empty crontab (athenaeum created it)")
    for log in result.removed_logs:
        print(f"  deleted {log}")
    if result.loader_returncode != 0:
        print(
            f"  WARN loader exited {result.loader_returncode}: {result.loader_output}",
            file=sys.stderr,
        )
        return 1
    return interval_rc


__all__ = ["add_schedule_subparser"]
