# SPDX-License-Identifier: Apache-2.0
"""``athenaeum subject-population`` — operator CLI over
:mod:`athenaeum.subject_population` (issue athenaeum#1944).

athenaeum#1244's ``subject`` backfill needed a real operator-facing entry
point before the live corpus pass in athenaeum#1945 could run at all:
:mod:`athenaeum.subject_population` is library-only (see its own "CLI
surface: deliberately none" note) and that note explicitly asks a future
issue to pick a name OTHER than ``subject`` — ``tests/test_subject_backfill.py``
pins that literal token absent from the top-level subcommand choices. This
module is that future issue, named ``subject-population``.

**Dry run by default.** The default mode (no ``--from-report``) runs the
LLM-backed collection pass (:func:`athenaeum.subject_population.
build_subject_population_report`) and writes one JSONL row per decision to
``--report`` as soon as it is made — it NEVER writes to the wiki itself,
regardless of any other flag. Writing to the wiki happens only in a
SEPARATE invocation: ``--from-report PATH --apply``, which replays a
previously-collected report at zero LLM spend and constructs no LLM
client at all. The two modes are mutually exclusive by construction
(``--apply`` without ``--from-report``, or ``--from-report`` without
``--apply``, both refuse before doing anything) — there is deliberately no
"collect and apply in one shot" path, because the live collection pass is
the one that spends real tokens and the live apply is the one that touches
the git-tracked knowledge store; keeping them separate invocations is what
lets an interrupted collection run be ``--resume``-d or inspected before
anything is ever written.

**Spend discipline.** Before the collection pass starts, this command
refuses (fail-closed, no override flag) unless the ``classify`` knob
resolves to the ``claude-cli`` subscription provider
(:func:`athenaeum.provider.resolve_provider`) — the live run must never
spend metered API dollars. Once running, :func:`athenaeum.subject_population.
build_subject_population_report`'s ``ceiling_check`` hook is wired to
:func:`athenaeum.spend.ceiling_tripped` against this run's own
:class:`~athenaeum.models.TokenUsage`, checked before every page that would
otherwise reach the confirmer; a trip stops the run cleanly (non-zero exit,
the report already written so far is resumable via ``--resume``).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring.

Layering: L5 (presentation). Imports only stdlib plus sibling L5 helpers
(``_cli_shared``) and, lazily inside the handler functions (this module's
own convention, matching every other ``_cmd_*``), the L2-L4 modules the
two modes actually need (``athenaeum.config``, ``athenaeum.provider``,
``athenaeum.spend``, ``athenaeum.quiesce``, ``athenaeum.wiki_dedupe``,
``athenaeum.subject_population``).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum._cli_shared import _acquire_or_exit, _add_lock_args, _positive_int
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import RunLock
    from athenaeum.subject_population import PageDecision


def _report_stamp() -> str:
    """The UTC timestamp a default report is named by (and the key of its ledger)."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _default_report_path(ts: str) -> Path:
    """``<cache_dir>/1944/subject-population-<UTC ts>.jsonl`` (the issue's
    own default — host-side, never committed, one file per run).

    ``<cache_dir>`` is :func:`athenaeum.config.resolve_cache_dir`'s result
    (``~/.cache/athenaeum`` unless overridden) — that function is the ONE
    place the ``~/.cache/athenaeum`` literal is constructed
    (``tests/test_cache_dir_resolver.py`` pins this), so this helper routes
    through it rather than reconstructing the literal itself.
    """
    from athenaeum.config import resolve_cache_dir

    return resolve_cache_dir(None) / "1944" / f"subject-population-{ts}.jsonl"


