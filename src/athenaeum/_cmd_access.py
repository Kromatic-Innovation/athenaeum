# SPDX-License-Identifier: Apache-2.0
"""``athenaeum access``: the decision log (athenaeum#3291) and the migration (athenaeum#3303).

``migrate`` writes the first ``access:`` policy from today's settings and moves the
pages the policy needs elsewhere; it prints the plan and changes nothing unless
``--apply`` is given (logic in :mod:`athenaeum.access.migrate`).

``athenaeum access break-glass grant|list|revoke`` manages the time-boxed, read-only
emergency grant (athenaeum#3298, logic in :mod:`athenaeum.access.admin`): an act by a
holder of ``break-glass`` on a local channel, never over HTTP.

``athenaeum access log verify|reseal|export-head`` -- the access decision log
(athenaeum#3291, athenaeum#4160).

``verify`` walks a hash chain and exits 1, naming the ``seq`` where the walk first
breaks, when a row was edited or removed (a row edited but left in canonical form
shows at the row after it, whose ``prev`` no longer matches; the tail is checked
against the chain's saved head record); it exits 3 when the chain is intact but has
unsealed rows;
``reseal`` seals those rows (dry run unless ``--apply``);
``export-head`` verifies first, exits 1 printing nothing when the chain is broken,
exits 3 printing only the sealed head when rows are unsealed,
and otherwise prints the head hash so it can be kept somewhere an attacker with
the cache cannot reach. Rows hold no content, so
no command can print any. Presentation only: the chain is
:mod:`athenaeum.access.audit`'s (reached through the :mod:`athenaeum.access`
facade).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_unusable_config,
    _resolve_knowledge_root,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import StorageConfigError, StorageFacade, facade_for, load_config


def cmd_access(args: argparse.Namespace) -> int:
    parser: argparse.ArgumentParser = args._access_parser
    parser.print_help()
    return 1


def _chain_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--chain",
        default="main",
        help="Chain name (default: main). A cross-queue pair keeps its own chain.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the log lives under (default: ATHENAEUM_CACHE_DIR or "
        "~/.cache/athenaeum).",
    )


def _root_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root whose access_ledgers settings give the bounds (default: ~/knowledge).",
    )


#: ``verify``: the chain is intact but has rows the head record does not cover.
EXIT_UNSEALED = 3
#: ``verify``: nothing is wrong but a head record that lost its archive note.
EXIT_HEAD_NOTE_LOST = 4


def _verify_archived(args: argparse.Namespace) -> int:
    """Exit 0 when every archived segment holds; 1 when one does not."""
    from athenaeum.access import verify_archives

    result = verify_archives(args.chain, cache_dir=args.cache_dir)
    if not result.ok:
        print(f"chain {result.chain}: archive BROKEN: {result.problem}", file=sys.stderr)
        return 1
    dropped = f", {result.dropped} dropped segment(s)" if result.dropped else ""
    print(
        f"chain {result.chain}: archives ok, {result.segments} segment(s), "
        f"{result.rows} row(s){dropped}"
    )
    return 0


def _ledger_bounds(args: argparse.Namespace) -> Any:
    """The bounds the knowledge root's settings ask for, else the defaults."""
    from athenaeum.storage import Bounds

    try:
        config = load_config(args.path.expanduser(), enforce_spend_ledger=False)
    except Exception:  # noqa: BLE001 - no readable settings: the defaults apply
        config = None
    return Bounds.from_config(config)


def cmd_access_log_archive(args: argparse.Namespace) -> int:
    """List (default) or do (``--apply``) the due rotation and archiving of both ledgers.

    Exit 0 done or nothing due; 1 when a ledger is refused or did not finish; 2 for
    a bad chain name.
    """
    from athenaeum.access import archive_status, run_archive

    settings = load_config(args.path.expanduser(), enforce_spend_ledger=False)
    unusable = _refuse_unusable_config(settings)
    if unusable is not None:
        return unusable
    bounds = _ledger_bounds(args)
    try:
        if args.apply:
            results = run_archive(
                args.chain,
                cache_dir=args.cache_dir,
                bounds=bounds,
                progress=lambda line: print(line, flush=True),
            )
        else:
            results = archive_status(args.chain, cache_dir=args.cache_dir, bounds=bounds)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failed = False
    for result in results:
        line = result.describe()
        failed = failed or bool(result.refused or (args.apply and result.deferred))
        print(line or f"{result.ledger}: nothing to archive")
    if not args.apply and any(r.bytes and not r.refused for r in results):
        print("Nothing was changed. Re-run with --apply to archive.")
    return 1 if failed else 0


