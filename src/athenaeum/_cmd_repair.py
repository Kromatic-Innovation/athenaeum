# SPDX-License-Identifier: Apache-2.0
"""``athenaeum repair`` — YAML-frontmatter repair tools.

A single subcommand with a mutually-exclusive repair-mode group
(``--tag-indent`` / ``--value-quoting`` / ``--legacy-source-slugs`` /
``--backfill-sources`` / ``--bounce-fold`` / ``--contact-records`` /
``--all``), kept in its own
module because it is sizable on its own (multiple report shapes, exit-code
contract shared with ``auto-memory prune``).

``--bounce-fold`` (issue athenaeum#1006) exposes
:func:`athenaeum.pii.find_orphaned_bounce_marks` /
:func:`athenaeum.pii.fold_orphaned_bounce_marks` (issue athenaeum#850) on the
CLI. It is deliberately NOT part of ``--all``: the other ``--all`` passes
(tag-indent, value-quoting) rewrite wiki frontmatter formatting in place;
bounce-fold writes to the contacts surface (PII-adjacent, via
:func:`athenaeum.pii.mark_bounced`) and mints a cross-record link
(``folded_into``) between two different files. That is a materially bigger
blast radius than a formatting sweep, so it stays an explicit, separately-run
mode rather than something a blanket ``--all`` picks up implicitly.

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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_external_wiki_root,
    _refuse_unusable_config,
    _resolve_knowledge_root,
    wiki_root_location,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import facade_for, local

if TYPE_CHECKING:
    from athenaeum.repair import RepairReport
    from athenaeum.storage import RunLock, StorageFacade


def add_repair_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum repair`` and its flags on *subparsers*."""
    repair_parser = subparsers.add_parser(
        "repair",
        help="Repair YAML-frontmatter corruption in wiki files. "
        "Default is dry-run; pass --apply to write fixes.",
    )
    repair_mode = repair_parser.add_mutually_exclusive_group(required=True)
    repair_mode.add_argument(
        "--tag-indent",
        action="store_true",
        help="Normalize block-list indentation under top-level keys "
        "(tags:, emails:, aliases:, ...).",
    )
    repair_mode.add_argument(
        "--value-quoting",
        action="store_true",
        help="Quote unquoted YAML values that break safe_load (values starting with '-' or '[').",
    )
    repair_mode.add_argument(
        "--legacy-source-slugs",
        action="store_true",
        help="Migrate legacy bare-slug `source:` values to typed `script:<slug>` form."
    )
    repair_mode.add_argument(
        "--backfill-sources",
        action="store_true",
        help="Re-classify memories whose source was DEFAULTED to `claude:inferred` against their "
        "origin transcript: user-stated / agent-observed upgrades, else confirm inferred.",
    )
    repair_mode.add_argument(
        "--bounce-fold",
        action="store_true",
        help="Fold slug-keyed bounce marks stranded by an older resolve path onto the person "
        "record that already lists the same address. Not included in --all — see module "
        "docstring."
    )
    repair_mode.add_argument(
        "--contact-records",
        action="store_true",
        help="Fold contact records left behind by earlier merges onto the canonical uid's record, "
        "and retire slug-only duplicate copies of a uid's record. A copy holding values or "
        "facts the uid-named copy lacks is folded onto it first. Counts (and, for page-less "
        "uids, bare uids) only. Duplicates whose names or per-address validity differ are "
        "reported, never touched. Page-less uids with no merge record are reported, and "
        "retired only with --retire-pageless --apply. Not included in --all.",
    )
    repair_mode.add_argument(
        "--fold-targets",
        action="store_true",
        help="Rewrite a tombstone's dangling bare-slug `folded_into` (naming no file when the "
        "canonical lives at <uid>-<slug>.md) to the resolved canonical's filename stem, when "
        "the bare slug resolves to exactly one live page. Ambiguous (0 or >1 candidates) "
        "slugs are reported, never touched. Not included in --all.",
    )
    repair_mode.add_argument(
        "--tombstone-status",
        action="store_true",
        help="Restore `status: folded` on every page that carries `folded_into:` but another "
        "status. Not included in --all.",
    )
    repair_mode.add_argument(
        "--tombstone-pairs",
        action="store_true",
        help="Remove the unprefixed `<slug>.md` duplicate of each same-uid `<uid>-<slug>.md` pair "
        "where BOTH files are tombstones of one page, repointing any `folded_into` that names "
        "it. Pairs with a live file and genuine collisions are reported, never touched. Not "
        "included in --all.",
    )
    repair_mode.add_argument(
        "--stacked-frontmatter",
        action="store_true",
        help="Merge a block stacked on top of a page's own frontmatter back into it, when "
        "it is one a fold left (it holds `aliases:` or `merge_rejected_with:` and no uid, "
        "type or name) and no value would be lost or rewritten differently. Every other "
        "stack is reported with its reason, never touched, and makes the exit code "
        "non-zero; a page merged with a block still under its own is reported as partly "
        "merged. Read the dry-run list before `--apply`: a page with `aliases:` and no uid, "
        "type or name above an example block looks the same as fold damage. An applied rewrite "
        "re-renders the block (YAML comments dropped, quoting normalised, CRLF becomes "
        "LF) and is not committed. Not included in --all.",
    )
    repair_mode.add_argument(
        "--trailing-prose",
        action="store_true",
        help="Move prose that sits after a page's footnote definitions up above them, in order and "
        "unchanged. Lossless and idempotent. Not included in --all.",
    )
    repair_mode.add_argument(
        "--board-retellings",
        action="store_true",
        help="List live pages citing at least --min-board-sources board-summary records: the pages "
        "most likely to retell boards instead of summarising them. Read-only by default; with "
        "--flag-recompile --apply, marks each `needs_split: true` so `athenaeum recompile` "
        "(the LLM condensing path) picks it up. A page genuinely about a workshop or "
        "engagement that cites many board summaries is listed too; raise --min-board-sources, "
        "or skip such pages, before --flag-recompile --apply. Not included in --all.",
    )
    repair_mode.add_argument(
        "--all",
        action="store_true",
        help="Run all repair passes in sequence (tag-indent then value-quoting).",
    )
    repair_parser.add_argument(
        "--apply",
        action="store_true",
        help="Write fixes. Without this flag, the command is a dry-run.",
    )
    repair_parser.add_argument(
        "--retire-pageless",
        action="store_true",
        help="--contact-records --apply only: retire every page-less uid (a live contact record "
        "whose uid has no live page and no merge record) through the same fold-or-retire "
        "helper a page removal uses, with no successor. Ignored without --contact-records "
        "--apply; dry-run still only reports them.",
    )
    repair_parser.add_argument(
        "--min-board-sources",
        type=int,
        default=10,
        help="--board-retellings: minimum board-summary citations (default 10).",
    )
    repair_parser.add_argument(
        "--board-marker",
        default="mural-board-summary/",
        help="--board-retellings: a footnote source containing this text counts "
        "as one board citation (default: mural-board-summary/).",
    )
    repair_parser.add_argument(
        "--flag-recompile",
        action="store_true",
        help="--board-retellings --apply: mark each listed page `needs_split: "
        "true` so it becomes a page-recompile candidate. Dry-run only counts.",
    )
    repair_parser.add_argument(
        "--wiki-root",
        type=Path,
        default=None,
        help="Wiki folder of the knowledge store: its wiki/ or a surface root "
        "(default: <knowledge-root>/wiki). Needs --knowledge-root (one store owns "
        "one wiki).",
    )
    repair_parser.add_argument(
        "--knowledge-root",
        type=Path,
        default=None,
        help="Knowledge root (default: ~/knowledge). For --backfill-sources, "
        "auto-memory is read from <root>/raw/auto-memory, and the contacts surface is "
        "resolved from "
        "it via the configured storage mapping unless --contacts-root "
        "overrides that.",
    )
    repair_parser.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Transcript root for --backfill-sources (default: ~/.claude/projects).",
    )
    repair_parser.add_argument(
        "--contacts-root",
        type=Path,
        default=None,
        help="--bounce-fold / --contact-records: override the contacts surface root (defaults to "
        "the configured `pii` entity-class surface under --knowledge-root).",
    )
    repair_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="--backfill-sources: cap memories acted on per run (bounded "
        "resumable batch). Idempotency makes the resume implicit.",
    )
    _add_lock_args(repair_parser)
    repair_parser.set_defaults(func=cmd_repair)


