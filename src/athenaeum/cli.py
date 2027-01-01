# SPDX-License-Identifier: Apache-2.0
"""Athenaeum CLI entry point — L5 presentation layer.

Contract: :func:`build_parser` builds one ``argparse.ArgumentParser``, wiring
EVERY subcommand's subparser via a sibling ``_cmd_*.py`` module's
``add_*_subparser(subparsers)`` function; :func:`main` calls it, parses
``argv``, then dispatches with a single ``return args.func(args)``. Every
subparser calls
``set_defaults(func=<handler>)`` at declaration time (in its
``add_*_subparser``), binding parser → handler once, up front — ``main()``
itself contains no per-command branching. A missing subcommand prints help
and returns 0; an unrecognized one is rejected by argparse itself before
``main()`` ever sees ``args.command``.

Each top-level subcommand is owned by exactly one sibling ``_cmd_*.py``
module (some modules own a small group of closely-related subcommands,
e.g. ``_cmd_lifecycle`` owns init/status/disable/enable/spend). The
authoritative, exhaustive roster of top-level command name -> owning
module is ``_SUBCOMMAND_LOADERS`` below — read it (or
``build_parser()``'s assembled tree) for the current module count and
command set rather than this paragraph; enumerating them here too is
exactly the kind of content that drifted stale (a hardcoded module count
and an incomplete module list, issue athenaeum#2440).

FACTORING RULE: **every subcommand lives in its own ``_cmd_<name>.py`` module
(or a small same-domain group module) with an ``add_<name>_subparser(subparsers)``
function that both builds the parser AND calls ``set_defaults(func=...)``,
wired into ``main()`` via a lazy import + one call — never inline in
``main()`` and never as an ``elif`` branch.** The ``_cmd_*`` modules are the
only place new subcommand wiring goes.

Layering: L5 (presentation, top of the stack). May import anything below
it (L0-L4) plus the ``_cmd_*.py`` sibling modules; nothing below may import
this module. Owns process-level concerns only: argv parsing, exit codes,
and top-level dispatch. Must NOT contain merge/tier/resolution business
logic itself — that belongs in the L3/L4 module a command's handler
delegates to, or in the owning ``_cmd_*.py`` module.

Non-obvious invariant: subcommand modules are imported LAZILY (inside
``main()``, not at module top) — this keeps `import athenaeum.cli` cheap (no
transitive pull of the whole L1-L4 graph, e.g. ``anthropic``/embedding
backends) for callers that only need ``EXIT_LOCK_HELD`` or the dispatch
entry points (:func:`main`, :func:`build_parser`) without paying for every
subcommand module's own imports.

Second non-obvious invariant (issue athenaeum#1360 residual, see
``_SUBCOMMAND_LOADERS`` below): :func:`build_parser` itself stays fully
eager — it is a documented introspection contract (``tests/test_cli.py``
walks its ENTIRE tree, every leaf, to assert every subcommand binds
``func`` and every subcommand's ``--help`` renders without crashing) — but
``main()`` does not call it for the common case. ``main()`` peeks the raw
argv for the subcommand token *before* building any parser and, when that
token names a known subcommand, imports only that subcommand's owning
``_cmd_*`` module via ``_SUBCOMMAND_LOADERS`` and builds a parser containing
just it. Every other ``_cmd_*`` module named in ``_SUBCOMMAND_LOADERS`` is
never imported. ``athenaeum --version`` needs no subcommand module at all and
short-circuits before any lazy-loader lookup. Anything the peek can't
resolve (bare ``athenaeum``, top-level ``-h``/``--help``, an unrecognized
command) falls back to the fully eager :func:`build_parser`, so a wrong or
absent guess costs performance, never correctness — dispatch always goes
through the real ``add_*_subparser`` function, so a single-command run
parses with the exact same argument definitions ``build_parser()`` would
have given it.
"""

import argparse
import importlib
import sys

from athenaeum._cli_shared import (
    EXIT_LOCK_HELD,  # noqa: F401 — re-exported for `from athenaeum.cli import EXIT_LOCK_HELD`
    absolute_knowledge_root,
    command_name,
    disabled_noop,
    lock_held_exit,
    no_store_there,
    refreshing_index,
)
from athenaeum.killswitch import DisabledError
from athenaeum.storage import register_known_commands

