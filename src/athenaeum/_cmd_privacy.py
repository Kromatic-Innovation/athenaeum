# SPDX-License-Identifier: Apache-2.0
"""``athenaeum privacy {settle,scrub,holds,prune}`` (athenaeum#4002, athenaeum#4003,
athenaeum#4516).

Presentation for :mod:`athenaeum.privacy_settle` and
:func:`athenaeum.storage.clean_unused_records`. No command prints a value.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import logging
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_unusable_config,
    _resolve_knowledge_root,
    exit_when_compile_disabled,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

if TYPE_CHECKING:
    from athenaeum.pii_attribution import AttributionContext
    from athenaeum.storage import StorageFacade


def add_privacy_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum privacy`` and its modes."""
    parser = subparsers.add_parser(
        "privacy",
        help="Values the privacy rules flag: decide about those pages already have, and see "
        "which page writes were held. No value is ever printed.",
    )
    parser.set_defaults(func=cmd_privacy)
    sub = parser.add_subparsers(dest="privacy_target")

    settle = sub.add_parser(
        "settle",
        help="Have the librarian decide about the flagged values on pages that are already "
        "there. Each of them that you have not cleared moves to its private place and a "
        "pointer stays, also when the librarian is not sure or calls it harmless.",
    )
    settle.add_argument("page", nargs="?", help="The uid or file name of one page.")
    settle.add_argument("--all", action="store_true", help="Every page of the wiki.")
    settle.add_argument(
        "--dry-run",
        action="store_true",
        help="Count the undecided values. Asks no model and writes nothing.",
    )
    _add_common(settle)
    _add_lock_args(settle)

    scrub = sub.add_parser(
        "scrub",
        help="For pages compiled before the check before a write: take email addresses and "
        "phone numbers off them and keep each off the wiki. Asks no model. Leaves what you "
        "said is not private. Counts only, unless --apply is given.",
    )
    scrub.add_argument("page", nargs="?", help="The uid or file name of one page.")
    scrub.add_argument("--all", action="store_true", help="Every page of the wiki.")
    how = scrub.add_mutually_exclusive_group()
    how.add_argument("--apply", action="store_true", help="Write the pages.")
    how.add_argument("--dry-run", action="store_true", help="Count only (the default).")
    _add_common(scrub)
    _add_lock_args(scrub)

    prune = sub.add_parser(
        "prune",
        help="Remove the private record of a withheld value that nothing points to any more, "
        "after a wait. Counts only, unless --apply is given.",
    )
    how = prune.add_mutually_exclusive_group()
    how.add_argument(
        "--apply",
        action="store_true",
        help="Mark the records found unused, and remove those marked long enough ago.",
    )
    how.add_argument("--dry-run", action="store_true", help="Count only (the default).")
    prune.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the marks and undo copies are in (default: ~/.cache/athenaeum).",
    )
    _add_common(prune)
    _add_lock_args(prune)

    holds = sub.add_parser(
        "holds",
        help="The page writes held on this machine because a value was not decided, by page "
        "and rule, newest first, and how many withheld values nobody has decided about.",
    )
    holds.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the record is kept in (default: ~/.cache/athenaeum).",
    )
    _add_common(holds)


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of plain text.")


