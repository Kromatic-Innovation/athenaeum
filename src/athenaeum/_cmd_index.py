# SPDX-License-Identifier: Apache-2.0
"""``athenaeum {reindex,ingest,session-end,compile,registry}`` — index/compile pipeline.

Five subcommands grouped here because each is a deterministic (mostly no-LLM)
operation over the compiled wiki / search index: rebuild the search index
(``reindex``), on-demand incremental compile (``ingest``), the
change-gated compile+reindex composition used by the
SessionEnd hook (``session-end``), a historical as-of recompile (``compile``),
and the source-handle registry builder (``registry``). None of these run the
full librarian pipeline (that is ``athenaeum run``, see ``_cmd_run.py``).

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
import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from athenaeum import queue_file, storage
from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _iso_date,
    _refuse_unusable_config,
    exit_when_compile_disabled,
    lock_held_exit,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT, resolve_cache_dir
from athenaeum.logconf import configure_logging
from athenaeum.storage import dir_view, facade_for, local

if TYPE_CHECKING:
    from athenaeum.quiesce import QuiesceState
    from athenaeum.reasoning_triggers import TriggerDecision
    from athenaeum.storage import RunLock, StorageFacade



def add_index_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``reindex``, ``compile``, ``registry``,
    ``ingest``, ``session-end``."""

    # reindex command (issue athenaeum#349) — rebuild the search index out-of-band.
    rebuild_parser = subparsers.add_parser(
        "reindex",
        help="Rebuild the search index, per config: FTS5, or vector and the FTS5 index "
        "recall reads beside it. --incremental (default) "
        "applies only the hash-diff delta; --full rebuilds from scratch. The incremental "
        "delta is keyed off each file's whole-content hash, not off how its frontmatter is "
        "parsed, so a page whose on-disk text has not changed since it was last indexed is "
        "hash-matched and skipped even after a parser fix lands -- an index built before the "
        "block-list aliases:/tags: parser fix keeps stale, empty aliases/tags columns for any "
        "page an --incremental run does not otherwise touch. Only --full re-parses every page "
        "from scratch and refills them. To check the result, run `SELECT COUNT(*) FROM wiki "
        "WHERE aliases != ''` against cache-dir/wiki-index.db (swap in tags for the other "
        "column). The vector backend disables onnxruntime's telemetry client at import, "
        "before it can start its background worker thread, to prevent a shutdown-time crash "
        "in that thread.",
    )
    rebuild_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    rebuild_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory (default: ~/.cache/athenaeum)",
    )
    rebuild_parser.add_argument(
        "--backend",
        choices=["fts5", "vector"],
        default=None,
        help="Override configured backend (default: read from athenaeum.yaml). fts5 builds "
        "that index alone; vector builds both.",
    )
    reindex_mode = rebuild_parser.add_mutually_exclusive_group()
    reindex_mode.add_argument(
        "--incremental",
        action="store_true",
        help=(
            "Apply only the changed/added/deleted hash-diff delta. This is the DEFAULT; the flag "
            "makes it explicit."
        ),
    )
    reindex_mode.add_argument(
        "--full",
        action="store_true",
        help=(
            "Wipe and fully rebuild instead of applying only the changed/added/deleted delta. Use "
            "for seeding or after an embedding-model change; default is incremental."
        ),
    )
    rebuild_parser.add_argument(
        "--as-of",
        dest="as_of",
        type=_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="Build an as-of index reflecting the wiki as it stood on this date (pages outside "
        "their [valid_from, valid_until] window then are excluded). Always a full build; "
        "point --cache-dir at a scratch directory so the live index is not overwritten, then "
        "`recall --cache-dir <that>`. Unset = today (the normal live index).",
    )
    _add_lock_args(rebuild_parser)
    rebuild_parser.set_defaults(func=cmd_rebuild_index)

    # compile command (issue athenaeum#359) — compile-as-of. Recompiles a HISTORICAL
    # wiki snapshot as it would have stood on --as-of, into a scratch --out
    # dir. Distinct from slice 3's read-time `recall/reindex --as-of` filter:
    # this RE-RUNS the deterministic C3 blend (resurrecting members expired
    # now but valid then), never touching the live wiki or raw tree.
    compile_parser = subparsers.add_parser(
        "compile",
        help="Recompile a historical wiki snapshot as-of a past date into a scratch --out dir "
        "(compile-as-of). Distinct from the read-time `recall/reindex --as-of` filter — this "
        "re-runs the C3 blend so members expired now but valid then are re-included. "
        "Deterministic (no LLM); never mutates the live wiki or raw tree. The export "
        "is not checked for private values: do not share or sync it as it is.",
    )
    compile_parser.add_argument(
        "--path",
        "--knowledge-root",
        dest="path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    compile_parser.add_argument(
        "--as-of",
        dest="as_of",
        type=_iso_date,
        required=True,
        metavar="YYYY-MM-DD",
        help="Historical date to recompile as of (inclusive). Members whose "
        "validity window had closed on this date (or that carry a tombstone) "
        "are excluded; members expired now but valid then are re-included. "
        "Rewind is valid-time, not transaction-time (see docs §8.7).",
    )
    compile_parser.add_argument(
        "--out",
        dest="out",
        type=Path,
        required=True,
        metavar="DIR",
        help="Scratch directory to write the recompiled wiki into. MUST NOT "
        "be the live wiki/ directory.",
    )
    compile_parser.set_defaults(func=cmd_compile_as_of)

    # registry command (issue athenaeum#453) — compile the source-handle registry.
    # A deterministic, LLM-free read of the wiki tree that emits registry.json
    # (entity uid → handle set) for the fact-mining adapters to consume. Emits
    # a well-formed (possibly empty) registry regardless of how many handles
    # are populated, so the operator-only seed (athenaeum#454) is never a precondition.
    registry_parser = subparsers.add_parser(
        "registry",
        help="Compile the source-handle registry.json (entity uid → handle set) from wiki entity "
        "frontmatter. Deterministic, no LLM; emits a well-formed registry even when no "
        "handles are populated yet.",
    )
    registry_parser.add_argument(
        "--path",
        "--knowledge-root",
        dest="path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    registry_parser.add_argument(
        "--out",
        dest="out",
        type=Path,
        default=None,
        metavar="FILE",
        help="Where to write registry.json (default: <knowledge-root>/"
        "registry.json).",
    )
    registry_parser.add_argument(
        "--stdout",
        action="store_true",
        help="Print the registry JSON to stdout instead of writing a file.",
    )
    registry_parser.set_defaults(func=cmd_registry)

    # ingest command (issue athenaeum#349) — on-demand compile of new/changed raw
    # intake into the wiki. The manual escape hatch that makes a just-
    # remembered fact recallable now, decoupled from the nightly `run`.
    ingest_parser = subparsers.add_parser(
        "ingest",
        help="Compile new/changed raw intake into the wiki on demand. --incremental (default) "
        "compiles only files new/changed since the last ingest; --full recompiles. When a "
        "compile ran, the one-line JSON summary carries phase_durations: each librarian phase "
        "the run reached, with wall_s and cpu_s (process-wide CPU seconds), in run order, "
        "including a run stopped early by its deadline. The summary's new_or_changed counts "
        "compile intake only: raw files not yet in the ingest stamp, leaving out raw/answers/ "
        "(decision-answer records, applied in place and never compiled) and any directory "
        "listed in librarian.non_intake_sources; a second run with no new compile intake "
        "reports 0. A file no phase will compile is not counted: it is counted by reason under "
        "set_aside (reasons: no-source-directory, nested-too-deep, compiled-exempt, "
        "unsupported-format, unclaimed, stuck, never-ingest, not-auto-memory, not-store-intake, "
        "policy-excluded) and logged once; policy-excluded files are counted again when the "
        "config, never-ingest classes or relevance policy change. Files still waiting are "
        "counted by owner under waiting. athenaeum status and doctor show the set-aside counts.",
    )
    ingest_parser.add_argument(
        "--path",
        "--knowledge-root",
        dest="path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge). "
        "--knowledge-root is an alias, matching `run`.",
    )
    ingest_mode = ingest_parser.add_mutually_exclusive_group()
    ingest_mode.add_argument(
        "--incremental",
        dest="incremental",
        action="store_true",
        default=None,
        help="Compile only raw files new/changed since the last successful "
        "ingest (tracked via a content-hash stamp). This is the DEFAULT.",
    )
    ingest_mode.add_argument(
        "--full",
        dest="incremental",
        action="store_false",
        help="Recompile all pending raw intake, ignoring the ingest stamp.",
    )
    ingest_parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="Scope the new/changed detection to one originSessionId (the SessionEnd use-case).",
    )
    ingest_parser.add_argument(
        "--raw",
        action="append",
        nargs="+",
        metavar="PATH|GLOB",
        default=None,
        help="Targeted compile: compile ONLY these raw files, given as paths or globs resolved "
        "against the raw root (<knowledge-root>/raw); repeatable. A path outside the raw root "
        "is refused with a non-zero exit. Any other pending raw file is left untouched and "
        "unstamped, and the corpus-wide phases (wiki-dedupe, name-collision, auto-memory, "
        "page recompile and the other late phases) are skipped. Prints an outcome per named "
        "file (created, updated, retained, dropped, failed, deferred, held, not-found, "
        "not-entity-intake), then refreshes the search index so `recall` finds the result. "
        "With --dry-run it runs the compile in no-write mode (no wiki page, raw deletion, "
        "stamp or index write) and reports the same outcomes; a file that needs an LLM tier "
        "reports would-reach-tier2-3. Cannot be combined with --session, --full, "
        "--incremental, --if-triggered or --evaluate-only.",
    )
    ingest_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the ingest stamp manifest "
        "(default: ~/.cache/athenaeum)",
    )
    ingest_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the compile without writing files, committing, or "
        "updating the ingest stamp.",
    )
    ingest_parser.add_argument(
        "--if-triggered",
        action="store_true",
        help="Additive control signal: before compiling, evaluate the configured reasoning-tier "
        "triggers (backlog file count / bytes, elapsed interval, nightly backstop — "
        "librarian.reasoning_triggers.*) against LIVE state. An answered question or "
        "decision-answer file no completed pass has seen is a trigger too. A run applies "
        "answered questions before compiling. When none fired, does NOT "
        'compile — prints the same one-line JSON summary carrying trigger="none" and exits 0 '
        "(cheap, side-effect-free: no lock taken). When one fired but today's spend already "
        "meets a per-day spending limit, it does not compile either: it prints the same "
        'summary carrying trigger="per-day-spend-limit" and the limit reached, still '
        "applies the answered questions and decision-answer files that need no model call "
        "(a free-text answer and a judgement wait; the run lock is taken only when there "
        "are some), counts what waits in held_for_spend_limit, exits 0 "
        "without calling a model, and logs a WARNING once per accounting "
        "day (the next accounting day runs normally). When one fired and there is room to "
        "spend, runs the normal incremental ingest exactly as without this flag, with the "
        "firing trigger's name in the summary, and — on a clean non-dry-run completion — "
        "advances the reasoning-trigger last-run stamp used by the elapsed-interval and "
        "nightly-backstop checks. A batch due for a poll fires too (batch-poll), as does "
        "a file whose batch error wait has ended (retry-due). "
        "This adds a control signal to the existing on-demand poke; "
        "it is not a second way for data to enter, and it never forces a full recompile "
        "(always --incremental's budgeted, resumable path).",
    )
    ingest_parser.add_argument(
        "--evaluate-only",
        action="store_true",
        help="Lock-free public trigger-evaluation mode: evaluate the configured reasoning-tier "
        "triggers against LIVE state and print the verdict, then exit — NEVER takes "
        ".athenaeum.lock and NEVER compiles, even when a trigger fired (unlike "
        "--if-triggered, which compiles on a fire). Reads the exact same reasoning-trigger "
        "stamp --if-triggered completion writes. Exit codes: 2 = a trigger fired, 0 = none "
        "fired, 1 = an error occurred evaluating (mirrors this repo's dry-run-found-something "
        "ternary, e.g. `athenaeum decay-sweep`/`athenaeum repair`). Prints one JSON line with "
        "fired, trigger, backlog_files, backlog_bytes and seconds_since_last_run; a failed "
        "evaluation also writes its cause to stderr. This is the supported entry point for an "
        "external scheduler: read the JSON `fired` field, since a usage error also exits 2. "
        "Cannot be combined with --if-triggered.",
    )
    key_group = ingest_parser.add_argument_group(
        "key source for a scheduled --if-triggered tick (athenaeum#4163)",
        "Read only when a trigger fired and ANTHROPIC_API_KEY is not already set.",
    )
    key_source = key_group.add_mutually_exclusive_group()
    key_source.add_argument(
        "--key-command",
        metavar="COMMAND",
        default=None,
        help="Run COMMAND (no shell) and use its output as the API key.",
    )
    key_source.add_argument(
        "--key-from-cache",
        action="store_true",
        help="Use the ANTHROPIC_API_KEY cached in <cache-dir>/config.env.",
    )
    ingest_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable debug logging",
    )
    _add_lock_args(ingest_parser)
    ingest_parser.set_defaults(func=cmd_ingest)

    # session-end command (issue athenaeum#350) — the change-gated compile-then-index
    # composition the cwc SessionEnd hook and the nightly-after-librarian path
    # invoke as ONE command: incremental `ingest` of this session's new raw,
    # then an incremental `reindex` so the freshly-compiled wiki pages become
    # recallable. Since athenaeum#1456 the reindex runs when the compile ran OR
    # when the index MANIFEST disagrees with the corpus scan — a page that
    # missed its indexing window is otherwise never reconsidered, because
    # ingest keeps its own separate manifest and reports it as not-new forever.
    # An idle SessionEnd whose index is already current is still a fast no-op
    # with zero LLM cost and no reindex.
    session_end_parser = subparsers.add_parser(
        "session-end",
        help="Change-gated ingest + reindex for SessionEnd: compile this session's new raw intake, "
        "then refresh the index — a fast no-op (no LLM, no reindex) when nothing changed.",
    )
    session_end_parser.add_argument(
        "--path",
        "--knowledge-root",
        dest="path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge). "
        "--knowledge-root is an alias, matching `run`/`ingest`.",
    )
    session_end_mode = session_end_parser.add_mutually_exclusive_group()
    session_end_mode.add_argument(
        "--incremental",
        dest="incremental",
        action="store_true",
        default=None,
        help="Compile only raw new/changed since the last ingest and apply the index delta. This "
        "is the DEFAULT.",
    )
    session_end_mode.add_argument(
        "--full",
        dest="incremental",
        action="store_false",
        help="Force a full recompile of all pending raw intake AND a full "
        "index rebuild (operator escape hatch).",
    )
    session_end_parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="Scope the new/changed detection to one originSessionId "
        "(the SessionEnd use-case).",
    )
    session_end_parser.add_argument(
        "--backend",
        choices=["fts5", "vector"],
        default=None,
        help="Override configured search backend (default: read from "
        "athenaeum.yaml)",
    )
    session_end_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the ingest + index manifests "
        "(default: ~/.cache/athenaeum)",
    )
    session_end_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the compile without writing files, committing, updating the "
        "ingest stamp, or reindexing.",
    )
    # Issue athenaeum#1566: reference determination is a function of the
    # finished TRANSCRIPT, not of the corpus — so a hook that skips
    # `session-end` because no page changed also skips the thing that
    # populates the viewer's `used` column, for every session that did not
    # happen to edit the knowledge base (i.e. most of them). This mode runs
    # ONLY the determination: no ingest, no reindex, no corpus scan, no run
    # lock, no LLM — cheap enough for a SessionEnd hook to call
    # unconditionally, on every session, before it decides whether the
    # full change-gated pass is warranted.
    session_end_parser.add_argument(
        "--references-only",
        nargs="?",
        const="",
        default=None,
        metavar="SESSION",
        help="Run ONLY reference determination for SESSION (or --session) and "
        "exit: no ingest, no reindex, no corpus scan, no run lock. Cheap "
        "enough for a SessionEnd hook to call unconditionally. Prints a "
        "one-line JSON status and exits non-zero when determination was "
        "owed but could not be produced (never fatal to the hook's own work).",
    )
    session_end_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable debug logging",
    )
    _add_lock_args(session_end_parser)
    session_end_parser.set_defaults(func=cmd_session_end)


