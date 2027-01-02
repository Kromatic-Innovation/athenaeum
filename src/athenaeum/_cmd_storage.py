# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage`` — storage-surface operator commands (issue athenaeum#479).

A thin CLI dispatcher over :mod:`athenaeum.storage_migrate` (which holds the
pure transform logic), mirroring :mod:`athenaeum._cmd_authority`'s shape: the
top-level ``storage`` parser owns a ``storage_target`` sub-command, and each
mode is a small function that resolves inputs, calls a library transform, and
prints/writes. No business logic lives here.

Two sub-commands:

- ``migrate-pii`` — move a live entity page's archival contact data
  (emails/phones) to the athenaeum#427 excluded surface, dry-run by default (``--apply``
  writes). Single page (``--page``) or bulk over the whole entity set
  (``--all`` / ``--glob``, issue athenaeum#495). ``--rename-name-email`` (issue athenaeum#505,
  bulk-only) additionally migrates the ~80-page name-is-an-email population
  athenaeum#502 deliberately excluded: rename a confidently-nameable page (derived
  display name from the local-part), move the address off-corpus, and rewrite
  inbound wikilinks — an ambiguous local-part is left unrenamed and reported
  as a residual count instead. Consults the same adjudicated
  ``wiki/_pii-allowlist.yml`` ``lint-pii`` reads (issue athenaeum#1275): a value with
  an entry there is never migrated, and a skip is always reported (dry-run and
  ``--apply`` agree on the skip set).
- ``lint-pii`` — a corpus-wide PII gate: scan EVERY file under ``wiki/`` (not
  only entity pages — ``_``-prefixed queue/index/archive files and ``.bak``
  files included) for an inline email/phone and exit non-zero on any finding,
  so a body-text email cannot silently regrow after the sweep (issue athenaeum#495).
  Also scans ``raw/`` (issue athenaeum#1049) and reports it as a SEPARATE,
  non-gating surface: ``raw/`` is append-only and retains every original
  value by contract, so folding its count into the gate would make the
  command permanently fail with no fix in scope — see athenaeum#1049 and
  ``docs/design/sensitivity-value-routing.md`` §5.
- ``lint-mapping`` — the ``storage.mapping`` completeness lint + the deferred
  `(read_policy, adapter)` pair check (issue athenaeum#993, S5 of
  ``docs/design/sensitivity-class-vocabulary.md`` §9). A thin CLI wrapper over
  :mod:`athenaeum.sensitivity_lint`, which holds all the check logic; exits
  non-zero only on a completeness finding (a D4 policy-mismatch finding is
  advisory and never fails the gate on its own).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import pii_attribution, storage
from athenaeum._cli_shared import (
    DOCS_URL,
    EXIT_PII_FOUND,
    _acquire_or_exit,
    _add_lock_args,
    _no_history_declared,
    _refuse_unusable_config,
    _resolve_knowledge_root,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.pending_merges_pii import scrub_pending_merges
from athenaeum.pii import (
    PII_ALLOWLIST_FILENAME,
    PiiAdjudicatedFinding,
    PiiAdjudication,
    PiiAllowlistEntry,
    adjudicate_corpus_pii,
    is_pii_class_excluded,
    load_pii_allowlist,
    resolve_pii_scan_exclude_filenames,
    scan_corpus_pii,
    scan_excluded_by_name,
)
from athenaeum.pii_hazard_classifier import (
    MODE_PREFILTER,
    RECOGNIZER_EMAIL,
    RECOGNIZER_PHONE,
    SCORING_MODES,
    ShadowCollector,
    format_prefilter_summary,
    prefilter_cleared_tokens,
    run_shadow_scoring,
    summarize_prefilter,
)
from athenaeum.pii_verdicts import (
    ledger_scan_exclusions,
    load_is_pii_values,
    load_not_pii_allowlist,
)
from athenaeum.recall_settings import resolve_search_backend
from athenaeum.sensitivity_lint import (
    SensitivityMappingLintResult,
    lint_sensitivity_storage_mapping,
)
from athenaeum.storage import facade_for, load_config, local, redact_file
from athenaeum.storage_migrate import (
    UNREADABLE_RECORD,
    NameEmailRenameReport,
    PiiMigrationPlan,
    bulk_rename_name_email_pages,
    iter_entity_pages,
    iter_glob_pages,
    plan_pii_migration,
)
from athenaeum.storage_settings import (
    resolve_pii_hazard_classifier_interpreter,
    resolve_pii_hazard_classifier_mode,
    resolve_pii_hazard_classifier_timeout_secs,
    resolve_pii_hazard_classifier_weights_path,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Exit code when ``lint-mapping`` finds a completeness gap (a sensitivity
#: class the scanned corpus carries with no live ``storage.mapping`` entry,
#: or one mapped to a nonexistent adapter). Same value/rationale as
#: :data:`EXIT_PII_FOUND` — kept as its own named constant (not imported)
#: since the two lint CLIs are deliberately decoupled. A D4 policy-mismatch
#: finding never triggers this exit code on its own — see
#: :attr:`athenaeum.sensitivity_lint.SensitivityMappingLintResult.is_clean`.
EXIT_MAPPING_ISSUES = 2

#: How often bulk apply/scan emits a progress line to stderr. A silent
#: 11.5k-page run is indistinguishable from a hung one (issue athenaeum#495), so
#: progress is reported every this-many pages plus a final summary.
_PROGRESS_EVERY = 500


def add_storage_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``storage`` and its sub-commands (issue athenaeum#479)."""
    s_parser = subparsers.add_parser(
        "storage",
        help="Storage-surface operator tasks (migrate a page's PII off-corpus).",
    )
    s_parser.set_defaults(func=cmd_storage)
    s_sub = s_parser.add_subparsers(dest="storage_target")

    migrate_p = s_sub.add_parser(
        "migrate-pii",
        help=(
            "Move archival contact data (emails/phones) off entity pages to the excluded surface, "
            "leaving durable identifiers only. Single page (--page) or bulk (--all / --glob)."
        ),
    )
    migrate_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    # Exactly one target selector. --page keeps athenaeum#479's single-page behavior
    # byte-for-byte; --all / --glob are athenaeum#495's bulk modes.
    target = migrate_p.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--page",
        type=Path,
        default=None,
        help="Path to a single live entity wiki page to migrate.",
    )
    target.add_argument(
        "--all",
        action="store_true",
        help=(
            "Bulk: migrate every entity page (top-level wiki/*.md, skipping "
            "_-prefixed queue/index/archive files) that carries contact data. "
            "Idempotent — re-running skips already-migrated pages, so a run "
            "that dies halfway resumes cleanly with no double-writes."
        ),
    )
    target.add_argument(
        "--glob",
        default=None,
        metavar="PATTERN",
        help=(
            "Bulk: migrate every file under wiki/ matching PATTERN (supports "
            "recursive ** globs; not restricted to *.md), e.g. an archive to "
            "redact in place. Same idempotent/resumable semantics as --all."
        ),
    )
    migrate_p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Write the changes (rewrite the origin page + create the excluded "
            "contact record). Without this flag the command is a dry-run that "
            "prints what would change and writes nothing. In bulk mode the "
            "dry-run prints a summary (pages affected, records to create), not "
            "one diff per page."
        ),
    )
    migrate_p.add_argument(
        "--reindex",
        action="store_true",
        help=(
            "After a successful --apply, rebuild the search index so the migrated contact data is "
            "no longer recallable. Rewriting a page changes its content hash, so an incremental "
            "reindex evicts the stale index entry and re-embeds the scrubbed text — WITHOUT this, "
            "--apply leaves the pre-migration text live in the index and every migrated address "
            "stays reachable via recall. Ignored on a dry-run (nothing changed to reindex)."
        ),
    )
    migrate_p.add_argument(
        "--rename-name-email",
        action="store_true",
        help=(
            "Also migrate the name-is-an-email population: a page whose name:/preferred_name: IS "
            "an email address is renamed to a display name derived from the local-part (e.g. "
            "jane.doe@example.com -> 'Jane Doe'), the address is moved to the excluded contact "
            "record, and inbound [[wikilink]]s are rewritten to the new slug. An ambiguous "
            "local-part (role address, +tag, initial-blob, numeric/opaque) is left unrenamed and "
            "counted as a residual rather than guessed at. Scoped by whichever target selector is "
            "in use (--page / --all / --glob); combines with the ordinary contact-data migration "
            "in the same run unless --rename-only is given."
        ),
    )
    migrate_p.add_argument(
        "--rename-only",
        action="store_true",
        help=(
            "Run ONLY the name-is-an-email rename slice; skip the body-text contact-data migration "
            "entirely. Implies --rename-name-email. Use this when the body-migration pass would "
            "act on findings you do not want migrated — e.g. while the phone axis still carries "
            "detector false positives, where a full --all --apply would redact real prose."
        ),
    )
    migrate_p.add_argument(
        "--rename-to",
        metavar="NAME",
        default=None,
        help=(
            "Operator-supplied display name for a --page rename. The rename refuses to GUESS a "
            "name from an ambiguous local-part; this flag supplies one, where the only alternative "
            "is a hand-edit, which skips the excluded record, the slug rename and the inbound-link "
            "rewrite. This is a human asserting the name, so it bypasses the confidence gate by "
            "design. Requires --page and --rename-name-email (or --rename-only)."
        ),
    )
    migrate_p.add_argument(
        "--list-deferred",
        action="store_true",
        help=(
            "List the pages the rename slice deferred (ambiguous local-part) with their reason, "
            "instead of only counting them. This is the operator's manual-naming worklist — the "
            "rename deliberately never guesses a display name, so the deferred set is work a human "
            "has to do and needs to be enumerable."
        ),
    )

    lint_p = s_sub.add_parser(
        "lint-pii",
        help=(
            "Corpus-wide PII gate: scan EVERY file under wiki/ (queue/index/archive/_-prefixed and "
            ".bak files included) for an inline email/phone; exit non-zero on any finding. Also "
            "reports raw/ retention as a separate, non-gating count."
        ),
    )
    lint_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    lint_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON findings instead of plain text.",
    )
    lint_p.add_argument(
        "--allowlist",
        type=Path,
        default=None,
        help=(
            "Adjudicated allowlist of values that are NOT PII (service "
            "accounts, tagged test addresses, example-domain placeholders, "
            "identifier/timestamp digit runs the phone axis misreads). Each "
            "entry needs a non-empty reason, and is either an exact `value` "
            "or an anchored regex `pattern` matched "
            "via re.fullmatch -- e.g. a domain-level entry covering every "
            "localpart at that domain with one entry. Default: "
            f"<knowledge-root>/wiki/{PII_ALLOWLIST_FILENAME}. A missing file "
            "means nothing is adjudicated. The allowlist is excluded from its "
            "own scan."
        ),
    )

    move_p = s_sub.add_parser(
        "move-type",
        help=(
            "Move every wiki page of one entity type into a configured, indexed "
            "surface that lives in its own git repository. Dry-run by default "
            "(lists the pages and any link that would break the store-link "
            "rule); --apply snapshots both repositories, moves the pages and "
            "commits each; --undo restores both repositories."
        ),
        description=(
            "Move a type's pages into a per-type store.\n\n"
            "  athenaeum storage move-type <type> --to <surface>            dry run\n"
            "  athenaeum storage move-type <type> --to <surface> --apply    move\n"
            "  athenaeum storage move-type --undo <record-id-or-file>       undo\n\n"
            "The target must be a surface defined under storage.adapters with "
            "embedded: true, living in its own git repository; the wiki must "
            "be in git too. A dry run names every page that would move and every "
            "link that, after the move, would point from the moved page to a "
            "more private page (lower visibility rank); --apply refuses while "
            "any remains. Page uids and file bytes are unchanged. After a "
            "successful move, add the storage.mapping entry for the type (see "
            f"{DOCS_URL}reference/configuration.md) so new pages of the type are "
            "written to the store. UNDO: --apply prints a record id and the "
            "exact undo command; --undo resets the wiki repository and the "
            "target repository to the commits taken before the move (including "
            "removing the move commits), and refuses if either has moved on "
            "since, unless --force."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    move_p.add_argument(
        "entity_type",
        nargs="?",
        default=None,
        metavar="TYPE",
        help="The entity type (frontmatter `type:`) whose wiki pages move.",
    )
    move_p.add_argument(
        "--to",
        dest="to_surface",
        default=None,
        metavar="SURFACE",
        help="Target surface: a storage.adapters name (embedded: true, own git repo).",
    )
    move_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    move_p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Perform the move. Without this flag the command is a dry run that "
            "writes nothing. Refused while any link would break the store-link "
            "rule or any destination file already exists."
        ),
    )
    move_p.add_argument(
        "--undo",
        default=None,
        metavar="RECORD",
        help=(
            "Undo a previous --apply: RECORD is the record id --apply printed "
            "(found in the cache dir) or the path of its JSON file. Restores "
            "both repositories to their pre-move snapshots."
        ),
    )
    move_p.add_argument(
        "--force",
        action="store_true",
        help="With --undo: reset even if a repository has moved on or has uncommitted changes.",
    )
    move_p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help=(
            "Where move records are kept (default: ATHENAEUM_CACHE_DIR env, "
            "else ~/.cache/athenaeum)."
        ),
    )
    move_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the dry-run plan as JSON.",
    )

    private_p = s_sub.add_parser(
        "move-private",
        help=(
            "Move the pages your privacy rules keep in a private store (rules with "
            "`select`) there, whole. Dry-run by default: lists the pages, what would stay "
            "in place and why, and the links to the pages. `athenaeum run` does the same "
            "move at its end."
        ),
        description=(
            "Move each page that a privacy rule selects by its label or type to the private "
            "store the rule names.\n\n"
            "  athenaeum storage move-private            dry run\n"
            "  athenaeum storage move-private --apply    move\n\n"
            "Page text and labels are not changed. A moved page leaves wiki/, the search "
            "index and the undo copies; commits made before still hold it. There is no "
            f"undo command. See {DOCS_URL}guides/privacy-rules.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    private_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    private_p.add_argument(
        "--apply",
        action="store_true",
        help="Perform the move. Without this flag nothing is written.",
    )
    private_p.add_argument("--json", action="store_true", help="Emit the plan or report as JSON.")
    _add_lock_args(private_p)

    forget_p = s_sub.add_parser(
        "forget-location",
        help=(
            "Take a private location for a new one, after you emptied or moved it on purpose. "
            "Until then nothing is written there while its folder is missing or empty. Dry-run "
            "by default."
        ),
    )
    forget_p.add_argument("location", help="Name of the location, as in storage.adapters.")
    forget_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    forget_p.add_argument(
        "--apply",
        action="store_true",
        help="Forget what was there. Without this flag nothing is written.",
    )
    _add_lock_args(forget_p)

    lint_mapping_p = s_sub.add_parser(
        "lint-mapping",
        help=(
            "storage.mapping completeness lint + the deferred (read_policy, adapter) pair check: "
            "every sensitivity class the scanned corpus carries must have a live storage.mapping "
            "entry naming a real adapter; exit non-zero on a gap. Advisory-only D4 policy-mismatch "
            "findings are also reported but never fail the gate on their own."
        ),
    )
    lint_mapping_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge); also the default corpus root.",
    )
    lint_mapping_p.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help=(
            "Corpus root to scan for sensitivity_class: frontmatter (default: the --path knowledge "
            "root). Always caller-supplied — this lint never falls back to a hardcoded or "
            "environment-derived path."
        ),
    )
    lint_mapping_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON findings instead of plain text.",
    )

    status_p = s_sub.add_parser(
        "status",
        help=(
            "Report each location, each route, what is discarded, the history "
            "setting, who may read each vault, and how raw intake is kept out of "
            "history. Warnings go to stderr. Read-only; exit status is zero."
        ),
    )
    status_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    status_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as JSON; the warnings are in its `warnings` list.",
    )
    status_p.add_argument(
        "--suggest-routes",
        action="store_true",
        help=(
            "Print the storage.routes entries that keep the previous behaviour for "
            "undeclared vault data, and each location, field name and record count "
            "no rule covers (no values), with the entry that covers it or why there "
            "is none. Never edits athenaeum.yaml."
        ),
    )

    layout_p = s_sub.add_parser(
        "migrate",
        help=(
            "Move data an older release kept in a legacy form to its home in the store, "
            "and record the store's layout version. Dry-run by default: lists each "
            "pending step and what it would move, and writes nothing. --apply moves "
            "each location in its own transaction, then stamps the layout version; an "
            "interrupted apply resumes where it stopped. Both modes first print the "
            "knowledge root and the machine-wide cache dir the data is taken from. "
            "`athenaeum run` refuses to start while a move is pending."
        ),
    )
    layout_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    layout_p.add_argument(
        "--apply",
        action="store_true",
        help="Move and stamp (default: dry-run, writes nothing). Takes the run lock.",
    )
    _add_lock_args(layout_p)

    audit_p = s_sub.add_parser(
        "privacy-audit",
        help=(
            "Print what screening would have changed in directory-view writes, grouped "
            "by object and outcome (would_refuse, would_rewrite, unchanged), from the "
            "machine-local view privacy audit ledger. Names and classes only, never a "
            "value. Read-only; exit status is zero."
        ),
    )
    audit_p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the ledger (default: the configured cache root).",
    )
    audit_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the groups as a JSON list.",
    )