def _wiki_root_refused(args: argparse.Namespace, store: StorageFacade) -> bool:
    """Whether a ``--wiki-root`` is no location of the store, for a mode that reads no wiki.

    The modes that do read it check it in :func:`_repair_wiki_store`.
    """
    if getattr(args, "wiki_root", None) is None:
        return False
    return wiki_root_location("repair", store, args.wiki_root) is None


def _repair_wiki_store(
    args: argparse.Namespace,
) -> tuple[StorageFacade, str | None, RunLock | None] | int:
    """The store a repair pass runs on, its wiki location, and its run lock (athenaeum#3919).

    The knowledge root's store is opened from its settings (athenaeum#4109), dry run or
    ``--apply``. ``--wiki-root`` names a location of that store (its ``wiki/`` folder or
    a surface root) and any other folder is refused; without it the pass runs on the
    store's own wiki. ``--apply`` takes the run lock. Returns the exit code when the
    folder is missing or refused, or the lock is held.
    """
    from athenaeum.storage import load_config

    # ``cmd_repair`` refuses a --wiki-root without --knowledge-root; a direct caller that
    # gives only the wiki means the root it sits in.
    default_root = args.wiki_root.parent if args.wiki_root else DEFAULT_KNOWLEDGE_ROOT
    knowledge_root = local.probe((args.knowledge_root or default_root).expanduser()).resolved
    wiki = local.probe(
        (args.wiki_root or (knowledge_root / "wiki")).expanduser()
    ).resolved
    if not local.probe(wiki).is_dir:
        print(f"Wiki root not found: {wiki}", file=sys.stderr)
        return 1
    cfg = load_config(knowledge_root)
    store = facade_for(knowledge_root, cfg)
    location: str | None = None
    if args.wiki_root is not None:
        location = wiki_root_location("repair", store, args.wiki_root)
        if location is None:
            return 1
    if not args.apply:
        return store, location, None
    lock = _acquire_or_exit(store, args, cfg)  # the writes below run under it
    if isinstance(lock, int):
        return lock
    return store, location, lock