def _reindex_summary(
    command: str,
    backend: str,
    mode: str,
    pages: int,
    t0: float,
    exit_code: int,
) -> None:
    """Print the one-line JSON reindex summary (issue athenaeum#349, counts+duration)."""
    import json
    import time

    print(
        json.dumps(
            {
                "command": command,
                "backend": backend,
                "mode": mode,
                "pages": pages,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "exit_code": exit_code,
            }
        )
    )


def cmd_compile_as_of(args: argparse.Namespace) -> int:
    """Issue athenaeum#359: recompile a historical wiki snapshot as-of a past date.

    Re-runs the deterministic C3 blend (no LLM) with ``--as-of`` threaded into
    the per-member active predicate, writing to ``--out``. Never mutates the
    live wiki or raw tree. Distinct from slice 3's read-time filter — see
    :func:`athenaeum.merge.compile_as_of`.
    """
    from athenaeum.merge import compile_as_of
    from athenaeum.storage import facade_for, load_config

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    if not local.probe(wiki_root).exists:
        print(f"Wiki directory not found: {wiki_root}", file=sys.stderr)
        return 1

    as_of = args.as_of
    out_dir = local.probe(args.out.expanduser()).resolved
    if out_dir == local.probe(wiki_root.expanduser()).resolved:
        print(
            "--out must not be the live wiki directory; point it at a scratch "
            f"path (got {out_dir})",
            file=sys.stderr,
        )
        return 1

    cfg = load_config(knowledge_root)
    try:
        entries = compile_as_of(
            facade_for(knowledge_root), as_of, storage.dir_view(out_dir), config=cfg
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(
        f"Recompiled {len(entries)} wiki entr"
        f"{'y' if len(entries) == 1 else 'ies'} as of "
        f"{as_of.isoformat()} into {out_dir} "
        "(compile-as-of; live wiki untouched)"
    )
    # athenaeum#4003: the export is not one of the writes that move values off a page.
    print(
        f"warning: {out_dir} is not checked for private values; do not share or sync it "
        "as it is",
        file=sys.stderr,
    )
    return 0


def cmd_registry(args: argparse.Namespace) -> int:
    """Issue athenaeum#453: compile the source-handle registry.json.

    Deterministic, LLM-free read of the wiki tree into an ``entity uid →
    handle set`` index. A missing wiki dir or zero populated handles is not
    an error — it yields a well-formed empty registry (issue athenaeum#453/#454: the
    seed lands later and must not gate the builder).
    """
    from athenaeum.registry import (
        BODY_EMAIL_INDEX_NAME,
        body_email_index_state,
        body_email_retry_state,
        build_body_email_index,
        build_registry,
        prune_body_email_index,
        render_registry,
    )

    knowledge_root = local.probe(args.path.expanduser()).resolved
    # athenaeum#3919: the readers take the root's store;
    # an invalid storage configuration stops it (athenaeum#4109).
    store = facade_for(knowledge_root)
    registry = build_registry(store)
    text = render_registry(registry)

    if args.stdout:
        sys.stdout.write(text)
        return 0

    # athenaeum#3850: the registry and the stale-sidecar sweep are writes; open the
    # store so they resolve to it. facade_for loads the root's configuration itself
    # (config=None) and keeps the facade in its process-level table, so it stays open
    # for the rest of the command although the result is not kept here.
    facade_for(knowledge_root)

    out_path = (
        local.probe(args.out.expanduser()).resolved
        if args.out is not None
        else knowledge_root / "registry.json"
    )
    if out_path.is_relative_to(knowledge_root):
        dir_view(out_path.parent).files.put(out_path.name, text.encode("utf-8"))
    else:
        # An operator-named file outside the knowledge root: no store owns it.
        local.export(out_path).write(text)
    # athenaeum#2714: page-body address sidecar, built in the same pass so an
    # email-shaped recall can fall back to it without scanning bodies per query.
    # athenaeum#3477: it is a private cache file (the ``body_email_index`` kind), not a
    # file beside ``registry.json``, and is rebuilt on each machine.
    # The old copy is removed before the new write, so it goes even if the write fails.
    for stale_dir in dict.fromkeys((out_path.parent, knowledge_root)):
        if stale_dir.is_relative_to(knowledge_root):
            removed = dir_view(stale_dir).files.delete(BODY_EMAIL_INDEX_NAME)
        else:
            # An operator-named directory outside the knowledge root: no store owns it.
            removed = local.export(stale_dir / BODY_EMAIL_INDEX_NAME).delete()
        if removed:
            print(
                f"Removed {stale_dir / BODY_EMAIL_INDEX_NAME}: "
                "the body-address index now lives in the cache"
            )
    sidecar = body_email_index_state(knowledge_root / "wiki")
    refused: list[str] = []
    read: list[str] = []
    built = build_body_email_index(store, refused, read)
    if not read and not refused:
        print(
            "warning: no wiki page could be read; the body-address index was not "
            "rewritten, so entries from the earlier index remain",
            file=sys.stderr,
        )
    elif refused:
        wiki = knowledge_root / "wiki"
        had_file = local.probe(body_email_index_state(wiki).path).is_file
        left = prune_body_email_index(wiki)
        unusable = (
            "the earlier index could not be read and was emptied"
            if had_file
            else "there is no earlier index to keep"
        )
        kept = (
            unusable
            if left is None
            else f"the earlier index is kept, without the pages that are gone "
            f"({left} address(es) remain)"
        )
        print(
            f"warning: {len(refused)} page(s) were refused: {', '.join(refused)}. The "
            f"body-address index was not rebuilt; {kept}",
            file=sys.stderr,
        )
    else:
        sidecar.put(built, expect=local.ANY)
        body_email_retry_state(knowledge_root / "wiki").delete()
    # The unkeyed file of an older version may still name erased people. It stays,
    # emptied, as the mark that tells another root on this machine to build its own.
    unkeyed = local.state("body_email_index_unkeyed")
    if local.probe(unkeyed.path).is_file:
        unkeyed.put({"version": 1, "addresses": {}}, expect=local.ANY)
    print(
        f"Wrote {registry['entity_count']} entit"
        f"{'y' if registry['entity_count'] == 1 else 'ies'} with source handles "
        f"to {out_path}"
    )
    return 0


def _rebuild_off_corpus_index_if_live(
    config: dict,
    store: StorageFacade,
    cache_dir: Path,
    as_of: object,
    incremental: bool,
) -> None:
    """Keep the off-corpus index shard current alongside `athenaeum reindex`
    (issue athenaeum#984 Wiring AC) — the same hook `athenaeum.librarian.reindex`
    carries for `session-end`/`run`, duplicated here because this command
    does not go through `librarian.reindex()`. A strict no-op when
    `off_corpus.enabled` is unset (the default) or *as_of* is set (a historical rewind index has no
    off-corpus-shard counterpart in this issue's scope).
    """
    if as_of is not None:
        return
    from athenaeum import off_corpus
    from athenaeum.search import build_fts5_index, build_vector_index

    off_corpus.build_off_corpus_index(
        config,
        store,
        cache_dir,
        build_fts5_index=build_fts5_index,
        build_vector_index=build_vector_index,
        incremental=incremental,
    )


def cmd_rebuild_index(args: argparse.Namespace) -> int:
    import time

    from athenaeum.recall_settings import resolve_search_backend
    from athenaeum.search import IndexBusy, refresh_search_indexes
    from athenaeum.storage import load_config

    # Issue athenaeum#349: `reindex` is the canonical name (the `rebuild-index`
    # back-compat alias that used to route here was removed, athenaeum#2459).
    command = "reindex"
    t0 = time.monotonic()

    knowledge_root = local.probe(args.path.expanduser()).resolved
    wiki_root = knowledge_root / "wiki"
    cache_dir = local.probe(resolve_cache_dir(args.cache_dir)).resolved

    if not local.probe(wiki_root).exists:
        print(f"Wiki directory not found: {wiki_root}", file=sys.stderr)
        return 1

    cfg = load_config(knowledge_root)
    # An index built on the defaults holds what the settings leave out.
    unusable = _refuse_unusable_config(cfg)
    if unusable is not None:
        return unusable
    # athenaeum#3919: the pull and the index builds read the root's store, opened from
    # its settings (athenaeum#4109); one that cannot be opened stops the command.
    store = facade_for(knowledge_root, cfg)
    if args.backend is not None:
        backend = args.backend
    else:
        # Issue athenaeum#2458: one resolution rule, `resolve_search_backend`.
        backend = resolve_search_backend(cfg)

    # Issue athenaeum#2621: pull read-only mounts before building; a failed
    # pull is reported and the last good copy is indexed.
    # An as-of rewind reads the past and pulls nothing.
    if getattr(args, "as_of", None) is None:
        from athenaeum.librarian import pull_read_only_surfaces

        for _surface, _ok in pull_read_only_surfaces(store, cfg).items():
            if not _ok:
                print(
                    f"[warn] pull of read-only surface {_surface!r} failed; "
                    "indexing the last good copy.",
                    file=sys.stderr,
                )
    incremental = not getattr(args, "full", False)

    # Issue athenaeum#308: an as-of index reflects a past date's validity windows and is
    # always a FULL build (a historical snapshot has no manifest to diff), so it
    # reports "full" regardless of the incremental default.
    as_of = getattr(args, "as_of", None)
    as_of_note = f" as of {as_of.isoformat()}" if as_of is not None else ""
    mode = "full" if (not incremental or as_of is not None) else "incremental"

    local.ensure_cache_root(cache_dir)

    # Rebuilding the index always writes — acquire the run lock so it can't
    # race a concurrent `run` rebuilding the same index (issue athenaeum#309).
    lock = _acquire_or_exit(storage.facade_for(knowledge_root), args, cfg)
    if isinstance(lock, int):
        return lock
    # Issue athenaeum#3320: this command is one of the two owners of the full
    # rebuild a session end defers (the other is the nightly `run`), so it
    # records the attempt and clears the marker when the build completes. An
    # as-of build is a historical snapshot, not the current index, and an
    # unknown backend builds nothing, so neither is tracked.
    from athenaeum.librarian import full_rebuild_tracking

    tracking: contextlib.AbstractContextManager[bool | None] = (
        full_rebuild_tracking(cache_dir, config=cfg, backend=backend, incremental=incremental)
        if as_of is None and backend in ("vector", "fts5")
        else contextlib.nullcontext()
    )
    try:
        # athenaeum#4295: the indexes uid look-ups read, so no caller waits on a cold one.
        if as_of is None:
            from athenaeum.identity_resolution import warm_record_indexes
            from athenaeum.storage import content_reader_for, resolve_locator_surfaces

            warm_record_indexes(
                store,
                cfg,
                surfaces=resolve_locator_surfaces(knowledge_root, cfg),
                reader=content_reader_for(knowledge_root, cfg),
                cache_dir=cache_dir,
            )
        with tracking as force_full:
            if force_full:
                # The previous tracked attempt never finished, so the index may
                # be partial under a manifest that reads as reusable.
                incremental = False
                mode = "full"
            if backend in ("vector", "fts5"):
                built = refresh_search_indexes(
                    store,
                    cache_dir,
                    backend=backend,
                    config=cfg,
                    incremental=not getattr(args, "full", False),
                    force_full=bool(force_full),
                    as_of=as_of,
                )
                if built.vector_unavailable is not None:
                    # Issue athenaeum#2592: the shipped `athenaeum.yaml` comment
                    # promises that a default install without [chromadb] degrades
                    # to fts5 with one warning, no traceback. `VectorBackend.query`
                    # honors that at query time; so does this command, loudly, or a
                    # fresh install would have no index for the fallback to read.
                    print(
                        f'[warn] search_backend="vector" is configured but '
                        f"chromadb is not installed ({built.vector_unavailable}); falling "
                        "back to the fts5 backend for this reindex -- install the "
                        "vector extra (pip install athenaeum[vector]) for "
                        "semantic search.",
                        file=sys.stderr,
                    )
                    backend = built.backend
                if built.policy_problem is not None:
                    print(
                        "[warn] relevance-policy.md cannot be read, so raw intake notes "
                        "are left out of the search index until it is fixed: "
                        f"{built.policy_problem}",
                        file=sys.stderr,
                    )
                _rebuild_off_corpus_index_if_live(
                    cfg, store, cache_dir, as_of, incremental
                )
                label = "Vector" if backend == "vector" else "FTS5"
                print(
                    f"{label} index rebuilt{as_of_note} ({mode}): {built.pages} pages "
                    f"(wiki + {built.extra_roots} extra root(s))"
                )
                _reindex_summary(command, backend, mode, built.pages, t0, 0)
                return 0

            print(f"Unknown search backend: {backend}", file=sys.stderr)
            _reindex_summary(command, backend, mode, 0, t0, 1)
            return 1
    except IndexBusy as exc:
        return lock_held_exit(exc)
    finally:
        lock.release()


def _refresh_ingest_figures(
    args: argparse.Namespace, cfg: dict[str, Any], started: float, *, before_work: bool = False
) -> bool:
    """Around an ``ingest``, keep what a default ``status`` and ``doctor`` show under
    a day old (athenaeum#4255). Return whether a measurement was started. Never past
    the run's deadline, never fatal."""
    import logging

    try:
        from athenaeum.doctor import refresh_kept_figures
        from athenaeum.run_settings import librarian_max_runtime

        knowledge_root = (
            local.probe(args.path.expanduser()).resolved if args.path else DEFAULT_KNOWLEDGE_ROOT
        )
        budget = librarian_max_runtime(cfg)
        return refresh_kept_figures(
            facade_for(knowledge_root, cfg),
            dir_view(knowledge_root / "wiki"),
            deadline=started + budget if budget > 0 else None,
            only_if_stale=not before_work,
            before_work=before_work,
        )
    except Exception as exc:  # noqa: BLE001 - a figure never fails a tick
        logging.getLogger(__name__).warning("status figures not refreshed: %s", type(exc).__name__)
        return False


@exit_when_compile_disabled("ingest")
def cmd_ingest(args: argparse.Namespace) -> int:
    """On-demand compile of new/changed raw intake (issue athenaeum#349).

    Thin CLI wrapper over :func:`athenaeum.librarian.ingest` — the single
    reusable incremental-ingest engine the SessionEnd path (athenaeum#350) also calls.
    Acquires the shared run lock (single-flight, athenaeum#309) around the compile,
    prints a one-line JSON summary (counts + duration), and exits non-zero
    when the underlying compile fails.

    ``--if-triggered`` (issue athenaeum#909) is an ADDITIVE control signal on this
    SAME command, not a second entry point — see :func:`_evaluate_ingest_trigger`.
    When given and no configured trigger fired, this function returns BEFORE
    the lock-acquire block below: no lock, no ``ingest()`` call, no mutation.

    ``--evaluate-only`` (issue athenaeum#1001) is a further, SEPARATE mode:
    evaluate and report the verdict but NEVER compile, even on a fire — see
    :func:`_cmd_ingest_evaluate_only`, dispatched immediately below before
    any of the ``--if-triggered``/``--full`` validation.
    """
    import json
    import logging
    import time

    started = time.monotonic()

    from athenaeum._cli_shared import refresh_index_after_run
    from athenaeum.killswitch import DisabledError
    from athenaeum.librarian import (
        DEFAULT_KNOWLEDGE_ROOT,
        EXIT_GRACEFUL_PARTIAL,
        RawTargetError,
        ingest,
        librarian_run_type,
    )
    from athenaeum.spend import RUN_TYPE_LIBRARIAN_TRIGGERED
    from athenaeum.storage import load_config

    configure_logging(verbose=getattr(args, "verbose", False))

    knowledge_root = (
        local.probe(args.path.expanduser()).resolved if args.path else DEFAULT_KNOWLEDGE_ROOT
    )
    wiki_root = knowledge_root / "wiki"

    # Issue athenaeum#1001: --evaluate-only is a SEPARATE lock-free public
    # mode, not a variant of --if-triggered's fire-then-compile behaviour —
    # it returns here, before the --incremental/--full validation below, the
    # lock-acquire block, and any call to ingest(). See
    # :func:`_cmd_ingest_evaluate_only`.
    raw_targets: list[str] | None = None
    if getattr(args, "raw", None):
        raw_targets = [t for group in args.raw for t in group]
        conflicts = [
            flag
            for flag, given in (
                ("--session", args.session is not None),
                ("--full/--incremental", args.incremental is not None),
                ("--if-triggered", getattr(args, "if_triggered", False)),
                ("--evaluate-only", getattr(args, "evaluate_only", False)),
            )
            if given
        ]
        if conflicts:
            print(
                f"error: --raw cannot be combined with {', '.join(conflicts)} — "
                "it compiles exactly the named files (issue athenaeum#3223).",
                file=sys.stderr,
            )
            return 1

    if getattr(args, "evaluate_only", False):
        return _cmd_ingest_evaluate_only(args, storage.facade_for(knowledge_root))

    # Default incremental: neither flag → None → True; --full → False.
    incremental = True if args.incremental is None else args.incremental

    # Issue athenaeum#909 (AC4/D7): a triggered run is a budgeted, resumable,
    # INCREMENTAL run — never a full recompile. ``--full`` and
    # ``--if-triggered`` are independent argparse flags (not a mutually
    # exclusive group — ``--full`` is meaningful without ``--if-triggered``
    # too), so this combination is otherwise silently reachable. Reject it
    # loudly rather than either silently downgrading ``--full`` (surprising:
    # the operator explicitly asked for it) or silently honoring it (the one
    # thing every trigger must never do).
    if getattr(args, "if_triggered", False) and not incremental:
        print(
            "error: --if-triggered cannot be combined with --full — a "
            "triggered run is always incremental (issue athenaeum#909); pass "
            "--full-compile to `athenaeum run` for an explicit full "
            "reconciliation instead.",
            file=sys.stderr,
        )
        return 1

    if (
        getattr(args, "key_command", None) or getattr(args, "key_from_cache", False)
    ) and not getattr(args, "if_triggered", False):
        print(
            "error: --key-command and --key-from-cache require --if-triggered",
            file=sys.stderr,
        )
        return 1

    from athenaeum.storage import LockHeld, UndeclaredVaultDataError

    try:
        cfg = load_config(knowledge_root)
    except (LockHeld, UndeclaredVaultDataError):
        raise  # cli.main gives these their own exit codes (75 and 2)
    except Exception as exc:
        if not getattr(args, "if_triggered", False):
            raise
        return _trigger_evaluation_failed("if-triggered", exc)

    # Issue athenaeum#909: on-demand (no --if-triggered, the pre-existing default
    # behaviour, UNCHANGED) always compiles. With --if-triggered, evaluate the
    # configured triggers against LIVE state FIRST — cheap (one directory
    # listing + one small stamp read + one quiesce-sentinel read, issue
    # athenaeum#1898), side-effect-free, and deliberately BEFORE the
    # lock-acquire below so a "nothing fired" evaluation never contends for
    # the run lock at all.
    trigger_reason = "on-demand"
    # Issue athenaeum#3146: the spend-ledger run type. ``None`` (a plain
    # ``athenaeum ingest``) keeps the pre-existing resolution inside ``run()``
    # — env ``ATHENAEUM_RUN_TYPE`` > ``librarian`` — byte-identical to before.
    # Only a FIRED trigger sets it, below.
    run_type: str | None = None
    if getattr(args, "if_triggered", False):
        # athenaeum#3919: the store (the root's own raw intake) is what the evaluation reads.
        try:
            trigger_store = facade_for(knowledge_root, cfg)
            looked: list[_Answers] = []
            decision, quiesce_state, _facts = _evaluate_ingest_trigger(
                trigger_store, cfg, args.cache_dir, looked
            )
        except (DisabledError, LockHeld, UndeclaredVaultDataError):
            raise
        except Exception as exc:  # noqa: BLE001 — a scheduled tick must say why
            return _trigger_evaluation_failed("if-triggered", exc)
        trigger_reason = decision.reason
        # Issue athenaeum#3406: a trigger that fired cannot compile anything once
        # today's spend already meets a per-day limit -- the run would take the
        # lock, run every phase, defer every file and exit 3, on every tick
        # until the accounting day rolls. Report it as its own outcome instead.
        # A dry run never hit the ceiling, so it skips the check. The check is
        # an optimisation over the old path: any failure in it (provider,
        # ledger, accounting day, notice marker) fails open to that path.
        spend_limit: str | None = None
        if decision.fired and not args.dry_run:
            try:
                spend_limit = _per_day_limit_reached(trigger_store, cfg)
                if spend_limit is not None:
                    _log_spend_limit_once(spend_limit, cfg, args.cache_dir)
            except Exception as exc:  # noqa: BLE001 — fail open to the run path
                logging.getLogger(__name__).debug(
                    "per-day spend-limit check failed, running as before: %s", exc
                )
                spend_limit = None
        if spend_limit is not None:
            trigger_reason = SPEND_LIMIT_TRIGGER_REASON
        if not decision.fired or spend_limit is not None:
            # Issue athenaeum#1898: `trigger_reason` used to be redundant here —
            # `evaluate_triggers` had exactly one non-firing reason ("none"),
            # so a hardcoded literal and the variable always agreed. Now that
            # "quiesced" is a second non-firing reason, the literal would go
            # silently dishonest for that case; use the variable so
            # `"trigger"` always names the REAL reason (still "none" for the
            # ordinary no-trigger-configured case — this summary shape is
            # otherwise byte-for-byte unchanged).
            noop_summary: dict[str, object] = {
                "command": "ingest",
                "mode": "incremental" if incremental else "full",
                "new_or_changed": 0,
                "compiled": 0,
                "noop": True,
                "duration_ms": 0,
                "exit_code": 0,
                "trigger": trigger_reason,
            }
            closed = queue_file.problem_beside(
                knowledge_root / "wiki" / queue_file.QUESTIONS_FILE
            )
            if closed is not None:
                noop_summary["queue_unreadable"] = str(closed)
            if trigger_reason == "quiesced" and quiesce_state is not None:
                from athenaeum.clock import now_iso

                expires_at_iso = now_iso(quiesce_state.expires_at)
                noop_summary["quiesce_holder"] = quiesce_state.holder
                noop_summary["quiesce_expires_at"] = expires_at_iso
                logging.getLogger(__name__).info(
                    "ingest --if-triggered quiesced: holder=%s expires_at=%s",
                    quiesce_state.holder,
                    expires_at_iso,
                )
            if spend_limit is not None:
                noop_summary["spend_limit"] = spend_limit
                # Answers that need no model call do not wait for tomorrow.
                found = looked[-1] if looked else _answers_to_apply(
                    local.probe(args.path.expanduser()).resolved, args.cache_dir
                )
                left = found.spend_held
                if raw_targets is None:
                    answered = _answers_under_limit(args, cfg, found)
                    if answered is not None:
                        noop_summary["answers"] = answered
                        left = _spend_held(_answer_stamp(args.cache_dir))
                noop_summary["held_for_spend_limit"] = {
                    "compile": True,
                    "answered_questions": len(left[0]),
                    "decision_files": len(left[1]),
                }
            if args.session is not None:
                noop_summary["session"] = args.session
            print(json.dumps(noop_summary))
            if not args.dry_run and trigger_reason != "quiesced":
                _refresh_ingest_figures(args, cfg, started)
            return 0
        # The trigger fired and this run will compile: tag its spend
        # ``librarian-triggered`` unless ATHENAEUM_RUN_TYPE names something
        # else (same precedence as every other librarian run type).
        run_type = librarian_run_type(cfg, default=RUN_TYPE_LIBRARIAN_TRIGGERED)

    # athenaeum#4163: a scheduled tick reads the LLM key only here, after a
    # trigger fired, and before the lock so a slow key command never holds it.
    tick_key: str | None = None
    key_command = getattr(args, "key_command", None)
    if (key_command or getattr(args, "key_from_cache", False)) and not os.environ.get(
        "ANTHROPIC_API_KEY"
    ):
        from athenaeum.schedule_interval import KeyResolutionError, resolve_tick_key

        try:
            tick_key = resolve_tick_key(args.cache_dir, key_command)
        except KeyResolutionError as exc:
            print(f"athenaeum ingest: error: {exc}", file=sys.stderr)
            return 1

    # Issue athenaeum#309 single-flight: a real compile mutates wiki/ and shares the
    # nightly-run lock. A --dry-run reads only, so it does not take the lock.
    lock: RunLock | int | None = None
    if not args.dry_run:
        lock = _acquire_or_exit(storage.facade_for(knowledge_root), args, cfg)
        if isinstance(lock, int):
            return lock
    answers_summary: dict[str, Any] | None = None
    try:
        if tick_key is not None:
            os.environ["ANTHROPIC_API_KEY"] = tick_key
        # athenaeum#3919: the one store the compile and the refresh run under. Opened
        # here so a storage configuration that cannot be opened is reported as below.
        store = facade_for(knowledge_root, cfg)
        # athenaeum#4046: an upgraded machine gets its body-address index from a run
        # that compiles. A store is opened only when the index has to be built.
        if not args.dry_run:
            from athenaeum.registry import (
                body_email_index_needs_build,
                upgrade_body_email_index,
            )

            try:
                if body_email_index_needs_build(wiki_root):
                    upgrade_body_email_index(store, wiki_root)
            except Exception as exc:  # noqa: BLE001 - never stop or fail a tick
                logging.getLogger(__name__).warning(
                    "body-address index was not built: %s", type(exc).__name__
                )
        # athenaeum#4242: answered questions first, under this lock, and before
        # the unchanged-intake shortcut inside ``ingest``.
        run_limit: dict[str, Any] = {}  # run() keywords (max_runtime)
        if lock is not None and not isinstance(lock, int) and raw_targets is None:
            from athenaeum.run_settings import librarian_max_runtime

            limit = librarian_max_runtime(cfg)
            answers_started = time.monotonic()
            answers_summary = _apply_answers(
                args,
                cfg,
                lock=lock,
                every_time=not getattr(args, "if_triggered", False),
                deadline=answers_started + limit * _ANSWER_TIME_SHARE if limit > 0 else None,
                # Half of that, so answer files never crowd out the questions.
                files_deadline=(
                    answers_started + limit * _ANSWER_TIME_SHARE / 2 if limit > 0 else None
                ),
            )
            if answers_summary is not None and limit > 0:
                run_limit["max_runtime"] = max(1, limit - int(time.monotonic() - answers_started))
        # athenaeum#4255: ticks that each end at their deadline never reach the
        # measurement after the compile. The time it takes comes out of this tick's.
        clock: dict[str, Any] = {}
        if (
            not args.dry_run
            and raw_targets is None
            and _refresh_ingest_figures(args, cfg, started, before_work=True)
        ):
            clock["started_monotonic"] = started
            run_limit.clear()  # counted from the tick's start, answers included
        # athenaeum#4410: a compile is not reached by an update that lands during it.
        # ``ingest`` calls it once it knows there is one; a targeted compile always is.
        from athenaeum.preload import load_own_modules

        if raw_targets is not None:
            load_own_modules()
        result = ingest(
            **clock,
            before_compile=load_own_modules,
            poll_due=trigger_reason == "batch-poll",
            store=store,
            incremental=incremental,
            session=args.session,
            cache_dir=args.cache_dir,
            config=cfg,
            dry_run=args.dry_run,
            install_signal_handlers=not args.dry_run,
            # Issue athenaeum#1230: thread the run lock's heartbeat through the
            # SAME way _cmd_run.py's H10 fix (athenaeum#526) does — `ingest`
            # forwards **run_kwargs straight into `run()`, which already
            # ticks `ctx.heartbeat` at phase/per-file boundaries. Without
            # this, a long on-demand ingest's heartbeat age equals its total
            # wall time, so a healthy multi-hour compile looks progressively
            # more "wedged" to a contending `acquire`'s `break_stale_after`
            # check. `lock` is guaranteed non-None here (dry-run returns
            # before this block acquires one).
            heartbeat=lock.heartbeat if lock is not None and not isinstance(lock, int) else None,
            run_type=run_type,
            raw_targets=raw_targets,
            **run_limit,
        )
        if raw_targets is not None and not args.dry_run:
            # Issue athenaeum#3223: the same refresh `run` does, shared, so a page
            # this run wrote is recallable without another command. Inside the
            # lock, as `run` does it; a dry run writes no index.
            refresh_index_after_run(
                store, args.cache_dir, command="ingest", only_update=True
            )
    except RawTargetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except LockHeld:
        # athenaeum#3362: a refused lock is "retry later" (75, converted in
        # cli.main), never the generic exit 1 below.
        raise
    except DisabledError:
        # athenaeum#3374: the kill switch is a no-op exit, not a failure;
        # `exit_when_compile_disabled` on this command turns it into one.
        raise
    except Exception as exc:  # noqa: BLE001 — surface a clean JSON error line
        print(
            json.dumps(
                {
                    "command": "ingest",
                    "error": f"{type(exc).__name__}: {exc}",
                    "exit_code": 1,
                }
            )
        )
        return 1
    finally:
        if tick_key is not None:
            os.environ.pop("ANTHROPIC_API_KEY", None)
        if lock is not None and not isinstance(lock, int):
            lock.release()

    summary = result.summary()
    if answers_summary is not None:
        summary["answers"] = answers_summary
    if getattr(args, "if_triggered", False):
        summary["trigger"] = trigger_reason
        # Issue athenaeum#909 (D4): advance the reasoning-trigger last-run stamp,
        # which resets BOTH the elapsed-interval and nightly-backstop clocks, on
        # a real (non-dry-run) run that ended cleanly or at its deadline (75) and
        # either compiled something or left nothing a tick could take now
        # (athenaeum#4192). A run that compiled nothing while such files wait
        # never stamps, so it stays overdue. Neither does a poll-only tick: it
        # ran no full compile. The backlog-size triggers and the batch poll are
        # unaffected either way.
        if (
            not args.dry_run
            # athenaeum#4242: a tick for answers alone is not a reasoning run.
            and trigger_reason != "answers"
            and not result.poll_only
            and (
                # athenaeum#4534: all but the decision queue is done, and another run
                # before its repair would find nothing else to do.
                result.without_queue is not None
                or result.exit_code in (0, EXIT_GRACEFUL_PARTIAL)
                and (result.did_work or not result.takeable)
            )
        ):
            _record_ingest_trigger_completion(args.cache_dir)
    print(json.dumps(summary))
    if result.file_outcomes is not None:
        for row in result.file_outcomes:
            detail = f"  ({row['reason']})" if row.get("reason") else ""
            print(f"{row['outcome']:<20} {row['path']}{detail}", file=sys.stderr)
    if result.without_queue is not None:
        print(
            f"ingest: exit 1 only because the decision queue cannot be read: "
            f"wiki/{result.without_queue}. {result.compiled} file(s) compiled; a note with a "
            "question to ask waits until the file is repaired.",
            file=sys.stderr,
        )
    if not args.dry_run and (result.exit_code == 0 or result.without_queue is not None):
        _refresh_ingest_figures(args, cfg, started)
    return result.exit_code


def _evaluate_ingest_trigger(
    store: StorageFacade,
    config: dict[str, Any],
    cache_dir: Path | None,
    looked: "list[_Answers] | None" = None,
) -> "tuple[TriggerDecision, QuiesceState | None, dict[str, int | None]]":
    """Gather live state and evaluate the reasoning-tier triggers (issue athenaeum#909).

    The ONLY I/O :func:`athenaeum.reasoning_triggers.evaluate_triggers` itself
    never performs: a raw-intake backlog scan (file count + byte size, both
    via :mod:`athenaeum.intake`), a read of the last-completed-triggered-run
    stamp, and (issue athenaeum#1898) a read of the operator quiesce sentinel
    (:func:`athenaeum.quiesce.read_quiesce_state`). Cheap (one directory
    listing, two small JSON files at most) and read-only — safe to call
    before the run lock is even considered. ``cache_dir`` MUST be the same
    ``--cache-dir`` value the real ingest call (and
    :func:`_record_ingest_trigger_completion`) uses, or this reads a stamp
    from the wrong location and evaluates against a stale/empty baseline
    every time.

    Returns the :class:`~athenaeum.reasoning_triggers.TriggerDecision`
    together with the raw :class:`~athenaeum.quiesce.QuiesceState` this call
    read (``None`` when nothing is quiesced) — the decision alone only names
    the reason ``"quiesced"``, not who holds the sentinel or when it expires,
    and :func:`cmd_ingest`'s no-op summary (and its log line) needs both.
    The third element is the gathered facts ``--evaluate-only`` reports.
    """
    from datetime import datetime, timezone

    from athenaeum import batch_state
    from athenaeum.batch import orphaned_refs
    from athenaeum.intake import discover_raw_backlog_bytes, discover_raw_files
    from athenaeum.intake_waiting import batches_for_queue, held_raw_refs, read_set_aside
    from athenaeum.librarian import REASONING_TRIGGER_STAMP_NAME, _load_timestamp_stamp
    from athenaeum.quiesce import read_quiesce_state
    from athenaeum.reasoning_triggers import TriggerDecision, evaluate_triggers
    from athenaeum.run_bookkeeping import request_error_waits
    from athenaeum.run_settings import librarian_stuck_file_threshold
    from athenaeum.storage import content_reader_for

    # athenaeum#3919: the raw intake is the store's own (its default location); the
    # store, not a path, is what the backlog scan reads.
    raw_location = storage.DEFAULT_ADAPTER_NAME
    knowledge_dir = store.directory()
    quiesce_state = read_quiesce_state(knowledge_dir)
    reader = content_reader_for(knowledge_dir, config)
    raws = discover_raw_files(store, config, reader=reader, location=raw_location)
    # athenaeum#4159: a raw the entity tier holds out for good (stuck, or refused
    # by a never-ingest class) is not backlog; a tick can never drain it.
    held = held_raw_refs(
        store, raws, stuck_threshold=librarian_stuck_file_threshold(config), config=config
    )
    # athenaeum#4222: nor is one waiting after a batch request error.
    waiting, due = request_error_waits(store, raws, config)
    held = {**held, **dict.fromkeys(waiting, "request-error")}
    # athenaeum#4192: nor is one already leased to a batch; the batch poll has it.
    leased = batch_state.leased_refs(batch_state.resolve_cache_dir())
    held = {**held, **dict.fromkeys(leased, "leased")}
    # athenaeum#4222: nor is one only an orphaned batch's reservation names.
    held = {**held, **dict.fromkeys(orphaned_refs(store), "orphaned")}
    backlog_files = len(raws) - sum(1 for r in raws if r.ref in held)
    backlog_bytes = discover_raw_backlog_bytes(
        store, config, reader=reader, location=raw_location
    ) - sum(storage.local.probe(r.path).size or 0 for r in raws if r.ref in held)
    stamp_path = resolve_cache_dir(cache_dir) / REASONING_TRIGGER_STAMP_NAME
    last_run = _load_timestamp_stamp(stamp_path)
    since_last_run = (
        None if last_run is None else datetime.now(timezone.utc) - last_run
    )
    decision = evaluate_triggers(
        backlog_files=backlog_files,
        backlog_bytes=backlog_bytes,
        since_last_run=since_last_run,
        on_demand=False,
        config=config,
        quiesce=quiesce_state,
        answers_waiting=_answers_waiting(knowledge_dir, cache_dir, looked),
    )
    # athenaeum#4222: a finished wait fires, or it would last until the next
    # interval. A file already back in a batch is that batch's to poll.
    idle = not decision.fired and decision.reason == "none"
    # athenaeum#4534: so does the repair of the queue that a correction batch waited for.
    batches = [
        rel
        for rel in (batches_for_queue(read_set_aside(stamp_path.parent)) if idle else ())
        if storage.local.probe(knowledge_dir / rel).exists
    ]
    questions = knowledge_dir / "wiki" / queue_file.QUESTIONS_FILE
    if idle and (
        due - set(held) or (batches and queue_file.problem_beside(questions) is None)
    ):
        decision = TriggerDecision(fired=True, reason="retry-due")
    elif idle and _batch_poll_due(config):
        decision = TriggerDecision(fired=True, reason="batch-poll")
    facts = {
        "backlog_files": backlog_files,
        "backlog_bytes": backlog_bytes,
        "seconds_since_last_run": (
            None if since_last_run is None else int(since_last_run.total_seconds())
        ),
    }
    return decision, quiesce_state, facts


# athenaeum#4242: bump when a pass would settle a block an earlier one held.
_ANSWER_PASS_RULES = "4"
#: How long held answers go untried while nothing about them changes.
_ANSWER_RETRY_HOURS = 24
#: The share of a tick's time limit the answer pass may use.
_ANSWER_TIME_SHARE = 0.5
#: The first wait after a failed pass; it doubles, up to a day.
_ANSWER_BACKOFF_MINUTES = 5
# A decision-answer file, as opposed to the note a pass writes beside it.
_DECISION_FILE_RE = re.compile(
    r"-(?:question|merge|audit|coordinate|proposed-rule|auto-apply-threshold|"
    r"dimension-proposal|page-recompile|relevance-policy-edit|quarantine)-[0-9a-f]+"
)


class _Answers(NamedTuple):
    digest: str  # of the queue file's stat and the answer file names
    present: bool  # an answered block, or an answer file
    waiting: bool  # something no completed pass has seen
    stale: bool  # present, and the last pass is older than a day
    names: list[str]  # the answer files now
    stamp: dict[str, Any]

    @property
    def spend_held(self) -> tuple[set[str], set[str]]:
        """The blocks and files a pass left because a spending limit was reached."""
        return _spend_held(self.stamp)


def _names(value: object) -> set[str]:
    """*value* when it is a list of strings, else nothing: a damaged stamp is redone."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return set(value)
    return set()


def _spend_held(stamp: dict[str, Any]) -> tuple[set[str], set[str]]:
    held = stamp.get("spend_held")
    if stamp.get("rules") != _ANSWER_PASS_RULES or not isinstance(held, dict):
        return set(), set()
    return _names(held.get("blocks")), _names(held.get("files"))


def _answer_stamp(cache_dir: Path | None) -> dict[str, Any]:
    from athenaeum.librarian import ANSWER_PASS_STAMP_NAME, _read_state

    stamp = _read_state(resolve_cache_dir(cache_dir) / ANSWER_PASS_STAMP_NAME)
    return stamp if isinstance(stamp, dict) else {}


def _answers_waiting(
    knowledge_dir: Path, cache_dir: Path | None, looked: "list[_Answers] | None" = None
) -> bool:
    """Whether a tick should run for answers: new ones, or ones a limit held back.

    What was found is added to *looked*, so that the tick lists the folder once.
    """
    answers = _answers_to_apply(knowledge_dir, cache_dir)
    if looked is not None:
        looked.append(answers)
    return answers.waiting or any(answers.spend_held)


def _answers_to_apply(knowledge_dir: Path, cache_dir: Path | None) -> _Answers:
    """What an answer pass would find, against what the last one saw.

    A tick with nothing new pays one stat of the pending-questions file and one
    listing of ``raw/answers/``; no file is read unless one of those changed. A
    failed pass is tried again after a wait that grows. While a file of the queue cannot be
    read there is nothing to apply (athenaeum#4534), and nothing is marked as seen.
    """
    from datetime import datetime, timedelta, timezone

    from athenaeum.answers import block_digest, parse_pending_questions
    from athenaeum.clock import now_iso
    pending_path = knowledge_dir / "wiki" / "_pending_questions.md"
    seen = local.probe(pending_path)
    listing = storage.dir_view(knowledge_dir / "raw" / "answers").files.list()
    names = sorted(info.key.name for info in listing)
    digest = hashlib.sha256(
        json.dumps([_ANSWER_PASS_RULES, seen.mtime_ns, seen.size, names]).encode("utf-8")
    ).hexdigest()
    stamp = _answer_stamp(cache_dir)
    if str(stamp.get("next_try", "")) > now_iso():
        return _Answers(digest, False, False, False, names, stamp)
    current = stamp.get("rules") == _ANSWER_PASS_RULES
    unchanged = current and stamp.get("digest") == digest
    if (stamp.get("present") or not unchanged) and (
        closed := queue_file.problem_beside(pending_path)
    ):
        logging.getLogger(__name__).warning("no answer is applied: wiki/%s", closed)
        return _Answers(digest, False, False, False, names, stamp)
    if unchanged:
        present, waiting = bool(stamp.get("present")), False
    else:
        blocks = {
            block_digest(pq.raw_block)
            for pq in (parse_pending_questions(pending_path) if seen.exists else [])
            if pq.answered
        }
        present = bool(blocks or names)
        new_blocks = blocks - set(stamp.get("blocks") or [] if current else [])
        files = set(stamp.get("files") or [] if current else [])
        new_files = [n for n in names if n not in files and _DECISION_FILE_RE.search(n)]
        waiting = bool(new_blocks or new_files or stamp.get("next_try"))
    day_ago = datetime.now(timezone.utc) - timedelta(hours=_ANSWER_RETRY_HOURS)
    stale = str(stamp.get("at", "")) < day_ago.strftime("%Y-%m-%dT%H:%M:%SZ")
    return _Answers(digest, present, waiting, present and stale, names, stamp)


def _write_answer_stamp(cache_dir: Path | None, payload: dict[str, Any]) -> None:
    from athenaeum.librarian import ANSWER_PASS_STAMP_NAME, _write_state

    try:
        _write_state(resolve_cache_dir(cache_dir) / ANSWER_PASS_STAMP_NAME, payload)
    except OSError as exc:
        logging.getLogger(__name__).warning("ingest: cannot stamp the answer pass: %s", exc)


def _record_answer_failure(cache_dir: Path | None, before: _Answers) -> None:
    """Nothing is marked as seen; the next try waits longer each time."""
    from datetime import datetime, timedelta, timezone

    failures = int(before.stamp.get("failures") or 0) + 1
    minutes = min(_ANSWER_BACKOFF_MINUTES * 2 ** (failures - 1), _ANSWER_RETRY_HOURS * 60)
    again = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    kept = {k: v for k, v in before.stamp.items() if k != "digest"}
    kept |= {"failures": failures, "next_try": again.strftime("%Y-%m-%dT%H:%M:%SZ")}
    _write_answer_stamp(cache_dir, kept)


def _apply_answers(
    args: argparse.Namespace,
    cfg: dict[str, Any],
    *,
    lock: "RunLock",
    every_time: bool,
    deadline: float | None,
    files_deadline: float | None,
    hold_paid: bool = False,
) -> dict[str, Any] | None:
    """Run the answer pass under the tick's lock; ``None`` when there was no need.

    *every_time* is a plain ``ingest``; a tick runs it only for answers it has
    not seen, or once a day for held ones. A failure is reported, never raised.
    What is stamped as seen is what was there before the pass and what the pass
    itself wrote, never an answer given while it ran.

    With *hold_paid* no model is called: an answer that needs one is left, noted
    in the stamp, and taken by the next pass that may call.
    """
    from athenaeum._cmd_pending import _build_answer_clients, run_answer_pass
    from athenaeum.clock import now_iso
    from athenaeum.decision_answers import HeldClient
    from athenaeum.killswitch import is_disabled

    target = local.probe(args.path.expanduser()).resolved
    cache_dir = args.cache_dir
    if is_disabled("compile"):
        return None
    before = _answers_to_apply(target, cache_dir)
    if not _answer_pass_due(before, every_time=every_time, hold_paid=hold_paid):
        return None
    # athenaeum#4410: this pass can take minutes, and comes before the compile.
    from athenaeum.preload import load_own_modules

    load_own_modules()
    # A pass leaves alone what an earlier one dealt with: a block while that one
    # ran out of time or this one is only for new answers, an answer file until
    # the daily retry of everything. So a limited pass always gets on.
    current = before.stamp.get("rules") == _ANSWER_PASS_RULES
    unfinished = current and bool(before.stamp.get("unfinished"))
    skip = before.stamp.get("blocks") or [] if current else []
    if not unfinished and (every_time or before.stale):
        skip = []
    skip_files = before.stamp.get("files") or [] if current else []
    if not unfinished and before.stale:
        skip_files = []
    held_blocks, held_files = before.spend_held
    if not hold_paid:  # they were marked as dealt with so that no tick retried them
        skip = [b for b in skip if b not in held_blocks]
        skip_files = [n for n in skip_files if n not in held_files]
    # What an earlier pass recorded as refused for good, if it is well formed.
    refused = before.stamp.get("settled")
    if not (isinstance(refused, dict) and all(isinstance(v, str) for v in refused.values())):
        refused = {}
    stopped: list[bool] = []
    asked: set[str] = set()

    def _past(kind: str, moment: float | None) -> bool:
        # The first of a kind is always dealt with, so every pass gets further.
        first = kind not in asked
        asked.add(kind)
        if first or moment is None or time.monotonic() < moment:
            return False
        stopped.append(True)
        return True

    def _out_of_time() -> bool:
        return _past("block", deadline)

    def _files_out_of_time() -> bool:
        return _past("file", files_deadline)

    try:
        store = storage.facade_for(target, cfg)
        clients: tuple[Any, Any] = (
            (None, HeldClient()) if hold_paid else _build_answer_clients(cfg, store)
        )
        decisions, count, report = run_answer_pass(
            store,
            target,
            cfg,
            lock=lock,
            clients=clients,
            hold_paid=hold_paid,
            quiet=True,
            should_stop=_out_of_time,
            skip_blocks=frozenset(skip),
            should_stop_files=_files_out_of_time,
            skip_files=frozenset(skip_files),
            cache_dir=cache_dir,
            # athenaeum#4242: a file refused for good is not judged again while
            # what it was judged against is the same.
            settled=refused if current else {},
        )
    except Exception as exc:
        logging.getLogger(__name__).warning("ingest: answer pass failed: %s", exc, exc_info=True)
        _record_answer_failure(cache_dir, before)
        return {"error": f"{type(exc).__name__}: {exc}"}
    after = _answers_to_apply(target, cache_dir).names
    arrived = {n for n in set(after) - set(before.names) if _DECISION_FILE_RE.search(n)}
    files = [n for n in after if n not in arrived]
    if decisions.stopped:
        handled = {o.path.name for o in decisions.outcomes} | set(decisions.settled)
        handled |= set(decisions.spend_held)  # left on purpose, noted apart
        files = sorted(handled.union(skip_files).intersection(after))
    stamp = {
        "rules": _ANSWER_PASS_RULES,
        "blocks": sorted(report.seen_blocks),
        "files": files,
        "unfinished": bool(stopped),
        # A pass that stopped has not looked at everything: keep what it did not reach.
        "settled": {
            **(refused if current and stopped else {}),
            **decisions.settled,
        },
        "present": before.present,
        # A skipped block was not tried: its daily retry stays due from before.
        "at": before.stamp.get("at") if skip else now_iso(),
    }
    if hold_paid:  # those this pass skipped are still held
        still = {
            "blocks": sorted((held_blocks & report.seen_blocks) | report.spend_held),
            "files": sorted((held_files & set(after)) | set(decisions.spend_held)),
        }
        if still["blocks"] or still["files"]:
            stamp["spend_held"] = still
    _write_answer_stamp(cache_dir, stamp)
    # The shortcut is recorded only when nothing is left unseen.
    settled = _answers_to_apply(target, cache_dir)
    if not settled.waiting:
        _write_answer_stamp(cache_dir, {**stamp, "digest": settled.digest})
    return {
        "applied": count,
        "decision_files_applied": decisions.applied,
        "held": report.held,
        "held_reasons": report.could_not_apply,
        "closed": report.closed,
        "carried_over": report.carried_over,
        **({"stopped_at_deadline": True} if stopped else {}),
    }


def _answer_pass_due(before: _Answers, *, every_time: bool, hold_paid: bool) -> bool:
    """Whether there is anything for an answer pass to do."""
    held_blocks, held_files = before.spend_held
    waited = not hold_paid and bool(held_blocks or held_files)
    return before.present and (every_time or before.waiting or before.stale or waited)


def _answers_under_limit(
    args: argparse.Namespace, cfg: dict[str, Any], before: _Answers
) -> dict[str, Any] | None:
    """The answer pass of a tick that a per-day spending limit stops from compiling.

    ``None`` when there was nothing to do (no lock is taken then) or another run
    holds the lock: the answers wait either way.
    """
    from athenaeum.run_settings import librarian_max_runtime

    if not _answer_pass_due(before, every_time=False, hold_paid=True):
        return None
    target = local.probe(args.path.expanduser()).resolved
    lock = _acquire_or_exit(storage.facade_for(target), args, cfg)
    if isinstance(lock, int):
        return None
    try:
        limit = librarian_max_runtime(cfg)
        started = time.monotonic()
        return _apply_answers(
            args,
            cfg,
            lock=lock,
            every_time=False,
            deadline=started + limit * _ANSWER_TIME_SHARE if limit > 0 else None,
            files_deadline=started + limit * _ANSWER_TIME_SHARE / 2 if limit > 0 else None,
            hold_paid=True,
        )
    finally:
        if lock is not None:
            lock.release()


def _batch_poll_due(config: dict[str, Any]) -> bool:
    """Whether a tick has a pending batch to poll (athenaeum#4192).

    One that is backing off is not due. With batch mode off nothing collects it.
    """
    from athenaeum import batch_state
    from athenaeum.run_settings import resolve_batch_mode

    if not resolve_batch_mode(config):
        return False
    handles = batch_state.load(batch_state.resolve_cache_dir())
    return any(not handle.backing_off() for handle in handles.values())


def _trigger_evaluation_failed(mode: str, exc: Exception) -> int:
    """A failed evaluation: the JSON error line on stdout, the cause on stderr, exit 1.

    A scheduled caller that keeps only one of the two streams still sees why
    (athenaeum#4161).
    """
    import json

    error = f"{type(exc).__name__}: {exc}"
    print(
        json.dumps({"command": "ingest", "mode": mode, "error": error, "exit_code": 1})
    )
    print(f"athenaeum ingest: error: trigger evaluation failed: {error}", file=sys.stderr)
    return 1


def _cmd_ingest_evaluate_only(args: argparse.Namespace, store: StorageFacade) -> int:
    """``ingest --evaluate-only`` (issue athenaeum#1001): lock-free public mode.

    Evaluates the SAME triggers, gathered the SAME way, against the SAME
    reasoning-trigger stamp path as ``--if-triggered``:
    :func:`_evaluate_ingest_trigger` is the single shared call site both this
    function and :func:`cmd_ingest`'s ``--if-triggered`` branch use, so the
    stamp path can never drift between the two modes. Unlike
    ``--if-triggered``, this NEVER acquires the run lock and NEVER calls
    :func:`athenaeum.librarian.ingest` — not even when a trigger fires. This
    is the surface a deployed evaluator (for example a launchd/cron unit on
    a schedule this repo does not own) should poll to decide whether to
    invoke ``athenaeum ingest --if-triggered`` next, instead of importing
    this module's private stamp symbols
    (:data:`athenaeum.librarian.REASONING_TRIGGER_STAMP_NAME`,
    :func:`athenaeum.librarian._load_timestamp_stamp`) directly.

    Exit codes mirror this repo's established dry-run-found-something
    ternary (``athenaeum decay-sweep``, ``athenaeum repair`` — see
    :func:`athenaeum._cmd_decay.cmd_decay_sweep`'s docstring): ``0`` - no trigger
    fired (nothing to do), ``1`` - an error occurred evaluating triggers,
    ``2`` - a trigger fired (a "found something" signal: the caller should
    now run ``ingest --if-triggered`` to actually compile).
    """
    knowledge_dir = store.directory()
    import json

    from athenaeum.storage import load_config

    if getattr(args, "if_triggered", False):
        print(
            "error: --evaluate-only cannot be combined with --if-triggered — "
            "--evaluate-only never compiles even when a trigger fires; run "
            "--if-triggered alone for the fire-then-compile behavior, or "
            "--evaluate-only alone to just see the verdict (issue athenaeum#1001).",
            file=sys.stderr,
        )
        return 1

    try:
        cfg = load_config(knowledge_dir)
        # The QuiesceState half is intentionally discarded here: this mode's
        # JSON payload only ever reports `decision.reason` (already
        # "quiesced" when applicable, issue athenaeum#1898), never
        # holder/expiry detail — see this function's own docstring.
        # athenaeum#3919: the store's own raw intake, not a path.
        decision, _quiesce_state, facts = _evaluate_ingest_trigger(store, cfg, args.cache_dir)
    except Exception as exc:  # noqa: BLE001 — surface a clean JSON error line
        return _trigger_evaluation_failed("evaluate-only", exc)

    exit_code = 2 if decision.fired else 0
    print(
        json.dumps(
            {
                "command": "ingest",
                "mode": "evaluate-only",
                "fired": decision.fired,
                "trigger": decision.reason,
                **facts,
                "exit_code": exit_code,
            }
        )
    )
    return exit_code


#: ``trigger`` value of the no-op summary when a trigger fired but today's
#: spend already meets a per-day limit (athenaeum#3406). Distinct from ``none``
#: (an idle tick) so a scheduler can tell the two apart.
SPEND_LIMIT_TRIGGER_REASON = "per-day-spend-limit"

#: Cache-dir stamp naming the accounting day the spend-limit notice was last
#: logged for, so a periodic ``--if-triggered`` tick warns once per day.
SPEND_LIMIT_NOTICE_STAMP_NAME = "spend-limit-notice.json"


def _per_day_limit_reached(store: StorageFacade, config: dict[str, Any]) -> str | None:
    """The reason today's spend already meets a per-day limit, or ``None``.

    Asked the way the run itself asks: the global provider, the default
    ledger and the wiki's batch reservations, so a ``None`` here is a run that
    can compile and a reason is a run that would defer every file. A provider
    that cannot be resolved is not a spend limit; the run reports that itself.
    """
    from athenaeum import spend
    from athenaeum.provider import ProviderConfigError, resolve_provider

    try:
        provider = resolve_provider(config)
    except ProviderConfigError:
        return None
    return spend.per_day_limit_reached(provider=provider, config=config, store=store)


def _log_spend_limit_once(reason: str, config: dict[str, Any], cache_dir: Path | None) -> None:
    """Log the spend-limit refusal at WARNING the first time in each accounting day.

    Later ticks that day log at INFO. The marker is a one-field stamp in the
    cache directory that holds the trigger stamp; a marker that cannot be
    read or written costs one extra warning, never a failed tick.
    """
    import logging
    from datetime import datetime, timezone

    from athenaeum.librarian import _load_timestamp_stamp, _write_timestamp_stamp
    from athenaeum.spend import start_of_accounting_day

    log = logging.getLogger(__name__)
    day = start_of_accounting_day(datetime.now(timezone.utc), config)
    stamp_path = resolve_cache_dir(cache_dir) / SPEND_LIMIT_NOTICE_STAMP_NAME
    if _load_timestamp_stamp(stamp_path) == day:
        log.info(
            "ingest --if-triggered: not triggered: per-day spending limit reached (%s)",
            reason,
        )
        return
    log.warning(
        "ingest --if-triggered: not triggered: per-day spending limit reached (%s); "
        "later ticks today log at INFO and the next accounting day runs normally",
        reason,
    )
    try:
        _write_timestamp_stamp(stamp_path, day)
    except Exception as exc:  # noqa: BLE001 — a notice marker must not fail the tick
        log.debug("spend-limit notice stamp write failed (non-fatal): %s", exc)


def _record_ingest_trigger_completion(cache_dir: Path | None) -> None:
    """Advance the reasoning-trigger last-run stamp (issue athenaeum#909).

    Best-effort: a write failure is logged and swallowed, never fails the
    (already-successful) ingest it is recording — mirrors every other
    cache-dir stamp writer in this codebase.
    """
    import logging

    from athenaeum.librarian import REASONING_TRIGGER_STAMP_NAME, _write_timestamp_stamp

    log = logging.getLogger(__name__)
    stamp_path = resolve_cache_dir(cache_dir) / REASONING_TRIGGER_STAMP_NAME
    try:
        from datetime import datetime, timezone

        _write_timestamp_stamp(stamp_path, datetime.now(timezone.utc))
    except Exception as exc:  # noqa: BLE001 — must not break a successful ingest
        log.warning("reasoning-trigger stamp write failed (non-fatal): %s", exc)


def _run_references_only(
    args: argparse.Namespace,
    store: StorageFacade,
    inline_session: str,
) -> int:
    """``session-end --references-only`` — determination alone (issue athenaeum#1566).

    Prints one JSON line and returns the status's own exit code: ``0`` when a
    record was written, when an identical one already existed, or when there
    was simply nothing to determine; ``1`` when determination was owed but
    could not be produced. The caller is a hook, so the non-zero is a
    *reported* status for it to log — the determination itself stays
    best-effort and never raises.
    """
    knowledge_dir = store.directory()
    import json

    from athenaeum import push_metrics
    from athenaeum.storage import load_config

    session = inline_session or getattr(args, "session", None) or ""
    if not session:
        print(
            json.dumps(
                {
                    "command": "session-end",
                    "mode": "references-only",
                    "error": "no session id: pass --references-only SESSION or --session SESSION",
                    "exit_code": 2,
                }
            )
        )
        sys.stdout.flush()
        return 2

    status = push_metrics.run_reference_determination_status(
        session,
        cache_dir=args.cache_dir,
        config=load_config(knowledge_dir),
        store=store,
    )
    payload = {"command": "session-end", "mode": "references-only"}
    payload.update(status.to_dict())
    print(json.dumps(payload))
    sys.stdout.flush()
    sys.stderr.flush()
    return status.exit_code


def cmd_session_end(args: argparse.Namespace) -> int:
    """Change-gated SessionEnd ingest + reindex (issue athenaeum#350).

    Thin CLI wrapper over :func:`athenaeum.librarian.session_end` — the single
    reusable composition the cwc SessionEnd hook and the nightly-after-librarian
    path invoke. Acquires the shared run lock (single-flight, athenaeum#309) ONCE around
    both the compile and the reindex, prints a one-line JSON summary (nested
    ingest counts + reindex pages + duration), and exits non-zero when the
    underlying compile fails.
    """
    import json

    from athenaeum.librarian import DEFAULT_KNOWLEDGE_ROOT, session_end
    from athenaeum.run_settings import (
        SESSION_END_MAX_API_CALLS,
        SESSION_END_MAX_FILES,
        session_end_max_runtime,
    )
    from athenaeum.storage import load_config

    configure_logging(verbose=getattr(args, "verbose", False))

    # `knowledge_root`/`wiki_root` are computed here, ahead of the witness
    # block right below, purely so the anchor step (issue athenaeum#2156)
    # has `wiki_root` available for its read-only receipt-partition scan —
    # this is pure path resolution (no I/O), so moving it earlier changes
    # nothing about the rest of this function's behavior.
    knowledge_root = (
        local.probe(args.path.expanduser()).resolved if args.path else DEFAULT_KNOWLEDGE_ROOT
    )
    incremental = True if args.incremental is None else args.incremental

    # Witness-ledger SessionEnd close + anchor step (issue athenaeum#2149,
    # athenaeum#2156). Independent of everything below: the operator's
    # existing SessionEnd hook calls `athenaeum session-end` for every
    # session, in both modes, so this is the one in-process call-site the
    # design needs (no settings.json change). Both calls are self-gated on
    # ATHENAEUM_WITNESS_LEDGER_ENABLED (default off) and carry their own
    # silent no-op guard, so a disabled or failing witness/anchor path can
    # never affect this command's own compile/reindex result or exit code.
    # The anchor step runs AFTER the session-close line, so the subject it
    # anchors (`witness:<ledger_id>:<seq>`) is the head INCLUDING that
    # line — and it takes no run lock either, per the design's lock rule.
    #
    # NOT run under `--dry-run`. Writing a `session-close`/`anchor` line is
    # a write, and the witness ledger is the one store in this repo where
    # a spurious write cannot simply be deleted afterwards: it is
    # append-only and hash-chained, so removing the line breaks every
    # `prev` after it. A dry run that permanently alters a tamper-evident
    # log is the sharpest version of the thing `--dry-run` exists to
    # promise it will not do.
    if not getattr(args, "dry_run", False):
        from athenaeum.claude_code_adapter import (
            witness_session_end,
            witness_session_end_anchor,
        )

        cache_dir_resolved = resolve_cache_dir(args.cache_dir)
        witness_session_end(cache_dir_resolved)
        witness_session_end_anchor(cache_dir_resolved)

    # Issue athenaeum#1566: --references-only short-circuits BEFORE the
    # compile kill switch and the run lock. Neither applies: this path runs
    # no compile (the kill switch's subject) and mutates nothing the lock
    # guards (it appends to its own reference ledger only). Holding it behind
    # either would reintroduce exactly the bug this mode exists to fix — a
    # cheap, always-relevant computation suppressed by a gate about something
    # else entirely.
    references_only = getattr(args, "references_only", None)
    if references_only is not None:
        return _run_references_only(args, storage.facade_for(knowledge_root), references_only)

    # Kill switch (athenaeum#379): the compile/detect pass is the expensive, unattended
    # ``claude -p`` fan-out — honour the disabled flag BEFORE the lock or any
    # work, so 'athenaeum disable' (or --compile) prevents the next pass with
    # no pkill needed. Emit a JSON no-op line so callers tailing the pipe see it.
    from athenaeum.killswitch import current_state, is_disabled

    if is_disabled("compile", cache_dir=args.cache_dir):
        state = current_state(args.cache_dir)
        print(
            json.dumps(
                {
                    "command": "session-end",
                    "noop": True,
                    "reason": "disabled",
                    "scope": state.scope,
                    "source": state.source,
                }
            )
        )
        sys.stdout.flush()
        return 0

    # Quiesce (athenaeum#1898, gated here per athenaeum#1908): an operator-held
    # quiesce sentinel is about writer-lock contention, so it must sit AFTER
    # the references-only short-circuit above (references-only takes no lock
    # and mutates only its own reference ledger — a quiesce gate would
    # suppress a computation it was never meant to guard) but, like the kill
    # switch, BEFORE `load_config`/the run lock/`--dry-run`: a quiesced host
    # must not pay for any of that setup just to discover it is a no-op, and
    # `--dry-run` mutates nothing either way so it gets no exemption here.
    # `read_quiesce_state` is a tolerant, side-effect-free read (`None` for
    # absent/malformed/expired — expiry is read-time, so a stale sentinel
    # never wedges session-end); imported function-local to match
    # `_evaluate_ingest_trigger`'s existing import of the same function.
    from athenaeum.quiesce import read_quiesce_state

    quiesce_state = read_quiesce_state(knowledge_root)
    if quiesce_state is not None:
        from athenaeum.clock import now_iso

        print(
            json.dumps(
                {
                    "command": "session-end",
                    "noop": True,
                    "reason": "quiesced",
                    "holder": quiesce_state.holder,
                    "expires_at": now_iso(quiesce_state.expires_at),
                }
            )
        )
        sys.stdout.flush()
        return 0

    cfg = load_config(knowledge_root)
    # athenaeum#3919: the one store the compile and the reindex run under.
    store = facade_for(knowledge_root, cfg)

    # Issue athenaeum#309 single-flight: the compile + reindex both mutate on-disk state
    # (wiki/ and the index) and share the nightly-run lock. A --dry-run reads
    # only, so it does not take the lock.
    lock: RunLock | int | None = None
    if not args.dry_run:
        lock = _acquire_or_exit(storage.facade_for(knowledge_root), args, cfg)
        if isinstance(lock, int):
            return lock
    # Issue athenaeum#896: derive the INNER wall-clock deadline from the
    # SessionEnd wrapper's OUTER kill timeout (``KNOWLEDGE_REBUILD_TIMEOUT``,
    # default 900s) instead of falling through to the nightly-run
    # ``DEFAULT_MAX_RUNTIME`` (3600s) — 4x the outer default, which meant the
    # graceful-stop path could never win the race against the wrapper's
    # external ``timeout``. ``max_files``/``max_api_calls`` are likewise
    # explicit, session-scoped-incremental-sized caps rather than the
    # nightly-run defaults (see the constants' docstrings in librarian.py).
    try:
        result = session_end(
            store,
            incremental=incremental,
            session=args.session,
            cache_dir=args.cache_dir,
            config=cfg,
            backend=args.backend,
            dry_run=args.dry_run,
            install_signal_handlers=not args.dry_run,
            max_runtime=session_end_max_runtime(cfg),
            max_files=SESSION_END_MAX_FILES,
            max_api_calls=SESSION_END_MAX_API_CALLS,
            # Issue athenaeum#1230: `session_end` forwards **run_kwargs into
            # `ingest`, which forwards them into `run` — the same chain
            # `cmd_ingest` above now threads a heartbeat through. Session-end's
            # inner `max_runtime` is derived from the 900s-default SessionEnd
            # wrapper timeout, far below `break_stale_after`'s 6h default, but
            # `KNOWLEDGE_REBUILD_TIMEOUT` is operator-configurable — wire the
            # SAME heartbeat here rather than leaving a same-shaped gap latent
            # behind a larger outer timeout. `lock` is non-None here (dry-run
            # returns before acquiring one).
            heartbeat=lock.heartbeat if lock is not None and not isinstance(lock, int) else None,
        )
    except Exception as exc:  # noqa: BLE001 — surface a clean JSON error line
        print(
            json.dumps(
                {
                    "command": "session-end",
                    "error": f"{type(exc).__name__}: {exc}",
                    "exit_code": 1,
                }
            )
        )
        return 1
    finally:
        if lock is not None and not isinstance(lock, int):
            lock.release()

    print(json.dumps(result.summary()))
    # Issue athenaeum#370: the summary line is the only stdout; flush both streams so a
    # caller tailing the pipe sees the result immediately (the reindex can run
    # for minutes and the run otherwise looks like a silent hang).
    sys.stdout.flush()
    sys.stderr.flush()
    return result.exit_code
