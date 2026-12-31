# SPDX-License-Identifier: Apache-2.0
"""``athenaeum {init,status,disable,enable,spend}`` — knowledge-base lifecycle.

Five small, independent subcommands grouped here because each is a thin,
single-purpose operator command over knowledge-base or process-level state
(create the directory, report status, flip the kill switch, report spend) —
none warrants its own module, and they share no code with the compile/index
pipeline (``_cmd_index.py``) or the ``run`` pipeline (``_cmd_run.py``).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` (or a small same-domain group module like this
one) and registers via ``add_<name>_subparser`` — this is where a NEW
subcommand goes, not inline in ``cli.py``'s ``main()``. This module may
import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry points, kept lazy/local to keep top-level import
cost down.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import facade_for
from athenaeum.storage import local as _local_storage


def _resolved(path: Path) -> Path:
    """*path* made absolute with symlinks followed (``Path.resolve``), through storage."""
    return _local_storage.probe(path).resolved


def add_lifecycle_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``init``, ``status``, ``disable``, ``enable``, ``spend``."""

    # init command
    init_parser = subparsers.add_parser(
        "init", help="Initialize a new knowledge directory"
    )
    init_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Target directory (default: ~/knowledge)",
    )
    init_parser.add_argument(
        "--no-history",
        action="store_true",
        help="Keep plain files: write `storage.history: none` into the new athenaeum.yaml and "
        "create no git repository (no git command runs). Without a repository there are no "
        "history-based commands; deleted content is recoverable from the undo area within "
        "librarian.undo_window_days, then through your storage medium.",
    )
    init_parser.add_argument(
        "--with-templates",
        action="store_true",
        help="Also copy bundled entity-author templates "
        "(person/company/project/concept/source) into <path>/templates/.",
    )
    init_parser.add_argument(
        "--templates-dest",
        type=Path,
        default=None,
        help="Override the templates destination directory "
        "(default: <path>/templates).",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing template files at the destination; "
        "no backup is created (only applies with --with-templates and/or "
        "--with-rules).",
    )
    init_parser.add_argument(
        "--with-rules",
        action="store_true",
        help="Also copy bundled EXAMPLE shape rules into <path>/rules/. Every example ships 'mode: "
        "observe' -- installing them changes nothing until you review "
        "wiki/_shape_rule_dispositions.jsonl and edit a copy to 'mode: live'. See "
        "https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/design/shape-rules.md.",
    )
    init_parser.add_argument(
        "--rules-dest",
        type=Path,
        default=None,
        help="Override the shape-rules destination directory "
        "(default: <path>/rules).",
    )
    init_parser.add_argument(
        "--owner-name",
        default=None,
        help="Also record the owner: create the owner's person page and write owner.uid into "
        "athenaeum.yaml -- the same code path as 'athenaeum owner set --name'. Omit to "
        "configure no owner.",
    )
    init_parser.set_defaults(func=cmd_init)

    # status command
    status_parser = subparsers.add_parser("status", help="Show knowledge base status")
    status_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    status_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the kill-switch state and the ingest stamp "
        "(default: ~/.cache/athenaeum).",
    )
    status_parser.add_argument(
        "--scan",
        action="store_true",
        help="Read every page to measure the entity counts, the page backlog and "
        "the uncited pages, and keep the counts. Without it they come from the "
        "last measurement, with its time.",
    )
    status_parser.add_argument(
        "--verbose",
        action="store_true",
        help="Implies --scan. Also list the page names behind the page-recompile backlog "
        "counts. Without it the backlog block is counts only.",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the whole status snapshot as JSON on stdout instead of "
        "the human-readable report (the kill-switch line is suppressed so "
        "the output is parseable). The API dollar limits are under "
        "spend_limit_fields.per_run and .per_day, each with amount (dollars, "
        "null for no limit), source (environment, config, default, none or "
        "skipped) and is_default.",
    )
    status_parser.set_defaults(func=cmd_status)

    # disable / enable commands — the kill switch (issue athenaeum#379)
    disable_parser = subparsers.add_parser(
        "disable",
        help="Turn athenaeum's background work off (compile, detectors, "
        "recall, notifications). Reversible with 'athenaeum enable'.",
    )
    disable_parser.add_argument(
        "--compile",
        action="store_true",
        help="Granular: stop only the expensive compile/detect pass -- "
        "every command that calls a model to compile (session-end, run, "
        "ingest, drain, dedupe wiki-pages, recompile, audit, description, "
        "decisions recompare) no-ops -- leave recall on.",
    )
    disable_parser.add_argument(
        "--reason",
        type=str,
        default=None,
        help="Optional note recorded in the state file and shown by "
        "'athenaeum status'.",
    )
    disable_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for the state file "
        "(default: ~/.cache/athenaeum).",
    )
    disable_parser.set_defaults(func=cmd_disable)

    enable_parser = subparsers.add_parser(
        "enable",
        help="Undo 'athenaeum disable' — restore all background work.",
    )
    enable_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for the state file "
        "(default: ~/.cache/athenaeum).",
    )
    enable_parser.set_defaults(func=cmd_enable)

    # spend command — report the durable LLM-spend ledger (issue athenaeum#378)
    spend_parser = subparsers.add_parser(
        "spend",
        help="Report LLM spend from the durable ledger ($ for API, tokens for "
        "subscription — never blended)",
    )
    spend_parser.add_argument(
        "--since",
        type=str,
        default="7d",
        help="Lower bound: a window (7d / 24h / 30m / 2w) or an ISO date "
        "(2026-07-01). Default: 7d.",
    )
    spend_parser.add_argument(
        "--by-model", action="store_true", help="Break down per serving model."
    )
    spend_parser.add_argument(
        "--by-provider",
        action="store_true",
        help="Break down per run type within each cost path.",
    )
    spend_parser.add_argument(
        "--by-knob",
        action="store_true",
        help="Break down per model knob (classify/write/resolve/topic/"
        "reasoning_t1/reasoning_t2).",
    )
    spend_parser.add_argument(
        "--by-surface",
        action="store_true",
        help="Break down per declared non-batched surface (C4 contradiction "
        "detector/resolver, same-page multi-merge, the truncation retry, "
        "the tier-3 full-echo fallback) plus an unattributed remainder.",
    )
    spend_parser.add_argument(
        "--reprice",
        action="store_true",
        help="Recompute historical rows from their per-model token attribution "
        "at the CURRENT rates and report the delta against the stored figures. "
        "READ-ONLY — the ledger file is never modified.",
    )
    spend_parser.add_argument(
        "--ceiling-backtest",
        action="store_true",
        help="Replay candidate spend ceilings (--candidate-* below) against the ledger in the "
        "--since window and report per-run/per-day trip rates, using the SAME "
        "ceiling_tripped() predicate a live run is gated on. Does not choose or arm any "
        "ceiling — that is an operator decision — this only reports what a candidate value "
        "would have done. READ-ONLY — the ledger file is never modified."
    )
    spend_parser.add_argument(
        "--candidate-max-tokens-per-run",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.max_tokens_per_run value to replay.",
    )
    spend_parser.add_argument(
        "--candidate-max-tokens-per-day",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.max_tokens_per_day value to replay.",
    )
    spend_parser.add_argument(
        "--candidate-max-usd-per-run",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.max_usd_per_run value to replay.",
    )
    spend_parser.add_argument(
        "--candidate-max-usd-per-day",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.max_usd_per_day value to replay.",
    )
    spend_parser.add_argument(
        "--candidate-weekly-token-limit",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.weekly_token_limit value to replay "
        "(only takes effect paired with --candidate-max-pct-per-day).",
    )
    spend_parser.add_argument(
        "--candidate-max-pct-per-day",
        type=float,
        default=None,
        help="Ceiling backtest: candidate spend.max_pct_per_day value to replay "
        "(only takes effect paired with --candidate-weekly-token-limit).",
    )
    spend_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON (what /good-morning consumes).",
    )
    spend_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory for config resolution (default: ~/knowledge).",
    )
    spend_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache dir holding spend.jsonl (default: ATHENAEUM_CACHE_DIR env, "
        "else ~/.cache/athenaeum).",
    )
    spend_parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="Explicit ledger file path (overrides --cache-dir and config).",
    )
    spend_parser.set_defaults(func=cmd_spend)


