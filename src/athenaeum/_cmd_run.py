# SPDX-License-Identifier: Apache-2.0
"""``athenaeum run`` — execute the librarian pipeline.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum import storage
from athenaeum._cli_shared import (
    DOCS_URL,
    _acquire_or_exit,
    _add_lock_args,
    _positive_int,
    _refuse_external_raw_root,
    _refuse_external_wiki_root,
    compile_wiki_location,
    linked_wiki_refused,
    refresh_index_after_run,
)
from athenaeum.logconf import configure_logging
from athenaeum.registry import upgrade_body_email_index
from athenaeum.storage import dir_view
from athenaeum.storage import local as local_storage

if TYPE_CHECKING:
    from athenaeum.storage import DirView, StorageFacade

#: How long a real ``athenaeum run`` waits for a live holder of the run lock
#: before exiting 75 (EXIT_LOCK_HELD) when neither ``--wait``, the
#: ``ATHENAEUM_LOCK_TIMEOUT`` env var nor ``librarian.lock_timeout`` says
#: (athenaeum#3362). One hour covers the longest triggered compile seen
#: holding the lock. The wait never breaks a holder; only ``--force``
#: does. The wait happens before ``--max-runtime`` starts counting.
RUN_DEFAULT_LOCK_WAIT_SECONDS = 3600.0


def add_run_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum run`` and its flags on *subparsers*."""
    run_parser = subparsers.add_parser("run", help="Run the librarian pipeline")
    run_parser.add_argument(
        "--raw-root",
        type=Path,
        default=None,
        help="Raw intake directory: <knowledge-root>/raw or a folder inside it (the default)",
    )
    run_parser.add_argument(
        "--wiki-root",
        type=Path,
        default=None,
        help="Wiki output directory (default: ~/knowledge/wiki)",
    )
    run_parser.add_argument(
        "--knowledge-root",
        "--path",
        type=Path,
        default=None,
        help="Knowledge git repo root (default: ~/knowledge). "
        "--path is an alias, matching init/status/serve.",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pipeline without writing files or committing",
    )
    run_parser.add_argument(
        "--max-files",
        type=_positive_int,
        default=None,
        help=(
            "Stop after processing this many raw files (default: "
            "ATHENAEUM_MAX_FILES env, then athenaeum.yaml "
            "librarian.max_files, then 50). With --batch-mode every file in this window is claimed "
            "and submitted at once: the entity runtime share stops the applying of results, "
            "but does not bound how many files a batch claims"
        ),
    )
    run_parser.add_argument(
        "--max-api-calls",
        type=_positive_int,
        default=None,
        help=(
            "Maximum estimated API calls per run (default: "
            "ATHENAEUM_MAX_API_CALLS env, then athenaeum.yaml "
            "librarian.max_api_calls, then 800)"
        ),
    )
    run_parser.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        help=(
            "Run-level wall-clock deadline in seconds. On trip the run commits partial progress, "
            "releases the lock, and exits 75 (EXIT_GRACEFUL_PARTIAL, resumable; 124 is reserved "
            "for an external kill, e.g. coreutils timeout, and is never returned by this internal "
            "check) — bounding the WHOLE run incl. the post-compile phases, not just the per-file "
            "loop. The clock starts after the run's set-up: the startup checks, the run-lock "
            "wait, preconditions and the git pull do not count, and the run summary reports "
            "their total as pre_deadline_secs. In batch mode the deadline is checked while "
            "waiting on a batch and between files while applying its results. Default: "
            "ATHENAEUM_MAX_RUNTIME env, then athenaeum.yaml librarian.max_runtime, "
            "then 3600. Pass 0 (or a negative value) to disable the deadline (unbounded run). "
            f"Full exit-code contract: {DOCS_URL}reference/exit-codes.md."
        ),
    )
    run_parser.add_argument(
        "--strict-budget",
        action="store_true",
        help="Exit nonzero (1) when the run trips the API call budget "
        "(the DEGRADED path) instead of the default 0. Opt-in, for "
        "exit-code-based alerting; the warning summary and deferred-work "
        "manifest are written either way. Broader than a zero-progress "
        "refusal (fires on ANY deferral, not just a zero-files one) and "
        "wins if both this and --allow-degraded are set.",
    )
    run_parser.add_argument(
        "--allow-degraded",
        action="store_true",
        help="Exit 0 even when the run stopped early for a resource reason (budget / spend-ceiling "
        "/ entity-share) AND committed ZERO files -- the DEGRADED REFUSAL, which otherwise "
        "exits EXIT_LIBRARIAN_REFUSAL (3) by default so a cron wrapper can tell 'compiled "
        "nothing' apart from success by exit code alone. The 'librarian-run-degraded "
        "reason=... files=0 ...' marker line is still logged at ERROR either way -- this flag "
        "controls only the exit code, not the log line. Opt-in escape hatch for a deliberate "
        "deterministic-phases-only / budget-starved run. --strict-budget takes precedence if "
        "both are set (see its help). Full exit-code contract: "
        f"{DOCS_URL}reference/exit-codes.md.",
    )
    run_parser.add_argument(
        "--batch-mode",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Submit tier-2/tier-3 LLM calls via the Anthropic Messages Batch API at a 50%% token "
        "discount. Latency-tolerant: most batches finish within an hour, 24h worst case — "
        "intended for the nightly run. Results collected but not applied when the run is "
        "stopped are applied by a later run without being paid for again. --no-batch-mode "
        "forces the synchronous path even when "
        "the env/yaml default is on. Default: ATHENAEUM_BATCH_MODE env, then athenaeum.yaml "
        "librarian.batch_mode, then off.",
    )
    run_parser.add_argument(
        "--no-retire",
        dest="retire",
        action="store_false",
        default=None,
        help="Skip the move-then-retire pass: raw auto-memory is neither moved into the wiki nor "
        "deleted from git. Overrides the athenaeum.yaml librarian.retire toggle (default on). "
        f"See {DOCS_URL}guides/upgrading.md.",
    )
    run_parser.add_argument(
        "--no-live-session-guard",
        dest="live_session_guard",
        action="store_false",
        default=None,
        help="Disable the move-then-retire live-session guard: a memory file whose scope's owning "
        "Claude Code session is not provably closed is normally held rather than retired. "
        "Overrides the athenaeum.yaml librarian.live_session_guard toggle (default on). Held "
        "files are always counted and named in the run summary and --dry-run report, never "
        "silently skipped.",
    )
    run_parser.add_argument(
        "--push",
        dest="push_after_run",
        action="store_true",
        default=None,
        help="After a successful run that produced at least one commit, invoke `git push` on the "
        "knowledge repo using the operator's ambient git credentials. Overrides the "
        "athenaeum.yaml librarian.push_after_run toggle (default off). No-op on --dry-run or "
        "when the run produced no commits. A push failure is reported as a non-fatal warning; "
        "commits remain local and the next run retries (`git push` is idempotent).",
    )
    run_parser.add_argument(
        "--pull",
        dest="pull_before_run",
        action="store_true",
        default=None,
        help="Before the run starts, invoke `git pull --ff-only --autostash` on the knowledge repo "
        "using the operator's ambient git credentials, so the run compiles against origin's "
        "latest. Overrides the athenaeum.yaml librarian.pull_before_run toggle (default off). "
        "No-op on --dry-run. A pull failure (e.g. diverged history that --ff-only rejects) is "
        "reported as a non-fatal warning; the run proceeds against the local tree.",
    )
    run_parser.add_argument(
        "--full-compile",
        action="store_true",
        help="Force a whole-corpus auto-memory compile this run, bypassing both the delta gate and "
        "the librarian.full_compile_every_days cadence. Use for an immediate full "
        "reconciliation (e.g. after suspecting delta drift) without waiting for the periodic "
        "backstop.",
    )
    run_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable debug logging",
    )
    run_parser.add_argument(
        "--cluster-only",
        action="store_true",
        help="Only run C2 auto-memory discovery + clustering — skip the "
        "entity tier pipeline. Writes the cluster JSONL report and "
        "exits. Useful for validating the cluster output before C3.",
    )
    run_parser.add_argument(
        "--merge-only",
        action="store_true",
        help="Only run C3 cluster merge — read the canonical cluster "
        "JSONL from the last C2 run and emit wiki/auto-*.md entries. "
        "Skips discovery, clustering, and the entity tier pipeline.",
    )
    run_parser.add_argument(
        "--run-type",
        type=str,
        default=None,
        help="Declare which caller invoked this run, for spend-ledger attribution: `athenaeum "
        "spend --by-provider` groups ledger rows by this value, so an operator can tell a "
        "scheduled nightly compile's burn apart from an interactive session's. Default: "
        "ATHENAEUM_RUN_TYPE env, then 'librarian'. The nightly wrapper — which lives in a "
        "different repo, not this one — is expected to set the env var rather than pass this "
        "flag, since an env var is easier for an external cron/launchd invocation to set; "
        "pass 'librarian-nightly' for that case.",
    )
    _add_lock_args(
        run_parser,
        default_wait_help=f"{RUN_DEFAULT_LOCK_WAIT_SECONDS:.0f} (a real run waits for "
        "a live holder, before --max-runtime starts counting; --wait 0 fails fast; "
        "--dry-run takes no lock). Exit 75 when still held",
    )
    run_parser.set_defaults(func=cmd_run)