def _cmd_storage_privacy_audit(args: argparse.Namespace) -> int:
    """Print the view privacy audit ledger grouped (athenaeum#3522). Read-only."""
    import json

    from athenaeum.storage import (
        privacy_audit_report,
        privacy_audit_rows,
        render_privacy_audit_report,
    )

    groups = privacy_audit_report(privacy_audit_rows(getattr(args, "cache_dir", None)))
    if getattr(args, "json", False):
        sys.stdout.write(json.dumps(groups, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_privacy_audit_report(groups))
    return 0


def _cmd_storage_status(args: argparse.Namespace) -> int:
    """Print the storage status report (:mod:`athenaeum.storage_status`). Read-only.

    Warnings go to stderr, and are also in the JSON ``warnings`` list. Exit status
    stays zero whatever the report finds.
    """
    import json

    from athenaeum.storage_status import build_status, format_status, format_suggest_routes

    knowledge_root = _resolve_knowledge_root(args)
    # athenaeum#3919: the root's store, opened from its settings (athenaeum#4109).
    config = load_config(knowledge_root)
    status = build_status(config, storage.facade_for(knowledge_root, config))
    if getattr(args, "suggest_routes", False):
        if getattr(args, "json", False):
            sys.stdout.write(json.dumps(status["undeclared"], indent=2, sort_keys=True) + "\n")
        else:
            for line in format_suggest_routes(status):
                print(line)
        return 0
    if getattr(args, "json", False):
        sys.stdout.write(json.dumps(status, indent=2, sort_keys=True) + "\n")
    else:
        for line in format_status(status):
            print(line)
    for warning in status["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


def cmd_storage(args: argparse.Namespace) -> int:
    sub = getattr(args, "storage_target", None)
    if sub == "status":
        return _cmd_storage_status(args)
    if sub == "privacy-audit":
        return _cmd_storage_privacy_audit(args)
    if sub == "migrate-pii":
        return _cmd_storage_migrate_pii(args)
    if sub == "lint-pii":
        return _cmd_storage_lint_pii(args)
    if sub == "lint-mapping":
        return _cmd_storage_lint_mapping(args)
    if sub == "move-type":
        return _cmd_storage_move_type(args)
    if sub == "move-private":
        return _cmd_storage_move_private(args)
    if sub == "forget-location":
        return _cmd_storage_forget_location(args)
    if sub == "migrate":
        return _cmd_storage_migrate(args)
    print(
        "usage: athenaeum storage "
        "{migrate,migrate-pii,lint-pii,lint-mapping,move-type,move-private,"
        "forget-location,"
        "privacy-audit,status} [...]",
        file=sys.stderr,
    )
    return 2


def _cmd_storage_forget_location(args: argparse.Namespace) -> int:
    """``storage forget-location`` (athenaeum#4580). Removes no file, only what this machine
    remembers of the location."""
    from athenaeum.contact_records_left import contact_location_signs

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    unusable = _refuse_unusable_config(config, as_json=False)
    if unusable is not None:
        return unusable
    store = facade_for(knowledge_root, config)
    signs = contact_location_signs(
        store, config, knowledge_root / "wiki", cache_dir=storage.store_cache_dir(store)
    )
    found = storage.private_locations_away(store, config, also=signs, unused=True)
    away = {each.name: each for each in found}
    if args.location not in away:
        known = args.location in storage.available_adapters(config)
        if not known:
            print(f"error: the settings name no location {args.location!r}", file=sys.stderr)
            return 1
        print(f"nothing to do: location {args.location!r} is not missing")
        return 0
    each = away[args.location]
    print(each.found)
    print(
        "Counted as new, the next run makes its folder when it is missing, and a new key if the "
        "store's key was in it. What was decided with the old key is then asked about again."
    )
    if each.left_in is not None:
        print(f"Instead, {each.advice}. Otherwise pages and key would be there twice.")
    else:
        print(
            "If its disk is only not connected, or the folder is on another computer, connect "
            "or copy it before the next run. Otherwise pages and key would be there twice."
        )
    if not args.apply:
        print("dry run: with --apply it counts as new")
        return 0
    lock = _acquire_or_exit(store, args, config)
    if isinstance(lock, int):
        return lock
    with lock:
        storage.forget_private_location(store, config, each.name)
    print("it counts as new now")
    return 0


def _cmd_storage_migrate(args: argparse.Namespace) -> int:
    """``storage migrate`` (athenaeum#3659): plan, or apply under the run lock.

    The store is the one :func:`athenaeum.storage.facade_for` gives for the knowledge
    root (opened through the storage package). Logic in :mod:`athenaeum.layout_migrate`.
    """
    from athenaeum import layout_migrate
    from athenaeum.config_core import resolve_cache_dir

    knowledge_root = _resolve_knowledge_root(args)
    # The cache dir is global per machine, not per store: the first root migrated takes
    # every cached ledger line. Name both targets before any plan or move (athenaeum#3678).
    print(f"storage migrate: knowledge root: {knowledge_root}")
    print(f"storage migrate: cache dir: {resolve_cache_dir()} (shared by every knowledge root)")
    if not layout_migrate.registered_steps():
        # Nothing this release can move: no store is opened and nothing is written.
        print("storage migrate: nothing to do (no migrate step in this release).")
        return 0
    # Nothing is opened for the check: it must run before the store is (athenaeum#3680).
    misplaced = layout_migrate.cache_dir_inside_store_message(knowledge_root)
    if misplaced is not None:
        print(misplaced, file=sys.stderr)
        return layout_migrate.EXIT_CONFIG_ERROR
    try:
        root_store = storage.facade_for(knowledge_root)
        plan = layout_migrate.plan(layout_migrate.open_context(root_store))
        if not args.apply or not (plan.moves or plan.needs_stamp):
            # A dry run, or an apply with nothing to do: no lock, no write.
            _print_layout_plan(plan)
            return 0
        lock = _acquire_or_exit(root_store, args, load_config(knowledge_root))
        if isinstance(lock, int):
            return lock
        try:
            done = layout_migrate.apply(
                layout_migrate.open_context(root_store),
                on_move=lambda step, pending: print(f"moved [{step.name}] {pending.summary}"),
            )
        finally:
            lock.release()
    except layout_migrate.LayoutStampError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # report where the apply stopped, then fail
        if not args.apply:
            raise
        print(
            f"error: storage migrate stopped: {exc}. The locations reported as moved are "
            "committed and the layout is not stamped; run "
            "`athenaeum storage migrate --apply` again to resume.",
            file=sys.stderr,
        )
        return 1
    if not done.moves and not done.needs_stamp:
        print("storage migrate: nothing to do.")
        return 0
    print(
        f"storage migrate: moved {done.moves} location(s); "
        f"layout version {done.target} stamped."
    )
    return 0


def _print_layout_plan(plan: Any) -> None:
    if not plan.moves:
        if plan.needs_stamp:
            print(
                "storage migrate: nothing to do (nothing to move; --apply records layout "
                f"version {plan.target}, stamped: {plan.stamped})."
            )
        else:
            print("storage migrate: nothing to do.")
        return
    print(f"[DRY RUN] storage migrate: layout version {plan.stamped} -> {plan.target}")
    for step, found in plan.steps:
        print(f"step {step.name} (version {step.version}): {step.description}")
        for pending in found:
            print(f"  {pending.location}: {pending.summary}")
    print(f"{plan.moves} location(s) to move. Run with --apply to move them.")


def _reindex_after_move(store: StorageFacade, config: dict[str, Any] | None) -> None:
    """Refresh the search index: page names in it change with the surface."""
    knowledge_root = store.directory()
    try:
        from athenaeum.librarian import reindex as _reindex

        backend_name, pages = _reindex(store, config=config)
    except Exception as exc:  # noqa: BLE001 - the move is done; only the index is stale
        print(
            f"warning: reindex failed ({exc}); recall will not see the new locations "
            f"until you run `athenaeum reindex --path {knowledge_root}`.",
            file=sys.stderr,
        )
        return
    print(f"reindexed ({backend_name}, {pages} page(s)).")


def _cmd_storage_move_type(args: argparse.Namespace) -> int:
    """``storage move-type`` (athenaeum#2620): plan / apply / undo. Logic in
    :mod:`athenaeum.storage_move`."""
    import json

    from athenaeum import storage_move

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    unusable = _refuse_unusable_config(config, as_json=getattr(args, "json", False))
    if unusable is not None:
        return unusable
    cache_dir = getattr(args, "cache_dir", None)

    try:
        if args.undo:
            if _no_history_declared(storage.facade_for(knowledge_root), "storage move-type --undo"):
                return 0
            if args.entity_type or args.to_surface or args.apply:
                print("error: --undo takes only a record (and --force).", file=sys.stderr)
                return 2
            record = storage_move.load_record(args.undo, cache_dir)
            storage_move.undo_move(record, force=args.force, config=config)
            for role, info in record.repos.items():
                print(f"undone: {role} repo {info['repo']} restored to {info['before']}")
            # athenaeum#3919: the undo has written; the reindex reads through the store.
            _reindex_after_move(facade_for(knowledge_root, config), config)
            return 0
        if not args.entity_type or not args.to_surface:
            print("error: TYPE and --to SURFACE are required.", file=sys.stderr)
            return 2
        store = facade_for(knowledge_root, config)
        plan = storage_move.plan_move(config, store, args.entity_type, args.to_surface)
        if args.apply:
            # athenaeum#3170: a move rewrites pages; refuse undeclared vault data.
            from athenaeum.vault_declaration import refuse_if_undeclared

            refused = refuse_if_undeclared(config, store)
            if refused is not None:
                return refused
            # athenaeum#3919: an apply writes, so it runs through the knowledge root's store.
            return _apply_move_plan(plan, config, store, cache_dir)
    except storage_move.MoveRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {
            "type": plan.entity_type,
            "target": plan.target_name,
            "moves": [{"uid": m.uid, "from": str(m.src), "to": str(m.dst)} for m in plan.moves],
            "collisions": [str(c) for c in plan.collisions],
            "violations": [v.__dict__ for v in plan.violations],
            "can_apply": plan.can_apply,
        }
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0 if plan.can_apply else 1
    _print_move_plan(plan)
    return 0 if plan.can_apply else 1


def _cmd_storage_move_private(args: argparse.Namespace) -> int:
    """``storage move-private`` (athenaeum#4486): plan / apply. Logic in
    :mod:`athenaeum.storage_move`."""
    import json
    from dataclasses import asdict

    from athenaeum import storage_move
    from athenaeum.questions_aside import SET_ASIDE_NAME

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    unusable = _refuse_unusable_config(config, as_json=args.json)
    if unusable is not None:
        return unusable
    store = facade_for(knowledge_root, config)
    if not args.apply:
        from athenaeum.memory_passes import memory_pages_with_picked_files

        plan = storage_move.plan_ruled_pages(config, store)
        otherwise = storage_move.pages_kept_elsewhere(config, store).otherwise
        memory = memory_pages_with_picked_files(store, config)
        if args.json:
            payload = {"dry_run": True, **asdict(plan), "written_otherwise": otherwise}
            payload["memory_pages"] = asdict(memory)
            sys.stdout.write(json.dumps(payload) + "\n")
            return 0
        print(f"dry run: {len(plan.pages)} page(s) would move to a private store")
        _print_ruled(plan.pages, plan.left, plan.links, plan.unused)
        _print_written_otherwise(otherwise)
        _print_memory_pages(memory)
        if plan.pages:
            print("re-run with --apply to move them. `athenaeum run` moves them too.")
        return 0

    from athenaeum.vault_declaration import refuse_if_undeclared

    refused = refuse_if_undeclared(config, store)
    if refused is not None:
        return refused
    lock = _acquire_or_exit(store, args, config)
    if isinstance(lock, int):
        return lock
    with lock:
        report = storage_move.move_ruled_pages(config, store)
    otherwise = storage_move.pages_kept_elsewhere(config, store).otherwise
    if args.json:
        payload = {"dry_run": False, **asdict(report), "written_otherwise": otherwise}
        sys.stdout.write(json.dumps(payload) + "\n")
        return 1 if report.unfinished else 0
    print(f"moved {len(report.moved)} page(s) to a private store")
    if report.finished:
        print(f"finished {report.finished} move(s) an earlier run had started")
    _print_ruled(report.moved, report.left, report.links, report.unused)
    _print_written_otherwise(otherwise)
    for line in report.folded:
        print(f"  {line}")
    if report.questions:
        print(
            f"{report.questions} question(s) quoted a moved page. They are now in "
            f"{SET_ASIDE_NAME} beside the pages."
        )
    if report.quoted_in:
        print("These records still quote a moved page. They are not rewritten:")
        for name in report.quoted_in:
            print(f"  wiki/{name}")
    if report.earlier_commits:
        print(
            "Earlier commits of the wiki's repository still hold the moved pages, and so does "
            "every copy they were pushed to. This command does not change commits."
        )
    elif report.earlier_commits is None:
        print(
            "Git could not say whether earlier commits of the wiki's repository hold the moved "
            "pages. If it has commits, assume that they do. `athenaeum doctor` checks it."
        )
    if report.kept_as:
        print(f"this report: {report.kept_as}")
    for line in report.unfinished:
        print(f"not finished: {line}", file=sys.stderr)
    return 1 if report.unfinished else 0


def _print_memory_pages(memory: "Any") -> None:
    if memory.listed:
        print(
            f"{len(memory.listed)} memory page(s) have a file that a privacy rule picks among "
            "their sources. They are not moved; look at each:"
        )
        for path in memory.listed:
            print(f"  {path}")
    if memory.unknown:
        print(
            f"{len(memory.unknown)} memory page(s) have a source that is gone or was changed, so "
            "it cannot be told whether a rule picks it:"
        )
        for path in memory.unknown:
            print(f"  {path}")


def _print_written_otherwise(otherwise: "Any") -> None:
    if otherwise:
        print(
            f"{len(otherwise)} page(s) may be of a type that is kept elsewhere, but the type is "
            "written in another way, so they do not move. Correct their `type:` line:"
        )
    for name, kind, _location in otherwise:
        print(f"  perhaps {name}: of type {kind!r}?")


def _print_ruled(pages: "Any", left: "Any", links: "Any", unused: "Any") -> None:
    for page in pages:
        named = f" as {page.file}" if page.file else ""
        print(
            f"  move {page.name}  (uid {page.uid}) to {page.target!r}{named} by rule {page.rule!r}"
        )
        if page.also:
            print(f"    also selected by {page.also}; {page.rule!r} comes first")
        if page.copies:
            print(f"    a page with its uid is in {page.copies} too; it stays there")
    for page in left:
        print(f"  stays {page.name}: {page.reason}")
    for rule in unused:
        print(f"  rule {rule!r} selects no page. Check how the label or type is written.")
    if links:
        print(
            f"{len(links)} link(s) on other pages lead to these pages. They are not changed; the "
            "pages that hold them can still be written:"
        )
        for link in links:
            print(f"  {link.source} -> {link.target_uid} ({link.kind}: {link.ref})")


def _print_move_plan(plan: "Any") -> None:
    print(
        f"dry run: {len(plan.moves)} page(s) of type {plan.entity_type!r} would move "
        f"from wiki/ to surface {plan.target_name!r} ({plan.target.root})"
    )
    for m in plan.moves:
        print(f"  move {m.src.name}  (uid {m.uid or '-'})")
    for c in plan.collisions:
        print(f"  COLLISION: {c} already exists")
    print(f"{len(plan.violations)} link(s) would break the store-link rule:")
    for v in plan.violations:
        print(f"  {v.describe()}")
    if not plan.mapping_routes_type:
        print(
            f"note: storage.mapping does not route {plan.entity_type!r} to "
            f"{plan.target_name!r}; add `{plan.entity_type}: {plan.target_name}` so new "
            f"pages follow ({DOCS_URL}reference/configuration.md)."
        )
    if plan.can_apply:
        print("ready: re-run with --apply to move.")
    elif not plan.moves:
        print("nothing to move.")
    else:
        print("NOT ready: --apply is refused until the collisions/links above are resolved.")


def _apply_move_plan(
    plan: "Any", config: dict[str, Any] | None, store: StorageFacade, cache_dir: Path | None
) -> int:
    from athenaeum import storage_move

    knowledge_root = store.directory()
    if not plan.can_apply:
        _print_move_plan(plan)
    record = storage_move.apply_move(plan, config, store, cache_dir=cache_dir)
    print(
        f"moved {len(record.moved)} page(s) of type {record.entity_type!r} to "
        f"{record.target_name!r}; both repositories committed."
    )
    if record.skipped:
        print(
            f"left {len(record.skipped)} page(s) in place because they changed during the "
            f"move: {', '.join(record.skipped)}"
        )
    for role, info in record.repos.items():
        print(f"  {role} repo {info['repo']}: before {info['before']} after {info['after']}")
    print(f"record: {storage_move.record_path(record.record_id, cache_dir)}")
    print(
        "undo (restores both repositories to the 'before' commits):\n"
        f"  athenaeum storage move-type --undo {record.record_id} --path {knowledge_root}"
    )
    if not plan.mapping_routes_type:
        print(
            f"next: add `{plan.entity_type}: {plan.target_name}` under storage.mapping so "
            "new pages of the type are written to the store."
        )
    _reindex_after_move(store, config)
    return 0


def _apply_plan(
    plan: PiiMigrationPlan,
    *,
    attribution_context: "pii_attribution.AttributionContext | None" = None,
) -> None:
    """Write one migration plan: excluded record first, then scrub the origin.

    Excluded record is written BEFORE the origin is scrubbed so a crash between
    the two writes leaves the archival copy safely on disk (never the reverse —
    a scrubbed origin with no excluded record would lose the contact data). The
    excluded path is deterministic (``page_path.name``), so a re-run MERGES
    into the same record (issue athenaeum#1108 — ``plan.excluded_page_text`` is
    already the merged text by the time it reaches here) and scrubs the
    still-dirty origin: idempotent, no double-write, no dropped prior data.
    Both writes are atomic (temp-file + rename). Callers must not invoke this
    when ``plan.excluded_record_conflicts`` is non-empty — that is refused
    upstream in ``_cmd_storage_migrate_pii_single``/``_bulk`` before this runs.

    *attribution_context* (issue athenaeum#2210): when given, parks a
    suspect entry for every non-``pass`` verdict on
    ``plan.attribution_verdicts`` — shadow for everything except a token
    withheld under the resolved attribution mode
    (:attr:`PiiMigrationPlan.parked_tokens` — issue athenaeum#2220: D1-narrow
    always, or an enforced suspect question class under `enforce`/`auto`),
    which parks non-shadow. Read straight off ``plan.parked_tokens`` rather
    than recomputed here, so the "would withhold" decision
    :func:`athenaeum.storage_migrate.plan_pii_migration` already made cannot
    disagree with the "did withhold" one this records. The log row itself
    was already written when
    :func:`athenaeum.storage_migrate.plan_pii_migration` called the seam
    (the seam logs as its own side effect) — this function only parks. The
    log/park entries land ONLY on apply because BOTH CLI entry points below
    pass ``attribution_context=None`` into ``plan_pii_migration`` itself for
    a dry-run preview, so the seam is never even called for one; this
    function is never reached for a dry run either, by construction (both
    call sites below only call it under ``if args.apply``).
    """
    # Both writes keep no undo copy: the excluded record holds contact data, and the
    # origin rewrite redacts it (athenaeum#3790).
    redact_file(plan.excluded_page_path, (plan.excluded_page_text or "").encode("utf-8"))
    redact_file(plan.page_path, (plan.rewritten_page_text or "").encode("utf-8"))
    if attribution_context is not None:
        for token, verdict in plan.attribution_verdicts.items():
            if verdict.disposition == pii_attribution.DISPOSITION_PASS:
                continue
            pii_attribution.park_suspect(
                attribution_context,
                token,
                verdict,
                target_uid=plan.target_uid,
                target_name=plan.target_name,
                writer=pii_attribution.WRITER_PII_MIGRATION,
                source_ref=str(plan.page_path),
                shadow=token not in plan.parked_tokens,
            )


def _print_excluded_record_conflicts(plan: PiiMigrationPlan, *, refusing: bool) -> None:
    """Print each scalar-identity disagreement between the plan and the record on disk.

    Never silent (issue athenaeum#1108, AC1): both the dry-run preview and the
    apply-time refusal route through this so a conflict is always visible
    before it could otherwise be mistaken for a clean merge.
    """
    fields = ", ".join(c.field for c in plan.excluded_record_conflicts)
    if fields == UNREADABLE_RECORD:
        verb = "refusing to --apply" if refusing else "[DRY RUN] --apply would refuse"
        print(
            f"error: {verb}: the contact record at {plan.excluded_page_path} cannot be read; "
            "repair it, then re-run.",
            file=sys.stderr,
        )
        return
    if refusing:
        print(
            f"error: refusing to --apply: the excluded contact record at "
            f"{plan.excluded_page_path} already disagrees with this run on "
            f"{fields}. Resolve by hand, then re-run:",
            file=sys.stderr,
        )
    else:
        print(
            f"[DRY RUN] WARNING: excluded record at {plan.excluded_page_path} "
            f"already disagrees with this run on {fields}; --apply would refuse "
            "until resolved:",
            file=sys.stderr,
        )
    for conflict in plan.excluded_record_conflicts:
        print(
            f"  {conflict.field}: existing={conflict.existing_value!r} "
            f"new={conflict.new_value!r}",
            file=sys.stderr,
        )


def _scrub_merge_sidecar(store: StorageFacade, values: list[str], *, apply: bool) -> None:
    """Redact just-migrated values out of ``_pending_merges.md`` (issue athenaeum#1276).

    A merge proposal stores its ``draft_merged_body`` verbatim, so a page whose
    PII this run just moved off-corpus can still have a plain-text copy of the
    same addresses sitting in the sidecar — an invisible failure: the page reads
    clean, the excluded record exists, the index is refreshed, and ``lint-pii``
    still finds the values under ``wiki/``. Scrubbing here is what makes
    "migrated" mean migrated.

    Never silent in either direction: a redaction is reported, and so is a value
    the scrubber deliberately left on an identity-bearing line (see
    :class:`~athenaeum.pending_merges_pii.ProposalPiiResidual`). Follows the
    caller's dry-run/apply mode, so ``migrate-pii`` without ``--apply`` still
    writes nothing anywhere.
    """
    if not values:
        return
    merges_path = store.directory("wiki") / "_pending_merges.md"
    try:
        result = scrub_pending_merges(merges_path, values=values, apply=apply)
    except (OSError, UnicodeDecodeError) as exc:  # pragma: no cover - defensive
        print(
            f"warning: could not scrub {merges_path} ({exc}); the migrated "
            "contact data may still be embedded in a pending merge proposal. "
            "Run `athenaeum decisions scrub-pii --apply` once resolved.",
            file=sys.stderr,
        )
        return
    if result.scrubbed:
        verb = "redacted" if result.applied else "[DRY RUN] would redact"
        print(
            f"{verb} {result.values_redacted} migrated value(s) from "
            f"{len(result.scrubbed)} pending merge proposal(s) in "
            f"{merges_path.name}."
        )
    for residual in result.residual:
        print(
            f"NOTE: {merges_path.name}: proposal {residual.merge_target_name!r} "
            f"still names {len(residual.values)} migrated value(s) on an "
            "identity-bearing line (header/sources) — left in place because "
            "rewriting it would re-id the proposal. Rename the underlying page "
            "(`migrate-pii --rename-name-email`, issue athenaeum#505) and "
            "re-propose.",
            file=sys.stderr,
        )


def _post_apply_index_step(
    args: argparse.Namespace, store: StorageFacade, config: dict | None
) -> None:
    """Reindex (if --reindex) and/or emit the required-follow-up notice (athenaeum#502).

    ``migrate-pii --apply`` rewrites the markdown but does NOT itself touch the
    search index: with the vector backend the embeddings still carry the
    PRE-migration page text, so every migrated address stays recallable until a
    reindex runs. An operator who sees only "migrated N page(s)" and stops has
    moved nothing out of reach of ``recall`` (issue athenaeum#502, live-sweep finding).

    So after a successful apply this NEVER prints an unqualified success on its
    own — the caller's "migrated" line is always followed here by either the
    reindex result (``--reindex``) or an explicit instruction to run one. An
    incremental reindex suffices: a rewritten page's whole-file content hash
    changes, so the differ evicts its stale index entry and re-embeds the
    scrubbed text (a ``--full`` rebuild is not required).
    """
    knowledge_root = store.directory()
    if not args.reindex:
        print(
            "NOTE: the search index still carries the pre-migration page text — "
            "the migrated contact data remains recallable until you reindex. Run:\n"
            f"  athenaeum reindex --path {knowledge_root}\n"
            "(incremental is sufficient; rewritten pages change content hash).",
            file=sys.stderr,
        )
        return
    try:
        from athenaeum.librarian import reindex as _reindex
    except ImportError as exc:  # pragma: no cover - defensive
        print(
            f"warning: could not import the reindexer ({exc}); run "
            f"`athenaeum reindex --path {knowledge_root}` manually so the "
            "migrated data leaves the search index.",
            file=sys.stderr,
        )
        return
    try:
        backend_name, pages = _reindex(store, config=config)
    except ImportError as exc:
        # e.g. the `vector` backend configured but chromadb not installed.
        # Issue athenaeum#2458: name the backend `reindex` actually tried to
        # load, through the resolver it itself uses.
        backend = resolve_search_backend(config)
        print(
            f"warning: reindex failed to load the '{backend}' backend ({exc}); "
            f"run `athenaeum reindex --path {knowledge_root}` manually so the "
            "migrated data leaves the search index.",
            file=sys.stderr,
        )
        return
    print(
        f"reindexed ({backend_name}, {pages} page(s)) — migrated contact data "
        "is no longer in the search index."
    )


def _run_rename_slice(
    args: argparse.Namespace,
    store: StorageFacade,
    config: dict[str, Any] | None,
    pages: list[Path] | None,
) -> NameEmailRenameReport:
    """Run + report the name-is-an-email rename slice over *pages* (athenaeum#745).

    Shared by the single-page and bulk drivers so the slice is reachable from
    every target selector. Before athenaeum#745 it ran only under ``--all``, which
    meant a rename could not be applied without also accepting whatever the
    corpus-wide body migration would do in the same run.
    """
    report = bulk_rename_name_email_pages(
        store,
        config,
        apply=args.apply,
        pages=pages,
        display_name_override=getattr(args, "rename_to", None),
    )
    mode = "renamed" if args.apply else "[DRY RUN] would rename"
    print(
        f"{mode} {report.renamed} name-is-an-email page(s) "
        f"of {report.scanned} scanned "
        f"({report.links_rewritten} inbound link(s) rewritten)."
    )
    if report.residual:
        print(
            f"NOTE: {report.residual} page(s) have an ambiguous local-part "
            "(role address, +tag, initial-blob, or numeric/opaque), or the name of another "
            "page, and were left unrenamed — manual naming required, per issue athenaeum#505's "
            "fallback (never guess)."
        )
        if getattr(args, "list_deferred", False):
            print("\n--- deferred: manual naming required ---")
            for page_path, reason in report.deferred:
                print(f"  {page_path.name}\t{reason}")
    if not args.apply and report.renamed:
        print("re-run with --apply to write the renames.")
    if report.two_pages:
        print(
            f"NOTE: {len(report.two_pages)} page(s) were left, because the page of the new name "
            "has the same uid and other text. --list-deferred names them."
        )
    for unread in report.unread:
        print(f"error: {unread} cannot be read; it was not renamed.", file=sys.stderr)
    if report.held:
        print(
            f"NOTE: {len(report.held)} page(s) were not renamed, because their text has a value "
            "nobody cleared. See 'athenaeum privacy holds'."
        )
    return report


def _cmd_storage_migrate_pii(args: argparse.Namespace) -> int:
    # athenaeum#745: --rename-only is the rename slice on its own. It implies
    # --rename-name-email so the two flags cannot disagree.
    if getattr(args, "rename_only", False):
        args.rename_name_email = True
    if getattr(args, "rename_to", None):
        # An operator-supplied name names exactly ONE page; applying it across a
        # bulk target set would stamp the same name onto every match.
        if args.page is None:
            print("error: --rename-to requires --page.", file=sys.stderr)
            return 2
        args.rename_name_email = True
    try:
        if args.all or args.glob is not None:
            return _cmd_storage_migrate_pii_bulk(args)
        return _cmd_storage_migrate_pii_single(args)
    except storage.PrivateStoreAway as exc:  # athenaeum#4580
        knowledge_root = _resolve_knowledge_root(args)
        config = load_config(knowledge_root)
        away = storage.private_locations_away(storage.facade_for(knowledge_root, config), config)
        for why in away or [exc]:
            print(f"error: {why}", file=sys.stderr)
        print(
            "Pages named as migrated before this are done. Run the command again afterwards.",
            file=sys.stderr,
        )
        return 1


def _load_migrate_pii_allowlist(store: StorageFacade) -> list[PiiAllowlistEntry] | None:
    """Load the adjudicated allowlist ``migrate-pii`` must never override (issue athenaeum#1275).

    Reuses :func:`athenaeum.pii.load_pii_allowlist` — the exact reader
    ``lint-pii`` already uses for the same conventional path — so the two
    commands can never disagree about what "adjudicated" means (one policy,
    one source of truth; no second, parallel allowlist parser).

    A MISSING file is not an error: it means nothing has been adjudicated
    yet, so migrating everything is correct — exactly today's pre-athenaeum#1275
    behaviour, and :func:`~athenaeum.pii.load_pii_allowlist`'s own documented
    contract. A file that EXISTS but fails to load cleanly (malformed YAML,
    or any entry missing its value/reason) is different: silently treating
    that as "zero entries" would redact values the operator already
    adjudicated as not-PII — the exact bug this issue fixes, just relocated
    into the allowlist reader instead of its absence. So that case fails
    loud — printed and refused — rather than silently-empty (unsafe: skips
    protection) or allow-everything (unsafe the other way: would tolerate a
    broken allowlist file forever).

    Returns the full entry list (exact AND ``pattern`` entries, issue
    athenaeum#2007) on success (possibly empty), or ``None`` if the caller
    must abort (the errors are already printed to stderr). Issue athenaeum#2042:
    previously flattened to ``{value: reason}`` here, which silently dropped
    every ``pattern`` entry before :func:`~athenaeum.storage_migrate.plan_pii_migration`
    ever saw it; the full list is passed through unchanged now, and that
    function's own :func:`~athenaeum.pii.coerce_pii_allowlist` call accepts
    it directly.
    """
    wiki_root = store.directory("wiki")
    allowlist_path = wiki_root / PII_ALLOWLIST_FILENAME
    entries, errors = load_pii_allowlist(allowlist_path)
    if errors:
        for err in errors:
            print(f"error: allowlist unreadable -- {err}", file=sys.stderr)
        print(
            f"error: refusing to run migrate-pii: {allowlist_path} exists but "
            'did not load cleanly (see above). Treating that as "nothing '
            'adjudicated" would redact values the operator already ruled are '
            "not PII -- fix the allowlist, then re-run.",
            file=sys.stderr,
        )
        return None
    return entries


def _print_skipped_allowlisted(skipped: tuple[PiiAllowlistEntry, ...]) -> None:
    """Print the per-page allowlist-skip report (issue athenaeum#1275, AC2).

    Never silent: printed unconditionally when *skipped* is non-empty, in
    BOTH the dry-run preview and the ``--apply`` path (the same call site
    covers both — see :func:`_cmd_storage_migrate_pii_single` — so the two
    modes agree on the skip set by construction, AC4).
    """
    print(f"Skipped {len(skipped)} allowlisted value(s) on this page, with reasons:")
    for entry in skipped:
        print(f"  {entry.value!r}: {entry.reason}")


def _cmd_storage_migrate_pii_single(args: argparse.Namespace) -> int:
    knowledge_root = _resolve_knowledge_root(args)
    page_path: Path = args.page
    if not local.probe(page_path).is_file:
        print(f"error: page not found: {page_path}", file=sys.stderr)
        return 1

    config = load_config(knowledge_root)
    wiki_root = knowledge_root / "wiki"
    # The knowledge root's store, for a dry run too (athenaeum#3919).
    store: StorageFacade = storage.facade_for(knowledge_root, config)
    # athenaeum#3170: an apply writes records and pages; refuse undeclared vault data.
    if args.apply:
        from athenaeum.vault_declaration import refuse_if_undeclared

        refused = refuse_if_undeclared(config, store)
        if refused is not None:
            return refused
        # Open the store of the knowledge root so the record, page, rename and
        # pending-merge sidecar writes below are gated by it (athenaeum#3853).
        store = facade_for(knowledge_root, config)

    # issue athenaeum#1275: consult the adjudicated allowlist BEFORE planning
    # anything, so a value the operator has already ruled is not PII is never
    # migrated. See _load_migrate_pii_allowlist for the missing-vs-malformed
    # distinction.
    allowlist = _load_migrate_pii_allowlist(store)
    if allowlist is None:
        return 1

    # Safety gate: the excluded surface is only actually off-corpus when the
    # operator has mapped the ``pii`` class to an excluded-policy adapter.
    # Absent that mapping, the store falls back to the default
    # wiki surface (pii.py's documented no-op-convenience behavior) — writing
    # the contact record THERE would leak the PII straight back into the corpus.
    # Refuse to --apply rather than silently leak; the dry-run still previews.
    if not is_pii_class_excluded(config):
        msg = (
            "error: the 'pii' entity class is not mapped to an excluded surface "
            "(storage.mapping.pii). Writing there would keep the contact data in "
            "the corpus. Configure e.g.\n\n"
            "  storage:\n"
            "    mapping:\n"
            "      pii: excluded\n\n"
            "in athenaeum.yaml before migrating. `excluded` is a folder inside the store, so "
            "the files there become part of the store's commits; to keep them out, map pii to "
            "a location outside the repository."
        )
        if args.apply:
            print(msg, file=sys.stderr)
            return 1
        print(
            "[DRY RUN] WARNING: 'pii' is not mapped to an excluded surface; "
            "--apply would be refused until you configure storage.mapping.pii.",
            file=sys.stderr,
        )

    # athenaeum#745: the rename slice, scoped to this one page. Runs BEFORE the body
    # migration because a rename moves the file — planning a migration against a
    # path the rename is about to invalidate would be reading a stale target.
    renamed_this_run = rename_held = two_pages = False
    if getattr(args, "rename_name_email", False):
        rename_report = _run_rename_slice(args, store, config, [page_path])
        if getattr(args, "rename_only", False):
            if args.apply and rename_report.renamed:
                _post_apply_index_step(args, store, config)
            return 1 if rename_report.unfinished else 0
        rename_held = bool(rename_report.held)
        two_pages = bool(rename_report.two_pages)
        if args.apply and rename_report.renamed:
            # The page MOVED. Retarget the body migration at its new path
            # rather than skipping it: --rename-name-email without
            # --rename-only asks for both operations, and the rename only
            # clears the name: field — body-text contact data on the same page
            # is a separate finding and would otherwise be silently left
            # behind (caught in review of athenaeum#745).
            renamed_this_run = True
            page_path = wiki_root / f"{rename_report.renames[-1][1]}.md"

    # Issue athenaeum#2210: the attribution seam runs only when this will
    # actually apply — a dry-run preview passes no context, so
    # `plan_pii_migration` never calls the seam at all and writes nothing
    # (not even a log row) for a preview that is never written to disk.
    attribution_context = (
        pii_attribution.build_attribution_context(store, config)
        if args.apply
        else None
    )
    try:
        plan = plan_pii_migration(
            page_path,
            config,
            store,
            allowlist=allowlist,
            attribution_context=attribution_context,
        )
    except UnicodeDecodeError:
        print(f"error: {page_path}, or its contact record, is not UTF-8 text.", file=sys.stderr)
        return 1

    if plan.skipped_allowlisted:
        _print_skipped_allowlisted(plan.skipped_allowlisted)

    if not plan.changed:
        print(
            f"no archival contact data (emails/phones) found in {page_path}; nothing to migrate."
        )
        if renamed_this_run:
            # The rename still wrote; its index step is owed regardless of
            # whether the body pass found anything.
            _post_apply_index_step(args, store, config)
        return 1 if two_pages else 0

    # athenaeum#1108: a record already at plan.excluded_page_path means this run
    # MERGES rather than creates — label the preview/summary accordingly so
    # dry-run review reflects what --apply will actually do (AC3).
    record_label = "merged into existing" if plan.excluded_record_existed else "new"
    summary = (
        f"emails={plan.emails or '[]'} phones={plan.phones or '[]'}\n"
        f"  origin page (rewritten, durable identifiers only): {plan.page_path}\n"
        f"  excluded contact record ({record_label}):                     {plan.excluded_page_path}"
    )

    if not args.apply:
        print(f"[DRY RUN] would migrate PII off {page_path}:", file=sys.stderr)
        if plan.excluded_record_conflicts:
            _print_excluded_record_conflicts(plan, refusing=False)
        print(summary)
        print("\n--- rewritten origin page ---")
        sys.stdout.write(plan.rewritten_page_text or "")
        print(f"\n--- {record_label} excluded contact record ---")
        sys.stdout.write(plan.excluded_page_text or "")
        _scrub_merge_sidecar(store, plan.emails + plan.phones, apply=False)
        return 0

    if plan.excluded_record_conflicts:
        _print_excluded_record_conflicts(plan, refusing=True)
        return 1

    _apply_plan(plan, attribution_context=attribution_context)
    print(f"migrated PII off {page_path}\n{summary}")
    _scrub_merge_sidecar(store, plan.emails + plan.phones, apply=True)
    if rename_held:  # by a value that the body migration has now taken off (athenaeum#4002)
        rename_held = bool(_run_rename_slice(args, store, config, [page_path]).held)
    _post_apply_index_step(args, store, config)
    return 1 if rename_held or two_pages else 0


def _resolve_bulk_pages(args: argparse.Namespace, store: StorageFacade) -> list[Path]:
    """Resolve the target page set for --all / --glob (materialized for a total)."""
    if args.glob is not None:
        return list(iter_glob_pages(store, args.glob))
    return list(iter_entity_pages(store))


def _cmd_storage_migrate_pii_bulk(args: argparse.Namespace) -> int:
    """Bulk migrate every targeted page's PII off-corpus (issue athenaeum#495).

    Idempotent + resumable by construction: each page is planned independently
    and a page with no contact data is skipped, so a re-run (after a clean
    finish OR a crash halfway) applies only the remaining dirty pages — no run
    ledger, no double-writes. Dry-run prints a summary, not 11.5k diffs;
    apply reports progress so a long run is distinguishable from a hung one.
    """
    knowledge_root = _resolve_knowledge_root(args)
    wiki_root = knowledge_root / "wiki"
    config = load_config(knowledge_root)
    # The knowledge root's store, for a dry run too (athenaeum#3919).
    store: StorageFacade = storage.facade_for(knowledge_root, config)
    # athenaeum#3170: an apply writes records and pages; refuse undeclared vault data.
    if args.apply:
        from athenaeum.vault_declaration import refuse_if_undeclared

        refused = refuse_if_undeclared(config, store)
        if refused is not None:
            return refused
        # Open the store of the knowledge root so the record, page, rename and
        # pending-merge sidecar writes below are gated by it (athenaeum#3853).
        store = facade_for(knowledge_root, config)

    # issue athenaeum#1275: same allowlist consultation as the single-page path —
    # see _load_migrate_pii_allowlist for the missing-vs-malformed distinction.
    allowlist = _load_migrate_pii_allowlist(store)
    if allowlist is None:
        return 1

    # Same safety gate as the single-page path: refuse to --apply (which would
    # write contact records) unless the operator has actually mapped ``pii`` to
    # an excluded surface — writing there otherwise leaks the PII back into the
    # corpus. The dry-run still previews with a warning.
    if not is_pii_class_excluded(config):
        msg = (
            "error: the 'pii' entity class is not mapped to an excluded surface "
            "(storage.mapping.pii). Writing there would keep the contact data in "
            "the corpus. Configure storage.mapping.pii: excluded in athenaeum.yaml "
            "before migrating. `excluded` is a folder inside the store, so the files there "
            "become part of the store's commits; to keep them out, map pii to a location "
            "outside the repository."
        )
        if args.apply:
            print(msg, file=sys.stderr)
            return 1
        print(
            "[DRY RUN] WARNING: 'pii' is not mapped to an excluded surface; "
            "--apply would be refused until you configure storage.mapping.pii.",
            file=sys.stderr,
        )

    pages = _resolve_bulk_pages(args, store)

    # athenaeum#745: --rename-only runs the rename slice over the SAME target set and
    # skips the body-text migration entirely. This is the whole point of the
    # flag: while the phone axis still carries detector false positives, a full
    # body migration would redact real prose (the athenaeum#691 failure mode), so the
    # rename must be applicable without it.
    if getattr(args, "rename_only", False):
        report = _run_rename_slice(args, store, config, pages)
        if args.apply and report.renamed:
            _post_apply_index_step(args, store, config)
        return 1 if report.unfinished else 0

    total = len(pages)
    selector = args.glob if args.glob is not None else "--all (entity pages)"
    print(
        f"[migrate-pii] scanning {total} page(s) under {wiki_root} ({selector})",
        file=sys.stderr,
    )

    # Issue athenaeum#2210: ONE attribution context for the whole bulk run
    # (built only under --apply, same reasoning as the single-page path) —
    # built once rather than per page, which would otherwise re-read the
    # per-deployment HMAC key file and re-scan the entity index per page
    # over an 11.5k-page sweep.
    attribution_context = (
        pii_attribution.build_attribution_context(store, config)
        if args.apply
        else None
    )

    affected = 0
    records = 0
    total_emails = 0
    total_phones = 0
    name_pii_excluded = 0
    conflicted = unread = 0
    conflicted_pages: list[tuple[Path, tuple]] = []
    skipped_allowlisted_pages: list[tuple[Path, tuple[PiiAllowlistEntry, ...]]] = []
    # athenaeum#1276: every value this run moves off-corpus, accumulated so the
    # merge sidecar is scrubbed ONCE after the sweep rather than re-read and
    # rewritten per page (a 741-block file over an 11.5k-page scan).
    migrated_values: list[str] = []
    for i, page_path in enumerate(pages, start=1):
        try:
            plan = plan_pii_migration(
                page_path,
                config,
                store,
                allowlist=allowlist,
                attribution_context=attribution_context,
            )
        except (OSError, UnicodeDecodeError) as exc:
            print(f"[migrate-pii] skip {page_path}: {exc}", file=sys.stderr)
            unread += 1
            continue
        if plan.skipped_allowlisted:
            skipped_allowlisted_pages.append((page_path, plan.skipped_allowlisted))
        if plan.name_field_pii:
            name_pii_excluded += 1
        if plan.changed:
            if plan.excluded_record_conflicts:
                # athenaeum#1108: the bulk path shares plan_pii_migration/_apply_plan
                # with the single-page path, so it shares the same merge logic —
                # and the same refusal to silently resolve a scalar-identity
                # disagreement. Unlike the single-page CLI this must not abort
                # the whole run (bulk is the unattended path): skip only this
                # page (neither write touches disk), count it, and keep going.
                conflicted += 1
                conflicted_pages.append((page_path, plan.excluded_record_conflicts))
            else:
                affected += 1
                records += 1
                total_emails += len(plan.emails)
                total_phones += len(plan.phones)
                migrated_values.extend(plan.emails)
                migrated_values.extend(plan.phones)
                if args.apply:
                    _apply_plan(plan, attribution_context=attribution_context)
        if i % _PROGRESS_EVERY == 0 or i == total:
            verb = "migrated" if args.apply else "would migrate"
            print(
                f"[migrate-pii] {i}/{total} scanned, {verb} {affected}",
                file=sys.stderr,
            )

    mode = "migrated" if args.apply else "[DRY RUN] would migrate"
    print(
        f"{mode} {affected} page(s) of {total} scanned; "
        f"{records} excluded contact record(s) to create; "
        f"{total_emails} email(s), {total_phones} phone(s)."
    )
    _scrub_merge_sidecar(store, migrated_values, apply=args.apply)
    if name_pii_excluded and not getattr(args, "rename_name_email", False):
        # The name-is-an-email population (athenaeum#502): EXCLUDED from this automatic
        # path (renaming breaks slugs/edges) and handled in a separate slice
        # (issue athenaeum#505, --rename-name-email below). Surface it so it is
        # visible, not silently dropped, when that slice was NOT requested.
        print(
            f"NOTE: {name_pii_excluded} page(s) are named after an email "
            "address (name:/preferred_name:) and were NOT migrated — renaming "
            "is unsafe by default; re-run with --rename-name-email to migrate "
            "this population too (issue athenaeum#505)."
        )

    if conflicted:
        # Surfaced, never silently resolved (issue athenaeum#1108, AC1): these pages
        # were NOT migrated — neither the excluded record nor the origin page
        # was touched — because the record already on disk disagrees with this
        # run on a scalar identity field. A human must reconcile, then re-run
        # (the bulk path is resumable by construction, so a re-run only
        # revisits pages still carrying contact data).
        print(
            f"NOTE: {conflicted} page(s) already have an excluded contact "
            "record this run cannot add to, and were NOT migrated — resolve by hand, "
            "then re-run:"
        )
        for page_path, conflicts in conflicted_pages:
            fields = ", ".join(c.field for c in conflicts)
            why = f"conflicting field(s): {fields}"
            if fields == UNREADABLE_RECORD:
                why = "it cannot be read; repair it"
            print(f"  {page_path.name}: {why}")

    if skipped_allowlisted_pages:
        # issue athenaeum#1275, AC2: never a silent skip. Printed unconditionally in
        # both dry-run and --apply (this call site covers both), so the two
        # modes agree on the skip set by construction (AC4).
        total_skipped_allowlisted = sum(len(e) for _, e in skipped_allowlisted_pages)
        print(
            f"Skipped {total_skipped_allowlisted} allowlisted value(s) on "
            f"{len(skipped_allowlisted_pages)} page(s), with reasons -- not migrated:"
        )
        for page_path, skip_entries in skipped_allowlisted_pages:
            reasons = "; ".join(f"{e.value!r}: {e.reason}" for e in skip_entries)
            print(f"  {page_path.name}: {reasons}")

    rename_report: NameEmailRenameReport | None = None
    if getattr(args, "rename_name_email", False):
        # athenaeum#505's name-is-an-email carve-out, scoped to the same target set as
        # the body migration above (athenaeum#745 — previously this was skipped
        # entirely under --glob and always ran corpus-wide under --all).
        rename_report = _run_rename_slice(args, store, config, pages)

    if not args.apply and affected:
        print("re-run with --apply to write the changes.")
    if args.apply and (affected or (rename_report and rename_report.renamed)):
        _post_apply_index_step(args, store, config)
    unfinished = rename_report is not None and rename_report.unfinished
    return 1 if conflicted or unread or unfinished else 0


def _annotate_p_yes(
    tokens: list[str], recognizer: str, hazard_p_yes: dict[tuple[str, str], float]
) -> list[str]:
    """Annotate *tokens* with the model's ``P(yes)`` when one was scored.

    Human-text output only (issue athenaeum#2063's "operator view" -- the
    per-token detail is printed, never persisted beyond what the ledger
    already records). ``hazard_p_yes`` is empty in mode ``"none"`` or on any
    fail-closed path, so this is a no-op then -- the gate's text output is
    unchanged apart from this annotation (athenaeum#2063 AC3).

    In ``prefilter`` mode the tokens reaching here are the ones that are
    still reported, so this is what annotates a KEPT phone token with the
    score that kept it (issue athenaeum#2064 AC7).
    """
    if not hazard_p_yes:
        return tokens
    out = []
    for token in tokens:
        p_yes = hazard_p_yes.get((recognizer, token))
        out.append(f"{token} (p_yes={p_yes:.4f})" if p_yes is not None else token)
    return out


def _drop_prefilter_cleared(
    adjudication: PiiAdjudication, cleared: frozenset[tuple[str, str]]
) -> PiiAdjudication:
    """Rebuild *adjudication* without the tokens ``prefilter`` mode cleared.

    A cleared token leaves the UNEXPLAINED lists (so it stops failing the
    gate, stops appearing in the text and ``--json`` output, and stops
    counting toward the exit code) and does NOT join ``allowlisted``: it was
    not adjudicated by an operator, and conflating the two would inflate the
    "adjudicated residue" count with model decisions. The model's own counts
    are reported on their own summary line instead (issue athenaeum#2064).

    ``stale``/``errors`` pass through untouched -- a cleared token says
    nothing about whether an allowlist entry matched something.
    """
    if not cleared:
        return adjudication
    findings = [
        PiiAdjudicatedFinding(
            path=f.path,
            allowlisted=f.allowlisted,
            unexplained_emails=[
                e for e in f.unexplained_emails if (RECOGNIZER_EMAIL, e) not in cleared
            ],
            unexplained_phones=[
                t for t in f.unexplained_phones if (RECOGNIZER_PHONE, t) not in cleared
            ],
        )
        for f in adjudication.findings
    ]
    return PiiAdjudication(
        findings=findings, stale=adjudication.stale, errors=adjudication.errors
    )


def _cmd_storage_lint_pii(args: argparse.Namespace) -> int:
    """Corpus-wide PII gate (issue athenaeum#495): non-zero exit on any inline finding.

    Scans EVERY file under ``wiki/`` — not only entity pages, so ``_``-prefixed
    queue/index/archive files and stray ``.bak`` files are covered — for an
    inline email/phone token. Exits :data:`EXIT_PII_FOUND` (2) when any is
    found so a body-text email cannot silently regrow after the sweep, ``0``
    when the corpus is clean.

    athenaeum#936 adds adjudication (unblocking athenaeum#437): a finding whose
    value carries a reasoned entry in the allowlist is reported as adjudicated
    residue and does NOT fail the gate, while an unexplained finding fails
    exactly as before — a value is never tolerated by OMISSION. The allowlist
    is excluded from its own scan, without which exit 0 is unreachable (the
    artifact is by construction a list of verbatim contact values).

    athenaeum#1049 additionally scans ``raw/`` (a SIBLING of ``wiki/``, never a
    descendant — this command never opened it before) and reports it as a
    SEPARATE surface, using the same detectors as the wiki scan. Raw findings
    do NOT affect the exit code: raw intake is append-only by contract
    elsewhere in this codebase (the sweep's stuck-file/quarantine ledgers and
    Tier 3's partial-progress contract both depend on that holding), so an
    original value sitting in ``raw/`` is today's normal, unavoidable state —
    not a regression this gate could ever clear. Folding it into the existing
    gate would make ``lint-pii`` fail permanently with no fix in scope, and
    would make a clean wiki look dirty, destroying the existing gate's
    meaning (`docs/design/sensitivity-value-routing.md` §5). The raw count exists so
    an operator — and this epic's definition of done — can CITE raw
    retention instead of it going unmeasured; it is reporting, not mutation,
    and carries no allowlist/adjudication of its own.

    issue athenaeum#1273 additionally excludes known machine-generated audit
    logs (default: :data:`athenaeum.pii.DEFAULT_PII_SCAN_EXCLUDE_FILENAMES`,
    operator-extendable via ``storage.pii_scan_exclude`` —
    :func:`athenaeum.storage_settings.resolve_pii_scan_exclude`) from BOTH the wiki and
    raw scans, by filename. Unlike the allowlist, this is not adjudication:
    ``_shape_rule_dispositions.jsonl`` regenerates nightly with fresh
    timestamps that a phone-shaped detector misreads by the hundred
    thousand, so no allowlist entry could ever stay valid, and running the
    real detectors over it made the command itself unusable (two runs killed
    at 68 and 106 minutes). Every excluded path is printed to stderr (and
    listed under the JSON payload's ``excluded`` key) — a silent skip inside
    a PII scanner is its own hazard.
    """
    knowledge_root = _resolve_knowledge_root(args)
    wiki_root = knowledge_root / "wiki"
    raw_root = knowledge_root / "raw"
    config = load_config(knowledge_root)
    # athenaeum#3919: the root's store, opened from its settings (athenaeum#4109).
    store = storage.facade_for(knowledge_root, config)
    allowlist_path = getattr(args, "allowlist", None) or (
        wiki_root / PII_ALLOWLIST_FILENAME
    )
    entries, errors = load_pii_allowlist(allowlist_path)
    # Issue athenaeum#689 AC3/AC4: a value with a sticky "not PII" verdict in
    # the athenaeum#712 ledger is adjudicated exactly like an explicit
    # `_pii-allowlist.yml` entry -- merged in here, never a second gate.
    # The YAML allowlist wins on a value present in both (it is the
    # operator's own explicit, human-authored artifact); the ledger only
    # fills in values the allowlist does not already cover, so a value once
    # judged "not PII" through this issue's classifier never resurfaces as
    # an unexplained finding on a later sweep.
    ledger_not_pii = load_not_pii_allowlist(store)
    for value, reason in ledger_not_pii.items():
        if value not in {e.value for e in entries}:
            entries.append(PiiAllowlistEntry(value=value, reason=reason))
    # Machine-generated audit logs (issue athenaeum#1273): a filename-only
    # exclusion for logs like _shape_rule_dispositions.jsonl that regenerate
    # nightly under a stable name but unstable content, so no allowlist entry
    # could ever absorb their findings. Reported below rather than skipped
    # silently.
    scan_exclude_names = resolve_pii_scan_exclude_filenames(config)
    try:
        excluded_wiki_paths = scan_excluded_by_name(store, scan_exclude_names)
        excluded_raw_paths = scan_excluded_by_name(store, scan_exclude_names, namespace="raw")
    except storage.AccessDenied as exc:
        print(f"error: `storage lint-pii` could not read the corpus: {exc}", file=sys.stderr)
        return 1
    for excluded_path in excluded_wiki_paths + excluded_raw_paths:
        print(
            f"excluded from PII scan (machine-generated audit log, issue "
            f"athenaeum#1273): {excluded_path}",
            file=sys.stderr,
        )
    # Self-exclusion: scanning the allowlist would make every adjudicated value
    # a fresh finding and put exit 0 permanently out of reach. Issue
    # athenaeum#689: the athenaeum#712 verdict ledger's own files get the same
    # self-exclusion -- a sticky not-PII verdict's pair key embeds the value
    # (see athenaeum.pii_verdicts.ledger_scan_exclusions), so scanning the
    # ledger would otherwise turn every recorded verdict into a fresh,
    # unexplained finding about itself.
    ledger_exclude_paths = [allowlist_path, *ledger_scan_exclusions(store)]
    try:
        findings = scan_corpus_pii(
            store,
            exclude=ledger_exclude_paths,
            exclude_names=scan_exclude_names,
        )
        # raw/ is scanned with the same self-exclusion (defensive: the allowlist
        # is conventionally under wiki/, but an operator-supplied --allowlist
        # could in principle point elsewhere) and NO adjudication -- it is a raw
        # count, not a second gate. Read here so one handler covers both reads.
        raw_findings = scan_corpus_pii(
            store,
            namespace="raw",
            exclude=ledger_exclude_paths,
            exclude_names=scan_exclude_names,
        )
    except storage.AccessDenied as exc:
        print(f"error: `storage lint-pii` could not read the corpus: {exc}", file=sys.stderr)
        return 1
    result = adjudicate_corpus_pii(findings, entries, errors=errors)

    # Issue athenaeum#2063 (Vitruvius design): mode "shadow" scores the
    # post-allowlist residue -- unexplained emails/phones -- with Maya,
    # after ALSO excluding any value already carrying a sticky off-corpus
    # "is PII" verdict (operator authority is always read before the model).
    # Mode "none" (the default) does none of this and is byte-identical to
    # pre-athenaeum#2063 behaviour: no extra config lookup side effects, no
    # ledger file, no classifier import.
    hazard_mode = resolve_pii_hazard_classifier_mode(config)
    hazard_p_yes: dict[tuple[str, str], float] = {}
    prefilter_line: str | None = None
    if hazard_mode in SCORING_MODES:
        is_pii_values = load_is_pii_values(store, config=config)
        collector = ShadowCollector(surface="lint-pii")
        for finding in result.findings:
            for email in finding.unexplained_emails:
                if email in is_pii_values:
                    collector.n_skipped_is_pii += 1
                    continue
                collector.add(RECOGNIZER_EMAIL, email)
            for phone in finding.unexplained_phones:
                if phone in is_pii_values:
                    collector.n_skipped_is_pii += 1
                    continue
                collector.add(RECOGNIZER_PHONE, phone)
        hazard_p_yes = run_shadow_scoring(
            collector,
            mode=hazard_mode,
            weights_path=resolve_pii_hazard_classifier_weights_path(config),
            interpreter=resolve_pii_hazard_classifier_interpreter(config),
            timeout_secs=resolve_pii_hazard_classifier_timeout_secs(config),
        )

    # Issue athenaeum#2064: mode "prefilter" is the ONLY mode that changes a
    # verdict, and it changes exactly one class of them -- a bare
    # identifier-shaped PHONE candidate scored below the band. Everything
    # else (every email, every formatted phone, every in-band score, and
    # every token on a `scorer: unavailable` run, which returns no scores at
    # all) keeps the regex verdict it already had.
    if hazard_mode == MODE_PREFILTER:
        result = _drop_prefilter_cleared(result, prefilter_cleared_tokens(hazard_p_yes))
        prefilter_line = format_prefilter_summary(summarize_prefilter(hazard_p_yes))

    for err in result.errors:
        print(f"warning: allowlist entry ignored -- {err}", file=sys.stderr)
    for entry in result.stale:
        label = (
            f"value={entry.value!r}" if entry.value is not None else f"pattern={entry.pattern!r}"
        )
        print(
            f"warning: stale allowlist entry (matches nothing in the corpus): "
            f"{label} -- {entry.reason}",
            file=sys.stderr,
        )

    if args.json:
        import json

        wiki_payload = [
            {
                "path": str(f.path),
                # Back-compat: `emails`/`phones` remain the UNEXPLAINED tokens,
                # i.e. exactly what the gate fails on, as before athenaeum#936.
                "emails": f.unexplained_emails,
                "phones": f.unexplained_phones,
                "allowlisted": f.allowlisted,
                "adjudicated": f.is_adjudicated,
            }
            for f in result.findings
        ]
        raw_payload = [
            {"path": str(f.path), "emails": f.emails, "phones": f.phones}
            for f in raw_findings
        ]
        # athenaeum#1049: the top-level shape changes from a bare list to a dict
        # with "wiki" (the pre-existing payload, unchanged) and "raw" (new) so
        # the two surfaces stay distinguishable rather than summed. No known
        # consumer besides this repo's own test suite depends on the prior
        # bare-list shape (grepped at filing time).
        payload = {
            "wiki": wiki_payload,
            "raw": raw_payload,
            # issue athenaeum#1273: machine-generated audit logs skipped by
            # filename, reported rather than silently dropped.
            "excluded": [str(p) for p in excluded_wiki_paths + excluded_raw_paths],
        }
        if prefilter_line is not None:
            # stderr, not the payload: --json's shape is a consumer contract
            # (athenaeum#1049 already widened it once), and the summary is
            # operator-facing reporting, not a finding.
            print(prefilter_line, file=sys.stderr)
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0 if result.is_clean else EXIT_PII_FOUND

    # With nothing adjudicated the output is verbatim what it was before
    # athenaeum#936 ("a missing allowlist means behaviour is unchanged from
    # today"); the two-population wording appears only once there IS residue to
    # distinguish, so the common case reads no differently for its operators.
    adjudicated = result.adjudicated_count
    qualifier = "unexplained " if adjudicated else ""
    residue = f" ({adjudicated} adjudicated residue)" if adjudicated else ""

    if result.is_clean:
        print(f"0 {qualifier}inline PII findings under {wiki_root}{residue}")
        wiki_rc = 0
    else:
        unexplained_files = [f for f in result.findings if not f.is_adjudicated]
        print(
            f"{result.unexplained_count} {qualifier}inline PII finding(s) in "
            f"{len(unexplained_files)} file(s) under {wiki_root}{residue}:"
        )
        for f in unexplained_files:
            parts: list[str] = []
            if f.unexplained_emails:
                annotated_emails = _annotate_p_yes(
                    f.unexplained_emails, RECOGNIZER_EMAIL, hazard_p_yes
                )
                parts.append(f"emails={annotated_emails}")
            if f.unexplained_phones:
                annotated_phones = _annotate_p_yes(
                    f.unexplained_phones, RECOGNIZER_PHONE, hazard_p_yes
                )
                parts.append(f"phones={annotated_phones}")
            print(f"  {f.path}: {'; '.join(parts)}")
        wiki_rc = EXIT_PII_FOUND

    if prefilter_line is not None:
        print(prefilter_line)

    # athenaeum#1049: raw/ is reported unconditionally, informational only —
    # never gates the exit code (see the docstring for why).
    raw_count = sum(len(f.emails) + len(f.phones) for f in raw_findings)
    if raw_findings:
        print(
            f"{raw_count} inline PII finding(s) in {len(raw_findings)} file(s) "
            f"under {raw_root} (raw retention -- informational only, not "
            "gated; athenaeum#1049):"
        )
        for raw_finding in raw_findings:
            raw_parts: list[str] = []
            if raw_finding.emails:
                raw_parts.append(f"emails={raw_finding.emails}")
            if raw_finding.phones:
                raw_parts.append(f"phones={raw_finding.phones}")
            print(f"  {raw_finding.path}: {'; '.join(raw_parts)}")
    else:
        print(
            f"0 inline PII findings under {raw_root} (raw retention -- "
            "informational only, not gated; athenaeum#1049)"
        )

    return wiki_rc


def _cmd_storage_lint_mapping(args: argparse.Namespace) -> int:
    """CLI wrapper for the athenaeum#993 lint (S5 of the sensitivity-class design note).

    All check logic lives in :mod:`athenaeum.sensitivity_lint` — this
    function only resolves inputs, calls
    :func:`~athenaeum.sensitivity_lint.lint_sensitivity_storage_mapping`, and
    prints/exits, mirroring :func:`_cmd_storage_lint_pii`'s shape.

    Exit code reflects ONLY the completeness findings
    (:data:`EXIT_MAPPING_ISSUES` when any exist, ``0`` otherwise) — a D4
    policy-mismatch finding is always reported but never changes the exit
    code, per :attr:`~athenaeum.sensitivity_lint.SensitivityMappingLintResult.is_clean`.
    """
    knowledge_root = _resolve_knowledge_root(args)
    corpus_root = getattr(args, "corpus", None) or knowledge_root
    config = load_config(knowledge_root)

    result: SensitivityMappingLintResult = lint_sensitivity_storage_mapping(
        config, corpus_root
    )

    if args.json:
        import json

        payload = {
            "completeness": [
                {
                    "kind": f.kind,
                    "class_name": f.class_name,
                    "detail": f.detail,
                    "paths": [str(p) for p in f.paths],
                }
                for f in result.completeness
            ],
            "policy": [
                {
                    "kind": f.kind,
                    "class_name": f.class_name,
                    "detail": f.detail,
                }
                for f in result.policy
            ],
        }
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0 if result.is_clean else EXIT_MAPPING_ISSUES

    if result.is_clean:
        print(f"0 storage.mapping completeness finding(s) under {corpus_root}")
    else:
        print(
            f"{len(result.completeness)} storage.mapping completeness "
            f"finding(s) under {corpus_root}:"
        )
        for f in result.completeness:
            print(f"  [{f.kind}] {f.detail}")

    if result.policy:
        print(
            f"{len(result.policy)} advisory (read_policy, adapter) pair "
            "mismatch finding(s) — does not fail this gate:"
        )
        for f in result.policy:
            print(f"  [{f.kind}] {f.detail}")

    return 0 if result.is_clean else EXIT_MAPPING_ISSUES