# Subcommand name -> (owning module, its `add_*_subparser` loader function
# name). Keys are every name `build_parser()` registers on the top-level
# subparsers action. This is intentionally a literal table, not
# something extracted from each module at runtime — extracting it without
# importing the module is exactly the thing we're avoiding. Kept honest by
# `TestSubcommandLoaderRegistryStaysInSync` in `tests/test_cli.py`, which
# builds the real (eager) parser and asserts this table's key set matches
# its top-level `choices` exactly, so a subcommand added without a registry
# entry fails CI instead of silently losing its fast path.
_SUBCOMMAND_LOADERS: dict[str, tuple[str, str]] = {
    "init": ("athenaeum._cmd_lifecycle", "add_lifecycle_subparsers"),
    "status": ("athenaeum._cmd_lifecycle", "add_lifecycle_subparsers"),
    "disable": ("athenaeum._cmd_lifecycle", "add_lifecycle_subparsers"),
    "enable": ("athenaeum._cmd_lifecycle", "add_lifecycle_subparsers"),
    "spend": ("athenaeum._cmd_lifecycle", "add_lifecycle_subparsers"),
    "serve": ("athenaeum._cmd_serve", "add_serve_subparser"),
    "run": ("athenaeum._cmd_run", "add_run_subparser"),
    "doctor": ("athenaeum._cmd_doctor", "add_doctor_subparser"),
    "intake": ("athenaeum._cmd_intake", "add_intake_subparser"),
    "test-mcp": ("athenaeum._cmd_query", "add_query_subparsers"),
    "entity": ("athenaeum._cmd_query", "add_query_subparsers"),
    "query-topics": ("athenaeum._cmd_query", "add_query_subparsers"),
    "stopwords": ("athenaeum._cmd_query", "add_query_subparsers"),
    "recall": ("athenaeum._cmd_query", "add_query_subparsers"),
    "resolve-handles": ("athenaeum._cmd_query", "add_query_subparsers"),
    "enumerate": ("athenaeum._cmd_enumerate", "add_enumerate_subparser"),
    "explain-routing": (
        "athenaeum._cmd_explain_routing",
        "add_explain_routing_subparser",
    ),
    "ingest-answers": ("athenaeum._cmd_pending", "add_pending_subparsers"),
    "ingest-merges": ("athenaeum._cmd_pending", "add_pending_subparsers"),
    "reresolve-questions": ("athenaeum._cmd_pending", "add_pending_subparsers"),
    "dedupe": ("athenaeum._cmd_curate", "add_curate_subparsers"),
    "claims": ("athenaeum._cmd_curate", "add_curate_subparsers"),
    "decay-sweep": ("athenaeum._cmd_decay", "add_decay_subparser"),
    "decompose-page": (
        "athenaeum._cmd_decompose_page",
        "add_decompose_page_subparser",
    ),
    "correct-notes": (
        "athenaeum._cmd_correct_notes",
        "add_correct_notes_subparser",
    ),
    "corrections-trust-dryrun": (
        "athenaeum._cmd_corrections_trust_dryrun",
        "add_corrections_trust_dryrun_subparser",
    ),
    "retire": ("athenaeum._cmd_retire", "add_retire_subparser"),
    "recover-parked": (
        "athenaeum._cmd_recover_parked",
        "add_recover_parked_subparser",
    ),
    "quarantine": ("athenaeum._cmd_quarantine", "add_quarantine_subparser"),
    "drops": ("athenaeum._cmd_drops", "add_drops_subparser"),
    "privacy": ("athenaeum._cmd_privacy", "add_privacy_subparser"),
    "receipts": ("athenaeum._cmd_receipts", "add_receipts_subparser"),
    "reconcile": ("athenaeum._cmd_reconcile", "add_reconcile_subparser"),
    "repair": ("athenaeum._cmd_repair", "add_repair_subparser"),
    "schedule": ("athenaeum._cmd_schedule", "add_schedule_subparser"),
    "fold-lint": ("athenaeum._cmd_fold_lint", "add_fold_lint_subparser"),
    "fold-migrate": ("athenaeum._cmd_fold_migrate", "add_fold_migrate_subparser"),
    "store-link-lint": (
        "athenaeum._cmd_store_link_lint",
        "add_store_link_lint_subparser",
    ),
    "store": ("athenaeum._cmd_store", "add_store_subparser"),
    "access": ("athenaeum._cmd_access", "add_access_subparser"),
    "machine-local-check": (
        "athenaeum._cmd_machine_local_check",
        "add_machine_local_check_subparser",
    ),
    "raised-from-lint": (
        "athenaeum._cmd_raised_from_lint",
        "add_raised_from_lint_subparser",
    ),
    "uid-collision-lint": (
        "athenaeum._cmd_uid_collision_lint",
        "add_uid_collision_lint_subparser",
    ),
    "recovery-yield": (
        "athenaeum._cmd_recovery_yield",
        "add_recovery_yield_subparser",
    ),
    "pii-restore": ("athenaeum._cmd_pii_restore", "add_pii_restore_subparser"),
    "decisions": ("athenaeum._cmd_decisions", "add_decisions_subparser"),
    "authority": ("athenaeum._cmd_authority", "add_authority_subparser"),
    "axiom": ("athenaeum._cmd_axiom", "add_axiom_subparser"),
    "calibration": ("athenaeum._cmd_calibration", "add_calibration_subparser"),
    "outbound-lint": ("athenaeum._cmd_outbound", "add_outbound_subparser"),
    "bounce-contract": (
        "athenaeum._cmd_bounce_contract",
        "add_bounce_contract_subparser",
    ),
    "surface-divergence": (
        "athenaeum._cmd_surface_divergence",
        "add_surface_divergence_subparser",
    ),
    "drain": ("athenaeum._cmd_drain", "add_drain_subparser"),
    "storage": ("athenaeum._cmd_storage", "add_storage_subparser"),
    "push-metrics": ("athenaeum._cmd_push_metrics", "add_push_metrics_subparser"),
    "viewer": ("athenaeum._cmd_viewer", "add_viewer_subparser"),
    "demo": ("athenaeum._cmd_demo", "add_demo_subparser"),
    "usage-report": ("athenaeum._cmd_usage_report", "add_usage_report_subparser"),
    "measure": ("athenaeum._cmd_measure", "add_measure_subparser"),
    "memory-class": ("athenaeum._cmd_memory_class", "add_memory_class_subparser"),
    "description": ("athenaeum._cmd_description", "add_description_subparser"),
    "verdicts": ("athenaeum._cmd_verdicts", "add_verdicts_subparser"),
    "dimensions": ("athenaeum._cmd_dimensions", "add_dimensions_subparser"),
    "codex-context": ("athenaeum._cmd_codex_context", "add_codex_context_subparser"),
    "context": ("athenaeum._cmd_context", "add_context_subparser"),
    "convergence": ("athenaeum._cmd_convergence", "add_convergence_subparser"),
    "reindex": ("athenaeum._cmd_index", "add_index_subparsers"),
    "compile": ("athenaeum._cmd_index", "add_index_subparsers"),
    "registry": ("athenaeum._cmd_index", "add_index_subparsers"),
    "ingest": ("athenaeum._cmd_index", "add_index_subparsers"),
    "session-end": ("athenaeum._cmd_index", "add_index_subparsers"),
    "audit": ("athenaeum._cmd_audit", "add_audit_subparser"),
    "attribution": ("athenaeum._cmd_attribution", "add_attribution_subparser"),
    "provenance": ("athenaeum._cmd_provenance", "add_provenance_subparser"),
    "schema": ("athenaeum._cmd_schema", "add_schema_subparser"),
    "quiesce": ("athenaeum._cmd_quiesce", "add_quiesce_subparser"),
    "owner": ("athenaeum._cmd_owner", "add_owner_subparser"),
    "keys": ("athenaeum._cmd_keys", "add_keys_subparser"),
    "writers": ("athenaeum._cmd_writers", "add_writers_subparser"),
    "subject-population": (
        "athenaeum._cmd_subject_population",
        "add_subject_population_subparser",
    ),
    "triage": ("athenaeum._cmd_triage", "add_triage_subparser"),
    "contact-surface-lint": (
        "athenaeum._cmd_contact_surface_lint",
        "add_contact_surface_lint_subparser",
    ),
    "import-memory": (
        "athenaeum._cmd_import_memory",
        "add_import_memory_subparser",
    ),
    "relate": ("athenaeum._cmd_relate", "add_relate_subparser"),
    "recompile": ("athenaeum._cmd_recompile", "add_recompile_subparser"),
    "relevance-policy": (
        "athenaeum._cmd_relevance_policy",
        "add_relevance_policy_subparser",
    ),
}