def cmd_repair(args: argparse.Namespace) -> int:
    """Run frontmatter repair pass(es).

    Exit codes:
        0 — clean run (zero changes needed, OR ``--apply`` succeeded
            with no errors).
        1 — errors encountered (read/write/parse failures).
        2 — dry-run found fixes (CI gate signal).
    """
    from athenaeum.repair import (
        RepairReport,
        migrate_legacy_source_slugs,
        repair_tag_indent,
        repair_trailing_prose,
        repair_value_quoting,
    )

    # athenaeum#3646: one store owns one wiki. Checked once, before every mode: a
    # --wiki-root needs the --knowledge-root it lives in.
    refused_wiki = _refuse_external_wiki_root(
        "repair",
        getattr(args, "wiki_root", None),
        getattr(args, "knowledge_root", None),
        requires_store=True,
    )
    if refused_wiki is not None:
        return refused_wiki
    from athenaeum.storage import load_config

    settings = load_config(_resolve_knowledge_root(args, attr="knowledge_root"))
    unusable = _refuse_unusable_config(settings)
    if unusable is not None:
        return unusable
    # Source-backfill (issue athenaeum#328) reads the scope-indexed auto-memory tree, not
    # the wiki, so it branches BEFORE the wiki_root resolution below.
    if getattr(args, "backfill_sources", False):
        return _cmd_repair_backfill_sources(args)

    # Bounce-fold (issue athenaeum#1006 / athenaeum#850) reads the contacts surface, not
    # the wiki, so it branches BEFORE the wiki_root resolution below too.
    if getattr(args, "bounce_fold", False):
        return _cmd_repair_bounce_fold(args)

    # Contact-record repair (issue athenaeum#2184) reads the contacts surface
    # plus the wiki's uids and merge records.
    if getattr(args, "contact_records", False):
        return _cmd_repair_contact_records(args)

    # Fold-target repair (issue athenaeum#2545) has its own report shape
    # (dangling/ambiguous, not RepairReport's files_scanned/files_changed),
    # so it branches BEFORE the generic wiki_root resolution's RepairReport
    # pipeline below, same as the other non-RepairReport modes above.
    if getattr(args, "fold_targets", False):
        return _cmd_repair_fold_targets(args)

    if (
        getattr(args, "tombstone_status", False)
        or getattr(args, "tombstone_pairs", False)
        or getattr(args, "stacked_frontmatter", False)
    ):
        return _cmd_repair_tombstones(args)

    # Issue athenaeum#309: --apply mutates wiki frontmatter and can race a concurrent
    # `run`, so it takes the run lock. A dry-run reads only — no lock.
    opened = _repair_wiki_store(args)
    if isinstance(opened, int):
        return opened
    store, location, lock = opened
    try:
        # The legacy-source-slugs pass uses a different report shape, so it
        # runs through a dedicated branch instead of the RepairReport pipeline.
        if args.legacy_source_slugs:
            return _cmd_repair_legacy_slugs(
                store,
                location=location,
                apply=args.apply,
                runner=migrate_legacy_source_slugs,
            )

        RepairFn = Callable[..., RepairReport]
        passes: list[tuple[str, RepairFn]]
        if args.all:
            passes = [
                ("tag-indent", repair_tag_indent),
                ("value-quoting", repair_value_quoting),
            ]
        elif getattr(args, "board_retellings", False):
            return _cmd_repair_board_retellings(store, args, location=location)
        elif getattr(args, "trailing_prose", False):
            passes = [("trailing-prose", repair_trailing_prose)]
        elif args.tag_indent:
            passes = [("tag-indent", repair_tag_indent)]
        else:  # args.value_quoting (mutex group guarantees one of the four)
            passes = [("value-quoting", repair_value_quoting)]

        total_changed = 0
        total_errors = 0
        mode = "APPLY" if args.apply else "DRY RUN"

        for name, func in passes:
            # `RepairFn = Callable[[Path, bool], RepairReport]` types its second
            # parameter positionally (plain `Callable[...]` aliases don't carry
            # keyword-argument names for mypy to match), so call positionally
            # here even though the underlying functions' `apply` param also
            # accepts the keyword form.
            report: RepairReport = func(store, args.apply, location=location)
            total_changed += report.files_changed
            total_errors += len(report.errors)
            print(f"=== repair {name} ({mode}) ===")
            print(f"  files_scanned: {report.files_scanned}")
            print(f"  files_changed: {report.files_changed}")
            print(f"  errors:        {len(report.errors)}")
            if report.changes and not args.apply:
                for path, summary in report.changes[:20]:
                    print(f"    {path.name}: {summary}")
                if len(report.changes) > 20:
                    print(f"    ... and {len(report.changes) - 20} more")
            for path, err in report.errors[:20]:
                print(f"  ERR {path.name}: {err}", file=sys.stderr)

        if total_errors > 0:
            return 1
        if not args.apply and total_changed > 0:
            return 2
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_board_retellings(
    store: StorageFacade, args: argparse.Namespace, *, location: str | None = None
) -> int:
    """Run the athenaeum#3539 board-retelling detector.

    Exit codes: 0 clean (or ``--flag-recompile --apply`` succeeded); 1 errors;
    2 a dry run found suspect pages (CI gate signal).
    """
    from athenaeum.repair import find_board_retellings

    report = find_board_retellings(
        store,
        location=location,
        min_sources=args.min_board_sources,
        marker=args.board_marker,
        flag_for_recompile=args.flag_recompile,
        apply=args.apply,
    )
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"=== repair board-retellings ({mode}) ===")
    print(f"  files_scanned:   {report.files_scanned}")
    print(f"  pages_listed:    {len(report.pages)}")
    print(f"  already_flagged: {report.already_flagged}")
    if args.flag_recompile:
        print(f"  flagged:         {report.flagged}")
    for path, uid, n, chars in report.pages[:20]:
        print(f"    {path.name}: {n} board sources, {chars} chars")
    if len(report.pages) > 20:
        print(f"    ... and {len(report.pages) - 20} more")
    for path, err in report.errors[:20]:
        print(f"  ERR {path.name}: {err}", file=sys.stderr)
    if report.errors:
        return 1
    if not args.apply and report.pages:
        return 2
    return 0