def cmd_access_log_verify(args: argparse.Namespace) -> int:
    """Exit 0 sealed; 3 intact but unsealed; 1 broken; 2 for a bad chain name.

    One row past the head record is exit 0: the next append seals it. With
    ``--archived`` the archived segments are checked as well.
    """
    from athenaeum.access import TORN, UNSEALED_CAUTION, verify_chain

    try:
        result = verify_chain(args.chain, cache_dir=args.cache_dir, expect_head=args.expect_head)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not result.ok:
        print(
            f"chain {result.chain}: BROKEN at seq {result.bad_seq}: {result.problem}",
            file=sys.stderr,
        )
        return EXIT_HEAD_NOTE_LOST if result.head_note_lost else 1
    from athenaeum.access import archive_status

    for status in archive_status(args.chain, cache_dir=args.cache_dir, bounds=_ledger_bounds(args)):
        if status.refused or status.bytes:
            print(status.describe())
    if args.archived:
        archived = _verify_archived(args)
        if archived:
            return archived
    if result.start_seq:
        print(
            f"chain {result.chain}: the retained chain begins at seq {result.start_seq + 1} "
            f"(after {result.start_hash})"
        )
        if not args.archived:
            print(
                f"chain {result.chain}: {result.archived} archived segment(s) present; "
                "their rows are not checked here, run --archived"
            )
    for name in result.torn_segments:
        print(
            f"chain {result.chain}: note: closed segment {name} holds a torn line; its rows chain"
        )
    if result.torn:
        print(
            f"chain {result.chain}: UNSEALED: {TORN}. Sealed through seq "
            f"{result.sealed}; {result.unsealed} unsealed row(s) after it"
        )
        return EXIT_UNSEALED
    if result.unsealed >= 2:
        print(
            f"chain {result.chain}: UNSEALED: sealed through seq {result.sealed}; "
            f"{result.unsealed} unsealed row(s) after it; they chain correctly, head "
            f"{result.head}. {UNSEALED_CAUTION} Run `athenaeum access log reseal` to list "
            "them, then `athenaeum access log reseal --apply` to seal them."
        )
        return EXIT_UNSEALED
    note = (
        f"; 1 row is not sealed yet (sealed through seq {result.sealed}), the next append seals it"
        if result.unsealed
        else ""
    )
    print(f"chain {result.chain}: ok, {result.rows} row(s), head {result.head}{note}")
    return 0