#: Top-level ``athenaeum --help`` groups: (heading, subcommand names). Every
#: key of ``_SUBCOMMAND_LOADERS`` belongs to exactly one group; a test fails
#: for a subcommand that is ungrouped or listed twice. Grouping changes only
#: how ``--help`` lists commands -- every command stays registered and every
#: invocation parses exactly as before.
_COMMAND_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Setup and health",
        ("init", "owner", "doctor", "test-mcp", "serve", "schedule",
         "import-memory", "enable", "disable"),
    ),
    (
        "Everyday",
        ("run", "status", "recall", "resolve-handles", "entity", "enumerate", "session-end",
         "reindex", "compile", "ingest", "spend", "usage-report", "drops"),
    ),
    (
        "Decisions (items the pipeline left for you)",
        ("decisions", "ingest-answers", "ingest-merges",
         "reresolve-questions", "triage", "relevance-policy"),
    ),
    (
        "Maintenance and repair",
        ("dedupe", "claims", "decay-sweep", "retire", "recover-parked",
         "quarantine", "repair", "reconcile", "decompose-page", "recompile",
         "relate", "correct-notes", "fold-lint", "fold-migrate", "store-link-lint",
         "raised-from-lint", "uid-collision-lint", "machine-local-check",
         "pii-restore", "privacy", "quiesce", "drain", "storage", "schema", "registry",
         "memory-class", "description", "subject-population"),
    ),
    (
        "Audit and verification",
        ("audit", "attribution", "provenance", "receipts", "contact-surface-lint", "intake",
         "outbound-lint", "surface-divergence", "bounce-contract", "store", "access", "keys",
         "writers"),
    ),
    (
        "Hook and integration helpers",
        ("query-topics", "stopwords", "context", "codex-context",
         "push-metrics", "viewer", "demo"),
    ),
    (
        "Experimental and measurement (flags and formats may change)",
        ("measure", "calibration", "verdicts", "dimensions", "convergence",
         "corrections-trust-dryrun", "recovery-yield", "axiom", "authority",
         "explain-routing"),
    ),
)

_TOP_DESCRIPTION = "Knowledge management pipeline — append-only intake, tiered compilation"