def _warn_removed_config_keys(store: StorageFacade) -> None:
    """Print one stderr line per removed config key still set (athenaeum#2686).

    ``load_config`` logs the same keys, but a log line is easy to miss in a
    cron run; this notice is printed regardless of log configuration.
    """
    from athenaeum.config_core import (
        find_removed_env_vars,
        format_removed_env_notice,
        format_removed_key_notice,
        removed_config_keys_in_file,
    )

    for key, reason in removed_config_keys_in_file(store.directory()):
        print(f"WARNING: {format_removed_key_notice(key, reason)}", file=sys.stderr)
    for name, reason in find_removed_env_vars():
        print(f"WARNING: {format_removed_env_notice(name, reason)}", file=sys.stderr)


def _record_intake_roots(store: StorageFacade) -> None:
    """Record the linked ``raw/`` folders into ``storage.intake_roots``, once (athenaeum#3506).

    Only the first real run after upgrade writes anything. A configuration that
    cannot be edited in place is reported and the run goes on: the linked folders
    are then not read until the operator lists them.
    """
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage import AccessDenied, BackendKeyError, local, record_intake_roots

    try:
        record_intake_roots(store.directory())
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except (StorageConfigError, OSError) as exc:
        logging.getLogger(__name__).error(
            "linked intake folders were not recorded, and are not read: %s", exc
        )