def cmd_privacy(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum privacy``. No mode prints help and returns 2."""
    if getattr(args, "privacy_target", None) is None:
        return _dispatch(args)
    with _nameless_in_logs(args):
        return _dispatch(args)


def _unusable(args: argparse.Namespace) -> int | None:
    """The exit code when ``athenaeum.yaml`` cannot be used: the rules to decide, report and
    move by are in it, and the defaults have none of them (athenaeum#4552)."""
    from athenaeum.storage import load_config

    config = load_config(_resolve_knowledge_root(args))
    return _refuse_unusable_config(config, as_json=args.json)


def _dispatch(args: argparse.Namespace) -> int:
    target = getattr(args, "privacy_target", None)
    if target in ("holds", "settle", "scrub", "prune") and (refused := _unusable(args)) is not None:
        return refused
    if target == "holds":
        return _cmd_holds(args)
    if target == "prune":
        return _prune(args)
    if target == "settle":
        if bool(args.page) == bool(args.all):
            print("error: name one page, or give --all", file=sys.stderr)
            return 2
        return _count(args) if args.dry_run else _settle(args)
    if target == "scrub":
        if bool(args.page) == bool(args.all):
            print("error: name one page, or give --all", file=sys.stderr)
            return 2
        return _apply_scrub(args) if args.apply else _scrub(args)
    print("usage: athenaeum privacy {settle,scrub,holds,prune} [...]", file=sys.stderr)
    return 2


def _cmd_holds(args: argparse.Namespace) -> int:
    from athenaeum.privacy_questions import awaiting_put_back, open_counts, short_names
    from athenaeum.privacy_settle import called as _called
    from athenaeum.privacy_settle import grouped_holds
    from athenaeum.storage import facade_for, hold_rows, load_config

    groups = grouped_holds(hold_rows(args.cache_dir))
    root = _resolve_knowledge_root(args)
    config = load_config(root)
    store = facade_for(root, config)
    counts = open_counts(store, config)
    labels = _nameless(store)
    groups = [{**g, "page": _called(g["page"], labels)} for g in groups]
    waiting = Counter(
        (_called(one.page, labels, one.shown), one.rule, one.pointer)
        for one in awaiting_put_back(store, config)
    )
    answers = [
        {"page": page, "rule": rule, "values": count, "pointer": pointer}
        for (page, rule, pointer), count in sorted(waiting.items())
    ]
    shortened = short_names(store, config)
    if args.json:
        names = [{"name": name, "uid": uid} for name, uid in shortened]
        report = {
            "holds": groups,
            "withheld": counts,
            "answers_waiting": answers,
            "shortened_names": names,
        }
        print(json.dumps(report, indent=2))
        return 0
    print(
        f"Withheld values nobody has decided about: {counts['waiting']} wait for a model's "
        f"answer, {counts['asked']} for yours (athenaeum decisions list). "
        f"{counts['put_back']} you called not private and not back on their page yet."
    )
    for one in answers:
        why = (
            "the next run puts it back"
            if one["pointer"]
            else "the page is gone or has no pointer to it any more, so it stays in its record"
        )
        print(f"{one['page']}  rule={one['rule']} values={one['values']}: {why}")
    if shortened:
        print(
            f"{len(shortened)} page(s) got a name without a value a privacy rule flags. To "
            'change one: athenaeum entity rename --uid <uid> --name "..." --apply'
        )
        for name, uid in shortened:
            print(f"  {name}  uid={uid or '(none)'}")
    if not groups:
        print("No page write was held.")
        return 0
    for g in groups:
        print(
            f"{g['last']}  {g['page']}  rule={g['rule']} detector={g['detector']} "
            f"values={g['count']} held={g['times']} time(s) writer={g['writer']}"
        )
    print(
        "\nA held note stays in raw/. It is tried again when something that decides about it "
        "changes: the note, the allowlist, a decision about its page, a privacy rule or "
        "another setting. This list is not cleared by itself."
    )
    return 0


def _nameless(store: StorageFacade) -> dict[str, str]:
    """:func:`athenaeum.privacy_settle.nameless_pages`; empty for a caller who may not list
    the pages. :func:`athenaeum.privacy_settle.called` then calls every page without a uid
    by :data:`athenaeum.privacy_settle.NAMELESS_GONE`, never by its file name."""
    from athenaeum.privacy_settle import nameless_pages
    from athenaeum.storage import AccessDenied

    try:
        return nameless_pages(store)
    except AccessDenied:
        return {}


@contextlib.contextmanager
def _nameless_in_logs(args: argparse.Namespace) -> Iterator[None]:
    """While a ``privacy`` command runs, its log lines too call a page without a uid as its
    output does."""
    from athenaeum.privacy_settle import without_names
    from athenaeum.storage import facade_for, load_config

    try:
        root = _resolve_knowledge_root(args)
        labels = _nameless(facade_for(root, load_config(root)))
    except Exception:  # noqa: BLE001 — the command says what is wrong with the store itself
        labels = {}
    before = logging.getLogRecordFactory()

    def make(*fields: Any, **more: Any) -> logging.LogRecord:
        record = before(*fields, **more)
        said = record.getMessage()
        if (plain := without_names(said, labels)) != said:
            record.msg, record.args = plain, ()
        return record

    logging.setLogRecordFactory(make)
    try:
        yield
    finally:
        logging.setLogRecordFactory(before)


def _no_such_page() -> int:
    print("error: no page of the wiki has that uid or file name", file=sys.stderr)
    return 1


def _may_read(store: StorageFacade) -> bool:
    """Whether this caller may read what ``settle`` counts by; says so when not. Without it
    a store with no grant would look like one with nothing to do."""
    from athenaeum.privacy_settle import refused_to_caller

    why = refused_to_caller(store)
    if why:
        print(f"error: {why}. Nothing was looked at.", file=sys.stderr)
    return not why


def _count(args: argparse.Namespace) -> int:
    """``settle --dry-run``. Exit codes: 0 counted; 1 the page named is not there."""
    from athenaeum.privacy_settle import pages_named, pages_to_settle
    from athenaeum.storage import facade_for, load_config

    root = _resolve_knowledge_root(args)
    store = facade_for(root, load_config(root))
    if not _may_read(store):
        return 1
    names = list(pages_named(store, args.page))
    if args.page and not names:
        return _no_such_page()
    found = list(pages_to_settle(store, names))
    unusable = any(h.decisions_unreadable for p in found for h in p.held)
    by_rule: dict[str, int] = {}
    for page in found:
        for held in page.held:
            if held.decisions_unreadable:
                continue
            name = f"{held.rule}/{held.detector}"
            by_rule[name] = by_rule.get(name, 0) + held.count
    if args.json:
        pages = [{"page": p.shown, "values": p.count} for p in found]
        report = {
            "pages": pages,
            "values_by_rule": by_rule,
            "decisions_unreadable": unusable,
            "applied": False,
        }
        print(json.dumps(report, indent=2))
        return 0
    for page in found:
        print(f"{page.shown}: {page.count} undecided value(s)")
    for name, count in sorted(by_rule.items()):
        print(f"  {name}: {count}")
    print(f"{len(found)} page(s) with undecided values. Dry run: nothing was written.")
    if unusable:
        print(
            "The decisions recorded so far cannot be read, so the count has decided values "
            "too. The log says which record it is; repair it first."
        )
    elif found:
        print(
            "These pages stay as they are and can be edited. One is held only when its text "
            "would go to a new page, as in a split or a merge. Without --dry-run "
            f"the model is asked about each page, at least {len(found)} question(s) to it, and "
            f"these {sum(by_rule.values())} value(s) leave their pages. You are asked about "
            "each that the model does not call private; more than three of one rule on a page "
            "are one question."
        )
    return 0


@exit_when_compile_disabled("privacy settle")
def _settle(args: argparse.Namespace) -> int:
    """``settle``. Exit codes: 0 every value is decided; 1 no model, no such page, or some
    values are not decided."""
    from athenaeum import privacy_questions, privacy_settle, spend
    from athenaeum.models import TokenUsage
    from athenaeum.pii_attribution import build_attribution_context
    from athenaeum.privacy_decide import deciding
    from athenaeum.provider import build_llm_client, resolve_provider
    from athenaeum.provider_gate import store_allowed_providers
    from athenaeum.storage import facade_for, load_config

    root = _resolve_knowledge_root(args)
    config = load_config(root)
    client = build_llm_client(
        config,
        aspect="compile",
        knob="privacy",
        allowed_providers=store_allowed_providers(config),
    )
    if client is None:
        print(
            "error: no LLM client is configured for the 'privacy' knob "
            "(check llm.provider / ANTHROPIC_API_KEY)",
            file=sys.stderr,
        )
        return 1
    store = facade_for(root, config)
    if not _may_read(store):
        return 1
    lock = _acquire_or_exit(store, args, config)
    if isinstance(lock, int):
        return lock
    names = list(privacy_settle.pages_named(store, args.page))
    if args.page and not names:
        if lock is not None:
            lock.release()
        return _no_such_page()
    usage, provider = TokenUsage(), resolve_provider(config, knob="privacy")

    @functools.cache
    def context() -> AttributionContext:
        return build_attribution_context(store, config)

    def may_ask() -> bool:
        return spend.ceiling_tripped(usage, provider=provider, config=config, store=store) is None

    results: dict[str, int] = {privacy_settle.SETTLED: 0, privacy_settle.UNDECIDED: 0}
    try:
        with deciding(client, config, usage, may_ask=may_ask):
            todo = list(privacy_settle.pages_to_settle(store, names))
            for number, page in enumerate(todo):
                try:
                    outcome = privacy_settle.settle_page(store, page, context())
                except Exception as exc:  # noqa: BLE001 — said, not raised
                    print(
                        f"error: stopped at {page.shown} ({type(exc).__name__}). "
                        f"{results[privacy_settle.SETTLED]} page(s) settled, "
                        f"{results[privacy_settle.UNDECIDED]} not, "
                        f"{len(todo) - number} not looked at or not finished.",
                        file=sys.stderr,
                    )
                    return 1
                results[outcome] += 1
                if not args.json:
                    print(f"{page.shown}: {outcome}")
            questions = privacy_questions.review(store, config)
    finally:
        spend.record_spend(
            usage,
            run_type=spend.RUN_TYPE_PRIVACY_SETTLE,
            provider=provider,
            config=config,
            store=store,
        )
        if lock is not None:
            lock.release()
    if args.json:
        print(json.dumps({**results, "questions": questions, "applied": True}))
    else:
        print(f"{results['settled']} page(s) settled, {results['undecided']} not.")
        if questions:
            print(f"{questions} question(s) for you: athenaeum decisions list")
    return 1 if results[privacy_settle.UNDECIDED] else 0


def _scrub(args: argparse.Namespace) -> int:
    """``scrub``. Exit codes: 0 counted, or every page that can be written is; 1 no such
    page, or something failed."""
    from athenaeum import privacy_settle
    from athenaeum.pii_attribution import build_attribution_context
    from athenaeum.storage import ClearsUnreadable, facade_for, load_config

    root = _resolve_knowledge_root(args)
    config = load_config(root)
    store = facade_for(root, config)
    lock = None
    if args.apply:
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock
    written: list[str] = []
    stopped = ""
    plans: list[privacy_settle.Scrub] = []
    try:
        listed = privacy_settle.listed_pages(store)
        places = {name: number for number, name in enumerate(listed, start=1)}
        names = listed
        if args.page:
            named = set(privacy_settle.pages_named(store, args.page))
            names = [name for name in listed if name in named]
            if not names:
                return _no_such_page()
        try:
            kept = privacy_settle.said_not_private(store, config)
        except ClearsUnreadable as exc:
            print(f"error: {exc}. Nothing was taken off a page.", file=sys.stderr)
            return 1
        for name in names:
            plan = privacy_settle.plan_scrub(store, name, config, kept, places[name])
            if plan is not None:
                plans.append(plan)
        ready = [p for p in plans if p.spans and not p.left]
        if args.apply and ready:
            context = build_attribution_context(store, config)
            for plan in ready:
                try:
                    if privacy_settle.scrub_page(store, plan, context):
                        written.append(plan.shown)
                except Exception as exc:  # noqa: BLE001 — said, not raised
                    stopped = f"stopped at {plan.shown} ({type(exc).__name__})"
                    break
    except Exception as exc:  # noqa: BLE001 — nothing is written while the pages are read
        print(
            f"error: stopped while reading the pages ({type(exc).__name__}). "
            "Nothing was written.",
            file=sys.stderr,
        )
        return 1
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()
    alone = [p for p in plans if p.no_uid]
    failed = [
        p
        for p in plans
        if not p.no_uid and (p.left or (args.apply and p.spans and p.shown not in written))
    ]
    values = sum(len(p.spans) for p in plans)
    nowhere = sum(p.nowhere for p in plans)
    if stopped:
        done = ", ".join(written) or "none"
        rest = ", ".join(p.shown for p in failed) or "none"
        print(f"error: {stopped}. Written: {done}. Not written: {rest}.", file=sys.stderr)
    code = 1 if args.apply and (failed or stopped) else 0
    if args.json:
        rows = [{"page": p.shown, "values": len(p.spans), "left": p.left} for p in plans]
        report = {"pages": rows, "values": values, "written": len(written), "applied": args.apply}
        counts = {"left_alone": len(alone), "failed": len(failed) if args.apply else 0}
        print(json.dumps({**report, **counts, "stored_nowhere": nowhere}, indent=2))
        return code
    for plan in plans:
        if plan.left:
            count = f"{len(plan.spans)} value(s), " if plan.spans else ""
            print(f"{plan.shown}: {count}left as it is: {plan.left}")
        elif plan.spans:
            state = "" if not args.apply else " taken off" if plan.shown in written else " left"
            print(f"{plan.shown}: {len(plan.spans)} value(s){state}")
    if nowhere:
        print(f"{nowhere} value(s) that a setting stores nowhere were left, so nothing is lost.")
    if not args.apply:
        print(f"{values} value(s) on {len(plans)} page(s). Nothing was written; add --apply.")
        return code
    print(
        f"{len(written)} page(s) written, {len(alone)} left alone for having no uid, "
        f"{len(failed)} failed."
    )
    if written:
        print(_KEPT_WHERE)
    return code


#: Where ``scrub`` puts what it takes off a page, and how the owner reads it.
_KEPT_WHERE = (
    "What was taken off is kept in the private location: on the page's own record, or as a "
    "file under _attribution/suspects/ there. `athenaeum attribution show <file name without "
    ".md>` prints such a file's value."
)


#: ``scrub --apply`` writes pages, so it stops where compiling is switched off.
_apply_scrub = exit_when_compile_disabled("privacy scrub --apply")(_scrub)


def _prune(args: argparse.Namespace) -> int:
    """``prune``. Exit codes: 0 done or counted; 1 something could not be read, so nothing was
    removed or marked, or a record could not be removed."""
    from athenaeum.clock import now_epoch
    from athenaeum.config import resolve_unused_record_days
    from athenaeum.storage import clean_unused_records, facade_for, load_config

    root = _resolve_knowledge_root(args)
    config = load_config(root)
    store = facade_for(root, config)
    if not _may_read(store):
        return 1
    lock = None
    if args.apply:
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock
    days = resolve_unused_record_days(config)
    try:
        result = clean_unused_records(
            store,
            config,
            apply=args.apply,
            wait_days=days,
            now=datetime.fromtimestamp(now_epoch(), tz=timezone.utc),
            cache_dir=args.cache_dir,
        )
    except Exception as exc:  # noqa: BLE001 - said by kind only: a message can name a file
        print(f"error: stopped ({type(exc).__name__}). Run it again.", file=sys.stderr)
        return 1
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()
    failed = bool(result.problems or result.not_removed)
    for problem in result.problems:
        print(f"error: {problem}", file=sys.stderr)
    if args.json:
        report = {"ok": not failed, "applied": args.apply, "wait_days": days}
        counts = {} if result.problems else result.counts()
        print(json.dumps({**report, **counts, "problems": result.problems}))
        return 1 if failed else 0
    if result.problems:
        print("error: not every place could be read. Nothing was removed.", file=sys.stderr)
        return 1
    print(
        f"{result.records} private record(s): {result.in_use} pointed to, "
        f"{result.held_elsewhere} kept for a contact record, "
        f"{result.waiting_on_owner} waiting for your answer, "
        f"{result.unused} unused and waiting {days} day(s), {result.ready} ready to remove."
    )
    if args.apply:
        print(f"removed {result.removed}.")
        if result.not_removed:
            print(
                f"{result.not_removed} could not be removed; the next run tries again.",
                file=sys.stderr,
            )
    else:
        print("Nothing was written. --apply marks the unused ones and removes the ready ones.")
    return 1 if failed else 0