def _cmd_repair_backfill_sources(args: argparse.Namespace) -> int:
    """Run the athenaeum#328 source-backfill pass over the auto-memory tree.

    Exit codes:
        0 — clean run (zero upgrades, OR ``--apply`` succeeded with no errors).
        1 — errors encountered (read/parse/write/validation failures), or the
            auto-memory root was not found.
        2 — dry-run found memories that WOULD be upgraded (CI gate signal).
    """
    from athenaeum.owner_settings import resolve_owner_asserter
    from athenaeum.repair import backfill_sources
    from athenaeum.storage import load_config

    knowledge_root = _resolve_knowledge_root(args, attr="knowledge_root")
    if _wiki_root_refused(args, storage.facade_for(knowledge_root)):
        return 1
    auto_memory_root = knowledge_root / "raw" / "auto-memory"
    if not local.probe(auto_memory_root).is_dir:
        print(f"Auto-memory root not found: {auto_memory_root}", file=sys.stderr)
        return 1

    projects_root = (
        local.probe(args.projects_root.expanduser()).resolved if args.projects_root else None
    )
    cfg = load_config(knowledge_root)
    asserter = resolve_owner_asserter(cfg)

    if (
        not args.apply
        and projects_root is not None
        and projects_root.is_relative_to(knowledge_root)
    ):
        print(
            f"warning: --apply would refuse --projects-root {projects_root}: it is inside "
            "the knowledge root. Move the transcripts out of it, or omit --projects-root.",
            file=sys.stderr,
        )
    # --apply mutates frontmatter and can race a concurrent `run`, so it takes
    # the run lock (issue athenaeum#309). A dry-run reads only — no lock.
    lock: RunLock | int | None = None
    if args.apply:
        # athenaeum#3919: the apply writes under the root's open store, which refuses
        # a transcript inside its own folder, so name that before anything is read.
        if projects_root is not None and projects_root.is_relative_to(knowledge_root):
            print(
                f"error: `repair --backfill-sources --apply` --projects-root {projects_root} "
                f"is inside the knowledge root {knowledge_root}: transcripts cannot be read "
                "from inside the store. Move them out of it, or omit --projects-root.",
                file=sys.stderr,
            )
            return 1
        lock = _acquire_or_exit(facade_for(knowledge_root, cfg), args, cfg)
        if isinstance(lock, int):
            return lock
    try:
        report = backfill_sources(
            storage.dir_view(
                auto_memory_root,
                external_roots=[projects_root] if projects_root is not None else [],
            ),
            projects_root=projects_root,
            apply=args.apply,
            asserter=asserter,
            limit=args.limit,
            config=cfg,
        )
        mode = "APPLY" if args.apply else "DRY RUN"
        print(f"=== repair backfill-sources ({mode}) ===")
        print(f"  files_scanned:      {report.files_scanned}")
        print(f"  user-stated:        {report.user_stated}")
        print(f"  witnessed:          {report.witnessed}")
        print(f"  agent-observed:     {report.agent_observed}")
        print(f"  confirmed-inferred: {report.confirmed_inferred}")
        print(f"  skipped:            {len(report.skips)}")
        if report.changes and not args.apply:
            for path, summary in report.changes[:20]:
                print(f"    {path.name}: {summary}")
            if len(report.changes) > 20:
                print(f"    ... and {len(report.changes) - 20} more")
        for path, reason in report.skips[:20]:
            print(f"  SKIP {path.name}: {reason}", file=sys.stderr)
        for path, err in report.errors[:20]:
            print(f"  ERR {path.name}: {err}", file=sys.stderr)
        if report.resume_after:
            print(f"  resume_after:       {report.resume_after}")

        total_changed = (
            report.user_stated
            + report.witnessed
            + report.agent_observed
            + report.confirmed_inferred
        )
        if report.errors:
            return 1
        if not args.apply and total_changed > 0:
            return 2
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_bounce_fold(args: argparse.Namespace) -> int:
    """Run the athenaeum#850 bounce-fold pass over the contacts surface (issue athenaeum#1006).

    Exit codes (same contract as the other repair modes — see
    :func:`cmd_repair`):
        0 — clean run (zero orphaned pairs found, OR ``--apply`` succeeded
            with no errors).
        1 — errors encountered (read/write failures while folding).
        2 — dry-run found orphaned pairs that WOULD be folded (CI gate
            signal).
    """
    from athenaeum.pii import PII_ENTITY_CLASS, fold_orphaned_bounce_marks
    from athenaeum.storage import load_config, record_destination

    knowledge_root = _resolve_knowledge_root(args, attr="knowledge_root")
    if _wiki_root_refused(args, storage.facade_for(knowledge_root)):
        return 1
    cfg = load_config(knowledge_root)
    # athenaeum#3170: refuse undeclared vault data before writing a record.
    from athenaeum.vault_declaration import refuse_if_undeclared

    refused = refuse_if_undeclared(cfg, storage.facade_for(knowledge_root))
    if refused is not None:
        return refused
    # An explicit --contacts-root is a path; the default is the place the store issues.
    contacts_where = (
        local.probe(args.contacts_root.expanduser()).resolved
        if args.contacts_root
        else record_destination(
            storage.facade_for(knowledge_root), cfg, page_type=PII_ENTITY_CLASS
        )
    )
    contacts_root = contacts_where if isinstance(contacts_where, Path) else contacts_where.root
    if not local.probe(contacts_root).is_dir:
        print(f"Contacts root not found: {contacts_root}", file=sys.stderr)
        return 1

    # --apply mutates the contacts surface and can race a concurrent `run`,
    # so it takes the run lock (issue athenaeum#309), same as the other
    # write-capable repair modes. A dry-run reads only — no lock.
    lock: RunLock | int | None = None
    if args.apply:
        # athenaeum#3919: the lock takes the store the writes below run under.
        lock = _acquire_or_exit(facade_for(knowledge_root, cfg), args, cfg)
        if isinstance(lock, int):
            return lock
    try:
        mode = "APPLY" if args.apply else "DRY RUN"
        try:
            report = fold_orphaned_bounce_marks(contacts_where, dry_run=not args.apply)
        except Exception as exc:  # noqa: BLE001 — surface a clean CLI error
            print(f"ERR bounce-fold ({type(exc).__name__}): {exc}", file=sys.stderr)
            return 1

        pairs_found = report.count
        folded = pairs_found if args.apply else 0
        residual = pairs_found - folded

        print(f"=== repair bounce-fold ({mode}) ===")
        print(f"  pairs_found: {pairs_found}")
        print(f"  folded:      {folded}")
        print(f"  residual:    {residual}")
        if report.folded and not args.apply:
            for pair in report.folded[:20]:
                print(f"    {pair.bounce_record.name} -> {pair.person_record.name}")
            if len(report.folded) > 20:
                print(f"    ... and {len(report.folded) - 20} more")

        if not args.apply and pairs_found > 0:
            return 2
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_fold_targets(args: argparse.Namespace) -> int:
    """Run the athenaeum#2545 dangling-fold-target repair pass over the wiki.

    Exit codes (same contract as the other repair modes — see
    :func:`cmd_repair`):
        0 — clean run (zero dangling targets found, OR ``--apply`` succeeded
            with no errors).
        1 — errors encountered (read/write failures).
        2 — dry-run found dangling targets that WOULD be rewritten (CI gate
            signal).
    """
    from athenaeum.fold_target_repair import repair_dangling_fold_targets


    # --apply rewrites tombstone frontmatter and can race a concurrent
    # `run`, so it takes the run lock (issue athenaeum#309), same as the
    # other write-capable repair modes. A dry-run reads only — no lock.
    # athenaeum#3919: as in ``cmd_repair``, the lock and the pass take the root's store.
    opened = _repair_wiki_store(args)
    if isinstance(opened, int):
        return opened
    store, location, lock = opened
    try:
        mode = "APPLY" if args.apply else "DRY RUN"
        report = repair_dangling_fold_targets(store, apply=args.apply, location=location)

        print(f"=== repair fold-targets ({mode}) ===")
        print(f"  pages_scanned: {report.pages_scanned}")
        print(f"  dangling:      {report.dangling}")
        print(f"  repaired:      {report.repaired if args.apply else 0}")
        print(f"  ambiguous:     {len(report.ambiguous)}")
        print(f"  ledger_slugs:  {report.ledger_records_updated}")
        if report.changes and not args.apply:
            for path, old, new in report.changes[:20]:
                print(f"    {path.name}: {old!r} -> {new!r}")
            if len(report.changes) > 20:
                print(f"    ... and {len(report.changes) - 20} more")
        for name, folded_into, candidate_names in report.ambiguous[:20]:
            print(
                f"  AMBIGUOUS {name}: folded_into={folded_into!r} "
                f"({len(candidate_names)} live candidates)",
                file=sys.stderr,
            )
        if len(report.ambiguous) > 20:
            print(f"  ... and {len(report.ambiguous) - 20} more", file=sys.stderr)
        for path, err in report.errors[:20]:
            print(f"  ERR {path.name}: {err}", file=sys.stderr)

        if report.errors:
            return 1
        if not args.apply and report.changes:
            return 2
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_tombstones(args: argparse.Namespace) -> int:
    """Run the athenaeum#3541 tombstone repairs (``--tombstone-status`` / ``--tombstone-pairs``).

    Exit codes: 0 clean (or ``--apply`` succeeded), 1 errors, 2 dry-run found
    work it WOULD do.
    """
    from athenaeum.tombstone_repair import (
        repair_tombstone_pairs,
        repair_tombstone_status,
    )

    # athenaeum#3919: as in ``cmd_repair``, the lock and the pass take the root's store.
    opened = _repair_wiki_store(args)
    if isinstance(opened, int):
        return opened
    store, location, lock = opened
    try:
        mode = "APPLY" if args.apply else "DRY RUN"
        if getattr(args, "stacked_frontmatter", False):
            report = repair_tombstone_status(
                store, apply=args.apply, stacked=True, location=location
            )
            print(f"=== repair stacked-frontmatter ({mode}) ===")
            print(f"  pages_scanned: {report.pages_scanned}")
            verb = "merged" if args.apply else "would_merge"
            print(f"  {verb}: {len(report.unstacked)}")
            print(f"  unresolved:    {len(report.unresolved)} (reported)")
            for name in report.unstacked[:20]:
                print(f"    {name}")
            for reason, files in report.unresolved:
                print(f"  UNRESOLVED: {', '.join(files)}: {reason}", file=sys.stderr)
        elif getattr(args, "tombstone_status", False):
            report = repair_tombstone_status(store, apply=args.apply, location=location)
            print(f"=== repair tombstone-status ({mode}) ===")
            print(f"  pages_scanned: {report.pages_scanned}")
            verb = "restored" if args.apply else "would_restore"
            print(f"  {verb}: {len(report.status_changes)}")
            for name, old in report.status_changes[:20]:
                print(f"    {name}: status {old!r} -> 'folded'")
        else:
            report = repair_tombstone_pairs(store, apply=args.apply, location=location)
            print(f"=== repair tombstone-pairs ({mode}) ===")
            print(f"  pages_scanned: {report.pages_scanned}")
            print(f"  {'removed' if args.apply else 'would_remove'}: {len(report.removed)}")
            verb2 = "repointed" if args.apply else "would_repoint"
            print(f"  {verb2}: {len(report.repointed)}")
            print(f"  live_pairs:    {len(report.live_pairs)} (reported, never removed)")
            print(f"  unresolved:    {len(report.unresolved)} (reported, never removed)")
            print(f"  ledger_slugs:  {report.ledger_records_updated}")
            for dup, kept in report.removed[:20]:
                print(f"    {dup} -> keep {kept}")
            for files in report.live_pairs[:20]:
                print(f"  LIVE PAIR: {', '.join(files)}", file=sys.stderr)
            for uid, files in report.unresolved[:20]:
                print(f"  UNRESOLVED {uid}: {', '.join(files)}", file=sys.stderr)
        for name, err in report.errors[:20]:
            print(f"  ERR {name}: {err}", file=sys.stderr)
        if report.errors:
            return 1
        if getattr(args, "stacked_frontmatter", False) and report.unresolved:
            return 1 if args.apply else 2
        if not args.apply and report.actionable:
            return 2
        return 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_contact_records(args: argparse.Namespace) -> int:
    """Run the absorbed-uid / duplicate contact-record repair (issue athenaeum#2184).

    Prints counts only — never a filename or a value, because contact
    record filenames carry person slugs. The one exception (issue
    athenaeum#2217): page-less uids are ALSO listed by bare uid, since an
    operator deciding whether to pass ``--retire-pageless`` needs to know
    which uids that would touch, and a bare uid carries no person slug.
    Never rebuilds the recall index: the excluded surface is not in it.

    Exit codes (same contract as the other repair modes):
        0 — nothing actionable, OR ``--apply`` succeeded with no errors.
        1 — errors encountered.
        2 — dry-run found records it WOULD fold or retire.
    """
    from athenaeum.contact_record_fold import resolve_contacts_destination
    from athenaeum.contact_record_repair import (
        apply_contact_record_repair,
        plan_contact_record_repair,
    )
    from athenaeum.storage import load_config

    knowledge_root = _resolve_knowledge_root(args, attr="knowledge_root")
    if _wiki_root_refused(args, storage.facade_for(knowledge_root)):
        return 1
    cfg = load_config(knowledge_root)
    # athenaeum#3170: refuse undeclared vault data before writing a record.
    from athenaeum.vault_declaration import refuse_if_undeclared

    knowledge_store = storage.facade_for(knowledge_root)
    refused = refuse_if_undeclared(cfg, knowledge_store)
    if refused is not None:
        return refused
    # An explicit --contacts-root is a path; the default is the place the store issues.
    contacts_where = (
        local.probe(args.contacts_root.expanduser()).resolved
        if args.contacts_root
        else resolve_contacts_destination(knowledge_store, cfg)
    )
    if contacts_where is None:
        print(
            "The `pii` class is not mapped to an excluded surface "
            "(storage.mapping.pii); there is no contacts surface to repair. "
            "Pass --contacts-root to name one explicitly.",
            file=sys.stderr,
        )
        return 1
    contacts_root = contacts_where if isinstance(contacts_where, Path) else contacts_where.root
    if local.probe(contacts_root).resolved == local.probe(knowledge_root / "wiki").resolved:
        print("Refusing: the contacts root is the wiki root.", file=sys.stderr)
        return 1
    if not local.probe(contacts_root).is_dir:
        print(f"Contacts root not found: {contacts_root}", file=sys.stderr)
        return 1

    # --apply renames and rewrites records on the contacts surface and can
    # race a concurrent `run`, so it takes the run lock (issue athenaeum#309).
    # A dry-run reads only — no lock.
    # athenaeum#3919: the lock, the plan and the writes take the root's store.
    lock: RunLock | int | None = None
    store: StorageFacade = facade_for(knowledge_root, cfg)
    if args.apply:
        lock = _acquire_or_exit(store, args, cfg)
        if isinstance(lock, int):
            return lock
    try:
        mode = "APPLY" if args.apply else "DRY RUN"
        try:
            plan = plan_contact_record_repair(store, contacts_root)
        except Exception as exc:  # noqa: BLE001 — surface a clean CLI error
            print(f"ERR contact-records ({type(exc).__name__}): {exc}", file=sys.stderr)
            return 1

        print(f"=== repair contact-records ({mode}) ===")
        for key, value in plan.counts().items():
            print(f"  {key}: {value}")
        if plan.pageless_records:
            print("  PAGELESS UIDS (no live page, no merge record):")
            for uid, _paths in plan.pageless_records[:20]:
                print(f"    {uid}")
            if len(plan.pageless_records) > 20:
                print(f"    ... and {len(plan.pageless_records) - 20} more")
        if not args.apply:
            return 2 if plan.actionable else 0

        result = apply_contact_record_repair(
            plan, contacts_where, retire_pageless=getattr(args, "retire_pageless", False)
        )
        print(f"  duplicates_retired: {result.duplicates_retired}")
        print(f"  divergent_duplicates_folded: {result.duplicates_folded.copies_folded}")
        print(f"  divergent_values_added: {sum(result.duplicates_folded.values_added.values())}")
        print(f"  divergent_facts_carried: {result.duplicates_folded.facts_carried}")
        print(
            "  divergent_classifications_reconciled: "
            f"{result.duplicates_folded.classifications_reconciled}"
        )
        print(f"  absorbed_records_folded: {result.fold.records_folded}")
        print(f"  absorbed_values_added: {result.fold.values_added_total}")
        print(f"  canonical_records_minted: {result.fold.canonical_records_minted}")
        print(f"  orphan_fact_entries_pruned: {result.orphan_fact_entries_pruned}")
        print(f"  pageless_retired: {result.pageless_retired.records_retired}")
        print(f"  errors: {len(result.errors)}")
        for err in result.errors[:20]:
            print(f"  ERR {err}", file=sys.stderr)
        return 1 if result.errors else 0
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()


