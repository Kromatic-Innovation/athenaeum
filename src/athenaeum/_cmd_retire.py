# SPDX-License-Identifier: Apache-2.0
"""``athenaeum retire`` — retire any information by uid, in whichever store holds it.

Issue athenaeum#3151 widened ``athenaeum retire-pages`` (issue athenaeum#1625,
wiki pages only) to every store a uid can live in: wiki pages, contact
records and off-corpus records, each checked against the caller's rights in
that store. ``retire-pages`` stays registered as an alias for one release and
is then removed.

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
from typing import Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    rebuild_recall_index,
)
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import local

#: Recovery is git-only (issue athenaeum#1625 Plan step 7): no tombstone, no
#: second store. Named here once and reused in both the ``--apply`` help
#: text and the post-commit success message so the two can never drift.
_RECOVERY_HINT = (
    "a retired page's or contact record's content lives in the "
    "provenance-snapshot commit (HEAD~1 immediately after that store's archive "
    "commit) — run `git show <that-commit-sha>:<path>` to recover it, or `git "
    "log --diff-filter=D -- <path>` first if you need to find the commit."
)

#: The off-corpus store is outside git on purpose (a delete there is a true
#: erasure), so it has no snapshot and no recovery.
_OFF_CORPUS_HINT = (
    "an off-corpus record is erased, not archived: that store keeps no "
    "history, so it cannot be recovered."
)

_DEPRECATED_ALIAS = "retire-pages"


def add_retire_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``retire`` and its one-release alias ``retire-pages``."""
    for name in ("retire", _DEPRECATED_ALIAS):
        _add_one(subparsers, name)


