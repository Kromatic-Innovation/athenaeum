# SPDX-License-Identifier: Apache-2.0
"""``athenaeum {dedupe,claims}`` — entity/content curation commands.

Two subcommands grouped here because each finds-or-fixes duplication/noise
in the compiled wiki: person/wiki-page dedupe (``dedupe persons`` /
``dedupe wiki-pages``) and cross-entity recurring-claim detection (``claims``).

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
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_external_wiki_root,
    _refuse_unusable_config,
    exit_when_compile_disabled,
    wiki_root_location,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import DEFAULT_ADAPTER_NAME
from athenaeum.storage import local as _local_storage

if TYPE_CHECKING:
    from athenaeum.storage import RunLock


def add_curate_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``dedupe``, ``claims``."""

    # dedupe command — find / merge duplicate person wikis
    dedupe_parser = subparsers.add_parser(
        "dedupe",
        help="Find or merge duplicate wiki entries.",
    )
    dedupe_parser.set_defaults(func=cmd_dedupe)
    dedupe_sub = dedupe_parser.add_subparsers(dest="dedupe_target")
    dedupe_persons = dedupe_sub.add_parser(
        "persons",
        help="Person-wiki dedupe (shared strong identifier, LinkedIn URL or Google "
        "contact id, or exact name). --find prints a YAML report; --apply reads it and "
        "merges the HIGH pairs. Pages that share an id but whose names only partly agree "
        "are REVIEW, merged only with `approved: true` in the report; with no word in "
        "common they are WRONG_ID, never merged.",
    )
    dedupe_persons.add_argument(
        "--find",
        action="store_true",
        help="Discover duplicate pairs and write a YAML report.",
    )
    dedupe_persons.add_argument(
        "--apply",
        action="store_true",
        help="Read a report and perform the merge (idempotent).",
    )
    dedupe_persons.add_argument(
        "--wiki-root",
        type=Path,
        default=None,
        help="Wiki directory (default: <knowledge-root>/wiki, else ~/knowledge/wiki). "
        "Needs --knowledge-root, and must be inside it.",
    )
    dedupe_persons.add_argument(
        "--knowledge-root",
        "--path",
        type=Path,
        default=None,
        dest="knowledge_root",
        help="Knowledge root the wiki must live inside. "
        "Required with --wiki-root (one store owns one wiki).",
    )
    dedupe_persons.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Path to write the YAML report (default: stdout). --find only.",
    )
    dedupe_persons.add_argument(
        "--from",
        dest="from_path",
        type=Path,
        default=None,
        help="Path to the YAML report to apply (default: stdin). --apply only.",
    )
    dedupe_persons.add_argument(
        "--without-history",
        action="store_true",
        help="Apply although the pages cannot be read back from git history. The absorbed "
        "pages are deleted and a value the merge does not keep is then gone. --apply only.",
    )
    _add_lock_args(dedupe_persons)
    dedupe_persons.set_defaults(func=cmd_dedupe)

    # dedupe wiki-pages — cluster compiled concept/reference/principle
    # wiki pages against EACH OTHER (issue athenaeum#290) and propose merges via
    # the shared wiki/_pending_merges.md sidecar for human approval.
    # Unlike `dedupe persons`, there is no --apply step here: the only
    # side effect is an idempotent proposal append, never a direct merge.
    dedupe_wiki_pages = dedupe_sub.add_parser(
        "wiki-pages",
        help="Cluster concept/reference/principle wiki pages and propose merges for near-duplicate "
        "topics. Writes idempotent proposals to wiki/_pending_merges.md; --dry-run previews "
        "without writing.",
    )
    dedupe_wiki_pages.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    dedupe_wiki_pages.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be proposed without writing to "
        "wiki/_pending_merges.md.",
    )
    dedupe_wiki_pages.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Cosine similarity cutoff (default: librarian.cluster_threshold "
        "/ 0.55 — same threshold the raw auto-memory cluster pass uses).",
    )
    _add_lock_args(dedupe_wiki_pages)
    dedupe_wiki_pages.set_defaults(func=cmd_dedupe)

    # claims command — cross-entity recurring-claim detector (issue athenaeum#272,
    # slice 1 of athenaeum#258). READ-ONLY: scans the wiki, embeds claim texts via the
    # recall-index provider, and prints a YAML report of claims restated across
    # distinct entities. Mutates nothing under wiki/.
    claims_parser = subparsers.add_parser(
        "claims",
        help="Detect claims restated across distinct wiki entities (read-only). "
        "Default --find prints a YAML report.",
    )
    claims_parser.add_argument(
        "--find",
        action="store_true",
        help="Discover recurring claims and print a YAML report.",
    )
    claims_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    claims_parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Cosine similarity cutoff (default: 0.85)",
    )
    claims_parser.set_defaults(func=cmd_claims)


