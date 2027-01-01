# SPDX-License-Identifier: Apache-2.0
"""``athenaeum retire`` — retire any information by uid, in whichever store holds it.

Issue athenaeum#3151 widened the former ``retire-pages`` command (issue
athenaeum#1625, wiki pages only) to every store a uid can live in: wiki pages,
contact records and off-corpus records, each checked against the caller's
rights in that store. The ``retire-pages`` alias is removed (athenaeum#3378);
``cli.py`` answers it with a message naming ``athenaeum retire``.

Same CLI shape as before: dry-run default, ``--apply`` retires. See
:mod:`athenaeum.retire_targets` for resolution, access and the per-store
mechanics, and :mod:`athenaeum.retire_pages` for the page path it reuses.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import pii, storage
from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    rebuild_recall_index,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import facade_for, local

if TYPE_CHECKING:
    from athenaeum.contact_records_left import ContactPlace, ContactTie
    from athenaeum.retire_targets import RetirePlan
    from athenaeum.storage import StorageFacade

#: Recovery is git-only (issue athenaeum#1625 Plan step 7): no tombstone, no
#: second store. Named here once and reused in both the ``--apply`` help
#: text and the post-commit success message so the two can never drift.
_RECOVERY_HINT = (
    "a retired page's or contact record's content lives in the "
    "provenance-snapshot commit (HEAD~1 immediately after that store's archive "
    "commit) — run `git show <that-commit-sha>:<path>` to recover it, or `git "
    "log --diff-filter=D -- <path>` first if you need to find the commit."
)

#: The same for a store that keeps no git history (athenaeum#4570).
_NO_GIT_HINT = (
    "this store has no git history. What was removed has a copy in the cache until the undo "
    "window ends (librarian.undo_window_days); after it, look in your backup or the version "
    "history of your sync service."
)

#: The off-corpus store is outside git on purpose (a delete there is a true
#: erasure), so it has no snapshot and no recovery.
_OFF_CORPUS_HINT = (
    "an off-corpus record is erased, not archived: that store keeps no "
    "history, so it cannot be recovered."
)


def add_retire_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``retire``."""
    help_text = (
        "Retire information by uid, in whichever store holds it: a wiki "
        "page, a contact record or an off-corpus record. Only what the caller "
        "can access is retired: a uid on "
        "a store the caller cannot read reads as unknown, and one on a store "
        "the caller cannot write is refused by name. Default is dry-run; "
        "--apply takes a provenance snapshot commit, removes, reindexes and "
        "records --reason. Unknown, ambiguous or refused uids abort the whole "
        f"run before any write. Recovery is git-only: {_RECOVERY_HINT} "
        f"{_OFF_CORPUS_HINT} For wiki pages only, `--mode tombstone` retires "
        "reversibly instead (file and history kept, fold tombstones carried, "
        "undone by `--restore`), and a page may be named by filename stem. "
        "It names the contact files of the person that stay: a page's contact "
        "records are only renamed to `.retired`. While a private folder that held "
        "contact details is away, a person's page is refused unless --force-retire is given."
    )
    parser = subparsers.add_parser("retire", help=help_text)
    select = parser.add_mutually_exclusive_group(required=True)
    select.add_argument(
        "--uids",
        nargs="+",
        metavar="FILE|UID",
        help="Either a single path to a file listing one uid per line "
        "(blank lines and lines starting with '#' are ignored), or one or "
        "more literal uids. A bare uid resolves to whichever store holds it; "
        "a uid naming a wiki page retires that page and its contact records. "
        "Prefix a uid to pin the store: page:<uid>, contact:<uid>, "
        "off-corpus:<uid> (contact:<uid> is how to name the contact records "
        "of a uid whose page is live; with --force-retire also those that a merge, a "
        "repair or an earlier retirement put away as `.retired`). An unknown, ambiguous "
        "or refused uid aborts the whole run before any write.",
    )
    select.add_argument(
        "--pageless",
        action="store_true",
        help="Select every contact record `athenaeum contact-surface-lint` "
        "reports as page-less (no live page and no merge record). Prints, "
        "per uid, the record count, each value masked, whether the value "
        "also lives on a live record, and the commit that added the record; "
        "--apply retires the selection.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Retire the selection. Pages: a two-commit pair (provenance "
        "snapshot, then git rm + wiki index rebuild + pending-merge "
        "withdrawal), the pages' contact records settled, then the recall "
        "index rebuilt. Contact records: a two-commit pair, then the "
        "persisted contact-record index updated. Off-corpus records: erased "
        "with both index shards. Without this flag the command is a dry-run. "
        f"Recovery is git-only: {_RECOVERY_HINT} {_OFF_CORPUS_HINT}",
    )
    parser.add_argument(
        "--reason",
        default=None,
        help="Why this information is being retired (required unless "
        "--restore). Recorded verbatim in "
        "the archive commit messages, every withdrawn pending-merge "
        "proposal's archive note, and the off-corpus retirement ledger "
        "(--apply only). In --mode tombstone it is also stamped on each page "
        "as `retired_reason`.",
    )
    parser.add_argument(
        "--mode",
        choices=["archive", "tombstone"],
        default="archive",
        help="archive (default): git rm, recovery is git-only. tombstone: reversible retirement of "
        "wiki pages, for a page family that is out of scope. Keeps each file (`status: "
        "retired`, `retired_reason`, `retired_at`, and the prior status/embedded lines for an "
        "exact restore), carries every page folded into a named page, drops them from recall "
        "and from the comparator, and withdraws pending merges and coordinate/question items "
        "that name them. Each --uids entry may be a uid or a filename stem (`my-page` or "
        "`my-page.md`). Undo with --restore.",
    )
    parser.add_argument(
        "--restore",
        action="store_true",
        help="Bring pages retired with --mode tombstone back byte for byte "
        "(named by uid or filename stem; a named fold canonical restores the "
        "pages carried with it). Dry-run unless --apply. Withdrawn pending "
        "merges and items are not re-raised; the next compile raises them "
        "afresh if they still apply.",
    )
    parser.add_argument(
        "--force-retire",
        action="store_true",
        help="Override a retirement guard: retire pages a relevance-policy `always` rule protects, "
        "the contact records of a uid whose page is live (they would otherwise be its only "
        "contact records), or a page whose contact records are in a private folder that is "
        "away. The override is recorded in the archive commit message, and a "
        "policy override also in wiki/_relevance_policy_audit.jsonl.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for the recall index rebuild, the persisted "
        "contact-record index and the off-corpus index shards "
        "(default: ~/.cache/athenaeum). --apply only.",
    )
    parser.add_argument(
        "--backend",
        choices=["fts5", "vector"],
        default=None,
        help="Override the recall index backend for the rebuild "
        "(default: read from athenaeum.yaml). --apply only.",
    )
    _add_lock_args(parser)
    parser.set_defaults(func=cmd_retire)