def _add_one(subparsers: argparse._SubParsersAction, name: str) -> None:
    if name == _DEPRECATED_ALIAS:
        # Alias help is short and leads with the deprecation; the full
        # description lives on `athenaeum retire`.
        help_text = (
            "Deprecated alias of `athenaeum retire`, will be removed in a "
            "future minor release. Takes the "
            "same flags; see `athenaeum retire` for what it does."
        )
    else:
        help_text = (
            "Retire information by uid, in whichever store holds it: a wiki "
            "page, a contact record or an off-corpus record (issues athenaeum#1625, "
            "athenaeum#3151). Only what the caller can access is retired: a uid on "
            "a store the caller cannot read reads as unknown, and one on a store "
            "the caller cannot write is refused by name. Default is dry-run; "
            "--apply takes a provenance snapshot commit, removes, reindexes and "
            "records --reason. Unknown, ambiguous or refused uids abort the whole "
            f"run before any write. Recovery is git-only: {_RECOVERY_HINT} "
            f"{_OFF_CORPUS_HINT} For wiki pages only, `--mode tombstone` retires "
            "reversibly instead (file and history kept, fold tombstones carried, "
            "undone by `--restore`), and a page may be named by filename stem."
        )
    parser = subparsers.add_parser(name, help=help_text)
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
        "of a uid whose page is live). An unknown, ambiguous or refused uid "
        "aborts the whole run before any write.",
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
        help="archive (default): git rm, recovery is git-only. tombstone "
        "(athenaeum#3560): reversible retirement of wiki pages, for a page "
        "family that is out of scope. Keeps each file (`status: retired`, "
        "`retired_reason`, `retired_at`, and the prior status/embedded lines "
        "for an exact restore), carries every page folded into a named page, "
        "drops them from recall and from the comparator, and withdraws "
        "pending merges and coordinate/question items that name them. "
        "Each --uids entry may be a uid or a filename stem (`my-page` or "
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
        help="Override a retirement guard: retire pages a relevance-policy "
        "`always` rule protects (athenaeum#3152), or the contact records of a "
        "uid whose page is live (they would otherwise be its only contact "
        "records). The override is recorded in the archive commit message, "
        "and a policy override also in wiki/_relevance_policy_audit.jsonl.",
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
    """Dispatch ``athenaeum retire`` (and its alias ``retire-pages``).

    Exit codes (mirroring ``decay-sweep``):
        0 - clean run (nothing selected, OR ``--apply`` succeeded with no
            errors).
        1 - errors encountered (unknown/ambiguous/refused uid, apply without
            git, withdrawal/rebuild failure, ...).
        2 - dry-run found information that WOULD be retired (CI / sign-off
            signal).
    """
    from athenaeum.config import resolve_cache_dir
    from athenaeum.retire_targets import (
        STORE_CONTACT,
        STORE_OFF_CORPUS,
        STORE_PAGE,
        apply_plan,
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
    if getattr(args, "command", None) == _DEPRECATED_ALIAS:
        print(
            "note: `retire-pages` is a deprecated alias of `athenaeum retire` "
            "and "
            "will be removed in a future minor release (athenaeum#3378).",
            file=sys.stderr,
        )

    cfg = load_config(knowledge_root)
    if args.restore or args.mode == "tombstone":
        if args.pageless:
            print("--pageless cannot be combined with --mode tombstone/--restore", file=sys.stderr)
            return 1
        return _cmd_retire_reversible(args, knowledge_root, cfg)
    if not args.reason:
        print("--reason is required", file=sys.stderr)
        return 1
    if args.pageless:
        plan = plan_pageless_retirement(knowledge_root, cfg)
    else:
        plan = plan_retirement(knowledge_root, _read_uids(args.uids), cfg, force=args.force_retire)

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
            summary = summaries.get(t.uid)
            if summary is not None:
                print(f"      values: {len(summary.masked_values)}")
                for masked, live in zip(summary.masked_values, summary.on_live_record):
                    where = "also on a live record" if live else "on no live record"
                    print(f"        {masked} ({where})")
                print(f"      origin commit: {summary.origin_commit or 'unknown'}")
    if off:
        print(f"  off-corpus records: {len(off)}")
        for t in off:
            print(f"    {t.uid}")
        print(f"  note: {_OFF_CORPUS_HINT}")

    if pages:
        preview = preview_pages(knowledge_root, plan)
        if preview.withdrawn_merges:
            print("\n  PENDING MERGES TO WITHDRAW:")
            for w in preview.withdrawn_merges:
                print(f"    {w.merge_target_name}: {w.reason}")
        if preview.index_lines_removed:
            print("\n  INDEX ENTRIES TO REMOVE:")
            for name in preview.index_lines_removed:
                print(f"    {name}")

    if not args.apply:
        return 2

    # --apply (mutating): acquire the single-machine run lock (issue athenaeum#309).
    lock = _acquire_or_exit(knowledge_root, args, cfg)
    if isinstance(lock, int):
        return lock
    try:
        cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved
        report = apply_plan(
            knowledge_root,
            plan,
            reason=args.reason,
            cache_dir=cache_dir,
            config=cfg,
            force=args.force_retire,
        )
        for apply_err in report.errors:
            print(f"  ERR {apply_err}", file=sys.stderr)
        pages_done = bool(report.pages and report.pages.committed)
        if pages_done:
            print(f"\n  retired {len(pages)} page(s); committed.")
            rebuild_recall_index(knowledge_root, cfg, args)
        if report.contact_records_retired:
            print(f"  retired {report.contact_records_retired} contact record(s); committed.")
        if report.off_corpus_erased:
            print(f"  erased {report.off_corpus_erased} off-corpus record(s).")
        if report.secondary_erased:
            print(f"  erased {report.secondary_erased} record(s) from later storage target(s).")
        if pages_done or report.contact_records_retired:
            print(f"  Recovery: {_RECOVERY_HINT}")
        if report.errors:
            return 1
        if not (
            pages_done
            or report.contact_records_retired
            or report.off_corpus_erased
            or report.secondary_erased
        ):
            print("\n  nothing retired.")
        return 0
    finally:
        lock.release()


def _cmd_retire_reversible(
    args: argparse.Namespace, knowledge_root: Path, cfg: dict[str, Any]
) -> int:
    """``--mode tombstone`` / ``--restore`` (athenaeum#3560). Same exit codes as above."""
    from athenaeum.librarian import rebuild_index
    from athenaeum.retire_tombstone import (
        apply_restore,
        apply_tombstone_retirement,
        plan_restore,
        plan_tombstone_retirement,
    )

    restoring = bool(args.restore)
    if not restoring and not args.reason:
        print("--reason is required", file=sys.stderr)
        return 1
    if args.uids is None:
        print("--uids is required with --mode tombstone/--restore", file=sys.stderr)
        return 1
    tokens = _read_uids(args.uids)
    if restoring:
        plan = plan_restore(knowledge_root, tokens)
    else:
        plan = plan_tombstone_retirement(knowledge_root, tokens, cfg, force=args.force_retire)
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
    if not args.apply:
        return 2
    lock = _acquire_or_exit(knowledge_root, args, cfg)
    if isinstance(lock, int):
        return lock
    try:
        if restoring:
            report = apply_restore(knowledge_root, plan, index_rebuilder=rebuild_index)
        else:
            report = apply_tombstone_retirement(
                knowledge_root,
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
            rebuild_recall_index(knowledge_root, cfg, args)
        return 1 if report.errors else 0
    finally:
        lock.release()