@contextmanager
def _step_after_the_run(name: str) -> Iterator[None]:
    """Log when a step after the last phase starts and how long it took (athenaeum#4592):
    one can take minutes, and the first two hold the run lock."""
    from athenaeum.clock import log_step_done, phase_clock

    logging.getLogger(__name__).info("step after the run/%s starts", name)
    start = phase_clock()
    try:
        yield
    finally:
        log_step_done(f"after the run/{name}", start)


def _purge_undo_area(store: StorageFacade, cache_dir: Path | None = None) -> None:
    """Purge undo entries older than the one undo window (athenaeum#3617).

    Runs once per real (non-dry-run) ``athenaeum run``, under the run lock, after the
    run. Never fails the run: a purge that cannot complete is logged and retried by the
    next run, because the purge is idempotent.
    """
    import logging

    from athenaeum.storage import load_config, purge_undo

    log = logging.getLogger(__name__)
    try:
        purged = purge_undo(
            load_config(store.directory()),
            cache_dir=cache_dir,
            before=lambda count: log.info("removing %d expired undo entries", count),
        )
    except Exception as exc:  # noqa: BLE001 - a purge failure must not fail the run
        log.warning("undo-area purge failed (non-fatal): %s", exc)
        return
    if purged:
        log.info("purged %d expired undo entries", len(purged))


