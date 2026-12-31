# SPDX-License-Identifier: Apache-2.0
"""``athenaeum privacy {settle,holds}`` (athenaeum#4002).

Presentation for :mod:`athenaeum.privacy_settle`. Neither command prints a value.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _resolve_knowledge_root,
    exit_when_compile_disabled,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

if TYPE_CHECKING:
    from athenaeum.pii_attribution import AttributionContext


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
        "there. A value it matches moves to its private place and a pointer stays.",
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
    target = getattr(args, "privacy_target", None)
    if target == "holds":
        return _cmd_holds(args)
    if target == "settle":
        if bool(args.page) == bool(args.all):
            print("error: name one page, or give --all", file=sys.stderr)
            return 2
        return _count(args) if args.dry_run else _settle(args)
    print("usage: athenaeum privacy {settle,holds} [...]", file=sys.stderr)
    return 2


def _cmd_holds(args: argparse.Namespace) -> int:
    from athenaeum.privacy_questions import awaiting_put_back, open_counts, short_names
    from athenaeum.privacy_settle import grouped_holds
    from athenaeum.storage import facade_for, hold_rows, load_config

    groups = grouped_holds(hold_rows(args.cache_dir))
    root = _resolve_knowledge_root(args)
    config = load_config(root)
    store = facade_for(root, config)
    counts = open_counts(store, config)
    waiting = Counter(
        (one.shown, one.rule, one.pointer) for one in awaiting_put_back(store, config)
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


def _no_such_page() -> int:
    print("error: no page of the wiki has that uid or file name", file=sys.stderr)
    return 1


def _count(args: argparse.Namespace) -> int:
    """``settle --dry-run``. Exit codes: 0 counted; 1 the page named is not there."""
    from athenaeum.privacy_settle import pages_named, pages_to_settle
    from athenaeum.storage import facade_for, load_config

    root = _resolve_knowledge_root(args)
    store = facade_for(root, load_config(root))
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
            "would go to a new page, as in a rename, a split or a merge. Without --dry-run "
            f"the model is asked about each page, at least {len(found)} question(s) to it, and "
            f"these {sum(by_rule.values())} value(s) leave their pages. You are asked about "
            "each that the model does not call private; more than three of one rule on a page "
            "are one question."
        )
    return 0


@exit_when_compile_disabled("privacy")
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
            for page in list(privacy_settle.pages_to_settle(store, names)):
                outcome = privacy_settle.settle_page(store, page, context())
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