def cmd_access_log_reseal(args: argparse.Namespace) -> int:
    """Exit 0 sealed or nothing to do; 1 refused or not completed; 2 for a bad chain name."""
    from athenaeum.access import UNSEALED_CAUTION, AuditUnwritable, reseal_chain
    from athenaeum.request_context import current_caller

    caller = current_caller()
    try:
        result = reseal_chain(
            args.chain,
            cache_dir=args.cache_dir,
            apply=args.apply,
            principal=caller.principal if caller is not None else None,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except AuditUnwritable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not result.ok:
        print(
            f"chain {result.chain}: re-seal refused, nothing changed: {result.problem}. "
            "`athenaeum access log verify` names the row.",
            file=sys.stderr,
        )
        return 1
    for name in result.torn_segments:
        print(
            f"chain {result.chain}: note: closed segment {name} holds a torn line; its "
            "rows chain, and it is left as it is"
        )
    for name in result.broken_segments:
        print(
            f"chain {result.chain}: closed segment {name} is BROKEN: it holds a torn "
            "line, and `verify` names the row; a re-seal does not change it"
        )
    if result.torn:
        verb = "removed" if result.applied else "would remove"
        kept = f"; kept in {result.saved_to}" if result.saved_to else ""
        print(
            f"chain {result.chain}: torn line: {verb} {result.torn_bytes} byte(s) "
            f"that are no complete row{kept}"
        )
        if result.removed_values:
            print(
                f"  {result.removed_values} of the removed pieces are complete JSON, "
                "not a cut-off write; look at them"
            )
        if not result.applied:
            print("Re-run with --apply to repair it.")
    if result.head_start:
        verb = "restored" if result.applied else "would restore"
        print(
            f"chain {result.chain}: the head record lost its archive note, written by an "
            f"older version; {verb} it"
        )
        print(f"  rows removed before the log as it stands: {'; '.join(result.removed_rows)}")
        print(f"  newest removal recorded {result.removed_at}")
        if not result.applied:
            print(
                "Stop here if you did not archive the log then. Otherwise restart the "
                "older process, then re-run with --apply."
            )
    if not result.rows:
        if result.torn or result.applied or result.head_start:
            return 0
        print(f"chain {result.chain}: sealed, nothing to re-seal")
        return 0
    found = f"{result.rows} unsealed row(s), seq {result.first_seq}-{result.last_seq}"
    print(f"chain {result.chain}: {'re-sealed ' if result.applied else ''}{found}")
    for label, row in (("first", result.first), ("last", result.last)):
        if row is not None:
            who = row["principal"]
            who = "/".join(who) if isinstance(who, list) else who or "-"
            print(f"  {label}: seq {row['seq']}  {row['ts']}  principal {who}")
    if result.supersedes is not None:
        print(
            f"  the re-seal recorded at seq {result.supersedes} never took effect "
            "(its head record was not saved)"
        )
    if not result.applied:
        print(f"They chain. {UNSEALED_CAUTION} Re-run with --apply to seal them.")
    return 0


def cmd_access_log_export_head(args: argparse.Namespace) -> int:
    """Print only a sealed head.

    Exit 0 sealed; 3 unsealed (prints the sealed head, notes the rows after it on
    stderr); 1 broken (nothing on stdout); 2 for a bad chain name.
    """
    from athenaeum.access import verify_chain

    try:
        result = verify_chain(args.chain, cache_dir=args.cache_dir)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not result.ok:
        print(
            f"chain {result.chain}: BROKEN at seq {result.bad_seq}: {result.problem}; "
            "refusing to export a head for a broken chain",
            file=sys.stderr,
        )
        return 1
    if result.unsealed >= 2 or result.torn:
        print(result.sealed_head)
        print(
            f"chain {result.chain}: that is the head sealed through seq {result.sealed}; "
            f"{result.unsealed} unsealed row(s) follow and are not covered. See "
            "`athenaeum access log reseal`.",
            file=sys.stderr,
        )
        return EXIT_UNSEALED
    print(result.head)
    return 0


def cmd_access_migrate(args: argparse.Namespace) -> int:
    """Plan (default) or apply (``--apply``) the first access policy.

    Exit 0 when the plan passes the read-set check (or there is nothing to migrate) and,
    with ``--apply``, was applied; 1 when the check fails or the migration is refused.
    """
    from athenaeum.access.migrate import MigrationRefused, apply_migration, plan_migration

    knowledge_root = _resolve_knowledge_root(args)
    unusable = _refuse_unusable_config(load_config(knowledge_root), as_json=args.json)
    if unusable is not None:
        return unusable
    store = facade_for(knowledge_root)
    try:
        if not args.apply:
            plan = plan_migration(load_config(knowledge_root), store)
            if args.json:
                sys.stdout.write(json.dumps(plan.to_dict(), indent=2, sort_keys=True) + "\n")
                return 0 if plan.check.ok else 1
            sys.stdout.write(plan.render())
            if plan.nothing_to_do:
                return 0
            print(
                "dry run: nothing was changed. Re-run with --apply to write the block and "
                "move the pages."
                if plan.check.ok
                else "dry run: --apply will refuse this plan."
            )
            return 0 if plan.check.ok else 1
        # The lock comes first: the config is read, the pages are listed and the check is
        # run while it is held, so a page written before the lock cannot be missed.
        lock_config = load_config(knowledge_root)
        lock_store: Any
        try:
            lock_store = facade_for(knowledge_root, lock_config)
        except StorageConfigError:
            # The lock never needed a store; a configuration that does not open is
            # refused by the migration itself, as before (athenaeum#3919).
            lock_store = store
        lock = _acquire_or_exit(lock_store, args, lock_config)
        if isinstance(lock, int):
            return lock
        try:
            config = load_config(knowledge_root)
            plan = plan_migration(config, store)
            sys.stdout.write(plan.render())
            if plan.nothing_to_do:
                return 0
            if not plan.check.ok:
                print("refused: the read-set check failed; nothing was changed.", file=sys.stderr)
                return 1
            from athenaeum.vault_declaration import refuse_if_undeclared

            refused = refuse_if_undeclared(config, store)
            if refused is not None:
                return refused
            result = apply_migration(
                plan, config, store, cache_dir=getattr(args, "cache_dir", None)
            )
        finally:
            lock.release()
    except MigrationRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(
        f"applied: wrote the access block to athenaeum.yaml and moved {result.moved} page(s). "
        f"The previous config is kept as {result.previous_config} (record {result.record_id})."
    )
    _reindex_after_migrate(store)
    return 0


def _reindex_after_migrate(store: StorageFacade) -> None:
    """Refresh the search index: page names in it change with the location.

    *store* is the store the migration ran on; its folder is reopened over the rewritten
    configuration.
    """
    knowledge_root = store.directory()
    try:
        from athenaeum.librarian import reindex

        config = load_config(knowledge_root)
        # The migration just rewrote the configuration: the store is opened over the new one.
        backend_name, pages = reindex(facade_for(knowledge_root, config), config=config)
    except Exception as exc:  # noqa: BLE001 - the migration is done; only the index is stale
        print(
            f"warning: reindex failed ({exc}); recall will not see the new locations until "
            f"you run `athenaeum reindex --path {knowledge_root}`.",
            file=sys.stderr,
        )
        return
    print(f"reindexed ({backend_name}, {pages} page(s)).")


def _break_glass_session(args: argparse.Namespace) -> tuple[Any, Path, Path | None] | int:
    """``(authorizer, knowledge root, cache dir)`` for a break-glass command, or an exit code.

    An ``athenaeum.yaml`` that is there but cannot be trusted refuses the act, as for every
    other act (a broken file reads as a single-user install otherwise).
    """
    from athenaeum import access

    knowledge_root = _resolve_knowledge_root(args)
    unusable = access.acts.config_unusable(facade_for(knowledge_root))
    if unusable is not None:
        print("refused: not-permitted (athenaeum.yaml cannot be trusted)", file=sys.stderr)
        return 1
    cache_dir = getattr(args, "cache_dir", None)
    config = load_config(knowledge_root)
    return access.authorizer(config, knowledge_root, cache_dir=cache_dir), knowledge_root, cache_dir


def _read_reason(path: Path) -> str:
    from athenaeum.storage import read_file

    raw = read_file(path.expanduser())
    if raw is None:
        raise ValueError(f"reason file not found: {path}")
    return raw.decode("utf-8")


def cmd_access_break_glass_grant(args: argparse.Namespace) -> int:
    """Create a read-only emergency grant. Exit 0 created; 1 refused; 2 bad input."""
    from athenaeum import access

    session = _break_glass_session(args)
    if isinstance(session, int):
        return session
    authorizer, _, cache_dir = session
    try:
        reason = _read_reason(args.reason_file)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        record = access.admin.grant(
            authorizer,
            access.context.cli(),
            to=args.to,
            store=args.store,
            expires=args.expires,
            approver=args.approver,
            reason=reason,
            cache_dir=cache_dir,
        )
    except access.admin.AdminRefused as exc:
        print(f"refused: {exc.message}", file=sys.stderr)
        return 1
    if args.json:
        sys.stdout.write(json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n")
        return 0
    print(
        f"granted {record.id}: {record.to} may read store {record.store} until "
        f"{record.expires_at} (approved by {record.approver}; reason kept as {record.reason_ref})."
    )
    return 0


def cmd_access_break_glass_list(args: argparse.Namespace) -> int:
    """List the grants with their status. Exit 0; 1 when refused."""
    from datetime import UTC, datetime

    from athenaeum import access

    session = _break_glass_session(args)
    if isinstance(session, int):
        return session
    authorizer, _, cache_dir = session
    try:
        rows = access.admin.list_grants(authorizer, access.context.cli(), cache_dir=cache_dir)
    except access.admin.AdminRefused as exc:
        print(f"refused: {exc.message}", file=sys.stderr)
        return 1
    now = datetime.now(UTC)
    if args.json:
        sys.stdout.write(
            json.dumps([g.to_dict(now) for g, _ in rows], indent=2, sort_keys=True) + "\n"
        )
        return 0
    if not rows:
        print("no break-glass grants.")
    for grant, status in rows:
        print(
            f"{grant.id}  {status:<8}  {grant.to} -> store {grant.store}  "
            f"expires {grant.expires_at}  approver {grant.approver}  reason {grant.reason_ref}"
        )
    return 0


def cmd_access_break_glass_revoke(args: argparse.Namespace) -> int:
    """End a grant now. Exit 0 revoked; 1 refused or unknown."""
    from athenaeum import access

    session = _break_glass_session(args)
    if isinstance(session, int):
        return session
    authorizer, _, cache_dir = session
    try:
        record = access.admin.revoke(
            authorizer, access.context.cli(), args.grant_id, cache_dir=cache_dir
        )
    except access.admin.AdminRefused as exc:
        print(f"refused: {exc.message}", file=sys.stderr)
        return 1
    if args.json:
        sys.stdout.write(json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n")
        return 0
    print(f"revoked {record.id} at {record.revoked_at}.")
    return 0


def _break_glass_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the grants are kept under (default: ATHENAEUM_CACHE_DIR or "
        "~/.cache/athenaeum).",
    )
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")


def _add_break_glass_parsers(targets: argparse._SubParsersAction) -> None:
    glass = targets.add_parser(
        "break-glass",
        help="Time-boxed, audited, read-only emergency grants (an act for a holder of "
        "break-glass, from a local channel only).",
    )
    glass.set_defaults(func=cmd_access, _access_parser=glass)
    actions = glass.add_subparsers(dest="access_break_glass_target")
    grant = actions.add_parser(
        "grant",
        help="Let a principal read one store until the grant expires.",
        description=(
            "Creates a read-only grant that expires. It records the requester (--to) and "
            "the approver at 'declared', keeps the reason text outside the decision log "
            "(rows carry only its reference), and shows in 'athenaeum status'. A grant "
            "never authorises propose, write or any act."
        ),
    )
    grant.add_argument(
        "--to",
        required=True,
        help="The principal to grant read access, person:<id> or service:<id>.",
    )
    grant.add_argument("--store", required=True, help="The policy store the grant covers.")
    grant.add_argument(
        "--expires",
        required=True,
        help="How long the grant lasts: seconds or text like '4h'; at most 30 days.",
    )
    grant.add_argument(
        "--approver", required=True, help="Who approved it, person:<id> or service:<id>."
    )
    grant.add_argument(
        "--reason-file", required=True, type=Path, help="A file holding the reason for the grant."
    )
    _break_glass_args(grant)
    grant.set_defaults(func=cmd_access_break_glass_grant)
    listing = actions.add_parser(
        "list", help="List break-glass grants and whether each is in force."
    )
    _break_glass_args(listing)
    listing.set_defaults(func=cmd_access_break_glass_list)
    revoke = actions.add_parser("revoke", help="End a break-glass grant now.")
    revoke.add_argument("grant_id", help="The grant id, as 'grant' and 'list' print it.")
    _break_glass_args(revoke)
    revoke.set_defaults(func=cmd_access_break_glass_revoke)


def add_access_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``access`` and ``access log verify|reseal|export-head`` on *subparsers*."""
    access = subparsers.add_parser(
        "access",
        help="Access decisions: 'access migrate' writes the first policy from today's "
        "settings; 'access log verify' checks the tamper-evident decision log; "
        "'access log export-head' prints its head hash; 'access break-glass' manages "
        "emergency read grants.",
    )
    access.set_defaults(func=cmd_access, _access_parser=access)
    targets = access.add_subparsers(dest="access_target")
    migrate = targets.add_parser(
        "migrate",
        help="Write the first access: policy from today's settings, without widening any read.",
        description=(
            "Reads serve.audience, page access:/audience:, serve.auth.allowed_identities, "
            "serve.auth.allowed_clients and each store's _store/access.yaml, and plans an "
            "access: block, the locations it needs and the page moves that fill them. "
            "A read-set check proves that, for every known principal, nothing becomes "
            "readable that was not before; --apply is refused if it fails. The default is a "
            "dry run that prints the plan and changes nothing. Entries that cannot be mapped "
            "to a principal are reported and get no grant."
        ),
    )
    migrate.add_argument(
        "--apply",
        action="store_true",
        help="Write the block to athenaeum.yaml and move the pages (default: print the plan).",
    )
    migrate.add_argument("--json", action="store_true", help="Print the dry-run plan as JSON.")
    migrate.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge root (default: ~/knowledge).",
    )
    migrate.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory the migration record is kept under (default: "
        "ATHENAEUM_CACHE_DIR or ~/.cache/athenaeum).",
    )
    _add_lock_args(migrate)
    migrate.set_defaults(func=cmd_access_migrate)
    _add_break_glass_parsers(targets)
    log_p = targets.add_parser("log", help="The hash-chained access decision log.")
    log_p.set_defaults(func=cmd_access, _access_parser=log_p)
    actions = log_p.add_subparsers(dest="access_log_target")
    verify = actions.add_parser(
        "verify",
        help="Walk a chain; exit 1 and name the seq where it first breaks if a row was edited or "
        "deleted (a row edited in canonical form shows at the row after it); exit 3 if it is "
        "intact but has unsealed rows.",
    )
    _chain_args(verify)
    verify.add_argument(
        "--expect-head",
        default=None,
        help="A head hash saved earlier; also fails if the tail was changed or dropped. "
        "On an unsealed chain it is compared with the sealed head.",
    )
    verify.add_argument(
        "--archived",
        action="store_true",
        help="Also check every archived segment against the seq and hash recorded when it "
        "was archived.",
    )
    _root_arg(verify)
    verify.set_defaults(func=cmd_access_log_verify)
    archive = actions.add_parser(
        "archive",
        help="Rotate and archive both access ledgers past their bounds; dry run unless --apply.",
    )
    _chain_args(archive)
    _root_arg(archive)
    archive.add_argument(
        "--apply",
        action="store_true",
        help="Do it now, however large (default: list what is due).",
    )
    archive.set_defaults(func=cmd_access_log_archive)
    reseal = actions.add_parser(
        "reseal",
        help="Seal unsealed rows and remove a torn line; dry run unless --apply.",
        description=(
            "Checks that every row after the head record chains from it, then moves the "
            "head record forward and appends a row recording how many rows were accepted "
            "and their seq range. Refuses, changing nothing, if a row does not chain. "
            "Rows cut off the end of the unsealed rows before a re-seal cannot be "
            "detected. Writers wait while it runs. A line torn by a cut-off write is "
            "taken out first: the bytes that are no complete row are kept in a file "
            "beside the log and dropped from it, and the repair is recorded as a row."
        ),
    )
    _chain_args(reseal)
    reseal.add_argument(
        "--apply",
        action="store_true",
        help="Seal the rows (default: report them only).",
    )
    reseal.set_defaults(func=cmd_access_log_reseal)
    head = actions.add_parser(
        "export-head",
        help="Print the chain's sealed head hash; exit 3 if unsealed rows follow it.",
    )
    _chain_args(head)
    head.set_defaults(func=cmd_access_log_export_head)
