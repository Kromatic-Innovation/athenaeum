# SPDX-License-Identifier: Apache-2.0
"""``athenaeum description backfill`` — issue athenaeum#1324.

Presentation for :mod:`athenaeum.page_description`. Dry-run by default and
``--apply`` to write, matching ``memory-class backfill`` / ``decay-sweep``.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _resolve_knowledge_root,
    exit_when_compile_disabled,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

if TYPE_CHECKING:
    from athenaeum.storage import RunLock, StorageFacade


@exit_when_compile_disabled("description")
def cmd_description(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum description backfill``."""
    if getattr(args, "description_target", None) != "backfill":
        print("usage: athenaeum description backfill [...]", file=sys.stderr)
        return 2
    from athenaeum.page_description import (
        apply_description_backfill,
        build_description_report,
    )
    from athenaeum.storage import facade_for, local, require_usable_config_file

    knowledge_root = _resolve_knowledge_root(args)
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"error: no wiki directory at {wiki_root}", file=sys.stderr)
        return 1

    should_write = bool(getattr(args, "apply", False)) and not bool(getattr(args, "dry_run", False))

    if should_write:
        require_usable_config_file(knowledge_root)  # else every write is refused, and exit 0

    client: Any = None
    config: dict[str, Any] | None = None
    if args.only is not None and not args.stale:
        print("error: --only is for --stale", file=sys.stderr)
        return 2
    if args.stale:
        from athenaeum.storage import load_config

        return _cmd_stale(
            args,
            facade_for(knowledge_root, None),
            load_config(knowledge_root) if should_write else None,
            str(wiki_root),
        )

    if not args.mechanical:
        from athenaeum.provider import build_llm_client
        from athenaeum.provider_gate import store_allowed_providers
        from athenaeum.storage import load_config

        config = load_config(knowledge_root)
        # ``knob="classify"`` — the describer is a Haiku-class sibling of the
        # Tier-2 classifier, so it inherits that knob's provider/model routing
        # instead of introducing a config key nothing else uses.
        client = build_llm_client(
            config,
            aspect="compile",
            knob="classify",
            allowed_providers=store_allowed_providers(config),
        )
        if client is None:
            print(
                "error: no LLM client is configured for the 'classify' knob "
                "(check llm.provider / ANTHROPIC_API_KEY), and --mechanical "
                "was not given",
                file=sys.stderr,
            )
            return 1

    # athenaeum#3919: one store serves the scan, the lock and the page writes.
    # A dry run opens it too, so an invalid storage config stops both (athenaeum#4109).
    store = facade_for(knowledge_root, config)
    report = build_description_report(
        store,
        mechanical=args.mechanical,
        client=client,
        config=config,
        include_retired=args.include_retired,
        batch_size=args.batch_size,
        limit=args.limit,
    )

    # Writing path only (issue athenaeum#2453): acquire the single-machine
    # run lock before any write, same helper every other writing _cmd_*
    # module uses. A dry-run never reaches this branch.
    lock: "RunLock | int | None" = None
    if should_write:
        if config is None:
            from athenaeum.storage import load_config

            config = load_config(knowledge_root)
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock

    try:
        changed = apply_description_backfill(report) if should_write else 0

        if args.json:
            payload = report.to_dict()
            payload["applied"] = should_write
            payload["files_changed"] = changed
            sys.stdout.write(json.dumps(payload) + "\n")
            return 0

        by_reason = report.counts_by_reason()
        print(f"scanned: {report.scanned} page(s) under {wiki_root}")
        print(f"assignable: {len(report.assignments)}")
        for reason in ("mechanical", "llm"):
            if reason in by_reason:
                print(f"  {reason}: {by_reason[reason]}")
        print("skipped:")
        for reason, count in by_reason.items():
            if reason in ("mechanical", "llm"):
                continue
            print(f"  {reason}: {count}")
        if not args.mechanical:
            print(f"llm: {report.llm_calls} call(s)")
        if args.sample:
            print("sample:")
            for outcome in report.assignments[: args.sample]:
                print(f"  {outcome.path.name}: {outcome.description}")
        print(
            f"applied: {changed} file(s) written"
            if should_write
            else "dry run: nothing written (pass --apply to write)"
        )
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_stale(
    args: argparse.Namespace,
    store: "StorageFacade",
    config: dict[str, Any] | None,
    under: str,
) -> int:
    """``description backfill --stale`` (athenaeum#4290). No model is asked.

    *config* is given when the pages are to be written, ``None`` for a dry run;
    *under* is what the report says was scanned.
    """
    from athenaeum.storage import AccessDenied

    try:
        return _run_stale(args, store, config, under)
    except AccessDenied as exc:
        print(f"error: not allowed for this caller: {exc}", file=sys.stderr)
        return 1