def _read_uids(tokens: list[str]) -> list[str]:
    """Resolve ``--uids``' ``FILE|UID...`` shape to a flat uid list.

    A single token that names an existing file is read as one uid per
    line (blank lines and ``#``-comments dropped); any other shape (one or
    several tokens that are not, singly, an existing file) is treated as
    literal uids directly.
    """
    if len(tokens) == 1 and local.probe(Path(tokens[0])).is_file:
        lines = local.export(Path(tokens[0])).read().decode("utf-8").splitlines()
        return [
            stripped
            for line in lines
            if (stripped := line.strip()) and not stripped.startswith("#")
        ]
    return list(tokens)


def cmd_retire(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum retire``.

    Exit codes (mirroring ``decay-sweep``):
        0 - clean run (nothing selected, OR ``--apply`` succeeded with no
            errors).
        1 - errors encountered (unknown/ambiguous/refused uid, apply without
            git, withdrawal/rebuild failure, ...).
        2 - dry-run found information that WOULD be retired (CI / sign-off
            signal).
    """
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.retire_targets import (
        STORE_CONTACT,
        STORE_OFF_CORPUS,
        STORE_PAGE,
        apply_plan,
        contact_ties,
        plan_pageless_retirement,
        plan_retirement,
        preview_pages,
    )
    from athenaeum.storage import load_config

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    cfg = load_config(knowledge_root)
    if args.restore or args.mode == "tombstone":
        if args.pageless:
            print("--pageless cannot be combined with --mode tombstone/--restore", file=sys.stderr)
            return 1
        return _cmd_retire_reversible(args, storage.facade_for(knowledge_root), cfg)
    if not args.reason:
        print("--reason is required", file=sys.stderr)
        return 1
    try:
        if args.pageless:
            plan = plan_pageless_retirement(storage.facade_for(knowledge_root), cfg)
        else:
            plan = plan_retirement(
                storage.facade_for(knowledge_root),
                _read_uids(args.uids),
                cfg,
                force=args.force_retire,
                cache_dir=local.probe(resolve_cache_dir(args.cache_dir)).resolved,
            )
    except storage.AccessDenied:
        raise
    except PermissionError as exc:
        what = f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
        print(f"  ERR cannot look for what is there; nothing retired: {what}", file=sys.stderr)
        return 1

    if plan.blocked:
        # Nothing has been written: planning is read-only (issue athenaeum#1625
        # AC, extended to every store by athenaeum#3151).
        for msg in plan.errors:
            print(f"  ERR {msg}", file=sys.stderr)
        for err in plan.unresolved:
            print(f"  ERR {err}", file=sys.stderr)
        for refusal in plan.refused:
            print(f"  ERR {refusal}", file=sys.stderr)
        if plan.refused:
            print(
                "  nothing retired: a run retires everything it names or nothing.",
                file=sys.stderr,
            )
        return 1

    if not plan.targets:
        print("Nothing selected - nothing to retire.")
        return 0

    pages = plan.of_store(STORE_PAGE)
    contacts = plan.of_store(STORE_CONTACT)
    off = plan.of_store(STORE_OFF_CORPUS)
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"=== retire ({mode}) ===")
    print(f"  reason: {args.reason}")
    if pages:
        print(f"  pages: {len(pages)}")
        for t in pages:
            note = ""
            if t.cascade_records:
                note = f"  (+{t.cascade_records} contact record(s) settled with it)"
            print(f"    {t.uid}: {t.paths[0].name}{note}")
    if contacts:
        print(f"  contact records: {sum(len(t.paths) for t in contacts)}")
        summaries = {s.uid: s for s in plan.pageless}
        for t in contacts:
            print(f"    {t.uid}: {len(t.paths)} record(s)")
            for path in [path for path in t.put_away if path in t.paths]:
                print(f"      {path.name}")
            summary = summaries.get(t.uid)
            if summary is not None:
                print(f"      values: {len(summary.masked_values)}")
                for masked, live in zip(summary.masked_values, summary.on_live_record):
                    where = "also on a live record" if live else "on no live record"
                    print(f"        {masked} ({where})")
                print(f"      origin commit: {summary.origin_commit or 'unknown'}")
    if any(path in t.paths for t in contacts for path in t.put_away):
        print(
            "  note: `decisions unfold` cannot take a merge back whose .retired contact record is "
            "removed"
        )
    if any(t.took_in for t in contacts):
        print(
            "  note: other contact records were folded into one that goes; `decisions unfold` "
            "cannot take those merges back without it"
        )
    if off:
        print(f"  off-corpus records: {len(off)}")
        for t in off:
            print(f"    {t.uid}")
        print(f"  note: {_OFF_CORPUS_HINT}")

    if pages:
        preview = preview_pages(storage.facade_for(knowledge_root), plan)
        if preview.withdrawn_merges:
            print("\n  PENDING MERGES TO WITHDRAW:")
            for w in preview.withdrawn_merges:
                print(f"    {w.merge_target_name}: {w.reason}")
        if preview.index_lines_removed:
            print("\n  INDEX ENTRIES TO REMOVE:")
            for name in preview.index_lines_removed:
                print(f"    {name}")

    named = {t.uid: t.paths[0] if t.store == STORE_PAGE else None for t in pages + contacts}
    people = contact_ties(wiki_root, named, cfg)
    if not args.apply:
        _print_what_stays(
            storage.facade_for(knowledge_root), people, cfg, args, plan=plan, places=plan.places
        )
        return 2

    # --apply (mutating): acquire the single-machine run lock (issue athenaeum#309).
    lock = _acquire_or_exit(storage.facade_for(knowledge_root), args, cfg)
    if isinstance(lock, int):
        return lock
    # athenaeum#3858: the page, contact-record and ledger writes of the retirement run
    # under the store of the knowledge root. The cascade itself is unchanged (operator
    # ruling on athenaeum#3858).
    store = facade_for(knowledge_root, cfg)
    try:
        cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved
        report = apply_plan(
            store,
            plan,
            reason=args.reason,
            cache_dir=cache_dir,
            config=cfg,
            force=args.force_retire,
        )
        for apply_err in report.errors:
            print(f"  ERR {apply_err}", file=sys.stderr)
        pages_done = bool(report.pages and report.pages.committed)
        has_git = storage.has_repository(knowledge_root)
        done = "; committed." if has_git else "."
        if pages_done:
            print(f"\n  retired {len(pages)} page(s){done}")
            rebuild_recall_index(storage.facade_for(knowledge_root), cfg, args)
        if report.contact_records_retired:
            print(f"  retired {report.contact_records_retired} contact record(s){done}")
        if report.off_corpus_erased:
            print(f"  erased {report.off_corpus_erased} off-corpus record(s).")
        if pages_done or report.contact_records_retired:
            print(f"  Recovery: {_RECOVERY_HINT if has_git else _NO_GIT_HINT}")
        _print_what_stays(store, people, cfg, args, places=plan.places)
        if report.errors:
            return 1
        if not (pages_done or report.contact_records_retired or report.off_corpus_erased):
            print("\n  nothing retired.")
        return 0
    finally:
        lock.release()


def _print_what_stays(
    store: StorageFacade,
    people: dict[str, ContactTie],
    cfg: dict[str, Any],
    args: argparse.Namespace,
    *,
    plan: RetirePlan | None = None,
    places: list[ContactPlace] | None = None,
) -> None:
    """Name the contact files of *people* that stay (athenaeum#4570): with *plan*, after it.
    *places*: the private folders, when they were looked at before."""
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.retire_targets import contact_places, what_stays

    cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved
    try:
        if places is None:
            home = local.probe(args.path.expanduser()).resolved
            places = contact_places(store, cfg, home=home, cache_dir=cache_dir)
        left = what_stays(people, cfg, places, cache_dir=cache_dir, plan=plan)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        # Told after the fact: it must not change how the command ends.
        print(f"\n  the contact files that stay could not be listed ({type(exc).__name__})")
        return
    if never := dict.fromkeys(str(root) for one in left for root in one.never_made):
        print(
            f"\n  contact details: no folder {', '.join(never)}, or nothing in it. If you had one, "
            "for example on another disk, bring it back first: contact records in it would stay "
            "and are not listed here."
        )
    left = [one for one in left if one]
    if not left:
        return
    print("\n  contact files that stay:" if plan is None else "\n  contact files that would stay:")
    for one in left:
        print(f"    {one.uid}:")
        for why in one.unknown:
            print(f"      not known: {why}")
        for name in one.files:
            print(f"      {name}")
        for name, other in one.with_others:
            print(f"      {name} (the record of {other}, which took values of this person over)")
        if one.copies:
            end = f"the last one goes with the first run after {one.copies_until}"
            print(f"      at least {one.copies} undo copies in the cache; {end}")
        for name in one.unread:
            print(f"      {name} (cannot be read, and may be theirs)")
    if any(name.endswith(pii.RETIRED_RECORD_SUFFIX) for one in left for name in one.files):
        print(
            "  A .retired file has no end date. On a git store `athenaeum retire --uids "
            "contact:<uid> --force-retire --reason <why> --apply` removes it from the folder and "
            "keeps it in the history; "
            "elsewhere delete it by hand."
        )


def _cmd_retire_reversible(
    args: argparse.Namespace,
    store: StorageFacade,
    cfg: dict[str, Any],
) -> int:
    """``--mode tombstone`` / ``--restore`` (athenaeum#3560). Same exit codes as above."""
    knowledge_path = store.directory()
    from athenaeum.retire_targets import contact_ties
    from athenaeum.retire_tombstone import (
        apply_restore,
        apply_tombstone_retirement,
        plan_restore,
        plan_tombstone_retirement,
    )
    from athenaeum.wiki_index import rebuild_index

    restoring = bool(args.restore)
    if not restoring and not args.reason:
        print("--reason is required", file=sys.stderr)
        return 1
    if args.uids is None:
        print("--uids is required with --mode tombstone/--restore", file=sys.stderr)
        return 1
    tokens = _read_uids(args.uids)
    if restoring:
        plan = plan_restore(store, tokens)
    else:
        plan = plan_tombstone_retirement(store, tokens, cfg, force=args.force_retire)
    for msg in (*plan.errors, *plan.refused):
        print(f"  ERR {msg}", file=sys.stderr)
    if plan.blocked:
        print("  nothing changed: a run covers everything it names or nothing.", file=sys.stderr)
        return 1
    verb = "restore" if restoring else "retire (tombstone)"
    print(f"=== {verb} ({'APPLY' if args.apply else 'DRY RUN'}) ===")
    if not restoring:
        print(f"  reason: {args.reason}")
    for name in plan.already:
        print(f"  skip {name}: already {'live' if restoring else 'retired'}")
    if not plan.entries:
        print("Nothing selected - nothing to do.")
        return 0
    named = [e for e in plan.entries if e.carried_with is None]
    carried = [e for e in plan.entries if e.carried_with is not None]
    print(f"  pages: {len(named)}")
    for e in named:
        print(f"    {e.uid or '(no uid)'}: {e.path.name}")
    if carried:
        print(f"  carried tombstones: {len(carried)}")
        for e in carried:
            print(f"    {e.path.name}  (folded into {e.carried_with})")
    if not restoring:
        if plan.withdrawn_merges:
            print("\n  PENDING MERGES TO WITHDRAW:")
            for w in plan.withdrawn_merges:
                print(f"    {w.merge_target_name}: {w.reason}")
        if plan.withdrawn_items:
            print("\n  PENDING QUESTION/COORDINATE ITEMS TO WITHDRAW:")
            for line in plan.withdrawn_items:
                print(f"    {line}")
        if plan.left_items:
            print("\n  LEFT PENDING (still name live pages):")
            for line in plan.left_items:
                print(f"    {line}")
    by_uid = {e.uid: e.path for e in plan.entries if e.uid}
    people = contact_ties(knowledge_path / "wiki", by_uid, cfg)
    if not args.apply:
        if not restoring:
            _print_what_stays(store, people, cfg, args)
        return 2
    lock = _acquire_or_exit(store, args, cfg)
    if isinstance(lock, int):
        return lock
    writer = facade_for(knowledge_path)  # athenaeum#3858: the tombstone and restore writes
    try:
        if restoring:
            report = apply_restore(writer, plan, index_rebuilder=rebuild_index)
        else:
            report = apply_tombstone_retirement(
                writer,
                plan,
                reason=args.reason,
                config=cfg,
                index_rebuilder=rebuild_index,
            )
        for err in report.errors:
            print(f"  ERR {err}", file=sys.stderr)
        if report.changed:
            done = "restored" if restoring else "retired"
            tail = "; committed." if report.committed else "."
            print(f"\n  {done} {len(report.changed)} page(s){tail}")
            if not restoring:
                print(
                    f"  withdrew {len(report.withdrawn_merges)} pending merge(s), "
                    f"{len(report.withdrawn_items)} question/coordinate item(s)."
                )
                print("  Undo: `athenaeum retire --restore --uids <uid-or-stem> ... --apply`.")
                _print_what_stays(store, people, cfg, args)
            rebuild_recall_index(store, cfg, args)
        return 1 if report.errors else 0
    finally:
        lock.release()