def _no_way_back(repo: Any, pages: set[Path]) -> str | None:
    """Why *pages* could not be read back from *repo* after a merge, or ``None``.

    The merge deletes the absorbed page and names, but does not keep, a value that
    differed. So each page of the report must be in the last commit as it is now
    (athenaeum#4427). Anything git cannot answer counts as not committed.
    """
    from athenaeum.storage import HistoryError

    go_on = "or pass --without-history to merge without a way back"
    if repo is None:
        return (
            "the store has no git history, and a merge deletes the absorbed pages. "
            f"Nothing was written. Make a copy of the store or put it under git, {go_on}."
        )
    existing = sorted(p for p in pages if _local_storage.probe(p).exists)
    try:
        # An ignored file is not reported as changed, so ask for the committed copy too.
        unsaved = len(repo.uncommitted(existing))
        if not unsaved:
            unsaved = sum(repo.content_id_at(p, "HEAD") is None for p in existing)
    except (HistoryError, ValueError):
        unsaved = len(existing)
    if not unsaved:
        return None
    return (
        f"{unsaved} page(s) of the report are not committed as they are now, and a merge "
        "deletes the absorbed pages. Nothing was written. Commit the store and run this "
        f"again, {go_on}."
    )


@exit_when_compile_disabled("dedupe")
def cmd_dedupe(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum dedupe persons --find|--apply`` / ``dedupe wiki-pages``."""
    target = getattr(args, "dedupe_target", None)

    if target == "wiki-pages":
        return _cmd_dedupe_wiki_pages(args)

    from athenaeum.dedupe import (
        find_duplicate_persons,
        merge_duplicate_persons,
        pairs_from_yaml,
        pairs_to_yaml,
    )

    if target != "persons":
        print(
            "usage: athenaeum dedupe persons [--find | --apply] ... "
            "| athenaeum dedupe wiki-pages [--dry-run] ...",
            file=sys.stderr,
        )
        return 2

    # athenaeum#4272: --knowledge-root alone means its own wiki/, never the default one.
    given_root = getattr(args, "knowledge_root", None)
    wiki_arg = args.wiki_root
    if wiki_arg is None and given_root is not None:
        wiki_arg = given_root / "wiki"

    # athenaeum#3646: one store owns one wiki; refuse before any read or write.
    refused_wiki = _refuse_external_wiki_root(
        "dedupe persons",
        wiki_arg,
        getattr(args, "knowledge_root", None),
        requires_store=True,
    )
    if refused_wiki is not None:
        return refused_wiki

    wiki_root = _local_storage.probe(
        (wiki_arg or Path("~/knowledge/wiki")).expanduser()
    ).resolved
    # athenaeum#3919: an explicit --wiki-root names a location of the --knowledge-root
    # store, checked before a store is opened on its parent.
    location: str | None = None
    if wiki_arg is not None:
        from athenaeum.storage import facade_for

        named = _local_storage.probe(args.knowledge_root.expanduser()).resolved
        location = wiki_root_location("dedupe persons", facade_for(named), wiki_arg)
        if location is None:
            return 1

    # athenaeum#3919: the store opened below is the one at ``wiki_root.parent``, and the
    # merge reads and writes that store's own wiki. A folder with another name (after
    # symlinks are resolved, so a default wiki linked elsewhere too) is not its wiki,
    # and no store is made over a bare folder any more.
    # A surface is not the store's own wiki either, whatever its folder is named.
    if wiki_root.name != "wiki" or location not in (None, DEFAULT_ADAPTER_NAME):
        named_folder = (wiki_arg or Path("~/knowledge/wiki")).expanduser()
        advice = "pass --wiki-root <knowledge-root>/wiki."
        if _local_storage.probe(named_folder).is_symlink:
            advice = (
                f"{named_folder} is a link to {wiki_root}, and a linked wiki folder is not "
                "accepted: make it a real folder."
            )
        print(
            f"error: `dedupe persons` wiki folder {wiki_root} is not a store's wiki/ "
            f"folder: {advice}",
            file=sys.stderr,
        )
        return 1

    if args.find and args.apply:
        print("error: pass either --find or --apply, not both", file=sys.stderr)
        return 2
    if not args.find and not args.apply:
        print("error: pass --find or --apply", file=sys.stderr)
        return 2

    if args.apply:
        from athenaeum.storage import load_config

        unusable = _refuse_unusable_config(load_config(wiki_root.parent))
        if unusable is not None:
            return unusable

    if args.find:
        if not _local_storage.probe(wiki_root).is_dir:
            print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
            return 1
        from athenaeum.merge_settings import (
            resolve_google_contact_keys,
            resolve_strong_identifier_keys,
        )
        from athenaeum.owner_settings import resolve_owner
        from athenaeum.storage import facade_for, load_config

        cfg = load_config(wiki_root.parent)
        # athenaeum#3919: --find is read-only and reads the store of the wiki's knowledge
        # root; an invalid storage configuration stops it (athenaeum#4109).
        find_store = facade_for(wiki_root.parent, cfg)
        owner = resolve_owner(cfg)
        # Issue athenaeum#2472: the configured strong-identifier fields have to
        # REACH the engine from the CLI. The same wiring defect issue
        # athenaeum#1739 fixed for the owner guard applies here -- a resolver
        # nothing calls is a setting the deployment cannot actually use.
        # ``None`` means unset, so the engine keeps its own shipped default;
        # an explicit ``[]`` is passed through and taken literally.
        sid_keys = resolve_strong_identifier_keys(cfg)
        find_kwargs: dict[str, Any] = (
            {} if sid_keys is None else {"strong_identifier_keys": sid_keys}
        )
        # athenaeum#4427: the same wiring for the per-account Google-contact fields.
        unlisted: dict[str, int] = {}
        pairs = find_duplicate_persons(
            find_store,
            owner=owner,
            google_contact_keys=resolve_google_contact_keys(cfg),
            unlisted_google_keys=unlisted,
            **find_kwargs,
        )
        report = pairs_to_yaml(pairs)
        if args.out:
            _local_storage.export(args.out).write(report)
            print(f"Wrote {len(pairs)} pair(s) → {args.out}", file=sys.stderr)
        else:
            sys.stdout.write(report)
        # On stderr: stdout is the report.
        for confidence, meaning in (
            ("REVIEW", "pair(s) agree only partly by name or by id: a person decides"),
            ("WRONG_ID", "pair(s) share an id but no word of the names: a possible wrong id"),
        ):
            count = sum(p.confidence == confidence for p in pairs)
            if count:
                print(f"{confidence}: {count} {meaning}", file=sys.stderr)
        for key, count in sorted(unlisted.items()):
            print(
                f"note: {count} person page(s) carry {key}, which dedupe.google_contact_keys "
                "does not list, so its ids were not compared",
                file=sys.stderr,
            )
        return 0

    # --apply (mutating): acquire the single-machine run lock (issue athenaeum#309).
    if args.from_path:
        text = (
            _local_storage.export(args.from_path)
            .read()
            .decode("utf-8")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
    else:
        text = sys.stdin.read()
    pairs = pairs_from_yaml(text)
    from athenaeum.merge_settings import (
        resolve_google_contact_keys,
        resolve_strong_identifier_keys,
    )
    from athenaeum.owner_settings import resolve_owner
    from athenaeum.storage import facade_for, load_config

    cfg = load_config(wiki_root.parent)
    # athenaeum#3857: the merge's page writes run under the store; athenaeum#3919: the
    # merge is handed that store, whose wiki is ``wiki_root``.
    store = facade_for(wiki_root.parent, cfg)
    lock = _acquire_or_exit(store, args, cfg)
    if isinstance(lock, int):
        return lock
    try:
        if not getattr(args, "without_history", False):
            from athenaeum.storage import repository

            pages = {
                wiki_root / recorded  # an absolute path stays as it is
                for pair in pairs
                for recorded in (pair.canonical_path, pair.absorbed_path)
                if recorded
            }
            # The repository that holds the wiki itself: it can be nested in the store's.
            refusal = _no_way_back(repository(wiki_root), pages)
            if refusal is not None:
                print(f"error: {refusal}", file=sys.stderr)
                return 1
        gc_keys = resolve_google_contact_keys(cfg)
        # Owner is resolved on the APPLY path too, not just --find: it arms
        # the owner-address guard in the merge (issue athenaeum#1739). Without it
        # the guard exists but nothing reaches it from the CLI.
        owner = resolve_owner(cfg)
        from athenaeum.contact_record_fold import resolve_contacts_destination

        # Issue athenaeum#2472, as on the --find path above: ``None`` leaves the
        # engine's shipped default in place, an explicit ``[]`` disables vendor
        # strong identifiers, and a configured list replaces them.
        sid_keys = resolve_strong_identifier_keys(cfg)
        contacts_where = resolve_contacts_destination(store, cfg)
        sid_kwargs: dict[str, Any] = (
            {} if sid_keys is None else {"strong_identifier_keys": sid_keys}
        )
        merge_report = merge_duplicate_persons(
            pairs,
            apply=True,
            store=store,
            google_contact_keys=gc_keys,
            **sid_kwargs,
            owner=owner,
            # Issue athenaeum#2184: fold each absorbed uid's contact record.
            # None (no fold) when `pii` is not mapped to an excluded surface.
            contacts_root=contacts_where.root if contacts_where is not None else None,
        )
    finally:
        lock.release()
    print(
        f"merged={merge_report.merged} "
        f"already_merged={merge_report.already_merged} "
        f"missing_canonical={merge_report.missing_canonical} "
        f"skipped_parse={merge_report.skipped_parse} "
        f"references_rewritten={merge_report.references_rewritten} "
        f"contact_records_folded={merge_report.contact_records_folded} "
        f"contact_values_added={merge_report.contact_values_added} "
        f"errors={len(merge_report.errors)}"
    )
    # Key and count only — the dropped value is the operator's own address.
    for key, count in sorted(merge_report.owner_addresses_dropped.items()):
        print(f"owner_addresses_dropped[{key}]={count}")
    for label, held in (
        ("needs_review", merge_report.needs_review),
        ("possible_wrong_id", merge_report.possible_wrong_ids),
        ("changed_since_report", merge_report.stale),
    ):
        if held:
            print(f"{label}={len(held)}")
        for pair_text in held:
            print(f"  not merged ({label}): {pair_text}", file=sys.stderr)
    if merge_report.fields_not_kept:
        # Names and counts: a value can be private.
        fields = ", ".join(f"{k}={n}" for k, n in sorted(merge_report.fields_not_kept.items()))
        where = "not kept" if getattr(args, "without_history", False) else "left in git history"
        print(f"fields that differed, {where}: {fields}")
    if merge_report.missing_canonical:
        print(
            "note: a surviving page of the report is gone, as when it was merged into a "
            "third page; run --find again and apply the new report",
            file=sys.stderr,
        )
    for err in merge_report.errors:
        print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if not merge_report.errors else 1


def _cmd_dedupe_wiki_pages(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum dedupe wiki-pages`` (issues athenaeum#290, athenaeum#715).

    Clusters concept/reference/principle wiki pages; every candidate pair is
    then decided by the five-verdict comparator and its verdict enacted (a
    ``duplicate`` verdict writes fold EVIDENCE — never a merged body, never
    ``wiki/_pending_merges.md``; see ``athenaeum.verdict_effects``). Since
    athenaeum#715's cut-over this command's own OLD confidence/suppression-gate
    algorithm no longer exists, so it needs no switch (athenaeum#3367).
    """
    from athenaeum.decisions import list_pending_decisions
    from athenaeum.storage import facade_for, load_config
    from athenaeum.wiki_dedupe import propose_wiki_page_merges

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not _local_storage.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    config = load_config(knowledge_root)
    unusable = _refuse_unusable_config(config)
    if unusable is not None:
        return unusable
    # athenaeum#3857: the verdict effects run under the store; athenaeum#3919: the
    # comparator is handed it.
    store = facade_for(knowledge_root, config)

    from athenaeum.killswitch import DisabledError
    from athenaeum.provider import ProviderConfigError, build_llm_client
    from athenaeum.provider_gate import store_allowed_providers

    client = None
    try:
        client = build_llm_client(
            config=config,
            aspect="compile",
            knob="classify",
            allowed_providers=store_allowed_providers(config),
        )
    except DisabledError:
        raise  # the kill switch is not an offline degrade; the entry point exits
    except ProviderConfigError as exc:
        print(f"Provider misconfigured: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — offline degrade, mirrors `_cmd_recompare`
        print(
            f"No LLM client ({exc}); Gate 2 unavailable — pairs Gate 1 cannot "
            "settle will report no verdict.",
            file=sys.stderr,
        )

    # Issue athenaeum#309: --dry-run writes nothing, so it does NOT take the lock. A
    # real run ledgers verdicts and enacts effects → locked.
    lock: RunLock | int | None = None
    if not args.dry_run:
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock
    stop: dict[str, Any] = {}
    try:
        results = propose_wiki_page_merges(
            store,
            list_pending=list_pending_decisions,
            config=config,
            threshold=args.threshold,
            dry_run=args.dry_run,
            client=client,
            lock=None if isinstance(lock, int) else lock,
            out_stop=stop,
        )
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()

    if args.dry_run:
        print(f"[DRY RUN] would decide {len(results)} pair(s):")
    else:
        print(f"Decided {len(results)} pair(s) (fresh/memoized pairs are skipped):")
    for r in results:
        action = r.get("action", "preview")
        print(f"  - {r['pair']}: verdict={r['verdict']} action={action}")
    if stop.get("reason", "completed") != "completed":
        print(
            f"Stopped early ({stop['reason']}): "
            f"{stop.get('pairs_remaining', 0)} pair(s) not examined."
        )
    if stop.get("pairs_waiting"):
        print(f"{stop['pairs_waiting']} pair(s) wait for a later run.")
    return 0


def cmd_claims(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum claims --find`` (issue athenaeum#272). READ-ONLY.

    Scans the configured wiki, embeds claim texts via the recall-index
    embedding provider, and prints a YAML report of claims restated across
    distinct entities. Degrades gracefully to an empty report when no
    embedding backend is available.
    """
    from athenaeum.embedding import embed_texts
    from athenaeum.recurring_claims import (
        DEFAULT_THRESHOLD,
        extract_claim_occurrences,
        group_recurring_claims,
        render_report,
    )

    if not args.find:
        print("usage: athenaeum claims --find ...", file=sys.stderr)
        return 2

    knowledge_root = _local_storage.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not _local_storage.probe(wiki_root).is_dir:
        print(f"Wiki root not found: {wiki_root}", file=sys.stderr)
        return 1

    threshold = args.threshold if args.threshold is not None else DEFAULT_THRESHOLD
    # Scan the wiki ONCE: reuse the occurrence list for both the entity count
    # and the grouping pass instead of re-walking the tree (C6).
    from athenaeum.storage import facade_for

    # athenaeum#3919: read-only, it reads the root's store;
    # an invalid storage configuration stops it (athenaeum#4109).
    occurrences = extract_claim_occurrences(facade_for(knowledge_root))
    entities_scanned = len({o.entity_id for o in occurrences})
    groups = group_recurring_claims(
        occurrences, threshold=threshold, embedding_provider=embed_texts
    )
    sys.stdout.write(
        render_report(groups, threshold=threshold, entities_scanned=entities_scanned)
    )
    return 0