def _run_stale(
    args: argparse.Namespace,
    store: "StorageFacade",
    config: dict[str, Any] | None,
    under: str,
) -> int:
    from athenaeum.page_description import (
        apply_stale_descriptions,
        build_stale_description_report,
    )
    from athenaeum.storage import BackendKeyError, local, read_file

    should_write = config is not None
    only: dict[str, str | None] | None = None
    if args.only is not None:
        path = args.only.expanduser()
        try:
            if local.probe(path).is_dir:
                raise IsADirectoryError("it is a folder")
            data = read_file(path)
            if data is None:
                raise FileNotFoundError("no such file")
            listed_text = data.decode("utf-8-sig")
        except (OSError, ValueError, local.LocalRefusal, BackendKeyError) as exc:
            print(f"error: cannot read the list {args.only}: {exc}", file=sys.stderr)
            return 1
        only = {}
        for number, line in enumerate(listed_text.splitlines(), start=1):
            name, tab, new = line.partition("\t")
            name, new = name.strip(), new.strip()
            if not name or name.startswith("#"):
                continue
            if name in only or (tab and not new):
                fault = "is listed twice" if name in only else "has a tab and no text"
                print(
                    f"error: line {number} of the list: {name} {fault}; nothing was written",
                    file=sys.stderr,
                )
                return 2
            only[name] = new or None

    report = build_stale_description_report(
        store, include_retired=args.include_retired, limit=args.limit, only=only
    )
    lock: "RunLock | int | None" = None
    if should_write:
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock

    try:
        changed, failed = apply_stale_descriptions(report) if should_write else (0, [])
        for failure in failed:
            print(f"error: not written: {failure}", file=sys.stderr)
        listed = [
            o
            for o in report.outcomes
            if o.reason in ("stale", "not-listed", "text-differs") or args.needs_person
        ]
        # Each listed page that was not (or in a dry run would not be) written.
        left: dict[str, str] = {}
        if only is not None:
            outcomes = {o.page: o for o in report.outcomes}
            for name in only:
                o = outcomes.get(name)
                if o is None:
                    left[name] = (
                        "no such page, it is retired or folded, or its description names "
                        "no ended employer"
                    )
                elif o.reason != "stale":
                    left[name] = f"{o.why} (source: {o.source})"
            for failure in failed:
                name, _colon, why = failure.partition(": ")
                left[name] = why
        status = 1 if failed or left else 0
        if args.json:
            payload = report.to_dict()
            payload["applied"] = should_write
            payload["files_changed"] = changed
            payload["failed"] = failed
            payload["pages"] = [
                {
                    "page": o.page,
                    "reason": o.reason,
                    "why": o.why,
                    "from": o.previous,
                    "to": o.description,
                    "held": o.held,
                    "source": o.source,
                }
                for o in listed
            ]
            payload["listed_not_written"] = [{"page": n, "why": w} for n, w in left.items()]
            sys.stdout.write(json.dumps(payload) + "\n")
            return status
        print(f"scanned: {report.scanned} page(s) under {under}")
        print(f"stale descriptions: {len(report.assignments)}")
        counts = report.counts_by_reason()
        for reason, count in counts.items():
            if reason != "stale":
                print(f"  {reason.replace('-', ' ')}: {count}")
        if counts.keys() - {"stale"} and not args.needs_person:
            print("  (--needs-person lists them)")
        for o in listed:
            old = " ".join((o.previous or "").split())
            if o.description is not None:
                print(f"  {o.page}: {old!r} -> {o.description!r} | source: {o.source}")
            else:
                held = " ".join(o.held.split())
                print(f"  {o.page} ({o.why}): {old!r} | held: {held} | source: {o.source}")
        for name, why in left.items():
            print(f"  listed, not written: {name}: {why}")
        print(
            f"applied: {changed} file(s) written"
            if should_write
            else "dry run: nothing written (pass --apply to write)"
        )
        return status
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def add_description_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum description`` and its ``backfill`` mode."""
    parser = subparsers.add_parser(
        "description",
        help=(
            "Page-summary maintenance: backfill the one-line description: frontmatter the recall "
            "hook injects."
        ),
    )
    parser.set_defaults(func=cmd_description)
    sub = parser.add_subparsers(dest="description_target")

    backfill = sub.add_parser(
        "backfill",
        help="Write description: onto pages that lack it — batched LLM "
        "summaries through the 'classify' knob, or --mechanical for a "
        "zero-LLM opening-paragraph derivation. Dry-run unless --apply. "
        "Never overwrites an existing value. Resumable: re-run to continue.",
    )
    backfill.set_defaults(func=cmd_description)
    backfill.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    backfill.add_argument(
        "--apply",
        action="store_true",
        help="Write the descriptions. Without this flag the command reports and writes nothing.",
    )
    backfill.add_argument(
        "--dry-run",
        action="store_true",
        help="Report without writing. Already the default; OVERRIDES --apply "
        "when both are given (safe mode wins).",
    )
    backfill.add_argument(
        "--stale",
        action="store_true",
        help="Instead of filling empty descriptions, replace one that says no more "
        "than a job the history says has ended with the jobs it says are held, "
        "keeping the first old text in description_previous. No LLM call.",
    )
    backfill.add_argument(
        "--only",
        type=Path,
        default=None,
        metavar="FILE",
        help="With --stale, change only the pages named in FILE, one path below "
        "wiki/ per line. A tab and a new text after it allows that text only.",
    )
    backfill.add_argument(
        "--needs-person",
        action="store_true",
        help="With --stale, also list each page that names an ended employer but "
        "is not changed, with the reason and the held jobs.",
    )
    backfill.add_argument(
        "--mechanical",
        action="store_true",
        help="Derive each description from the page's opening paragraph "
        "instead of an LLM call. Free and instant; lower quality on pages "
        "whose first paragraph is not a summary.",
    )
    backfill.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Decide at most N pages this pass (the rest are reported "
        "'undecided'). Re-run to continue — already-described pages are "
        "skipped, so successive runs drain the backlog.",
    )
    backfill.add_argument(
        "--include-retired",
        action="store_true",
        help="Do not skip pages carrying 'retired: true'.",
    )
    backfill.add_argument(
        "--batch-size",
        type=int,
        default=20,
        help="Pages per LLM call (default: 20).",
    )
    backfill.add_argument(
        "--sample",
        type=int,
        default=0,
        help="Print the first N decided descriptions (dry-run review aid).",
    )
    backfill.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    _add_lock_args(backfill)