def _cmd_repair_legacy_slugs(
    store: StorageFacade,
    *,
    apply: bool,
    runner: Callable[..., Any],
    location: str | None = None,
) -> int:
    """Run the legacy bare-slug ``source:`` migration (issue athenaeum#97).

    Exit codes:
        0 — clean run (zero candidates found, OR ``--apply`` succeeded
            with no validation failures and no errors).
        1 — errors encountered (read/write/validation failures), OR
            unknown bare-slug values seen (migration ABORTED per
            design-lock §5.2).
        2 — dry-run found candidates that WOULD be migrated.
    """
    report = runner(store, apply=apply, location=location)
    mode = "APPLY" if apply else "DRY RUN"
    print(f"=== repair legacy-source-slugs ({mode}) ===")
    print(f"  files_scanned: {report.files_scanned}")

    if report.unknown_slugs:
        # ABORT path. No rewrites were attempted. Report all unknown
        # slugs and the first 10 file paths so a human can decide whether
        # to update LEGACY_SLUG_MAP (a design-doc revision, not an
        # in-script change).
        print("  ABORTED: unknown bare-slug values found", file=sys.stderr)
        for slug, count in sorted(report.unknown_slugs.items()):
            print(f"    {slug}: {count} wikis", file=sys.stderr)
        print("  first 10 affected files:", file=sys.stderr)
        for path, slug in report.unknown_slug_files:
            print(f"    {path.name} ({slug})", file=sys.stderr)
        return 1

    if apply:
        print(f"  rewrites_applied:        {report.rewrites_applied}")
        print(f"  skipped_validation_fail: {report.skipped_validation_fail}")
    else:
        print(f"  would_rewrite:           {report.would_rewrite}")
    for slug, count in sorted(report.per_slug_counts.items()):
        typed = _legacy_slug_map_lookup(slug)
        print(f"    {slug} -> {typed}: {count} wikis")

    for path, err in report.errors[:20]:
        print(f"  ERR {path.name}: {err}", file=sys.stderr)

    if report.errors:
        return 1
    if not apply and report.would_rewrite > 0:
        return 2
    return 0


def _legacy_slug_map_lookup(slug: str) -> str:
    """Look up a slug in :data:`athenaeum.repair.LEGACY_SLUG_MAP` for output.

    Helper to keep the import surface inside ``_cmd_repair_legacy_slugs``
    minimal. Returns the raw slug if not present (defensive — should never
    happen because the runner already filtered unknowns).
    """
    from athenaeum.repair import LEGACY_SLUG_MAP

    return LEGACY_SLUG_MAP.get(slug, slug)