def _refresh_status_figures(
    store: StorageFacade,
    open_pages: Callable[[], DirView],
    args: argparse.Namespace,
    started: float,
    rc: int,
) -> None:
    """Keep what a default ``status`` and ``doctor`` show (athenaeum#4255). Not after
    a run its deadline stopped, and never past the deadline."""
    from athenaeum.doctor import refresh_kept_figures
    from athenaeum.librarian import EXIT_GRACEFUL_PARTIAL
    from athenaeum.run_settings import librarian_max_runtime
    from athenaeum.storage import load_config

    if rc == EXIT_GRACEFUL_PARTIAL:
        return
    try:
        pages = open_pages()  # a wiki gone unreadable since never fails a finished run
        budget = args.max_runtime
        if budget is None:
            budget = librarian_max_runtime(load_config(pages.root.parent))
        deadline = started + budget if budget > 0 else None
        refresh_kept_figures(store, pages, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - a figure never fails a run
        logging.getLogger(__name__).warning("status figures not refreshed: %s", type(exc).__name__)


def cmd_run(args: argparse.Namespace) -> int:
    """``athenaeum run``. A file or folder it has no right to ends it with one line."""
    from athenaeum.storage import AccessDenied

    try:
        return _run_command(args)
    except AccessDenied:
        raise
    except PermissionError:
        # No file name: one may carry a value.
        print(
            "error: the run stopped: a file or folder athenaeum needs cannot be read or "
            "written by this account",
            file=sys.stderr,
        )
        return 1


def _run_command(args: argparse.Namespace) -> int:
    from athenaeum.clock import phase_clock
    from athenaeum.librarian import (
        DEFAULT_KNOWLEDGE_ROOT,
        log_phase_done,
        run,
    )

    # Logging (and so timestamps) first; everything below is timed (athenaeum#4159).
    configure_logging(verbose=getattr(args, "verbose", False))
    started = time.monotonic()
    checks = phase_clock()

    # Kill switch (athenaeum#379, athenaeum#2448): `run` performs the same
    # expensive, unattended `claude -p` compile/detect fan-out `session-end`
    # does -- honour the disabled flag BEFORE `load_config` or the run lock,
    # mirroring `cmd_session_end`'s placement (src/athenaeum/_cmd_index.py),
    # and emitting the identical JSON no-op shape with `"command": "run"`.
    #
    # This also covers --dry-run, deliberately: session-end's own kill-switch
    # check already fires unconditionally regardless of --dry-run (see the
    # quiesce-gate comment right below it in cmd_session_end, which notes
    # "--dry-run mutates nothing either way so it gets no exemption here" --
    # the same reasoning applies to the kill switch one gate up). A disabled
    # compile scope means "don't even simulate the pipeline", not merely
    # "don't write its output" -- and the check is free either way, so there
    # is no cost argument for carving out an exemption here that session-end
    # does not grant itself.
    #
    # `run` has no `--cache-dir` flag (unlike `session-end`/`disable`), so
    # resolve_cache_dir's own env/default precedence (ATHENAEUM_CACHE_DIR,
    # then ~/.cache/athenaeum) is what callers get -- same as every other
    # `getattr(args, "cache_dir", None)` call site in this codebase.
    from athenaeum._cli_shared import disabled_noop
    from athenaeum.killswitch import is_disabled

    cache_dir = getattr(args, "cache_dir", None)
    if is_disabled("compile", cache_dir=cache_dir):
        return disabled_noop("run", cache_dir)

    knowledge_root = (args.knowledge_root or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    # athenaeum#3646: one store owns one wiki; refuse before any config read or write.
    refused_wiki = _refuse_external_wiki_root("run", args.wiki_root, knowledge_root)
    if refused_wiki is not None:
        return refused_wiki
    # athenaeum#3919: a store owns its raw intake as it owns its wiki.
    refused_raw = _refuse_external_raw_root("run", args.raw_root, knowledge_root)
    if refused_raw is not None:
        return refused_raw
    if args.wiki_root is None and linked_wiki_refused("run", knowledge_root / "wiki"):
        return 1
    # athenaeum#3919: the run's store, opened from its settings (athenaeum#4109).
    # Settings nobody can read are not "no settings": stop before anything is written.
    try:
        storage.require_usable_config_file(knowledge_root)
    except storage.StorageConfigError as exc:
        print(f"error: {exc}. Nothing was compiled, written or committed.", file=sys.stderr)
        return 1
    store = storage.facade_for(knowledge_root)
    wiki_location: str | None = None
    if args.wiki_root is not None:
        wiki_location = compile_wiki_location("run", store, args.wiki_root)
        if wiki_location is None:
            return 1
    _warn_removed_config_keys(store)
    # athenaeum#3305: a removed access setting still set refuses the run.
    from athenaeum.config_core import (
        format_removed_access_refusal,
        removed_access_settings,
    )
    from athenaeum.storage import load_config as _load_config

    removed_access = removed_access_settings(_load_config(knowledge_root))
    if removed_access:
        print(format_removed_access_refusal(removed_access), file=sys.stderr)
        return 1
    # athenaeum#3170: refuse undeclared vault data before the lock or any write.
    from athenaeum.vault_declaration import refuse_if_undeclared

    refused = refuse_if_undeclared(_load_config(knowledge_root), store)
    if refused is not None:
        return refused
    # athenaeum#3659: refuse a store that still holds a legacy form a registered
    # migrate step can move. With no step registered this opens no store.
    from athenaeum.layout_migrate import refuse_if_migration_pending

    refused = refuse_if_migration_pending(store)
    if refused is not None:
        return refused
    # athenaeum#3919: run() takes the store and locations of it. A --raw-root names a
    # folder inside raw/ or raw/ itself, and any other folder is refused just below;
    # the --wiki-root location was settled when the store opened.
    raw_folder = None
    if args.raw_root is not None:
        raw_root = args.raw_root.expanduser()
        raw_folder = local_storage.subfolder_of(raw_root, knowledge_root / "raw")
        if raw_folder is None:
            # Not a folder inside raw/: only raw/ itself may mean all of the intake.
            # _refuse_external_raw_root above already refused any folder outside raw/,
            # so another location of the store is refused here too, never run over
            # the default raw/ in its place.
            try:
                location = storage.location_of(store, raw_root, "raw")
            except TypeError as exc:
                print(f"error: `run` --raw-root: {exc}", file=sys.stderr)
                return 1
            if location != storage.DEFAULT_ADAPTER_NAME:
                print(
                    f"error: `run` --raw-root {raw_root} is raw location {location!r}, "
                    "not the store's raw/ folder or a folder inside it",
                    file=sys.stderr,
                )
                return 1
    wiki_root = args.wiki_root or (knowledge_root / "wiki")

    # athenaeum#4410: an update that lands from here on cannot reach this run. Before
    # the lock, not after: the wait for it can take an hour, and the modules loaded
    # above are already of the version on disk now.
    from athenaeum.preload import load_own_modules

    load_own_modules()

    # Issue athenaeum#309: a --dry-run reads nothing mutating, so it does NOT take the
    # single-machine run lock. A real run acquires it so overlapping runs
    # (nightly cron + manual) don't race wiki writes or the API-call budget.
    if args.dry_run:
        return run(
            store,
            raw_folder=raw_folder,
            wiki_location=wiki_location,
            dry_run=args.dry_run,
            max_files=args.max_files,
            max_api_calls=args.max_api_calls,
            max_runtime=args.max_runtime,
            cluster_only=getattr(args, "cluster_only", False),
            merge_only=getattr(args, "merge_only", False),
            strict_budget=args.strict_budget,
            allow_degraded=args.allow_degraded,
            batch_mode=args.batch_mode,
            retire=getattr(args, "retire", None),
            live_session_guard=getattr(args, "live_session_guard", None),
            push_after_run=getattr(args, "push_after_run", None),
            pull_before_run=getattr(args, "pull_before_run", None),
            full_compile=getattr(args, "full_compile", False),
            run_type=getattr(args, "run_type", None),
            started_monotonic=started,
        )

    from athenaeum.storage import load_config

    log_phase_done("startup_checks", checks)
    lock_wait = phase_clock()
    lock = _acquire_or_exit(
        store,
        args,
        load_config(knowledge_root),
        default_wait=RUN_DEFAULT_LOCK_WAIT_SECONDS,
    )
    log_phase_done("lock_wait", lock_wait)
    startup = phase_clock()
    if isinstance(lock, int):
        return lock
    try:
        _record_intake_roots(store)
        # athenaeum#4046: so no server has to rebuild the index on every lookup.
        upgrade_body_email_index(store, knowledge_root / "wiki")
        rc = run(
            store,
            raw_folder=raw_folder,
            wiki_location=wiki_location,
            dry_run=args.dry_run,
            max_files=args.max_files,
            max_api_calls=args.max_api_calls,
            max_runtime=args.max_runtime,
            cluster_only=getattr(args, "cluster_only", False),
            merge_only=getattr(args, "merge_only", False),
            strict_budget=args.strict_budget,
            allow_degraded=args.allow_degraded,
            batch_mode=args.batch_mode,
            retire=getattr(args, "retire", None),
            live_session_guard=getattr(args, "live_session_guard", None),
            push_after_run=getattr(args, "push_after_run", None),
            pull_before_run=getattr(args, "pull_before_run", None),
            install_signal_handlers=True,
            full_compile=getattr(args, "full_compile", False),
            run_type=getattr(args, "run_type", None),
            # Issue athenaeum#526 (H10): thread the run lock's heartbeat into the
            # librarian so its per-phase/per-file loop refreshes the lockfile's
            # heartbeat — making heartbeat_age_seconds report progress age, not
            # acquire age, so a healthy long run is never auto-broken.
            heartbeat=lock.heartbeat,
            # Issue athenaeum#712: also thread the lock itself — the finalize
            # phase's verdict-ledger advisor reuses it (single-appender) rather
            # than acquiring a second one. Only ever consulted when
            # librarian.verdict_ledger_enabled is on.
            lock=lock,
            started_monotonic=started,
            startup_clock=startup,
        )
        # Asked for again: this run may have recorded linked intake folders, which a
        # store opened before that does not read.
        store = storage.facade_for(knowledge_root)
        with _step_after_the_run("search index"):
            refresh_index_after_run(store, cache_dir, wiki=wiki_root)
        with _step_after_the_run("undo copies"):
            _purge_undo_area(store, cache_dir)
    finally:
        lock.release()
    # They only read, and can take minutes: nobody waits for the lock meanwhile.
    with _step_after_the_run("status figures"):
        _refresh_status_figures(store, lambda: dir_view(knowledge_root / "wiki"), args, started, rc)
    return rc