def _print_git_hooks_notice(target: Path) -> None:
    """Say that athenaeum's own git operations skip hooks and signing, unless opted in."""
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage import hooks_and_signing_enabled, load_config
    from athenaeum.storage_settings import resolve_storage_git_hooks_and_signing

    try:
        declared: bool | None = resolve_storage_git_hooks_and_signing(load_config(target))
    except StorageConfigError:
        declared = None
    try:
        enabled = hooks_and_signing_enabled(override=declared)
    except ValueError:
        enabled = False
    if enabled:
        return
    print(
        "Git hooks and commit signing are skipped for athenaeum's own git operations "
        "(commit, tag, push), so a pre-commit hook or a signing requirement does not run "
        "on them.\n"
        "  To run your hooks and signing, set `storage.git.hooks_and_signing: true` in "
        f"{target / 'athenaeum.yaml'} or export ATHENAEUM_GIT_HOOKS_AND_SIGNING=1.\n"
        "  See https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/guides/"
        "git-hooks-and-signing.md"
    )


def _ensure_installation_key() -> None:
    """Create this installation's key if absent (athenaeum#3290); a second init keeps it."""
    from athenaeum.access import install_key
    from athenaeum.storage import local

    try:
        print(f"Installation key: {install_key.installation_id()[1]}")
    except (OSError, local.LocalRefusal, install_key.InstallKeyError) as exc:
        print(f"warning: could not create the installation key: {exc}", file=sys.stderr)