class _GroupedHelpParser(argparse.ArgumentParser):
    """Top-level parser whose ``--help`` lists subcommands by group.

    Only :meth:`format_help` differs from argparse: the flat
    ``{a,b,c,...}`` list becomes the groups in ``_COMMAND_GROUPS``, one
    ``name  summary`` line per command. Parsing, ``choices`` and error
    messages are untouched.
    """

    def format_help(self) -> str:
        sub_action = next(
            (a for a in self._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        helps: dict[str, str] = {}
        if sub_action is not None:
            for choice in sub_action._choices_actions:
                text = " ".join((choice.help or "").split())
                if text.startswith("Issue athenaeum#") and ": " in text:
                    text = text.split(": ", 1)[1]
                # First sentence or clause only: this is an index, not the manual.
                for sep in (". ", " — ", "; ", " (issue "):
                    text = text.split(sep)[0]
                if len(text) > 62:
                    text = text[:59].rstrip() + "..."
                helps[choice.dest] = text
        registered = set(helps)
        lines = [
            "usage: athenaeum [-h] [--version] <command> [<args>]",
            "",
            self.description or "",
            "",
            "options:",
            "  -h, --help  show this help message and exit",
            "  --version   show program's version number and exit",
        ]
        width = max((len(n) for n in registered), default=0) + 2
        listed: set[str] = set()
        for heading, names in _COMMAND_GROUPS:
            present = [n for n in names if n in registered]
            if not present:
                continue
            lines += ["", f"{heading}:"]
            for name in present:
                listed.add(name)
                lines.append(f"  {name.ljust(width)}{helps[name]}".rstrip())
        leftovers = sorted(registered - listed)
        if leftovers:  # defensive: a test keeps this empty
            lines += ["", "Other:"]
            lines += [f"  {n.ljust(width)}{helps[n]}".rstrip() for n in leftovers]
        lines += ["", "Run `athenaeum <command> --help` for a command's options.", ""]
        return "\n".join(lines)


def _new_top_parser() -> argparse.ArgumentParser:
    parser = _GroupedHelpParser(prog="athenaeum", description=_TOP_DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {_get_version()}")
    return parser


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ``athenaeum`` parser with every subcommand wired.

    Factored out of :func:`main` so a test can introspect the assembled
    parser tree (e.g. walking every registered subparser to assert it has a
    ``func`` default) without going through argv parsing + dispatch. ``main``
    is the only intended caller in production code.
    """
    from athenaeum._cmd_access import add_access_subparser
    from athenaeum._cmd_attribution import add_attribution_subparser
    from athenaeum._cmd_audit import add_audit_subparser
    from athenaeum._cmd_authority import add_authority_subparser
    from athenaeum._cmd_axiom import add_axiom_subparser
    from athenaeum._cmd_bounce_contract import add_bounce_contract_subparser
    from athenaeum._cmd_calibration import add_calibration_subparser
    from athenaeum._cmd_codex_context import add_codex_context_subparser
    from athenaeum._cmd_contact_surface_lint import add_contact_surface_lint_subparser
    from athenaeum._cmd_context import add_context_subparser
    from athenaeum._cmd_convergence import add_convergence_subparser
    from athenaeum._cmd_correct_notes import add_correct_notes_subparser
    from athenaeum._cmd_corrections_trust_dryrun import add_corrections_trust_dryrun_subparser
    from athenaeum._cmd_curate import add_curate_subparsers
    from athenaeum._cmd_decay import add_decay_subparser
    from athenaeum._cmd_decisions import add_decisions_subparser
    from athenaeum._cmd_decompose_page import add_decompose_page_subparser
    from athenaeum._cmd_demo import add_demo_subparser
    from athenaeum._cmd_description import add_description_subparser
    from athenaeum._cmd_dimensions import add_dimensions_subparser
    from athenaeum._cmd_doctor import add_doctor_subparser
    from athenaeum._cmd_drain import add_drain_subparser
    from athenaeum._cmd_drops import add_drops_subparser
    from athenaeum._cmd_enumerate import add_enumerate_subparser
    from athenaeum._cmd_explain_routing import add_explain_routing_subparser
    from athenaeum._cmd_fold_lint import add_fold_lint_subparser
    from athenaeum._cmd_fold_migrate import add_fold_migrate_subparser
    from athenaeum._cmd_import_memory import add_import_memory_subparser
    from athenaeum._cmd_index import add_index_subparsers
    from athenaeum._cmd_intake import add_intake_subparser
    from athenaeum._cmd_keys import add_keys_subparser
    from athenaeum._cmd_lifecycle import add_lifecycle_subparsers
    from athenaeum._cmd_machine_local_check import add_machine_local_check_subparser
    from athenaeum._cmd_measure import add_measure_subparser
    from athenaeum._cmd_memory_class import add_memory_class_subparser
    from athenaeum._cmd_outbound import add_outbound_subparser
    from athenaeum._cmd_owner import add_owner_subparser
    from athenaeum._cmd_pending import add_pending_subparsers
    from athenaeum._cmd_pii_restore import add_pii_restore_subparser
    from athenaeum._cmd_privacy import add_privacy_subparser
    from athenaeum._cmd_provenance import add_provenance_subparser
    from athenaeum._cmd_push_metrics import add_push_metrics_subparser
    from athenaeum._cmd_quarantine import add_quarantine_subparser
    from athenaeum._cmd_query import add_query_subparsers
    from athenaeum._cmd_quiesce import add_quiesce_subparser
    from athenaeum._cmd_raised_from_lint import add_raised_from_lint_subparser
    from athenaeum._cmd_receipts import add_receipts_subparser
    from athenaeum._cmd_recompile import add_recompile_subparser
    from athenaeum._cmd_reconcile import add_reconcile_subparser
    from athenaeum._cmd_recover_parked import add_recover_parked_subparser
    from athenaeum._cmd_recovery_yield import add_recovery_yield_subparser
    from athenaeum._cmd_relate import add_relate_subparser
    from athenaeum._cmd_relevance_policy import add_relevance_policy_subparser
    from athenaeum._cmd_repair import add_repair_subparser
    from athenaeum._cmd_retire import add_retire_subparser
    from athenaeum._cmd_run import add_run_subparser
    from athenaeum._cmd_schedule import add_schedule_subparser
    from athenaeum._cmd_schema import add_schema_subparser
    from athenaeum._cmd_serve import add_serve_subparser
    from athenaeum._cmd_storage import add_storage_subparser
    from athenaeum._cmd_store import add_store_subparser
    from athenaeum._cmd_store_link_lint import add_store_link_lint_subparser
    from athenaeum._cmd_subject_population import add_subject_population_subparser
    from athenaeum._cmd_surface_divergence import add_surface_divergence_subparser
    from athenaeum._cmd_triage import add_triage_subparser
    from athenaeum._cmd_uid_collision_lint import add_uid_collision_lint_subparser
    from athenaeum._cmd_usage_report import add_usage_report_subparser
    from athenaeum._cmd_verdicts import add_verdicts_subparser
    from athenaeum._cmd_viewer import add_viewer_subparser
    from athenaeum._cmd_writers import add_writers_subparser

    parser = _new_top_parser()
    subparsers = parser.add_subparsers(
        dest="command", metavar="<command>", parser_class=argparse.ArgumentParser
    )

    # Issue athenaeum#553: each add_*_subparser both builds its subparser(s) AND calls
    # set_defaults(func=<handler>) on them, so dispatch below is uniform.
    add_lifecycle_subparsers(subparsers)  # init, status, disable, enable, spend
    add_serve_subparser(subparsers)  # serve
    add_run_subparser(subparsers)  # run
    add_query_subparsers(subparsers)  # test-mcp, entity, query-topics, stopwords, recall
    add_doctor_subparser(subparsers)  # doctor (issue athenaeum#2298)
    add_intake_subparser(subparsers)  # intake check (issue athenaeum#3315)
    add_enumerate_subparser(subparsers)  # enumerate (issue athenaeum#965)
    add_explain_routing_subparser(subparsers)  # explain-routing (issue athenaeum#1176)
    add_pending_subparsers(subparsers)  # ingest-answers, ingest-merges, reresolve-questions
    add_curate_subparsers(subparsers)  # dedupe, claims
    add_decay_subparser(subparsers)  # decay-sweep
    add_retire_subparser(subparsers)  # retire (athenaeum#1625, athenaeum#3151)
    add_recover_parked_subparser(subparsers)  # recover-parked (issue athenaeum#2078)
    add_quarantine_subparser(subparsers)  # quarantine requeue (issue athenaeum#2075)
    add_drops_subparser(subparsers)  # drops list|restore (issue athenaeum#2609)
    add_decompose_page_subparser(subparsers)  # decompose-page (issue athenaeum#1914)
    add_correct_notes_subparser(subparsers)  # correct-notes (issue athenaeum#1976)
    add_corrections_trust_dryrun_subparser(subparsers)  # corrections-trust-dryrun (athenaeum#2331)
    add_reconcile_subparser(subparsers)  # reconcile (issue athenaeum#1143)
    # receipts seal|verify|anchor|attest-readout (issue athenaeum#2039)
    add_receipts_subparser(subparsers)
    add_recovery_yield_subparser(subparsers)  # recovery-yield (issue athenaeum#1453)
    add_repair_subparser(subparsers)  # repair
    add_fold_lint_subparser(subparsers)  # fold-lint (issue athenaeum#716)
    add_fold_migrate_subparser(subparsers)  # fold-migrate (athenaeum#3619)
    add_store_link_lint_subparser(subparsers)  # store-link-lint (athenaeum#2619)
    add_store_subparser(subparsers)  # store access check (athenaeum#2991)
    add_access_subparser(subparsers)  # access log verify|export-head (athenaeum#3291)
    add_machine_local_check_subparser(subparsers)  # machine-local-check (athenaeum#2994)
    add_raised_from_lint_subparser(subparsers)  # raised-from-lint (athenaeum#2799)
    add_uid_collision_lint_subparser(subparsers)  # uid-collision-lint (athenaeum#2993)
    add_pii_restore_subparser(subparsers)  # pii-restore (issue athenaeum#1037)
    # questions / merges removed in 0.24.0 (issue athenaeum#2457), as the
    # athenaeum#1992 deprecation announced: `decisions` carries every mode
    # either offered — list/next/count through the unified queue, and
    # revalidate/recompare/scrub-pii/propose-fold/provenance moved verbatim
    # by athenaeum#2456. See docs/guides/upgrading.md for the mapping.
    add_decisions_subparser(subparsers)  # decisions
    add_audit_subparser(subparsers)  # audit (issue athenaeum#1624)
    add_privacy_subparser(subparsers)
    add_provenance_subparser(subparsers)  # provenance adapter (issue athenaeum#2468)
    add_schema_subparser(subparsers)  # schema migrate (issue athenaeum#1628)
    add_authority_subparser(subparsers)  # authority
    add_axiom_subparser(subparsers)  # axiom
    add_calibration_subparser(subparsers)  # calibration
    add_context_subparser(subparsers)  # context (issue athenaeum#1358)
    add_codex_context_subparser(subparsers)  # codex-context (issue athenaeum#1364)
    add_convergence_subparser(subparsers)  # convergence (issue athenaeum#2020)
    add_outbound_subparser(subparsers)  # outbound-lint
    add_bounce_contract_subparser(subparsers)  # bounce-contract
    add_surface_divergence_subparser(subparsers)  # surface-divergence
    # bounce-divergence / do-not-email-divergence removed (issue athenaeum#1111):
    # surface-divergence --field {bounced,do_not_email} replaced both;
    # the removed pair had zero remaining callers (see the issue for the
    # verified caller audit, including the cron-fleet correction).
    add_drain_subparser(subparsers)  # drain
    add_storage_subparser(subparsers)  # storage
    add_push_metrics_subparser(subparsers)  # push-metrics
    add_viewer_subparser(subparsers)  # viewer (issue athenaeum#1480)
    add_demo_subparser(subparsers)  # demo (issue athenaeum#1525)
    add_usage_report_subparser(subparsers)  # usage-report (issue athenaeum#968)
    # measure (shadow-linkage, backlog-price, ordinary-night, shadow-parity,
    # coordinate-coverage)
    add_measure_subparser(subparsers)
    add_memory_class_subparser(subparsers)  # memory-class backfill
    add_description_subparser(subparsers)  # description backfill (issue athenaeum#1324)
    add_verdicts_subparser(subparsers)  # verdicts (issue athenaeum#712)
    add_dimensions_subparser(subparsers)  # dimensions show|compare (issue athenaeum#714)
    # `subject` (subject backfill) removed (issue athenaeum#1656): the
    # operator rejected deriving `subject:` from a page's own uid, as the
    # parent issue's AC3 (athenaeum#1244 re-scope) — no code path may
    # write that derivation any more. `subject` populated by meaning is
    # `subject-population` below (issue athenaeum#1944) — a DIFFERENT name,
    # never `subject` (tests/test_subject_backfill.py still pins that
    # literal token absent from the top-level choices).
    add_subject_population_subparser(subparsers)  # subject-population (issue athenaeum#1944)
    add_index_subparsers(
        subparsers
    )  # reindex, compile, registry, ingest, session-end
    add_quiesce_subparser(subparsers)  # quiesce (issue athenaeum#1898)
    add_owner_subparser(subparsers)  # owner set (issue athenaeum#2652)
    add_keys_subparser(subparsers)  # keys show/rotate/revoke (issue athenaeum#3290)
    add_writers_subparser(subparsers)  # writers list/accept/remove/link (issue athenaeum#3301)
    add_triage_subparser(subparsers)  # triage run|report (issue athenaeum#1995)
    # attribution show|place|ack-observe-report (issue athenaeum#2212)
    add_attribution_subparser(subparsers)
    # contact-surface-lint (issue athenaeum#2218)
    add_contact_surface_lint_subparser(subparsers)
    # schedule install|remove (issue athenaeum#2304)
    add_schedule_subparser(subparsers)
    # import-memory (issue athenaeum#2316)
    add_import_memory_subparser(subparsers)
    # relate (issue athenaeum#2535)
    add_relate_subparser(subparsers)
    # recompile candidates (issue athenaeum#2534)
    add_recompile_subparser(subparsers)
    # relevance-policy (issue athenaeum#2643)
    add_relevance_policy_subparser(subparsers)

    return parser


def _peek_subcommand(argv: list[str]) -> str | None:
    """Return the first non-option token in ``argv``, or ``None``.

    A cheap, regex-free pre-parse used only to decide which single
    ``_cmd_*`` module (if any) ``main()`` needs to import — never used to
    validate or dispatch. The top-level parser has exactly one positional
    (the subcommand) and no options that consume a value (``--version`` is
    zero-arg), so "first token not starting with ``-``" is unambiguous. A
    wrong guess (there isn't one today, but a future top-level
    value-taking option would produce one) just means ``main()`` falls
    through to the fully eager :func:`build_parser`.

    ``-h``/``--help`` gets special handling: if either appears *before*
    the first non-option token, argparse's own top-level ``-h`` fires on
    the parser we hand back, and that parser's ``--help`` renders its own
    subcommand list -- which must be the FULL list, not whatever single
    group a lazily-built parser happens to carry (a real bug caught in
    review: ``athenaeum -h recall`` was rendering only the 5 names in
    ``recall``'s group instead of all subcommands). So a help flag ahead
    of the subcommand token forces ``None`` here, which routes ``main()``
    to the eager :func:`build_parser` regardless of what (if anything)
    follows it. A help flag *after* the subcommand token is unaffected --
    it belongs to that subcommand's own subparser, which the lazy path
    builds identically to the eager one either way.
    """
    for token in argv:
        if token in ("-h", "--help"):
            return None
        if not token.startswith("-"):
            return token
    return None


def _build_lazy_parser(command: str) -> argparse.ArgumentParser:
    """Build a parser carrying ``--version`` plus only ``command``'s group.

    ``command`` must already be a known key of ``_SUBCOMMAND_LOADERS`` —
    callers check that before calling this. Imports exactly one ``_cmd_*``
    module and calls its real ``add_*_subparser`` loader, so the resulting
    subparser (arguments, nested subcommands, ``func`` binding, help text)
    is identical to what :func:`build_parser` would have produced for that
    same command — every other module in ``_SUBCOMMAND_LOADERS`` is never
    imported.
    """
    module_path, loader_name = _SUBCOMMAND_LOADERS[command]
    module = importlib.import_module(module_path)
    loader = getattr(module, loader_name)

    parser = _new_top_parser()
    subparsers = parser.add_subparsers(
        dest="command", metavar="<command>", parser_class=argparse.ArgumentParser
    )
    loader(subparsers)
    return parser


_NO_REPLACEMENT = "the defect it repaired is fixed, so there is no replacement"

#: Commands removed outright (no deprecation period) that get one specific
#: line on stderr and exit 2, instead of argparse's generic "invalid choice"
#: error plus a list of every subcommand (issue athenaeum#2550 AC5, extended
#: to every 0.24.0 removal). Keys are the leading non-option tokens of the
#: invocation: one token for a top-level verb, two for a sub-verb of a noun
#: that is still registered (``storage``). Checked in :func:`main` BEFORE any
#: parser is built (same pre-parse peek the fast-dispatch path uses), so a
#: removed name is never re-added to any parser's ``choices`` and never
#: appears in ``--help``.
_REMOVED_COMMANDS: dict[tuple[str, ...], str] = {
    ("split-oversize",): "use `athenaeum recompile`",
    ("merges",): "use `athenaeum decisions ...` (same sub-commands and flags)",
    ("questions",): "use `athenaeum decisions ...` (same sub-commands and flags)",
    ("rebuild-index",): "use `athenaeum reindex`",
    ("paste-cleanup",): _NO_REPLACEMENT,
    ("dedup-oversize-escalations",): _NO_REPLACEMENT,
    ("auto-memory",): _NO_REPLACEMENT,
    ("storage", "prune-dispositions"): _NO_REPLACEMENT,
    ("storage", "audit-h1-redaction"): _NO_REPLACEMENT,
    ("retire-pages",): "use `athenaeum retire` (same flags)",
}

#: Commands whose removal landed in a later release than 0.24.0; the default
#: for every other entry in :data:`_REMOVED_COMMANDS`.
_REMOVED_COMMAND_RELEASE: dict[tuple[str, ...], str] = {
    ("retire-pages",): "0.33.0",
}

#: Command-line flags removed outright (athenaeum#3378), mapped to their
#: replacement. A flag here fails the whole invocation with one line on stderr
#: and exit 2, wherever it appears, so a script that kept the old spelling
#: learns the new one instead of getting argparse's generic "unrecognized
#: arguments". Checked in :func:`main` before any parser is built, like
#: :data:`_REMOVED_COMMANDS`; the flags are not registered on any parser.
_REMOVED_FLAGS: dict[str, str] = {
    "--with-pii": "--include-sensitive",
    "--include-excluded": "--include-sensitive",
    "--excluded-fields": "--sensitive-reads",
}


def _removed_command_message(argv: list[str]) -> str | None:
    """Return the stderr line for a removed command in ``argv``, or ``None``."""
    tokens: list[str] = []
    for token in argv:
        if token in ("-h", "--help") and not tokens:
            return None
        if not token.startswith("-"):
            tokens.append(token)
            if len(tokens) == 2:
                break
    for width in (2, 1):
        key = tuple(tokens[:width])
        if len(key) == width and key in _REMOVED_COMMANDS:
            shown = " ".join(key)
            release = _REMOVED_COMMAND_RELEASE.get(key, "0.24.0")
            return (
                f"athenaeum: `athenaeum {shown}` was removed in {release}; "
                f"{_REMOVED_COMMANDS[key]}. See docs/guides/upgrading.md."
            )
    return None


def _removed_flag_message(argv: list[str]) -> str | None:
    """Return the stderr line for a removed flag in ``argv``, or ``None``.

    Stops at a bare ``--`` (everything after it is a value, not a flag) and
    matches both ``--flag`` and ``--flag=value``.
    """
    for token in argv:
        if token == "--":
            return None
        flag = token.split("=", 1)[0]
        if flag in _REMOVED_FLAGS:
            return (
                f"athenaeum: `{flag}` was removed in 0.33.0; "
                f"use `{_REMOVED_FLAGS[flag]}`. See docs/guides/upgrading.md."
            )
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = _peek_subcommand(argv)
    # athenaeum#3362: the lock record names a command only from this table.
    register_known_commands(_SUBCOMMAND_LOADERS)

    removed = _removed_command_message(argv) or _removed_flag_message(argv)
    if removed is not None:
        print(removed, file=sys.stderr)
        return 2

    if command is None and "--version" in argv and "-h" not in argv and "--help" not in argv:
        # No subcommand token, and no help flag that could out-race
        # `--version` -- e.g. `athenaeum --version`. The version action
        # fires and exits before any subcommand is ever consulted, so
        # building even one `_cmd_*` module for it is pure waste (issue
        # athenaeum#1360 residual: this was the single biggest remaining
        # cost on the `--version`/`--help` path). A help flag anywhere in
        # argv routes to the eager fallback below instead, so whichever of
        # `-h`/`--help`/`--version` argparse would have honored first
        # still gets the FULL top-level parser to answer with.
        parser = argparse.ArgumentParser(
            prog="athenaeum",
            description="Knowledge management pipeline — append-only intake, tiered compilation",
        )
        parser.add_argument("--version", action="version", version=f"%(prog)s {_get_version()}")
        parser.parse_args(argv)
        # Unreachable in practice: the version action above always exits.
        # Kept only so this branch has a well-defined return if argparse's
        # exit-on-version behavior is ever weakened.
        return 0

    if command in _SUBCOMMAND_LOADERS:
        parser = _build_lazy_parser(command)
    else:
        # Bare `athenaeum`, top-level -h/--help, or an unrecognized command
        # -- all need the full subcommand listing (names + help text) to
        # answer correctly, which only the eager build provides. Pays the
        # cost of importing every module in `_SUBCOMMAND_LOADERS`, same as
        # before this change.
        parser = build_parser()

    args = parser.parse_args(argv)
    absolute_knowledge_root(args)

    if args.command is None:
        parser.print_help()
        return 0
    if no_store_there(args):
        return 1
    if args.command == "doctor":
        # doctor asks which flags each subcommand accepts (its service-unit check).
        # Only this module can build the whole parser, and nothing below it may
        # import it, so the builder is handed down.
        args.full_parser = build_parser

    try:
        # athenaeum#3237: a command runs as the install's command-line caller; the
        # server loop runs as ``serve`` (never the owner), so only a tool call,
        # which the MCP middleware re-labels with the request principal, acts for someone.
        # athenaeum#3292: the access module is the authorizer of every store the
        # command opens, and the caller carries the full command-line context.
        from athenaeum import access
        from athenaeum.request_context import acting_as
        from athenaeum.storage import flush_on_sigterm

        caller = access.context.serve() if args.command == "serve" else access.context.cli()
        # athenaeum#4171: a plain SIGTERM still writes the run's pending read counts.
        with flush_on_sigterm(), acting_as(caller), access.authorizing(), refreshing_index(args):
            return args.func(args)
    except DisabledError:
        # Backstop for a command that builds a model client but has no entry
        # point guard of its own: the kill switch is a no-op exit, not a crash.
        return disabled_noop(command_name(args))
    except RuntimeError as exc:
        # athenaeum#3170: a sensitive read on undeclared vault data raises a
        # typed error; print it as a refusal instead of a traceback. Imported
        # here so the version/help paths pay nothing for it.
        from athenaeum.storage import LockHeld, UndeclaredVaultDataError

        # athenaeum#3362: a lock refusal that no handler caught still exits
        # 75 (retry later), never a traceback with exit 1.
        if isinstance(exc, LockHeld):
            return lock_held_exit(exc)
        if not isinstance(exc, UndeclaredVaultDataError):
            raise
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # anything not named below is raised again
        # athenaeum#3293: a policy that does not compile refuses every write; say which.
        from athenaeum.queue_file import QueueUnreadable
        from athenaeum.storage import AccessDenied

        if isinstance(exc, QueueUnreadable):  # athenaeum#4534
            print(
                f"error: wiki/{exc}. The file is left as it is; repair it and run the "
                "command again.",
                file=sys.stderr,
            )
            return 1
        if isinstance(exc, AccessDenied) and exc.reason == "policy-invalid":
            print(
                f"error: {exc}. The access: block does not compile; `athenaeum doctor` "
                "says where.",
                file=sys.stderr,
            )
            return 2
        # athenaeum#3919: a command opens its store from the settings, so settings it
        # cannot be opened with (athenaeum#4340) or a failing git repository stop it.
        # Say so instead of a traceback.
        from athenaeum.storage import AttributionKeyError, HistoryError, StorageConfigError

        if isinstance(exc, StorageConfigError):
            reason = " ".join(str(exc).split()).rstrip(".")
            print(
                f"error: the storage settings cannot be used: {reason}. Run "
                "`athenaeum doctor` to check them.",
                file=sys.stderr,
            )
            return 1
        if isinstance(exc, AttributionKeyError):
            print(f"error: {exc}.", file=sys.stderr)
            return 1
        if not isinstance(exc, HistoryError):
            raise
        print(
            f"error: a git operation on the knowledge repository failed: {exc}. Run "
            "`athenaeum doctor` to check the repository.",
            file=sys.stderr,
        )
        return 1


def _get_version() -> str:
    from athenaeum import __version__

    return __version__


if __name__ == "__main__":
    sys.exit(main())