def _resolve_knowledge_root(args: argparse.Namespace) -> Path:
    root = (getattr(args, "path", None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    return local.probe(root).resolved


def _read_report_rows(path: Path) -> list["PageDecision"]:
    """Thin re-export of :func:`athenaeum.subject_population.
    read_decision_report` under this module's existing private name --
    that module owns the JSONL row shape (:func:`~athenaeum.
    subject_population.decision_to_row` / ``decision_from_row``) as the
    single source of truth, shared with
    :mod:`athenaeum.coordinate_coverage`'s ``--pairs-from-report`` reader.
    """
    from athenaeum.subject_population import read_decision_report

    return read_decision_report(path)


def _has_history(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> bool:
    """Whether the knowledge root's wiki location keeps a git history."""
    from athenaeum.storage import facade_for

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    facade = facade_for(storage.legacy_path(res, "knowledge_root"))
    return facade.has_history(facade.location_for(None))


def _git_uncommitted_targets(
    store: storage.StoreArg | None,
    paths: list[Path],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[Path]:
    """Return the subset of *paths* with any local git change under
    the store's knowledge root.

    Asks the repository handle (:func:`athenaeum.storage.repository`) rather than
    shelling out to ``git`` here: storage owns every git call. A path that does not
    exist is never reported; every existing one is when there is no repository to ask
    or git itself fails (fail CLOSED, never silently clean).
    """
    from athenaeum.storage import HistoryError, repository

    existing = [p for p in paths if local.probe(p).exists]
    if not existing:
        return []
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    repo = repository(storage.legacy_path(res, "knowledge_root"))
    if repo is None:
        return list(existing)
    try:
        reported = repo.uncommitted(existing)
    except (HistoryError, ValueError):  # git failed, or a path lies outside the repository
        return list(existing)
    dirty = {local.probe(repo.root / rel).resolved for rel in reported}
    return [p for p in existing if local.probe(p).resolved in dirty]


def cmd_subject_population(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum subject-population`` to one of its two mutually
    exclusive modes."""
    if args.from_report is not None:
        if not args.apply:
            print(
                "error: --from-report requires --apply (a report with no "
                "--apply is just a file to read with any other tool; this "
                "command has nothing else to do with it)",
                file=sys.stderr,
            )
            return 2
        return _cmd_apply_from_report(args)
    if args.apply:
        print(
            "error: --apply requires --from-report -- apply is always a "
            "replay of a previously-collected report, never inline with "
            "collection",
            file=sys.stderr,
        )
        return 2
    return _cmd_collect(args)


def _cmd_collect(args: argparse.Namespace) -> int:
    knowledge_root = _resolve_knowledge_root(args)
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).is_dir:
        print(f"error: no wiki directory at {wiki_root}", file=sys.stderr)
        return 1

    from athenaeum.provider import ProviderConfigError, build_llm_client, resolve_provider
    from athenaeum.provider_gate import store_allowed_providers
    from athenaeum.storage import facade_for, load_config

    config = load_config(knowledge_root)
    # athenaeum#3919: the collection reads the wiki through the root's store, not a path.
    store = facade_for(knowledge_root, config)

    try:
        provider = resolve_provider(config, knob="classify")
    except ProviderConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if provider != "claude-cli":
        print(
            "error: athenaeum subject-population refuses to run unless the "
            "'classify' knob resolves to the claude-cli (subscription) "
            f"provider; resolved {provider!r}. There is no override flag -- "
            "the live confirmer pass must never spend metered API dollars.",
            file=sys.stderr,
        )
        return 1

    client = build_llm_client(
        config,
        aspect="compile",
        knob="classify",
        allowed_providers=store_allowed_providers(config),
    )
    if client is None:
        print(
            "error: no LLM client could be constructed for the 'classify' "
            "knob (is the claude-cli binary installed and logged in?)",
            file=sys.stderr,
        )
        return 1

    from athenaeum.models import TokenUsage
    from athenaeum.search import embed_texts
    from athenaeum.spend import ceiling_tripped
    from athenaeum.subject_population import (
        SubjectRegistry,
        build_raw_member_subject_report,
        build_subject_population_report,
        build_tier2_confirm,
        decision_to_row,
    )

    usage = TokenUsage()
    confirm = build_tier2_confirm(client, config=config, usage=usage)

    # Per-process memo keyed on the EXACT (already-normalized) text
    # resolve_same_subject passes the embedder -- resolve_same_subject
    # re-embeds the whole pool for every candidate; this is the only
    # change needed to avoid paying for the same name's vector twice
    # within one run (entity_resolution.py itself is unchanged).
    embed_cache: dict[str, list[float]] = {}

    def memoized_embed(texts: list[str]) -> "list[list[float]] | None":
        missing = [t for t in texts if t not in embed_cache]
        if missing:
            vectors = embed_texts(missing)
            if vectors is None:
                return None
            for text, vector in zip(missing, vectors):
                embed_cache[text] = vector
        return [embed_cache[t] for t in texts]

    # The default report is a ledger of its own kind, keyed by the run's timestamp; a
    # report the operator named (``--report``, ``--resume``) is their file, not store content.
    stamp = _report_stamp()
    named = args.resume or args.report
    report_path = local.probe(named.expanduser()).resolved if named else _default_report_path(stamp)
    prior_decisions = _read_report_rows(report_path) if args.resume else []

    # The report file exists before any work does, as opening it for writing made it.
    append_report_line: Callable[[str], None]
    if named:
        sink = local.export(report_path)
        if args.resume:
            sink.append(b"")
        else:
            sink.write(b"")  # a fresh report replaces a file of that name, as ``open("w")`` did
        append_report_line = sink.append
    else:
        ledger = local.ledger("subject_population_reports", key=stamp)
        if not ledger.ensure_writable():
            raise OSError(f"cannot open the report ledger for {stamp}")
        append_report_line = ledger.append_line

    def ceiling_check() -> str | None:
        return ceiling_tripped(
            usage,
            provider=provider,
            config=config,
            cache_dir=args.cache_dir,
        )

    registry = SubjectRegistry()

    def on_decision(decision: "PageDecision") -> None:
        append_report_line(json.dumps(decision_to_row(decision)) + "\n")

    report = build_subject_population_report(
        store,
        embedder=memoized_embed,
        confirm=confirm,
        config=config,
        registry=registry,
        types=args.types,
        limit=args.limit,
        on_decision=on_decision,
        prior_decisions=prior_decisions,
        ceiling_check=ceiling_check,
    )

    # Issue athenaeum#1946: additive raw-member source, same report/
    # registry/resume/ceiling contract. Runs AFTER the wiki-page pass
    # in this same process so the raw pass's mints continue from
    # wherever the wiki pass's (or a resumed run's) ``registry.next_id``
    # already is -- never a fresh counter that could collide with ids
    # already minted. Only armed by its own flag; omitted, this is a
    # dry-run-by-default no-op exactly like the wiki path.
    if args.include_raw_members is not None:
        raw_report = build_raw_member_subject_report(
            local.probe(args.include_raw_members.expanduser()).resolved,
            store,
            embedder=memoized_embed,
            confirm=confirm,
            config=config,
            registry=registry,
            limit=args.limit,
            on_decision=on_decision,
            prior_decisions=prior_decisions,
            ceiling_check=ceiling_check,
        )
        report.scanned += raw_report.scanned
        report.decisions.extend(raw_report.decisions)
        if raw_report.stopped_reason and not report.stopped_reason:
            report.stopped_reason = raw_report.stopped_reason
            report.stopped_due_to_ceiling = raw_report.stopped_due_to_ceiling

    confirmer_calls = sum(1 for d in report.decisions if d.confirmer_ran)

    if args.json:
        payload: dict[str, Any] = dict(report.counts())
        payload.update(
            {
                "stopped_reason": report.stopped_reason,
                "stopped_due_to_ceiling": report.stopped_due_to_ceiling,
                "report_path": str(report_path),
                "confirmer_calls": confirmer_calls,
                "tokens_used": usage.billable_tokens,
            }
        )
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        counts = report.counts()
        print(f"scanned: {counts['scanned']} page(s) under {wiki_root}")
        print(f"  matched_existing_subject: {counts['matched_existing_subject']}")
        print(f"  minted_new_subject: {counts['minted_new_subject']}")
        print(f"  undeterminable: {counts['undeterminable']}")
        print(f"confirmer calls: {confirmer_calls}, tokens used: {usage.billable_tokens}")
        print(f"report written to: {report_path}")
        if report.stopped_reason:
            print(f"STOPPED EARLY: {report.stopped_reason}")
            print(f"resumable: athenaeum subject-population --resume {report_path}")

    if report.stopped_due_to_ceiling:
        return 3
    return 0


def _cmd_apply_from_report(args: argparse.Namespace) -> int:
    from athenaeum.storage import facade_for

    knowledge_root = _resolve_knowledge_root(args)
    # Held for the whole command, so the page and registry writes below run under the
    # root's open store (athenaeum#3851) rather than whatever the process table kept.
    store = facade_for(knowledge_root)
    if not _has_history(store):
        print(f"error: {knowledge_root} is not a git repository", file=sys.stderr)
        return 1

    lock: "RunLock | int" = _acquire_or_exit(store, args, config=None)
    if isinstance(lock, int):
        return lock

    try:
        report_path = local.probe(args.from_report.expanduser()).resolved
        decisions = _read_report_rows(report_path)
        if not decisions:
            print(f"error: no decisions found in report {report_path}", file=sys.stderr)
            return 1

        from athenaeum.subject_population import RAW_MEMBER_DOMAIN_PREFIX

        wiki_decisions = [
            d for d in decisions if not d.type.startswith(RAW_MEMBER_DOMAIN_PREFIX)
        ]
        raw_decisions = [
            d for d in decisions if d.type.startswith(RAW_MEMBER_DOMAIN_PREFIX)
        ]

        # Issue athenaeum#1946: the git-uncommitted guard below only reaches
        # pages inside the knowledge_root git working tree -- a raw member
        # lives under ~/.claude/projects/<scope>/memory/, outside it (see
        # subject_population.apply_raw_member_subject_population's own
        # docstring). Checking it would be vacuous at best; it is excluded
        # from this check entirely rather than silently "passing".
        target_paths = sorted({d.path for d in wiki_decisions})
        dirty = _git_uncommitted_targets(store, target_paths)
        if dirty:
            print(
                "error: refusing to apply -- the following target page(s) "
                "have uncommitted changes: "
                + ", ".join(str(p) for p in dirty),
                file=sys.stderr,
            )
            return 1

        from athenaeum.quiesce import read_quiesce_state

        if read_quiesce_state(knowledge_root) is None:
            print(
                "warning: no active `athenaeum quiesce` sentinel for "
                f"{knowledge_root} -- applying while the live store may "
                "still be written by another process.",
                file=sys.stderr,
            )

        from athenaeum.subject_population import (
            SUBJECT_REGISTRY_FILENAME,
            SubjectPopulationReport,
            SubjectRegistry,
            apply_raw_member_subject_population,
            apply_subject_population,
        )

        wiki_root = knowledge_root / "wiki"
        registry_path = wiki_root / SUBJECT_REGISTRY_FILENAME
        registry = SubjectRegistry.load(registry_path)
        # Reseed EVERY decision (wiki and raw alike) before either apply
        # runs -- never mints here, only replays ids the original
        # collection pass already decided (issue athenaeum#1946: a retried
        # apply must reuse the same id, never mint a second one).
        for decision in decisions:
            if decision.reason == "minted":
                registry.seed_minted(
                    decision.subject, decision.uid, confirmer_ran=decision.confirmer_ran
                )
            elif decision.reason == "matched":
                registry.record_match(
                    decision.subject, decision.uid, confirmer_ran=decision.confirmer_ran
                )

        wiki_report = SubjectPopulationReport(
            scanned=len(wiki_decisions), decisions=wiki_decisions
        )
        changed = apply_subject_population(wiki_report, registry, store=store)

        raw_rollback_rows: list[dict[str, object]] = []
        if raw_decisions:
            raw_report = SubjectPopulationReport(
                scanned=len(raw_decisions), decisions=raw_decisions
            )
            # Issue athenaeum#1946: registry-write-then-stamp ordering --
            # see apply_raw_member_subject_population's own docstring.
            raw_changed, raw_rollback_rows = apply_raw_member_subject_population(
                raw_report, registry, registry_path=registry_path
            )
            changed += raw_changed

        if args.json:
            sys.stdout.write(
                json.dumps(
                    {
                        "applied_from": str(report_path),
                        "decisions_replayed": len(decisions),
                        "files_changed": changed,
                        "raw_member_rollback_rows": raw_rollback_rows,
                    }
                )
                + "\n"
            )
        else:
            print(f"applied from: {report_path}")
            print(f"decisions replayed: {len(decisions)}")
            print(f"files changed: {changed}")
            if raw_rollback_rows:
                print(f"raw-member rollback rows: {len(raw_rollback_rows)}")
            print("not committed -- the operator commits.")
        return 0
    finally:
        if not isinstance(lock, int):
            lock.release()


def add_subject_population_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum subject-population`` (issue athenaeum#1944).

    Deliberately NOT named ``subject`` -- see this module's docstring and
    ``tests/test_subject_backfill.py::test_subject_is_not_a_known_top_level_command``.
    """
    from athenaeum.wiki_dedupe import DEDUPE_CANDIDATE_TYPES

    parser = subparsers.add_parser(
        "subject-population",
        help="Meaning-based subject: population over the comparator-eligible wiki pages "
        "(concept/reference/principle) -- the operator CLI over athenaeum.subject_population. "
        "Default is dry run (streams a JSONL report); apply happens separately, from that "
        "report, via --from-report PATH --apply.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Where to stream the JSONL decision report (default: "
        "~/.cache/athenaeum/1944/subject-population-<UTC timestamp>.jsonl). "
        "Ignored when --resume is given (the resumed path IS the report "
        "path).",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        metavar="PATH",
        help="Resume a previously-interrupted collection run: read PATH's "
        "existing decision rows, skip those uids, and append new decisions "
        "to the SAME file. Produces a report identical to an uninterrupted "
        "run given the same embedder/confirmer answers.",
    )
    parser.add_argument(
        "--types",
        nargs="+",
        choices=sorted(DEDUPE_CANDIDATE_TYPES),
        default=None,
        help="Restrict the pass to this subset of comparator-eligible "
        "types (default: all three).",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Stop after this many NEWLY-decided pages this run (a "
        "deliberate, zero-error pause -- never counts a replayed "
        "--resume row).",
    )
    parser.add_argument(
        "--include-raw-members",
        type=Path,
        default=None,
        metavar="CLUSTERS_PATH",
        help="Additionally run meaning-based subject population over the raw auto-memory cluster "
        "members named in this clusters JSONL file (see `athenaeum measure "
        "coordinate-coverage --clusters`), additive to the wiki-page pass above -- same "
        "dry-run-by-default, --resume, spend-ceiling, fail-closed, and --from-report --apply "
        "contract. Collection mode only; a replayed --from-report --apply always applies "
        "every row a report carries, wiki or raw, with no separate flag needed.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply a report's decisions to the wiki. Requires "
        "--from-report; refused otherwise. Never used with a fresh "
        "collection run -- apply always replays a report, at zero LLM "
        "spend.",
    )
    parser.add_argument(
        "--from-report",
        type=Path,
        default=None,
        metavar="PATH",
        help="Replay PATH's decisions (zero LLM spend, no LLM client "
        "constructed). Requires --apply; refused otherwise. Refuses unless "
        "--path is a git repository, the run lock can be acquired, and no "
        "target page has uncommitted changes. Warns (does not refuse) when "
        "no `athenaeum quiesce` sentinel is active. Never commits -- the "
        "operator commits.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the spend ledger consulted for the "
        "per-day ceiling (default: ATHENAEUM_CACHE_DIR env or "
        "~/.cache/athenaeum). Collection mode only.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON summary instead of plain text.",
    )
    _add_lock_args(parser)
    parser.set_defaults(func=cmd_subject_population)