def cmd_init(args: argparse.Namespace) -> int:
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.doctor import check_key_mode
    from athenaeum.init import (
        check_copy_destination,
        copy_example_rules,
        copy_templates,
        init_knowledge_dir,
    )
    from athenaeum.provider import ProviderConfigError, resolve_provider
    from athenaeum.storage import load_config

    # A destination the knowledge directory cannot hold is refused here, before
    # `init_knowledge_dir` creates anything (a flag that is ignored is not checked).
    knowledge_root = Path(args.path).expanduser()
    for wanted, flag, kind in (
        (getattr(args, "with_templates", False), args.templates_dest, "templates"),
        (getattr(args, "with_rules", False), getattr(args, "rules_dest", None), "rules"),
    ):
        if wanted and flag:
            check_copy_destination(
                _resolved(Path(flag).expanduser()), knowledge_root, what=kind
            )

    no_history = bool(getattr(args, "no_history", False))
    target = init_knowledge_dir(args.path, history="none" if no_history else "git")
    print(f"Initialized knowledge directory at {target}")
    _ensure_installation_key()
    if not no_history:
        _print_git_hooks_notice(target)
    if no_history:
        from athenaeum.config_core import StorageConfigError
        from athenaeum.storage_settings import resolve_storage_history

        try:
            declared = resolve_storage_history(load_config(target))
        except StorageConfigError:
            declared = "invalid"
        if declared != "none":
            print(
                f"warning: {target / 'athenaeum.yaml'} already existed and was not "
                "changed; set `storage.history: none` there to keep plain files.",
                file=sys.stderr,
            )
        else:
            print("History: none (plain files; no git repository was created).")

    if getattr(args, "owner_name", None):
        from athenaeum._cmd_owner import apply_owner_set

        rc = apply_owner_set(facade_for(target), args.owner_name, None)
        if rc:
            return rc

    # Issue athenaeum#2367: disclose which LLM provider backs compiles, and
    # (the missing-credential counter-example) name exactly what is absent
    # and how to fix it when neither an API key nor a usable `claude` login
    # is available -- the SAME check `athenaeum doctor` runs
    # (`doctor.check_key_mode`), so the two commands can never disagree about
    # what is actually configured/available. Resolved for the SAME `"topic"`
    # knob `check_key_mode` resolves internally (rather than the knob-less
    # global default) so a per-knob override (`llm.providers.topic` /
    # `ATHENAEUM_TOPIC_LLM_PROVIDER`) can never make the printed provider
    # name disagree with the status `check_key_mode` just evaluated.
    # `resolve_provider` raises `ProviderConfigError` on an unrecognized
    # value (typo'd `llm.provider` / `llm.providers.topic`, or a bad
    # `ATHENAEUM_*_LLM_PROVIDER` env) -- caught here so a misconfigured
    # provider is reported the same actionable way AC5 requires, rather than
    # crashing `init` with a traceback after the knowledge directory has
    # already been created on disk.
    cfg = load_config(target)
    try:
        provider: str | None = resolve_provider(cfg, knob="topic")
    except ProviderConfigError:
        provider = None
    key_mode = check_key_mode(cfg, resolve_cache_dir(None))
    if key_mode.status == "ok" and provider is not None:
        if provider == "claude-cli":
            print(
                "LLM provider: claude-cli (Claude Code subscription login) — "
                "compiles draw on your Claude Code plan's usage limits.\n"
                "  Measured on 0.28.0 (2026-11-20), 0.29.0 (2026-11-21) and 0.32.0 "
                "(2026-12-01): about 2-3 model calls, 2,800-7,000 tokens (in+out) "
                "and 17-50 s per note; 3 notes in one run took 7-9 calls, about "
                "9,200-11,200 tokens and 51-67 s.\n"
                "  Per-run caps: `athenaeum run` stops at 50 files / 800 API calls, "
                "`athenaeum session-end` at 20 files / 100 API calls."
            )
        else:
            print(
                "LLM provider: api (ANTHROPIC_API_KEY) — compiles use your "
                "Anthropic API usage/billing."
            )
    else:
        print(f"warning: {key_mode.detail}", file=sys.stderr)
        print(f"  fix: {key_mode.fix}", file=sys.stderr)

    if getattr(args, "with_templates", False):
        dest = args.templates_dest if args.templates_dest else target / "templates"
        dest = _resolved(dest.expanduser())
        written, skipped = copy_templates(dest, force=args.force)
        for fname in written:
            print(f"  wrote   {dest / fname}")
        for fname in skipped:
            print(f"  skipped {dest / fname} (exists; pass --force to overwrite)")
    elif args.templates_dest is not None:
        print(
            "warning: --templates-dest is ignored without --with-templates; "
            "no templates were copied.",
            file=sys.stderr,
        )

    if getattr(args, "with_rules", False):
        rules_dest = args.rules_dest if args.rules_dest else target / "rules"
        rules_dest = _resolved(rules_dest.expanduser())
        written, skipped = copy_example_rules(rules_dest, force=args.force)
        for fname in written:
            print(f"  wrote   {rules_dest / fname} (mode: observe)")
        for fname in skipped:
            print(f"  skipped {rules_dest / fname} (exists; pass --force to overwrite)")
    elif getattr(args, "rules_dest", None) is not None:
        print(
            "warning: --rules-dest is ignored without --with-rules; "
            "no rules were copied.",
            file=sys.stderr,
        )
    # Issue athenaeum#2316 ruling 1: init OFFERS the opt-in memory-compile
    # command but never runs it — no discovery, no read, no per-run pipeline
    # logic added here. A plain print, unconditional, so this stays exactly
    # what init.py's factoring rule requires of this module too.
    print(
        "\nTip: if you have existing Claude Code memory files, "
        "'athenaeum import-memory' can offer to compile them (opt-in; "
        "reads nothing until you agree)."
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """``athenaeum status``.

    ``--json`` (issue athenaeum#2536 AC5) prints the :class:`~athenaeum.
    status.StatusInfo` snapshot itself, so every figure the human report
    derives -- including the whole ``page_recompile`` backlog block under
    that one key -- is machine-readable without parsing prose. The
    kill-switch line is suppressed in that mode for the obvious reason: it
    is not part of the snapshot and would make stdout unparseable.
    """
    import json

    from athenaeum._cli_shared import _refuse_unusable_config
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.intake_waiting import set_aside_summary
    from athenaeum.killswitch import format_status_line
    from athenaeum.status import format_status, status
    from athenaeum.storage import load_config

    as_json = bool(getattr(args, "json", False))

    # Kill-switch state (issue athenaeum#379) is process/cache state, independent of the
    # knowledge base — report it first so 'athenaeum status' always answers
    # "is it on?" even when the knowledge directory is missing.
    if not as_json:
        print(format_status_line(getattr(args, "cache_dir", None)))
        print()

    target = _resolved(args.path.expanduser())
    if not _local_storage.probe(target).exists:
        # Under --json the two prose lines go to stderr, so stdout stays
        # either valid JSON or empty — never half-JSON prose.
        stream = sys.stderr if as_json else sys.stdout
        print(f"Knowledge directory not found: {target}", file=stream)
        print(
            f"Run 'athenaeum init --path {args.path}' first, then retry.",
            file=stream,
        )
        return 1
    # athenaeum#4255: a default status reads no page.
    scan = bool(getattr(args, "scan", False) or getattr(args, "verbose", False))
    if scan and (unusable := _refuse_unusable_config(load_config(target), as_json=as_json)):
        return unusable  # what is private is in the settings, and the figures are kept
    info = status(facade_for(target), scan=scan)
    # athenaeum#4159: raw files `ingest` set aside, with where their names are.
    set_aside, names_in = set_aside_summary(resolve_cache_dir(getattr(args, "cache_dir", None)))
    if as_json:
        # ``default=str`` only so an unexpected non-JSON-native value a
        # future StatusInfo key introduces degrades to its repr instead of
        # raising — status must never break (see status.py's contract).
        extra = {"ingest_set_aside": set_aside} if set_aside else {}
        print(json.dumps({**info, **extra}, indent=2, sort_keys=True, default=str))
        return 0
    print(format_status(info, verbose=bool(getattr(args, "verbose", False))))
    if set_aside:
        counts = ", ".join(f"{reason}={n}" for reason, n in set_aside.items())
        print(f"Raw files set aside by ingest: {counts}")
        print(f"  names: {names_in}")
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    """Kill switch (athenaeum#379): stop athenaeum background work, reversibly."""
    from athenaeum import killswitch

    scope = killswitch.SCOPE_COMPILE if args.compile else killswitch.SCOPE_ALL
    path = killswitch.disable(
        scope, reason=args.reason, cache_dir=getattr(args, "cache_dir", None)
    )
    if scope == killswitch.SCOPE_COMPILE:
        print(
            "athenaeum disabled (compile): the compile/detect pass is off for "
            "both 'session-end' and 'run'; recall stays on."
        )
    else:
        print(
            "athenaeum disabled: all background work is off — compile, "
            "contradiction detection, recall, and notifications."
        )
    print(f"State: {path}")
    print("Re-enable with: athenaeum enable")

    env_state = killswitch.current_state(getattr(args, "cache_dir", None))
    if env_state.source == "env" and env_state.scope != scope:
        print(
            f"note: {killswitch.ENV_VAR}={os.environ.get(killswitch.ENV_VAR)!r} "
            f"overrides the state file (effective scope: {env_state.scope}).",
            file=sys.stderr,
        )
    return 0


def cmd_enable(args: argparse.Namespace) -> int:
    """Kill switch (athenaeum#379): undo 'athenaeum disable'."""
    from athenaeum import killswitch

    removed = killswitch.enable(cache_dir=getattr(args, "cache_dir", None))
    if removed:
        print("athenaeum enabled: background work restored.")
    else:
        print("athenaeum was already enabled (no state file to remove).")

    env = killswitch.current_state(getattr(args, "cache_dir", None))
    if env.source == "env":
        print(
            f"warning: {killswitch.ENV_VAR}={os.environ.get(killswitch.ENV_VAR)!r} "
            f"still forces disabled (scope: {env.scope}); unset it to fully "
            "re-enable.",
            file=sys.stderr,
        )
        return 0
    return 0


def cmd_spend(args: argparse.Namespace) -> int:
    """Report LLM spend from the durable ledger (issue athenaeum#378).

    Separates real API DOLLARS from subscription TOKENS — never a blended
    figure. ``--json`` emits the machine-readable shape ``/good-morning``
    consumes; the human default renders the two paths as distinct rows.

    ``--reprice`` (issue athenaeum#788) switches the report to recompute each row
    from its stored per-model token attribution at the CURRENT rate table —
    including the operator's ``athenaeum.yaml`` ``pricing:`` overrides (issue
    athenaeum#783) — and show the delta against the stored figures. Strictly
    READ-ONLY: it opens the ledger for reading only, exactly as the default
    report does.
    """
    import json

    from athenaeum import spend
    from athenaeum.clock import now_iso
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.storage import load_config

    target = _resolved(args.path.expanduser())
    config = load_config(target) if _local_storage.probe(target).exists else None
    # The store the reservation reader takes: the opened one over an existing knowledge
    # root. A root that does not exist has no store, and the reader reads the
    # cache-dir ledger alone (athenaeum#3919).
    reservation_store = None if config is None else facade_for(target, config)

    if args.ledger is not None:
        ledger_path = _resolved(args.ledger.expanduser())
    else:
        ledger_path = spend.resolve_ledger_path(
            config,
            cache_dir=_resolved(resolve_cache_dir(args.cache_dir)),
        )

    try:
        since_dt = spend.parse_since(args.since)
    except ValueError:
        print(
            f"Invalid --since value: {args.since!r} — use a window (7d / 24h / "
            f"30m / 2w) or an ISO date (2026-07-01).",
            file=sys.stderr,
        )
        return 2

    records = spend.read_ledger(ledger_path, since=since_dt)

    if getattr(args, "reprice", False):
        # Issue athenaeum#788: reprice against the rate table the operator is on
        # NOW, which means installing their `athenaeum.yaml` `pricing:` section
        # (issue athenaeum#783) first — same REPLACE-wholesale call `athenaeum run`
        # makes. Without this the reprice would silently read the code-default
        # table and report a "current" figure that is not the operator's.
        # Deliberately NOT gated behind preflight_model_rates: that preflight
        # fails a RUN loudly on an unpriced model it is about to use, whereas a
        # historical row naming a model the current table does not price is a
        # legitimate thing to report on, not a reason to refuse the report.
        from athenaeum.models import configure_model_rates
        from athenaeum.spend_settings import resolve_model_rates

        configure_model_rates(resolve_model_rates(config))
        repriced = spend.reprice(records)
        if args.json:
            print(
                json.dumps(
                    {
                        "since": now_iso(since_dt),
                        "ledger_path": str(ledger_path),
                        "reprice": repriced,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(spend.format_reprice(repriced, since_label=args.since))
        return 0

    if getattr(args, "ceiling_backtest", False):
        # Issue athenaeum#1407: replay candidate ceilings against the ledger
        # via the SAME ceiling_tripped() predicate a live run is gated on.
        # Deliberately does not choose or arm anything — that stays an
        # operator decision on athenaeum#1153.
        candidates = {
            "max_tokens_per_run": args.candidate_max_tokens_per_run,
            "max_tokens_per_day": args.candidate_max_tokens_per_day,
            "max_usd_per_run": args.candidate_max_usd_per_run,
            "max_usd_per_day": args.candidate_max_usd_per_day,
            "weekly_token_limit": args.candidate_weekly_token_limit,
            "max_pct_per_day": args.candidate_max_pct_per_day,
        }
        report = spend.ceiling_backtest(records, candidates, config=config)
        if args.json:
            print(
                json.dumps(
                    {
                        "since": now_iso(since_dt),
                        "ledger_path": str(ledger_path),
                        "ceiling_backtest": report,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(spend.format_ceiling_backtest(report))
        return 0

    summary = spend.summarize(
        records,
        by_model=args.by_model,
        by_provider=args.by_provider,
        by_knob=args.by_knob,
        by_surface=args.by_surface,
    )

    # Issue athenaeum#1135 (AC2/6): an ADDITIONAL day-scoped figure alongside the
    # ``--since``-window totals above — today's spend against the SAME
    # per-day ceiling ``athenaeum run``'s budget check (spend.ceiling_tripped)
    # actually enforces, so the report agrees with what would stop a run
    # right now. Never replaces the existing totals or narrows --since (see
    # spend.budget_window_status's docstring for why). Best-effort: a
    # failure here must not crash the whole report over an ADDITIVE section.
    try:
        budget_window = spend.budget_window_status(config, ledger_path=ledger_path)
    except Exception:  # noqa: BLE001 — additive section, never breaks the report
        budget_window = None

    # Issue athenaeum#1147 AC9: committed-but-unbilled batch spend. A batch is
    # paid for the moment it is submitted, but ``add_batch_tokens`` only books
    # it at COLLECT — so between a submit run and its collect run there is real
    # money the ledger above cannot see. Surfacing it here means an operator
    # can answer "what have I committed?" without hand-tracing the reservation
    # ledger. Additive and best-effort, exactly like the budget window above.
    try:
        outstanding = spend.counted_reservations(
            reservation_store,
            cache_dir=_resolved(resolve_cache_dir(args.cache_dir)),
        )
    except Exception:  # noqa: BLE001 — additive section, never breaks the report
        outstanding = []

    if args.json:
        payload = {
            "since": now_iso(since_dt),
            "ledger_path": str(ledger_path),
            **summary,
        }
        if budget_window is not None:
            payload["budget_window"] = budget_window
        payload["outstanding_reservations"] = {
            "count": len(outstanding),
            "est_usd": round(
                sum(float(r.get("est_usd") or 0.0) for r in outstanding), 6
            ),
            "batches": outstanding,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            spend.format_summary(
                summary,
                since_label=args.since,
                by_model=args.by_model,
                by_provider=args.by_provider,
                by_knob=args.by_knob,
                by_surface=args.by_surface,
            )
        )
        budget_window_line = (
            spend.format_budget_window(budget_window)
            if budget_window is not None
            else None
        )
        if budget_window_line:
            print(budget_window_line)
        if outstanding:
            total = sum(float(r.get("est_usd") or 0.0) for r in outstanding)
            print(
                f"in flight: {len(outstanding)} batch(es) committed but not yet "
                f"billed, est. ${total:.2f} (athenaeum#1147)"
            )
            for record in outstanding:
                print(
                    f"  {record.get('batch_id')} "
                    f"[{record.get('knob')}] "
                    f"reserved {record.get('day')} "
                    f"est. ${float(record.get('est_usd') or 0.0):.2f}"
                )
    return 0
